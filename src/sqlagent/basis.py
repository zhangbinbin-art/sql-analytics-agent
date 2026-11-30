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
        if table.revenue_column and table.revenue_column.lower() in low:
            excluded = ""
            if table.excluded_revenue_columns:
                present = [c for c in table.excluded_revenue_columns if c.lower() in low]
                if present:
                    excluded = "（另引用：" + "、".join(present) + "）"
                else:
                    excluded = "（不含 " + "、".join(table.excluded_revenue_columns) + "）"
            pieces.append(f"{prefix}营收列={table.revenue_column}{excluded}")

        # 状态口径
        if table.status_field and table.status_field.lower() in low:
            # 单列（如已退款）金额也计入销售额，回显要带上
            counted = (*table.status_included, *table.status_of("单列"))
            used = [v for v in (*counted, *table.excluded_status) if v.lower() in low]
            if used:
                pieces.append(f"{prefix}状态={'/'.join(used)}")
            else:
                pieces.append(f"{prefix}状态=按 {table.status_field} 过滤")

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
