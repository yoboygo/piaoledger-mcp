"""
票小账 MCP Server — 工具函数封装
=================================
每个 tool 函数是纯粹的「做一件事」，返回 dict，便于单测。
不引入 FastMCP 依赖，工具层只依赖 llm_client / postprocess / verify / converter。
"""

import csv
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Dict, Any

from config import REQUIRED_FIELDS
from llm_client import call_ocr, call_decision
from postprocess import normalize_fields
from verify import verify_ledger as _verify_ledger, _is_valid_tax_id
from converter import (
    is_supported_input, SUPPORTED_IMG_EXT, file_md5, sniff_image_format,
    pdf_title_type, type_override,
)

# 批量扫描时识别的文件扩展（converter.py 里的 SUPPORTED_IMG_EXT 已经包含图片，
# 这里再加 pdf）
BATCH_EXTS = SUPPORTED_IMG_EXT | {"pdf"}


# ──────────────────────────────────────────────
# 工具 1：extract_fields
# ──────────────────────────────────────────────
def extract_fields(image_path: str) -> dict:
    """
    从票据图片中抽取 7 个关键字段。

    流程：LM Studio OCR → 后处理归一化 → 返回 JSON。
    失败返回 {"_error": "..."} 结构，MCP Server 会直接透传给调用方。
    """
    raw = call_ocr(image_path)
    if "_error" in raw:
        return raw

    normalized = normalize_fields(raw)

    # 发票类型（专/普）优先级：人工标注 > PDF 文本层 > 未知（图片/扫描件不采信模型输出）
    manual_type = type_override(image_path)
    pdf_type = None if manual_type else pdf_title_type(image_path)
    if manual_type:
        normalized["invoice_type"] = manual_type
        normalized["invoice_type_source"] = "manual"
    elif pdf_type:
        normalized["invoice_type"] = pdf_type
        normalized["invoice_type_source"] = "pdf-text"
    else:
        model_type = normalized.get("invoice_type")
        normalized["invoice_type"] = None
        if model_type:
            normalized["invoice_type_candidate"] = model_type
        normalized["invoice_type_source"] = "unknown"
    return normalized


# ──────────────────────────────────────────────
# 工具 2：verify_ledger
# ──────────────────────────────────────────────
def verify_ledger(invoices: List[dict] | dict) -> dict:
    """
    对一张或多张票据做确定性台账核验。

    核验项：必填齐全、发票号码存在、日期格式/合理性、金额有效性、
    合计算术、税号格式、名称非空、台账内查重。
    """
    return _verify_ledger(invoices)


# ──────────────────────────────────────────────
# 工具 3：ask_missing
# ──────────────────────────────────────────────
def ask_missing(invoices: List[dict] | dict) -> dict:
    """
    对已抽取的票据（一张或多张）调用决策层，

    - 判断是否有缺项
    - 决定下一步：verify（字段齐全）还是 ask_missing（有缺项）
    - 若有缺项，生成一句自然中文追问

    返回每张票据的结构化决策结果，以及整体汇总。
    """
    if isinstance(invoices, dict):
        invoices = [invoices]
    if not isinstance(invoices, list) or len(invoices) == 0:
        return {"_error": "请提供至少一张票据的字段 JSON"}

    results = []
    all_missing = []
    need_verify = []
    need_ask = []

    for i, fields in enumerate(invoices):
        if not isinstance(fields, dict):
            results.append({"invoice_index": i, "_error": "票据字段不是 dict"})
            continue

        decision = call_decision(fields)
        results.append({"invoice_index": i, "decision": decision})

        if "_error" in decision:
            continue

        # 只采信必填字段：抽取结果里的 invoice_type 等派生字段为 null 属于正常情况，
        # 模型却会把它们当缺项报出来，不过滤会误判「完整票据」为缺项。
        missing = set(decision.get("missing_fields") or []) & set(REQUIRED_FIELDS)

        # 确定性兜底：对必填字段跑一遍快速缺失扫描，补 LLM 可能漏报的
        # （LLM 系统性偏差：有 seller 就默认有 buyer，导致 buyer_name 缺失漏报）
        for f in REQUIRED_FIELDS:
            v = fields.get(f)
            if v is None or v == "" or v == "_error":
                missing.add(f)

        # 如果有确定性缺失但 LLM 选了 verify，强制改为 ask_missing
        action = decision.get("action")
        if missing and action == "verify":
            # LLM 没发现缺项，用确定性补回来的，自动生成追问
            missing_list = sorted(missing)
            decision["action"] = "ask_missing"
            decision["missing_fields"] = missing_list
            decision["question"] = f"这张票缺少 {', '.join(missing_list)}，请补充"
        elif not missing and action != "verify":
            # 模型报的缺项全在必填字段之外 → 字段其实齐全，纠正为 verify
            decision["action"] = "verify"
            decision["question"] = None

        missing = sorted(missing)
        decision["missing_fields"] = missing

        if missing:
            all_missing.extend(missing)
        if decision["action"] == "verify":
            need_verify.append(i)
        else:
            need_ask.append(i)

    return {
        "per_invoice": results,
        "summary": {
            "n_invoices": len(invoices),
            "all_missing_fields": list(set(all_missing)),
            "ready_to_verify": need_verify,
            "need_more_info": need_ask,
        },
    }


# ──────────────────────────────────────────────
# 工具 4：batch_extract_folder（文件夹批量，支持分片 + 去重 + 增量落盘）
# ──────────────────────────────────────────────
LEDGER_COLUMNS = [
    "源文件", "发票号码", "开票日期", "价税合计", "税额",
    "销方名称", "销方税号", "购方名称", "状态", "备注",
]

_LEDGER_FIELD_MAP = [
    ("invoice_number", "发票号码"),
    ("issue_date", "开票日期"),
    ("total_amount", "价税合计"),
    ("tax_amount", "税额"),
    ("seller_name", "销方名称"),
    ("seller_tax_id", "销方税号"),
    ("buyer_name", "购方名称"),
]


def _ledger_done_paths(ledger_path: str) -> set:
    """读取已写入台账的源文件路径，用于续跑时跳过。"""
    if not os.path.exists(ledger_path) or os.path.getsize(ledger_path) == 0:
        return set()
    try:
        with open(ledger_path, encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)  # 跳过表头
            return {row[0] for row in reader if row}
    except (OSError, csv.Error):
        return set()


def _append_ledger_row(ledger_path: str, row: list) -> None:
    """追加一行并立即 flush，保证中途中断也能落盘。"""
    parent = os.path.dirname(os.path.abspath(ledger_path))
    os.makedirs(parent, exist_ok=True)
    need_header = not os.path.exists(ledger_path) or os.path.getsize(ledger_path) == 0
    with open(ledger_path, "a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if need_header:
            writer.writerow(LEDGER_COLUMNS)
        writer.writerow(row)
        f.flush()
        os.fsync(f.fileno())


def _logical_stem(name: str) -> str:
    """
    剥离末尾可识别扩展名链，把同一份文档的不同表示归一到同一个 stem。
    例：X.pdf / X.pdf.png / X.jpg / X.webp.png → 都是 "X"。
    """
    n = name
    while True:
        stem, ext = os.path.splitext(n)
        if ext and ext.lower().lstrip(".") in BATCH_EXTS:
            n = stem
        else:
            return n


def _scan_invoice_files(folder_path: str, recursive: bool):
    """
    扫描目录并按三级规则去重。

    1. 衍生文件：X.<源格式>.png 且同目录下 X.<源格式> 存在 → 跳过
       （PDF/WebP 等会自己转图，转换产物重复跑等于白跑）
    2. 同源文件：同一 stem 的不同格式（如 X.jpg 与 X.webp.png）→ 只保留一个
       （同一张票的不同表示，避免重复抽取、同一发票号进台账两次）
    3. 内容重复：md5 相同 → 只保留排序后的第一个

    返回 (files, stats)
    """
    walk = os.walk(folder_path) if recursive else [(folder_path, [], os.listdir(folder_path))]
    candidates = []
    for dirpath, _dirs, filenames in walk:
        for name in filenames:
            ext = os.path.splitext(name)[1].lower().lstrip(".")
            if ext in BATCH_EXTS:
                candidates.append(os.path.join(dirpath, name))
    candidates.sort()

    # 第一级：跳过 X.<源格式>.png（同目录已有对应源文件）
    cand_set = set(candidates)
    kept_derived, skipped_derived = [], 0
    for p in candidates:
        base = p[:-4] if p.lower().endswith(".png") else None
        if base is not None and base in cand_set:
            skipped_derived += 1
            continue
        kept_derived.append(p)

    # 第二级：同源去重（同 stem 不同格式）。组内优先选真实内容已是 PNG 的，其次字典序
    groups: Dict[str, list] = {}
    for p in kept_derived:
        groups.setdefault(_logical_stem(os.path.basename(p)).lower(), []).append(p)

    def _rank(path: str):
        return (0 if sniff_image_format(path) == "png" else 1, path)

    kept, skipped_duplicate = [], 0
    for stem in sorted(groups):
        group = groups[stem]
        if len(group) == 1:
            kept.append(group[0])
        else:
            kept.append(sorted(group, key=_rank)[0])
            skipped_duplicate += len(group) - 1
    kept.sort()

    # 第三级：md5 去重
    files, seen = [], {}
    for p in kept:
        try:
            digest = file_md5(p)
        except OSError:
            files.append(p)  # 读不了就交给后续 OCR 报错，不在这里吞掉
            continue
        if digest in seen:
            skipped_duplicate += 1
            continue
        seen[digest] = p
        files.append(p)

    return files, {
        "scanned_files": len(candidates),
        "skipped_derived": skipped_derived,
        "skipped_duplicate": skipped_duplicate,
    }


# ──────────────────────────────────────────────
# 文档类型分类（确定性代码，非发票剔除）
# ──────────────────────────────────────────────
_ITINERARY_TERMS = ("行程单", "行程", "起点", "终点", "里程", "车型", "上车", "下车", "司机", "车牌")


def classify_document(fields: dict, source_name: str = "") -> dict:
    """
    判断一份抽取结果属于「发票」还是「非发票」（行程单等）。

    采用保守规则，只剔除高置信的非发票，避免误杀出租车/旧式机打票：
      1. 文件名含「行程单」；
      2. 无有效发票号（8/20 位）、无有效税号，且销/购方字段含行程类标识。

    返回 {"doc_type": "invoice" | "itinerary", "reason": str}
    """
    name = os.path.basename(source_name or "")
    inv = str(fields.get("invoice_number") or "").strip()
    tid = str(fields.get("seller_tax_id") or "").strip()
    inv_ok = bool(re.fullmatch(r"\d{8}|\d{20}", inv))
    tid_ok = _is_valid_tax_id(tid)
    combined = " ".join(str(fields.get(k) or "") for k in ("seller_name", "buyer_name"))

    if "行程单" in name:
        return {"doc_type": "itinerary", "reason": "文件名为行程单"}
    if not inv_ok and not tid_ok and any(t in combined for t in _ITINERARY_TERMS):
        return {"doc_type": "itinerary", "reason": "字段含行程标识且无有效票号/税号"}
    return {"doc_type": "invoice", "reason": ""}


def batch_extract_folder(
    folder_path: str,
    recursive: bool = True,
    progress: bool = True,
    limit: int | None = None,
    offset: int = 0,
    ledger_path: str | None = None,
    resume: bool = True,
) -> dict:
    """
    扫描文件夹，批量抽取票据文件字段，支持分片 + 去重 + 增量落盘。

    参数:
        folder_path: 绝对路径，指向一个目录
        recursive: 是否递归扫描子目录（默认 True）
        progress: 是否在 stderr 打印实时进度（默认 True）
        limit: 单次最多处理几个文件（None = 不分片，一次跑完）
               建议 ≤ 10，单次耗时约 20s，留足客户端超时余量
        offset: 从去重后的第几个文件开始（默认 0）
        ledger_path: 增量台账 CSV 路径。给了就每处理完一个文件立即写一行并 fsync，
                     中途超时/崩溃也保住已完成部分（默认 None = 不落盘）
        resume: 配合 ledger_path 使用，跳过台账里已存在的源文件（默认 True）

    返回:
        {
          "folder": "...",
          "scanned_files": 62,        # 去重前
          "skipped_derived": 17,      # 跳过的 X.pdf.png
          "skipped_duplicate": 0,     # md5 重复
          "n_total_found": 45,        # 去重后总数
          "offset": 0, "limit": 10, "n_in_page": 10,
          "has_more": true, "next_offset": 10,
          "n_success": 9, "n_failed": 1,
          "n_skipped_resume": 0,      # 续跑时跳过的已落盘文件
          "ledger_path": "...",       # 增量台账路径
          "total_elapsed_s": 19.8,
          "results": [...], "failures": [...],
          "ledger": {...}             # 仅本页成功项的核验汇总
        }

    分片用法:
        offset = 0
        while True:
            page = batch_extract_folder(dir, limit=10, offset=offset,
                                        ledger_path="/tmp/ledger.csv")
            if not page["has_more"]:
                break
            offset = page["next_offset"]

    容错策略:
        - 单文件失败不影响整批（continue-on-error），失败也会写进台账（状态=失败）
        - 不支持的格式自动跳过（不计入失败）
        - 同一 ledger_path 重复调用会自动跳过已落盘文件（resume=True）
    """
    if not os.path.isdir(folder_path):
        return {"_error": f"路径不是目录: {folder_path}"}

    all_files, dedupe_stats = _scan_invoice_files(folder_path, recursive)
    total = len(all_files)
    if total == 0:
        return {
            "_error": f"目录里没有可处理的票据文件（支持: {sorted(BATCH_EXTS)}）",
            "folder": folder_path,
            **dedupe_stats,
        }

    # 分片
    if offset < 0:
        offset = 0
    page = all_files[offset:] if limit is None else all_files[offset:offset + limit]
    if not page:
        return {
            "folder": folder_path,
            **dedupe_stats,
            "n_total_found": total,
            "offset": offset,
            "limit": limit,
            "n_in_page": 0,
            "has_more": False,
            "next_offset": None,
            "n_success": 0,
            "n_failed": 0,
            "n_skipped_resume": 0,
            "ledger_path": ledger_path,
            "total_elapsed_s": 0.0,
            "results": [],
            "failures": [],
            "ledger": None,
        }

    end = offset + len(page)
    has_more = end < total

    if progress:
        head = f"📂 {folder_path} → 去重后 {total} 个票据文件"
        if dedupe_stats["scanned_files"] != total:
            head += f"（扫描 {dedupe_stats['scanned_files']}，跳过衍生 {dedupe_stats['skipped_derived']} / 重复 {dedupe_stats['skipped_duplicate']}）"
        print(f"\n{head}", file=sys.stderr)
        print(f"   本片: 第 {offset + 1}-{end} 个，共 {len(page)} 个\n", file=sys.stderr)

    results, successes, failures, non_invoices = [], [], [], []
    skipped_resume = 0
    done_paths = _ledger_done_paths(ledger_path) if (ledger_path and resume) else set()
    t0 = time.time()

    for i, path in enumerate(page, 1):
        # 续跑：台账里已有这个源文件 → 直接跳过，不重复推理
        if path in done_paths:
            skipped_resume += 1
            if progress:
                print(f"  [{i}/{len(page)}] {os.path.basename(path)} ... ⏭ 已落盘跳过", file=sys.stderr)
            continue

        if progress:
            print(f"  [{i}/{len(page)}] {os.path.basename(path)} ...", end=" ", flush=True, file=sys.stderr)

        t1 = time.time()
        try:
            fields = extract_fields(path)
        except Exception as e:
            fields = {"_error": f"异常: {e}"}
        elapsed = time.time() - t1

        entry = {
            "file": os.path.basename(path),
            "path": path,
            "elapsed_s": round(elapsed, 2),
        }

        if "_error" in fields:
            entry["_error"] = fields["_error"]
            failures.append(entry)
            if progress:
                print(f"❌ {fields['_error'][:60]}", file=sys.stderr)
            if ledger_path:
                row = [path] + [""] * len(_LEDGER_FIELD_MAP) + ["失败", str(fields["_error"])[:200]]
                _append_ledger_row(ledger_path, row)
        else:
            entry["fields"] = fields
            cls = classify_document(fields, os.path.basename(path))
            entry["doc_type"] = cls["doc_type"]
            if cls["doc_type"] == "invoice":
                successes.append(fields)
                if progress:
                    print(f"✅ {elapsed:.2f}s", file=sys.stderr)
            else:
                # 行程单等非发票：不进台账核验、不参与查重，单独归档
                non_invoices.append(entry)
                if progress:
                    print(f"⚠️ 非发票({cls['reason']})", file=sys.stderr)
            if ledger_path:
                row = [path] + ["" if fields.get(k) is None else str(fields.get(k))
                                for k, _ in _LEDGER_FIELD_MAP]
                if cls["doc_type"] == "invoice":
                    missing = [lbl for key, lbl in _LEDGER_FIELD_MAP if fields.get(key) is None]
                    row += ["成功", ("缺: " + "、".join(missing)) if missing else ""]
                else:
                    row += ["非发票", cls["reason"]]
                _append_ledger_row(ledger_path, row)

        results.append(entry)

    total_elapsed = time.time() - t0
    ledger = _verify_ledger(successes) if successes else None

    if progress:
        n_ok = len(successes) + len(non_invoices)
        tail = f"\n✅ 本片完成: {n_ok}/{len(page)} 成功（其中非发票 {len(non_invoices)}）, {len(failures)} 失败, 耗时 {total_elapsed:.1f}s"
        if skipped_resume:
            tail += f"（续跑跳过 {skipped_resume} 个已落盘文件）"
        if has_more:
            tail += f"  → 下一片 offset={end}"
        print(tail, file=sys.stderr)

    return {
        "folder": folder_path,
        **dedupe_stats,
        "n_total_found": total,
        "offset": offset,
        "limit": limit,
        "n_in_page": len(page),
        "has_more": has_more,
        "next_offset": end if has_more else None,
        "n_success": len(successes) + len(non_invoices),
        "n_non_invoice": len(non_invoices),
        "n_failed": len(failures),
        "n_skipped_resume": skipped_resume,
        "ledger_path": ledger_path,
        "total_elapsed_s": round(total_elapsed, 2),
        "results": results,
        "failures": failures,
        "non_invoices": non_invoices,
        "ledger": ledger,
    }


# ──────────────────────────────────────────────
# 工具 4b：batch_extract_folder_all（服务端自动分片跑完整目录）
# ──────────────────────────────────────────────
def batch_extract_folder_all(
    folder_path: str,
    recursive: bool = True,
    progress: bool = True,
    ledger_path: str | None = None,
    resume: bool = True,
    chunk: int = 10,
) -> dict:
    """
    内部按 chunk 自动分片循环跑完整个目录，聚合返回一份完整结果。

    为什么需要它：分片本是「调用方协议」，LLM agent 常常只传 folder_path、
    不知道要手动 offset 循环，直接调 batch_extract_folder(limit=None) 会一次性
    处理整个目录、易撞客户端超时。本函数把循环收进服务端：默认每片 10 个、
    边跑边落盘，对外仍是「一次调用 → 完整结果」。

    参数与 batch_extract_folder 一致，额外：
        chunk: 内部片长（默认 10）
    返回: 聚合后的单页结构，n_chunks 表示实际分了几片。
    """
    offset = 0
    chunks = 0
    meta = None
    n_success = n_failed = n_skipped = n_non_invoice = 0
    results, failures, non_invoices = [], [], []
    elapsed = 0.0

    while True:
        page = batch_extract_folder(
            folder_path,
            recursive=recursive,
            progress=progress,
            limit=chunk,
            offset=offset,
            ledger_path=ledger_path,
            resume=resume,
        )
        # 目录不存在 / 空目录等硬错误直接透传
        if "_error" in page and "n_total_found" not in page:
            return page

        chunks += 1
        if meta is None:
            meta = {k: page[k] for k in (
                "folder", "scanned_files", "skipped_derived",
                "skipped_duplicate", "n_total_found",
            )}
            if progress and page["scanned_files"] != page["n_total_found"]:
                print(
                    f"🧹 去重: 扫描 {page['scanned_files']} → 唯一 {page['n_total_found']}"
                    f"（跳过衍生 {page['skipped_derived']} / 重复 {page['skipped_duplicate']}）",
                    file=sys.stderr,
                )

        n_success += page["n_success"]
        n_failed += page["n_failed"]
        n_skipped += page["n_skipped_resume"]
        n_non_invoice += page.get("n_non_invoice", 0)
        results.extend(page["results"])
        failures.extend(page["failures"])
        non_invoices.extend(page.get("non_invoices", []))
        elapsed += page["total_elapsed_s"]

        if progress:
            print(
                f"  第 {chunks} 片 (offset={page['offset']}): 成功 {page['n_success']}"
                f" / 失败 {page['n_failed']} / 续跑跳过 {page['n_skipped_resume']}",
                file=sys.stderr,
            )
        if not page["has_more"]:
            break
        offset = page["next_offset"]

    # 只对真正的发票做核验/查重；行程单等非发票不参与
    successes = [r["fields"] for r in results
                 if "fields" in r and r.get("doc_type", "invoice") == "invoice"]
    return {
        **meta,
        "n_chunks": chunks,
        "n_success": n_success,
        "n_non_invoice": n_non_invoice,
        "n_failed": n_failed,
        "n_skipped_resume": n_skipped,
        "ledger_path": ledger_path,
        "total_elapsed_s": round(elapsed, 2),
        "results": results,
        "failures": failures,
        "non_invoices": non_invoices,
        "ledger": _verify_ledger(successes) if successes else None,
    }


# ──────────────────────────────────────────────
# 工具 5：batch_folder_to_ledger（文件夹 → 导出台账）
# ──────────────────────────────────────────────
def batch_folder_to_ledger(
    folder_path: str,
    output_path: str,
    recursive: bool = True,
    include_verification: bool = True,
) -> dict:
    """
    一行命令把文件夹里所有票据 → 抽字段 → 核验 → 导出 CSV/XLSX/JSON。

    参数:
        folder_path: 票据目录
        output_path: 输出文件路径 (.csv / .xlsx / .json)
        recursive: 是否递归
        include_verification: 是否在导出里附加核验状态列

    返回:
        {"batch": batch_extract_folder 结果, "export": export_ledger 结果}
    """
    from exporter import export_ledger

    batch = batch_extract_folder_all(folder_path, recursive=recursive, progress=True)
    if "_error" in batch:
        return {"_error": batch["_error"]}

    # 只拿真正的发票去导出；行程单等非发票不进台账
    successes = [r["fields"] for r in batch["results"]
                 if "fields" in r and r.get("doc_type", "invoice") == "invoice"]
    if not successes:
        return {"_error": "所有文件都抽取失败或无有效发票，无数据可导出", "batch": batch}

    export = export_ledger(
        successes,
        output_path=output_path,
        include_verification=include_verification,
    )

    return {
        "batch": {k: v for k, v in batch.items() if k != "results"},  # 去掉明细减小体积
        "export": export,
    }
