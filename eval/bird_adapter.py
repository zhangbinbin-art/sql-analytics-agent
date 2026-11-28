#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BIRD-SQL 适配器：把公开数据集接到本 Agent 上，跑官方的执行准确率口径。

**当前状态：代码已就绪，但本机没有 BIRD 数据，因此没有跑出分数。**
请勿在简历/README 里写上未经真实运行的 BIRD 数字。

准备数据（约 1.2 GB）::

    curl -O https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip
    unzip dev.zip -d data/bird
    # 目录结构应为 data/bird/dev/dev.json + data/bird/dev/dev_databases/<db_id>/

运行::

    python eval/bird_adapter.py --dev-dir data/bird/dev --db-id financial --limit 20

它做四件事：
1. 从 BIRD 的 database_description CSV + PRAGMA 生成 metadata.json（表名/列名/注释）
2. 关掉本项目专有的口径规则和澄清（BIRD 的题目自包含，不需要电商口径）
3. 逐题调用 Agent，用官方口径（执行结果集比对）判分
4. 输出 EX，并按「SQL 错误 / 空结果 / 拒答」分类失败原因

已知差异（写报告时要说明）：
- BIRD 每题带 evidence（业务知识），本适配器把 evidence 拼进问题，模拟「有外部知识」的设定
- 只支持 SQLite 方言的库
- 未实现 BIRD 官方的 VES / Soft-F1，只有 EX
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from run_eval import compare_results                     # noqa: E402
from sqlagent.agent import SqlAgent                      # noqa: E402
from sqlagent.config import load_config                  # noqa: E402
from sqlagent.execute import connect_ro, run             # noqa: E402
from sqlagent.retrieve import build_value_index          # noqa: E402
from sqlagent.schema import load_catalog               # noqa: E402


def build_metadata(db_path: Path, description_dir: Path, out_path: Path) -> Path:
    """从 BIRD 的 database_description CSV + PRAGMA 生成 metadata.json。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    comments: dict[str, dict[str, str]] = {}
    try:
        if description_dir.exists():
            for csv_path in description_dir.glob("*.csv"):
                table = csv_path.stem
                mapping: dict[str, str] = {}
                with csv_path.open(encoding="utf-8", errors="ignore", newline="") as fh:
                    for row in csv.DictReader(fh):
                        name = (row.get("original_column_name") or row.get("column_name") or "").strip()
                        desc = (row.get("column_description") or "").strip()
                        if name:
                            mapping[name.lower()] = desc
                comments[table] = mapping

        tables: dict[str, dict] = {}
        for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            columns = []
            for _cid, col, ctype, _n, _d, _pk in conn.execute(f"PRAGMA table_info('{name}')"):
                columns.append({
                    "name": col, "type": ctype,
                    "comment": comments.get(name, {}).get(col.lower(), ""),
                })
            tables[name] = {
                "comment": "",
                "synonyms": [],
                "related": [],
                "columns": columns,
            }
    finally:
        conn.close()

    payload = {"database": db_path.stem, "rules": [], "tables": tables,
               "metrics": [], "few_shots": []}
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="BIRD-SQL 适配器")
    parser.add_argument("--dev-dir", required=True, help="解压后的 dev 目录（含 dev.json）")
    parser.add_argument("--db-id", required=True, help="要跑的数据库 id，例如 financial")
    parser.add_argument("--limit", type=int, default=20, help="最多跑多少题")
    parser.add_argument("--out", default=None, help="报告输出路径")
    args = parser.parse_args()

    dev_dir = Path(args.dev_dir)
    dev_json = dev_dir / "dev.json"
    db_path = dev_dir / "dev_databases" / args.db_id / f"{args.db_id}.sqlite"
    if not dev_json.exists() or not db_path.exists():
        print(f"[error] 找不到 {dev_json} 或 {db_path}")
        print("        请先下载 dev.zip 并解压：https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip")
        return 1

    questions = [q for q in json.loads(dev_json.read_text(encoding="utf-8"))
                 if q.get("db_id") == args.db_id][:args.limit]
    if not questions:
        print(f"[error] dev.json 里没有 db_id = {args.db_id} 的题目")
        return 1

    metadata_path = build_metadata(
        db_path,
        db_path.parent / "database_description",
        ROOT / "eval" / "reports" / f"bird-{args.db_id}-metadata.json")

    base = load_config()
    cfg = replace(base, db_path=db_path, metadata_path=metadata_path,
                  use_rules=False, clarify=False, trace=False, max_rows=100_000)
    catalog = load_catalog(metadata_path)

    conn = connect_ro(db_path)
    try:
        index = build_value_index(conn, catalog)
        agent = SqlAgent(cfg, catalog, index)
        passed = 0
        details = []
        for item in questions:
            question = item["question"]
            if item.get("evidence"):
                question = f"{question}\n（已知业务知识：{item['evidence']}）"
            answer = agent.ask(question)

            ok = False
            reason = ""
            if answer.error:
                reason = f"执行失败：{answer.error[:80]}"
            elif answer.unsupported:
                reason = "拒答"
            elif answer.result is None:
                reason = "无结果"
            else:
                gold = run(conn, item["SQL"], max_rows=100_000, timeout_s=20)
                ok, why = compare_results(answer.result.columns, answer.result.rows,
                                          gold.columns, gold.rows)
                reason = "正确" if ok else why
            passed += int(ok)
            details.append({"question": question, "sql": answer.sql,
                            "correct": ok, "reason": reason})
            print(f"  {'✓' if ok else '✗'} {question[:50]}  {reason}")
    finally:
        conn.close()

    total = len(details)
    ex = passed / total if total else 0.0
    print(f"\nBIRD / {args.db_id}: EX {ex:.1%}（{passed}/{total}）")

    out = Path(args.out) if args.out else (ROOT / "eval" / "reports" / f"bird-{args.db_id}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"db_id": args.db_id, "ex": ex, "total": total,
                               "passed": passed, "details": details},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
