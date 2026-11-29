# -*- coding: utf-8 -*-
"""跑数据集测试集并生成判分报告。

功能：
- 评测前置 golden 校验：基准本身有问题的标记「golden 存疑」，不参与通过率
- 数值题 / 行为题分开统计，行为题按 no_data / refuse / clarify / refuse-hallucination 分列
- 失败归因标签：口径缺口 / 粒度错误 / 状态过滤缺失 / 时间归属错误 / 模型偶发 / golden 存疑
- 可选 --repeat N，输出均值与区间

用法::

    python eval/run_sales_cases.py --dataset hotel_2026
    python eval/run_sales_cases.py --dataset sales_h1b --repeat 3
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from golden_check import verify as verify_goldens       # noqa: E402
from run_dataset_eval import _verdict_behavior          # noqa: E402
from sqlagent.agent import SqlAgent                      # noqa: E402
from sqlagent.config import load_config                  # noqa: E402
from sqlagent.execute import connect_ro                  # noqa: E402
from sqlagent.importer import _read_xlsx                 # noqa: E402
from sqlagent.retrieve import build_value_index          # noqa: E402
from sqlagent.schema import load_catalog                 # noqa: E402

BEHAVIOR_LABELS = ("no_data", "refuse", "clarify", "refuse-hallucination")


def load_cases(path: Path) -> list[dict]:
    sheets = {name: rows for name, rows in _read_xlsx(path)}
    rows = sheets["测试用例"]
    header = rows[0]
    cases = []
    for row in rows[1:]:
        if not row or not row[0]:
            continue
        d = dict(zip(header, row))
        behavior = (d.get("预期行为") or "").strip()
        category = d.get("类别", "")
        if behavior == "refuse" and "幻觉" in category:
            behavior = "refuse-hallucination"
        cases.append({
            "id": d["编号"], "category": category,
            "question": d["用户问题"], "judge": d.get("判定方式", "rows"),
            "expected": d.get("预期结果") or "", "behavior": behavior,
            "note": d.get("口径说明") or "", "criteria": d.get("判分标准") or "",
            "golden_sql": d.get("golden_sql") or "",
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
        tol = 0.05 if ("客单价" in label or "均价" in label or "0.05" in expected) else 0.011
        if not any(isinstance(v, (int, float)) and abs(float(v) - value) <= tol for v in flat):
            problems.append(f"{label}={value} 未出现")
    return (not problems), ("一致" if not problems else "；".join(problems))


def label_failure(reason: str, case: dict) -> str:
    """把失败原因归到六类标签之一。"""
    text = f"{reason} {case.get('question', '')}"
    if "COUNT" in reason.upper() or "行数" in reason and "去重" in text:
        return "粒度错误"
    if any(k in text for k in ("状态", "已取消", "待付款", "已入住", "未到店")):
        return "状态过滤缺失"
    if any(k in reason for k in ("少返回", "列数", "未出现")) and "行数" not in reason:
        return "口径缺口"
    if any(k in text for k in ("日期", "月份", "归期", "时间")) and "行数" in reason:
        return "时间归属错误"
    if any(k in reason for k in ("拒答", "追问", "行为")):
        return "模型偶发"
    if any(k in reason for k in ("口径", "逻辑", "行数")):
        return "口径缺口"
    return "模型偶发"


def to_markdown(details: list[dict], summary: dict, suspect: dict[str, str]) -> str:
    lines = [
        "# 判分报告", "",
        f"> 数据源 `{summary['source']}` · {summary['total']} 条 · 生成于 {datetime.now():%Y-%m-%d %H:%M}", "",
        "## 总览", "",
        "| 指标 | 数值 |", "|---|---|",
        f"| 数值题通过率 | **{summary['rows_pass']}/{summary['rows_total']}** |",
        f"| 行为题通过率 | **{summary['behavior_pass']}/{summary['behavior_total']}** |",
        f"| 其中：" + "、".join(f"{k} {v}/{summary['behavior_counts'].get(k, 0)}"
                              for k, v in summary["behavior_hits"].items()) + " | |",
        f"| golden 存疑 | {len(suspect)} 条（不参与通过率） |",
        "",
    ]
    if summary.get("repeat", 1) > 1:
        lines += [f"| 3 轮区间 | 数值题 {summary['rows_mean']:.1%} "
                  f"[{summary['rows_min']:.1%}, {summary['rows_max']:.1%}] |", ""]

    lines += ["## 逐条结果", "", "| 编号 | 类别 | 用户问题 | 判定 | 归因 |",
              "|---|---|---|---|---|"]
    for d in details:
        tag = "✅ 通过" if d["ok"] else f"❌ {d.get('tag', '失败')}"
        lines.append(f"| {d['id']} | {d['category']} | {d['question'][:26]} | {tag} | "
                     f"{'' if d['ok'] else d['reason'][:46]} |")

    if suspect:
        lines += ["", "## golden 存疑（不计入通过率）", ""]
        for cid, why in suspect.items():
            lines.append(f"- **{cid}**：{why}")

    fails = [d for d in details if not d["ok"]]
    if fails:
        lines += ["", "## 失败明细", ""]
        for d in fails:
            lines += [f"### {d['id']} {d['question']}", "",
                      f"- 标签：{d.get('tag')}",
                      f"- 预期：{d['expected'] or d.get('behavior')}",
                      f"- 实际：{d.get('actual')}",
                      f"- 判定：{d['reason']}",
                      f"- 口径：{d.get('basis') or '（未回显）'}", "",
                      "```sql", (d.get("sql") or "(无 SQL)").strip(), "```", ""]
    return "\n".join(lines)


def run_round(agent, conn, cases, suspect) -> list[dict]:
    details = []
    for case in cases:
        answer = agent.ask(case["question"])
        if case["judge"] == "rows":
            ok, reason = check_rows(answer, case["expected"])
        else:
            expected_behavior = ("refuse" if case["behavior"] == "refuse-hallucination"
                                 else case["behavior"])
            ok, reason = _verdict_behavior(answer, {"expected_type": expected_behavior})
        actual = ""
        if answer.result and answer.result.rows:
            actual = " / ".join(", ".join(str(v) for v in row) for row in answer.result.rows[:6])
            if answer.result.row_count > 6:
                actual += f" …共 {answer.result.row_count} 行"
        details.append({**case, "ok": ok, "reason": reason, "actual": actual,
                        "sql": answer.sql, "basis": answer.basis,
                        "tag": "" if ok else label_failure(reason, case)})
    return details


def main() -> int:
    parser = argparse.ArgumentParser(description="跑数据集测试集")
    parser.add_argument("--dataset", default="hotel_2026")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()

    base = ROOT / "datasets" / args.dataset
    cases = load_cases(base / "cases_2026H1.xlsx")
    cfg = replace(load_config(source=args.dataset), trace=False, max_rows=100_000)
    catalog = load_catalog(cfg.metadata_path)
    conn = connect_ro(cfg.db_path)
    try:
        suspect = verify_goldens(conn, cases)
        if suspect:
            print(f"\n[基准存疑] {len(suspect)} 条（不参与通过率）")
            for cid, why in suspect.items():
                print(f"  - {cid}: {why}")

        agent = SqlAgent(cfg, catalog, build_value_index(conn, catalog))
        rounds = []
        for i in range(1, args.repeat + 1):
            if args.repeat > 1:
                print(f"\n第 {i}/{args.repeat} 轮")
            details = run_round(agent, conn, cases, suspect)
            rounds.append(details)
            for d in details:
                print(f"{'✓' if d['ok'] else '✗'} {d['id']}"
                      + ("" if d["ok"] else f" [{d['tag']}] {d['reason'][:50]}"))
    finally:
        conn.close()

    details = rounds[0]
    scored = [d for d in details if d["id"] not in suspect]
    rows_cases = [d for d in scored if d["judge"] == "rows"]
    behavior_cases = [d for d in scored if d["judge"] != "rows"]
    behavior_counts = {k: sum(1 for d in behavior_cases if d["behavior"] == k) for k in BEHAVIOR_LABELS}
    behavior_hits = {k: sum(1 for d in behavior_cases if d["behavior"] == k and d["ok"])
                     for k in BEHAVIOR_LABELS}

    summary = {
        "source": args.dataset, "total": len(details),
        "rows_pass": sum(1 for d in rows_cases if d["ok"]), "rows_total": len(rows_cases),
        "behavior_pass": sum(1 for d in behavior_cases if d["ok"]),
        "behavior_total": len(behavior_cases),
        "behavior_counts": behavior_counts, "behavior_hits": behavior_hits,
        "repeat": args.repeat, "suspect": suspect,
    }
    if args.repeat > 1:
        rates = []
        for det in rounds:
            sc = [d for d in det if d["id"] not in suspect and d["judge"] == "rows"]
            rates.append(sum(1 for d in sc if d["ok"]) / len(sc) if sc else 0)
        summary["rows_mean"] = statistics.mean(rates)
        summary["rows_min"], summary["rows_max"] = min(rates), max(rates)

    report = base / "answer_report.md"
    report.write_text(to_markdown(details, summary, suspect), encoding="utf-8")
    (base / "answer_details.json").write_text(
        json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n数值题 {summary['rows_pass']}/{summary['rows_total']}"
          f" · 行为题 {summary['behavior_pass']}/{summary['behavior_total']}")
    print("行为题分项：" + "、".join(f"{k} {behavior_hits[k]}/{behavior_counts[k]}"
                                    for k in BEHAVIOR_LABELS))
    if suspect:
        print(f"golden 存疑 {len(suspect)} 条已排除")
    print(f"报告：{report}")
    return 0 if summary["rows_pass"] == summary["rows_total"] and \
        summary["behavior_pass"] == summary["behavior_total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
