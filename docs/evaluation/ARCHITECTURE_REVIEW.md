# FinRAG 架构与全链路源码评审报告（ARCHITECTURE_REVIEW）

> **评审基线**：仓库 HEAD `f74458a`（保留未提交工作区变更 `app/infra/observability.py`、`QA.md`），不依据 `README.md` 推断能力，全部结论均来自逐行源码审计与隔离实测。  
> **核心裁决**：FinRAG 在代码层面是**两套物理同库但逻辑割裂的问答栈**（Stack A：合成研报 RAG/聚合栈；Stack B：真实财报结构化取数栈）。两套栈的数据不互通、检索不互通、校验与拒答协议不互通，且主干链路存在多处**与文档/注释矛盾的死代码**（`check_sufficiency`、`repair_citations`、`cache.healthcheck`、`VerdictsPanel`）及**同步事件循环阻塞隐患**（`rerank` 未进线程池）。

---

## 1. 完整离线数据处理链路追踪

系统存在两条完全独立的离线入库入口，均由 `app/rag/__main__.py::_main()`（L11-53）分发：

### 1.1 Stack A：合成/Markdown 研报 RAG 链路（`rag.documents` / `rag.chunks` / `rag.facts` / `rag.chunk_terms`）

```mermaid
flowchart LR
    A["app/rag/corpus.py::build_corpus"] --> B["app/rag/fact_extract.py::doc_from_report"]
    B --> C["app/rag/ingest.py::ingest_doc"]
    C --> D["app/rag/chunker.py::chunk_document"]
    C --> E["app/rag/embeddings.py::get_embedder.embed"]
    C --> F["app/rag/fact_extract.py::extract_facts"]
    D --> G["app/rag/store.py::upsert_chunks"]
    E --> G
    F --> H["app/rag/store.py::upsert_facts"]
    G --> I["rag.chunks + HNSW + rag.chunk_terms + rag.term_df + rag.corpus_stats"]
    H --> J["rag.facts"]
```

| 阶段 | 文件与函数 | 实际实现细节 | 暴露缺陷 / 边界 |
| --- | --- | --- | --- |
| 语料生成 | `app/rag/corpus.py::build_corpus` (L544-590) | 合成 200 家公司 × 5 年（2021-2025）= 1,000 篇模板 Markdown，固定 5 行业、40 组易混前缀 | 仅限合成模板；年份硬编码 `2021-2025` |
| DTO 剥离 | `app/rag/fact_extract.py::doc_from_report` (L45-58) | 剥离 `report.facts`，避免入库抄真值（RW-1） | 依赖 `source` 命名约定 `{industry}-{idx:03d}-{short}-{year}` |
| 结构分块 | `app/rag/chunker.py::chunk_document` (L127-198) | 按 Markdown `#/##/###` 分段；`\|` 行单独进 `_split_table` 重复表头；正文超 `600` 字按句滑窗 + `60` 字重叠 | `####` 覆盖 `###`（L186 `parts[:1]+[title]`）；重叠后置拼接导致块长超 `max_chars`（实测 200→252） |
| 向量化 | `app/rag/embeddings.py::LocalEmbedder` / `MockEmbedder` (L31-80) | `fastembed` ONNX `BAAI/bge-small-zh-v1.5`（512 维，L2 归一化）；`mock` 为 SHA-256 哈希向量 | 启动自检维度（L40-46），但无 `query_embed` 前缀区分 |
| 事实抽取 | `app/rag/fact_extract.py::extract_facts` (L137-139) | 6 条固定中文正则 + 3 列 Markdown 表格正则 | 只取首次 `pattern.search`（错绑上年比较数）；毛利率/研发费用率不支持负号；>3 列表格 0 命中 |
| 倒排与落库 | `app/rag/store.py::upsert_chunks` / `_index_chunk_terms` (L328-422) | 事务内先扣减旧 `term_df` 再删插 `chunks`，维护 `chunk_terms`、`term_df`、`corpus_stats` | **P0 缺陷**：L400 `_term_frequencies(chunk.text, limit=64)` 仅索引块内前 64 个唯一词，长块后半段对 BM25 不可见；`ingest_corpus` L59-60 对每篇文档重复调用 `chunk_document` + `extract_facts` 两次 |

### 1.2 Stack B：真实多格式财务披露入库链路（`rag.disclosure_*`）

```mermaid
flowchart LR
    A["app/rag/__main__.py --directory/--manifest"] --> B["app/rag/documents/catalog.py::import_directory"]
    B --> C["catalog.py::_import_original (SHA-256 去重)"]
    C --> D["app/rag/documents/parsers.py::parse"]
    D --> D1["pdf.py::parse_pdf (pdfplumber + RapidOCR)"]
    D --> D2["parsers.py::_html (BeautifulSoup)"]
    D --> D3["parsers.py::_xlsx (openpyxl 双读)"]
    D --> D4["parsers.py::_docx + _convert (LibreOffice)"]
    D1 & D2 & D3 & D4 --> E["app/rag/documents/tables.py::extract_values"]
    E --> F["rag.disclosure_documents (BYTEA原件) + disclosure_values + disclosure_passages + disclosure_history"]
```

| 阶段 | 文件与函数 | 实际实现细节 | 暴露缺陷 / 边界 |
| --- | --- | --- | --- |
| 目录批导 | `app/rag/documents/catalog.py::import_directory` (L68-90) | 遍历 `.xlsx/.xls/.html/.htm/.pdf/.docx/.doc`，80 MiB 限制，SHA-256 去重，防符号链接越界 | **致命架构割裂**：入库后**不切块、不向量化、不写 `rag.chunks`、不写 `rag.chunk_terms`、不写 `rag.facts`** |
| 表格/正文解析 | `parsers.py` / `pdf.py` / `vision.py` / `tables.py` | 原生 PDF 表格 + 跨页续表 + 扫描件 RapidOCR（置信度 <0.9 标 `uncertain`）+ 红章去红重读标题 + Excel 公式无缓存标 `uncertain` | 高度绑定试点发行人规则（DHL 欧元表、MSFT 行组、Alphabet 英文归因）；手工 `--manifest` 依赖重 |
| 版本与人工更正 | `catalog.py::apply_corrections` (L251-294) / `reparse_stored` (L105-124) / `_prepare_reparse` (L211-248) | 同原件按 `parser_version` / `parse_revision` 本地重解析，通过 `_locator` 唯一匹配沿用人工更正并写 `disclosure_history` | 仅覆盖“同一份原件的重解析与单元格更正”；对发行人另发的独立“更正公告 PDF”（不同 SHA-256）无文档级 `supersedes` 取代链 |

---

## 2. 完整在线问答、路由、生成、审核与 SSE 发布链路

```mermaid
flowchart TD
    REQ["POST /ask (SSE) 或 /ask/sync"] --> AUTH["app/api/main.py::require_api_key (API Key + Redis Lua 令牌桶)"]
    AUTH --> GRAPH["app/rag/graph.py::build_rag_graph (进程单例)"]
    GRAPH --> UQ["understand_query: 行业单词 + detect_aggregate + select_documents"]
    UQ --> R{"route_after_understand (L162-168)"}
    R -- "1. document_id 非空 或 3. disclosure_documents 非空" --> DIS["disclosure -> documents/query.py::answer_disclosure"]
    R -- "2. aggregate 非空" --> AGG["aggregate_node -> aggregate.py::answer_aggregate (SQL argmax, 零LLM)"]
    R -- "4. 其余" --> RET["retrieve -> retrieve.py::hybrid_search"]
    RET --> RR{"route_after_retrieve"}
    RR -- "retrieved 非空" --> GEN["generate -> llm.py::generate (写入 state.draft)"]
    RR -- "retrieved 为空" --> REV["review_answer -> answer_review.py::finalize_answer"]
    GEN --> REV
    DIS --> PUB["SSE 终态 (answer / refuse) + schedule_query_trace + Langfuse"]
    AGG --> PUB
    REV --> PUB
```

### 2.1 在线关键节点源码映射

1. **API 入口与安全 (`app/api/main.py`)**
   - `require_api_key` (L99-121)：先校验 `X-API-Key` 白名单，再调 `app/infra/cache.py::token_bucket`（Redis Lua 原子令牌桶，故障时 **fail-open**）。
   - `ask_sync` (L177-233) / `ask_stream` (L236-351)：单次请求超时 `SSE_TIMEOUT_S = 120.0`（L53）；SSE 通过 `graph.astream(..., stream_mode=["updates", "values"])` 避免双跑；异步 `schedule_query_trace`（0.25s 预算，写入 `rag.query_traces`）与 `Langfuse`（已移除热路径同步 `flush()`，见 `app/infra/observability.py:88-90`）。
   - **安全与健康检查缺口**：`/health`（L124-126）硬编码返回 `{"status": "ok", "service": "finrag"}`，未检查 PostgreSQL/Redis，与 `cache.py:66` 及 `api/main.py:106` 文档承诺矛盾；`GET /documents/{document_id}/original`（L129-141）未做 `^[a-f0-9]{64}$` 校验（`AskRequest` L96 有校验）。
2. **意图理解与路由 (`app/rag/graph.py`)**
   - `understand_query` (L75-100)：抽取单个 `industry`（L79）、`entities`（L80，仅记日志未下传检索）、`detect_aggregate(q)`（L81）、`select_documents(q, document_id)`（L84）。
   - `route_after_understand` (L162-168)：硬编码 3 级优先级 `document_id > aggregate > disclosure_documents > retrieve`，无多意图拆解、无多跳循环、无跨栈融合。
3. **三条执行分支**
   - **Disclosure 分支** (`app/rag/documents/query.py::answer_disclosure` L257-283)：确定性 SQL 查 `disclosure_values` + `Decimal` 运算（差额/减法/合计/占比/同比）+ 最多 1 次缺口补查（上年可比值或正则因果段落）+ 可选 `assistance.rank_candidates`（仅排序提示）+ 可选 `review_attribution`（仅当 `external_text_review=True` 且 `llm_mode='real'`）。
   - **Aggregate 分支** (`app/rag/graph.py::aggregate_node` L103-128 + `app/rag/aggregate.py::answer_aggregate` L92-118)：查 `rag.facts` 做 SQL `ORDER BY value DESC LIMIT 1`，再经 `supports_body_fact` 反查原文块，**直接到 `END`，跳过 `review_answer`**。
   - **普通 RAG 分支** (`retrieve` L131-155 → `generate` L183-194 → `review_answer` L197-202)：
     - `hybrid_search` (`app/rag/retrieve.py:184-248`)：线程池异步 embedding → `vector_search` (top 8) + `keyword_search` (top 4) → `detect_anchor`（单公司）→ `fuse`（默认 min-max 0.6/0.4）或 `rrf_fuse` → 可选 `rerank`（**同步阻塞在 async 函数内**，L225 未用 `asyncio.to_thread`！）。
     - `generate`：`max_context_chars=12000`、`max_chunk_chars_in_prompt=3000`，`asyncio.to_thread(get_llm().generate, prompt)`，输出仅写 `state["draft"]`。
     - `review_answer` (`app/rag/answer_review.py::finalize_answer` L278-332)：初审（LLM JSON 8s 超时 + 代码 `verify_answer` + `_unsupported_qualifier` + `_answers_target`）→ 不通过则在同一批证据上修订 1 次（16s 超时）并复审（支持 `previous_conflicts` 撤回与 `_supersedes` 去重）→ 终态发布。
4. **前端消费 (`frontend/src/services/sse.ts`, `reducer.ts`, `views/AskView.vue`)**
   - 后端仅在审核完成后发送终态 `answer` 或 `refuse` 完整快照，前端 `reducer.ts:223-252` 整体替换 `streamed`。
   - **失效契约**：`answer_review.py` 从未向 `RAGState` 写入 `verdicts`，导致 `/ask` 与 `/ask/sync` 的 `verdicts` 字段恒为 `[]`，前端 `VerdictsPanel.vue` 在当前主干中永远不会激活。

---

## 3. 功能实现状态矩阵（已实现 / 部分实现 / 未实现 / 死代码）

| 能力域 | 状态 | 源码证据 | 真实能力边界说明 |
| --- | --- | --- | --- |
| 合成研报入库与混合检索 | **已实现（有缺陷）** | `ingest.py`, `store.py`, `retrieve.py` | 仅适用于 Stack A；存在 `limit=64/12` 截断、`abbr` 锚定失效、单行业过滤 |
| 多格式财报解析（PDF/HTML/XLSX/DOCX） | **部分实现** | `app/rag/documents/*.py` | 原生/扫描 PDF、HTML、XLSX 有单发行人试点；Word 零真实文档评测；强依赖手工 `--manifest` 与格式硬编码 |
| 真实财报语义检索与开放问答 | **未实现** | `catalog.py:158-188` | Stack B 不入 `rag.chunks`/`rag.facts`，仅支持结构化精确取数与受限正则归因 |
| 跨文档 SQL 聚合 | **部分实现** | `aggregate.py`, `store.py:287-311` | 仅支持 5 个合成行业的 6 指标 `MAX`；不支持 `MIN/AVG/SUM/Top-N/COUNT`，不处理并列，不归一单位 |
| 生成前证据充分性门禁（`sufficiency.py`） | **死代码（主干未接入）** | `graph.py:248-267` vs `sufficiency.py:19-23` | 仅被 `app/eval/runner.py:358` 与单测调用；生产图已移除该节点，错年份/未来题仍烧 LLM 调用 |
| 自动引用修复（`repair_citations`） | **死代码（主干未接入）** | `verify.py:320-405` | 生产图与 `answer_review.py` 均未调用 |
| Redis 问答缓存（`cache_get`/`cache_set`） | **死代码** | `app/infra/cache.py:79-96` | 仅定义，全仓无调用方 |
| 依赖健康探针（`cache.healthcheck`） | **死代码** | `app/infra/cache.py:99-103`, `api/main.py:124-126` | `/health` 未调用，PG/Redis 宕机仍返回 200 OK |
| 生成后只读审核与 1 轮修订 | **已实现（有容错缺陷）** | `answer_review.py`, `verify.py` | Fail-closed 防草稿直出，但无 JSON mode / fence 清洗，且存在 v2 规则过拟合 |
| 历史时点查询（Point-in-Time / `as_of_date`） | **未实现** | `query.py:441-462`, `catalog.py:385-455` | 无 `as_of_date` 解析与 `report_date` 过滤，提问即报“期间不明确” |
| 独立更正公告取代链 | **未实现** | `catalog.py:25-63`, `query.py:551-552` | 无 `supersedes_document_id` 建模；跨文档同比过滤 `not p["restated"]` 导致误用过期初版数 |
| 多意图拆解 / 多跳检索 / 多轮会话记忆 | **未实现** | `graph.py:162-168,256` | 无 checkpointer，无会话历史注入，无查询分解与多跳循环 |
| 独立跨发行人人工盲标评测 | **未实现** | `docs/eval/answer-review-sec-v2-results.md:7` | SEC 120 题为 Codex 判分，无独立人工盲标；真实披露无跨发行人未调参留出集 |

---

## 4. 关键架构风险与待验证假设

1. **已验证架构瓶颈**：
   - `retrieve.py:225` 在 `async def hybrid_search()` 内同步调用 `rerank()`，一旦生产启用 `FUSION_STRATEGY=rrf_rerank`，单次 140ms CPU ONNX 推理将冻结整个 Uvicorn 事件循环（与 FR-5 对 `embed_query_async` 的优化方向完全相悖）。
   - `api/main.py:86` 在模块导入时固化 `allow_origins=get_settings().cors_origin_list`，`get_settings()` 亦带 `@lru_cache`，动态配置热更新与测试隔离脆弱。
   - 测试守卫不完整：`FINRAG_SKIP_DB=1` 仅覆盖 4 个集成测试文件，其余 5 个 DB/Redis 测试文件未加跳过标记，无容器环境下直接运行 `pytest` 会触发 26 项失败（实测：`237 passed, 81 skipped, 26 failed`）。
2. **待验证假设（当前环境无运行中 Docker pgvector/Redis）**：
   - **假设 H-ARCH-1**：`store.py:160-162` 在空表上以默认参数（`m=16, ef_construction=64`）建立 HNSW 索引并按公司顺序逐批插入，且查询未设置 `hnsw.ef_search`，极可能是存档 `holdout_v2` 纯向量召回（73.75%）较我们实测精确余弦召回（94.37%）低 20.6 个百分点的主因（详见 [RETRIEVAL_BENCHMARK.md](RETRIEVAL_BENCHMARK.md)）。需在真实 pgvector 16 实例上执行 `EXPLAIN (ANALYZE, BUFFERS)` 与 `SET hnsw.ef_search` 对比验证。
   - **假设 H-ARCH-2**：`store.py:340-366` `upsert_chunks` 更新全局单例行 `rag.corpus_stats (id=1)` 与高频 `rag.term_df` 行，多并发入库时极易引发 Postgres 行锁竞争与死锁；当前所有压测仅测读路径，未测读写并发。
