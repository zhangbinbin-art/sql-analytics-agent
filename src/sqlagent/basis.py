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

    for table in _tables_in(sql, catalog):
        # 营收列
        if table.revenue_column and table.revenue_column.lower() in low:
            excluded = ""
            if table.excluded_revenue_columns:
                present = [c for c in table.excluded_revenue_columns if c.lower() in low]
                if present:
                    excluded = "（另引用：" + "、".join(present) + "）"
                else:
                    excluded = "（不含 " + "、".join(table.excluded_revenue_columns) + "）"
            pieces.append(f"营收列={table.revenue_column}{excluded}")

        # 状态口径
        if table.status_field and table.status_field.lower() in low:
            used = [v for v in (*table.status_included, *table.excluded_status)
                    if v.lower() in low]
            if used:
                pieces.append(f"状态={'/'.join(used)}")
            else:
                pieces.append(f"状态=按 {table.status_field} 过滤")

        # 归期字段与时间范围
        if table.time_field and table.time_field.lower() in low:
            literals = re.findall(r"'(\d{4}-\d{2}-\d{2})'", sql)
            if len(literals) >= 2:
                pieces.append(f"归期={table.time_field}（{literals[0]} ~ {literals[1]}，左闭右开）")
            elif literals:
                pieces.append(f"归期={table.time_field}（{literals[0]}）")
            else:
                pieces.append(f"归期={table.time_field}")

        # 订单数分母
        if table.granularity == "item" and table.grain_key:
            if re.search(rf"count\s*\(\s*distinct\s+{re.escape(table.grain_key.lower())}", low):
                pieces.append(f"订单数=去重 {table.grain_key}")
            elif re.search(r"count\s*\(\s*\*\s*\)", low):
                pieces.append("订单数=COUNT(*)（明细行数，非订单数）")
        elif table.granularity == "order" and table.grain_key:
            if re.search(rf"count\s*\(\s*distinct\s+{re.escape(table.grain_key.lower())}", low):
                pieces.append(f"订单数=去重 {table.grain_key}")
        break  # 只描述主表，避免多表 join 时堆砌

    return "口径：" + "；".join(pieces) if pieces else ""
