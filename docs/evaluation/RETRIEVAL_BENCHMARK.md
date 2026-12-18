# FinRAG 意图路由与检索消融评测报告（RETRIEVAL_BENCHMARK）

> **实验环境与变量控制**：全部新实验均在隔离工作区 `evaluation/` 下执行（零数据库污染、零外部付费调用），使用仓库本地缓存的真实 **`BAAI/bge-small-zh-v1.5`** ONNX 模型（512 维，离线 `local_files_only=True`）及精确镜像 `app/rag/store.py` SQL 公式的 BM25 倒排引擎。  
> **数据来源**：`evaluation/results/routing_results.json`、`evaluation/results/retrieval_ablation.json`，以及对照历史存档 `reports/holdout_v2_eval_metrics.json`、`reports/fr6_fusion.md`。

---

## 1. 意图路由评测（60 题 Golden Dataset）

评测代码直接调用生产函数 `detect_aggregate`（`app/rag/aggregate.py:63`）、`route_after_understand`（`app/rag/graph.py:162`）与镜像 `select_documents`（`app/rag/documents/catalog.py:385`）。

### 1.1 汇总指标

| 评测口径 | 样本量 | Accuracy | Macro-F1 | 路由 P50 / P95 / P99 延迟 |
| --- | ---: | ---: | ---: | ---: |
| **全量 4 类（含 12 题多意图/多跳冲突）** | 60 | **68.33%** (41/60) | **0.5647** | 0.00 / 0.01 / 0.02 ms |
| **仅单意图 3 类（剔除多意图/多跳）** | 48 | **85.42%** (41/48) | **0.8507** | 0.00 / 0.01 / 0.02 ms |

### 1.2 分类 Precision / Recall / F1 与混淆矩阵（4 类，n=60）

| 真实类别 \ 预测类别 | `retrieve` | `aggregate` | `disclosure` | `multi_intent_unsupported` | Support | Precision | Recall | F1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`retrieve`** | **15** | 0 | 0 | 0 | 15 | 0.6818 | 1.0000 | 0.8108 |
| **`aggregate`** | **5** | **10** | 0 | 0 | 15 | 0.5556 | 0.6667 | 0.6061 |
| **`disclosure`** | **2** | 0 | **16** | 0 | 18 | 0.8000 | 0.8889 | 0.8421 |
| **`multi_intent_unsupported`** | 0 | **8** | **4** | **0** | 12 | 0.0000 | 0.0000 | 0.0000 |

### 1.3 19 项路由失败根因定位

1. **5 项聚合漏判（`R-AGG-11` ~ `R-AGG-15` → 全部退回 `retrieve`）**：`aggregate.py:47` 仅含 `MAX` 极值词（无 `最低/平均/前三`），且 L34 行业词表硬编码自合成 `corpus.INDUSTRIES`（“消费电子”和“全行业最高”全部漏判）。
2. **2 项披露大小写漏判（`R-DIS-13`, `R-DIS-14` → 退回 `retrieve`）**：`catalog.py:403` 使用区分大小写的 `strpos($1, company) > 0`，查询 `alphabet` 或 `ALPHABET` 时完全漏掉 `Alphabet` 财报。
3. **12 项多意图/多跳劫持（`R-MUL-01` ~ `R-MUL-12` → 8 项被 `aggregate` 劫持、4 项被 `disclosure` 劫持）**：`graph.py:162-168` 单路径 `if/else` 无法拆解“极值+次级指标”“双年份/双指标聚合”“跨栈公司对比”“披露数值+开放风险总结”，导致后半意图被静默丢弃或直接拒答。

---

## 2. 受控检索消融实验（1,000 篇 / 8,000 块 / 真实 `bge-small-zh-v1.5`）

- **语料**：`holdout_v2` 全量 200 公司 × 5 年 = 1,000 篇研报，共 8,000 块（平均块长 112.4 字符，9,000 事实）。
- **检索参数**：严格对齐生产 `retrieve_top_k=8`、`retrieve_keyword_k=4`、`vector_weight=0.6`、`keyword_weight=0.4`、`k=60`、`max_per_source=2`。
- **单次查询本地嵌入耗时**（n=190）：Mean **1.41 ms**，P50 **1.28 ms**，P95 **2.49 ms**，P99 **2.91 ms**。

### 2.1 标准留出集 `holdout_v2`（160 道可答题）消融表

| 检索策略 | R@1 | R@3 | R@5 | R@8 | EvHit@5 | MRR | nDCG@5 | nDCG@8 | 表格 MRR (`share`) | 缩写锚定命中率 | 延迟 P50 / P95 / P99 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **BM25 (`bm25_prod`)** | 83.1% | 93.8% | **96.3%** | **96.3%** | 92.5% | 0.8876 | 0.8960 | 0.9405 | **1.0000** | 0.0% | 4.00 / 6.14 / 8.87 |
| **Vector (`bge-small-zh-v1.5` 精确余弦)** | 77.5% | 90.6% | 94.4% | 95.0% | 90.6% | 0.8442 | 0.8637 | 0.8996 | 0.6111 | 0.0% | 1.78 / 2.32 / 2.51 |
| **Hybrid min-max (无锚定)** | 90.6% | 94.4% | 95.0% | 95.6% | 92.5% | 0.9266 | 0.9400 | 0.9847 | 0.6528 | 0.0% | 6.26 / 9.37 / 10.82 |
| **Hybrid min-max (生产默认)** | 91.9% | **95.6%** | 95.6% | 95.6% | **93.1%** | 0.9365 | 0.9514 | 0.9927 | 0.9167 | **0.0%** | 6.21 / 9.28 / 11.03 |
| **Hybrid RRF (k=60, 无锚定)** | 85.0% | 93.8% | 94.4% | 95.0% | 91.3% | 0.8919 | 0.8979 | 0.9319 | 0.6111 | 0.0% | 6.36 / 9.27 / 10.23 |
| **Hybrid RRF (k=60, 生产锚定)** | 85.6% | 94.4% | 95.6% | 95.6% | 92.5% | 0.8986 | 0.9054 | 0.9531 | 0.7917 | **0.0%** | 5.86 / 9.21 / 10.16 |
| **Metadata Filter + Hybrid (生产)** | 91.9% | **95.6%** | 95.6% | 95.6% | **93.1%** | 0.9365 | 0.9514 | 0.9927 | 0.9167 | **0.0%** | 6.01 / 9.24 / 10.45 |
| *诊断：BM25 去除 `limit=64/12` 截断* | 89.4% | **96.3%** | **96.3%** | **96.3%** | 92.5% | 0.9281 | 0.9311 | 0.9680 | **1.0000** | 0.0% | 4.07 / 6.26 / 7.68 |
| *诊断：Hybrid + 修复 `abbr→short` 锚定* | **92.5%** | **95.6%** | 95.6% | 95.6% | **93.1%** | **0.9396** | **0.9522** | **0.9936** | 0.9167 | **100.0%** | 6.24 / 9.86 / 11.22 |
| **Hybrid + Reranker (`bge-reranker-base`)** | — | — | — | — | — | — | — | — | — | — | **离线受阻**（见 §2.4） |
| **Metadata Filter + Hybrid + Reranker** | — | — | — | — | — | — | — | — | — | — | **离线受阻**（见 §2.4） |

> **注**：`holdout_v2` 160 题中包含 6 道 `industry_max`（需跨 40 家公司 SQL 聚合），单文档检索 `imR5 = 0.0%`，故单文档检索 Recall@5 理论上限为 `154/160 = 96.25%`。表中内存检索耗时不包含 PostgreSQL 网络 RTT 与磁盘 IO。

### 2.2 对抗检索集（30 题：多公司对比 10 + 跨行业对比 10 + 长前缀查询 10）

该组实验彻底击穿合成基准制造的“95%+ 高召回幻觉”：

| 检索策略 | 全部 30 题 Full-R@8 | 全部 30 题 MRR | 多公司对比 Full-R@5 | 多公司对比 Full-R@8 | 跨行业对比 Full-R@8 | 长前缀查询 R@5 | 长前缀查询 MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **BM25 (`bm25_prod`, `limit=64/12`)** | **0.0%** | 0.3694 | **0.0%** | **0.0%** | **0.0%** | **0.0%** | **0.0000** |
| **Vector (`bge-small-zh-v1.5`)** | **63.3%** | **0.6853** | 70.0% | **80.0%** | **40.0%** | 40.0% | 0.3726 |
| **Hybrid min-max (无锚定)** | 53.3% | 0.6720 | 70.0% | 80.0% | 40.0% | 30.0% | 0.3125 |
| **Hybrid min-max (生产默认)** | 53.3% | 0.6458 | 70.0% | 80.0% | 40.0% | 30.0% | 0.3125 |
| **Hybrid RRF (无锚定)** | **63.3%** | **0.6853** | **80.0%** | **80.0%** | 40.0% | 40.0% | 0.3726 |
| **Hybrid RRF (生产锚定)** | 60.0% | 0.6725 | **40.0% (-40pt)** | 80.0% | 30.0% | 40.0% | 0.3726 |
| **Metadata Filter + Hybrid (生产)** | **43.3%** | 0.6781 | 70.0% | 80.0% | **0.0% (-40pt)** | 40.0% | 0.3343 |
| *诊断：BM25 去 `limit=64/12` 截断* | **93.3%** | **1.0000** | 0.0% | 80.0% | **100.0%** | **100.0%** | **1.0000** |
| *诊断：Hybrid + 修复 `abbr` 锚定* | 56.7% | 0.6833 | 70.0% | 80.0% | 40.0% | **50.0%** | **0.4250** |

### 2.3 五大核心实验发现

1. **生产 BM25 截断缺陷（`limit=12` + `limit=64`）在真实长查询与长块上毁灭性失效**：
   - 30 题对抗集上 `bm25_prod` 全量 Full-Recall@8 为 **0.0%**、长前缀查询 MRR 为 **0.0000**；
   - 仅移除 `limit=64/12` 截断后（`diag_bm25_no_truncation`），Full-Recall@8 飙升至 **93.3%**、MRR 飙升至 **1.0000**！
   - 212 字附注探针（`ADV-IDX-LIMIT64`）证明：块尾“担保余额 38.45 亿元”因排在 64 个唯一词之后，生产 BM25 召回 **0 条**，去截断后排名第 1。
2. **Metadata Filter 在跨行业查询上直接清零召回（`40.0% → 0.0%`）**：
   - `app/rag/graph.py:79` 仅提取首个命中行业词，导致“对比新能源 A 公司与半导体 B 公司”在 SQL `WHERE industry = '新能源'` 阶段就将 B 公司全数过滤，10 题跨行业对比 Full-Recall@8 = **0/10**。
   - 同时由于 `retrieve.py` 无年份过滤器、无披露日过滤器、无公司精确过滤器，Metadata Filter 在常规 `holdout_v2`（160 题）上与无 Filter 相比增益为 **0.00%**（95.6% vs 95.6%，MRR 0.9365 vs 0.9365）——“收益为零、跨行业伤害致命”。
3. **实体锚定（`detect_anchor`）存在双重缺陷**：
   - **3 字缩写 0% 生效**：`store.py:609-642` 的 `company_names()` 丢弃了 `abbr → short` 映射，`retrieve.py:92,149` 判断 `anchor in item["source"]` 在 60 道缩写题上命中率为 **0.0%（0/60）**；修复映射后命中率升至 **100.0%（60/60）**，长查询 R@5 由 30% 升至 50%。
   - **多公司对比压制第二家**：单锚定 2× 加权导致 `hybrid_rrf_prod` 在多公司对比的 Full-Recall@5 从无锚定的 **80.0%** 暴跌至 **40.0%（-40pt）**。
4. **精确余弦（94.4%）vs 存档 pgvector HNSW（73.75%）存在 20.6 个百分点的巨大落差**：
   - 在完全相同的 1,000 篇 / 8,000 块语料、`holdout_v2` 160 题与 `BAAI/bge-small-zh-v1.5` 模型下（已通过 `git diff 68b221b HEAD` 核实 `corpus.py` / `chunker.py` / `embeddings.py` / `vector_search` 零代码变动），我们的内存精确余弦达到 **Recall@5 = 94.4%（MRR 0.8442）**，而存档 `reports/holdout_v2_eval_metrics.json` 仅 **73.75%（MRR 0.6726）**。
   - 对 5 个存档 `vector_only` 漏召回样本逐条比对（如 `v2-exact-0019`、`v2-exact-0025`、`v2-exact-0028`），精确余弦全部将其排在 **Rank #1**（余弦 0.77–0.81），而存档 pgvector 返回的却是其他公司同模板段落。
   - **待验证假设（H-RET-1）**：极可能是 `store.py:160-162` 在空表建默认 HNSW（`m=16, ef_construction=64`）后顺序写入高相似集群向量、且查询未调 `hnsw.ef_search`（默认 40）造成的近似检索召回坍塌（亦不排除历史 `fastembed` 版本差异）。因当前环境 Docker 未启动，该假设标注为**待在线 pgvector 实例上用 `SET hnsw.ef_search = 200` 与 `Seq Scan` 对照验证**。
5. **Reranker 架构瓶颈与离线状态说明（§2.4）**：
   - 本地缓存目录 `C:\Users\Lenovo\AppData\Local\Temp\fastembed_cache` 中不存在 `BAAI/bge-reranker-base`（1.04GB），按照严禁离线下载/严禁伪造原则，**`Hybrid + Reranker` 与 `Metadata Filter + Hybrid + Reranker` 标记为 `blocked_offline`**，不生成虚假指标。
   - 已实测验证 `app/rag/rerank.py` 降级逻辑正确（返回原序且不写 `rerank_score`）。
   - **静态源码与存档审计发现两大工程缺陷**：(a) `retrieve.py:225` 同步调用 `rerank()` 阻塞异步事件循环；(b) `config.py:58` 配置 `rerank_candidates=20`，但 `retrieve_top_k=8` + `retrieve_keyword_k=4` 经 `max_per_source=2` 去重后最多仅 ≤12 条候选，20 条预算永远无法触达；(c) 存档 `reports/fr6_fusion.md`（修复 tf 前的 800 题基线）显示 cross-encoder 使全档 MRR 由 0.913 升至 0.946，但将 Markdown 表格题（`segment_share`）MRR 从 **0.942 压低至 0.746（-0.196）**，且增加约 140ms CPU 延迟。

---

## 6. M1–M3 真库 HNSW 审计与真实 BGE 重排补验（2026-12-17 ~ 18）

> 数据源：`evaluation/results/hnsw_audit.json`、`evaluation/results/retrieval_ablation.json`、`evaluation/results/m1_verification.md`、`evaluation/results/m2_verification.md`（PostgreSQL 16.15 + pgvector 0.8.6，`holdout_v2` 8,000 块 × 160 题，本地 `BAAI/bge-small-zh-v1.5` 与 `BAAI/bge-reranker-base`）。

### 6.1 pgvector HNSW 20.6pt 召回落差实测对照（3 轮独立建图 × 160 题）

| 建图参数 · `hnsw.ef_search` | Recall@5 | Ev@5 | MRR | nDCG@5 | 相对精确扫描重合率 | P50 延迟 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 精确扫描 (`enable_indexscan=off`) | **94.375%** | 90.625% | 0.8442 | 0.8637 | 100.00% | 32.42 ms |
| 增量默认 (`m=16, ef_c=64 · ef_s=40`) | 71.458% | 65.625% | 0.6371 | 0.6388 | 72.04% | 2.61 ms |
| 增量仅调查询 (`m=16, ef_c=64 · ef_s=200`) | 84.792% | 80.833% | 0.7648 | 0.7756 | 88.75% | 3.24 ms |
| 新图增量 (`m=24, ef_c=128 · ef_s=200`) | **87.292%** | 84.167% | 0.7877 | 0.8003 | 91.83% | 3.66 ms |
| 新图批量 (`m=24, ef_c=128 · ef_s=200`) | **89.375%** | 86.250% | 0.8061 | 0.8220 | 94.42% | 3.42 ms |

- **结论与落地**：证实历史 20.6pt 落差源自默认 `ef_search=40` 与低度数增量图退化；已在 `app/rag/store.py` 固化事务内 `SET LOCAL hnsw.ef_search = 200` 及新索引 `m=24, ef_construction=128`（P50 仅增 1ms，召回提升 15.8~17.9pt）。

### 6.2 真实本地 `BAAI/bge-reranker-base` 与 M2 约束混合检索复跑

- **留出集（160 题，3,169 打分对）**：`hybrid_rrf_rerank` Recall@5 达 **`97.50%`**（nDCG@5 `0.9700`，MRR `0.9000`），高于无重排 `hybrid_rrf_prod`（`96.25%`），但 CPU P50 升至 `573.74 ms`（`hybrid_minmax_prod` MRR `0.9500` / P50 `8 ms`），故保留默认融合策略。
- **对抗集（30 题）**：M1 移除 BM25 `limit=64/12` 截断后 BM25 Full-Recall@8 由 `0.0%` 升至 **`100.0%`（30/30）**；M2 落地多行业 `ANY($industries)` 与多公司分实体配额后，`meta_filter_plus_hybrid_prod` 跨行业 Full-Recall@8 与多公司 Full-Recall@5 均由 `0.0% / 40.0%` 升至 **`100.0%`（10/10）**。
