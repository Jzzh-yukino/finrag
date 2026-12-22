// 一次问答轮次的状态机（纯函数，可单测）。
// 与 datacrew 的 reducer 同构，差异只有事件集合。
//
// 当前后端只在审核结束后发正文。answer 事件是完整快照，整体替换。
// 对接旧版后端时，中继事件也按快照处理。
import type {
  RagEvent,
  Citation,
  Verdict,
  NodeEvent,
  StatusEvent,
  AnswerDeltaEvent,
  RefuseEvent,
  ErrorEvent,
  TokenUsage,
  RetrievalInspectItem,
  QueryRoute,
  FailureClass,
  CoverageDisclosure,
  ExecutionPlan,
  PlanStep,
  ReviewUnavailableReason,
  AnswerStance,
  LexicalMode,
} from '@/types/events'

export type Phase = 'idle' | 'running' | 'streaming' | 'done' | 'refused' | 'error' | 'cancelled'

export interface TimelineEntry {
  node: string
  latency_ms?: number
  detail?: Record<string, unknown>
}

export interface RetrievalFiltersApplied {
  companies?: string[]
  industries?: string[]
  years?: number[]
  as_of_date?: string | null
  [key: string]: unknown
}

export interface RetrievalMeta {
  strategy?: string
  anchor?: string | null
  vector_hits?: number
  keyword_hits?: number
  sparse_hits?: number
  both_hits?: number
  embedding_backend?: string
  embedding_model?: string
  lexical_mode?: LexicalMode
  rerank_model?: string | null
  items?: RetrievalInspectItem[]
  filters_applied?: RetrievalFiltersApplied
  fallback_level?: 'none' | 'relaxed_year' | (string & {})
  per_entity_counts?: Record<string, number>
  prose_quota_applied?: boolean
  prose_chunks?: number
  table_chunks?: number
  raw_table_hits?: number
}

export interface ContextMeta {
  context_chars?: number
  context_truncated?: boolean
  kept_chunks?: number
  dropped_chunks?: number
}

export interface ReviewMeta {
  coverage?: string
  revised?: boolean
  verdict_count?: number
  supported_count?: number
  issue_count?: number
  review_incomplete?: boolean
  review_unavailable_reason?: ReviewUnavailableReason | null
  review_retries?: number
  failure_class?: FailureClass | null
  re_retrieved?: boolean
  new_evidence_count?: number
  answer_stance?: AnswerStance
}

export interface AskState {
  phase: Phase
  question: string
  asOfDate?: string | null
  timeline: TimelineEntry[]
  /** 当前答案快照（最新一份全量，不是增量拼接结果） */
  streamed: string
  citations: Citation[] // 终态才有
  verdicts: Verdict[]
  refusalReason: string
  refusalCode: string
  failureClass?: FailureClass | null
  coverageDisclosure?: CoverageDisclosure | null
  plan?: ExecutionPlan | null
  status: string
  retryCount: number
  totalMs?: number
  error?: string
  route?: QueryRoute | (string & {})
  usage?: TokenUsage
  retrievalMeta?: RetrievalMeta
  contextMeta?: ContextMeta
  reviewMeta?: ReviewMeta
}

export const initialState: AskState = {
  phase: 'idle',
  question: '',
  timeline: [],
  streamed: '',
  citations: [],
  verdicts: [],
  refusalReason: '',
  refusalCode: '',
  status: '',
  retryCount: 0,
}

export function isReviewIncomplete(state: AskState): boolean {
  return state.phase === 'refused' && state.refusalCode === 'answer_review_unavailable'
}

export type AskAction =
  | { type: 'start'; question: string; asOfDate?: string | null }
  | { type: 'event'; ev: RagEvent }
  | { type: 'reset' }
  | { type: 'cancel' }

export function askReducer(state: AskState, action: AskAction): AskState {
  switch (action.type) {
    case 'start':
      return {
        ...initialState,
        phase: 'running',
        question: action.question,
        ...(action.asOfDate ? { asOfDate: action.asOfDate } : {}),
      }
    case 'reset':
      return initialState
    case 'cancel':
      // 主动取消：保留已产出的答案作证据，明确标记未完成
      return { ...state, phase: 'cancelled' }
    case 'event':
      return applyEvent(state, action.ev)
  }
}

function asOptionalNum(v: unknown): number | undefined {
  return typeof v === 'number' && Number.isFinite(v) ? v : undefined
}

function asOptionalStr(v: unknown): string | undefined {
  return typeof v === 'string' ? v : undefined
}

function asOptionalBool(v: unknown): boolean | undefined {
  return typeof v === 'boolean' ? v : undefined
}

function isPlainRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

function normalizeInspectItems(raw: unknown[]): RetrievalInspectItem[] {
  return raw.map((entry) => {
    if (!isPlainRecord(entry)) return entry as RetrievalInspectItem
    const item = { ...(entry as unknown as RetrievalInspectItem) }
    if ('kind' in entry && typeof entry.kind !== 'string') {
      delete item.kind
    }
    return item
  })
}

function extractNodeMeta(
  node: string,
  detail: Record<string, unknown> | undefined,
  state: AskState,
): Partial<AskState> {
  if (!detail) return {}

  if (node === 'understand_query') {
    const patch: Partial<AskState> = {}
    const route = asOptionalStr(detail.route)
    if (route) patch.route = route
    const asOfDate = asOptionalStr(detail.as_of_date)
    if (asOfDate) patch.asOfDate = asOfDate
    return patch
  }

  if (node === 'plan') {
    const nested = isPlainRecord(detail.plan) ? detail.plan : undefined
    const stepsRaw = Array.isArray(detail.steps)
      ? detail.steps
      : nested && Array.isArray(nested.steps)
        ? nested.steps
        : undefined
    if (!stepsRaw) return {}
    const mode =
      asOptionalStr(detail.mode) ??
      (nested ? asOptionalStr(nested.mode) : undefined) ??
      'planner'
    return {
      ...extractNodeMeta('retrieve', detail, state),
      plan: {
        mode,
        steps: stepsRaw as PlanStep[],
      },
    }
  }

  if (
    node === 'retrieve' ||
    node === 're_retrieve' ||
    node === 'disclosure_fallback_rag'
  ) {
    const strategy = asOptionalStr(detail.strategy)
    const anchor = detail.anchor === null ? null : asOptionalStr(detail.anchor)
    const vector_hits = asOptionalNum(detail.vector_hits)
    const keyword_hits = asOptionalNum(detail.keyword_hits)
    const sparse_hits = asOptionalNum(detail.sparse_hits)
    const both_hits = asOptionalNum(detail.both_hits)
    const embedding_backend = asOptionalStr(detail.embedding_backend)
    const embedding_model = asOptionalStr(detail.embedding_model)
    const lexical_mode = asOptionalStr(detail.lexical_mode) as LexicalMode | undefined
    const rerank_model = detail.rerank_model === null ? null : asOptionalStr(detail.rerank_model)
    const items = Array.isArray(detail.items)
      ? normalizeInspectItems(detail.items)
      : undefined
    const filters_applied = isPlainRecord(detail.filters_applied)
      ? (detail.filters_applied as RetrievalFiltersApplied)
      : undefined
    const fallback_level = asOptionalStr(detail.fallback_level)
    const per_entity_counts = isPlainRecord(detail.per_entity_counts)
      ? (detail.per_entity_counts as Record<string, number>)
      : undefined
    const prose_quota_applied = asOptionalBool(detail.prose_quota_applied)
    const prose_chunks = asOptionalNum(detail.prose_chunks)
    const table_chunks = asOptionalNum(detail.table_chunks)
    const raw_table_hits = asOptionalNum(detail.raw_table_hits)

    if (
      strategy === undefined &&
      anchor === undefined &&
      vector_hits === undefined &&
      keyword_hits === undefined &&
      sparse_hits === undefined &&
      both_hits === undefined &&
      embedding_backend === undefined &&
      embedding_model === undefined &&
      lexical_mode === undefined &&
      rerank_model === undefined &&
      items === undefined &&
      filters_applied === undefined &&
      fallback_level === undefined &&
      per_entity_counts === undefined &&
      prose_quota_applied === undefined &&
      prose_chunks === undefined &&
      table_chunks === undefined &&
      raw_table_hits === undefined
    ) {
      return {}
    }

    const mergeExisting =
      node === 're_retrieve' ||
      node === 'disclosure_fallback_rag'
    const base: RetrievalMeta =
      mergeExisting && state.retrievalMeta ? { ...state.retrievalMeta } : {}
    if (strategy !== undefined) base.strategy = strategy
    if (anchor !== undefined) base.anchor = anchor
    if (vector_hits !== undefined) base.vector_hits = vector_hits
    if (keyword_hits !== undefined) base.keyword_hits = keyword_hits
    if (sparse_hits !== undefined) base.sparse_hits = sparse_hits
    if (both_hits !== undefined) base.both_hits = both_hits
    if (embedding_backend !== undefined) base.embedding_backend = embedding_backend
    if (embedding_model !== undefined) base.embedding_model = embedding_model
    if (lexical_mode !== undefined) base.lexical_mode = lexical_mode
    if (rerank_model !== undefined) base.rerank_model = rerank_model
    if (items !== undefined) base.items = items
    if (filters_applied !== undefined) base.filters_applied = filters_applied
    if (fallback_level !== undefined) base.fallback_level = fallback_level
    if (per_entity_counts !== undefined) base.per_entity_counts = per_entity_counts
    if (prose_quota_applied !== undefined) base.prose_quota_applied = prose_quota_applied
    if (prose_chunks !== undefined) base.prose_chunks = prose_chunks
    if (table_chunks !== undefined) base.table_chunks = table_chunks
    if (raw_table_hits !== undefined) base.raw_table_hits = raw_table_hits

    return { retrievalMeta: base }
  }

  if (node === 'generate') {
    const context_chars = asOptionalNum(detail.context_chars)
    const context_truncated = asOptionalBool(detail.context_truncated)
    const kept_chunks = asOptionalNum(detail.kept_chunks)
    const dropped_chunks = asOptionalNum(detail.dropped_chunks)
    if (
      context_chars === undefined &&
      context_truncated === undefined &&
      kept_chunks === undefined &&
      dropped_chunks === undefined
    ) {
      return {}
    }
    return {
      contextMeta: { context_chars, context_truncated, kept_chunks, dropped_chunks },
    }
  }

  if (node === 'review_answer') {
    const coverage = asOptionalStr(detail.coverage)
    const revised = asOptionalBool(detail.revised)
    const verdict_count = asOptionalNum(detail.verdict_count)
    const supported_count = asOptionalNum(detail.supported_count)
    const issue_count = asOptionalNum(detail.issue_count)
    const review_incomplete = asOptionalBool(detail.review_incomplete)
    const review_unavailable_reason =
      detail.review_unavailable_reason === null
        ? null
        : (asOptionalStr(detail.review_unavailable_reason) as ReviewUnavailableReason | undefined)
    const review_retries = asOptionalNum(detail.review_retries)
    const failure_class =
      detail.failure_class === null
        ? null
        : (asOptionalStr(detail.failure_class) as FailureClass | undefined)
    const re_retrieved = asOptionalBool(detail.re_retrieved)
    const new_evidence_count = asOptionalNum(detail.new_evidence_count)
    const answer_stance = asOptionalStr(detail.answer_stance) as AnswerStance | undefined
    if (
      coverage === undefined &&
      revised === undefined &&
      verdict_count === undefined &&
      supported_count === undefined &&
      issue_count === undefined &&
      review_incomplete === undefined &&
      review_unavailable_reason === undefined &&
      review_retries === undefined &&
      failure_class === undefined &&
      re_retrieved === undefined &&
      new_evidence_count === undefined &&
      answer_stance === undefined
    ) {
      return {}
    }
    const reviewMeta: ReviewMeta = {
      coverage,
      revised,
      verdict_count,
      supported_count,
      issue_count,
      review_incomplete,
    }
    if (review_unavailable_reason !== undefined) {
      reviewMeta.review_unavailable_reason = review_unavailable_reason
    }
    if (review_retries !== undefined) reviewMeta.review_retries = review_retries
    if (failure_class !== undefined) reviewMeta.failure_class = failure_class
    if (re_retrieved !== undefined) reviewMeta.re_retrieved = re_retrieved
    if (new_evidence_count !== undefined) reviewMeta.new_evidence_count = new_evidence_count
    if (answer_stance !== undefined) reviewMeta.answer_stance = answer_stance
    return { reviewMeta }
  }

  return {}
}

function applyTerminalMeta(
  state: AskState,
  ev: AnswerDeltaEvent | RefuseEvent,
): Partial<AskState> {
  return {
    citations: ev.citations ?? state.citations,
    failureClass: ev.failure_class !== undefined ? ev.failure_class : state.failureClass,
    asOfDate: ev.as_of_date !== undefined ? ev.as_of_date : state.asOfDate,
    coverageDisclosure:
      ev.coverage_disclosure !== undefined
        ? ev.coverage_disclosure
        : state.coverageDisclosure,
    plan: ev.plan !== undefined ? ev.plan : state.plan,
    totalMs: ev.total_ms ?? state.totalMs,
    route: ev.route ?? state.route,
    usage: ev.usage ?? state.usage,
  }
}

function applyEvent(state: AskState, ev: RagEvent): AskState {
  switch (ev.event) {
    case 'node': {
      const e = ev as NodeEvent
      const metaPatch = extractNodeMeta(e.node, e.detail, state)
      return {
        ...state,
        ...metaPatch,
        timeline: [...state.timeline, { node: e.node, latency_ms: e.latency_ms, detail: e.detail }],
      }
    }
    case 'status': {
      const e = ev as StatusEvent
      return { ...state, status: e.status, retryCount: e.retry_count ?? 0 }
    }
    case 'answer': {
      const e = ev as AnswerDeltaEvent
      const isFinal = e.citations !== undefined || e.total_ms !== undefined
      return {
        ...state,
        ...applyTerminalMeta(state, e),
        // 快照语义：整体替换。isFinal 只决定相态与 citations/total_ms 落定，
        // 不决定文本拼接方式——任何时候 streamed 都是"最新一份全量答案"。
        streamed: e.answer ?? '',
        phase: isFinal ? 'done' : 'streaming',
        verdicts: e.verdicts ?? state.verdicts,
      }
    }
    case 'refuse': {
      const e = ev as RefuseEvent
      return {
        ...state,
        ...applyTerminalMeta(state, e),
        phase: 'refused',
        refusalReason: e.reason,
        refusalCode: e.refusal_reason ?? '',
        verdicts: e.verdicts ?? [],
        streamed: e.answer ?? state.streamed,
      }
    }
    case 'error': {
      const e = ev as ErrorEvent
      return { ...state, phase: 'error', error: e.detail }
    }
    default:
      return state
  }
}

export const PLAN_OP_LABELS: Record<string, string> = {
  fact_lookup: '精确查数',
  sql_aggregate: '规范聚合',
  financial_calc: '确定性计算',
  hybrid_retrieve: '混合检索',
  synthesize: '综合生成',
}

export const PLAN_STATUS_LABELS: Record<string, string> = {
  pending: '待执行',
  running: '执行中',
  done: '已完成',
  failed: '失败',
  skipped: '已跳过',
}

export const RETRIEVAL_STRATEGY_LABELS: Record<string, string> = {
  minmax: 'Min-Max 加权融合',
  rrf: 'RRF 混合融合',
  rrf_no_anchor: 'RRF（无实体锚定）',
  rrf_rerank: 'RRF + 交叉编码重排',
  vector: '纯向量检索',
  bm25: '纯 BM25 词法',
}

export const REVIEW_COVERAGE_LABELS: Record<string, string> = {
  complete: '完整覆盖',
  full: '完整覆盖',
  partial: '部分覆盖',
  none: '未覆盖',
}

export const RETRIEVAL_VIA_LABELS: Record<string, string> = {
  vector: '向量',
  dense: 'Dense 向量',
  keyword: 'BM25',
  bm25: 'BM25',
  sparse: 'BGE-M3 Sparse',
  rerank: 'M3 重排',
}

export const LEXICAL_MODE_LABELS: Record<string, string> = {
  bge_m3_sparse: 'BGE-M3 Sparse',
  bm25: 'BM25 词法',
}

export const ANSWER_STANCE_LABELS: Record<string, string> = {
  answered: '已作答',
  declined_missing_evidence: '证据不足拒答',
}

export const CHUNK_KIND_LABELS: Record<string, string> = {
  raw_table: '原表 Markdown',
  table: '结构化值',
  text: '正文段落',
}

export function planOpLabel(op: string): string {
  return PLAN_OP_LABELS[op] ?? op
}

export function planStatusLabel(status: string): string {
  return PLAN_STATUS_LABELS[status] ?? status
}

export function retrievalStrategyLabel(strategy?: string): string {
  if (!strategy) return '默认融合'
  return RETRIEVAL_STRATEGY_LABELS[strategy] ?? strategy
}

export function reviewCoverageLabel(coverage?: string): string {
  if (!coverage) return '未知'
  return REVIEW_COVERAGE_LABELS[coverage] ?? coverage
}

export function retrievalViaLabel(via: string): string {
  return RETRIEVAL_VIA_LABELS[via.toLowerCase()] ?? via
}

export function lexicalModeLabel(mode?: string): string {
  if (!mode) return '未知'
  return LEXICAL_MODE_LABELS[mode] ?? mode
}

export function answerStanceLabel(stance?: string): string {
  if (!stance) return '未知'
  return ANSWER_STANCE_LABELS[stance] ?? stance
}

export function chunkKindLabel(kind?: string): string {
  if (!kind) return ''
  return CHUNK_KIND_LABELS[kind] ?? ''
}

export function shouldShowCoverageDisclosure(state: AskState): boolean {
  const cd = state.coverageDisclosure
  if (!cd) return false
  return cd.covered_companies < cd.total_companies || Boolean(cd.has_ties)
}

export function coveragePercent(state: AskState): number {
  const cd = state.coverageDisclosure
  if (!cd) return 0
  if (Number.isFinite(cd.coverage_ratio)) return Math.round(cd.coverage_ratio * 100)
  if (cd.total_companies <= 0) return 0
  return Math.round((cd.covered_companies / cd.total_companies) * 100)
}

export function hasRetrievalConstraints(meta?: RetrievalMeta): boolean {
  if (!meta) return false
  const f = meta.filters_applied
  const hasFilters = Boolean(
    f && (f.as_of_date || f.companies?.length || f.industries?.length || f.years?.length),
  )
  const hasFallback = Boolean(meta.fallback_level && meta.fallback_level !== 'none')
  const hasQuota = Boolean(meta.per_entity_counts && Object.keys(meta.per_entity_counts).length > 0)
  return hasFilters || hasFallback || hasQuota
}

export function hasProseQuota(meta?: RetrievalMeta): boolean {
  return Boolean(
    meta && (meta.prose_quota_applied || meta.prose_chunks != null || meta.table_chunks != null),
  )
}
