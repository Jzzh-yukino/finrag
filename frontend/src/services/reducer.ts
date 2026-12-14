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
} from '@/types/events'

export type Phase = 'idle' | 'running' | 'streaming' | 'done' | 'refused' | 'error' | 'cancelled'

export interface TimelineEntry {
  node: string
  latency_ms?: number
  detail?: Record<string, unknown>
}

export interface RetrievalMeta {
  strategy?: string
  anchor?: string | null
  vector_hits?: number
  keyword_hits?: number
  both_hits?: number
  items?: RetrievalInspectItem[]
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
}

export interface AskState {
  phase: Phase
  question: string
  timeline: TimelineEntry[]
  /** 当前答案快照（最新一份全量，不是增量拼接结果） */
  streamed: string
  citations: Citation[] // 终态才有
  verdicts: Verdict[]
  refusalReason: string
  refusalCode: string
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
  | { type: 'start'; question: string }
  | { type: 'event'; ev: RagEvent }
  | { type: 'reset' }
  | { type: 'cancel' }

export function askReducer(state: AskState, action: AskAction): AskState {
  switch (action.type) {
    case 'start':
      return { ...initialState, phase: 'running', question: action.question }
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

function extractNodeMeta(
  node: string,
  detail: Record<string, unknown> | undefined,
): Partial<AskState> {
  if (!detail) return {}

  if (node === 'understand_query') {
    const route = asOptionalStr(detail.route)
    return route ? { route } : {}
  }

  if (node === 'retrieve') {
    const strategy = asOptionalStr(detail.strategy)
    const anchor = detail.anchor === null ? null : asOptionalStr(detail.anchor)
    const vector_hits = asOptionalNum(detail.vector_hits)
    const keyword_hits = asOptionalNum(detail.keyword_hits)
    const both_hits = asOptionalNum(detail.both_hits)
    const items = Array.isArray(detail.items)
      ? (detail.items as RetrievalInspectItem[])
      : undefined
    if (
      strategy === undefined &&
      anchor === undefined &&
      vector_hits === undefined &&
      keyword_hits === undefined &&
      both_hits === undefined &&
      items === undefined
    ) {
      return {}
    }
    return {
      retrievalMeta: { strategy, anchor, vector_hits, keyword_hits, both_hits, items },
    }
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
    if (
      coverage === undefined &&
      revised === undefined &&
      verdict_count === undefined &&
      supported_count === undefined &&
      issue_count === undefined &&
      review_incomplete === undefined
    ) {
      return {}
    }
    return {
      reviewMeta: {
        coverage,
        revised,
        verdict_count,
        supported_count,
        issue_count,
        review_incomplete,
      },
    }
  }

  return {}
}

function applyEvent(state: AskState, ev: RagEvent): AskState {
  switch (ev.event) {
    case 'node': {
      const e = ev as NodeEvent
      const metaPatch = extractNodeMeta(e.node, e.detail)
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
        // 快照语义：整体替换。isFinal 只决定相态与 citations/total_ms 落定，
        // 不决定文本拼接方式——任何时候 streamed 都是"最新一份全量答案"。
        streamed: e.answer ?? '',
        phase: isFinal ? 'done' : 'streaming',
        citations: e.citations ?? state.citations,
        totalMs: e.total_ms ?? state.totalMs,
        route: e.route ?? state.route,
        usage: e.usage ?? state.usage,
      }
    }
    case 'refuse': {
      const e = ev as RefuseEvent
      return {
        ...state,
        phase: 'refused',
        refusalReason: e.reason,
        refusalCode: e.refusal_reason ?? '',
        verdicts: e.verdicts ?? [],
        streamed: e.answer ?? state.streamed,
        citations: e.citations ?? state.citations,
        totalMs: e.total_ms ?? state.totalMs,
        route: e.route ?? state.route,
        usage: e.usage ?? state.usage,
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
