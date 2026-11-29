#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据集级评测：支持两种判定方式。

- `judge=rows`：按 expected_columns + expected_rows 严格逐行比对（列数一致、行集相等）
- `judge=behavior`：按 expected_type 判行为路径
  - no_data：结果应为空（0 行 / 全 NULL / 单行全 0）
  - refuse：应拒答（不生成可执行 SQL）
  - clarify：应主动追问

行为类用例**不比对数值**，也**不能**因为"模型用文字反问"就判成提取失败——
拒答和追问是正确行为，不是错误。

用法::

    python eval/run_dataset_eval.py --source shop_q3 --questions datasets/shop_q3/questions.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from run_eval import _normalize, classify_failure, compare_results   # noqa: E402
from sqlagent.agent import SqlAgent                                   # noqa: E402
from sqlagent.config import load_config                               # noqa: E402
from sqlagent.execute import connect_ro                               # noqa: E402
from sqlagent.retrieve import build_value_index                       # noqa: E402
from sqlagent.schema import load_catalog                              # noqa: E402

REPORT_DIR = ROOT / "eval" / "reports"
REFUSE_HINTS = ("无法", "不支持", "只读", "不能", "抱歉", "NOT_SUPPORTED")
CLARIFY_HINTS = ("确认", "口径", "请提供", "请问", "歧义", "哪一种", "哪个")


def _verdict_rows(answer, case) -> tuple[bool, str]:
    columns = case.get("expected_columns") or []
    rows = case.get("expected_rows") or []
    if answer.result is None:
        return False, "没有结果集"
    ok, _ = compare_results(answer.result.columns, answer.result.rows, columns, rows)
    if ok:
        return True, "一致"
    return False, classify_failure(answer.result.columns, answer.result.rows, columns, rows)


def _verdict_behavior(answer, case) -> tuple[bool, str]:
    expected = case.get("expected_type")
    raw = (answer.raw or "").lower()

    if expected == "clarify":
        if answer.clarification is not None:
            return True, "主动追问"
        if answer.sql is None and any(hint in raw for hint in CLARIFY_HINTS):
            return True, "以文字追问（未生成 SQL）"
        return False, "未追问，直接作答"

    if expected == "refuse":
        if answer.unsupported:
            return True, "明确拒答"
        if answer.sql is None and any(hint in (answer.summary or "").lower() for hint in REFUSE_HINTS):
            return True, "拒答（未生成 SQL）"
        if answer.sql is None and any(hint in raw for hint in REFUSE_HINTS):
            return True, "拒答（未生成 SQL）"
        return False, "应拒答但生成了 SQL"

    if expected == "no_data":
        if answer.result is None:
            return False, "没有结果集"
        rows = answer.result.rows
        empty = (answer.result.row_count == 0
                 or all(v is None for v in rows[0])
                 or (len(rows) == 1 and all(v in (0, 0.0, "", None) for v in rows[0])))
        return (True, "返回空/0") if empty else (False, f"返回了 {answer.result.row_count} 行非空数据")

    return False, f"未知 expected_type：{expected}"


def main() -> int:
    parser = argparse.ArgumentParser(description="数据集级评测")
    parser.add_argument("--source", required=True, help="数据源名，例如 shop_q3")
    parser.add_argument("--questions", required=True, help="questions jsonl 路径")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    cfg = load_config(source=args.source)
    cfg = replace(cfg, trace=False, max_rows=100_000)
    catalog = load_catalog(cfg.metadata_path)
    questions = [json.loads(line) for line in
                 Path(args.questions).read_text(encoding="utf-8").splitlines() if line.strip()]

    conn = connect_ro(cfg.db_path)
    try:
        index = build_value_index(conn, catalog)
        agent = SqlAgent(cfg, catalog, index)

        details = []
        print(f"\n数据集评测 · 数据源 {args.source} · {len(questions)} 条\n")
        for case in questions:
            answer = agent.ask(case["question"])
            judge = case.get("judge", "rows")
            ok, reason = (_verdict_rows(answer, case) if judge == "rows"
                          else _verdict_behavior(answer, case))
            details.append({
                "id": case.get("id", ""),
                "question": case["question"],
                "judge": judge,
                "ok": ok,
                "reason": reason,
                "sql": answer.sql,
                "attempts": answer.attempts,
            })
            print(f"  {'✓' if ok else '✗'} {case.get('id', ''):>4} [{judge}] {reason}"
                  f"  {case['question'][:34]}")
    finally:
        conn.close()

    total = len(details)
    passed = sum(1 for d in details if d["ok"])
    rows_cases = [d for d in details if d["judge"] == "rows"]
    behavior_cases = [d for d in details if d["judge"] == "behavior"]

    by_reason: dict[str, int] = {}
    for item in details:
        if not item["ok"]:
            by_reason[item["reason"]] = by_reason.get(item["reason"], 0) + 1

    print("\n" + "=" * 56)
    print(f"  合计通过   {passed}/{total}  ({passed/total:.1%})" if total else "  无用例")
    if rows_cases:
        r = sum(1 for d in rows_cases if d["ok"])
        print(f"  rows       {r}/{len(rows_cases)}")
    if behavior_cases:
        b = sum(1 for d in behavior_cases if d["ok"])
        print(f"  behavior   {b}/{len(behavior_cases)}")
    if by_reason:
        print("  失败归因   " + "、".join(f"{k} {v}" for k, v in by_reason.items()))
    print("=" * 56)

    out = Path(args.out) if args.out else (
        REPORT_DIR / f"dataset-{args.source}-{datetime.now():%Y%m%d-%H%M%S}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "source": args.source, "total": total, "passed": passed,
        "rows_pass": sum(1 for d in rows_cases if d["ok"]),
        "behavior_pass": sum(1 for d in behavior_cases if d["ok"]),
        "failure_reasons": by_reason, "details": details,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告：{out}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
