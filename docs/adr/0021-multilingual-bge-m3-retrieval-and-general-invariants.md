# ADR-21 多语言 BGE-M3 检索底座、关系型稀疏倒排与通用防幻觉不变式

2026-12-21 经架构复盘与本机 GPU 实测确认。本决策旨在系统性终止面向单一开发回归集（R1）的静态词表与短语正则修补，将 FinRAG 从“中文单语检索 + 手工双语补丁”演进为“多语言 Dense + Learned Sparse + 多语言精排 + 通用协议不变式”的通用金融文档问答架构。延续 ADR-01 / ADR-02 以及 [ADR-18](0018-real-filing-recall-and-controlled-fallback.md) / [ADR-19](0019-narrative-attribution-entity-scope-and-review-resilience.md) / [ADR-20](0020-primary-statement-precedence-and-narrative-recall.md)。

---

## 1. 背景与反过拟合复盘

在 SPEC 0020 → Parser v10 迭代中，规则化表格解析与会计公理（负列报费用减法、列级口径、三大主表隔离、主表优先级、52/53 周财年可比性等）带来了通用收益；但同时暴露出一个结构性反模式——**用封闭静态规则对抗开放自然语言**：

1. **跨语言检索依赖逐行静态词表**：`app/rag/documents/assistance.py` 中的 `_SEARCH_ENGLISH` 与 `EXACT_ALIAS_GROUPS` 曾混入多条 R1 财报特有行名的逐字译名（已在 2026-12-21 撤回），`app/rag/retrieve.py` 也存在 49 字手写 `_SIMP_TO_TRAD` 映射。换一份全新语种/行业财报即立刻退化。
2. **拒答判定依赖措辞枚举**：`is_declining_answer()` 通过正则枚举拒答句式，面对未见措辞（如“无法仅根据这份一季报确定”）会漏判为 `done`。
3. **多指标问句在算子未命中时静默降级**：当问句包含 `>= 2` 个财务指标或 `>= 2` 个期间但使用未覆盖的自然语言运算表达时，`query.py` 可能回落到只回答第一个指标并返回 `status="done"`。
4. **回退检索易读错相邻表行**：`fallback_rag` 场景下，模型易将总额行（如含少数股东损益的净利润）当作归母行或母公司行，现有审阅指令未强制逐词绑定表格行限定词。

**第一性原理职责切分**：
- **确定性代码层**仅承担跨市场/跨行业恒成立的公理与护栏：表格几何拓扑、会计口径/量纲/版本公理、权限门禁与 Fail-Closed 状态不变式；
- **表示与审阅模型层**承担开放域自然语言对齐：多语言语义/词项检索、多语言精排、审阅作答立场与行限定词核验。

---

## 2. 架构决策

### 决策一：可选 GPU 依赖 `.[bge-m3]` + 可插拔检索策略（保留 BM25 作消融基线）

- **依赖隔离**：在 `pyproject.toml` 新增可选依赖组 `bge-m3 = ["torch>=2.7", "FlagEmbedding>=1.4"]`。默认核心依赖与 CI（`pip install -e ".[dev]"` + `EMBEDDING_MODE=mock`）**零 PyTorch、零 GPU、零权重下载**。本机 RTX 5060 Laptop GPU（Blackwell `sm_120`）通过 `torch+cu128` 实测 `BAAI/bge-m3` FP16 单次前向同时输出 Dense（1024 维）+ Sparse 吞吐达 **`245.3 chunks/s`**，峰值显存仅 **`1,171 MB`**。
- **策略解耦**：
  - `EMBEDDING_BACKEND`: `fastembed | bge_m3`（与 `EMBEDDING_MODE=local | mock` 正交；`mock` 模式同时产出确定性哈希 Dense 与确定性 Sparse，保障全链路可在无 GPU 的 CI 完整测试）；
  - `LEXICAL_MODE`: `bm25 | bge_m3_sparse`。**保留既有 BM25 倒排表与查询链路**，入库时双写 `chunk_terms`（BM25）与 `chunk_sparse_terms`（BGE-M3 Sparse），使同一隔离数据库快照可零重建对比 `BM25` vs `BGE-M3 Sparse` vs `BGE-M3 Dense+Sparse` 消融实验；
  - **并发显存保护**：PyTorch CUDA 推理通过进程级互斥锁（`threading.Lock`）+ `torch.inference_mode()` 串行化 GPU 前向（单问约 10–15 ms），在 `asyncio.to_thread` 并发请求下杜绝 8 GB 显存 OOM 与 tokenizer 线程竞争。

### 决策二：PostgreSQL 关系型稀疏倒排表 + 覆盖索引（不硬绑 `pgvector sparsevec`）

- 不采用 `pgvector` 的 `sparsevec` 类型（避免强绑定 pgvector >= 0.7 版本、25 万维稀疏索引兼容性及 post-filter 空召回风险）。
- 延续已验证无第 6 次泛型计划悬崖的关系型倒排架构，新增：
  - `rag.chunk_sparse_terms(chunk_id BIGINT, token_id INT, weight REAL, PRIMARY KEY (chunk_id, token_id))`（外键 `ON DELETE CASCADE` 自动随 `rag.chunks` 清理，无需维护 `term_df` 扣减）；
  - 覆盖索引 `chunk_sparse_token_chunk_weight_idx ON rag.chunk_sparse_terms (token_id, chunk_id) INCLUDE (weight)`；
  - 查询沿用动态 `WHERE` + `WITH candidates AS MATERIALIZED` 精确计算内积 `SUM(q.weight * st.weight)`。
- 新增单行元数据表 `rag.index_meta` 记录当前库实际写入的 `embedding_backend`、`embedding_model`、`embedding_dim`、`sparse_model` 与覆盖块数，启动期与索引管理接口可显式检测“配置模型与库内向量不一致”，防止静默错配。

### 决策三：Stage-1 多语言双路召回 + Stage-2 多语言精排（`BAAI/bge-reranker-v2-m3`）

- 本机 RTX 5060 实测表明：`BAAI/bge-m3` Dense 能将中文归因问句直接命中英文归因段（#1，`0.567`），但同份英文财报内相似表行（如 `Goodwill ... Dec 31, 2024` `0.526` vs `Total Assets ... Dec 31, 2024` `0.537`）的 Bi-Encoder 余弦分差较窄；
- 既有默认重排模型 `BAAI/bge-reranker-base` 偏单语。升级重排模块支持多语言 `BAAI/bge-reranker-v2-m3`（GPU 可用时走 `FlagReranker` FP16，约占 1.1 GB 显存，与 BGE-M3 共存总显存 < 2.5 GB；未安装 `.[bge-m3]` 时优雅回退 `fastembed` 或跳过重排，保持 `rerank.py` 可选降级契约）。
- 在 `bge_m3_sparse` 模式下彻底弃用手写 `_SIMP_TO_TRAD` 与静态 `_SEARCH_ENGLISH` 注入，跨语言检索完全交由 `BGE-M3 Dense + Sparse + bge-reranker-v2-m3` 通用链路；`assistance.py:coarse_rank_rows` 直接复用 BGE-M3 1024 维多语言向量完成全量表行粗排。

### 决策四：审阅协议与结构化执行的两条通用 Fail-Closed 不变量

1. **一等拒答立场与表行限定词绑定（`app/rag/answer_review.py`）**：
   - `ReviewPayload` 新增一等字段 `answer_stance: Literal["answered", "declined_missing_evidence"] = "answered"`。无论草稿采用何种语种或措辞，只要草稿实质结论为证据不足/无法确定（包括对“能否给出……”类可行性问句回答“不能/无法”），Reviewer 必须输出 `answer_stance="declined_missing_evidence"`，后端无条件降级 `coverage` 并返回 `status="insufficient"`；`is_declining_answer` 退居次级兜底。
   - 审阅指令强制要求核验数值论断所引表格行的**完整限定词**（归母 vs 含少数股东、合并 vs 母公司、持续 vs 终止经营、更正前 vs 更正后），错行即判 `contradicted`。
2. **多指标/多年份未定算子禁静默单查（`app/rag/documents/query.py`）**：
   - 进入单指标结构化查数前，若 `not operation` 且检测到 `>= 2` 个互不包含的指标（或 `>= 2` 个年份且非 `yoy`），严禁静默取第一个指标返回 `status="done"`；统一返回 `status="insufficient"`（`evidence_gap="问句包含多个指标或期间但运算关系不明确"`），已授权原件标记 `fallback_eligible=True` 交由单文档检索 + 审阅链路处理，未授权原件严格拒答。

### 决策五：旧工程渐进式演进、文档索引管理与轻量前端契约 v2.1

- **零 OCR 索引迁移**：提供独立 CLI `--reindex-embeddings`，直接读取既有 `rag.chunks.text` 批量重算 1024 维向量与稀疏倒排，无需重跑耗时的 PDF/OCR 解析，且绝不触碰未指定的生产/主库。
- **文档与索引管理闭环**：新增 `/api/documents`、`/api/documents/index-status`、`/api/documents/import`、`/api/documents/{id}/reparse`、`/api/documents/reindex`、`DELETE /api/documents/{id}` 与异步任务轮询 `/api/documents/jobs/{job_id}`，遵循既有 `X-API-Key` 鉴权、80 MiB 大小上限、单飞互斥锁（防并发重建抢占 GPU）及导入默认 `external_text_review=false`（Fail-Closed）。
- **前端轻量契约对齐（Contract v2.1）**：向后兼容 v2.0 事件流，仅在检索透视抽屉补齐 `lexical_mode` / `embedding_model` / `sparse` / `rerank_score` 与 Reviewer `answer_stance` 展示，并新增轻量 `文档与索引` 视图（`/documents`），支持一键携带 `?document_id=` 跳转问答页。

---

## 3. 影响与取舍

- **正面收益**：彻底消除按单一测试集维护静态翻译词表的反模式；跨语种、简繁体、未见行业财报具备真正泛化能力；保留 BM25 双写使消融实验严谨可复现；前端补齐了此前只能靠 CLI 管理文档与手动粘贴 64 位 SHA-256 `document_id` 的工程断点。
- **已知代价**：
  - 本地启用 BGE-M3 需要 ~2.3 GB 磁盘缓存与可选 `torch+cu128` 安装（纯 CPU 推理显著慢于 RTX 5060 GPU，因此保留 `fastembed` 作为无 GPU 轻量回退）；
  - 双写 `chunk_terms`（BM25）与 `chunk_sparse_terms`（BGE-M3 Sparse）会增加约 15–25% 的入库磁盘空间，换取零重建的同快照消融能力；未来若不再需要 BM25 对照，可通过配置关闭 BM25 写入。
- **对旧 ADR 的修订**：本决策正式取代 [ADR-20](0020-primary-statement-precedence-and-narrative-recall.md) 第 2 节中“在静态别名组增补公共部门/R1 特有科目译名”的做法，保留 ADR-20 第 1 节（主财务报表优先级）、括号英文短名自动索引、点时点表头与第 3 节（审核回显清理与归因召回增强）。
