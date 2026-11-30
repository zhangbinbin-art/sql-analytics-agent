# -*- coding: utf-8 -*-
"""字段识别：列名归一化 + 证据打分。

取代「列名里包含某词就定角色」的做法：
  词面分（同义词命中）+ 类型分 + 分布分（取值形态）+ 恒等式分（勾稽成立）
按总分排序，低于阈值不硬猜，交给人工绑定。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SYNONYM_PATH = ROOT / "config" / "field_synonyms.json"

_UNIT = re.compile(r"[\(（\[【].*?[\)）\]】]")
_FULLWIDTH = str.maketrans("０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ"
                           "ａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
                           "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                           "abcdefghijklmnopqrstuvwxyz")


def normalize_column(name: str) -> str:
    """去掉单位括号、空格，全角转半角，英文小写。原始名另外保留用于回显。"""
    text = _UNIT.sub("", str(name or "")).strip()
    text = text.translate(_FULLWIDTH)
    text = re.sub(r"\s+", "", text)
    return text.lower()


def load_synonyms() -> dict:
    if not SYNONYM_PATH.exists():
        return {}
    try:
        return json.loads(SYNONYM_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


@dataclass
class Candidate:
    name: str                 # 原始列名
    normalized: str
    role: str = ""
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)

    def add(self, points: float, reason: str) -> None:
        self.score += points
        self.reasons.append(f"{reason}({points:+.0f})")


def _match_role(normalized: str, groups: dict, role: str) -> str:
    """在同义词表的某个分类里找命中项，返回最长的命中词。"""
    best = ""
    for word in groups.get(role) or []:
        if normalize_column(word) in normalized and len(word) > len(best):
            best = word
    return best


def score_columns(conn, table: str, columns: list[dict]) -> dict:
    """给每列打分并归类，返回 {"revenue": [...], "status": ..., "dates": [...], ...}。"""
    syn = load_synonyms()
    revenue_groups = syn.get("revenue") or {}
    status_groups = syn.get("status") or {}
    date_words = (syn.get("date") or {}).get("keywords") or []
    key_words = (syn.get("key") or {}).get("keywords") or []
    qty_words = (syn.get("quantity") or {}).get("keywords") or []

    total_rows = 0
    try:
        total_rows = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    except Exception:
        return {}

    def sample(column: str, limit: int = 200):
        try:
            return [r[0] for r in conn.execute(
                f'SELECT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL LIMIT {limit}')]
        except Exception:
            return []

    from .cleaner import normalize_date

    results: dict = {"revenue": [], "status": [], "dates": [], "keys": [], "quantity": []}
    for col in columns:
        name = col.get("name") or ""
        ctype = (col.get("type") or "").upper()
        cand = Candidate(name=name, normalized=normalize_column(name))
        values = sample(name)
        numeric_ratio = 0.0
        positive_ratio = 0.0
        distinct = len(set(map(str, values)))

        # —— 类型分 ——
        if ctype in ("INTEGER", "REAL", "NUMERIC"):
            cand.add(3, "数值类型")
            nums = []
            for v in values:
                try:
                    nums.append(float(v))
                except (TypeError, ValueError):
                    continue
            numeric_ratio = len(nums) / len(values) if values else 0
            positive_ratio = (sum(1 for n in nums if n > 0) / len(nums)) if nums else 0
        elif ctype == "TEXT":
            cand.add(1, "文本类型")

        # —— 词面分 ——
        for role in ("gross", "net", "settled", "fees", "discount", "tax", "per_unit"):
            hit = _match_role(cand.normalized, revenue_groups, role)
            if hit:
                points = {"net": 6, "settled": 5, "gross": 5, "fees": -6,
                          "discount": -6, "tax": -5, "per_unit": -4}[role]
                cand.add(points, f"同义词:{hit}")
                cand.role = role if points > 0 else cand.role

        # —— 分布分 ——
        if numeric_ratio >= 0.9 and positive_ratio >= 0.8:
            cand.add(2, "金额分布(正数为主)")
        if values and distinct <= 30 and distinct / len(values) <= 0.2:
            cand.add(2, "低基数枚举")
        date_hits = sum(1 for v in values[:50] if normalize_date(str(v)) is not None)
        if values and date_hits / min(len(values), 50) >= 0.8:
            cand.add(3, "可解析日期")

        # —— 恒等式分 ——
        if numeric_ratio >= 0.9 and ctype in ("INTEGER", "REAL", "NUMERIC"):
            try:
                from .semantics import find_identities
                ids = find_identities(conn, table, columns)
                if any(i.left == name for i in ids):
                    cand.add(4, "勾稽恒等式")
            except Exception:
                pass

        # —— 日期/键/数量词面 ——
        if any(normalize_column(w) in cand.normalized for w in date_words):
            cand.add(4, "日期词")
            results["dates"].append((cand, cand.score))
        if any(normalize_column(w) in cand.normalized for w in key_words):
            cand.add(4, "去重键词")
            results["keys"].append((cand, cand.score))
        if any(normalize_column(w) in cand.normalized for w in qty_words):
            results["quantity"].append((cand, cand.score))

        # —— 状态：以取值枚举为准 ——
        buckets = {}
        if values and len(values) >= 5 and distinct <= 30:
            for value in set(map(str, values)):
                bucket = ""
                norm_value = normalize_column(value)
                for role in ("done", "cancelled", "pending", "refunded"):
                    if _match_role(norm_value, status_groups, role):
                        bucket = role
                        break
                buckets.setdefault(bucket or "unknown", []).append(value)
            if len([b for b in buckets if b != "unknown"]) >= 1:
                cand.add(3, "状态枚举可分层")
                results["status"].append((cand, cand.score, buckets))

        if cand.score > 0:
            results["revenue"].append((cand, cand.score))

    results["revenue"].sort(key=lambda x: -x[1])
    results["status"].sort(key=lambda x: -x[1])
    results["dates"].sort(key=lambda x: -x[1])
    results["keys"].sort(key=lambda x: -x[1])
    results["quantity"].sort(key=lambda x: -x[1])
    results["total_rows"] = total_rows
    return results
