# -*- coding: utf-8 -*-
"""跑「销售明细_测试用例与标准答案.xlsx」的 17 条用例，并对答案。"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from run_dataset_eval import _verdict_behavior          # noqa: E402
from sqlagent.agent import SqlAgent                     # noqa: E402
from sqlagent.config import load_config                 # noqa: E402
from sqlagent.execute import connect_ro                 # noqa: E402
from sqlagent.importer import _read_xlsx                # noqa: E402
from sqlagent.retrieve import build_value_index         # noqa: E402
from sqlagent.schema import load_catalog                # noqa: E402

CASE_FILE = ROOT / "datasets" / "sales_h1" / "cases_2026H1.xlsx"


def load_cases() -> list[dict]:
    sheets = {name: rows for name, rows in _read_xlsx(CASE_FILE)}
    rows = sheets["测试用例"]
    header = rows[0]
    cases = []
    for row in rows[1:]:
        if not row or not row[0]:
            continue
        item = dict(zip(header, row))
        cases.append({
            "id": item["编号"],
            "category": item["类别"],
            "question": item["用户问题"],
            "judge": item["判定方式"],
            "expected": item.get("预期结果") or "",
            "behavior": item.get("预期行为") or "",
            "note": item.get("口径说明") or "",
        })
    return cases


def check_rows(answer, expected: str) -> tuple[bool, str]:
    if answer.error:
        return False, f"执行失败：{answer.error[:60]}"
    if answer.result is None:
        return False, "没有结果"
    rows = answer.result.rows
    problems = []

    m = re.search(r"(\d+)\s*行", expected)
    if m and len(rows) != int(m.group(1)):
        problems.append(f"行数 {len(rows)}≠{m.group(1)}")

    pairs = re.findall(r"([\u4e00-\u9fffA-Za-z_%/]+)\s*=\s*([0-9]{4}-[0-9]{2}|[0-9.]+)", expected)
    flat = [v for row in rows for v in row]
    for label, text in pairs:
        if "-" in text:                      # 2026-01 这类日期/月份，按字符串比
            if text not in [str(v) for v in flat]:
                problems.append(f"{label} 期望 {text} 未出现")
            continue
        value = float(text)
        hit = any(isinstance(v, (int, float)) and abs(float(v) - value) <= 0.011 for v in flat)
        if not hit:
            problems.append(f"{label} 期望 {value} 未出现")

    return (not problems), ("一致" if not problems else "；".join(problems))


def main() -> int:
    cfg = replace(load_config(source="sales_h1"), trace=False)
    catalog = load_catalog(cfg.metadata_path)
    cases = load_cases()
    conn = connect_ro(cfg.db_path)
    passed = 0
    details = []
    try:
        agent = SqlAgent(cfg, catalog, build_value_index(conn, catalog))
        for case in cases:
            answer = agent.ask(case["question"])
            if case["judge"] == "rows":
                ok, reason = check_rows(answer, case["expected"])
            else:
                fake = {"expected_type": case["behavior"]}
                ok, reason = _verdict_behavior(answer, fake)
            passed += int(ok)
            details.append({"id": case["id"], "ok": ok, "reason": reason,
                            "sql": answer.sql, "question": case["question"]})
            print(f"{'✓' if ok else '✗'} {case['id']} [{case['category']}] {reason}")
            print(f"    Q: {case['question']}")
            if answer.result:
                print(f"    结果: {answer.result.rows[:3]}")
    finally:
        conn.close()

    print(f"\n合计 {passed}/{len(cases)}")
    Path("data/imports/_demo/run_result.json").write_text(
        json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
