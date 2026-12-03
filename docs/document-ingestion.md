# 导入财务披露文件并核对问答

准备 PostgreSQL/pgvector，安装项目依赖，确保入库 CLI 与 API 指向同一个 `PG_DSN`。真实财务表与合成研报共用数据库实例，分别保存财务证据和现有的 RAG 语料。

```powershell
python -m pip install -e ".[dev]"
python -m app.rag --directory ./disclosures --manifest ./disclosures.json
python -m app.main
```

目录递归扫描 PDF、HTML、Word 和 Excel。扫描及内嵌图片默认使用本地 OCR。旧版 `.doc`、`.xls` 需要 LibreOffice，请将 `soffice` 放到 PATH，或通过 `FINRAG_SOFFICE` 指定可执行文件。导入逐文件返回状态、原件 ID、表格数、披露值数，以及待核验的序号和位置。转换失败会记录到该文件的结果，批次继续处理。

清单按相对于导入目录的文件名配置，可用于明确主体、别名、发布方、披露日期和报表口径。相同文件内容按原件 ID 去重。回查报告预测时要提供披露日期。

```json
{
  "甲公司2024年年报.pdf": {
    "company": "甲公司",
    "aliases": ["甲股份"],
    "publisher": "甲公司管理层",
    "report_date": "2025-03-28",
    "external_vision": false
  }
}
```

逐档核对时可在问题中写完整文件名，或在现有 `POST /ask/sync` 和 `POST /ask` 请求中传 `document_id` 锁定版本。问法示例包括“甲公司 2024 年营业收入是多少”“甲公司 2024 年营收同比增长多少”。数值与表头位置分别在引用的 `location` 和 `location.headers` 中，网页引用面板也支持下载原件。尚无法辨清的值会保留位置，回答会指出缺的条件。

英文 HTML 财报可在文件清单中用 `"html_tables": {"17": {"scope": "合并", "currency": "USD"}}` 声明第 17 张顶层表经核实的口径和币种。表序号以导入原件为准，从 1 开始。数值单位还需原表的缩放说明，例如 `In millions`。指定章节时可用“2024 财年在 Income Statements 中的 Net income 是多少”，并核对引用里的表号、财年截止日和金额单位。

Excel 可用 `"excel_sheets": {"P&L": {"scope": "合并"}}` 声明已核对的工作表口径。提问时用“在「P&L」工作表中的 Revenue 是多少”限定工作表。原表的 `FY 2024` 和 `Q4 2024` 分别表示财年和季度。公式格采用文件保存的结果，缺少结果时保留为待核验。

多行明细合计需要有可核实的互斥口径。可在该份文档的清单里用 `additive_groups` 声明互斥明细，例如 `[["国内收入", "海外收入"]]`。声明前应核对原表，先确认这些行属于同一口径且不存在重叠。

## 重新解析与核验

向原导入命令添加 `--reparse` 可重新解析相同原件，保留此前解析记录及仍能匹配到具体位置的人工核验结果。发布方修订文件以另一个原件 ID 保存。

通过 `python -m app.rag --corrections ./reviewed.json` 写入人工复核结果。每个条目含 `document_id`、导入结果中的 `ordinal`、核清的 `value` 和复核依据 `reason`，例如数值读作 `"120万元"`。更正后可通过 `python -m app.rag --history <原件ID>` 查询读数之前和之后的记录。

## 按文档授权外部视觉识别

设置 `FINRAG_VISION_URL` 并在清单中对具体文件设置 `"external_vision": true`。本地 OCR 无结果或置信度偏低时，可将该页或裁图以 PNG 请求体交给配置的服务。服务返回 JSON 对象，其中 `words` 是若干带 `text`、像素坐标 `bbox`（左、上、右、下）和 `confidence`（0 到 1）的词块。网络端点使用 HTTPS。需要鉴权时通过环境变量 `FINRAG_VISION_TOKEN` 配置 Bearer token。授权以本次导入清单为准。

## 分格式验收

使用人工核对过的金标题运行 `python -m app.eval.disclosure --cases ./gold.json`。通过 `FINRAG_EVAL_API_KEY` 提供评测接口 Key。金标是 JSON 数组，题型字段取 `scan_pdf`、`text_pdf`、`html`、`word`、`excel`。可答题的 `answer_parts` 应标出决定对错的值、期间、口径、单位和公式，`citations` 列出对应的原件与定位。示例结构如下。

```json
[
  {
    "id": "income-2024",
    "format": "excel",
    "answerable": true,
    "question": "甲公司2024年营业收入是多少？",
    "answer_parts": ["2024 年营业收入", "120万元"],
    "citations": [
      {
        "source": "甲公司2024年年报.xlsx",
        "location": {"sheet": "合并利润表", "cell": "B3"}
      }
    ]
  }
]
```

评测输出每个格式的分子和分母，分母为 0 表示没有该类样本。`answerable_correctly` 的分母是全部可答题，答错和漏答都计入。阶段目标为该指标至少 90%，同时查看 `unanswerable_answered`，了解不可答题的误放情况。可参考[贵州茅台年报试点](eval/moutai-2025-pilot.md)、[海天味业半年报试点](eval/haitian-2024h1.md)、[中国建筑扫描页试点](eval/cscec-2025-scan.md)和[微软 HTML 年报试点](eval/msft-2024-html.md)。

解析效果取决于版式与图像质量。部分文字型 PDF 省略续表标记时，系统用相邻页、重复页眉和列位置判断是否沿用表头。图表取数须有明确的文本标签及数值归属。低置信度识别、无法确认的表头口径和缺失的公式缓存都会影响可答范围。

Excel 的修复用题集和留出结果见 [DHL 财务工作簿评测](eval/dhl-xlsx.md)。留出评测的题目和出处在改代码前固定，漏答和误放均按实际结果记录。
