# 字段字典 · 金额与状态

> 这份表就是 `data/metadata.json` 里列注释的来源（由 `tools/gen_metadata.py` 生成），
> 会随 DDL 一起注入提示词，所以模型看到的和我写的是一致的。

## 一、金额类字段

| 字段 | 所在表 | 语义 | 含运费 | 含折扣 | 用于 |
|---|---|---|---|---|---|
| `order_amount` | `fact_order` | 商品金额合计（原币）= 明细 `item_amount` 之和 | 否 | 已扣 | **GMV / 销售额 / 客单价 / ARPU** |
| `shipping_fee` | `fact_order` | 运费（原币），独立列 | — | — | 不参与任何销售指标 |
| `item_amount` | `fact_order_item` | 明细行实付 = `quantity × unit_price − discount_amount` | 否 | 已扣 | 商品/类目维度的销售额 |
| `discount_amount` | `fact_order_item` | 明细行折扣金额 | — | — | **仅**用于计算折扣率 |
| `pay_amount` | `fact_payment` | 支付金额，**仅 `status='success'` 的记录有效** | **是** | 已扣 | 支付成功率、支付方式类指标 |
| `refund_amount` | `fact_refund` | 退款金额（原币） | — | — | 退款率分子 |

**三条硬约束**：

1. `pay_amount` 禁止当销售额——它含运费，且隐含了"只算成功支付"的状态过滤。
2. `discount_amount` 只用于折扣率，不参与销售额。
3. `order_amount` 已经是明细汇总，**再用它 join `fact_order_item` 求和会翻倍**。

## 二、状态范围

| 指标类别 | 状态条件 | 说明 |
|---|---|---|
| 销售类（GMV、订单数、客单价、ARPU、销量、复购率、转化率） | `status <> 'cancelled'` | `paid` / `shipped` / `delivered` / `refunded` 都计入 |
| 支付类（支付成功率、支付方式） | `fact_payment.status = 'success'` | 支付表自己的状态，与订单状态无关 |
| 退款类 | 不筛订单状态 | 退款单独统计，不冲抵 GMV |
| 物流类 | `status = 'delivered'` 且 `delivery_days` 非空 | 求平均时必须过滤空值 |

**退款率默认口径**：`sum(refund_amount × fx_rate_to_usd) / sum(order_amount × fx_rate_to_usd)`，
分母是**含退款单**的 GMV（不扣退款）。只有用户明确说"净销售额"时才做净额抵扣。

## 三、这些规则在哪生效

| 位置 | 作用 |
|---|---|
| `metadata.json` → `rules` | 每次生成都注入提示词，模型先看到规则 |
| `consistency.py`（C1–C8） | 生成后、执行前静态核对，命中就带反馈重写 |
| `guard.py` | 写操作意图前置拦截，连模型都不调用 |
| 界面「口径说明」 | 直接读 `metadata.rules`，与提示词同源 |
