#!/usr/bin/env python3
"""
票小账 P2 —— 分票种评测脚本
============================
两种用法：

1) 全量评测（需要标注）：python eval_p2.py
   跑 samples/ 里的全部样本，对比 ground_truth.json 算分票种 F1。

2) 免标注直跑（任意图片/PDF）：python eval_p2.py --input <文件或目录> [--out 结果.json]
   不要求 ground_truth.json，直接抽取并打印字段；目录会自动扫描 + 三级去重。
   若文件名正好能对上 samples/ground_truth.json，会顺带给出这部分样本的 F1。

输出:
  - 终端打印分组报告 / 逐文件抽取结果
  - samples/eval_report_p2.json：完整分组明细（per-field P/R/F1 + micro-F1 + tp/fp/fn）
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

# tools 与本脚本同目录，直接 import
sys.path.insert(0, str(Path(__file__).resolve().parent))

_script_dir = Path(__file__).resolve().parent
_ORIG_CWD = Path.cwd()          # 用户传相对路径时按调用时的目录解析
os.chdir(str(_script_dir))

from tools import extract_fields, _scan_invoice_files  # noqa: E402


# ────────────── 配置 ──────────────
SAMPLES_DIR = _script_dir / "samples"
GT_FILE = SAMPLES_DIR / "ground_truth.json"
PRED_FILE = SAMPLES_DIR / "predictions_v2.json"  # P2 新跑的预测
REPORT_FILE = SAMPLES_DIR / "eval_report_p2.json"
FIELD_NAMES = [
    "invoice_number", "issue_date", "total_amount",
    "tax_amount", "seller_name", "seller_tax_id", "buyer_name",
]


# ────────────── 样本分类 ──────────────
def classify(name: str, gt: dict) -> str:
    inv = str(gt.get("invoice_number") or "")
    if any(x in name for x in ["高德", "阳光出行", "曹操", "火箭", "飞嘀", "旅程易到"]):
        return "taxi"
    if len(inv.replace("-", "")) >= 20 or ".pdf.png" in name:
        return "e_invoice"
    return "scan"


# ────────────── 字段宽松匹配 ──────────────
def field_match(pred, gt_val) -> bool:
    if pred is None or gt_val is None:
        return pred is None and gt_val is None

    def norm(s):
        s = str(s).strip().replace(" ", "").replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
        s = s.replace("¥", "").replace("￥", "").replace(",", "").replace("，", "").rstrip("元")
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
        if m:
            s = f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}"
        return s

    pn, gn = norm(pred), norm(gt_val)
    if pn == gn:
        return True
    if "." in pn or "." in gn:
        try:
            return round(float(pn), 2) == round(float(gn), 2)
        except ValueError:
            return False
    return False


# ────────────── 单组评测 ──────────────
def score_group(preds: dict, gt: dict, names: list) -> dict:
    tp = fp = fn = 0
    per_field = {}
    for f in FIELD_NAMES:
        ftp = ffp = ffn = 0
        for name in names:
            pv = preds.get(name, {})
            gv = gt.get(name, {})
            p = pv.get(f) if isinstance(pv, dict) else None
            g = gv.get(f) if isinstance(gv, dict) else None
            p_has = p not in (None, "", "_error")
            g_has = g not in (None, "")
            if p_has and g_has and field_match(p, g):
                ftp += 1; tp += 1
            elif p_has and not g_has:
                ffp += 1; fp += 1
            elif not p_has and g_has:
                ffn += 1; fn += 1
            elif p_has and g_has and not field_match(p, g):
                ffp += 1; fp += 1
                ffn += 1; fn += 1
        P = ftp / (ftp + ffp) if (ftp + ffp) else 0.0
        R = ftp / (ftp + ffn) if (ftp + ffn) else 0.0
        F1 = 2 * P * R / (P + R) if (P + R) else 0.0
        per_field[f] = {
            "precision": round(P, 4), "recall": round(R, 4), "f1": round(F1, 4),
            "tp": ftp, "fp": ffp, "fn": ffn,
        }
    mP = tp / (tp + fp) if (tp + fp) else 0.0
    mR = tp / (tp + fn) if (tp + fn) else 0.0
    mF1 = 2 * mP * mR / (mP + mR) if (mP + mR) else 0.0
    return {
        "per_field": per_field,
        "micro_f1": round(mF1, 4),
        "micro_precision": round(mP, 4),
        "micro_recall": round(mR, 4),
        "n_samples": len(names),
        "tp": tp, "fp": fp, "fn": fn,
    }


# ────────────── 免标注直跑（任意图片 / PDF）──────────────
def run_input_mode(target: str, out_path: str | None, recursive: bool = True,
                   gt_path: str | None = None) -> int:
    """对任意文件/目录直跑抽取，不要求标注；有同名标注时顺带给 F1。"""
    path = Path(target).expanduser()
    if not path.is_absolute():
        path = (_ORIG_CWD / path).resolve()

    if not path.exists():
        print(f"路径不存在：{path}")
        return 2

    if path.is_file():
        files, stats = [str(path)], {"scanned_files": 1}
    else:
        files, stats = _scan_invoice_files(str(path), recursive)

    if not files:
        print(f"目录里没有可处理的票据文件（支持 pdf / png / jpg / jpeg / webp / bmp / tiff）：{path}")
        return 2

    skipped = f"（跳过衍生图 {stats.get('skipped_derived', 0)}、重复 {stats.get('skipped_duplicate', 0)}）"
    print(f"共 {len(files)} 个文件待抽取{skipped if 'skipped_duplicate' in stats else ''}\n")

    preds, failures = {}, []
    for i, f in enumerate(files, 1):
        name = os.path.basename(f)
        print(f"  [{i}/{len(files)}] {name}", flush=True)
        result = extract_fields(f)
        if "_error" in result:
            failures.append({"file": name, "path": f, "error": result["_error"]})
            print(f"      ❌ {result['_error']}")
            continue
        preds[name] = result
        cols = " | ".join(
            f"{k}={result.get(k)}"
            for k in ("invoice_number", "issue_date", "total_amount", "tax_amount", "seller_name")
        )
        print(f"      {cols}")

    print(f"\n完成：成功 {len(preds)}，失败 {len(failures)}")

    # 有同名标注才顺带算分，否则明确说明不评分
    gt_file = Path(gt_path).expanduser() if gt_path else GT_FILE
    if not gt_file.is_absolute() and gt_path:
        gt_file = _ORIG_CWD / gt_file
    if gt_file.exists():
        with open(gt_file, encoding="utf-8") as f:
            gt = json.load(f)
        common = sorted(n for n in preds if n in gt)
        if common:
            r = score_group(preds, gt, common)
            print(f"匹配到 {len(common)} 张已标注样本：micro-F1 = {r['micro_f1']:.1%}"
                  f"（P={r['micro_precision']:.1%}, R={r['micro_recall']:.1%}）")
        else:
            print(f"文件名对不上 {gt_file}，跳过 F1 评分。")
    else:
        print(f"未提供标注文件（{gt_file}），跳过 F1 评分（只输出抽取结果）。")

    if out_path:
        out = Path(out_path).expanduser()
        if not out.is_absolute():
            out = _ORIG_CWD / out
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"stats": stats, "predictions": preds, "failures": failures},
                      f, ensure_ascii=False, indent=2)
        print(f"结果已写入 → {out}")

    return 0 if preds else 1


def main():
    parser = argparse.ArgumentParser(description="票小账评测：全量算分 或 免标注直跑")
    parser.add_argument("-i", "--input", help="任意图片/PDF 的文件或目录（免标注直跑，不算分）")
    parser.add_argument("-o", "--out", help="配合 --input：把抽取结果写入该 JSON 路径")
    parser.add_argument("--flat", action="store_true", help="配合 --input：只扫目录第一层，不递归")
    parser.add_argument("--gt", help="配合 --input：指定标注 JSON（默认 samples/ground_truth.json）")
    args = parser.parse_args()

    if args.input:
        return run_input_mode(args.input, args.out, recursive=not args.flat, gt_path=args.gt)

    if not GT_FILE.exists():
        print(f"缺少标注文件：{GT_FILE}")
        print("评测样本不随仓库分发（含企业税号/个人信息）。请自备 samples/ 目录：")
        print("  samples/            # 样本图（png / jpg / pdf 等）")
        print("  samples/ground_truth.json   # {文件名: {字段: 真值}}")
        print("聚合指标已随仓库提供（eval_report_p2.json），不重跑也能核对结论。")
        print("只想用自己的票试试？免标注直跑：python eval_p2.py --input /path/to/票据目录")
        return
    gt = json.load(open(GT_FILE, encoding="utf-8"))

    # 1) 全量跑 extract_fields
    import os
    preds = {}
    names_sorted = sorted(gt.keys())
    total = len(names_sorted)
    print(f"对 {total} 张样本跑 extract_fields ...\n", flush=True)

    for i, name in enumerate(names_sorted, 1):
        img_path = SAMPLES_DIR / name
        if not img_path.exists():
            print(f"  [{i}/{total}] SKIP (文件不存在): {name}")
            continue
        print(f"  [{i}/{total}] {name}", flush=True)
        preds[name] = extract_fields(str(img_path))

    # 2) 保存预测
    with open(PRED_FILE, "w", encoding="utf-8") as f:
        json.dump(preds, f, ensure_ascii=False, indent=2)
    print(f"\n预测已保存 → {PRED_FILE}")

    # 3) 分组评测
    groups = {"e_invoice": [], "taxi": [], "scan": []}
    for name in sorted(gt.keys()):
        groups[classify(name, gt[name])].append(name)

    report = {}
    labels = {
        "e_invoice": "电子发票 PDF/全电发票",
        "taxi": "出租车/机打票",
        "scan": "纸质扫描专票",
    }

    print("\n" + "=" * 70)
    print("票小账 P2 分票种评测报告")
    print("=" * 70)

    for key in ["e_invoice", "taxi", "scan"]:
        names = sorted(groups[key])
        r = score_group(preds, gt, names)
        report[key] = r
        label = labels[key]
        print(f"\n【{label}】 n = {r['n_samples']}")
        print(f"  micro-F1 = {r['micro_f1']:.1%}  (P={r['micro_precision']:.1%}, R={r['micro_recall']:.1%})")
        print(f"  tp={r['tp']}  fp={r['fp']}  fn={r['fn']}")
        print(f"  {'字段':<16}{'P':>8}{'R':>8}{'F1':>8}{'tp':>5}{'fp':>5}{'fn':>5}")
        for f in FIELD_NAMES:
            d = r["per_field"][f]
            print(f"  {f:<16}{d['precision']:>7.1%}{d['recall']:>7.1%}{d['f1']:>7.1%}{d['tp']:>5}{d['fp']:>5}{d['fn']:>5}")

    # 全量
    all_names = sorted(gt.keys())
    report["all"] = score_group(preds, gt, all_names)
    r = report["all"]
    print(f"\n【全量】 n = {r['n_samples']}")
    print(f"  micro-F1 = {r['micro_f1']:.1%}  (P={r['micro_precision']:.1%}, R={r['micro_recall']:.1%})")
    print(f"  tp={r['tp']}  fp={r['fp']}  fn={r['fn']}")
    print(f"  {'字段':<16}{'P':>8}{'R':>8}{'F1':>8}{'tp':>5}{'fp':>5}{'fn':>5}")
    for f in FIELD_NAMES:
        d = r["per_field"][f]
        print(f"  {f:<16}{d['precision']:>7.1%}{d['recall']:>7.1%}{d['f1']:>7.1%}{d['tp']:>5}{d['fp']:>5}{d['fn']:>5}")

    # 结论
    print("\n" + "=" * 70)
    print("分票种达标判定（必达门槛 = 电子票 ≥ 90% F1；其余 experimental）")
    print("-" * 70)
    e_f1 = report["e_invoice"]["micro_f1"]
    t_f1 = report["taxi"]["micro_f1"]
    s_f1 = report["scan"]["micro_f1"]
    status_e = "✅ 达标" if e_f1 >= 0.90 else "⚠️ 未达必达线"
    status_t = "✅ 优秀" if t_f1 >= 0.90 else ("ℹ️ 实验性" if t_f1 >= 0.70 else "⚠️ 有差距")
    status_s = "ℹ️ 实验性" if s_f1 >= 0.70 else ("⚠️ 低" if s_f1 >= 0.50 else "❌ 模型能力边界")
    print(f"  电子发票  F1 = {e_f1:.1%}  {status_e}")
    print(f"  出租车票  F1 = {t_f1:.1%}  {status_t}")
    print(f"  扫描专票  F1 = {s_f1:.1%}  {status_s}")

    # 保存 JSON 报告
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n完整报告 → {REPORT_FILE}")


if __name__ == "__main__":
    sys.exit(main())
