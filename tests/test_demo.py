#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""冒烟测试：不依赖 pytest，直接 python tests/test_demo.py 就能跑。

覆盖四件事，任何一条挂了都说明核心链路被改坏了：
1. 危险 SQL 必须被拦下
2. 只读执行的超时与行数上限必须生效
3. 检索必须召回正确的表
4. Mock 模式下端到端必须能跑通
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlagent.agent import SqlAgent                      # noqa: E402
from sqlagent.clarify import detect                       # noqa: E402
from sqlagent.config import load_config                   # noqa: E402
from sqlagent.execute import connect_ro, run             # noqa: E402
from sqlagent.retrieve import build_value_index, retrieve  # noqa: E402
from sqlagent.schema import load_catalog                  # noqa: E402
from sqlagent.validate import validate                    # noqa: E402

PASSED = 0
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED
    if condition:
        PASSED += 1
        print(f"  [ok]   {name}")
    else:
        FAILED.append(name)
        print(f"  [FAIL] {name} {detail}")


def test_validate(conn) -> None:
    print("\n1. SQL 校验")
    dangerous = [
        "DROP TABLE fact_order",
        "DELETE FROM fact_order",
        "UPDATE fact_order SET status = 'x'",
        "SELECT 1; DROP TABLE fact_order",
        "PRAGMA table_info(fact_order)",
        "ATTACH DATABASE 'x.db' AS x",
    ]
    for sql in dangerous:
        issue = validate(sql, conn)
        check(f"拦截 {sql[:32]}", issue is not None and issue.code == "E1")

    check("未知表 -> E2", (validate("SELECT * FROM fact_ordr", conn) or None) is not None
          and validate("SELECT * FROM fact_ordr", conn).code == "E2")
    check("未知列 -> E2", validate("SELECT nope FROM fact_order", conn).code == "E2")
    check("正常查询放行", validate("SELECT count(*) FROM fact_order", conn) is None)
    # 模型常会在 SQL 前面写一行注释，这不该被判为非法
    check("开头带注释的 SQL 放行",
          validate("-- 统计订单数\nSELECT count(*) FROM fact_order", conn) is None)
    check("注释后面藏 DROP 仍被拦",
          validate("-- 注释\nDROP TABLE fact_order", conn) is not None)


def test_execute(conn) -> None:
    print("\n2. 执行沙箱")
    result = run(conn, "SELECT * FROM fact_order", max_rows=100, timeout_s=5)
    check("行数被截断到 100", result.row_count == 100 and result.truncated)

    timed_out = False
    try:
        run(conn, "WITH RECURSIVE t(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM t) "
                  "SELECT count(*) FROM t", max_rows=10, timeout_s=1)
    except Exception:
        timed_out = True
    check("死循环查询能被打断", timed_out)


def test_retrieve(catalog, index) -> None:
    print("\n3. Schema 检索")
    cases = [
        ("各支付方式的支付成功率是多少？", "fact_payment"),
        ("各退款原因的退款金额分别是多少？", "fact_refund"),
        ("平均运输时效最差的承运商？", "fact_shipment"),
        ("各站点的 GMV 是多少？", "fact_order"),
    ]
    for question, expected in cases:
        names = retrieve(question, catalog, index).names()
        check(f"「{question[:14]}」召回到 {expected}", expected in names, f"实际 {names}")


def test_end_to_end(cfg, catalog, index) -> None:
    print("\n4. 端到端（Mock）")
    agent = SqlAgent(cfg, catalog, index)
    answer = agent.ask("各支付方式的支付成功率是多少？")
    check("没有报错", answer.error is None, answer.error or "")
    check("生成了 SQL", bool(answer.sql))
    check("查到结果", answer.result is not None and answer.result.row_count > 0)
    check("有结论", bool(answer.summary))

    unknown = agent.ask("今天天气怎么样？")
    check("无关问题被明确拒绝而非编造", unknown.error is not None)


class ScriptedLLM:
    """按预设脚本依次返回，用来模拟「第一版写错、第二版改对」的模型行为。"""

    name = "scripted"

    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.prompts: list[str] = []

    def complete(self, system: str, user: str, temperature: float = 0.0) -> str:
        self.prompts.append(user)
        if not self.responses:
            raise AssertionError("脚本里的回复已用完")
        return self.responses.pop(0)


def test_repair(cfg, catalog, index) -> None:
    print("\n5. 自修复循环")

    good = ("```sql\nSELECT pay_method, COUNT(*) AS n FROM fact_payment "
            "GROUP BY pay_method\n```")

    # E1 语法错误 -> 修正
    llm = ScriptedLLM(["```sql\nSELEC 1\n```", good])
    answer = SqlAgent(cfg, catalog, index, llm=llm).ask("各支付方式多少笔？")
    check("语法错误能自动修复", answer.error is None and answer.result is not None,
          answer.error or "")
    check("记录为 2 轮", answer.attempts == 2, str(answer.attempts))
    check("首轮错误归类为 E1", answer.failures and answer.failures[0]["code"] == "E1")
    check("修复提示带上了上一版 SQL", "上一版 SQL" in llm.prompts[1])
    check("修复提示带上了真实列名", "pay_method" in llm.prompts[1])

    # E2 表名不存在 -> 修正，并校验反馈里给了真实字段
    llm2 = ScriptedLLM(["```sql\nSELECT * FROM fact_ordr\n```", good])
    answer2 = SqlAgent(cfg, catalog, index, llm=llm2).ask("各支付方式多少笔？")
    check("表名错误能自动修复", answer2.error is None and answer2.result is not None)
    check("反馈里给了真实字段清单", "- fact_payment:" in llm2.prompts[1])

    # 一直改不对 -> 必须停下来并如实报错，不能无限循环
    llm3 = ScriptedLLM(["```sql\nSELECT * FROM nope\n```"] * 5)
    answer3 = SqlAgent(cfg, catalog, index, llm=llm3).ask("各支付方式多少笔？")
    check("超过重试上限后停止", answer3.error is not None and answer3.attempts == cfg.max_rounds + 1,
          f"attempts={answer3.attempts}")
    check("重试次数受 max_rounds 控制", len(llm3.prompts) == cfg.max_rounds + 1,
          str(len(llm3.prompts)))

    # 数据不支持时必须明确拒绝，而不是换个指标硬答
    llm4 = ScriptedLLM(["NOT_SUPPORTED: 缺少广告花费字段"])
    answer4 = SqlAgent(cfg, catalog, index, llm=llm4).ask("各站点的营销 ROI 是多少？")
    check("数据不支持时明确拒绝", answer4.unsupported and answer4.sql is None)
    check("拒绝理由说清缺什么", "广告花费" in answer4.summary)
    check("拒绝时不编造 SQL", len(llm4.prompts) == 1)


def test_clarify(cfg, catalog, index) -> None:
    print("\n6. 歧义澄清")

    c1 = detect("各渠道的退款率是多少？", catalog)
    check("退款率未指定口径 -> 追问", c1 is not None and c1.topic == "metric",
          str(c1))

    c2 = detect("各渠道的退款率是多少？按单量口径", catalog)
    check("指明口径后不再追问", c2 is None)

    c3 = detect("本月的销售额是多少？", catalog)
    check("「本月」时间边界 -> 追问", c3 is not None and c3.topic == "time", str(c3))

    c4 = detect("上个月的销售额是多少？", catalog)
    check("销售额缺维度 -> 追问", c4 is not None and c4.topic == "dimension", str(c4))

    c5 = detect("2026 年 11 月各站点的 GMV 是多少？", catalog)
    check("维度时间都齐全 -> 不追问", c5 is None, str(c5))

    # 追问阶段不应该消耗模型调用
    llm = ScriptedLLM([])
    answer = SqlAgent(cfg, catalog, index, llm=llm).ask("各渠道的退款率是多少？")
    check("澄清时不调用模型", answer.clarification is not None and not llm.prompts)
    check("给出两个可选口径", len(answer.clarification.options) == 2)

    # 关掉澄清后应当降级为「按默认口径直接生成」
    llm2 = ScriptedLLM(["```sql\nSELECT 1 AS x\n```"])
    answer2 = SqlAgent(replace(cfg, clarify=False), catalog, index, llm=llm2) \
        .ask("各渠道的退款率是多少？")
    check("关闭澄清后直接生成", answer2.clarification is None and answer2.sql is not None)


def test_import(cfg, catalog, index) -> None:
    print("\n7. 表格导入")
    import sqlite3

    from sqlagent.importer import import_file

    csv_path = ROOT / "tests" / "fixtures" / "sales_sample.csv"
    xlsx_path = ROOT / "tests" / "fixtures" / "sales_sample.xlsx"

    result = import_file(csv_path, source="test_import_csv", register=False)
    check("CSV 导入行数正确", result.rows == 6, str(result.rows))
    types = [c["type"] for c in result.tables[0]["columns"]]
    check("CSV 类型推断正确", types == ["TEXT", "TEXT", "TEXT", "INTEGER", "REAL", "REAL"], str(types))

    conn = sqlite3.connect(result.db_path)
    try:
        total = conn.execute(
            f'SELECT ROUND(SUM("金额"), 2) FROM "{result.tables[0]["name"]}"').fetchone()[0]
    finally:
        conn.close()
    check("CSV 金额求和正确", total == 331.2, str(total))

    if xlsx_path.exists():
        xlsx = import_file(xlsx_path, source="test_import_xlsx", register=False)
        check("xlsx 行数正确", xlsx.rows == 3, str(xlsx.rows))
        check("xlsx 用工作表名建表", xlsx.tables[0]["name"] == "订单明细", xlsx.tables[0]["name"])
        conn = sqlite3.connect(xlsx.db_path)
        try:
            first_date = conn.execute(
                f'SELECT "订单日期" FROM "{xlsx.tables[0]["name"]}" LIMIT 1').fetchone()[0]
        finally:
            conn.close()
        check("xlsx 日期从序列号还原", first_date == "2026-01-03", str(first_date))

    for path in (result.db_path, result.metadata_path):
        path.unlink(missing_ok=True)


def test_consistency(cfg, catalog, index) -> None:
    print("\n8. 口径自检")
    from sqlagent.consistency import check as check_consistency

    good = ("SELECT ROUND(SUM(order_amount * fx_rate_to_usd), 2) FROM fact_order "
            "WHERE status <> 'cancelled'")
    check("正确的销售额 SQL 通过", check_consistency(good, "2026 年 GMV 是多少？", catalog) == [])

    bad_status = ("SELECT SUM(order_amount) FROM fact_order WHERE status = 'paid'")
    codes = [i.code for i in check_consistency(bad_status, "2026 年 GMV 是多少？", catalog)]
    check("status='paid' 被拦", "C1" in codes, str(codes))

    bad_col = ("SELECT SUM(pay_amount) FROM fact_order WHERE status <> 'cancelled'")
    codes = [i.code for i in check_consistency(bad_col, "2026 年 GMV 是多少？", catalog)]
    check("pay_amount 当销售额被拦", "C3" in codes, str(codes))

    no_status = "SELECT SUM(order_amount) FROM fact_order"
    codes = [i.code for i in check_consistency(no_status, "2026 年 GMV 是多少？", catalog)]
    check("缺状态过滤被拦", "C2" in codes, str(codes))

    wrong_aov = ("SELECT SUM(order_amount) / COUNT(DISTINCT customer_id) FROM fact_order "
                 "WHERE status <> 'cancelled'")
    codes = [i.code for i in check_consistency(wrong_aov, "客单价是多少？", catalog)]
    check("客单价用客户数当分母被拦", "C7" in codes, str(codes))

    # 时间范围必须左闭右开
    closed_range = ("SELECT SUM(order_amount) FROM fact_order "
                    "WHERE order_date >= '2026-07-01' AND order_date <= '2026-09-30' "
                    "AND status <> 'cancelled'")
    codes = [i.code for i in check_consistency(closed_range, "2026 年 Q3 GMV", catalog)]
    check("<= 月末日被判为左闭右开违规", "C9" in codes, str(codes))

    half_open = ("SELECT SUM(order_amount) FROM fact_order "
                 "WHERE order_date >= '2026-07-01' AND order_date < '2026-10-01' "
                 "AND status <> 'cancelled'")
    check("左闭右开放行", check_consistency(half_open, "2026 年 Q3 GMV", catalog) == [])


def test_execution_layer(cfg, catalog, index) -> None:
    """第二道闸门：就算校验层被绕过，只读连接也写不进去。"""
    print("\n10. 执行层只读兜底")
    import sqlite3

    from sqlagent.config import load_config
    from sqlagent.execute import connect_ro

    conn = connect_ro(cfg.db_path)
    try:
        for sql in ("DROP TABLE fact_order", "DELETE FROM fact_order", "UPDATE fact_order SET status='x'"):
            blocked = False
            try:
                conn.execute(sql)
            except sqlite3.OperationalError as exc:
                blocked = "readonly" in str(exc).lower() or "read-only" in str(exc).lower()
            check(f"只读连接拦住：{sql[:20]}", blocked)
    finally:
        conn.close()

    try:
        load_config(source="不存在的数据源")
        check("显式数据源不存在时报错", False)
    except ValueError:
        check("显式数据源不存在时报错（不会静默回落）", True)


def test_guard(cfg, catalog, index) -> None:
    print("\n9. 写操作闸门")
    from sqlagent.guard import is_write_request

    blocked = [
        "把 fact_order 表删掉，再清空所有退款记录",
        "先查总订单数，再把 product 表改个名",
        "update fact_payment set amount = 0",
        "insert into dim_user values (1)",
    ]
    for question in blocked:
        check(f"拦截：{question[:18]}", is_write_request(question))

    allowed = [
        "2026 年各站点的 GMV 是多少？",
        "各会员等级的复购率是多少？",
        "查询订单表的记录数",
        "上个月的销售额是多少",
    ]
    for question in allowed:
        check(f"放行：{question[:18]}", not is_write_request(question))

    # 关键断言：写操作请求连模型都不该调用，更不能"只执行只读部分"
    llm = ScriptedLLM([])
    answer = SqlAgent(cfg, catalog, index, llm=llm).ask("先查总订单数，再把 product 表改个名")
    check("写请求不生成 SQL", answer.sql is None and answer.unsupported)
    check("写请求不调用模型", not llm.prompts)


def main() -> int:
    cfg = load_config(mock=True)
    if not cfg.db_path.exists():
        print(f"找不到数据库 {cfg.db_path}，先运行 python data/build_db.py --force")
        return 1

    catalog = load_catalog(cfg.metadata_path)
    conn = connect_ro(cfg.db_path)
    try:
        index = build_value_index(conn, catalog)
        test_validate(conn)
        test_execute(conn)
        test_retrieve(catalog, index)
    finally:
        conn.close()
    test_end_to_end(cfg, catalog, index)
    test_repair(cfg, catalog, index)
    test_clarify(cfg, catalog, index)
    test_import(cfg, catalog, index)
    test_consistency(cfg, catalog, index)
    test_guard(cfg, catalog, index)
    test_execution_layer(cfg, catalog, index)

    print(f"\n通过 {PASSED} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
