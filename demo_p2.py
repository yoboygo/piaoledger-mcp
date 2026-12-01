#!/usr/bin/env python3
"""
票小账 P2 —— 闭环演示 piaoledger-demo
======================================
用工具集跑通单票全链路：extract → ask_missing → verify。

两个场景:
  1) 正常完整电子发票（全链路 PASS，verify_ledger 全绿）
  2) 故意缺项的票据（决策层识别 buyer_name 缺失，生成追问）

用法:
  python demo_p2.py [path/to/invoice.png]
默认跑 samples/ 里的一张真实电子发票。
"""

import json
import sys
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 保留原始工作目录（samples_dir 等绝对路径基于脚本位置）
_script_dir = Path(__file__).resolve().parent
os.chdir(str(_script_dir))

from tools import extract_fields, ask_missing, verify_ledger


# —— ANSI 颜色 ——
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
BOLD = "\033[1m"
RESET = "\033[0m"


def print_header(title: str):
    print(f"\n{BOLD}{CYAN}{'━' * 68}")
    print(f"  {title}")
    print(f"{'━' * 68}{RESET}")


def print_step(n: int, label: str):
    print(f"\n{BOLD}{CYAN}Step {n}：{label}{RESET}")


def print_fields(fields: dict):
    for k, v in fields.items():
        print(f"    {k:<16} {BOLD}{v if v is not None else RED+'null'}{RESET}")


def run_demo(image_path: str | None, label: str, fields: dict | None = None) -> bool:
    print_header(f"场景：{label}")

    # ── Step 1: extract_fields ──
    if fields is None:
        print(f"输入图片：{image_path}")
        print_step(1, "extract_fields —— 从图片抽取 7 个字段")
        fields = extract_fields(image_path)
        if "_error" in fields:
            print(f"  {RED}抽取失败：{fields['_error']}{RESET}")
            return False
    else:
        print("输入：构造的完整字段（未找到样本图片，本场景跳过 OCR 抽取）")
        print_step(1, "extract_fields —— 跳过（用构造字段替代 OCR 输出）")

    print_fields(fields)

    # ── Step 2: ask_missing ──
    print_step(2, "ask_missing —— 决策层判断缺项 + 选择下一步")
    missing = ask_missing(fields)
    summary = missing["summary"]
    decision = missing["per_invoice"][0]["decision"]

    action = decision["action"]
    action_label = f"{GREEN}verify（字段齐全，进入台账核验）{RESET}" if action == "verify" else f"{YELLOW}ask_missing（有缺项，需追问）{RESET}"
    print(f"  决策层: action = {action_label}")
    print(f"  missing_fields = {decision['missing_fields']}")

    if action == "ask_missing" and decision.get("question"):
        print(f"  {YELLOW}追问 → {decision['question']}{RESET}")

    # ── Step 3: verify_ledger ──
    print_step(3, "verify_ledger —— 确定性台账核验（不调 LLM）")
    ledger = verify_ledger(fields)

    if ledger["pass"]:
        n_rules = sum(len(g["checks"]) for g in ledger["checks"])
        print(f"  {GREEN}✅ 台账核验通过{RESET}  {n_rules} 条硬规则全绿")
    else:
        print(f"  {RED}❌ 台账核验未通过{RESET}")

    n_passed = ledger["stats"]["n_passed"]
    n_failed = ledger["stats"]["n_failed"]
    for group in ledger["checks"]:
        for c in group["checks"]:
            mark = f"{GREEN}✓{RESET}" if c["pass"] else f"{RED}✗{RESET}"
            print(f"    {mark} {c['rule']:<28} {c['detail']}")

    if ledger["warnings"]:
        print(f"\n  {YELLOW}⚠️ warnings:{RESET}")
        for w in ledger["warnings"]:
            print(f"    - {w}")

    return ledger["pass"]


CONSTRUCTED_COMPLETE = {
    "invoice_number": "92304430",
    "issue_date": "2023-03-13",
    "total_amount": "41.50",
    "tax_amount": "0.41",
    "seller_name": "北京永恒之家餐饮管理有限公司",
    "seller_tax_id": "92110105L79091613B",
    "buyer_name": "北京恒天智信科技有限公司",
}


def run_bonus() -> bool:
    """场景 2: 故意缺项（模拟用户只拍到发票一半），验证追问链路。"""
    print_header("场景 BONUS：缺项追问演示")
    print("（手动构造缺项票据，验证决策层能否识别并生成追问）")

    broken = {
        "invoice_number": "71987364",
        "issue_date": "2023-02-10",
        "total_amount": "179.00",
        "tax_amount": None,          # 税额为空（免税票属正常，不阻断核验）
        "seller_name": "川成元（北京）餐饮管理有限公司",
        "seller_tax_id": "91110228MA01A5RLXY",
        # buyer_name 完全缺失
    }

    print_step("Bonus-1", "ask_missing —— 检测到 buyer_name 缺失")
    missing = ask_missing(broken)
    decision = missing["per_invoice"][0]["decision"]
    print(f"  missing_fields = {RED}{decision['missing_fields']}{RESET}")
    print(f"  action = {YELLOW}{decision['action']}{RESET}")
    if decision.get("question"):
        print(f"  {YELLOW}→ 追问: {decision['question']}{RESET}")

    print_step("Bonus-2", "verify_ledger —— 台账核验直接报错")
    ledger = verify_ledger(broken)
    for group in ledger["checks"]:
        for c in group["checks"]:
            if not c["pass"]:
                print(f"  {RED}✗{RESET} {c['rule']}: {c['detail']}")

    return decision["action"] == "ask_missing" and not ledger["pass"]


def main():
    samples_dir = _script_dir / "samples"

    print(BOLD + "票小账 P2 闭环演示 (piaoledger-demo)" + RESET)
    print("=" * 68)
    print("工具链: extract_fields → ask_missing → verify_ledger")
    print("核心纪律: 模型负责理解与抽取，代码负责判定与算术")

    # 场景 1: 正常电子发票（样本不随仓库分发，找不到就退化为构造字段）
    default_img = samples_dir / "餐饮_41.50元_2023.03.13_北京永恒之家餐饮管理有限公司_011002300111_92304430.pdf.png"
    img = sys.argv[1] if len(sys.argv) > 1 else str(default_img)
    if os.path.exists(img):
        ok_a = run_demo(img, "正常完整电子发票 —— 全链路 PASS")
    else:
        print_header("场景：正常完整电子发票 —— 全链路 PASS")
        print(f"  {YELLOW}未找到样本图片：{img}{RESET}")
        print(f"  传入任意票据路径可跑含 OCR 的完整链路：{BOLD}python demo_p2.py /path/to/发票.png{RESET}")
        print("  本次改用构造的完整字段演示「决策 → 核验」：")
        ok_a = run_demo(None, "构造完整票据 —— 决策 + 核验（不含 OCR）", fields=CONSTRUCTED_COMPLETE)

    ok_b = run_bonus()

    # 总结（按实测结果给出，不预设通过）
    print("\n" + "=" * 68)
    print(BOLD + ("Demo 总结：两条链都跑通" if ok_a and ok_b else "Demo 总结：有场景未通过") + RESET)
    for ok, line in (
        (ok_a, "完整票据 → extract → ask_missing(verify) → verify_ledger"),
        (ok_b, "缺项票据 → extract → ask_missing(ask)  → 追问用户补填"),
    ):
        mark = f"{GREEN}✅{RESET}" if ok else f"{RED}❌{RESET}"
        print(f"  {mark} {line}")
    print("=" * 68)


if __name__ == "__main__":
    main()
