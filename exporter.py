"""
票小账 MCP Server — 台账导出（可自定义列/别名/格式）
=======================================================
把已抽取字段（或 verify_ledger 校验后的结果）导出为 CSV / XLSX / JSON。

与旧版的区别:
    - fields 参数自定义导出哪些列、什么顺序（默认 7 字段）
    - field_aliases 自定义列名映射（中文/英文/自由文本）
    - format 参数直接决定格式（或由 output_path 后缀自动推断）
    - include_verification 开关（核验状态 + 异常清单两列）
    - 额外返回 Python dict 供 server 层透传
"""

import csv
import json
import os
import re
from pathlib import Path


# 默认配置：7 字段 + 中文列名
DEFAULT_FIELDS = [
    "invoice_number", "issue_date", "total_amount", "tax_amount",
    "seller_name", "seller_tax_id", "buyer_name",
]

DEFAULT_ALIASES = {
    "invoice_number": "发票号码",
    "issue_date": "开票日期",
    "total_amount": "价税合计",
    "tax_amount": "税额",
    "seller_name": "销方名称",
    "seller_tax_id": "销方税号",
    "buyer_name": "购方名称",
}


# ────────────── 派生列（报销归类 / 进项抵扣 / 对账）──────────────
DERIVED_ORDER = ["invoice_type", "expense_category", "tax_rate", "deduction_hint", "reconcile_key"]

DERIVED_ALIASES = {
    "invoice_type": "发票类型",
    "expense_category": "费用类别",
    "tax_rate": "税率档",
    "deduction_hint": "抵扣建议",
    "reconcile_key": "对账键",
}

# 销方关键词 → 费用类别（顺序即优先级）
_EXPENSE_RULES = [
    (("出租", "客运", "旅客", "航空", "机票", "铁路", "火车", "地铁", "公交", "出行", "打车", "交通", "运输"), "交通"),
    (("餐饮", "饭店", "餐厅", "美食", "火锅", "咖啡", "茶", "小吃", "食品"), "餐饮"),
    (("酒店", "宾馆", "住宿", "旅馆", "民宿"), "住宿"),
    (("加油", "石化", "石油", "燃气", "煤气", "充电"), "车辆/能源"),
    (("办公", "文具", "印刷", "科技", "信息", "软件", "技术服务"), "办公/服务"),
    (("贸易", "商贸", "销售", "材料", "设备", "制造", "实业"), "货物采购"),
]

_STD_TAX_RATES = (1, 3, 5, 6, 9, 10, 11, 13, 16, 17)  # 含 2018 年前的历史档位(17/16/11/10)


def _expense_category(seller: str) -> str:
    s = seller or ""
    for kws, cat in _EXPENSE_RULES:
        if any(k in s for k in kws):
            return cat
    return "其他"


def _invoice_type(inv: dict) -> str:
    seller = str(inv.get("seller_name") or "")
    # 旅客运输优先：打车/客运票即便标为普票也可按票面计算抵扣
    if any(k in seller for k in ("出租", "客运", "旅客", "航空", "铁路", "运输")):
        return "旅客运输票"
    num = str(inv.get("invoice_number") or "").strip()
    model_type = str(inv.get("invoice_type") or "").strip()
    # 20 位号必为全电(数电)发票：把模型给的专/普升级成数电版
    if re.fullmatch(r"\d{20}", num):
        if model_type == "专用发票":
            return "数电专票"
        if model_type == "普通发票":
            return "数电普票"
        return model_type or "数电发票"
    # 优先用抽取层读标题判出的类型
    if model_type:
        return model_type
    # 兜底启发式
    if re.fullmatch(r"\d{8}", num):
        return "电子/纸质发票"
    return "其他票据"


def _tax_rate(inv: dict) -> str:
    total = _to_float(inv.get("total_amount"))
    tax = _to_float(inv.get("tax_amount"))
    if tax is None:
        return ""
    if tax == 0:
        return "0%（免税/不征税）"
    if total is None:
        return ""
    net = total - tax
    if net <= 0:
        return ""
    r = tax / net * 100
    nearest = min(_STD_TAX_RATES, key=lambda s: abs(r - s))
    if abs(r - nearest) <= 1.0:
        return f"{nearest}%"
    return f"≈{r:.1f}%"


def _deduction_hint(inv: dict, invoice_type: str) -> str:
    seller = str(inv.get("seller_name") or "")
    tax = _to_float(inv.get("tax_amount"))
    # 旅客运输：按票面税额计算抵扣，与专/普无关
    if invoice_type == "旅客运输票" or any(
        k in seller for k in ("出租", "客运", "旅客", "航空", "铁路", "运输")
    ):
        return "可计算抵扣（旅客运输）"
    if invoice_type in ("专用发票", "数电专票"):
        return "可抵扣（专用发票）"
    if invoice_type in ("普通发票", "数电普票"):
        return "不可抵扣（普通发票）"
    if tax is None or tax == 0:
        return "不可抵扣（免税/无税额）"
    # 未识别出专/普时的兜底（图片/扫描件只能人工确认）
    return "需确认专/普票（图片/扫描件需人工确认）"


def _reconcile_key(inv: dict) -> str:
    seller = str(inv.get("seller_name") or "").strip()
    total = inv.get("total_amount")
    total_s = "" if total is None else str(total).strip()
    date = str(inv.get("issue_date") or "").strip()
    return f"{seller}|{total_s}|{date}"


def derive_columns(inv: dict) -> dict:
    """从票头字段确定性派生：发票类型/费用类别/税率档/抵扣建议/对账键。"""
    itype = _invoice_type(inv)
    return {
        "invoice_type": itype,
        "expense_category": _expense_category(str(inv.get("seller_name") or "")),
        "tax_rate": _tax_rate(inv),
        "deduction_hint": _deduction_hint(inv, itype),
        "reconcile_key": _reconcile_key(inv),
    }


def export_ledger(
    invoices,
    output_path: str | None = None,
    format: str | None = None,
    fields: list[str] | None = None,
    field_aliases: dict[str, str] | None = None,
    include_verification: bool = True,
    include_derived: bool = True,
) -> dict:
    """
    导出一张或多张票据。

    参数:
        invoices: dict 或 list[dict]，每张票据的字段
        output_path: 输出路径。
            - 给了 → 写文件；后缀决定格式（.csv / .xlsx / .json）
            - 没给 → 返回 Python dict（含行列数据），不写文件
        format: 强制格式覆盖 output_path 后缀（csv / xlsx / json）
        fields: 自定义导出列顺序。如 ["invoice_number", "total_amount"]
            默认 DEFAULT_FIELDS（7 字段）
        field_aliases: 自定义列名映射。如 {"invoice_number": "Invoice #"}
            默认 DEFAULT_ALIASES（中文）
        include_verification: 是否附加核验状态 + 异常清单列
        include_derived: 是否附加派生列（发票类型/费用类别/税率档/抵扣建议/对账键）

    返回:
        dict，统一格式:
            {"path": "/tmp/xxx.csv", "format": "csv", "n_rows": 5,
             "headers": [...], "rows": [[...], ...]}
        其中 path 为 None 表示未写文件（仅返回数据）

    格式依赖:
        CSV / JSON: 标准库，零依赖
        XLSX: openpyxl（未装自动降级 CSV）
    """
    if isinstance(invoices, dict):
        invoices = [invoices]

    # 解析列配置
    export_fields = fields or DEFAULT_FIELDS
    aliases = field_aliases or DEFAULT_ALIASES
    headers = [aliases.get(f, f) for f in export_fields]
    if include_derived:
        headers += [DERIVED_ALIASES[k] for k in DERIVED_ORDER]

    # 核验列
    invoice_pass = None
    if include_verification and invoices:
        import verify  # noqa
        ledger = verify.verify_ledger(invoices)
        invoice_pass = {}
        for g in ledger["checks"]:
            idx = g.get("invoice_index")
            if idx is None:
                continue
            invoice_pass[idx] = all(c["pass"] for c in g["checks"])
        headers.append("核验状态")
        headers.append("异常清单")

    # 构造行（派生列在基础列之后、核验列之前）
    derived_list = [derive_columns(inv) for inv in invoices] if include_derived else []
    rows = []
    for i, inv in enumerate(invoices):
        row = ["" if inv.get(f) is None else str(inv.get(f)) for f in export_fields]
        if include_derived:
            row += [str(derived_list[i][k]) for k in DERIVED_ORDER]
        if include_verification:
            ok = invoice_pass.get(i, True) if invoice_pass else True
            row.append("✓ 通过" if ok else "✗ 未通过")
            anomalies = _collect_anomalies(inv, export_fields, aliases)
            row.append("; ".join(anomalies) if anomalies else "")
        rows.append(row)

    # 决定格式
    fmt = format
    if fmt is None and output_path:
        ext = Path(output_path).suffix.lower().lstrip(".")
        fmt = {"csv": "csv", "xlsx": "xlsx", "json": "json"}.get(ext, "csv")
    fmt = fmt or "csv"

    # 写文件
    out_path = output_path
    if out_path:
        if fmt == "json":
            json_invoices = []
            for i, inv in enumerate(invoices):
                d = dict(inv)
                if include_derived:
                    d.update(derived_list[i])
                json_invoices.append(d)
            out_path = _write_json(out_path, headers, rows, json_invoices)
        elif fmt == "xlsx":
            out_path = _write_xlsx(out_path, headers, rows, include_verification)
        else:  # csv
            out_path = _write_csv(out_path, headers, rows)

    return {
        "path": out_path,
        "format": fmt,
        "n_rows": len(rows),
        "headers": headers,
        "rows": rows,
    }


# ────────────── 各格式写入 ──────────────
def _write_csv(path, headers, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)
    return path


def _write_json(path, headers, rows, invoices):
    """JSON 格式：保留原始字段 + 附加核验列。"""
    # 把核验列合并回原始 dict
    enriched = []
    for i, inv in enumerate(invoices):
        d = dict(inv)
        # 核验列在 rows[i] 末尾两列（如果有）
        row = rows[i]
        if len(row) > len(inv):
            d["_verify_status"] = row[-2]
            d["_verify_anomalies"] = row[-1]
        enriched.append(d)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(enriched, f, ensure_ascii=False, indent=2)
    return path


def _write_xlsx(path, headers, rows, include_verification):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        # 降级 CSV
        csv_path = os.path.splitext(path)[0] + ".csv"
        return _write_csv(csv_path, headers, rows)

    wb = Workbook()
    ws = wb.active
    ws.title = "台账"

    ws.append(headers)
    for h in ws[1]:
        h.font = Font(bold=True)
        h.fill = PatternFill("solid", fgColor="E5E5E5")
        h.alignment = Alignment(horizontal="center")

    for i, row in enumerate(rows, 2):
        ws.append(row)
        if include_verification and len(row) >= 2:
            status_val = row[-2]
            col = len(row) - 1  # 核验状态列（倒数第二）
            cell = ws.cell(row=i, column=col)
            if "通过" in str(status_val):
                cell.font = Font(color="006100")
                cell.fill = PatternFill("solid", fgColor="C6EFCE")
            else:
                cell.font = Font(color="9C0006")
                cell.fill = PatternFill("solid", fgColor="FFC7CE")

    for col in ws.columns:
        max_len = max(len(str(c.value or "")) for c in col)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 2, 40)

    wb.save(path)
    return path


# ────────────── 内部辅助 ──────────────
def _collect_anomalies(inv, export_fields, aliases):
    anomalies = []
    for f in export_fields:
        if inv.get(f) is None:
            anomalies.append(f"{aliases.get(f,f)}缺失")
    d = inv.get("issue_date")
    if d and not _looks_like_date(d):
        anomalies.append("日期格式异常")
    total = _to_float(inv.get("total_amount"))
    tax = _to_float(inv.get("tax_amount"))
    if total is not None and tax is not None and tax >= 0 and total >= 0:
        if not (0 <= tax <= total + 0.01):
            anomalies.append(f"税额{tax}超过价税合计{total}")
    return anomalies


def _looks_like_date(s):
    import re
    return bool(re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", str(s).strip()))


def _to_float(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",","").replace("￥","").replace("¥","").rstrip("元"))
    except Exception:
        return None
