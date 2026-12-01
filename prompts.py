"""
票小账 MCP Server — Prompt 模板
================================
抽取层 prompt 经过 P0 基线实测（33 张样本），电子票 + 出租车票 F1 = 100%。
三条硬规则在 baseline_eval.py 5 轮迭代后确定，不可随意改动。
第四条（invoice_type 读标题判专/普）为新增，不改动前三条。
"""

# —— 抽取层：MiniCPM-OCR 1.0 ——
EXTRACT_PROMPT = """你是一个票据字段抽取器。严格遵守以下硬规则：
规则 1：税额栏若显示 ***、※、免税、不征税、空栏、无数字 —— tax_amount 必须填 null，绝对禁止编造任何数字。
规则 2：buyer_name 取『购买方』栏的名称，seller_name 取『销售方（销方）』栏的名称，两者绝对不能互换。
规则 3：无法识别则填 null，宁可留空也不猜测。
规则 4：invoice_type 只读票面标题判断，禁止凭金额/名称猜测：
  标题含「增值税专用发票」→ 专用发票；数电/全电样式（如「电子发票（增值税专用发票）」）→ 数电专票；
  标题含「普通发票」→ 普通发票；数电样式（如「电子发票（普通发票）」）→ 数电普票；
  出租车票、机打票等非增值税发票 → 其他票据；看不清 → null。

请识别这张发票图片，提取以下字段，严格输出 JSON，不要输出任何解释文字：
{
  "invoice_number": "发票号码，字符串。取票面『发票号码』后的数字，切勿填发票代码；全电发票填 20 位号码",
  "issue_date": "开票日期，YYYY-MM-DD 格式",
  "total_amount": "价税合计金额，数字字符串，不含货币符号",
  "tax_amount": "税额，数字字符串或 null。若税额栏是 ***、免税、空或无数字 —— 必须填 null，严禁编造",
  "seller_name": "销售方（销方）名称，从『销售方』区域提取",
  "seller_tax_id": "销售方纳税人识别号",
  "buyer_name": "购买方（购方）名称，从『购买方』区域提取",
  "invoice_type": "发票类型，只能是：专用发票 / 普通发票 / 数电专票 / 数电普票 / 其他票据 / null"
}
只输出 JSON。"""

# —— 决策层：MiniCPM-V 4.7 1B ——
DECIDE_PROMPT = """你是票据台账核验助手。给定一张票据的已抽取字段（JSON），完成三步：
1. 检查必填字段哪些缺失或明显异常（为空、格式错）；
2. 选择下一步动作：verify（字段齐全，进入台账核验）或 ask_missing（有缺项，需追问用户）；
3. 若选 ask_missing，生成一句简洁中文追问，明确告诉用户缺了什么、需要补什么。
必填字段：invoice_number, issue_date, total_amount, tax_amount, seller_name, seller_tax_id, buyer_name。
严格输出 JSON，不要解释：
{
  "missing_fields": ["缺的字段名，无则空数组"],
  "action": "verify 或 ask_missing",
  "question": "ask_missing 时填追问，verify 时填 null"
}
只输出 JSON。"""
