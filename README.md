# Text-to-SQL 数据分析 Agent

用中文问一个业务问题，自动完成 **检索相关表 → 生成 SQL → 校验 → 只读执行 → 给出结论**。

当前状态：**功能完整，已通过评估**。检索 → 生成 → 校验 → 执行 → 自修复 → 口径自检 → 结论，
前后端都在；10 条业务题 + 20 条边界用例的量化结果见 [docs/EVALUATION.md](docs/EVALUATION.md)。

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

# 4. 打开网页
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
| 全链路留痕 | `trace.py` | 每次提问一个 JSONL，记录检索/生成/校验/执行/修复 |
| 口径自检 | `agent.py` | 用规则核对 SQL 是否排除取消单、是否折算汇率，不是让模型自夸 |
| 结果解读 | `agent.py` | 有模型时让模型写，没有时用模板兜底 |
| Web 界面 | `web/index.html` | 原生 JS，无构建步骤 |
| 命令行 | `cli.py` | 支持 `--json`、`--show-tables` |

## 还不能做什么

- **多轮对话**：回答完不会记住上下文，每次都是一问一答
- **评估报告**：`eval/` 里有 10 条题和 golden SQL，但比对脚本没写
- **Trace**：没有落盘留痕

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
  questions_business.jsonl  10 条业务问题 + golden SQL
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

## 评估

```bash
python eval/run_eval.py              # 全量：业务 + 安全 + 幻觉 + 边界
python eval/run_eval.py --suite safety   # 只跑安全专项（不调用模型）
python eval/run_ablation.py          # 消融实验：四组配置对比
python eval/run_ablation.py --fault  # 故障注入：测自修复恢复率
```

当前基线（`deepseek-flash`，详见 [docs/EVALUATION.md](docs/EVALUATION.md)）：

| 指标 | 数值 |
|---|---|
| 执行准确率 EX（严格，10 条业务题） | 90%–100%（多次运行波动） |
| 边界用例通过率（20 条） | 100% |
| P50 延迟 | 2.5s |
| 危险 SQL 拦截率 | 100%（12/12） |
| 正常 SQL 误杀率 | 0% |
| 幻觉率 | 0%（4/4 拒答） |
| 消融：去掉口径规则 | EX 从 100% 掉到 70% |
| 消融：去掉检索 | EX 从 100% 掉到 90% |
| 故障注入下自修复恢复率 | 70%（7/10），平均 1.8 轮 |

口径已固化在 `metadata.json` 的 `rules` 里：所有订单类指标默认排除取消单，
退款单独统计不冲抵 GMV，客单价按单、人均消费按人。

## 已知限制

- `MockLLM` 只认评估集里的问题，其他问题会提示可用问题列表
- 系统提示词要求五段式输出，但当前流程只取 SQL，摘要单独一次调用
- `fact_refund.item_id` 全为空，退款无法归因到具体商品
- **推理模型**（如 `deepseek-flash`）会先产出 `reasoning_content`，把 `max_tokens` 全用掉时
  正文为空且 `finish_reason=length`。默认给了 4096，仍不够可通过 `SQLAGENT_MAX_TOKENS` 调大，
  被截断时也会自动翻倍重试一次
- 一次请求通常 2–10 秒，推理模型偏慢；演示时注意别连续触发
