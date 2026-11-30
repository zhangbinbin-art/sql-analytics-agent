# -*- coding: utf-8 -*-
"""提示词组装。

顺序很重要：角色 → 可用表 DDL → 指标口径 → 取值提示 → 示例 → 问题。
DDL 只放召回到的表，全库塞进去模型会 join 一堆不相关的表。
"""

from __future__ import annotations

from pathlib import Path

from .retrieve import Retrieval
from .schema import Catalog

ROOT = Path(__file__).resolve().parents[2]


def load_system_prompt() -> str:
    path = ROOT / "prompts" / "system_prompt.txt"
    if not path.exists():
        raise FileNotFoundError(f"缺少系统提示词：{path}")
    return path.read_text(encoding="utf-8").strip()


def build_user_prompt(question: str, retrieval: Retrieval, catalog: Catalog,
                      tables: list[str] | None = None,
                      include_rules: bool = True,
                      history: list[dict] | None = None) -> str:
    parts: list[str] = [f"【数据库】{catalog.database}"]

    names = tables if tables is not None else (retrieval.names() or list(catalog.tables))
    parts.append("【可用表】\n" + catalog.ddl(names))

    if include_rules and catalog.rules:
        parts.append("【全局口径规则（优先级最高，必须遵守）】\n"
                     + "\n".join(f"- {rule}" for rule in catalog.rules))

    # 已经人工确认过口径的库：把关键约束显式拼进提示词，不依赖模型自己读规则
    if getattr(catalog, "confirmed", False):
        lines = []
        for table in catalog.tables.values():
            if not table.revenue_column:
                continue
            forbidden = [c for c in table.excluded_revenue_columns if c != table.revenue_column]
            line = f"- 销售额必须用 SUM({table.revenue_column})"
            if forbidden:
                line += f"；禁止对 {'、'.join(forbidden)} 求和"
            lines.append(line)
            counted = [*table.status_included, *table.status_of("单列")]
            if table.status_field and counted:
                values = "、".join(f"'{v}'" for v in counted)
                lines.append(f"- 状态过滤必须写成 {table.status_field} IN ({values})；"
                             "禁止只写 NOT IN ('已取消') 这类排除式条件")
            if table.grain_key:
                lines.append(f"- 订单数必须用 COUNT(DISTINCT {table.grain_key})")
            break
        if lines:
            parts.append("【口径硬约束（已人工确认，违反即判错）】\n" + "\n".join(lines))

    hit_metrics = [m for m in catalog.metrics if m.name in retrieval.metrics]
    if hit_metrics:
        lines = [f"- {m.name}：{m.definition}" for m in hit_metrics]
        ambiguous = [m.name for m in hit_metrics if m.ambiguous]
        if ambiguous:
            lines.append(f"- 注意：{', '.join(ambiguous)} 存在多种口径，若问题未明确请先澄清。")
        parts.append("【指标口径】\n" + "\n".join(lines))

    if retrieval.matched_values:
        tips = [
            f"- 「{value}」在 {table}.{column} 中的取值为 `{value}`"
            for table, column, value in retrieval.matched_values
        ]
        parts.append("【取值提示】\n" + "\n".join(tips))

    shots = catalog.few_shot_for(question, limit=1)
    if shots:
        block = "\n\n".join(f"-- 问题：{s['question']}\n{s['sql']}" for s in shots)
        parts.append("【示例】\n" + block)

    # 两个易错模式的 few-shot（模型对规则文字不敏感，示例更有效）
    extra = []
    if any(w in question for w in ("多少条", "多少行", "条数", "明细数", "记录数")):
        extra.append("-- 问「多少条明细」：SELECT COUNT(*) AS 明细条数 FROM 表 WHERE <时间/业务过滤>\n"
                     "   （不要用 COUNT(DISTINCT 去重键)，那是「多少单」）")
    if any(w in question for w in ("退货率", "退款率", "取消率")):
        extra.append("-- 问「退货率/退款率/取消率」：\n"
                     "   SELECT ROUND(COUNT(DISTINCT CASE WHEN 状态='已退货' THEN 去重键 END)*100.0\n"
                     "               / COUNT(DISTINCT 去重键), 2) FROM 表")
    if extra:
        parts.append("【示例】\n" + "\n".join(extra))

    if history:
        lines = []
        for index, turn in enumerate(history[-3:], 1):
            lines.append(f"{index}. 问：{turn.get('question', '')}")
            if turn.get("sql"):
                lines.append(f"   SQL：{turn['sql']}")
        parts.append(
            "【对话历史】\n" + "\n".join(lines) +
            "\n如果当前问题是对上一轮的追问（例如「那去年呢」「按站点再拆一下」「只看美国站」），"
            "请在上一轮 SQL 的基础上调整，不要重新挑不相关的表。"
        )

    parts.append(
        "【输出约束】\n"
        "1. SELECT 的列必须与问题所问的指标一一对应，禁止附加任何辅助列"
        "（例如 gmv_2025、增长金额、site_id、币种、笔数），即使你觉得它们有用。\n"
        "2. 比率类指标输出百分比数值并保留 2 位（54.08 表示 54.08%），金额保留 2 位小数。\n"
        "3. 时间维度的月份用两位字符串（如 '01'）或整数均可，但同一列内保持一致。"
    )

    parts.append(
        "【问题】" + question + "\n\n"
        "先判断：回答这个问题所需的信息是否都在上面的表里。如果涉及表中不存在的概念"
        "（例如广告花费、营销 ROI、库存、采购成本、利润），不要用别的指标替代，"
        "只输出一行 `NOT_SUPPORTED: 缺少<缺失的字段>`。\n"
        "如果信息齐全，只输出 SQL，用 ```sql 代码块包裹，不要解释、不要输出其他段落。"
        "拿到执行结果后，系统会再让你补五段式结论。"
    )
    return "\n\n".join(parts)


def build_repair_prompt(question: str, prev_sql: str, feedback: str,
                        catalog: Catalog, tables: list[str]) -> str:
    """自修复用的提示词：原问题 + 上一版 SQL + 结构化错误反馈 + 同样的表结构。

    带上上一版 SQL 是关键——不带的话模型会从头写，容易换个姿势犯同样的错。
    """
    return "\n\n".join([
        f"【数据库】{catalog.database}",
        "【可用表】\n" + catalog.ddl(tables),
        "【原问题】" + question,
        "【上一版 SQL】\n```sql\n" + prev_sql.strip() + "\n```",
        "【错误与修正要求】\n" + feedback,
        "请输出修正后的完整 SQL，用 ```sql 代码块包裹，不要解释。",
    ])


SUMMARY_PROMPT = (
    "你是数据分析师。根据用户问题和查询结果，用一到两句话给出结论，"
    "必须引用结果中的具体数字，不要复述 SQL，不要编造结果里没有的信息。"
    "如果结果为空，直接说明没有查到数据。"
)


def build_summary_prompt(question: str, columns: list[str], rows: list[tuple]) -> str:
    preview = "\n".join(
        f"{dict(zip(columns, row))}" for row in rows[:20]
    )
    return (
        f"【问题】{question}\n"
        f"【列名】{columns}\n"
        f"【结果（最多 20 行）】\n{preview}\n\n"
        "请给出结论。"
    )
