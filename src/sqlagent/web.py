# -*- coding: utf-8 -*-
"""Web 界面（标准库 http.server，零依赖）。

只做五件事：输入问题 → 看召回了哪些表 → 看 SQL → 看结果表 → 看结论。
"""

from __future__ import annotations

import base64
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .agent import SqlAgent, Answer
from .config import Config, load_config
from .execute import connect_ro
from .retrieve import build_value_index
from .schema import load_catalog

ROOT = Path(__file__).resolve().parents[2]
INDEX_PATH = ROOT / "web" / "index.html"


def _status(answer: Answer) -> str:
    if answer.clarification is not None:
        return "clarify"
    if answer.unsupported:
        text = answer.summary or ""
        if any(k in text for k in ("只读", "DDL", "DML", "删除", "写入", "破坏性")):
            return "blocked"
        return "unsupported"
    if answer.error:
        return "error"
    if answer.result is not None and answer.result.row_count == 0:
        return "empty"
    return "ok"


def _payload(answer: Answer) -> dict:
    retrieval = answer.retrieval
    result = answer.result
    return {
        "ok": answer.error is None,
        "status": _status(answer),
        "question": answer.question,
        "error": answer.error,
        "summary": answer.summary,
        "sql": answer.sql,
        "llm": answer.llm,
        "elapsed_ms": answer.elapsed_ms,
        "understanding": answer.understanding,
        "checks": answer.checks,
        "basis": answer.basis,
        "alternatives": answer.alternatives,
        "usage": answer.usage,
        "chart": answer.chart,
        "advice": answer.advice,
        "cached": answer.cached,
        "attempts": answer.attempts,
        "failures": answer.failures,
        "unsupported": answer.unsupported,
        "clarification": answer.clarification.to_dict() if answer.clarification else None,
        "tables": [{"name": n, "score": round(s, 2)}
                   for n, s in (retrieval.tables if retrieval else [])],
        "matched_values": [f"{t}.{c} = {v}" for t, c, v in (retrieval.matched_values if retrieval else [])],
        "columns": result.columns if result else [],
        "rows": [[_jsonable(v) for v in row] for row in (result.rows if result else [])],
        "row_count": result.row_count if result else 0,
        "truncated": result.truncated if result else False,
        "query_ms": result.elapsed_ms if result else 0,
    }


def _jsonable(value):
    if value is None or isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


class Handler(BaseHTTPRequestHandler):
    agent: SqlAgent | None = None

    def log_message(self, fmt, *args):      # 静默，避免刷屏
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            if not INDEX_PATH.exists():
                self._send(500, b"missing web/index.html", "text/plain; charset=utf-8")
                return
            self._send(200, INDEX_PATH.read_bytes(), "text/html; charset=utf-8")
        elif self.path.startswith("/api/cases"):
            from .cases import stats
            self._json(200, {"ok": True, **stats()})
        elif self.path.startswith("/api/settings"):
            self._get_settings()
        elif self.path.startswith("/api/models"):
            self._list_models()
        elif self.path == "/api/sources":
            from .config import load_sources
            self._json(200, {"ok": True, "sources": load_sources(),
                             "current": self.agent.cfg.source if self.agent else ""})
        elif self.path in ("/trace", "/trace.html"):
            page = ROOT / "web" / "trace.html"
            if page.exists():
                self._send(200, page.read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(404, b"missing web/trace.html", "text/plain; charset=utf-8")
        elif self.path.startswith("/api/traces"):
            from urllib.parse import parse_qs, urlparse
            from .traceview import list_traces
            query = parse_qs(urlparse(self.path).query)
            q = (query.get("q") or [""])[0]
            start = (query.get("start") or [""])[0]
            end = (query.get("end") or [""])[0]
            limit = int((query.get("limit") or ["50"])[0] or 50)
            self._json(200, {"ok": True, "items": list_traces(
                q, limit=min(limit, 200), start=start, end=end)})
        elif self.path.startswith("/api/trace?"):
            from urllib.parse import parse_qs, urlparse
            from .traceview import load_trace
            query = parse_qs(urlparse(self.path).query)
            trace_id = (query.get("id") or [""])[0]
            data = load_trace(trace_id)
            if data is None:
                self._json(404, {"ok": False, "error": "trace 不存在"})
            else:
                self._json(200, {"ok": True, **data})
        elif self.path.startswith("/api/draft"):
            self._draft()
        elif self.path.startswith("/api/templates"):
            from .templates import list_templates
            self._json(200, {"ok": True, "templates": list_templates()})
        elif self.path == "/api/health":
            self._json(200, {"ok": True,
                             "model": self.agent.llm.name if self.agent else "",
                             "source": self.agent.cfg.source if self.agent else "",
                             "rules": list(self.agent.catalog.rules) if self.agent else []})
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")


    def _draft(self) -> None:
        """返回某数据源的「草稿口径」，供前端渲染确认卡片。"""
        from urllib.parse import parse_qs, urlparse
        from .importer import build_draft

        query = parse_qs(urlparse(self.path).query)
        source = (query.get("source") or [""])[0] or (self.agent.cfg.source if self.agent else "")
        try:
            cfg = load_config(source=source)
            meta = json.loads(cfg.metadata_path.read_text(encoding="utf-8"))
            names = list(meta["tables"])
            requested = (query.get("table") or [""])[0]
            table = requested if requested in names else names[0]
            template_name = (query.get("template") or [""])[0]
            drafts = []
            for name in names:
                item = build_draft(cfg.db_path, name)
                if template_name:
                    from .templates import apply_to_draft
                    item = apply_to_draft(item, template_name)
                drafts.append({"name": name, "draft": item})
            draft = next(d for d in drafts if d["name"] == table)["draft"]
            # 卡片必须显示「实际会用」的口径：把口径偏好覆盖进来，避免卡片与结果对不上
            try:
                from .preferences import get as _get_pref
                pref = _get_pref(source)
                if pref.get("revenue_column"):
                    draft["revenue_column"] = pref["revenue_column"]
                if pref.get("excluded_revenue_columns") is not None:
                    draft["excluded_revenue_columns"] = list(pref["excluded_revenue_columns"])
                if pref.get("status_included") is not None:
                    draft["status_values"] = {
                        "计入销售": list(pref["status_included"]),
                        "排除": list(pref.get("status_excluded") or []),
                        "单列": list((draft.get("status_values") or {}).get("单列") or []),
                    }
                if pref.get("time_field"):
                    draft["time_field"] = pref["time_field"]
                if pref:
                    draft["preference_applied"] = True
            except Exception:
                pass
            confirmed = bool(meta.get("confirmed"))
            saved = {k: meta["tables"][table].get(k) for k in (
                "granularity", "grain_key", "status_field", "status_values",
                "time_field", "revenue_column", "excluded_revenue_columns")}
        except Exception as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return

        if confirmed:
            valid = {c.get("name") for c in (meta["tables"][table].get("columns") or [])}

            def _ok(value):
                return bool(value) and (not valid or value in valid)

            if _ok(saved["revenue_column"]):
                draft["revenue_column"] = saved["revenue_column"]
            if saved["excluded_revenue_columns"]:
                kept = [c for c in saved["excluded_revenue_columns"]
                        if not valid or c in valid]
                draft["excluded_revenue_columns"] = kept
            if _ok(saved["status_field"]):
                draft["status_column"] = saved["status_field"]
                if saved["status_values"]:
                    draft["status_values"] = saved["status_values"]
            if _ok(saved["time_field"]):
                draft["time_field"] = saved["time_field"]
            if saved["granularity"]:
                draft["granularity"] = saved["granularity"]
            if _ok(saved["grain_key"]):
                draft["grain_key"] = saved["grain_key"]
        self._json(200, {"ok": True, "source": source, "confirmed": confirmed,
                         "table": table, "tables": drafts,
                         "draft": draft, "rules": list(meta.get("rules", []))})

    def _save_template(self) -> None:
        from .templates import save_template
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            name = str(payload.get("name") or "").strip()
            fields = payload.get("fields") or {}
            saved = save_template(name, fields)
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        self._json(200, {"ok": True, "name": name, "template": saved})

    def _confirm(self) -> None:
        """应用用户确认/修改后的口径，写入 metadata 并记录 trace。"""
        from .importer import apply_draft
        from .agent import TRACE_DIR
        from .trace import Tracer

        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            source = str(payload.get("source") or "").strip()
            fields = payload.get("fields") or {}
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        if not source or not fields.get("table"):
            self._json(400, {"ok": False, "error": "缺少 source 或 table"})
            return

        try:
            cfg = load_config(source=source)
            before = json.loads(Path(cfg.metadata_path).read_text(encoding="utf-8"))
            table = fields["table"]
            old = {k: before["tables"][table].get(k) for k in (
                "granularity", "grain_key", "status_field", "status_values",
                "time_field", "revenue_column", "excluded_revenue_columns")}
            result = apply_draft(cfg.metadata_path, fields)
            Handler.agent = _build_agent(load_config(source=source))
        except Exception as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return

        changed = {k: {"from": old.get(k), "to": fields.get(mapped)}
                   for k, mapped in (("revenue_column", "revenue_column"),
                                     ("excluded_revenue_columns", "excluded_revenue_columns"),
                                     ("status_field", "status_column"),
                                     ("status_values", "status_values"),
                                     ("time_field", "time_field"),
                                     ("granularity", "granularity"),
                                     ("grain_key", "grain_key"))
                   if old.get(k) != fields.get(mapped)}
        try:
            tracer = Tracer(TRACE_DIR, f"口径确认：{source}")
            tracer.log("metadata_confirmed", source=source, table=table,
                       fields=fields, changed=changed)
            trace_id = tracer.close("confirmed")
        except Exception as exc:                       # trace 失败不影响口径写入
            trace_id = f"trace 写入失败：{exc}"

        self._json(200, {"ok": True, "source": source, "trace_id": trace_id,
                         "changed": changed, "rules": result["rules"],
                         "dropped": result.get("dropped", [])})



    def _feedback(self) -> None:
        """用户点「对/不对」：把确认过的问答存成案例，供后续相似问题参考。"""
        from .cases import record, schema_hash, stats
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        question = str(payload.get("question") or "").strip()
        sql = str(payload.get("sql") or "").strip()
        good = bool(payload.get("ok"))
        if not question:
            self._json(400, {"ok": False, "error": "缺少 question"})
            return
        if good and sql:
            record(self.agent.cfg.source, schema_hash(self.agent.catalog), question, sql,
                   verified=True)
        self._json(200, {"ok": True, "stats": stats(),
                         "message": "已记入案例库，下次相似问题会参考这条" if good
                                    else "已标记，下次不会参考这条"})

    # ---------------- 模型设置 ----------------
    def _settings_path(self):
        return ROOT / "data" / "llm_settings.json"

    def _read_settings(self) -> dict:
        import json as _json
        p = self._settings_path()
        if not p.exists():
            return {}
        try:
            return _json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}

    def _get_settings(self) -> None:
        cfg = self.agent.cfg
        saved = self._read_settings()
        key = saved.get("api_key") or cfg.api_key or ""
        masked = (key[:6] + "…" + key[-4:]) if len(key) > 12 else ("已设置" if key else "")
        self._json(200, {"ok": True, "base_url": cfg.base_url, "model": cfg.model,
                         "has_key": bool(key), "key_masked": masked,
                         "mock": bool(getattr(cfg, "mock", False))})

    def _save_settings(self) -> None:
        import json as _json
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = _json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, _json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        saved = self._read_settings()
        for key in ("base_url", "model", "api_key"):
            value = str(payload.get(key) or "").strip()
            if value:
                saved[key] = value
            elif payload.get(key) == "":
                saved.pop(key, None)          # 传空字符串表示恢复 .env 默认
        self._settings_path().parent.mkdir(parents=True, exist_ok=True)
        self._settings_path().write_text(
            _json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            Handler.agent = _build_agent(load_config(source=self.agent.cfg.source))
        except Exception as exc:
            self._json(400, {"ok": False, "error": f"应用失败：{exc}"})
            return
        self._clear_cache()
        self._json(200, {"ok": True, "model": Handler.agent.cfg.model,
                         "base_url": Handler.agent.cfg.base_url,
                         "llm": Handler.agent.llm.name})

    def _list_models(self) -> None:
        """用当前 base_url + key 拉服务端可用模型列表。"""
        import json as _json
        import urllib.error
        import urllib.request
        from urllib.parse import parse_qs, urlparse

        query = parse_qs(urlparse(self.path).query)
        saved = self._read_settings()
        base = (query.get("base_url") or [saved.get("base_url") or self.agent.cfg.base_url])[0]
        key = (query.get("api_key") or [saved.get("api_key") or self.agent.cfg.api_key or ""])[0]
        try:
            req = urllib.request.Request(base.rstrip("/") + "/models",
                                         headers={"Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = _json.loads(resp.read().decode("utf-8"))
            models = sorted({m.get("id") for m in payload.get("data", []) if m.get("id")})
            self._json(200, {"ok": True, "models": models})
        except urllib.error.HTTPError as exc:
            self._json(200, {"ok": False, "error": f"HTTP {exc.code}：可能是 Key 无效或地址不对"})
        except Exception as exc:
            self._json(200, {"ok": False, "error": f"连接失败：{exc}"})

    def _remember_session(self, session_id: str, question: str, answer) -> None:
        """把这一轮的轻量上下文写回会话（普通与流式两条路径共用）。"""
        if not session_id:
            return
        import datetime
        from .session import extract_from_sql, save
        context = {"source": self.agent.cfg.source, "question": question,
                   "updated_at": datetime.datetime.now().isoformat(timespec="seconds")}
        metrics = [m.name for m in self.agent.catalog.match_metrics(question)]
        if metrics:
            context["metric"] = metrics[0]
        context.update(extract_from_sql(answer.sql))
        if getattr(answer, "filters", None):
            context["filters"] = answer.filters       # 筛选条件随会话传递
        save(session_id, context)

    def _ask_with_context(self, question: str, history: list, session_id: str) -> dict:
        """带上会话上下文提问，答完把轻量上下文写回去。"""
        from .session import context_hint, get

        previous = get(session_id) if session_id else {}
        # 换数据源后不继承上一轮的筛选条件
        same_source = previous.get("source") == self.agent.cfg.source
        inherited = previous.get("filters") if same_source else None
        hint = context_hint(previous, question) if previous else ""
        prompt_question = f"{question}\n（上下文提示：{hint}）" if hint else question
        answer = self.agent.ask(prompt_question, history, session_filters=inherited)
        answer.question = question                      # 对外仍显示用户原问题

        self._remember_session(session_id, question, answer)
        return _payload(answer)


    def _current_table(self):
        """按数据源注册表定位 metadata（用绝对路径，避免相对路径/工作目录歧义）。"""
        from .config import load_sources
        source = self.agent.cfg.source
        entry = load_sources().get(source, {})
        meta_path = ROOT / entry.get("metadata", "")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        table = next(iter(meta["tables"]))
        return meta_path, meta, table


    def _clear_cache(self) -> None:
        """口径变了就清掉语义缓存，避免命中旧 SQL。"""
        try:
            for path in (ROOT / "data" / ".cache").glob("*.json"):
                path.unlink()
        except Exception:
            pass

    def _reset_draft(self) -> None:
        """把口径恢复为按数据重新推断：清掉该表的声明，取消 confirmed。"""
        from .importer import build_draft
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            table = str(payload.get("table") or "").strip()
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        try:
            meta_path, meta, default_table = self._current_table()
            table = table or default_table
            cfg = self.agent.cfg
            draft = build_draft(cfg.db_path, table)
            entry = meta["tables"][table]
            entry.update({
                "granularity": draft["granularity"], "grain_key": draft["grain_key"],
                "status_field": draft["status_column"], "status_values": draft["status_values"],
                "time_field": draft["time_field"], "revenue_column": draft["revenue_column"],
                "excluded_revenue_columns": draft["excluded_revenue_columns"],
            })
            meta["confirmed"] = False
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            self._clear_cache()
            Handler.agent = _build_agent(load_config(source=cfg.source))
        except Exception as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        self._json(200, {"ok": True, "table": table, "draft": draft})

    def _prefer(self) -> None:
        """采用备选口径：记成偏好覆盖，不动 metadata 文件。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            column = str(payload.get("column") or "").strip()
            question = str(payload.get("question") or "").strip()
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        if not column:
            self._json(400, {"ok": False, "error": "缺少 column"})
            return
        from .preferences import set_preference
        source = self.agent.cfg.source
        set_preference(source, "revenue_column", column)
        self._clear_cache()
        Handler.agent = _build_agent(load_config(source=source))
        answer_payload = self._ask_with_context(question, [], "") if question else None
        self._json(200, {"ok": True, "revenue_column": column, "answer": answer_payload})

    def _correct(self) -> None:
        """一句话纠正口径：解析成偏好覆盖，重算当前问题。"""
        from .correct import parse_correction
        from .preferences import set_preference
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            text = str(payload.get("text") or "").strip()
            question = str(payload.get("question") or "").strip()
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return

        source = self.agent.cfg.source
        catalog = self.agent.catalog
        table = next(iter(catalog.tables.values()))
        fields = {
            "revenue_column": table.revenue_column,
            "excluded_revenue_columns": list(table.excluded_revenue_columns),
            "status_values": {label: list(values) for label, values in table.status_values},
            "time_field": table.time_field,
        }
        columns = [c.name for c in table.columns]
        updates, notes = parse_correction(text, fields, columns)
        if not updates:
            self._json(200, {"ok": False,
                             "error": "没听懂这句纠正，换个说法（例如：用商品金额 / 不含运费 / 算上退款）"})
            return

        if updates.get("revenue_column"):
            set_preference(source, "revenue_column", updates["revenue_column"])
        if updates.get("excluded_revenue_columns") is not None:
            set_preference(source, "excluded_revenue_columns",
                           updates["excluded_revenue_columns"])
        if updates.get("status_values"):
            set_preference(source, "status_included", updates["status_values"].get("计入销售", []))
            set_preference(source, "status_excluded", updates["status_values"].get("排除", []))
        if updates.get("time_field"):
            set_preference(source, "time_field", updates["time_field"])

        self._clear_cache()
        Handler.agent = _build_agent(load_config(source=source))
        answer_payload = self._ask_with_context(question, [], "") if question else None
        self._json(200, {"ok": True, "notes": notes,
                         "rules": list(Handler.agent.catalog.rules), "answer": answer_payload})

    def _switch(self) -> None:
        """显式切换数据源；名字不存在就报错，不静默回落。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            source = str(payload.get("source") or "").strip()
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        if not source:
            self._json(400, {"ok": False, "error": "缺少 source"})
            return
        try:
            cfg = load_config(source=source)
            Handler.agent = _build_agent(cfg)
        except Exception as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        self._json(200, {"ok": True, "source": source,
                         "rules": list(Handler.agent.catalog.rules)})

    def _import(self) -> None:
        """接收前端上传的表格（base64），导入后自动切换到新数据源。"""
        from .importer import import_file

        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 40 * 1024 * 1024:
                self._json(413, {"ok": False, "error": "文件太大（上限约 20MB）"})
                return
            payload = json.loads(self.rfile.read(length) or b"{}")
            filename = Path(str(payload.get("filename") or "")).name
            encoded = payload.get("data") or ""
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return

        if Path(filename).suffix.lower() not in (".csv", ".xlsx", ".xlsm"):
            self._json(400, {"ok": False, "error": "只支持 .csv / .xlsx"})
            return
        try:
            raw = base64.b64decode(encoded, validate=True)
        except Exception:
            self._json(400, {"ok": False, "error": "文件内容解码失败"})
            return
        if len(raw) > 20 * 1024 * 1024:
            self._json(413, {"ok": False, "error": "文件太大（上限 20MB）"})
            return

        upload_dir = ROOT / "data" / "imports" / "_uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        target = upload_dir / filename
        try:
            target.write_bytes(raw)
            auto_clean = payload.get("auto_clean", True)
            result = import_file(target, source=payload.get("source") or None,
                                 auto_clean=bool(auto_clean))
            Handler.agent = _build_agent(load_config(source=result.source))
        except Exception as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return

        rules = list(Handler.agent.catalog.rules) if Handler.agent else []
        warning = ""
        if not result.reused and not rules:
            warning = ("这个数据源还没有业务口径（rules 为空），模型只能靠列名猜。"
                       "同一个问题可能与标准答案有差异，请到元数据里补规则。")
        elif result.reused:
            warning = f"检测到同一份文件已导入过，复用已有数据源（{result.rules_count} 条口径规则）。"
        self._json(200, {
            "ok": True,
            "source": result.source,
            "rows": result.rows,
            "reused": result.reused,
            "rules": rules,
            "warning": warning,
            "cleaning": getattr(result, "cleaning", []),
            "tables": [t["name"] for t in result.tables],
            "columns": {t["name"]: [c["name"] for c in t["columns"]] for t in result.tables},
        })

    def _stream(self) -> None:
        """SSE：先生成阶段事件，再逐字推送 SQL，最后推完整结果。"""
        if self.agent is None:
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            question = (body.get("question") or "").strip()
            history = body.get("history") or []
            session_id = str(body.get("session") or "")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        if not question:
            self._json(400, {"ok": False, "error": "问题不能为空"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        from .session import context_hint, get
        previous = get(session_id) if session_id else {}
        same_source = previous.get("source") == self.agent.cfg.source
        inherited = previous.get("filters") if same_source else None
        hint = context_hint(previous, question) if previous else ""
        prompt_question = f"{question}\n（上下文提示：{hint}）" if hint else question

        try:
            for event in self.agent.stream(prompt_question, history,
                                           session_filters=inherited):
                if event.get("type") == "done":
                    answer = event["answer"]
                    answer.question = question
                    self._remember_session(session_id, question, answer)
                    event = {"type": "done", "payload": _payload(answer)}
                chunk = json.dumps(event, ensure_ascii=False, default=str)
                self.wfile.write(f"data: {chunk}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass                                        # 用户提前关页面，正常现象

    def do_POST(self) -> None:
        if self.path == "/api/templates":
            self._save_template()
            return
        if self.path == "/api/settings":
            self._save_settings()
            return
        if self.path == "/api/feedback":
            self._feedback()
            return
        if self.path == "/api/reset":
            self._reset_draft()
            return
        if self.path == "/api/prefer":
            self._prefer()
            return
        if self.path == "/api/correct":
            self._correct()
            return
        if self.path == "/api/confirm":
            self._confirm()
            return
        if self.path == "/api/switch":
            self._switch()
            return
        if self.path == "/api/import":
            self._import()
            return
        if self.path == "/api/ask_stream":
            self._stream()
            return
        if self.path != "/api/ask" or self.agent is None:
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw)
            question = (body.get("question") or "").strip()
            history = body.get("history") or []
            session_id = str(body.get("session") or "")
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        if not question:
            self._json(400, {"ok": False, "error": "问题不能为空"})
            return
        try:
            payload = self._ask_with_context(question, history, session_id)
            self._json(200, payload)
        except Exception as exc:                       # 兜底，避免整个服务挂掉
            self._json(500, {"ok": False, "error": f"服务端异常：{exc}"})


def _build_agent(cfg: Config) -> SqlAgent:
    catalog = load_catalog(cfg.metadata_path)
    try:
        from .preferences import apply_to_catalog
        catalog = apply_to_catalog(catalog, cfg.source)
    except Exception:
        pass
    conn = connect_ro(cfg.db_path)
    try:
        value_index = build_value_index(conn, catalog)
    finally:
        conn.close()

    cache = None
    try:
        from .cache import SqlCache, metadata_hash
        from .preferences import get as get_preference
        # 有口径偏好时禁用缓存：否则同一问题会命中旧 SQL，绕过用户的纠正
        if not get_preference(cfg.source):
            cache = SqlCache(ROOT / "data" / ".cache" / f"{cfg.source}.json",
                             metadata_hash(cfg.metadata_path))
    except Exception:
        cache = None
    return SqlAgent(cfg, catalog, value_index, cache=cache)


def serve(cfg: Config, port: int = 8000, host: str = "127.0.0.1") -> int:
    Handler.agent = _build_agent(cfg)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"\n  Text-to-SQL Agent 已启动: http://{host}:{port}")
    print(f"  数据源: {cfg.source}   模型: {Handler.agent.llm.name}")
    print(f"  数据库: {cfg.db_path.name}   缓存: {Handler.agent.cache.size if Handler.agent.cache else 0} 条")
    print("  按 Ctrl+C 停止\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止")
    finally:
        server.server_close()
    return 0
