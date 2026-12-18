# FinRAG 后端生产级加固与架构升级规格（0018 — 面向 codexAstra）

> **目标执行者**：`codexAstra`（后端架构与评测工程）  
> **配套前端规格**：[0019-frontend-evidence-observability-gemini-hydrogen.md](0019-frontend-evidence-observability-gemini-hydrogen.md)（双方共享 §2 锁定契约 v2.0，可并行开发）  
> **状态**：`ready-for-implementation`（基于 [docs/evaluation/](../evaluation/PRODUCTION_READINESS.md) 评审结论及已确认的 8 项架构共识制定）  
> **代码负责边界**：仅允许修改 `app/`、`tests/`、`scripts/`、`evaluation/`、`deploy/`、`pyproject.toml` 与后端文档；**严禁修改 `frontend/`**；**必须保留工作区无关未提交改动**（如 `QA.md` 及既有 `app/infra/observability.py` 热路径异步上报修复）。

---

## 1. 背景与不可妥协的红线

基于 `HEAD f74458a` 实测（详见 [FINANCIAL_RELIABILITY.md](../evaluation/FINANCIAL_RELIABILITY.md)、[RETRIEVAL_BENCHMARK.md](../evaluation/RETRIEVAL_BENCHMARK.md)、[REVIEWER_BENCHMARK.md](../evaluation/REVIEWER_BENCHMARK.md)），当前后端存在以下阻断上线的 P0 缺陷：

1. **5 类可复现 P0 静默错答（`status="done"` 返回错误数字）**：
   - `F-METRIC-01`：`app/rag/documents/query.py:184,675-680` 未剥离文件名年份 + 允许资产负债表存量跨年求和 → `按星辰科技2024年报.html，2024年和2023年合并总资产合计` 输出 `560 + 560 + 510 = 1630亿元`；
   - `F-VER-03`：`app/rag/documents/query.py:551-552` 跨文档同比硬过滤 `and not p["restated"]` → 丢弃独立更正公告重述值，用过期初版数算出错误同比 `20%`（正确 `14.2857%`）；
   - `F-SQL-01/02`：`app/rag/store.py:287-311` `aggregate_facts` 跨单位裸值排序（`5000万元 > 120亿元`）且 `LIMIT 1` 丢弃并列赢家；
   - `REV-ADV-01/02/03`：`app/rag/verify.py:39,535,681` 把 `100万美元` 截成人民币 `100万`、`5亿美元` 撞车 `5亿元`，且单侧无负号时按绝对值比对放行“亏改盈”；
   - `F-FACT-01/02`：`app/rag/fact_extract.py:23-24,87` `pattern.search` 错把上年比较营收绑给当年，且丢弃负毛利率。
2. **检索截断与实体/过滤缺陷**：
   - `store.py:400,492` 块级 `limit=64`（长块后半段对 BM25 不可见）与查询 `limit=12`（对抗集 Full-Recall@8 = `0.0%`）；
   - `store.py:609-642` + `retrieve.py:149` 丢失 `abbr→short` 映射导致 3 字缩写锚定命中率 `0.0%`；单锚定在多公司对比压制第二家；单行业过滤清零跨行业对比（`40% → 0%`）；
   - `retrieve.py:225` 在异步函数内同步调用 `rerank()` 阻塞事件循环；
   - `pgvector` HNSW 与精确余弦存在 20.6pt 召回落差（73.75% vs 94.4%），需在真库实测排查。
3. **双栈割裂与死代码**：
   - Stack B（`rag.disclosure_*`）不进 `rag.chunks / rag.facts`，真实财报不能语义检索、不能跨公司对比与行业聚合；
   - `sufficiency.py`、`repair_citations`、`cache_get/set`、`cache.healthcheck` 脱离主干；`answer_review.py:113` 缺 `response_format=json_object` 与 Markdown fence 清洗，`context=draft` 泄漏未核验操作数，且从未向响应写入 `verdicts`。

### 核心工程红线（Hard Invariants）
- **金融零静默错答**：任何无法确定币种、单位、期间、口径、版本归属或合法算式的查询，必须 Fail-Closed 拒答，禁止猜测。
- **双时间 PIT 绝对边界**：显式传入或问句提取到 `as_of_date` 时，`filing_date <= as_of_date` 为最高优先级硬约束，禁止在任何回退分支中放宽。
- **确定性数学**：所有汇总、排名、差额、占比、同比必须由 PostgreSQL 或 Python `Decimal` 执行；LLM 仅做意图规划、语义综合与审核辅助，绝不承担数值计算权威。
- **契约向后兼容**：§2 定义的新字段均为增量扩展，必须兼容既有 `frontend` v1 消费方与 `tests/` 既有断言。

---

## 2. 前后端锁定契约（Contract v2.0，与 0019 逐字段一致）

### 2.1 `POST /ask`（SSE）与 `POST /ask/sync` 请求体

```json
{
  "question": "找出2024年白酒行业归母净利润最高的前三家公司，并分析其利润增长原因",
  "session_id": "default",
  "document_id": null,
  "as_of_date": "2025-05-01"
}
```
- `as_of_date`: 可选 `string | null`，严格匹配 `^\d{4}-\d{2}-\d{2}$` 且为合法公历日期（非法返回 `422`）。若请求未传但问句含明确历史时点（如“截至2024年4月30日”），后端解析并在响应中回传生效的 `as_of_date`。

### 2.2 `GET /health` 与 `GET /health/ready`

保留 `GET /health` 路径并升级响应体（同时提供 `GET /health/ready` 别名，供 K8s 就绪探针与前端共用）：

```json
{
  "status": "ok",
  "service": "finrag",
  "dependencies": {
    "postgres": { "ok": true, "latency_ms": 1.8 },
    "redis": { "ok": true, "latency_ms": 0.9 }
  },
  "rate_limiter_mode": "redis",
  "embedding_mode": "local"
}
```
- `status` 枚举：
  - `"ok"`：PostgreSQL 与 Redis 均正常；HTTP `200`。
  - `"degraded"`：PostgreSQL 正常，但 Redis 不可用（限流已自动切换至进程内本地令牌桶 `rate_limiter_mode: "local_fallback"`）；HTTP `200`（问答仍可用，前端展示琥珀色降级提示）。
  - `"unavailable"`：PostgreSQL 不可用；`GET /health` 返回 HTTP `503`（`/health/live` 单独提供纯进程存活 `200`）。

### 2.3 `GET /documents/{document_id}/original`
- 路径参数强制校验 `^[a-f0-9]{64}$`（非法直接返回 `422`，不打数据库）。

### 2.4 增强版 `Verdict`（事实级证据链，向后兼容旧 4 字段）

```json
{
  "claim_id": "clm-1",
  "claim": "星辰科技2024年合并营业收入为120亿元，同比增长14.2857%。",
  "citation_id": "c1+c2",
  "cited_ids": ["c1", "c2"],
  "supported": true,
  "decision": "supported",
  "failure_class": null,
  "missing": [],
  "reason": "本期120亿元与重述上期105亿元均经核验，算式复算一致",
  "operands": [
    { "label": "2024年合并营业收入", "value": "120", "unit": "亿元", "currency": "CNY", "citation_id": "c1" },
    { "label": "2023年合并营业收入（重述）", "value": "105", "unit": "亿元", "currency": "CNY", "citation_id": "c2" }
  ],
  "evidence_locations": [
    { "citation_id": "c1", "document_id": "...", "kind": "pdf", "page": 62, "bbox": [72, 180, 520, 198] }
  ]
}
```
- `decision`: `"supported" | "contradicted" | "missing" | "non_claim"`
- `failure_class`: `null | "generation_error" | "evidence_gap" | "unanswerable" | "review_unavailable"`
- **约束**：`review_answer`（含成功与拒答）以及 `aggregate` / `disclosure` 终态均须填充 `verdicts`（不再恒为空数组 `[]`）。

### 2.5 增强版 `Citation`、`CoverageDisclosure` 与 `ExecutionPlan`

- `Citation` 在保留既有字段基础上新增可选元数据：
  ```json
  {
    "citation_id": "c1",
    "source": "星辰科技2024年报.html",
    "section_path": "合并利润表",
    "text": "...",
    "score": 1.0,
    "document_id": "...",
    "original_url": "/documents/.../original",
    "location": { "...": "..." },
    "company": "星辰科技",
    "period": "2024年",
    "scope": "合并",
    "filing_date": "2025-03-28",
    "is_restated": false,
    "is_forecast": false
  }
  ```
- `coverage_disclosure`（行业聚合/跨公司对比时返回，其余为 `null`）：
  ```json
  {
    "industry": "白酒",
    "year": 2024,
    "metric": "归母净利润",
    "scope": "合并",
    "currency": "CNY",
    "covered_companies": 18,
    "total_companies": 20,
    "coverage_ratio": 0.9,
    "missing_companies": ["金种子酒", "皇台酒业"],
    "has_ties": false
  }
  ```
- `plan`（复合问题走 Planner 时返回，Fast Path 为 `null`）：
  ```json
  {
    "mode": "planner",
    "steps": [
      { "step_id": "s1", "op": "sql_aggregate", "description": "查询2024年白酒行业归母净利润Top-3公司", "status": "done", "latency_ms": 14.2 },
      { "step_id": "s2", "op": "hybrid_retrieve", "description": "并行检索Top-3公司2024年利润增长归因", "status": "done", "latency_ms": 62.5 },
      { "step_id": "s3", "op": "synthesize", "description": "合并结构化排名与原文归因并审核", "status": "done", "latency_ms": 1120.0 }
    ]
  }
  ```

### 2.6 SSE 事件流与 `/ask/sync` 终态契约

- 节点名称集合（`node` 事件）：`understand_query`、`plan`、`disclosure`、`aggregate`、`retrieve`、`re_retrieve`、`generate`、`review_answer`（不再设立独立 `pre_guard` / `check_sufficiency` 节点；检索为空直接在 `retrieve` 终结）。
- `retrieve` / `re_retrieve` 的 `detail` 新增可选字段：`filters_applied`（`{companies, industries, years, as_of_date}`）、`fallback_level`（`"none" | "relaxed_year"`）、`per_entity_counts`（`Record<string, number>`）。
- `review_answer` 的 `detail` 新增可选字段：`failure_class`、`re_retrieved`（`boolean`）、`new_evidence_count`（`number`）。
- 终态 `answer` / `refuse` SSE 帧及 `/ask/sync` 响应新增可选字段：`verdicts`、`failure_class`、`as_of_date`、`coverage_disclosure`、`plan`、`route`（新增 `"planner"` 枚举）。
- **未审核内容防泄漏铁律**：`generate` 仍只写 `state["draft"]`，SSE 绝不在审核完成前发送正文；若 `review_answer` 超时/异常，仍 Fail-Closed 发 `refuse` + `answer_review_unavailable`。

### 2.7 遥测接口扩展（`/api/traces/summary` 与 `/api/traces`）

- `GET /api/traces/summary?window_hours=168` 在兼容既有字段基础上新增：
  - `p99_ms`: `number`
  - `re_retrieve_count`: `number`、`re_retrieve_rate`: `number`
  - `estimated_total_cost_usd`: `number`、`estimated_avg_cost_usd`: `number`
  - `by_failure_class`: `[{"failure_class": "evidence_gap", "count": 5}]`
  - `by_attribution`: `[{"attribution": "recall_error", "count": 3}]`
- `GET /api/traces?limit=30&offset=0&route=&status=&failure_class=`：
  - `route` 正则扩展为 `^(disclosure|aggregate|retrieve|planner|)$`；
  - 新增可选筛选参数 `failure_class`（`^(generation_error|evidence_gap|unanswerable|review_unavailable|)$`）；
  - 每条 `TraceRecord` 新增字段：`as_of_date`、`failure_class`、`re_retrieved`、`estimated_cost_usd`。

---

## 3. 四阶段里程碑详细设计（M1 → M4）

### Milestone 1：P0 错答清零 + 评测红线门禁 + 基础工程止血

**目标**：先将 `evaluation/` 关键失败锁定为 CI 红线断言，一次性清零全部 5 类 P0 静默错答与已知硬工程 Bug。

1. **清零 5 类 P0 静默错答（含 7 项严苛边界不变量）**：
   - `app/rag/documents/query.py`：
     - **文件名剥离与年份严格化**：在提取 `years` 与调用 `_operands()` 前按长度降序剥离已命中文档的 `filename`（修复 `F-METRIC-01/02` 文件名年份双计）；若剥离文件名后正文无任何年份，Fail-Closed 拒答“请明确所问年度”（防混淆年报内多期对比列）；
     - 操作数拆分禁止切穿已知指标名中的 `与/和`（先占位保护匹配指标再拆句）；
     - **会计本体 + 严格白名单求和 + 期间去重**：引入 `app/rag/accounting_ontology.py`（区分 `flow_additive / stock_point_in_time / ratio_non_additive / per_share`）。`_can_sum()` 必须同时满足：① 单指标跨期求和期间严格互异（禁止 `2024 + 2024` 重复期间求和）；② 凡来自资产负债表（`_balance_sheet(row)`）或 `period_kind == "point"` 一律禁止跨期求和；③ 混合摘要表（如“主要财务指标”）中的跨期求和采用**严格白名单 Fail-Closed**：仅当指标属于已登记 `flow_additive`、或来自利润表/现金流量表（且非比率/每股）、或显式配置在 `additive_groups` 时才放行，未知指标一律拒答；
     - **统一版本裁决 `_resolve_effective_version(rows)`**：修复 `query.py:551-552`（移除 `and not p["restated"]`），并统一覆盖**同文档内“调整前/调整后”双列同比（L538-541）**、**跨文档同比（L543-555）**与 **`_calculate()` 四则运算（L623）**——在同口径同期间内，若存在唯一有效 `restated=True` 且无时间倒挂（`report_date` 不早于初版或无冲突重述），则优先采用该重述/更正值并在答案正文显式标注`（采用重述/更正后披露值）`；遇到同级非取代冲突（多份初版不同值，或多份重述无法按 `report_date` 唯一排序）一律拒答。单值查询继续保留 `_report_conflicts` 并列展示首次披露与重述值（兼容既有单测 `test_document_qa.py:747`）；
     - 中文归因 `query.py:339-342` 改用 `_matches_rounding()`（与英文路径 L408 对齐，修复 `F-DOCX-01` 四舍五入误拒）。
   - `app/rag/verify.py`：
     - **结构化 `Quantity` 与外币防截断**：内部重构为 `Quantity(raw: str, value: Decimal, currency: str, dimension: str, signed: bool, polarity: int)`（**务必保留 `_parse_numbers()` 旧 3 元组 `(raw, float, kind)` 兼容包装函数**，防破坏 `tests/test_verify.py` 既有断言）；正则按最长复合单位优先（`亿美元|百万美元|万美元|千美元|美元/股|美元|亿港元|百万港元|万港元|港元/股|港元|亿欧元|百万欧元|万欧元|欧元/股|欧元|亿日元|百万日元|万日元|日元|亿元|百万元|万元|千元|元/股|元|亿|万|%|％|倍`，并支持前缀 `US$/HK$/$/€/¥` + `billion/million`）；无币种后缀的裸 `亿/万` 必须加负向前瞻 `(?!(?:美元|港元|欧元|日元|英镑|美金|港币))`，且 `currency="UNSPECIFIED"` 仅允许匹配 `CNY/UNSPECIFIED`，**严禁 `5亿` 匹配 `5亿美元`、`100万美元` 落入 `100万`**（修复 `REV-ADV-01/02/16`）；
     - **双向对称极性校验（修复 `REV-ADV-03` 及反向漏洞）**：基于数字正负号、会计括号 `(5.20)` 与局部语境极性词（负向：`亏损/净亏/净流出/下降/下滑/减少/跌/缩减/赤字`；正向：`盈利/增长/上升/增加/净流入`）对称比对——① 证据为负时，草稿必须显式负号或紧邻无歧义负向词且无正向词（拦截“亏改盈”）；② 草稿为负时，证据也必须显式负号或带负向词（拦截“盈改亏”，堵住旧版仅在 `signed and ev_signed` 才比对的反向漏洞）；同时保留合法场景（`-12.5%` ↔ `下降12.5%`）；
     - 修复 `bare` 单位比较（`REV-ADV-13`）：当句子上下文显式声明单位（如 `单位：亿元`）时继承句子单位后再比对，不再硬比 `378.43 == 378.43e8`；
     - 扩展派生复算器支持**加法合计与增长率/占比复算**（修复 `REV-ADV-14/20`），英文原文引用时免除中文二元组硬门槛（修复 `REV-ADV-19`）。
   - `app/rag/fact_extract.py`、`app/rag/store.py` & `app/rag/aggregate.py`：
     - `fact_extract.py`：所有比率/金额正则支持可选负号 `[-−－]?`（修复 `F-FACT-02` 负毛利率/负研发费用率丢失）及 `(亿元|万元|元)` 单位；改用 `pattern.finditer` 遍历全文候选，**仅抽 `doc.year` 当期实际值**：跳过含预测词（`预计/预期/预测/展望/目标`）或显式他年/往期词（`!= doc.year`、`上年/去年/同期/上期/前年`）的分句；优先级为显式 `{doc.year}年`/`本年/本期/报告期` > 无冲突句；**同优先级出现多个不同数值时 Fail-Closed 跳过不入表**（修复 `F-FACT-01`）；`supports_body_fact()` 与 `_BODY_PATTERNS` 保持同源（同步支持 `亿元/万元/元` 与负号）；解析任意列数 Markdown 表头（`F-FACT-03`）；
     - `chunker.py` 用栈维护任意深度 `#..######` 标题（`F-CHUNK-01`），切块预算提前预留 `overlap` 使块长不超过 `max_chars`（`F-CHUNK-02`）；
     - `store.py` & `aggregate.py`：`rag.facts` 幂等增补 `currency TEXT` 与 `canonical_value NUMERIC`（按元归一写入，SQL 用 `COALESCE(f.canonical_value, CASE f.unit ... END)` 兜底存量行，禁止未知单位默认乘 `1.0`）；**M1 即启用币种同构守卫**（候选集含多币种且未指定币种时 Fail-Closed 拒答；遇到空/未知单位脏行剔除并在结果显式披露或触发拒答）；使用 `DENSE_RANK() OVER (ORDER BY norm_val DESC/ASC)` 保留全部并列赢家，并在 `aggregate.py` 逐个校验赢家证据块且如实表述并列结果（`F-SQL-01/02`）。
2. **检索与审核基础止血**：
   - `store.py:400,492`：移除块内倒排 `limit=64` 截断；查询词先去停用词并按实体/指标/年份优先级排序，不再按出现顺序截断前 12 个词；ASCII 统一 `.lower()`；
   - `store.py:609-642` + `retrieve.py:92,149`：保留 `alias → canonical_short` 映射，令 3 字缩写锚定命中率从 `0.0%` 升至 `100.0%`；
   - `retrieve.py:225`：`rerank()` 移入 `asyncio.to_thread()`；启用 `rrf_rerank` 时粗排 `vector_k/keyword_k` 自动放大以喂满 `rerank_candidates=20`；
   - `answer_review.py:109-113,162`：OpenAI 调用传 `response_format={"type": "json_object"}` 并增加 Markdown 代码围栏剥离；`verify_answer` 仅从**已通过审核的陈述**提取派生操作数，禁止传未核验 `context=draft`；
   - 清理死代码（移除未接入的 `repair_citations`、`cache_get/set`，统一 `FINRAG_SKIP_DB=1` 测试守卫）；
   - 实现真实 `/health` 与 `/health/ready` 依赖探活（PG + Redis），实现 `/documents/{document_id}/original` 64-hex 校验；Redis 故障时自动降级到进程内本地令牌桶（`app/infra/cache.py`）。
3. **pgvector HNSW 20.6pt 召回落差核查（真库必做）**：
   - 启动本地 Docker `finrag-postgres`，在 `holdout_v2` 8,000 块上分别跑 `SET enable_indexscan = off`（精确扫描）、默认 HNSW（`ef_search=40`）与 `SET hnsw.ef_search = 100 / 200` 及 bulk load 后重建索引（`m=24, ef_construction=128`），固化最优参数至 `store.py` 并记录对比报告。

**M1 验收门禁**：
- `evaluation/run_experiments.py` 中 5 类 P0 静默错答全部归零（`F-METRIC-01/02`, `F-VER-03`, `F-SQL-01/02`, `F-FACT-01/02/03`, `REV-ADV-01/02/03/13/14/16/19/20`, `REV-RES-FENCE`, `ADV-IDX-LIMIT64` 全部 PASS）；
- 对抗检索 30 题 BM25 Full-Recall@8 从 `0.0%` 升至 `≥ 85%`；`holdout_v2` 缩写锚定命中率 `100.0%`；
- `ruff check app tests scripts evaluation`、`pytest tests/ -q`（带真库与 `FINRAG_SKIP_DB=1` 两种模式）全绿。

---

### Milestone 2：统一数据底座 + 金融数据治理 + 通用文档解析 + 约束混合检索

**目标**：打通 Stack A 与 Stack B 数据层，落地双时间 PIT、更正取代链、多币种通用解析与受约束混合检索。

1. **统一 PostgreSQL Schema（幂等迁移）**：
   - `rag.entities`（统一公司主数据与别名表）：`company_id`, `canonical_name`, `industry`, `aliases JSONB`（全称/简称/3字缩写/股票代码/大小写不敏感英文名，建小写 GIN/索引）；
   - `rag.documents` 统一登记合成研报与真实披露元数据，关联 `disclosure_doc_id`（可空 FK → `rag.disclosure_documents(id)`）、`company_id`、`filing_date DATE`、`document_type`（`annual_report | interim_report | quarterly_report | correction | research_report`）、`supersedes_document_id`、`default_scope`、`default_currency`；
   - `rag.facts` 升级为统一规范化事实表：新增 `company_id`, `document_id`, `period_start`, `period_end`, `period_kind`（`annual|half|quarter|ytd|point`）, `scope`（`合并|母公司`）, `currency`, `canonical_value NUMERIC`, `accounting_kind`（`flow|stock|ratio|per_share`）, `is_restated BOOLEAN`, `is_forecast BOOLEAN`, `filing_date DATE`, `uncertain BOOLEAN`, `location JSONB`；
   - `rag.chunks` 升级为统一检索块表：新增 `company_id`, `document_id`, `report_year INT`, `filing_date DATE`, `location JSONB`；真实财报导入（`catalog.py::_import_original` / `reparse_stored` / `apply_corrections`）在事务内**同步**写入统一 `rag.facts` 与 `rag.chunks`（正文段落 + 结构化表格摘要块），保留 `disclosure_documents` 原件与 `disclosure_history` 审计日志。
2. **通用化多格式解析器与可插拔协议 (`app/rag/documents/`)**：
   - 定义 `DocumentParser(Protocol)` 抽象接口（输入 `bytes + filename + options`，输出统一 `ParsedDocument(tables, passages, metadata_hints)`），预留 `Docling/MinerU` 扩展点；
   - 清除 `tables.py` 中的 DHL 欧元与微软行组硬编码：支持 `CNY/USD/HKD/EUR/JPY/GBP` 及中英文量级图例自动识别；HTML 按缩进/加粗/空值父行自动推断行组；展望/预测表自动继承文档 `default_scope`（修复 `F-FORE-01/02`）；
   - `vision.py::layout` 允许表头右侧包含非年份派生列（“同比增减%”“占比%”），扫描件默认渲染 DPI 提升至 `200`（可配置）。
3. **双时间 PIT、跨单位换算与 SQL 聚合引擎升级**：
   - 支持问句与 API `as_of_date` 提取，所有 SQL 查数、聚合、检索统一执行 `filing_date <= $as_of_date`；
   - 行业聚合升级为 `app/rag/sql_aggregate.py`：支持 `MAX / MIN / Top-N / AVG / SUM / COUNT`、`DENSE_RANK()` 并列全量返回、多行业词表动态读自 `rag.entities`（不再硬编码 `corpus.INDUSTRIES`）；强制锁定同一 `scope + period_kind + is_forecast=False + currency`；自动计算行业覆盖率 `covered_companies / total_companies`，输出结构化 `coverage_disclosure`（默认覆盖率 `< 0.5` 拒答，`0.5 ≤ ratio < 1.0` 回答并显式声明缺失公司）。
4. **金融约束混合检索 (`app/rag/retrieve.py` & `store.py`)**：
   - 实体链接层识别全部命中公司（大小写不敏感）、全部行业、全部年份及 `as_of_date`；
   - `as_of_date` 与显式 `document_id` 永远作为 SQL `WHERE` 硬约束；
   - 多行业用 `industry = ANY($industries)`（修复跨行业 `40%→0%` 清零）；
   - 多公司查询启用**分实体配额检索**（每家命中公司保证至少 `floor(top_k / n_companies)` 条候选进入融合，彻底解决单锚定压制）；
   - 年份优先硬过滤，若目标实体命中不足自动回退一级（放宽 `report_year` 为软加权，保留 `as_of_date` 与 `company_id` 硬约束）以兼容次年年报中的比较期/重述表。

**M2 验收门禁**：
- 导入真实多格式财报（含港股 HTML、美元 Excel、Word、更正公告）后，既可走精确查数，又可走语义混合检索与跨公司对比；
- `F-TIME-01`（PIT）、`F-UNIT-01/03/04`、`F-FORE-01/02` 全部 PASS；
- 30 题对抗检索 `meta_filter_plus_hybrid` 跨行业 Full-Recall@8 从 `0.0%` 升至 `≥ 90%`，多公司对比 Full-Recall@5 `≥ 85%`。

---

### Milestone 3：Reviewer 三分类定向补检 + 事实级证据链 + 生产可观测闭环

**目标**：重构生成后审核状态机，消除“错误证据上硬重写”，落地 Claim 级 `verdicts` 与全链路可观测。

1. **移除冗余生成前启发式守卫（彻底删除 `sufficiency.py`）**：
   - 彻底移除 `app/rag/sufficiency.py` 及独立 `pre_guard` / `check_sufficiency` 节点，保持主图精简：`retrieve` 命中为空时直接以 `retrieval_empty` + `failure_class="evidence_gap"` 零模型调用拒答；其余全部非空检索直通 `generate → review_answer` 统一裁判，消除前置启发式误杀与重复维护。
2. **Reviewer 三分类状态机与最多 1 次定向补检 (`app/rag/answer_review.py` & `graph.py`)**：
   - 审核输出严格 Pydantic 校验 Schema：`coverage`、`failure_class`（`generation_error | evidence_gap | unanswerable | null`）、`missing_slot`（`{company?, year?, metric?, scope?, need_cause?}`）、`checks`、`answers`；
   - 状态转换：
     - `unanswerable` → 立即拒答（0 补检、0 修订）；
     - `generation_error` → 同证据修订至多 1 次 + 复审；
     - `evidence_gap`（且 `re_retrieve_count == 0`）→ 触发 `re_retrieve` 节点按 `missing_slot` 定向补检 1 次（查 `rag.facts` 或带缺失实体/期间/因果关键词检索）；仅当补检返回**未在首轮出现的新 chunk/fact** 时才重生成并复审，否则立即带已核实部分与缺口说明安全拒答；
   - 总预算硬封顶：`re_retrieve <= 1`、`revision <= 1`、审核调用 `<= 2`。
3. **事实级 `verdicts` 贯通与遥测升级**：
   - 将每条 Claim 的 `verdicts`（含 `operands` 与 `evidence_locations`）写入 `RAGState`，由 `/ask` SSE 与 `/ask/sync` 统一发布；
   - `rag.query_traces` 迁移新增 `as_of_date TEXT`、`failure_class TEXT`、`re_retrieved BOOLEAN`、`estimated_cost_usd DOUBLE PRECISION`；`/api/traces/summary` 新增 `p99_ms`、`re_retrieve_rate`、`by_failure_class`、`by_attribution`、`estimated_total_cost_usd`；
   - 补齐多进程入库并发保护（`rag.corpus_stats` 批量刷新或轻量 advisory lock，防并发入库行锁死锁）。

**M3 验收门禁**：
- 复跑 SEC 120 题 + 20 题对抗校验集：代码对抗 EDR `≥ 90%`、FKR `≤ 10%`；JSON 围栏探针与 `context=draft` 泄漏探针 100% 通过；
- SSE 单跑 + 无草稿提前泄漏 + `verdicts` 非空且与 `/ask/sync` 逐字段一致；
- `/api/traces/summary` 返回真实 P50/P95/P99、Token 与估算成本。

---

### Milestone 4：轻量级 Pydantic DAG Planner + 跨发行人真实盲测验收

**目标**：支持“Top-N 聚合 + 归因分析”等复合多跳查询，并完成不可作弊的真实财报盲测验收。

1. **Fast Path + 受限白名单 DAG Planner (`app/rag/planner.py`)**：
   - 简单单意图直达 Fast Path（0 额外 LLM 调用）；
   - 复合触发器（多公司对比、多指标/多年份、聚合+归因/次级指标、规则置信度低）调用轻量 LLM 输出 Pydantic `ExecutionPlan`（最多 3 步，算子白名单 `fact_lookup | sql_aggregate | financial_calc | hybrid_retrieve | synthesize`）；
   - 支持步间依赖解析（如 `$s1.companies`）与多实体 `asyncio.gather` 并行扇出；所有数值步骤由 SQL / `Decimal` 确定性执行，最终汇入统一 Reviewer。
2. **独立跨发行人真实盲测与文档对齐**：
   - 冻结一套**未参与任何规则调优的跨发行人真实财报盲测集**（覆盖 A 股 PDF、港股、美股 HTML、通用 Excel、Word 与更正公告，明确标注 `human_verified_source`）；
   - 60 题路由评测 4 类 Accuracy 目标从 `68.3%` 提升至 `≥ 92%`（Macro-F1 `≥ 0.90`）；
   - 同步更新 `README.md`、`QA.md` 与 `docs/evaluation/` 回归对比报告。

---

## 4. 非目标（Out of Scope）

- 不引入 Elasticsearch、Milvus、ClickHouse 等额外存储基础设施（维持单 PostgreSQL + pgvector + Redis 极简部署）；
- 不开放 LLM 生成任意 SQL 或任意 Python 代码执行（防注入与不可控计算错误）；
- 不实现自动联网爬取财报或系统自行预测未来业绩；
- 不在本规格范围内改动 `frontend/` 任何文件。

## 5. 必跑验证命令

```powershell
# 代码风格与类型检查
ruff check app tests scripts evaluation

# 无库单元测试 + 独立评测套件自测
$env:FINRAG_SKIP_DB='1'; $env:EMBEDDING_MODE='mock'; $env:LLM_MODE='mock'
python -m pytest tests/ evaluation/test_evaluation_suite.py -q

# 全量隔离实验与红线门禁复跑
python -m evaluation.run_experiments

# 真库集成测试（启动 docker compose up -d + Redis 后）
Remove-Item Env:FINRAG_SKIP_DB -ErrorAction SilentlyContinue
python -m pytest tests/ -q
```
