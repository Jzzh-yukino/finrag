// 文档与索引管理响应式组合函数：封装加载、检索分页、上传导入、重解析、重建索引、删除与任务轮询。
import { computed, onUnmounted, ref } from 'vue'
import {
  deleteDocument as apiDeleteDocument,
  DOCUMENTS_PAGE_SIZE,
  fetchDocumentJob,
  fetchDocuments,
  fetchIndexStatus,
  formatDocumentError,
  importDocument as apiImportDocument,
  isTerminalJobStatus,
  jobKindLabel,
  reindexDocuments as apiReindexDocuments,
  reparseDocument as apiReparseDocument,
  type DocumentJob,
  type DocumentListResponse,
  type ImportDocumentInput,
  type IndexStatus,
  type ReindexScope,
} from '@/services/documents'

export interface UseDocumentsOptions {
  pollIntervalMs?: number
}

export function useDocuments(options: UseDocumentsOptions = {}) {
  const pollIntervalMs = options.pollIntervalMs ?? 1500

  const indexStatus = ref<IndexStatus | null>(null)
  const list = ref<DocumentListResponse>({
    total: 0,
    limit: DOCUMENTS_PAGE_SIZE,
    offset: 0,
    items: [],
  })
  const searchQuery = ref('')
  const offset = ref(0)

  const loadingStatus = ref(false)
  const loadingList = ref(false)
  const submittingUpload = ref(false)
  const triggeringReindex = ref(false)
  const reparsingId = ref<string | null>(null)
  const deletingId = ref<string | null>(null)

  const errorMessage = ref('')
  const actionNotice = ref('')
  const activeJob = ref<DocumentJob | null>(null)

  let pollTimer: number | undefined
  let pollGeneration = 0

  const loading = computed(() => loadingStatus.value || loadingList.value)
  const hasActiveJob = computed(() =>
    Boolean(activeJob.value && !isTerminalJobStatus(activeJob.value.status)),
  )

  function stopPolling() {
    pollGeneration += 1
    if (pollTimer !== undefined) {
      window.clearTimeout(pollTimer)
      pollTimer = undefined
    }
  }

  function clearMessages() {
    errorMessage.value = ''
    actionNotice.value = ''
  }

  function dismissJob() {
    if (!hasActiveJob.value) {
      activeJob.value = null
    }
  }

  async function loadStatus() {
    loadingStatus.value = true
    try {
      indexStatus.value = await fetchIndexStatus()
    } finally {
      loadingStatus.value = false
    }
  }

  async function loadList() {
    loadingList.value = true
    try {
      list.value = await fetchDocuments({
        limit: DOCUMENTS_PAGE_SIZE,
        offset: offset.value,
        q: searchQuery.value.trim(),
      })
    } finally {
      loadingList.value = false
    }
  }

  async function loadAll() {
    errorMessage.value = ''
    try {
      await Promise.all([loadStatus(), loadList()])
      const runningJobId = indexStatus.value?.active_reindex_job_id
      if (runningJobId && (!activeJob.value || activeJob.value.job_id !== runningJobId || !hasActiveJob.value)) {
        if (!hasActiveJob.value) {
          void pollJob(runningJobId)
        }
      }
    } catch (err) {
      errorMessage.value = formatDocumentError(err)
    }
  }

  async function search(query: string) {
    searchQuery.value = query
    offset.value = 0
    errorMessage.value = ''
    try {
      await loadList()
    } catch (err) {
      errorMessage.value = formatDocumentError(err)
    }
  }

  async function changePage(delta: number) {
    const next = Math.max(0, offset.value + delta)
    if (next === offset.value) return
    offset.value = next
    errorMessage.value = ''
    try {
      await loadList()
    } catch (err) {
      errorMessage.value = formatDocumentError(err)
    }
  }

  async function pollJob(jobId: string) {
    stopPolling()
    const currentGen = pollGeneration

    const tick = async () => {
      try {
        const job = await fetchDocumentJob(jobId)
        if (currentGen !== pollGeneration) return
        activeJob.value = job

        if (isTerminalJobStatus(job.status)) {
          pollTimer = undefined
          if (job.status === 'done') {
            actionNotice.value = `${jobKindLabel(job.kind)}任务已完成。`
            await loadAll()
          } else {
            errorMessage.value = job.error
              ? `${jobKindLabel(job.kind)}任务失败：${job.error}`
              : `${jobKindLabel(job.kind)}任务执行失败。`
          }
          return
        }

        pollTimer = window.setTimeout(() => {
          void tick()
        }, pollIntervalMs)
      } catch (err) {
        if (currentGen !== pollGeneration) return
        pollTimer = undefined
        errorMessage.value = formatDocumentError(err)
      }
    }

    await tick()
  }

  async function uploadDocument(input: ImportDocumentInput): Promise<boolean> {
    clearMessages()
    submittingUpload.value = true
    try {
      const accepted = await apiImportDocument(input)
      activeJob.value = {
        job_id: accepted.job_id,
        kind: accepted.kind,
        status: accepted.status,
        document_id: accepted.document_id ?? null,
        progress: null,
        result: null,
        error: null,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      }
      actionNotice.value = `已提交导入任务（${accepted.job_id.slice(0, 8)}），正在后台解析与建索引…`
      void pollJob(accepted.job_id)
      return true
    } catch (err) {
      errorMessage.value = formatDocumentError(err)
      return false
    } finally {
      submittingUpload.value = false
    }
  }

  async function reparseDocument(documentId: string): Promise<boolean> {
    clearMessages()
    reparsingId.value = documentId
    try {
      const accepted = await apiReparseDocument(documentId)
      activeJob.value = {
        job_id: accepted.job_id,
        kind: accepted.kind,
        status: accepted.status,
        document_id: accepted.document_id ?? documentId,
        progress: null,
        result: null,
        error: null,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      }
      actionNotice.value = `已提交重解析任务（${accepted.job_id.slice(0, 8)}），正在后台执行…`
      void pollJob(accepted.job_id)
      return true
    } catch (err) {
      errorMessage.value = formatDocumentError(err)
      return false
    } finally {
      reparsingId.value = null
    }
  }

  async function triggerReindex(scope: ReindexScope, documentId?: string | null): Promise<boolean> {
    clearMessages()
    triggeringReindex.value = true
    try {
      const accepted = await apiReindexDocuments({ scope, document_id: documentId })
      activeJob.value = {
        job_id: accepted.job_id,
        kind: accepted.kind,
        status: accepted.status,
        document_id: accepted.document_id ?? documentId ?? null,
        progress: null,
        result: null,
        error: null,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      }
      actionNotice.value = `已提交${scope === 'sparse_only' ? ' Sparse 补建' : '全量重建'}任务（${accepted.job_id.slice(0, 8)}）…`
      void pollJob(accepted.job_id)
      return true
    } catch (err) {
      errorMessage.value = formatDocumentError(err)
      return false
    } finally {
      triggeringReindex.value = false
    }
  }

  async function removeDocument(documentId: string): Promise<boolean> {
    clearMessages()
    deletingId.value = documentId
    try {
      await apiDeleteDocument(documentId)
      actionNotice.value = '已删除原件及其全部衍生索引与结构化记录。'
      if (list.value.items.length <= 1 && offset.value > 0) {
        offset.value = Math.max(0, offset.value - DOCUMENTS_PAGE_SIZE)
      }
      await loadAll()
      return true
    } catch (err) {
      errorMessage.value = formatDocumentError(err)
      return false
    } finally {
      deletingId.value = null
    }
  }

  onUnmounted(() => {
    stopPolling()
  })

  return {
    indexStatus,
    list,
    searchQuery,
    offset,
    loadingStatus,
    loadingList,
    loading,
    submittingUpload,
    triggeringReindex,
    reparsingId,
    deletingId,
    errorMessage,
    actionNotice,
    activeJob,
    hasActiveJob,
    loadAll,
    search,
    changePage,
    uploadDocument,
    reparseDocument,
    triggerReindex,
    removeDocument,
    pollJob,
    stopPolling,
    clearMessages,
    dismissJob,
  }
}
