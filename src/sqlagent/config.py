# -*- coding: utf-8 -*-
"""全局配置：路径、模型、开关。

约定：所有配置都能用环境变量覆盖，密钥只从环境变量或 .env 读，不写进代码。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# src/sqlagent/config.py -> src/sqlagent -> src -> 仓库根目录
ROOT = Path(__file__).resolve().parents[2]

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"

# 支持多个环境变量名，谁先有值用谁（方便换服务商）
API_KEY_VARS = ("SQLAGENT_API_KEY", "DEEPSEEK_API_KEY", "SILICONFLOW_API_KEY")


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """极简 .env 解析（不引第三方库），已存在的环境变量优先。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Config:
    db_path: Path
    metadata_path: Path
    base_url: str
    model: str
    api_key: str
    mock: bool
    clarify: bool = True
    use_retrieval: bool = True      # 关掉后 prompt 里放全量 schema（消融用）
    use_rules: bool = True          # 关掉后不注入全局口径规则（消融用）
    trace: bool = True
    max_rounds: int = 2
    max_rows: int = 100
    max_tokens: int = 4096
    timeout_s: float = 8.0
    # 计价单位：元 / 百万 token。默认值是占位，请按你账户的实际单价改。
    price_in_per_m: float = 2.0
    price_out_per_m: float = 8.0

    @property
    def has_llm(self) -> bool:
        return not self.mock and bool(self.api_key)


def load_config(mock: bool | None = None, db_path: str | None = None) -> Config:
    load_dotenv()
    api_key = ""
    for name in API_KEY_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            api_key = value
            break
    # 没配 key 就自动降级为 MockLLM，保证链路随时能跑
    use_mock = (not api_key) if mock is None else mock
    return Config(
        db_path=Path(db_path) if db_path else ROOT / "data" / "ecom.db",
        metadata_path=ROOT / "data" / "metadata.json",
        base_url=os.environ.get("SQLAGENT_BASE_URL", DEFAULT_BASE_URL).strip(),
        model=os.environ.get("SQLAGENT_MODEL", DEFAULT_MODEL).strip(),
        api_key=api_key,
        mock=use_mock,
        clarify=os.environ.get("SQLAGENT_CLARIFY", "1") not in ("0", "false", "False"),
        max_rounds=max(0, int(os.environ.get("SQLAGENT_MAX_ROUNDS", "2"))),
        # 推理模型会先消耗大量 token 在 reasoning_content 上，512/1024 很容易被吃光导致 content 为空
        max_tokens=max(256, int(os.environ.get("SQLAGENT_MAX_TOKENS", "4096"))),
        price_in_per_m=float(os.environ.get("SQLAGENT_PRICE_IN", "2.0")),
        price_out_per_m=float(os.environ.get("SQLAGENT_PRICE_OUT", "8.0")),
    )
