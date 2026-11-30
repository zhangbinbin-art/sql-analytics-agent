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

## 四、表级口径声明（metadata 新字段）

每张表可以声明以下字段，`consistency.py` 与提示词都从这里读，不再写死：

| 字段 | 取值 | 作用 |
|---|---|---|
| `granularity` | `order` / `item` | 一单一行，还是一单多行明细 |
| `grain_key` | 如 `订单号` / `order_id` | 去重列；`item` 表统计订单数必须用它 |
| `status_field` | 状态列名 | 聚合类查询要求带状态过滤 |
| `status_values` | `{"计入销售": [...], "排除": [...], "单列统计": [...]}` | 状态语义枚举 |
| `time_field` | 归期列（如 `入住日期`） | 时间范围与归期校验 |
| `revenue_column` | 营收列（如 `房费`） | 销售额只能用它 |
| `excluded_revenue_columns` | 不计入营收的列 | 引用即拦截（C3） |

示例（酒店库）：

```json
"预订明细": {
  "granularity": "order",
  "grain_key": "预订编号",
  "status_field": "预订状态",
  "status_values": {"计入销售": ["已入住"], "排除": ["已取消", "待入住", "未到店"]},
  "time_field": "入住日期",
  "revenue_column": "房费",
  "excluded_revenue_columns": ["服务费", "优惠金额", "实付金额"]
}
```

对应的自检：

| 编号 | 触发条件 | 提示 |
|---|---|---|
| C13 | `item` 粒度表用 `COUNT(*)` 统计订单数 | 改用 `COUNT(DISTINCT grain_key)` |
| C3 | 销售额引用了 `excluded_revenue_columns` 里的列 | 换回 `revenue_column` |
| C2 | 聚合类查询缺 `status_field`，或过滤值不在枚举里 | 补状态条件 |

状态分布类问题（「各状态的订单数」）不会误报 C2。

## 五、口径草稿的默认推断规则

上传新表时 `build_draft` 会给出草稿口径，规则如下（**都只是默认值，卡片里可改**）：

| 推断项 | 默认规则 |
|---|---|
| 计入销售 | 仅白名单：已完成、已入住、已支付、已成交、已核销、已履约 |
| 排除 | 以「待」开头的状态、已取消、已退款、未到店、缺货、作废、关闭；其余未匹配白名单的一律保守归入排除 |
| 单列 | **不自动分配**，由用户在卡片里手动归类 |
| 营收列 | 有运费/服务费 → 取毛额（即使同时有折扣）；只有折扣 → 取实付；否则取总额最大的金额列 |
| 粒度 | 行数 / 去重键数 > 1.2 判为 `item`（明细），否则 `order` |

确认后写入 metadata，并把生成的规则记在 `rules_generated` 里；再次确认只替换这一批，
**人工自定义的规则（如双口径对比）不会被覆盖或删除**。

## 六、口径注入（确认后生效）

`metadata.confirmed=true` 的库，口径会以三段硬约束注入提示词，并由自检强制：

| 注入内容 | 来源 | 自检 |
|---|---|---|
| 销售额必须 `SUM(<revenue_column>)`，禁止对其他列求和 | `revenue_column` / `excluded_revenue_columns` | C3 / C17 |
| 状态必须写成 `IN (计入销售 ∪ 单列)`，禁止只写 `NOT IN` | `status_values` | C18 |
| 订单数必须 `COUNT(DISTINCT <grain_key>)` | `grain_key` | C13 |

C17/C18 只在 `confirmed=true` 时启用——未确认的库（如自建基准）仍按原有宽松规则，
避免把「基准用 `<> 'cancelled'`」误判成错误。

营收列默认优先级（按业务语义，不看总额）：

```
实付/支付金额/净额  >  房费/商品金额（毛额）  >  其它金额列  >  单数值列兜底
```

有净额列时，毛额列自动进入「不计入营收」；营收列同时出现在排除列表会直接报错。

## 七、多表导入的口径隔离

一个 Excel 有多个 sheet 时，**每张表各自推断、各自声明**，互不共用：

| 位置 | 说明 |
|---|---|
| `tables[<表名>]` | 每张表独立的 granularity / grain_key / status_* / time_field / revenue_column |
| `rules_by_table[<表名>]` | 每张表自己的自动规则，确认时只替换当前表的 |
| `rules` | 汇总后的规则列表，多表时带 `[表名]` 前缀 |

约束（回归测试覆盖）：

1. 确认 A 表不会清空 B 表的声明与规则。
2. `apply_draft` 只替换当前表的自动规则，其它表的保留。
3. 口径回显按 SQL 里实际出现的表逐表输出，并带表名前缀。
4. C17/C18 使用各自表的声明，对每张表都生效。

## 八、日期与时间戳处理

`cleaner.normalize_date(value)` 统一各种写法：

| 输入 | 输出 |
|---|---|
| `2026-01-02` / `2026/1/2` / `2026.01.02` / `2026年1月2日` | `2026-01-02` |
| `2026-01-02 10:00` / `2026/1/2 14:30` / `2026-01-02T10:00:00` | `2026-01-02`（只取日期） |
| `2026-02-30`、`不是日期`、`¥1,234.50` | `None`（非法则不转换） |

规则：

1. **时分秒只用于排序展示**，归期按日期比较（左闭右开）。
2. **解析失败的值不静默丢弃**：写入清洗报告的 `unparsed_dates` 并给出 warning。
3. **日期列按取值判定**，不只看列名：抽样 50 行，归一化成功率 ≥ 80% 即视为日期列。
4. **SQL 边界**：`>= '起始日' AND < '次日'`；若该列仍含时间戳，用 `date(列)` 包裹比较。
