# FinRAG 全量失败样本错误归因报告（ERROR_ANALYSIS）

> **统计范围**：本次评审共对 **109 条可复现失败样本**完成逐条归因（原始清单见 `evaluation/results/error_attribution.json`），覆盖本次实测的 6 个隔离测试集及 2 个历史存档失败集，严格映射到 9 类标准归因标签。

---

## 1. 九大错误归因分布总览

| 归因类别 | 失败数 | 占比 | 核心触发套件 | 代表样本 ID |
| --- | ---: | ---: | --- | --- |
| **审核错误 (`review_error`)** | **41** | **37.6%** | SEC v1 存档 (23)、代码校验对抗 (15)、金融故障 (2)、JSON 容错 (1) | `REV-ADV-01/03/13`, `REV-RES-FENCE`, `F-VER-03`, `F-DOCX-01`, `SEC-v1-TSLA-N06` |
| **路由错误 (`routing_error`)** | **26** | **23.9%** | 路由 60 题 (19)、`holdout_v2` 检索 (6)、`sufficiency` 断联 (1) | `R-AGG-11~15`, `R-DIS-13/14`, `R-MUL-01~12`, `F-SUFF-01` |
| **参数提取错误 (`parameter_extraction_error`)** | **14** | **12.8%** | 对抗检索跨行业 (10)、金融故障 (4) | `ADV-RET-CI-01~10`, `F-TIME-01`, `F-UNIT-01`, `F-METRIC-01/02` |
| **召回错误 (`recall_error`)** | **11** | **10.1%** | 对抗长查询 (5)、`holdout_v2` 存档 E2E (4)、`holdout_v2` 检索 (1)、`limit=64` 探针 (1) | `ADV-IDX-LIMIT64`, `ADV-RET-LQ-*`, `HV2-v2-exact-0019/0025`, `HV2-v2-abbr-0091/0114` |
| **数据解析错误 (`data_parsing_error`)** | **9** | **8.3%** | 金融故障注入 (9) | `F-UNIT-03/04`, `F-FORE-01/02`, `F-FACT-01/02/03`, `F-CHUNK-01/02` |
| **重排错误 (`rerank_error`)** | **3** | **2.8%** | 对抗多公司检索 (2)、`holdout_v2` 存档 E2E (1) | `ADV-RET-MC-*`, `HV2-v2-abbr-0080` |
| **发布错误 (`publication_error`)** | **3** | **2.8%** | API/SSE 状态探针 (3) | `F-SSE-02`, `F-SSE-04`, `F-SSE-05` |
| **生成/计算错误 (`generation_error`)** | **2** | **1.8%** | SQL 聚合故障 (2) | `F-SQL-01`, `F-SQL-02` |
| **数据缺失 (`data_missing`)** | **0** | **0.0%** | *见 §3 专项说明* | 独立未见发行人真实语料、Word 真实财报、离线 `bge-reranker-base`、人工盲标缺失 |
| **合计** | **109** | **100.0%** | 8 个评测套件 | — |

---

## 2. 按九大归因类别的逐类根因拆解与纠偏

### 2.1 数据解析错误 (`data_parsing_error`, n=9)
- **多币种硬编码** (`F-UNIT-03`, `F-UNIT-04`)：`tables.py:11-15,54-56,187-207` 与 `catalog.py:364` 将 HTML 限制在 CNY/手动 USD、将 Excel 限制在 DHL 欧元格式，导致港币 HTML 与美元 Excel 单位全部丢失。
- **展望表口径缺失** (`F-FORE-01`, `F-FORE-02`)：`tables.py:326-329` 未能从报告主体继承默认合并口径，标题为 `业绩展望` 的预测表因 `scope=""` 被 `_usable()` 静默丢弃。
- **正文事实提取误绑与漏提** (`F-FACT-01/02/03`)：`fact_extract.py:87` `pattern.search` 盲取首处匹配把上年比较数写成当年值；L23-24 缺少 `-?` 丢弃负毛利率；L27 仅认 3 列 Markdown 表格。
- **Markdown 切块结构退化** (`F-CHUNK-01/02`)：`chunker.py:186` 导致 4 级标题覆盖 3 级父标题；L79-84 后置重叠拼接突破 `max_chars`。

### 2.2 数据缺失 (`data_missing`, 架构级结构性缺口)
虽然受控故障注入中的 109 条样本均为已构造完备数据上的算法/工程错误（故样本计数为 0），但在**系统级评测覆盖维度**存在四大硬性数据缺失：
1. 真实财报（Stack B）完全未进入向量/BM25 语料库与 `rag.facts`，导致真实公司无法参与开放检索与行业对比；
2. 零真实 Word 财报评测数据、零跨发行人未调参真实披露留出集；
3. 历史存档未记录 API Token 用量、未保留人工盲标标签；
4. 本地离线环境缺少 `BAAI/bge-reranker-base`（1.04GB），无法离线复现 Reranker 消融。

### 2.3 路由错误 (`routing_error`, n=26)
- **多意图/多跳结构性劫持（12 题）**：`graph.py:162-168` 单一路由优先级将复合问题强行截断为 `aggregate`（8 题）或 `disclosure`（4 题），静默丢弃第二意图。
- **聚合意图覆盖不全（5 题）**：`aggregate.py:47-89` 仅支持 5 个合成行业的 `MAX` 极值，`MIN / AVG / Top-N / 消费电子 / 全行业` 全部漏判回落 `retrieve`。
- **披露实体大小写敏感（2 题）**：`catalog.py:403` `strpos` 漏判 `alphabet` / `ALPHABET`。
- **生成前充分性守卫断联（1 题 `F-SUFF-01`）**：`sufficiency.py` 未接入 `graph.py`，未来预测与错年份问题全部先经过 `retrieve → generate → review`。
- **`holdout_v2` 检索集内的 6 道 `industry_max`**：单文档检索架构本身无法完成 40 公司 argmax，必须依赖聚合路由。

### 2.4 参数提取错误 (`parameter_extraction_error`, n=14)
- **单行业提取清空跨行业召回（10 题 `ADV-RET-CI-01~10`）**：`graph.py:79` 仅取首个命中行业，SQL 过滤器直接剔除第二家公司所属行业（Full-Recall@8 = `0.0%`）。
- **文件名年份双计污染算式（`F-METRIC-01`, `F-METRIC-02`）**：`query.py:184` 未剥离文件名中的年份，`按星辰科技2024年报.html，2024年和2023年...` 抽出 3 个操作数并错误求和 `560+560+510=1630亿元`；同时 L186 按 `[和与、]` 切碎“研究与开发费用”。
- **无 `as_of_date` 提取（`F-TIME-01`）**：将截止日年份与报告期年份混作两年度并拒答。
- **无单位换算参数（`F-UNIT-01`）**：`query.py:58` 强求单位字符串完全相等，`万元` 与 `亿元` 无法同比。

### 2.5 召回错误 (`recall_error`, n=11)
- **对历史 `reports/holdout_v2.md` 归因结论的正式纠偏**：
  原报告（`reports/holdout_v2.md:60-62`）声称 `v2-exact-0019`（蓝熙银行 2024 同比增幅）与 `v2-exact-0025`（方衡芯片 2025 同比增幅）是“证据里确实没有所问指标，不是系统缺陷”。**源码与数据核查推翻该结论**：两份研报 3.1 节均明确写有 `同比增长10.11%` / `同比增长0.80%`！真正根因是 `metric_lexicon.py:26` 遗漏了 `"同比增幅"`，导致零扩词、零加权，BM25 短块偏向把 3.2 节现金流块排到了 3.1 节之前——这是典型的**召回错误**，不是金标问题！
- **查询词 12 词截断 (`store.py:492`)**：`HV2-v2-abbr-0091`、`HV2-v2-abbr-0114` 与 5 条对抗长前缀查询，因中文客套前缀耗尽 `_extract_terms(limit=12)` 额度，直接把年份 `2023` 与公司缩写截丢。
- **块内倒排 64 词截断 (`store.py:400`)**：`ADV-IDX-LIMIT64` 实证 212 字附注块尾部关键词对 BM25 命中数为 0。

### 2.6 重排错误 (`rerank_error`, n=3)
- **`abbr → short` 映射丢失导致实体锚定失效 (`HV2-v2-abbr-0080`)**：`store.py:609-642` + `retrieve.py:149` 令全部 3 字缩写查询的 `COMPANY_ANCHOR_BOOST` 命中率为 **0.0%**。
- **单锚定 2× 加权压制双公司对比第二家 (`ADV-RET-MC-*`)**：`retrieve.py:40-50` 仅锚定名字更长的公司，RRF 多公司对比 Full-Recall@5 从 80% 暴跌至 40%。

### 2.7 生成 / SQL 计算错误 (`generation_error`, n=2)
- **`F-SQL-01`**：`store.py:287-311` `aggregate_facts` 不归一单位直接排序，导致 `5000万元 > 120亿元` 产出错误赢家。
- **`F-SQL-02`**：`ORDER BY f.value DESC LIMIT 1` 无二级排序键与并列检测，静默丢失并列第一公司。

### 2.8 审核错误 (`review_error`, n=41)
- **代码校验器假阴性漏放（10 题 `REV-ADV-01~10`）**：`100万美元` 撞车人民币 `100万元`、单侧负号翻转放行亏改盈、纯定性幻觉放行、同块错指标/错年份/错公司/错口径放行、非白名单会计限定词放行。
- **代码校验器假阳性误杀（5 题 `REV-ADV-13/14/16/19/20`）**：`378.43` vs `378.43亿元`（违反注释承诺）、不支持增长率/加法复算、不支持港币、英文原文触发中文二元组门禁误杀。
- **跨文档同比主动排除重述 (`F-VER-03`)**：`query.py:552` `not p["restated"]` 导致用过期初版数算出错误 20% 同比。
- **中文归因缺少四舍五入容忍 (`F-DOCX-01`)**：`query.py:341` 拒绝 `10.63%` 匹配 `10.625%`。
- **JSON 围栏解析崩溃 (`REV-RES-FENCE`)**：`answer_review.py:113` 无 fence 剥离与 `response_format`，合法 JSON 直接触发 `answer_review_unavailable`。
- **历史 SEC v1 审核失败（23 题 `SEC-v1-*`）**：包含 6/6 差额题全败、18/35 自然正确草稿误杀未交付、1/1 `TSLA-N06` 错误限定残留及 `NVDA-N08` 状态不一致（v2 通过规则补丁在同 120 题上消除，但未在独立 v3 盲测集上验证泛化）。

### 2.9 发布错误 (`publication_error`, n=3)
- **`F-SSE-02`**：`answer_review.py` 从未填充 `verdicts`，SSE `refuse` 与 `/ask/sync` 恒返回 `verdicts=[]`，前端核验面板死链。
- **`F-SSE-04`**：`/health` 硬编码 `200 ok`，不探活 PostgreSQL/Redis，与 `cache.py` 文档承诺相反。
- **`F-SSE-05`**：`GET /documents/{document_id}/original` 缺少 64 位十六进制路径参数校验。
