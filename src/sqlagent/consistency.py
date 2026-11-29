# -*- coding: utf-8 -*-
"""口径自检：SQL 生成之后、执行之前，用规则核对它有没有踩已知的口径坑。

和 validate.py 的分工：
- validate 管「能不能跑、危不危险」
- 这里管「跑出来是不是同一个口径」

为什么必须做：同一个问题分两次问，模型可能一次用 order_amount、一次用 pay_amount，
或者一次 status<>'cancelled'、一次 status='paid'。两次都"能跑"，
但数字对不上，用户会以为是数据错了。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .schema import Catalog

SALES_KEYWORDS = ("gmv", "销售额", "成交额", "营业额", "营收", "销售", "客单价", "人均消费", "arpu")
SALES_METRIC_KEYWORDS = ("客单价", "人均消费", "arpu", "aov")


@dataclass(frozen=True)
class CheckIssue:
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


def _is_sales_question(question: str) -> bool:
    q = question.lower()
    return any(word in q for word in SALES_KEYWORDS)


def check(sql: str, question: str, catalog: Catalog) -> list[CheckIssue]:
    lowered = sql.lower()
    issues: list[CheckIssue] = []
    sales = _is_sales_question(question)

    # ---- 1. 状态条件：销售额不能用 status = 'paid'，必须是 <> 'cancelled' ----
    if sales and "fact_order" in lowered:
        if re.search(r"status\s*=\s*'paid'", lowered) or re.search(r"status\s+in\s*\([^)]*'paid'", lowered):
            issues.append(CheckIssue(
                "C1",
                "销售额口径应使用 status <> 'cancelled'（paid 与 refunded 都算销售），"
                "不要用 status = 'paid' 或 status IN (...)。"))
        elif "status" not in lowered:
            issues.append(CheckIssue(
                "C2",
                "销售类查询缺少状态过滤，默认口径是 status <> 'cancelled'。"))

    # ---- 2. 金额列：销售额一律用 order_amount，不许换成 pay_amount ----
    if sales:
        if re.search(r"sum\s*\(\s*(o\.)?pay_amount", lowered):
            issues.append(CheckIssue(
                "C3",
                "销售额一律用 order_amount（商品实付、不含运费）；"
                "禁止用 pay_amount 代替——它含运费，且只统计成功支付。"))
        if re.search(r"sum\s*\(\s*(o\.)?shipping_fee", lowered):
            issues.append(CheckIssue(
                "C4",
                "销售额不含运费，不能把 shipping_fee 加进 GMV。"))

    # ---- 3. 订单数：明细表是一单多行，必须 count(distinct order_id) ----
    if re.search(r"count\s*\(\s*\*\s*\)", lowered) and "fact_order_item" in lowered:
        issues.append(CheckIssue(
            "C5",
            "连接明细表时 count(*) 会把一单多行重复计数，订单数请用 count(distinct order_id)。"))

    # ---- 4. 客单价 vs 人均消费不能混 ----
    if any(word in question.lower() for word in SALES_METRIC_KEYWORDS):
        divides_customer = re.search(r"/\s*count\s*\(\s*distinct\s+[a-z_]*customer_id", lowered)
        divides_order = re.search(r"/\s*count\s*\(\s*distinct\s+[a-z_]*order_id", lowered)
        if "人均" in question or "arpu" in question.lower():
            if divides_order:
                issues.append(CheckIssue(
                    "C6", "人均消费（ARPU）的分母是下单客户数，不是订单数。"))
        elif "客单价" in question:
            if divides_customer:
                issues.append(CheckIssue(
                    "C7", "客单价的分母是订单数，不是客户数（那是人均消费）。"))

    # ---- 6. 时间范围：月份边界要用左闭右开 ----
    for literal in re.findall(r"<=\s*'(\d{4}-\d{2}-\d{2})'", sql):
        try:
            day = date.fromisoformat(literal)
        except ValueError:
            continue
        month_end = (day + timedelta(days=1)).day == 1        # 该日是否为当月最后一天
        if month_end and re.search(r">=\s*'\d{4}-\d{2}-\d{2}'", sql):
            issues.append(CheckIssue(
                "C9",
                f"时间范围请用左闭右开：>= 起始日 AND < 次月 1 日；"
                f"不要写 <= '{literal}'，带时间戳的列会漏掉当天数据。"))
            break

    # ---- 5. 退款率口径：金额口径时分子必须是退款金额 ----
    if "退款率" in question and "金额" in question:
        if "refund_amount" not in lowered:
            issues.append(CheckIssue(
                "C8", "按金额口径的退款率，分子必须是 sum(refund_amount)，不能用笔数。"))

    return issues


def feedback(issues: list[CheckIssue]) -> str:
    lines = ["生成的 SQL 通过了语法与安全校验，但口径自检发现问题："]
    lines += [f"- {issue}" for issue in issues]
    lines.append("请只修正口径（金额列、状态条件、去重方式），不要改变用户的业务意图。")
    return "\n".join(lines)
