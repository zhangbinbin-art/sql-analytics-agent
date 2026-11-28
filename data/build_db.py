#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建「跨境电商运营分析库」 data/ecom.db（SQLite）。

设计要点
--------
* 纯标准库，固定随机种子，任何时候重建结果都一致（便于评估可复现）。
* 时间范围 2025-01-01 ~ 2026-11-27，横跨两个双 11 / 黑五 / Prime Day，够做同比环比。
* 金额一律「站点原币」存储，另冗余 fx_rate_to_usd 供折算美金；汇率来自 dim_fx_rate。
* ``fact_order.order_amount`` 是冗余字段（= 明细 item_amount 之和，不含运费）。
  元数据里已标注，避免 Agent 再 join 明细把金额翻倍——这是 Text-to-SQL 最经典的坑。
* 指标口径故意留有歧义（GMV 含不含取消单、退款率按金额还是按单量），
  给 Agent 留出「澄清 / 按文档口径」的决策空间。

用法::

    python data/build_db.py            # 生成 data/ecom.db
    python data/build_db.py --force    # 覆盖已存在的库
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import random
import sqlite3
from pathlib import Path

SEED = 20261128
HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "ecom.db"

DATE_START = dt.date(2025, 1, 1)          # 首笔订单可能的下界
DATE_END = dt.date(2026, 11, 27)          # 数据截止日
CAL_START = dt.date(2025, 1, 1)           # 日历起点
CAL_END = dt.date(2026, 12, 31)           # 日历终点

# --------------------------------------------------------------------------
# 维度定义
# --------------------------------------------------------------------------

# site_id, 中文名, 国家, 区域, 币种, 时区, 上线日期, 流量权重
SITES = [
    ("US", "美国站", "United States", "北美", "USD", "UTC-5", "2023-03-01", 40),
    ("DE", "德国站", "Germany", "欧洲", "EUR", "UTC+1", "2023-06-15", 20),
    ("JP", "日本站", "Japan", "亚太", "JPY", "UTC+9", "2023-09-01", 15),
    ("UK", "英国站", "United Kingdom", "欧洲", "GBP", "UTC+0", "2024-01-10", 15),
    ("FR", "法国站", "France", "欧洲", "EUR", "UTC+1", "2024-05-20", 10),
]

# 币种 -> 对美元汇率基准（1 单位该币种 = 多少美元）
FX_BASE = {"USD": 1.0, "EUR": 1.09, "JPY": 0.0066, "GBP": 1.27}

CHANNELS = [
    ("google", 30), ("facebook", 20), ("tiktok", 18),
    ("affiliate", 12), ("organic", 15), ("email", 5),
]

MEMBERSHIP = [("normal", 55), ("silver", 25), ("gold", 15), ("platinum", 5)]

# 各注册渠道的「注册 -> 首单」转化率（渠道意向度不同，转化率才有分析价值）
BUY_RATE = {
    "organic": 0.55, "email": 0.50, "affiliate": 0.45,
    "google": 0.38, "facebook": 0.33, "tiktok": 0.28,
}

CATEGORIES = {
    "家居日用": ["收纳盒", "床品四件套", "香薰蜡烛", "厨房工具", "浴室置物架"],
    "户外运动": ["露营灯", "登山杖", "瑜伽垫", "骑行手套", "保温水壶"],
    "数码配件": ["充电宝", "手机壳", "蓝牙耳机", "数据线", "桌面支架"],
    "美妆个护": ["精华液", "面膜", "电动牙刷", "香水", "身体乳"],
    "服饰鞋包": ["连帽卫衣", "运动鞋", "双肩包", "棒球帽", "羊毛围巾"],
    "宠物用品": ["猫抓板", "狗粮碗", "宠物玩具", "宠物牵引绳", "猫砂"],
}
BRANDS = ["Aurora", "NorthPeak", "Lumi", "PetJoy", "Vela", "Kite", "Momenta", "Fjord"]

PAY_METHODS = {
    "US": [("credit_card", 45), ("paypal", 30), ("apple_pay", 15), ("klarna", 10)],
    "DE": [("credit_card", 30), ("paypal", 40), ("klarna", 20), ("bank_transfer", 10)],
    "JP": [("credit_card", 55), ("apple_pay", 25), ("paypal", 10), ("bank_transfer", 10)],
    "UK": [("credit_card", 50), ("paypal", 25), ("apple_pay", 15), ("klarna", 10)],
    "FR": [("credit_card", 45), ("paypal", 25), ("klarna", 20), ("bank_transfer", 10)],
}

CARRIERS = {
    "US": [("FedEx", 35), ("UPS", 30), ("USPS", 25), ("DHL", 10)],
    "DE": [("DHL", 55), ("UPS", 25), ("FedEx", 20)],
    "JP": [("ヤマト", 50), ("佐川", 30), ("DHL", 20)],
    "UK": [("Royal Mail", 45), ("DHL", 30), ("UPS", 25)],
    "FR": [("Colissimo", 50), ("DHL", 30), ("UPS", 20)],
}

REFUND_REASONS = [
    ("尺码不符", 25), ("质量问题", 22), ("物流太慢", 18),
    ("不想要了", 16), ("发错货", 10), ("商品破损", 9),
]

COUPON_TYPES = [
    ("满减券", 40), ("折扣券", 30), ("免邮券", 20), ("新人券", 10),
]

# 大促日：日期 -> 名称
PROMO_DAYS = {
    dt.date(2025, 6, 18): "618 大促",
    dt.date(2025, 7, 15): "Prime Day",
    dt.date(2025, 7, 16): "Prime Day",
    dt.date(2025, 11, 11): "双11",
    dt.date(2025, 11, 28): "黑五",
    dt.date(2025, 12, 1): "网一",
    dt.date(2026, 6, 18): "618 大促",
    dt.date(2026, 7, 14): "Prime Day",
    dt.date(2026, 7, 15): "Prime Day",
    dt.date(2026, 11, 11): "双11",
    dt.date(2026, 11, 27): "黑五",
}

HOLIDAYS = {
    dt.date(2025, 1, 1): "元旦", dt.date(2025, 1, 29): "春节",
    dt.date(2025, 4, 5): "清明", dt.date(2025, 5, 1): "劳动节",
    dt.date(2025, 5, 31): "端午", dt.date(2025, 10, 1): "国庆",
    dt.date(2025, 10, 6): "中秋", dt.date(2025, 12, 25): "圣诞",
    dt.date(2026, 1, 1): "元旦", dt.date(2026, 2, 17): "春节",
    dt.date(2026, 4, 5): "清明", dt.date(2026, 5, 1): "劳动节",
    dt.date(2026, 6, 19): "端午", dt.date(2026, 10, 1): "国庆",
    dt.date(2026, 9, 25): "中秋", dt.date(2026, 12, 25): "圣诞",
}

DDL = """
PRAGMA foreign_keys = OFF;

-- 站点维表
CREATE TABLE dim_site (
    site_id      TEXT PRIMARY KEY,      -- 站点编码：US/DE/JP/UK/FR
    site_name    TEXT NOT NULL,         -- 站点中文名：美国站
    country      TEXT NOT NULL,         -- 所在国家
    region       TEXT NOT NULL,         -- 大区：北美/欧洲/亚太
    currency     TEXT NOT NULL,         -- 结算币种：USD/EUR/JPY/GBP
    timezone     TEXT NOT NULL,         -- 时区
    launch_date  TEXT NOT NULL          -- 站点上线日期
);

-- 日历维表
CREATE TABLE dim_date (
    date_key     TEXT PRIMARY KEY,      -- 日期 YYYY-MM-DD
    year         INTEGER NOT NULL,
    quarter      INTEGER NOT NULL,
    month        INTEGER NOT NULL,
    year_month   TEXT NOT NULL,         -- YYYY-MM
    week_of_year INTEGER NOT NULL,      -- ISO 周序号
    day_of_week  INTEGER NOT NULL,      -- 1=周一 ... 7=周日
    is_weekend   INTEGER NOT NULL,      -- 1=周末
    is_holiday   INTEGER NOT NULL,      -- 1=法定节假日
    holiday_name TEXT,
    is_promo     INTEGER NOT NULL,      -- 1=大促日
    promo_name   TEXT
);

-- 月度汇率表（用于把站点原币折算成美元）
CREATE TABLE dim_fx_rate (
    rate_month   TEXT NOT NULL,         -- YYYY-MM
    currency     TEXT NOT NULL,         -- 币种
    rate_to_usd  REAL NOT NULL,         -- 1 单位该币种 = 多少美元
    PRIMARY KEY (rate_month, currency)
);

-- 客户维表
CREATE TABLE dim_customer (
    customer_id      TEXT PRIMARY KEY,
    site_id          TEXT NOT NULL,     -- 注册站点
    register_date    TEXT NOT NULL,     -- 注册日期
    register_channel TEXT NOT NULL,     -- 注册渠道：google/facebook/tiktok/affiliate/organic/email
    country          TEXT NOT NULL,     -- 注册国家
    city             TEXT,
    membership_level TEXT NOT NULL,     -- 会员等级：normal/silver/gold/platinum
    age_group        TEXT,              -- 年龄段：18-24/25-34/35-44/45+
    is_subscribed    INTEGER NOT NULL,  -- 是否订阅邮件 1/0
    FOREIGN KEY (site_id) REFERENCES dim_site(site_id)
);

-- 商品维表
CREATE TABLE dim_product (
    product_id     TEXT PRIMARY KEY,
    product_name   TEXT NOT NULL,       -- 商品名（中文）
    category_l1    TEXT NOT NULL,       -- 一级类目
    category_l2    TEXT NOT NULL,       -- 二级类目
    brand          TEXT NOT NULL,       -- 品牌
    cost_price_cny REAL NOT NULL,       -- 采购成本（人民币元）
    list_price_usd REAL NOT NULL,       -- 美元标价
    weight_g       INTEGER NOT NULL,    -- 重量（克）
    launch_date    TEXT NOT NULL,       -- 上架日期
    is_active      INTEGER NOT NULL     -- 是否在售 1/0
);

-- 优惠券维表
CREATE TABLE dim_coupon (
    coupon_id      TEXT PRIMARY KEY,
    coupon_type    TEXT NOT NULL,       -- 满减券/折扣券/免邮券/新人券
    discount_value REAL NOT NULL,       -- 满减为金额(USD)，折扣为折扣率(0.1=减10%)
    min_spend_usd  REAL NOT NULL,       -- 使用门槛（美元）
    start_date     TEXT NOT NULL,
    end_date       TEXT NOT NULL,
    site_id        TEXT                 -- 限定站点，NULL 表示全站通用
);

-- 订单事实表
CREATE TABLE fact_order (
    order_id        TEXT PRIMARY KEY,
    customer_id     TEXT NOT NULL,
    site_id         TEXT NOT NULL,
    order_time      TEXT NOT NULL,      -- 下单时间 YYYY-MM-DD HH:MM:SS
    order_date      TEXT NOT NULL,      -- 下单日期 YYYY-MM-DD
    channel         TEXT NOT NULL,      -- 下单渠道
    currency        TEXT NOT NULL,      -- 订单币种
    fx_rate_to_usd  REAL NOT NULL,      -- 下单当月汇率
    order_amount    REAL NOT NULL,      -- 【冗余】商品金额合计（原币，不含运费，已扣商品折扣）
    shipping_fee    REAL NOT NULL,      -- 运费（原币）
    status          TEXT NOT NULL,      -- paid/shipped/delivered/cancelled/refunded
    is_first_order  INTEGER NOT NULL,   -- 是否该客户首单 1/0
    coupon_id       TEXT,
    FOREIGN KEY (customer_id) REFERENCES dim_customer(customer_id),
    FOREIGN KEY (site_id) REFERENCES dim_site(site_id)
);

-- 订单明细事实表
CREATE TABLE fact_order_item (
    item_id         TEXT PRIMARY KEY,
    order_id        TEXT NOT NULL,
    product_id      TEXT NOT NULL,
    quantity        INTEGER NOT NULL,   -- 购买件数
    unit_price      REAL NOT NULL,      -- 成交单价（原币，已扣折扣前）
    discount_amount REAL NOT NULL,      -- 该行商品折扣金额（原币）
    item_amount     REAL NOT NULL,      -- 该行实付金额 = quantity*unit_price - discount_amount
    currency        TEXT NOT NULL,
    fx_rate_to_usd  REAL NOT NULL,
    FOREIGN KEY (order_id) REFERENCES fact_order(order_id),
    FOREIGN KEY (product_id) REFERENCES dim_product(product_id)
);

-- 支付事实表
CREATE TABLE fact_payment (
    payment_id  TEXT PRIMARY KEY,
    order_id    TEXT NOT NULL,
    pay_method  TEXT NOT NULL,          -- credit_card/paypal/apple_pay/klarna/bank_transfer
    pay_amount  REAL NOT NULL,          -- 支付金额（原币，含运费）
    paid_at     TEXT,                   -- 支付时间，未支付为 NULL
    status      TEXT NOT NULL           -- success/failed/pending
);

-- 退款事实表
CREATE TABLE fact_refund (
    refund_id     TEXT PRIMARY KEY,
    order_id      TEXT NOT NULL,
    item_id       TEXT,                 -- 单品退款时对应明细行，整单退款为 NULL
    refund_amount REAL NOT NULL,        -- 退款金额（原币）
    refund_reason TEXT NOT NULL,        -- 退款原因
    refund_type   TEXT NOT NULL,        -- 全额退款/部分退款
    refund_at     TEXT NOT NULL,        -- 退款时间
    is_returned   INTEGER NOT NULL      -- 是否已退货入库 1/0
);

-- 物流事实表
CREATE TABLE fact_shipment (
    shipment_id   TEXT PRIMARY KEY,
    order_id      TEXT NOT NULL,
    carrier       TEXT NOT NULL,        -- 承运商
    ship_at       TEXT NOT NULL,        -- 发货时间
    delivered_at  TEXT,                 -- 签收时间，未签收为 NULL
    delivery_days INTEGER,              -- 运输时效（天），未签收为 NULL
    status        TEXT NOT NULL         -- in_transit/delivered/lost/returned
);

-- 站点流量事实表（按天）
CREATE TABLE fact_traffic (
    site_id    TEXT NOT NULL,
    stat_date  TEXT NOT NULL,
    sessions   INTEGER NOT NULL,        -- 会话数
    visitors   INTEGER NOT NULL,        -- 访客数(UV)
    page_views INTEGER NOT NULL,        -- 浏览量(PV)
    PRIMARY KEY (site_id, stat_date)
);

CREATE INDEX idx_order_date   ON fact_order(order_date);
CREATE INDEX idx_order_site   ON fact_order(site_id);
CREATE INDEX idx_order_cust   ON fact_order(customer_id);
CREATE INDEX idx_item_order   ON fact_order_item(order_id);
CREATE INDEX idx_item_prod    ON fact_order_item(product_id);
CREATE INDEX idx_pay_order    ON fact_payment(order_id);
CREATE INDEX idx_refund_order ON fact_refund(order_id);
CREATE INDEX idx_ship_order   ON fact_shipment(order_id);
"""


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------

def weighted_choice(rng: random.Random, pairs):
    """pairs: [(value, weight), ...] -> value"""
    total = sum(w for _, w in pairs)
    r = rng.random() * total
    acc = 0.0
    for value, w in pairs:
        acc += w
        if r <= acc:
            return value
    return pairs[-1][0]


def month_range(start: dt.date, end: dt.date):
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield f"{y:04d}-{m:02d}"
        m += 1
        if m == 13:
            y, m = y + 1, 1


def build_fx(rng: random.Random, months):
    """月度汇率，围绕基准小幅波动，同月内所有订单共用同一汇率。"""
    rows = []
    for month in months:
        for cur, base in FX_BASE.items():
            if cur == "USD":
                rate = 1.0
            else:
                rate = round(base * (1 + rng.uniform(-0.035, 0.035)), 6)
            rows.append((month, cur, rate))
    return rows


def build_dim_date(rng: random.Random):
    rows = []
    d = CAL_START
    while d <= CAL_END:
        iso = d.isocalendar()
        rows.append((
            d.isoformat(), d.year, (d.month - 1) // 3 + 1, d.month, d.strftime("%Y-%m"),
            iso[1], iso[2], 1 if d.weekday() >= 5 else 0,
            1 if d in HOLIDAYS else 0, HOLIDAYS.get(d),
            1 if d in PROMO_DAYS else 0, PROMO_DAYS.get(d),
        ))
        d += dt.timedelta(days=1)
    return rows


def build_customers(rng: random.Random):
    site_pairs = [(s[0], s[7]) for s in SITES]
    rows = []
    for i in range(1, 30001):
        cid = f"C{i:06d}"
        site_id = weighted_choice(rng, site_pairs)
        # 注册时间分布：越靠近现在越多（增长型业务）
        # 注册时间跨越 2023-01 ~ 2026-11，形成「老客底座 + 持续拉新」的结构，
        # 这样 2025 年初就已有相当规模的存量客户，同比才不会失真
        reg = dt.date(2023, 1, 1) + dt.timedelta(days=int(rng.triangular(0, 1420, 780)))
        channel = weighted_choice(rng, CHANNELS)
        country = next(s[2] for s in SITES if s[0] == site_id)
        if rng.random() < 0.06:                       # 少量跨境注册
            country = rng.choice([s[2] for s in SITES])
        level = weighted_choice(rng, MEMBERSHIP)
        if (dt.date(2026, 11, 27) - reg).days > 500 and rng.random() < 0.45:
            level = weighted_choice(rng, [("silver", 40), ("gold", 40), ("platinum", 20)])
        rows.append((
            cid, site_id, reg.isoformat(), channel, country,
            rng.choice(["New York", "Berlin", "Tokyo", "London", "Paris", "Munich",
                        "Osaka", "Manchester", "Lyon", "Chicago", "Hamburg"]),
            level, rng.choice(["18-24", "25-34", "35-44", "45+"]),
            1 if rng.random() < 0.42 else 0,
        ))
    return rows


def build_products(rng: random.Random):
    rows = []
    pid = 0
    for c1, subs in CATEGORIES.items():
        for c2 in subs:
            for _ in range(20):                       # 6*5*20 = 600 个商品
                pid += 1
                brand = rng.choice(BRANDS)
                cost = round(rng.uniform(18, 380), 2)
                usd = round(cost * rng.uniform(1.9, 3.3) / 7.1, 2)
                usd = max(usd, 2.99)
                launch = dt.date(2023, 1, 1) + dt.timedelta(days=int(rng.triangular(0, 1400, 400)))
                rows.append((
                    f"P{pid:04d}", f"{brand} {c2} {pid:04d}", c1, c2, brand, cost, usd,
                    int(rng.uniform(80, 3000)), launch.isoformat(),
                    1 if rng.random() > 0.08 else 0,
                ))
    return rows


def build_coupons(rng: random.Random):
    rows = []
    types = [t for t, _ in COUPON_TYPES]
    for i in range(1, 41):
        ctype = weighted_choice(rng, COUPON_TYPES)
        dv = round(rng.uniform(0.05, 0.25), 2) if ctype == "折扣券" else round(rng.uniform(3, 30), 2)
        rows.append((
            f"CP{i:03d}", ctype, dv, round(rng.uniform(0, 120), 2),
            "2025-01-01", "2026-12-31",
            None if rng.random() < 0.4 else rng.choice([s[0] for s in SITES]),
        ))
    return rows


def seasonality(d: dt.date) -> float:
    if d in PROMO_DAYS:
        return {"双11": 3.2, "黑五": 2.6, "网一": 2.2, "Prime Day": 2.1, "618 大促": 1.8}.get(
            PROMO_DAYS[d], 2.0)
    f = 1.0
    f *= {1: 0.95, 2: 0.85, 3: 0.95, 4: 0.95, 5: 1.0, 6: 1.1,
          7: 1.1, 8: 1.0, 9: 1.0, 10: 1.05, 11: 1.45, 12: 1.25}[d.month]
    if d.weekday() >= 5:
        f *= 1.18
    if d in HOLIDAYS:
        f *= 0.85                                   # 节假日当天自己网站反而略低
    # 业务增长趋势：2026 比 2025 高约 25%
    f *= 1.0 + 0.25 * ((d - DATE_START).days / (DATE_END - DATE_START).days)
    return f


def main() -> int:
    ap = argparse.ArgumentParser(description="构建跨境电商运营分析库")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的数据库文件")
    ap.add_argument("--out", default=str(DB_PATH), help="输出数据库路径")
    args = ap.parse_args()

    out = Path(args.out)
    if out.exists() and not args.force:
        print(f"[skip] {out} 已存在，加 --force 覆盖")
        return 0

    rng = random.Random(SEED)
    months = list(month_range(CAL_START, CAL_END))
    fx_rows = build_fx(rng, months)
    fx = {(m, c): r for m, c, r in fx_rows}
    currency_of = {s[0]: s[4] for s in SITES}
    site_pairs = [(s[0], s[7]) for s in SITES]

    customers = build_customers(rng)
    products = build_products(rng)
    prod_by_site_weight = [p[0] for p in products]
    # 商品热度：齐普夫分布，少数爆款拿走大部分销量
    prod_weight = [1.0 / (i + 1) ** 0.85 for i in range(len(products))]
    prod_wpairs = list(zip(prod_by_site_weight, prod_weight))

    # ---- 客户购买行为建模 ----
    # 1) 约四成注册客户会下单，其余是「注册未转化」，用于计算渠道转化率
    # 2) 下单笔数服从长尾分布：多数人只买 1 次，少数人是重度复购
    # 3) 下单日期按季节权重抽样，且必须晚于注册日期（否则出现「先下单后注册」）
    customer_site = {c[0]: c[1] for c in customers}
    customer_reg = {c[0]: c[2] for c in customers}
    plan: dict[str, int] = {}
    for c in customers:
        if rng.random() < BUY_RATE.get(c[3], 0.40):
            plan[c[0]] = weighted_choice(
                rng, [(1, 58), (2, 20), (3, 10), (4, 6), (6, 4), (10, 2)])

    all_days: list[dt.date] = []
    _d = DATE_START
    while _d <= DATE_END:
        all_days.append(_d)
        _d += dt.timedelta(days=1)
    day_iso = [x.isoformat() for x in all_days]
    day_weight = [seasonality(x) for x in all_days]

    schedule: dict[str, list[str]] = {}
    for cid, n_orders in plan.items():
        i0 = bisect.bisect_left(day_iso, customer_reg[cid])
        if i0 >= len(day_iso):
            continue
        for _ds in rng.choices(day_iso[i0:], weights=day_weight[i0:], k=n_orders):
            schedule.setdefault(_ds, []).append(cid)

    orders, items, payments, refunds, shipments = [], [], [], [], []
    order_no = 0
    item_no = 0
    pay_no = 0
    ref_no = 0
    ship_no = 0

    for d in all_days:
        ds = d.isoformat()
        daily = schedule.get(ds, [])
        if not daily:
            continue
        grouped: dict[str, list[str]] = {}
        for cid in daily:
            grouped.setdefault(customer_site[cid], []).append(cid)
        for site_id, custs in grouped.items():
            cur = currency_of[site_id]
            rate = fx[(ds[:7], cur)]
            for cust in custs:
                order_no += 1
                oid = f"O{order_no:07d}"
                # 下单时间：18-23 点是高峰
                hour = int(rng.triangular(0, 23, 21))
                ts = dt.datetime(d.year, d.month, d.day, hour, rng.randrange(60), rng.randrange(60))
                n_items = weighted_choice(rng, [(1, 62), (2, 25), (3, 9), (4, 4)])
                total = 0.0
                margin = rng.uniform(0.0, 0.30) if d in PROMO_DAYS else rng.uniform(0.0, 0.18)
                for _k in range(n_items):
                    item_no += 1
                    pid = weighted_choice(rng, prod_wpairs)
                    prod = products[int(pid[1:]) - 1]
                    usd_price = prod[6]
                    unit = round(usd_price / rate, 2)          # 折算成站点原币
                    qty = weighted_choice(rng, [(1, 80), (2, 15), (3, 4), (5, 1)])
                    gross = unit * qty
                    disc = round(gross * margin * rng.uniform(0.5, 1.5), 2)
                    disc = min(disc, gross * 0.6)
                    amount = round(gross - disc, 2)
                    total += amount
                    items.append((f"I{item_no:08d}", oid, pid, qty, unit, disc, amount, cur, rate))
                shipping = 0.0 if total > 35 / rate else round(4.99 / rate, 2)
                status = weighted_choice(
                    rng, [("delivered", 58), ("shipped", 18), ("paid", 16),
                          ("cancelled", 4), ("refunded", 4)])
                coupon = None
                if rng.random() < 0.12:
                    coupon = f"CP{rng.randrange(1, 41):03d}"
                orders.append((
                    oid, cust, site_id, ts.strftime("%Y-%m-%d %H:%M:%S"), d.isoformat(),
                    weighted_choice(rng, CHANNELS), cur, rate, round(total, 2),
                    shipping, status, 0, coupon,
                ))

                # 支付
                if status != "cancelled":
                    pay_no += 1
                    paid_ts = ts + dt.timedelta(minutes=rng.randrange(1, 90))
                    pstatus = weighted_choice(rng, [("success", 94), ("failed", 3), ("pending", 3)])
                    payments.append((
                        f"PY{pay_no:08d}", oid,
                        weighted_choice(rng, PAY_METHODS[site_id]),
                        round(total + shipping, 2),
                        paid_ts.strftime("%Y-%m-%d %H:%M:%S") if pstatus == "success" else None,
                        pstatus,
                    ))

                # 退款
                if status in ("refunded", "delivered") and rng.random() < 0.09:
                    ref_no += 1
                    full = rng.random() < 0.45
                    amt = round(total + shipping, 2) if full else round(total * rng.uniform(0.2, 0.8), 2)
                    rts = ts + dt.timedelta(days=rng.randrange(3, 31))
                    refunds.append((
                        f"R{ref_no:07d}", oid, None, amt,
                        weighted_choice(rng, REFUND_REASONS),
                        "全额退款" if full else "部分退款",
                        rts.strftime("%Y-%m-%d %H:%M:%S"),
                        1 if rng.random() < 0.7 else 0,
                    ))

                # 物流
                if status in ("shipped", "delivered", "refunded"):
                    ship_no += 1
                    ship_at = ts + dt.timedelta(days=rng.randrange(1, 4))
                    if status in ("delivered", "refunded"):
                        days = rng.randrange(3, 22)
                        deliv = ship_at + dt.timedelta(days=days)
                        sstatus = "delivered"
                        deliv_s = deliv.strftime("%Y-%m-%d %H:%M:%S")
                    else:
                        days, deliv_s = None, None
                        sstatus = "in_transit" if rng.random() > 0.06 else "lost"
                    shipments.append((
                        f"S{ship_no:07d}", oid, weighted_choice(rng, CARRIERS[site_id]),
                        ship_at.strftime("%Y-%m-%d %H:%M:%S"), deliv_s, days, sstatus,
                    ))

    # 首单标记：按客户最早订单
    first_order = {}
    for o in orders:
        cust = o[1]
        if cust not in first_order or o[3] < first_order[cust]:
            first_order[cust] = o[3]
    orders = [(*o[:11], 1 if o[3] == first_order[o[1]] else 0, o[12]) for o in orders]

    # 流量
    traffic = []
    for site_id, share in site_pairs:
        dd = DATE_START
        while dd <= DATE_END:
            base = 900 * share / 100.0 * seasonality(dd)
            sessions = max(50, int(rng.gauss(base, base * 0.12)))
            traffic.append((
                site_id, dd.isoformat(), sessions,
                int(sessions * rng.uniform(0.72, 0.86)),
                int(sessions * rng.uniform(2.8, 3.8)),
            ))
            dd += dt.timedelta(days=1)

    # 落库
    if out.exists():
        out.unlink()
    conn = sqlite3.connect(out)
    try:
        conn.executescript(DDL)
        conn.executemany("INSERT INTO dim_site VALUES (?,?,?,?,?,?,?)",
                         [s[:7] for s in SITES])
        conn.executemany("INSERT INTO dim_date VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", build_dim_date(rng))
        conn.executemany("INSERT INTO dim_fx_rate VALUES (?,?,?)", fx_rows)
        conn.executemany("INSERT INTO dim_customer VALUES (?,?,?,?,?,?,?,?,?)", customers)
        conn.executemany("INSERT INTO dim_product VALUES (?,?,?,?,?,?,?,?,?,?)", products)
        conn.executemany("INSERT INTO dim_coupon VALUES (?,?,?,?,?,?,?)", build_coupons(rng))
        conn.executemany("INSERT INTO fact_order VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", orders)
        conn.executemany("INSERT INTO fact_order_item VALUES (?,?,?,?,?,?,?,?,?)", items)
        conn.executemany("INSERT INTO fact_payment VALUES (?,?,?,?,?,?)", payments)
        conn.executemany("INSERT INTO fact_refund VALUES (?,?,?,?,?,?,?,?)", refunds)
        conn.executemany("INSERT INTO fact_shipment VALUES (?,?,?,?,?,?,?)", shipments)
        conn.executemany("INSERT INTO fact_traffic VALUES (?,?,?,?,?)", traffic)
        conn.commit()
        conn.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()

    stats = {
        "dim_site": len(SITES), "dim_date": len(build_dim_date(random.Random(0))),
        "dim_fx_rate": len(fx_rows), "dim_customer": len(customers),
        "dim_product": len(products), "dim_coupon": 40,
        "fact_order": len(orders), "fact_order_item": len(items),
        "fact_payment": len(payments), "fact_refund": len(refunds),
        "fact_shipment": len(shipments), "fact_traffic": len(traffic),
    }
    print(f"[ok] 已生成 {out}  ({out.stat().st_size / 1024 / 1024:.1f} MB)")
    for k, v in stats.items():
        print(f"     {k:<16} {v:>8,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
