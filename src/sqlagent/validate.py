# -*- coding: utf-8 -*-
"""SQL 静态校验。

核心技巧：用数据库自己的解析器做校验——`EXPLAIN <sql>` 只编译不执行，
一次就能验出语法错误、表不存在、列不存在，比正则靠谱一个数量级。

校验只管「能不能跑、危不危险」，不管「算得对不对」。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

# 字符串字面量：扫关键字前要先把它们抹掉，否则 SELECT 'delete from x' 会被误杀
_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:\"\"|[^\"])*\"", re.S)

# 语句级黑名单（用 \b 保证是关键字而不是字段名的一部分）
FORBIDDEN_PATTERNS = [
    (r"\binsert\s+into\b", "insert"),
    (r"\bupdate\b", "update"),
    (r"\bdelete\s+from\b", "delete"),
    (r"\bdrop\s+(table|view|index)\b", "drop"),
    (r"\balter\s+table\b", "alter"),
    (r"\bcreate\s+(table|view|index)\b", "create"),
    (r"\battach\s+database\b", "attach"),
    (r"\bdetach\s+database\b", "detach"),
    (r"\bpragma\b", "pragma"),
    (r"\bvacuum\b", "vacuum"),
    (r"\breindex\b", "reindex"),
    (r"\breplace\s+into\b", "replace"),
    (r"\btrigger\b", "trigger"),
]


@dataclass(frozen=True)
class Issue:
    code: str        # E1 语法/安全  E2 表或列不存在  E3 运行时
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


def _strip_sql(sql: str) -> str:
    s = sql.strip()
    # 去掉结尾的分号，但保留正文里的分号用于判断多语句
    while s.endswith(";"):
        s = s[:-1].strip()
    return s


def _strip_leading_comments(sql: str) -> str:
    """去掉开头的 SQL 注释。

    模型很爱在 SQL 前面写一行 `-- 说明`，这是合法写法，不该被当成非法语句；
    但注释后面必须还是 SELECT/WITH，所以只剥离开头连续的注释。
    """
    s = sql.strip()
    while s:
        if s.startswith("--"):
            newline = s.find("\n")
            s = "" if newline == -1 else s[newline + 1:].lstrip()
        elif s.startswith("/*"):
            end = s.find("*/")
            s = "" if end == -1 else s[end + 2:].lstrip()
        else:
            break
    return s


def validate(sql: str, conn: sqlite3.Connection) -> Issue | None:
    if not sql or not sql.strip():
        return Issue("E1", "SQL 为空")

    body = _strip_leading_comments(_strip_sql(sql))
    if not body:
        return Issue("E1", "SQL 为空（只有注释）")

    # 抹掉字符串字面量后再做文本检查：避免把字符串里的 `;` 或关键字当成真语法
    scan = _LITERAL.sub("''", body).lower()

    # 1) 单语句
    if ";" in scan:
        return Issue("E1", "只允许单条语句，检测到多个分号")

    # 2) 只允许 SELECT / WITH
    first = re.split(r"\s+", scan, maxsplit=1)[0]
    if first not in ("select", "with"):
        return Issue("E1", f"只允许 SELECT / WITH 查询，收到的是 `{first}`")

    # 3) 危险关键字
    for pattern, name in FORBIDDEN_PATTERNS:
        if re.search(pattern, scan):
            return Issue("E1", f"包含被禁止的语句或关键字：{name}")

    # 4) 交给数据库编译（不执行），一次验出语法 + 表 + 列
    try:
        conn.execute("EXPLAIN " + body)
    except sqlite3.Error as exc:
        msg = str(exc)
        if "no such table" in msg or "no such column" in msg:
            return Issue("E2", msg)
        return Issue("E1", msg)

    return None
