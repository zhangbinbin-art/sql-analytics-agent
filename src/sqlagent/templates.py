# -*- coding: utf-8 -*-
"""口径模板：把确认好的表口径存成命名模板，新表一键预填充。

模板只做**预填充**，不跳过人工确认——确认后仍然写 metadata.confirmed=true。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = ROOT / "data" / "templates.json"

FIELDS = ("revenue_column", "excluded_revenue_columns", "status_column",
          "status_values", "time_field", "granularity", "grain_key")




BUILTIN = {
    "跨境电商订单（标准）": {
        "revenue_column": "order_amount", "excluded_revenue_columns": ["shipping_fee", "pay_amount"],
        "status_column": "status",
        "status_values": {"计入销售": ["paid", "shipped", "delivered", "refunded"],
                          "排除": ["cancelled"], "单列": []},
        "time_field": "order_date", "granularity": "order", "grain_key": "order_id",
        "saved_at": "内置",
    },
    "门店零售（标准）": {
        "revenue_column": "实付金额", "excluded_revenue_columns": ["商品金额", "折扣金额"],
        "status_column": "订单状态",
        "status_values": {"计入销售": ["已完成"], "排除": ["已取消", "待付款"], "单列": ["已退款"]},
        "time_field": "下单日期", "granularity": "item", "grain_key": "订单号",
        "saved_at": "内置",
    },
    "酒店预订（标准）": {
        "revenue_column": "房费", "excluded_revenue_columns": ["服务费", "优惠金额", "实付金额"],
        "status_column": "预订状态",
        "status_values": {"计入销售": ["已入住"], "排除": ["已取消", "待入住", "未到店"], "单列": []},
        "time_field": "入住日期", "granularity": "order", "grain_key": "预订编号",
        "saved_at": "内置",
    },
}


def _load() -> dict:
    if not STORE.exists():
        return {"templates": {}}
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"templates": {}}
    data.setdefault("templates", {})
    return data


def list_templates() -> dict[str, dict]:
    """内置模板 + 用户自定义；同名的用户模板优先。"""
    merged = dict(BUILTIN)
    merged.update(_load()["templates"])
    return merged


def save_template(name: str, fields: dict) -> dict:
    name = (name or "").strip()
    if not name:
        raise ValueError("模板名不能为空")
    data = _load()
    payload = {k: fields.get(k) for k in FIELDS if k in fields}
    payload["saved_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    data["templates"][name] = payload
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def delete_template(name: str) -> bool:
    data = _load()
    if name not in data["templates"]:
        return False
    data["templates"].pop(name)
    STORE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def apply_to_draft(draft: dict, name: str) -> dict:
    """把模板字段覆盖到草稿上（不动表名、行数等结构信息）。"""
    template = list_templates().get(name)
    if not template:
        return draft
    merged = dict(draft)
    for key in FIELDS:
        if template.get(key) is not None:
            merged[key] = template[key]
    merged["template"] = name
    return merged
