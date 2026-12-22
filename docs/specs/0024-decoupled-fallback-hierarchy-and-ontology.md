# 0024 演进规格：解耦回退双轨投影、层级科目与会计本体扩展（Parser v11）

本文档落地 [ADR-22](../adr/0022-decoupled-fallback-dual-track-and-accounting-ontology.md) 与 [术语表](../../CONTEXT.md) 确立的通用架构演进，目标是在**严守零发行人硬编码、零测试集词典、零放松 OCR 防幻觉红线**的前提下，根治 SPEC 0023 复跑暴露的 5 项系统级架构短板，并建立全新未见发行人的 **R2 独立人工盲测门禁**。

> **状态**：待审阅（Draft — 审阅通过后再启动分阶段 TDD 实现）。

---

## 第 0 章：改造范围与红线清单

| 红线 / 不变量 | 强制约束 |
| --- | --- |
| **反过拟合铁律** | 严禁新增任何 R1 发行人名称、R1 冷门科目译名或针对 R1 题号的特判；所有新机制均以跨市场通用文档拓扑与会计公理建模。 |
| **OCR 模糊零绕过** | 只有 `ocr_uncertain`（扫描/嵌图置信度 `< 0.9` 或 Excel 公式缓存缺失）属于硬性读数不确定；原表 Markdown 块必须将 `ocr_uncertain` 单元格原地替换为 `[OCR待核验]`，杜绝回退路径绕过 OCR 保护。 |
| **`rag.facts` 零破坏** | 清晰披露值继续生成事实块供 `rag.facts(document_id, chunk_index)` 关联与 `supports_body_fact()` 核验，现有 865 项后端测试与 108 项前端测试保持全绿。 |
| **默认准则隔离** | 未显式提及 Non-GAAP / Non-IFRS / 经调整的问句默认严格锁定 `accounting_basis="gaap"`，严禁拿非准则值替补法定值。 |
| **主库零触碰** | 所有重解析、消融与真实模型评测一律在隔离库执行，绝不修改主库 `finrag`。 |

---

## 第 1 章：Phase 1 — 不确定性分层与原表双轨投影（核心解耦）

### 1.1 `uncertainty_kind` 分层建模（`tables.py` / `pdf.py` / `parsers.py` / `vision.py`）

- 在 `Cell`（或 `extract_values()` 产出的 `payload`）中显式区分不确定性来源：
  - `uncertainty_kind: Literal["", "ocr_uncertain", "parse_incomplete"]`
  - 兼容保留既有布尔字段 `uncertain: bool`（当 `uncertainty_kind != ""` 时为 `True`，确保旧查询与 `pending` 统计完全兼容）；
  - 归因规则：
    - `vision.py`（OCR 词置信度 `< 0.9`）与 `parsers.py`（Excel 公式缓存值为 `None`）产生的 `Cell.uncertain=True` 记为 `uncertainty_kind="ocr_uncertain"`；
    - 原生 PDF / HTML / Word / Excel 清晰文本在 `tables.py::extract_values()` 中因单位冲突/缺失、口径未定或表头歧义被标为不确定时，记为 `uncertainty_kind="parse_incomplete"`（绝不伪装为 OCR 读数模糊）。
- `_attach_fallback_meta()`（`app/rag/documents/query.py`）更新：
  - 若拒答由 `ocr_uncertain` 引起：`fallback_eligible=False, fallback_block_reason="uncertain_reading"`（保持红线封死）；
  - 若拒答由 `parse_incomplete` 引起且文档已获 `external_text_review=True`：`fallback_eligible=True`，交由单文档回退链路基于原表 Markdown 块 + 只读审核 Agent 二次核验。

### 1.2 轻量化原表快照与 Markdown 双轨投影（`catalog.py` / `unified.py` / `store.py`）

1. **原表快照持久化（`rag.disclosure_tables` 或 `disclosure_documents` 关联表）**：
   - 新增幂等表 `rag.disclosure_tables(document_id TEXT REFERENCES rag.disclosure_documents(id) ON DELETE CASCADE, ordinal INT, section TEXT, markdown TEXT, location JSONB, PRIMARY KEY (document_id, ordinal))`；
   - 在 `catalog.py::_import_original()` 同一事务中，将 `parsed.tables` 序列化为**已脱敏 `ocr_uncertain` 单元格的规范 Markdown 表**（每张表顶部保留 `section`、`context` 与 `inherited_context` 单位/币种图例，表内凡 `cell.uncertain and cell.uncertainty_kind == "ocr_uncertain"` 的单元格替换为 `[OCR待核验]`）；
   - 使 `sync_disclosure(conn, doc_id)` 在人工更正后重跑时也能直接读取 `rag.disclosure_tables`，无需重新解析原件。
2. **`unified.py::sync_disclosure()` 双轨写入策略**：
   - **轨道 A（清晰结构化事实块，`kind="table"`）**：**不再为 `uncertain=True` 的披露值写入 `"待核验"` 单格废块**；仅对 `_usable` 清晰值写入单格块并绑定 `rag.facts.chunk_index`，完全保持现有行业 SQL 聚合与 `test_m2_integration.py` 兼容；
   - **轨道 B（完整原表 Markdown 块，`kind="raw_table"`）**：读取 `rag.disclosure_tables`，复用 `chunker.py` 的表格行组切分逻辑（每个子块自动携带章节标题 + 单位图例 + 重复表头与分隔行，单块上限 ~1,200 字符），写入 `rag.chunks` 并由 `store.write_chunks()` 统一生成 BGE-M3 Dense + Sparse + BM25 索引；
   - **回退检索去重与排序（`retrieve.py`）**：单文档 `disclosure_fallback_rag` 同时检索 `text / table / raw_table`，由 BGE-M3 + `bge-reranker-v2-m3` 自然按完整上下文打分（文字归因通道的 `prose_quota` 保持正文优先不变）。

---

## 第 2 章：Phase 2 — 层级行路径（`parent_metric`）与受控选行收口

### 2.1 表格缩进/分组父行识别（`tables.py` / `parsers.py` / `pdf.py`）

- 识别通用财务报表分组标题行（满足：首列有非空文本、所有数值列为空、非纯表头/单位说明，且后续行存在缩进增加或同区块明细，如 `流动负债：`、`非流动负债：`、`Earnings per share:`、`Operating expenses:`）；
- 维护轻量分组栈，在遇到同级/更高层级分组头、合计行（`合计 / 总计 / Total ...`）或新表头时弹栈清零；
- 为子行 `payload` 写入可选字段 `parent_metric: str`（默认 `""`），**不改写原始 `metric` 字段**，零破坏既有精确匹配。

### 2.2 语义选行元数据增强与两类确定性收口（`assistance.py` / `query.py`）

- `assistance.py` 构造发往粗排与受控选行 LLM 的元数据时，若存在 `parent_metric` 则附带 `"parent": r["parent_metric"]`，并将粗排拼接文本升级为 `f"{section} {parent_metric} {metric}"`，天然区分：
  - `Earnings per share > Basic` vs `Earnings per share > Diluted`；
  - `流动负债 > 银行借款` vs `非流动负债 > 银行借款`；
- `query.py` 在受控选行返回多个候选 `row_id` 时，放开两条**严格确定性收口条件**（不依赖静态别名表）：
  1. **同值多出处印证（`_same_numeric_fact(rows)`）**：所有可用候选的 `(document_id, year, period, fiscal_year_end, scope, accounting_basis, version_tag, restated, unit, Decimal(value))` 集合基数为 `1` → 合并去重并保留首条主表坐标；
  2. **主财务报表子集唯一**：当问句未命中 `_NOTE_OR_BREAKDOWN_QUERY`，过滤至 `_statement_kind(r["section"]) != ""` 后，若主表子集非空且自身无同口径多值冲突 → 采用主表子集，其余摘要/附注重复行退让；
  3. 其余一切真冲突（主表内多值不同、或全附注且数值不同）继续 100% Fail-Closed 拒答。

---

## 第 3 章：Phase 3 — 会计本体扩展（存量跨时点、比率算子与 `accounting_basis`）

### 3.1 Stock vs Flow 跨时点可比性（`query.py::_comparable()`）

- 维持基础硬约束：同公司/同原件、同 `scope`、同 `accounting_basis`、`comparable_units`；
- 新增存量跨时点分支：当 `a` 与 `b` 均为资产负债表存量（`accounting_kind(a) == "stock"` 且 `period_kind == "point"`，或均来自资产负债表主表 `balance`），允许比较不同报告时点（例如 `2025年3月31日` Q1 末 vs `2024年12月31日` 年末）；
- 利润表与现金流量表流量（`flow`）严格保持现有同跨度约束，防止把单季营收与全年营收相减。

### 3.2 显式两操作数比率算子（`query.py::_operation()` & `_operands()`）

- 识别显式两指标求比率句式（例如 `re.search(r"(?:用|按|根据).{0,30}(?:和|与|及).{0,30}(?:计算|求).{0,10}率", q)` 或显式 `除以`），归入 `operation = "share"`；
- 保持单指标查表问法不变（如 `"2024年毛利率是多少？"` 无双指标计算语境，仍直接查比率行）；
- 保留现有问句精度解析（如 `保留两位小数` → `ROUND_HALF_UP`）与分母为零 Fail-Closed 保护。

### 3.3 `accounting_basis` 法定准则 vs 非准则口径隔离（`tables.py` / `query.py`）

- 入库识别：当表名、表上下文、列头或行名显式出现 `非国际财务报告准则 / 非公认会计准则 / 非通用会计准则 / non-ifrs / non-gaap / adjusted`（排除“国际财务报告准则”正向词本身）时，标为 `accounting_basis="non_gaap"`，否则默认 `"gaap"`；
- 查询过滤：
  - 若问句同时包含法定与非准则对比（如“国际财务报告准则与非国际财务报告准则……相差多少”），分别绑定左右操作数的 `accounting_basis` 并允许二者作差，答案与引用显式标明口径；
  - 若问句仅指定非准则口径 → 过滤 `accounting_basis == "non_gaap"`；
  - 若问句未提及非准则口径 → **默认硬过滤 `accounting_basis == "gaap"`**（绝不越界取 `non_gaap`）。

---

## 第 4 章：Phase 4 — 小节级语义父块聚合（MD&A 归因）与解析器 v11 升级

1. **小节级正文聚合（`unified.py`）**：
   - 将 `rag.disclosure_passages` 按相邻同 `section`（同一小节标题）的短段落顺序聚合成 **目标 800–1,000 字符、段间保留换行、块间重叠 ~120 字符**的语义完整父块（`kind="text"`），并在 `metadata["locations"]` 保留所包含原段的定位坐标列表（同时在 `metadata["location"]` 保留主定位坐标，向后兼容 PDF 高亮抽屉）；
   - 保留单段本身超 1,000 字符时的句子滑窗切分能力。
2. **Parser 版本升级与平滑迁移**：
   - `catalog.py::PARSER_VERSION` 由 `10` 升至 **`11`**；
   - 既有 `/api/documents` 与 `/api/documents/index-status` 无需修改协议即可自动标出 `outdated_parser_docs`，用户可通过 `/api/documents/{id}/reparse` 或 `--reparse-stored` 一键升级重解析；
   - `review_answer` 侧仅加固对审核 JSON 偶发格式异常（`review_schema_error`）的容错解析（如剥离 Markdown 代码围栏与尾逗号，不放松任何语义或 `answer_stance` 校验）。

---

## 第 5 章：分阶段 TDD 测试与 R2 独立盲测验收门禁

### 5.1 单元测试与集成测试矩阵（均使用合成/匿名夹具，零 R1 数据依赖）

| 测试文件 | 覆盖核心不变量 |
| --- | --- |
| `tests/test_0024_dual_track_and_uncertainty.py` | ① `ocr_uncertain` 单元格在原表 Markdown 块中被替换为 `[OCR待核验]`，绝不经 `fallback_rag` 泄露；② 原生 HTML/PDF `parse_incomplete` 保留完整原表 Markdown 且 `fallback_eligible=True`；③ `uncertain=True` 不再写入 `"待核验"` 单格废块，`rag.facts` 关联 100% 正常。 |
| `tests/test_0024_hierarchy_and_ontology.py` | ① 缩进子行 `parent_metric` 自动提取与弹栈清零；② 同值多出处合并 & 主表子集唯一收口，主表内部真冲突 100% 拒答；③ 资产负债表季末 vs 年末（Stock）可比、利润表单季 vs 全年（Flow）拒答；④ 显式两操作数比率算子；⑤ `gaap` vs `non_gaap` 默认隔离与显式双口径对比作差。 |
| `tests/test_0024_section_prose_and_reparse.py` | ① 同小节短段合并成父块及多坐标保留；② Parser v10 → v11 重解析保留人工核验并正确写入 `rag.disclosure_tables`。 |

### 5.2 两道验收门禁（缺一不可）

1. **回归门禁（R1 隔离库）**：
   - 全量后端测试 + 前端 Vitest + `ruff` 100% 通过；
   - 在隔离库 `finrag_r1_v11_live` 跑同口径 240 题真实 DeepSeek 复跑，验收目标：**总通过率突破 `83%–88%+`、文字归因 `>= 6/8`、数值错答 `= 0`、预期拒答 `14/14` 零误放**。
2. **泛化门禁（全新未见发行人 R2 独立人工盲测）**：
   - 另行选取 **4–6 份与 R1 零重叠的真实公开财报**（覆盖 A 股 PDF、港股繁体 PDF、美股 10-K/10-Q HTML、欧股/跨国 Excel 或 Word，共 60–100 题，含查数、计算、文字归因与不可答题），**由人工对照原件核验冻结金标与 SHA-256**；
   - 在架构封版后执行**一次性盲测首跑**（禁止看结果回头改规则刷 R2），如实记录 R2 首跑准确率、错答率与拒答纯度，作为 FinRAG 真实泛化能力的最终背书。
