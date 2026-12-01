"""
票小账 MCP Server — 后处理归一化
================================
抽取层可能输出非预期字符串（如税额栏是 "***"、buyer_name 是 "无"），
这些在 P0 基线里已经观察到可稳定复现。用确定性规则归一化，避免污染下游。
"""

import re


# 免税符号：***、※、免税、不征税（允许任意空白组合）
_TAX_NULL_PATTERN = re.compile(r"^[*※\s免税不征税]+$")

# 通用哨兵：模型偶尔把 null 输出成字符串（"null"/"None"/"-"/"无"），一律视为缺失
_SENTINELS = {"null", "none", "nil", "n/a", "na", "nan", "-", "—", "——", "无", "未知"}


def _is_sentinel(v) -> bool:
    return isinstance(v, str) and v.strip().lower() in _SENTINELS


def _normalize_invoice_type(v):
    """把票面标题型别归一成少量规范值：专用发票/普通发票/数电专票/数电普票/旅客运输票/其他票据。"""
    if not isinstance(v, str) or _is_sentinel(v):
        return None
    s = v.strip().replace(" ", "")
    if not s:
        return None
    if any(k in s for k in ("出租", "机打", "行程", "旅客", "运输")):
        return "旅客运输票"
    special = ("专" in s) and ("普通" not in s)
    general = ("普" in s) and ("专" not in s)
    digital = any(k in s for k in ("数电", "全电", "电子"))
    if special and digital:
        return "数电专票"
    if general and digital:
        return "数电普票"
    if special:
        return "专用发票"
    if general:
        return "普通发票"
    if "其他" in s:
        return "其他票据"
    return None


def normalize_fields(raw: dict) -> dict:
    """对 OCR 原始输出做确定性归一化。"""
    if not isinstance(raw, dict):
        return raw

    out = dict(raw)

    # 0) 通用哨兵 → None。修复字符串 "null" 泄漏：否则 verify 会把 "null" 当成已填而误判通过，
    #    导出时也会把字面量 "null" 写进台账。
    for k, v in list(out.items()):
        if _is_sentinel(v):
            out[k] = None

    # 0.1) invoice_type：把票面标题型别归一成规范值
    if "invoice_type" in out:
        out["invoice_type"] = _normalize_invoice_type(out.get("invoice_type"))

    # 1) tax_amount: 免税符号 / "0.00" 字符串 → 按需处理
    v = out.get("tax_amount")
    if isinstance(v, str) and _TAX_NULL_PATTERN.match(v.strip()):
        out["tax_amount"] = None

    # 2) buyer_name / seller_name / seller_tax_id: 空串 → None（"无" 已由哨兵处理）
    for k in ("seller_name", "seller_tax_id", "buyer_name"):
        v = out.get(k)
        if isinstance(v, str) and v.strip() == "":
            out[k] = None

    # 4) issue_date: 模型常输出非标准格式，统一归一成 YYYY-MM-DD
    v = out.get("issue_date")
    if isinstance(v, str):
        out["issue_date"] = _normalize_date(v)

    return out


# —— 日期归一化：把各种非标准日期格式统一成 YYYY-MM-DD ——
_DATE_PATTERNS = [
    # "2023年03月13日" / "2023 年 03 月 13 日" / "2023/03/13" / "2023-03-13" / "2023.03.13"
    re.compile(r"(\d{4})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})\s*日?"),
]


def _normalize_date(s: str) -> str:
    s = s.strip()
    for p in _DATE_PATTERNS:
        m = p.match(s)
        if m:
            y, mo, d = m.groups()
            return f"{y}-{int(mo):02d}-{int(d):02d}"
    # 已经是 YYYY-MM-DD 格式的直接返回
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}"
    return s  # 归不了原样返回，verify 层会判格式错
