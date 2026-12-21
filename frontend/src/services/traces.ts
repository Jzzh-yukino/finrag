// 运行遥测 API 客户端、展示格式化工具与纯状态控制器（不依赖 Vue/DOM）。
import type { QueryRoute } from '@/types/events'
import type { TimelineEntry } from './reducer'
import { buildTimelineRows, type TimelineRow } from './timeline'
import { API_BASE, API_KEY, ApiError } from './api'

export type RouteValue = QueryRoute | (string & {})

export interface TraceRouteSummary {
  route: RouteValue
  count: number
  avg_ms: number
  p95_ms: number
}

export interface TraceRefusalReason {
  reason: string
  count: number
}

export interface TraceFailureClassCount {
  failure_class: string
  count: number
}

export interface TraceAttributionCount {
  attribution: string
  count: number
}

export interface TraceSummary {
  window_hours: number
  total_requests: number
  done_count: number
  refused_count: number
  error_count: number
  refusal_rate: number
  review_revised_count: number
  review_revised_rate: number
  avg_ms: number
  p50_ms: number
  p95_ms: number
  p99_ms?: number
  re_retrieve_count?: number
  re_retrieve_rate?: number
  estimated_total_cost_usd?: number
  estimated_avg_cost_usd?: number
  total_prompt_tokens: number
  total_completion_tokens: number
  total_tokens: number
  by_route: TraceRouteSummary[]
  refusal_reasons: TraceRefusalReason[]
  by_failure_class?: TraceFailureClassCount[]
  by_attribution?: TraceAttributionCount[]
}

export interface TraceNodeSpan {
  node: string
  latency_ms?: number
  detail?: Record<string, unknown>
}

export interface TraceRecord {
  id: number
  request_id: string
  session_id: string
  endpoint: string
  question: string
  route: RouteValue
  status: string
  refusal_reason: string
  answer_preview: string
  total_ms: number
  prompt_tokens: number
  completion_tokens: number
  total_tokens: number
  llm_calls: number
  review_revised: boolean
  context_truncated: boolean
  citation_count: number
  node_spans: TraceNodeSpan[]
  created_at: string
  as_of_date?: string | null
  failure_class?: string | null
  re_retrieved?: boolean
  estimated_cost_usd?: number
}

export interface TraceListResponse {
  total: number
  items: TraceRecord[]
}

export interface TraceListQuery {
  limit?: number
  offset?: number
  route?: string
  status?: string
  failure_class?: string
}

export interface WaterfallRow extends TimelineRow {
  pct: number
}

export const TRACE_WINDOW_OPTIONS = [
  { label: '近 24 小时', value: 24 },
  { label: '近 7 天', value: 168 },
  { label: '全部', value: 0 },
] as const

export const TRACE_PAGE_SIZE = 30

export const ROUTE_LABELS: Record<QueryRoute, string> = {
  disclosure: '财报查数',
  aggregate: '行业聚合',
  retrieve: '混合检索',
  planner: '复合规划',
}

export const FAILURE_CLASS_LABELS: Record<string, string> = {
  generation_error: '生成未过审',
  evidence_gap: '证据缺口',
  unanswerable: '不可答问题',
  review_unavailable: '校验未完成',
}

export const ATTRIBUTION_LABELS: Record<string, string> = {
  recall_error: '召回缺失',
  retrieval_error: '检索异常',
  generation_error: '生成未过审',
  evidence_gap: '证据缺口',
  unanswerable: '不可答问题',
  review_unavailable: '校验未完成',
  verification_failed: '引用核验失败',
  context_truncated: '上下文裁剪损失',
  planner_error: '规划异常',
  none: '无异常归因',
}

export const STATUS_LABELS: Record<string, string> = {
  done: '已完成',
  insufficient: '已拒答',
  timeout: '超时',
  failed: '失败',
}

export const REFUSAL_REASON_LABELS: Record<string, string> = {
  retrieval_empty: '未检索到有效证据',
  year_not_in_evidence: '证据缺少年份匹配',
  metric_not_in_evidence: '证据缺少目标指标',
  answer_review_unavailable: '答案校验未完成',
  answer_review_insufficient: '证据不足以核实结论',
  future_not_in_evidence: '涉及未来/预测数据',
  aggregate_empty: '未找到行业聚合数据',
  model_declined: '模型判定资料不足',
  verification_failed: '引用核验未通过',
  '': '引用核验未通过 / 其他',
}

export const REVIEW_UNAVAILABLE_REASON_LABELS: Record<string, string> = {
  review_timeout: '审核超时',
  review_schema_error: '审核格式异常',
  review_api_error: '审核服务异常',
  review_unauthorized: '未授权外部文本审阅',
}

export function routeLabel(route?: RouteValue): string {
  if (!route) return '未确定'
  return ROUTE_LABELS[route as QueryRoute] ?? route
}

export function statusLabel(status?: string): string {
  if (!status) return '未知'
  return STATUS_LABELS[status] ?? status
}

export function refusalReasonLabel(reason?: string): string {
  if (!reason) return REFUSAL_REASON_LABELS['']
  return REFUSAL_REASON_LABELS[reason] ?? reason
}

export function failureClassLabel(fc?: string | null): string {
  if (!fc) return '—'
  return FAILURE_CLASS_LABELS[fc] ?? fc
}

export function reviewUnavailableReasonLabel(reason?: string | null): string {
  if (!reason) return ''
  return REVIEW_UNAVAILABLE_REASON_LABELS[reason] ?? reason
}

export interface TraceAttributionSectionItem {
  key: string
  label: string
  count: number
}

export interface TraceAttributionSection {
  key: string
  barClass: string
  items: TraceAttributionSectionItem[]
}

export function buildAttributionSections(
  summary?: TraceSummary | null,
): TraceAttributionSection[] {
  if (!summary) return []
  const sections: TraceAttributionSection[] = []
  if (summary.by_failure_class?.length) {
    sections.push({
      key: 'failure_class',
      barClass: 'failure',
      items: summary.by_failure_class.map((fc) => ({
        key: 'fc-' + fc.failure_class,
        label: failureClassLabel(fc.failure_class),
        count: fc.count,
      })),
    })
  }
  if (summary.by_attribution?.length) {
    sections.push({
      key: 'attribution',
      barClass: 'attribution',
      items: summary.by_attribution.map((attr) => ({
        key: 'attr-' + attr.attribution,
        label: attributionLabel(attr.attribution),
        count: attr.count,
      })),
    })
  }
  return sections
}

export function attributionLabel(attr?: string | null): string {
  if (!attr) return '未归因'
  return ATTRIBUTION_LABELS[attr] ?? attr
}

export function formatCostUsd(usd?: number): string {
  if (usd == null || !Number.isFinite(usd)) return '—'
  if (usd === 0) return '$0.00'
  if (usd < 0.01) return '$' + usd.toFixed(4)
  return '$' + usd.toFixed(2)
}

export function formatCount(n: number): string {
  if (!Number.isFinite(n)) return '0'
  return Math.max(0, Math.round(n)).toLocaleString('zh-CN')
}

export function formatTokenCount(tokens: number): string {
  return formatCount(tokens)
}

export function formatPercent(rate: number): string {
  if (!Number.isFinite(rate)) return '0.0%'
  return (rate * 100).toFixed(1) + '%'
}

export function computeSuccessRate(
  summary: Pick<TraceSummary, 'total_requests' | 'done_count'> | null | undefined,
): number {
  if (!summary || summary.total_requests <= 0) return 0
  return summary.done_count / summary.total_requests
}

export function buildWaterfallRows(entries: TimelineEntry[]): WaterfallRow[] {
  const rows = buildTimelineRows(entries)
  const maxMs = Math.max(...rows.map((r) => r.latency_ms ?? 0), 1)
  return rows.map((r) => ({
    ...r,
    pct:
      r.latency_ms && r.latency_ms > 0
        ? Math.max(4, Math.min(100, Math.round((r.latency_ms / maxMs) * 100)))
        : 2,
  }))
}

export function formatTraceError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 503) {
      return '遥测服务暂不可用（503），请确认 PostgreSQL 数据库已启动或稍后重试。'
    }
    return `遥测数据加载失败（HTTP ${err.status}）：${err.message}`
  }
  return err instanceof Error ? `遥测数据加载失败：${err.message}` : '遥测数据加载失败，请稍后重试。'
}

export function formatTraceTime(iso: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

async function fetchJson<T>(path: string): Promise<T> {
  const res = await fetch(API_BASE + path, {
    headers: { 'X-API-Key': API_KEY },
  })
  if (!res.ok) {
    let msg = res.statusText || `HTTP ${res.status}`
    try {
      const text = await res.text()
      if (text) msg = text
    } catch {
      /* ignore body read error */
    }
    throw new ApiError(res.status, msg)
  }
  return res.json() as Promise<T>
}

export async function fetchTraceSummary(windowHours = 168): Promise<TraceSummary> {
  const qs = new URLSearchParams({ window_hours: String(windowHours) })
  return fetchJson<TraceSummary>(`/api/traces/summary?${qs.toString()}`)
}

export async function fetchTraceList(query: TraceListQuery = {}): Promise<TraceListResponse> {
  const qs = new URLSearchParams({
    limit: String(query.limit ?? TRACE_PAGE_SIZE),
    offset: String(query.offset ?? 0),
    route: query.route ?? '',
    status: query.status ?? '',
  })
  if (query.failure_class) {
    qs.set('failure_class', query.failure_class)
  }
  return fetchJson<TraceListResponse>(`/api/traces?${qs.toString()}`)
}

export interface TracesControllerState {
  windowHours: number
  routeFilter: string
  statusFilter: string
  failureClassFilter: string
  offset: number
  summary: TraceSummary | null
  list: TraceListResponse
  loadingSummary: boolean
  loadingList: boolean
  errorMessage: string
  expandedId: number | null
}

export interface TracesControllerDeps {
  fetchSummary?: (windowHours: number) => Promise<TraceSummary>
  fetchList?: (query: TraceListQuery) => Promise<TraceListResponse>
  onStateChange?: (state: TracesControllerState) => void
}

export interface TracesController {
  readonly state: TracesControllerState
  loadAll(): Promise<void>
  setWindow(hours: number): Promise<void>
  setFilters(route: string, status: string, failureClass?: string): Promise<void>
  changePage(delta: number): Promise<void>
  toggleExpand(id: number): void
}

export function createTracesController(deps: TracesControllerDeps = {}): TracesController {
  const getSummary = deps.fetchSummary ?? fetchTraceSummary
  const getList = deps.fetchList ?? fetchTraceList

  const state: TracesControllerState = {
    windowHours: 168,
    routeFilter: '',
    statusFilter: '',
    failureClassFilter: '',
    offset: 0,
    summary: null,
    list: { total: 0, items: [] },
    loadingSummary: false,
    loadingList: false,
    errorMessage: '',
    expandedId: null,
  }

  function notify() {
    deps.onStateChange?.(state)
  }

  async function loadSummary() {
    state.loadingSummary = true
    notify()
    try {
      state.summary = await getSummary(state.windowHours)
    } finally {
      state.loadingSummary = false
      notify()
    }
  }

  async function loadList() {
    state.loadingList = true
    notify()
    try {
      state.list = await getList({
        limit: TRACE_PAGE_SIZE,
        offset: state.offset,
        route: state.routeFilter,
        status: state.statusFilter,
        failure_class: state.failureClassFilter,
      })
    } finally {
      state.loadingList = false
      notify()
    }
  }

  async function loadAll() {
    state.errorMessage = ''
    notify()
    try {
      await Promise.all([loadSummary(), loadList()])
    } catch (err) {
      state.errorMessage = formatTraceError(err)
      notify()
    }
  }

  async function setWindow(hours: number) {
    if (state.windowHours === hours) return
    state.windowHours = hours
    await loadAll()
  }

  async function setFilters(route: string, status: string, failureClass = '') {
    state.routeFilter = route
    state.statusFilter = status
    state.failureClassFilter = failureClass
    state.offset = 0
    state.expandedId = null
    state.errorMessage = ''
    notify()
    try {
      await loadList()
    } catch (err) {
      state.errorMessage = formatTraceError(err)
      notify()
    }
  }

  async function changePage(delta: number) {
    const next = Math.max(0, state.offset + delta)
    if (next === state.offset) return
    state.offset = next
    state.expandedId = null
    state.errorMessage = ''
    notify()
    try {
      await loadList()
    } catch (err) {
      state.errorMessage = formatTraceError(err)
      notify()
    }
  }

  function toggleExpand(id: number) {
    state.expandedId = state.expandedId === id ? null : id
    notify()
  }

  return {
    state,
    loadAll,
    setWindow,
    setFilters,
    changePage,
    toggleExpand,
  }
}
