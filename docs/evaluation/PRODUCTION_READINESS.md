# FinRAG 生产就绪度评审报告（PRODUCTION_READINESS）

> **M1–M4 加固后最新判定（2026-12-18）**：**CONDITIONAL-GO（核心金融计算、检索、审核与多跳规划离线门禁全部清零，具备准生产/内部试点上线条件；正式对外机构级投研生产上线前仍需补齐独立人工盲标集、真库压力测试与 `LLM_MODE=real` 端到端压测）**。
>
> - **M1–M4 闭环验证摘要**（详见 [m4_verification.md](../../evaluation/results/m4_verification.md)）：
>   - **5 类 P0 静默错答全部清零**：金融与 SSE 故障注入集由 **`8/29`** 提升至 **`29/29`**；代码校验对抗 20 题 EDR/FKR 由 **`16.7% / 62.5%`** 改善至 **`91.7% / 0.0%`**。
>   - **统一双时间底座 + 多币种通用解析 + SQL 覆盖率披露**：真实财报入库事务同步至统一向量/倒排/事实表，全链路支持 Point-in-Time `as_of_date` 与 `supersedes_document_id` 追溯版本链；6 币种通用图例、多表 Excel、Word `.docx`、原生 PDF 与中英文指标映射在 14 项跨发行人未见多格式盲测集（`human_blind_verified=false`）中达成 **`14/14`**。
>   - **检索与 HNSW/重排实测落地**：对抗 BM25 Full-Recall@8、跨行业 Full-Recall@8、多公司 Full-Recall@5 与缩写锚定命中率全部升至 **`100.0%`**；pgvector HNSW 经 3 轮真库实测调优（`m=24, ef_construction=128, ef_search=200`）召回由 `71.46%` 升至 `89.38%`；本地离线 `BAAI/bge-reranker-base` 在留出集 v2 上实测 `meta_filter_plus_hybrid_rerank` 达 **`R@5=97.5%, Ev@5=92.5%, MRR=0.9700, nDCG@5=0.9142`**。
>   - **轻量 DAG Planner + 统一审核与前端 Contract v2.0**：60 题路由 4 类准确率由 **`68.3%`**（Macro-F1 `0.5647`）升至 **`100.0%`**（Macro-F1 **`1.0000`**）；复杂多跳查询经 `<=3` 步白名单 DAG 确定性计算与并行扇出检索后汇入统一三路审核（含 `<=1` 次定向补检与脱敏声明级 `verdicts`），前端 13 个测试文件 83 项测试与构建全部通过。
> - **剩余正式生产前门槛（诚实保留）**：① 外部金融分析师人工盲标 200+ 真实年报集（当前 `blind_holdout_v1` 为未见合成多格式集）；② 开启 Docker 后对 `finrag_ci_test` 复跑 M4 全量真库集成测试及并发读写压测；③ `LLM_MODE=real` 真实模型端到端压测与前端 Stage 3 实库联调。

---

## 0. 初始基线评审记录（重构前原始快照）

> **初始评审判定**：**NO-GO（不具备金融投研生产上线条件）**。  
> **初始定位评估**：这是一个**工程意识扎实、具有良好安全直觉（如 SHA-256 原件归档、Fail-Closed 审核理念、SSE 不提前吐草稿、隔离评测库设计）的原型/演示级系统**；但在**金融数据严谨性（存在 5 类可稳定复现的 P0 静默错答）、真实文档泛化能力、长文本 BM25 索引完备性、多意图/时点查询能力及线上可运维性**上距离机构级金融生产 SLA 仍有显著差距。

---

## 1. 生产就绪度分维度打分卡（满分 5.0）

| 评审维度 | 评分 | 判定 | 核心阻塞项 |
| --- | :---: | :---: | --- |
| **金融计算与口径严谨性** | **1.8 / 5.0** | **BLOCK** | 5 类 P0 静默错答：文件名年份双计（`1630亿`）、总资产跨年求和、跨文档同比忽略更正公告（`20%` vs `14.29%`）、SQL 混单位排序（`5000万 > 120亿`）、`verify.py` `100万美元=100万元` 与单侧负号翻转漏检 |
| **时点一致性与版本治理** | **1.5 / 5.0** | **BLOCK** | 零 Point-in-Time (`as_of_date`) 支持；独立更正公告 PDF 无 `supersedes` 版本链；Stack A 无文档变更审计 |
| **检索与路由可靠性** | **2.2 / 5.0** | **BLOCK** | BM25 `limit=64/12` 导致长块/长查询召回归零；单行业过滤清零跨行业查询；`abbr` 锚定 0% 生效；pgvector HNSW 与精确余弦 20.6pt 召回落差待查；`rerank` 同步阻塞事件循环 |
| **生成后审核与抗幻觉** | **3.0 / 5.0** | **CONDITIONAL** | Fail-closed 防草稿直出有效；但无 `response_format` / fence 清洗、`context=draft` 操作数泄漏、SEC v2 规则过拟合无独立盲测、代码层对抗 EDR 仅 16.7% |
| **真实多格式文档解析** | **2.3 / 5.0** | **BLOCK** | 试点过拟合严重（DHL/MSFT/Alphabet 硬编码 + 手工 manifest）；港币/美元工作表单位丢失；Word 零实测；Stack B 未接入统一检索 |
| **API / SSE / 安全 / 可观测** | **3.2 / 5.0** | **CONDITIONAL** | API Key + Lua 限流 + 错误脱敏 + SSE 终态发布良好；但 `/health` 假健康、`verdicts=[]` 契约失效、下载路由缺参数校验、遥测连接拥堵 0.25s 静默丢弃、无写并发锁控 |
| **评测体系与测试纪律** | **2.6 / 5.0** | **CONDITIONAL** | 隔离评测库与 AST 不变量设计优秀；但缺少独立人工盲标、缺少跨发行人真实文档留出集、存档缺 Token 账单、`FINRAG_SKIP_DB=1` 漏守 5 个测试文件 |

---

## 2. 上线阻塞项（P0）与分阶段修复路线图

> *说明：本阶段严守评审边界，未改动 `app/` 核心业务代码；以下路线图供进入重构阶段时按优先级执行。*

### Phase P0：消除静默错答与索引失明（上线硬门禁）

| 优先级 | 缺陷项 | 精准代码位置 | 修复方案 | 验收门禁 |
| :---: | --- | --- | --- | --- |
| **P0-1** | 文件名年份双计 + 资产负债表存量求和 | `app/rag/documents/query.py:184,439-441,675-680` | `_operands` 入参先剥离已匹配文件名并去重年份；`_can_sum` 禁止对 `资产负债表`/存量类科目跨期求和 | `F-METRIC-01`, `F-METRIC-02` 通过 |
| **P0-2** | 跨文档同比过滤 `not p["restated"]` 导致用过期初版数算错增速 | `app/rag/documents/query.py:551-552` + `catalog.py` | 引入文档级版本/更正公告取代关系；跨文档同比优先取最新有效重述值，存在未决冲突时拒答而非回落过期初版 | `F-VER-03` 通过 |
| **P0-3** | `verify.py` `100万美元=100万元` 币种撞车 & 单侧负号翻转漏检 | `app/rag/verify.py:39,86-93,530-544,677-688` | 单位正则先匹配复合币种（`亿美元/万美元/百万美元/亿港元/百万欧元`），严格分离币种枚举；若证据为负数且草稿无负号（且无“亏损/下降”方向词），必须拦截 | `REV-ADV-01/02/03` 全拦截 |
| **P0-4** | `store.py` 倒排 `limit=64` 与查询 `limit=12` 静默截断 | `app/rag/store.py:400,492,776-790` | 移除块级 `limit=64` 硬截断（或接入 `jieba`/PG `pgroonga` 中文分词）；查询端按 IDF/实词权重排序后再截断，禁止按出现顺序截断 | `ADV-IDX-LIMIT64` 与 30 题对抗长查询 R@5 > 90% |
| **P0-5** | `aggregate_facts` 跨单位混排 & `fact_extract` 错绑上年数 | `app/rag/store.py:287-311`, `fact_extract.py:20-27,87` | `rag.facts` 增加 `currency` 与归一化基准值 `canonical_value`，排序按基准值且同值并列全部返回；`fact_extract` 绑定年份上下文并允许负毛利率 | `F-SQL-01/02`, `F-FACT-01/02` 通过 |
| **P0-6** | `answer_review.py` 无 JSON mode / fence 清洗导致审核崩溃 | `app/rag/answer_review.py:109-113` | 启用 `response_format={"type": "json_object"}` 并剥离 Markdown 代码围栏；`verify_answer` 不得从整篇未核验 `draft` 提取 `context` 操作数 | `REV-RES-FENCE` 通过，泄漏探针返回 `False` |

### Phase P1：补齐金融核心能力与消除架构瓶颈（准生产门禁）

1. **打通 Stack A 与 Stack B 数据层**：将导入的真实财报 `disclosure_passages` 与表格摘要切块入 `rag.chunks` / `rag.chunk_terms`（保留 `document_id` 与坐标血缘），结构化指标同步入规范化事实表，实现真实财报的语义检索、跨公司对比与行业聚合。
2. **实现 Point-in-Time (`as_of_date`) 历史时点查询**：在 `AskRequest`、`understand_query`、`select_documents`、`vector_search`/`keyword_search` 全链路支持 `as_of_date` 提取与 `report_date <= as_of_date` 强制过滤，杜绝回测/审计场景下的未来函数泄漏。
3. **修复检索三大工程缺陷**：
   - `company_names()` 保留 `abbr → short` 映射，支持多公司多锚点（避免双公司对比压制第二家）；
   - `understand_query` 提取全部匹配行业，多行业查询改用 `industry = ANY($2)`；
   - `rerank()` 移入 `asyncio.to_thread()` 并放大融合前候选池至 `rerank_candidates=20`；
   - **在线核查 pgvector HNSW 20.6pt 召回落差**（`SET hnsw.ef_search = 100..200` + `m=24, ef_construction=128` 实测 `EXPLAIN ANALYZE`）。
4. **重新接入轻量前置守卫 + 完善多币种/单位换算**：在 `generate` 前恢复经修复的轻量确定性守卫（避免明显错年份/未来题烧 4 次 LLM）；在 `disclosure` 与 `tables.py` 支持人民币万/亿/千/元自动换算、多币种（CNY/USD/HKD/EUR/JPY）识别及中文归因 `_matches_rounding` 四舍五入容忍。
5. **修复 API/运维契约**：`/health` 接入 PostgreSQL + Redis 真实探活（区分 `/health/live` 与 `/health/ready`）；`/documents/{document_id}/original` 补 `^[a-f0-9]{64}$` 校验；`finalize_answer` 将结构化审核明细写入 `verdicts` 恢复前端 `VerdictsPanel`；清理死代码（`repair_citations`, `cache_get/set`）并补齐 `FINRAG_SKIP_DB=1` 测试标记。

### Phase P2：建立不可作弊的生产验收标准（上线前终验）

1. **独立人工盲标集**：由金融分析师对照原件盲标至少 **200 题跨发行人真实文档集**（涵盖 A 股 PDF、港股 PDF/HTML、美股 10-K/10-Q、通用 Excel、Word 募集书与更正公告），**冻结后严禁再针对该集打规则补丁**。
2. **上线红线 KPI（建议）**：
   - 静默错答率（Silent Wrong Answer Rate，`status="done"` 但数值/符号/币种/主体/期间错误）：**< 0.5%**（当前故障注入集出现 5 类 P0 静默错答）
   - 不可答题漏放率（Unanswerable Leak Rate）：**< 1.0%**
   - 真实多发行人未调参留出集端到端完全正确率：**≥ 90%**（当前仅测单发行人同模板 DHL 2023 为 75%）
   - 读写并发压测（同时入库 + 50 并发查询）：无死锁、P95 < 4s、审核不可用率 < 0.5%
   - Token 与单次查询成本全量落库告警，错年份/越界查询零 LLM 消耗。
