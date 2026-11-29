# -*- coding: utf-8 -*-
"""按结果形态推荐图表。

规则很短，但比"让模型挑个图"可靠：形态是数据决定的，不是语义决定的。
只做三种图——折线（时间）、条形（分类排名）、饼图（占比），多一种都是负担。
"""

from __future__ import annotations

import re

_MONTH_RE = re.compile(r"^\d{4}-\d{2}$|^\d{4}-\d{2}-\d{2}$|^\d{2}$")
_TIME_NAME_HINTS = ("date", "ym", "month", "日期", "月份", "年")


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def recommend(columns: list[str], rows: list[tuple]) -> dict | None:
    """返回 {type, x, y, points}；判断不了就返回 None，宁可不画也不乱画。"""
    if not rows or len(columns) < 2:
        return None

    numeric = [i for i in range(len(columns))
               if all(_is_number(row[i]) and row[i] is not None for row in rows)]
    if len(numeric) != 1:
        return None

    y = numeric[0]
    x = 0 if y != 0 else 1
    labels = [row[x] for row in rows]
    name = columns[y].lower()
    x_name = columns[x].lower()

    is_time = (any(hint in x_name for hint in _TIME_NAME_HINTS)
               or all(isinstance(v, str) and _MONTH_RE.match(v.strip()) for v in labels))
    looks_ratio = any(k in name for k in ("pct", "rate", "share", "占比", "率", "比"))

    if is_time:
        kind = "line"
    elif looks_ratio and len(rows) <= 8:
        kind = "pie"
    else:
        kind = "bar"

    points = [{"label": str(row[x]), "value": row[y]} for row in rows[:24]]
    return {
        "type": kind,
        "x": columns[x],
        "y": columns[y],
        "points": points,
        "truncated": len(rows) > 24,
    }
