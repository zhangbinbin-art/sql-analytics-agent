#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从数据库真实结构生成 data/metadata.json。

为什么要生成而不是手写：手写的列名一旦和 DDL 对不上，模型就会照着错的 schema 编 SQL，
且这种错误极难发现。这里以 PRAGMA table_info 为准，注释只做「补全」，不会引入不存在的列。

用法::

    python tools/gen_metadata.py
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "ecom.db"
OUT_PATH = ROOT / "data" / "metadata.json"

DB_NAME = "跨境电商运营分析库（5 个站点 / 多币种 / 2025-01-01 ~ 2026-11-27）"

# 表级说明：comment 会进检索打分，synonyms 是业务黑话，命中即强加分
TABLES: dict[str, dict] = {
    "dim_site": {
        "comment": "站点维表，一行一个站点，含币种与时区",
        "synonyms": ["站点", "国家", "地区", "区域", "市场", "店铺"],
        "related": [],
        "columns": {
            "site_id": "站点编码：US/DE/JP/UK/FR",
            "site_name": "站点中文名：美国站/德国站/日本站/英国站/法国站",
            "country": "所在国家",
            "region": "大区：北美/欧洲/亚太",
            "currency": "结算币种：USD/EUR/JPY/GBP",
            "timezone": "站点时区",
            "launch_date": "站点上线日期",
        },
    },
    "dim_date": {
        "comment": "日历维表，一行一天，含周末、节假日、大促标记",
        "synonyms": ["日期", "日历", "节假日", "大促", "时间维度"],
        "related": [],
        "columns": {
            "date_key": "日期，格式 YYYY-MM-DD",
            "year": "年份",
            "quarter": "季度 1-4",
            "month": "月份 1-12",
            "year_month": "年月，格式 YYYY-MM",
            "week_of_year": "ISO 周序号",
            "day_of_week": "星期几，1=周一 ... 7=周日",
            "is_weekend": "是否周末：1 是，0 否",
            "is_holiday": "是否法定节假日：1 是，0 否",
            "holiday_name": "节假日名称",
            "is_promo": "是否大促日（双11/黑五/Prime Day/618/网一）",
            "promo_name": "大促名称",
        },
    },
    "dim_fx_rate": {
        "comment": "月度汇率表，把站点原币折算成美元时必须用它",
        "synonyms": ["汇率", "折算", "换算", "美元"],
        "related": [],
        "columns": {
            "rate_month": "汇率所属月份，格式 YYYY-MM",
            "currency": "币种：USD/EUR/JPY/GBP",
            "rate_to_usd": "1 单位该币种等于多少美元（USD 恒为 1）",
        },
    },
    "dim_customer": {
        "comment": "客户维表，一行一个注册客户，含 30000 条（约四成有下单）",
        "synonyms": ["客户", "用户", "会员", "买家", "注册"],
        "related": ["dim_site", "fact_order"],
        "columns": {
            "customer_id": "客户 ID",
            "site_id": "注册站点",
            "register_date": "注册日期，注意下单日期一定晚于它",
            "register_channel": "注册渠道：google/facebook/tiktok/affiliate/organic/email",
            "country": "注册国家",
            "city": "城市",
            "membership_level": "会员等级：normal/silver/gold/platinum",
            "age_group": "年龄段：18-24/25-34/35-44/45+",
            "is_subscribed": "是否订阅邮件：1 是，0 否",
        },
    },
    "dim_product": {
        "comment": "商品维表，一行一个 SKU，含类目与品牌",
        "synonyms": ["商品", "产品", "类目", "品类", "品牌", "sku"],
        "related": ["fact_order_item"],
        "columns": {
            "product_id": "商品 ID",
            "product_name": "商品名称（中文）",
            "category_l1": "一级类目：家居日用/户外运动/数码配件/美妆个护/服饰鞋包/宠物用品",
            "category_l2": "二级类目",
            "brand": "品牌",
            "cost_price_cny": "采购成本，单位人民币元",
            "list_price_usd": "美元标价",
            "weight_g": "重量，单位克",
            "launch_date": "上架日期",
            "is_active": "是否在售：1 是，0 否",
        },
    },
    "dim_coupon": {
        "comment": "优惠券维表，一行一张券",
        "synonyms": ["优惠券", "券", "满减", "折扣"],
        "related": ["fact_order"],
        "columns": {
            "coupon_id": "优惠券 ID",
            "coupon_type": "券类型：满减券/折扣券/免邮券/新人券",
            "discount_value": "折扣值：满减券为金额(美元)，折扣券为比例(0.1 表示减 10%)",
            "min_spend_usd": "使用门槛，单位美元",
            "start_date": "生效日期",
            "end_date": "失效日期",
            "site_id": "限定站点，为空表示全站通用",
        },
    },
    "fact_order": {
        "comment": "订单事实表，一行一个订单，是 GMV/单量/客单价的主表",
        "synonyms": ["订单", "单量", "成交", "交易", "下单", "销售"],
        "related": ["dim_customer", "dim_site", "fact_order_item", "fact_payment", "fact_refund"],
        "columns": {
            "order_id": "订单 ID，统计订单数请用 count(distinct order_id)",
            "customer_id": "下单客户",
            "site_id": "下单站点",
            "order_time": "下单时间，格式 YYYY-MM-DD HH:MM:SS",
            "order_date": "下单日期，格式 YYYY-MM-DD，按日期过滤用这一列",
            "channel": "下单渠道：google/facebook/tiktok/affiliate/organic/email（注意：没有 amazon 渠道）",
            "currency": "订单币种，金额都是这个币种的原币",
            "fx_rate_to_usd": "下单当月汇率，折算美元时乘这个数",
            "order_amount": "商品金额合计（原币）。= 明细 item_amount 之和，不含运费，已扣商品折扣。GMV / 销售额 / 客单价 / ARPU 一律用它，统计范围 status <> 'cancelled'。已用它算金额就不要再 join fact_order_item 求和，否则翻倍",
            "shipping_fee": "运费（原币）。不含在 order_amount 内；GMV 口径不含运费，不要把它加进销售额",
            "status": "订单状态：paid/shipped/delivered/cancelled/refunded",
            "is_first_order": "是否该客户首单：1 是，0 否",
            "coupon_id": "使用的优惠券，可能为空",
        },
    },
    "fact_order_item": {
        "comment": "订单明细事实表，一行一个商品，算商品/类目维度必须用它",
        "synonyms": ["明细", "商品销量", "件数", "卖了", "sku 销量"],
        "related": ["fact_order", "dim_product"],
        "columns": {
            "item_id": "明细行 ID",
            "order_id": "所属订单",
            "product_id": "商品 ID",
            "quantity": "购买件数",
            "unit_price": "成交单价（原币，未扣折扣）",
            "discount_amount": "该行商品折扣金额（原币）。只用于计算折扣率，禁止参与任何销售额统计",
            "item_amount": "该行实付金额（原币）= quantity * unit_price - discount_amount。已扣商品折扣、不含运费；商品/类目维度汇总用它",
            "currency": "币种",
            "fx_rate_to_usd": "下单当月汇率",
        },
    },
    "fact_payment": {
        "comment": "支付事实表，一行一次支付尝试，算支付成功率用它",
        "synonyms": ["支付", "付款", "成功率", "支付方式"],
        "related": ["fact_order"],
        "columns": {
            "payment_id": "支付流水 ID",
            "order_id": "对应订单",
            "pay_method": "支付方式：credit_card/paypal/apple_pay/klarna/bank_transfer",
            "pay_amount": "支付金额（原币，含运费），只有 status = 'success' 的记录有效。仅用于支付成功率、支付方式类指标；禁止当销售额使用（含运费，且隐含了支付状态过滤）",
            "paid_at": "支付成功时间，未成功为空",
            "status": "支付状态：success/failed/pending",
        },
    },
    "fact_refund": {
        "comment": "退款事实表，一行一次退款，算退款率/退款原因用它",
        "synonyms": ["退款", "退货", "售后", "退款率"],
        "related": ["fact_order", "fact_order_item"],
        "columns": {
            "refund_id": "退款单 ID",
            "order_id": "对应订单",
            "item_id": "对应明细行；为空表示整单退款（当前数据全部为空，无法归因到具体商品）",
            "refund_amount": "退款金额（原币）。按金额口径算退款率时：sum(refund_amount) / GMV",
            "refund_reason": "退款原因：尺码不符/质量问题/物流太慢/不想要了/发错货/商品破损",
            "refund_type": "全额退款/部分退款",
            "refund_at": "退款时间",
            "is_returned": "是否已退货入库：1 是，0 否",
        },
    },
    "fact_shipment": {
        "comment": "物流事实表，一行一个运单，算履约时效用它",
        "synonyms": ["物流", "发货", "签收", "时效", "承运商", "快递", "运输"],
        "related": ["fact_order"],
        "columns": {
            "shipment_id": "运单 ID",
            "order_id": "对应订单",
            "carrier": "承运商：FedEx/UPS/USPS/DHL/ヤマト/佐川/Royal Mail/Colissimo",
            "ship_at": "发货时间",
            "delivered_at": "签收时间，未签收为空",
            "delivery_days": "运输时效（天），未签收为空，求平均时必须过滤空值",
            "status": "物流状态：in_transit/delivered/lost/returned",
        },
    },
    "fact_traffic": {
        "comment": "站点流量事实表，一行一个站点一天，算转化率的分母",
        "synonyms": ["流量", "访客", "UV", "PV", "访问", "转化率"],
        "related": ["dim_site"],
        "columns": {
            "site_id": "站点",
            "stat_date": "统计日期",
            "sessions": "会话数",
            "visitors": "访客数（UV）",
            "page_views": "浏览量（PV）",
        },
    },
}

# 指标口径：Agent 的「业务字典」，命中后会注入 prompt
METRICS = [
    {
        "name": "GMV",
        "aliases": ["GMV", "销售额", "成交额", "交易额", "卖了多少"],
        "definition": "sum(order_amount * fx_rate_to_usd)，排除 cancelled 订单；不扣退款，折算美元",
        "ambiguous": False,
    },
    {
        "name": "净销售额",
        "aliases": ["净销售额", "净收入"],
        "definition": "有效订单金额减去退款金额，折算美元",
        "ambiguous": False,
    },
    {
        "name": "订单数",
        "aliases": ["订单数", "单量", "多少单"],
        "definition": "count(distinct order_id)，排除 cancelled 订单",
        "ambiguous": False,
    },
    {
        "name": "客单价",
        "aliases": ["客单价", "AOV", "平均订单金额"],
        "definition": "有效订单总 GMV / 有效订单数（按单计算，不是按人）；有效 = status <> 'cancelled'。"
                      "不要与「人均消费」混用",
        "ambiguous": False,
    },
    {
        "name": "人均消费",
        "aliases": ["人均消费", "人均GMV", "ARPU", "人均客单价"],
        "definition": "有效订单总 GMV / 下单用户数（按人计算）。与「客单价」是两个指标，不可互相替代",
        "ambiguous": False,
    },
    {
        "name": "退款率",
        "aliases": ["退款率", "退货率"],
        "definition": "默认按单量：退款订单数 / 支付订单数，输出百分比保留 2 位；按金额口径需用户明确指定",
        "ambiguous": True,
    },
    {
        "name": "转化率",
        "aliases": ["转化率", "下单转化"],
        "definition": "下单客户数 / 访客数，输出百分比保留 2 位；按渠道算时为 有下单客户数 / 该渠道注册客户数",
        "ambiguous": False,
    },
    {
        "name": "复购率",
        "aliases": ["复购率", "复购", "回头客"],
        "definition": "期内下单 >= 2 次的客户数 / 期内下单客户数，输出百分比保留 2 位；"
                      "统计时排除 cancelled 状态的订单",
        "ambiguous": False,
    },
    {
        "name": "履约时效",
        "aliases": ["时效", "签收天数", "运输天数", "配送时长"],
        "definition": "avg(delivery_days)，仅统计 status = 'delivered' 且 delivery_days 非空的运单",
        "ambiguous": False,
    },
    {
        "name": "支付成功率",
        "aliases": ["支付成功率", "支付失败率"],
        "definition": "status = 'success' 的支付笔数 / 全部支付笔数，输出百分比保留 2 位",
        "ambiguous": False,
    },
]

# 指标 -> 主表：检索时命中指标就把主表拉进候选，避免「召回了 dim_site 却没召回事实表」
METRIC_TABLES = {
    "GMV": ["fact_order", "dim_site", "dim_fx_rate"],
    "净销售额": ["fact_order", "fact_refund"],
    "订单数": ["fact_order"],
    "客单价": ["fact_order"],
    "人均消费": ["fact_order", "dim_customer"],
    "退款率": ["fact_refund", "fact_order"],
    "转化率": ["fact_traffic", "dim_customer", "fact_order"],
    "复购率": ["fact_order", "dim_customer"],
    "履约时效": ["fact_shipment"],
    "支付成功率": ["fact_payment"],
}

# 全局口径规则：注入每一条提示词，优先级高于模型自己的习惯
RULES = [
    "所有订单类指标（GMV、订单量、客单价、销量、转化率、复购率）默认排除 status = 'cancelled' 的订单。",
    "销售额类指标一律汇总 order_amount（商品实付、不含运费）；pay_amount 含运费且只统计成功支付，口径不同，仅用于支付类指标。",
    "订单数一律用 count(distinct order_id)；明细表是一单多行，count(*) 会重复计数。",
    "退款单独统计，不自动冲抵有效订单的 GMV；只有用户明确要求时才做净额抵扣。",
    "只有用户明确说「含取消单」「含退款单」时，才把对应订单纳入计算。",
    "客单价 = 有效订单总 GMV / 有效订单数（按单）；人均消费 = 总 GMV / 下单用户数（按人）。两者不可互相替代。",
    "时间范围一律左闭右开：>= 起始日 AND < 次月 1 日；不要用 <= 月末日，也不要用 BETWEEN。",
    "金额一律是站点原币（USD/EUR/JPY/GBP），跨站点汇总或比较必须先乘 fx_rate_to_usd 折算成美元。",
    "金额折算一律用订单上冗余的 fx_rate_to_usd；不要再去 join dim_fx_rate 重算，两张表的数值可能不一致。",
    "fact_order.order_amount 已是明细汇总的冗余字段，用它算金额就不要再 join fact_order_item 求和，否则会翻倍。",
    "「履约时长」专指 delivered_at - order_date（签收减下单），归期按 order_date；「运输时效 / 承运商时效」专指 delivery_days（发货到签收），两者不要混用；delivered_at 为空的订单在算履约时长时排除。",
    "枚举值：站点 US/DE/JP/UK/FR；订单状态 paid/shipped/delivered/cancelled/refunded；"
    "注册渠道 google/facebook/tiktok/affiliate/organic/email。",
]
for _metric in METRICS:
    _metric["tables"] = METRIC_TABLES.get(_metric["name"], [])


# 口径自检配置：每个库自己的金额列语义，由 consistency.py 读取
CHECKS = {
    "sales_amount_column": "order_amount",
    "forbidden_sales_columns": ["pay_amount", "shipping_fee"],
    "order_table": "fact_order",
    "status_filter": "status <> 'cancelled'",
    "fulfillment_keywords": ["履约", "签收天数"],
    "fulfillment_forbidden": ["delivery_days"],
    "fulfillment_expression": "julianday(delivered_at) - julianday(order_date)",
}


# few-shot：按 type 选取，别随机三连
FEW_SHOTS = [
    {
        "type": "join",
        "question": "各站点的 GMV 是多少？",
        "sql": "SELECT s.site_name, ROUND(SUM(o.order_amount * o.fx_rate_to_usd), 2) AS gmv_usd "
               "FROM fact_order o JOIN dim_site s ON s.site_id = o.site_id "
               "GROUP BY s.site_name ORDER BY gmv_usd DESC",
    },
    {
        "type": "ratio",
        "question": "各注册渠道的转化率是多少？",
        "sql": "SELECT c.register_channel, "
               "ROUND(1.0 * COUNT(DISTINCT o.customer_id) / COUNT(DISTINCT c.customer_id), 4) AS cvr "
               "FROM dim_customer c LEFT JOIN fact_order o ON o.customer_id = c.customer_id "
               "GROUP BY c.register_channel ORDER BY cvr DESC",
    },
    {
        "type": "rank",
        "question": "销售额最高的 10 个商品是哪些？",
        "sql": "SELECT p.product_name, ROUND(SUM(i.item_amount * i.fx_rate_to_usd), 2) AS gmv_usd "
               "FROM fact_order_item i JOIN dim_product p ON p.product_id = i.product_id "
               "GROUP BY p.product_name ORDER BY gmv_usd DESC LIMIT 10",
    },
]


def main() -> int:
    if not DB_PATH.exists():
        print(f"[error] 找不到 {DB_PATH}，先运行 python data/build_db.py")
        return 1

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        real_tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        out_tables = {}
        for name in real_tables:
            meta = TABLES.get(name, {})
            cols = []
            for cid, col, ctype, notnull, dflt, pk in conn.execute(f"PRAGMA table_info({name})"):
                cols.append({
                    "name": col,
                    "type": ctype,
                    "comment": meta.get("columns", {}).get(col, ""),
                })
            missing = [c["name"] for c in cols if not c["comment"]]
            if missing:
                print(f"[warn] {name} 缺少注释：{missing}")
            out_tables[name] = {
                "comment": meta.get("comment", ""),
                "synonyms": meta.get("synonyms", []),
                "related": meta.get("related", []),
                "columns": cols,
            }
    finally:
        conn.close()

    # 保留既有 metadata 里手工维护的口径声明：生成器只负责结构（表/列/注释），
    # 不负责业务口径。否则每次重跑都会把 time_field / checks / rules 冲掉。
    preserved_top = ("rules", "checks", "metrics", "few_shots", "confirmed")
    preserved_table = ("granularity", "grain_key", "status_field", "status_values",
                       "time_field", "revenue_column", "excluded_revenue_columns")
    previous: dict = {}
    if OUT_PATH.exists():
        try:
            previous = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = {}
    for key in preserved_top:
        if key in previous:
            if key == "tables":
                continue
            pass
    prev_tables = previous.get("tables") or {}
    for name, table in out_tables.items():
        for key in preserved_table:
            if key in (prev_tables.get(name) or {}):
                table[key] = prev_tables[name][key]

    payload = {
        "database": DB_NAME,
        "data_start": "2025-01-01",
        "data_end": "2026-11-27",
        "rules": RULES,
        "checks": CHECKS,
        "tables": out_tables,
        "metrics": METRICS,
        "few_shots": FEW_SHOTS,
    }
    for key in preserved_top:
        if key in previous:
            payload[key] = previous[key]

    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ok] 写出 {OUT_PATH}（{len(out_tables)} 张表，"
          f"{sum(len(t['columns']) for t in out_tables.values())} 个字段，{len(METRICS)} 个指标）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
