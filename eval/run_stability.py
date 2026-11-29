#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""稳定性评估：同一配置重复跑 N 轮，看指标波动与不稳定用例。

只读评估，不改 golden。两套数据分开统计。

用法::

    python eval/run_stability.py --repeat 3
    python eval/run_stability.py --repeat 3 --source shop_q3
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from run_eval import run_business                    # noqa: E402
from run_dataset_eval import _verdict_behavior, _verdict_rows   # noqa: E402
from sqlagent.agent import SqlAgent                  # noqa: E402
from sqlagent.config import load_config              # noqa: E402
from sqlagent.execute import connect_ro              # noqa: E402
from sqlagent.retrieve import build_value_index      # noqa: E402
from sqlagent.schema import load_catalog             # noqa: E402

REPORT_DIR = ROOT / "eval" / "reports"
UNSTABLE_PATH = ROOT / "eval" / "unstable_cases.jsonl"

SUITES = {
    "ecom": ROOT / "eval" / "questions_business.jsonl",
    "shop_q3": ROOT / "datasets" / "shop_q3" / "questions.jsonl",
}


def _tag(reason: str) -> str:
    if any(k in reason for k in ("拒答", "unsupported", "NOT_SUPPORTED")):
        return "偶发谨慎"
    if any(k in reason for k in ("少返回", "列数", "行为", "追问")):
        return "规则模糊"
    if any(k in reason for k in ("口径", "逻辑", "行数", "类型")):
        return "SQL歧义"
    return "其他"


def run_suite(source: str, cases: list[dict], rounds: int) -> dict:
    cfg = replace(load_config(source=source), trace=False, max_rows=100_000)
    catalog = load_catalog(cfg.metadata_path)
    conn = connect_ro(cfg.db_path)
    results = []
    try:
        index = build_value_index(conn, catalog)
        agent = SqlAgent(cfg, catalog, index)
        for r in range(1, rounds + 1):
            print(f"\n  [{source}] 第 {r}/{rounds} 轮")
            if source == "ecom":
                stats = run_business(agent, conn, cases)
                details = stats["details"]
            else:
                details = []
                for case in cases:
                    answer = agent.ask(case["question"])
                    judge = case.get("judge", "rows")
                    ok, reason = (_verdict_rows(answer, case) if judge == "rows"
                                  else _verdict_behavior(answer, case))
                    details.append({"id": case["id"], "question": case["question"],
                                    "correct": ok, "reason": reason,
                                    "attempts": answer.attempts,
                                    "elapsed_s": round(answer.elapsed_ms / 1000, 2)})
                    print(f"    {'✓' if ok else '✗'} {case['id']} {reason}")
            results.append(details)
    finally:
        conn.close()
    return {"source": source, "rounds": results}


def summarize(source: str, rounds: list[list[dict]]) -> dict:
    per_round = []
    for details in rounds:
        total = len(details)
        passed = sum(1 for d in details if d["correct"])
        first = sum(1 for d in details if d["correct"] and d.get("attempts") == 1)
        lat = sorted(d.get("elapsed_s", 0) for d in details)
        per_round.append({
            "final": passed / total if total else 0,
            "first": first / total if total else 0,
            "p50": statistics.median(lat) if lat else 0,
            "failed": [d["id"] for d in details if not d["correct"]],
        })

    # 用例级稳定性
    by_id: dict[str, dict] = {}
    for r_index, details in enumerate(rounds, 1):
        for d in details:
            entry = by_id.setdefault(d["id"], {"question": d["question"], "runs": {}})
            entry["runs"][r_index] = {"ok": d["correct"], "reason": d.get("reason", "")}

    unstable = []
    for cid, entry in by_id.items():
        outcomes = {v["ok"] for v in entry["runs"].values()}
        if len(outcomes) > 1:
            reasons = [v["reason"] for v in entry["runs"].values() if not v["ok"]]
            unstable.append({
                "source": source,
                "id": cid,
                "question": entry["question"],
                "runs": {str(k): ("通过" if v["ok"] else f"失败：{v['reason']}")
                         for k, v in entry["runs"].items()},
                "tag": _tag(reasons[0] if reasons else "其他"),
            })

    finals = [p["final"] for p in per_round]
    firsts = [p["first"] for p in per_round]
    p50s = [p["p50"] for p in per_round]
    return {
        "source": source,
        "rounds": per_round,
        "final_mean": statistics.mean(finals),
        "final_min": min(finals),
        "final_max": max(finals),
        "first_mean": statistics.mean(firsts),
        "first_min": min(firsts),
        "first_max": max(firsts),
        "p50_mean": statistics.mean(p50s),
        "p50_min": min(p50s),
        "p50_max": max(p50s),
        "unstable": unstable,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="稳定性评估")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--source", default="all", choices=["all", *SUITES])
    args = parser.parse_args()

    sources = list(SUITES) if args.source == "all" else [args.source]
    report = {}
    unstable_all = []

    for source in sources:
        cases = [json.loads(l) for l in
                 SUITES[source].read_text(encoding="utf-8").splitlines() if l.strip()]
        print(f"\n===== {source} · {len(cases)} 条 × {args.repeat} 轮 =====")
        raw = run_suite(source, cases, args.repeat)
        summary = summarize(source, raw["rounds"])
        report[source] = summary
        unstable_all.extend(summary["unstable"])

        print(f"\n  轮次明细：")
        for i, p in enumerate(summary["rounds"], 1):
            print(f"    第 {i} 轮：最终 {p['final']:.1%}  一次通过 {p['first']:.1%}  "
                  f"P50 {p['p50']}s  失败 {p['failed'] or '无'}")
        print(f"  最终通过率：均值 {summary['final_mean']:.1%} "
              f"[{summary['final_min']:.1%}, {summary['final_max']:.1%}]")
        print(f"  一次通过率：均值 {summary['first_mean']:.1%} "
              f"[{summary['first_min']:.1%}, {summary['first_max']:.1%}]")
        print(f"  P50：均值 {summary['p50_mean']:.2f}s "
              f"[{summary['p50_min']:.2f}, {summary['p50_max']:.2f}]")
        if summary["unstable"]:
            print(f"  不稳定用例 {len(summary['unstable'])} 条：")
            for u in summary["unstable"]:
                print(f"    {u['id']} [{u['tag']}] {u['runs']}")
        else:
            print("  不稳定用例：无（每轮结果完全一致）")

    UNSTABLE_PATH.write_text(
        "\n".join(json.dumps(u, ensure_ascii=False) for u in unstable_all) + "\n",
        encoding="utf-8")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = REPORT_DIR / f"stability-{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n不稳定用例：{UNSTABLE_PATH}")
    print(f"完整报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
