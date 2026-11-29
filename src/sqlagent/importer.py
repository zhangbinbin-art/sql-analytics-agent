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


MONEY_WORDS = ("金额", "费", "收入", "销售额", "价格", "单价", "amount", "price", "revenue", "total", "gmv")
MONEY_EXCLUDE = ("优惠", "折扣", "discount", "运费", "shipping", "服务费", "service",
                 "退款", "refund", "实付", "paid", "税", "tax", "成本", "cost")
ID_EXTRA = ("编号", "id", "序号")


def _numeric_columns(conn, table: str, columns: list[dict]) -> list[str]:
    return [c["name"] for c in columns if c["type"] in ("INTEGER", "REAL")]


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

    # --- 金额列：排除干扰列后，取总额最大的 ---
    numeric = _numeric_columns(conn, table, columns)
    candidates = [c for c in numeric
                  if any(w in c.lower() for w in MONEY_WORDS)
                  and not any(w in c.lower() for w in MONEY_EXCLUDE)]
    totals = {}
    for col in candidates:
        try:
            totals[col] = conn.execute(f'SELECT COALESCE(SUM("{col}"), 0) FROM "{table}"').fetchone()[0] or 0
        except sqlite3.Error:
            totals[col] = 0
    base_amount = max(totals, key=totals.get) if totals else (candidates[0] if candidates else None)

    shipping = next((c for c in names if any(k in c.lower() for k in SHIP_WORDS)), None)
    discount = next((c for c in names if any(k in c.lower() for k in DISCOUNT_WORDS)), None)
    paid = next((c for c in names if any(k in c.lower() for k in PAID_WORDS)), None)
    service = next((c for c in names if "服务费" in c or "service" in c.lower()), None)
    date_col = _pick(names, DATE_HINTS)
    id_col = _pick(names, ID_HINTS) or _pick(names, ID_EXTRA)

    if base_amount:
        rules.append(f"销售额 / 收入 = SUM({base_amount})（自动推断：金额类列里总额最大的一列）。")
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
        rules.append("时间范围一律左闭右开：>= 起始日 AND < 次日/次月 1 日（自动推断）。")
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
                register: bool = True, table_prefix: str = "") -> ImportResult:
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
    existing = _find_by_hash(file_hash)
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

            ddl = ", ".join(f'"{c}" {t}' for c, t in zip(columns, types))
            connection.execute(f'CREATE TABLE "{table_name}" ({ddl})')
            typed_rows = [tuple(_coerce(row[i], types[i]) for i in range(len(columns)))
                          for row in body[:MAX_ROWS]]
            connection.executemany(
                f'INSERT INTO "{table_name}" VALUES ({",".join("?" * len(columns))})',
                typed_rows)
            tables_meta.append({
                "name": table_name,
                "comment": f"由 {path.name} 导入" + (f"（工作表 {sheet_name}）" if len(sheets) > 1 else ""),
                "synonyms": [],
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
    if tables_meta:
        probe = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            rules, checks, metrics = infer_rules(probe, tables_meta[0]["name"],
                                                 tables_meta[0]["columns"])
        finally:
            probe.close()

    payload = {
        "database": title or path.stem,
        "rules": rules,
        "checks": checks,
        "tables": {t["name"]: {k: v for k, v in t.items() if k != "rows"}
                   for t in tables_meta},
        "metrics": metrics,
        "few_shots": [],
        "source_file_hash": file_hash,
    }
    metadata_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if register:
        _register(source_id, title or path.stem, db_path, metadata_path)

    return ImportResult(source=source_id, db_path=db_path,
                        metadata_path=metadata_path, tables=tables_meta,
                        rules_count=len(payload["rules"]))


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
