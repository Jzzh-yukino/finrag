# 0023 旧工程演进规格：BGE-M3 多语言检索底座、通用防错不变式与文档索引管理

本文档面向 FinRAG 既有代码库（基线 `d6ea25c` + ADR-20 通用清理态），详细规定如何在**不破坏既有 714+ 离线测试、不污染主库、不中断 CI 零 GPU 流水线**的前提下，分阶段完成底层表示迁移、通用不变式加固、后端文档索引管理 API 与前端轻量契约 v2.1 对齐。遵循 [ADR-21](../adr/0021-multilingual-bge-m3-retrieval-and-general-invariants.md) 与 [术语表](../../CONTEXT.md)。

> **反过拟合铁律**：本规格所有改动严禁参照 R1 题号增补任何发行人名、原表冷门译名或拒答话术枚举。R1 永久冻结为防退化回归护栏；架构封版后使用全新未接触原件的 **R2** 检验真实泛化能力。

---

## 第 0 章：旧工程现状盘点与改造风险矩阵

动手改代码前，必须先锚定旧工程里的 **7 个隐性耦合点** 与对应的安全化解方案：

| # | 旧工程耦合点（真实源码位置） | 直接硬改的风险 | 改造策略 |
| --- | --- | --- | --- |
| 1 | **`vector(512)` 列宽锁死**：[store.py](../../app/rag/store.py#L94) `embedding vector({dim})` 与 [store.py](../../app/rag/store.py#L265-L282) 启动列宽自检 | 直接把默认 `embedding_dim` 改 `1024` 会导致所有旧库（`finrag` / `finrag_ci_test` / 评估库）启动即炸，且依赖 `512` 的单测报错 | `Settings` 保持向后兼容默认值（`fastembed` + `512` + `bm25`），`bge_m3` 作为一等可切换配置（`1024` + `bge_m3_sparse`）；新增 `rag.index_meta` 检测模型/维度漂移，并提供显式 `--reindex-embeddings` 迁移 CLI |
| 2 | **双入库写路径分离**：[ingest.py](../../app/rag/ingest.py#L28-L40)（研报）与 [unified.py](../../app/rag/documents/unified.py#L138-L143)（真实披露原件与人工更正） | 只改 `ingest.py` 漏改 `unified.py`，会导致所有导入财报 `chunk_sparse_terms` 为 0 行 | 把 [store.py](../../app/rag/store.py#L468) `write_chunks()` 升级为唯一原子双写边界（同事务、同 `pg_advisory_xact_lock` 写 `chunks` + `chunk_terms` + `chunk_sparse_terms`）；`ingest.py` 与 `unified.py` 统一改调 `embedder.encode()` |
| 3 | **PyTorch CUDA 线程安全**：[ingest.py](../../app/rag/ingest.py#L74-L82) 与 [rerank.py](../../app/rag/rerank.py) 在并发 `/ask` 下走 `asyncio.to_thread` | 多线程同时调用同一 CUDA 模型会触发 8 GB 显存峰值 OOM 或 tokenizer 锁竞争 | `BGEM3Embedder` 与 `BGEReranker` 内部用 `threading.Lock` + `torch.inference_mode()` 串行 GPU 前向（单问 10–15 ms，显存稳定 < 2.5 GB） |
| 4 | **CI 无 PyTorch / 无 GPU**：GitHub Actions 仅跑 `pip install -e ".[dev]"` + `EMBEDDING_MODE=mock` | 顶层 `import torch` / `from FlagEmbedding import ...` 会让 CI 立即 `ModuleNotFoundError` | 所有 `torch` / `FlagEmbedding` 导入严格延迟到 `BGEM3Embedder.__init__` / `BGEReranker._load` 内；`MockEmbedder.encode()` 同步产出确定性稀疏权重，CI 完整覆盖稀疏 SQL 路径 |
| 5 | **重解析 OCR 成本高**：PDF 扫描/内嵌图原件（如 200+ 页港股年报）完整重解析耗时长 | 仅更换向量模型却要求重跑 `--reparse-stored` 会浪费数分钟 OCR 且破坏 `parse_revision` | `--reindex-embeddings` 直接读取 `rag.chunks.text` 批量重算向量与稀疏权重，**零 OCR、零改动 `disclosure_*` 审计记录** |
| 6 | **静态翻译/繁简补丁残留**：[retrieve.py](../../app/rag/retrieve.py#L174-L200) `_SIMP_TO_TRAD`、[graph.py](../../app/rag/graph.py#L333-L355) `english_terms` 注入 | `bge_m3_sparse` 模式下若继续注入 `_SEARCH_ENGLISH`，会污染跨语言消融结论 | `retrieve.py` 立即移除 49 字 `_SIMP_TO_TRAD`；`graph.py` 仅在 `lexical_mode == "bm25"` 时启用精简版通用 `english_terms`，`bge_m3_sparse` 下完全走纯多语言检索 + 重排 |
| 7 | **API 方法与长耗时请求**：[api/main.py](../../app/api/main.py#L114) CORS 仅允许 `GET, POST`，且大 PDF 导入/全库重建耗时可达分钟级 | 同步 HTTP 导入/重建会触发 120s 超时；`DELETE` 未放行会被 CORS 拦截；并发重建会打爆 GPU 与 DB 锁 | CORS 放行 `DELETE`；耗时操作（上传导入、单文档重解析、重建索引）统一走进程内异步任务管理器（`jobs.py`）+ 单飞互斥锁（并发重建返回 `409 Conflict`）+ 轮询端点 |

---

## 第 1 章：数据库 Schema 增量演进与零破坏迁移方案

### 1.1 新增表与索引（[app/rag/store.py](../../app/rag/store.py) `SCHEMA_SQL`，完全幂等）

所有新 DDL 均使用 `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`，对既有 12 表零破坏：

```sql
-- 1. BGE-M3 学习型稀疏倒排表（与既有 rag.chunk_terms BM25 并存，支持零重建同快照消融）
CREATE TABLE IF NOT EXISTS rag.chunk_sparse_terms (
    chunk_id BIGINT NOT NULL REFERENCES rag.chunks(id) ON DELETE CASCADE,
    token_id INTEGER NOT NULL,
    weight   REAL NOT NULL,
    PRIMARY KEY (chunk_id, token_id)
);
CREATE INDEX IF NOT EXISTS chunk_sparse_token_chunk_weight_idx
    ON rag.chunk_sparse_terms (token_id, chunk_id) INCLUDE (weight);

-- 2. 检索索引元数据单行表（防止更换模型/维度后静默错配，支撑索引状态面板）
CREATE TABLE IF NOT EXISTS rag.index_meta (
    id                INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    embedding_backend TEXT NOT NULL DEFAULT '',
    embedding_model   TEXT NOT NULL DEFAULT '',
    embedding_dim     INTEGER NOT NULL DEFAULT 0,
    sparse_model      TEXT NOT NULL DEFAULT '',
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

> **设计说明**：
> - `rag.chunk_sparse_terms` 不需要全局 `term_df` / `corpus_stats`：BGE-M3 的 `lexical_weights` 已由神经网络在推理期完成词项重要性加权（内置逆文档频先验），删除旧块时依赖 `ON DELETE CASCADE` 自动清理，写入路径比 BM25 更简单、锁持有时间更短；
> - `token_id` 采用 `INTEGER`（4 字节）而非 `TEXT`，B-Tree 覆盖索引体积显著小于字符串二元组索引，且直接匹配 `BGEM3FlagModel` 输出的 XLM-R 词表 ID。

### 1.2 精确稀疏检索 SQL（`store.sparse_search`）

严格复刻已消除 PostgreSQL 第 6 次预编译泛型计划悬崖的双分支结构（[store.py](../../app/rag/store.py#L756-L802)）：

- **无过滤条件时**：以 `unnest($1::int[], $2::real[]) AS q(token_id, weight)` 驱动，通过覆盖索引 `chunk_sparse_token_chunk_weight_idx` 走 Index-Only Scan 聚合 `SUM(q.weight * st.weight)` 取 Top-K，再回表 `rag.chunks` 与 `rag.documents`；
- **存在硬过滤条件（`document_id` / `company` / `years` / `as_of_date` / `industries` / `prose_only`）时**：先 `WITH candidates AS MATERIALIZED (SELECT c.id FROM rag.chunks c ... WHERE ...)` 锁定候选块集合，再通过主键 `(chunk_id, token_id)` 精确连接 `rag.chunk_sparse_terms` 并聚合 `SUM(q.weight * st.weight)`，**零空召回风险**。

### 1.3 既有数据库 512 → 1024 安全迁移方案（`python -m app.rag --reindex-embeddings`）

严禁在 `init_store()` 里隐式 `ALTER TABLE` 破坏旧库！迁移必须由工程师或运维显式触发：

1. **隔离优先原则**：先在新建隔离库（如 `finrag_bge_m3_eval`）或备份副本验证通过，**绝不直接拿主库做首跑试验**；
2. **CLI 契约**：`python -m app.rag --reindex-embeddings [--batch-size 64] [--sparse-only] [--document-id <sha256>]`
   - 若指定 `--sparse-only` 且当前列宽与配置一致：跳过 `ALTER COLUMN` 与 HNSW 重建，仅批量读取 `rag.chunks(id, text)` 补齐 `rag.chunk_sparse_terms`（并保持 `rag.chunk_terms` 不变）；
   - 若维度变化（如 `512 → 1024`）或全量重算：
     1. 获取全局迁移咨询锁 `pg_advisory_lock(1734439527, 2)`；
     2. `DROP INDEX IF EXISTS rag.chunks_embedding_hnsw`；
     3. 若列宽不同：`ALTER TABLE rag.chunks ALTER COLUMN embedding TYPE vector({dim}) USING NULL`；
     4. 清空待重建范围的 `rag.chunk_sparse_terms`（**不动 `rag.chunk_terms` / `rag.term_df` / `rag.corpus_stats`**）；
     5. 按 `id` 游标分页读取 `rag.chunks(id, text)`，以 `batch_size=64` 调用 `embedder.encode(texts)`，逐批回写 `rag.chunks.embedding` 与 `rag.chunk_sparse_terms`（RTX 5060 下 6 万块约 4 分钟，显存恒定 ~1.2 GB）；
     6. 重建 HNSW 索引（`vector_cosine_ops`, `m=24, ef_construction=128`）+ `ANALYZE rag.chunks; ANALYZE rag.chunk_sparse_terms;`；
     7. 更新 `rag.index_meta`；释放锁。
3. **回滚方案**：若需回退旧模型，切回 `.env` 中 `EMBEDDING_BACKEND=fastembed`、`EMBEDDING_DIM=512`、`LEXICAL_MODE=bm25`，并重新执行 `--reindex-embeddings`（或在独立隔离库上直接切回旧 `PG_DSN` 即可秒级回滚）。

---

## 第 2 章：分阶段改造规格（4 个可独立验收的 Phase）

> **为什么按此顺序切分**：Phase 1 完全不依赖模型升级或 DB 迁移，可第一时间补齐当前最关键的两条通用防错底线并跑绿全量测试；Phase 2 落地 BGE-M3 核心检索与双写存储；Phase 3–4 补齐文档索引管理 API 与前端轻量契约。每个 Phase 独立提交，出问题可精准回退。

---

### Phase 1（P0）：审阅协议不变式 + 结构化多指标 Fail-Closed 护栏

**目标**：零模型变动、零 DB 变更，先堵住通用防幻觉与拒答协议的两处结构性缺口。

#### 1.1 `ReviewPayload.answer_stance` 与表行限定词绑定（[app/rag/answer_review.py](../../app/rag/answer_review.py)）
- **Schema 扩展**：
  - `ReviewPayload` 新增字段：
    ```python
    answer_stance: Literal["answered", "declined_missing_evidence"] = "answered"
    ```
  - `_normalize_review_payload()` 兼容旧 mock 或缺省返回（缺失或 `None` 时默认 `"answered"`，非法值走 `review_schema_error` 严格校验）。
- **审阅指令升级（`_REVIEW_INSTRUCTIONS`）**：
  - **立场判定**：明确规定当草稿结论是“证据未披露、无法确定、无法给出所问数字/原因”（含对“能否给出……”类问句回答“不能/无法”）时，必须输出 `answer_stance="declined_missing_evidence"`，且 `coverage` 只能为 `"partial"` 或 `"none"`、`answers` 必须为空；
  - **表行限定词强绑定**：对任何源自财报表格的数值论断，必须核对数字对应**整行表项标签的所有口径与归属限定词**（归母 vs 含少数股东损益/非控制性权益、合并 vs 母公司、持续经营 vs 终止经营、更正前 vs 更正后、扣非 vs 未扣非）；相邻行张冠李戴必须判 `contradicted`。
- **代码硬护栏（`_review_once` / `_answers_target` / `DraftReview`）**：
  - `DraftReview` 记录 `answer_stance: str = "answered"` 并透传至 `review_answer` 节点 `trace.detail`；
  - 若 `result.answer_stance == "declined_missing_evidence"`，无论草稿措辞或语种，强制将 `coverage` 从 `"complete"` 降级为 `"partial" if supported else "none"`，且 `failure_class` 不得为 `None`（默认 `"evidence_gap"`），彻底杜绝拒答正文被标成 `status="done"`；
  - 既有 `is_declining_answer()` 保留作为模型误标 `"answered"` 时的次级安全网，不再追加针对性短语正则。

#### 1.2 多指标 / 多年份无算子 Fail-Closed 不变量（[app/rag/documents/query.py](../../app/rag/documents/query.py)）
- **不变量位置**：在 `_answer_values()` 完成 `metrics` 提取与子串归并之后、进入单指标查数分支之前：
  - 若 `not operation` 且满足以下任一条件：
    1. 归一化去重后存在 `>= 2` 个互不为子串的独立财务指标；或
    2. 存在 `>= 2` 个显式年份（如 `2024` 与 `2023`）且 `not yoy` 且问句未限定单一截止日（避免误杀 `2023/24` 单财年问句）；
  - **禁止**静默取 `metrics[0]` 或单一年度返回 `status="done"`！
  - 统一返回 `status="insufficient"`、`evidence_gap="问句包含多个指标或期间但运算关系不明确"`；在 `_attach_fallback_meta()` 中不阻断已授权原件（`fallback_eligible=True`），让单文档检索 + Reviewer 安全处理任意未见自然语言比较/差额表达，未授权原件则按门禁拦死。

#### 1.3 Phase 1 验收测试
- 新增 `tests/test_0023_general_invariants.py`：
  - 中英文多种未见拒答句式（含极性可行性问句）经 `answer_stance="declined_missing_evidence"` 100% 强制判 `insufficient`；
  - 表格相邻行限定词错配（`Net loss` vs `Net loss attributable to parent`）经审阅 `contradicted` 拦截；
  - 中英文任意未见双指标/双年份无算子问句（如 `"总资产与总负债的净差值"`、`"excess of revenue over cost"`）绝不静默返回单指标 `done`；合法单财年标签（`2023/24`）与父子串指标名（`归属于母公司股东的净利润`）不误杀。

---

### Phase 2（P0）：BGE-M3 多语言底座 + PostgreSQL 稀疏倒排 + Stage-2 多语言精排

**目标**：在不破坏 `mock` 与 `fastembed + bm25` 兼容路径的前提下，全面接通 `BAAI/bge-m3`（Dense 1024-d + Sparse）与 `BAAI/bge-reranker-v2-m3`。

#### 2.1 配置项（[app/core/config.py](../../app/core/config.py) & `.env.example`）
新增配置（均支持环境变量，默认值保持旧工程兼容）：
```python
# Embedding 后端：fastembed（轻量 CPU ONNX）| bge_m3（可选 GPU/Torch Dense+Sparse）
embedding_backend: str = "fastembed"
embedding_device: str = "auto"         # auto | cuda:0 | cpu
embedding_fp16: bool = True
embedding_batch_size: int = 64

# 词法/稀疏通道：bm25（既有中文二元组倒排）| bge_m3_sparse（PostgreSQL 稀疏倒排）
lexical_mode: str = "bm25"

# 重排后端：auto（bge-reranker-v2-m3 优先 FlagReranker，否则 fastembed）| flag | fastembed
rerank_backend: str = "auto"
rerank_model: str = "BAAI/bge-reranker-base"  # 启用 bge-m3 时推荐配为 BAAI/bge-reranker-v2-m3
```
**启动期强校验**：
- `lexical_mode not in {"bm25", "bge_m3_sparse"}` 或 `embedding_backend not in {"fastembed", "bge_m3"}` → 立即 `ValueError`；
- `embedding_mode == "local"` 且 `lexical_mode == "bge_m3_sparse"` 但 `embedding_backend != "bge_m3"` → 立即 `ValueError`（防止配置出无稀疏产出的矛盾组合）。

#### 2.2 嵌入器升级（[app/rag/embeddings.py](../../app/rag/embeddings.py)）
- 新增数据结构：
  ```python
  @dataclass(frozen=True)
  class EncodeResult:
      dense: np.ndarray                          # (N, dim) float32 L2-normalized
      sparse: list[dict[int, float]] | None = None
  ```
- `Embedder` 协议保留 `embed(texts) -> np.ndarray`，新增 `encode(texts, *, return_sparse: bool = True) -> EncodeResult` 及只读属性 `supports_sparse: bool`、`backend: str`、`model_name: str`。
- **三种实现**：
  1. `MockEmbedder`：`supports_sparse=True`，`encode()` 返回确定性哈希 `dense`（`dim` 维）与基于词/二元组 SHA-256 哈希生成的确定性 `{int_token_id: float_weight}`，使 CI 零 GPU 测通全部稀疏 SQL 与 RRF；
  2. `LocalEmbedder`（既有 `fastembed`）：`supports_sparse=False`，行为零改动；
  3. `BGEM3Embedder`（延迟导入 `torch` 与 `FlagEmbedding.BGEM3FlagModel`）：
     - 加载优化：优先用 `huggingface_hub.snapshot_download(model_name, ignore_patterns=["onnx/*", "*.onnx*", "imgs/*"])` 避免重复拉取 2.3 GB ONNX 副本；
     - 自动检测 CUDA（`device == "auto"` 时优先 `cuda:0`，否则 `cpu` + 自动关 `fp16`）；
     - 进程级 `threading.Lock` + `torch.inference_mode()` 保护 `.encode(...)`，将 `lexical_weights` 转换为 `{int(k): float(v) for k, v in d.items() if float(v) > 0}` 并做 L2 归一检查与启动维度自检；
     - 提供 `reset_embedder()` 供测试与切换配置使用。

#### 2.3 统一存储双写与稀疏检索（[app/rag/store.py](../../app/rag/store.py)、[app/rag/ingest.py](../../app/rag/ingest.py)、[app/rag/documents/unified.py](../../app/rag/documents/unified.py)）
- `store.write_chunks(conn, source, chunks, vectors, sparse_weights=None)`：
  - 始终写入 `rag.chunks` + `rag.chunk_terms`（BM25，保留消融能力）；
  - 当 `sparse_weights is not None` 时，同步批量 `copy_records_to_table("chunk_sparse_terms", columns=("chunk_id", "token_id", "weight"), ...)`；
  - 更新 `rag.index_meta`；
- `store.sparse_search(query_weights: dict[int, float], top_k: int, ...)`：实现第 1.2 节的动态 `WHERE` + `MATERIALIZED` 覆盖索引精确内积检索；
- `store.reindex_embeddings(*, batch_size: int = 64, sparse_only: bool = False, document_id: str | None = None, on_progress=None)`：实现第 1.3 节零 OCR 迁移能力，供 CLI 与 API 共用；
- `store.get_index_status()`：返回 `rag.index_meta`、当前运行时配置、`chunks_count`、`bm25_chunks`、`sparse_chunks`、`outdated_parser_docs`、`index_consistent`；
- `ingest.py`（含 `embed_query_with_sparse_async`）与 `unified.py`（`sync_disclosure`）统一切换至 `embedder.encode()` 并传入 `sparse_weights`。

#### 2.4 检索策略分发、重排升级与旧补丁清理（[app/rag/retrieve.py](../../app/rag/retrieve.py)、[app/rag/rerank.py](../../app/rag/rerank.py)、[app/rag/graph.py](../../app/rag/graph.py)、[app/rag/documents/assistance.py](../../app/rag/documents/assistance.py)）
- **`retrieve.py`**：
  - **彻底删除 49 字手写 `_SIMP_TO_TRAD` 表**；
  - `hybrid_search()` 一次调用 `encode_query_async(question)` 同时获得 `(qv, q_sparse)`；
  - 根据 `settings.lexical_mode` 分发第二路召回：
    - `bge_m3_sparse`：走 `store.sparse_search(q_sparse, ...)`，命中渠道标记 `via=["sparse"]`（RRF 融合与 `vector` 合并后可同时含 `["vector", "sparse"]`）；**不运行** `english_terms` 二次 BM25 注入；
    - `bm25`：保持既有 `store.keyword_search(question, ...)`，`via=["keyword"]`；
  - `detail` 透出 `embedding_backend`、`embedding_model`、`lexical_mode`、`rerank_model`（生效时）、`sparse_hits`（或 `keyword_hits`），同时保留既有 `vector_hits / keyword_hits / both_hits` 字段向后兼容（`bge_m3_sparse` 下 `keyword_hits` 与 `sparse_hits` 同步填值，避免破坏旧测试与旧前端）。
- **`rerank.py`**：
  - 支持 `FlagEmbedding.FlagReranker`（用于 `BAAI/bge-reranker-v2-m3`，受独立 `threading.Lock` + `torch.inference_mode()` + FP16 保护），并在 `bge-m3` extra 未安装或模型不可用时优雅降级到 `fastembed` 或原序返回（严格保持原有非破坏降级契约）；
  - 重排后将 `rerank_score` 与 `"rerank"` 透出至 `RetrievalInspectItem`。
- **`assistance.py`**：
  - `coarse_rank_rows()` 在 `embedding_mode != "mock"` 时继续复用 `get_embedder().embed(...)`（切换到 BGE-M3 后自动升级为 1024 维多语言语义粗排，中英繁同义表行直接排进 Top-24，无需再扩张 `_SEARCH_ENGLISH`）。
- **`app/rag/__main__.py`**：
  - 新增 `--reindex-embeddings`、`--sparse-only`、`--batch-size` CLI 参数，支持一键完成旧库无 OCR 升级。

---

### Phase 3（P1）：文档与索引管理后端 API 与异步任务状态机

**目标**：把原本仅存于 CLI 的文档导入、重解析、删除与索引重建能力，以安全、可观测、异步非阻塞的 REST API 暴露给前端与运维。

#### 3.1 新增模块与修改范围
- 新增 `app/rag/documents/jobs.py`：轻量进程内有界异步任务管理器（`asyncio.create_task` + 最多保留最近 50 条任务记录 + 全局重索引单飞锁 `asyncio.Lock` + 单文档重解析锁，防并发任务打满 GPU/DB）。
- 扩展 [app/rag/documents/catalog.py](../../app/rag/documents/catalog.py)：
  - `list_documents(limit, offset, q)`：联合 `rag.disclosure_documents`、`rag.documents`、`rag.chunks`、`rag.chunk_sparse_terms`、`rag.disclosure_values` 返回每份原件的完整治理与索引状态；
  - `import_uploaded_bytes(data, filename, metadata, *, reparse=False)`：复用 `_import_original()`（保留 80 MiB 上限、后缀白名单、SHA-256 幂等、**默认 `external_text_review=False` & `external_vision=False` 严禁静默授权**）；
  - `delete_document(doc_id)`：单事务内持有 `pg_advisory_xact_lock(1734439527, 1)`，先扣减 `rag.term_df`，再删除 `rag.disclosure_documents`（级联清理 `disclosure_values`、`disclosure_passages`、`disclosure_history`、`rag.documents`、`rag.chunks`、`rag.chunk_terms`、`rag.chunk_sparse_terms`、`rag.facts`），刷新 `rag.corpus_stats` 并清公司名缓存。
- 扩展 [app/api/main.py](../../app/api/main.py)（全部受 `require_api_key` 保护；CORS `allow_methods` 扩展为 `["GET", "POST", "DELETE"]`）：

| 方法与路径 | 用途 | 关键安全与契约要求 |
| --- | --- | --- |
| `GET /api/documents/index-status` | 全局向量/稀疏/BM25 索引健康快照 | 返回 `embedding_backend`、`embedding_model`、`embedding_dim`、`db_embedding_dim`、`lexical_mode`、`rerank_model`、`total_documents`、`disclosure_documents`、`total_chunks`、`bm25_chunks`、`sparse_chunks`、`outdated_parser_docs`、`index_consistent`、`active_reindex_job_id` |
| `GET /api/documents` | 分页列出已导入披露原件 | 支持 `limit`、`offset`、`q`（按文件名/公司过滤）；每条含 `id`、`filename`、`company`、`document_type`、`report_year`、`filing_date`、`parser_version`、`needs_reparse`、`parse_revision`、`values_count`、`pending_count`、`chunks_count`、`sparse_chunks_count`、`external_text_review`、`external_vision`、`created_at` |
| `POST /api/documents/import` | 上传单份原件并异步导入解析 | `multipart/form-data`（`file` + 可选 `company` / `filing_date` / `report_year` / `external_text_review` / `reparse`）；先做扩展名与 ≤ 80 MiB 校验，立刻返回 `202 Accepted` + `job_id` |
| `POST /api/documents/{document_id}/reparse` | 按当前解析器版本重解析单份原件 | 返回 `202 Accepted` + `job_id`；保留已人工核验记录，权限默认收敛 |
| `POST /api/documents/reindex` | 触发异步向量/稀疏重建 | JSON body `{scope: "sparse_only" \| "all", document_id?: string}`；已有重建任务运行时返回 **`409 Conflict`** |
| `DELETE /api/documents/{document_id}` | 删除原件并原子清理全部衍生索引 | 仅接受 64 位十六进制 `document_id`；404 找不到；成功后同步刷新 `term_df` 与 `corpus_stats` |
| `GET /api/documents/jobs/{job_id}` | 查询异步导入/重解析/重建任务状态 | 返回 `job_id`、`kind`、`status`（`queued \| running \| done \| failed`）、`progress`（`processed` / `total`）、`result`、`error`（脱敏，绝不泄漏 DSN/堆栈） |

> **说明**：`POST /api/documents/import` 需要 `python-multipart`（若当前 `.venv` 未安装，需在 `pyproject.toml` 核心依赖补充 `python-multipart>=0.0.9` 并通过 CI 验证）。

---

### Phase 4（P1）：前端轻量契约 v2.1 对齐 + 文档与索引管理视图

严格遵循仓库前端规范（TypeScript 2 空格、单引号、无分号；全部状态与格式化逻辑下沉 `frontend/src/services/`；零破坏现有 95 项 Vitest 单测）：

#### 4.1 轻量契约 v2.1 对齐（检索透视 + 审阅立场）
- [frontend/src/types/events.ts](../../frontend/src/types/events.ts)：
  - `RetrievalInspectItem` 新增可选 `rerank_score?: number`；
  - 新增 `AnswerStance = 'answered' | 'declined_missing_evidence'`、`LexicalMode = 'bm25' | 'bge_m3_sparse'`。
- [frontend/src/services/reducer.ts](../../frontend/src/services/reducer.ts)：
  - `RetrievalMeta` 新增可选 `embedding_backend`、`embedding_model`、`lexical_mode`、`rerank_model`、`sparse_hits`；
  - `ReviewMeta` 新增可选 `answer_stance?: AnswerStance`；
  - `RETRIEVAL_VIA_LABELS` 补齐 `sparse: 'BGE-M3 Sparse'`、`dense: 'Dense 向量'`、`rerank: 'M3 重排'`；新增 `answerStanceLabel()`。
- [frontend/src/components/RetrievalInspectorDrawer.vue](../../frontend/src/components/RetrievalInspectorDrawer.vue)：
  - **检索命中明细**区：顶部展示当前 `lexical_mode` / `embedding_model` 轻标签；第二块命中统计随 `lexical_mode` 动态显示 `Sparse 命中` 或 `BM25 命中`；命中明细表若存在 `rerank_score` 时在得分旁轻展示精排分；
  - **答案校验**区：新增 `作答立场` 标签（`已作答` / `证据不足拒答`），直观呈现 Reviewer 一等拒答判定结果。
- [frontend/src/views/AskView.vue](../../frontend/src/views/AskView.vue)：
  - 支持从路由 query `?document_id=<sha256>` 自动预填当前限定原件并展示当前原件文件名提示条（支持一键清除限定）。

#### 4.2 轻量「文档与索引管理」视图
- 路由与导航：[frontend/src/router/index.ts](../../frontend/src/router/index.ts) 新增 `/documents`，[frontend/src/App.vue](../../frontend/src/App.vue) 顶部三栏：`研报问答` · `文档与索引` · `运行遥测`。
- 新增 3 个文件（与 `TracesView` 同构）：
  1. `frontend/src/services/documents.ts`：类型定义、REST 客户端（复用 `API_BASE` / `API_KEY`）、索引一致性与状态格式化纯函数；
  2. `frontend/src/composables/useDocuments.ts`：列表加载、上传导入、重解析、触发重建、删除与任务轮询生命周期管理（组件卸载自动清理定时器）；
  3. `frontend/src/views/DocumentsView.vue`：保持项目既有「阅读室 / 浅纸面」设计语言（无重型组件库）：
     - **顶部索引状态条（KPI 卡片）**：当前 Embedding 模型与维度（含维度/模型漂移告警条）、生效词法模式（`BGE-M3 Sparse` vs `BM25`）、稀疏/BM25 覆盖块数、待升级解析文档数 + `仅补建 Sparse` / `全量重建索引` 按钮（含实时进度条与防重复点击）；
     - **轻量原件上传区**：支持选择 PDF/HTML/DOCX/XLSX、可选填公司名与披露日、**显式勾选 `外部文本审阅授权`（默认关闭）**；
     - **原件治理列表**：展示公司、文件名、解析版本（旧版标提醒）、可用值/待核验数、块数与 Sparse 覆盖状态、授权标签，以及三个高频操作：`针对该原件提问`（跳 `/?document_id=...`）、`重解析`、`删除`（二次确认）。

---

## 第 3 章：控制变量消融实验与验收标准

### 3.1 同快照 4 组检索消融（隔离库 `finrag_bge_m3_eval`，零外部付费 Token）

在同一份已同时写入 1024 维 Dense + `chunk_sparse_terms` + `chunk_terms` 的隔离库上，仅切换环境变量控制变量跑检索评测（Recall@K / MRR / nDCG / P50 & P95 延迟）：

| 实验组 | `EMBEDDING_BACKEND` | `LEXICAL_MODE` | `FUSION_STRATEGY` | 目的 |
| --- | --- | --- | --- | --- |
| Baseline A | `fastembed` (`bge-small-zh-v1.5`) | `bm25` | `rrf` | 旧底座基线 |
| Exp B | `bge_m3` | `bm25` | `rrf` | 隔离衡量 **Dense 升级（512→1024 多语言）** 净收益 |
| Exp C | `bge_m3` | `bge_m3_sparse` | `rrf` | 隔离衡量 **BM25 → BGE-M3 Sparse** 净收益 |
| Exp D | `bge_m3` | `bge_m3_sparse` | `rrf_rerank` (`bge-reranker-v2-m3`) | 衡量 **Stage-2 多语言精排** 对跨语言查数/归因的增益与延迟代价 |

### 3.2 端到端硬性验收门槛

1. **离线 & CI 零退化**：
   - `.venv\Scripts\ruff.exe check app tests scripts evaluation` 全绿；
   - 离线无 DB 测试（`PG_DSN="" FINRAG_SKIP_DB=1 LLM_MODE=mock EMBEDDING_MODE=mock`）零失败，且模拟环境证明**未导入 `torch` / `FlagEmbedding`**；
   - 隔离真库全量 `pytest`（`finrag_ci_test` + Redis DB 1）零失败（仅 LibreOffice 1 项可选跳过）；
   - 前端 `npm run build` + `npm test` 全部通过（覆盖 Contract v2.1 新字段、文档列表/上传/重建/删除服务单测）。
2. **R1 回归防退化护栏**（用户授权付费 API 后在隔离库运行，**仅作回归检验、禁止调参**）：
   - 数值错答 = `0`（或较基线严格下降且无新错答类别）；
   - 预期拒答 = `14/14`（`0` 误放）；
   - `answer_stance` 与多指标 Fail-Closed 拦截零误杀。
3. **全新 R2 独立人工盲测（泛化终极检验）**：
   - 采集 4–6 份完全未接触过的新发行人/新行业/多语种原件，人工核验建标后一次性盲跑，检验无静态翻译表条件下的真实跨市场泛化能力。

---

## 第 4 章：实施边界与不做的事（Non-Goals）

为防止工程范围失控，本规格明确**不做**：
- 不引入 Celery / RQ / RabbitMQ 等外部任务队列（单机进程内 `asyncio` 任务表 + 单飞锁足够支撑当前规模，不扩大部署面）；
- 不支持批量多文件并发上传与复杂 RBAC 多租户权限系统（沿用现有 `X-API-Key` + 单份上传）；
- 不把 BGE-M3 ColBERT 多向量矩阵落库（每个 token 存 1024 维向量会使 PostgreSQL 存储膨胀百倍，Stage-2 采用 `bge-reranker-v2-m3` 在线精排 Top-20 性价比远高于持久化 ColBERT）；
- 不在前端暴露修改底层数据库密码/模型下载源的危险运维表单（模型切换仍走受控环境变量 + 重启，前端仅负责观测状态与触发安全索引重建）。
