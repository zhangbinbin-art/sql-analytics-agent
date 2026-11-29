# -*- coding: utf-8 -*-
"""跑用户测试集（销售明细）并生成答案报告。

用法::

    python eval/run_sales_cases.py --dataset sales_h1b
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from run_dataset_eval import _verdict_behavior          # noqa: E402
from sqlagent.agent import SqlAgent                      # noqa: E402
from sqlagent.config import load_config                  # noqa: E402
from sqlagent.execute import connect_ro                  # noqa: E402
from sqlagent.importer import _read_xlsx                 # noqa: E402
from sqlagent.retrieve import build_value_index          # noqa: E402
from sqlagent.schema import load_catalog                 # noqa: E402


def load_cases(path: Path) -> list[dict]:
    sheets = {name: rows for name, rows in _read_xlsx(path)}
    rows = sheets["测试用例"]
    header = rows[0]
    cases = []
    for row in rows[1:]:
        if not row or not row[0]:
            continue
        d = dict(zip(header, row))
        cases.append({
            "id": d["编号"], "category": d.get("类别", ""),
            "question": d["用户问题"], "judge": d.get("判定方式", "rows"),
            "expected": d.get("预期结果") or "", "behavior": d.get("预期行为") or "",
            "note": d.get("口径说明") or "", "criteria": d.get("判分标准") or "",
        })
    return cases


def check_rows(answer, expected: str) -> tuple[bool, str]:
    if answer.error:
        return False, f"执行失败：{answer.error[:60]}"
    if answer.result is None:
        return False, "没有结果集"
    rows = answer.result.rows
    problems = []

    m = re.search(r"(\d+)\s*行", expected)
    if m and len(rows) != int(m.group(1)):
        problems.append(f"行数 {len(rows)}≠{m.group(1)}")

    pairs = re.findall(r"([\u4e00-\u9fffA-Za-z_%/]+)\s*=\s*([0-9]{4}-[0-9]{2}|[0-9.]+)", expected)
    flat = [v for row in rows for v in row]
    for label, text in pairs:
        if "-" in text:
            if text not in [str(v) for v in flat]:
                problems.append(f"{label}={text} 未出现")
            continue
        value = float(text)
        tol = 0.05 if ("客单价" in label or "误差 ≤0.05" in label) else 0.011
        if not any(isinstance(v, (int, float)) and abs(float(v) - value) <= tol for v in flat):
            problems.append(f"{label}={value} 未出现")
    return (not problems), ("一致" if not problems else "；".join(problems))


def to_markdown(details: list[dict], summary: dict) -> str:
    lines = [
        f"# 销售明细测试集 · 判分报告",
        "",
        f"> 数据源 `{summary['source']}` · 共 {summary['total']} 条 · "
        f"通过 **{summary['passed']}/{summary['total']}** · 生成于 {datetime.now():%Y-%m-%d %H:%M}",
        "",
        "| 编号 | 类别 | 用户问题 | 预期 | 实际结果 | 判定 |",
        "|---|---|---|---|---|---|",
    ]
    for d in details:
        actual = d.get("actual") or "—"
        actual = actual.replace("|", "\\|")[:120]
        expected = (d["expected"] or d.get("behavior") or "—").replace("|", "\\|")[:100]
        lines.append(f"| {d['id']} | {d['category']} | {d['question'][:28]} | {expected} | "
                     f"{actual} | {'✅ 通过' if d['ok'] else '❌ ' + d['reason'][:40]} |")
    lines += ["", "## 失败明细", ""]
    fails = [d for d in details if not d["ok"]]
    if not fails:
        lines.append("无。")
    else:
        for d in fails:
            lines += [f"### {d['id']} {d['question']}", "",
                      f"- 预期：{d['expected'] or d.get('behavior')}",
                      f"- 实际：{d.get('actual')}",
                      f"- 判定：{d['reason']}",
                      f"- 判分标准：{d.get('criteria', '')}", "",
                      "```sql", (d.get("sql") or "(无 SQL)").strip(), "```", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="跑销售明细测试集并生成报告")
    parser.add_argument("--dataset", default="sales_h1b")
    args = parser.parse_args()

    base = ROOT / "datasets" / args.dataset
    cases = load_cases(base / "cases_2026H1.xlsx")
    cfg = replace(load_config(source=args.dataset), trace=False, max_rows=100_000)
    catalog = load_catalog(cfg.metadata_path)
    conn = connect_ro(cfg.db_path)
    details = []
    try:
        agent = SqlAgent(cfg, catalog, build_value_index(conn, catalog))
        for case in cases:
            answer = agent.ask(case["question"])
            if case["judge"] == "rows":
                ok, reason = check_rows(answer, case["expected"])
            else:
                ok, reason = _verdict_behavior(answer, {"expected_type": case["behavior"]})
            actual = ""
            if answer.result and answer.result.rows:
                actual = " / ".join(", ".join(str(v) for v in row) for row in answer.result.rows[:6])
                if answer.result.row_count > 6:
                    actual += f" …共 {answer.result.row_count} 行"
            details.append({**case, "ok": ok, "reason": reason,
                            "actual": actual, "sql": answer.sql})
            print(f"{'✓' if ok else '✗'} {case['id']} {reason}")
    finally:
        conn.close()

    passed = sum(1 for d in details if d["ok"])
    summary = {"source": args.dataset, "total": len(details), "passed": passed}
    report = base / "answer_report.md"
    report.write_text(to_markdown(details, summary), encoding="utf-8")
    (base / "answer_details.json").write_text(
        json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n合计 {passed}/{len(details)}")
    print(f"报告：{report}")
    return 0 if passed == len(details) else 1


if __name__ == "__main__":
    raise SystemExit(main())
