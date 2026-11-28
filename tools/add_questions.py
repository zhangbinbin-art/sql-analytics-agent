# -*- coding: utf-8 -*-
"""一次性脚本：把 B11–B40 追加进 eval/questions_business.jsonl。"""

import json
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "eval" / "questions_business.jsonl"

NEW = [
    ("B11", "2026 年 10 月各站点的有效订单数和 GMV（美元）分别是多少？", "join", "easy",
     "金额要折算美元；订单数与 GMV 都要排除取消单",
     "SELECT s.site_name, COUNT(DISTINCT o.order_id) AS order_cnt, ROUND(SUM(o.order_amount * o.fx_rate_to_usd), 2) AS gmv_usd FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id WHERE o.order_date >= '2026-10-01' AND o.order_date <= '2026-10-31' AND o.status <> 'cancelled' GROUP BY s.site_name ORDER BY order_cnt DESC, s.site_name ASC"),

    ("B12", "2026 年 11 月各一级类目的有效订单数是多少？", "join", "medium",
     "类目要从明细表 join 商品维表；订单数按 distinct 订单去重",
     "SELECT p.category_l1, COUNT(DISTINCT o.order_id) AS order_cnt FROM fact_order_item i JOIN fact_order o ON o.order_id = i.order_id JOIN dim_product p ON p.product_id = i.product_id WHERE o.order_date >= '2026-11-01' AND o.order_date <= '2026-11-27' AND o.status <> 'cancelled' GROUP BY p.category_l1 ORDER BY order_cnt DESC, p.category_l1 ASC"),

    ("B13", "各会员等级各有多少注册客户？", "simple", "easy",
     "只查客户维表，不要 join 订单表否则会按订单数放大",
     "SELECT membership_level, COUNT(*) AS customers FROM dim_customer GROUP BY membership_level ORDER BY customers DESC"),

    ("B14", "2026 年双 11 当天各下单渠道的 GMV（美元）是多少？", "join", "medium",
     "渠道来自订单表的 channel 字段；金额要乘汇率",
     "SELECT o.channel, ROUND(SUM(o.order_amount * o.fx_rate_to_usd), 2) AS gmv_usd FROM fact_order o WHERE o.order_date = '2026-11-11' AND o.status <> 'cancelled' GROUP BY o.channel ORDER BY gmv_usd DESC, o.channel ASC"),

    ("B15", "各站点 2025 年和 2026 年的有效订单数分别是多少？", "join", "medium",
     "条件聚合要注意不能加错维度；取消单要排除",
     "SELECT s.site_name, COUNT(DISTINCT CASE WHEN substr(o.order_date, 1, 4) = '2025' THEN o.order_id END) AS orders_2025, COUNT(DISTINCT CASE WHEN substr(o.order_date, 1, 4) = '2026' THEN o.order_id END) AS orders_2026 FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id WHERE o.status <> 'cancelled' GROUP BY s.site_name ORDER BY s.site_name"),

    ("B16", "2026 年 GMV 最高的 5 个品牌是哪些？", "rank", "medium",
     "品牌在商品维表；排名要给次级排序键避免并列不确定",
     "SELECT p.brand, ROUND(SUM(i.item_amount * i.fx_rate_to_usd), 2) AS gmv_usd FROM fact_order_item i JOIN fact_order o ON o.order_id = i.order_id JOIN dim_product p ON p.product_id = i.product_id WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' GROUP BY p.brand ORDER BY gmv_usd DESC, p.brand ASC LIMIT 5"),

    ("B17", "各支付方式成功支付的平均金额（美元）是多少？", "join", "medium",
     "只算成功支付；金额是原币，需要 join 订单拿汇率",
     "SELECT p.pay_method, ROUND(AVG(p.pay_amount * o.fx_rate_to_usd), 2) AS avg_paid_usd FROM fact_payment p JOIN fact_order o ON o.order_id = p.order_id WHERE p.status = 'success' GROUP BY p.pay_method ORDER BY avg_paid_usd DESC"),

    ("B18", "各承运商已签收的运单数是多少？", "simple", "easy",
     "只算已签收；不要用 order 表代替物流表",
     "SELECT carrier, COUNT(*) AS delivered_cnt FROM fact_shipment WHERE status = 'delivered' GROUP BY carrier ORDER BY delivered_cnt DESC, carrier ASC"),

    ("B19", "各年龄段客户的平均客单价是多少？", "join", "medium",
     "客单价 = GMV / 订单数（按单）；要 join 客户维表拿年龄段",
     "SELECT c.age_group, ROUND(SUM(o.order_amount * o.fx_rate_to_usd) / COUNT(DISTINCT o.order_id), 2) AS aov_usd FROM fact_order o JOIN dim_customer c ON c.customer_id = o.customer_id WHERE o.status <> 'cancelled' GROUP BY c.age_group ORDER BY aov_usd DESC, c.age_group ASC"),

    ("B20", "2026 年各站点的退款订单数是多少？", "join", "medium",
     "退款按退款时间归属；同一订单可能多次退款，要按订单去重",
     "SELECT s.site_name, COUNT(DISTINCT o.order_id) AS refund_orders FROM fact_refund r JOIN fact_order o ON o.order_id = r.order_id JOIN dim_site s ON s.site_id = o.site_id WHERE substr(r.refund_at, 1, 4) = '2026' GROUP BY s.site_name ORDER BY refund_orders DESC, s.site_name ASC"),

    ("B21", "2026 年 3 月的日均 GMV（美元）是多少？", "simple", "medium",
     "日均 = 总 GMV / 有订单的天数，不是除以 31",
     "SELECT ROUND(SUM(order_amount * fx_rate_to_usd) / COUNT(DISTINCT order_date), 2) AS avg_daily_gmv FROM fact_order WHERE order_date >= '2026-03-01' AND order_date <= '2026-03-31' AND status <> 'cancelled'"),

    ("B22", "2026 年第三季度各站点的 GMV（美元）是多少？", "join", "easy",
     "Q3 是 7-9 月；金额折算美元并排除取消单",
     "SELECT s.site_name, ROUND(SUM(o.order_amount * o.fx_rate_to_usd), 2) AS gmv_usd FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id WHERE o.order_date >= '2026-07-01' AND o.order_date <= '2026-09-30' AND o.status <> 'cancelled' GROUP BY s.site_name ORDER BY gmv_usd DESC"),

    ("B23", "2026 年周末和工作日的有效订单数分别是多少？", "join", "medium",
     "要用日历维表的 is_weekend，不要用 strftime 手算星期",
     "SELECT CASE WHEN d.is_weekend = 1 THEN '周末' ELSE '工作日' END AS day_type, COUNT(DISTINCT o.order_id) AS order_cnt FROM fact_order o JOIN dim_date d ON d.date_key = o.order_date WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' GROUP BY day_type ORDER BY order_cnt DESC"),

    ("B24", "2026 年 11 月 21 日至 27 日的 GMV（美元）是多少？", "simple", "easy",
     "区间端点都要包含；金额折算美元并排除取消单",
     "SELECT ROUND(SUM(order_amount * fx_rate_to_usd), 2) AS gmv_usd FROM fact_order WHERE order_date >= '2026-11-21' AND order_date <= '2026-11-27' AND status <> 'cancelled'"),

    ("B25", "2025 年和 2026 年黑五当天的 GMV（美元）分别是多少？", "simple", "medium",
     "两个黑五日期分别是 2025-11-28 和 2026-11-27，别只取一个",
     "SELECT substr(order_date, 1, 4) AS yr, ROUND(SUM(order_amount * fx_rate_to_usd), 2) AS gmv_usd FROM fact_order WHERE order_date IN ('2025-11-28', '2026-11-27') AND status <> 'cancelled' GROUP BY yr ORDER BY yr"),

    ("B26", "2026 年每个月新增注册客户数是多少？", "simple", "easy",
     "按 register_date 的月份分组，不要用订单表",
     "SELECT substr(register_date, 1, 7) AS ym, COUNT(*) AS new_customers FROM dim_customer WHERE substr(register_date, 1, 4) = '2026' GROUP BY ym ORDER BY ym"),

    ("B27", "2026 年各站点的退款率（按单量，百分比）是多少？", "ratio", "hard",
     "分子是退款订单数、分母是有效订单数；LEFT JOIN 才不会漏掉零退款的站点",
     "SELECT s.site_name, ROUND(1.0 * COUNT(DISTINCT r.order_id) / COUNT(DISTINCT o.order_id) * 100, 2) AS refund_rate_pct FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id LEFT JOIN fact_refund r ON r.order_id = o.order_id WHERE o.status <> 'cancelled' GROUP BY s.site_name ORDER BY refund_rate_pct DESC"),

    ("B28", "2026 年各下单渠道的客单价（美元）是多少？", "ratio", "medium",
     "客单价按单计算；分子分母都要排除取消单",
     "SELECT o.channel, ROUND(SUM(o.order_amount * o.fx_rate_to_usd) / COUNT(DISTINCT o.order_id), 2) AS aov_usd FROM fact_order o WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' GROUP BY o.channel ORDER BY aov_usd DESC"),

    ("B29", "各站点的支付成功率（百分比）是多少？", "ratio", "medium",
     "成功率要 join 订单才能拿到站点；分母是全部支付尝试",
     "SELECT s.site_name, ROUND(1.0 * SUM(CASE WHEN p.status = 'success' THEN 1 ELSE 0 END) / COUNT(*) * 100, 2) AS success_pct FROM fact_payment p JOIN fact_order o ON o.order_id = p.order_id JOIN dim_site s ON s.site_id = o.site_id GROUP BY s.site_name ORDER BY success_pct DESC"),

    ("B30", "2026 年各会员等级客户的复购率（百分比）是多少？", "window", "hard",
     "先按客户聚合再判断是否 >= 2 单；只统计 2026 年的有效订单",
     "WITH oc AS (SELECT c.customer_id, c.membership_level, COUNT(DISTINCT o.order_id) AS n FROM dim_customer c JOIN fact_order o ON o.customer_id = c.customer_id WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' GROUP BY 1, 2) SELECT membership_level, ROUND(1.0 * SUM(CASE WHEN n >= 2 THEN 1 ELSE 0 END) / COUNT(*) * 100, 2) AS repurchase_pct FROM oc GROUP BY membership_level ORDER BY repurchase_pct DESC"),

    ("B31", "各一级类目的退款率（按单量，百分比）是多少？", "ratio", "hard",
     "类目从明细表取；一个订单可能跨类目，订单数要按 distinct 去重",
     "SELECT p.category_l1, ROUND(1.0 * COUNT(DISTINCT r.order_id) / COUNT(DISTINCT o.order_id) * 100, 2) AS refund_rate_pct FROM fact_order_item i JOIN fact_order o ON o.order_id = i.order_id JOIN dim_product p ON p.product_id = i.product_id LEFT JOIN fact_refund r ON r.order_id = o.order_id WHERE o.status <> 'cancelled' GROUP BY p.category_l1 ORDER BY refund_rate_pct DESC"),

    ("B32", "2026 年 GMV 最高的 10 个商品是哪些？", "rank", "medium",
     "商品维度必须走明细表；并列时给次级排序键",
     "SELECT p.product_name, ROUND(SUM(i.item_amount * i.fx_rate_to_usd), 2) AS gmv_usd FROM fact_order_item i JOIN fact_order o ON o.order_id = i.order_id JOIN dim_product p ON p.product_id = i.product_id WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' GROUP BY p.product_name ORDER BY gmv_usd DESC, p.product_name ASC LIMIT 10"),

    ("B33", "注册渠道中转化率最高的 3 个是哪些？", "rank", "medium",
     "转化率按注册客户数做分母；LEFT JOIN 保证没下单的渠道也在",
     "SELECT c.register_channel, ROUND(1.0 * COUNT(DISTINCT o.customer_id) / COUNT(DISTINCT c.customer_id) * 100, 2) AS cvr_pct FROM dim_customer c LEFT JOIN fact_order o ON o.customer_id = c.customer_id AND o.status <> 'cancelled' GROUP BY c.register_channel ORDER BY cvr_pct DESC, c.register_channel ASC LIMIT 3"),

    ("B34", "2026 年复购客户贡献了 GMV 的百分之几？", "window", "hard",
     "复购客户 = 2026 年内有效订单 >= 2 的客户；分母是 2026 年总 GMV",
     "WITH oc AS (SELECT customer_id, COUNT(DISTINCT order_id) AS n FROM fact_order WHERE substr(order_date, 1, 4) = '2026' AND status <> 'cancelled' GROUP BY 1) SELECT ROUND(100.0 * (SELECT SUM(o.order_amount * o.fx_rate_to_usd) FROM fact_order o JOIN oc ON oc.customer_id = o.customer_id WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' AND oc.n >= 2) / (SELECT SUM(order_amount * fx_rate_to_usd) FROM fact_order WHERE substr(order_date, 1, 4) = '2026' AND status <> 'cancelled'), 2) AS repeat_gmv_pct"),

    ("B35", "2026 年首单和复购订单的客单价分别是多少？", "window", "medium",
     "首单标记在订单表；客单价按单计算",
     "SELECT CASE WHEN is_first_order = 1 THEN '首单' ELSE '复购' END AS order_type, ROUND(SUM(order_amount * fx_rate_to_usd) / COUNT(DISTINCT order_id), 2) AS aov_usd FROM fact_order WHERE substr(order_date, 1, 4) = '2026' AND status <> 'cancelled' GROUP BY order_type ORDER BY order_type"),

    ("B36", "2026 年每个月的 GMV（美元）是多少？", "simple", "easy",
     "按月分组即可；2026 只有 1-11 月",
     "SELECT substr(order_date, 1, 7) AS ym, ROUND(SUM(order_amount * fx_rate_to_usd), 2) AS gmv_usd FROM fact_order WHERE substr(order_date, 1, 4) = '2026' AND status <> 'cancelled' GROUP BY ym ORDER BY ym"),

    ("B37", "2026 年各站点的 GMV 占全站的百分比是多少？", "window", "hard",
     "占比的分母要用子查询算全站 GMV，不能拿分组后的值当分母",
     "SELECT s.site_name, ROUND(100.0 * SUM(o.order_amount * o.fx_rate_to_usd) / (SELECT SUM(order_amount * fx_rate_to_usd) FROM fact_order WHERE substr(order_date, 1, 4) = '2026' AND status <> 'cancelled'), 2) AS share_pct FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' GROUP BY s.site_name ORDER BY share_pct DESC"),

    ("B38", "2026 年使用了优惠券的订单占比（百分比）是多少？", "ratio", "easy",
     "用 coupon_id 是否为空判断；分母是有效订单数",
     "SELECT ROUND(1.0 * COUNT(DISTINCT CASE WHEN coupon_id IS NOT NULL THEN order_id END) / COUNT(DISTINCT order_id) * 100, 2) AS coupon_order_pct FROM fact_order WHERE substr(order_date, 1, 4) = '2026' AND status <> 'cancelled'"),

    ("B39", "2026 年各站点的平均履约时效（天）是多少？", "join", "medium",
     "只算已签收且有时效值的运单；站点要经订单表关联",
     "SELECT s.site_name, ROUND(AVG(sh.delivery_days), 2) AS avg_days FROM fact_shipment sh JOIN fact_order o ON o.order_id = sh.order_id JOIN dim_site s ON s.site_id = o.site_id WHERE sh.status = 'delivered' AND sh.delivery_days IS NOT NULL AND substr(o.order_date, 1, 4) = '2026' GROUP BY s.site_name ORDER BY avg_days DESC"),

    ("B40", "2026 年各站点的新客订单占比（百分比）是多少？", "ratio", "medium",
     "新客订单 = is_first_order = 1；分母是该站点有效订单数",
     "SELECT s.site_name, ROUND(1.0 * COUNT(DISTINCT CASE WHEN o.is_first_order = 1 THEN o.order_id END) / COUNT(DISTINCT o.order_id) * 100, 2) AS new_order_pct FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id WHERE substr(o.order_date, 1, 4) = '2026' AND o.status <> 'cancelled' GROUP BY s.site_name ORDER BY new_order_pct DESC"),
]


def main() -> None:
    existing = [line for line in PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    have = {json.loads(line)["id"] for line in existing}
    added = 0
    with PATH.open("a", encoding="utf-8", newline="\n") as fh:
        for qid, question, qtype, difficulty, trap, sql in NEW:
            if qid in have:
                continue
            fh.write(json.dumps({
                "id": qid, "question": question, "type": qtype,
                "difficulty": difficulty, "trap": trap, "golden_sql": sql,
            }, ensure_ascii=False) + "\n")
            added += 1
    total = len([l for l in PATH.read_text(encoding="utf-8").splitlines() if l.strip()])
    print(f"新增 {added} 条，当前共 {total} 条")


if __name__ == "__main__":
    main()
