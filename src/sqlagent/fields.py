# -*- coding: utf-8 -*-
"""字段语义词典：把「列名 → 角色」的人工绑定记下来，下次同名列自动复用。

角色：revenue（营收）/ status（状态）/ time（归期）/ grain（去重键）/ exclude（不计营收）
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = ROOT / "data" / "field_dictionary.json"


def _load() -> dict:
    if not STORE.exists():
        return {"fields": {}}
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"fields": {}}
    data.setdefault("fields", {})
    return data


def lookup(column: str) -> str | None:
    return _load()["fields"].get(column.strip().lower())


def remember(column: str, role: str) -> None:
    data = _load()
    data["fields"][column.strip().lower()] = role
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def remember_fields(fields: dict) -> None:
    """把一次确认结果里的列语义写进词典。"""
    if fields.get("revenue_column"):
        remember(fields["revenue_column"], "revenue")
    for col in fields.get("excluded_revenue_columns") or []:
        remember(col, "exclude")
    if fields.get("status_column"):
        remember(fields["status_column"], "status")
    if fields.get("time_field"):
        remember(fields["time_field"], "time")
    if fields.get("grain_key"):
        remember(fields["grain_key"], "grain")


def all_fields() -> dict:
    return _load()["fields"]
