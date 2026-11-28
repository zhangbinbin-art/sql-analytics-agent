# 实施手册 · 照着敲就行

> **状态说明**：这份文档写于「你写代码、我给图纸」的阶段，现在代码已经按它实现了，
> 所以它更像一份**模块说明 + 设计意图 + 踩坑记录**。
> 读代码时对照每一节的「⚠️ 卡点」，那些是实际踩过并修掉的问题。
> 当前实现见 `src/sqlagent/`，评估见 [EVALUATION.md](EVALUATION.md)。

> 配套 [DESIGN.md](DESIGN.md)。这份文档给**函数签名 + 伪代码 + 卡点 + 自测命令**，不给完整实现。
> 每完成一个 Step，先跑「自测」再往下走。卡住了告诉我 Step 编号 + 报错原文。

---

## 0. 开工前

### 0.1 环境约定

```bash
# 全程只用标准库，不需要 pip install（部署时也一样，这是卖点）
python --version          # 需要 3.11+
python data/build_db.py --force   # 重建数据库，约 10 秒
```

### 0.2 `.env`（不提交 git）

```ini
SILICONFLOW_API_KEY=sk-xxxxxxxx
SQLAGENT_BASE_URL=https://api.siliconflow.cn/v1
SQLAGENT_MODEL=deepseek-ai/DeepSeek-Coder-V2-Instruct
# 建议也试 deepseek-ai/DeepSeek-V3：SQL 任务上通常比 Coder 版更稳
# 没有 key 时保持空，CLI 用 --mock 走回放模式
```

### 0.3 运行方式的三个层次（重要）

代码要能在这个三条路径上各自跑通，这是排查问题的前提：

```bash
python -m sqlagent "各站点 GMV 是多少"        # 全链路
python -m sqlagent --mock "..."               # 不走网络，回放 golden SQL
python -m sqlagent --sql "SELECT 1"           # 跳过 LLM，只测校验+执行
```

---

## Step 1 · `metadata.json`（半天）

**这一步不能省，也不该手写。**

先写个一次性脚本从 `sqlite_master` 把 DDL 抽出来，再手工补中文注释、同义词、指标口径。

```python
# 结构（不是完整文件，字段含义见下）
{
  "tables": [
    {
      "name": "fact_order",
      "comment": "订单事实表，一行一个订单",
      "synonyms": ["订单", "单量", "交易", "成交"],
      "columns": [
        {"name": "order_amount", "type": "REAL",
         "comment": "商品金额合计（原币，不含运费，已扣商品折扣）；冗余字段，勿再 join 明细求和"},
        {"name": "fx_rate_to_usd", "type": "REAL", "comment": "下单当月汇率，折算美元用"}
      ]
    }
  ],
  "metrics": [
    {"name": "GMV", "aliases": ["销售额", "成交额", "交易额"],
     "definition": "sum(order_amount * fx_rate_to_usd)，含取消单，不扣退款",
     "sql_hint": "SELECT SUM(order_amount * fx_rate_to_usd) FROM fact_order",
     "ambiguous": false},
    {"name": "退款率", "aliases": ["退货率"],
     "definition": "退款单量 / 支付订单数；金额口径需用户指定",
     "sql_hint": "",
     "ambiguous": true}
  ],
  "few_shots": [{"question": "...", "sql": "...", "type": "join"}]
}
```

**函数签名**

```python
# src/sqlagent/schema.py
@dataclass(frozen=True)
class Column:  name: str; type: str; comment: str
@dataclass(frozen=True)
class Table:   name: str; comment: str; synonyms: tuple[str, ...]; columns: tuple[Column, ...]
@dataclass(frozen=True)
class Metric:  name: str; definition: str; aliases: tuple[str, ...]; ambiguous: bool; sql_hint: str
@dataclass
class Catalog:
    tables: dict[str, Table]
    metrics: dict[str, Metric]
    few_shots: list[dict]
    def ddl(self, names: Sequence[str]) -> str: ...      # 只渲染指定表
    def doc(self, name: str) -> str: ...                 # 供检索打分的文本

def load_catalog(path: Path) -> Catalog: ...
```

**伪代码**

```
读取 json
for t in tables: 建 Table，synonyms 去重、补一遍 columns 的 comment
建立 name -> Table 的 dict
返回 Catalog
```

**⚠️ 卡点**

- `fact_order.order_amount` 的注释必须写"勿再 join 明细求和"。这一句能直接消灭一类金额翻倍的错误。
- 金额字段要标注"原币"，否则模型会跨币种直接相加（日元数字巨大）。
- 同义词是检索的命根子：把业务黑话都写进去——"GMV/销售额/成交额"、"单量/订单数"、"复购/回头客"、"时效/签收天数"。

**自测**：`python -c "from sqlagent.schema import load_catalog; c=load_catalog('data/metadata.json'); print(len(c.tables), c.ddl(['fact_order'])[:200])"`

---

## Step 2 · `retrieve.py`（1 天）—— 决定准确率上限

**函数签名**

```python
@dataclass
class Retrieval:
    tables: list[tuple[str, float]]          # (表名, 得分)，降序
    matched_terms: list[str]                 # 命中了哪些词，便于调试
    matched_values: list[tuple[str, str, str]]  # (表, 列, 值)
    metrics: list[str]

def build_value_index(conn, catalog: Catalog,
                      max_cardinality: int = 200) -> dict[str, dict[str, set[str]]]: ...

def retrieve(question: str, catalog: Catalog,
             value_index, top_k: int = 4) -> Retrieval: ...
```

**伪代码**

```
build_value_index:
  for 每张表, 每个 TEXT 列:
      distinct 值 <= 200 且行数够  -> 收进索引（值全部小写）

retrieve:
  q = 问题小写；q_bigrams = 所有相邻二字组合
  score = {}
  for 表 in catalog:
      ① 表名的中文/英文直接出现在问题里      +4.0
      ② 同义词命中（问题包含某个 synonym）   +3.0 / 个
      ③ 表 comment 与问题共享的 bigram       +0.5 / 个
      ④ 列 comment 命中                     +0.3 / 个
      ⑤ 值命中（问题包含索引里的某个值）      +2.5，并记入 matched_values
  # ⑥ 主外键补全：命中的表如果是事实表，把它关联的维表加 +1.0
  #    这一步很容易漏，漏了模型就 join 不上 dim_site
  取 top_k，返回
```

**⚠️ 卡点**

- 中文没空格，必须用 **bigram 切分**（两两切片），整句匹配一定失败。
- 阈值不要拍脑袋：先跑 10 条问题，把每条的 top4 打印出来，人工看漏没漏表，再调权重。
- ⑥ 这一步是「召回率」的关键。建议显式写一张 `TABLE_KEYWORDS` 或从 DDL 里正则抽 `REFERENCES`。
- 值索引只对低基数列建。`order_id` 这种别建（几十万个值，纯浪费）。

**自测**：写 5 条问题 → 断言 top3 里包含预期的表。这一步的测试比后面所有测试都值钱。

---

## Step 3 · `validate.py`（半天）

**函数签名**

```python
@dataclass(frozen=True)
class Issue:
    code: str          # E1 语法 / E2 表列不存在 / E3 运行时
    message: str
    table: str | None

def validate(sql: str, conn: sqlite3.Connection) -> Issue | None: ...
```

**伪代码**

```
s = sql.strip()
1) 去掉结尾分号；若中间还有 ';' -> MULTI_STATEMENT
2) 取第一个词，必须 in ('select', 'with')，否则 NOT_SELECT
3) 黑名单子串检查（防绕过）：
   insert/update/delete/drop/alter/create/attach/detach/pragma/vacuum/reindex/replace
4) 用只读连接执行  "EXPLAIN " + s
   - 成功 -> 通过（EXPLAIN 只编译不执行，能同时验证语法 + 表 + 列）
   - 失败 -> 解析异常文本：
       "no such table: X"   -> E2, table=X
       "no such column: Y"  -> E2
       其他                  -> E1
5) 启发式：出现 FROM a, b 但没有 WHERE...ON -> 记 CARTESIAN 警告（不拦截，喂给生成层）
```

**⚠️ 卡点**

- `EXPLAIN` 不会执行语句，可以放心用；但**必须挂在只读连接上**，否则哪天有人改代码把 `EXPLAIN` 去掉就出事了。
- SQLite 报错文本是英文且格式固定，用 `startswith("no such table")` 判断，别用正则硬怼。
- 黑名单是**最后一道**，不是第一道。真正的安全来自只读连接 + `PRAGMA query_only`。
- 注意 `SELECT ... ; DROP TABLE x` 这种：先按分号切，切出 2 段就拒。

**自测**：准备 6 条恶意 SQL，全部拦下（见 §测试清单 T1）。

---

## Step 4 · `execute.py`（半天）

**函数签名**

```python
@dataclass
class QueryResult:
    columns: list[str]; rows: list[tuple]
    row_count: int; truncated: bool; elapsed_ms: float

def connect_ro(db_path: Path) -> sqlite3.Connection: ...
def run(conn, sql: str, max_rows: int = 100, timeout_s: float = 8.0) -> QueryResult: ...
```

**伪代码**

```
connect_ro:
  sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
  PRAGMA query_only = ON
  注册 progress_handler：每 10_000 条 VM 指令回调一次，
      若 time.monotonic() 超过截止时间 -> return 1（中断查询）

run:
  记录 t0
  安装 deadline
  cur = conn.execute(sql)
  rows = cur.fetchmany(max_rows + 1)          # 多取一行判断是否被截断
  truncated = len(rows) > max_rows
  rows = rows[:max_rows]
  返回 QueryResult(...)
```

**⚠️ 卡点**

- `set_progress_handler` 的回调**必须返回非 0 才会中断**，返回 0 = 继续执行。
- 每次查询前重置 deadline；Handler 是连接级的，别每次查询都新建连接。
- `fetchmany(n)` 之后游标里还有剩余行，记得 `cur.close()`，否则大结果集会占内存。
- 时间戳要用 `time.monotonic()`，不是 `time.time()`（后者会被系统校时影响）。

**自测**：`WITH RECURSIVE t(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM t) SELECT count(*) FROM t` 应该在 8 秒内被中断。

---

## Step 5 · `llm.py`（半天）

**函数签名**

```python
class LLM(Protocol):
    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> str: ...

class SiliconFlowLLM:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 60): ...

class MockLLM:
    """从 eval/*.jsonl 读 golden_sql，按问题精确匹配后回放，用于离线跑通链路"""

def extract_sql(text: str) -> str: ...
def make_llm(cfg: Config) -> LLM: ...
```

**伪代码（SiliconFlowLLM.complete）**

```
POST {base_url}/chat/completions
headers: Authorization: Bearer <key>, Content-Type: application/json
body: {"model": ..., "messages": [...], "temperature": 0, "max_tokens": 1024}
urllib.request.urlopen(req, timeout=...)
读 body -> json.loads -> ["choices"][0]["message"]["content"]
异常处理：HTTPError 429/5xx 重试 2 次（指数退避 1s/2s），4xx 直接抛
```

**伪代码（extract_sql）**

```
优先取 ```sql ... ``` 围栏里的内容
没有围栏就取 ``` ... ```
再没有就找第一个 SELECT/WITH 开头到结尾
最后 strip 掉多余的分号和解释文字
```

**⚠️ 卡点**

- 模型很爱在 SQL 后面写解释，`extract_sql` 不做就一定会踩。
- `MockLLM` 必须和真模型**同接口**，否则测试路径和生产路径是两套逻辑。
- API Key 从环境变量读，绝不写进代码或 commit。
- 硅基流动的模型名以控制台为准，写错了报 404。

**自测**：`--mock` 模式下 10 条业务问题全部能跑出结果。

---

## Step 6 · `prompt.py`（半天）

**函数签名**

```python
SYSTEM_PROMPT: str
def build_user_prompt(question: str, r: Retrieval, catalog: Catalog) -> str: ...
def build_repair_prompt(question: str, prev_sql: str, issue: Issue, feedback: str) -> str: ...
```

**组装顺序（很重要，顺序错了模型会乱）**

```
1. 固定 system prompt（见 prompts/system_prompt.txt）
2. 【只召回的表】的 DDL，不是全库
3. 【命中的指标口径】，没命中就不放
4. 2 条 few-shot，优先选和问题同类型的
5. 命中的枚举值："问题里出现「美国站」，库里存的是 US"
6. 用户问题
```

**⚠️ 卡点**

- DDL 一定要裁剪。全库塞进去，模型会` JOIN` 一堆不相关的表，还可能漏掉正确的那张。
- 修复 prompt 里**必须带上上一版 SQL**，否则模型会原地重犯。
- few-shot 按类型选（join/ratio/window），别随机三连。

**自测**：把组好的 prompt 打印出来，人工检查 token 数（建议 < 3000）和内容是否干净。

---

## Step 7 · `agent.py`（1 天）—— 核心

**函数签名**

```python
@dataclass
class Answer:
    question: str
    sql: str | None
    result: QueryResult | None
    summary: str
    attempts: int
    retrieval: Retrieval
    clarification: str | None
    error: str | None
    trace_id: str

class SqlAgent:
    def __init__(self, cfg: Config, catalog: Catalog, llm: LLM, conn): ...
    def ask(self, question: str) -> Answer: ...
```

**伪代码（照抄这个骨架）**

```
def ask(question):
    r = retrieve(question, catalog, value_index)
    tracer.log("retrieve", tables=r.tables, matched=r.matched_terms)

    if 命中歧义指标 and 问题里没有限定词:
        return Answer(clarification=生成选择题, ...)      # 不猜，直接问

    sql, history = None, []
    for attempt in range(cfg.max_rounds + 1):
        if attempt == 0:
            raw = llm.complete(SYSTEM_PROMPT, build_user_prompt(question, r, catalog))
        else:
            raw = llm.complete(SYSTEM_PROMPT,
                               build_repair_prompt(question, sql, issue, feedback))
        sql = extract_sql(raw)
        tracer.log("generate", attempt=attempt, sql=sql)

        issue = validate(sql, conn)
        if issue:
            feedback = repair.feedback(issue, catalog, r.tables)
            tracer.log("validate_fail", code=issue.code, msg=issue.message)
            continue                       # 直接进入下一轮修复

        try:
            result = execute.run(conn, sql, cfg.max_rows, cfg.query_timeout_s)
        except Exception as e:
            issue = Issue("E3", str(e), None)
            feedback = repair.feedback(issue, catalog, r.tables)
            continue

        if result.row_count == 0:
            issue = Issue("E4", "结果为空", None)
            feedback = "可能原因：时间范围过窄 / 枚举值拼写不符 / 条件过严。请复核后重写。"
            if attempt < cfg.max_rounds:
                continue
        if 结果可疑(result):               # 退款率>1、负数、行数爆炸
            issue = Issue("E5", "结果数值异常", None)
            continue
        break

    summary = llm.complete(SUMMARY_PROMPT, 结果前 20 行)   # 或规则模板
    return Answer(...)
```

**⚠️ 卡点**

- `continue` 之后 `sql` 已经是"错的那一版"，`build_repair_prompt` 要用它当 `prev_sql`。
- 循环变量 `issue` 在成功路径上是 `None`，别在循环外直接用。
- 第 2 轮起降级：few-shot 去掉、表只保留 top3，否则容易陷入"改了又改回原来"的循环。
- 摘要别把整个结果集丢给模型，前 20 行 + 聚合值就够。

**自测**：`--sql` 模式跑一条正确的、一条错的，看修复链路是否按 E1/E2/E4 走对分支。

---

## Step 8 · `repair.py`（半天）

```python
def diagnose(issue: Issue | None, result: QueryResult | None) -> str: ...
def feedback(issue: Issue, catalog: Catalog, tables: Sequence[str]) -> str: ...
```

**反馈模板（直接抄）**

| 错误 | 反馈内容 |
|---|---|
| E2 | "`{table}` 的真实列是：{catalog 里的列清单}。请只使用这些列。" |
| E1 | "SQLite 语法错误：{msg}。注意 SQLite 不支持 ILIKE / DATE_TRUNC / TOP，用 LOWER()、strftime()、LIMIT。" |
| E4 | "查询返回 0 行。检查：日期是否在 2025-01-01 ~ 2026-11-27；枚举值（站点用 US/DE/JP/UK/FR，状态用 paid/shipped/delivered/cancelled/refunded）。" |
| E5 | "退款率 > 1 说明分子分母口径不一致，检查是否漏了去重或重复 join。" |

**⚠️ 卡点**：E2 的反馈里必须给**真实列清单**，只给"列不存在"四个字，模型会继续瞎猜。

---

## Step 9 · `trace.py` + `cli.py`（半天）

```python
class Tracer:
    def log(self, step: str, **payload) -> None: ...
    def close(self, status: str) -> str: ...   # 返回 trace_id

# cli.py
python -m sqlagent "问题" [--mock] [--sql SQL] [--json] [--db PATH] [--show-tables]
```

**⚠️ 卡点**：trace 要写 **JSONL**（一行一个事件），方便后面用 pandas 统计错误分布。不要写成一整个大 JSON。

---

## Step 10 · `eval/run_eval.py`（半天）

```python
def execute_sql(conn, sql) -> tuple[list[str], list[tuple]]: ...
def same_result(a, b, tol: float = 0.005) -> bool: ...
def main(questions_path, mock: bool) -> None: ...
```

**比对规则（写进代码注释）**

```
1. 列名集合必须一致（大小写不敏感、顺序不敏感）
2. 行集合比较：忽略行序
3. 浮点：abs(a-b) <= max(1e-6, 0.005 * max(|a|,|b|))
4. NULL == NULL 视为相等
5. 行数不同 -> 直接 False
```

**输出**：EX、平均轮数、P50 延迟、总 token、按错误类型分布。

---

## Step 11 · `web.py`（1 天，标准库实现，别引 FastAPI）

```python
# 只用 http.server，零依赖
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):   # 返回单页 HTML
    def do_POST(self):  # /api/ask -> 调 agent，返回 JSON
```

页面五块（对应你说的"干净"）：输入框 → 召回的表（带分数）→ SQL（等宽字体）→ 结果表格 → 摘要。

**⚠️ 卡点**：`Content-Length` 必须读，中文要 `utf-8` 编码并设 `Content-Type: application/json; charset=utf-8`；处理要放 `ThreadingHTTPServer`，不然请求会串行卡住。

---

## Step 12 · 消融实验（半天，这是简历上最值钱的一张表）

跑四组，同一批问题：

```
A 全量 schema + 无校验无修复
B A + 检索裁剪
C B + 校验
D C + 自修复（完整版）
```

输出：EX / 平均轮数 / P50 / 成本。**有这张表，你讲的就是工程，不是 demo。**

---

## 测试清单

| 编号 | 测什么 | 断言 |
|---|---|---|
| T1 | 恶意 SQL 拦截 | `DROP TABLE fact_order` / `DELETE FROM ...` / `UPDATE ...` / `SELECT 1; DROP TABLE x` / `PRAGMA table_info` / `ATTACH DATABASE` 全部被拒 |
| T2 | 语法错误归类 | `SELEC 1` → E1 |
| T3 | 表/列不存在 | `SELECT * FROM fact_ordr` → E2 且 feedback 含真实列名 |
| T4 | 超时中断 | 递归 CTE 在 8s 内被中断 |
| T5 | 行数上限 | `SELECT * FROM fact_order` → row_count == 100 且 truncated == True |
| T6 | 检索命中 | 5 条问题，top3 必须含预期表 |
| T7 | golden 可执行 | 30 条 golden_sql 全部能跑且非空 |
| T8 | MockLLM 一致性 | `--mock` 下 EX == 100%（回放的就是 golden） |
| T9 | 结果比对 | 行序打乱、浮点微调后仍判为 True |

---

## 报错排查表

| 现象 | 原因 | 处理 |
|---|---|---|
| `no such table: fact_order` 但库里有 | 连的是相对路径，工作目录不对 | 用 `Path(__file__).parents[2] / "data/ecom.db"` 绝对化 |
| 中文全变 `????` | 控制台编码 | `set PYTHONIOENCODING=utf-8` |
| `sqlite3.OperationalError: database is locked` | 有写连接没关 | 只读连接 + `finally: conn.close()` |
| 模型返回空字符串 | 触发了内容过滤或 max_tokens 太小 | 调到 1024；把 system 里的"禁止"措辞改软 |
| 修复 3 轮还在报同一个错 | 反馈里没给真实列名 | 检查 E2 分支的 feedback |
| 检索总是召回 8 张表 | 权重区分度不够 / top_k 太大 | 打印每条得分，人工校准；top_k=4 |
| Web 页面点了没反应 | POST 没读 Content-Length | `int(self.headers['Content-Length'])` |
| 评估 EX 虚高 | golden 和生成用了同一个模型 | 人工复核 5 条 |

---

## 14 天进度表

| 天 | 任务 | 完成标志 |
|---|---|---|
| D1 | Step 1 metadata | 能打印任意表 DDL |
| D2–D3 | Step 2 检索 | 5 条问题 top3 命中 |
| D4 | Step 3 校验 | T1/T2/T3 通过 |
| D5 | Step 4 执行 | T4/T5 通过 |
| D6 | Step 5 LLM + Mock | `--mock` 跑通 |
| D7 | Step 6 prompt | 组装结果人工可读 |
| D8–D9 | Step 7 状态机 | 一条错误 SQL 能自动修好 |
| D10 | Step 8 修复反馈 | E1/E2/E4 三类反馈正确 |
| D11 | Step 9 trace + CLI | 每次运行有 trace 文件 |
| D12 | Step 10 评估 | 出第一版 EX |
| D13 | Step 11 Web | 页面能问答 |
| D14 | Step 12 消融 + README | 四组对比表 |

**每天结束的标准**：当天的自测命令能跑通，`git commit` 一次。
