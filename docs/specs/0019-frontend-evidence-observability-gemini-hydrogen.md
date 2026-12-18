# FinRAG 前端证据链、时点交互与可观测升级规格（0019 — 面向 Gemini hydrogen）

> **目标执行者**：`Gemini hydrogen`（前端工程与交互设计，Vue 3 + TypeScript + Vite + Vitest）  
> **配套后端规格**：[0018-backend-production-hardening-codex-astra.md](0018-backend-production-hardening-codex-astra.md)（双方共享 §2 锁定契约 v2.0，支持无阻塞并行开发）  
> **状态**：`ready-for-implementation`  
> **代码负责边界**：仅允许修改 `frontend/` 下代码、样式与前端测试；**严禁修改 `app/`、`tests/`、`evaluation/`**；严格遵守 `AGENTS.md` TypeScript 规范（2 空格缩进、单引号、省略分号、纯状态逻辑下沉 `src/services/`、SSE 答案快照整体替换、零第三方图表库、零外部 CDN）。

---

## 1. 背景与核心目标

随着后端按 [0018 规格](0018-backend-production-hardening-codex-astra.md) 完成统一数据底座、双时间 PIT、聚合覆盖率披露、Reviewer 三分类定向补检、事实级 `verdicts` 证据链与轻量级 DAG Planner 升级，前端需同步补齐以下 6 项面向金融分析师与运维人员的关键能力，同时保证**对旧版后端（Contract v1）100% 向后兼容、不破坏现有 68 条 Vitest 回归测试**：

1. **历史时点（`as_of_date`）提问控件与回显**：让分析师在问答页按需指定“截至日期（PIT）”，避免回测/审计混淆未来重述数据；
2. **依赖级健康降级感知（4 态健康灯）**：区分“全在线 `ok` / Redis 降级本地限流 `degraded` / 数据库或服务不可用 `unreachable` / 探测中 `probing`”，消除旧版 `/health` 假绿灯误导；
3. **重新激活并升级事实级核验面板（`VerdictsPanel.vue`）**：将后端恢复填充的 Claim 级 `verdicts`（含操作数、失败分类 `failure_class`、原文位置）可视化展示，并支持点击引用联动 PDF 双色原页抽屉或引用卡片高亮；
4. **金融合规提示强化**：在问答主区醒目展示**行业聚合覆盖率提示条**（已核实 `N/M` 家、可展开缺失公司）以及引用卡上的**口径 / 期间 / 披露日 / 重述 / 预测**金融元信息徽标；
5. **检索透视抽屉（`RetrievalInspectorDrawer.vue`）升级**：适配新节点（`plan`、`re_retrieve`）、展示 **DAG 执行计划步骤**、**检索过滤条件与年份回退状态**、**多实体召回配额**及 **Reviewer 补检结果**；
6. **运行遥测页（`TracesView.vue`）全链路错误归因与成本看板**：新增 P99 耗时、补检率、单次/累计估算成本、失败归因分布（`by_failure_class` / `by_attribution`）与 `planner` 路由筛选，纯 CSS/SVG 实现，不引入第三方图表库。

---

## 2. 前后端锁定类型契约（Contract v2.0，与 0018 逐字段对齐）

所有新增类型统一定义在 `frontend/src/types/events.ts`、`frontend/src/services/health.ts` 与 `frontend/src/services/traces.ts`，**所有新字段均为可选（`?`）以保证旧后端零崩溃兼容**：

### 2.1 提问请求与路由类型（`frontend/src/types/events.ts` & `services/api.ts`）

```ts
export type QueryRoute = 'disclosure' | 'aggregate' | 'retrieve' | 'planner'

export type FailureClass =
  | 'generation_error'
  | 'evidence_gap'
  | 'unanswerable'
  | 'review_unavailable'

export interface AskOptions {
  documentId?: string | null
  asOfDate?: string | null // YYYY-MM-DD，空串不传
}
```
- `askStream(question, sessionId, signal?, options?)` 发送 JSON：仅在 `asOfDate` 非空时附带 `as_of_date`，仅在 `documentId` 非空时附带 `document_id`。

### 2.2 增强版 `Citation`、`Verdict`、`CoverageDisclosure`、`ExecutionPlan`

```ts
export interface Citation {
  citation_id: string
  source: string
  section_path: string
  text: string
  score: number
  document_id?: string
  original_url?: string
  location?: SourceLocation
  // v2 金融治理元数据
  company?: string
  period?: string
  scope?: string
  filing_date?: string
  is_restated?: boolean
  is_forecast?: boolean
}

export interface VerdictOperand {
  label: string
  value: string
  unit?: string
  currency?: string
  citation_id?: string
}

export interface VerdictEvidenceLocation extends SourceLocation {
  citation_id?: string
  document_id?: string
}

export interface Verdict {
  // v1 保留字段
  claim: string
  citation_id: string
  supported: boolean
  missing: string[]
  // v2 事实级证据链扩展
  claim_id?: string
  cited_ids?: string[]
  decision?: 'supported' | 'contradicted' | 'missing' | 'non_claim'
  failure_class?: FailureClass | null
  reason?: string
  operands?: VerdictOperand[]
  evidence_locations?: VerdictEvidenceLocation[]
}

export interface CoverageDisclosure {
  industry: string
  year: number
  metric: string
  scope?: string
  currency?: string
  covered_companies: number
  total_companies: number
  coverage_ratio: number
  missing_companies: string[]
  has_ties?: boolean
}

export interface PlanStep {
  step_id: string
  op: 'fact_lookup' | 'sql_aggregate' | 'financial_calc' | 'hybrid_retrieve' | 'synthesize' | (string & {})
  description: string
  status: 'pending' | 'running' | 'done' | 'failed' | 'skipped' | (string & {})
  latency_ms?: number
}

export interface ExecutionPlan {
  mode: 'planner' | 'fast_path' | (string & {})
  steps: PlanStep[]
}
```
- `AnswerDeltaEvent` 与 `RefuseEvent` 均允许携带可选字段：`verdicts?: Verdict[]`、`failure_class?: FailureClass | null`、`as_of_date?: string | null`、`coverage_disclosure?: CoverageDisclosure | null`、`plan?: ExecutionPlan | null`。

### 2.3 健康探针响应契约（`frontend/src/services/health.ts`）

```ts
export type HealthStatus = 'probing' | 'ok' | 'degraded' | 'unreachable'

export interface DependencyHealth {
  ok: boolean
  latency_ms?: number
}

export interface HealthPayload {
  status: 'ok' | 'degraded' | 'unavailable'
  service?: string
  dependencies?: {
    postgres?: DependencyHealth
    redis?: DependencyHealth
  }
  rate_limiter_mode?: 'redis' | 'local_fallback' | (string & {})
  embedding_mode?: string
}
```
- 兼容规则：若旧后端返回 `200 {"status":"ok","service":"finrag"}`（无 `dependencies`），解析为 `status: 'ok'`；若返回 `200` 且 `status === 'degraded'`，进入 `'degraded'`（**不禁用提问**，报头与横幅展示降级原因）；若 HTTP `503` 或网络/超时错误，进入 `'unreachable'`（禁用提问）。

### 2.4 遥测汇总与列表扩展（`frontend/src/services/traces.ts`）

- `TraceSummary` 新增可选字段：`p99_ms?: number`、`re_retrieve_count?: number`、`re_retrieve_rate?: number`、`estimated_total_cost_usd?: number`、`estimated_avg_cost_usd?: number`、`by_failure_class?: { failure_class: string; count: number }[]`、`by_attribution?: { attribution: string; count: number }[]`。
- `TraceRecord` 新增可选字段：`as_of_date?: string | null`、`failure_class?: string | null`、`re_retrieved?: boolean`、`estimated_cost_usd?: number`。
- `TraceListQuery` 新增可选参数 `failure_class?: string`。

---

## 3. 逐模块前端改造清单（按组件与服务拆分）

### 模块 A：状态机与服务层（纯 TypeScript，不依赖 DOM）

1. **`frontend/src/types/events.ts`**：按 §2.1–2.2 增量扩展接口定义。
2. **`frontend/src/services/api.ts`**：
   - `askStream` 支持可选第 4 参数 `options?: AskOptions`，安全校验 `asOfDate` 格式（`^\d{4}-\d{2}-\d{2}$`）后写入请求体；
   - 新增 `probeHealth(signal: AbortSignal): Promise<HealthProbeResult>` 解析 `GET /health` 的 HTTP 状态码与 JSON 详情。
3. **`frontend/src/services/health.ts` & `frontend/src/composables/useHealth.ts`**：
   - `HealthStatus` 扩展为 4 态（增加 `'degraded'`），`HealthState` 新增 `detail?: HealthPayload` 与 `degradedReason?: string`；
   - `useHealth()` 保留 `isDown: computed(() => state.status === 'unreachable' || state.status === 'probing')`（`degraded` 不阻断提问），新增 `isDegraded: computed(() => state.status === 'degraded')`，**务必沿用现有 `reactive` 镜像 + `Object.assign` 桥接写法**，防止破坏 `tests/health.reactive.test.ts`。
4. **`frontend/src/services/reducer.ts`**：
   - `AskState` 新增字段：`asOfDate?: string | null`、`failureClass?: FailureClass | null`、`coverageDisclosure?: CoverageDisclosure | null`、`plan?: ExecutionPlan | null`；
   - `RetrievalMeta` 新增 `filters_applied`、`fallback_level`、`per_entity_counts`；
   - `ReviewMeta` 新增 `failure_class`、`re_retrieved`、`new_evidence_count`；
   - `extractNodeMeta` 解析 `plan` 节点的 `steps`、`retrieve` / `re_retrieve` 的约束与回退信息、`review_answer` 的 `failure_class` 与 `re_retrieved`；
   - `applyEvent` 在 `answer` 与 `refuse` 终态均落定 `verdicts`、`failureClass`、`asOfDate`、`coverageDisclosure`、`plan`；**保持 `streamed` 完整快照替换语义不变**。
5. **`frontend/src/services/timeline.ts`**：
   - `NODE_LABELS` / `NODE_TONES` 注册新节点：`plan`（执行规划，`violet`）、`re_retrieve`（缺口补检，`warn`）、`sql_aggregate`（规范聚合，`accent`）（与 0018 同步：不再保留已删除的 `pre_guard` 节点）。
6. **`frontend/src/services/traces.ts` & `frontend/src/composables/useTraces.ts`**：
   - `ROUTE_LABELS` 增加 `planner: '复合规划'`；
   - 新增 `FAILURE_CLASS_LABELS` 与 `ATTRIBUTION_LABELS` 中文映射与 `formatCostUsd(usd?: number)` 工具函数；
   - `TracesController` 支持 `failureClassFilter` 筛选（向 `/api/traces` 透传 `failure_class`）。
7. **`frontend/src/composables/useAsk.ts`**：
   - 维护响应式 `asOfDate`（默认 `''`），透传至 `askStream`，`ask(question, asOfDate?)` 启动新轮次时在 `AskState` 记录当前时点。

### 模块 B：问答页与核心展示组件（保持现有“阅读室”克制视觉风格）

8. **`frontend/src/App.vue`**：
   - 报头健康灯支持 4 态：`ok`（绿：知识库在线）、`degraded`（琥珀：服务降级 · 本地限流，带 tooltip 说明）、`probing`（金：检测中）、`unreachable`（红：后端不可达）。
9. **`frontend/src/components/AskForm.vue` & `frontend/src/views/AskView.vue`**：
   - 在提问表单辅助条中新增轻量可折叠/内联的 **「历史时点（PIT）」日期控件**（`<input type="date">`，带「清空」按钮与提示：“留空查最新披露；指定日期仅使用该日前已披露版本”）；
   - 示例问题更新覆盖 3 类能力：精确财报查数、复合多跳规划（如“2024 年新能源行业归母净利润前三及增长原因”）、带时点基准查询；
   - 在 `AskView.vue` 中：
     - `healthDegraded` 时展示柔和琥珀色提示条（可折叠、不禁用提交）；
     - 问句头部 `question-line` 在生效 `asOfDate` 时展示醒目时点徽标（`时点基准：2024-04-30`）；
     - 存在 `coverageDisclosure` 且 `covered_companies < total_companies`（或 `has_ties`）时，在 `AnswerCard` 上方渲染**统计覆盖率披露条**（`基于已核实 N/M 家公司（覆盖率 XX%）`，点击可展开缺失公司列表，若并列给出“含并列结果”标记）；
     - **保持 `hasAudit = state.verdicts.length > 0` 双栏布局自动激活**，当 `VerdictsPanel` 点击 `[cN]` 时复用 `onSelectCitation(citationId)` 联动打开 PDF 抽屉或滚动高亮引用卡；
     - 拒答横幅 `refuse-banner` 在有 `failureClass` 时展示分类徽标（如 `证据缺口` / `生成未过审` / `不可答问题` / `校验未完成`），并保留已有 `AnswerCard`（展示经核实的部分陈述与缺口说明）。
10. **`frontend/src/components/VerdictsPanel.vue`**：
    - 升级展示每条 Claim 的：通过/拦截图标、论断正文、**可点击 `[cN]` 引用徽标（emit `selectCitation`）**、`decision` 与 `failure_class` 标签、中文理由 `reason`、缺失项 `missing`；
    - 当存在 `operands`（计算操作数）时，展示紧凑的算式溯源芯片条（如 `2024营收 120亿元 [c1]`、`2023重述 105亿元 [c2]`），点击即可溯源定位原格。
11. **`frontend/src/components/CitationsPanel.vue`**：
    - 引用头部按存在情况展示金融元信息芯片：`company`、`period`、`scope`（合并/母公司）、`filing_date`（披露日）、`is_restated`（琥珀色「经重述」徽标）、`is_forecast`（紫色「管理层预测」徽标）；
    - 严禁破坏原有「下载原件」在前、「定位原页」在后的按钮顺序与既有测试选择器。
12. **`frontend/src/components/RetrievalInspectorDrawer.vue`**：
    - 新增 **「执行计划（Planner DAG）」** 区块（当 `state.plan` 存在时展示每步算子、状态徽标与耗时）；
    - 在「检索命中明细」区块顶部增加**生效过滤条件与回退标记**（显示 `as_of_date`、命中公司/行业/年份、`fallback_level === 'relaxed_year'` 提示及各公司召回配额数）；
    - 在「答案审核摘要」区块补充展示 `failure_class`、是否触发缺口补检（`re_retrieved`）以及补检新增证据条数（`new_evidence_count`）。
13. **`frontend/src/views/TracesView.vue`**：
    - KPI 网格补充 **P99 耗时**（并入延迟卡）、**补检触发率（`re_retrieve_rate`）**、**估算成本（USD，单次均值 + 累计）**；
    - 分布可视化区新增 **「审核失败归因分布」**（纯 CSS 进度条，消费 `by_failure_class` / `by_attribution`）；
    - 明细列表筛选栏新增 `planner` 路由选项与 `failure_class` 下拉筛选；展开单条记录时展示 `as_of_date`、`failure_class`、`re_retrieved` 徽标与增强瀑布流。

---

## 4. 视觉与交互约束（遵守现有 Design System）

- 复用 `frontend/src/style.css` 既有 CSS 变量体系（`--accent`、`--teal`、`--gold`、`--red`、`--paper`、`--sheet`、`--serif`、`--sans`），延续「金融阅读室」的克制排版，不引入大面积高饱和色块或花哨动效；
- **默认阅读面保持干净**：`RetrievalInspectorDrawer` 默认折叠；`as_of_date` 选择器采用紧凑内联样式，未设置时不喧宾夺主；`VerdictsPanel` 仅在存在 `verdicts` 时自动展开侧栏；
- **防 XSS 与原件安全**：所有后端返回文本均经 Vue 模板插值或 `MarkdownBlock` 既有消毒链渲染，禁止新增裸 `v-html`；`downloadOriginal` 继续校验 64 位十六进制 `document_id`。

---

## 5. 前端测试与验收标准（Vitest + jsdom + `vue-tsc`）

必须新增/扩展以下测试且全部通过，且既有 13 个测试文件（68 条用例）零回退：

| 测试文件 | 必测行为（仅断言外部可观察输出与 DOM 交互） |
| --- | --- |
| `tests/health.test.ts` & `tests/health.reactive.test.ts` | 4 态流转：`ok` → `degraded`（`isDown=false`, `isDegraded=true`）→ `unreachable`（503/超时，`isDown=true`）；兼容旧版无 `dependencies` 响应；Vue reactive 桥接响应式不回退 |
| `tests/api.stream.test.ts` | `askStream` 正确透传 `as_of_date`（空串不发送、非法格式拒绝）并解析 v2 SSE 事件 |
| `tests/reducer.test.ts` | 解析 `plan`/`re_retrieve` 节点元数据、`filters_applied`/`fallback_level`、`verdicts`、`failure_class`、`coverage_disclosure`、`plan`；旧版精简事件流零报错兼容；快照覆盖语义不退化 |
| `tests/components.test.ts` | 1) `AskForm` 选择/清空 `as_of_date` 并随 submit 透传；2) `VerdictsPanel` 渲染操作数、`failure_class` 与点击 `[cN]` 触发 `selectCitation`；3) `CitationsPanel` 渲染 `经重述`/`管理层预测`/`合并`/`披露日` 徽标且按钮顺序不变；4) `AskView` 在覆盖率 `< 100%` 时展示覆盖率提示条与缺失公司展开 |
| `tests/inspector.test.ts` | 展示 Planner DAG 步骤、检索约束与年份回退徽标、Reviewer 补检摘要 |
| `tests/traces.test.ts` | 渲染 P99、补检率、估算成本、`by_failure_class` 分布、`planner` 与 `failure_class` 筛选，以及旧版 summary 缺新字段时的安全降级展示 |

### 必跑验收命令（在 `frontend/` 下执行）

```powershell
npm test
npm run build
```
- 要求：`vitest run` 全部通过（无新增控制台报错），`vue-tsc -b && vite build` 零类型错误、零警告阻断。

---

## 6. 里程碑协作交付顺序（与 0018 同步）

- **阶段 1（对齐 0018 M1，可立即并行）**：完成 §2 类型定义、4 态健康状态机、`as_of_date` 请求透传与控件、引用金融徽标、`VerdictsPanel` 升级与兼容旧后端单测；
- **阶段 2（对齐 0018 M2–M3）**：完成聚合覆盖率提示条、`RetrievalInspectorDrawer` 约束/补检视图、`TracesView` P99/归因/成本看板与 `failure_class` 筛选；
- **阶段 3（对齐 0018 M4）**：联调 Planner DAG 步骤实时渲染、端到端验证复合多跳题与 PDF 双色原页联动溯源。
