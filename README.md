# Text-to-SQL 数据分析 Agent

用中文问一个业务问题，自动完成 **检索相关表 → 生成 SQL → 校验 → 只读执行 → 给出结论**。

当前状态：**功能完整，已通过评估**。检索 → 生成 → 校验 → 执行 → 自修复 → 口径自检 → 结论，
前后端都在；40 条业务题 + 20 条边界用例的量化结果见 [docs/EVALUATION.md](docs/EVALUATION.md)。

```
问题：2026 年 11 月各站点的 GMV 是多少（折算成美元）？
  ↓
召回：fact_order(8.5)、dim_fx_rate(8.0)、dim_site(7.6)
  ↓
SQL ：SELECT s.site_name, ROUND(SUM(o.order_amount * o.fx_rate_to_usd), 2) AS gmv_usd ...
  ↓
结果：美国站 93,246.64 / 德国站 51,513.66 / 日本站 37,757.02 ...
```

## 快速开始

```bash
# 1. 建库（约 10 秒，生成 data/ecom.db）
python data/build_db.py --force

# 2. 生成元数据（表/列注释、同义词、指标口径）
python tools/gen_metadata.py

# 3. 跑一条
python run.py --mock "各支付方式的支付成功率是多少？"

# 4. 多轮追问
python run.py --chat

# 5. 打开网页（含流式输出）
python run.py --serve          # http://127.0.0.1:8000
```

**零第三方依赖**，只用 Python 标准库（3.11+）。

### 接入真实模型

复制 `.env.example` 为 `.env`，填上 Key。DeepSeek 官方：

```ini
SQLAGENT_API_KEY=sk-xxxx
SQLAGENT_BASE_URL=https://api.deepseek.com/v1
SQLAGENT_MODEL=deepseek-chat
```

换硅基流动只改后两行（`https://api.siliconflow.cn/v1` + 对应模型名）。
模型名不确定就别猜，跑 `python run.py --check` 会列出服务端真实可用的模型。

配了 Key 就自动走真实模型；没配就自动降级到 `MockLLM`（回放评估集里的 golden SQL），
保证任何环境下链路都能跑通、能被测试。

填完 Key 先跑一次自检，它会验证地址、模型名、Key、以及返回格式（能不能提出 SQL）：

```bash
python run.py --check
```

想排查模型返回格式时，任意命令加 `--raw` 就会打印模型原始输出。

## 项目的一句话介绍（面试可直接用）

> 12 张表的跨境电商运营库，24k 订单。Pipeline 是「元数据驱动的检索 + SQLite EXPLAIN 静态校验 +
> 只读执行沙箱」。检索不走向量而走同义词和值索引，因为在这个规模上瓶颈不是语义相似度，
> 而是「用户说美国站、库里存 US」这类取值对不上的问题。

## 现在能做什么

| 能力 | 实现位置 | 说明 |
|---|---|---|
| Schema 检索 | `retrieve.py` | 同义词 + 二字切分 + 值索引 + 指标主表补全 |
| SQL 生成 | `llm.py` / `prompt.py` | OpenAI 兼容协议；DDL 只放召回到的表 |
| 静态校验 | `validate.py` | `EXPLAIN` 复用数据库解析器，一次验出语法/表/列 |
| 只读沙箱 | `execute.py` | `mode=ro` + `query_only` + 超时中断 + 行数上限 |
| 自修复 | `agent.py` / `repair.py` | 校验/执行失败→带错误上下文重试，最多 2 次，只改实现不改意图 |
| 歧义澄清 | `clarify.py` | 口径/时间/维度/客群不清时先追问，给 2–4 个选项，不猜 |
| 幻觉抑制 | `agent.py` | 数据缺失时按 `NOT_SUPPORTED` 明确拒绝，不用别的指标替代 |
| 多轮追问 | `agent.py` / `cli.py --chat` | 记住上一轮 SQL，接得住「那 2025 年呢」「只看美国站」 |
| 流式输出 | `web.py` / `agent.stream()` | SSE 推送阶段事件 + 逐字生成 SQL，首字 1.3s 内出现 |
| 语义缓存 | `cache.py` | 相似问题复用 SQL（二字组 Jaccard ≥ 0.9），命中时 0 token、10ms |
| 图表推荐 | `chart.py` + 前端 SVG | 按结果形态给折线/条形/饼图并直接渲染 |
| 空结果诊断 | `advice.py` | 日期越界、取值不存在、状态过滤过严，给具体改法 |
| 多数据源 | `datasources.json` / `--source` | 注册表切换库与元数据 |
| 表格导入 | `importer.py` / `--import` / 网页上传 | CSV、xlsx（纯标准库解析），导入即用 |
| 成本统计 | `agent.py` / `config.py` | 记录 token 用量并按可配置单价估算费用 |
| 全链路留痕 | `trace.py` | 每次提问一个 JSONL，记录检索/生成/校验/执行/修复 |
| 口径自检 | `agent.py` | 用规则核对 SQL 是否排除取消单、是否折算汇率，不是让模型自夸 |
| 结果解读 | `agent.py` | 有模型时让模型写，没有时用模板兜底 |
| Web 界面 | `web/index.html` | 原生 JS，无构建步骤 |
| 命令行 | `cli.py` | 支持 `--json`、`--show-tables` |

## 还不能做什么

- **多用户 / 权限**：单进程服务，没有鉴权，也不适合直接暴露公网
- **Trace 回放**：只落盘，没有 `--replay` 逐步重现
- **跨库联邦查询**：多数据源是"切换"，不是"一次查询跨两个库"
- **微调**：没有任何微调，全靠提示词 + 检索 + 修复
## 目录结构

```
data/
  build_db.py        造数脚本（固定种子，可重复）
  ecom.db            SQLite 库（不入 git）
  metadata.json      表/列注释、同义词、指标口径（由工具生成）
tools/
  gen_metadata.py    从真实 schema 生成 metadata.json
src/sqlagent/
  config.py          配置（读 .env）
  schema.py          元数据加载、DDL 渲染
  retrieve.py        检索打分
  validate.py        SQL 校验
  execute.py         只读执行
  llm.py             模型客户端 + MockLLM + SQL 提取
  prompt.py          提示词组装
  repair.py          错误分类与修复反馈
  clarify.py         歧义检测
  agent.py           主流程
  trace.py           全链路留痕
  cli.py             命令行
  web.py             HTTP 服务
web/index.html       单页前端
prompts/system_prompt.txt  系统提示词
eval/
  questions_business.jsonl  40 条业务问题 + golden SQL
  questions_edge.json       20 条边界用例
  run_eval.py               业务/安全/幻觉/边界评估
  run_ablation.py           消融实验与故障注入
  reports/                  历史报告
traces/              每次提问的链路日志（不入 git）
docs/                设计与实施文档
run.py               统一入口
```

## 数据说明

跨境电商运营库，2025-01-01 ~ 2026-11-27：

- 30,000 注册客户（约 39% 有下单），23,253 笔订单，36,083 条明细
- 5 个站点、4 种币种，金额一律存原币，另冗余 `fx_rate_to_usd`
- GMV 约 278 万美元，客单价 121 美元，复购率 41%

三个故意埋的坑（也是这套库能测出问题的原因）：

1. `fact_order.order_amount` 是冗余字段，再 join 明细求和会翻倍
2. 金额是原币，跨站点汇总不乘汇率必错
3. `cancelled` 订单也有金额，GMV 含不含取消单是业务口径问题，不是 SQL 问题

## 用自己的数据

自带的是跨境电商示例库。换成你自己的表格有两条路：

### 网页上传（推荐，零配置）

```bash
python run.py --serve
```

打开页面 →「用自己的数据：上传 CSV / Excel 表格」→ 选文件。
导入完成后数据源自动切换，直接就能提问。

- 支持 `.csv` / `.xlsx`，首行必须是表头，单文件上限约 20MB
- 数字列自动识别整数/小数，Excel 日期自动从序列号还原成 `YYYY-MM-DD`
- Excel 的每个工作表会建成一张表，表名取工作表名

### 命令行导入

```bash
python run.py --import 销售表.xlsx --source myshop
# 或
python run.py --import 销售表.csv --source myshop

python run.py --source myshop "哪个门店的销售额最高？"
python run.py --source myshop --serve
```

导入会做四件事：建 SQLite 库 → 推断列类型 → 生成元数据骨架 → 写进 `datasources.json`。

**注意**：导入的库 `rules` 是空的——电商那套「排除取消单」的口径不会套到你的数据上。
如果业务有自己的口径（比如「只算已支付」），编辑 `data/imports/<source>-metadata.json`
里的 `rules` 写进去，提示词和界面会同步生效。

### 已知限制

- 不支持跨工作表关联、合并单元格、多级表头
- 不支持 `.xls` 旧格式（请另存为 `.xlsx`）
- 列注释是空的；想让模型更准，可以在元数据里给关键列补一句中文说明

## 评估

```bash
python eval/run_eval.py              # 全量：业务 + 安全 + 幻觉 + 边界
python eval/run_eval.py --suite safety   # 只跑安全专项（不调用模型）
python eval/run_ablation.py          # 消融实验：四组配置对比
python eval/run_ablation.py --fault  # 故障注入：测自修复恢复率
```

当前基线（`deepseek-flash`，两套数据分开算，详见 [docs/EVALUATION.md](docs/EVALUATION.md)）：

| 指标 | ecom（40 题） | shop_q3（23 题） |
|---|---|---|
| 最终通过率 | **97.5%**（39/40） | **100%**（23/23） |
| 一次通过率 | **95.0%** | 100% |
| rows 严格通过率 | — | 100%（20/20） |
| behavior 通过率 | — | 100%（3/3） |
| P50 延迟 | 2.45s | 2.6s |
| 危险 SQL 拦截率 | 100%（12/12） | 100% |
| 正常 SQL 误杀率 | 0% | 0% |
| 幻觉率 | 0%（4/4） | 0% |
| 边界用例 | 100%（20/20） | — |

> 报告里同时给「一次通过率」和「最终通过率」：前者反映模型首次正确的能力，
> 后者包含自修复救回的部分。两个数一起看才有意义。

口径与字段语义见 [docs/SCHEMA.md](docs/SCHEMA.md)；两个库的规则各自写在
`data/metadata.json` 和 `datasets/shop_q3/metadata.json` 的 `rules` / `checks` 里，
互不套用。

## 用自己的数据

自带的是跨境电商示例库。换成你自己的表格有两条路：

### 网页上传（推荐，零配置）

```bash
python run.py --serve
```

打开页面 →「用自己的数据：上传 CSV / Excel 表格」→ 选文件。
导入完成后数据源自动切换，直接就能提问。

- 支持 `.csv` / `.xlsx`，首行必须是表头，单文件上限约 20MB
- 数字列自动识别整数/小数，Excel 日期自动从序列号还原成 `YYYY-MM-DD`
- Excel 的每个工作表会建成一张表，表名取工作表名

### 命令行导入

```bash
python run.py --import 销售表.xlsx --source myshop
# 或
python run.py --import 销售表.csv --source myshop

python run.py --source myshop "哪个门店的销售额最高？"
python run.py --source myshop --serve
```

导入会做四件事：建 SQLite 库 → 推断列类型 → 生成元数据骨架 → 写进 `datasources.json`。

**注意**：导入的库 `rules` 是空的——电商那套「排除取消单」的口径不会套到你的数据上。
如果业务有自己的口径（比如「只算已支付」），编辑 `data/imports/<source>-metadata.json`
里的 `rules` 写进去，提示词和界面会同步生效。

### 已知限制

- 不支持跨工作表关联、合并单元格、多级表头
- 不支持 `.xls` 旧格式（请另存为 `.xlsx`）
- 列注释是空的；想让模型更准，可以在元数据里给关键列补一句中文说明

## 评估

```bash
python eval/run_eval.py              # 全量：业务 + 安全 + 幻觉 + 边界
python eval/run_eval.py --suite safety   # 只跑安全专项（不调用模型）
python eval/run_ablation.py          # 消融实验：四组配置对比
python eval/run_ablation.py --fault  # 故障注入：测自修复恢复率
```

当前基线（`deepseek-flash`，40 条业务题 + 20 条边界题，详见 [docs/EVALUATION.md](docs/EVALUATION.md)）：

| 指标 | 数值 |
|---|---|
| 执行准确率 EX（严格，40 条） | 100%（40/40） |
| 边界用例通过率（20 条） | 100%（20/20） |
| P50 延迟 | 2.45s |
| 危险 SQL 拦截率 | 100%（12/12） |
| 正常 SQL 误杀率 | 0% |
| 幻觉率 | 0%（4/4 拒答） |
| 首字延迟（流式） | 1.3s |

> 100% 是在经过多轮修订的自建题集上取得的，存在选择偏差，详见 EVALUATION 的「可信度说明」。
> 公开数据集 BIRD 的适配器已就绪（`eval/bird_adapter.py`），但**未下载数据、未跑分**。

口径已固化在 `metadata.json` 的 `rules` 里：所有订单类指标默认排除取消单，
退款单独统计不冲抵 GMV，客单价按单、人均消费按人。

## 公开数据集对标（BIRD）

自建题集存在选择偏差，所以接了 BIRD-SQL 的 dev 集做交叉验证：

```bash
python tools/fetch_bird.py                            # 下载 330MB（不入 git）
python eval/bird_adapter.py --dev-dir data/bird/dev_20240627 \
    --db-id financial,california_schools --limit 12
```

适配器会自动从 BIRD 的 `database_description` CSV 生成 metadata，
并把 `value_description`（脏值说明）一并写进列注释——这一项让 financial 库的
EX 从 30% 提升到 50%。

**当前结果：4 个库 48 题，EX 45.8%（22/48）。** 明细见 [docs/EVALUATION.md](docs/EVALUATION.md) 的 BIRD 章节。

同一天同一模型：自研题集 100%、BIRD 45.8%。这个落差本身就是结论——
自研题集的分数来自「口径已经写进 metadata」，BIRD 没有这些先验，
模型得自己从 schema 和 evidence 里推断。

## 已知限制

- `MockLLM` 只认评估集里的问题，其他问题会提示可用问题列表
- 一次性请求约 2–5 秒（推理模型）；流式输出可把首字等待压到 1.3 秒
- `fact_refund.item_id` 全为空，退款无法归因到具体商品——B31 因此从「类目退款率」改成「类目销量」
- **推理模型**（如 `deepseek-flash`）先产出 `reasoning_content`，`max_tokens` 不够时正文为空且
  `finish_reason=length`。默认 4096，不够可用 `SQLAGENT_MAX_TOKENS` 调大，被截断时也会自动翻倍重试
- 自建题集存在选择偏差，绝对分数不宜直接和公开榜单比较
