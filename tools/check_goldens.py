#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验评测集：每条 golden SQL 都必须能执行且返回非空结果。

CI 和本地都能跑，不需要 API Key。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "ecom.db"


def main() -> int:
    if not DB.exists():
        print(f"缺少数据库 {DB}，先运行 python data/build_db.py --force")
        return 1

    conn = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    total = bad = empty = 0
    try:
        for path in (ROOT / "eval").glob("questions_*.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                total += 1
                try:
                    rows = conn.execute(item["golden_sql"]).fetchall()
                except sqlite3.Error as exc:
                    bad += 1
                    print(f"[FAIL] {item['id']}: {exc}")
                    continue
                if not rows:
                    empty += 1
                    print(f"[EMPTY] {item['id']}")
    finally:
        conn.close()

    print(f"golden SQL 共 {total} 条，执行失败 {bad}，空结果 {empty}")
    return 1 if (bad or empty) else 0


if __name__ == "__main__":
    sys.exit(main())
