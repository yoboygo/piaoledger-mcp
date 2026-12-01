"""
票小账 MCP Server — 配置
=========================
本地推理服务由 LM Studio 承载，默认 http://localhost:1234/v1（OpenAI 兼容）。
两个模型需提前加载：抽取层用 MiniCPM-OCR 1.0 q8_0，决策层用 MiniCPM-V 4.7 1B q8_0。

所有配置可用环境变量覆盖，未设置时使用默认值：
    PIAOLEDGER_LLM_BASE      推理服务地址
    PIAOLEDGER_OCR_MODEL     抽取层模型 id
    PIAOLEDGER_DECISION_MODEL 决策层模型 id
    PIAOLEDGER_TIMEOUT       单张推理超时（秒）
"""

import os

# === LM Studio 推理服务 ===
LLM_BASE = os.getenv("PIAOLEDGER_LLM_BASE", "http://localhost:1234/v1")
OCR_MODEL = os.getenv("PIAOLEDGER_OCR_MODEL", "minicpm-ocr-1_0@q8_0")          # 抽取层：视觉 OCR
DECISION_MODEL = os.getenv("PIAOLEDGER_DECISION_MODEL", "minicpm-v-4_7-1b@q8_0")  # 决策层：判断缺项 + 生成追问

TIMEOUT = int(os.getenv("PIAOLEDGER_TIMEOUT", "120"))  # 单张推理超时（秒）

# === 票据字段 ===
# 五层架构：模型负责理解与抽取，代码负责判定与算术。
# 必填字段用于决策层判断缺项、verify_ledger 判断齐全度。
# 注意：tax_amount 不列为必填——免税票票面税额是 ***，模型按规则输出 null 属正常；
# 缺税额时 verify_ledger 给 warning 提示人工确认，而不是判台账不通过。
REQUIRED_FIELDS = [
    "invoice_number",   # 发票号码
    "issue_date",       # 开票日期
    "total_amount",     # 价税合计
    "seller_name",      # 销方名称
    "seller_tax_id",    # 销方税号
    "buyer_name",       # 购方名称
]
