# 中国建筑 2025 年报扫描件取数试点

样本来自[上交所披露的中国建筑 2025 年年度报告](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/listedinfo/announcement/c/new/2026-04-18/601668_20260418_25PB.pdf)第 149–150 页。它们对应财务报表印刷页码 11–12，两页均为扫描图像。评测使用保持原页内容的两页摘录，API 引用页 1–2 分别映射至原件第 149–150 页。

[固定题集](cscec-2025-scan.json)有 12 道可答题和 2 道不可答题。人眼核对原图上的期间、合并口径、数字、单位和位置。可答题覆盖带附注列、独立印出的人民币千元单位、括号负数、2024 年的重述列和以元/股披露的每股收益。不可答题要求未披露年份或母公司口径。评测使用本地 OCR 和 mock 模式，不调用外部视觉服务。

| 扫描 PDF 指标 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 可答题完全正确率 | 0/12 | 12/12 |
| 已作答题的完全正确率 | 无作答（0/0） | 12/12 |
| 不可答题误放率 | 0/2 | 0/2 |

初步拆分附注列和识别单位后，答对了 11 题。剩下一题把“基本每股收益”错匹配为“收益”。新增每股指标的精确匹配和行内单位处理后，才返回原表的元/股。回归测试也会验证口径来自标题，重述标记只作用于对应期间。红章遮挡时仅用局部图像重读标题，数字仍使用原图 OCR，引用定位保留原页坐标。

本试点达到 90% 阶段目标。它覆盖一份公开年报的两张扫描页，题集也参与了本次缺陷定位。完整年报的混合版面、其他报告和低质量扫描件仍需单独验收。

## 复现

下载原始报告并保存为 `CSCEC-2025.pdf`，SHA-256 为
`be7c5a9a87af23f0f08405942c4159aac7be9dbb72c6979da56b81e69f588815`。
使用现有 PDF 依赖提供的 `pypdfium2` 从原件复制两页。原始报告放在导入目录之外。

```powershell
@'
from pathlib import Path
import pypdfium2 as pdfium

folder = Path("disclosures")
folder.mkdir(exist_ok=True)
with pdfium.PdfDocument("CSCEC-2025.pdf") as report, pdfium.PdfDocument.new() as sample:
    sample.import_pages(report, pages=[148, 149])
    sample.save(folder / "CSCEC-2025-pp149-150.pdf")
'@ | python -
```

在 `disclosures.json` 声明摘录主体。

```json
{"CSCEC-2025-pp149-150.pdf": {"company": "中国建筑"}}
```

使用独立测试库，让导入命令和本地 API 指向同一 `PG_DSN`，并设置 `EMBEDDING_MODE=mock` 和 `LLM_MODE=mock`。若 API 启用鉴权，配置 `FINRAG_EVAL_API_KEY`。

```powershell
python -m app.rag --directory ./disclosures --manifest ./disclosures.json --reparse
python -m app.eval.disclosure --cases ./docs/eval/cscec-2025-scan.json
```
