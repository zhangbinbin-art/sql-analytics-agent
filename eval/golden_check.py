# -*- coding: utf-8 -*-
"""评测前置：先在数据库上单跑 golden SQL，把「基准本身有问题」的用例挑出来。

背景：调模型调半天，最后发现是标准答案 SQL 自己被 join 放大了 —— 这类问题
必须在评分之前暴露，否则会把基准错误算到模型头上。
"""

from __future__ import annotations

import re


def _norm(rows):
    out = []
    for row in rows:
        out.append(tuple(round(v, 4) if isinstance(v, float) else v for v in row))
    return sorted(out, key=lambda r: tuple(str(x) for x in r))


def verify(conn, cases: list[dict]) -> dict[str, str]:
    """返回 {用例 id: 存疑原因}；没有 golden_sql 的用例跳过。"""
    suspect: dict[str, str] = {}
    for case in cases:
        sql = case.get("golden_sql")
        if not sql:
            continue
        cid = case.get("id", "")
        try:
            rows = [tuple(r) for r in conn.execute(sql).fetchall()]
        except Exception as exc:                      # 语法/表名错，或执行超时
            suspect[cid] = f"golden 执行失败：{str(exc)[:60]}"
            continue

        if case.get("judge", "rows") != "rows":
            continue

        expected = [tuple(r) for r in (case.get("expected_rows") or [])]
        if not expected:
            continue
        if len(rows) != len(expected):
            suspect[cid] = f"golden 返回 {len(rows)} 行，预期 {len(expected)} 行"
            continue
        if _norm(rows) != _norm(expected):
            # 再做一次宽松比对：数值差在 0.01 以内视为舍入
            try:
                same = all(
                    abs(float(a) - float(b)) <= 0.011
                    for ra, rb in zip(_norm(rows), _norm(expected))
                    for a, b in zip(ra, rb)
                )
            except (TypeError, ValueError):
                same = False
            if not same:
                suspect[cid] = "golden 结果与预期数值不一致（可能被 join 放大或口径不同）"
    return suspect
