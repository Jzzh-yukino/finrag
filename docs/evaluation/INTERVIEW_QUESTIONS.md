# FinRAG 大厂技术面试深度拷问清单（INTERVIEW_QUESTIONS）

> **角色定位**：严格的大厂 Staff / Principal 级金融科技架构师 & RAG 评测面试官。  
> **出题原则**：**全部基于本项目真实源码、真实架构权衡与本次实测暴露的硬伤**，不问八股文，直击“设计假设是否站得住脚、线上炸了怎么定位、简历数字背后有没有水分”。每题附**考察要点、源码追问锚点与理想高分回答基准**。

---

## 一、系统架构与工程深度

### Q1：你的系统同时存在 `rag.chunks/facts` 和 `rag.disclosure_*` 两套表和两条问答链路，为什么要拆成两套？真实导入的财报为什么不能做语义检索和跨公司对比？
- **源码锚点**：`app/rag/documents/catalog.py:158-188` vs `app/rag/ingest.py:22-40`；`app/rag/graph.py:162-168`；`app/rag/documents/query.py:431-434`。
- **追问压力**：如果业务方今天导入了茅台、五粮液、泸州老窖三份真实 PDF 年报，问“对比这三家 2024 年毛利率并总结管理层对行业库存的看法”，你的系统怎么响应？（实测：因 `len({d["company"]}) > 1` 直接拒答，且管理层开放论述无法检索）。两套栈的数据模型准备怎么统一？
- **高分回答标准**：坦诚承认当前是演进产物（先做合成 RAG 验证链路，后补高保真原件查数）；给出统一抽象方案——文档统一入对象存储 + 关系元数据表，结构化表格落规范化 Fact 表（带 currency/unit/scope/period/report_date/version），正文与表格文本同步切块入向量+倒排索引并携带 `document_id` 与坐标引用；路由层改为可组合的 Planner/Tool-calling，而非互斥 `if/else`。

### Q2：你在 FR-5 专门把 ONNX embedding 放进 `asyncio.to_thread()` 避免阻塞事件循环，为什么 `retrieve.py:225` 的 `rerank()` 却在 `async def hybrid_search()` 里同步调用？而且 `rerank_candidates=20` 怎么可能被用到？
- **源码锚点**：`app/rag/retrieve.py:194-199` vs `222-227`；`app/core/config.py:52,58,66`。
- **追问压力**：如果线上打开 `FUSION_STRATEGY=rrf_rerank`，单次 cross-encoder CPU 推理 140ms，20 并发时 Uvicorn 单 worker 的理论最大 QPS 和 P95 会变成多少？此外 `retrieve_top_k=8`、`retrieve_keyword_k=4`，并集后还要过 `max_per_source=2`，传给 `rerank()` 的候选最多几条？
- **高分回答标准**：一眼指出同步 CPU 计算会序列化整个事件循环（20 并发下 P95 退化至 ~2.8s+，吞吐封顶 ~7 QPS）；指出 `rerank` 必须走独立推理线程池/独立 ONNX 微服务并控制 `intra_op_num_threads` 防线程争抢；召回端应在启用 rerank 时把粗排 `top_k` 放大至 30-50 再进重排，最后才做 `max_per_source` 多样性截断。

### Q3：`app/rag/sufficiency.py` 注释里写着“在检索之后、生成之前调用，不生成、零 LLM 调用”，为什么我读 `app/rag/graph.py` 发现这个节点根本不存在？
- **源码锚点**：`app/rag/sufficiency.py:19-23` vs `app/rag/graph.py:248-267`；`app/eval/runner.py:358`。
- **追问压力**：这说明 ADR-16 简化图后，所有错年份和未来预测问题都在生产里先生成草稿再走 LLM 审核（甚至修订+复审，最多烧 4 次 LLM 调用），而你的 `runner.py` 还在用死代码算 `guard_false_reject`！你如何评估“前置确定性拒答 vs 后置 LLM 审核”的延迟、成本与误杀权衡？
- **高分回答标准**：说明历史演进导致代码与文档/评测指标漂移的教训；提出分层成本漏斗——保留极低误杀率的前置确定性拦截（如绝对超出库内年份范围、显式自行预测指令）实现零 LLM 拒答，把模糊语义边界交给后置 Reviewer，同时删除死代码并保证评测代码与生产图 100% 一致。

### Q4：你在 `app/infra/observability.py` 修复了 Langfuse 同步 `flush()` 拖垮并发的事故，那你的 `/health`、Redis 限流 fail-open 和异步遥测写入 `schedule_query_trace` 在高并发或 DB 抖动下还有什么隐患？
- **源码锚点**：`app/api/main.py:124-126`；`app/infra/cache.py:63-76,99-103`；`app/infra/traces.py:59-118`；`app/rag/store.py:340-366`。
- **追问压力**：1) PostgreSQL 和 Redis 全挂了，K8s 探针打 `/health` 返回什么？（200 OK，流量继续打进来全报 500！）；2) Redis 挂了限流 fail-open，上游突发 1000 QPS 打爆昂贵 LLM API 怎么办？3) 多进程并发入库写 `rag.corpus_stats (id=1)` 和 `rag.term_df` 会发生什么？
- **高分回答标准**：区分 `/health/live`（进程存活）与 `/health/ready`（PG/Redis 探活 + 降级标记）；Redis 故障时降级为进程内本地令牌桶（fallback local limiter）而非完全裸奔 fail-open；入库改批量异步构建/物化统计，避免每篇文档事务更新全局热行造成行锁冲突。

---

## 二、金融数据可靠性与正确性拷问

### Q5：如果你的系统服务投研团队，遇到“按星辰科技2024年报.html，2024年和2023年合并总资产合计是多少？”输出了 `560 + 560 + 510 = 1630亿元`，你觉得这在金融系统里是什么级别事故？为什么会发生？
- **源码锚点**：`app/rag/documents/query.py:184,441,675-680`；本次实测 `F-METRIC-01`。
- **追问压力**：这一个 Case 同时撞上了两个独立 Bug——一是文件名中的 `2024` 没剥离导致双计，二是资产负债表存量指标根本不能跨年相加！你怎么在数据建模层根治“存量（Stock）vs 流量（Flow）vs 比率（Ratio）”的非法运算？
- **高分回答标准**：明确定性为 P0 级金融数据事故（比拒答严重 100 倍）；在财务指标本体（Metric Ontology）中为每个标准科目打上 `aggregation_semantics` 属性（`flow_additive` / `stock_point_in_time` / `ratio_non_additive` / `per_share_non_additive`），解析期先剥离文档引用实体再抽取时间槽位，并对操作数做 `(metric, period, scope)` 唯一去重校验。

### Q6：上市公司在 2024 年 6 月发了“关于 2023 年年报的更正公告”，2025 年 2 月发了 2024 年业绩快报（不含 2023 比较列）。用户问“2024 年营收同比增长多少？”或“截至 2024 年 4 月 30 日披露的 2023 年营收是多少？”，你的系统分别会怎样？
- **源码锚点**：`app/rag/documents/query.py:551-552`（`and not p["restated"]`）；`catalog.py:25-63,385-455`；本次实测 `F-VER-03`、`F-TIME-01`。
- **追问压力**：为什么跨文档同比要写 `and not p["restated"]`？这导致系统直接丢弃更正公告，用过期初版数算出错误 `20%` 同比（实测复现）！而历史时点（Point-in-Time）查询完全缺失，量化/回测团队接入后会产生严重的**未来函数（Look-ahead Bias）**，你怎么设计双时间维度（Bi-temporal）数据模型？
- **高分回答标准**：引入金融级双时间模型——**业务期间（Valid Time: `period_start`, `period_end`, `period_kind`）** 与 **披露/生效时间（Transaction/Knowledge Time: `filing_date`, `as_of_date`, `supersedes_filing_id`, `is_restated`）**；默认取 `filing_date <= query_as_of_date` 下最新有效版本，存在更正公告时按取代链自动覆盖初版，并在响应中同时标注报告期与披露基准日。

### Q7：讲讲你对 `verify.py` 数值校验的信心。如果证据是“100万元人民币”，模型答“100万美元”；或者证据是“归母净利润 -5.20 亿元”，模型答“实现盈利 5.20 亿元”，你的确定性代码校验能拦住吗？
- **源码锚点**：`app/rag/verify.py:34-41,85-93,530-544,677-688`；本次实测 `REV-ADV-01/02/03`。
- **追问压力**：为什么 `verify.py:542` 注释写着支持把 `378.43亿元` 写成裸数 `378.43`，但实际 `378.43e8 != 378.43` 反而会把正确回答误杀（`REV-ADV-13`）？还有 `rag.facts` 里的 `aggregate_facts` 直接 `ORDER BY value DESC` 不看 `unit`，如果混入万元和亿元怎么办？
- **高分回答标准**：用结构化 `Quantity(value: Decimal, currency: ISO4217, scale: Decimal, sign_context)` 取代正则字符串匹配；所有金额入库与比对统一转成 `(currency, base_unit_amount)`；负数与语义方向词（亏损/净流出/下降）纳入强制符号一致性检查，绝不无条件取 `abs()`。

---

## 三、检索、融合与评测严谨性拷问

### Q8：你简历/报告里写 `holdout_v2` 端到端 97.5%（195/200），且报告里把 `v2-exact-0019` 和 `v2-exact-0025` 的失败归因为“证据里没有所问指标，不是系统缺陷”。你确定不是检索 Bug 吗？
- **源码锚点**：`reports/holdout_v2.md:60-62`；`reports/holdout_v2_eval_items.jsonl`；`app/rag/metric_lexicon.py:26`；`app/rag/store.py:400,492,609-642`；`app/rag/retrieve.py:149`。
- **追问压力**：
  1. 实查原语料，蓝熙银行 2024 年报 3.1 节明明写了 `同比增长10.11%`，只是 `metric_lexicon.py` 漏了“同比增幅”四个字！
  2. 你专门写了 `COMPANY_ANCHOR_BOOST = 2.0` 给缩写/简称加权，但实测它在全部 60 道 3 字缩写题上的命中率是 **0.0%**，知道为什么吗？（`company_names()` 丢了 `abbr -> short` 映射，`abbr` 永不是 `source` 的子串！）
  3. `store.py:400` 的 `limit=64` 和 L492 的 `limit=12` 让长块尾部和长查询后半段在 BM25 上直接召回 0 条，为什么你的 800 题和 `holdout_v2` 都没测出来？（因为合成块平均仅 112 字符、查询很短！）
- **高分回答标准**：诚实认错、不狡辩；分析合成评测集的分布偏差（短块、短句、固定词表掩盖了索引截断与映射缺陷）；说明如何建立覆盖长附注块、多公司/跨行业对比、同义漂移的对抗回归集。

### Q9：同样是 `holdout_v2` 8,000 块 + `bge-small-zh-v1.5`，为什么精确余弦检索 Recall@5 是 94.4%，而你存档的 pgvector HNSW 只有 73.75%，差了整整 20.6 个百分点？
- **源码锚点**：`app/rag/store.py:160-163,457-473`；`reports/holdout_v2_eval_metrics.json` vs `evaluation/results/retrieval_ablation.json`。
- **追问压力**：pgvector HNSW 默认 `m=16, ef_construction=64, hnsw.ef_search=40`，你在空表上建索引再按公司顺序批量插 8,000 条高模板相似向量，叠加 `WHERE source IN (SELECT ...)` 行业后过滤，会发生什么？如何在线排查和调优？
- **高分回答标准**：给出严谨排障步骤——先固定完全相同的模型与版本，对比 `SET enable_indexscan = off`（精确扫描）与 HNSW 扫描的 Recall@K；检查 `hnsw.ef_search`（调至 100-200）与批量入库后重建索引（`CREATE INDEX` 置于 bulk load 之后）；在 pgvector 0.8+ 下为带 `WHERE` 过滤的查询开启 `hnsw.iterative_scan = strict_order`，或改用 `pgvector` 分区/半结构化预过滤。

### Q10：你的 SEC 120 题答案审核评测 v2 报告“受控 66/66、自然 36/36 = 100% 正确交付”。如果我是总监，为什么我不能凭这份报告批准你上线？
- **源码锚点**：`docs/eval/answer-review-sec-v2-results.md:7,11-23`；`app/rag/verify.py:279`（`if "单月" in question`）；`app/rag/answer_review.py:28-32`；本次回放消融 `evaluation/results/reviewer_ablation.json`。
- **追问压力**：
  1. 判分是 Codex 自己打的，没有独立人工盲标；
  2. 自然组 48 题里原生错稿只有 **1 条（`TSLA-N06`）**，且纯 LLM 审核器漏掉了它，靠你在 v2 专门加的 `_ACCOUNTING_QUALIFIER` 正则才拦住；
  3. v1 失败后针对同一批 120 题改代码再重跑得 100%，这叫**回归通过（Regression Pass）**，不叫**泛化能力（Generalization）**；
  4. 固定黄金证据测试无法反映真实检索噪声（如 top-8 里混进兄弟公司或上年文档）下 Reviewer 的抗干扰能力；
  5. 存档甚至没记录真实 API Token 与单次成本。
  你会怎么重新设计一份能说服风控与业务总监的评测方案？
- **高分回答标准**：清晰区分 Dev Set / Regression Set / Frozen Blind Holdout Set；建立独立第三方人工盲标 + 标注者一致性（Cohen's Kappa）；在真实端到端检索（带干扰 chunk）上评测 Reviewer；把自然错稿来源扩充到真实线上难问句（弱模型+强模型多采样，确保错稿 n ≥ 100）；同时把 P95/P99 延迟、单问 Token 成本、审核不可用率纳入统一上线门禁。
