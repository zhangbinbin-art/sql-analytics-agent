# -*- coding: utf-8 -*-
"""从数据本身反推字段语义：找恒等式，而不是猜列名。

只枚举有业务意义的组合（不做全排列）：
  - 净额 = 毛额 + 费用 − 折扣（例：实付 = 商品 + 运费 − 优惠）
  - 毛额 = 净额 − 费用 + 折扣
  - 金额 = 数量 × 单价

候选列超过 8 个时截断；整体限时 200ms，超时直接放弃，不阻塞上传。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

TOLERANCE = 0.02
MAX_CANDIDATES = 8
TIME_BUDGET_S = 0.2

INCOME_WORDS = ("商品金额", "房费", "金额", "营收", "收入", "销售额", "gmv",
                "amount", "revenue", "total")
FEE_WORDS = ("运费", "服务费", "成本", "手续费", "税", "shipping", "fee", "cost", "tax")
DISCOUNT_WORDS = ("优惠", "折扣", "减免", "discount", "rebate")
PRICE_WORDS = ("单价", "价格", "price", "unit_price")
QTY_WORDS = ("数量", "件数", "间夜", "销量", "qty", "quantity", "nights")


@dataclass
class Identity:
    text: str
    left: str
    terms: list[tuple[float, str]]
    rows: int = 0
    holds: bool = False

    def to_dict(self) -> dict:
        return {"text": self.text, "left": self.left, "holds": self.holds, "rows": self.rows}


def _numeric_columns(columns: list[dict]) -> list[str]:
    return [c["name"] for c in columns
            if (c.get("type") or "").upper() in ("INTEGER", "REAL", "NUMERIC")]


def _hit(name: str, words: tuple[str, ...]) -> bool:
    low = name.lower()
    return any(w in low for w in words)


def classify(names: list[str]) -> dict[str, list[str]]:
    """按业务语义给数值列分类。"""
    income = [c for c in names if _hit(c, INCOME_WORDS) and not _hit(c, PRICE_WORDS)]
    price = [c for c in names if _hit(c, PRICE_WORDS)]
    fee = [c for c in names if _hit(c, FEE_WORDS)]
    discount = [c for c in names if _hit(c, DISCOUNT_WORDS)]
    quantity = [c for c in names if _hit(c, QTY_WORDS)]
    used = set(income) | set(price) | set(fee) | set(discount) | set(quantity)
    return {"income": income, "price": price, "fee": fee,
            "discount": discount, "quantity": quantity,
            "other": [c for c in names if c not in used]}


def _prune(names: list[str], groups: dict[str, list[str]]) -> list[str]:
    """候选超过上限时按「收入 > 费用 > 折扣 > 单价 > 数量 > 其它」截断。"""
    if len(names) <= MAX_CANDIDATES:
        return names
    ordered: list[str] = []
    for key in ("income", "fee", "discount", "price", "quantity", "other"):
        for col in groups.get(key, []):
            if col in names and col not in ordered:
                ordered.append(col)
    return ordered[:MAX_CANDIDATES]


class _Probe:
    """带时间预算的恒等式验证器：超时就停止，不再发查询。"""

    def __init__(self, conn, table: str):
        self.conn = conn
        self.table = table
        self.deadline = time.monotonic() + TIME_BUDGET_S

    def expired(self) -> bool:
        return time.monotonic() > self.deadline

    def holds(self, left: str, terms: list[tuple[float, str]]) -> tuple[bool, int]:
        if self.expired():
            return False, 0
        expr = " + ".join(f"({coef} * COALESCE(\"{col}\", 0))" for coef, col in terms)
        try:
            bad = self.conn.execute(
                f'SELECT COUNT(*) FROM "{self.table}" '
                f'WHERE ABS(COALESCE("{left}", 0) - ({expr})) > ?', (TOLERANCE,)).fetchone()[0]
            total = self.conn.execute(f'SELECT COUNT(*) FROM "{self.table}"').fetchone()[0]
        except sqlite3.Error:
            return False, 0
        return bad == 0 and total > 0, total


def find_identities(conn, table: str, columns: list[dict]) -> list[Identity]:
    """在收入列与费用/折扣列之间找恒等式；找不到返回空列表。"""
    numeric = _numeric_columns(columns)
    if len(numeric) < 2:
        return []

    groups = classify(numeric)
    candidates = _prune(numeric, groups)
    groups = classify(candidates)
    probe = _Probe(conn, table)

    income = groups["income"]
    fees = groups["fee"]
    discounts = groups["discount"]
    found: dict[str, Identity] = {}

    def record(left: str, text: str, terms: list[tuple[float, str]]) -> None:
        # 左边不能出现在右边，否则是恒真式（运费 = 优惠 + 运费 − 优惠）
        if any(col == left for _, col in terms):
            return
        ok, rows = probe.holds(left, terms)
        if ok and (left not in found or len(terms) < len(found[left].terms)):
            found[left] = Identity(text, left, terms, rows, True)

    for left in candidates:
        if probe.expired():
            break
        others_income = [c for c in income if c != left]
        # 净额 = 毛额 + 费用 − 折扣
        for inc in others_income:
            for fee in fees:
                for disc in discounts:
                    record(left, f"{left} = {inc} + {fee} − {disc}",
                           [(1.0, inc), (1.0, fee), (-1.0, disc)])
            for fee in fees:
                record(left, f"{left} = {inc} + {fee}", [(1.0, inc), (1.0, fee)])
            for disc in discounts:
                record(left, f"{left} = {inc} − {disc}", [(1.0, inc), (-1.0, disc)])
        # 两个费用相加（极少见，但成本+运费这类存在）
        if len(fees) >= 2:
            for i, f1 in enumerate(fees):
                for f2 in fees[i + 1:]:
                    record(left, f"{left} = {f1} + {f2}", [(1.0, f1), (1.0, f2)])

    # 乘法：金额 = 数量 × 单价
    for left in groups["income"] or candidates:
        if probe.expired():
            break
        for qty in groups["quantity"]:
            for price in groups["price"]:
                if probe.expired():
                    break
                expr = f'COALESCE("{qty}",0) * COALESCE("{price}",0)'
                try:
                    bad = probe.conn.execute(
                        f'SELECT COUNT(*) FROM "{probe.table}" '
                        f'WHERE ABS(COALESCE("{left}",0) - ({expr})) > ?',
                        (TOLERANCE,)).fetchone()[0]
                    total = probe.conn.execute(
                        f'SELECT COUNT(*) FROM "{probe.table}"').fetchone()[0]
                except sqlite3.Error:
                    continue
                if bad == 0 and total > 0:
                    found.setdefault(left, Identity(
                        f"{left} = {qty} × {price}", left,
                        [(1.0, f"{qty}*{price}")], total, True))

    return list(found.values())


def net_evidence(conn, table: str, columns: list[dict], revenue: str) -> str:
    """给营收列找一条数据证据；找不到就返回空串。"""
    for identity in find_identities(conn, table, columns):
        if identity.left == revenue and identity.holds:
            return f"{identity.text}（{identity.rows} 行全部成立）"
    return ""
