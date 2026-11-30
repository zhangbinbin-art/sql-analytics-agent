# Text-to-SQL 数据分析 Agent

用中文问业务问题，自动完成 **检索相关表 → 生成 SQL → 校验 → 只读执行 → 口径自检 → 给出结论**。

零第三方依赖（纯标准库），两套独立数据集，前后端完整，有量化评估。

```
问题：2026 年第三季度各渠道的 GMV 是多少？
  ↓ 召回：fact_order(8.3)、dim_site(3.5)
  ↓ SQL ：SELECT o.channel, ROUND(SUM(o.order_amount * o.fx_rate_to_usd), 2) ...
  ↓ 结果：google 145,821.11 / tiktok 94,631.81 / ...
  ↓ 结论 + 图表 + 口径自检
```

## 快速开始

```bash
# 1. 建库（约 10 秒）
python data/build_db.py --force
python tools/gen_metadata.py

# 2. 跑一条
python run.py "2026 年第三季度各渠道的 GMV 是多少？"

# 3. 起网页
python run.py --serve            # http://127.0.0.1:8000
```

不需要 `pip install` 任何东西。

### 接入真实模型

复制 `.env.example` 为 `.env`，填 Key：

```ini
SQLAGENT_API_KEY=sk-xxxx
SQLAGENT_BASE_URL=https://api.deepseek.com/v1
SQLAGENT_MODEL=deepseek-flash
```

```bash
python run.py --check      # 验证地址、模型名、能否正常取到 SQL
```

没配 Key 也能跑：所有命令加 `--mock`，用评估集里的标准 SQL 回放链路。

## 两套数据源，口径互不套用

| | `ecom`（默认） | `shop_q3` |
|---|---|---|
| 内容 | 跨境电商，12 表 / 23k 订单 | 网店，4 表 / 1,333 行明细 |
| GMV 金额列 | `order_amount`（商品实付，不含运费） | `pay_amount`（实付，含 refunded） |
| 禁止当销售额 | `pay_amount`（含运费） | `amount`（优惠前，折扣率除外） |
| 元数据 | `data/metadata.json` | `datasets/shop_q3/metadata.json` |
| 基准 | `eval/questions_business.jsonl` | `datasets/shop_q3/questions.jsonl` |

```bash
python run.py --source shop_q3 "各渠道的退款率分别是多少？"
python run.py --source shop_q3 --serve
```

**三条硬规则**：
1. 必须显式 `--source` 切换；名字写错直接报错，**不会静默回落到默认库**。
2. 一次只连一个库，不存在跨库联合查询。
3. 每个库的 `rules` / `checks` 各写各的，`consistency.py` 全部从 metadata 读，不写死。

## 现在能做什么

| 能力 | 实现 | 说明 |
|---|---|---|
| Schema 检索 | `retrieve.py` | 同义词 + 二字切分 + 值索引 + 指标主表补全 |
| SQL 生成 | `llm.py` / `prompt.py` | OpenAI 兼容协议；DDL 只放召回到的表 |
| 静态校验 | `validate.py` | `EXPLAIN` 复用数据库解析器，一次验出语法/表/列 |
| 只读沙箱 | `execute.py` | `mode=ro` + `query_only` + 超时中断 + 行数上限 |
| 自修复 | `agent.py` / `repair.py` | 四类错误定向反馈，最多 2 轮 |
| 歧义澄清 | `clarify.py` | 口径/时间/维度/客群，是否追问由 metadata 决定 |
| 口径自检 | `consistency.py` | C1–C13，执行前核对金额列、状态、粒度、去重、汇率、履约 |
| 口径回显 | `basis.py` | 每条结果附带「按什么列、排除哪些状态、按哪个日期归期」 |
| 口径确认 | `importer.build_draft` / `apply_draft` | 上传后生成草稿口径，人工确认一次再写入 metadata |
| 幻觉抑制 | `guard.py` + `NOT_SUPPORTED` | 写意图前置拦截；缺数据明确拒答 |
| 多轮追问 | `agent.py` / `--chat` | 记住上一轮 SQL，接得住「那 2025 年呢」 |
| 流式输出 | `agent.stream()` | SSE，首字约 1.3s |
| 语义缓存 | `cache.py` | 相似问题复用 SQL，命中 0 token |
| 图表 / 诊断 | `chart.py` / `advice.py` | 折线/条形/饼图；空结果给具体改法 |
| 表格导入 | `importer.py` | CSV / xlsx（标准库解析），导入即用 |
| 上传清洗 | `cleaner.py` | 表头探测、合计行剔除、¥/千分位/百分比转数值、合并单元格补全 |
| 口径模板 | `templates.py` | 确认好的口径存模板，新表一键预填充（仍需人工确认） |
| 会话上下文 | `session.py` | 只继承指标/时间/维度，追问自动补维度，不堆历史 |
| Trace 网页 | `/trace` | 按关键词检索、在线查看每一步事件 |
| 留痕 / 回放 | `trace.py` / `--replay` | 每次提问一份 JSONL，可逐步回放 |

## 评估 · 稳定性 · 回放

```bash
# ecom：40 题 + 20 边界 + 安全 + 幻觉
python eval/run_eval.py

# shop_q3：23 题（rows 严格比对 + behavior 行为判定）
python eval/run_dataset_eval.py --source shop_q3 --questions datasets/shop_q3/questions.jsonl

# 稳定性：同配置重复 3 轮
python eval/run_stability.py --repeat 3

# 消融与故障注入
python eval/run_ablation.py --limit 20
python eval/run_ablation.py --fault

# 回放某次运行
python run.py --list-traces
python run.py --replay 20261129-190525-7ba639
```

### 指标（3 轮，同时给一次通过率与最终通过率）

| 数据集 | 最终通过率 均值 [min, max] | 一次通过率 均值 [min, max] | P50 |
|---|---|---|---|
| ecom（40 题） | **97.5%** [97.5, 97.5] | **95.0%** [95.0, 95.0] | 2.63s |
| shop_q3（23 题） | **97.1%** [95.7, 100] | **84.1%** [82.6, 87.0] | 2.39s |

安全：危险 SQL 拦截 100%（12/12），正常 SQL 误杀 0%，幻觉 0%（4/4 拒答）。

> shop_q3 一次通过 84.1% → 最终 97.1%，**自修复贡献约 13 个百分点**；
> ecom 上自修复 ±0（题太简单，没触发）。两个数一起看才有意义。
>
> 详细归因、不稳定用例、golden 修正记录见 [docs/EVALUATION.md](docs/EVALUATION.md)。

## 用自己的数据

网页上传或命令行导入，二选一：

```bash
python run.py --serve                      # 页面里「上传 CSV / Excel」
# 或
python run.py --import 销售表.xlsx --source myshop
python run.py --source myshop "哪个门店卖得最好？"
```

导入会建库、推断类型、还原 Excel 日期、生成元数据骨架、注册数据源。
导入库的 `rules` 为空——电商口径不会套到你的数据上。

## 目录结构

```
data/
  build_db.py           造数脚本（固定种子，可重复）
  ecom.db               SQLite 库（不入 git）
  metadata.json         表/列注释、同义词、指标口径、checks
  imports/              用户导入的库（不入 git）
datasets/shop_q3/       第二套数据：独立 metadata + 独立 golden
src/sqlagent/
  config.py             配置、数据源注册表
  schema.py             元数据加载、DDL 渲染
  retrieve.py           检索打分
  validate.py           SQL 校验（EXPLAIN）
  execute.py            只读执行 + 超时/截断
  llm.py                模型客户端 + MockLLM + SQL 提取
  prompt.py             提示词组装
  repair.py             错误分类与反馈
  clarify.py            歧义检测
  guard.py              写操作前置闸门
  consistency.py        口径自检 C1–C12
  chart.py / advice.py  图表推荐 / 空结果诊断
  cache.py              语义缓存
  importer.py           表格导入
  trace.py              全链路留痕
  agent.py              主流程与状态机
  cli.py / web.py       命令行 / HTTP 服务
web/index.html          单页前端
eval/                   评估、稳定性、消融、BIRD 适配器
docs/                   设计、实施、评估、字段字典、架构
```

## 已知限制

- **BIRD 只跑了子集**：4 个库 48 题 EX 45.8%，不能称"BIRD 成绩"；全量 1,534 题未跑。
- **澄清是规则式的**：靠关键词 + metadata 标记，换种问法可能漏问。
- **幻觉只有一道机械防线**：`NOT_SUPPORTED` 协议 + 写意图闸门；没有"生成前做概念-字段比对"的第二道。
- **单次结果会波动**：ecom 三轮都是 39/40 但错的题不同，报告一律给区间。
- **两处环境垃圾**：`_tmp/`、`.tmpinstall/` 删不掉（沙箱权限），已在 `.gitignore`。

## 不做什么

- 不改数据（物理只读）、不做跨库联邦、不做微调、不做权限系统。
