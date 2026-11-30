# -*- coding: utf-8 -*-
"""会话上下文：只存轻量业务参数，避免把整段对话塞进 prompt。

保存内容：当前数据源、上一轮指标、时间范围、分组维度、上一版 SQL。
追问时只补「新维度」，继承上一轮的指标与时间范围。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = ROOT / "data" / "sessions.json"
MAX_SESSIONS = 200


def _load() -> dict:
    if not STORE.exists():
        return {"sessions": {}}
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"sessions": {}}
    data.setdefault("sessions", {})
    return data


def get(session_id: str) -> dict:
    return _load()["sessions"].get(session_id, {})


def save(session_id: str, context: dict) -> None:
    data = _load()
    merged = {**data["sessions"].get(session_id, {}), **context}
    data["sessions"][session_id] = merged
    # 控制体量：只保留最近 N 个会话
    if len(data["sessions"]) > MAX_SESSIONS:
        items = sorted(data["sessions"].items(),
                       key=lambda kv: kv[1].get("updated_at", ""), reverse=True)
        data["sessions"] = dict(items[:MAX_SESSIONS])
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text


def context_hint(previous: dict, question: str) -> str:
    """生成一句轻量上下文；没有可继承的东西就返回空串。"""
    if not previous:
        return ""
    bits = []
    metric = previous.get("metric")
    time_range = previous.get("time_range")
    dims = previous.get("dimensions") or []

    q = _clean(question)
    follow_up = any(word in q for word in ("再按", "按", "那", "换成", "再看", "拆分", "分别"))
    has_time = any(word in q for word in ("年", "月", "季", "周", "今天", "昨天", "本月", "上个月"))

    if metric and (follow_up or not has_time):
        bits.append(f"沿用指标「{metric}」")
    if time_range and not has_time:
        bits.append(f"沿用时间范围 {time_range}")
    if dims and follow_up:
        bits.append(f"上一轮维度：{'、'.join(dims)}；本轮在此基础上追加新维度")
    return "；".join(bits)


def extract_from_sql(sql: str | None) -> dict:
    """从 SQL 里抽时间范围与分组维度，作为下一轮的继承内容。"""
    sql = sql or ""
    literals = re.findall(r"'(\d{4}-\d{2}-\d{2})'", sql)
    time_range = f"{literals[0]} ~ {literals[1]}" if len(literals) >= 2 else (
        literals[0] if literals else "")
    group_match = re.search(r"group\s+by\s+(.+?)(?:order\s+by|limit|$)", sql, re.S | re.I)
    dims = []
    if group_match:
        for part in group_match.group(1).split(","):
            name = part.strip().split(".")[-1].strip('"` ')
            if name and name not in dims:
                dims.append(name)
    return {"time_range": time_range, "dimensions": dims}
