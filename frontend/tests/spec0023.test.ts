// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import RetrievalInspectorDrawer from '@/components/RetrievalInspectorDrawer.vue'
import AskView from '@/views/AskView.vue'
import DocumentsView from '@/views/DocumentsView.vue'
import {
  answerStanceLabel,
  askReducer,
  initialState,
  lexicalModeLabel,
  retrievalViaLabel,
  type AskState,
} from '@/services/reducer'
import {
  deleteDocument,
  documentTypeLabel,
  fetchDocumentJob,
  fetchDocuments,
  fetchIndexStatus,
  formatDocumentError,
  importDocument,
  isAllowedDocumentFile,
  isValidDocumentId,
  jobKindLabel,
  jobProgressPercent,
  jobStatusLabel,
  reindexDocuments,
  reparseDocument,
  sparseCoveragePercent,
  type DocumentItem,
  type DocumentJob,
  type DocumentListResponse,
  type IndexStatus,
} from '@/services/documents'
import { ApiError } from '@/services/api'

const VALID_DOC_ID = 'a'.repeat(64)
const OTHER_DOC_ID = 'b'.repeat(64)

const SAMPLE_INDEX_STATUS: IndexStatus = {
  embedding_mode: 'local',
  embedding_backend: 'bge_m3',
  embedding_model: 'BAAI/bge-m3',
  embedding_dim: 1024,
  db_embedding_dim: 1024,
  indexed_embedding_backend: 'bge_m3',
  indexed_embedding_model: 'BAAI/bge-m3',
  indexed_sparse_model: 'BAAI/bge-m3',
  lexical_mode: 'bge_m3_sparse',
  rerank_model: 'BAAI/bge-reranker-v2-m3',
  parser_version: 10,
  total_documents: 8,
  disclosure_documents: 5,
  total_chunks: 200,
  bm25_chunks: 200,
  sparse_chunks: 150,
  outdated_parser_docs: 1,
  index_consistent: true,
  inconsistency_reasons: [],
  active_reindex_job_id: null,
}

const SAMPLE_DOC: DocumentItem = {
  id: VALID_DOC_ID,
  filename: '2025_annual_report.pdf',
  company: '星辰科技',
  document_type: 'annual_report',
  report_year: 2025,
  filing_date: '2026-03-28',
  parser_version: 9,
  needs_reparse: true,
  parse_revision: 2,
  values_count: 142,
  pending_count: 4,
  chunks_count: 100,
  sparse_chunks_count: 80,
  external_text_review: false,
  external_vision: false,
  created_at: '2026-12-01T08:30:00Z',
}

const SAMPLE_DOC_LIST: DocumentListResponse = {
  total: 1,
  limit: 30,
  offset: 0,
  items: [SAMPLE_DOC],
}

describe('SPEC 0023 Contract v2.1 reducer 与标签映射', () => {
  it('提取 BGE-M3 检索元数据与 answer_stance，并在 re_retrieve / fallback 中保留字段', () => {
    let s = askReducer(initialState, { type: 'start', question: '解释毛利率波动原因' })

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'retrieve',
        latency_ms: 42,
        detail: {
          strategy: 'rrf_rerank',
          anchor: '星辰科技',
          vector_hits: 8,
          keyword_hits: 6,
          sparse_hits: 7,
          both_hits: 4,
          embedding_backend: 'bge_m3',
          embedding_model: 'BAAI/bge-m3',
          lexical_mode: 'bge_m3_sparse',
          rerank_model: 'BAAI/bge-reranker-v2-m3',
          items: [
            {
              citation_id: 'c1',
              source: 'report.pdf',
              section_path: 'MD&A',
              score: 0.0321,
              rerank_score: 0.8912,
              via: ['dense', 'sparse', 'rerank'],
              anchor_hit: true,
            },
          ],
        },
      },
    })

    expect(s.retrievalMeta?.embedding_backend).toBe('bge_m3')
    expect(s.retrievalMeta?.embedding_model).toBe('BAAI/bge-m3')
    expect(s.retrievalMeta?.lexical_mode).toBe('bge_m3_sparse')
    expect(s.retrievalMeta?.rerank_model).toBe('BAAI/bge-reranker-v2-m3')
    expect(s.retrievalMeta?.sparse_hits).toBe(7)
    expect(s.retrievalMeta?.items?.[0].rerank_score).toBe(0.8912)

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'disclosure_fallback_rag',
        latency_ms: 28,
        detail: {
          sparse_hits: 9,
          rerank_model: null,
        },
      },
    })
    expect(s.retrievalMeta?.embedding_model).toBe('BAAI/bge-m3')
    expect(s.retrievalMeta?.sparse_hits).toBe(9)
    expect(s.retrievalMeta?.rerank_model).toBeNull()

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'review_answer',
        latency_ms: 120,
        detail: {
          coverage: 'none',
          revised: false,
          verdict_count: 1,
          supported_count: 0,
          issue_count: 1,
          review_incomplete: false,
          answer_stance: 'declined_missing_evidence',
        },
      },
    })
    expect(s.reviewMeta?.answer_stance).toBe('declined_missing_evidence')
  })

  it('向后兼容 v2.0 载荷：缺少新字段时不注入 answer_stance 或 v2.1 字段', () => {
    let s = askReducer(initialState, { type: 'start', question: '旧版载荷测试' })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'retrieve',
        detail: { strategy: 'rrf', vector_hits: 2, keyword_hits: 3, both_hits: 1 },
      },
    })
    expect('lexical_mode' in (s.retrievalMeta ?? {})).toBe(false)
    expect('sparse_hits' in (s.retrievalMeta ?? {})).toBe(false)
    expect('embedding_model' in (s.retrievalMeta ?? {})).toBe(false)

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'review_answer',
        detail: { coverage: 'full', revised: false, verdict_count: 1, supported_count: 1, issue_count: 0, review_incomplete: false },
      },
    })
    expect('answer_stance' in (s.reviewMeta ?? {})).toBe(false)
  })

  it('纯格式化函数正确映射词法模式、作答立场与召回路径', () => {
    expect(lexicalModeLabel('bge_m3_sparse')).toBe('BGE-M3 Sparse')
    expect(lexicalModeLabel('bm25')).toBe('BM25 词法')
    expect(lexicalModeLabel('custom_lex')).toBe('custom_lex')
    expect(lexicalModeLabel(undefined)).toBe('未知')

    expect(answerStanceLabel('answered')).toBe('已作答')
    expect(answerStanceLabel('declined_missing_evidence')).toBe('证据不足拒答')
    expect(answerStanceLabel('other')).toBe('other')
    expect(answerStanceLabel(undefined)).toBe('未知')

    expect(retrievalViaLabel('sparse')).toBe('BGE-M3 Sparse')
    expect(retrievalViaLabel('dense')).toBe('Dense 向量')
    expect(retrievalViaLabel('rerank')).toBe('M3 重排')
    expect(retrievalViaLabel('bm25')).toBe('BM25')
    expect(retrievalViaLabel('vector')).toBe('向量')
  })
})

describe('SPEC 0023 RetrievalInspectorDrawer 展示对齐', () => {
  it('bge_m3_sparse 模式显示 Sparse 命中、模型芯片、精排分与拒答立场徽标', () => {
    const state: AskState = {
      ...initialState,
      phase: 'refused',
      route: 'retrieve',
      retrievalMeta: {
        strategy: 'rrf_rerank',
        anchor: '星辰科技',
        vector_hits: 10,
        keyword_hits: 6,
        sparse_hits: 9,
        both_hits: 5,
        embedding_backend: 'bge_m3',
        embedding_model: 'BAAI/bge-m3',
        lexical_mode: 'bge_m3_sparse',
        rerank_model: 'BAAI/bge-reranker-v2-m3',
        items: [
          {
            citation_id: 'c1',
            source: '2025_annual_report.pdf',
            section_path: 'Notes',
            score: 0.0315,
            rerank_score: 0.9421,
            via: ['dense', 'sparse', 'rerank'],
            anchor_hit: true,
          },
        ],
      },
      reviewMeta: {
        coverage: 'none',
        revised: false,
        verdict_count: 1,
        supported_count: 0,
        issue_count: 1,
        answer_stance: 'declined_missing_evidence',
      },
    }

    const w = mount(RetrievalInspectorDrawer, { props: { open: true, state } })
    expect(w.text()).toContain('BGE-M3 Sparse')
    expect(w.text()).toContain('向量：BAAI/bge-m3')
    expect(w.text()).toContain('重排：BAAI/bge-reranker-v2-m3')
    expect(w.text()).toContain('Sparse 命中')
    expect(w.text()).not.toContain('BM25 命中')
    expect(w.find('.hit-counts').text()).toContain('9')
    expect(w.find('.via-tag.sparse').text()).toBe('BGE-M3 Sparse')
    expect(w.find('.via-tag.rerank').text()).toBe('M3 重排')
    expect(w.find('.rerank-score').text()).toContain('0.9421')
    expect(w.find('.stance-chip.declined').text()).toBe('证据不足拒答')
    expect(w.find('.stance-text.declined').text()).toBe('证据不足拒答')
  })

  it('bm25 / v2.0 载荷保留 BM25 命中且不显示精排分与立场徽标', () => {
    const state: AskState = {
      ...initialState,
      phase: 'done',
      route: 'retrieve',
      retrievalMeta: {
        strategy: 'rrf',
        anchor: null,
        vector_hits: 3,
        keyword_hits: 4,
        both_hits: 1,
        items: [
          {
            citation_id: 'c1',
            source: 'old.pdf',
            section_path: '摘要',
            score: 0.77,
            via: ['vector', 'keyword'],
            anchor_hit: false,
          },
        ],
      },
      reviewMeta: {
        coverage: 'complete',
        revised: false,
        verdict_count: 1,
        supported_count: 1,
        issue_count: 0,
      },
    }

    const w = mount(RetrievalInspectorDrawer, { props: { open: true, state } })
    expect(w.text()).toContain('BM25 命中')
    expect(w.text()).not.toContain('Sparse 命中')
    expect(w.find('.rerank-score').exists()).toBe(false)
    expect(w.find('.stance-chip').exists()).toBe(false)
  })

  it('answer_stance=answered 时使用 ok 色调展示已作答徽标', () => {
    const state: AskState = {
      ...initialState,
      phase: 'done',
      reviewMeta: {
        coverage: 'complete',
        revised: false,
        verdict_count: 1,
        supported_count: 1,
        issue_count: 0,
        answer_stance: 'answered',
      },
    }

    const w = mount(RetrievalInspectorDrawer, { props: { open: true, state } })
    expect(w.find('.stance-chip.ok').text()).toBe('已作答')
    expect(w.find('.stance-text.ok').text()).toBe('已作答')
  })
})

describe('SPEC 0023 services/documents.ts 纯函数与 API 客户端', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('纯格式化与校验函数边界正确', () => {
    expect(isValidDocumentId(VALID_DOC_ID)).toBe(true)
    expect(isValidDocumentId('abc123')).toBe(false)
    expect(isValidDocumentId('G'.repeat(64))).toBe(false)

    expect(isAllowedDocumentFile('annual.PDF')).toBe(true)
    expect(isAllowedDocumentFile('table.xlsx')).toBe(true)
    expect(isAllowedDocumentFile('malware.exe')).toBe(false)

    expect(documentTypeLabel('annual_report')).toBe('年报')
    expect(documentTypeLabel('custom_type')).toBe('custom_type')
    expect(jobStatusLabel('running')).toBe('执行中')
    expect(jobKindLabel('reindex_sparse')).toBe('Sparse 补建')

    expect(sparseCoveragePercent(150, 200)).toBe(75)
    expect(sparseCoveragePercent(10, 0)).toBe(0)
    expect(jobProgressPercent({ processed: 3, total: 10 })).toBe(30)
    expect(jobProgressPercent(null)).toBe(0)

    expect(formatDocumentError(new ApiError(409, JSON.stringify({ detail: '重建任务冲突' })))).toBe(
      '重建任务冲突',
    )
    expect(formatDocumentError(new ApiError(409, ''))).toContain('已有索引重建任务正在运行')
    expect(formatDocumentError(new ApiError(503, 'db down'))).toContain('db down')
  })

  it('API 客户端正确携带 X-API-Key、multipart 载荷与处理 409/DELETE/轮询', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Partial<Response>> => {
      const url = String(input)
      if (url.endsWith('/api/documents/index-status')) {
        return { ok: true, status: 200, json: async () => SAMPLE_INDEX_STATUS }
      }
      if (url.includes('/api/documents?')) {
        return { ok: true, status: 200, json: async () => SAMPLE_DOC_LIST }
      }
      if (url.endsWith('/api/documents/import')) {
        return { ok: true, status: 202, json: async () => ({ job_id: 'job-imp-1', kind: 'import', status: 'queued' }) }
      }
      if (url.endsWith(`/api/documents/${VALID_DOC_ID}/reparse`)) {
        return { ok: true, status: 202, json: async () => ({ job_id: 'job-rep-1', kind: 'reparse', status: 'queued', document_id: VALID_DOC_ID }) }
      }
      if (url.endsWith('/api/documents/reindex')) {
        return {
          ok: false,
          status: 409,
          statusText: 'Conflict',
          text: async () => JSON.stringify({ detail: '已有重建任务运行中' }),
        }
      }
      if (url.endsWith(`/api/documents/${VALID_DOC_ID}`) && init?.method === 'DELETE') {
        return { ok: true, status: 200, json: async () => ({ deleted: true, document_id: VALID_DOC_ID }) }
      }
      if (url.endsWith('/api/documents/jobs/job-imp-1')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            job_id: 'job-imp-1',
            kind: 'import',
            status: 'done',
            progress: { processed: 10, total: 10 },
            created_at: '2026-12-21T10:00:00Z',
            updated_at: '2026-12-21T10:00:10Z',
          }),
        }
      }
      return { ok: false, status: 404, text: async () => 'not found' }
    })
    vi.stubGlobal('fetch', fetchMock)

    const status = await fetchIndexStatus()
    expect(status.embedding_model).toBe('BAAI/bge-m3')

    await fetchDocuments({ limit: 10, offset: 20, q: '星辰' })
    const listCall = fetchMock.mock.calls.find((c) => String(c[0]).includes('/api/documents?'))!
    expect(String(listCall[0])).toContain('limit=10&offset=20&q=%E6%98%9F%E8%BE%B0')
    expect((listCall[1]?.headers as Record<string, string>)['X-API-Key']).toBeTruthy()

    // 不允许的扩展名在 fetch 之前即拦截
    await expect(
      importDocument({ file: new File(['x'], 'bad.exe') }),
    ).rejects.toThrow('不支持的文件类型')

    const accepted = await importDocument({
      file: new File(['%PDF-1.4'], 'demo.pdf', { type: 'application/pdf' }),
      company: '星辰科技',
      report_year: 2025,
    })
    expect(accepted.job_id).toBe('job-imp-1')
    const importCall = fetchMock.mock.calls.find((c) => String(c[0]).endsWith('/api/documents/import'))!
    const form = importCall[1]?.body as FormData
    expect(form).toBeInstanceOf(FormData)
    expect(form.get('external_text_review')).toBe('false')
    expect(form.get('company')).toBe('星辰科技')
    expect(form.get('report_year')).toBe('2025')
    // 不手动设置 Content-Type，交由浏览器带 boundary
    expect((importCall[1]?.headers as Record<string, string>)['Content-Type']).toBeUndefined()

    const rep = await reparseDocument(VALID_DOC_ID)
    expect(rep.kind).toBe('reparse')
    await expect(reparseDocument('bad')).rejects.toThrow('无效的原件标识')

    await expect(reindexDocuments({ scope: 'all' })).rejects.toMatchObject({ status: 409 })

    const del = await deleteDocument(VALID_DOC_ID)
    expect(del.deleted).toBe(true)
    await expect(deleteDocument('bad')).rejects.toThrow('无效的原件标识')

    const job = await fetchDocumentJob('job-imp-1')
    expect(job.status).toBe('done')
  })
})

describe('SPEC 0023 AskView 路由 query 原件限定', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('有效 ?document_id= 自动限定原件并随 /ask 发送，点击清除限定后恢复全局检索', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: AskView }],
    })
    await router.push(`/?document_id=${VALID_DOC_ID}&company=星辰科技&filename=annual.pdf`)
    await router.isReady()

    const encoder = new TextEncoder()
    const askBodies: Array<Record<string, unknown>> = []
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input)
        if (url.includes('/health')) return { ok: true }
        if (url.includes('/ask')) {
          askBodies.push(JSON.parse(String(init?.body ?? '{}')))
          return {
            ok: true,
            body: new ReadableStream({
              start(ctrl) {
                ctrl.enqueue(
                  encoder.encode(
                    'data: ' +
                      JSON.stringify({ event: 'answer', answer: 'ok', citations: [], total_ms: 10 }) +
                      '\n\n',
                  ),
                )
                ctrl.close()
              },
            }),
          }
        }
        return { ok: false, status: 404 }
      }),
    )

    const w = mount(AskView, { global: { plugins: [router] } })
    await vi.waitFor(() => expect(w.find('.pinned-banner').exists()).toBe(true))
    expect(w.find('.pinned-banner').text()).toContain('星辰科技 · annual.pdf')

    await w.find('textarea').setValue('营收是多少？')
    await w.find('form').trigger('submit')
    await vi.waitFor(() => expect(askBodies).toHaveLength(1))
    expect(askBodies[0].document_id).toBe(VALID_DOC_ID)
    await vi.waitFor(() =>
      expect(w.find('button.pinned-clear-btn').attributes('disabled')).toBeUndefined(),
    )

    await w.find('button.pinned-clear-btn').trigger('click')
    await vi.waitFor(() => {
      expect(w.find('.pinned-banner').exists()).toBe(false)
      expect(router.currentRoute.value.query.document_id).toBeUndefined()
    })

    await w.find('textarea').setValue('全局提问')
    await w.find('form').trigger('submit')
    await vi.waitFor(() => expect(askBodies).toHaveLength(2))
    expect(askBodies[1].document_id).toBeUndefined()
    w.unmount()
  })

  it('非法 document_id 不显示限定横幅', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: AskView }],
    })
    await router.push('/?document_id=not-a-sha256')
    await router.isReady()

    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true })))
    const w = mount(AskView, { global: { plugins: [router] } })
    expect(w.find('.pinned-banner').exists()).toBe(false)
    w.unmount()
  })
})

describe('SPEC 0023 DocumentsView 文档与索引管理页', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('渲染 KPI、不一致告警、默认未勾选授权、列表跳转链接与 409 冲突提示', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/documents', component: DocumentsView },
      ],
    })
    await router.push('/documents')
    await router.isReady()

    const inconsistentStatus: IndexStatus = {
      ...SAMPLE_INDEX_STATUS,
      index_consistent: false,
      inconsistency_reasons: ['配置维度 1024 与库内向量维度 512 不一致'],
    }
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit): Promise<Partial<Response>> => {
      const url = String(input)
      if (url.endsWith('/api/documents/index-status')) {
        return { ok: true, status: 200, json: async () => inconsistentStatus }
      }
      if (url.includes('/api/documents?')) {
        return { ok: true, status: 200, json: async () => SAMPLE_DOC_LIST }
      }
      if (url.endsWith('/api/documents/reindex')) {
        return {
          ok: false,
          status: 409,
          text: async () => JSON.stringify({ detail: '已有重建任务运行中' }),
        }
      }
      if (url.endsWith(`/api/documents/${VALID_DOC_ID}`) && init?.method === 'DELETE') {
        return { ok: true, status: 200, json: async () => ({ deleted: true, document_id: VALID_DOC_ID }) }
      }
      if (url.endsWith(`/api/documents/${OTHER_DOC_ID}/reparse`)) {
        return { ok: true, status: 202, json: async () => ({ job_id: 'j-1', kind: 'reparse', status: 'queued' }) }
      }
      return { ok: false, status: 404, text: async () => 'not found' }
    })
    vi.stubGlobal('fetch', fetchMock)

    const w = mount(DocumentsView, { global: { plugins: [router] } })
    await vi.waitFor(() => expect(w.text()).toContain('BAAI/bge-m3'))

    // 不一致告警可见
    expect(w.text()).toContain('索引配置与库内快照不一致')
    expect(w.text()).toContain('配置维度 1024 与库内向量维度 512 不一致')
    expect(w.text()).toContain('待重解析 1 份')
    expect(w.text()).toContain('星辰科技')
    expect(w.text()).toContain('2025_annual_report.pdf')
    expect(w.text()).toContain('待重解析')
    expect(w.text()).toContain('80%')

    // Fail-Closed：外部文本审阅授权默认未勾选
    const checkboxes = w.findAll('input[type="checkbox"]')
    expect((checkboxes[0].element as HTMLInputElement).checked).toBe(false)

    // 针对提问链接带 document_id / company / filename
    const askLink = w.find('a.ask-link')
    expect(askLink.attributes('href')).toContain(`document_id=${VALID_DOC_ID}`)

    // 触发补建 Sparse 遇到 409 显示友好提示
    const sparseBtn = w.findAll('button').find((b) => b.text().includes('补建 Sparse 索引'))!
    await sparseBtn.trigger('click')
    await vi.waitFor(() => expect(w.text()).toContain('已有重建任务运行中'))

    // 删除二次确认：取消时不发 DELETE，确认时发 DELETE
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValueOnce(false)
    await w.find('button.danger-btn').trigger('click')
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls.some((c) => c[1]?.method === 'DELETE')).toBe(false)

    confirmSpy.mockReturnValueOnce(true)
    await w.find('button.danger-btn').trigger('click')
    await vi.waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => c[1]?.method === 'DELETE')).toBe(true),
    )
    w.unmount()
  })

  it('触发重解析后轮询任务至 done 并刷新列表', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/documents', component: DocumentsView },
      ],
    })
    await router.push('/documents')
    await router.isReady()

    let listCalls = 0
    const runningJob: DocumentJob = {
      job_id: 'job-rep-99',
      kind: 'reparse',
      status: 'done',
      document_id: VALID_DOC_ID,
      progress: { processed: 5, total: 5 },
      created_at: '2026-12-21T10:00:00Z',
      updated_at: '2026-12-21T10:00:05Z',
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/api/documents/index-status')) {
          return { ok: true, status: 200, json: async () => SAMPLE_INDEX_STATUS }
        }
        if (url.includes('/api/documents?')) {
          listCalls += 1
          return { ok: true, status: 200, json: async () => SAMPLE_DOC_LIST }
        }
        if (url.endsWith(`/api/documents/${VALID_DOC_ID}/reparse`)) {
          return { ok: true, status: 202, json: async () => ({ job_id: 'job-rep-99', kind: 'reparse', status: 'queued', document_id: VALID_DOC_ID }) }
        }
        if (url.endsWith('/api/documents/jobs/job-rep-99')) {
          return { ok: true, status: 200, json: async () => runningJob }
        }
        return { ok: false, status: 404, text: async () => 'not found' }
      }),
    )

    const w = mount(DocumentsView, { global: { plugins: [router] } })
    await vi.waitFor(() => expect(w.text()).toContain('2025_annual_report.pdf'))
    const initialListCalls = listCalls

    const reparseBtn = w.findAll('button').find((b) => b.text() === '重解析')!
    await reparseBtn.trigger('click')
    await vi.waitFor(() => expect(w.text()).toContain('重解析任务已完成'))
    expect(w.text()).toContain('5 / 5（100%）')
    expect(listCalls).toBeGreaterThan(initialListCalls)
    expect(w.find('input[type="number"]').attributes('max')).toBe('2099')
    w.unmount()
  })

  it('直连 /?document_id= 未带文件名时自动反查原件文件名并展示', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: AskView }],
    })
    await router.push(`/?document_id=${VALID_DOC_ID}`)
    await router.isReady()

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/health')) return { ok: true }
        if (url.includes('/api/documents?')) {
          return { ok: true, status: 200, json: async () => SAMPLE_DOC_LIST }
        }
        return { ok: false, status: 404 }
      }),
    )

    const w = mount(AskView, { global: { plugins: [router] } })
    await vi.waitFor(() =>
      expect(w.find('.pinned-banner').text()).toContain('星辰科技 · 2025_annual_report.pdf'),
    )
    w.unmount()
  })
})
