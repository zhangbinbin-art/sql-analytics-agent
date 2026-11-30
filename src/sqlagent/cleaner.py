# -*- coding: utf-8 -*-
"""上传预处理：脏 Excel / CSV 的自动清洗。

处理四类最常见的脏数据：
1. 表头不在第一行（上面有标题行、公司名、日期说明）
2. 底部/中间夹着合计行、小计行
3. 货币符号、千分位逗号、百分比字符串
4. 合并单元格（只有左上角有值，其余为空）

清洗是**保守的**：只在证据明确时改数据，拿不准就记 warning 交给用户。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TOTAL_WORDS = ("合计", "小计", "总计", "汇总", "total", "subtotal", "sum")
CURRENCY = "¥$€£￥"
PERCENT = "%"


@dataclass
class CleanReport:
    sheet: str = ""
    header_row: int = 0                 # 原表中的行号（0 基）
    removed_rows: list[int] = field(default_factory=list)
    converted_cells: int = 0
    filled_cells: int = 0
    warnings: list[str] = field(default_factory=list)
    unparsed_dates: list[str] = field(default_factory=list)
    times: dict = field(default_factory=dict)      # {行号: {列号: 原始带时分字符串}}
    before: list[list] = field(default_factory=list)
    after: list[list] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.removed_rows or self.converted_cells or self.filled_cells
                    or self.header_row > 0)

    def to_dict(self) -> dict:
        return {
            "sheet": self.sheet, "header_row": self.header_row,
            "removed_rows": len(self.removed_rows),
            "converted_cells": self.converted_cells,
            "filled_cells": self.filled_cells,
            "warnings": self.warnings,
            "unparsed_dates": self.unparsed_dates[:10],
            "before": self.before, "after": self.after,
            "changed": self.changed,
        }


def _non_empty(row: list) -> int:
    return sum(1 for v in row if v not in (None, "", " "))


def detect_header(rows: list[list], scan: int = 10) -> int:
    """在前 scan 行里找表头：非空单元格最多、且下一行也基本填满的那一行。"""
    best, best_score = 0, -1
    for index in range(min(scan, len(rows))):
        row = rows[index]
        filled = _non_empty(row)
        if filled == 0:
            continue
        following = rows[index + 1] if index + 1 < len(rows) else []
        next_filled = _non_empty(following)
        # 表头行通常文字多、数字少；下一行数据行也应有相当数量的非空值
        text_cells = sum(1 for v in row if isinstance(v, str) and v and not _is_number(v))
        score = filled * 2 + text_cells + (3 if next_filled >= max(2, filled - 1) else 0)
        if score > best_score:
            best, best_score = index, score
    return best


def _is_number(value) -> bool:
    if isinstance(value, (int, float)):
        return True
    text = str(value).strip()
    if not text:
        return False
    cleaned = text.replace(",", "").replace("¥", "").replace("$", "").replace("%", "")
    cleaned = cleaned.replace("￥", "").replace("€", "").replace("£", "")
    try:
        float(cleaned)
        return True
    except ValueError:
        return False


def clean_number(value):
    """把 '¥1,234.50' / '12.5%' / '(1,200)' 转成数值；不是数值就原样返回。"""
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if not text:
        return value

    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]

    percent = text.endswith(PERCENT)
    if percent:
        text = text[:-1].strip()

    for symbol in CURRENCY:
        text = text.replace(symbol, "")
    text = text.replace(",", "").replace(" ", "")

    try:
        number = float(text)
    except ValueError:
        return value

    if negative:
        number = -abs(number)
    if number.is_integer():
        return int(number)
    return number


DATE_PATTERN = re.compile(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?$")
TIME_SPLIT = re.compile(r"[ T]")


def normalize_date(value):
    """把各种日期/时间戳写法统一成 YYYY-MM-DD。

    支持：2026-01-02、2026/1/2、2026.01.02、2026年1月2日，
    以及带时间的形式（2026-01-02 10:00、2026/1/2 14:30、2026-01-02T10:00:00）。
    时分秒只用于排序展示，归期按日期比较；解析失败返回 None。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    for symbol in ("¥", "￥", "$", "€", "£", "%"):
        text = text.replace(symbol, "")
    text = text.strip()
    # 时间戳：只取日期部分（空格或 T 分隔）
    head = TIME_SPLIT.split(text, maxsplit=1)[0]
    match = DATE_PATTERN.match(head)
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        from datetime import date as _date
        return _date(year, month, day).isoformat()     # 同时校验 2 月 30 日这类非法日期
    except ValueError:
        return None


def clean_date(value):
    """兼容旧接口：能归一化就返回新值，否则原样返回。"""
    normalized = normalize_date(value)
    return normalized if normalized is not None else value


def _looks_like_broken_date(value: str) -> bool:
    """看起来像日期但解析不了的值（用于日志，不要静默丢弃）。"""
    text = value.strip()
    if len(text) < 6:
        return False
    has_sep = any(sep in text for sep in ("-", "/", ".", "年"))
    has_digits = sum(ch.isdigit() for ch in text) >= 4
    return has_sep and has_digits


def _is_total_row(row: list) -> bool:
    joined = " ".join(str(v) for v in row if v is not None).lower()
    if not joined.strip():
        return False
    has_word = any(word in joined for word in TOTAL_WORDS)
    if not has_word:
        return False
    # 合计行通常只有一两个非空单元格，或第一列就是「合计」
    first = str(row[0]).strip() if row and row[0] is not None else ""
    return bool(first) and (any(word in first.lower() for word in TOTAL_WORDS)
                            or _non_empty(row) <= max(3, len(row) // 2))


def clean_rows(rows: list[list], sheet: str = "") -> tuple[list[list], CleanReport]:
    """返回清洗后的二维表（含表头行）与清洗报告。"""
    report = CleanReport(sheet=sheet)
    if not rows:
        return rows, report

    report.before = [list(r) for r in rows[:5]]

    header_index = detect_header(rows)
    report.header_row = header_index
    body = rows[header_index:]

    # 1) 去掉表头之前的标题行
    if header_index > 0:
        report.warnings.append(f"跳过前 {header_index} 行标题，把第 {header_index + 1} 行当作表头")

    # 2) 去合计行
    kept: list[list] = []
    for offset, row in enumerate(body):
        if offset > 0 and _is_total_row(row):
            report.removed_rows.append(header_index + offset)
            continue
        kept.append(row)
    if report.removed_rows:
        report.warnings.append(f"剔除 {len(report.removed_rows)} 行合计/小计")

    # 3) 合并单元格：空单元格沿用上一行同列的值（仅非数值列，且本行有其他内容）
    if len(kept) > 2:
        width = max(len(r) for r in kept)
        for r_index in range(2, len(kept)):
            row = kept[r_index]
            if _non_empty(row) == 0:
                continue
            prev = kept[r_index - 1]
            for c_index in range(min(len(row), len(prev))):
                cell = row[c_index]
                if cell not in (None, ""):
                    continue
                above = prev[c_index]
                if above in (None, "") or isinstance(above, (int, float)):
                    continue
                if c_index == 0 or not _is_number(above):
                    kept[r_index][c_index] = above
                    report.filled_cells += 1
        if report.filled_cells:
            report.warnings.append(f"合并单元格补全 {report.filled_cells} 处（沿用上一行）")

    # 4) 数值清洗
    for r_index, row in enumerate(kept[1:]):   # 数据行从 0 开始，供导入端对齐
        for c_index, cell in enumerate(row):
            if isinstance(cell, (int, float)) or cell in (None, ""):
                continue
            text = str(cell).strip()
            if not any(sym in text for sym in (*CURRENCY, ",", PERCENT)) and not (
                    text.startswith("(") and text.endswith(")")):
                continue
            converted = clean_number(text)
            if converted is not text and not isinstance(converted, str):
                row[c_index] = converted
                report.converted_cells += 1

    # 5) 日期归一化（2026/1/2 14:30 → 2026-01-02），否则时间范围过滤会全部落空
    for r_index, row in enumerate(kept[1:]):   # 数据行从 0 开始，供导入端对齐
        for c_index, cell in enumerate(row):
            if not isinstance(cell, str):
                continue
            normalized = normalize_date(cell)
            if normalized is not None:
                if normalized != cell:
                    if ((" " in cell) or ("T" in cell)) and ":" in cell:
                        report.times.setdefault(r_index, {})[c_index] = cell
                    row[c_index] = normalized
                    report.converted_cells += 1
            elif _looks_like_broken_date(cell):
                report.unparsed_dates.append(cell)
    if report.unparsed_dates:
        report.warnings.append(
            f"{len(report.unparsed_dates)} 个日期无法解析，已保留原值：{report.unparsed_dates[:3]}")

    report.after = [list(r) for r in kept[:5]]
    return kept, report


def clean_sheets(sheets: list[tuple[str, list[list]]]) -> tuple[list[tuple[str, list[list]]], list[CleanReport]]:
    cleaned, reports = [], []
    for name, rows in sheets:
        new_rows, report = clean_rows(rows, name)
        cleaned.append((name, new_rows))
        reports.append(report)
    return cleaned, reports
