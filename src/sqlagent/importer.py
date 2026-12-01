# -*- coding: utf-8 -*-
"""把 CSV / Excel 表格导入成可查询的数据源。

设计目标：**用户丢一个文件进来就能问**，不需要懂 SQLite 或元数据。
所以这里做四件事：读表 → 推断类型 → 建库 → 生成元数据骨架。

xlsx 用标准库直接解（xlsx 本质是 zip + XML），不依赖 openpyxl，
这样整个项目仍然是零第三方依赖。
"""

from __future__ import annotations

import csv
import io
import hashlib
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
IMPORT_DIR = ROOT / "data" / "imports"
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

MAX_ROWS = 200_000          # 超过这个量级建议先聚合再导入


@dataclass
class ImportResult:
    source: str
    db_path: Path
    metadata_path: Path
    tables: list[dict] = field(default_factory=list)
    rules_count: int = 0
    reused: bool = False
    cleaning: list[dict] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return sum(t["rows"] for t in self.tables)


# ---------------------------------------------------------------------------
# xlsx 解析（标准库）
# ---------------------------------------------------------------------------

def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    values = []
    for si in root.findall(f"{NS}si"):
        values.append("".join(t.text or "" for t in si.iter(f"{NS}t")))
    return values


def _date_styles(zf: zipfile.ZipFile) -> set[int]:
    """找出哪些单元格样式是日期格式，用于把序列号还原成日期。"""
    if "xl/styles.xml" not in zf.namelist():
        return set()
    root = ET.fromstring(zf.read("xl/styles.xml"))
    custom_dates = set()
    for fmt in root.iter(f"{NS}numFmt"):
        code = (fmt.get("formatCode") or "").lower()
        if any(ch in code for ch in ("yy", "mm", "dd", "h", "m/d")):
            custom_dates.add(int(fmt.get("numFmtId", "0")))
    builtin = {14, 15, 16, 17, 18, 19, 20, 21, 22, 45, 46, 47}
    date_style_ids = set()
    cell_xfs = root.find(f"{NS}cellXfs")
    if cell_xfs is not None:
        for index, xf in enumerate(cell_xfs.findall(f"{NS}xf")):
            fmt_id = int(xf.get("numFmtId", "0"))
            if fmt_id in builtin or fmt_id in custom_dates:
                date_style_ids.add(index)
    return date_style_ids


def _serial_to_date(serial: float) -> str:
    return (date(1899, 12, 30) + timedelta(days=int(serial))).isoformat()


def _col_index(ref: str) -> int:
    letters = re.match(r"([A-Z]+)", ref or "A")
    if not letters:
        return 0
    index = 0
    for ch in letters.group(1):
        index = index * 26 + (ord(ch) - 64)
    return index - 1


def _read_xlsx(path: Path) -> list[tuple[str, list[list]]]:
    with zipfile.ZipFile(path) as zf:
        shared = _shared_strings(zf)
        date_styles = _date_styles(zf)

        names: list[str] = []
        if "xl/workbook.xml" in zf.namelist():
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            names = [s.get("name") or f"Sheet{i+1}"
                     for i, s in enumerate(wb.iter(f"{NS}sheet"))]

        sheets = sorted(n for n in zf.namelist()
                        if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        result = []
        for index, member in enumerate(sheets):
            title = names[index] if index < len(names) else f"Sheet{index + 1}"
            root = ET.fromstring(zf.read(member))
            rows: list[list] = []
            for row in root.iter(f"{NS}row"):
                values: list = []
                for cell in row.findall(f"{NS}c"):
                    pos = _col_index(cell.get("r", ""))
                    while len(values) < pos:
                        values.append(None)
                    kind = cell.get("t")
                    if kind == "inlineStr":
                        text = "".join(t.text or "" for t in cell.iter(f"{NS}t"))
                        values.append(text)
                        continue
                    node = cell.find(f"{NS}v")
                    raw = node.text if node is not None else None
                    if raw is None:
                        values.append(None)
                    elif kind == "s":
                        values.append(shared[int(raw)] if int(raw) < len(shared) else "")
                    elif kind == "b":
                        values.append(raw == "1")
                    else:
                        try:
                            number = float(raw)
                        except ValueError:
                            values.append(raw)
                            continue
                        style = int(cell.get("s", "0"))
                        values.append(_serial_to_date(number)
                                      if style in date_styles and 20000 < number < 60000
                                      else (int(number) if number.is_integer() else number))
                rows.append(values)
            result.append((title, rows))
        return result


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

def _read_csv(path: Path) -> list[tuple[str, list[list]]]:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gbk", "utf-8"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "ignore")

    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = [row for row in csv.reader(io.StringIO(text), dialect)]
    return [(path.stem, rows)]


# ---------------------------------------------------------------------------
# 建库与元数据
# ---------------------------------------------------------------------------

def _safe_name(text: str, fallback: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "_", (text or "").strip()).strip("_")
    if not cleaned:
        cleaned = fallback
    if cleaned[0].isdigit():
        cleaned = f"t_{cleaned}"
    return cleaned[:40]


def _infer(values: list) -> str:
    seen_number = False
    for value in values:
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            return "TEXT"
        if isinstance(value, int):
            seen_number = True
            continue
        if isinstance(value, float):
            if not value.is_integer():
                return "REAL"
            seen_number = True
            continue
        text = str(value).strip()
        try:
            number = float(text.replace(",", ""))
        except ValueError:
            return "TEXT"
        if not number.is_integer():
            return "REAL"          # 39.90 这类必须判成 REAL，否则会当整数存
        seen_number = True
    return "INTEGER" if seen_number else "TEXT"


def _coerce(value, column_type: str):
    """把表里的原始值转成列类型，避免把 "39.90" 原样塞进 INTEGER 列。"""
    if value is None or value == "":
        return None
    if column_type == "INTEGER":
        try:
            return int(float(str(value).replace(",", "")))
        except (TypeError, ValueError):
            return None
    if column_type == "REAL":
        try:
            return float(str(value).replace(",", ""))
        except (TypeError, ValueError):
            return None
    return str(value)


def _normalize_rows(rows: list[list], header_row: int = 0) -> tuple[list[str], list[list]]:
    rows = [r for r in rows if any(v not in (None, "") for v in r)]
    if not rows:
        return [], []
    header = rows[header_row]
    width = max(len(r) for r in rows[header_row:])
    columns, used = [], {}
    for i in range(width):
        name = str(header[i]).strip() if i < len(header) and header[i] not in (None, "") else f"列{i+1}"
        base, suffix = name, 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        used[name] = True
        columns.append(name)
    body = []
    for row in rows[header_row + 1:]:
        padded = list(row) + [None] * (width - len(row))
        body.append(padded[:width])
    return columns, body



# ---------------------------------------------------------------------------
# 口径自动推断：新表没有业务规则时，按列名和取值猜一套可用的默认口径
# ---------------------------------------------------------------------------

STATUS_HINTS = ("状态", "status", "订单状态")
DATE_HINTS = ("日期", "date", "时间", "time")
ID_HINTS = ("订单号", "order_id", "订单id", "单号")
CANCEL_WORDS = ("已取消", "取消", "cancelled", "canceled", "作废")
PENDING_WORDS = ("待付款", "未付款", "待支付", "pending", "unpaid")
SHIP_WORDS = ("运费", "shipping", "freight")
DISCOUNT_WORDS = ("优惠", "折扣", "discount")
PAID_WORDS = ("实付", "pay_amount", "paid_amount", "应付")


def _pick(columns: list[str], hints) -> str | None:
    for hint in hints:
        for col in columns:
            if hint.lower() in col.lower():
                return col
    return None


MONEY_WORDS = ("金额", "费", "收入", "销售额", "价格", "单价", "价", "额",
                "amount", "price", "revenue", "total", "gmv", "fee", "charge")
MONEY_EXCLUDE = ("优惠", "折扣", "discount", "运费", "shipping", "服务费", "service",
                 "退款", "refund", "实付", "paid", "税额", "税率", "tax_amount",
                 "tax_rate", "成本", "cost")
ID_EXTRA = ("编号", "id", "序号")


def _numeric_columns(conn, table: str, columns: list[dict]) -> list[str]:
    return [c["name"] for c in columns if c["type"] in ("INTEGER", "REAL")]


def _date_like_columns(conn, table: str, names: list[str], sample: int = 50) -> list[str]:
    """按取值（而不是列名）判定哪些列是日期列：归一化成功率 >= 80%。"""
    from .cleaner import normalize_date
    out = []
    for col in names:
        try:
            values = [str(r[0]) for r in conn.execute(
                f'SELECT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL LIMIT ?',
                (sample,)).fetchall()]
        except sqlite3.Error:
            continue
        if not values:
            continue
        ok = sum(1 for v in values if normalize_date(v) is not None)
        if ok / len(values) >= 0.8:
            out.append(col)
    return out


def _choose_revenue(names: list[str], numeric: list[str], total):
    """营收列选择的唯一入口：导入(infer_rules)与确认卡片(build_draft)共用。

    优先级：酒店类取房费（毛额）> 有实付取实付（净额）> 毛额 > 单数值列兜底。
    返回 (revenue_column, basis, 需要额外排除的列)。
    """
    paid = next((c for c in names if any(k in c.lower() for k in PAID_WORDS)), "")
    candidates = [c for c in numeric
                  if any(w in c.lower() for w in MONEY_WORDS)
                  and not any(w in c.lower() for w in MONEY_EXCLUDE)
                  and not any(w in c.lower() for w in ("实付", "paid"))]
    # 毛额只从「金额类」列里选；单价是单位价格，不能当营收
    amount_like = [c for c in candidates if "金额" in c or "amount" in c.lower()] or candidates
    gross = next((c for c in amount_like if any(k in c for k in ("商品", "房费", "原价"))), "")
    if not gross:
        gross = next((c for c in amount_like
                      if not any(k in c.lower() for k in ("单价", "价格", "price"))), "")
    if not gross and amount_like:
        gross = amount_like[0]
    is_hotel = any(any(hint in name for hint in HOTEL_HINTS) for name in names)
    hotel_gross = next((c for c in names if "房费" in c), "")

    if is_hotel and hotel_gross:
        return hotel_gross, "gross_hotel", [paid] if paid and paid != hotel_gross else []
    if paid:
        return paid, "net", [gross] if gross and gross != paid else []
    if gross:
        return gross, "gross", []
    if len(numeric) == 1:
        return numeric[0], "fallback", []
    return "", "", []


def infer_rules(conn, table: str, columns: list[dict]):
    """根据列名和取值推断默认口径；返回 (rules, checks, metrics)。

    金额列的选择顺序：名字像金额、且不是优惠/折扣/运费/服务费/实付，
    在这些候选里取**总额最大**的一列当销售额——通常就是主营收入。
    """
    names = [c["name"] for c in columns]
    rules: list[str] = []

    # --- 状态列与要排除的值 ---
    status_col = _pick(names, STATUS_HINTS)
    values: list[str] = []
    if status_col:
        try:
            values = [str(r[0]) for r in conn.execute(
                f'SELECT DISTINCT "{status_col}" FROM "{table}" LIMIT 30').fetchall() if r[0] is not None]
        except sqlite3.Error:
            values = []

    excluded = []
    if any(any(w in v for w in CANCEL_WORDS) for v in values):
        excluded.append("已取消")
    if any(any(w in v for w in PENDING_WORDS) for v in values):
        excluded.append("待付款")
    status_filter = ""
    if status_col and excluded:
        quoted = ", ".join(f"'{v}'" for v in excluded)
        status_filter = f"{status_col} NOT IN ({quoted})"
        rules.append(f"销售类统计排除状态为 {quoted} 的记录（自动推断，可修改）。")

    # --- 金额列：与确认卡片共用同一套优先级 ---
    numeric = _numeric_columns(conn, table, columns)

    def _total(col: str):
        try:
            return conn.execute(f'SELECT COALESCE(SUM("{col}"), 0) FROM "{table}"').fetchone()[0] or 0
        except sqlite3.Error:
            return 0

    base_amount, _basis, _extra = _choose_revenue(names, numeric, _total)
    if not base_amount:
        base_amount = None

    shipping = next((c for c in names if any(k in c.lower() for k in SHIP_WORDS)), None)
    discount = next((c for c in names if any(k in c.lower() for k in DISCOUNT_WORDS)), None)
    paid = next((c for c in names if any(k in c.lower() for k in PAID_WORDS)), None)
    service = next((c for c in names if "服务费" in c or "service" in c.lower()), None)
    date_col = _pick(names, DATE_HINTS)
    id_col = _pick(names, ID_HINTS) or _pick(names, ID_EXTRA)

    if base_amount:
        rules.append(f"销售额 / 收入 = SUM({base_amount})（自动推断，可在确认卡片里修改）。")
        for other in [paid, shipping, discount, service]:
            if other and other != base_amount:
                reason = ("含运费/优惠/税，口径不同" if other == paid
                          else "只是其中一项费用" if other in (shipping, service)
                          else "是优惠金额，不是收入")
                rules.append(f"{other} 禁止当销售额（{reason}，自动推断）。")
    if id_col:
        rules.append(f"订单数 = COUNT(DISTINCT {id_col})；明细表一行一条，count(*) 会重复计数（自动推断）。")
        if base_amount:
            rules.append(f"客单价 = SUM({base_amount}) * 1.0 / COUNT(DISTINCT {id_col})，"
                         "SQLite 整数相除会截断，必须乘 1.0（自动推断）。")
    if discount and base_amount and discount != base_amount:
        rules.append(f"优惠率 = SUM({discount}) / SUM({base_amount})（自动推断）。")
    if date_col:
        rules.append("时间范围一律左闭右开：>= 起始日 AND < 次日/次月 1 日（自动推断）。"
                     "归期列已归一化为 YYYY-MM-DD；若列里仍有时间戳，过滤时用 date(列) 包裹。")
        rules.append("排名类问题返回全部结果；只有题面写 Top N 才 LIMIT（自动推断）。")

    checks = {}
    if base_amount:
        checks["sales_amount_column"] = base_amount
        checks["forbidden_sales_columns"] = [c for c in (paid, shipping, discount, service)
                                             if c and c != base_amount]
    if status_col:
        checks["status_column"] = status_col
        if status_filter:
            checks["status_filter"] = status_filter
    checks["order_table"] = table

    metrics = []
    if base_amount:
        metrics.append({"name": "销售额", "aliases": ["销售额", "GMV", "营收", "收入", "成交额"],
                        "definition": f"sum({base_amount})" + (f" where {status_filter}" if status_filter else ""),
                        "ambiguous": False, "tables": [table]})
    if base_amount and id_col:
        metrics.append({"name": "客单价", "aliases": ["客单价", "AOV"],
                        "definition": f"sum({base_amount})/count(distinct {id_col})",
                        "ambiguous": False, "tables": [table]})
    if status_col and any("退款" in v for v in values):
        metrics.append({"name": "退款率", "aliases": ["退款率"],
                        "definition": f"sum({base_amount}) where {status_col} 含'退款' / 销售额",
                        "ambiguous": False, "tables": [table]})
    if discount and base_amount and discount != base_amount:
        metrics.append({"name": "优惠率", "aliases": ["优惠率", "折扣率"],
                        "definition": f"sum({discount})/sum({base_amount})",
                        "ambiguous": False, "tables": [table]})
    return rules, checks, metrics


def import_file(path: Path, source: str | None = None, title: str | None = None,
                register: bool = True, table_prefix: str = "",
                auto_clean: bool = True, dedupe: bool = True) -> ImportResult:
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        sheets = _read_csv(path)
    elif suffix in (".xlsx", ".xlsm"):
        sheets = _read_xlsx(path)
    elif suffix == ".xls":
        raise ValueError("不支持旧版 .xls，请在 Excel 里另存为 .xlsx 或 .csv")
    else:
        raise ValueError(f"不支持的文件类型：{suffix}（支持 .csv / .xlsx）")

    # 同一份文件重复上传时，复用已审核的口径，避免出现「同数据、空规则」的副本
    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    existing = _find_by_hash(file_hash) if dedupe else None
    if existing is not None:
        meta = json.loads(Path(existing["metadata"]).read_text(encoding="utf-8"))
        if meta.get("rules"):
            return ImportResult(
                source=existing["key"],
                db_path=ROOT / existing["db"],
                metadata_path=ROOT / existing["metadata"],
                tables=[{"name": name, "rows": _count_rows(ROOT / existing["db"], name),
                         **{k: v for k, v in info.items() if k != "rows"}}
                        for name, info in meta.get("tables", {}).items()],
                rules_count=len(meta["rules"]), reused=True)

    cleaning_reports: list[dict] = []
    times_by_sheet: list[dict] = []
    if auto_clean:
        from .cleaner import clean_sheets
        sheets, reports = clean_sheets(sheets)
        times_by_sheet = [dict(getattr(r, "times", {}) or {}) for r in reports]
        cleaning_reports = [r.to_dict() for r in reports]

    source_id = _safe_name(source or path.stem, "dataset")
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    db_path = IMPORT_DIR / f"{source_id}.db"
    metadata_path = IMPORT_DIR / f"{source_id}-metadata.json"

    if db_path.exists():
        db_path.unlink()

    connection = sqlite3.connect(db_path)
    tables_meta: list[dict] = []
    try:
        for index, (sheet_name, raw_rows) in enumerate(sheets):
            columns, body = _normalize_rows(raw_rows)
            if not columns or not body:
                continue
            table_name = _safe_name(f"{table_prefix}{sheet_name}", f"table{index + 1}")
            types = []
            for col_index in range(len(columns)):
                values = [row[col_index] for row in body[:2000]]
                types.append(_infer(values))

            # 时间戳影子列：清洗时记录了原始的「日期+时分」，另存一列
            stamp_re = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}[ T]\d{1,2}:\d{2}")
            times = times_by_sheet[index] if index < len(times_by_sheet) else {}
            shadow = {columns[c]: f"{columns[c]}_原始时间"
                      for r_map in times.values() for c in r_map
                      if 0 <= c < len(columns)}

            ddl = ", ".join(f'"{c}" {t}' for c, t in zip(columns, types))
            if shadow:
                ddl += ", " + ", ".join(f'"{v}" TEXT' for v in shadow.values())
            connection.execute(f'CREATE TABLE "{table_name}" ({ddl})')
            typed_rows = []
            for row in body[:MAX_ROWS]:
                values = [_coerce(row[i], types[i]) for i in range(len(columns))]
                for name in columns:
                    if name in shadow:
                        col_index = columns.index(name)
                        raw = (times.get(len(typed_rows), {}) or {}).get(col_index)
                        values.append(str(raw) if raw else None)
                typed_rows.append(tuple(values))
            placeholders = ",".join("?" * (len(columns) + len(shadow)))
            connection.executemany(
                f'INSERT INTO "{table_name}" VALUES ({placeholders})', typed_rows)
            if shadow:
                columns = columns + list(shadow.values())
                types = types + ["TEXT"] * len(shadow)
            tables_meta.append({
                "name": table_name,
                "comment": f"由 {path.name} 导入" + (f"（工作表 {sheet_name}）" if len(sheets) > 1 else ""),
                "synonyms": [],
                "shadow_columns": list(shadow.values()),
                "related": [],
                "columns": [{"name": c, "type": t,
                             "comment": ""} for c, t in zip(columns, types)],
                "rows": len(body[:MAX_ROWS]),
            })
        connection.commit()
        connection.execute("ANALYZE")
        connection.commit()
    finally:
        connection.close()

    if not tables_meta:
        raise ValueError("没有解析到任何有效数据（检查首行是否为表头）")

    # 新表没有业务规则时，按列名和取值自动推断一套默认口径（标注「自动推断」）
    rules: list[str] = []
    checks: dict = {}
    metrics: list[dict] = []
    declarations: dict[str, dict] = {}
    rules_by_table: dict[str, list[str]] = {}

    if tables_meta:
        probe = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            # 每张表独立推断：声明按表名隔离，不共用第一张表的结论
            for t_meta in tables_meta:
                table_name = t_meta["name"]
                table_rules, table_checks, table_metrics = infer_rules(
                    probe, table_name, t_meta["columns"])
                draft = build_draft(db_path, table_name)
                declarations[table_name] = {
                    "granularity": draft["granularity"],
                    "grain_key": draft["grain_key"],
                    "status_field": draft["status_column"],
                    "status_values": draft["status_values"],
                    "time_field": draft["time_field"],
                    "revenue_column": draft["revenue_column"],
                    "excluded_revenue_columns": draft["excluded_revenue_columns"],
                }
                rules_by_table[table_name] = table_rules
                rules.extend(f"[{table_name}] {r}" if len(tables_meta) > 1 else r
                             for r in table_rules)
                metrics.extend({**m, "tables": [table_name]} for m in table_metrics)
                if not checks:
                    checks = table_checks          # 自检配置以主表为准
                elif table_checks.get("sales_amount_column"):
                    checks.setdefault("extra_tables", {})[table_name] = table_checks
        finally:
            probe.close()

    # 空值按角色处理：金额补 0、状态标「未知」；负数保留（冲销/退款行不删）
    if auto_clean:
        fix = sqlite3.connect(db_path)
        try:
            for t_meta in tables_meta:
                for col in t_meta["columns"]:
                    name, ctype = col["name"], (col.get("type") or "")
                    low = name.lower()
                    quoted = name.replace('"', '""')
                    if ctype in ("INTEGER", "REAL") and any(w in low for w in MONEY_WORDS):
                        fix.execute(f'UPDATE "{t_meta["name"]}" SET "{quoted}" = 0 '
                                    f'WHERE "{quoted}" IS NULL')
                    elif "TEXT" in ctype.upper() and any(w in name for w in ("状态", "status")):
                        fix.execute(f'UPDATE "{t_meta["name"]}" SET "{quoted}" = \'未知\' '
                                    f'WHERE "{quoted}" IS NULL OR TRIM("{quoted}") = \'\'')
            fix.commit()
        finally:
            fix.close()

    payload = {
        "database": title or path.stem,
        "rules": rules,
        "checks": checks,
        "tables": {
            t["name"]: {**{k: v for k, v in t.items() if k != "rows"},
                        **declarations.get(t["name"], {})}
            for t in tables_meta
        },
        "rules_by_table": rules_by_table,
        "metrics": metrics,
        "few_shots": [],
        "source_file_hash": file_hash,
    }
    metadata_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if register:
        _register(source_id, title or path.stem, db_path, metadata_path)

    return ImportResult(source=source_id, db_path=db_path,
                        metadata_path=metadata_path, tables=tables_meta,
                        rules_count=len(payload["rules"]), cleaning=cleaning_reports)




# ---------------------------------------------------------------------------
# 口径确认：生成草稿、应用用户确认结果
# ---------------------------------------------------------------------------

QUANTITY_HINTS = ("数量", "件数", "间夜", "销量", "qty", "quantity", "nights")
# 酒店/住宿类信号：这类业务里「房费」才是营收，实付含服务费与优惠，不能默认当营收
HOTEL_HINTS = ("房费", "间夜", "入住日期", "离店", "房型", "酒店", "客源", "预订编号")
DIMENSION_HINTS = ("城市", "省份", "门店", "渠道", "类目", "品类", "会员", "房型", "客源",
                   "支付方式", "销售员", "酒店", "站点", "会员等级", "商品类目")


def build_draft(db_path: Path, table: str) -> dict:
    """扫描列名与取值，生成可编辑的「草稿口径」。"""
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        info = [(r[1], r[2]) for r in conn.execute(f'PRAGMA table_info("{table}")')]
        names = [n for n, _ in info]
        rows = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]

        numeric, text_cols = [], []
        for name, ctype in info:
            if (ctype or "").upper() in ("INTEGER", "REAL", "NUMERIC"):
                numeric.append(name)
            else:
                text_cols.append(name)

        def total(col):
            try:
                return conn.execute(f'SELECT COALESCE(SUM("{col}"),0) FROM "{table}"').fetchone()[0] or 0
            except sqlite3.Error:
                return 0

        from .fields import lookup as _lookup

        fallback_reason = ""
        amounts = []
        for col in numeric:
            low = col.lower()
            if any(w in low for w in MONEY_WORDS) and not any(w in low for w in MONEY_EXCLUDE):
                amounts.append({"name": col, "total": round(float(total(col)), 2)})
        # 词典是「兜底」：只在列名推断不出候选时，才复用人工绑定过的同名列。
        # 这样不会让词典覆盖掉本来就很明确的列名。
        dict_revenue = next((c for c in names if _lookup(c) == "revenue"), "")
        dict_status = next((c for c in names if _lookup(c) == "status"), "")
        dict_time = next((c for c in names if _lookup(c) == "time"), "")
        dict_grain = next((c for c in names if _lookup(c) == "grain"), "")

        amounts.sort(key=lambda x: -x["total"])
        revenue = amounts[0]["name"] if amounts else ""

        # 选列规则：
        #   1) 表里有运费/服务费 → 一律取毛额（即使同时有折扣，也不能自动改取实付）
        #   2) 没有运费/服务费、但有折扣 → 取实付
        #   3) 其余情况取总额最大的金额列
        has_fee = any(any(w in c.lower() for w in ("运费", "服务费", "shipping", "service"))
                      for c in names)
        gross = next((a["name"] for a in amounts
                      if not any(w in a["name"] for w in ("实付", "paid"))), "")
        paid = next((c for c in names if any(w in c.lower() for w in ("实付", "pay_amount", "paid_amount"))), "")
        has_discount = any(any(w in c.lower() for w in DISCOUNT_WORDS) for c in names)
        excluded_pool = [c for c in names
                         if any(w in c.lower() for w in MONEY_EXCLUDE) and c in numeric]

        # 按业务语义优先级选营收列（不看总额大小）：
        #   1) 实付/支付/净额 → 首选
        #   2) 房费/商品金额等毛额 → 只有在没有净额列时才用
        #   3) 全表只有一个数值列 → 兜底
        from .semantics import net_evidence

        # 与导入路径共用同一套优先级（酒店→房费；有实付→实付；否则毛额；单列兜底）
        revenue, revenue_basis, _extra_excluded = _choose_revenue(names, numeric, total)

        # 证据打分：分数足够高时以打分为准（词面+类型+分布+恒等式）
        scored: dict = {}
        try:
            from .fieldscore import score_columns
            scored = score_columns(conn, table, [{"name": n, "type": tp} for n, tp in info])
            top = scored["revenue"][0] if scored.get("revenue") else None
            if top and top.score >= 12 and top.name in numeric:
                revenue = top.name
                revenue_basis = "scored"
                others = [c.name for c, s in scored["revenue"][1:]
                          if s >= 5 and c.name in numeric and c.name != revenue]
                excluded_pool = sorted(set(excluded_pool + others))
        except Exception:
            scored = {}
        if _extra_excluded:
            excluded_pool = sorted(set(excluded_pool + _extra_excluded))
        excluded_pool = [c for c in excluded_pool if c != revenue]
        # 兜底：任何情况下营收列都不允许出现在「不计入营收」里
        excluded_pool = [c for c in excluded_pool if c != revenue]

        # 含税/不含税并存：保留两个候选，默认选不含税（B2B 营收惯例），毛额进排除
        tax_pairs = [c for c in names if "不含税" in c and "金额" in c]
        tax_incl = [c for c in names if "含税" in c and "金额" in c and "不含税" not in c]
        if tax_pairs and tax_incl:
            if revenue in tax_incl:
                revenue_basis = "net"
                excluded_pool = sorted(set(excluded_pool + [revenue]))
                revenue = tax_pairs[0]
            if revenue in tax_pairs:
                # 默认不含税：含税金额与其单价都进排除（含税金额作为备选口径）
                extra = tax_incl + [c for c in names
                                    if "含税" in c and "单价" in c and c not in tax_incl]
                excluded_pool = sorted(set(excluded_pool + extra))
            excluded_pool = [c for c in excluded_pool if c != revenue]

        if revenue_basis == "fallback" and revenue:
            amounts = [{"name": revenue, "total": round(float(total(revenue)), 2)}]
            fallback_reason = "single_numeric"


        quantities = [c for c in numeric if any(w in c.lower() for w in QUANTITY_HINTS)]

        # 状态枚举推断（只是默认值，用户在卡片里可随意改）
        # 计入销售：仅白名单里的终态；排除：待* / 取消 / 退款 / 未到店 / 缺货 / 作废 / 关闭
        # 单列：不再自动分配，留给用户手动归类
        scored_status = (scored.get("status") or [None])[0] if scored else None
        status_col = (scored_status[0].name if scored_status and scored_status[1] >= 5
                      else (_pick(names, STATUS_HINTS) or dict_status or ""))
        scored_date = (scored.get("dates") or [None])[0] if scored else None
        if scored_date and scored_date[1] >= 6:
            date_cols = [scored_date[0].name] + [c for c in date_cols if c != scored_date[0].name]
        scored_key = (scored.get("keys") or [None])[0] if scored else None
        if scored_key and scored_key[1] >= 5:
            id_col = scored_key[0].name

        if not amounts and dict_revenue:
            revenue = dict_revenue
        status_map = {"计入销售": [], "排除": [], "单列": []}
        if status_col:
            values = [str(r[0]) for r in conn.execute(
                f'SELECT DISTINCT "{status_col}" FROM "{table}" LIMIT 50').fetchall() if r[0] is not None]
            bucket_map = {}
            if scored_status and scored_status[1] >= 5:
                for bucket, vals in (scored_status[2] or {}).items():
                    for v in vals:
                        bucket_map[v] = bucket
            for value in values:
                bucket = bucket_map.get(value)
                if bucket == "done":
                    status_map["计入销售"].append(value)
                elif bucket in ("cancelled", "pending"):
                    status_map["排除"].append(value)
                elif bucket == "refunded":
                    status_map["单列"].append(value)
                else:
                    status_map[_classify_status(value)].append(value)

        hint_dates = [c for c in names if any(w in c.lower() for w in DATE_HINTS)]
        value_dates = _date_like_columns(conn, table, [c for c in names if c not in hint_dates])
        date_cols = hint_dates + value_dates
        if dict_time and dict_time not in date_cols:
            date_cols.insert(0, dict_time)
        dimensions = [c for c in text_cols
                      if any(w in c for w in DIMENSION_HINTS)
                      or 0 < conn.execute(
                          f'SELECT COUNT(DISTINCT "{c}") FROM "{table}"').fetchone()[0] <= 50]

        grain_key = _pick(names, ID_HINTS) or _pick(names, ID_EXTRA) or dict_grain or ""
        # 粒度判定：行数 / 去重键数 > 1.2 视为明细表（一单多行），否则按订单表处理。
        # 用 1.2 而不是 1.0，是为了容忍少量重复行带来的噪声。
        granularity = "order"
        if grain_key:
            distinct = conn.execute(f'SELECT COUNT(DISTINCT "{grain_key}") FROM "{table}"').fetchone()[0]
            if distinct and rows > distinct * 1.2:
                granularity = "item"

        # 最终一致性：营收列绝不能出现在排除列表（无论走哪条推断分支）
        excluded_pool = [c for c in excluded_pool if c != revenue]

        # 多口径提示（不强制清空营收列，避免误伤有明确净额口径的表）
        conflict = ""
        money_candidates = _revenue_alternatives(names, numeric, total)
        strong = [a for a in money_candidates
                  if a.get("kind") in ("毛额", "净额")
                  and not any(k in a["name"] for k in ("单价", "价格", "price"))]
        if len(strong) >= 2:
            conflict = ("检测到多个金额口径（" + " / ".join(a["name"] for a in strong[:3])
                        + "），已在结果中并列展示，可在卡片或结果页切换")

        def _known_status(value: str) -> bool:
            """已知状态：正向白名单、负向词、退款类都算，只有真正陌生的才提示。"""
            if any(w in value for w in REVENUE_STATUS_WHITELIST):
                return True
            if any(w in value for w in REVENUE_STATUS_EXCLUDE):
                return True
            if any(w in value for w in REVENUE_STATUS_SEPARATE):
                return True
            if value.startswith(("待", "未")):
                return True
            return False

        unknown_status = [v for v in status_map["计入销售"] + status_map["排除"]
                          if not _known_status(v)]
        if unknown_status:
            status_note = f"未识别的状态：{'、'.join(unknown_status[:5])}，已默认计入销售，请确认"
        else:
            status_note = ""

        evidence = (net_evidence(conn, table,
                                 [{"name": n, "type": tp} for n, tp in info], revenue)
                    if revenue_basis == "net" and revenue else "")
        identity_note = ""
        if revenue and not evidence:
            identity_note = "未发现金额勾稽关系，已按列名与金额大小推断"

        return {
            "table": table, "rows": rows,
            "amount_candidates": amounts,
            "revenue_column": revenue,
            "excluded_revenue_columns": excluded_pool,
            "quantity_columns": quantities,
            "status_column": status_col,
            "status_values": status_map,
            "time_candidates": date_cols,
            "time_field": _guess_time_field(date_cols),
            "dimension_columns": dimensions[:8],
            "numeric_columns": numeric,
            "columns": names,
            "revenue_alternatives": _revenue_alternatives(names, numeric, total),
            "revenue_basis": revenue_basis,
            "revenue_evidence": evidence,
            "identity_note": identity_note,
            "ambiguous_revenue": bool(paid and gross and paid != gross),
            "low_confidence": bool(conflict),
            "confidence_note": conflict,
            "status_note": status_note,
            "revenue_conflict": money_candidates,
            "manual_mode": not amounts,
            "fallback": fallback_reason,
            "granularity": granularity,
            "grain_key": grain_key,
            "grain_candidates": [c for c in names if c in (grain_key,) or any(
                w in c.lower() for w in ("id", "号", "编号"))],
        }
    finally:
        conn.close()


# 计入销售的终态白名单：只有明确"已完成动作"的状态才算收入
REVENUE_STATUS_WHITELIST = ("已支付", "已发货", "已签收", "已入住", "已完成",
                            "已成交", "已核销", "已履约")
# 退款单：金额仍计入销售额，但要单独统计退款率
REVENUE_STATUS_SEPARATE = ("已退款",)
# 默认排除：待* 开头，以及这些明确的负向/未完成状态
REVENUE_STATUS_EXCLUDE = ("已取消", "已关闭", "关闭", "作废", "未到店", "缺货",
                          "已退货", "退货")


def _classify_status(value: str) -> str:
    """状态默认分类：计入销售 / 排除 / 单列（单列默认只有「已退款」）。

    注意：「已X」不等于成交——只有白名单里的终态才算计入销售；
    已退款归入单列（金额计入销售额，但退款率单独统计）。
    """
    if any(word in value for word in REVENUE_STATUS_SEPARATE):
        return "单列"
    if any(word in value for word in REVENUE_STATUS_WHITELIST):
        return "计入销售"
    if value.startswith("待") or any(word in value for word in REVENUE_STATUS_EXCLUDE):
        return "排除"
    # 未识别的状态默认计入销售（宁可多算，也不要静默丢掉有效订单），并在卡片里提示确认
    return "计入销售"


def _revenue_alternatives(names: list[str], numeric: list[str], total) -> list[dict]:
    """列出所有金额类候选（含被排除的运费/优惠/实付），供用户判断该选哪个。"""
    out = []
    for col in numeric:
        low = col.lower()
        if not any(w in low for w in MONEY_WORDS):
            continue
        out.append({"name": col, "total": round(float(total(col)), 2),
                    "kind": "净额" if any(w in low for w in ("实付", "paid")) else
                            ("费用" if any(w in low for w in ("运费", "服务费", "shipping", "service"))
                             else ("折扣" if any(w in low for w in MONEY_EXCLUDE) else "毛额"))})
    out.sort(key=lambda x: -x["total"])
    return out


def _guess_time_field(candidates: list[str]) -> str:
    for hint in ("入住日期", "下单日期", "预订日期", "支付日期", "日期"):
        for col in candidates:
            if col == hint:
                return col
    for hint in ("入住", "下单", "预订"):
        for col in candidates:
            if hint in col:
                return col
    return candidates[0] if candidates else ""


def rules_from_fields(table: str, fields: dict) -> tuple[list[str], dict, list[dict]]:
    """根据用户确认的字段生成规则/自检/指标（不带「自动推断」字样）。"""
    rules: list[str] = []
    revenue = fields.get("revenue_column") or ""
    excluded = [c for c in fields.get("excluded_revenue_columns") or [] if c != revenue]
    status_col = fields.get("status_column") or ""
    status = fields.get("status_values") or {}
    included = list(status.get("计入销售") or [])
    excluded_status = list(status.get("排除") or [])
    separate = list(status.get("单列") or [])
    time_field = fields.get("time_field") or ""
    grain_key = fields.get("grain_key") or ""
    granularity = fields.get("granularity") or "order"

    tax_incl = [revenue] if ("含税" in revenue and "不含税" not in revenue) else []
    if "不含税" in revenue:
        tax_incl = [c for c in excluded if "含税" in c and "金额" in c and "不含税" not in c]
    tax_alt = [c for c in excluded if "不含税" in c and "金额" in c]
    if "不含税" in revenue:
        tax_alt = [revenue]

    if revenue:
        rules.append(f"销售额 / 营收 = SUM({revenue})。")
        for col in excluded:
            if col in tax_alt:
                continue                      # 税基列不是"不计入"，另给规则
            rules.append(f"{col} 不计入销售额（不在营收口径内）。")
    if tax_incl and tax_alt and tax_incl[0] != tax_alt[0]:
        rules.append(f"含税与不含税并存（{tax_incl[0]} / {tax_alt[0]}）：问题说「不含税」"
                     f"就用 {tax_alt[0]}，说「含税」就用 {tax_incl[0]}，未说明时默认不含税。")
    counted = included + separate          # 单列（如已退款）金额仍计入销售额，只是单独统计
    if status_col:
        parts = []
        if counted:
            parts.append(f"计入销售：{'、'.join(counted)}")
        if excluded_status:
            parts.append(f"排除：{'、'.join(excluded_status)}")
        if separate:
            parts.append(f"单独统计退款率：{'、'.join(separate)}")
        rules.append(f"状态列是 {status_col}；" + "；".join(parts) + "。")
        if counted:
            values = ", ".join(f"'{v}'" for v in counted)   # SQL 里必须是英文逗号
            rules.append(
                f"销售额必须写成 WHERE {status_col} IN ({values})；"
                f"禁止只写 NOT IN ('已取消') 这类排除式条件。")
    if grain_key:
        rules.append(f"订单数 = COUNT(DISTINCT {grain_key})。")
        if revenue:
            rules.append(f"客单价 = SUM({revenue}) * 1.0 / COUNT(DISTINCT {grain_key})"
                         "（SQLite 整数相除会截断，必须乘 1.0）。")
    if time_field:
        rules.append(f"归期字段是 {time_field}；时间范围一律左闭右开："
                     ">= 起始日 AND < 次日/次月 1 日。"
                     "日期已归一化为 YYYY-MM-DD；若该列含时间戳，过滤时用 date(列) 包裹。")
    rules.append("所有汇总/计数/件数类指标沿用销售额的状态过滤。")
    rules.append("问「多少条明细 / 多少行 / 条数」时用 COUNT(*) 统计整表（不含空行与合计行），"
                 "不套用状态过滤；问「多少单 / 订单数」时用 COUNT(DISTINCT 去重键) 并沿用状态过滤。")
    if excluded_status:
        quoted = "、".join(f"'{v}'" for v in excluded_status[:3])
        rules.append(f"问题明确提到某个排除状态（如 {quoted}）时，必须 WHERE 状态 = '该状态'，"
                     "不要套用销售额的状态过滤。")
    rules.append("排名类问题返回全部结果；只有题面写 Top N 才 LIMIT。")

    checks = {"order_table": table}
    if revenue:
        checks["sales_amount_column"] = revenue
        # 税基列（不含税金额）是另一套口径，不算"禁用列"
        checks["forbidden_sales_columns"] = [c for c in excluded if c not in tax_alt]
    if status_col:
        checks["status_column"] = status_col
        checks["status_included"] = counted
        checks["status_excluded"] = excluded_status
        if counted:
            checks["status_filter"] = f"{status_col} IN ({', '.join(repr(v) for v in counted)})"
        elif excluded_status:
            checks["status_filter"] = f"{status_col} NOT IN ({', '.join(repr(v) for v in excluded_status)})"

    metrics = []
    if revenue:
        cond = ""
        if status_col and counted:
            cond = f" where {status_col} in ({', '.join(repr(v) for v in counted)})"
        metrics.append({"name": "销售额", "aliases": ["销售额", "GMV", "营收", "收入", "成交额"],
                        "definition": f"sum({revenue}){cond}", "ambiguous": False, "tables": [table]})
    if revenue and grain_key:
        metrics.append({"name": "客单价", "aliases": ["客单价", "AOV"],
                        "definition": f"sum({revenue})/count(distinct {grain_key})",
                        "ambiguous": False, "tables": [table]})
    return rules, checks, metrics


def apply_draft(metadata_path: Path, fields: dict) -> dict:
    """把用户确认的口径写回 metadata.json，并重建规则/自检/指标。"""
    metadata_path = Path(metadata_path)
    revenue = fields.get("revenue_column") or ""
    excluded = [c for c in (fields.get("excluded_revenue_columns") or []) if c]
    if revenue and revenue in excluded:
        raise ValueError(f"营收列「{revenue}」不能同时出现在「不计入营收」列表里")
    meta = json.loads(metadata_path.read_text(encoding="utf-8"))
    table = fields["table"]
    target = meta["tables"][table]
    # 列名校验：模板/前端传来的列名必须真实存在，否则整条丢弃（防止把模板写进别的表）
    valid_columns = {c.get("name") for c in (target.get("columns") or [])}
    dropped: list[str] = []
    if valid_columns:
        for key in ("revenue_column", "status_column", "time_field", "grain_key"):
            value = fields.get(key)
            if value and value not in valid_columns:
                dropped.append(f"{key}={value}")
                fields = {k: v for k, v in fields.items() if k != key}
        excluded_in = fields.get("excluded_revenue_columns")
        if excluded_in:
            kept = [c for c in excluded_in if c in valid_columns]
            if len(kept) != len(excluded_in):
                dropped.append("excluded=" + ",".join(c for c in excluded_in if c not in valid_columns))
            fields = {**fields, "excluded_revenue_columns": kept}
        # 状态列被丢弃时，状态枚举也不能写进去
        if any(d.startswith("status_column=") for d in dropped):
            fields = {k: v for k, v in fields.items() if k != "status_values"}

    # 缺省字段沿用原值：只更新调用方明确给出的项，避免部分更新把声明清空
    merged = {
        "table": table,
        "granularity": fields.get("granularity", target.get("granularity", "order")),
        "grain_key": fields.get("grain_key", target.get("grain_key", "")),
        "status_column": fields.get("status_column", target.get("status_field", "")),
        "status_values": fields.get("status_values", target.get("status_values", {})),
        "time_field": fields.get("time_field", target.get("time_field", "")),
        "revenue_column": fields.get("revenue_column", target.get("revenue_column", "")),
        "excluded_revenue_columns": fields.get(
            "excluded_revenue_columns", target.get("excluded_revenue_columns", [])),
    }
    target.update({
        "granularity": merged["granularity"],
        "grain_key": merged["grain_key"],
        "status_field": merged["status_column"],
        "status_values": merged["status_values"],
        "time_field": merged["time_field"],
        "revenue_column": merged["revenue_column"],
        "excluded_revenue_columns": merged["excluded_revenue_columns"],
    })

    rules, checks, metrics = rules_from_fields(table, merged)
    # 人工规则保护 + 多表隔离：按表保存自动规则，只替换当前这张表的，别的不动。
    by_table = dict(meta.get("rules_by_table") or {})
    by_table[table] = rules
    meta["rules_by_table"] = by_table

    multi = len(meta.get("tables", {})) > 1
    generated = [f"[{name}] {r}" if multi else r
                 for name, rules_list in by_table.items() for r in rules_list]
    old_generated = set(meta.get("rules_generated") or [])
    manual = [r for r in meta.get("rules", [])
              if "（自动推断" not in r and r not in generated
              and r not in old_generated and r not in rules]
    meta["rules"] = generated + manual
    meta["rules_generated"] = generated

    # 指标只保留当前表的部分，其它表的指标保留
    others = [m for m in (meta.get("metrics") or [])
              if table not in (m.get("tables") or [])]
    meta["metrics"] = others + metrics
    meta["checks"] = {**meta.get("checks", {}), **checks}
    meta["metrics"] = metrics
    meta["confirmed"] = True
    metadata_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        from .fields import remember_fields
        remember_fields(fields)          # 人工绑定写进词典，下次同名列自动复用
    except Exception:
        pass
    return {"rules": rules, "checks": checks, "metrics": metrics, "dropped": dropped}


def _count_rows(db_path: Path, table: str) -> int:
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def _find_by_hash(file_hash: str) -> dict | None:
    """在已注册的数据源里找同一份文件（内容哈希相同）。"""
    registry_path = ROOT / "datasources.json"
    if not registry_path.exists():
        return None
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    for key, entry in registry.items():
        meta_path = ROOT / entry.get("metadata", "")
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if meta.get("source_file_hash") == file_hash:
            return {"key": key, **entry}
    return None


def _register(source: str, label: str, db_path: Path, metadata_path: Path) -> None:
    registry_path = ROOT / "datasources.json"
    registry: dict = {}
    if registry_path.exists():
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            registry = {}
    registry[source] = {
        "label": label,
        "db": db_path.relative_to(ROOT).as_posix(),
        "metadata": metadata_path.relative_to(ROOT).as_posix(),
    }
    registry_path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
