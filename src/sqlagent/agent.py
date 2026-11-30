# -*- coding: utf-8 -*-
"""Agent 主流程：检索 → 生成 → 校验 → 执行 →（失败则带着错误上下文重试）→ 解读。

自修复的思路：校验或执行失败时，把「原问题 + 上一版 SQL + 结构化错误反馈 + 表结构」
回传给模型，最多重试 max_rounds 次。只修实现错误，不改业务意图。
"""

from __future__ import annotations

import queue
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field

from . import repair
from .advice import diagnose_empty
from .chart import recommend as recommend_chart
from .clarify import Clarification, detect as detect_clarification
from .config import ROOT, Config
from .basis import describe_basis
from .consistency import check as check_consistency
from .consistency import feedback as consistency_feedback
from .guard import REFUSAL as WRITE_REFUSAL
from .guard import is_write_request
from .execute import QueryResult, connect_ro, run
from .llm import extract_sql, make_llm
from .prompt import (SUMMARY_PROMPT, build_repair_prompt, build_summary_prompt,
                     build_user_prompt, load_system_prompt)
from .retrieve import Retrieval, retrieve
from .schema import Catalog
from .trace import Tracer
from .validate import validate

TRACE_DIR = ROOT / "traces"


@dataclass
class Answer:
    question: str
    sql: str | None = None
    result: QueryResult | None = None
    summary: str = ""
    retrieval: Retrieval | None = field(default=None)
    error: str | None = None
    llm: str = ""
    elapsed_ms: float = 0.0
    attempts: int = 0
    failures: list[dict] = field(default_factory=list)
    raw: str | None = None
    unsupported: bool = False
    clarification: Clarification | None = None
    understanding: str = ""
    checks: list[dict] = field(default_factory=list)
    trace_id: str = ""
    usage: dict = field(default_factory=dict)
    chart: dict | None = None
    advice: list[str] = field(default_factory=list)
    cached: bool = False
    consistency: list[str] = field(default_factory=list)
    basis: str = ""
    alternatives: list[dict] = field(default_factory=list)
    filters: dict = field(default_factory=dict)


class SqlAgent:
    def __init__(self, cfg: Config, catalog: Catalog,
                 value_index: dict, llm=None, cache=None, system_prompt: str | None = None):
        self.cfg = cfg
        self.catalog = catalog
        self.value_index = value_index
        self.llm = llm or make_llm(cfg)
        self.cache = cache
        self.system_prompt = system_prompt or load_system_prompt()
        self.known_values = self._build_known_values()

    def _build_known_values(self) -> dict:
        """把值索引整理成 {(表,列): 取值集合}，供 C21 校验字面量是否真实存在。"""
        from .cleaner import normalize_date
        out: dict = {}
        for table, columns in (self.value_index or {}).items():
            for col, values in (columns or {}).items():
                sample = [str(v) for v in list(values)[:20]]
                if not sample:
                    continue
                date_like = sum(1 for v in sample if normalize_date(v) is not None)
                if date_like / len(sample) > 0.5:
                    continue
                out[(table, col)] = {str(v) for v in values}
        return out

    # ------------------------------------------------------------------
    def ask(self, question: str, history: list[dict] | None = None,
            session_filters: dict | None = None) -> Answer:
        tracer = Tracer(TRACE_DIR, question) if self.cfg.trace else None
        try:
            answer = self._run(question, tracer, history, session_filters=session_filters)
            if tracer is not None:
                answer.trace_id = tracer.id
            return answer
        finally:
            if tracer is not None:
                tracer.close("done")

    def stream(self, question: str, history: list[dict] | None = None,
               session_filters: dict | None = None):
        """事件流：stage / token / done。给 SSE 用。

        Agent 内部是同步的，放进工作线程跑，主线程只负责把事件吐出来。
        """
        events: queue.Queue = queue.Queue()

        def emit(kind: str, **payload) -> None:
            events.put({"type": kind, **payload})

        def worker() -> None:
            try:
                answer = self._run(question, None, history, emit=emit)
                events.put({"type": "done", "answer": answer})
            except Exception as exc:                    # 兜底：别让线程静默死掉
                events.put({"type": "error", "message": str(exc)})
            finally:
                events.put(None)

        threading.Thread(target=worker, daemon=True).start()
        while True:
            item = events.get()
            if item is None:
                break
            yield item

    def _run(self, question: str, tracer=None, history: list[dict] | None = None,
             emit=None, session_filters: dict | None = None) -> Answer:
        started = time.perf_counter()
        answer = Answer(question=question, llm=self.llm.name)

        # 会话筛选：本轮显式条件覆盖上一轮，未提及的沿用；"全部/不限"清除
        from .filters import basis_note, describe, extract, merge as merge_filters
        current_filters = extract(question, self.catalog, self.value_index)
        merged_filters = merge_filters(session_filters, current_filters)
        answer.filters = merged_filters
        filter_sig = describe(merged_filters)
        # 案例记忆：提前取，既参与缓存键，也拼进提示词
        case_block = ""
        try:
            from .cases import few_shot_block, schema_hash
            case_block = few_shot_block(question, schema_hash(self.catalog))
        except Exception:
            case_block = ""
        case_sig = f"cases:{hash(case_block) & 0xFFFF}" if case_block else "cases:0"
        # 口径指纹：营收列/状态集合/归期 + 筛选条件，口径变了就不命中旧 SQL
        _meta_sig = "|".join(
            f"{tb.name}:{tb.revenue_column}:{','.join(tb.status_included)}:{tb.time_field}"
            for tb in self.catalog.tables.values())
        cache_key = f"{question}||{filter_sig}||{_meta_sig}||{case_sig}"
        filter_line = ""
        if merged_filters["dimensions"] or merged_filters["time"]:
            filter_line = ("\n【会话筛选条件（必须体现在 WHERE 里，不能用上一轮的值代替）】"
                           + describe(merged_filters))

        # 写操作意图：确定性拦截，不交给模型判断
        if is_write_request(question):
            answer.unsupported = True
            answer.summary = WRITE_REFUSAL
            if tracer:
                tracer.log("guard", reason="write_intent")
            return self._finish(answer, started)

        # 先问清楚再动手：口径/时间/维度不清时，直接生成 SQL 只会得到一个"看起来对"的错答案
        if self.cfg.clarify:
            clarification = detect_clarification(question, self.catalog)
            if clarification is not None:
                answer.clarification = clarification
                if tracer:
                    tracer.log("clarify", topic=clarification.topic,
                               options=[o.label for o in clarification.options])
                return self._finish(answer, started)

        # 追问往往很短（「那去年呢」），单独拿去检索什么都命中不了，
        # 所以把上一轮的问题拼进来一起检索
        retrieval_question = question
        if history and len(question.strip()) <= 12:
            retrieval_question = f"{history[-1].get('question', '')} {question}"
        retrieval = retrieve(retrieval_question, self.catalog, self.value_index)
        tables = retrieval.names() if self.cfg.use_retrieval else list(self.catalog.tables)
        answer.retrieval = retrieval
        if tracer:
            tracer.log("retrieve", tables=retrieval.tables, metrics=retrieval.metrics,
                       matched_values=retrieval.matched_values)
        if emit:
            emit("stage", name="retrieve",
                 tables=[{"name": n, "score": round(s, 1)} for n, s in retrieval.tables])

        conn = connect_ro(self.cfg.db_path)
        try:
            # ---- 语义缓存：相似问题直接复用上次的 SQL，省掉一次模型调用 ----
            if self.cache is not None:
                hit = self.cache.get(cache_key)
                if hit and validate(hit, conn) is None:
                    try:
                        cached_result = run(conn, hit, self.cfg.max_rows, self.cfg.timeout_s)
                    except sqlite3.Error:
                        cached_result = None
                    if cached_result is not None:
                        answer.sql = hit
                        answer.result = cached_result
                        answer.basis = describe_basis(hit, self.catalog, question)
                        _note = basis_note(merged_filters)
                        if _note:
                            answer.basis = f"{answer.basis}｜{_note}" if answer.basis else _note
                        answer.alternatives = self._revenue_alternatives(conn, hit, question)
                        answer.cached = True
                        answer.attempts = 0
                        answer.summary = _template_summary(cached_result)
                        self._enrich(answer, conn)
                        if tracer:
                            tracer.log("cache_hit", sql=hit)
                        if emit:
                            emit("stage", name="cache")
                        return self._finish(answer, started)

            effective_question = question
            if merged_filters["dimensions"] or merged_filters["time"]:
                effective_question = (
                    question + "\n（会话筛选约束：" + describe(merged_filters)
                    + "；上一轮的条件必须体现在 WHERE 里，本轮明确改了的以本轮为准）")
            prompt = build_user_prompt(effective_question, retrieval, self.catalog,
                                       tables=tables,
                                       include_rules=self.cfg.use_rules,
                                       history=history)
            if case_block:
                prompt = prompt + "\n\n" + case_block
            if filter_line:
                prompt = prompt + filter_line
            sql = ""

            # attempt 1 = 首轮生成；之后每一轮都是带错误上下文的重试
            for attempt in range(1, self.cfg.max_rounds + 2):
                # 单题总耗时上限：重试不该把一次请求拖到十分钟
                if attempt > 1 and time.perf_counter() - started > self.cfg.max_seconds:
                    answer.error = (
                        f"处理超时：已用 {time.perf_counter() - started:.0f}s，"
                        f"超过上限 {self.cfg.max_seconds:.0f}s，已放弃重试")
                    if tracer:
                        tracer.log("timeout", elapsed_s=round(time.perf_counter() - started, 1))
                    return self._finish(answer, started)

                answer.attempts = attempt
                if tracer:
                    tracer.log("generate", attempt=attempt,
                               tokens_prompt=len(prompt) // 3)

                try:
                    if emit is not None and hasattr(self.llm, "complete_stream"):
                        emit("stage", name="generate", attempt=attempt)
                        pieces: list[str] = []
                        for delta in self.llm.complete_stream(self.system_prompt, prompt):
                            pieces.append(delta)
                            emit("token", text=delta)
                        raw = "".join(pieces)
                    else:
                        raw = self.llm.complete(self.system_prompt, prompt)
                        self._accumulate(answer)
                except LookupError as exc:              # MockLLM 认不出问题
                    answer.error = str(exc)
                    return self._finish(answer, started)
                except Exception as exc:                # 网络/接口异常
                    answer.error = f"生成 SQL 失败：{exc}"
                    return self._finish(answer, started)

                answer.raw = raw

                # 模型明确说「数据不支持」：先按「偶发拒答」重试，最多 2 次（微调提示词）。
                # 重试仍拒答才采纳，并且给友好降级文案，而不是把模型原话丢给用户。
                if "NOT_SUPPORTED" in raw.upper():
                    refusal_attempts = getattr(answer, "_refusals", 0) + 1
                    answer._refusals = refusal_attempts
                    # 只在「问题里的指标确实在 schema 里有定义」时才怀疑是偶发拒答并重试；
                    # 真缺字段（如营销 ROI 缺广告花费）一次就采纳，避免浪费调用。
                    # 预测/未来类问题本来就不该回答，不要重试
                    forecast = any(word in question for word in (
                        "预测", "预估", "未来", "下个", "明年", "趋势", "将会"))
                    suspicious = (bool(self.catalog.match_metrics(question))
                                  and not forecast)
                    if suspicious and refusal_attempts <= 2:
                        if tracer:
                            tracer.log("refusal_retry", attempt=refusal_attempts,
                                       message=raw.strip()[:120])
                        prompt = build_repair_prompt(
                            question, raw.strip()[:600],
                            "上一次你判断数据不支持。请重新核对 schema：如果所需字段确实存在，"
                            "请直接生成 SQL；只有确认字段/表不存在时才再次输出 NOT_SUPPORTED。",
                            self.catalog, tables)
                        continue
                    answer.unsupported = True
                    answer.summary = (
                        "这个问题的数据条件我暂时无法确认（已自动重试 2 次）。\n"
                        f"模型给出的理由：{_clean_unsupported(raw)}\n"
                        "建议：换一种问法，或在「口径确认」里补齐相关字段后再试。")
                    if tracer:
                        tracer.log("unsupported", attempts=refusal_attempts)
                    return self._finish(answer, started)

                try:
                    sql = extract_sql(raw)
                except ValueError as exc:
                    # 模型有时不写 SQL 而是反问口径。这属于可修复的偏差：让它按默认口径直接生成。
                    answer.failures.append(
                        {"attempt": attempt, "code": "E5", "message": str(exc)[:120]})
                    if tracer:
                        tracer.log("extract_fail", attempt=attempt, message=str(exc)[:200])
                    if attempt <= self.cfg.max_rounds:
                        prompt = build_repair_prompt(
                            question, raw.strip()[:800],
                            "上一次输出没有包含 SQL，而是用文字反问或解释。"
                            "请按数据库里已写明的默认口径直接生成可执行 SQL，不要反问用户；"
                            "只有确实缺少必要数据时才输出一行 NOT_SUPPORTED: <缺什么>。",
                            self.catalog, tables)
                        continue
                    answer.error = str(exc)
                    return self._finish(answer, started)
                answer.sql = sql
                if tracer:
                    tracer.log("sql", sql=sql[:800])

                # ---- 静态校验 ----
                issue = validate(sql, conn)
                if issue is not None:
                    answer.failures.append(
                        {"attempt": attempt, "code": issue.code, "message": issue.message})
                    if tracer:
                        tracer.log("validate_fail", attempt=attempt,
                                   code=issue.code, message=issue.message[:200])
                    prompt = build_repair_prompt(
                        question, sql,
                        repair.build_feedback(issue.code, issue.message, self.catalog, tables),
                        self.catalog, tables)
                    continue

                # ---- 口径自检：能跑不等于口径对 ----
                problems = check_consistency(sql, question, self.catalog,
                                          known_values=self.known_values)
                if problems:
                    answer.consistency = [str(p) for p in problems]
                    if tracer:
                        tracer.log("consistency", attempt=attempt,
                                   issues=[str(p) for p in problems])
                    if attempt <= self.cfg.max_rounds:
                        answer.failures.append(
                            {"attempt": attempt, "code": problems[0].code,
                             "message": problems[0].message})
                        prompt = build_repair_prompt(
                            question, sql, consistency_feedback(problems),
                            self.catalog, tables)
                        continue

                    # 重试已耗尽：口径仍与 SQL 不一致 → 拦截，绝不返回计算结果
                    hard = [p for p in problems
                            if p.code in ("C2", "C3", "C17", "C18", "C20", "C22")]
                    if hard:
                        answer.error = ("口径与 SQL 不一致，请重新确认口径"
                                        f"（{hard[0].code}：{hard[0].message}）")
                        if tracer:
                            tracer.log("blocked", code=hard[0].code,
                                       message=hard[0].message)
                        return self._finish(answer, started)

                # ---- 执行 ----
                try:
                    answer.result = run(conn, sql, self.cfg.max_rows, self.cfg.timeout_s)
                    answer.basis = describe_basis(sql, self.catalog, question)
                    _missing = [f"{c}={v}" for c, v in (merged_filters.get("dimensions") or {}).items()
                                if c and v and v.lower() not in (sql or "").lower()]
                    if _missing and attempt <= self.cfg.max_rounds:
                        prompt = build_repair_prompt(
                            question, sql,
                            "会话筛选没有落实：SQL 里没有 " + "、".join(_missing)
                            + "。上一轮的条件必须写进 WHERE；本轮明确改了的以本轮为准。")
                        if tracer:
                            tracer.log("filter_missing", missing=_missing, attempt=attempt)
                        continue
                    _note = basis_note(merged_filters)
                    if _note:
                        answer.basis = f"{answer.basis}｜{_note}" if answer.basis else _note
                    answer.alternatives = self._revenue_alternatives(conn, sql, question)
                    if tracer:
                        tracer.log("execute", rows=answer.result.row_count,
                                   truncated=answer.result.truncated,
                                   ms=answer.result.elapsed_ms)
                    if emit:
                        emit("stage", name="execute", rows=answer.result.row_count,
                             ms=answer.result.elapsed_ms)
                except sqlite3.Error as exc:
                    answer.failures.append(
                        {"attempt": attempt, "code": "E3", "message": str(exc)})
                    if tracer:
                        tracer.log("execute_fail", attempt=attempt, message=str(exc)[:200])
                    prompt = build_repair_prompt(
                        question, sql,
                        repair.build_feedback("E3", str(exc), self.catalog, tables),
                        self.catalog, tables)
                    continue

                # ---- 空结果只重试一次，避免死循环 ----
                if answer.result.row_count == 0 and attempt == 1 and self.cfg.max_rounds >= 1:
                    answer.failures.append(
                        {"attempt": attempt, "code": "E4", "message": "查询返回 0 行"})
                    prompt = build_repair_prompt(
                        question, sql,
                        repair.build_feedback("E4", "查询返回 0 行", self.catalog, tables),
                        self.catalog, tables)
                    continue

                break

            if answer.result is None:
                answer.error = (
                    f"重试 {answer.attempts} 次仍未得到可执行的 SQL"
                    + (f"；最后一次错误：{answer.failures[-1]['message']}" if answer.failures else "")
                )
                return self._finish(answer, started)

            if self.cache is not None and answer.sql:
                self.cache.put(cache_key, answer.sql)

            self._enrich(answer, conn)
            answer.summary = self._summarize(answer)
            return self._finish(answer, started)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    def _revenue_alternatives(self, conn, sql: str, question: str) -> list[dict]:
        """销售额类问题：用另一个金额列再算一遍，把两个数并列给用户选。"""
        if not any(word in question for word in (
                "销售额", "总额", "合计", "GMV", "gmv", "收入", "营收", "卖了")):
            return []
        low = sql.lower()
        for table in self.catalog.tables.values():
            revenue = table.revenue_column
            if not revenue or revenue.lower() not in low:
                continue
            # 备选口径：优先毛额（商品金额/房费/原价），排除费用类列
            fee_words = ("运费", "优惠", "折扣", "服务费", "税")
            candidates = [c for c in (table.excluded_revenue_columns or [])
                          if c and c != revenue and not any(w in c for w in fee_words)]
            if not candidates:
                continue
            gross = next((c for c in candidates
                          if any(k in c for k in ("商品", "房费", "原价", "金额"))), "")
            alt = gross or candidates[0]
            pattern = re.compile(rf"(?<!\w){re.escape(revenue)}(?!\w)", re.IGNORECASE)
            alt_sql = pattern.sub(alt, sql, count=1)
            try:
                result = run(conn, alt_sql, self.cfg.max_rows, self.cfg.timeout_s)
            except Exception:
                continue
            if result.row_count != 1 or len(result.columns) != 1:
                continue
            value = result.rows[0][0]
            if not isinstance(value, (int, float)):
                continue
            label = ("按商品金额（毛额）" if any(k in alt for k in ("商品", "房费", "原价"))
                     else f"按{alt}")
            return [{"label": label, "column": alt, "value": value, "sql": alt_sql}]
        return []

    # ------------------------------------------------------------------
    def _finish(self, answer: Answer, started: float) -> Answer:
        answer.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        answer.understanding = _understand(answer)
        answer.checks = _checks(answer)
        tokens_in = answer.usage.get("prompt_tokens", 0)
        tokens_out = answer.usage.get("completion_tokens", 0)
        answer.usage.update({
            "total_tokens": tokens_in + tokens_out,
            "cost_cny": round(tokens_in / 1e6 * self.cfg.price_in_per_m
                              + tokens_out / 1e6 * self.cfg.price_out_per_m, 6),
        })
        return answer

    def _accumulate(self, answer: Answer) -> None:
        usage = getattr(self.llm, "last_usage", None) or {}
        for key in ("prompt_tokens", "completion_tokens"):
            answer.usage[key] = answer.usage.get(key, 0) + int(usage.get(key, 0) or 0)

    def _enrich(self, answer: Answer, conn) -> None:
        """结果为空给改进建议，有数据给图表建议。两条路径（缓存/正常）共用。"""
        result = answer.result
        if result is None:
            return
        all_null = result.row_count == 1 and all(v is None for v in result.rows[0])
        # COUNT 类查询「没数据」时返回的是 1 行 0，而不是 0 行，这里一并当作空结果
        all_zero = result.row_count == 1 and all(
            v is None or v in (0, 0.0, "") for v in result.rows[0])
        if result.row_count == 0 or all_null or all_zero:
            answer.advice = diagnose_empty(answer.sql or "", conn,
                                           self.catalog, self.value_index)
        else:
            answer.chart = recommend_chart(result.columns, result.rows)

    def _summarize(self, answer: Answer) -> str:
        result = answer.result
        assert result is not None
        if self.cfg.has_llm and result.row_count > 0:
            try:
                summary = self.llm.complete(
                    SUMMARY_PROMPT,
                    build_summary_prompt(answer.question, result.columns, result.rows),
                ).strip()
                self._accumulate(answer)
                return summary
            except Exception:
                pass                                    # 摘要失败不影响主结果
        return _template_summary(result)


_DATE_RE = re.compile(r"20\d{2}-\d{2}(?:-\d{2})?")


def _understand(answer: Answer) -> str:
    """把「模型理解成了什么」用确定性的方式讲清楚，不额外调模型。"""
    parts: list[str] = []
    retrieval = answer.retrieval
    if retrieval is not None:
        names = "、".join(retrieval.names())
        parts.append(f"涉及表：{names or '（无）'}")
        if retrieval.metrics:
            parts.append("命中指标：" + "、".join(retrieval.metrics))
    if answer.sql:
        dates = sorted(set(_DATE_RE.findall(answer.sql)))
        if dates:
            parts.append("时间过滤：" + (f"{dates[0]} ~ {dates[-1]}" if len(dates) > 1 else dates[0]))
    return "；".join(parts)


def _checks(answer: Answer) -> list[dict]:
    """口径自检：用规则核对 SQL 有没有踩已知的坑。比让模型自夸更可信。"""
    checks: list[dict] = []
    sql = (answer.sql or "").lower()
    result = answer.result

    if answer.unsupported:
        checks.append({"level": "info", "text": "未生成 SQL：模型判断当前数据不支持该问题"})
        return checks
    if answer.clarification is not None:
        checks.append({"level": "info", "text": "未生成 SQL：等待用户确认口径后再执行"})
        return checks

    if result is not None:
        if "fact_order" in sql:
            if "cancelled" in sql:
                checks.append({"level": "ok", "text": "已按口径排除取消单（status <> 'cancelled'）"})
            else:
                checks.append({"level": "warn", "text": "SQL 未过滤 status，可能把取消单计入"})
        if "fx_rate_to_usd" in sql:
            checks.append({"level": "ok", "text": "已按订单汇率折算为美元"})
        elif "amount" in sql and ("sum(" in sql or "avg(" in sql):
            checks.append({"level": "warn", "text": "对金额做了聚合但未折算汇率，跨站点不可直接相加"})
        if result.truncated:
            checks.append({"level": "warn", "text": f"结果已截断至 {result.row_count} 行"})
        if result.row_count and all(v is None for v in result.rows[0]):
            checks.append({"level": "warn", "text": "聚合结果为 NULL，通常是筛选条件过严"})
        elif result.row_count == 0:
            checks.append({"level": "warn", "text": "没有匹配数据，请复核时间范围与枚举值"})
        checks.append({"level": "info", "text": f"查询耗时 {result.elapsed_ms:.0f} ms"})
    elif answer.error:
        checks.append({"level": "warn", "text": "SQL 未通过校验或执行失败，详见错误信息"})

    if answer.attempts > 1:
        checks.append({"level": "info", "text": f"触发自修复 {answer.attempts - 1} 次"})
    return checks


def _clean_unsupported(raw: str) -> str:
    """把 `NOT_SUPPORTED: xxx` 清洗成一句干净的中文说明。"""
    text = raw.strip()
    index = text.upper().find("NOT_SUPPORTED")
    if index >= 0:
        text = text[index + len("NOT_SUPPORTED"):]
    text = text.strip().lstrip(":：`*").strip().strip("`").strip()
    return text or "当前数据无法回答这个问题。"


def _fmt(value) -> str:
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _template_summary(result: QueryResult) -> str:
    if result.row_count == 0:
        return "没有查到数据：可能是时间范围、站点或状态筛选条件不匹配。"
    if all(value is None for value in result.rows[0]):
        return "查询执行成功，但没有匹配的数据（聚合结果为 NULL）。"
    if len(result.columns) == 1 and result.row_count == 1:
        return f"结果为 {_fmt(result.rows[0][0])}。"
    head = "，".join(f"{c}={_fmt(v)}" for c, v in zip(result.columns, result.rows[0]))
    suffix = "（结果已截断）" if result.truncated else ""
    return f"共 {result.row_count} 行{suffix}。首行：{head}。"
