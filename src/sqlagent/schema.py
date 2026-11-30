# -*- coding: utf-8 -*-
"""元数据加载：表/列注释、同义词、指标口径、few-shot。

DDL 渲染只渲染「本次召回到的表」，这是控制 prompt 体积和精度的关键——
把整个库塞进去，模型会去 join 一堆不相关的表。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    comment: str


@dataclass(frozen=True)
class Table:
    name: str
    comment: str
    synonyms: tuple[str, ...]
    related: tuple[str, ...]
    columns: tuple[Column, ...]
    # ---- 表粒度与口径声明（P0-1）----
    granularity: str = ""            # order = 一单一行；item = 一单多行明细
    grain_key: str = ""              # 去重列，如 订单号 / order_id
    status_field: str = ""           # 状态列名
    status_values: tuple = ()        # ((语义, (值...)), ...)
    time_field: str = ""             # 归期日期列
    revenue_column: str = ""         # 销售额基准列
    excluded_revenue_columns: tuple = ()   # 不计入营收的列

    def status_of(self, kind: str) -> tuple[str, ...]:
        for label, values in self.status_values:
            if label == kind:
                return tuple(values)
        return ()

    @property
    def excluded_status(self) -> tuple[str, ...]:
        return self.status_of("排除")

    @property
    def status_included(self) -> tuple[str, ...]:
        return self.status_of("计入销售")

    @property
    def doc_text(self) -> str:
        """用于检索打分的文本：表名 + 注释 + 同义词 + 全部列名与注释。"""
        parts = [self.name, self.comment, *self.synonyms]
        parts += [c.name for c in self.columns]
        parts += [c.comment for c in self.columns]
        return " ".join(parts)


@dataclass(frozen=True)
class Metric:
    name: str
    definition: str
    aliases: tuple[str, ...]
    ambiguous: bool
    tables: tuple[str, ...] = ()


@dataclass
class Catalog:
    database: str
    tables: dict[str, Table]
    metrics: list[Metric] = field(default_factory=list)
    few_shots: list[dict] = field(default_factory=list)
    rules: tuple[str, ...] = ()
    # 口径自检配置（每个库自己的列语义，不能跨库套用）
    checks: dict = field(default_factory=dict)
    data_start: str = ""
    data_end: str = ""
    confirmed: bool = False

    def ddl(self, names: list[str] | tuple[str, ...]) -> str:
        """把指定表渲染成带中文注释的伪 DDL。"""
        blocks: list[str] = []
        for name in names:
            table = self.tables.get(name)
            if table is None:
                continue
            meta_lines = []
            if table.granularity == "item":
                meta_lines.append(
                    f"-- 粒度：明细表（一单多行），订单数必须 COUNT(DISTINCT {table.grain_key})，禁止 COUNT(*)")
            elif table.granularity == "order":
                meta_lines.append("-- 粒度：一单一行")
            if table.status_field and table.status_values:
                enum = "；".join(f"{label}={list(values)}" for label, values in table.status_values)
                meta_lines.append(f"-- 状态口径：{enum}")
            if table.time_field:
                meta_lines.append(f"-- 归期字段：{table.time_field}（左闭右开）")
            if table.revenue_column:
                excl = f"；不计入营收：{list(table.excluded_revenue_columns)}" if table.excluded_revenue_columns else ""
                meta_lines.append(f"-- 营收列：{table.revenue_column}{excl}")
            lines = [f"-- {table.comment}", *meta_lines, f"CREATE TABLE {name} ("]
            for col in table.columns:
                note = f"  -- {col.comment}" if col.comment else ""
                lines.append(f"    {col.name} {col.type},{note}")
            lines.append(");")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def match_metrics(self, question: str) -> list[Metric]:
        q = question.lower()
        return [m for m in self.metrics if any(a.lower() in q for a in m.aliases)]

    def few_shot_for(self, question: str, limit: int = 1) -> list[dict]:
        """按问题形态挑示例：比率类 / 排名类 / 其余按 join 类。"""
        q = question.lower()
        if any(k in q for k in ("率", "占比", "比例")):
            want = "ratio"
        elif any(k in q for k in ("前", "top", "最高", "最多", "排行")):
            want = "rank"
        else:
            want = "join"
        picked = [f for f in self.few_shots if f.get("type") == want]
        if not picked:
            picked = self.few_shots
        return picked[:limit]


def load_catalog(path: Path) -> Catalog:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    tables: dict[str, Table] = {}
    for name, t in raw.get("tables", {}).items():
        columns = tuple(
            Column(c["name"], c.get("type", ""), c.get("comment", ""))
            for c in t.get("columns", [])
        )
        status_values = tuple(
            (label, tuple(values)) for label, values in (t.get("status_values") or {}).items()
        )
        tables[name] = Table(
            name=name,
            comment=t.get("comment", ""),
            synonyms=tuple(t.get("synonyms", [])),
            related=tuple(t.get("related", [])),
            columns=columns,
            granularity=t.get("granularity", ""),
            grain_key=t.get("grain_key", ""),
            status_field=t.get("status_field", ""),
            status_values=status_values,
            time_field=t.get("time_field", ""),
            revenue_column=t.get("revenue_column", ""),
            excluded_revenue_columns=tuple(t.get("excluded_revenue_columns", [])),
        )
    metrics = [
        Metric(
            name=m["name"],
            definition=m.get("definition", ""),
            aliases=tuple(m.get("aliases", [])),
            ambiguous=bool(m.get("ambiguous", False)),
            tables=tuple(m.get("tables", [])),
        )
        for m in raw.get("metrics", [])
    ]
    return Catalog(
        database=raw.get("database", ""),
        tables=tables,
        metrics=metrics,
        few_shots=raw.get("few_shots", []),
        rules=tuple(raw.get("rules", [])),
        checks=raw.get("checks", {}),
        data_start=raw.get("data_start", ""),
        data_end=raw.get("data_end", ""),
        confirmed=bool(raw.get("confirmed", False)),
    )
