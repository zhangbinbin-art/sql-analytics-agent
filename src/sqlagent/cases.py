# -*- coding: utf-8 -*-
"""案例记忆：把"人工确认过的 问题 → SQL"存起来，下次相似问题直接给模型看。

只把 verified=True 的案例放进提示词——未确认的案例可能本身就是错的，
放进去等于把错误固化。检索用二字组 Jaccard，和语义缓存同一套相似度。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = ROOT / "data" / "qa_cases.json"
MAX_CASES = 2000


def _norm(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", (text or "").lower())


def _bigrams(text: str) -> set[str]:
    t = _norm(text)
    if len(t) <= 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _similarity(a: str, b: str) -> float:
    sa, sb = _bigrams(a), _bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def schema_hash(catalog) -> str:
    """表结构指纹：表名 + 列名 + 类型，结构变了就不复用旧案例。"""
    parts = []
    for name in sorted(catalog.tables):
        table = catalog.tables[name]
        cols = ",".join(f"{c.name}:{c.type}" for c in table.columns)
        parts.append(f"{name}({cols})")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _load() -> list[dict]:
    if not STORE.exists():
        return []
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    return data.get("cases", []) if isinstance(data, dict) else []


def _save(cases: list[dict]) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps({"cases": cases[-MAX_CASES:]}, ensure_ascii=False, indent=2),
                     encoding="utf-8")


def record(source: str, schema: str, question: str, sql: str,
           verified: bool = False) -> dict:
    """记录一条案例；同问题同 SQL 已存在则更新 verified。"""
    cases = _load()
    key = hashlib.sha256(f"{source}|{_norm(question)}|{_norm(sql)}".encode("utf-8")).hexdigest()[:12]
    for case in cases:
        if case.get("id") == key:
            case["verified"] = bool(case.get("verified") or verified)
            case["used"] = case.get("used", 0)
            _save(cases)
            return case
    case = {"id": key, "source": source, "schema": schema, "question": question,
            "sql": sql, "verified": bool(verified), "used": 0,
            "created_at": datetime.now().isoformat(timespec="seconds")}
    cases.append(case)
    _save(cases)
    return case


def mark(case_id: str, verified: bool) -> bool:
    cases = _load()
    for case in cases:
        if case.get("id") == case_id:
            case["verified"] = verified
            _save(cases)
            return True
    return False


def search(question: str, schema: str = "", limit: int = 3,
           min_score: float = 0.2) -> list[dict]:
    """检索相似案例；只返回 verified 且结构指纹一致的。"""
    hits = []
    for case in _load():
        if not case.get("verified"):
            continue
        if schema and case.get("schema") and case["schema"] != schema:
            continue
        score = _similarity(question, case.get("question", ""))
        if score >= min_score:
            hits.append((score, case))
    hits.sort(key=lambda x: -x[0])
    picked = []
    for score, case in hits[:limit]:
        case["used"] = case.get("used", 0) + 1
        picked.append(case)
    if picked:
        cases = _load()
        touched = {c["id"] for c in picked}
        for case in cases:
            if case.get("id") in touched:
                case["used"] = case.get("used", 0) + 1
        _save(cases)
    return picked


def few_shot_block(question: str, schema: str = "", limit: int = 3) -> str:
    """拼成提示词里的【历史案例】块；没有命中返回空串。"""
    cases = search(question, schema, limit=limit)
    if not cases:
        return ""
    lines = ["【历史案例（同类问题的正确写法，优先参考）】"]
    for case in cases:
        lines.append(f"问：{case['question']}")
        lines.append(f"SQL：{case['sql']}")
        lines.append("")
    return "\n".join(lines).strip()


def stats() -> dict:
    cases = _load()
    verified = [c for c in cases if c.get("verified")]
    return {"total": len(cases), "verified": len(verified),
            "used": sum(c.get("used", 0) for c in verified)}
