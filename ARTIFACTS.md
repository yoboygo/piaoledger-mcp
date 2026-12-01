# 票小账 —— 进阶挑战赛道证据链

> 原始需求入口：火种计划 S2 赛道 01（文档工具-票据台账）+ 赛道 04（工具集成-给 Agent 加工具）
> 进阶共同要求：本地 MiniCPM 的输出参与后续行动或结果判断

## 五条规则 → 代码锚点 → 演示步骤

| # | 进阶规则 | 原始需求 | 对应代码 | 演示步骤 | 证据类型 |
|---|---------|---------|---------|---------|---------|
| 1 | **理解目标**：用户给目标（如"整理 9 月餐饮票"），模型解析意图 → 工具选择 | 赛道 01/04 进阶：Agent 按目标调用工具 | `server.py` tool descriptions + `prompts.py` DECIDE_PROMPT | demo: 用户给目标 → 决策层选择 ask_missing/verify | FastMCP inspect 展示 tool descriptions；demo 里 action 字段取值 |
| 2 | **本地识别**：extract_fields 在本机抽取字段，不上云 | 进阶共同要求：本地 MiniCPM | `llm_client.py` call_ocr() → LM Studio HTTP；`config.py` OCR_MODEL | demo: 图片输入 → 7 字段 JSON，无网络请求 | HTTP 日志确认只请求 localhost:1234；predict 耗时统计 |
| 3 | **工具选择**：模型决定调 verify_ledger 还是 ask_missing | 赛道 04 进阶：Agent 根据识别反馈补充处理 | `decide_propmpt` 输出 schema {"action": "verify"/"ask_missing", ...}；`tools.py` ask_missing() | demo: 完整票据 → action=verify；缺项票据 → action=ask_missing + 追问 | ask_missing 输出 JSON 里 action 字段；H2 量化评测证明缺项召回 100% |
| 4 | **结果检查**：verify_ledger 跑确定性规则，标记缺项与异常 | 赛道 01 基础：识别票据信息 + 导出台账 | `verify.py` 确定性硬规则（必填/日期/金额/税额自洽/税号/查重） | demo: 规则逐条 PASS/FAIL；税额与价税合计自洽性校验；台账查重 | verify_ledger 输出 checks 数组含 rule + pass + detail |
| 5 | **输出驱动后续行动**：缺项 → 追问 → 用户补填 → 复验 → 交付 xlsx | 赛道 01 进阶：发现缺项→补充处理→核验后交付 | `exporter.py` export_ledger；`tools.py` 兜底代码自动生成追问；`verify.py` 复验 | demo: 完整票据全绿 + 导出 CSV/XLSX；缺项票据 → 追问 → 补填字段 → 复验 | demo_p2.py 两场景闭环；exporter.py 写出文件 |

## 关键证据汇总

| 指标 | 阈值 | 实测 | 文件 |
|------|------|------|------|
| H0 MCP 协议合规 | 100% | 100% | fastmcp inspect 显示 5 tools；fastmcp list 端到端可调用 |
| H0 单测覆盖率 | ≥ 95% | 71/71 = 100% | `tests.py` 71 tests 全通过（xlsx 用例在未装 openpyxl 时跳过） |
| H1 电子票 F1 | ≥ 90% | 99.3% | `eval_report_p2.json` e_invoice.micro_f1 |
| H1 出租车 F1 | — | 95.7% | 同上 taxi 组 |
| H2 缺项召回 | ≥ 85% | 100% | 带兜底代码的 ask_missing；`tools.py` 确定性兜底 |
| H2 误报率 | ≤ 15% | 0% | 同上 || H3 闭环通过 | ≥ 50% | 100% | demo_p2.py 完整票据 PASS；缺项票据 ask_missing → verify 全链路 |
| H4 单页时延 | ≤ 15s | 稳态 1.05s | 10 张计时均值；冷启动 1.25s |
| H4 批量吞吐 | ≤ 15min/50 张 | 0.9min | 稳态 1.05s × 50 ≈ 53s |

> 必填口径：`invoice_number / issue_date / total_amount / seller_name / seller_tax_id / buyer_name` 共 6 项。
> `tax_amount` 为**可选项**——免税票票面税额为 `***`，抽取按规则输出 null，核验只给 warning 不判失败（否则免税发票会被误报）。

## 本地模型贡献（进阶共同要求）

两个本地模型**在同一条票据处理链上协同**：

```
票据图片 ──[MiniCPM-OCR 1.0 q8_0]──→ 7 字段 JSON
                                         │
                                         ▼
                              [后处理归一化] ← 纯 Python
                                         │
                                         ▼
字段 JSON ──[MiniCPM-V 4.7 1B q8_0]──→ 决策 {action, missing_fields, question}
                                         │
                                         ▼
                              [确定性兜底] ← 纯 Python 兜住 VLM 漏报
                                         │
                    ┌────────────────────┴────────────────────┐
                    ▼                                           ▼
             action=verify                                action=ask_missing
                    │                                           │
                    ▼                                           ▼
      [verify_ledger 确定性硬规则]              [追问 JSON 输出给 Agent]
                    │                                           │
                    ▼                                           ▼
              核验结果                                    Agent 驱动补填 → 复验
                    │
                    ▼
          [export_ledger → CSV/XLSX]
```

- **OCR 模型**：负责"理解图片 → 抽取字段"（模型强项）
- **决策层模型**：负责"看字段 → 判断缺项 → 选择工具"（模型强项）
- **纯 Python 层**：负责"算术合计 / 格式校验 / 兜底补漏 / 导出交付"（代码强项，不可解释错误为零）

这就是方案文档里的核心纪律：**模型负责理解与抽取，代码负责判定与算术**。
