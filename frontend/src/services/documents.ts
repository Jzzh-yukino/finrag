// 文档与索引管理 API 客户端、类型定义与纯格式化工具（不依赖 Vue/DOM）。
import type { LexicalMode } from '@/types/events'
import { API_BASE, API_KEY, ApiError } from './api'

export type ReindexScope = 'sparse_only' | 'all'
export type JobStatus = 'queued' | 'running' | 'done' | 'failed'

export interface IndexStatus {
  embedding_mode: string
  embedding_backend: string
  embedding_model: string
  embedding_dim: number
  db_embedding_dim: number
  indexed_embedding_backend: string
  indexed_embedding_model: string
  indexed_sparse_model: string
  lexical_mode: LexicalMode
  rerank_model: string | null
  parser_version: number | string
  total_documents: number
  disclosure_documents: number
  total_chunks: number
  bm25_chunks: number
  sparse_chunks: number
  outdated_parser_docs: number
  index_consistent: boolean
  inconsistency_reasons: string[]
  active_reindex_job_id: string | null
}

export interface DocumentItem {
  id: string
  filename: string
  company: string
  document_type: string
  report_year: number | null
  filing_date: string | null
  parser_version: number | string
  needs_reparse: boolean
  parse_revision: number
  values_count: number
  pending_count: number
  chunks_count: number
  sparse_chunks_count: number
  external_text_review: boolean
  external_vision: boolean
  created_at: string
}

export interface DocumentListResponse {
  total: number
  limit: number
  offset: number
  items: DocumentItem[]
}

export interface DocumentListQuery {
  limit?: number
  offset?: number
  q?: string
}

export interface ImportDocumentInput {
  file: File
  company?: string
  filing_date?: string
  report_year?: number | string | null
  external_text_review?: boolean
  reparse?: boolean
}

export interface ReindexRequest {
  scope: ReindexScope
  document_id?: string | null
}

export interface JobAcceptedResponse {
  job_id: string
  kind: string
  status: JobStatus
  document_id?: string | null
}

export interface JobProgress {
  processed: number
  total: number
}

export interface DocumentJob {
  job_id: string
  kind: string
  status: JobStatus
  document_id?: string | null
  progress?: JobProgress | null
  result?: Record<string, unknown> | null
  error?: string | null
  created_at: string
  updated_at: string
}

export interface DeleteDocumentResponse {
  deleted: boolean
  document_id: string
}

export const DOCUMENTS_PAGE_SIZE = 30

export const ALLOWED_DOCUMENT_EXTENSIONS = [
  '.pdf',
  '.html',
  '.htm',
  '.docx',
  '.xlsx',
  '.doc',
  '.xls',
] as const

export const DOCUMENT_TYPE_LABELS: Record<string, string> = {
  annual_report: '年报',
  interim_report: '半年报',
  quarterly_report: '季报',
  announcement: '公告',
  prospectus: '招股书',
  financial_statement: '财务报表',
  filing: '披露原件',
  research_report: '研报',
  other: '其他',
}

export const JOB_STATUS_LABELS: Record<string, string> = {
  queued: '排队中',
  running: '执行中',
  done: '已完成',
  failed: '失败',
}

export const JOB_KIND_LABELS: Record<string, string> = {
  import: '原件导入',
  reparse: '重解析',
  reindex: '索引重建',
  reindex_sparse: 'Sparse 补建',
  reindex_all: '全量重建',
}

const DOC_ID_RE = /^[a-f0-9]{64}$/

export function isValidDocumentId(id?: string | null): boolean {
  return Boolean(id && DOC_ID_RE.test(id.trim()))
}

export function isAllowedDocumentFile(filename: string): boolean {
  const lower = filename.trim().toLowerCase()
  return ALLOWED_DOCUMENT_EXTENSIONS.some((ext) => lower.endsWith(ext))
}

export function documentTypeLabel(docType?: string | null): string {
  if (!docType) return '未知'
  return DOCUMENT_TYPE_LABELS[docType] ?? docType
}

export function jobStatusLabel(status?: string | null): string {
  if (!status) return '未知'
  return JOB_STATUS_LABELS[status] ?? status
}

export function jobKindLabel(kind?: string | null): string {
  if (!kind) return '后台任务'
  return JOB_KIND_LABELS[kind] ?? kind
}

export function isTerminalJobStatus(status?: string | null): boolean {
  return status === 'done' || status === 'failed'
}

export function coveragePercent(covered: number, total: number): number {
  if (!Number.isFinite(total) || total <= 0) return 0
  if (!Number.isFinite(covered) || covered <= 0) return 0
  return Math.max(0, Math.min(100, Math.round((covered / total) * 100)))
}

export const sparseCoveragePercent = coveragePercent

export function jobProgressPercent(progress?: JobProgress | null): number {
  if (!progress) return 0
  return coveragePercent(progress.processed, progress.total)
}

function extractDetailMessage(raw: string): string {
  const trimmed = raw.trim()
  if (!trimmed) return ''
  try {
    const parsed = JSON.parse(trimmed) as unknown
    if (parsed && typeof parsed === 'object' && 'detail' in parsed) {
      const detail = (parsed as { detail?: unknown }).detail
      if (typeof detail === 'string') return detail
    }
  } catch {
    // 非 JSON 响应体，直接透传文本
  }
  return trimmed
}

export function formatDocumentError(err: unknown): string {
  if (err instanceof ApiError) {
    const detail = extractDetailMessage(err.message)
    if (err.status === 409) {
      return detail || '已有索引重建任务正在运行，请等待当前任务完成后再试。'
    }
    if (err.status === 404) {
      return detail || '目标原件或任务不存在，可能已被删除或过期。'
    }
    if (err.status === 413) {
      return detail || '文件体积超过服务端限制（最大 80 MiB）。'
    }
    if (err.status === 503) {
      return detail || '文档与索引服务暂不可用（503），请确认 PostgreSQL 数据库已启动。'
    }
    return detail ? `请求失败（HTTP ${err.status}）：${detail}` : `请求失败（HTTP ${err.status}）`
  }
  return err instanceof Error ? err.message : '操作失败，请稍后重试。'
}

export function formatShortDocId(id: string): string {
  if (!id) return ''
  return id.length > 12 ? `${id.slice(0, 12)}…` : id
}

export function formatDocTime(iso?: string | null): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    'X-API-Key': API_KEY,
    ...((init.headers as Record<string, string> | undefined) ?? {}),
  }
  const res = await fetch(API_BASE + path, { ...init, headers })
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

export async function fetchIndexStatus(): Promise<IndexStatus> {
  return requestJson<IndexStatus>('/api/documents/index-status')
}

export async function fetchDocuments(query: DocumentListQuery = {}): Promise<DocumentListResponse> {
  const qs = new URLSearchParams({
    limit: String(query.limit ?? DOCUMENTS_PAGE_SIZE),
    offset: String(query.offset ?? 0),
    q: query.q ?? '',
  })
  return requestJson<DocumentListResponse>(`/api/documents?${qs.toString()}`)
}

export async function importDocument(input: ImportDocumentInput): Promise<JobAcceptedResponse> {
  if (!isAllowedDocumentFile(input.file.name)) {
    throw new Error(
      `不支持的文件类型：${input.file.name}（仅支持 ${ALLOWED_DOCUMENT_EXTENSIONS.join(', ')}）`,
    )
  }
  const form = new FormData()
  form.append('file', input.file)
  const company = input.company?.trim()
  if (company) form.append('company', company)
  const filingDate = input.filing_date?.trim()
  if (filingDate) form.append('filing_date', filingDate)
  if (input.report_year !== undefined && input.report_year !== null && String(input.report_year).trim() !== '') {
    form.append('report_year', String(input.report_year).trim())
  }
  // Fail-Closed：默认 false，仅在显式勾选后授予外部文本审阅权限
  form.append('external_text_review', input.external_text_review ? 'true' : 'false')
  if (input.reparse !== undefined) {
    form.append('reparse', input.reparse ? 'true' : 'false')
  }
  return requestJson<JobAcceptedResponse>('/api/documents/import', {
    method: 'POST',
    body: form,
  })
}

export async function reparseDocument(documentId: string): Promise<JobAcceptedResponse> {
  if (!isValidDocumentId(documentId)) {
    throw new Error('无效的原件标识（需为 64 位十六进制 SHA-256）')
  }
  return requestJson<JobAcceptedResponse>(`/api/documents/${documentId}/reparse`, {
    method: 'POST',
  })
}

export async function reindexDocuments(payload: ReindexRequest): Promise<JobAcceptedResponse> {
  const body: ReindexRequest = { scope: payload.scope }
  if (payload.document_id !== undefined) {
    if (payload.document_id !== null && !isValidDocumentId(payload.document_id)) {
      throw new Error('无效的原件标识（需为 64 位十六进制 SHA-256）')
    }
    body.document_id = payload.document_id
  }
  return requestJson<JobAcceptedResponse>('/api/documents/reindex', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export async function deleteDocument(documentId: string): Promise<DeleteDocumentResponse> {
  if (!isValidDocumentId(documentId)) {
    throw new Error('无效的原件标识（需为 64 位十六进制 SHA-256）')
  }
  return requestJson<DeleteDocumentResponse>(`/api/documents/${documentId}`, {
    method: 'DELETE',
  })
}

export async function fetchDocumentJob(jobId: string): Promise<DocumentJob> {
  return requestJson<DocumentJob>(`/api/documents/jobs/${encodeURIComponent(jobId)}`)
}

export interface PinnedDocument {
  id: string
  filename: string
  company: string
}

function readSingleQueryParam(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (Array.isArray(value) && typeof value[0] === 'string') return value[0].trim()
  return ''
}

export function parsePinnedDocumentFromQuery(
  source: Record<string, unknown> | URLSearchParams | null | undefined,
): PinnedDocument | null {
  if (!source) return null
  const id =
    source instanceof URLSearchParams
      ? (source.get('document_id')?.trim() ?? '')
      : readSingleQueryParam(source.document_id)
  if (!isValidDocumentId(id)) return null
  const filename =
    source instanceof URLSearchParams
      ? (source.get('filename')?.trim() ?? '')
      : readSingleQueryParam(source.filename)
  const company =
    source instanceof URLSearchParams
      ? (source.get('company')?.trim() ?? '')
      : readSingleQueryParam(source.company)
  return { id, filename, company }
}

export function formatPinnedDocumentLabel(info: PinnedDocument | null): string {
  if (!info) return ''
  if (info.company && info.filename) return `${info.company} · ${info.filename}`
  return info.company || info.filename || formatShortDocId(info.id)
}

export function stripPinnedDocumentQuery(
  query: Record<string, unknown>,
): Record<string, unknown> {
  const next = { ...query }
  delete next.document_id
  delete next.filename
  delete next.company
  return next
}

export async function lookupDocumentSummary(documentId: string): Promise<PinnedDocument | null> {
  if (!isValidDocumentId(documentId)) return null
  try {
    const res = await fetchDocuments({ limit: 100, offset: 0, q: '' })
    const found = res.items.find((item) => item.id === documentId)
    if (!found) return null
    return { id: found.id, filename: found.filename, company: found.company }
  } catch {
    return null
  }
}

export interface DocumentsControllerState {
  indexStatus: IndexStatus | null
  list: DocumentListResponse
  searchQuery: string
  offset: number
  loadingStatus: boolean
  loadingList: boolean
  submittingUpload: boolean
  triggeringReindex: boolean
  reparsingId: string | null
  deletingId: string | null
  errorMessage: string
  actionNotice: string
  activeJob: DocumentJob | null
}

export function createInitialDocumentsState(): DocumentsControllerState {
  return {
    indexStatus: null,
    list: { total: 0, limit: DOCUMENTS_PAGE_SIZE, offset: 0, items: [] },
    searchQuery: '',
    offset: 0,
    loadingStatus: false,
    loadingList: false,
    submittingUpload: false,
    triggeringReindex: false,
    reparsingId: null,
    deletingId: null,
    errorMessage: '',
    actionNotice: '',
    activeJob: null,
  }
}

export interface DocumentsControllerOptions {
  onStateChange: (state: DocumentsControllerState) => void
  pollIntervalMs?: number
}

export function createDocumentsController(options: DocumentsControllerOptions) {
  const pollIntervalMs = options.pollIntervalMs ?? 1500
  const state = createInitialDocumentsState()
  let pollTimer: ReturnType<typeof setTimeout> | undefined
  let pollGeneration = 0

  function emit() {
    options.onStateChange({ ...state })
  }

  function hasActiveJob(): boolean {
    return Boolean(state.activeJob && !isTerminalJobStatus(state.activeJob.status))
  }

  function stopPolling() {
    pollGeneration += 1
    if (pollTimer !== undefined) {
      clearTimeout(pollTimer)
      pollTimer = undefined
    }
  }

  function clearMessages() {
    state.errorMessage = ''
    state.actionNotice = ''
    emit()
  }

  function dismissJob() {
    if (!hasActiveJob()) {
      state.activeJob = null
      emit()
    }
  }

  async function loadStatus() {
    state.loadingStatus = true
    emit()
    try {
      state.indexStatus = await fetchIndexStatus()
    } finally {
      state.loadingStatus = false
      emit()
    }
  }

  async function loadList() {
    state.loadingList = true
    emit()
    try {
      state.list = await fetchDocuments({
        limit: DOCUMENTS_PAGE_SIZE,
        offset: state.offset,
        q: state.searchQuery.trim(),
      })
    } finally {
      state.loadingList = false
      emit()
    }
  }

  async function loadAll() {
    state.errorMessage = ''
    emit()
    try {
      await Promise.all([loadStatus(), loadList()])
      const runningJobId = state.indexStatus?.active_reindex_job_id
      if (runningJobId && !hasActiveJob()) {
        void pollJob(runningJobId)
      }
    } catch (err) {
      state.errorMessage = formatDocumentError(err)
      emit()
    }
  }

  async function search(query: string) {
    state.searchQuery = query
    state.offset = 0
    state.errorMessage = ''
    emit()
    try {
      await loadList()
    } catch (err) {
      state.errorMessage = formatDocumentError(err)
      emit()
    }
  }

  async function changePage(delta: number) {
    const next = Math.max(0, state.offset + delta)
    if (next === state.offset) return
    state.offset = next
    state.errorMessage = ''
    emit()
    try {
      await loadList()
    } catch (err) {
      state.errorMessage = formatDocumentError(err)
      emit()
    }
  }

  async function pollJob(jobId: string) {
    stopPolling()
    const currentGen = pollGeneration

    const tick = async () => {
      try {
        const job = await fetchDocumentJob(jobId)
        if (currentGen !== pollGeneration) return
        state.activeJob = job
        emit()

        if (isTerminalJobStatus(job.status)) {
          pollTimer = undefined
          if (job.status === 'done') {
            state.actionNotice = `${jobKindLabel(job.kind)}任务已完成。`
            emit()
            await loadAll()
          } else {
            state.errorMessage = job.error
              ? `${jobKindLabel(job.kind)}任务失败：${job.error}`
              : `${jobKindLabel(job.kind)}任务执行失败。`
            emit()
          }
          return
        }

        pollTimer = setTimeout(() => {
          void tick()
        }, pollIntervalMs)
      } catch (err) {
        if (currentGen !== pollGeneration) return
        pollTimer = undefined
        state.errorMessage = formatDocumentError(err)
        emit()
      }
    }

    await tick()
  }

  async function submitJob(
    request: () => Promise<JobAcceptedResponse>,
    notice: (accepted: JobAcceptedResponse) => string,
    fallbackDocumentId: string | null = null,
    onBusy?: (busy: boolean) => void,
  ): Promise<boolean> {
    state.errorMessage = ''
    state.actionNotice = ''
    onBusy?.(true)
    emit()
    try {
      const accepted = await request()
      const now = new Date().toISOString()
      state.activeJob = {
        job_id: accepted.job_id,
        kind: accepted.kind,
        status: accepted.status,
        document_id: accepted.document_id ?? fallbackDocumentId,
        progress: null,
        result: null,
        error: null,
        created_at: now,
        updated_at: now,
      }
      state.actionNotice = notice(accepted)
      emit()
      void pollJob(accepted.job_id)
      return true
    } catch (err) {
      state.errorMessage = formatDocumentError(err)
      emit()
      return false
    } finally {
      onBusy?.(false)
      emit()
    }
  }

  async function uploadDocument(input: ImportDocumentInput): Promise<boolean> {
    return submitJob(
      () => importDocument(input),
      (accepted) => `已提交导入任务（${accepted.job_id.slice(0, 8)}），正在后台解析与建索引…`,
      null,
      (busy) => {
        state.submittingUpload = busy
      },
    )
  }

  async function reparseDocumentAction(documentId: string): Promise<boolean> {
    return submitJob(
      () => reparseDocument(documentId),
      (accepted) => `已提交重解析任务（${accepted.job_id.slice(0, 8)}），正在后台执行…`,
      documentId,
      (busy) => {
        state.reparsingId = busy ? documentId : null
      },
    )
  }

  async function triggerReindex(scope: ReindexScope, documentId?: string | null): Promise<boolean> {
    return submitJob(
      () => reindexDocuments({ scope, document_id: documentId }),
      (accepted) =>
        `已提交${scope === 'sparse_only' ? ' Sparse 补建' : '全量重建'}任务（${accepted.job_id.slice(0, 8)}）…`,
      documentId ?? null,
      (busy) => {
        state.triggeringReindex = busy
      },
    )
  }

  async function removeDocument(documentId: string): Promise<boolean> {
    state.errorMessage = ''
    state.actionNotice = ''
    state.deletingId = documentId
    emit()
    try {
      await deleteDocument(documentId)
      state.actionNotice = '已删除原件及其全部衍生索引与结构化记录。'
      if (state.list.items.length <= 1 && state.offset > 0) {
        state.offset = Math.max(0, state.offset - DOCUMENTS_PAGE_SIZE)
      }
      emit()
      await loadAll()
      return true
    } catch (err) {
      state.errorMessage = formatDocumentError(err)
      emit()
      return false
    } finally {
      state.deletingId = null
      emit()
    }
  }

  return {
    getState: () => ({ ...state }),
    loadAll,
    search,
    changePage,
    uploadDocument,
    reparseDocument: reparseDocumentAction,
    triggerReindex,
    removeDocument,
    pollJob,
    stopPolling,
    clearMessages,
    dismissJob,
    dispose: stopPolling,
  }
}
