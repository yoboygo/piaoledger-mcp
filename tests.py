#!/usr/bin/env python3
"""
票小账 PiaoLedger —— 单测套件
==============================
纯标准库 unittest，零依赖（不装 pytest 也能跑）。
聚焦 verify.py（10 条确定性规则）、postprocess.py（归一化）、tools.py（mock LLM）。
运行: python tests.py
"""

import sys
import os
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from verify import verify_ledger, _is_valid_tax_id, _is_valid_date, _safe_float
from postprocess import normalize_fields, _normalize_date
from tools import ask_missing, classify_document
from exporter import derive_columns, export_ledger, DERIVED_ORDER, DERIVED_ALIASES
from converter import _title_to_type, pdf_title_type


# ────────────── postprocess ──────────────
class TestPostprocess(unittest.TestCase):
    def test_tax_null_symbols(self):
        for v in ["***", "※※※", "免税", "不征税", "*** ※ ※"]:
            r = normalize_fields({"tax_amount": v})
            self.assertIsNone(r["tax_amount"], f"{v!r} 应归为 null")

    def test_tax_normal_unchanged(self):
        r = normalize_fields({"tax_amount": "10.13"})
        self.assertEqual(r["tax_amount"], "10.13")

    def test_buyer_wu_to_none(self):
        r = normalize_fields({"buyer_name": "无"})
        self.assertIsNone(r["buyer_name"])

    def test_buyer_normal_unchanged(self):
        r = normalize_fields({"buyer_name": "北京恒天智信"})
        self.assertEqual(r["buyer_name"], "北京恒天智信")

    def test_date_normalization_chinese(self):
        self.assertEqual(_normalize_date("2023年03月11日"), "2023-03-11")
        self.assertEqual(_normalize_date("2023 年 03 月 11 日"), "2023-03-11")

    def test_date_normalization_slash(self):
        self.assertEqual(_normalize_date("2023/3/11"), "2023-03-11")

    def test_date_already_iso(self):
        self.assertEqual(_normalize_date("2023-03-11"), "2023-03-11")

    def test_date_pad_single_digit(self):
        self.assertEqual(_normalize_date("2023-3-1"), "2023-03-01")


# ────────────── invoice_type 归一 ──────────────
class TestInvoiceTypeNorm(unittest.TestCase):
    def test_special_plain(self):
        self.assertEqual(normalize_fields({"invoice_type": "增值税专用发票"})["invoice_type"], "专用发票")
        self.assertEqual(normalize_fields({"invoice_type": "增值税普通发票"})["invoice_type"], "普通发票")

    def test_digital_variants(self):
        self.assertEqual(
            normalize_fields({"invoice_type": "电子发票（增值税专用发票）"})["invoice_type"], "数电专票")
        self.assertEqual(
            normalize_fields({"invoice_type": "电子发票（普通发票）"})["invoice_type"], "数电普票")

    def test_transport_and_null(self):
        self.assertEqual(normalize_fields({"invoice_type": "出租车票"})["invoice_type"], "旅客运输票")
        self.assertIsNone(normalize_fields({"invoice_type": "看不清"})["invoice_type"])


# ────────────── verify 辅助函数 ──────────────
class TestVerifyHelpers(unittest.TestCase):
    def test_tax_id_18_digits(self):
        self.assertTrue(_is_valid_tax_id("91110105MA00E5U75F"))

    def test_tax_id_15_digits(self):
        self.assertTrue(_is_valid_tax_id("11010190000000X"))

    def test_tax_id_too_short(self):
        self.assertFalse(_is_valid_tax_id("12345"))

    def test_tax_id_with_lowercase(self):
        self.assertTrue(_is_valid_tax_id("91110105ma00e5u75f"))  # 自动大写

    def test_date_iso_valid(self):
        self.assertTrue(_is_valid_date("2023-03-11"))

    def test_date_iso_invalid(self):
        self.assertFalse(_is_valid_date("2023/03/11"))  # 不归一化，只认 YYYY-MM-DD
        self.assertFalse(_is_valid_date(None))
        self.assertFalse(_is_valid_date(""))

    def test_safe_float(self):
        self.assertEqual(_safe_float("41.50"), 41.50)
        self.assertEqual(_safe_float("￥68,500.00元"), 68500.00)
        self.assertEqual(_safe_float(None), None)
        self.assertEqual(_safe_float("abc"), None)
        self.assertEqual(_safe_float(41), 41.0)


# ────────────── verify_ledger 主逻辑 ──────────────
class TestVerifyLedger(unittest.TestCase):
    SAMPLE = {
        "invoice_number": "71987364",
        "issue_date": "2023-02-10",
        "total_amount": "179.00",
        "tax_amount": "10.13",
        "seller_name": "川成元（北京）餐饮管理有限公司",
        "seller_tax_id": "91110228MA01A5RLXY",
        "buyer_name": "北京恒天智信科技有限公司",
    }

    def test_complete_invoice_passes(self):
        r = verify_ledger(self.SAMPLE)
        self.assertTrue(r["pass"])
        self.assertEqual(r["stats"]["n_passed"], 1)
        self.assertEqual(r["stats"]["n_failed"], 0)

    def test_missing_buyer_fails(self):
        inv = dict(self.SAMPLE); inv.pop("buyer_name")
        r = verify_ledger(inv)
        self.assertFalse(r["pass"])
        self.assertIn("buyer_name", r["missing_fields"])

    def test_missing_date_fails(self):
        inv = dict(self.SAMPLE); inv.pop("issue_date")
        r = verify_ledger(inv)
        self.assertFalse(r["pass"])
        self.assertIn("issue_date", r["missing_fields"])

    def test_bad_date_format_fails(self):
        inv = dict(self.SAMPLE); inv["issue_date"] = "2023/02/10"
        r = verify_ledger(inv)
        self.assertFalse(r["pass"])

    def test_tax_id_bad_fails(self):
        inv = dict(self.SAMPLE); inv["seller_tax_id"] = "NOTAX"
        r = verify_ledger(inv)
        self.assertFalse(r["pass"])

    def test_invoice_number_missing_fails(self):
        inv = dict(self.SAMPLE); inv.pop("invoice_number")
        r = verify_ledger(inv)
        self.assertFalse(r["pass"])

    def test_zero_tax_valid(self):
        inv = dict(self.SAMPLE); inv["tax_amount"] = "0.00"
        r = verify_ledger(inv)
        # 税额为 0 且 total 有值，不应触发 tax_plus_net 规则（因为 total - 0 = total >= 0）
        # 仅当 tax 为 None 时才是缺项
        self.assertTrue(r["pass"])

    def test_invalid_amount_fails(self):
        inv = dict(self.SAMPLE); inv["total_amount"] = None
        r = verify_ledger(inv)
        self.assertFalse(r["pass"])

    def test_duplicate_detection(self):
        r = verify_ledger([self.SAMPLE, self.SAMPLE])
        self.assertFalse(r["pass"])
        self.assertEqual(r["stats"]["n_duplicates"], 1)
        self.assertTrue(any("duplicate" in c["checks"][0]["rule"] for c in r["checks"]
                           if c.get("invoice_index") is None))

    def test_multiple_valid_pass(self):
        r = verify_ledger([self.SAMPLE, self.SAMPLE])
        # 只有重复导致 fail
        self.assertFalse(r["pass"])

    def test_empty_input_fails(self):
        r = verify_ledger([])
        self.assertFalse(r["pass"])

    def test_single_dict_vs_list(self):
        # dict 输入应自动转 list
        r1 = verify_ledger(self.SAMPLE)
        r2 = verify_ledger([self.SAMPLE])
        self.assertEqual(r1["pass"], r2["pass"])
        self.assertEqual(r1["stats"]["n_invoices"], r2["stats"]["n_invoices"])


# ────────────── ask_missing（mock LLM）─ ──────────────
class TestAskMissing(unittest.TestCase):
    def _fake_decision(self, fields):
        """模拟 MiniCPM-V：seller 有值时误判 buyer 不缺。"""
        result = {"missing_fields": [], "action": "verify", "question": None}
        # LLM 只检查了 tax_amount 和 seller_tax_id，漏了 buyer_name
        for f in ("tax_amount", "seller_tax_id"):
            if fields.get(f) is None:
                result["missing_fields"].append(f)
                result["action"] = "ask_missing"
                result["question"] = f"缺 {f}"
        return result

    def test_deterministic_fallback_adds_buyer(self):
        """LLM 漏报 buyer_name 时，兜底代码应补回来。"""
        broken = {
            "invoice_number": "12345678",
            "issue_date": "2023-01-01",
            "total_amount": "100.00",
            "tax_amount": None,
            "seller_name": "X",
            "seller_tax_id": "91110000MA0000000A",
            # buyer_name 缺失
        }
        with patch("tools.call_decision", return_value=self._fake_decision(broken)):
            result = ask_missing(broken)
        decision = result["per_invoice"][0]["decision"]
        self.assertIn("buyer_name", decision["missing_fields"])  # 兜底补回来了
        self.assertIn("tax_amount", decision["missing_fields"])

    def test_complete_invoice_stays_verify(self):
        complete = {
            "invoice_number": "12345678",
            "issue_date": "2023-01-01",
            "total_amount": "100.00",
            "tax_amount": "13.00",
            "seller_name": "X",
            "seller_tax_id": "91110000MA0000000A",
            "buyer_name": "Y",
        }
        fake = {"missing_fields": [], "action": "verify", "question": None}
        with patch("tools.call_decision", return_value=fake):
            result = ask_missing(complete)
        decision = result["per_invoice"][0]["decision"]
        self.assertEqual(decision["action"], "verify")
        self.assertEqual(decision["missing_fields"], [])


# ────────────── 字符串 null 泄漏（Bug 修复回归）──────────────
class TestSentinelNormalization(unittest.TestCase):
    def test_string_null_to_none(self):
        for v in ["null", "NULL", "None", "n/a", "-", "—", "无"]:
            self.assertIsNone(normalize_fields({"tax_amount": v})["tax_amount"], v)

    def test_sentinel_all_fields(self):
        r = normalize_fields({"seller_tax_id": "null", "buyer_name": "-", "invoice_number": "None"})
        self.assertIsNone(r["seller_tax_id"])
        self.assertIsNone(r["buyer_name"])
        self.assertIsNone(r["invoice_number"])

    def test_numeric_not_sentinel(self):
        self.assertEqual(normalize_fields({"total_amount": "0.00"})["total_amount"], "0.00")


class TestVerifyNullString(unittest.TestCase):
    def test_null_string_tax_counts_missing(self):
        inv = {
            "invoice_number": "12345678", "issue_date": "2023-01-01",
            "total_amount": "100.00", "tax_amount": "null",
            "seller_name": "X", "seller_tax_id": "91110000MA0000000A", "buyer_name": "Y",
        }
        r = verify_ledger(inv)
        self.assertFalse(r["pass"])
        self.assertIn("tax_amount", r["missing_fields"])


# ────────────── 文档类型分类 ──────────────
class TestClassifyDocument(unittest.TestCase):
    def test_itinerary_by_filename(self):
        f = {"invoice_number": "17695676886", "total_amount": "33.80"}
        self.assertEqual(classify_document(f, "【旅程易到】高德打车电子行程单.pdf")["doc_type"], "itinerary")

    def test_real_invoice_kept(self):
        f = {"invoice_number": "43418596", "seller_tax_id": "91530112799862049E"}
        self.assertEqual(classify_document(f, "【旅程易到-1个行程】高德打车电子发票.pdf")["doc_type"], "invoice")

    def test_noisy_taxi_kept_as_invoice(self):
        f = {"invoice_number": "133011940519", "seller_tax_id": "AT3888",
             "seller_name": "浙江省杭州市出租车行业"}
        self.assertEqual(classify_document(f, "859c.jpg")["doc_type"], "invoice")


# ────────────── 派生列（报销归类 / 进项抵扣 / 对账）──────────────
class TestDerivedColumns(unittest.TestCase):
    EINV = {
        "invoice_number": "26112000002522289631", "issue_date": "2026-06-22",
        "total_amount": "5629.00", "tax_amount": "647.58",
        "seller_name": "北京朝酿暮饮商贸有限公司", "seller_tax_id": "91110112MA7FF06462",
        "buyer_name": "宋健龙（个人）",
    }

    def test_e_invoice_type_and_rate(self):
        d = derive_columns(self.EINV)
        self.assertEqual(d["invoice_type"], "数电发票")
        self.assertEqual(d["tax_rate"], "13%")
        self.assertEqual(d["expense_category"], "货物采购")

    def test_taxi_transport(self):
        inv = {"invoice_number": "133011940519", "total_amount": "255.00",
               "tax_amount": "3.75", "seller_name": "浙江省杭州市出租车行业",
               "seller_tax_id": "AT3888"}
        d = derive_columns(inv)
        self.assertEqual(d["invoice_type"], "旅客运输票")
        self.assertEqual(d["expense_category"], "交通")
        self.assertEqual(d["deduction_hint"], "可计算抵扣（旅客运输）")

    def test_catering(self):
        d = derive_columns({"seller_name": "北京七只虾餐饮有限公司",
                            "total_amount": "256.00", "tax_amount": "2.53"})
        self.assertEqual(d["expense_category"], "餐饮")

    def test_tax_free(self):
        d = derive_columns({"total_amount": "100.00", "tax_amount": None,
                            "seller_name": "X"})
        self.assertEqual(d["tax_rate"], "")
        self.assertEqual(d["deduction_hint"], "不可抵扣（免税/无税额）")

    def test_reconcile_key(self):
        d = derive_columns(self.EINV)
        self.assertEqual(d["reconcile_key"], "北京朝酿暮饮商贸有限公司|5629.00|2026-06-22")

    def test_deduction_from_extracted_type(self):
        base = {"total_amount": "113.00", "tax_amount": "13.00", "seller_name": "某科技有限公司"}
        self.assertEqual(derive_columns({**base, "invoice_type": "数电专票"})["deduction_hint"],
                         "可抵扣（专用发票）")
        self.assertEqual(derive_columns({**base, "invoice_type": "数电普票"})["deduction_hint"],
                         "不可抵扣（普通发票）")

    def test_deduction_taxi_overrides_type(self):
        d = derive_columns({"invoice_type": "数电普票", "seller_name": "某某出租汽车有限公司",
                            "total_amount": "100.00", "tax_amount": "3.00"})
        self.assertEqual(d["deduction_hint"], "可计算抵扣（旅客运输）")

    def test_digital_upgrade_from_20digit(self):
        d = derive_columns({"invoice_number": "26112000002522289631", "invoice_type": "普通发票",
                            "total_amount": "5629.00", "tax_amount": "647.58", "seller_name": "某商贸公司"})
        self.assertEqual(d["invoice_type"], "数电普票")
        self.assertEqual(d["deduction_hint"], "不可抵扣（普通发票）")

    def test_export_headers_and_rows(self):
        r = export_ledger([self.EINV], output_path=None)
        for k in DERIVED_ORDER:
            self.assertIn(DERIVED_ALIASES[k], r["headers"])
        self.assertEqual(len(r["rows"][0]), len(r["headers"]))


# ────────────── PDF 文本层判定发票类型 ──────────────
class TestPdfTitleType(unittest.TestCase):
    def test_digital_special(self):
        self.assertEqual(_title_to_type("电子发票（增值税专用发票） 发票号码：2631..."), "数电专票")

    def test_digital_general(self):
        self.assertEqual(_title_to_type("电子发票（普通发票） 发票号码：2611..."), "数电普票")

    def test_plain_special_and_general(self):
        self.assertEqual(_title_to_type("增值税专用发票 发票代码：0110"), "专用发票")
        self.assertEqual(_title_to_type("增值税普通发票 发票代码：0110"), "普通发票")

    def test_taxi_before_special(self):
        # 出租汽车票写作「出租汽车专用发票」，不能被误判成增值税专票
        self.assertEqual(_title_to_type("北京市出租汽车专用发票"), "旅客运输票")

    def test_itinerary_and_none(self):
        self.assertEqual(_title_to_type("高德打车电子行程单 报销金额请以发票为准"), "其他票据")
        self.assertIsNone(_title_to_type(""))
        self.assertIsNone(_title_to_type("看不清"))

    def test_non_pdf_returns_none(self):
        self.assertIsNone(pdf_title_type("/tmp/not_a.pdf.png"))


if __name__ == "__main__":
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__]))
    # 退出码：有失败就非零
    sys.exit(0 if result.wasSuccessful() else 1)
