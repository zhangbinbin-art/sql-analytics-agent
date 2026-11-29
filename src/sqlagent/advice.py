# -*- coding: utf-8 -*-
"""空结果诊断：不要只说「未找到」，要告诉用户下一步改什么。

全部基于确定性检查，不调模型：
1. SQL 里的日期是否落在数据范围内
2. SQL 里的取值是否真的存在于库中
3. 是否加了状态过滤导致把数据滤没了
4. 兜底：减少一个过滤条件

宁可少给一条建议，也不要给一条错的——错误的诊断比"未找到"更伤人。
"""

from __future__ import annotations

import re

# 支持 2026 / 2026-11 / 2026-11-27 三种粒度
_DATE_LITERAL = re.compile(r"'(\d{4}(?:-\d{2})?(?:-\d{2})?)'")
_QUOTED = re.compile(r"'([^']{2,40})'")


def _data_range(conn, catalog) -> tuple[str, str] | None:
    """取订单日期范围，作为「数据只到这里」的参照。"""
    for table, column in (("fact_order", "order_date"), ("dim_date", "date_key")):
        if table not in catalog.tables:
            continue
        try:
            row = conn.execute(f"SELECT MIN({column}), MAX({column}) FROM {table}").fetchone()
        except Exception:
            continue
        if row and row[0] and row[1]:
            return str(row[0]), str(row[1])
    return None


def diagnose_empty(sql: str, conn, catalog, value_index: dict) -> list[str]:
    tips: list[str] = []
    data_range = _data_range(conn, catalog)
    lowered = sql.lower()

    # 1. 日期越界（按字面量的粒度截断后比较，'2019-03' 也能判）
    dates = _DATE_LITERAL.findall(sql)
    if dates and data_range:
        low, high = data_range
        for literal in dates:
            width = len(literal)
            if literal < low[:width] or literal > high[:width]:
                tips.append(f"条件里的日期 {literal} 超出数据范围（{low} ~ {high}）。")
                break

    # 2. 取值不存在（只看非日期的字面量）
    known = {value for cols in value_index.values()
             for values in cols.values() for value in values}
    for literal in _QUOTED.findall(sql):
        text = literal.strip()
        if _DATE_LITERAL.fullmatch(f"'{text}'") or text.isdigit():
            continue
        if known and text.lower() not in known:
            tips.append(f"「{text}」不是库里存在的取值，检查一下拼写或枚举值。")
            break

    # 3. 状态过滤
    if "status" in lowered:
        tips.append("确认 status 过滤是否过严——把该条件去掉再试，可能数据都在别的状态里。")

    # 4. 兜底
    if not tips:
        if " and " in lowered:
            tips.append("逐个去掉 WHERE 里的条件，定位是哪一条过滤太严。")
        else:
            tips.append("先放宽时间范围或去掉一个筛选条件再试。")

    return tips[:3]
