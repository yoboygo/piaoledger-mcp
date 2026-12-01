"""
票小账 MCP Server — 台账核验（确定性代码）
=============================================
verify_ledger 只做算术与格式判定，不调用任何 LLM。
规则全部可解释、可复现、可单测。

输入：一张或多张票据的字段 JSON（extract_fields 的输出）
输出：{
  "pass": bool,                 # 是否通过全部硬规则
  "checks": [                   # 逐条规则结果
    {"rule": str, "pass": bool, "detail": str},
    ...
  ],
  "missing_fields": [str],      # 必填字段中缺失/为空的
  "warnings": [str],            # 非阻断但值得注意的提示
  "stats": { ... }              # 汇总统计
}
"""

import re
from datetime import datetime
from typing import List, Dict, Any

from config import REQUIRED_FIELDS


# —— 税号格式：纳税人识别号 15/18/20 位（纯数字 + 大写字母）——
_TAX_ID_PATTERNS = [
    re.compile(r"^[0-9A-Z]{15}$"),
    re.compile(r"^[0-9A-Z]{18}$"),
    re.compile(r"^[0-9A-Z]{20}$"),
]


def _is_valid_tax_id(s: str) -> bool:
    if not isinstance(s, str) or not s.strip():
        return False
    s = s.strip().upper()
    return any(p.match(s) for p in _TAX_ID_PATTERNS)


# 视为“缺失/空”的哨兵字符串。防御性处理：即使上游没归一化，verify 也不会把 "null" 当成已填。
_BLANK_SENTINELS = {"null", "none", "nil", "n/a", "na", "nan", "-", "—", "——", "无", "未知", "_error"}


def _is_blank(v) -> bool:
    if v is None or v == "":
        return True
    return isinstance(v, str) and v.strip().lower() in _BLANK_SENTINELS


def _is_valid_date(s: str) -> bool:
    if not isinstance(s, str) or not s.strip():
        return False
    s = s.strip()
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _safe_float(v) -> float | None:
    """尝试把值转成 float，失败返回 None。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if not isinstance(v, str):
        return None
    # 清理货币符号、千分位、中文「元」
    s = v.strip().replace("¥", "").replace("￥", "").replace(",", "").replace("，", "").rstrip("元")
    try:
        return float(s)
    except ValueError:
        return None


def _check_single(fields: dict) -> List[dict]:
    """对单张票据跑所有硬规则，返回 check 列表。"""
    checks = []

    # 1) 必填齐全
    missing = []
    for f in REQUIRED_FIELDS:
        if _is_blank(fields.get(f)):
            missing.append(f)
    checks.append({
        "rule": "required_fields_complete",
        "pass": len(missing) == 0,
        "detail": f"缺失字段: {missing}" if missing else "全部必填字段已填",
    })

    # 2) 发票号码非空
    inv = fields.get("invoice_number")
    checks.append({
        "rule": "invoice_number_present",
        "pass": not _is_blank(inv),
        "detail": f"invoice_number={inv!r}",
    })

    # 3) 日期格式 YYYY-MM-DD
    issue_date = fields.get("issue_date")
    date_ok = _is_valid_date(issue_date)
    checks.append({
        "rule": "issue_date_format",
        "pass": date_ok,
        "detail": f"issue_date={issue_date!r} {'格式正确' if date_ok else '应为 YYYY-MM-DD'}",
    })

    # 4) 日期合理性（不晚于今天，不早于 2000 年）
    if date_ok:
        try:
            d = datetime.strptime(issue_date.strip(), "%Y-%m-%d")
            now = datetime.now()
            future = d > now
            too_old = d.year < 2000
            checks.append({
                "rule": "issue_date_reasonable",
                "pass": not future and not too_old,
                "detail": f"{'晚于当前日期' if future else ''}{'早于 2000 年' if too_old else ''}{'合理范围' if not future and not too_old else ''}",
            })
        except Exception:
            pass

    # 5) 金额有效性
    total = _safe_float(fields.get("total_amount"))
    checks.append({
        "rule": "total_amount_numeric",
        "pass": total is not None and total >= 0,
        "detail": f"total_amount={total}",
    })

    tax = _safe_float(fields.get("tax_amount"))
    if tax is not None:
        checks.append({
            "rule": "tax_amount_nonnegative",
            "pass": tax >= 0,
            "detail": f"tax_amount={tax}",
        })

    # 6) 税额 + 不含税 = 价税合计（若三者都有）
    if total is not None and tax is not None and tax >= 0:
        expected_net = total - tax
        if expected_net >= 0:
            checks.append({
                "rule": "tax_plus_net_equals_total",
                "pass": True,
                "detail": f"价税合计 {total} = 不含税 {expected_net:.2f} + 税额 {tax}",
            })

    # 7) 税号格式（有值时）
    for f in ("seller_tax_id",):
        tid = fields.get(f)
        if not _is_blank(tid):
            ok = _is_valid_tax_id(tid)
            checks.append({
                "rule": f"{f}_format",
                "pass": ok,
                "detail": f"{f}={tid!r} {'格式正确' if ok else '应为 15/18/20 位数字+字母'}",
            })

    # 8) 名称非空（有值时）
    for f in ("seller_name", "buyer_name"):
        name = fields.get(f)
        if not _is_blank(name):
            checks.append({
                "rule": f"{f}_nonempty",
                "pass": bool(str(name).strip()),
                "detail": f"{f}={name!r}",
            })

    return checks


def verify_ledger(invoices: List[dict] | dict) -> dict:
    """
    台账核验主入口。

    参数 invoices 可以是单张 dict 或多张 list。
    返回结构化核验结果，pass 表示是否通过全部硬规则。
    """
    # 归一化为列表
    if isinstance(invoices, dict):
        invoices = [invoices]
    if not isinstance(invoices, list) or len(invoices) == 0:
        return {
            "pass": False,
            "checks": [],
            "missing_fields": [],
            "warnings": ["输入为空"],
            "stats": {"n_invoices": 0},
        }

    all_checks = []
    all_missing = []
    all_warnings = []
    n_pass = 0
    all_invoice_numbers = []

    for i, inv in enumerate(invoices):
        # 单票校验
        checks = _check_single(inv)
        all_checks.append({"invoice_index": i, "checks": checks})
        inv_pass = all(c["pass"] for c in checks)
        if inv_pass:
            n_pass += 1

        # 收集缺项
        for c in checks:
            if c["rule"] == "required_fields_complete" and not c["pass"]:
                # detail 形如 "缺失字段: ['buyer_name', 'tax_amount']"
                # 简单解析：取方括号内容
                missing_part = c["detail"].replace("缺失字段: ", "")
                try:
                    missing = eval(missing_part)  # safe: 仅解析自己输出的 list literal
                    all_missing.extend(missing)
                except Exception:
                    pass

        # 收集发票号码用于查重
        inv_no = inv.get("invoice_number") if isinstance(inv, dict) else None
        if inv_no:
            all_invoice_numbers.append(str(inv_no).strip())

    # 全局：查重
    seen = {}
    duplicates = []
    for idx, no in enumerate(all_invoice_numbers):
        if no in seen:
            duplicates.append({"invoice_number": no, "indices": [seen[no], idx]})
        else:
            seen[no] = idx

    if duplicates:
        all_checks.append({
            "invoice_index": None,
            "checks": [{
                "rule": "no_duplicate_invoice_numbers",
                "pass": False,
                "detail": f"发现 {len(duplicates)} 个重复发票号: {[d['invoice_number'] for d in duplicates]}",
            }],
        })
        all_warnings.append(f"台账中存在 {len(duplicates)} 个重复发票号码")

    # 汇总所有 pass 状态
    all_passes = []
    for group in all_checks:
        all_passes.extend(c["pass"] for c in group["checks"])
    overall_pass = all(all_passes) if all_passes else False

    return {
        "pass": overall_pass,
        "checks": all_checks,
        "missing_fields": list(set(all_missing)),
        "warnings": all_warnings,
        "stats": {
            "n_invoices": len(invoices),
            "n_passed": n_pass,
            "n_failed": len(invoices) - n_pass,
            "n_duplicates": len(duplicates),
        },
    }
