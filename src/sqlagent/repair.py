# -*- coding: utf-8 -*-
"""把校验/执行错误翻译成「模型能直接照着改」的指令。

只说「SQL 错了」模型会原地重犯。有效的反馈必须包含三样东西：
出错的具体原因、这张表真实的字段清单、以及这个方言的写法约束。
"""

from __future__ import annotations

from .schema import Catalog


def build_feedback(code: str, message: str, catalog: Catalog, tables: list[str]) -> str:
    lines = [f"上一版 SQL 执行失败（错误码 {code}）：{message}"]

    if code == "E2":
        lines.append("下面是这些表真实存在的字段，请只使用其中列出过的表和列：")
        for name in tables:
            table = catalog.tables.get(name)
            if table:
                lines.append(f"- {name}: {', '.join(c.name for c in table.columns)}")
    elif code == "E1":
        lines.append(
            "SQLite 方言约束：不支持 ILIKE / DATE_TRUNC / TOP / EXTRACT。"
            "模糊匹配用 LOWER(x) LIKE '%关键词%'，日期用 strftime() 或 substr()，"
            "取前 N 行用 LIMIT N。"
        )
    elif code == "E3":
        lines.append(
            "这是运行期错误，常见原因是列名歧义（多表关联时没加表别名）、除零、类型不匹配。"
            "请给每个字段都加上表别名前缀。"
        )
    elif code == "E4":
        lines.append(
            "查询返回 0 行。请依次复核：日期是否落在 2025-01-01 ~ 2026-11-27；"
            "站点枚举是否 US/DE/JP/UK/FR；订单状态是否 paid/shipped/delivered/cancelled/refunded；"
            "过滤条件是否过严（例如同时限定了互相矛盾的渠道和站点，或把百分比和整数混用）。"
        )

    lines.append("只修正语法、字段名、别名、方言这类实现问题，不要改变用户原始的业务意图。")
    return "\n".join(lines)
