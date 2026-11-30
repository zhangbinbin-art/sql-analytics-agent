# -*- coding: utf-8 -*-
"""命令行入口。

    python -m sqlagent "各站点 GMV 是多少"
    python -m sqlagent --serve          # 起 Web 界面
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .agent import SqlAgent
from .config import load_config
from .execute import connect_ro
from .retrieve import build_value_index
from .schema import load_catalog

ROOT = Path(__file__).resolve().parents[2]


def _fmt(value) -> str:
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    return "" if value is None else str(value)


def _print_table(columns: list[str], rows: list[tuple]) -> None:
    widths = [len(c) for c in columns]
    cells = []
    for row in rows:
        line = [_fmt(v) for v in row]
        cells.append(line)
        for i, text in enumerate(line):
            widths[i] = min(max(widths[i], len(text)), 28)
    print("  " + " | ".join(c.ljust(widths[i]) for i, c in enumerate(columns)))
    print("  " + "-+-".join("-" * w for w in widths))
    for line in cells:
        print("  " + " | ".join(t.ljust(widths[i])[:28] for i, t in enumerate(line)))


def _import(path_str: str, source: str | None, table_prefix: str = "",
            auto_clean: bool = True) -> int:
    from .importer import import_file

    path = Path(path_str)
    if not path.exists():
        print(f"找不到文件：{path}")
        return 1
    try:
        result = import_file(path, source=source, table_prefix=table_prefix,
                             auto_clean=auto_clean)
    except Exception as exc:
        print(f"导入失败：{exc}")
        return 2

    if result.reused:
        print(f"\n{path.name} 之前导入过，复用已有数据源 `{result.source}`"
              f"（{result.rules_count} 条口径规则）")
    else:
        print(f"\n已导入 {path.name} → 数据源 `{result.source}`")
    for table in result.tables:
        cols = "、".join(f"{c['name']}({c['type']})" for c in table["columns"])
        print(f"  表 {table['name']}：{table['rows']:,} 行 × {len(table['columns'])} 列")
        print(f"    列：{cols}")
    if not result.reused and result.rules_count == 0:
        print("\n提示：这个库还没有业务口径（rules 为空），模型只能靠列名猜。")
        print(f"     补规则：{result.metadata_path}")
    for report in getattr(result, "cleaning", []):
        if report.get("changed"):
            print(f"\n清洗「{report['sheet']}」：表头第 {report['header_row'] + 1} 行，"
                  f"删除 {report['removed_rows']} 行合计，转换 {report['converted_cells']} 个数值，"
                  f"补全 {report['filled_cells']} 个合并单元格")
            for warning in report.get("warnings", []):
                print(f"   - {warning}")
    print(f"\n数据库：{result.db_path}")
    print(f"元数据：{result.metadata_path}")
    print("\n下一步：")
    print(f'  python run.py --source {result.source} "一共有多少行数据？"')
    print(f"  python run.py --source {result.source} --serve")
    return 0


def _make_cache(cfg, disabled: bool):
    if disabled:
        return None
    from .cache import SqlCache, metadata_hash
    try:
        return SqlCache(ROOT / "data" / ".cache" / f"{cfg.source}.json",
                        metadata_hash(cfg.metadata_path))
    except Exception:
        return None


def _check(cfg) -> int:
    """模型连通性自检：验证 Key、地址、模型名、返回格式四件事。"""
    from .llm import extract_sql, make_llm

    print(f"\n  地址   {cfg.base_url}")
    print(f"  模型   {cfg.model}")
    print(f"  Key    {'已配置 ' + cfg.api_key[:6] + '…' + cfg.api_key[-4:] if cfg.api_key else '未配置'}")

    if not cfg.has_llm:
        print("\n  跳过：没有配置 API Key（SQLAGENT_API_KEY / DEEPSEEK_API_KEY 任一）。")
        print(f"  请编辑这个文件并填在第一行：{ROOT / '.env'}")
        print("  不配也能用：所有命令加 --mock 走离线回放。\n")
        return 1

    llm = make_llm(cfg)

    # 先问服务端要可用模型列表，避免模型名写错后只得到一个 404
    try:
        models = llm.list_models()
    except Exception:
        models = []
    if models:
        print(f"\n  服务端可用模型（{len(models)} 个）：")
        for name in models[:40]:
            mark = "  ← 当前配置" if name == cfg.model else ""
            print(f"    - {name}{mark}")
        if cfg.model not in models:
            guess = [m for m in models if "flash" in m.lower() or "deepseek" in m.lower()][:8]
            print(f"\n  当前配置的 `{cfg.model}` 不在列表里。")
            if guess:
                print("  候选：" + "、".join(guess))
            print(f"  请修改 {ROOT / '.env'} 里的 SQLAGENT_MODEL 后再试。\n")
            return 4

    started = time.perf_counter()
    try:
        raw = llm.complete("你是 SQL 助手。", "只输出一个查询常量 1 的 SQL，用 ```sql 包裹，不要解释。")
    except Exception as exc:
        print(f"\n  调用失败：{exc}")
        print("  排查：401 = Key 无效；404 = 模型名写错或没有该模型权限；")
        print("        429 = 限流；超时 = 网络或代理问题。\n")
        return 2

    elapsed = (time.perf_counter() - started) * 1000
    print(f"\n  往返 {elapsed:.0f} ms")
    print("\n  ---- 模型原始输出 ----")
    print("  " + (raw or "<空>").replace("\n", "\n  "))

    try:
        sql = extract_sql(raw)
        print("\n  ---- 提取到的 SQL ----")
        print("  " + sql.replace("\n", "\n  "))
    except ValueError as exc:
        print(f"\n  [失败] SQL 提取不出来：{exc}")
        print("  说明模型没按 ```sql 代码块返回，需要调整提示词或加强 extract_sql。\n")
        return 3

    print("\n  自检通过：Key、地址、模型名、返回格式都正常。\n")
    return 0


def _list_traces(limit: int = 10) -> int:
    from .agent import TRACE_DIR
    files = sorted(TRACE_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    if not files:
        print("还没有 trace 记录。先跑一次：python run.py \"各站点 GMV 是多少\"")
        return 1
    print("\n最近的 trace：")
    for path in files:
        question = ""
        try:
            first = path.read_text(encoding="utf-8").splitlines()[0]
            question = json.loads(first).get("question", "")
        except Exception:
            pass
        print(f"  {path.stem}  {question[:40]}")
    print(f"\n回放：python run.py --replay {files[0].stem}")
    return 0


def _replay(trace_id: str) -> int:
    """把一次运行的关键步骤按时间顺序重新打出来。"""
    from .agent import TRACE_DIR

    path = TRACE_DIR / f"{trace_id}.jsonl"
    if not path.exists():
        matches = list(TRACE_DIR.glob(f"*{trace_id}*.jsonl"))
        if not matches:
            print(f"找不到 trace：{trace_id}")
            return _list_traces()
        path = matches[0]

    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    print(f"\n回放 {path.stem}")
    print("=" * 60)
    for event in events:
        step = event.get("step")
        t = event.get("t", 0)
        if step == "start":
            print(f"[{t:>6.2f}s] 问题：{event.get('question', '')}")
        elif step == "metadata_confirmed":
            print(f"[{t:>6.2f}s] 口径确认：{event.get('source')} / {event.get('table')}")
            for key, val in (event.get("changed") or {}).items():
                print(f"           {key}: {val.get('from')} → {val.get('to')}")
        elif step == "guard":
            print(f"[{t:>6.2f}s] 写操作闸门：拦截（未调用模型）")
        elif step == "clarify":
            print(f"[{t:>6.2f}s] 澄清：{event.get('topic')} → {event.get('options')}")
        elif step == "cache_hit":
            print(f"[{t:>6.2f}s] 缓存命中，复用 SQL")
        elif step == "retrieve":
            tables = "、".join(f"{n}({s:.1f})" for n, s in event.get("tables", []))
            print(f"[{t:>6.2f}s] 召回：{tables}")
            if event.get("metrics"):
                print(f"           命中指标：{'、'.join(event['metrics'])}")
        elif step == "generate":
            print(f"[{t:>6.2f}s] 第 {event.get('attempt')} 轮生成…")
        elif step == "sql":
            print(f"[{t:>6.2f}s] SQL：")
            for line in str(event.get("sql", "")).splitlines():
                print("           " + line)
        elif step == "validate_fail":
            print(f"[{t:>6.2f}s] 校验失败 [{event.get('code')}] {event.get('message', '')[:80]}")
        elif step == "consistency":
            print(f"[{t:>6.2f}s] 口径自检命中：{event.get('issues')}")
        elif step == "execute":
            print(f"[{t:>6.2f}s] 执行：{event.get('rows')} 行，{event.get('ms')}ms"
                  + ("（已截断）" if event.get("truncated") else ""))
        elif step == "execute_fail":
            print(f"[{t:>6.2f}s] 执行失败：{event.get('message', '')[:80]}")
        elif step == "extract_fail":
            print(f"[{t:>6.2f}s] 模型没给 SQL：{event.get('message', '')[:60]}")
        elif step == "unsupported":
            print(f"[{t:>6.2f}s] 明确拒答")
        elif step == "end":
            print(f"[{t:>6.2f}s] 结束（{event.get('status')}），总计 {event.get('total_ms')}ms")
    print("=" * 60)
    return 0


def _chat(agent) -> int:
    print("\n多轮模式：输入问题回车，exit 退出。可以直接追问「那去年呢」「只看美国站」。\n")
    history: list[dict] = []
    while True:
        try:
            question = input("问> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not question:
            continue
        if question.lower() in ("exit", "quit", "q"):
            break
        answer = agent.ask(question, history)
        if answer.clarification:
            print(f"  ? {answer.clarification.question}")
            for index, option in enumerate(answer.clarification.options, 1):
                print(f"    {index}. {option.label}")
            continue
        if answer.error:
            print(f"  ✗ {answer.error}\n")
            continue
        if answer.unsupported:
            print(f"  ! {answer.summary}\n")
            continue
        history.append({"question": question, "sql": answer.sql})
        print(f"  SQL: {(answer.sql or '').replace(chr(10), ' ')[:160]}")
        if answer.result:
            print(f"  结果: {answer.result.row_count} 行")
        print(f"  结论: {answer.summary}")
        print(f"  用时 {answer.elapsed_ms:.0f}ms · {answer.usage.get('total_tokens', 0)} tokens\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sqlagent", description="Text-to-SQL 数据分析 Agent")
    parser.add_argument("question", nargs="*", help="要分析的问题")
    parser.add_argument("--mock", action="store_true", help="离线回放模式（不需要 API Key）")
    parser.add_argument("--serve", action="store_true", help="启动 Web 界面")
    parser.add_argument("--port", type=int, default=8000, help="Web 端口")
    parser.add_argument("--import", dest="import_path", metavar="FILE",
                        help="导入 CSV / Excel 表格，注册成可查询的数据源")
    parser.add_argument("--no-clean", action="store_true",
                        help="导入时关闭自动清洗（表头探测/合计行/货币符号）")
    parser.add_argument("--table-prefix", default="",
                        help="给导入的表加前缀，避免与现有库重名（如 raw_）")
    parser.add_argument("--db", default=None, help="数据库路径")
    parser.add_argument("--source", default=None, help="数据源名（见 datasources.json）")
    parser.add_argument("--show-tables", action="store_true", help="只打印召回到的表")
    parser.add_argument("--raw", action="store_true", help="打印模型原始输出（排查格式问题用）")
    parser.add_argument("--check", action="store_true", help="模型连通性自检（填完 Key 先跑这个）")
    parser.add_argument("--no-clarify", action="store_true", help="跳过歧义澄清，直接按默认口径生成")
    parser.add_argument("--no-trace", action="store_true", help="不写 trace 文件")
    parser.add_argument("--chat", action="store_true", help="多轮模式：记住上一轮，支持「那去年呢」这类追问")
    parser.add_argument("--no-cache", action="store_true", help="关闭语义缓存")
    parser.add_argument("--replay", metavar="TRACE_ID", default=None,
                        help="回放一次运行：python run.py --replay 20261129-141158-8b447d")
    parser.add_argument("--list-traces", action="store_true", help="列出最近的 trace")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    args = parser.parse_args(argv)

    if args.import_path:
        return _import(args.import_path, args.source, args.table_prefix,
                       auto_clean=not args.no_clean)
    if args.replay:
        return _replay(args.replay)
    if args.list_traces:
        return _list_traces()

    try:
        cfg = load_config(mock=True if args.mock else None, db_path=args.db,
                          source=args.source)
    except ValueError as exc:
        print(f"[错误] {exc}")
        return 2
    if args.no_clarify:
        from dataclasses import replace
        cfg = replace(cfg, clarify=False)
    if args.no_trace:
        from dataclasses import replace
        cfg = replace(cfg, trace=False)

    if args.serve:
        from .web import serve
        return serve(cfg, args.port)

    if args.check:
        return _check(cfg)

    question = " ".join(args.question).strip()
    if not question and not args.chat:
        parser.print_help()
        return 1

    catalog = load_catalog(cfg.metadata_path)
    conn = connect_ro(cfg.db_path)
    try:
        value_index = build_value_index(conn, catalog)
    finally:
        conn.close()

    agent = SqlAgent(cfg, catalog, value_index, cache=_make_cache(cfg, args.no_cache))

    if args.chat:
        return _chat(agent)

    answer = agent.ask(question)

    if args.json:
        payload = {
            "question": answer.question,
            "sql": answer.sql,
            "summary": answer.summary,
            "error": answer.error,
            "llm": answer.llm,
            "elapsed_ms": answer.elapsed_ms,
            "tables": [{"name": n, "score": round(s, 2)} for n, s in (answer.retrieval.tables if answer.retrieval else [])],
            "columns": answer.result.columns if answer.result else [],
            "rows": answer.result.rows if answer.result else [],
            "row_count": answer.result.row_count if answer.result else 0,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0 if not answer.error else 2

    print(f"\n问题   {answer.question}")
    if answer.retrieval:
        tables = "、".join(f"{n}({s:.1f})" for n, s in answer.retrieval.tables)
        print(f"召回   {tables or '（无）'}")
        if answer.retrieval.matched_terms:
            print(f"命中   {'、'.join(answer.retrieval.matched_terms)}")
    if args.show_tables:
        return 0

    if answer.error:
        print(f"\n失败   {answer.error}")
        for item in answer.failures:
            print(f"       第 {item['attempt']} 轮 [{item['code']}] {item['message'][:100]}")
        if args.raw and answer.raw:
            print("\n模型原始输出：\n" + answer.raw)
        return 2

    if answer.clarification:
        c = answer.clarification
        print(f"\n需要澄清   {c.question}")
        for index, option in enumerate(c.options, 1):
            print(f"  {index}. {option.label}")
            print(f"     └ 选中后追加：{option.append}")
        print("\n把选中的说法加进问题里重跑一次；或加 --no-clarify 跳过直接生成。\n")
        return 3

    if answer.unsupported:
        print(f"\n结论   {answer.summary}\n")
        return 0

    mark = "，缓存命中" if answer.cached else f"，共 {answer.attempts} 轮"
    print(f"\nSQL    ({answer.llm}, {answer.elapsed_ms:.0f}ms{mark})")
    for item in answer.failures:
        print(f"修复   第 {item['attempt']} 轮 [{item['code']}] {item['message'][:100]}")
    for line in (answer.sql or "").splitlines():
        print("       " + line)

    if args.raw and answer.raw:
        print("\n模型原始输出：\n" + answer.raw)

    if answer.result:
        print(f"\n结果   {answer.result.row_count} 行，耗时 {answer.result.elapsed_ms:.0f}ms"
              + ("（已截断）" if answer.result.truncated else ""))
        _print_table(answer.result.columns, answer.result.rows)

    if getattr(answer, "basis", ""):
        print(f"\n{answer.basis}")
    for alt in getattr(answer, "alternatives", []) or []:
        print(f"   其它口径：{alt['label']} = {alt['value']:,.2f}")
    print(f"\n结论   {answer.summary}")
    if answer.advice:
        print("诊断   结果为空，可能的原因：")
        for tip in answer.advice:
            print(f"       - {tip}")
    if answer.chart:
        kind = {"line": "折线图", "bar": "条形图", "pie": "饼图"}.get(answer.chart["type"], "")
        print(f"图表   建议用{kind}（{answer.chart['x']} → {answer.chart['y']}）")
    usage = answer.usage or {}
    if usage.get("total_tokens"):
        print(f"用量   {usage['total_tokens']} tokens（输入 {usage.get('prompt_tokens', 0)} / "
              f"输出 {usage.get('completion_tokens', 0)}），约 ¥{usage.get('cost_cny', 0):.4f}")
    if answer.trace_id:
        print(f"Trace  traces\\{answer.trace_id}.jsonl")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
