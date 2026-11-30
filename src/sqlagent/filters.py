# -*- coding: utf-8 -*-
"""会话级筛选条件：识别本轮条件、继承上一轮、处理覆盖与清除。

继承的是**筛选条件**（维度/时间），不是口径偏好（口径偏好是整库级的，另存）。
"""

from __future__ import annotations

import re

CLEAR_WORDS = ("全部", "所有", "不限", "换一个", "任何")
TIME_CLEAR_WORDS = ("全部时间", "不限时间", "所有时间", "全年份")

CN_DIGITS = {"一": "1", "二": "2", "三": "3", "四": "4"}


def _quarter(match) -> str:
    return f"{match.group(1)}年Q{CN_DIGITS.get(match.group(2), match.group(2))}"


TIME_PATTERNS = [
    (re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月"), lambda m: f"{m.group(1)}年{int(m.group(2))}月"),
    (re.compile(r"(\d{4})\s*年\s*[Qq]\s*([1-4])"), lambda m: f"{m.group(1)}年Q{m.group(2)}"),
    (re.compile(r"(\d{4})\s*年\s*第\s*([一二三四1-4])\s*季度"), _quarter),
    (re.compile(r"(\d{4})\s*年上半年"), lambda m: f"{m.group(1)}年上半年"),
    (re.compile(r"(\d{4})\s*年下半年"), lambda m: f"{m.group(1)}年下半年"),
    (re.compile(r"(\d{4})\s*年"), lambda m: f"{m.group(1)}年"),
    (re.compile(r"(最近\s*\d+\s*天)"), lambda m: m.group(1)),
    (re.compile(r"(本月|上月|本季度|上季度|今年|去年)"), lambda m: m.group(1)),
]

DATE_LIKE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")
NUMERIC_LIKE = re.compile(r"^[¥$€£]?[\d,]+(\.\d+)?%?$")


def _extract_time(question: str) -> str:
    for pattern, render in TIME_PATTERNS:
        match = pattern.search(question)
        if match:
            return render(match)
    return ""


def _skippable(value: str) -> bool:
    """日期、纯数字、ID 类值不当筛选条件。"""
    if DATE_LIKE.match(value) or NUMERIC_LIKE.match(value):
        return True
    return len(value) < 2


def extract(question: str, catalog, value_index: dict) -> dict:
    """从问题里识别本轮筛选条件。"""
    lowered = (question or "").lower()
    dimensions: dict[str, str] = {}

    # value_index 结构：{表名: {列名: {值...}}}
    for table_name, columns in (value_index or {}).items():
        table = catalog.tables.get(table_name)
        if table is None:
            continue
        for col, values in (columns or {}).items():
            if col in (table.time_field, table.grain_key, table.status_field):
                continue
            for value in values:
                if not isinstance(value, str) or _skippable(value):
                    continue
                if value.lower() in lowered:
                    dimensions.setdefault(col, value)
                    break

    clear: list[str] = []
    if any(w in question for w in CLEAR_WORDS):
        mentioned = [c for c in dimensions]
        if mentioned:
            clear = mentioned
            for col in mentioned:
                dimensions.pop(col, None)
        else:
            clear = ["*"]

    time_range = "" if any(w in question for w in TIME_CLEAR_WORDS) else _extract_time(question)
    time_clear = any(w in question for w in TIME_CLEAR_WORDS)

    return {"dimensions": dimensions, "time": time_range,
            "clear": clear, "time_clear": time_clear}


def merge(previous: dict | None, current: dict) -> dict:
    """合并上一轮与本轮：本轮显式提到就覆盖，未提到则继承，"全部/不限"清除。"""
    previous = previous or {}
    had_previous = bool(previous.get("dimensions") or previous.get("time"))
    prev_dims = dict(previous.get("dimensions") or {})
    prev_time = previous.get("time") or ""

    inherited: list[str] = []
    overridden: list[str] = []
    cleared: list[str] = []

    dims = dict(prev_dims)
    current_dims = dict(current.get("dimensions") or {})
    for col, value in current_dims.items():
        if col in dims and dims[col] != value:
            overridden.append(f"{col}={dims[col]} → {value}")
        dims[col] = value

    # 上一轮有、本轮没提 → 沿用；要写进回显
    if had_previous:
        for col, value in prev_dims.items():
            if col not in current_dims:
                inherited.append(f"{col}={value}")

    for col in (current.get("clear") or []):
        if col == "*":
            for name in list(dims):
                dims.pop(name, None)
                cleared.append(name)
            inherited = []
            continue
        if col in dims:
            dims.pop(col, None)
            cleared.append(col)
            inherited = [x for x in inherited if not x.startswith(f"{col}=")]

    if current.get("time_clear"):
        if prev_time:
            cleared.append("时间")
        time_range = ""
    elif current.get("time"):
        if prev_time and prev_time != current["time"]:
            overridden.append(f"时间={prev_time} → {current['time']}")
        elif not prev_time and had_previous:
            inherited.append(f"时间={current['time']}")
        time_range = current["time"]
    else:
        time_range = prev_time
        if prev_time:
            inherited.append(f"时间={prev_time}")

    return {"dimensions": dims, "time": time_range,
            "inherited": inherited, "overridden": overridden, "cleared": cleared}


def describe(merged: dict) -> str:
    """拼成给用户看的一行。"""
    parts = []
    dims = merged.get("dimensions") or {}
    if dims:
        parts.append("；".join(f"{k}={v}" for k, v in dims.items()))
    if merged.get("time"):
        parts.append(f"时间={merged['time']}")
    return "，".join(parts)


def basis_note(merged: dict) -> str:
    """口径回显里的继承说明。"""
    notes = []
    inherited = [x for x in (merged.get("inherited") or []) if x not in (merged.get("overridden") or [])]
    if inherited:
        notes.append("继承自上一轮：" + "、".join(inherited))
    if merged.get("overridden"):
        notes.append("本轮覆盖：" + "、".join(merged["overridden"]))
    if merged.get("cleared"):
        notes.append("已清除：" + "、".join(merged["cleared"]))
    return "；".join(notes)
