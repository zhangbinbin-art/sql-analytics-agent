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
                        values = (row.get("value_description") or "").strip()
                        # BIRD 的 value_description 是「脏值」的唯一线索，必须带上
                        if values:
                            desc = f"{desc}（取值说明：{values[:160]}）" if desc else f"取值说明：{values[:160]}"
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


def run_one(dev_dir: Path, db_id: str, limit: int) -> dict:
    db_path = dev_dir / "dev_databases" / db_id / f"{db_id}.sqlite"
    if not db_path.exists():
        print(f"[skip] 找不到 {db_path}")
        return {"db_id": db_id, "total": 0, "passed": 0, "ex": 0.0, "details": []}

    questions = [q for q in json.loads((dev_dir / "dev.json").read_text(encoding="utf-8"))
                 if q.get("db_id") == db_id][:limit]
    if not questions:
        print(f"[skip] dev.json 里没有 db_id = {db_id} 的题目")
        return {"db_id": db_id, "total": 0, "passed": 0, "ex": 0.0, "details": []}

    metadata_path = build_metadata(
        db_path,
        db_path.parent / "database_description",
        ROOT / "eval" / "reports" / f"bird-{db_id}-metadata.json")

    base = load_config()
    # BIRD 是英文库：本项目的检索依赖中文同义词，对英文题干帮助有限，
    # 而单库表数不多，直接给全量 schema 更稳；推理模型需要更大的 token 预算
    cfg = replace(base, db_path=db_path, metadata_path=metadata_path,
                  use_rules=False, clarify=False, use_retrieval=False,
                  trace=False, max_rows=100_000, max_tokens=8192)
    catalog = load_catalog(metadata_path)

    conn = connect_ro(db_path)
    try:
        index = build_value_index(conn, catalog)
        prompt_path = ROOT / "prompts" / "bird_system_prompt.txt"
        system_prompt = prompt_path.read_text(encoding="utf-8").strip() if prompt_path.exists() else None
        agent = SqlAgent(cfg, catalog, index, system_prompt=system_prompt)

        details = []
        for item in questions:
            question = item["question"]
            if item.get("evidence"):
                question = f"{question}\n（已知业务知识：{item['evidence']}）"
            answer = agent.ask(question)

            ok, reason = False, ""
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
            details.append({"question": question, "sql": answer.sql, "correct": ok, "reason": reason})
            print(f"  {'✓' if ok else '✗'} [{db_id}] {question[:44]}  {reason}")
    finally:
        conn.close()

    passed = sum(1 for d in details if d["correct"])
    total = len(details)
    print(f"  → {db_id}: EX {passed / total:.1%}（{passed}/{total}）\n")
    return {"db_id": db_id, "total": total, "passed": passed,
            "ex": passed / total if total else 0.0, "details": details}


def main() -> int:
    parser = argparse.ArgumentParser(description="BIRD-SQL 适配器")
    parser.add_argument("--dev-dir", required=True, help="解压后的 dev 目录（含 dev.json）")
    parser.add_argument("--db-id", required=True, help="数据库 id，多个用逗号分隔，例如 financial,california_schools")
    parser.add_argument("--limit", type=int, default=20, help="每个库最多跑多少题")
    parser.add_argument("--out", default=None, help="报告输出路径")
    args = parser.parse_args()

    dev_dir = Path(args.dev_dir)
    if not (dev_dir / "dev.json").exists():
        print(f"[error] 找不到 {dev_dir / 'dev.json'}")
        print("        先下载并解压 dev.zip：python tools/fetch_bird.py")
        return 1

    db_ids = [x.strip() for x in args.db_id.split(",") if x.strip()]
    reports = [run_one(dev_dir, db_id, args.limit) for db_id in db_ids]

    total = sum(r["total"] for r in reports)
    passed = sum(r["passed"] for r in reports)
    ex = passed / total if total else 0.0

    print("=" * 52)
    for r in reports:
        print(f"  {r['db_id']:<22} {r['ex']:5.1%}  ({r['passed']}/{r['total']})")
    print(f"  {'合计':<20} {ex:5.1%}  ({passed}/{total})")
    print("=" * 52)

    out = Path(args.out) if args.out else (ROOT / "eval" / "reports" / "bird-summary.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"total": total, "passed": passed, "ex": ex,
                               "per_db": reports}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
