# -*- coding: utf-8 -*-
"""只读执行沙箱：只读连接 + 查询超时 + 行数上限。

三件事都必须在执行层做死，不能指望模型「自觉」：
1. mode=ro + PRAGMA query_only  —— 物理上写不了
2. progress_handler 超时中断    —— 跑不完的查询必须能被砍掉
3. fetchmany 截断               —— 防止一把拉回百万行把内存打爆
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    row_count: int
    truncated: bool
    elapsed_ms: float


def connect_ro(db_path: Path) -> sqlite3.Connection:
    """打开只读连接。URI 用正斜杠，兼容中文路径。"""
    path = Path(db_path).as_posix()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.execute("PRAGMA query_only = ON")
    return conn


def run(conn: sqlite3.Connection, sql: str,
        max_rows: int = 100, timeout_s: float = 8.0) -> QueryResult:
    deadline = time.monotonic() + timeout_s

    def _guard() -> int:
        # 回调返回非 0 会中断当前语句
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_guard, 10_000)
    started = time.perf_counter()
    cursor = None
    try:
        cursor = conn.execute(sql)
        columns = [d[0] for d in cursor.description] if cursor.description else []
        rows = cursor.fetchmany(max_rows + 1)      # 多取一行用来判断是否被截断
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
    finally:
        if cursor is not None:
            cursor.close()
        conn.set_progress_handler(None, 0)
    return QueryResult(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
    )
