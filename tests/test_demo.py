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


def need_files(*paths) -> bool:
    """依赖本地导入数据的用例：文件不在（如 CI 环境）就跳过。"""
    missing = [str(p) for p in paths if not Path(p).exists()]
    if missing:
        print(f"  [skip] 缺少本地文件：{missing[0]}" + (f" 等 {len(missing)} 个" if len(missing) > 1 else ""))
        return False
    return True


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


def test_granularity(cfg, catalog, index) -> None:
    """P0-1：表粒度 / 状态枚举 / 营收列的声明与自检。"""
    print("\n11. 表粒度与口径声明")
    from sqlagent.consistency import check as check_consistency
    from sqlagent.schema import load_catalog

    shop = load_catalog("datasets/shop_q3/metadata.json")
    orders = shop.tables["orders"]
    check("声明了 item 粒度", orders.granularity == "item")
    check("声明了去重键", orders.grain_key == "order_id")
    check("状态枚举可读", set(orders.excluded_status) == {"cancelled"})

    hotel = load_catalog("datasets/hotel_2026/metadata.json")
    hb = hotel.tables["预订明细"]
    check("酒店声明归期字段=入住日期", hb.time_field == "入住日期")
    check("酒店声明营收列=房费", hb.revenue_column == "房费")

    # DDL 必须把粒度写进去，模型才看得到
    ddl = shop.ddl(["orders"])
    check("DDL 含粒度说明", "明细表" in ddl and "COUNT(DISTINCT order_id)" in ddl)

    # C13：明细表用 COUNT(*) 统计订单数 → 拦截
    bad = "SELECT COUNT(*) AS 订单数 FROM orders WHERE status <> 'cancelled'"
    codes = [i.code for i in check_consistency(bad, "订单数是多少？", shop)]
    check("明细表 COUNT(*) 被拦（C13）", "C13" in codes, str(codes))

    good = "SELECT COUNT(DISTINCT order_id) AS 订单数 FROM orders WHERE status <> 'cancelled'"
    check("COUNT(DISTINCT) 放行", "C13" not in [i.code for i in check_consistency(good, "订单数是多少？", shop)])

    # 客单价分母用明细行数也要拦
    bad2 = "SELECT SUM(pay_amount) / COUNT(*) FROM orders WHERE status <> 'cancelled'"
    check("客单价用 COUNT(*) 被拦", "C13" in [i.code for i in check_consistency(bad2, "客单价是多少？", shop)])

    # C3：销售额引用「不计入营收」的列
    bad3 = "SELECT SUM(服务费) FROM 预订明细 WHERE 预订状态 = '已入住'"
    codes3 = [i.code for i in check_consistency(bad3, "房费收入是多少？", hotel)]
    check("服务费当营收被拦（C3）", "C3" in codes3, str(codes3))

    # C2：聚合类缺状态过滤
    bad4 = "SELECT SUM(房费) FROM 预订明细 WHERE 入住日期 >= '2026-01-01'"
    codes4 = [i.code for i in check_consistency(bad4, "全年房费收入是多少？", hotel)]
    check("缺状态过滤被拦（C2）", "C2" in codes4, str(codes4))

    good4 = ("SELECT SUM(房费) FROM 预订明细 WHERE 预订状态 = '已入住' "
             "AND 入住日期 >= '2026-01-01' AND 入住日期 < '2027-01-01'")
    check("正确口径放行", check_consistency(good4, "全年房费收入是多少？", hotel) == [])

    # 状态分布类问题不应该被要求加状态过滤
    breakdown = "SELECT 订单状态, COUNT(DISTINCT 订单号) FROM 订单明细 GROUP BY 订单状态"
    codes5 = [i.code for i in check_consistency(
        breakdown, "各订单状态的订单数分别是多少？", load_catalog("datasets/ecom_q2/metadata.json"))]
    check("状态分布题不误报状态过滤", "C2" not in codes5, str(codes5))


    # C16：时间归属必须用声明的 time_field
    wrong_time = ("SELECT AVG(julianday(sh.delivered_at) - julianday(o.order_date)) "
                  "FROM fact_shipment sh JOIN fact_order o ON o.order_id = sh.order_id "
                  "WHERE sh.status = 'delivered' AND sh.ship_at >= '2026-01-01' "
                  "AND sh.ship_at < '2027-01-01'")
    codes6 = [i.code for i in check_consistency(wrong_time, "2026 年各站点的平均履约时效是多少？", catalog)]
    check("用 ship_at 归期被拦（C16）", "C16" in codes6, str(codes6))

    right_time = ("SELECT AVG(julianday(sh.delivered_at) - julianday(o.order_date)) "
                  "FROM fact_shipment sh JOIN fact_order o ON o.order_id = sh.order_id "
                  "WHERE sh.status = 'delivered' AND o.order_date >= '2026-01-01' "
                  "AND o.order_date < '2027-01-01'")
    check("用 order_date 归期放行",
          "C16" not in [i.code for i in check_consistency(right_time, "2026 年各站点的平均履约时效是多少？", catalog)])


def test_basis(cfg, catalog, index) -> None:
    """P0-2：口径回显必须来自 metadata + 实际 SQL，且随 SQL 变化。"""
    print("\n12. 口径回显")
    from sqlagent.basis import describe_basis
    from sqlagent.schema import load_catalog

    hotel = load_catalog("datasets/hotel_2026/metadata.json")
    sql = ("SELECT ROUND(SUM(房费),2) FROM 预订明细 WHERE 预订状态 = '已入住' "
           "AND 入住日期 >= '2026-01-01' AND 入住日期 < '2027-01-01'")
    text = describe_basis(sql, hotel, "全年房费收入")
    check("回显营收列", "营收列=房费" in text, text)
    check("回显排除列", "服务费" in text and "优惠金额" in text, text)
    check("回显状态", ("状态=" in text) and ("已入住" in text), text)
    check("回显排除列", "服务费" in text, text)
    check("回显归期与区间", "归期=入住日期" in text and "2026-01-01 ~ 2027-01-01" in text, text)

    # 换状态过滤，回显必须跟着变
    other = ("SELECT SUM(房费) FROM 预订明细 WHERE 预订状态 = '已取消' "
             "AND 入住日期 >= '2026-01-01' AND 入住日期 < '2027-01-01'")
    text2 = describe_basis(other, hotel, "全年房费收入")
    check("状态条件变了回显也变", text2 != text and "已取消" in text2, text2)

    shop = load_catalog("datasets/shop_q3/metadata.json")
    sql2 = "SELECT COUNT(DISTINCT order_id) FROM orders WHERE status <> 'cancelled'"
    text3 = describe_basis(sql2, shop, "订单数")
    check("回显订单数分母", "订单数=去重 order_id" in text3, text3)

    check("无 SQL 时返回空", describe_basis(None, shop) == "")


def test_metadata_confirm(cfg, catalog, index) -> None:
    """口径确认：草稿生成 → 用户确认 → 写回 metadata → 影响后续提问。"""
    print("\n13. 口径确认流程")
    if not need_files("data/imports/hotel_2026.db", "data/imports/ecom_q2.db"):
        return
    import json
    import tempfile
    from pathlib import Path as P

    from sqlagent.importer import apply_draft, build_draft, rules_from_fields

    # 草稿能识别出关键字段
    draft = build_draft(P("data/imports/hotel_2026.db"), "预订明细")
    check("酒店类按房费计营收", draft["revenue_column"] == "房费"
          and draft["revenue_basis"] == "gross_hotel", draft["revenue_column"])
    check("草稿识别状态枚举", "已入住" in draft["status_values"]["计入销售"], str(draft["status_values"]))
    check("草稿识别归期", draft["time_field"] == "入住日期", draft["time_field"])
    check("草稿识别粒度与去重键", draft["granularity"] == "order" and draft["grain_key"] == "预订编号")

    # 规则生成：必须是去重计数 + 状态过滤 + 左闭右开
    rules, checks, metrics = rules_from_fields("t", {
        "revenue_column": "实付金额", "excluded_revenue_columns": ["运费"],
        "status_column": "状态", "status_values": {"计入销售": ["已完成"], "排除": ["已取消"]},
        "time_field": "下单日期", "granularity": "item", "grain_key": "订单号"})
    joined = "\n".join(rules)
    check("规则含去重计数", "COUNT(DISTINCT 订单号)" in joined)
    check("规则含状态枚举", "已取消" in joined and "已完成" in joined)
    check("规则含左闭右开", "左闭右开" in joined)
    check("checks 带营收列与禁用列",
          checks.get("sales_amount_column") == "实付金额"
          and "运费" in checks.get("forbidden_sales_columns", []))
    check("指标生成了销售额", any(m["name"] == "销售额" for m in metrics))

    # apply_draft 写回文件（用工作区临时目录，避开 Windows 沙箱对系统 temp 的删除限制）
    tmp_dir = P("data") / ".tmp_confirm_test"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    if True:
        meta_path = tmp_dir / "m.json"
        meta_path.write_text(json.dumps({
            "tables": {"t": {"name": "t", "comment": "", "columns": []}},
            "rules": ["旧规则（自动推断）"], "checks": {}, "metrics": []}, ensure_ascii=False),
            encoding="utf-8")
        result = apply_draft(meta_path, {
            "table": "t", "revenue_column": "实付金额", "excluded_revenue_columns": ["运费"],
            "status_column": "状态", "status_values": {"计入销售": ["已完成"], "排除": ["已取消"]},
            "time_field": "下单日期", "granularity": "item", "grain_key": "订单号"})
        saved = json.loads(meta_path.read_text(encoding="utf-8"))
        check("写回后可读回营收列", saved["tables"]["t"]["revenue_column"] == "实付金额")
        check("写回后标记 confirmed", saved.get("confirmed") is True)
        check("旧推断规则被替换", "旧规则（自动推断）" not in saved["rules"])
        check("写回后 checks 生效", saved["checks"]["sales_amount_column"] == "实付金额")

    # 金额列单字匹配：原价/总额 这类也能识别
    import sqlite3 as _sqlite3
    price_db = tmp_dir / "price.db"
    if price_db.exists():
        price_db.unlink()
    conn = _sqlite3.connect(price_db)
    conn.execute("CREATE TABLE t (订单号 TEXT, 日期 TEXT, 原价 REAL, 折扣率 REAL)")
    conn.execute("INSERT INTO t VALUES ('A', '2026-01-01', 200, 12.5)")
    conn.commit()
    conn.close()
    price_draft = build_draft(price_db, "t")
    check("原价可识别为营收列", price_draft["revenue_column"] == "原价",
          price_draft["revenue_column"])


    # 单数值列兜底：列名无语义、但全表只有一个数值列时，直接当度量
    import sqlite3 as _sqlite3b
    single_db = tmp_dir / "single_numeric.db"
    if single_db.exists():
        single_db.unlink()
    conn = _sqlite3b.connect(single_db)
    conn.execute("CREATE TABLE t (单号 TEXT, 日期 TEXT, 数值 REAL, 标记 TEXT)")
    conn.execute("INSERT INTO t VALUES ('A', '2026-01-01', 100, 'Y')")
    conn.commit()
    conn.close()
    single = build_draft(single_db, "t")
    check("单数值列兜底为营收", single["revenue_column"] == "数值", single["revenue_column"])
    check("兜底有标记", single["fallback"] == "single_numeric", single["fallback"])


    # 毛额与实付并存时标记歧义，并列出候选
    amb_db = tmp_dir / "ambiguous.db"
    if amb_db.exists():
        amb_db.unlink()
    import sqlite3 as _sq
    conn = _sq.connect(amb_db)
    conn.execute("CREATE TABLE t (订单号 TEXT, 日期 TEXT, 商品金额 REAL, 运费 REAL, 实付金额 REAL)")
    conn.execute("INSERT INTO t VALUES ('A','2026-10-01', 100, 0, 90)")
    conn.commit()
    conn.close()
    amb = build_draft(amb_db, "t")
    check("毛额与实付并存标记歧义", amb["ambiguous_revenue"] is True)
    names = [a["name"] for a in amb["revenue_alternatives"]]
    check("候选里同时有毛额与实付", "商品金额" in names and "实付金额" in names, str(names))


    # 电商类：实付优先（与酒店例外对照）
    ecom_like = tmp_dir / "ecom_like.db"
    if ecom_like.exists():
        ecom_like.unlink()
    import sqlite3 as _sq2
    conn = _sq2.connect(ecom_like)
    conn.execute("CREATE TABLE t (订单号 TEXT, 下单日期 TEXT, 商品金额 REAL, 运费 REAL, "
                 "实付金额 REAL, 订单状态 TEXT)")
    conn.execute("INSERT INTO t VALUES ('A','2026-10-01', 100, 0, 90, '已发货')")
    conn.commit()
    conn.close()
    ecom_draft = build_draft(ecom_like, "t")
    check("电商类按实付计营收", ecom_draft["revenue_column"] == "实付金额"
          and ecom_draft["revenue_basis"] == "net", ecom_draft["revenue_column"])


    # 时间戳归一化
    from sqlagent.cleaner import clean_rows, normalize_date
    check("时间戳归一化", normalize_date("2026-01-02 10:00") == "2026-01-02")
    check("斜杠时间戳归一化", normalize_date("2026/1/2 14:30") == "2026-01-02")
    check("点分隔归一化", normalize_date("2026.01.02") == "2026-01-02")
    check("中文日期带时间", normalize_date("2026年1月2日 14:30") == "2026-01-02")
    check("非法日期返回 None", normalize_date("2026-02-30") is None)
    check("普通文本返回 None", normalize_date("不是日期") is None)

    ts_rows = [["日期", "金额"], ["2026/1/2 14:30", 100], ["2026.01.03", 200],
               ["2026-02-30", 300]]
    ts_clean, ts_report = clean_rows(ts_rows, "ts")
    check("时间戳清洗后是纯日期", ts_clean[1][0] == "2026-01-02" and ts_clean[2][0] == "2026-01-03")
    check("非法日期进日志", "2026-02-30" in ts_report.unparsed_dates, str(ts_report.unparsed_dates))

    # 按取值识别日期列（列名不含日期词）
    import sqlite3 as _sq3
    date_db = tmp_dir / "datecol.db"
    if date_db.exists():
        date_db.unlink()
    conn = _sq3.connect(date_db)
    conn.execute("CREATE TABLE t (单号 TEXT, 业务时间 TEXT, 金额 REAL)")
    conn.execute("INSERT INTO t VALUES ('A', '2026-04-01 10:00', 100)")
    conn.execute("INSERT INTO t VALUES ('B', '2026/4/2 14:30', 200)")
    conn.commit()
    conn.close()
    date_draft = build_draft(date_db, "t")
    check("按取值识别归期列", date_draft["time_field"] == "业务时间", date_draft["time_field"])


    # 恒等式候选裁剪：宽表也要在预算内完成
    import time as _time
    import sqlite3 as _sq4
    wide_db = tmp_dir / "wide.db"
    if wide_db.exists():
        wide_db.unlink()
    conn = _sq4.connect(wide_db)
    money_cols = ["商品金额", "房费", "运费", "服务费", "优惠金额", "折扣金额",
                  "成本", "税额", "手续费", "运费2", "其它金额", "备用金额"]
    conn.execute("CREATE TABLE t (单号 TEXT, " + ", ".join(f"{c} REAL" for c in money_cols) + ")")
    conn.execute("INSERT INTO t VALUES ('A', " + ", ".join("100" for _ in money_cols) + ")")
    conn.commit(); conn.close()
    from sqlagent.semantics import classify, find_identities
    wide_cols = [{"name": "单号", "type": "TEXT"}] + [{"name": c, "type": "REAL"} for c in money_cols]
    groups = classify(money_cols)
    check("金额列按语义分类", "运费" in groups["fee"] and "优惠金额" in groups["discount"]
          and "商品金额" in groups["income"] and "单价" not in groups["income"], str(groups))
    wconn = _sq4.connect(f"file:{wide_db.as_posix()}?mode=ro", uri=True)
    started = _time.monotonic()
    find_identities(wconn, "t", wide_cols)
    elapsed = _time.monotonic() - started
    wconn.close()
    check("宽表恒等式限时完成", elapsed < 1.0, f"{elapsed:.3f}s")


    # 模板只套用真实存在的列（跨库套模板不能写坏口径）
    from sqlagent.templates import apply_to_draft
    fake = {"table": "t", "rows": 3, "columns": ["单据编号", "开票日期", "含税金额(元)", "订单状态"],
            "revenue_column": "含税金额(元)", "status_column": "订单状态", "excluded_revenue_columns": [],
            "status_values": {"计入销售": ["已开票"], "排除": [], "单列": []},
            "time_field": "开票日期", "granularity": "item", "grain_key": "单据编号"}
    templated = apply_to_draft(fake, "跨境电商订单（标准）")
    check("模板不覆盖不存在的列", templated["revenue_column"] == "含税金额(元)",
          templated["revenue_column"])
    check("模板不写入英文状态列", templated["status_column"] == "订单状态", templated.get("status_column"))
    check("模板记录被丢弃的字段", any("order_amount" in x for x in templated.get("template_dropped", [])),
          str(templated.get("template_dropped")))

    # 未识别状态默认计入销售（不能静默丢掉有效订单）
    from sqlagent.importer import _classify_status
    check("已收款默认计入", _classify_status("已收款") == "计入销售", _classify_status("已收款"))
    check("已开票默认计入", _classify_status("已开票") == "计入销售", _classify_status("已开票"))
    check("已作废排除", _classify_status("已作废") == "排除")
    check("已退货排除（收入冲回）", _classify_status("已退货") == "排除", _classify_status("已退货"))
    check("已退款仍单列", _classify_status("已退款") == "单列")

    # C21：SQL 里的值必须真实存在（用 B2B 表：状态是中文）
    from sqlagent.consistency import check as _check21
    from sqlagent.schema import load_catalog as _load_cat
    b2b_meta = P("data/imports/启明办公_2026上半年_B2B销售明细_可上传-metadata.json")
    if b2b_meta.exists():
        b2b = _load_cat(b2b_meta)
        known = {("销售明细", "订单状态"): {"已开票", "已收款", "已退货", "已作废"}}
        bad_sql = "SELECT SUM(\"含税金额(元)\") FROM 销售明细 WHERE 订单状态 IN ('paid','shipped')"
        codes21 = [i.code for i in _check21(bad_sql, "销售额是多少？", b2b, known_values=known)]
        check("不存在的状态值被拦（C21）", "C21" in codes21, str(codes21))
        good_sql = "SELECT SUM(\"含税金额(元)\") FROM 销售明细 WHERE 订单状态 IN ('已开票','已收款')"
        check("真实状态值放行", "C21" not in [i.code for i in
                                     _check21(good_sql, "销售额是多少？", b2b, known_values=known)])


    # apply_draft 拒绝不存在的列名（模板不要把别的表的口径写进来）
    tmp_meta = tmp_dir / "guard-meta.json"
    tmp_meta.write_text(json.dumps({"tables": {"t": {
        "columns": [{"name": "单据编号", "type": "TEXT"}, {"name": "含税金额(元)", "type": "REAL"},
                    {"name": "订单状态", "type": "TEXT"}],
        "revenue_column": "含税金额(元)", "status_field": "订单状态",
        "status_values": {"计入销售": ["已开票"], "排除": [], "单列": []},
        "time_field": "", "granularity": "order", "grain_key": "单据编号",
        "excluded_revenue_columns": []}}, "rules": [], "metrics": []}, ensure_ascii=False), encoding="utf-8")
    res = apply_draft(tmp_meta, {"table": "t", "revenue_column": "order_amount",
                                 "status_column": "status",
                                 "status_values": {"计入销售": ["paid"]}, "grain_key": "order_id"})
    saved = json.loads(tmp_meta.read_text(encoding="utf-8"))["tables"]["t"]
    check("模板列名被拒：营收列保持", saved["revenue_column"] == "含税金额(元)", saved["revenue_column"])
    check("模板列名被拒：状态列保持", saved["status_field"] == "订单状态", saved["status_field"])
    check("模板列名被拒：状态枚举不写入", saved["status_values"]["计入销售"] == ["已开票"],
          str(saved["status_values"]))
    check("丢弃字段有记录", any("order_amount" in d for d in res.get("dropped", [])),
          str(res.get("dropped")))

    for leftover in tmp_dir.glob("*"):
        try:
            leftover.unlink()
        except OSError:
            pass


    # 新增约束：状态枚举默认分类
    hotel_draft = build_draft(P("data/imports/hotel_2026.db"), "预订明细")
    check("待入住默认归入排除", "待入住" in hotel_draft["status_values"]["排除"],
          str(hotel_draft["status_values"]))
    check("单列不自动分配", hotel_draft["status_values"]["单列"] == [])
    check("已入住计入销售", "已入住" in hotel_draft["status_values"]["计入销售"])

    # 粒度阈值分支：>1.2 判明细，否则订单
    item_draft = build_draft(P("data/imports/ecom_q2.db"), "订单明细")
    check("明细表判为 item", item_draft["granularity"] == "item", item_draft["granularity"])
    check("订单表判为 order", hotel_draft["granularity"] == "order", hotel_draft["granularity"])

    # 无状态列：字段置空，不报错
    import sqlite3
    no_status_db = tmp_dir / "nostatus.db"
    if no_status_db.exists():
        no_status_db.unlink()
    conn = sqlite3.connect(no_status_db)
    conn.execute("CREATE TABLE t (订单号 TEXT, 金额 REAL, 日期 TEXT)")
    conn.execute("INSERT INTO t VALUES ('A', 10, '2026-01-01')")
    conn.commit()
    conn.close()
    plain = build_draft(no_status_db, "t")
    check("无状态列时状态字段为空",
          plain["status_column"] == "" and plain["status_values"]["排除"] == [])

    # 人工规则保护：自定义的双口径规则不能被自动规则覆盖
    manual_meta = tmp_dir / "manual.json"
    manual_meta.write_text(json.dumps({
        "tables": {"t": {"name": "t", "comment": "", "columns": []}},
        "rules": ["T16：客单价要同时给出含取消单和不含取消单两种口径（人工规则）"],
        "checks": {}, "metrics": []}, ensure_ascii=False), encoding="utf-8")
    fields = {"table": "t", "revenue_column": "实付金额", "excluded_revenue_columns": [],
              "status_column": "状态", "status_values": {"计入销售": ["已完成"], "排除": ["已取消"]},
              "time_field": "下单日期", "granularity": "item", "grain_key": "订单号"}
    apply_draft(manual_meta, fields)
    apply_draft(manual_meta, fields)          # 再应用一次，验证不会重复追加
    saved2 = json.loads(manual_meta.read_text(encoding="utf-8"))
    manual_rules = [r for r in saved2["rules"] if "人工规则" in r]
    check("人工规则被保留", len(manual_rules) == 1, str(saved2["rules"]))
    check("自动规则未重复追加",
          len([r for r in saved2["rules"] if r.startswith("销售额 / 营收")]) == 1)


    # 营收列加固：运费 + 折扣同时存在时仍取毛额
    fee_db = tmp_dir / "fee_and_discount.db"
    if fee_db.exists():
        fee_db.unlink()
    conn = sqlite3.connect(fee_db)
    conn.execute("CREATE TABLE t (订单号 TEXT, 商品金额 REAL, 运费 REAL, 折扣金额 REAL, "
                 "状态 TEXT, 下单日期 TEXT)")
    conn.execute("INSERT INTO t VALUES ('A', 200, 10, 20, '已完成', '2026-01-01')")
    conn.execute("INSERT INTO t VALUES ('B', 300, 0, 30, '已完成', '2026-01-02')")
    conn.commit()
    conn.close()
    fee_draft = build_draft(fee_db, "t")
    check("运费+折扣并存时取毛额", fee_draft["revenue_column"] == "商品金额",
          fee_draft["revenue_column"])

    for leftover in tmp_dir.glob("*"):
        try:
            leftover.unlink()
        except OSError:
            pass


    # 多表 JOIN：所有参与表的条件都要合并回显
    from sqlagent.basis import describe_basis as _describe
    join_sql = ("SELECT s.site_name, COUNT(DISTINCT r.order_id) FROM fact_refund r "
                "JOIN fact_order o ON o.order_id = r.order_id JOIN dim_site s ON s.site_id = o.site_id "
                "WHERE r.refund_at >= '2026-01-01' AND r.refund_at < '2027-01-01' "
                "AND o.status <> 'cancelled' AND o.order_date >= '2026-01-01'")
    join_text = _describe(join_sql, catalog, "2026 各站点退款订单数")
    check("多表回显包含退款表", "fact_refund." in join_text, join_text)
    check("多表回显包含订单表", "fact_order." in join_text, join_text)


    # C19：退款率分子分母时间口径必须一致
    from sqlagent.consistency import check as check_consistency
    mixed = ("WITH r AS (SELECT order_id FROM fact_refund WHERE refund_at >= '2026-01-01' "
             "GROUP BY order_id), o AS (SELECT * FROM fact_order WHERE order_date >= '2026-01-01' "
             "AND status <> 'cancelled') SELECT COUNT(DISTINCT r.order_id) * 100.0 / "
             "COUNT(DISTINCT o.order_id) FROM o LEFT JOIN r ON r.order_id = o.order_id")
    codes19 = [i.code for i in check_consistency(mixed, "各站点退款率是多少？", catalog)]
    check("退款率混用时间口径被拦（C19）", "C19" in codes19, str(codes19))

    cohort = ("SELECT s.site_name, 100.0 * COUNT(DISTINCT r.order_id) / COUNT(DISTINCT o.order_id) "
              "FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id "
              "LEFT JOIN fact_refund r ON r.order_id = o.order_id "
              "WHERE o.status <> 'cancelled' AND substr(o.order_date, 1, 4) = '2026' GROUP BY 1")
    check("同源口径放行", "C19" not in [i.code for i in
                                  check_consistency(cohort, "各站点退款率是多少？", catalog)])


    # C20：退款率不能只统计单一状态（分母被缩小）
    from sqlagent.consistency import check as _check
    ref_cat = __import__("sqlagent.schema", fromlist=["load_catalog"]).load_catalog(
        "data/imports/母婴连锁_2026上半年_销售明细_可上传-metadata.json")
    narrow = ("SELECT COUNT(DISTINCT CASE WHEN 订单状态='已退款' THEN 单据编号 END) * 100.0 / "
              "COUNT(DISTINCT 单据编号) FROM 销售明细 WHERE 订单状态 = '已完成'")
    check("退款率只统计已完成被拦（C20）",
          any(i.code == "C20" for i in _check(narrow, "退款率是多少？（按订单数计）", ref_cat)))
    wide = ("SELECT COUNT(DISTINCT CASE WHEN 订单状态='已退款' THEN 单据编号 END) * 100.0 / "
            "COUNT(DISTINCT 单据编号) FROM 销售明细 WHERE 订单状态 IN ('已完成','已退款')")
    check("退款率 IN 写法放行",
          not any(i.code == "C20" for i in _check(wide, "退款率是多少？（按订单数计）", ref_cat)))


def test_cleaner(cfg, catalog, index) -> None:
    """上传预处理：表头探测、合计行、货币/百分比、合并单元格。"""
    print("\n14. 上传清洗")
    from sqlagent.cleaner import clean_number, clean_rows, detect_header

    rows = [
        ["某某公司 2026 年销售明细"],
        ["订单号", "门店", "金额", "占比"],
        ["A1", "甲店", "¥1,234.50", "12.5%"],
        ["A2", None, "2,000", "30%"],
        ["合计", None, "3234.5", "42.5%"],
    ]
    cleaned, report = clean_rows(rows, "销售")
    check("表头探测跳过标题行", report.header_row == 1 and cleaned[0][0] == "订单号")
    check("合计行被剔除", any("合计" in str(r[0]) for r in cleaned) is False)
    check("货币与千分位转数值", cleaned[1][2] == 1234.5 and cleaned[2][2] == 2000)
    check("百分比转数值", cleaned[1][3] == 12.5)
    check("合并单元格补全", cleaned[2][1] == "甲店")
    check("报告记录变更", report.changed and report.converted_cells >= 3)

    check("纯数字原样", clean_number(120) == 120)
    check("负数括号", clean_number("(1,200)") == -1200)
    check("非数字不变", clean_number("甲店") == "甲店")

    # 干净表不应被改动
    clean_table = [["日期", "金额"], ["2026-01-01", 100], ["2026-01-02", 200]]
    _, clean_report = clean_rows(clean_table, "干净")
    check("干净表零改动", not clean_report.changed)

    check("表头探测取首行（无标题时）", detect_header(clean_table) == 0)


def test_templates(cfg, catalog, index) -> None:
    """口径模板：保存、列出、预填充、删除。"""
    print("\n15. 口径模板")
    from sqlagent.templates import (apply_to_draft, delete_template, list_templates,
                                    save_template)

    fields = {"revenue_column": "实付金额", "excluded_revenue_columns": ["运费"],
              "status_column": "状态", "status_values": {"计入销售": ["已完成"], "排除": ["已取消"]},
              "time_field": "下单日期", "granularity": "item", "grain_key": "订单号"}
    save_template("单元测试模板", fields)
    check("模板已保存", "单元测试模板" in list_templates())

    draft = {"table": "t", "revenue_column": "金额", "granularity": "order"}
    merged = apply_to_draft(draft, "单元测试模板")
    check("模板覆盖营收列", merged["revenue_column"] == "实付金额")
    check("模板覆盖粒度", merged["granularity"] == "item")
    check("模板不动表名", merged["table"] == "t")
    check("未知模板不改动", apply_to_draft(draft, "不存在的模板") == draft)

    check("模板可删除", delete_template("单元测试模板") is True)
    check("删除后不存在", "单元测试模板" not in list_templates())


def test_traceview(cfg, catalog, index) -> None:
    """Trace 检索：列表、摘要、按关键词过滤、读取详情。"""
    print("\n16. Trace 检索")
    from pathlib import Path as P

    from sqlagent.traceview import list_traces, load_trace

    items = list_traces(limit=5)
    check("能列出 trace", isinstance(items, list))
    if items:
        first = items[0]
        check("摘要含 id 与事件数", bool(first["id"]) and first["events"] > 0)
        check("摘要含时间", len(first["modified"]) == 19)
        detail = load_trace(first["id"])
        check("能读取详情", detail and detail["events"][0].get("step") == "start")
        filtered = list_traces(query="不存在的关键词xyz", limit=5)
        check("关键词过滤生效", filtered == [])

        today = first["modified"][:10]
        same_day = list_traces(limit=5, start=today, end=today)
        check("按日期过滤命中当天", all(i["modified"][:10] == today for i in same_day),
              str(len(same_day)))
        check("未来日期过滤为空", list_traces(limit=5, start="2099-01-01") == [])

    # 关闭清洗时保留原始表头
    from sqlagent.importer import import_file as _import
    messy = P("data/imports/_demo/messy_sales.xlsx")
    if messy.exists():
        raw_result = _import(messy, source="noclean_unit", auto_clean=False, register=False)
        raw_cols = [c["name"] for c in raw_result.tables[0]["columns"]]
        check("关闭清洗保留原始表头", "列2" in raw_cols or "创锋" in raw_cols[0],
              str(raw_cols[:2]))


def test_field_dictionary(cfg, catalog, index) -> None:
    """字段词典：人工绑定后，同名列在别的表里也能自动识别。"""
    print("\n17. 字段词典")
    import sqlite3
    from pathlib import Path as P

    from sqlagent.fields import all_fields, remember
    from sqlagent.importer import build_draft

    tmp = P("data") / ".tmp_dict_test"
    tmp.mkdir(parents=True, exist_ok=True)
    db = tmp / "dict.db"
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (单号 TEXT, 日期 TEXT, 数值 REAL, 数量 REAL, 标记 TEXT)")
    conn.execute("INSERT INTO t VALUES ('A', '2026-01-01', 100, 3, 'Y')")
    conn.commit()
    conn.close()

    plain = build_draft(db, "t")
    check("无语义列名时进入手动模式", plain["manual_mode"] is True)
    check("列出全部数值列", "数值" in plain["numeric_columns"])

    remember("数值", "revenue")
    after = build_draft(db, "t")
    check("词典生效后自动识别营收列", after["revenue_column"] == "数值", after["revenue_column"])
    check("词典已持久化", all_fields().get("数值") == "revenue")

    for leftover in tmp.glob("*"):
        try:
            leftover.unlink()
        except OSError:
            pass


def test_session(cfg, catalog, index) -> None:
    """会话上下文：只继承指标/时间/维度，不堆积历史。"""
    print("\n18. 会话上下文")
    from sqlagent.session import context_hint, extract_from_sql, get, save

    prev = {"metric": "GMV", "time_range": "2026-01-01 ~ 2026-07-01",
            "dimensions": ["channel"]}
    hint = context_hint(prev, "再按会员分层")
    check("追问继承指标", "GMV" in hint, hint)
    check("追问继承时间", "2026-01-01" in hint, hint)
    check("追问提示追加维度", "追加新维度" in hint, hint)
    check("新问题带自己的时间则不继承", context_hint(prev, "2025 年各渠道 GMV") == "")
    check("无上下文返回空", context_hint({}, "随便问问") == "")

    extracted = extract_from_sql(
        "SELECT city, SUM(x) FROM t WHERE d>='2026-01-01' AND d<'2026-07-01' "
        "GROUP BY city ORDER BY 2 DESC")
    check("抽取时间范围", extracted["time_range"] == "2026-01-01 ~ 2026-07-01")
    check("抽取分组维度", extracted["dimensions"] == ["city"])

    save("unit-test-session", {"metric": "GMV"})
    check("会话可持久化", get("unit-test-session").get("metric") == "GMV")


def test_structural_clarify(cfg, catalog, index) -> None:
    """结构化澄清：只问必须问的，可选补充不打断。"""
    print("\n19. 结构化澄清")
    from sqlagent.clarify import optional_hints, structural

    check("没指标只问数值 -> 必须澄清", structural("一共多少？", catalog) is not None)
    check("有指标 -> 不追问", structural("各渠道的 GMV 是多少？", catalog) is None)
    check("提到列名 -> 不追问", structural("2026 年的订单金额是多少？", catalog) is None)

    hints = optional_hints("GMV 是多少", catalog)
    check("可选提示包含维度", any("维度" in h for h in hints), str(hints))
    check("可选提示不阻断", isinstance(hints, list))


def test_basis_injection(cfg, catalog, index) -> None:
    """口径注入：营收优先净额、状态白名单、确认后硬校验 C17/C18。"""
    print("\n20. 口径注入")
    import json
    import sqlite3
    from pathlib import Path as P

    from sqlagent.consistency import check as check_consistency
    from sqlagent.importer import apply_draft, build_draft, rules_from_fields

    tmp = P("data") / ".tmp_inject_test"
    tmp.mkdir(parents=True, exist_ok=True)
    db = tmp / "t.db"
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (订单号 TEXT, 日期 TEXT, 商品金额 REAL, 运费 REAL, "
                 "实付金额 REAL, 状态 TEXT)")
    for row in [("A", "2026-10-01", 100, 0, 90, "已发货"),
                ("B", "2026-10-02", 200, 0, 180, "已退款"),
                ("C", "2026-10-03", 300, 0, 270, "已取消")]:
        conn.execute("INSERT INTO t VALUES (?,?,?,?,?,?)", row)
    conn.commit()
    conn.close()

    draft = build_draft(db, "t")
    check("营收默认取实付（净额优先）", draft["revenue_column"] == "实付金额", draft["revenue_column"])
    check("商品金额进入排除候选", "商品金额" in draft["excluded_revenue_columns"])
    check("已发货计入销售", "已发货" in draft["status_values"]["计入销售"])
    check("已退款归入单列", "已退款" in draft["status_values"]["单列"])
    check("已取消归入排除", "已取消" in draft["status_values"]["排除"])

    rules, checks, _ = rules_from_fields("t", {
        "revenue_column": "实付金额", "excluded_revenue_columns": ["商品金额"],
        "status_column": "状态",
        "status_values": {"计入销售": ["已发货"], "排除": ["已取消"], "单列": ["已退款"]},
        "time_field": "日期", "granularity": "order", "grain_key": "订单号"})
    joined = "\n".join(rules)
    check("规则要求显式 IN 状态", "IN (\'已发货\', \'已退款\')" in joined or "IN ('已发货', '已退款')" in joined, joined[:200])
    check("检查项要求状态 IN", checks.get("status_filter", "").startswith("状态 IN"),
          checks.get("status_filter"))

    # 矛盾校验
    meta_path = tmp / "m.json"
    meta_path.write_text(json.dumps({"tables": {"t": {"name": "t"}}, "rules": []},
                                    ensure_ascii=False), encoding="utf-8")
    try:
        apply_draft(meta_path, {"table": "t", "revenue_column": "实付金额",
                                "excluded_revenue_columns": ["实付金额"]})
        check("营收列同时被排除时报错", False)
    except ValueError:
        check("营收列同时被排除时报错", True)

    # 确认后的硬校验
    catalog2 = __import__("sqlagent.schema", fromlist=["load_catalog"]).load_catalog(meta_path) \
        if False else None
    apply_draft(meta_path, {"table": "t", "revenue_column": "实付金额",
                            "excluded_revenue_columns": ["商品金额"],
                            "status_column": "状态",
                            "status_values": {"计入销售": ["已发货"], "排除": ["已取消"],
                                              "单列": ["已退款"]},
                            "time_field": "日期", "granularity": "order",
                            "grain_key": "订单号"})
    from sqlagent.schema import load_catalog as _load
    cat = _load(meta_path)
    bad_revenue = "SELECT SUM(商品金额) FROM t WHERE 状态 IN ('已发货','已退款')"
    bad_status = "SELECT SUM(实付金额) FROM t WHERE 状态 <> '已取消'"
    good = "SELECT SUM(实付金额) FROM t WHERE 状态 IN ('已发货','已退款')"
    check("用错营收列被 C17 拦", any(i.code in ("C17", "C3") for i in
                                check_consistency(bad_revenue, "总销售额是多少？", cat)))
    check("排除式状态被 C18 拦", any(i.code == "C18" for i in
                              check_consistency(bad_status, "总销售额是多少？", cat)))
    check("正确口径放行", check_consistency(good, "总销售额是多少？", cat) == [])

    for leftover in tmp.glob("*"):
        try:
            leftover.unlink()
        except OSError:
            pass


    # 会话上下文写入（流式与普通路径共用同一个 helper）
    from types import SimpleNamespace
    from sqlagent.session import get as _get
    from sqlagent.web import Handler

    _cat = catalog

    class _FakeAgent:
        cfg = SimpleNamespace(source="unit")
        catalog = _cat

    handler = Handler.__new__(Handler)
    handler.agent = _FakeAgent()
    answer = SimpleNamespace(sql="SELECT 1 FROM t WHERE d >= '2026-01-01' AND d < '2026-07-01' GROUP BY city")
    handler._remember_session("unit-stream-session", "各城市 GMV", answer)
    saved = _get("unit-stream-session")
    check("流式路径也写会话上下文", saved.get("source") == "unit", str(saved))
    check("会话记录时间范围", "2026-01-01" in (saved.get("time_range") or ""), str(saved))
    check("会话记录分组维度", saved.get("dimensions") == ["city"], str(saved))


    # 单题总耗时上限：重试不应无限拖长
    from dataclasses import replace as _replace
    tight = _replace(cfg, max_seconds=0.001, max_rounds=2)
    llm_slow = ScriptedLLM(["NOT_SUPPORTED: 缺少广告花费字段", "SELECT 1", "SELECT 1"])
    slow_answer = SqlAgent(tight, catalog, index, llm=llm_slow).ask("各站点 GMV 是多少？")
    check("超时后放弃重试", "超时" in (slow_answer.error or "") or slow_answer.attempts <= 2,
          str(slow_answer.error))


def test_semantics(cfg, catalog, index) -> None:
    """数据语义：恒等式发现、备选口径、一句话纠正、内置模板。"""
    print("\n21. 数据语义与纠正")
    import sqlite3
    from pathlib import Path as P

    from sqlagent.correct import parse_correction
    from sqlagent.semantics import find_identities
    from sqlagent.templates import list_templates

    tmp = P("data") / ".tmp_sem_test"
    tmp.mkdir(parents=True, exist_ok=True)
    db = tmp / "s.db"
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (单号 TEXT, 商品金额 REAL, 运费 REAL, 优惠金额 REAL, 实付金额 REAL)")
    # 运费=20、优惠=5 → 实付=115；用这组数据避免出现「商品+优惠=实付」的巧合
    for i in range(5):
        conn.execute("INSERT INTO t VALUES (?, 100, 20, 5, 115)", (f"A{i}",))
    conn.commit()
    conn.close()

    cols = [{"name": n, "type": ty} for n, ty in
            [("单号", "TEXT"), ("商品金额", "REAL"), ("运费", "REAL"),
             ("优惠金额", "REAL"), ("实付金额", "REAL")]]
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    identities = [i.text for i in find_identities(conn, "t", cols)]
    conn.close()
    check("发现 实付=商品+运费−优惠",
          any(x.replace(" ", "").replace("−", "-") in
              ("实付金额=商品金额+运费-优惠金额", "实付金额=运费+商品金额-优惠金额")
              for x in identities), str(identities))

    fields = {"revenue_column": "实付金额", "excluded_revenue_columns": ["商品金额", "运费"],
              "status_column": "订单状态",
              "status_values": {"计入销售": ["已完成"], "排除": ["已取消"], "单列": ["已退款"]},
              "time_field": "下单日期"}
    names = ["订单号", "下单日期", "商品金额", "运费", "实付金额", "订单状态"]
    upd, notes = parse_correction("用商品金额", fields, names)
    check("一句话换营收列", upd.get("revenue_column") == "商品金额", str(upd))
    upd2, _ = parse_correction("算上退款", fields, names)
    check("一句话把退款计入", "已退款" in (upd2.get("status_values") or {}).get("计入销售", []), str(upd2))
    upd3, _ = parse_correction("不含运费", fields, names)
    check("一句话排除运费", "运费" in (upd3.get("excluded_revenue_columns") or []), str(upd3))

    check("内置模板可用", "门店零售（标准）" in list_templates())

    for leftover in tmp.glob("*"):
        try:
            leftover.unlink()
        except OSError:
            pass


def test_preferences(cfg, catalog, index) -> None:
    """口径偏好：覆盖营收列/状态，不动 metadata 文件。"""
    if not need_files("data/imports/电商销售_2026Q4_脏数据版-metadata.json"):
        return
    print("\n22. 口径偏好")
    from sqlagent.preferences import apply_to_catalog, clear, get, set_preference
    from sqlagent.schema import load_catalog

    cat = load_catalog("data/imports/电商销售_2026Q4_脏数据版-metadata.json")
    before = cat.tables["订单明细"].revenue_column
    set_preference("unit_pref", "revenue_column", "商品金额")
    set_preference("unit_pref", "status_included", ["已发货"])
    merged = apply_to_catalog(cat, "unit_pref")
    table = merged.tables["订单明细"]
    check("偏好覆盖营收列", table.revenue_column == "商品金额", table.revenue_column)
    check("原营收列进排除", before in table.excluded_revenue_columns, str(table.excluded_revenue_columns))
    check("偏好覆盖状态集合", list(table.status_included) == ["已发货"], str(table.status_included))
    check("原 catalog 未被修改", cat.tables["订单明细"].revenue_column == before)
    check("偏好已持久化", get("unit_pref").get("revenue_column") == "商品金额")
    clear("unit_pref")
    check("清除后无偏好", get("unit_pref") == {})


def test_multi_sheet(cfg, catalog, index) -> None:
    """多 sheet 导入：每张表都要有自己的口径声明与规则。"""
    print("\n23. 多 sheet 声明隔离")
    import json
    from pathlib import Path as P

    from sqlagent.importer import apply_draft, import_file

    src = P("eval/demo/multi_sheet_test.xlsx")
    if not src.exists():
        print("  [skip] 缺少多 sheet 测试文件")
        return
    name = "unit_multi_sheet"
    reg_p = P("datasources.json")
    reg = json.loads(reg_p.read_text(encoding="utf-8"))
    reg.pop(name, None)
    reg_p.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_path = P(f"data/imports/{name}-metadata.json")
    meta_path.unlink(missing_ok=True)

    result = import_file(src, source=name, register=False, dedupe=False)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    tables = list(meta["tables"])
    check("导入两张表", len(tables) >= 2, str(tables))
    for tname in tables:
        decl = meta["tables"][tname]
        check(f"{tname} 有营收声明", bool(decl.get("revenue_column")), str(decl.get("revenue_column")))
        check(f"{tname} 有状态声明", bool(decl.get("status_field")), str(decl.get("status_field")))
    check("规则按表存放", set((meta.get("rules_by_table") or {})) == set(tables),
          str(list((meta.get("rules_by_table") or {}))))

    # 确认其中一张表，另一张的声明不能被清空
    other = tables[1]
    before = dict(meta["tables"][other])
    apply_draft(meta_path, {"table": tables[0], "revenue_column": "实付金额",
                            "excluded_revenue_columns": ["商品金额"]})
    after = json.loads(meta_path.read_text(encoding="utf-8"))
    check("确认一张表不清空另一张",
          after["tables"][other].get("status_field") == before.get("status_field"),
          str(after["tables"][other].get("status_field")))
    check("另一张表规则仍在", other in (after.get("rules_by_table") or {}))
    meta_path.unlink(missing_ok=True)


def test_session_filters(cfg, catalog, index) -> None:
    """会话筛选：继承、覆盖、清除。"""
    if not need_files("data/imports/母婴连锁_2026上半年_销售明细_可上传.db"):
        return
    print("\n24. 会话筛选继承")
    from sqlagent.config import load_config
    from sqlagent.execute import connect_ro
    from sqlagent.filters import basis_note, describe, extract, merge
    from sqlagent.retrieve import build_value_index
    from sqlagent.schema import load_catalog

    mcfg = load_config(source="母婴连锁_2026上半年_销售明细_可上传")
    mcat = load_catalog(mcfg.metadata_path)
    conn = connect_ro(mcfg.db_path)
    try:
        idx = build_value_index(conn, mcat)
        first = merge(None, extract("天河店 2026 年上半年的销售额是多少？", mcat, idx))
        check("识别门店与时间", first["dimensions"].get("门店") == "天河店"
              and first["time"] == "2026年上半年", str(first))
        check("首轮不算继承", "继承" not in basis_note(first), basis_note(first))

        second = merge(first, extract("那各品类的销售额呢？", mcat, idx))
        check("未提及的维度被继承", second["dimensions"].get("门店") == "天河店", str(second))
        check("回显标注继承", "继承自上一轮" in basis_note(second), basis_note(second))

        third = merge(second, extract("越秀店各品类的销售额呢？", mcat, idx))
        check("本轮提到就覆盖", third["dimensions"].get("门店") == "越秀店", str(third))
        check("回显标注覆盖", "本轮覆盖" in basis_note(third), basis_note(third))

        fourth = merge(third, extract("全部门店各品类的销售额呢？", mcat, idx))
        check("全部清除门店", "门店" not in fourth["dimensions"], str(fourth))
        check("回显标注清除", "已清除" in basis_note(fourth), basis_note(fourth))
        check("时间仍然继承", fourth["time"] == "2026年上半年", fourth["time"])
    finally:
        conn.close()


def test_api_handlers(cfg, catalog, index) -> None:
    """口径相关接口：/api/prefer 与 /api/correct（不调模型，只验持久化与重建后的效果）。"""
    print("\n25. 口径接口用例")
    import json
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from pathlib import Path as P

    from sqlagent import web as web_mod
    from sqlagent.config import load_config
    from sqlagent.importer import import_file
    from sqlagent.preferences import clear, get

    src_file = P("eval/demo/multi_sheet_test.xlsx")
    if not src_file.exists():
        print("  [skip] 缺少多表样例文件")
        return

    name = "api_unit_src"
    reg_p = P("datasources.json")
    registry = json.loads(reg_p.read_text(encoding="utf-8"))
    registry.pop(name, None)
    reg_p.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_path = P(f"data/imports/{name}-metadata.json")
    meta_path.unlink(missing_ok=True)
    import_file(src_file, source=name, dedupe=False)

    before_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    table_name = next(iter(before_meta["tables"]))
    before_revenue = before_meta["tables"][table_name].get("revenue_column")

    old_agent = getattr(web_mod.Handler, "agent", None)
    server = None
    try:
        mcfg = load_config(source=name)
        web_mod.Handler.agent = web_mod._build_agent(mcfg)
        server = ThreadingHTTPServer(("127.0.0.1", 0), web_mod.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def post(path: str, payload: dict) -> tuple[int, dict]:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}", data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json; charset=utf-8"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        # 1) 切换营收列：偏好落盘、metadata 不动、重建后查询路径用新列、缓存关闭
        status, body = post("/api/prefer", {"column": "商品金额"})
        check("prefer 成功", status == 200 and body.get("ok"), str(body)[:80])
        check("偏好写入 preferences.json", get(name).get("revenue_column") == "商品金额",
              str(get(name)))
        after_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        check("metadata 未被改动",
              after_meta["tables"][table_name].get("revenue_column") == before_revenue,
              after_meta["tables"][table_name].get("revenue_column"))
        rebuilt = web_mod._build_agent(load_config(source=name))
        check("重建后查询用新营收列",
              rebuilt.catalog.tables[table_name].revenue_column == "商品金额",
              rebuilt.catalog.tables[table_name].revenue_column)
        check("有偏好时禁用缓存", rebuilt.cache is None)

        # 2) 重复切换幂等
        status2, body2 = post("/api/prefer", {"column": "商品金额"})
        check("重复切换幂等", status2 == 200 and get(name).get("revenue_column") == "商品金额",
              str(get(name)))

        # 3) 非法请求：空列名应 400
        status3, body3 = post("/api/prefer", {"column": ""})
        check("空列名被拒", status3 == 400 and not body3.get("ok"), str(body3)[:80])

        # 4) 一句话纠正：四类指令
        _, b4 = post("/api/correct", {"text": "用商品金额"})
        check("correction 换营收列", b4.get("ok") and get(name).get("revenue_column") == "商品金额",
              str(b4.get("notes")))
        _, b5 = post("/api/correct", {"text": "用实付金额"})
        check("correction 换回实付", b5.get("ok") and get(name).get("revenue_column") == "实付金额",
              str(b5.get("notes")))
        _, b6 = post("/api/correct", {"text": "不含运费"})
        check("correction 排除运费", b6.get("ok")
              and "运费" in (get(name).get("excluded_revenue_columns") or []),
              str(get(name).get("excluded_revenue_columns")))
        _, b7 = post("/api/correct", {"text": "算上退款"})
        check("correction 退款计入", b7.get("ok")
              and "已退款" in (get(name).get("status_included") or []),
              str(get(name).get("status_included")))

        # 5) 非法指令：回退，不改偏好
        snapshot = dict(get(name))
        _, b8 = post("/api/correct", {"text": "今天天气怎么样"})
        check("非法指令不硬猜", not b8.get("ok") and "没听懂" in (b8.get("error") or ""),
              str(b8.get("error"))[:60])
        check("非法指令不改偏好", get(name) == snapshot, str(get(name)))

        # 6) 状态分组不退回旧默认
        rebuilt2 = web_mod._build_agent(load_config(source=name))
        included = rebuilt2.catalog.tables[table_name].status_included
        check("状态分组含退款", "已退款" in included, str(included))
        check("状态分组未退回只剩排除项", "已取消" not in included, str(included))

        # 7) 纠正不影响其它表的声明
        final_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        other = [n for n in final_meta["tables"] if n != table_name]
        check("其它表声明仍在",
              all(final_meta["tables"][n].get("status_field") for n in other), str(other))
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        web_mod.Handler.agent = old_agent
        clear(name)
        cleanup_reg = json.loads(reg_p.read_text(encoding="utf-8"))
        cleanup_reg.pop(name, None)
        reg_p.write_text(json.dumps(cleanup_reg, ensure_ascii=False, indent=2), encoding="utf-8")
        meta_path.unlink(missing_ok=True)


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
    test_granularity(cfg, catalog, index)
    test_basis(cfg, catalog, index)
    test_metadata_confirm(cfg, catalog, index)
    test_cleaner(cfg, catalog, index)
    test_templates(cfg, catalog, index)
    test_traceview(cfg, catalog, index)
    test_field_dictionary(cfg, catalog, index)
    test_session(cfg, catalog, index)
    test_structural_clarify(cfg, catalog, index)
    test_basis_injection(cfg, catalog, index)
    test_semantics(cfg, catalog, index)
    test_preferences(cfg, catalog, index)
    test_multi_sheet(cfg, catalog, index)
    test_session_filters(cfg, catalog, index)
    test_api_handlers(cfg, catalog, index)

    print(f"\n通过 {PASSED} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
