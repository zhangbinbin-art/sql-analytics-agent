#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""消融实验：同一批问题、同一模型，四组配置对比，量化每个模块的贡献。

留一法（leave-one-out）：完整版跑一次，再分别去掉检索 / 自修复 / 口径规则各跑一次。
「完整版 − 去掉某项」就是这项的净增益，比累加式更直观。

用法::

    python eval/run_ablation.py            # 全量 10 条
    python eval/run_ablation.py --limit 5  # 先跑一半看看
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from run_eval import compare_results                      # noqa: E402
from sqlagent.agent import SqlAgent                       # noqa: E402
from sqlagent.config import load_config                   # noqa: E402
from sqlagent.execute import connect_ro, run              # noqa: E402
from sqlagent.retrieve import build_value_index           # noqa: E402
from sqlagent.schema import load_catalog                  # noqa: E402

REPORT_DIR = ROOT / "eval" / "reports"

CONFIGS = [
    ("完整版", "全部模块开启", {}),
    ("去掉检索", "prompt 里放全量 12 张表", {"use_retrieval": False}),
    ("去掉自修复", "max_rounds=0，一次生成定生死", {"max_rounds": 0}),
    ("去掉口径规则", "不注入取消单/客单价口径", {"use_rules": False}),
]


class FaultyLLM:
    """故意把首轮生成的表名改错，逼 Agent 走自修复路径。

    直接测「修复链条能不能救回来」，比等模型自己犯错更可控。
    """

    def __init__(self, inner):
        self.inner = inner

    @property
    def name(self) -> str:
        return f"{self.inner.name}+fault"

    def complete(self, system: str, user: str, temperature: float = 0.0) -> str:
        text = self.inner.complete(system, user, temperature)
        # 只破坏首轮生成；修复轮次的 prompt 里带「上一版 SQL」标记，放行
        if "【上一版 SQL】" not in user and "fact_order" in text:
            text = text.replace("fact_order", "fact_orders_typo", 1)
        return text


def evaluate(cfg, catalog, index, questions, conn, fault: bool = False) -> dict:
    agent = SqlAgent(cfg, catalog, index)
    if fault:
        agent.llm = FaultyLLM(agent.llm)
    rows = []
    for item in questions:
        started = time.perf_counter()
        answer = agent.ask(item["question"])
        elapsed = time.perf_counter() - started

        correct = False
        if answer.error is None and not answer.unsupported and answer.result is not None:
            golden = run(conn, item["golden_sql"], max_rows=100_000, timeout_s=20)
            correct, _ = compare_results(answer.result.columns, answer.result.rows,
                                         golden.columns, golden.rows)
        rows.append({"id": item["id"], "correct": correct,
                     "attempts": answer.attempts, "elapsed": elapsed})

    total = len(rows)
    passed = sum(1 for r in rows if r["correct"])
    first = sum(1 for r in rows if r["correct"] and r["attempts"] == 1)
    latencies = sorted(r["elapsed"] for r in rows)
    return {
        "total": total,
        "passed": passed,
        "ex": passed / total if total else 0.0,
        "first_try": first / total if total else 0.0,
        "avg_attempts": round(statistics.mean(r["attempts"] for r in rows), 2) if rows else 0,
        "p50": round(statistics.median(latencies), 2) if latencies else 0,
        "details": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="消融实验")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条")
    parser.add_argument("--fault", action="store_true",
                        help="故障注入：只跑完整版，但首轮 SQL 表名故意改错，测修复恢复率")
    parser.add_argument("--questions", default=str(ROOT / "eval" / "questions_business.jsonl"))
    args = parser.parse_args()

    base = load_config()
    base = replace(base, max_rows=100_000, trace=False)      # 关闭留痕，避免刷出 40 个文件
    catalog = load_catalog(base.metadata_path)

    questions = [json.loads(line) for line in
                 Path(args.questions).read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.limit:
        questions = questions[:args.limit]

    print(f"\n消融实验 · 模型 {base.model} · {len(questions)} 条问题 · 共 {len(CONFIGS)} 组\n")

    conn = connect_ro(base.db_path)
    results = []
    try:
        index = build_value_index(conn, catalog)
        if args.fault:
            print("  [故障注入] 首轮 SQL 表名故意改错，检验自修复能否救回")
            stats = evaluate(replace(base, max_rounds=2), catalog, index, questions, conn, fault=True)
            print(f"    恢复率 {stats['ex']:.0%}（{stats['passed']}/{stats['total']}）  "
                  f"平均轮次 {stats['avg_attempts']}  P50 {stats['p50']}s")
            clean = evaluate(base, catalog, index, questions, conn)
            print(f"    对照组（不注入） {clean['ex']:.0%}  平均轮次 {clean['avg_attempts']}")
            return 0
        for name, note, overrides in CONFIGS:
            print(f"  [{name}] {note}")
            cfg = replace(base, **overrides)
            stats = evaluate(cfg, catalog, index, questions, conn)
            stats.update({"name": name, "note": note})
            results.append(stats)
            print(f"    EX {stats['ex']:.0%}（{stats['passed']}/{stats['total']}）  "
                  f"一次通过 {stats['first_try']:.0%}  "
                  f"平均轮次 {stats['avg_attempts']}  P50 {stats['p50']}s\n")
    finally:
        conn.close()

    full = results[0]
    lines = [
        "# 消融实验",
        "",
        f"- 时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 模型：`{base.model}`",
        f"- 题目：{len(questions)} 条业务问题（严格执行准确率）",
        "",
        "| 配置 | 说明 | EX | 相对完整版 | 一次通过率 | 平均轮次 | P50 |",
        "|---|---|---|---|---|---|---|",
    ]
    for stat in results:
        delta = stat["ex"] - full["ex"]
        delta_text = "—" if stat is full else f"{delta:+.0%}"
        lines.append(
            f"| {stat['name']} | {stat['note']} | **{stat['ex']:.0%}** | {delta_text} | "
            f"{stat['first_try']:.0%} | {stat['avg_attempts']} | {stat['p50']}s |")

    lines += ["", "## 结论", ""]
    for stat in results[1:]:
        short = stat["name"].removeprefix("去掉")
        drop = full["ex"] - stat["ex"]
        if drop > 0:
            lines.append(f"- 去掉「{short}」后准确率下降 **{drop:.0%}**，该模块有实际贡献。")
        elif drop == 0:
            lines.append(f"- 去掉「{short}」后准确率无变化：本批题目没有触发它的作用场景，"
                         f"不能据此认为它没用（见下方说明）。")
        else:
            lines.append(f"- 去掉「{short}」后准确率反而上升 {-drop:.0%}，"
                         f"可能是样本太少或该模块引入了干扰。")

    markdown = "\n".join(lines)
    print(markdown)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (REPORT_DIR / f"ablation-{stamp}.md").write_text(markdown, encoding="utf-8")
    (REPORT_DIR / f"ablation-{stamp}.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告已写入 {REPORT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
