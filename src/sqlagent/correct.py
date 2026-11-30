# -*- coding: utf-8 -*-
"""一句话纠正口径：把用户的口头修正解析成字段变更，不需要改代码。

支持的说法：
  - 「用商品金额」/「按实付金额算」        → 换营收列
  - 「不含运费」/「排除运费」             → 加进不计入营收
  - 「算上退款」/「包含退款」             → 已退款从单列并入计入销售
  - 「不算退款」/「排除退款」             → 已退款从计入销售移入排除
  - 「按入住日期归期」/「按下单日期」      → 换归期字段
"""

from __future__ import annotations

import re

REVENUE_HINTS = ("用", "按", "改成", "换成")
EXCLUDE_WORDS = ("不含", "排除", "不算", "别算", "不要算")
INCLUDE_WORDS = ("算上", "包含", "计入", "也算")


def parse_correction(text: str, fields: dict, columns: list[str]) -> tuple[dict, list[str]]:
    """返回 (字段更新, 人话说明)；解析不出任何修改时更新为空。"""
    text = (text or "").strip()
    updates: dict = {}
    notes: list[str] = []
    if not text:
        return updates, notes

    lowered = text.lower()
    name_map = {c.lower(): c for c in columns}

    # 1) 营收列
    if any(word in text for word in REVENUE_HINTS):
        for lowered_col, col in name_map.items():
            if lowered_col and lowered_col in lowered:
                if any(w in lowered_col for w in ("金额", "额", "费", "收入")):
                    updates["revenue_column"] = col
                    excluded = [c for c in (fields.get("excluded_revenue_columns") or [])
                                if c not in (col, fields.get("revenue_column"))]
                    old = fields.get("revenue_column")
                    if old and old != col:
                        excluded.append(old)
                    updates["excluded_revenue_columns"] = excluded
                    notes.append(f"营收列改为 {col}")
                    break

    # 2) 排除某列（如不含运费）
    if any(word in text for word in EXCLUDE_WORDS):
        for lowered_col, col in name_map.items():
            if lowered_col and lowered_col in lowered and col != updates.get("revenue_column"):
                excluded = list(updates.get("excluded_revenue_columns")
                                or fields.get("excluded_revenue_columns") or [])
                if col not in excluded:
                    excluded.append(col)
                updates["excluded_revenue_columns"] = excluded
                notes.append(f"{col} 不计入销售额")

    # 3) 退款状态
    if "退款" in text:
        status = dict(fields.get("status_values") or {})
        counted = list(status.get("计入销售") or [])
        separate = list(status.get("单列") or [])
        excluded = list(status.get("排除") or [])
        if any(word in text for word in INCLUDE_WORDS):
            if "已退款" in separate:
                separate.remove("已退款")
            if "已退款" not in counted:
                counted.append("已退款")
            if "已退款" in excluded:
                excluded.remove("已退款")
            notes.append("已退款计入销售额")
        elif any(word in text for word in EXCLUDE_WORDS):
            if "已退款" in counted:
                counted.remove("已退款")
            if "已退款" in separate:
                separate.remove("已退款")
            if "已退款" not in excluded:
                excluded.append("已退款")
            notes.append("已退款不计入销售额")
        status.update({"计入销售": counted, "排除": excluded, "单列": separate})
        updates["status_values"] = status

    # 4) 归期字段
    if "归期" in text or "按" in text:
        for lowered_col, col in name_map.items():
            if lowered_col and lowered_col in lowered and any(
                    w in lowered_col for w in ("日期", "date", "时间")):
                updates["time_field"] = col
                notes.append(f"归期改为 {col}")
                break

    return updates, notes
