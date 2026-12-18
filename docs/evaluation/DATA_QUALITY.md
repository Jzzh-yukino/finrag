# FinRAG 数据质量与离线解析可靠性评估（DATA_QUALITY）

> **数据来源**：源码审计（`app/rag/corpus.py`, `chunker.py`, `fact_extract.py`, `store.py`, `app/rag/documents/*`）、隔离故障注入实测（`evaluation/results/financial_fault_results.json`, `evaluation/results/retrieval_ablation.json`）以及仓库存档试点记录（`docs/eval/*.md`）。

---

## 1. 数据资产盘点与覆盖率失衡

当前项目存在“合成数据规模大、真实财报样本极薄且高度特化”的结构性失衡：

| 数据源 | 规模与格式 | 标注来源 | 在生产链路中的可用能力 | 真实覆盖盲区 |
| --- | --- | --- | --- | --- |
| Stack A 合成研报 (`corpus.py`) | 200 公司 × 5 年 = 1,000 篇 / 8,000 块 / 9,000 事实（Markdown） | `synthetic_corpus_registry` | 向量 + BM25 + 聚合 + RAG 生成与审核 | 固定 5 行业、6 正文指标 + 3 分业务；无负毛利、无合并/母公司、无币种差异、无跨年重述、无多级附注 |
| 真实文字 PDF 试点 | 贵州茅台 2025（7 题）、海天味业 2024H1（13 题） | 人工核对原件（兼用于缺陷定位） | 仅 Stack B 查数 | 仅 2 份 A 股报告；均先发现缺陷再定向补丁后达 100% |
| 真实扫描 PDF 试点 | 中国建筑 2025 **仅摘录 2 页**（14 题） | 人工核对原图（兼用于缺陷定位） | 仅 Stack B 查数 | 未测整本年报（数百页扫描混合版面）、低 DPI/倾斜/双栏/复杂跨页表 |
| 真实 Excel 试点 | DHL 2024（16 题调优）、DHL 2023（16 题留出） | 人工核对原表 | 仅 Stack B 查数 | 同一发行人同模板；2023 留出首跑即降至 **9/12（75%）**，随后打补丁才回 12/12 |
| 真实 HTML 试点 | MSFT 2024（仅表 #17，16 题）、Alphabet Q2（12 题）& Q4（14 题） | 人工核对原表 + 手工 `--manifest` | 仅 Stack B 查数 | 需手工指定表号、口径和 `currency="USD"`；首次接触全部 **0/12、0/8、0/10** |
| 真实 Word (`.docx`/`.doc`) | **0 份真实文档评测** | 无（仅合成单测 + 本次隔离实测） | 仅 Stack B 查数 | 从未在真实年报/债券募集说明书/审计报告 Word 上验收 |
| SEC 120 题审核集 | 6 家美股 10-K 摘录文本证据（120 题） | **Codex 判分，无独立人工盲标** | 仅测生成后审核（固定证据） | 不覆盖二进制解析与检索召回 |

**关键结论**：仓库从未对**未见过的跨发行人真实文档**进行过无调参盲测。每个已试点格式在首次接触时均为 **0%** 或 **72.7%-75%**，需通过“硬编码正则 + 手工 manifest”补丁才能达到报告中的 100%。

---

## 2. 离线解析与抽取核心缺陷（源码 + 实测证据）

### 2.1 Stack B 多格式解析的硬编码过拟合

1. **HTML 表格与币种硬编码** (`app/rag/documents/tables.py:62-67,187-197`, `catalog.py:358-367`)
   - `_HTML_ROW_GROUPS` 硬编码微软/美股利润表行组：`{"revenue": {"product", "service and other"}, "cost of revenue": ..., "earnings per share": {"basic", "diluted"}}`；若换成其他公司行组（如 `"net sales": {"products", "services"}` 或中文缩进子项 `"其中：线上销售"`），层级归属丢失。
   - `html_tables` 校验仅接受 `currency in ("", "USD")`，**港币（HKD）、欧元（EUR）、日元（JPY）、英镑（GBP）HTML 报表无法配置**。
   - **实测 (`F-UNIT-03`)**：导入含 `Unit: HK$ million` 的 `PacificHoldings-2024.html`，2 个单元格全部 `missing_unit_values=2`，查询被拒（`缺少 2024 年Revenue的金额单位`）。
2. **Excel 单位解析硬编码 DHL 欧元格式** (`tables.py:54-56,200-207`)
   - `_worksheet_units()` 仅识别 `_EXCEL_EURO_MILLIONS`（`€ 000,000s` → `百万欧元`）。
   - **实测 (`F-UNIT-04`)**：导入 `天枢电子2024财报.xlsx` 中含 `Consolidated Summary ($ in millions)` 的 `USD Summary` 工作表，2 个数值全部丢失单位（`missing_unit_values=2`），查询失败。
   - **正面验证 (`F-UNIT-05`)**：同一工作表中，有缓存的 `125000万元` 正确解析，未缓存公式 `=B4*B5` 被准确标记 `uncertain=True` 并拒答（`原文读数待核验`），无静默编造。
3. **展望/预测表口径丢失** (`tables.py:326-329`, `query.py:38`)
   - **实测 (`F-FORE-01`, `F-FORE-02`)**：导入 `星辰科技2024年报.html` 中标题为 `<h2>业绩展望</h2>` 的预测表（140.00亿元），因表头未重复写“合并”，`tables.py` 赋予 `scope=""`（`missing_scope_values=1`），`_usable()` 将该表静默过滤，导致“查已披露管理层预测”与“查实际值给出仅查到预测提示”两条路径均失败。
4. **PDF 解析脆弱点** (`app/rag/documents/pdf.py`, `vision.py`)
   - 隐式跨页续表条件严苛（`pdf.py:241-247`）：要求上页表底 `bottom >= 0.86 * height`、本页表顶 `top <= 0.16 * height`、列边界误差 `<= 6pt`、且页眉逐行完全一致（仅允许 `x/y` 页码递增）。任何跨页脚注、小计栏宽变化或栏数错位都会中断续表。
   - 扫描件 `vision.py::layout()`（L137-144）要求表头年份占满该行右侧所有列（`years == list(range(years[0], len(line)))`），若右侧多出“同比增减%”“占比%”列，整张表的列锚点识别直接退化为空！
   - 扫描件 OCR（`vision.py:38-53`）以单框置信度 `< 0.9` 判 `uncertain`，且 `pdf.py:108` 固定 `144 DPI` 渲染，对小字号财务附注和小数点/负号极易低置信或漏识。
   - 图像提取 `chart_values()`（`vision.py:242-267`）仅匹配人工规范的 `指标：xxx` 标签 + 纯年份横轴，真实研报柱状图/折线图几乎无法命中。

### 2.2 Stack A 结构化抽取与分块缺陷

| 实测编号 | 缺陷模块 | 源码位置 | 实测输入 | 实际错误输出 | 严重度 |
| --- | --- | --- | --- | --- | --- |
| `F-FACT-01` | 事实抽取 | `fact_extract.py:20,87` | “上年2023年实现营业收入80.00亿元，2024年本期实现营业收入120.00亿元” | `营业收入 = 80.00亿元 (year=2024)`（上年数错绑当年） | **P0** |
| `F-FACT-02` | 事实抽取 | `fact_extract.py:23-24` | “毛利率-3.50%” | `None`（静默丢弃负毛利率） | **P1** |
| `F-FACT-03` | 表格事实 | `fact_extract.py:27,115` | 4 列分业务 Markdown 表（增加“同比增速”列） | `0` 条事实入表 | **P1** |
| `F-CHUNK-01` | 章节层级 | `chunker.py:180-187` | `# -> ## -> ### 3.1 营收 -> #### 3.1.1 华东地区` | `section_path='三、财务分析 > 3.1.1 华东地区'`（丢失 3 级标题） | **P2** |
| `F-CHUNK-02` | 分块预算 | `chunker.py:79-84` | `max_chars=200, overlap=60` | 最大块长 `252`（超出上限 26%） | **P2** |
| `ADV-IDX-LIMIT64` | 词法倒排 | `store.py:400,776-779` | 212 字合规附注块（尾部含“担保余额 38.45 亿元”） | 仅索引前 64 个词，BM25 命中 `0` 条（去截断后命中第 1 名） | **P0** |

### 2.3 入库倒排索引 `limit=64` 截断的量化危害

在 `app/rag/store.py:400` 中：
```python
for term, tf in _term_frequencies(chunk.text, limit=64):
```
`_tokenize_terms` 对连续中文同时产生整串与 2 字二元组，一个 200-600 字的真实财报段落通常包含 **200-500 个唯一词条**。`limit=64` 按首次出现顺序截断，意味着**每个 chunk 约 60%-85% 的后半段内容对 BM25 完全不可见**！
- 在合成研报上该缺陷被掩盖，因为合成语料平均块长仅 **112.4 字符**（`evaluation/results/retrieval_ablation.json` 实测），核心指标恰好位于段首；
- 一旦接入真实 400-600 字的财报附注或 MD&A 段落，后半段的担保、诉讼、关联交易、减值等关键信息将被 BM25 **100% 漏检**（`ADV-IDX-LIMIT64` 已在 212 字块上复现：`prod_bm25_hits = 0` vs `unbounded_bm25_hits = 1`）。

---

## 3. 数据来源与证据血缘评估

| 血缘维度 | Stack B（真实披露栈 `disclosure_*`） | Stack A（研报 RAG 栈 `rag.*`） |
| --- | --- | --- |
| 原件归档与防篡改 | **强**：`BYTEA` 原件 + SHA-256 `document_id` + `/documents/{id}/original` 下载 | **弱**：仅存 Markdown 拆分后的纯文本 `chunks`，无原件哈希与二进制归档 |
| 坐标级溯源 | **强**：PDF `page + bbox`、HTML `table/row/column/selector`、Excel `sheet/cell`、Word `table/row/col/paragraph` 及 `headers` 数组 | **弱**：仅有 `source` 字符串与 `section_path`，无页码、无行列坐标、无字符偏移 |
| 变更与审计日志 | **中**：`rag.disclosure_history` 记录 `reparse` 与 `correction` 的 `before/after` 快照 | **弱**：`upsert_document` / `upsert_chunks` / `upsert_facts` 直接覆写删除，无历史版本与变更日志 |
| 在线查询遥测血缘 | `rag.query_traces` 异步记录路由、耗时、Token、修订标志；`traces.py:24-37` 对 disclosure 路由强制脱敏 `answer_preview=""` | 记录前 240 字预览；但连接池拥堵超时 `0.25s` 即静默丢弃遥测（`traces.py:87,117`） |
| 血缘断链风险 | `catalog.py:445-453` 对旧 `parser_version` 触发在线读原件重解析校验，大文件实时查库可能拖慢请求 | `aggregate.py:98` 从 `source.split("-")[2]` 硬拆公司名，任意非模板命名文档血缘即错位 |
