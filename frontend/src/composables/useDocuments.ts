// 文档与索引管理响应式组合函数：薄封装 services/documents.ts 纯状态控制器。
import { computed, onUnmounted, ref } from 'vue'
import {
  createDocumentsController,
  createInitialDocumentsState,
  isTerminalJobStatus,
  type DocumentsControllerState,
  type ImportDocumentInput,
  type ReindexScope,
} from '@/services/documents'

export interface UseDocumentsOptions {
  pollIntervalMs?: number
}

export function useDocuments(options: UseDocumentsOptions = {}) {
  const state = ref<DocumentsControllerState>(createInitialDocumentsState())

  const controller = createDocumentsController({
    pollIntervalMs: options.pollIntervalMs,
    onStateChange: (next) => {
      state.value = next
    },
  })

  const indexStatus = computed(() => state.value.indexStatus)
  const list = computed(() => state.value.list)
  const searchQuery = computed(() => state.value.searchQuery)
  const offset = computed(() => state.value.offset)
  const loadingStatus = computed(() => state.value.loadingStatus)
  const loadingList = computed(() => state.value.loadingList)
  const loading = computed(() => state.value.loadingStatus || state.value.loadingList)
  const submittingUpload = computed(() => state.value.submittingUpload)
  const triggeringReindex = computed(() => state.value.triggeringReindex)
  const reparsingId = computed(() => state.value.reparsingId)
  const deletingId = computed(() => state.value.deletingId)
  const errorMessage = computed(() => state.value.errorMessage)
  const actionNotice = computed(() => state.value.actionNotice)
  const activeJob = computed(() => state.value.activeJob)
  const hasActiveJob = computed(() =>
    Boolean(state.value.activeJob && !isTerminalJobStatus(state.value.activeJob.status)),
  )

  onUnmounted(() => {
    controller.dispose()
  })

  return {
    state,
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
    loadAll: () => controller.loadAll(),
    search: (query: string) => controller.search(query),
    changePage: (delta: number) => controller.changePage(delta),
    uploadDocument: (input: ImportDocumentInput) => controller.uploadDocument(input),
    reparseDocument: (documentId: string) => controller.reparseDocument(documentId),
    triggerReindex: (scope: ReindexScope, documentId?: string | null) =>
      controller.triggerReindex(scope, documentId),
    removeDocument: (documentId: string) => controller.removeDocument(documentId),
    pollJob: (jobId: string) => controller.pollJob(jobId),
    stopPolling: () => controller.stopPolling(),
    clearMessages: () => controller.clearMessages(),
    dismissJob: () => controller.dismissJob(),
  }
}
