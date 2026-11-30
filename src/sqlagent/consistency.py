# -*- coding: utf-8 -*-
"""口径自检：SQL 生成之后、执行之前，用规则核对它有没有踩已知的口径坑。

和 validate.py 的分工：
- validate 管「能不能跑、危不危险」
- 这里管「跑出来是不是同一个口径」

**规则来自 metadata 的 `checks`，不是写死的**——不同库的金额列语义可能相反
（电商库 GMV 用 order_amount，网店库 GMV 用 pay_amount），写死就会把对的判成错的。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .schema import Catalog

SALES_KEYWORDS = ("gmv", "销售额", "成交额", "营业额", "营收", "收入", "销售",
                   "客单价", "人均消费", "arpu", "房费", "进账")
# 折扣率场景本来就该用优惠前金额，不能按「销售额」口径拦
DISCOUNT_KEYWORDS = ("折扣率", "折扣力度", "优惠率", "折扣比例", "让利")


@dataclass(frozen=True)
class CheckIssue:
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


def _is_sales_question(question: str) -> bool:
    q = question.lower()
    return any(word in q for word in SALES_KEYWORDS)


def check(sql: str, question: str, catalog: Catalog,
          known_values: dict | None = None) -> list[CheckIssue]:
    config = getattr(catalog, "checks", {}) or {}
    sales_column = config.get("sales_amount_column")
    forbidden = tuple(config.get("forbidden_sales_columns") or ())
    order_table = config.get("order_table", "fact_order")
    status_filter = config.get("status_filter", "status <> 'cancelled'")
    status_column = config.get("status_column", "status")

    lowered = sql.lower()
    issues: list[CheckIssue] = []
    sales = _is_sales_question(question)

    # ---- 表级声明（P0-1）：粒度、状态、归期、营收列 ----
    tables = [tb for name, tb in catalog.tables.items() if name.lower() in lowered]
    metric_q = sales or any(k in question for k in (
        "订单数", "单量", "销量", "件数", "间夜", "占比", "客单价", "平均", "预订数",
        "率", "比例"))
    status_breakdown = ("状态" in question and any(k in question for k in ("各", "分布", "分别", "拆分")))
    table_has_status = any(tb.status_field for tb in tables)
    table_has_revenue = any(tb.revenue_column for tb in tables)

    for tb in tables:
        # C13：明细粒度表统计订单数，禁止 COUNT(*)
        # 问「多少条明细/多少行」时 COUNT(*) 才是对的，不要强制去重
        row_q = bool(re.search(r"(多少条|多少行|条数|明细数|记录数)", question))
        if tb.granularity == "item" and tb.grain_key and metric_q and not row_q:
            if re.search(r"count\s*\(\s*\*\s*\)", lowered):
                grain = tb.grain_key.lower()
                if not re.search(rf"count\s*\(\s*distinct\s+{re.escape(grain)}\b", lowered):
                    issues.append(CheckIssue(
                        "C13", f"{tb.name} 是明细表（一单多行），订单数必须用 "
                               f"COUNT(DISTINCT {tb.grain_key})，不能用 COUNT(*)。"))

        # C15：聚合类问题必须有状态过滤，且过滤值来自声明的枚举
        if tb.status_field and sales and not status_breakdown:
            if tb.status_field.lower() not in lowered:
                issues.append(CheckIssue(
                    "C2", f"销售额查询缺少状态过滤：应带上 {tb.status_field} 条件"
                           f"（计入销售={list(tb.status_included)}；排除={list(tb.excluded_status)}）。"))

        # C14：销售额不得引用声明为「不计入营收」的列
        if tb.revenue_column and sales:
            for col in tb.excluded_revenue_columns:
                pattern = rf"sum\s*\(\s*(?:[a-z_\u4e00-\u9fff]+\s*\.\s*)?{re.escape(col.lower())}\b"
                if re.search(pattern, lowered):
                    issues.append(CheckIssue(
                        "C3", f"销售额必须用 {tb.revenue_column}；{col} 不计入营收。"))
                    break

    # ---- 1/2. 状态条件：销售类必须排除取消单 ----
    if sales and order_table.lower() in lowered:
        if re.search(r"status\s*=\s*'paid'", lowered) or re.search(r"status\s+in\s*\([^)]*'paid'", lowered):
            issues.append(CheckIssue(
                "C1", f"销售额口径应使用 {status_filter}（paid 与 refunded 都算销售），"
                      f"不要用 status = 'paid' 或 status IN (...)。"))
        elif not table_has_status and status_column.lower() not in lowered:
            issues.append(CheckIssue(
                "C2", f"销售类查询缺少状态过滤，默认口径是 {status_filter}。"))

    # ---- 3. 金额列：由 metadata 指定，禁止用别的列冒充 ----
    # 折扣率问题例外：算折扣率本来就该用优惠前金额 amount
    discount_question = any(word in question for word in DISCOUNT_KEYWORDS)
    if sales and sales_column and not discount_question and not table_has_revenue:
        for column in forbidden:
            pattern = rf"sum\s*\(\s*(?:[a-z_]+\.)?{re.escape(column)}\b"
            if re.search(pattern, lowered):
                issues.append(CheckIssue(
                    "C3", f"销售额一律用 {sales_column}；禁止用 {column} 代替（口径不同）。"))

    # ---- 4. 订单数：明细表一单多行 ----
    if re.search(r"count\s*\(\s*\*\s*\)", lowered) and re.search(r"明细|order_item", lowered):
        issues.append(CheckIssue(
            "C5", "连接明细表时 count(*) 会把一单多行重复计数，订单数请用 count(distinct order_id)。"))

    # ---- 5. 客单价 vs 人均消费 ----
    if "人均" in question or "arpu" in question.lower():
        if re.search(r"/\s*count\s*\(\s*distinct\s+[a-z_]*order_id", lowered):
            issues.append(CheckIssue("C6", "人均消费（ARPU）的分母是下单客户数，不是订单数。"))
    elif "客单价" in question:
        if re.search(r"/\s*count\s*\(\s*distinct\s+[a-z_]*user_id", lowered) or \
           re.search(r"/\s*count\s*\(\s*distinct\s+[a-z_]*customer_id", lowered):
            issues.append(CheckIssue("C7", "客单价的分母是订单数，不是客户数（那是人均消费）。"))

    # ---- 5b. 行放大：join 明细/退款表后直接汇总订单金额，一单多行会翻倍 ----
    joins_detail = re.search(r"\b(refunds|fact_refund|order_item|fact_order_item)\b", lowered)
    joins_order = re.search(r"\b(orders|fact_order|fact_payment)\b", lowered)
    sums_order_amount = re.search(
        r"sum\s*\(\s*(?:[a-z_]+\s*\.\s*)?(pay_amount|order_amount)\b", lowered)
    if joins_detail and joins_order and sums_order_amount and re.search(r"\bjoin\b", lowered):
        issues.append(CheckIssue(
            "C10",
            "明细表/退款表与订单表关联时，订单级金额必须先在子查询里按 order_id 聚合去重再汇总，"
            "否则一单多行会把金额重复累加。"))

    # ---- 6a. 已确认口径的硬校验（C17/C18）----
    # 计数/条数类问题不是营收聚合；显式问排除状态（如「已退货的金额」）也不按营收口径卡
    count_q = bool(re.search(r"(多少条|多少单|多少笔|几条|条数|明细数|行数)", question))
    asks_excluded = any(v in question for tb in tables for v in tb.excluded_status)
    if getattr(catalog, "confirmed", False) and sales and not count_q and not asks_excluded:
        for tb in tables:
            if not tb.revenue_column:
                continue
            # 问题明确指定税基（含税/不含税）且表里有对应列时，不强制用默认营收列
            tax_hint = ("不含税" if "不含税" in question else
                        ("含税" if "含税" in question else ""))
            if tax_hint and any(tax_hint in c.name for c in tb.columns):
                continue
            # C17：销售额必须对声明的营收列求和
            rev = rf'["\[]?{re.escape(tb.revenue_column.lower())}["\]]?'
            if not re.search(rf"sum\s*\(\s*(?:[a-z_\u4e00-\u9fff]+\s*\.\s*)?{rev}", lowered):
                issues.append(CheckIssue(
                    "C17", f"销售额必须用 SUM({tb.revenue_column})，"
                           f"当前 SQL 没有对 {tb.revenue_column} 求和。"))
            # C18：状态过滤必须显式列出计入销售的状态
            counted = [*tb.status_included, *tb.status_of("单列")]
            if tb.status_field and counted:
                field = tb.status_field.lower()
                if field in lowered:
                    field_pat = rf'["\[]?{re.escape(field)}["\]]?'
                    has_in = re.search(rf"{field_pat}\s+in\s*\(", lowered)
                    # 只有一个计入状态时，等号写法与 IN 等价
                    single_eq = (len(counted) == 1 and re.search(
                        rf"{field_pat}\s*=\s*'{re.escape(counted[0].lower())}'", lowered))
                    missing = [v for v in counted if v.lower() not in lowered]
                    if not (has_in or single_eq) or (has_in and missing):
                        issues.append(CheckIssue(
                            "C18", f"状态过滤必须写成 {tb.status_field} IN "
                                   f"({', '.join(repr(v) for v in counted)})；"
                                   f"禁止只写 NOT IN / <> 这类排除式条件"
                                   + (f"（缺少 {missing}）" if missing else "") + "。"))
            break

    # ---- 6. 退款率按金额口径时，分子必须是退款金额 ----
    if "退款率" in question and "金额" in question and "refund_amount" not in lowered:
        issues.append(CheckIssue("C8", "按金额口径的退款率，分子必须是 sum(refund_amount)，不能用笔数。"))

    # ---- 6f. 退款率：分母必须含全部有效订单，不能只统计某一种状态（C20）----
    if any(w in question for w in ("退款率", "退货率", "取消率", "退款订单数", "退货订单数")):
        for tb in tables:
            if not tb.status_field:
                continue
            field = re.escape(tb.status_field)
            # 只看 FROM 之后的过滤条件，避免把 SELECT 里的 CASE WHEN 当成过滤
            tail = sql[sql.lower().find(" from "):] if " from " in sql.lower() else sql
            eq_values = re.findall(rf"{field}\s*=\s*'([^']+)'", tail)
            counted = {v for v in (*tb.status_included, *tb.status_of("单列"))}
            # 只统计了某一种"非退款"状态 → 分母被缩小，退款率必然失真
            if eq_values and len(set(eq_values)) == 1 and eq_values[0] not in tb.status_of("单列"):
                issues.append(CheckIssue(
                    "C20", f"退款率的分母应包含全部有效订单（{'、'.join(sorted(counted)) or '全部'}），"
                           f"不能只统计「{eq_values[0]}」。"))
            break

    # ---- 6h. 状态过滤不能反转：等于/不含 的写法和声明枚举对不上（C22）----
    for tb in tables:
        if not tb.status_field:
            continue
        field = rf'["\[]?{re.escape(tb.status_field)}["\]]?'
        counted = {v for v in (*tb.status_included, *tb.status_of("单列"))}
        excluded_set = {v for v in tb.excluded_status}
        eq_values = re.findall(rf"{field}\s*=\s*'([^']+)'", sql)
        # 问题本身就在问这个状态（如「已退货的金额」）→ 合法，不算写反
        inverted = [v for v in eq_values
                    if v in excluded_set and v not in counted and v not in question]
        if inverted:
            issues.append(CheckIssue(
                "C22", f"状态过滤写反了：SQL 只统计「{inverted[0]}」（这是排除项），"
                       f"应写成 {tb.status_field} IN ({', '.join(repr(v) for v in sorted(counted))})。"))
        not_in = re.search(rf"{field}\s+not\s+in\s*\(([^)]*)\)", sql, re.IGNORECASE)
        if not_in and counted:
            values = set(re.findall(r"'([^']*)'", not_in.group(1)))
            if not values & counted:
                issues.append(CheckIssue(
                    "C22", f"状态过滤反转：NOT IN 里没有任何计入销售的状态"
                           f"（{'、'.join(sorted(counted))}），统计不到有效订单。"))

    # ---- 6g. 值必须真实存在：SQL 里的状态/维度字面量要在数据里（C21）----
    if known_values:
        for tb in tables:
            for col in tb.columns:
                allowed = known_values.get((tb.name, col.name))
                if not allowed or len(allowed) > 60:
                    continue
                name = re.escape(col.name)
                for pattern in (rf"{name}\s*(?:not\s+)?(?:in|IN)\s*\(([^)]*)\)",
                                rf"{name}\s*(?:=|<>|!=)\s*'([^']*)'"):
                    for match in re.finditer(pattern, sql):
                        literals = re.findall(r"'([^']*)'", match.group(0))
                        missing = [v for v in literals if v not in allowed]
                        if missing:
                            sample = "、".join(list(allowed)[:5])
                            issues.append(CheckIssue(
                                "C21", f"值不在数据里：{'、'.join(repr(v) for v in missing)} "
                                       f"不是 {tb.name}.{col.name} 的取值（已知：{sample}…）。"))
                            break

    # ---- 6e. 退款率：分子分母必须同一时间口径（C19）----
    if any(w in question for w in ("退款率", "退货率", "取消率", "作废率")):
        preferred = (config.get("refund_rate_time_field") or "").lower()
        refund_time = re.search(r"refund_at\s*(?:>=|<=|<|>)", lowered)
        order_time = re.search(r"order_date\s*(?:>=|<=|<|>)", lowered)
        if preferred == "order_date" and refund_time:
            issues.append(CheckIssue(
                "C19", "退款率要按订单归期：分子分母都用 order_date，"
                       "不要拿 refund_at 去配 order_date（时间口径错位会让比率失真）。"))
        elif preferred == "refund_at" and order_time:
            issues.append(CheckIssue(
                "C19", "退款率要按退款发生归期：分子分母都用 refund_at，不要用 order_date。"))
        elif refund_time and order_time and not preferred:
            issues.append(CheckIssue(
                "C19", "退款率的分子分母必须同一时间口径：不能一个用 refund_at、一个用 order_date。"))

    # ---- 6c. 汇率：折算用订单上的冗余汇率，不要 join 汇率表重算 ----
    if (re.search(r"\bdim_fx_rate\b", lowered)
            and re.search(r"\b(fact_order|orders)\b", lowered)
            and re.search(r"sum\s*\(", lowered)):
        issues.append(CheckIssue(
            "C12", "金额折算请直接用订单上的 fx_rate_to_usd；"
                   "不要 join dim_fx_rate 重算，两者数值可能不一致。"))

    # ---- 6b. 履约时长：必须是 签收-下单，不能用 ship→delivered 的 delivery_days ----
    keywords = tuple(config.get("fulfillment_keywords") or ())
    forbidden_cols = tuple(config.get("fulfillment_forbidden") or ())
    if keywords and any(word in question for word in keywords):
        for column in forbidden_cols:
            if re.search(rf"\b{re.escape(column)}\b", lowered):
                expr = config.get("fulfillment_expression", "delivered_at - order_date")
                issues.append(CheckIssue(
                    "C11", f"履约时长必须按 {expr} 计算（签收减下单），"
                           f"不要用 {column}（那是发货到签收）。"))
                break

    # ---- 6d. 时间归属：日期过滤必须用声明的 time_field，不能拿别的日期列替代 ----
    time_question = any(k in question for k in ("年", "月", "季度", "上半年", "全年", "季"))
    used_dates = [c.split(".")[-1] for c in re.findall(
        r"([a-z_\u4e00-\u9fff][\w\u4e00-\u9fff]*)\s*(?:>=|<=|<|>|=)\s*'\d{4}-\d{2}-\d{2}'",
        lowered)]
    for tb in tables:
        if not tb.time_field or not time_question or not used_dates:
            continue
        declared = tb.time_field.lower()
        if declared in used_dates:
            continue                      # 已经用正确字段做过滤
        for col in used_dates:
            if col and col != declared and any(k in col for k in ("date", "日期", "time", "时间", "_at")):
                issues.append(CheckIssue(
                    "C16", f"时间归属应以 {tb.time_field} 为准，不要用 {col} 做日期过滤。"))
                break

    # ---- 7. 时间范围：月份边界要左闭右开 ----
    for literal in re.findall(r"<=\s*'(\d{4}-\d{2}-\d{2})'", sql):
        try:
            day = date.fromisoformat(literal)
        except ValueError:
            continue
        if (day + timedelta(days=1)).day == 1 and re.search(r">=\s*'\d{4}-\d{2}-\d{2}'", sql):
            issues.append(CheckIssue(
                "C9", f"时间范围请用左闭右开：>= 起始日 AND < 次月 1 日；"
                      f"不要写 <= '{literal}'，带时间戳的列会漏掉当天数据。"))
            break

    return issues


def feedback(issues: list[CheckIssue]) -> str:
    lines = ["生成的 SQL 通过了语法与安全校验，但口径自检发现问题："]
    lines += [f"- {issue}" for issue in issues]
    lines.append("请只修正口径（金额列、状态条件、去重方式），不要改变用户的业务意图。")
    return "\n".join(lines)
