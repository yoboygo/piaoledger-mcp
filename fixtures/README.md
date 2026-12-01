# 脱敏样本包（合成数据）

> **这 5 张票是脚本画出来的，不是任何真实票据。**
> 票号、税号、公司名、金额、车牌全部虚构：税号统一以 `SYNTH` 开头，票号统一 `9999` 开头，
> 公司名统一「示例/样例」开头，备注里写明「合成演示数据」。
> 仓库里的真实样本（`samples/`）因含真实企业税号与行程信息，**不随仓库分发**。

## 用途

| 能做什么 | 不能做什么 |
|---|---|
| 在没有真实票据的情况下跑通「抽取 → 核验 → 导台账」全链路 | 不能用它的识别分宣称精度 / F1 |
| 验证 PDF 转图、图片格式适配、批量扫描去重、台账导出 | 不能代表真实票据的版式与噪声分布 |
| 单测与演示的可复现输入 | 不能替代 `eval_report_p2.json` 里的真实评测 |

合成图与真实票据分布差异极大（无印章、无倾斜拍摄、字体单一），识别分数没有统计意义。
真实指标见仓库根目录 `eval_report_p2.json`。

## 清单

| 文件 | 票种 | 覆盖的链路 |
|---|---|---|
| `合成_数电普票_0001.png` | 数电普票（20 位票号） | PNG 直接抽取 |
| `合成_数电专票_0002.pdf` | 数电专票（20 位票号） | PDF → PNG 转图降级链 |
| `合成_出租车票_0003.png` | 出租车机打票（8 位票号，无税额） | 缺税额字段的正常路径 |
| `合成_纸质专票扫描_0004.jpg` | 纸质专票（降质 JPEG） | 低分辨率 / 噪声 / 轻微倾斜 |
| `合成_免税普票_0005.png` | 免税普票（税额 `***`） | 税额为 null 的免税场景 |

`ground_truth.json` 为对应的 7 字段真值，格式与 `samples/ground_truth.json` 一致。

## 本机跑过一遍的结果（仅供参考，不是精度结论）

```
python3 eval_p2.py -i fixtures --gt fixtures/ground_truth.json
  → 5/5 抽取成功，micro-F1 90.9%

python3 batch_ledger.py fixtures /tmp/合成台账.csv
  → 5/5 写入台账，免税票与出租车票自动标注「缺: 税额」
```

两处已知偏差都是合成图特有的：出租车票的「金额合计」被模型当成了发票号码；
降质扫描件的购方/销方信息被串读（真实扫描件评测同样存在这一偏差）。
这两条不修，是因为改版式去凑分只会让样本更像玩具，反而失去验证价值。

## 用法

```bash
# 1. 重新生成（Pillow 绘制，无需联网、无需真实票据）
python3 fixtures/make_fixtures.py --clean

# 2. 跑全链路并和 ground_truth 对分（需要 LM Studio 已加载两个模型）
python3 eval_p2.py -i fixtures --gt fixtures/ground_truth.json

# 3. 只抽取不评分
python3 eval_p2.py -i fixtures

# 4. 转台账
python3 batch_ledger.py fixtures /tmp/合成台账.csv
```

## 依赖

- 生成脚本：`Pillow`（macOS 用系统 STHeiti 字体，Linux 走 Noto/WQY，Windows 走微软雅黑）
- 抽取：LM Studio + `MiniCPM-OCR-1.0` / `MiniCPM-V-4.7-1B`，见上一级 README
