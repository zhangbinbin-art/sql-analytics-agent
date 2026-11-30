# -*- coding: utf-8 -*-
"""从数据本身反推字段语义：找恒等式，而不是猜列名。

能验证出来的关系（逐行成立才采用）：
  - 实付金额 = 商品金额 + 运费 − 优惠金额
  - 金额 = 数量 × 单价
  - 间夜数 = 离店日期 − 入住日期

有了恒等式，"哪列是净额、哪列是毛额"就不再是猜，而是可验证的结论。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

TOLERANCE = 0.02


@dataclass
class Identity:
    text: str                 # 人话描述
    left: str                 # 左边列名
    terms: list[tuple[float, str]]   # (系数, 列名)
    rows: int = 0
    holds: bool = False

    def to_dict(self) -> dict:
        return {"text": self.text, "left": self.left, "holds": self.holds, "rows": self.rows}


def _numeric_columns(conn, table: str, columns: list[dict]) -> list[str]:
    return [c["name"] for c in columns
            if (c.get("type") or "").upper() in ("INTEGER", "REAL", "NUMERIC")]


def _holds(conn, table: str, left: str, terms: list[tuple[float, str]]) -> tuple[bool, int]:
    expr = " + ".join(f"({coef} * COALESCE(\"{col}\", 0))" for coef, col in terms)
    sql = (f'SELECT COUNT(*) FROM "{table}" WHERE ABS(COALESCE("{left}", 0) - ({expr})) > ?')
    try:
        bad = conn.execute(sql, (TOLERANCE,)).fetchone()[0]
        total = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    except sqlite3.Error:
        return False, 0
    return bad == 0 and total > 0, total


def find_identities(conn, table: str, columns: list[dict]) -> list[Identity]:
    """在数值列里搜索「一个列 = 其它列线性组合」的恒等式。"""
    numeric = _numeric_columns(conn, table, columns)
    found: list[Identity] = []

    # 1) 加法恒等式：A = B + C（或 A = B + C − D）
    from itertools import permutations

    for left in numeric:
        others = [c for c in numeric if c != left]
        hit = None
        for b, c in permutations(others, 2):
            terms = [(1.0, b), (1.0, c)]
            ok, rows = _holds(conn, table, left, terms)
            if ok:
                hit = Identity(f"{left} = {b} + {c}", left, terms, rows, True)
                break
        if hit is None:
            for b, c in permutations(others, 2):
                terms = [(1.0, b), (-1.0, c)]
                ok, rows = _holds(conn, table, left, terms)
                if ok:
                    hit = Identity(f"{left} = {b} − {c}", left, terms, rows, True)
                    break
        if hit is None:
            for b, c, d in permutations(others, 3):
                terms = [(1.0, b), (1.0, c), (-1.0, d)]
                ok, rows = _holds(conn, table, left, terms)
                if ok:
                    hit = Identity(f"{left} = {b} + {c} − {d}", left, terms, rows, True)
                    break
        if hit:
            found.append(hit)

    # 2) 乘法恒等式：A = B × C（金额 = 数量 × 单价）
    for left in numeric:
        others = [c for c in numeric if c != left]
        for i, b in enumerate(others):
            for c in others[i + 1:]:
                expr = f'COALESCE("{b}",0) * COALESCE("{c}",0)'
                sql = (f'SELECT COUNT(*) FROM "{table}" '
                       f'WHERE ABS(COALESCE("{left}",0) - ({expr})) > ?')
                try:
                    bad = conn.execute(sql, (TOLERANCE,)).fetchone()[0]
                    total = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                except sqlite3.Error:
                    continue
                if bad == 0 and total > 0:
                    found.append(Identity(f"{left} = {b} × {c}", left,
                                          [(1.0, f"{b}*{c}")], total, True))

    # 去重：同一个左列只保留最短的解释
    best: dict[str, Identity] = {}
    for item in found:
        current = best.get(item.left)
        if current is None or len(item.terms) < len(current.terms):
            best[item.left] = item
    return list(best.values())


def net_evidence(conn, table: str, columns: list[dict], revenue: str) -> str:
    """给营收列找一条数据证据；找不到就返回空串。"""
    for identity in find_identities(conn, table, columns):
        if identity.left == revenue and identity.holds:
            return f"{identity.text}（{identity.rows} 行全部成立）"
    return ""
