// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import RetrievalInspectorDrawer from '@/components/RetrievalInspectorDrawer.vue'
import AskView from '@/views/AskView.vue'
import { askReducer, initialState } from '@/services/reducer'

describe('askReducer 检索透视元数据沉淀', () => {
  it('从 node / answer / refuse 事件沉淀 route、usage、retrievalMeta、contextMeta、reviewMeta', () => {
    let s = askReducer(initialState, { type: 'start', question: '宁德时代毛利率是多少？' })

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'understand_query',
        latency_ms: 14,
        detail: { route: 'retrieve', industry: '新能源', entities: ['宁德时代'], aggregate: false },
      },
    })
    expect(s.route).toBe('retrieve')

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'retrieve',
        latency_ms: 48,
        detail: {
          n: 2,
          strategy: 'rrf',
          anchor: '宁德时代',
          vector_hits: 5,
          keyword_hits: 4,
          both_hits: 2,
          items: [
            {
              citation_id: 'c1',
              source: '2025年报.pdf',
              section_path: '第三节',
              score: 0.9123,
              via: ['vector', 'keyword'],
              anchor_hit: true,
            },
          ],
        },
      },
    })
    expect(s.retrievalMeta?.strategy).toBe('rrf')
    expect(s.retrievalMeta?.anchor).toBe('宁德时代')
    expect(s.retrievalMeta?.vector_hits).toBe(5)
    expect(s.retrievalMeta?.keyword_hits).toBe(4)
    expect(s.retrievalMeta?.both_hits).toBe(2)
    expect(s.retrievalMeta?.items).toHaveLength(1)

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'generate',
        latency_ms: 320,
        detail: {
          answer_len: 120,
          context_chars: 12000,
          context_truncated: true,
          kept_chunks: 4,
          dropped_chunks: 2,
        },
      },
    })
    expect(s.contextMeta).toEqual({
      context_chars: 12000,
      context_truncated: true,
      kept_chunks: 4,
      dropped_chunks: 2,
    })

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'review_answer',
        latency_ms: 85,
        detail: {
          coverage: 'full',
          revised: true,
          verdict_count: 3,
          supported_count: 2,
          issue_count: 1,
          review_incomplete: false,
        },
      },
    })
    expect(s.reviewMeta).toEqual({
      coverage: 'full',
      revised: true,
      verdict_count: 3,
      supported_count: 2,
      issue_count: 1,
      review_incomplete: false,
    })

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'answer',
        answer: '毛利率为 24.4%。[c1]',
        citations: [],
        total_ms: 467,
        route: 'disclosure',
        usage: { prompt_tokens: 1800, completion_tokens: 220, total_tokens: 2020, llm_calls: 2 },
      },
    })
    expect(s.route).toBe('disclosure')
    expect(s.usage).toEqual({
      prompt_tokens: 1800,
      completion_tokens: 220,
      total_tokens: 2020,
      llm_calls: 2,
    })
    expect(s.timeline).toHaveLength(4)

    s = askReducer(s, { type: 'start', question: '新问题' })
    expect(s.route).toBeUndefined()
    expect(s.usage).toBeUndefined()
    expect(s.retrievalMeta).toBeUndefined()
    expect(s.contextMeta).toBeUndefined()
    expect(s.reviewMeta).toBeUndefined()
  })
})

describe('RetrievalInspectorDrawer 组件', () => {
  it('open=false 时不渲染抽屉', () => {
    const w = mount(RetrievalInspectorDrawer, {
      props: { open: false, state: initialState },
    })
    expect(w.find('.inspector-drawer').exists()).toBe(false)
  })

  it('渲染路由、Token、实体锚定、向量/BM25 命中、截断警示与审核摘要', async () => {
    let s = askReducer(initialState, { type: 'start', question: 'q' })
    s = askReducer(s, {
      type: 'event',
      ev: { event: 'node', node: 'understand_query', latency_ms: 12, detail: { route: 'retrieve' } },
    })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'retrieve',
        latency_ms: 45,
        detail: {
          n: 1,
          strategy: 'rrf',
          anchor: '宁德润能',
          vector_hits: 3,
          keyword_hits: 2,
          both_hits: 1,
          items: [
            {
              citation_id: 'c1',
              source: '宁德润能研报.pdf',
              section_path: '盈利能力',
              score: 0.885,
              via: ['vector', 'keyword'],
              anchor_hit: true,
            },
          ],
        },
      },
    })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'generate',
        latency_ms: 210,
        detail: { context_chars: 11980, context_truncated: true, kept_chunks: 3, dropped_chunks: 1 },
      },
    })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'review_answer',
        latency_ms: 70,
        detail: { coverage: 'partial', revised: true, verdict_count: 2, supported_count: 1, issue_count: 1 },
      },
    })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'answer',
        answer: 'ok',
        citations: [],
        total_ms: 337,
        route: 'retrieve',
        usage: { prompt_tokens: 1500, completion_tokens: 180, total_tokens: 1680, llm_calls: 2 },
      },
    })

    const w = mount(RetrievalInspectorDrawer, {
      props: { open: true, state: s },
    })

    expect(w.text()).toContain('混合检索')
    expect(w.text()).toContain('1,680 Token')
    expect(w.text()).toContain('Prompt 1,500')
    expect(w.text()).toContain('已触发保险丝裁剪')
    expect(w.text()).toContain('实体锚定：宁德润能')
    expect(w.text()).toContain('向量命中')
    expect(w.text()).toContain('BM25 命中')
    expect(w.text()).toContain('宁德润能研报.pdf')
    expect(w.find('.anchor-hit').text()).toBe('命中')
    expect(w.text()).toContain('答案校验')
    expect(w.text()).toContain('已触发修订')
    expect(w.text()).toContain('部分覆盖')

    await w.find('button[aria-label="关闭检索透视"]').trigger('click')
    expect(w.emitted('close')).toHaveLength(1)
  })

  it('Mock 模式 0 Token 时展示本地 Mock 提示，并正确映射 minmax / rrf_rerank 与 complete', () => {
    const state = {
      ...initialState,
      phase: 'done' as const,
      route: 'disclosure',
      totalMs: 42,
      usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, llm_calls: 1 },
      retrievalMeta: { strategy: 'minmax', anchor: null, vector_hits: 1, keyword_hits: 1, both_hits: 0 },
      reviewMeta: {
        coverage: 'complete',
        revised: false,
        verdict_count: 1,
        supported_count: 1,
        issue_count: 0,
        review_incomplete: true,
      },
      timeline: [{ node: 'understand_query', latency_ms: 20 }, { node: 'disclosure', latency_ms: 22 }],
    }
    const w = mount(RetrievalInspectorDrawer, {
      props: { open: true, state },
    })
    expect(w.text()).toContain('财报查数')
    expect(w.text()).toContain('本地 Mock / 0 Token')
    expect(w.text()).toContain('Min-Max 加权融合')
    expect(w.text()).toContain('完整覆盖')
    expect(w.text()).toContain('答案校验未完成')
  })

  it('渲染 Planner DAG 执行计划、检索约束与年份回退徽标、Reviewer 补检摘要', () => {
    const state = {
      ...initialState,
      phase: 'done' as const,
      route: 'planner',
      totalMs: 420,
      plan: {
        mode: 'planner',
        steps: [
          { step_id: 's1', op: 'sql_aggregate', description: '查询Top-3公司', status: 'done', latency_ms: 14 },
          { step_id: 's2', op: 'hybrid_retrieve', description: '并行检索增长归因', status: 'done', latency_ms: 62 },
        ],
      },
      retrievalMeta: {
        strategy: 'rrf_rerank',
        anchor: '公司A',
        vector_hits: 5,
        keyword_hits: 4,
        both_hits: 2,
        filters_applied: {
          companies: ['公司A', '公司B'],
          industries: ['新能源'],
          years: [2024],
          as_of_date: '2025-05-01',
        },
        fallback_level: 'relaxed_year',
        per_entity_counts: { 公司A: 3, 公司B: 3 },
      },
      reviewMeta: {
        coverage: 'partial',
        revised: false,
        verdict_count: 2,
        supported_count: 1,
        issue_count: 1,
        failure_class: 'evidence_gap' as const,
        re_retrieved: true,
        new_evidence_count: 2,
      },
    }

    const w = mount(RetrievalInspectorDrawer, {
      props: { open: true, state },
    })
    expect(w.text()).toContain('复合规划')
    expect(w.text()).toContain('执行计划（Planner DAG）')
    expect(w.text()).toContain('规范聚合')
    expect(w.text()).toContain('查询Top-3公司')
    expect(w.text()).toContain('时点约束 ≤ 2025-05-01')
    expect(w.text()).toContain('公司：公司A、公司B')
    expect(w.text()).toContain('已触发年份回退（放宽年度硬过滤）')
    expect(w.text()).toContain('公司A 3 条')
    expect(w.text()).toContain('已触发缺口补检（新增 2 条）')
    expect(w.text()).toContain('证据缺口')
  })
})

describe('AskView 检索透视入口', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('无 node 轨迹但进入终态（done）时仍显示「检索透视」按钮并可打开终态摘要', async () => {
    const encoder = new TextEncoder()
    const ssePayload =
      'data: ' +
      JSON.stringify({
        event: 'answer',
        answer: '测试回答',
        citations: [],
        total_ms: 88,
        route: 'disclosure',
        usage: { prompt_tokens: 120, completion_tokens: 30, total_tokens: 150, llm_calls: 1 },
      }) +
      '\n\n'

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/health')) return { ok: true }
        return {
          ok: true,
          body: new ReadableStream({
            start(controller) {
              controller.enqueue(encoder.encode(ssePayload))
              controller.close()
            },
          }),
        }
      }),
    )

    const w = mount(AskView)
    await vi.waitFor(() => expect(w.find('textarea').attributes('disabled')).toBeUndefined())

    await w.find('textarea').setValue('宁德时代 2025 年营收')
    await w.find('form').trigger('submit')

    await vi.waitFor(() => expect(w.find('button.inspector-btn').exists()).toBe(true))
    await w.find('button.inspector-btn').trigger('click')
    expect(w.find('.inspector-drawer').exists()).toBe(true)
    expect(w.text()).toContain('财报查数')
    expect(w.text()).toContain('150 Token')
    w.unmount()
  })
})
