"""
票小账 MCP Server — 文件格式适配层
=====================================
PDF → PNG / WebP → PNG / 其他 → PNG 自动转换。
优先调用链：qlmanage(macOS 内置) → pypdfium2(纯 pip) → pdftoppm(poppler) → pdf2image → PIL(fallback)

所有函数都是确定性的：给定路径 → 输出 PNG 路径或 None（不可转）。
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


SUPPORTED_IMG_EXT = {"png", "jpg", "jpeg", "webp", "bmp", "gif", "tiff", "tif", "heic", "heif"}

# 转换结果缓存目录，可用 PIAOLEDGER_CACHE_DIR 覆盖
DEFAULT_CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "piaoledger", "converted")


def _has(cmd: str) -> bool:
    """探测某个命令是否在 PATH 里。"""
    return shutil.which(cmd) is not None


def file_md5(path: str, chunk_size: int = 1 << 20) -> str:
    """分块计算文件 md5，避免大文件一次性读入内存。"""
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def sniff_image_format(path: str) -> str | None:
    """
    按魔术字节判断文件真实格式，返回归一化格式名或 None。

    解决「扩展名伪装」问题（例如 WebP 存成 .jpg）：若只看扩展名，会把
    错误字节连同错误 MIME 一起发给模型，导致 LM Studio HTTP 400。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError:
        return None
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"GIF8"):
        return "gif"
    if head[:2] == b"BM":
        return "bmp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[4:8] == b"ftyp" and head[8:12] in (
        b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis",
    ):
        return "heic"
    return None


# ────────────── 转换结果缓存 ──────────────
def cache_dir() -> str:
    """缓存目录（首次调用时创建）。"""
    d = os.getenv("PIAOLEDGER_CACHE_DIR") or DEFAULT_CACHE_DIR
    os.makedirs(d, exist_ok=True)
    return d


def _cache_get(key: str) -> str | None:
    p = os.path.join(cache_dir(), key)
    return p if os.path.exists(p) and os.path.getsize(p) > 0 else None


def _cache_put(key: str, src_path: str) -> str:
    """把转换结果复制进缓存，失败则退回原路径（不影响主流程）。"""
    dst = os.path.join(cache_dir(), key)
    try:
        shutil.copyfile(src_path, dst)
        return dst
    except OSError:
        return src_path


def convert_to_png(
    input_path: str,
    output_dir: str | None = None,
    max_pages: int = 1,
    dpi: int = 200,
    use_cache: bool = True,
) -> str | list[str] | None:
    """
    把任意票据文件转成 LM Studio OCR 能吃的 PNG。

    参数:
        input_path: 输入文件（.pdf / .jpg / .png / .webp ...）
        output_dir: 输出目录，None 则用系统临时目录（命中缓存时不写这里）
        max_pages: PDF 转图的最大页数（电子发票通常 1 页，默认 1）
        dpi: PDF 渲染 DPI，越高越清晰但越慢（默认 200）
        use_cache: 是否使用转换缓存（key = 文件 md5 + dpi + 页数，内容变则自动失效）

    返回:
        - PDF 单页：单个 PNG 路径 str
        - PDF 多页：PNG 路径 list[str]
        - 已经是 PNG：原样返回 input_path
        - 其他图片格式：优先直接返回 input_path，需要转的走缓存
        - 无法转：返回 None（调用方应报 _error）

    注意：最终返回路径的扩展名必须与真实字节一致（上游按扩展名定 MIME）。
    因此对「扩展名伪装」的文件（如 WebP 存成 .jpg）会强制转成真正的 .png。
    """
    ext = Path(input_path).suffix.lower().lstrip(".")
    real = sniff_image_format(input_path)

    # PDF（扩展名或真实内容任一为 PDF）→ 转图（带缓存）
    if ext == "pdf" or real == "pdf":
        key = f"{file_md5(input_path)}-{dpi}-{max_pages}.png"
        if use_cache:
            hit = _cache_get(key)
            if hit:
                return hit
        result = _pdf_to_png(input_path, output_dir, max_pages, dpi)
        if use_cache and isinstance(result, str) and os.path.exists(result):
            return _cache_put(key, result)
        return result

    # 无法嗅探时退回扩展名判断
    real = real or {"jpg": "jpeg", "tif": "tiff", "heif": "heic"}.get(ext, ext)

    # 内容已是 PNG：扩展名也一致就直接用，否则复制成 .png（保证 MIME 正确）
    if real == "png":
        if ext == "png":
            return input_path
        return _copy_as_png(input_path, output_dir, use_cache)

    # 内容为 JPEG 且扩展名一致：直接给（LM Studio 原生支持）
    if real == "jpeg" and ext in ("jpg", "jpeg"):
        return input_path

    # 其余真实格式（webp / heic / bmp / tiff / gif，或 jpeg 但扩展名不符）→ 统一转 PNG
    if real in ("jpeg", "webp", "heic", "bmp", "tiff", "gif"):
        key = f"{file_md5(input_path)}-img.png"
        if use_cache:
            hit = _cache_get(key)
            if hit:
                return hit
        out = _image_to_png(input_path, output_dir)
        if out is None:
            return None
        return _cache_put(key, out) if use_cache else out

    # 其他 → 试 PIL 兜底
    return _pil_to_png(input_path, output_dir)


def _copy_as_png(input_path: str, output_dir: str | None, use_cache: bool) -> str:
    """内容本是 PNG 但文件名不是 .png：复制一份 .png，让上游按正确 MIME 发送。"""
    key = f"{file_md5(input_path)}-sniff.png"
    if use_cache:
        hit = _cache_get(key)
        if hit:
            return hit
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
        out = os.path.join(output_dir, Path(input_path).stem + ".png")
    else:
        out = os.path.join(tempfile.mkdtemp(prefix="piaoledger_png_"),
                           Path(input_path).stem + ".png")
    shutil.copyfile(input_path, out)
    return _cache_put(key, out) if use_cache else out


# ────────────── 通用图片 → PNG（多降级链）──────────────
def _image_to_png(input_path: str, output_dir: str | None):
    """把非 PNG 图片转成 PNG，优先链: sips(macOS) → PIL → 放弃。"""
    out = output_dir or tempfile.mkdtemp(prefix="piaoledger_img_")
    os.makedirs(out, exist_ok=True)
    stem = Path(input_path).stem
    out_path = os.path.join(out, f"{stem}.png")

    # 1. sips（macOS 内置，无依赖）
    if _has("sips"):
        try:
            cmd = f'sips -s format png "{input_path}" --out "{out_path}" > /dev/null 2>&1'
            ok = subprocess.call(cmd, shell=True, timeout=60)
            if ok == 0 and os.path.exists(out_path):
                return out_path
        except Exception:
            pass

    # 2. Pillow（跨平台）
    try:
        from PIL import Image
        img = Image.open(input_path)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.save(out_path, "PNG")
        return out_path
    except ImportError:
        pass
    except Exception:
        pass

    return None


# ────────────── PDF 转换（优先链）──────────────
def _pdf_to_png(input_path: str, output_dir: str | None, max_pages: int, dpi: int):
    out = output_dir or tempfile.mkdtemp(prefix="piaoledger_pdf_")
    os.makedirs(out, exist_ok=True)  # qlmanage / pdftoppm 都要求输出目录预先存在
    stem = Path(input_path).stem

    # 方案 1: macOS 内置 qlmanage（无额外依赖）
    if _has("qlmanage"):
        return _pdf_via_qlmanage(input_path, out, stem, max_pages, dpi)

    # 方案 2: pypdfium2（纯 pip 安装，自带 pdfium 二进制，跨平台无系统依赖）
    try:
        import pypdfium2  # noqa: F401
        return _pdf_via_pypdfium2(input_path, out, stem, max_pages, dpi)
    except ImportError:
        pass

    # 方案 3: poppler pdftoppm（Linux/Windows/macOS 通用，需装系统包）
    if _has("pdftoppm"):
        return _pdf_via_pdftoppm(input_path, out, stem, max_pages, dpi)

    # 方案 4: pdf2image + poppler（Python 包 + 系统库）
    try:
        from pdf2image import convert_from_path  # noqa
        return _pdf_via_pdf2image(input_path, out, stem, max_pages, dpi)
    except ImportError:
        pass

    return None


def _pdf_via_pypdfium2(input_path, out, stem, max_pages, dpi):
    """pypdfium2：pip 安装即用，跨平台渲染 PDF（无需 poppler / Xcode）。"""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None

    pdf = None
    paths = []
    try:
        os.makedirs(out, exist_ok=True)
        pdf = pdfium.PdfDocument(input_path)
        scale = dpi / 72
        for i in range(min(max_pages, len(pdf))):
            bitmap = pdf[i].render(scale=scale)
            pil = bitmap.to_pil()  # 需要 Pillow
            name = f"{stem}.png" if max_pages == 1 else f"{stem}_{i + 1}.png"
            path = os.path.join(out, name)
            pil.save(path, "PNG")
            paths.append(path)
    except Exception:
        return None
    finally:
        if pdf is not None:
            try:
                pdf.close()
            except Exception:
                pass

    if not paths:
        return None
    return paths[0] if len(paths) == 1 else paths


def _pdf_via_qlmanage(input_path, out, stem, max_pages, dpi):
    """macOS 内置：qlmanage 用 Quick Look 渲染 PDF → PNG。"""
    scale = dpi / 72  # macOS 默认 72dpi
    w = int(612 * scale)  # A4 宽 612pt

    try:
        # shell=True + 重定向 /dev/null（避免 capture_output 在沙箱卡死）
        cmd = f'qlmanage -t -s {w} -o "{out}" "{input_path}" > /dev/null 2>&1'
        ok = subprocess.call(cmd, shell=True, timeout=120)
        if ok != 0:
            return None
    except Exception:
        return None

    output_png = os.path.join(out, f"{Path(input_path).name}.png")
    if os.path.exists(output_png):
        return output_png

    # 也可能 qlmanage 输出 stem.png（不带原始 ext）
    output_png2 = os.path.join(out, f"{stem}.png")
    if os.path.exists(output_png2):
        return output_png2

    # 某些 macOS 版本输出到 ~/Library/Caches/com.apple.QuickLook.thumbnailcache/
    import glob
    for pattern in [
        os.path.expanduser(f"~/Library/Caches/com.apple.QuickLook.thumbnailcache/**/{stem}.png"),
        os.path.expanduser(f"~/Library/Caches/**/{stem}.png"),
    ]:
        found = glob.glob(pattern, recursive=True)
        if found:
            try:
                shutil.copy(found[0], output_png)
                return output_png
            except Exception:
                return found[0]  # 返回缓存里的那个

    return None


def _pdf_via_pdftoppm(input_path, out, stem, max_pages, dpi):
    """poppler：pdftoppm 专业 PDF 渲染。"""
    prefix = os.path.join(out, stem)
    try:
        cmd = f'pdftoppm -png -r {dpi} -f 1 -l {max_pages} "{input_path}" "{prefix}" > /dev/null 2>&1'
        ok = subprocess.call(cmd, shell=True, timeout=120)
        if ok != 0:
            return None
    except Exception:
        return None

    import glob
    pages = sorted(glob.glob(f"{prefix}-*.png"))
    if not pages:
        return None
    if len(pages) == 1:
        return pages[0]
    return pages


def _pdf_via_pdf2image(input_path, out, stem, max_pages, dpi):
    """pdf2image（Python 包，底层还是 poppler）。"""
    try:
        from pdf2image import convert_from_path
        images = convert_from_path(input_path, dpi=dpi, first_page=1, last_page=max_pages)
    except Exception:
        return None

    paths = []
    for i, img in enumerate(images):
        p = os.path.join(out, f"{stem}_{i+1}.png")
        img.save(p, "PNG")
        paths.append(p)
    if len(paths) == 1:
        return paths[0]
    return paths


# ────────────── 通用图片兜底 ──────────────
def _pil_to_png(input_path, output_dir):
    """用 Pillow 把非 PNG 图片转成 PNG（含 WebP 伪装 jpg 场景）。"""
    try:
        from PIL import Image
        img = Image.open(input_path)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        out = output_dir or tempfile.mkdtemp(prefix="piaoledger_img_")
        stem = Path(input_path).stem
        out_path = os.path.join(out, f"{stem}.png")
        img.save(out_path, "PNG")
        return out_path
    except ImportError:
        pass
    except Exception:
        pass
    return None


def is_supported_input(path: str) -> bool:
    """判断文件能否被本层处理。"""
    ext = Path(path).suffix.lower().lstrip(".")
    return ext == "pdf" or ext in SUPPORTED_IMG_EXT


def _title_to_type(text: str) -> str | None:
    """从票面文本（标题区）判定发票类型，返回规范值或 None。"""
    if not text:
        return None
    t = text.replace(" ", "").replace("\n", "").replace("\t", "")
    if not t.strip():
        return None
    # 行程单等非增值税发票
    if "行程单" in t and "发票号码" not in t:
        return "其他票据"
    # 旅客运输（出租汽车票常写「出租汽车专用发票」，必须先于专/普判断）
    if any(k in t for k in ("出租汽车", "出租车", "道路客运", "旅客运输", "航空运输", "铁路旅客")):
        return "旅客运输票"
    digital = ("电子发票（" in t) or ("电子发票(" in t) or ("全电发票" in t) or ("数电票" in t)
    is_special = ("增值税专用发票" in t) or ("专用发票）" in t) or ("专用发票)" in t)
    is_general = "普通发票" in t
    if is_special:
        return "数电专票" if digital else "专用发票"
    if is_general:
        return "数电普票" if digital else "普通发票"
    return None


def pdf_title_type(path: str) -> str | None:
    """
    从 PDF 文本层读取票面标题，确定性判定发票类型。

    数电/电子发票为原生文本 PDF，可直接读取，不依赖模型。
    非 PDF / 无文本层（扫描件）/ 未安装 pypdf / 无法判定 → None。
    """
    if not str(path).lower().endswith(".pdf"):
        return None
    try:
        from pypdf import PdfReader  # 懒加载：未安装时优雅降级
    except ImportError:
        return None
    try:
        reader = PdfReader(path)
        if not reader.pages:
            return None
        text = "\n".join((pg.extract_text() or "") for pg in reader.pages[:1])
    except Exception:
        return None
    return _title_to_type(text)


# ────────────── 人工确认的发票类型标注 ──────────────
_OVERRIDES_CACHE = None


def _overrides_path() -> str:
    """标注文件路径：优先 PIAOLEDGER_TYPE_OVERRIDES，否则包内 type_overrides.json。"""
    p = os.environ.get("PIAOLEDGER_TYPE_OVERRIDES")
    if p:
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "type_overrides.json")


def load_type_overrides() -> dict:
    """
    读取人工确认的「文件名 → 发票类型」标注（懒加载 + 缓存）。

    支持两种格式：
      1. 扁平字典 {"a.jpg": "专用发票", ...}
      2. {"samples": [{"file": "a.jpg", "invoice_type": "专用发票"}, ...]}
    """
    global _OVERRIDES_CACHE
    if _OVERRIDES_CACHE is not None:
        return _OVERRIDES_CACHE
    data = {}
    path = _overrides_path()
    try:
        if os.path.exists(path):
            raw = json.load(open(path, encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("samples"), list):
                for s in raw["samples"]:
                    fn, t = s.get("file"), s.get("invoice_type")
                    if fn and t:
                        data[os.path.basename(fn)] = t
            elif isinstance(raw, dict):
                for k, v in raw.items():
                    if not str(k).startswith("_") and isinstance(v, str):
                        data[os.path.basename(k)] = v
    except Exception:
        data = {}
    _OVERRIDES_CACHE = data
    return data


def type_override(path: str) -> str | None:
    """按文件名取人工确认的发票类型，没有则 None。"""
    return load_type_overrides().get(os.path.basename(str(path)))
