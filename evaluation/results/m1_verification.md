# FinRAG SPEC 0018 M1 验收记录

2026-12-17 在 Windows PowerShell 5.1、仓库 Python 虚拟环境、Docker PostgreSQL 和 Redis 上复核。M1 的五类静默错答回归及指定门禁全部通过。下表为本轮最终结果。更早的离线报告曾因 Docker 和模型缓存不可用缺少实测，本轮已补齐。

| 验证 | 结果 |
| --- | --- |
| Ruff | All checks passed! |
| 离线 pytest | 340 passed, 103 skipped in 8.02s |
| PostgreSQL 与 Redis pytest | 442 passed, 1 skipped in 164.33s (0:02:44) |
| 本地实验 | 退出码 0，242.1 秒，M1 PASS。财务故障注入通过 22/29 项 |
| HNSW 真库 | 退出码 0，三轮重建。最佳组 Recall@5 为 89.375%，精确扫描为 94.375% |
| 本地重排 | 两种配置各运行 160 道留出题和 30 道对抗题，留出集 Recall@5 均为 97.5% |

## 审查修改与真库排查

- `app/rag/verify.py` 限定会计负号为独立的半角括号数字或货币前缀数字。`星辰科技（120亿元）` 在引用校验和评测匹配中均为正值，表格中的 `(5.20)` 为负值。显式算式逐一重算。正文已有同单位、同极性的披露值时继续按原文核验。无单位的比率和同比算式必须匹配两个同币种、同量级的引用金额，增长公式还检查分母。
- `app/rag/documents/query.py` 对照原件编号和报告日期。单份文件可以使用未标日期的调整后列。跨文件重述缺日期且已有带日期原值时拒答。新回归覆盖混合候选、匹配单位和错误分母等情况，见 `tests/test_m1_disclosure.py`、`tests/test_m1_numeric.py`。
- `app/api/main.py`、`app/rag/fact_extract.py`、`app/rag/store.py` 补齐签名。删除未调用的 `repair_citations`、专用辅助函数和 `tests/test_verify.py` 中仅针对该功能的六个用例。原校验、拆句与拒答测试保留。
- `app/eval/db.py` 优先连接显式指定的评测库，主库和评测库相同时在灌库前拒绝。`tests/test_eval_isolation.py` 独立验证默认派生名与显式库名。`tests/test_traces_and_fuse.py` 在指定库事务内执行并回滚，取消第三个临时数据库依赖。
- 首轮真库测试中，BM25 的重复指标加权使较短的其他公司段落排在指定公司前。现在取领域权重与优先级的较高值。`evaluation/harness.py` 复用同一逻辑。原行业过滤断言不变。另修正 PostgreSQL `indclass` 的首列下标为 0。`tests/test_m1_pipeline.py`、`tests/test_store_integration.py` 核验权重、索引及查询设置。
- 第二轮真库复测发现旧 HTML 的财年元数据、图表去重、同名 Word 原件影响三项断言。`tests/test_document_qa.py` 为各轮原件生成独立标识，Word 仍根据公司名查找，保留原有状态和字节级校验。
- `evaluation/run_experiments.py` 与 `evaluation/harness.py` 实际执行两个重排分支并记录过滤题数和打分对数。`evaluation/test_evaluation_suite.py` 增加缺分和推理失败测试。历史报告键继续指向测量结果。

## 结果与基线

基线取自首轮 M1 改动前工作区的 `evaluation/results/` 和 SPEC 0018 记录。本次在 1,000 份合成报告、8,000 个块、9,000 条抽取事实和 190 个检索问题上使用本地 ONNX 查询向量及缓存的块向量。表中故障实验使用内存镜像，排名 SQL 另由真库集成测试覆盖。审核使用本地规则及归档重放，未调用付费模型。

| 项目 | 基线 | 复跑 |
| --- | --- | --- |
| F-METRIC-01/02 | 总资产误报 1,630 亿元，研发费用算式误拒 | 存量跨年合计拒答，120 − 9.6 = 110.4 亿元 |
| F-VER-03 | 采用 100 亿元得到 20% | 明示重述，采用 105 亿元得到 14.2857% |
| F-SQL-01/02 | 5,000 万元排在 120 亿元前，丢失并列 | 120 亿元胜出，并列样本返回甲、乙两家 |
| F-FACT-01/02/03 | 将上年值 80 亿元记作本年，漏负比率和四列表 | 当年 120 亿元，毛利率 −3.50%，储能系统 45.20 亿元 |
| REV-ADV-01/02/03 | 放行错币种和亏改盈 | 全部拦截，反向盈改亏另有单测 |
| REV-ADV-13/14/16/19/20 | 合法单位、增长率、港元、英文和求和被误拒 | 全部通过 |
| REV-RES-FENCE 和未审核操作数 | 无法解析围栏，误用草稿 | 围栏规范化后 done，泄漏探针为 false |
| ADV-IDX-LIMIT64 | 目标块 73 个索引词，0 次命中 | 177 个索引词，目标来源首位命中 |
| 对抗 BM25 Full-Recall@8 | 0/30 | 30/30，三个分组各 10/10 |
| holdout_v2 三字缩写锚定 | 0.0% | 100.0%，以 hybrid_minmax_prod 统计 |
| 对抗代码审核 EDR / FKR | 16.7% / 62.5% | 91.7% / 0.0% |
| SEC Gate108 实时代码 EDR / FKR | 28.6% / 11.9% | 40.8% / 11.9% |
| 财务故障注入 | 8/29 | 22/29 |

## M1 既有实现与迁移说明

- `app/rag/documents/query.py`、`accounting_ontology.py` 先排除文件名，再绑定期间和指标。计算统一裁决版本，单值查询保留并列披露。
- `app/rag/verify.py`、`units.py`、`answer_review.py`、`llm.py`、`app/eval/runner.py` 使用 Decimal、局部极性和币种判定，兼容旧三元组接口。
- `app/rag/fact_extract.py`、`chunker.py`、`store.py`、`aggregate.py`、`retrieve.py` 处理当期实际值、层级、块长、排序、别名和线程池重排。脏单位或币种冲突会拒绝整组排名。保留单赢家顶层字段，新增 `winners`。旧数据若要获得完整的倒排词和修正后的当期事实，需要在授权环境重新入库。
- `app/api/main.py`、`app/infra/cache.py`、`app/rag/graph.py`、`app/rag/as_of.py` 实现探活、限流降级、原件 ID 校验和截止日。问句与请求同时给出截止日时取较早日期。旧库缺独立披露日期时按现有 `report_date` 过滤，缺日期时排除，带截止日不放宽到旧 ILIKE 路径。后续 M2 仍需统一双时间字段。
- `tests/test_m1_{disclosure,numeric,pipeline}.py` 增加回归覆盖。调整 `tests/test_{aggregate,api_security,eval_isolation,fact_extract,lexical_index,sse_single_run}.py` 中的集成守卫、外部依赖隔离和真库排序回归测试。
- `evaluation/{harness,run_experiments,test_evaluation_suite}.py` 共用生产词权重及单位注册表，按实际并列名单断言，添加 M1 门禁。实验命令刷新两个静态数据文件及五个 JSON 报告。旧的诊断组与加固后的生产组配置相同，不据此推断因果增益。
- 未修改前端、`QA.md` 和 `app/infra/observability.py`，未执行 Git 写命令或部署。

## PostgreSQL 和 pgvector 的 HNSW 召回审计

在 PostgreSQL 16.15 (Debian 16.15-1.pgdg12+2)、pgvector 0.8.6 中运行 `evaluation/hnsw_audit.py`。只连接本机 5433 的 `finrag_hnsw_exp`，在独立事务中创建 `hnsw_audit` schema、装载常规表并建索引。每轮结束后回滚整个实验 schema。未替换或重建既有业务索引。

- 使用 seed 20261111 的 1,000 份报告、8,000 个 512 维块向量和 160 个可答问题。复用 `hv2_bge_small_zh_chunks.npy`，抽取四个块重新编码，与缓存向量的最小余弦相似度大于 0.99999。用本地 BAAI/bge-small-zh-v1.5 独立编码全部问题，向量生成均值 2.44 ms，P50 2.33 ms，P95 3.37 ms。
- 每种建图方式独立重建三次，表中的三个命中数对应每轮 160 题。把同一批问题的三次观测合并计算，不能视为 480 道独立题目。索引参数依次为 `m/ef_construction` 和 `ef_search`。每种配置先预热 5 次，耗时单位为 ms，含数据库往返和结果读取，排除查询编码、会话参数设置和建图。部分计时与本机其他验证并行，不能直接当作生产延迟。
- 按余弦距离返回前 8 块。Recall@5 要求前 5 块中命中金标来源，Ev@5 沿用评测器的证据词匹配。MRR 取前 8 块中的首次命中。nDCG@5 复用 `evaluation.metrics.retrieval_metrics`。重合率指前 5 个块 ID 与精确扫描结果的交集比例。百分比按命中整数计算。
- 精确扫描关闭 indexscan 与 bitmapscan。对照实验显示 `ef_search=100` 时三种建图方式均被规划为顺序扫描。审计在索引组额外关闭 seqscan，逐组用 EXPLAIN 验证计划，关闭语句缓存并强制重新规划。生产代码保留优化器选择。每轮自然计划、实际计划、索引大小、建图耗时、未命中题目、汇总及向量哈希见 [hnsw_audit.json](hnsw_audit.json)。

| 建图参数 · ef_search | 三轮命中数 | Recall@5 | Ev@5 | MRR | nDCG@5 | 重合率 | 均值 | P50 | P95 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 精确扫描 | 151 / 151 / 151 | 94.375% | 90.625% | 0.8442 | 0.8637 | 100.00% | 33.55 | 32.42 | 40.10 |
| 增量 16/64 · 40 | 128 / 105 / 110 | 71.458% | 65.625% | 0.6371 | 0.6388 | 72.04% | 2.69 | 2.61 | 3.72 |
| 增量 16/64 · 100 | 135 / 119 / 129 | 79.792% | 76.042% | 0.7168 | 0.7289 | 82.88% | 2.83 | 2.72 | 4.14 |
| 增量 16/64 · 200 | 143 / 130 / 134 | 84.792% | 80.833% | 0.7648 | 0.7756 | 88.75% | 3.29 | 3.24 | 4.36 |
| 批量 24/128 · 40 | 141 / 123 / 132 | 82.500% | 77.917% | 0.7434 | 0.7484 | 85.29% | 2.72 | 2.66 | 3.61 |
| 批量 24/128 · 100 | 145 / 132 / 137 | 86.250% | 83.333% | 0.7765 | 0.7929 | 91.21% | 3.05 | 2.97 | 4.13 |
| 批量 24/128 · 200 | 146 / 137 / 146 | 89.375% | 86.250% | 0.8061 | 0.8220 | 94.42% | 3.49 | 3.42 | 4.58 |
| 增量 24/128 · 40 | 123 / 110 / 138 | 77.292% | 73.542% | 0.6975 | 0.7026 | 80.63% | 2.75 | 2.69 | 3.64 |
| 增量 24/128 · 100 | 134 / 124 / 141 | 83.125% | 80.417% | 0.7491 | 0.7630 | 87.58% | 3.16 | 3.06 | 4.06 |
| 增量 24/128 · 200 | 140 / 134 / 145 | 87.292% | 84.167% | 0.7877 | 0.8003 | 91.83% | 3.71 | 3.66 | 4.77 |

SPEC 记录的历史差距为 20.6 个百分点。本轮精确扫描命中 151/160，默认增量组命中 343/480，差距为 22.92 个百分点。仅把查询参数调至 200，增量组提高 13.33 个百分点。用相同增量写入方式再把新索引参数调为 24/128，平均再提高 2.50 个百分点，各轮存在波动。批量建图加 200 得到本轮最高 HNSW 召回率 89.375%，仍比精确扫描低 5.00 个百分点。

`store.vector_search` 在事务内使用 `SET LOCAL hnsw.ef_search = 200`。新建索引采用 24/128。已有合法余弦索引保持原图参数，若需新图参数需另行安排重建。生产写入方式仍为增量，预期对照应看增量 24/128 的 87.292%，与精确扫描仍差约 7.08 个百分点。真库测试检查 SET LOCAL、连接恢复、索引初始化幂等和披露截止日。

## 真实本地重排消融

下载 BAAI/bge-reranker-base 的 ONNX 模型（1,112,459,588 字节）到 fastembed 缓存后，恢复 `HF_HUB_OFFLINE=1` 并以 `local_files_only=True` 加载。检索消融复用内存 BM25 和精确向量搜索，调用生产 `rrf_fuse` 和 `rerank`，向量与词法各取至少 20 个候选，每个来源最多 2 块，融合后最多重排 20 块。交叉编码器使用 6 个线程。返回缺分、推理降级、非有限分数都不能计为已完成重排。详细分项见 [retrieval_ablation.json](retrieval_ablation.json)。

留出集 160 题，对抗集 30 题。“过滤题”统计实际提取到行业并应用过滤的题数。“打分对”统计实际获得交叉编码器得分的问题与块组合数。延迟单位为 ms，含需要的查询编码、内存检索和重排。各方法共享提前计算并逐题计时的查询向量。

| 集合 | 方法 | 过滤题 | 打分对 | Recall@5 | Ev@5 | MRR | nDCG@5 | Full-Recall@8 | 均值 | P50 | P95 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 留出 | `bm25_prod` | 0 | 0 | 96.250% | 80.625% | 0.9625 | 0.8991 | 96.250% | 5.61 | 5.40 | 8.14 |
| 留出 | `vector_bge_small_zh` | 0 | 0 | 94.375% | 90.625% | 0.8442 | 0.8637 | 95.000% | 2.60 | 2.55 | 3.20 |
| 留出 | `hybrid_rrf_prod` | 0 | 0 | 96.250% | 92.500% | 0.9161 | 0.9526 | 96.250% | 8.39 | 8.13 | 11.32 |
| 留出 | `meta_filter_plus_hybrid_prod` | 9 | 0 | 96.250% | 92.500% | 0.9500 | 0.9938 | 96.250% | 8.25 | 7.97 | 11.43 |
| 留出 | `hybrid_rrf_rerank` | 0 | 3169 | 97.500% | 92.500% | 0.9000 | 0.9700 | 97.500% | 560.16 | 573.74 | 630.14 |
| 留出 | `meta_filter_plus_hybrid_rerank` | 9 | 3169 | 97.500% | 92.500% | 0.9000 | 0.9700 | 97.500% | 592.10 | 603.16 | 674.97 |
| 对抗 | `bm25_prod` | 0 | 0 | 100.000% | 33.333% | 1.0000 | 0.6510 | 100.000% | 7.46 | 6.50 | 11.04 |
| 对抗 | `vector_bge_small_zh` | 0 | 0 | 73.333% | 13.333% | 0.6853 | 0.2602 | 63.333% | 3.05 | 2.76 | 4.39 |
| 对抗 | `hybrid_rrf_prod` | 0 | 0 | 100.000% | 33.333% | 0.9833 | 0.5648 | 80.000% | 10.64 | 9.75 | 13.39 |
| 对抗 | `meta_filter_plus_hybrid_prod` | 20 | 0 | 100.000% | 33.333% | 1.0000 | 0.6001 | 63.333% | 9.07 | 9.21 | 9.95 |
| 对抗 | `hybrid_rrf_rerank` | 0 | 599 | 100.000% | 30.000% | 0.9500 | 0.5982 | 90.000% | 657.13 | 632.98 | 753.56 |
| 对抗 | `meta_filter_plus_hybrid_rerank` | 20 | 599 | 100.000% | 30.000% | 0.9333 | 0.5760 | 66.667% | 667.96 | 645.52 | 749.80 |

两组重排共完成 7,536 对真实推理。相对普通 RRF，留出集无过滤重排的 Recall@5 上升 1.25 个百分点，MRR 下降 0.0161，nDCG@5 上升 0.0174，P50 从 8.13 ms 增至 573.74 ms。对抗集跨行业题在单行业过滤下 Full-Recall@8 为 0%，无过滤重排为 70%。本次保留默认融合策略。

## 仍需注意

- 真库测试跳过真实 DOC/XLS 转换，本机未找到 LibreOffice。离线模式按守卫跳过依赖服务的测试。
- 财务故障集仍有 F-UNIT-01、F-UNIT-03、F-UNIT-04、F-FORE-01、F-FORE-02、F-SUFF-01、F-SSE-02 未通过。对抗审核仍遗漏 REV-ADV-04 的无依据定性归因。汇总的 72 条归因记录还包含历史回放结果。上述问题不在本轮通过的 M1 样本内。完整样本见 [financial_fault_results.json](financial_fault_results.json)、[reviewer_ablation.json](reviewer_ablation.json) 和 [error_attribution.json](error_attribution.json)。
- 评测使用合成语料和本地模型，审核中的 LLM 输出使用已归档重放。未调用付费模型或外部视觉服务，未操作业务库、其他项目端口、前端、`app/infra/observability.py` 或 `QA.md`。

## 复跑环境与输出

PG_DSN 由本机安全配置提供，仅使用 127.0.0.1 的 5433 端口。测试主库为 `finrag_ci_test`，独立 EVAL_PG_DSN 指向 `finrag_hnsw_exp`，REDIS_URL 指向 127.0.0.1 的 6379 端口和 DB 1。除下载免费重排模型外，模型运行全部离线。HNSW 审计在单独的 PowerShell 进程中将 PG_DSN 指向上述评测库。以下代码块省略凭据。

```powershell
$env:PYTHONUTF8='1'
$env:LLM_MODE='mock'
$env:EMBEDDING_MODE='mock'
$env:HF_HUB_OFFLINE='1'
.\.venv\Scripts\ruff.exe check app tests scripts evaluation
$env:FINRAG_SKIP_DB='1'
.\.venv\Scripts\python.exe -m pytest tests/ evaluation/test_evaluation_suite.py -q
Remove-Item Env:FINRAG_SKIP_DB -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe -m pytest tests/ evaluation/test_evaluation_suite.py -q
.\.venv\Scripts\python.exe -m evaluation.run_experiments
```

```powershell
# 独立进程，继承上述离线设置和 EVAL_PG_DSN
$env:PG_DSN=$env:EVAL_PG_DSN
$env:EMBEDDING_MODE='local'
.\.venv\Scripts\python.exe -m evaluation.hnsw_audit
```

### Ruff 与 pytest

```text
All checks passed!

FINRAG_SKIP_DB=1
...................ssssss.................s....s........................ [ 16%]
.......ssssssssssssssssssssssssssssssssssssssssssssssssssssssssssssss... [ 32%]
.....ssss...s.......ssssss.........s.sssssss............................ [ 48%]
........................................................................ [ 65%]
..........................................ssssssss..sssss............... [ 81%]
...............s........................................................ [ 97%]
...........                                                              [100%]
340 passed, 103 skipped in 8.02s

finrag_ci_test + Redis DB 1
........................................................................ [ 16%]
.............................................................s.......... [ 32%]
........................................................................ [ 48%]
........................................................................ [ 65%]
........................................................................ [ 81%]
........................................................................ [ 97%]
...........                                                              [100%]
442 passed, 1 skipped in 164.33s (0:02:44)
```

真库全套结束后，在同一数据库再次运行三个依赖原件隔离的测试及旧格式转换测试，结果如下。

```text
..s.                                                                     [100%]
=========================== short test summary info ===========================
SKIPPED [1] tests\test_document_qa.py:1365: 需要 LibreOffice 验证真实 DOC/XLS 转换
3 passed, 1 skipped, 58 deselected in 12.66s
```

### 真实服务探活和令牌桶

使用 FastAPI TestClient 启动完整生命周期，检查健康端点。另以唯一标识对 Redis DB 1 连续发送三个容量为 2 的令牌桶请求，验证远端键的 TTL 和进程内降级桶未命中，随后清理该测试键。

```text
/health 200 {'status': 'ok', 'service': 'finrag', 'dependencies': {'postgres': {'ok': True, 'latency_ms': 3.61}, 'redis': {'ok': True, 'latency_ms': 4.7}}, 'rate_limiter_mode': 'redis', 'embedding_mode': 'mock'}
/health/ready 200 {'status': 'ok', 'service': 'finrag', 'dependencies': {'postgres': {'ok': True, 'latency_ms': 1.38}, 'redis': {'ok': True, 'latency_ms': 0.38}}, 'rate_limiter_mode': 'redis', 'embedding_mode': 'mock'}
/health/live 200 {'status': 'ok', 'service': 'finrag'}
redis bucket [True, True, False] TTL 3600
```

### 离线实验输出

```text
[1/5] Exporting Golden Dataset Schema & static datasets...
[2/5] Running Routing Evaluation (60 golden cases)...
      4-class Acc=68.3%, Macro-F1=0.5647 | 3-class Acc=85.4%
[3/5] Running Controlled Retrieval Ablations (8,000 chunks, real bge-small-zh-v1.5)...
      Measuring bm25_prod...
      Measuring vector_bge_small_zh...
      Measuring hybrid_minmax_no_anchor...
      Measuring hybrid_minmax_prod...
      Measuring hybrid_rrf_no_anchor...
      Measuring hybrid_rrf_prod...
      Measuring meta_filter_plus_hybrid_prod...
      Measuring diag_bm25_no_truncation...
      Measuring diag_hybrid_fixed_abbr_anchor...
      Measuring hybrid_rrf_rerank...
      Measuring meta_filter_plus_hybrid_rerank...
      bm25_prod                        R@5=96.2% Ev@5=80.6% MRR=0.9625 nDCG@5=0.8991
      vector_bge_small_zh              R@5=94.4% Ev@5=90.6% MRR=0.8442 nDCG@5=0.8637
      hybrid_minmax_no_anchor          R@5=95.6% Ev@5=92.5% MRR=0.9323 nDCG@5=0.9824
      hybrid_minmax_prod               R@5=96.2% Ev@5=92.5% MRR=0.9500 nDCG@5=0.9938
      hybrid_rrf_prod                  R@5=96.2% Ev@5=92.5% MRR=0.9161 nDCG@5=0.9526
      meta_filter_plus_hybrid_prod     R@5=96.2% Ev@5=92.5% MRR=0.9500 nDCG@5=0.9938
      diag_hybrid_fixed_abbr_anchor    R@5=96.2% Ev@5=92.5% MRR=0.9500 nDCG@5=0.9938
      hybrid_rrf_rerank                R@5=97.5% Ev@5=92.5% MRR=0.9000 nDCG@5=0.9700
      meta_filter_plus_hybrid_rerank   R@5=97.5% Ev@5=92.5% MRR=0.9000 nDCG@5=0.9700
[4/5] Running Controlled Reviewer Ablations (SEC 120 + 20 Adversarial + Resilience)...
      no_reviewer                    Gate108 EDR=0.0% FKR=0.0% E2E(120)=49.2%
      code_reviewer_live             Gate108 EDR=40.8% FKR=11.9% E2E(120)=53.3%
      llm_reviewer_only_replay_v2    Gate108 EDR=85.7% FKR=5.1% E2E(120)=60.0%
      code_plus_llm_hybrid_v2        Gate108 EDR=100.0% FKR=5.1% E2E(120)=100.0%
      adversarial_20_code_verifier   EDR=91.7% FKR=0.0%
[5/5] Running Financial Fault-Injection & SSE/State Suite + Error Attribution...
      Financial faults passed=22/29 (failed=7)
      BM25 Full-Recall@8=100.0%, holdout_v2 abbr anchor=100.0%
      M1 PASS: F-METRIC-01, F-METRIC-02, F-VER-01, F-VER-02, F-VER-03, F-SQL-01, F-SQL-02, F-FACT-01, F-FACT-02, F-FACT-03, F-DOCX-01, F-CHUNK-01, F-CHUNK-02, F-SSE-01, F-SSE-04, F-SSE-05, REV-ADV-01, REV-ADV-02, REV-ADV-03, REV-ADV-13, REV-ADV-14, REV-ADV-16, REV-ADV-19, REV-ADV-20, REV-RES-FENCE, REV-RES-CONTEXT, ADV-IDX-LIMIT64, BM25 Full-Recall@8, holdout_v2 abbr anchor
Done in 242.1s. Total attributed failures=72. Results written to D:\Desktop\项目\finrag\evaluation\results
```
