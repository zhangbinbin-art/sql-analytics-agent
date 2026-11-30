# -*- coding: utf-8 -*-
"""新表接入评测：清洗 → 草稿 → 确认 → 提问，逐阶段统计。

用法：python eval/run_onboarding.py [--no-confirm]

两个提问口径：
- 未确认：导入后直接用（衡量「开箱即用」）
- 确认后：按标准字段 apply_draft 再问（衡量「确认一次之后」）
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

from sqlagent.agent import SqlAgent                    # noqa: E402
from sqlagent.config import load_config                 # noqa: E402
from sqlagent.execute import connect_ro                 # noqa: E402
from sqlagent.importer import apply_draft, build_draft, import_file  # noqa: E402
from sqlagent.retrieve import build_value_index         # noqa: E402
from sqlagent.schema import load_catalog                # noqa: E402

ONBOARD = ROOT / "eval" / "onboard"
IMPORTS = ROOT / "data" / "imports"


def _norm(rows) -> list:
    return sorted((tuple(round(v, 2) if isinstance(v, float) else v for v in row) for row in rows),
                  key=lambda r: tuple(str(x) for x in r))


def _match(result, expected) -> bool:
    if result is None:
        return False
    rows = [tuple(r) for r in result.rows]
    if len(rows) != len(expected):
        return False
    want = _norm(expected)
    got = _norm(rows)
    if want == got:
        return True
    # 数值容差 0.05
    try:
        return all(abs(float(a) - float(b)) <= 0.05
                   for row_a, row_b in zip(got, want) for a, b in zip(row_a, row_b))
    except (TypeError, ValueError):
        return False


def run_case(case: dict, confirm: bool) -> dict:
    source = f"onboard_{case['id'].lower()}"
    for suffix in (".db", "-metadata.json"):
        path = IMPORTS / f"{source}{suffix}"
        if path.exists():
            path.unlink()

    result = import_file(ONBOARD / case["file"], source=source)
    table = result.tables[0]["name"]
    columns = [c["name"] for c in result.tables[0]["columns"]]
    clean_ok = columns == case["columns"]

    draft = build_draft(result.db_path, table)
    fields = case["fields"]
    hits = {
        "revenue": draft["revenue_column"] == fields["revenue_column"],
        "status": (draft["status_column"] or "") == (fields["status_column"] or ""),
        "time": draft["time_field"] == fields["time_field"],
        "grain": draft["grain_key"] == fields["grain_key"],
        "granularity": draft["granularity"] == fields["granularity"],
    }

    def ask_all(label: str) -> list[dict]:
        cfg = replace(load_config(source=source), trace=False, max_rows=100_000)
        catalog = load_catalog(cfg.metadata_path)
        conn = connect_ro(cfg.db_path)
        try:
            agent = SqlAgent(cfg, catalog, build_value_index(conn, catalog))
            out = []
            for q in case["questions"]:
                answer = agent.ask(q["q"])
                out.append({"label": label, "q": q["q"], "ok": _match(answer.result, q["expect"]),
                            "rows": [list(r) for r in (answer.result.rows if answer.result else [])]})
            return out
        finally:
            conn.close()

    before = ask_all("未确认")
    after = []
    if confirm:
        cfg = load_config(source=source)
        apply_draft(cfg.metadata_path, {"table": table, **fields})
        after = ask_all("确认后")

    return {"id": case["id"], "note": case["note"], "clean_ok": clean_ok,
            "hits": hits, "before": before, "after": after}


def main() -> int:
    parser = argparse.ArgumentParser(description="新表接入评测")
    parser.add_argument("--no-confirm", action="store_true", help="只测未确认路径")
    args = parser.parse_args()

    # 评测需要在「干净词典」下进行：词典记忆会让结果不可复现
    import shutil
    dict_path = ROOT / "data" / "field_dictionary.json"
    backup = dict_path.with_suffix(".json.bak")
    if dict_path.exists():
        shutil.copy2(dict_path, backup)
        dict_path.unlink()

    cases = json.loads((ONBOARD / "cases.json").read_text(encoding="utf-8"))
    results = []
    print(f"\n新表接入评测 · {len(cases)} 张表\n")
    for case in cases:
        item = run_case(case, confirm=not args.no_confirm)
        results.append(item)
        field_hits = sum(item["hits"].values())
        before_ok = sum(1 for q in item["before"] if q["ok"])
        after_ok = sum(1 for q in item["after"] if q["ok"])
        print(f"  {item['id']} {item['note']:<24} 清洗{'✓' if item['clean_ok'] else '✗'} "
              f"字段 {field_hits}/5  未确认 {before_ok}/{len(item['before'])}"
              + (f"  确认后 {after_ok}/{len(item['after'])}" if item["after"] else ""))

    clean_rate = sum(1 for r in results if r["clean_ok"]) / len(results)
    field_total = sum(len(r["hits"]) for r in results)
    field_rate = sum(sum(r["hits"].values()) for r in results) / field_total
    before_total = sum(len(r["before"]) for r in results)
    before_rate = sum(1 for r in results for q in r["before"] if q["ok"]) / before_total
    after_total = sum(len(r["after"]) for r in results)
    after_rate = (sum(1 for r in results for q in r["after"] if q["ok"]) / after_total
                  if after_total else 0)

    print("\n" + "=" * 56)
    print(f"  清洗成功率      {clean_rate:.0%}  ({sum(r['clean_ok'] for r in results)}/{len(results)})")
    print(f"  草稿字段命中率  {field_rate:.0%}  ({sum(sum(r['hits'].values()) for r in results)}/{field_total})")
    print(f"  未确认准确率    {before_rate:.0%}  ({sum(1 for r in results for q in r['before'] if q['ok'])}/{before_total})")
    if after_total:
        print(f"  确认后准确率    {after_rate:.0%}  ({sum(1 for r in results for q in r['after'] if q['ok'])}/{after_total})")
    print("=" * 56)

    out = ROOT / "eval" / "reports" / f"onboarding-{datetime.now():%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": {
        "clean_rate": clean_rate, "field_rate": field_rate,
        "before_rate": before_rate, "after_rate": after_rate},
        "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    if backup.exists():
        shutil.copy2(backup, dict_path)
        backup.unlink()
    print("（词典已从干净状态开始，评测后恢复）")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
