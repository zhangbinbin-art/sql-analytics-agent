# -*- coding: utf-8 -*-
"""全链路留痕：每次提问一个 JSONL 文件，一行一个事件。

为什么值得做：模型输出是随机的，出了问题不能靠回忆。有了 trace 才能回答
「这次为什么错」——是没召回表、还是 SQL 写错、还是修复后走偏了。
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime
from pathlib import Path


class Tracer:
    def __init__(self, trace_dir: Path, question: str):
        trace_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.id = f"{stamp}-{uuid.uuid4().hex[:6]}"
        self.path = Path(trace_dir) / f"{self.id}.jsonl"
        self.started = time.perf_counter()
        self._handle = self.path.open("a", encoding="utf-8")
        self.log("start", question=question)

    def log(self, step: str, **payload) -> None:
        event = {"t": round(time.perf_counter() - self.started, 3), "step": step}
        event.update(payload)
        self._handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        self._handle.flush()

    def close(self, status: str) -> str:
        if not self._handle.closed:
            self.log("end", status=status,
                     total_ms=round((time.perf_counter() - self.started) * 1000, 1))
            self._handle.close()
        return self.id
