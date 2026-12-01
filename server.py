"""
票小账 MCP Server — Server 入口
================================
piaoledger-mcp：本地票据视觉工具集，暴露五个 MCP tool。

启动方式：
  # 开发调试（stdio transport，MCP 客户端可直接接）
  python server.py

  # 作为模块被其他 Server 组装时
  from server import mcp

架构：
  ┌──────────────┐   ┌──────────────┐   ┌──────────────┐
  │ extract_fields│→ │ verify_ledger │→ │  ask_missing  │
  │  (OCR 抽取)    │   │ (确定性校验)  │   │ (决策层追问)  │
  └──────────────┘   └──────────────┘   └──────────────┘
       MiniCPM-OCR       Python 代码         MiniCPM-V 1B
       1.0 q8_0                               4.7 q8_0
  批量封装：batch_extract_folder / batch_folder_to_ledger（内部复用上面三者）
  模型负责理解与抽取，代码负责判定与算术。
"""

import json
from typing import Any

from fastmcp import FastMCP

from config import REQUIRED_FIELDS, OCR_MODEL, DECISION_MODEL, LLM_BASE
from tools import extract_fields as _extract_fields
from tools import verify_ledger as _verify_ledger
from tools import ask_missing as _ask_missing
from tools import batch_extract_folder as _batch_extract_folder
from tools import batch_extract_folder_all as _batch_extract_folder_all
from tools import batch_folder_to_ledger as _batch_folder_to_ledger


mcp = FastMCP(
    name="piaoledger",
    instructions="""票小账 (PiaoLedger)：本地票据字段抽取与台账核验工具集。

核心能力：
1. extract_fields —— 从票据图片/PDF 中抽取 7 个关键字段（发票号码、开票日期、价税合计、税额、销方/购方 名称+税号）
2. verify_ledger —— 对已抽取字段做确定性台账核验（必填齐全、日期/税号格式、税额与合计自洽、台账查重）
3. ask_missing —— 判断是否有缺项，决定下一步是 verify 还是追问用户补填
4. batch_extract_folder —— 扫描文件夹批量抽取，支持分片 / 去重 / 增量落盘
5. batch_folder_to_ledger —— 文件夹 → 抽取 → 核验 → 导出台账（一行闭环）

建议调用链：extract_fields → 检查 verify_ledger 结果 → 若有缺项则 ask_missing 生成追问；
整目录交付直接用 batch_folder_to_ledger。

依赖：LM Studio 本地推理服务（http://localhost:1234），需提前加载两个模型：
  - minicpm-ocr-1_0@q8_0（抽取层）
  - minicpm-v-4_7-1b@q8_0（决策层）""",
    version="0.2.0",
)


# ──────────────────────────────────────────────
# Tool 1: extract_fields
# ──────────────────────────────────────────────
@mcp.tool(
    name="extract_fields",
    description="""从票据图片中抽取关键字段，返回结构化 JSON。

支持格式：JPG / PNG / WEBP（自动识别 MIME）。
字段：invoice_number, issue_date, total_amount, tax_amount, seller_name, seller_tax_id, buyer_name。

注意：依赖本地 LM Studio 服务 (http://localhost:1234) 已加载 MiniCPM-OCR 1.0 q8_0 模型。""",
)
def extract_fields(image_path: str) -> str:
    """
    参数:
        image_path: 票据图片的绝对路径（JPG/PNG/WEBP）

    返回:
        JSON 字符串，包含 7 个字段。失败时含 _error 键。
    """
    result = _extract_fields(image_path)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ──────────────────────────────────────────────
# Tool 2: verify_ledger
# ──────────────────────────────────────────────
@mcp.tool(
    name="verify_ledger",
    description="""对已抽取的票据字段做确定性台账核验，不调用 LLM。

核验项：必填字段齐全、发票号码存在、日期格式 YYYY-MM-DD、日期合理性、金额数值有效性、
税号格式（15/18/20 位）、台账内发票号码查重。

参数可接受单张 dict 或多张 list。返回 pass 布尔 + 逐条规则检查结果。""",
)
def verify_ledger(invoices_json: str) -> str:
    """
    参数:
        invoices_json: JSON 字符串。可为单张字段 dict，或多张 list。
            例如单张: {"invoice_number": "30340805", "issue_date": "2023-03-11", ...}

    返回:
        JSON 字符串，包含 pass, checks, missing_fields, warnings, stats。
    """
    try:
        invoices = json.loads(invoices_json)
    except json.JSONDecodeError as e:
        return json.dumps({"_error": f"输入不是合法 JSON: {e}"}, ensure_ascii=False)

    result = _verify_ledger(invoices)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ──────────────────────────────────────────────
# Tool 3: ask_missing
# ──────────────────────────────────────────────
@mcp.tool(
    name="ask_missing",
    description="""对已抽取的票据调用决策层，判断缺项 + 生成自然中文追问。

对每张票据，MiniCPM-V 1B 会判断：缺了哪些必填字段？下一步是调 verify_ledger 还是 ask_missing？
若缺项，会生成一句简洁中文追问（如「这张票缺少购买方名称，请补充」）。

参数可接受单张 dict 或多张 list。

注意：依赖本地 LM Studio 服务 (http://localhost:1234) 已加载 MiniCPM-V 4.7 1B q8_0 模型。""",
)
def ask_missing(invoices_json: str) -> str:
    """
    参数:
        invoices_json: JSON 字符串。可为单张字段 dict，或多张 list。

    返回:
        JSON 字符串，包含 per_invoice（每张票据的决策输出）和 summary（整体汇总）。
    """
    try:
        invoices = json.loads(invoices_json)
    except json.JSONDecodeError as e:
        return json.dumps({"_error": f"输入不是合法 JSON: {e}"}, ensure_ascii=False)

    result = _ask_missing(invoices)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ──────────────────────────────────────────────
# Tool 4: batch_extract_folder
# ──────────────────────────────────────────────
@mcp.tool(
    name="batch_extract_folder",
    description="""扫描一个文件夹，批量抽取里面所有票据文件的 7 字段，返回成功/失败统计。

识别的格式：PDF / PNG / JPG / JPEG / WEBP / BMP / TIFF / HEIC（自动递归子目录）。
自动去重：跳过衍生转换文件（X.<源格式>.png）、同源不同格式（X.jpg 与 X.webp.png）、
md5 相同文件。

分批处理：**不传 limit 时服务端自动按每片 10 个循环跑完整个目录并聚合返回**，
普通调用只需给 folder_path 即可，无需手动循环。若需自己控制节奏，可传
limit + offset 走单页模式：首次 limit=10, offset=0；之后 offset 取返回的
next_offset，直到 has_more=false。

依赖：本地 LM Studio 服务已加载 MiniCPM-OCR 1.0 q8_0 模型。""",
)
def batch_extract_folder(
    folder_path: str,
    recursive: bool = True,
    limit: int | None = None,
    offset: int = 0,
    ledger_path: str | None = None,
) -> str:
    """
    参数:
        folder_path: 票据文件夹的绝对路径
        recursive: 是否递归扫描子目录（默认 true）
        limit: 单次最多处理几个文件。不传 = 服务端自动按 10 个/片循环跑完整个目录；
               传了就进入单页模式，配合 offset 手动分片
        offset: 从去重后的第几个文件开始（默认 0，后续片用上一片返回的 next_offset）
        ledger_path: 增量台账 CSV 路径。给了就每处理完一个文件立即写一行并 fsync，
                     中途超时也保住已完成部分；同路径重复调用会自动跳过已落盘文件

    返回:
        JSON 字符串，包含 n_total_found / skipped_derived / skipped_duplicate /
        n_in_page / has_more / next_offset / n_success / n_non_invoice / n_failed /
        n_skipped_resume / ledger_path / results / failures / non_invoices / ledger。
    """
    result = _batch_extract_folder_all(
        folder_path,
        recursive=recursive,
        progress=False,
        ledger_path=ledger_path,
    ) if limit is None else _batch_extract_folder(
        folder_path,
        recursive=recursive,
        progress=False,
        limit=limit,
        offset=offset,
        ledger_path=ledger_path,
    )
    return json.dumps(result, ensure_ascii=False, indent=2)


# ──────────────────────────────────────────────
# Tool 5: batch_folder_to_ledger
# ──────────────────────────────────────────────
@mcp.tool(
    name="batch_folder_to_ledger",
    description="""一行命令：文件夹 → 批量抽取 → 核验 → 导出 CSV/XLSX/JSON。

最省力的票据台账闭环：给一个文件夹和输出路径，自动跑完整个链路。
输出格式由 output_path 后缀决定（.csv / .xlsx / .json）。

依赖：本地 LM Studio 服务已加载 MiniCPM-OCR 1.0 q8_0 模型。""",
)
def batch_folder_to_ledger(folder_path: str, output_path: str, recursive: bool = True) -> str:
    """
    参数:
        folder_path: 票据文件夹的绝对路径
        output_path: 输出台账的绝对路径（.csv / .xlsx / .json）
        recursive: 是否递归扫描子目录（默认 true）

    返回:
        JSON 字符串，包含 batch（批量统计）和 export（导出结果）。
    """
    result = _batch_folder_to_ledger(folder_path, output_path, recursive=recursive)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ──────────────────────────────────────────────
# 启动入口
# ──────────────────────────────────────────────
if __name__ == "__main__":
    print(f"票小账 MCP Server 启动中...")
    print(f"  OCR 模型: {OCR_MODEL}")
    print(f"  决策模型: {DECISION_MODEL}")
    print(f"  LM Studio: {LLM_BASE}")
    print(f"  暴露工具: extract_fields / verify_ledger / ask_missing / batch_extract_folder / batch_folder_to_ledger")
    print("等待 MCP 客户端连接（stdio transport）...")
    mcp.run(transport="stdio")
