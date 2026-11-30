# -*- coding: utf-8 -*-
"""Trace 检索与读取：给网页 /trace 用，不改变原有 jsonl 落盘逻辑。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRACE_DIR = ROOT / "traces"


def _events(path: Path) -> list[dict]:
    events = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
    except (OSError, json.JSONDecodeError):
        pass
    return events


def summarize(path: Path) -> dict:
    events = _events(path)
    question, status, source, sql, rows = "", "", "", "", None
    for event in events:
        step = event.get("step")
        if step == "start":
            question = event.get("question", "")
        elif step == "sql" and not sql:
            sql = event.get("sql", "")
        elif step == "execute":
            rows = event.get("rows")
        elif step == "end":
            status = event.get("status", "")
        if event.get("source"):
            source = event["source"]
    return {
        "id": path.stem,
        "modified": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "question": question,
        "status": status,
        "source": source,
        "sql": sql[:200],
        "rows": rows,
        "events": len(events),
    }


def list_traces(query: str = "", limit: int = 50,
                start: str = "", end: str = "") -> list[dict]:
    if not TRACE_DIR.exists():
        return []
    files = sorted(TRACE_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    items = []
    for path in files:
        summary = summarize(path)
        day = summary["modified"][:10]
        if start and day < start:
            continue
        if end and day > end:
            continue
        if query:
            haystack = " ".join([summary["question"], summary["id"], summary["source"],
                                 summary["sql"]]).lower()
            if query.lower() not in haystack:
                continue
        items.append(summary)
        if len(items) >= limit:
            break
    return items


def load_trace(trace_id: str) -> dict | None:
    path = TRACE_DIR / f"{trace_id}.jsonl"
    if not path.exists():
        matches = list(TRACE_DIR.glob(f"*{trace_id}*.jsonl"))
        if not matches:
            return None
        path = matches[0]
    return {"id": path.stem, "events": _events(path)}
