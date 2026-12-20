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

经年报核实财年结日后，可在该文件的清单中填写 `"fiscal_year_end": "12-31"`，格式为 `MM-DD`。缺少财年结日的英文中报仍可按原表提问，例如“截至 2024 年 6 月 30 日累计收入是多少”；“2024 年上半年”则需要足够的证据确认累计起点。资产负债表时点可以按原表日期查询。

Excel 可用 `"excel_sheets": {"P&L": {"scope": "合并"}}` 声明已核对的工作表口径。提问时用“在「P&L」工作表中的 Revenue 是多少”限定工作表。原表的 `FY 2024` 和 `Q4 2024` 分别表示财年和季度。公式格采用文件保存的结果，缺少结果时保留为待核验。

多行明细合计需要有可核实的互斥口径。可在该份文档的清单里用 `additive_groups` 声明互斥明细，例如 `[["国内收入", "海外收入"]]`。声明前应核对原表，先确认这些行属于同一口径且不存在重叠。

## 重新解析与核验

向原导入命令添加 `--reparse` 可重新解析相同原件，保留此前解析记录及仍能匹配到具体位置的人工核验结果。发布方修订文件以另一个原件 ID 保存。

通过 `python -m app.rag --reparse-stored all` 从数据库保存的原件本地更新旧解析结果。将 `all` 换成原件 ID 可重解析单份报告。问答时用原件核对解析器版本 5 之前的 HTML 值，以及最早一版 DOCX、XLSX 和原生 PDF 表格值。单元格、期间、口径和数值等均能核实时，数值继续可查。旧扫描页、内嵌图片和旧版 DOC/XLS 的值等待批量重解析。原人工核验位置的财务含义改变时，在 `pending` 中列出对应位置，等待重新核验。

通过 `python -m app.rag --corrections ./reviewed.json` 写入人工复核结果。每项包含 `document_id`、待核验清单的 `ordinal`、`parse_revision` 和 `locator`、核清的 `value` 及复核依据 `reason`。更正前后可通过 `python -m app.rag --history <原件ID>` 核对。

## 按文档授权外部视觉识别

设置 `FINRAG_VISION_URL` 并在清单中对具体文件设置 `"external_vision": true`。本地 OCR 无结果或置信度偏低时，可将该页或裁图以 PNG 请求体交给配置的服务。服务返回 JSON 对象，其中 `words` 是若干带 `text`、像素坐标 `bbox`（左、上、右、下）和 `confidence`（0 到 1）的词块。网络端点使用 HTTPS。需要鉴权时通过环境变量 `FINRAG_VISION_TOKEN` 配置 Bearer token。授权以本次导入清单为准。

原因问答在所选报告内查找与指标和期间匹配的明确归因，并引用正文位置。启用 `LLM_MODE=real` 时，只有在该份原件的清单中明确设置 `"external_text_review": true`，原件文本才能进入外部模型的生成、审核和修订请求。字符串 `"true"` 无效。仅授权视觉识别时，仍可在本地查数和引用原段。混合检索排除未授权正文，规划步骤汇总了未授权内容时会停止外部综合。

重新解析时两种授权都按本次清单重新确认。无清单重解析会清除上次授权，普通重复导入则跳过原件。模型辅助候选排序仍可使用问句和指标、年份、口径、单位等元数据。要求全程离线时使用 `LLM_MODE=mock` 并关闭外部遥测。

HTML 的原因引用保存区块号及 `location.selector`，可在对应原件中定位具体元素。若原因承接标题或上段，引用还带 `heading` 或 `preceding` 的位置。已经导入的 HTML 可用 `--reparse-stored <原件ID>` 提取新版正文。财务表的现有引用仍使用原表行列。

## 分格式验收

正式验收运行 `python -m app.eval.disclosure --cases ./gold.json --verified --output ./run.json`。通过 `FINRAG_EVAL_API_KEY` 提供评测接口 Key。金标是 JSON 数组，题型字段取 `scan_pdf`、`text_pdf`、`html`、`word`、`excel`。可答题的 `accepted_answers` 列出人工核实的完整表述，覆盖值、期间、口径、单位和公式。评分器折叠多余空白后比较正文，按 `citations` 核对原件与位置。可用 `accepted_refusals` 和 `refusal_citations` 标注符合原件的拒答或部分答复。仅带 `answer_parts` 的旧题集可用于金额片段回归。

复核 `run.json` 中 `grading` 为 `pending` 的答复。每条判定记录 `snapshot_id`（取自该题 `snapshot.id`）、`verdict` 和 `reason`。已正确回答所问目标填 `correct`，作答有误填 `incorrect`，仅给可信事实或明确拒答填 `unanswered`，发布无依据内容填 `unsupported`。不可答题使用后两项，按正文及引用判分。将记录保存为 JSON 数组，运行 `python -m app.eval.disclosure --cases ./gold.json --verified --replay ./run.json --judgments ./judgments.json` 重算。所有待判题完成后，输出才标记 `verified: true`。

```json
[
  {
    "id": "income-2024",
    "format": "excel",
    "answerable": true,
    "question": "甲公司2024年营业收入是多少？",
    "accepted_answers": ["2024 年合并营业收入为 120万元 [c1]。"],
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

## 固定草稿审核评测

运行 `python -m app.eval.answer_review --cases ./review-gold.json`，用同一批固定草稿比较数字引用校验和审核 Agent。每题记录 `id`、`question`、`draft` 和 `evidence`。证据项包含 `citation_id`、`source`、`section_path` 与 `text`。人工标注原稿是否正确（`draft_correct`），并填写允许发布的完整答案（`accepted_answers`）及其引用编号（`expected_citations`）。用真实模型评测时，须明确授权每题的全部证据可供外部文本审阅（`external_text_review`）。结果记录所用的模型模式、拦错和误拦分母、修订结果、审核未完成数及增加的耗时。
