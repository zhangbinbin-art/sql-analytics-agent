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


def run_case(case: dict, confirm: bool, rounds: int = 1) -> dict:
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
    template_info: dict = {}
    if case.get("wrong_template"):
        from sqlagent.templates import apply_to_draft
        templated = apply_to_draft(draft, case["wrong_template"])
        template_info = {"dropped": templated.get("template_dropped", []),
                         "revenue_after_template": templated.get("revenue_column")}
        draft = templated            # 模拟「套了模板再确认」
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

    before = [ask_all("未确认") for _ in range(rounds)]
    after = []
    if confirm:
        cfg = load_config(source=source)
        if case.get("wrong_template"):
            # 用被模板污染的草稿去确认（历史上就是这样把 metadata 写坏的）
            applied = {"table": table,
                       "revenue_column": draft["revenue_column"],
                       "excluded_revenue_columns": draft["excluded_revenue_columns"],
                       "status_column": draft["status_column"],
                       "status_values": draft["status_values"],
                       "time_field": draft["time_field"],
                       "granularity": draft["granularity"],
                       "grain_key": draft["grain_key"]}
        else:
            applied = {"table": table, **fields}
        result_apply = apply_draft(cfg.metadata_path, applied)
        if case.get("wrong_template"):
            meta = json.loads(cfg.metadata_path.read_text(encoding="utf-8"))
            saved = meta["tables"][table]
            real_columns = {c["name"] for c in saved.get("columns", [])}
            template_info.update({
                "confirmed_revenue": saved.get("revenue_column"),
                "revenue_is_real_column": saved.get("revenue_column") in real_columns,
                "dropped_by_apply": result_apply.get("dropped", []),
            })
        after = [ask_all("确认后") for _ in range(rounds)]

    return {"id": case["id"], "note": case["note"], "clean_ok": clean_ok,
            "hits": hits, "before": before, "after": after,
            "template": template_info}


def main() -> int:
    parser = argparse.ArgumentParser(description="新表接入评测")
    parser.add_argument("--no-confirm", action="store_true", help="只测未确认路径")
    parser.add_argument("--repeat", type=int, default=1, help="提问阶段重复轮数，用于取区间")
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
        item = run_case(case, confirm=not args.no_confirm, rounds=args.repeat)
        results.append(item)
        field_hits = sum(item["hits"].values())
        before_ok = sum(1 for q in item["before"][0] if q["ok"])
        after_ok = sum(1 for q in item["after"][0] if q["ok"]) if item["after"] else 0
        tpl = item.get("template") or {}
        tpl_mark = ""
        if tpl:
            ok_tpl = (tpl.get("revenue_is_real_column") is not False)
            tpl_mark = f" 模板{'✓' if ok_tpl else '✗'}"
        print(f"  {item['id']} {item['note']:<24} 清洗{'✓' if item['clean_ok'] else '✗'}"
              f"{tpl_mark} "
              f"字段 {field_hits}/5  未确认 {before_ok}/{len(item['before'][0])}"
              + (f"  确认后 {after_ok}/{len(item['after'][0])}" if item["after"] else ""))

    clean_rate = sum(1 for r in results if r["clean_ok"]) / len(results)
    field_total = sum(len(r["hits"]) for r in results)
    field_rate = sum(sum(r["hits"].values()) for r in results) / field_total
    def stage_rate(stage: str) -> tuple[float, float, float]:
        rates = []
        for index in range(args.repeat):
            total = sum(len(r[stage][index]) for r in results)
            ok = sum(1 for r in results for q in r[stage][index] if q["ok"])
            rates.append(ok / total if total else 0)
        return sum(rates) / len(rates), min(rates), max(rates)

    before_rate, before_min, before_max = stage_rate("before")
    after_rate, after_min, after_max = stage_rate("after") if not args.no_confirm else (0, 0, 0)
    before_total = sum(len(r["before"][0]) for r in results) * args.repeat
    after_total = sum(len(r["after"][0]) for r in results) * args.repeat if not args.no_confirm else 0

    print("\n" + "=" * 56)
    print(f"  清洗成功率      {clean_rate:.0%}  ({sum(r['clean_ok'] for r in results)}/{len(results)})")
    print(f"  草稿字段命中率  {field_rate:.0%}  ({sum(sum(r['hits'].values()) for r in results)}/{field_total})")
    if args.repeat > 1:
        print(f"  未确认准确率    {before_rate:.0%}  [{before_min:.0%}, {before_max:.0%}]（{args.repeat} 轮）")
        if after_total:
            print(f"  确认后准确率    {after_rate:.0%}  [{after_min:.0%}, {after_max:.0%}]（{args.repeat} 轮）")
    else:
        print(f"  未确认准确率    {before_rate:.0%}")
        if after_total:
            print(f"  确认后准确率    {after_rate:.0%}")
    print("=" * 56)

    out = ROOT / "eval" / "reports" / f"onboarding-{datetime.now():%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": {
        "clean_rate": clean_rate, "field_rate": field_rate,
        "before_rate": before_rate, "after_rate": after_rate,
        "before_range": [before_min, before_max], "after_range": [after_min, after_max],
        "repeat": args.repeat},
        "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    if backup.exists():
        shutil.copy2(backup, dict_path)
        backup.unlink()

    # 清理评测产生的临时数据源，避免污染注册表
    import json as _json
    registry_path = ROOT / "datasources.json"
    registry = _json.loads(registry_path.read_text(encoding="utf-8"))
    removed = [key for key in registry if key.startswith("onboard_")]
    for key in removed:
        registry.pop(key)
    if removed:
        registry_path.write_text(_json.dumps(registry, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        for cache in (ROOT / "data" / ".cache").glob("onboard_*.json"):
            cache.unlink()
    print("（词典已从干净状态开始，评测后恢复）")
    print(f"报告：{out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
