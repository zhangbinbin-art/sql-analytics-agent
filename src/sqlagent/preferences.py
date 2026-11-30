# -*- coding: utf-8 -*-
"""口径偏好：用户在页面上「用这个 / 一句话纠正」的选择，存成覆盖项。

不改 metadata 文件，而是在加载 catalog 时把覆盖项应用上去——
这样既持久化，又不会因为并发写文件把配置写坏。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = ROOT / "data" / "preferences.json"


def _load() -> dict:
    if not STORE.exists():
        return {"preferences": {}}
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"preferences": {}}
    data.setdefault("preferences", {})
    return data


def get(source: str) -> dict:
    return _load()["preferences"].get(source, {})


def set_preference(source: str, key: str, value) -> None:
    data = _load()
    entry = data["preferences"].setdefault(source, {})
    entry[key] = value
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def clear(source: str) -> None:
    data = _load()
    data["preferences"].pop(source, None)
    STORE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def apply_to_catalog(catalog, source: str):
    """把覆盖项应用到 catalog 的表声明上（表是 frozen dataclass，用 replace 复制）。"""
    pref = get(source)
    if not pref:
        return catalog
    revenue = pref.get("revenue_column")
    excluded_cols = pref.get("excluded_revenue_columns")
    included = pref.get("status_included")
    excluded = pref.get("status_excluded")
    time_field = pref.get("time_field")
    if not any((revenue, excluded_cols, included, excluded, time_field)):
        return catalog

    tables = {}
    for name, table in catalog.tables.items():
        changes = {}
        if revenue and revenue != table.revenue_column:
            changes["revenue_column"] = revenue
            old = table.revenue_column
            extra = [c for c in table.excluded_revenue_columns if c not in (revenue, old)]
            if old and old != revenue:
                extra.append(old)
            changes["excluded_revenue_columns"] = tuple(extra)
        if time_field:
            changes["time_field"] = time_field
        if excluded_cols is not None:
            changes["excluded_revenue_columns"] = tuple(excluded_cols)
        if included is not None or excluded is not None:
            values = dict(table.status_values) if table.status_values else {}
            if included is not None:
                values["计入销售"] = tuple(included)
            if excluded is not None:
                values["排除"] = tuple(excluded)
            changes["status_values"] = tuple((k, tuple(v)) for k, v in values.items())
        tables[name] = replace(table, **changes) if changes else table

    return replace(catalog, tables=tables)
