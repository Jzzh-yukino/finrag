// FinRAG SSE 事件契约（与 app/api/main.py 的 docstring/产出逐字段对齐）。
// 注意：finrag 的帧只有 "data: {json}"（没有 event: 行），event 类型在 JSON 里。

export interface SourceLocation {
  kind: string
  page?: number
  bbox?: number[]
  sheet?: string
  cell?: string
  image?: number
  table?: number
  row?: number
  column?: number
  paragraph?: number
  block?: number
  source?: string
  section_path?: string
  chunk_index?: number
  text?: string
  heading?: SourceLocation
  headers?: SourceLocation[]
  locations?: SourceLocation[]
}

export type AccountingBasis = 'gaap' | 'non_gaap' | (string & {})

export type UncertaintyKind = '' | 'ocr_uncertain' | 'parse_incomplete' | (string & {})

export type ChunkKind = 'text' | 'table' | 'raw_table' | (string & {})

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
  fiscal_year_label?: string
  scope?: string
  filing_date?: string
  is_restated?: boolean
  is_forecast?: boolean
  // v2.2 层级科目、口径隔离、不确定性分层与证据轨
  parent_metric?: string
  accounting_basis?: AccountingBasis
  uncertainty_kind?: UncertaintyKind
  chunk_kind?: ChunkKind
}

export type ReviewUnavailableReason =
  | 'review_timeout'
  | 'review_schema_error'
  | 'review_api_error'
  | 'review_unauthorized'
  | (string & {})

export type AnswerStance =
  | 'answered'
  | 'declined_missing_evidence'
  | (string & {})

export type LexicalMode =
  | 'bm25'
  | 'bge_m3_sparse'
  | (string & {})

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

export interface TokenUsage {
  prompt_tokens: number
  completion_tokens: number
  total_tokens: number
  llm_calls: number
}

export interface RetrievalInspectItem {
  citation_id: string
  source: string
  section_path: string
  score: number
  via: string[]
  anchor_hit: boolean
  rerank_score?: number
  kind?: ChunkKind
}

export interface NodeEvent {
  event: 'node'
  node: string
  latency_ms?: number
  detail?: Record<string, unknown>
}

export interface StatusEvent {
  event: 'status'
  status: string
  retry_count: number
}

export interface AnswerDeltaEvent {
  event: 'answer'
  answer: string
  // 终态帧才带：
  citations?: Citation[]
  total_ms?: number
  route?: QueryRoute
  usage?: TokenUsage
  // v2 可选字段：
  verdicts?: Verdict[]
  failure_class?: FailureClass | null
  as_of_date?: string | null
  coverage_disclosure?: CoverageDisclosure | null
  plan?: ExecutionPlan | null
}

export interface RefuseEvent {
  event: 'refuse'
  reason: string
  // D13：确定性拒答归因码（retrieval_empty / year_not_in_evidence /
  // metric_not_in_evidence），空串=无归因（引用校验未通过）。可选字段，
  // 旧后端不发也有——前端展示以 reason 为准，此字段供未来做分因展示。
  refusal_reason?: string
  verdicts: Verdict[]
  answer?: string
  citations?: Citation[]
  total_ms?: number
  route?: QueryRoute
  usage?: TokenUsage
  // v2 可选字段：
  failure_class?: FailureClass | null
  as_of_date?: string | null
  coverage_disclosure?: CoverageDisclosure | null
  plan?: ExecutionPlan | null
}

export interface ErrorEvent {
  event: 'error'
  detail: string
}

// verify.py 的 ClaimVerdict 扁平化：claim/citation_id/supported/missing + v2 事实级证据链
export interface Verdict {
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

export type RagEvent =
  | NodeEvent
  | StatusEvent
  | AnswerDeltaEvent
  | RefuseEvent
  | ErrorEvent
