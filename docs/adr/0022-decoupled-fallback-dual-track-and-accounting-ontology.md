# ADR-22 解耦回退双轨投影、不确定性分层、层级科目与会计本体扩展

2026-12-22 经 SPEC 0023 全量复跑（`75.42%`，零静态词典）后逐题归因与 `/grill-with-docs` 架构评审确认。本决策延续 [ADR-18](0018-real-filing-recall-and-controlled-fallback.md)、[ADR-20](0020-primary-statement-precedence-and-narrative-recall.md) 与 [ADR-21](0021-multilingual-bge-m3-retrieval-and-general-invariants.md)，聚焦解决剩余 59 道未通过题暴露出的 **5 项系统级架构短板**，同时严守“零发行人特判、零测试集词典、先守底线再提召回”的反过拟合纪律。

---

## 1. 背景与源码实证

对 `R1-0023-m3-live` 剩余 59 道未通过题（58 拒答 + 1 错答；其中 6 题已由 `0aa38c6` 的 `之差` 与 `_NON_METRIC_ROW_LABELS` 通用修复）逐条核对 Trace 与 [app/rag/documents/unified.py](../../app/rag/documents/unified.py) 后，定位到 5 处与任何具体发行人无关的结构性瓶颈：

1. **假回退单点故障（最大瓶颈，~22–26 题）**：
   - `disclosure_fallback_rag` 在 `A01-09`、`A02-18`、`U04-16`、`U05-14` 等题目上已由 `BGE-M3 + bge-reranker-v2-m3` 命中目标区块且精排分高达 **`+5.3 ~ +7.9`**，但仍被判定证据不足；
   - 根因在于 `unified.py:116-129` 仅把 `disclosure_values` 投影成单格一句短文本，且凡缺单位/缺口径/待核验均直接遮蔽为 `"待核验"`，同时彻底丢弃了原始表格的表头、单位注脚、父行标题与相邻行上下文。**回退路径依赖主路径失败产物，构成同源单点故障。**
2. **不确定性语义混杂（6 题）**：
   - 纯原生 HTML 10-Q（无任何 OCR）也会触发 `uncertain_reading` 并被硬拦截不得进入回退；根因是将**“扫描件 OCR 低置信度（`< 0.9`）的真实读数模糊”**与**“原生清晰文本但规则未能解析出结构化单位/口径/归属”**混在同一个布尔位 `uncertain` 中。
3. **层级行名扁平化与多候选一刀切（8 题）**：
   - 财务报表普遍存在缩进父子行（如 `Earnings per share > Basic / Diluted`、`流动负债 > 银行借款`），扁平化丢失父级语境导致语义选行命中多条不同含义子行或同义重复披露，而 `scope_or_version_ambiguous` 一刀切阻断且未对“同值多出处”或“主表唯一子集”收口。
4. **会计本体与计算边界缺口（~9 题）**：
   - `_comparable()` 对跨期对比一刀切要求期间类型与年结日相同，误杀了**资产负债表存量（Stock / `point`）的季末 vs 年末比较**（如 Q1 末对比上年末，会计上完全可比）；同时缺少显式两操作数比率算子（“按 A 和 B 计算 X 率”）以及法定准则（`gaap`）与非准则调整口径（`non_gaap`）的通用维度隔离。
5. **长文 MD&A 归因段落切分过碎（4 题）**：
   - `disclosure_passages` 将单条短段落独立送入 `chunk_document()`，割裂了管理层跨越相邻 2–3 段的完整归因论述，造成检索召回不完整或审阅层无法凭孤立短句核验多因素归因。

---

## 2. 架构决策

### 决策一：拆分 `uncertainty_kind` + `unified.py` 双轨投影（根治假回退单点故障）

1. **拆分两类不确定性（严禁混为一谈）**：
   - **`ocr_uncertain`（真实读数模糊，红线不可绕过）**：仅来源于扫描/嵌图 OCR 置信度 `< 0.9` 或 Excel 公式缓存值缺失（`None`）。该类单元格在结构化路径与回退路径一律不可作为确定数字发布；
   - **`parse_incomplete`（原生清晰但结构化规则未提全）**：原生 PDF/HTML/Word/Excel 清晰文本因复杂表头、行内特殊单位（如 `except per-share amounts`）或口径未识别导致的解析不完整。结构化路径仍保持 Fail-Closed 不直接发布，但**允许已获 `external_text_review` 授权的原件进入 `disclosure_fallback_rag`**，交由原表 Markdown 上下文 + LLM + 只读审核 Agent 二次核验。
2. **`unified.py` 双轨投影策略（零破坏 `rag.facts`）**：
   - **停止写入无意义的 `"待核验"` 单格废块**：仅对清晰且通过结构化校验的 `disclosure_values` 生成单格事实块，保证既有 `rag.facts(document_id, chunk_index)` 关联与 SQL 聚合校验（`supports_body_fact`）100% 兼容；
   - **新增「原表 Markdown 块」独立证据轨（`kind="raw_table"`）**：由 `ParsedDocument.tables` 持久化轻量化原表快照，在 `sync_disclosure()` 中按**「章节标题 + 表格上下文/单位图例 + 重复表头 + 按行组切分」**生成完整 Markdown 表格块写入 `rag.chunks`；
   - **OCR 脱敏防绕过红线**：生成原表 Markdown 块时，**仅将 `ocr_uncertain=True` 的单个单元格原地替换为 `[OCR待核验]`**，其余清晰格及原生 `parse_incomplete` 格保留完整原文数字与表头注脚，在彻底解耦回退路径的同时 100% 守住低置信度 OCR 防幻觉底线。

### 决策二：保留原 `metric` + 新增 `parent_metric` 层级路径与受控选行收口

1. **不破坏既有精确匹配**：保留 `disclosure_values.payload.metric` 原行名，新增可选字段 **`parent_metric`**（在解析器扫描表格缩进/加粗/无数值分组头行时自动维护层级栈，如 `Earnings per share` → `Diluted`、`流动负债` → `银行借款`）。
2. **元数据与检索增强**：在 `assistance.py` 语义选行候选元数据及原表投影中以 `parent_metric > metric` 展示完整层级语境，使本地粗排与受控 LLM 选行天然区分同名子行（如“流动负债 > 银行借款” vs “非流动负债 > 银行借款”）。
3. **选行多候选的严格收口边界**：当受控选行返回多个 `row_id` 时，仅允许在以下两种确定性条件下收口：
   - **同值多出处印证**：全部候选在期间、口径、单位、会计准则、版本及 `Decimal` 数值上完全一致（无论是否命中静态别名组）；
   - **主财务报表子集唯一**：问句未指向附注/分部/明细，候选同时包含主财务报表与财务摘要/附注，且主财务报表子集自身唯一无冲突；
   - 凡主表内部存在不同数值、或无法满足上述两条件者，**继续 100% Fail-Closed 拒答**。

### 决策三：会计本体扩展——存量跨时点可比、显式比率算子与 `accounting_basis` 隔离

1. **Stock vs Flow 跨时点可比性公理**：
   - 在 `query.py::_comparable()` 中按 `accounting_kind` 区分存量与流量：**资产负债表存量（`stock` / `period_kind == "point"`）允许不同报告时点比较**（如 `2025年3月31日` 季末 vs `2024年12月31日` 年末，前提仍须同公司、同口径、同准则、可比单位）；
   - **利润表与现金流量表流量（`flow`）严禁不同跨度相减**（单季绝不可与全年或半年度相减）。
2. **显式两操作数比率算子**：
   - 当问句明确给出两个指标并要求计算比率/毛利率/净利率（如“按 A 和 B 计算 X 率”或“A 占 B 的比例”且含两个可解析指标），走确定性 `share` 除法复算并按问句精度要求输出；单指标直接查表问法（“2024 年毛利率是多少？”）保持直查不变。
3. **法定准则 vs 非准则调整口径（`accounting_basis`）硬隔离**：
   - 为披露值新增通用字段 `accounting_basis: Literal["gaap", "non_gaap"]`（依据表头/行名/上下文显式标注的 `非国际财务报告准则 / 非公认会计准则 / Non-IFRS / Non-GAAP / Adjusted` 判定，默认 `gaap`）；
   - **默认隔离铁律**：问句未提非准则/经调整口径时，**严格只查 `gaap`**，绝不用 `non_gaap` 替补法定值，也绝不混在一起触发冲突；问句显式要求 `non_gaap` 时只查 `non_gaap`；问句同时指名两者求差额时允许跨 `accounting_basis` 作差并在答案与引用中显式标明双口径。

### 决策四：小节级语义父块聚合（MD&A 长文归因）+ R2 独立盲测门禁

1. **小节级正文聚合（`section_prose`）**：
   - 在 `unified.py` 投影 `disclosure_passages` 时，按同一小节标题（`section`）将连续相邻短段落合并为 **800–1,000 字符、120 字符重叠**的语义完整父块（保留首尾原始 `location` 坐标列表供溯源），解决管理层跨段归因割裂问题；单段超长仍按既有句子滑窗切分。
2. **R2 独立盲测门禁（反过拟合强制验收）**：
   - 明确 **R1（12 份原件 / 240 题）仅作开发回归护栏**；
   - 本决策对应规格（SPEC 0024）封版前，必须同步构建一套**全新未接触发行人的独立盲测集 R2**（涵盖中/港/美/欧至少 4–6 家未出现在 R1 中的真实公开披露原件、经人工对照原件核验金标，且在架构封版前禁止针对 R2 调规则），以 R2 首跑成绩作为通用泛化能力的权威验收依据。

---

## 3. 影响与取舍

- **解析器版本演进**：新增 `uncertainty_kind`、`parent_metric`、`accounting_basis` 与原表快照后，`PARSER_VERSION` 由 `10` 升至 **`11`**；存量文档可通过 `/api/documents/{id}/reparse` 或 `--reparse-stored` 从库内 `BYTEA` 原件平滑升级，无需用户重新上传。
- **索引规模与性能**：去掉无效 `"待核验"` 单格块后，新增的原表 Markdown 块数量远小于单格块且每个块信息密度显著更高，整体 `rag.chunks` 总量可控（预计持平或略降），BGE-M3 检索信噪比大幅提升。
- **风险与兜底**：原表 Markdown 块进入 `fallback_rag` 后，可能使非结构化生成的数值比例上升——对此完全依托既有 **只读审核 Agent（`answer_stance` + 行限定词强绑定）+ `verify.py` 确定性数字/差额复核 + `ocr_uncertain` 脱敏占位** 三道闸门守住零错答底线。
