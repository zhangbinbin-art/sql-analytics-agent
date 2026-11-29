# -*- coding: utf-8 -*-
"""语义缓存：相似问题直接复用上次生成的 SQL，省一次模型调用。

相似度用中文二字组的 Jaccard，阈值 0.9——宁可少命中，也不能把"10 月"的缓存
串给"11 月"的问题。缓存按 metadata 哈希隔离，改了口径或 schema 自动失效。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

THRESHOLD = 0.9
MAX_ITEMS = 300


def _bigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "", text.lower())
    if len(cleaned) <= 2:
        return {cleaned} if cleaned else set()
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)}


def metadata_hash(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


class SqlCache:
    def __init__(self, path: Path, meta_hash: str):
        self.path = Path(path)
        self.meta_hash = meta_hash
        self.items: list[dict] = []
        self.hits = 0
        self._load()

    # ------------------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if payload.get("meta_hash") != self.meta_hash:
            return                                  # 元数据变了，旧 SQL 不再可信
        self.items = payload.get("items", [])

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(
            {"meta_hash": self.meta_hash, "items": self.items},
            ensure_ascii=False, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------
    def get(self, question: str) -> str | None:
        qb = _bigrams(question)
        if not qb:
            return None
        best, best_score = None, 0.0
        for item in self.items:
            score = len(qb & _bigrams(item["question"])) / max(1, len(qb | _bigrams(item["question"])))
            if score > best_score:
                best, best_score = item, score
        if best is not None and best_score >= THRESHOLD:
            best["hits"] = best.get("hits", 0) + 1
            self.hits += 1
            return best["sql"]
        return None

    def put(self, question: str, sql: str) -> None:
        if not sql:
            return
        for item in self.items:
            if item["question"] == question:
                item["sql"] = sql
                self._save()
                return
        self.items.append({"question": question, "sql": sql, "hits": 0})
        if len(self.items) > MAX_ITEMS:
            self.items.sort(key=lambda x: x.get("hits", 0))
            self.items = self.items[-MAX_ITEMS:]
        self._save()

    @property
    def size(self) -> int:
        return len(self.items)
