"""
票小账 MCP Server — LLM 客户端
===============================
封装 LM Studio 本地 HTTP 调用（OpenAI 兼容）。
抽取层走多模态 chat（图片 data URL），决策层走纯文本 chat。
"""

import base64
import json
import os
import urllib.request
import urllib.error
from pathlib import Path

from config import LLM_BASE, OCR_MODEL, DECISION_MODEL, TIMEOUT
from prompts import EXTRACT_PROMPT, DECIDE_PROMPT
from converter import convert_to_png, is_supported_input


def _encode_image(path: str) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def _chat_json(payload: dict) -> dict:
    """POST /chat/completions 并容错解析 JSON。失败返回带 _error 的 dict。"""
    req = urllib.request.Request(
        f"{LLM_BASE}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:500]
        except Exception:
            pass
        return {"_error": f"LM Studio 调用失败: HTTP {e.code} {detail}"}
    except urllib.error.URLError as e:
        return {"_error": f"LM Studio 调用失败: {e}"}

    text = body["choices"][0]["message"]["content"]
    # 容错：模型可能在 JSON 外包了 ```json ... ```
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_error": f"JSON 解析失败，原始输出: {text[:200]}"}


def call_ocr(file_path: str) -> dict:
    """
    抽取层：识别票据，返回 7 字段 JSON（或带 _error）。

    支持输入格式:
        - 图片: PNG / JPG / WEBP / BMP / TIFF / HEIC（自动转 PNG）
        - PDF: 自动转 PNG（优先 qlmanage → pdftoppm → pdf2image）

    参数:
        file_path: 票据文件的绝对路径

    返回:
        dict（7 字段 JSON）或 {"_error": "..."}
    """
    if not os.path.exists(file_path):
        return {"_error": f"文件不存在: {file_path}"}

    if not is_supported_input(file_path):
        return {"_error": f"不支持的文件格式: {Path(file_path).suffix}，支持: pdf / png / jpg / jpeg / webp / bmp / tiff"}

    # 自动格式适配：PDF → PNG / WebP → PNG / HEIC → PNG
    image_path = convert_to_png(file_path)
    if image_path is None:
        return {"_error": f"文件格式转换失败: {file_path}（PDF 需要 qlmanage(macOS) / pypdfium2 / poppler 之一；图片格式需要 Pillow）"}

    # 多页 PDF：当前只取第一页，后续可扩展
    if isinstance(image_path, list):
        image_path = image_path[0]

    ext = Path(image_path).suffix.lower().lstrip(".")
    mime = "jpeg" if ext in ("jpg", "jpeg") else ext
    b64 = _encode_image(image_path)
    data_url = f"data:image/{mime};base64,{b64}"

    payload = {
        "model": OCR_MODEL,
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": EXTRACT_PROMPT},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]}
        ],
        "temperature": 0.0,
        "max_tokens": 1024,
    }
    return _chat_json(payload)


def call_decision(fields: dict) -> dict:
    """决策层：判断缺项、选工具、生成追问。"""
    payload = {
        "model": DECISION_MODEL,
        "messages": [
            {"role": "user", "content": DECIDE_PROMPT + "\n\n票据字段：\n" + json.dumps(fields, ensure_ascii=False)}
        ],
        "temperature": 0.0,
        "max_tokens": 512,
    }
    return _chat_json(payload)
