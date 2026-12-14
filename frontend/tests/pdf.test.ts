// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import PdfPreviewDrawer, { type PdfDocLike } from '@/components/PdfPreviewDrawer.vue'
import {
  clearPdfCache,
  extractPdfHighlights,
  isPdfCitation,
  loadPdfBytes,
  mapBboxToOverlay,
} from '@/services/pdf'
import type { Citation } from '@/types/events'

const DOC_ID = 'a'.repeat(64)

function makePdfCitation(overrides: Partial<Citation> = {}): Citation {
  return {
    citation_id: 'c1',
    source: 'reports/宁德时代_2025年报.pdf',
    section_path: '财务报表附注',
    text: '营业收入 3,620 亿元',
    score: 0.91,
    document_id: DOC_ID,
    original_url: `/documents/${DOC_ID}/original`,
    location: {
      kind: 'pdf',
      page: 39,
      bbox: [100, 200, 300, 220],
      heading: { kind: 'pdf', page: 39, bbox: [80, 140, 260, 160] },
      headers: [
        { kind: 'pdf', page: 38, bbox: [50, 80, 420, 110] },
        { kind: 'pdf', page: 38, bbox: [50, 80, 420, 110] }, // duplicate should be deduped
      ],
    },
    ...overrides,
  }
}

describe('pdf service helpers', () => {
  afterEach(() => {
    clearPdfCache()
    vi.unstubAllGlobals()
  })

  it('isPdfCitation 校验 document_id、kind 与有效页码', () => {
    expect(isPdfCitation(makePdfCitation())).toBe(true)
    expect(isPdfCitation(makePdfCitation({ document_id: undefined }))).toBe(false)
    expect(isPdfCitation(makePdfCitation({ location: { kind: 'excel', sheet: 'S1', cell: 'A1' } }))).toBe(false)
    expect(isPdfCitation(makePdfCitation({ location: { kind: 'pdf', page: 0 } }))).toBe(false)
  })

  it('extractPdfHighlights 提取数值页、跨页表头、heading，并去重与忽略非法 bbox', () => {
    const cite = makePdfCitation({
      location: {
        kind: 'pdf',
        page: 39,
        bbox: [100, 200, 300, 220],
        heading: { kind: 'pdf', page: 39, bbox: [80, 140, 260, 160] },
        headers: [
          { kind: 'pdf', page: 38, bbox: [50, 80, 420, 110] },
          { kind: 'pdf', page: 38, bbox: [50, 80, 420, 110] },
          { kind: 'pdf', page: 38, bbox: [200, 80, 100, 110] }, // invalid x1 <= x0
          { kind: 'pdf', page: 39, bbox: [Number.NaN, 10, 50, 20] }, // invalid NaN
        ],
      },
    })
    const plan = extractPdfHighlights(cite)
    expect(plan).not.toBeNull()
    expect(plan!.primaryPage).toBe(39)
    expect(plan!.headerPages).toEqual([38, 39])
    expect(plan!.highlights).toHaveLength(3)
    expect(plan!.highlights.filter((h) => h.role === 'value')).toHaveLength(1)
    expect(plan!.highlights.filter((h) => h.role === 'header')).toHaveLength(2)
  })

  it('mapBboxToOverlay 按缩放转换坐标、裁剪边界并保证最小尺寸 6px', () => {
    const clipped = mapBboxToOverlay(
      { page: 1, bbox: [-20, 10, 100, 30], role: 'value', label: 'v' },
      600,
      800,
      1.5,
    )
    expect(clipped).toEqual({
      left: 0,
      top: 15,
      width: 150,
      height: 30,
      role: 'value',
      label: 'v',
    })

    const tiny = mapBboxToOverlay(
      { page: 1, bbox: [50, 60, 52, 61], role: 'header', label: 'h' },
      600,
      800,
      1,
    )
    expect(tiny?.width).toBe(6)
    expect(tiny?.height).toBe(6)

    const outOfBounds = mapBboxToOverlay(
      { page: 1, bbox: [650, 10, 700, 30], role: 'value', label: 'v' },
      600,
      800,
      1,
    )
    expect(outOfBounds).toBeNull()
  })

  it('loadPdfBytes 带 X-API-Key 拉取并维护上限 5 份的 LRU 缓存', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      arrayBuffer: async () => new Uint8Array([1, 2, 3]).buffer,
    }))
    vi.stubGlobal('fetch', fetchMock)

    const ids = ['0', '1', '2', '3', '4', '5'].map((ch) => ch.repeat(64))
    await loadPdfBytes(ids[0])
    await loadPdfBytes(ids[0]) // hit cache
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const headers = (fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].headers as Record<string, string>
    expect(headers['X-API-Key']).toBeTruthy()

    for (const id of ids.slice(1)) {
      await loadPdfBytes(id)
    }
    expect(fetchMock).toHaveBeenCalledTimes(6)

    // ids[1] was evicted when ids[5] arrived (ids[0] was touched? No, ids[0] was oldest after slice(1))
    await loadPdfBytes(ids[5])
    expect(fetchMock).toHaveBeenCalledTimes(6) // still cached
    await loadPdfBytes(ids[0])
    expect(fetchMock).toHaveBeenCalledTimes(7) // evicted so refetched
  })
})

describe('PdfPreviewDrawer 组件', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  function createStubDoc(numPages = 50): PdfDocLike {
    return {
      numPages,
      getPage: vi.fn(async () => ({
        getViewport: ({ scale }: { scale: number }) => ({
          width: 600 * scale,
          height: 800 * scale,
        }),
        render: () => ({ promise: Promise.resolve() }),
      })),
      destroy: vi.fn(),
    }
  }

  it('初始渲染数值页金色框，跨页表头支持一键切换到表头页浅蓝框', async () => {
    const doc = createStubDoc(50)
    const loadDocument = vi.fn(async () => doc)
    const w = mount(PdfPreviewDrawer, {
      props: { citation: makePdfCitation(), loadDocument },
    })

    await vi.waitFor(() => expect(w.findAll('.hl-value')).toHaveLength(1))
    expect(w.text()).toContain('第 39 / 50 页')
    expect(w.text()).toContain('数值页（第 39 页）')
    expect(w.text()).toContain('表头页（第 38 页）')
    expect(w.findAll('.hl-header')).toHaveLength(1) // heading on page 39

    const headerBtn = w.findAll('button.pill').find((b) => b.text().includes('表头页（第 38 页）'))
    expect(headerBtn).toBeDefined()
    await headerBtn!.trigger('click')

    await vi.waitFor(() => expect(w.text()).toContain('第 38 / 50 页'))
    expect(w.findAll('.hl-value')).toHaveLength(0)
    expect(w.findAll('.hl-header')).toHaveLength(1)
  })

  it('支持缩放与 ESC 关闭', async () => {
    const doc = createStubDoc(50)
    const w = mount(PdfPreviewDrawer, {
      props: { citation: makePdfCitation(), loadDocument: async () => doc },
    })

    await vi.waitFor(() => expect(w.find('.hl-value').exists()).toBe(true))
    expect(w.find('.zoom-val').text()).toBe('120%')

    await w.find('button[aria-label="放大"]').trigger('click')
    await vi.waitFor(() => {
      expect(w.find('.zoom-val').text()).toBe('140%')
      expect(w.find('button[aria-label="缩小"]').attributes('disabled')).toBeUndefined()
    })

    await w.find('button[aria-label="缩小"]').trigger('click')
    await vi.waitFor(() => expect(w.find('.zoom-val').text()).toBe('120%'))

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect(w.emitted('close')).toHaveLength(1)
  })

  it('加载失败展示错误与重试按钮，点击重试可恢复', async () => {
    const doc = createStubDoc(50)
    const loadDocument = vi
      .fn<(_id: string) => Promise<PdfDocLike>>()
      .mockRejectedValueOnce(new Error('网络超时'))
      .mockResolvedValueOnce(doc)

    const w = mount(PdfPreviewDrawer, {
      props: { citation: makePdfCitation(), loadDocument },
    })

    await vi.waitFor(() => expect(w.find('[role="alert"]').exists()).toBe(true))
    expect(w.text()).toContain('网络超时')
    const retryBtn = w.findAll('.state-box button').find((b) => b.text() === '重新加载')
    expect(retryBtn).toBeDefined()

    await retryBtn!.trigger('click')
    await vi.waitFor(() => expect(w.find('.hl-value').exists()).toBe(true))
    expect(w.find('[role="alert"]').exists()).toBe(false)
  })

  it('支持上一页/下一页翻页切换高亮，并在首页/末页正确禁用按钮', async () => {
    const doc = createStubDoc(40)
    const w = mount(PdfPreviewDrawer, {
      props: { citation: makePdfCitation(), loadDocument: async () => doc },
    })

    await vi.waitFor(() => expect(w.find('.hl-value').exists()).toBe(true))
    const prevBtn = () => w.findAll('.nav-group button').find((b) => b.text() === '上一页')!
    const nextBtn = () => w.findAll('.nav-group button').find((b) => b.text() === '下一页')!

    await vi.waitFor(() => {
      expect(w.text()).toContain('第 39 / 40 页')
      expect(prevBtn().attributes('disabled')).toBeUndefined()
      expect(nextBtn().attributes('disabled')).toBeUndefined()
    })
    expect(w.findAll('.hl-value')).toHaveLength(1)

    // 翻到末页（40/40）：加载完成后下一页应禁用、上一页可用
    await nextBtn().trigger('click')
    await vi.waitFor(() => {
      expect(w.text()).toContain('第 40 / 40 页')
      expect(prevBtn().attributes('disabled')).toBeUndefined()
    })
    expect(w.findAll('.hl-value')).toHaveLength(0)
    expect(nextBtn().attributes('disabled')).toBeDefined()

    // 上一页回到 39/40，再上一页到表头页 38/40
    await prevBtn().trigger('click')
    await vi.waitFor(() => {
      expect(w.text()).toContain('第 39 / 40 页')
      expect(prevBtn().attributes('disabled')).toBeUndefined()
    })
    expect(w.findAll('.hl-value')).toHaveLength(1)

    await prevBtn().trigger('click')
    await vi.waitFor(() => {
      expect(w.text()).toContain('第 38 / 40 页')
      expect(nextBtn().attributes('disabled')).toBeUndefined()
    })
    expect(w.findAll('.hl-header')).toHaveLength(1)

    // 首页（1/2）：上一页应禁用，下一页可用
    const firstPageDoc = createStubDoc(2)
    const wFirst = mount(PdfPreviewDrawer, {
      props: {
        citation: makePdfCitation({
          location: { kind: 'pdf', page: 1, bbox: [10, 20, 100, 40] },
        }),
        loadDocument: async () => firstPageDoc,
      },
    })
    const firstPrev = () => wFirst.findAll('.nav-group button').find((b) => b.text() === '上一页')!
    const firstNext = () => wFirst.findAll('.nav-group button').find((b) => b.text() === '下一页')!
    await vi.waitFor(() => {
      expect(wFirst.text()).toContain('第 1 / 2 页')
      expect(firstNext().attributes('disabled')).toBeUndefined()
    })
    expect(firstPrev().attributes('disabled')).toBeDefined()
  })
})
