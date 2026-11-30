# -*- coding: utf-8 -*-
"""口径回显：把「这条 SQL 是按什么口径算的」用确定性的方式提取出来。

不从模型输出里取——模型会自由发挥，这里只从 metadata 声明 + 实际 SQL 推导。
"""

from __future__ import annotations

import re

from .schema import Catalog


def _tables_in(sql: str, catalog: Catalog) -> list:
    low = sql.lower()
    return [t for name, t in catalog.tables.items() if name.lower() in low]


def describe_basis(sql: str | None, catalog: Catalog, question: str = "") -> str:
    """返回一句话口径说明；无表级声明时返回空串。"""
    if not sql:
        return ""
    low = sql.lower()
    pieces: list[str] = []

    tables_in_sql = _tables_in(sql, catalog)
    for table in tables_in_sql:
        prefix = f"{table.name}." if len(tables_in_sql) > 1 else ""

        # 营收列
        if table.revenue_column:
            excluded = ""
            if table.excluded_revenue_columns:
                present = [c for c in table.excluded_revenue_columns if c.lower() in low]
                if present:
                    excluded = "（另引用：" + "、".join(present) + "）"
                else:
                    excluded = "（不含 " + "、".join(table.excluded_revenue_columns) + "）"
            note = "" if table.revenue_column.lower() in low else "（注：SQL 未使用该列）"
            pieces.append(f"{prefix}营收列={table.revenue_column}{excluded}{note}")

        # 状态口径
        if table.status_field and table.status_field.lower() in low:
            counted = (*table.status_included, *table.status_of("单列"))
            excluded_set = tuple(table.excluded_status)
            field = rf'["\[]?{re.escape(table.status_field)}["\]]?'   # 允许带引号
            has_not_in = re.search(rf"{field}\s+not\s+in\s*\(", sql, re.IGNORECASE)
            has_in = re.search(rf"{field}\s+in\s*\(", sql, re.IGNORECASE)
            has_neq = re.search(rf"{field}\s*(?:<>|!=)\s*'", sql)
            eq_values = re.findall(rf"{field}\s*=\s*'([^']+)'", sql)
            if eq_values:
                value = eq_values[0]
                if value in counted:
                    pieces.append(f"{prefix}状态=计入（{value}）")
                elif value in excluded_set:
                    pieces.append(f"{prefix}状态=排除（{value}）⚠ 与口径相反")
                else:
                    pieces.append(f"{prefix}状态={value}")
            elif has_not_in or has_neq:
                values = [v for v in excluded_set if v.lower() in low]
                shown = "、".join(values) if values else "、".join(excluded_set)
                pieces.append(f"{prefix}状态=排除（不等于 {shown}）")
            elif has_in:
                used = [v for v in (*counted, *excluded_set) if v.lower() in low]
                counted_used = [v for v in used if v in counted]
                if counted_used:
                    pieces.append(f"{prefix}状态=计入（{'/'.join(counted_used)}）")
                else:
                    pieces.append(f"{prefix}状态=按 {table.status_field} 过滤")
            else:
                pieces.append(f"{prefix}状态=按 {table.status_field} 过滤")

            # 口径声明与 SQL 不一致时明确提示（防止"卡片配了 A、实际算了 B"）
            single_ok = len(counted) == 1 and eq_values and eq_values[0] in counted
            if counted and not has_not_in and not has_neq and not single_ok:
                if not has_in:
                    pieces.append("⚠ 状态过滤未按口径声明写成 IN (...)")

        # 归期字段与时间范围
        if table.time_field and table.time_field.lower() in low:
            literals = re.findall(r"'(\d{4}-\d{2}-\d{2})'", sql)
            if len(literals) >= 2:
                pieces.append(f"{prefix}归期={table.time_field}（{literals[0]} ~ {literals[1]}，左闭右开）")
            elif literals:
                pieces.append(f"{prefix}归期={table.time_field}（{literals[0]}）")
            else:
                pieces.append(f"{prefix}归期={table.time_field}")

        # 订单数分母
        if table.granularity == "item" and table.grain_key:
            if re.search(rf"count\s*\(\s*distinct\s+{re.escape(table.grain_key.lower())}", low):
                pieces.append(f"{prefix}订单数=去重 {table.grain_key}")
            elif re.search(r"count\s*\(\s*\*\s*\)", low):
                pieces.append("订单数=COUNT(*)（明细行数，非订单数）")
        elif table.granularity == "order" and table.grain_key:
            if re.search(rf"count\s*\(\s*distinct\s+{re.escape(table.grain_key.lower())}", low):
                pieces.append(f"{prefix}订单数=去重 {table.grain_key}")
    # 多表 JOIN 时把所有参与表的过滤/状态/归期都合并展示，同一条只保留一次
    seen: set[str] = set()
    unique = []
    for piece in pieces:
        if piece not in seen:
            seen.add(piece)
            unique.append(piece)
    return "口径：" + "；".join(unique) if unique else ""
