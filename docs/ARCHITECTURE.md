# 架构说明

> 目标：讲清「一次提问发生了什么」「每个模块管什么」「哪些是确定性代码、哪些是模型调用」，
> 以及两套数据源的口径是怎么隔离的。

## 一、一次提问的完整数据流

```
用户问题
   │
   ▼
[确定性] guard.is_write_request      写操作意图？ → 直接拒答（不调模型）
   │ 否
   ▼
[确定性] clarify.detect              口径/时间/维度/客群歧义？ → 返回选项，等用户选
   │ 否
   ▼
[确定性] cache.get                   相似问题（二字组 Jaccard ≥ 0.9）？ → 复用 SQL
   │ 未命中
   ▼
[确定性] retrieve                    同义词 + 二字切分 + 值索引 + 指标主表 → 表与列
   │
   ▼
[确定性] prompt.build_user_prompt    DDL（只放召回到的表）+ rules + 指标口径 + 取值提示 + few-shot
   │
   ▼
[模型]  llm.complete / stream        生成 SQL（推理模型可能先产 reasoning_content）
   │
   ▼
[确定性] extract_sql                 从 ```sql 代码块里抠出 SQL
   │
   ▼
[确定性] validate                    EXPLAIN 预检：只读 / 单语句 / 语法 / 表列存在
   │ 失败 ─┐
   ▼        │
[确定性] consistency.check(C1–C12)    口径自检：金额列 / 状态 / 去重 / 汇率 / 履约 / 行放大
   │ 失败 ─┤
   ▼        │
[确定性] execute.run                 只读连接 + 进度回调超时 + fetchmany 截断
   │ 失败 ─┤
   ▼        │
[确定性] chart / advice               有数据→图表建议；无数据→具体改法
   │        │
   ▼        ▼
[模型]  summary（或模板兜底）   ◄── 失败时：repair.build_feedback → 回到「生成」，最多 2 轮
   │
   ▼
Answer：sql / result / summary / chart / advice / checks / usage / trace_id
```

**确定性步骤 8 个，模型调用 2 个**（生成、总结）。能交给数据库和规则做的，绝不问模型。

## 二、模块职责边界

| 模块 | 管什么 | 不管什么 |
|---|---|---|
| `guard.py` | 写操作意图拦截 | 不判断 SQL 本身 |
| `clarify.py` | 是否该追问、问什么、给哪些选项 | 不生成 SQL |
| `cache.py` | 相似问题复用 SQL、按 metadata 哈希失效 | 不校验 SQL 是否还合法（复用前仍走 validate） |
| `retrieve.py` | 选表选列、给打分 | 不生成 DDL 文本 |
| `prompt.py` | 提示词组装顺序与裁剪 | 不发请求 |
| `llm.py` | HTTP、重试、空正文检测、SQL 提取 | 不判断 SQL 对错 |
| `validate.py` | 能不能跑、危不危险 | 不管算得对不对 |
| `consistency.py` | 口径对不对（同一指标的算法是否一致） | 不管语法，也不改数值 |
| `execute.py` | 执行与资源保护 | 不做业务判断 |
| `repair.py` | 把错误翻译成可执行的修改指令 | 不决定重试几次（由 agent 控制） |
| `agent.py` | 状态机、重试编排、结果组装 | 不实现具体规则 |
| `chart.py` / `advice.py` | 结果形态判断与建议 | 不参与取数 |

## 三、口径是怎么注入的（两库隔离的核心）

`metadata.json` 里有四个区块，分别流向不同位置：

| 区块 | 流向 | 作用 |
|---|---|---|
| `rules` | `prompt.build_user_prompt` | 每次生成都注入，模型先看到规则 |
| `metrics`（definition / aliases / tables） | 命中时注入 + 影响检索加权 | 指标口径与主表 |
| `tables[].columns[].comment` | 渲染进 DDL | 告诉模型每个字段是什么 |
| `checks` | `consistency.check` | 自检用的机器可读配置 |
| `data_start` / `data_end` | `clarify.detect` | 澄清文案里的数据范围 |

`checks` 的字段（每个库自己填，互不套用）：

```json
{
  "sales_amount_column": "order_amount",           // 销售额该用哪一列
  "forbidden_sales_columns": ["pay_amount", "shipping_fee"],  // 禁止冒充销售额的列
  "order_table": "fact_order",                     // 订单表名
  "status_filter": "status <> 'cancelled'",        // 状态口径
  "fulfillment_keywords": ["履约", "签收天数"],     // 触发履约口径检查的问题词
  "fulfillment_forbidden": ["delivery_days"],      // 履约场景禁用的列
  "fulfillment_expression": "julianday(delivered_at) - julianday(order_date)"
}
```

两套库的差异就落在这里：ecom 的销售额是 `order_amount`、禁用 `pay_amount`；
shop_q3 的销售额是 `pay_amount`、禁用 `amount`（折扣率场景除外）。**代码一行不改。**

### consistency.py：哪些写死、哪些从 metadata 读

| 写死（检查的"逻辑"） | 从 metadata 读（检查的"事实"） |
|---|---|
| C1–C12 各自的判定模式（正则、条件组合） | 金额列名、禁用列 |
| 销售额关键词表（GMV / 销售额 / 客单价…） | 订单表名、状态表达式 |
| 折扣率关键词（豁免 C3） | 履约关键词、禁用列、计算表达式 |
| 时间范围左闭右开的判定规则 | 数据范围（供澄清用） |

判断原则：**"什么算错"是通用的，写成代码；"这个库的列叫什么"是领域事实，放进 metadata。**

## 四、失败处理的三条路径

| 触发 | 处理 | 上限 |
|---|---|---|
| 校验失败 / 自检命中 / 执行报错 | 构造定向反馈 → 重写 SQL | 2 轮，之后带警告执行 |
| 模型只用文字反问、不给 SQL | 明确要求"按默认口径直接生成" | 同上 |
| 数据缺失 / 写操作 | 不重试，直接拒答或澄清 | — |

第 2 轮起不再加 few-shot，避免上下文过长导致自我循环。

## 五、口径确认流程

```
上传表格 → build_draft(db, table) 生成草稿
            ├─ 金额候选（按总额排序，剔除优惠/运费/服务费/实付）
            ├─ 数量列 / 状态列及枚举 / 日期候选 / 维度列
            └─ 粒度（行数 vs 去重键）与去重键
        → 网页「口径确认」卡片（可改）
        → apply_draft(metadata_path, fields) 写回 metadata
            ├─ 表级声明（granularity / grain_key / status_* / time_field / revenue_column）
            └─ 重建 rules / checks / metrics
        → trace 记录 metadata_confirmed（旧值 → 新值），--replay 可见
```

未确认时用的是推断口径并带警告；确认后 `metadata.confirmed=true`，之后所有提问都用这套口径。

## 六、口径回显（确定性）

`basis.describe_basis(sql, catalog)` 从 **metadata 声明 + 实际 SQL** 推导一句话口径，
不经过模型，所以不会被"发挥"：

```
口径：营收列=房费（不含 服务费、优惠金额、实付金额）；状态=已入住；
      归期=入住日期（2026-01-01 ~ 2027-01-01，左闭右开）
```

改动状态过滤条件，这行文字会跟着变——这也是验收方式：它必须与 SQL 一致。

## 七、可观测性

每次提问写 `traces/<时间戳>-<id>.jsonl`，事件包括：
`start / guard / clarify / cache_hit / retrieve / generate / sql / validate_fail /
consistency / execute / execute_fail / extract_fail / end`。

`python run.py --replay <id>` 按时间轴重放，用于复盘和演示。

## 八、为什么不用框架

- 状态机只有 5 个分支，手写 200 行可读、可断点、可单测；
- LangGraph 之类的抽象会把「哪一步出错」藏在框架回调里，而本项目最需要定位的恰恰是这一步；
- 零依赖也意味着别人 clone 下来就能跑，不用配环境。

## 九、本轮新增模块

| 模块 | 职责 |
|---|---|
| `cleaner.py` | 上传前清洗：表头探测、合计行剔除、货币/百分比转数值、合并单元格补全；返回清洗报告供预览 |
| `templates.py` | 口径模板：保存/列出/应用到草稿（只预填充，不跳过确认） |
| `session.py` | 会话上下文：只存指标/时间/维度/上一版 SQL，控制会话数量上限 |
| `traceview.py` | Trace 检索：`/api/traces`、`/api/trace?id=`，支撑 `/trace` 页面 |

澄清逻辑改为两段：`structural()` 只判「必须澄清」（没指标却问数值），
`optional_hints()` 只给提示（未指定维度/时间默认给总数），不再打断用户。
