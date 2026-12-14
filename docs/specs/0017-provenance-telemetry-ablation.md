# FinRAG 规格 0017：PDF 原页双色溯源、本地遥测与同快照消融总表

**状态：已确认（ready-for-agent）。** 本规格在保留 [ADR-15](../adr/0015-financial-document-evidence.md) 与 [ADR-16](../adr/0016-post-generation-answer-review.md) 核心边界的前提下，补齐三项工程闭环：PDF 原页双色高亮可视化溯源、单 PostgreSQL 本地 `query_traces` 遥测与单次检索透视、以及可复跑的同快照消融总表。术语遵循 [CONTEXT.md](../../CONTEXT.md)。

---

## Problem Statement

1. **原文位置停留在文字坐标，复核路径长**：导入 PDF 财报的**披露值**与正文归因已经持久化了页码、单元格矩形坐标和跨页表头坐标，但前端引用面板只将坐标拼成一串数字，财务分析师仍需下载原件手动翻页定位，无法在问答现场直观核对数值格及其表头、单位和报表口径。
2. **线上运行缺少本地遥测与单次检索透视**：当前问答链路只在内存里流转节点轨迹，或依赖外部云端 Langfuse 上报，未在本地 PostgreSQL 持久化请求级耗时、路由分布、拒答归因、答案审核修订率与 LLM Token 消耗；同时普通问答缺少上下文字符保险丝，极端长证据会推高延迟与成本；用户在问答界面也无法按需查看本次提问走了哪条路由、向量与词法各命中了哪些块以及实体锚定是否生效。
3. **量化评测分散，缺少统一同快照消融叙事**：现有留出集评测与 SEC 答案审核评测分散在多份报告中，且检索评测未在同一份输出里并列给出各策略（含无实体锚定对照档）的召回、正确率、平均/P95 延迟与 Token 代价。

---

## Solution

在不引入额外基础设施、不改动普通 RAG 精简主链路（`retrieve → generate → review_answer`，遵守 ADR-16）的前提下：

1. **PDF 原页双色金框溯源**：前端在问答页内置右侧抽屉式原页预览器，复用后端已保存的 PDF 原件与顶左点坐标，零后端迁移实现点正文 `[cN]` 或引用卡「定位原页」直达原页——**金色实线框**标出数值/段落原文位置，**浅蓝虚线框**标出表头/单位/标题位置；遇到跨页续表时，抽屉顶部提供「数值页 / 表头页」一键切换。非 PDF 或普通研报切片点击 `[cN]` 时平滑滚到并短暂高亮对应引用卡片。
2. **上下文保险丝、检索透视与本地 `query_traces` 遥测**：
   - 普通 RAG 生成前施加确定性字符上限保险丝，避免超长上下文撑爆 Token，并在节点轨迹里透明记录裁剪情况；
   - 节点轨迹与 SSE `node` 事件携带单次检索透视明细（路由分支、融合策略、实体锚定命中、向量/词法召回统计、逐块得分与审核摘要），前端问答页提供默认折叠的「检索透视」抽屉按需展开；
   - 每次 `/ask` 与 `/ask/sync` 请求完成后，以尽力而为（best-effort）方式异步写入本地 PostgreSQL `rag.query_traces`（沿用导入财报答案正文脱敏边界），并提供鉴权后的统计汇总与明细查询接口，前端新增纯 CSS/SVG 实现的「运行遥测」页（`/traces`）展示 P50/P95 耗时、Token 消耗、路由分布、拒答归因与单次节点瀑布流。
3. **同快照消融总表**：扩展现有评测运行器记录各策略检索/端到端平均与 P95 耗时、Token 消耗及无实体锚定对照档，并提供一键汇总脚本生成统一的双基准消融总表（留出集 v2 检索/端到端消融 + SEC 120 题答案审核消融），挂接至项目 README。

---

## User Stories

1. 作为财务分析师，我希望点击答案正文里的 `[c1]` 徽标时，若该引用来自已导入 PDF，右侧抽屉立即打开并定位到原件对应页码，以便无需离开问答页面就能复核披露值。
2. 作为财务分析师，我希望在 PDF 原页上同时看到金色实线标出的数值/段落区域和浅蓝虚线标出的表头/单位/标题区域，以便一眼确认金额单位和报表口径是否一致。
3. 作为财务分析师，我希望遇到跨页续表（例如数值在第 39 页、表头与单位在第 38 页）时，在抽屉顶部看到「数值页（第 39 页）」与「表头页（第 38 页）」一键切换按钮，以便在两页之间快速来回复核。
4. 作为财务分析师，我希望在 PDF 预览抽屉中可以上下翻页、缩放页面、按 ESC 或点击遮罩关闭，并在渲染异常时仍能一键下载原件，以便在任意网络或复杂 PDF 场景下都不阻塞核对。
5. 作为财务分析师，我希望同一次问答连续点击同一份 PDF 年报的不同引用（如计算值的两个操作数 `[c1]`、`[c2]`）时，浏览器复用已缓存的原件字节，以便切页几乎零等待。
6. 作为研报读者，我希望点击普通研报或 HTML/Word/Excel 引用的 `[cN]` 时，页面平滑滚到并短暂高亮引用面板中的对应卡片，以便快速找到文字摘录和位置说明。
7. 作为研发与调试人员，我希望在问答页默认保持简洁阅读布局，同时可点击展开一个「检索透视」抽屉，查看本次提问的路由分支（财报查数 / 行业聚合 / 普通检索）、融合策略、实体锚定命中、每条证据来自向量还是 BM25、上下文是否触发截断以及答案审核摘要。
8. 作为系统运维人员，我希望系统即使未配置外部 Langfuse，也能把每次 `/ask` 和 `/ask/sync` 请求的耗时、路由、Token 消耗、终态、拒答码和节点轨迹自动落到本地 PostgreSQL `rag.query_traces` 表。
9. 作为合规与安全负责人，我希望 `rag.query_traces` 沿用导入财报答案脱敏边界（涉及已导入原件的问答答案预览默认留空，不落答案正文），且所有遥测查询接口必须通过与问答相同的 `X-API-Key` 鉴权。
10. 作为系统稳定性负责人，我希望 `rag.query_traces` 写入失败或数据库连接池不可用时只打告警日志并静默降级，绝不导致正常问答报错或超时。
11. 作为系统运维人员，我希望通过顶部导航进入「运行遥测」页（`/traces`），按时间窗口（如 24 小时 / 7 天 / 全部）查看总请求数、成功率、拒答率、审核修订率、平均/P50/P95 延迟、累计 Prompt/Completion Token、按路由分支拆分延迟和拒答归因分布。
12. 作为系统运维人员，我希望在「运行遥测」页按路由分支和终态筛选最近查询记录，并点开任意一条查询展开其节点耗时瀑布流和明细，以便快速定位慢查询与异常拒答。
13. 作为成本控制负责人，我希望普通 RAG 构造提示词时对总证据字符数和单块字符数施加硬上限保险丝，超限时按排序优先保留头部高相关证据（至少保留第 1 块完整语义范围），并在轨迹与遥测中标记 `context_truncated=true`。
14. 作为评测人员，我希望在同一套留出集快照上，除现有策略外还能跑出无实体锚定对照档，并同步记录各档的平均/P95 延迟与真实 LLM Token 消耗，以便量化实体锚定、混合融合与重排的收益及代价。
15. 作为项目维护者与面试演示者，我希望通过一条可复跑脚本把留出集 v2 检索/端到端消融结果与 SEC 120 题答案审核对照结果汇总成一份结构清晰的 Markdown 消融总表，并从 README 直接链接展示。

---

## Implementation Decisions

### 1. PDF 原页双色高亮溯源（前端主导，后端零破坏）

- **坐标与数据契约**：沿用既有 `SourceLocation` 顶左 PDF 点坐标 `[x0, top, x1, bottom]`（原生 PDF 与扫描 OCR 均已统一到此坐标系），补充可选 `heading` 字段支持正文归因段落的所属标题高亮；跳过无效或越界矩形并做页面边界裁剪。
- **本地 Worker 与缓存**：前端集成 `pdfjs-dist` 并使用本地打包的 worker（禁止依赖外部 CDN），按 `document_id` 在进程内维护上限 5 份的 LRU 字节缓存，经 `X-API-Key` 请求原件接口获取 `ArrayBuffer`，传入 pdf.js 时切片拷贝以防 Worker transfer 消耗缓存副本。
- **交互入口**：
  - 答案正文在 Markdown 消毒后，仅对标签外的纯文本 `[cN]`（严格匹配 `c\d+`）转换为可点击徽标，保持防 XSS 语义；
  - PDF 引用点击 `[cN]` 或引用卡「定位原页」按钮打开右侧分屏抽屉；引用卡内保持「下载原件」在前、「定位原页」在后，兼容既有交互与测试；
  - 非 PDF 或普通研报引用点击 `[cN]` 平滑滚动至引用面板对应卡片并短暂高亮。

### 2. 上下文字符保险丝与单次检索透视（后端 + 前端）

- **遵守 ADR-16**：不在普通 RAG 主链路新增 LLM 查询改写循环，保持 `understand_query → (disclosure | aggregate | retrieve → generate → review_answer)` 精简拓扑。
- **上下文保险丝**：配置项新增 `max_context_chars`（默认 `12000`）与 `max_chunk_chars_in_prompt`（默认 `3000`）。构造生成 Prompt 时逐块累加字符预算：单块超限时截断并附截断提示，总预算超限时丢弃尾部低排名块，且始终保留至少 1 条最高排名证据块；`generate` 节点 `trace.detail` 输出 `context_chars`、`context_truncated`、`kept_chunks`、`dropped_chunks`。
- **检索透视数据契约**：
  - `understand_query` 的 `trace.detail` 新增 `route`（`"disclosure" | "aggregate" | "retrieve"`）；
  - `retrieve` 的 `trace.detail` 在保留 `n` 的前提下，新增 `strategy`、`anchor`、`vector_hits`、`keyword_hits`、`both_hits` 及 `items` 列表（每项含 `citation_id`、`source`、`section_path`、`score`、`via`、`anchor_hit`）；
  - `review_answer` 的 `trace.detail` 包含审核摘要（`coverage`、`revised`、`verdict_count`、`supported_count`、`issue_count`）；
  - SSE 既有 `node` 帧天然透传 `detail`，终端 `answer` / `refuse` 帧及 `/ask/sync` 响应补充可选字段 `route` 与 `usage`（`{prompt_tokens, completion_tokens, total_tokens, llm_calls}`），不破坏既有客户端。
- **前端检索透视抽屉**：问答页默认折叠，在有执行轨迹或终态时显示「检索透视」入口按钮，展开后展示路由徽标、Token/耗时摘要、实体锚定与检索命中的向量/词法来源明细、上下文截断标记、各节点耗时条与审核结论明细。

### 3. 请求级 Token 计量与本地 `rag.query_traces` 持久化 + 遥测视图

- **请求级 Token 计量**：在 LLM 层用 `contextvars.ContextVar` 维护单次请求的可变用量上下文（跨 `asyncio.to_thread` 自动共享同一 dict 引用，并发请求互不串扰）。真实 OpenAI 兼容调用累加 `resp.usage` 的 `prompt_tokens` / `completion_tokens` / `total_tokens` 与 `llm_calls`；mock 模式诚实记 `llm_calls` 且 Token 为 `0`（不伪造估算数）。
- **PostgreSQL 表结构（原型契约）**：

```sql
CREATE TABLE IF NOT EXISTS rag.query_traces (
    id                BIGSERIAL PRIMARY KEY,
    request_id        TEXT NOT NULL,
    session_id        TEXT NOT NULL DEFAULT 'default',
    endpoint          TEXT NOT NULL DEFAULT '/ask',
    question          TEXT NOT NULL,
    route             TEXT NOT NULL DEFAULT 'retrieve',
    status            TEXT NOT NULL,
    refusal_reason    TEXT NOT NULL DEFAULT '',
    answer_preview    TEXT NOT NULL DEFAULT '',
    total_ms          DOUBLE PRECISION NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    llm_calls         INTEGER NOT NULL DEFAULT 0,
    review_revised    BOOLEAN NOT NULL DEFAULT FALSE,
    context_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    citation_count    INTEGER NOT NULL DEFAULT 0,
    node_spans        JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS query_traces_created_idx ON rag.query_traces (created_at DESC);
CREATE INDEX IF NOT EXISTS query_traces_route_status_idx ON rag.query_traces (route, status);
```

- **脱敏与降级**：`answer_preview` 复用 `_trace_answer()` 脱敏边界——涉及导入财报原件时留空，普通研报截取前 240 字；落库函数独立封装，无连接池或 SQL 异常时仅记录 warning 日志，绝不影响问答主链路。
- **路由避碰与遥测 API 契约**（均需 `X-API-Key` 鉴权，使用 `/api/traces*` 前缀避免与前端 SPA 路由 `/traces` 在 Vite 代理及刷新时冲突）：
  - `GET /api/traces/summary?window_hours=168`（`window_hours=0` 表示全量，范围 `0..8760`）：返回：
    ```json
    {
      "window_hours": 168,
      "total_requests": 0,
      "done_count": 0,
      "refused_count": 0,
      "error_count": 0,
      "refusal_rate": 0.0,
      "review_revised_count": 0,
      "review_revised_rate": 0.0,
      "avg_ms": 0.0,
      "p50_ms": 0.0,
      "p95_ms": 0.0,
      "total_prompt_tokens": 0,
      "total_completion_tokens": 0,
      "total_tokens": 0,
      "by_route": [{"route": "retrieve", "count": 0, "avg_ms": 0.0, "p95_ms": 0.0}],
      "refusal_reasons": [{"reason": "retrieval_empty", "count": 0}]
    }
    ```
  - `GET /api/traces?limit=30&offset=0&route=&status=`（`limit` 限制 `1..100`）：返回 `{ "total": 0, "items": [TraceItem...] }`，按 `created_at DESC` 排序。
  - 前端开发代理新增 `/api` 转发至后端 `8001` 端口；前端应用报头增加「研报问答（`/`）」与「运行遥测（`/traces`）」轻导航，遥测页纯 CSS/SVG 绘制条形占比与节点瀑布流，不引入第三方图表库。

### 4. 同快照消融总表（评测与文档）

- **评测运行器扩展**：在现有评测运行器中新增 `rrf_no_anchor` 对照策略（关闭实体锚定加权的 RRF），并为每策略采集检索耗时（平均/P95 ms），为端到端评测采集单题平均/P95 延迟与聚合 Token 消耗（复用请求级 usage 计量），写入评测结果 JSON。
- **汇总总表生成器**：新增可独立运行的汇总脚本，读取已有或最新导出的留出集 v2 评测指标 JSON、历史融合策略评测指标以及 SEC 120 题答案审核 v1/v2 结果 JSON，自动生成 `reports/ablation_summary.md`（区分「留出集 v2 检索与端到端消融」与「真实 SEC 120 题生成后审核消融」，明确标注样本量、模式与实验边界），并在项目 README 的评测章节挂出入口链接。

---

## Testing Decisions

好测试只断言外部可观察行为（接口响应、事件流、落库聚合值、渲染出的高亮框与交互状态），不耦合内部私有方法细节。

### 后端测试接缝
1. **上下文保险丝与检索透视单元测试**：在单测层（无 DB 依赖）验证 `_build_prompt` 超长截断边界、至少保留 1 块、`context_truncated` 标记，以及 `graph` 运行后 `trace` 中 `route`、`retrieve.detail.items`、`generate.detail`、`usage` 字段完整且与既有行为兼容。
2. **Token 计量并发隔离测试**：验证多协程并发调用 mock/stub LLM 时，`contextvars` 用量统计互不串扰且跨 `asyncio.to_thread` 准确累加。
3. **遥测存储与 API 契约测试**：
   - 使用 FastAPI TestClient / ASGI 验证 `/api/traces/summary`、`/api/traces` 的 `X-API-Key` 鉴权、参数校验（非法 `limit`/`window_hours` 返回 422）、空库/有数据聚合结果以及落库异常时 `/ask` 和 `/ask/sync` 仍正常返回；
   - 数据库集成测试沿用既有 PG 集成测试接缝（`FINRAG_SKIP_DB=1` 时自动跳过），验证 `rag.query_traces` 建表、写入、导入财报答案脱敏以及 P50/P95/分组聚合准确性。
4. **消融评测与汇总脚本测试**：验证 `rrf_no_anchor` 策略分流、策略耗时统计字段落入 JSON，以及汇总脚本在给定固定 JSON 夹具时产出完整、无 NaN/除零错误的 Markdown 总表。

### 前端测试接缝
1. **PDF 服务与组件单测（Vitest + jsdom）**：
   - 坐标映射纯函数测试：`extractPdfHighlights`（单页、跨页续表、含 `heading`、去重、非法 bbox 忽略）与 `mapBboxToOverlay`（缩放、边界裁剪、最小尺寸）；
   - `PdfPreviewDrawer` 组件测试（注入 stub `loadDocument`）：验证打开时渲染数值页金色框、存在跨页表头时出现「表头页」一键切换按钮并切换高亮框、缩放/翻页/ESC 关闭与异常回退；
   - `MarkdownBlock` 与 `CitationsPanel` 测试：验证 `[cN]` 可点击徽标仍严格拦截 XSS、点击 PDF 引用触发抽屉、既有「下载原件」按钮行为不回退。
2. **检索透视与 `/traces` 遥测页测试**：
   - Reducer/状态测试：验证 SSE `node` 事件中的 `route`、`retrieve.detail`、`generate.detail` 与终态 `usage` 正确沉淀到前端单轮状态；
   - 检索透视抽屉与 `/traces` 视图组件测试：mock `/api/traces/summary` 与 `/api/traces`，验证 KPI 卡、路由占比、拒答原因列表、筛选与展开瀑布流渲染正确，接口失败时优雅降级提示；
   - 全量 `npm test` 与 `npm run build`（含 `vue-tsc -b` 严格类型检查）通过。

---

## Out of Scope

- 不改动普通 RAG 精简拓扑，不加入多轮 LLM 查询改写循环；
- 不实现 `live_chunks` 软失效视图与历史问答会话持久化；
- 不实现 SQL 层多租户 RBAC 权限隔离（留待后续独立规格）；
- 不引入 LLM Wiki 自动编译或 PostgreSQL 递归 CTE GraphRAG；
- 不引入 ECharts/Chart.js 等第三方前端图表库，不接入外部 CDN 资源；
- 不修改或覆盖工作区中与本规格无关的既有未提交改动。

---

## Further Notes

- 前后端可依据本规格锁定的 API 与 SSE 契约并行开发：后端负责 `app/`、`tests/`、`scripts/`、`reports/`、`README.md`；前端负责 `frontend/`。
- 实施与验收命令遵循 [AGENTS.md](../../AGENTS.md)：后端 `ruff check app tests scripts` 与 `python -m pytest tests/ -q`；前端 `npm test` 与 `npm run build`。
