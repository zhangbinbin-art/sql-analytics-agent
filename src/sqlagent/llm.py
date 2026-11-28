# -*- coding: utf-8 -*-
"""LLM 客户端：OpenAI 兼容协议（DeepSeek 官方 / 硅基流动 / 本地 vLLM 都能用）+ 离线回放。

只用标准库 urllib，不引 openai SDK——少一个依赖、少一层版本坑，换模型只改 base_url。

关于推理模型（如 deepseek-flash）：它会把大量 token 花在 reasoning_content 上，
max_tokens 给小了会拿到空的 content 且 finish_reason=length。
这里做了两件事：默认给足预算；真被截断时自动翻倍重试一次。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config

ROOT = Path(__file__).resolve().parents[2]
MAX_TOKEN_CEILING = 16384


class EmptyResponse(RuntimeError):
    """模型返回了 200，但正文是空的（通常是推理把 token 用光了）。"""

    def __init__(self, message: str, finish_reason: str | None = None):
        super().__init__(message)
        self.finish_reason = finish_reason


# --------------------------------------------------------------------------
# 真实模型
# --------------------------------------------------------------------------

class OpenAICompatLLM:
    """OpenAI 兼容的 /chat/completions 客户端。"""

    def __init__(self, base_url: str, api_key: str, model: str,
                 timeout: float = 120.0, max_tokens: int = 4096):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self._usage: dict = {"prompt_tokens": 0, "completion_tokens": 0}

    @property
    def name(self) -> str:
        return self.model

    @property
    def last_usage(self) -> dict:
        """最近一次调用的 token 用量，供成本统计累加。"""
        return dict(self._usage)

    # ------------------------------------------------------------------
    def list_models(self) -> list[str]:
        """问服务端要可用模型列表。有些服务商禁用了这个接口，调用方要能容忍失败。"""
        request = urllib.request.Request(
            f"{self.base_url}/models",
            headers={"Authorization": f"Bearer {self.api_key}"},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read().decode("utf-8"))
        return [str(item.get("id", "")) for item in body.get("data", [])]

    # ------------------------------------------------------------------
    def _post(self, system: str, user: str, temperature: float, budget: int) -> dict:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": budget,
            "stream": False,
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_error: Exception | None = None

        for attempt in range(3):
            request = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=data,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code == 429 or exc.code >= 500:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                detail = exc.read().decode("utf-8", "ignore")[:300]
                raise RuntimeError(f"模型接口返回 {exc.code}：{detail}") from exc
            except urllib.error.URLError as exc:
                last_error = exc
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"模型接口调用失败：{last_error}")

    def complete_stream(self, system: str, user: str, temperature: float = 0.0):
        """流式生成，逐块 yield 文本增量。前端据此做「边生成边显示」。"""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": self.max_tokens,
            "stream": True,
        }
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            for raw in response:
                line = raw.decode("utf-8", "ignore").strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or [{}]
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    yield delta

    def complete(self, system: str, user: str, temperature: float = 0.0) -> str:
        budget = self.max_tokens
        for attempt in range(2):
            body = self._post(system, user, temperature, budget)
            usage = body.get("usage") or {}
            self._usage = {
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
            }
            choice = (body.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            content = (message.get("content") or "").strip()
            if content:
                return content

            finish = choice.get("finish_reason")
            usage = body.get("usage") or {}
            detail = usage.get("completion_tokens_details") or {}
            if finish == "length" and attempt == 0 and budget < MAX_TOKEN_CEILING:
                budget = min(budget * 2, MAX_TOKEN_CEILING)     # 推理吃光了预算，加钱重试
                continue
            raise EmptyResponse(
                f"模型没有返回正文（finish_reason={finish}，"
                f"completion_tokens={usage.get('completion_tokens')}，"
                f"reasoning_tokens={detail.get('reasoning_tokens')}）。"
                f"推理模型常把 max_tokens 全用在思考上，请调大 SQLAGENT_MAX_TOKENS"
                f"（当前 {budget}）。",
                finish,
            )
        raise EmptyResponse("模型多次返回空内容", "length")


# --------------------------------------------------------------------------
# 离线回放
# --------------------------------------------------------------------------

def _bigrams(text: str) -> set[str]:
    t = re.sub(r"[^\w\u4e00-\u9fff]+", "", text.lower())
    if len(t) <= 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


class MockLLM:
    """没有 API Key 时用：从评估集里检索最相近的问题，回放它的 golden SQL。

    目的不是"假装有智能"，而是让整条链路（检索→生成→校验→执行→展示）在没有网络、
    没有密钥的情况下也能跑通、能被测试。
    """

    def __init__(self, questions_path: Path | None = None):
        path = questions_path or (ROOT / "eval" / "questions_business.jsonl")
        self.cases: list[dict] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    self.cases.append(json.loads(line))

    @property
    def name(self) -> str:
        return "mock"

    @property
    def last_usage(self) -> dict:
        return {"prompt_tokens": 0, "completion_tokens": 0}

    def complete(self, system: str, user: str, temperature: float = 0.0) -> str:
        marker = "【问题】"
        if marker in user:
            # 问题后面还跟着「只输出 SQL」之类的指令，这里只取第一行
            question = user.split(marker, 1)[1].strip().splitlines()[0].strip()
        else:
            question = user.strip()
        best, best_score = None, 0.0
        qb = _bigrams(question)
        for case in self.cases:
            score = len(qb & _bigrams(case["question"])) / max(1, len(qb))
            if score > best_score:
                best, best_score = case, score
        if best is None or best_score < 0.45:
            raise LookupError(
                "MockLLM 只认识评估集里的问题。可以用的问题：\n"
                + "\n".join(f"  - {c['question']}" for c in self.cases)
            )
        return f"```sql\n{best['golden_sql']}\n```"


# --------------------------------------------------------------------------
# 输出解析
# --------------------------------------------------------------------------

_FENCE = re.compile(r"```(?:sql)?\s*(.*?)```", re.S | re.I)


def extract_sql(text: str) -> str:
    """从模型输出里抠出 SQL。模型很爱在 SQL 后面写解释，这步不做一定踩。"""
    match = _FENCE.search(text)
    if match:
        return match.group(1).strip().rstrip(";").strip()

    start = re.search(r"\b(select|with)\b", text, re.I)
    if not start:
        raise ValueError(f"模型输出里没有找到 SQL：{text[:200]}")
    body = text[start.start():]
    # 没有代码块时，遇到空行就认为 SQL 结束（后面是解释）
    body = re.split(r"\n\s*\n", body, maxsplit=1)[0]
    return body.strip().rstrip(";").strip()


def make_llm(cfg: Config):
    if cfg.has_llm:
        return OpenAICompatLLM(cfg.base_url, cfg.api_key, cfg.model,
                               max_tokens=cfg.max_tokens)
    return MockLLM()
