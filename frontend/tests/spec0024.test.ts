// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import CitationsPanel from '@/components/CitationsPanel.vue'
import RetrievalInspectorDrawer from '@/components/RetrievalInspectorDrawer.vue'
import DocumentsView from '@/views/DocumentsView.vue'
import {
  accountingBasisLabel,
  formatMultiLocations,
  uncertaintyKindLabel,
} from '@/services/location'
import { askReducer, chunkKindLabel, initialState, type AskState } from '@/services/reducer'
import type { DocumentListResponse, IndexStatus } from '@/services/documents'
import type { Citation } from '@/types/events'

describe('SPEC 0024 纯格式化辅助函数', () => {
  it('accountingBasisLabel 映射法定/非准则口径，其余返回空串', () => {
    expect(accountingBasisLabel('non_gaap')).toBe('非准则口径 (Non-GAAP/IFRS)')
    expect(accountingBasisLabel('gaap')).toBe('法定准则口径')
    expect(accountingBasisLabel('unknown')).toBe('')
    expect(accountingBasisLabel('')).toBe('')
    expect(accountingBasisLabel(undefined)).toBe('')
  })

  it('uncertaintyKindLabel 映射 OCR 与解析不完整两类不确定性，其余返回空串', () => {
    expect(uncertaintyKindLabel('ocr_uncertain')).toBe('OCR 读数待核验')
    expect(uncertaintyKindLabel('parse_incomplete')).toBe('解析不完整（原文待复核）')
    expect(uncertaintyKindLabel('other')).toBe('')
    expect(uncertaintyKindLabel('')).toBe('')
    expect(uncertaintyKindLabel(undefined)).toBe('')
  })

  it('chunkKindLabel 映射证据轨块类型，其余返回空串', () => {
    expect(chunkKindLabel('raw_table')).toBe('原表 Markdown')
    expect(chunkKindLabel('table')).toBe('结构化值')
    expect(chunkKindLabel('text')).toBe('正文段落')
    expect(chunkKindLabel('other')).toBe('')
    expect(chunkKindLabel('')).toBe('')
    expect(chunkKindLabel(undefined)).toBe('')
  })

  it('formatMultiLocations 对 merged locations 去重并用 / 连接，缺失或空数组时回退 formatSourceLocation', () => {
    expect(formatMultiLocations(undefined)).toBe('')

    expect(
      formatMultiLocations({
        kind: 'pdf',
        page: 12,
        paragraph: 1,
        locations: [
          { kind: 'pdf', page: 12, paragraph: 1 },
          { kind: 'pdf', page: 12, paragraph: 2 },
          { kind: 'pdf', page: 12, paragraph: 1 },
          { kind: 'pdf', page: 13, paragraph: 1 },
        ],
      }),
    ).toBe('第 12 页 · 段落 1 / 第 12 页 · 段落 2 / 第 13 页 · 段落 1')

    expect(
      formatMultiLocations({
        kind: 'pdf',
        page: 8,
        table: 2,
        locations: [],
      }),
    ).toBe('第 8 页 · 第 2 张表')

    expect(
      formatMultiLocations({
        kind: 'pdf',
        page: 9,
        row: 3,
        column: 4,
      }),
    ).toBe('第 9 页 · 第 3 行、第 4 列')

    expect(
      formatMultiLocations({
        kind: 'pdf',
        page: 7,
        locations: [{ kind: 'unknown' }],
      }),
    ).toBe('第 7 页')
  })
})

describe('SPEC 0024 Contract v2.2 reducer 检索元数据提取', () => {
  it('提取 retrieve / disclosure_fallback_rag / re_retrieve 中的 raw_table_hits 与 item.kind', () => {
    let s = askReducer(initialState, { type: 'start', question: '核对原表数据' })

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'retrieve',
        detail: {
          strategy: 'rrf_rerank',
          vector_hits: 4,
          keyword_hits: 2,
          both_hits: 1,
          raw_table_hits: 2,
          items: [
            {
              citation_id: 'c1',
              source: 'filing.pdf',
              section_path: 'Balance Sheet',
              score: 0.91,
              via: ['dense', 'sparse'],
              anchor_hit: true,
              kind: 'raw_table',
            },
            {
              citation_id: 'c2',
              source: 'filing.pdf',
              section_path: 'Summary',
              score: 0.82,
              via: ['dense'],
              anchor_hit: false,
              kind: 'table',
            },
            {
              citation_id: 'c3',
              source: 'filing.pdf',
              section_path: 'MD&A',
              score: 0.75,
              via: ['sparse'],
              anchor_hit: false,
              kind: 'text',
            },
            {
              citation_id: 'c4',
              source: 'filing.pdf',
              section_path: 'Notes',
              score: 0.61,
              via: ['dense'],
              anchor_hit: false,
              kind: null as unknown as string,
            },
          ],
        },
      },
    })

    expect(s.retrievalMeta?.raw_table_hits).toBe(2)
    expect(s.retrievalMeta?.items?.map((it) => it.kind)).toEqual([
      'raw_table',
      'table',
      'text',
      undefined,
    ])
    expect('kind' in (s.retrievalMeta?.items?.[3] ?? {})).toBe(false)

    // disclosure_fallback_rag 仅携带 raw_table_hits 时合并更新并保留其他字段
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'disclosure_fallback_rag',
        detail: { raw_table_hits: 3 },
      },
    })
    expect(s.retrievalMeta?.strategy).toBe('rrf_rerank')
    expect(s.retrievalMeta?.raw_table_hits).toBe(3)

    // re_retrieve 更新 raw_table_hits 并保留 item.kind
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 're_retrieve',
        detail: {
          raw_table_hits: 1,
          items: [
            {
              citation_id: 'c9',
              source: 'filing.pdf',
              section_path: 'Cash Flow',
              score: 0.88,
              via: ['dense', 'rerank'],
              anchor_hit: true,
              kind: 'raw_table',
            },
          ],
        },
      },
    })
    expect(s.retrievalMeta?.raw_table_hits).toBe(1)
    expect(s.retrievalMeta?.items?.[0].kind).toBe('raw_table')
  })

  it('向后兼容旧版载荷：缺失 raw_table_hits 与 kind 时不注入新字段', () => {
    let s = askReducer(initialState, { type: 'start', question: '旧载荷回归' })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'retrieve',
        detail: {
          strategy: 'rrf',
          vector_hits: 2,
          keyword_hits: 1,
          both_hits: 1,
          items: [
            {
              citation_id: 'c1',
              source: 'legacy.pdf',
              section_path: '概览',
              score: 0.7,
              via: ['vector'],
              anchor_hit: false,
            },
          ],
        },
      },
    })
    expect('raw_table_hits' in (s.retrievalMeta ?? {})).toBe(false)
    expect('kind' in (s.retrievalMeta?.items?.[0] ?? {})).toBe(false)
  })
})

describe('SPEC 0024 CitationsPanel', () => {
  it('渲染 parent_metric、non_gaap 告警徽标、raw_table 轨道徽标、uncertainty_kind 与去重多位置', () => {
    const cite: Citation = {
      citation_id: 'c1',
      source: '2025_10K.html',
      section_path: 'Results of Operations',
      text: 'Adjusted EBITDA rose due to margin expansion.',
      score: 0.92,
      parent_metric: 'Earnings per share',
      accounting_basis: 'non_gaap',
      chunk_kind: 'raw_table',
      uncertainty_kind: 'parse_incomplete',
      location: {
        kind: 'pdf',
        page: 21,
        paragraph: 2,
        locations: [
          { kind: 'pdf', page: 21, paragraph: 2 },
          { kind: 'pdf', page: 21, paragraph: 3 },
          { kind: 'pdf', page: 21, paragraph: 2 },
        ],
      },
    }

    const w = mount(CitationsPanel, { props: { citations: [cite] } })
    expect(w.find('.gov-chip.parent-metric').text()).toBe('所属分组：Earnings per share')
    expect(w.find('.gov-chip.non-gaap').text()).toBe('非准则口径 (Non-GAAP/IFRS)')
    expect(w.find('.gov-chip.raw-table').text()).toBe('原表 Markdown')
    expect(w.find('.gov-chip.uncertainty').text()).toBe('解析不完整（原文待复核）')
    expect(w.find('.location').text()).toContain('第 21 页 · 段落 2 / 第 21 页 · 段落 3')
    expect(w.find('.location').text().match(/第 21 页 · 段落 2/g)).toHaveLength(1)
  })

  it('ocr_uncertain 使用 ocr_uncertain 告警样式，gaap 与非 raw_table 块不显示额外告警徽标', () => {
    const cite: Citation = {
      citation_id: 'c2',
      source: 'scan.pdf',
      section_path: 'Balance Sheet',
      text: '现金及等价物 [OCR待核验]',
      score: 0.85,
      accounting_basis: 'gaap',
      chunk_kind: 'table',
      uncertainty_kind: 'ocr_uncertain',
      location: { kind: 'pdf', page: 4 },
    }

    const w = mount(CitationsPanel, { props: { citations: [cite] } })
    expect(w.find('.gov-chip.non-gaap').exists()).toBe(false)
    expect(w.find('.gov-chip.raw-table').exists()).toBe(false)
    expect(w.find('.gov-chip.uncertainty.ocr_uncertain').text()).toBe('OCR 读数待核验')
    expect(w.find('.location').text()).toContain('第 4 页')
  })
})

describe('SPEC 0024 RetrievalInspectorDrawer', () => {
  it('raw_table_hits > 0 时显示原表块命中徽标并渲染每行 kind 标签', () => {
    const state: AskState = {
      ...initialState,
      phase: 'done',
      route: 'retrieve',
      retrievalMeta: {
        strategy: 'rrf_rerank',
        anchor: null,
        vector_hits: 5,
        keyword_hits: 3,
        both_hits: 2,
        raw_table_hits: 2,
        items: [
          {
            citation_id: 'c1',
            source: 'report.pdf',
            section_path: 'Income Statement',
            score: 0.94,
            via: ['dense', 'sparse'],
            anchor_hit: true,
            kind: 'raw_table',
          },
          {
            citation_id: 'c2',
            source: 'report.pdf',
            section_path: 'Summary',
            score: 0.81,
            via: ['dense'],
            anchor_hit: false,
            kind: 'table',
          },
          {
            citation_id: 'c3',
            source: 'report.pdf',
            section_path: 'MD&A',
            score: 0.72,
            via: ['sparse'],
            anchor_hit: false,
            kind: 'text',
          },
          {
            citation_id: 'c4',
            source: 'legacy.pdf',
            section_path: 'Notes',
            score: 0.55,
            via: ['vector'],
            anchor_hit: false,
          },
        ],
      },
    }

    const w = mount(RetrievalInspectorDrawer, { props: { open: true, state } })
    expect(w.find('.raw-table-chip').text()).toBe('原表块命中 2')
    const rows = w.findAll('.evidence-table tbody tr')
    expect(rows[0].find('.kind-tag.raw_table').text()).toBe('原表 Markdown')
    expect(rows[1].find('.kind-tag.table').text()).toBe('结构化值')
    expect(rows[2].find('.kind-tag.text').text()).toBe('正文段落')
    expect(rows[3].find('.kind-tag').exists()).toBe(false)
  })

  it('raw_table_hits 为 0 或缺失时不显示原表块命中徽标', () => {
    const state: AskState = {
      ...initialState,
      phase: 'done',
      route: 'retrieve',
      retrievalMeta: {
        strategy: 'rrf',
        anchor: null,
        vector_hits: 3,
        keyword_hits: 2,
        both_hits: 1,
        raw_table_hits: 0,
      },
    }
    const w = mount(RetrievalInspectorDrawer, { props: { open: true, state } })
    expect(w.find('.raw-table-chip').exists()).toBe(false)
    expect(w.text()).not.toContain('原表块命中')
  })
})

describe('SPEC 0024 DocumentsView Parser v11 动态展示', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('动态显示升级后的解析器 v11 与旧版 v10 文档的一键重解析提示', async () => {
    const docId = 'c'.repeat(64)
    const statusV11: IndexStatus = {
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
      parser_version: 11,
      total_documents: 3,
      disclosure_documents: 3,
      total_chunks: 120,
      bm25_chunks: 120,
      sparse_chunks: 120,
      outdated_parser_docs: 1,
      index_consistent: true,
      inconsistency_reasons: [],
      active_reindex_job_id: null,
    }
    const docsList: DocumentListResponse = {
      total: 1,
      limit: 30,
      offset: 0,
      items: [
        {
          id: docId,
          filename: 'legacy_v10.pdf',
          company: '示例公司',
          document_type: 'annual_report',
          report_year: 2025,
          filing_date: '2026-03-31',
          parser_version: 10,
          needs_reparse: true,
          parse_revision: 1,
          values_count: 88,
          pending_count: 2,
          chunks_count: 60,
          sparse_chunks_count: 60,
          external_text_review: true,
          external_vision: false,
          created_at: '2026-12-20T09:00:00Z',
        },
      ],
    }

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/', component: { template: '<div />' } },
        { path: '/documents', component: DocumentsView },
      ],
    })
    await router.push('/documents')
    await router.isReady()

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.endsWith('/api/documents/index-status')) {
          return { ok: true, status: 200, json: async () => statusV11 }
        }
        if (url.includes('/api/documents?')) {
          return { ok: true, status: 200, json: async () => docsList }
        }
        return { ok: false, status: 404, text: async () => 'not found' }
      }),
    )

    const w = mount(DocumentsView, { global: { plugins: [router] } })
    await vi.waitFor(() => expect(w.text()).toContain('解析器 v11'))
    expect(w.text()).toContain('待重解析 1 份')
    expect(w.find('.version-tag').text()).toBe('v10')
    expect(w.find('button.reparse-warn-btn').text()).toBe('重解析')
    w.unmount()
  })
})
