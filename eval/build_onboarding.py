# -*- coding: utf-8 -*-
"""生成「新表接入」评测集：10 张带不同脏数据的表 + 标准答案。

覆盖：标题行、合计行、货币符号、百分比、合并单元格、列名不规范、
无状态列、明细粒度、英文列名、多 sheet、空行。

用法：python eval/build_onboarding.py
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

OUT = Path(__file__).resolve().parent / "onboard"
OUT.mkdir(parents=True, exist_ok=True)

CT = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet{n}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>'''
RELS = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>'''


def _col(index: int) -> str:
    name, index = "", index + 1
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def _sheet_xml(rows: list[list]) -> str:
    body = []
    for r_index, row in enumerate(rows, 1):
        cells = []
        for c_index, value in enumerate(row):
            ref = f"{_col(c_index)}{r_index}"
            if value is None or value == "":
                continue
            if isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            else:
                text = (str(value).replace("&", "&amp;").replace("<", "&lt;")
                        .replace(">", "&gt;"))
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>')
        body.append(f'<row r="{r_index}">' + "".join(cells) + "</row>")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(body)}</sheetData></worksheet>')


def write_xlsx(path: Path, sheets: list[tuple[str, list[list]]]) -> None:
    n = len(sheets)
    wb_sheets = "".join(
        f'<sheet name="{name}" sheetId="{i+1}" r:id="rId{i+1}"/>'
        for i, (name, _) in enumerate(sheets))
    wb = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          f'<sheets>{wb_sheets}</sheets></workbook>')
    wb_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               + "".join(
                   f'<Relationship Id="rId{i+1}" Type="http://schemas.openxmlformats.org/'
                   f'officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i+1}.xml"/>'
                   for i in range(n))
               + "</Relationships>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CT.format(n=1))
        zf.writestr("_rels/.rels", RELS)
        zf.writestr("xl/workbook.xml", wb)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        for i, (_, rows) in enumerate(sheets, 1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", _sheet_xml(rows))


def write_csv(path: Path, rows: list[list]) -> None:
    lines = []
    for row in rows:
        cells = []
        for value in row:
            text = "" if value is None else str(value)
            cells.append(f'"{text}"' if "," in text else text)
        lines.append(",".join(cells))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


CASES: list[dict] = []


def add(case_id: str, filename: str, sheets: list[tuple[str, list[list]]],
        kind: str, fields: dict, questions: list[dict], note: str,
        extra: dict | None = None) -> None:
    path = OUT / filename
    if kind == "xlsx":
        write_xlsx(path, sheets)
    else:
        write_csv(path, sheets[0][1])
    CASES.append({"id": case_id, "file": filename, "table": sheets[0][0],
                  "fields": fields, "questions": questions, "note": note,
                  **(extra or {})})


# T01 标题行 + 合计行
add("T01", "t01_title_total.xlsx", [("销售", [
    ["华东区门店销售明细"],
    ["订单日期", "门店", "金额"],
    ["2026-01-05", "甲店", 100],
    ["2026-01-06", "乙店", 200],
    ["2026-02-01", "甲店", 300],
    ["合计", "", 600],
])], "xlsx",
    {"revenue_column": "金额", "status_column": "", "time_field": "订单日期",
     "granularity": "order", "grain_key": ""},
    [{"q": "销售额合计是多少？", "expect": [[600]]},
     {"q": "各门店的销售额分别是多少？", "expect": [["甲店", 400], ["乙店", 200]]}],
    "标题行 + 合计行")

# T02 货币符号 + 千分位
add("T02", "t02_currency.csv", [("销售", [
    ["订单号", "日期", "门店", "金额"],
    ["A1", "2026-01-02", "甲店", "¥1,234.50"],
    ["A2", "2026-01-03", "乙店", "¥2,000.00"],
    ["A3", "2026-01-04", "甲店", "¥765.50"],
])], "csv",
    {"revenue_column": "金额", "status_column": "", "time_field": "日期",
     "granularity": "order", "grain_key": "订单号"},
    [{"q": "销售额合计是多少？", "expect": [[4000]]}],
    "货币符号与千分位")

# T03 百分比
add("T03", "t03_percent.csv", [("销售", [
    ["订单号", "日期", "商品", "原价", "折扣率"],
    ["B1", "2026-02-01", "T恤", 200, "12.5%"],
    ["B2", "2026-02-02", "外套", 300, "20%"],
])], "csv",
    {"revenue_column": "原价", "status_column": "", "time_field": "日期",
     "granularity": "order", "grain_key": "订单号"},
    [{"q": "原价合计是多少？", "expect": [[500]]}],
    "百分比字符串")

# T04 合并单元格（同门店只写一次）
add("T04", "t04_merged.xlsx", [("销售", [
    ["订单号", "日期", "门店", "金额"],
    ["C1", "2026-03-01", "甲店", 100],
    ["C2", "2026-03-02", "", 150],
    ["C3", "2026-03-03", "乙店", 200],
])], "xlsx",
    {"revenue_column": "金额", "status_column": "", "time_field": "日期",
     "granularity": "order", "grain_key": "订单号"},
    [{"q": "各门店的销售额分别是多少？",
      "expect": [["甲店", 250], ["乙店", 200]]}],
    "合并单元格（门店列留空）")

# T05 列名不规范（需手动绑定）
add("T05", "t05_bad_names.csv", [("数据", [
    ["单号", "日期", "数值", "标记"],
    ["D1", "2026-04-01", 100, "Y"],
    ["D2", "2026-04-02", 200, "Y"],
    ["D3", "2026-04-03", 300, "N"],
])], "csv",
    {"revenue_column": "数值", "status_column": "标记",
     "status_values": {"计入销售": ["Y"], "排除": ["N"], "单列": []},
     "time_field": "日期", "granularity": "order", "grain_key": "单号"},
    [{"q": "有效记录的销售额合计是多少？", "expect": [[300]]}],
    "列名不规范，需手动绑定")

# T06 无状态列
add("T06", "t06_no_status.csv", [("订单", [
    ["订单号", "日期", "金额"],
    ["E1", "2026-05-01", 120],
    ["E2", "2026-05-02", 180],
])], "csv",
    {"revenue_column": "金额", "status_column": "", "time_field": "日期",
     "granularity": "order", "grain_key": "订单号"},
    [{"q": "销售额合计是多少？", "expect": [[300]]},
     {"q": "客单价是多少？", "expect": [[150]]}],
    "无状态列")

# T07 明细粒度（一单多行）
add("T07", "t07_item_grain.xlsx", [("明细", [
    ["订单号", "日期", "商品", "数量", "金额", "状态"],
    ["F1", "2026-06-01", "T恤", 2, 200, "已完成"],
    ["F1", "2026-06-01", "裤子", 1, 300, "已完成"],
    ["F2", "2026-06-02", "外套", 1, 500, "已完成"],
])], "xlsx",
    {"revenue_column": "金额", "status_column": "状态",
     "status_values": {"计入销售": ["已完成"], "排除": [], "单列": []},
     "time_field": "日期", "granularity": "item", "grain_key": "订单号"},
    [{"q": "订单数是多少？", "expect": [[2]]},
     {"q": "客单价是多少？", "expect": [[500]]}],
    "一单多行，订单数需去重")

# T08 英文列名
add("T08", "t08_english.csv", [("sales", [
    ["order_id", "order_date", "amount", "status"],
    ["G1", "2026-07-01", 100, "paid"],
    ["G2", "2026-07-02", 200, "paid"],
    ["G3", "2026-07-03", 300, "cancelled"],
])], "csv",
    {"revenue_column": "amount", "status_column": "status",
     "status_values": {"计入销售": ["paid"], "排除": ["cancelled"], "单列": []},
     "time_field": "order_date", "granularity": "order", "grain_key": "order_id"},
    [{"q": "总销售额是多少？", "expect": [[300]]}],
    "英文列名 + 英文状态")

# T09 多 sheet
add("T09", "t09_multi_sheet.xlsx", [
    ("销售", [["订单号", "日期", "金额"], ["H1", "2026-08-01", 400], ["H2", "2026-08-02", 600]]),
    ("退货", [["订单号", "日期", "退货金额"], ["H1", "2026-08-05", 50]]),
], "xlsx",
    {"revenue_column": "金额", "status_column": "", "time_field": "日期",
     "granularity": "order", "grain_key": "订单号"},
    [{"q": "销售额合计是多少？", "expect": [[1000]]}],
    "多 sheet")

# T10 空行
add("T10", "t10_blank_rows.csv", [("销售", [
    ["订单号", "日期", "金额"],
    ["I1", "2026-09-01", 100],
    ["", "", ""],
    ["I2", "2026-09-02", 200],
    ["", "", ""],
    ["I3", "2026-09-03", 300],
])], "csv",
    {"revenue_column": "金额", "status_column": "", "time_field": "日期",
     "granularity": "order", "grain_key": "订单号"},
    [{"q": "销售额合计是多少？", "expect": [[600]]}],
    "中间夹杂空行")


# T11 非标准日期格式（2026/1/2、2026.1.15、2026年2月3日）
add("T11", "t11_date_formats.xlsx", [("销售", [
    ["订单号", "销售日期", "门店", "实付金额", "订单状态"],
    ["J1", "2026/1/2", "甲店", "¥1,000.00", "已完成"],
    ["J2", "2026.1.15", "乙店", "¥2,000.00", "已完成"],
    ["J3", "2026年2月3日", "甲店", "¥500.00", "已退款"],
    ["J4", "2026/2/20", "乙店", "¥1,500.00", "已取消"],
])], "xlsx",
    {"revenue_column": "实付金额", "status_column": "订单状态",
     "status_values": {"计入销售": ["已完成"], "排除": ["已取消"], "单列": ["已退款"]},
     "time_field": "销售日期", "granularity": "order", "grain_key": "订单号"},
    [{"q": "销售额合计是多少？", "expect": [[3500]]},
     {"q": "2026 年 1 月的销售额是多少？", "expect": [[3000]]},
     {"q": "各门店的销售额分别是多少？", "expect": [["甲店", 1500], ["乙店", 2000]]}],
    "非标准日期（2026/1/2 等）")


# T12 含税/不含税 + 套错模板（验证模板不会污染口径）
_t12_rows = [
    ["单据编号", "开票日期", "客户名称", "数量(件)", "含税单价(元)",
     "不含税金额(元)", "税额(元)", "含税金额(元)", "订单状态"],
    ["B1", "2026-01-05", "甲公司", 10, 100, 1000, 130, 1130, "已开票"],
    ["B2", "2026-02-10", "乙公司", 5, 200, 1000, 130, 1130, "已开票"],
    ["B3", "2026-03-15", "丙公司", 2, 300, 600, 78, 678, "已收款"],
    ["B4", "2026-04-01", "丁公司", 3, 100, 300, 39, 339, "已退货"],
    ["B5", "2026-05-01", "戊公司", 4, 100, 400, 52, 452, "已作废"],
]
add("T12", "t12_tax_template.xlsx", [("销售明细", _t12_rows)], "xlsx",
    {"revenue_column": "含税金额(元)", "status_column": "订单状态",
     "status_values": {"计入销售": ["已开票", "已收款"], "排除": ["已退货", "已作废"], "单列": []},
     "time_field": "开票日期", "granularity": "item", "grain_key": "单据编号"},
    [{"q": "2026 年上半年不含税销售额是多少？", "expect": [[2600]]},
     {"q": "2026 年上半年含税销售额是多少？", "expect": [[2938]]}],
    "含税/不含税 + 套错模板",
    {"wrong_template": "跨境电商订单（标准）"})

EXPECTED_COLUMNS = {
    "T01": ["订单日期", "门店", "金额"],
    "T02": ["订单号", "日期", "门店", "金额"],
    "T03": ["订单号", "日期", "商品", "原价", "折扣率"],
    "T04": ["订单号", "日期", "门店", "金额"],
    "T05": ["单号", "日期", "数值", "标记"],
    "T06": ["订单号", "日期", "金额"],
    "T07": ["订单号", "日期", "商品", "数量", "金额", "状态"],
    "T08": ["order_id", "order_date", "amount", "status"],
    "T09": ["订单号", "日期", "金额"],
    "T10": ["订单号", "日期", "金额"],
    "T11": ["订单号", "销售日期", "门店", "实付金额", "订单状态"],
    "T12": ["单据编号", "开票日期", "客户名称", "数量(件)", "含税单价(元)",
            "不含税金额(元)", "税额(元)", "含税金额(元)", "订单状态"],
}
for case in CASES:
    case["columns"] = EXPECTED_COLUMNS[case["id"]]

(OUT / "cases.json").write_text(json.dumps(CASES, ensure_ascii=False, indent=2),
                                encoding="utf-8")
print(f"生成 {len(CASES)} 张表 → {OUT}")
for case in CASES:
    print(f"  {case['id']} {case['file']:<26} {case['note']}")
