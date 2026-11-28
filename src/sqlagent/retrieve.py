# -*- coding: utf-8 -*-
"""Schema 检索：把中文问题映射到「该看哪几张表」。

V1 不走向量。理由：全库才 12 张表，塞得下；而真正的瓶颈是「值对不上」
（用户说"美国站"，库里存 `US`），这靠值检索解决，不靠语义相似度。
关键词方案还有个隐性好处：命中了什么词可以打印出来，错了能定位。
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass, field

from .schema import Catalog

MAX_VALUE_CARDINALITY = 200


@dataclass
class Retrieval:
    tables: list[tuple[str, float]] = field(default_factory=list)   # (表名, 得分)
    matched_terms: list[str] = field(default_factory=list)          # 命中的同义词
    matched_values: list[tuple[str, str, str]] = field(default_factory=list)  # (表, 列, 值)
    metrics: list[str] = field(default_factory=list)

    def names(self) -> list[str]:
        return [n for n, _ in self.tables]


def _bigrams(text: str) -> set[str]:
    """中文没有空格，整句匹配一定失败，用相邻二字组合做近似词。"""
    t = re.sub(r"[^\w\u4e00-\u9fff]+", "", text.lower())
    if len(t) <= 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def build_value_index(conn: sqlite3.Connection, catalog: Catalog
                      ) -> dict[str, dict[str, set[str]]]:
    """为低基数的文本列建值索引，用于「问题里提到的值」反查表/列。"""
    index: dict[str, dict[str, set[str]]] = {}
    for table in catalog.tables.values():
        for col in table.columns:
            if "TEXT" not in (col.type or "").upper():
                continue
            try:
                rows = conn.execute(
                    f"SELECT DISTINCT {col.name} FROM {table.name} "
                    f"WHERE {col.name} IS NOT NULL LIMIT {MAX_VALUE_CARDINALITY + 1}"
                ).fetchall()
            except sqlite3.Error:
                continue
            if len(rows) > MAX_VALUE_CARDINALITY:
                continue                                    # 高基数列不建，纯浪费
            values = {str(r[0]).lower() for r in rows if r[0] is not None and len(str(r[0])) >= 2}
            if values:
                index.setdefault(table.name, {})[col.name] = values
    return index


def retrieve(question: str, catalog: Catalog, value_index: dict, top_k: int = 4) -> Retrieval:
    q = question.lower()
    qb = _bigrams(question)
    scores: dict[str, float] = {}
    matched_terms: list[str] = []
    matched_values: list[tuple[str, str, str]] = []

    for name, table in catalog.tables.items():
        doc_bigrams = _bigrams(table.doc_text)
        overlap = len(qb & doc_bigrams) / max(1, len(qb))
        score = 2.0 * overlap

        for syn in table.synonyms:
            if syn.lower() in q:
                score += 3.0
                matched_terms.append(syn)

        # 表名直接出现在问题里
        if name in q:
            score += 2.0

        for col, values in value_index.get(name, {}).items():
            for v in values:
                if v in q:
                    score += 2.5
                    matched_values.append((name, col, v))

        if score > 0:
            scores[name] = score

    # 关联补全：命中了事实表，就把它的维表一起带上，否则模型 join 不上
    for name in list(scores):
        for rel in catalog.tables[name].related:
            scores.setdefault(rel, 0.0)
            scores[rel] += 1.0

    # 指标补全：问题里出现「GMV」「退款率」这类业务词时，它们对应的主表必须进候选，
    # 否则会出现「召回了 dim_site 却没召回 fact_order」这种致命漏召回
    hit_metrics = catalog.match_metrics(question)
    for metric in hit_metrics:
        for index, table_name in enumerate(metric.tables):
            if table_name not in catalog.tables:
                continue
            # 只给主表强加分，附属表（汇率、站点）弱加分，否则会喧宾夺主
            weight = 6.0 if index == 0 else 1.5
            scores[table_name] = scores.get(table_name, 0.0) + weight

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
    return Retrieval(
        tables=ranked,
        matched_terms=sorted(set(matched_terms)),
        matched_values=matched_values,
        metrics=[m.name for m in hit_metrics],
    )
