#!/usr/bin/env python3
"""
票小账 —— 参赛用脱敏样本生成脚本
==================================
本脚本用 Pillow 直接绘制 5 张**虚构**票据，票号、税号、公司名、金额全部为假数据，
不含任何真实企业或个人信息。用途是让评审在没有真实票据的情况下也能跑通
「抽取 → 核验 → 导台账」链路。

用法：
    python3 make_fixtures.py            # 重新生成全部图片与 ground_truth.json
    python3 make_fixtures.py --clean    # 先删旧样本再生成

注意：合成票与真实票据的版式/噪声分布差异很大，**不能用它的识别结果宣称 F1**。
真实指标见仓库根目录 eval_report_p2.json。
"""

import argparse
import json
import math
import random
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent
SEED = 20261201

# 中文字体：按系统常见路径依次尝试，都不存在则直接报错（避免画出方块字）
FONT_CANDIDATES = [
    "/System/Library/Fonts/STHeiti Medium.ttc",          # macOS
    "/System/Library/Fonts/STHeiti Light.ttc",           # macOS
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",  # Linux
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",      # Linux
    "C:/Windows/Fonts/msyh.ttc",                         # Windows
]

_font_cache: dict = {}


def _font_path() -> str:
    for p in FONT_CANDIDATES:
        if Path(p).exists():
            return p
    raise SystemExit("找不到中文字体，请把可用字体路径加入 FONT_CANDIDATES")


def font(size: int) -> ImageFont.FreeTypeFont:
    if size not in _font_cache:
        _font_cache[size] = ImageFont.truetype(_font_path(), size)
    return _font_cache[size]


# ────────────── 虚构数据 ──────────────
_DIGITS_POOL = "1234567890123456789012345678901234567890"


def fake_tax_id(seq: int) -> str:
    """18 位：前缀 SYNTH 一眼可辨是合成数据，且满足 15/18/20 位格式校验。

    刻意避开长串 0：模型对 "0000000000" 这类连续零容易掉位，真实信用代码里也没有。
    """
    i = (seq * 7) % (len(_DIGITS_POOL) - 13)
    return "SYNTH" + _DIGITS_POOL[i:i + 13]


FIXTURES = [
    {
        "file": "合成_数电普票_0001.png",
        "kind": "e_invoice",
        "title": "电子发票（普通发票）",
        "truth": {
            "invoice_number": "99991234567890123456",
            "issue_date": "2025-03-14",
            "total_amount": 106.00,
            "tax_amount": 6.00,
            "seller_name": "示例智能科技有限公司",
            "seller_tax_id": fake_tax_id(1),
            "buyer_name": "样例数据服务有限公司",
        },
    },
    {
        "file": "合成_数电专票_0002.pdf",
        "kind": "e_invoice",
        "title": "电子发票（增值税专用发票）",
        "truth": {
            "invoice_number": "99998765432109876543",
            "issue_date": "2025-05-08",
            "total_amount": 226.00,
            "tax_amount": 26.00,
            "seller_name": "示例信息技术有限公司",
            "seller_tax_id": fake_tax_id(2),
            "buyer_name": "样例商贸有限公司",
        },
        "amount": 200.00,
        "rate": "13%",
    },
    {
        "file": "合成_出租车票_0003.png",
        "kind": "taxi",
        "truth": {
            "invoice_number": "99999001",
            "issue_date": "2025-04-02",
            "total_amount": 45.20,
            "tax_amount": None,
            "seller_name": "示例出租汽车有限公司",
            "seller_tax_id": fake_tax_id(3),
            "buyer_name": "个人",
        },
    },
    {
        "file": "合成_纸质专票扫描_0004.jpg",
        "kind": "scan",
        "title": "增值税专用发票",
        "truth": {
            "invoice_number": "99999002",
            "issue_date": "2024-11-21",
            "total_amount": 318.00,
            "tax_amount": 18.00,
            "seller_name": "示例咨询服务有限公司",
            "seller_tax_id": fake_tax_id(4),
            "buyer_name": "样例科技有限公司",
        },
        "amount": 300.00,
        "rate": "6%",
    },
    {
        "file": "合成_免税普票_0005.png",
        "kind": "e_invoice",
        "title": "电子发票（普通发票）",
        "truth": {
            "invoice_number": "99992345678901234567",
            "issue_date": "2025-06-30",
            "total_amount": 300.00,
            "tax_amount": None,
            "seller_name": "示例农产品销售有限公司",
            "seller_tax_id": fake_tax_id(5),
            "buyer_name": "样例餐饮管理有限公司",
        },
        "amount": 300.00,
        "rate": "免税",
        "tax_free": True,
    },
]


# ────────────── 版式：数电票 / 纸质专票 ──────────────
def draw_invoice(spec: dict) -> Image.Image:
    t = spec["truth"]
    total = t["total_amount"]
    tax = t["tax_amount"]
    amount = spec.get("amount", round(total - (tax or 0), 2))
    rate = spec.get("rate", "6%")
    tax_cell = "***" if spec.get("tax_free") else f"{tax:.2f}"

    W, H = 1240, 1754
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    m = 88
    ink = (34, 34, 34)
    gray = (110, 110, 110)
    blue = (24, 56, 128)

    d.text((W / 2, 96), spec["title"], font=font(52), fill=blue, anchor="mm")
    d.line([(m, 150), (W - m, 150)], fill=blue, width=3)

    d.text((W - m, 200), f"发票号码：{t['invoice_number']}", font=font(26), fill=ink, anchor="rm")
    d.text((W - m, 244), f"开票日期：{t['issue_date']}", font=font(26), fill=ink, anchor="rm")

    # 购买方
    y = 300
    d.rectangle([m, y, W - m, y + 132], outline=(170, 170, 170), width=2)
    d.text((m + 18, y + 16), "购买方信息", font=font(24), fill=gray)
    d.text((m + 18, y + 52), f"名称：{t['buyer_name']}", font=font(28), fill=ink)
    d.text((m + 18, y + 94), f"统一社会信用代码/纳税人识别号：{fake_tax_id(91)}", font=font(24), fill=ink)

    # 明细表
    ty = 470
    cols = [m, m + 300, m + 420, m + 500, m + 600, m + 720, m + 860, m + 1000, W - m]
    headers = ["项目名称", "规格型号", "单位", "数量", "单价", "金额", "税率", "税额"]
    row_h = 62
    d.rectangle([m, ty, W - m, ty + row_h], fill=(238, 242, 250), outline=(150, 150, 150), width=2)
    for i, h in enumerate(headers):
        d.text(((cols[i] + cols[i + 1]) / 2, ty + row_h / 2), h, font=font(22), fill=ink, anchor="mm")
    d.rectangle([m, ty + row_h, W - m, ty + row_h * 2], outline=(150, 150, 150), width=2)
    for x in cols[1:-1]:
        d.line([(x, ty), (x, ty + row_h * 2)], fill=(150, 150, 150), width=1)
    cells = ["技术服务费", "", "项", "1", f"{amount:.2f}", f"{amount:.2f}", rate, tax_cell]
    for i, c in enumerate(cells):
        d.text(((cols[i] + cols[i + 1]) / 2, ty + row_h * 1.5), c, font=font(24), fill=ink, anchor="mm")

    # 合计
    sy = ty + row_h * 2 + 42
    d.text((m, sy), f"金额合计：￥{amount:.2f}", font=font(26), fill=ink)
    d.text((m + 420, sy), f"税额合计：{'***' if spec.get('tax_free') else f'￥{tax:.2f}'}",
           font=font(26), fill=ink)
    d.text((W - m, sy + 54), f"价税合计（小写）：￥{total:.2f}", font=font(32), fill=ink, anchor="rm")
    upper = f"价税合计（大写）：{_upper_amount(total)}"
    d.text((m, sy + 54), upper, font=font(28), fill=ink)

    # 销售方
    vy = sy + 120
    d.rectangle([m, vy, W - m, vy + 132], outline=(170, 170, 170), width=2)
    d.text((m + 18, vy + 16), "销售方信息", font=font(24), fill=gray)
    d.text((m + 18, vy + 52), f"名称：{t['seller_name']}", font=font(28), fill=ink)
    d.text((m + 18, vy + 94), f"统一社会信用代码/纳税人识别号：{t['seller_tax_id']}", font=font(24), fill=ink)

    # 备注
    ny = vy + 168
    note = "本票为合成演示数据，不含真实交易信息" if spec["kind"] == "e_invoice" else "合成演示数据"
    d.text((m, ny), f"备注：{note}", font=font(22), fill=gray)
    d.text((m, H - 150), "开票人：演示用户", font=font(22), fill=gray)
    return img


def _upper_amount(v: float) -> str:
    """整数金额转中文大写，样本金额都取整，够用即可。"""
    digits = "零壹贰叁肆伍陆柒捌玖"
    units = ["", "拾", "佰", "仟", "万", "拾", "佰", "仟"]
    n = int(round(v))
    s = str(n)
    out = ""
    for i, ch in enumerate(s):
        pos = len(s) - i - 1
        out += digits[int(ch)] + units[pos] if ch != "0" else "零"
    out = out.rstrip("零")
    return out + "圆整"


# ────────────── 版式：出租车机打票 ──────────────
def draw_taxi(spec: dict) -> Image.Image:
    t = spec["truth"]
    W, H = 720, 1040
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    ink = (30, 30, 30)
    gray = (105, 105, 105)

    d.rectangle([24, 24, W - 24, H - 24], outline=(170, 170, 170), width=2)
    d.text((W / 2, 80), "出租汽车客运专用发票", font=font(32), fill=ink, anchor="mm")
    d.line([(48, 116), (W - 48, 116)], fill=gray, width=2)

    # 票号放最前、加粗放大：机打票上这两项是识别锚点
    d.text((56, 152), "发票代码", font=font(22), fill=gray)
    d.text((56, 186), "211001900001", font=font(30), fill=ink)
    d.text((W - 56, 152), "发票号码", font=font(22), fill=gray, anchor="ra")
    d.text((W - 56, 186), t["invoice_number"], font=font(30), fill=ink, anchor="ra")
    d.line([(48, 234), (W - 48, 234)], fill=gray, width=1)

    rows = [
        ("开票日期", t["issue_date"]),
        ("上车时间", "15:12"),
        ("下车时间", "15:47"),
        ("里程", "8.6 公里"),
        ("单价", "2.30 元/公里"),
        ("金额合计", f"￥{t['total_amount']:.2f}"),
        ("销方名称", t["seller_name"]),
        ("销方税号", t["seller_tax_id"]),
        ("购买方名称", t["buyer_name"]),
    ]
    y = 262
    for k, v in rows:
        d.text((56, y), k, font=font(23), fill=gray)
        d.text((230, y), str(v), font=font(25), fill=ink)
        y += 62

    d.line([(48, y + 14), (W - 48, y + 14)], fill=gray, width=1)
    d.text((W / 2, y + 62), "合成演示数据 · 非真实票据", font=font(18), fill=gray, anchor="mm")
    return img


# ────────────── 降质：模拟纸质扫描件 ──────────────
def degrade(img: Image.Image) -> Image.Image:
    w, h = int(img.width * 0.62), int(img.height * 0.62)
    out = img.resize((w, h), Image.LANCZOS).rotate(1.2, expand=True, fillcolor="white")
    rnd = random.Random(SEED)
    px = out.load()
    for _ in range(int(w * h * 0.05)):
        x, y = rnd.randrange(w), rnd.randrange(h)
        v = rnd.randint(150, 235)
        px[x, y] = (v, v, v)
    out = out.filter(ImageFilter.GaussianBlur(0.6))
    return out.convert("RGB")


def trim_blank(img: Image.Image, pad: int = 60) -> Image.Image:
    """裁掉票据四周大片白边，避免合成图上下半页空空、看起来不像真票。"""
    bg = Image.new("RGB", img.size, "white")
    mask = ImageChops.difference(img, bg).convert("L").point(lambda v: 255 if v > 12 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return img
    left, top, right, bottom = bbox
    return img.crop((
        max(0, left - pad), max(0, top - pad),
        min(img.width, right + pad), min(img.height, bottom + pad),
    ))


def main() -> None:
    ap = argparse.ArgumentParser(description="生成参赛用脱敏（合成）票据样本")
    ap.add_argument("--clean", action="store_true", help="生成前删除旧样本与 ground_truth.json")
    args = ap.parse_args()

    random.seed(SEED)
    if args.clean:
        for spec in FIXTURES:
            (HERE / spec["file"]).unlink(missing_ok=True)
        (HERE / "ground_truth.json").unlink(missing_ok=True)

    truth_all = {}
    for spec in FIXTURES:
        if spec["kind"] == "taxi":
            img = draw_taxi(spec)
        else:
            img = trim_blank(draw_invoice(spec))
        if spec["kind"] == "scan":
            img = degrade(img)

        out = HERE / spec["file"]
        if out.suffix.lower() == ".pdf":
            img.save(out, "PDF", resolution=200)
        elif out.suffix.lower() == ".jpg":
            img.save(out, "JPEG", quality=55)
        else:
            img.save(out, "PNG")
        truth_all[spec["file"]] = spec["truth"]
        print(f"  生成 {spec['file']}  {img.width}x{img.height}")

    with open(HERE / "ground_truth.json", "w", encoding="utf-8") as f:
        json.dump(truth_all, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"\n共 {len(truth_all)} 张 → {HERE}")
    print("ground_truth.json 已更新")


if __name__ == "__main__":
    main()
