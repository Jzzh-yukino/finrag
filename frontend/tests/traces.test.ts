// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import TracesView from '@/views/TracesView.vue'
import type { TraceListResponse, TraceSummary } from '@/services/traces'

const SAMPLE_SUMMARY: TraceSummary = {
  window_hours: 168,
  total_requests: 24,
  done_count: 19,
  refused_count: 4,
  error_count: 1,
  refusal_rate: 4 / 24,
  review_revised_count: 3,
  review_revised_rate: 3 / 24,
  avg_ms: 420.5,
  p50_ms: 350,
  p95_ms: 1400,
  total_prompt_tokens: 18500,
  total_completion_tokens: 2400,
  total_tokens: 20900,
  by_route: [
    { route: 'retrieve', count: 15, avg_ms: 480, p95_ms: 1500 },
    { route: 'disclosure', count: 9, avg_ms: 310, p95_ms: 920 },
  ],
  refusal_reasons: [
    { reason: 'year_not_in_evidence', count: 3 },
    { reason: 'retrieval_empty', count: 1 },
  ],
}

const SAMPLE_LIST: TraceListResponse = {
  total: 3,
  items: [
    {
      id: 101,
      request_id: 'req-101',
      session_id: 's-1',
      endpoint: '/ask',
      question: '宁德时代 2025 年毛利率是多少？',
      route: 'disclosure',
      status: 'done',
      refusal_reason: '',
      answer_preview: '',
      total_ms: 312,
      prompt_tokens: 0,
      completion_tokens: 0,
      total_tokens: 0,
      llm_calls: 1,
      review_revised: true,
      context_truncated: true,
      citation_count: 2,
      node_spans: [
        { node: 'understand_query', latency_ms: 12 },
        { node: 'retrieve', latency_ms: 88 },
        { node: 'generate', latency_ms: 162 },
        { node: 'review_answer', latency_ms: 50 },
      ],
      created_at: '2026-12-14T12:00:00Z',
    },
    {
      id: 102,
      request_id: 'req-102',
      session_id: 's-1',
      endpoint: '/ask',
      question: '某公司 2030 年净利润预测',
      route: 'retrieve',
      status: 'insufficient',
      refusal_reason: 'future_not_in_evidence',
      answer_preview: '',
      total_ms: 180,
      prompt_tokens: 900,
      completion_tokens: 100,
      total_tokens: 1000,
      llm_calls: 1,
      review_revised: false,
      context_truncated: false,
      citation_count: 0,
      node_spans: [{ node: 'understand_query', latency_ms: 10 }, { node: 'retrieve', latency_ms: 170 }],
      created_at: '2026-12-14T11:30:00Z',
    },
    {
      id: 103,
      request_id: 'req-103',
      session_id: 's-1',
      endpoint: '/ask',
      question: '超时查询示例',
      route: 'aggregate',
      status: 'timeout',
      refusal_reason: '',
      answer_preview: '',
      total_ms: 30000,
      prompt_tokens: 0,
      completion_tokens: 0,
      total_tokens: 0,
      llm_calls: 1,
      review_revised: false,
      context_truncated: false,
      citation_count: 0,
      node_spans: [{ node: 'understand_query', latency_ms: 12 }, { node: 'aggregate', latency_ms: 29988 }],
      created_at: '2026-12-14T11:00:00Z',
    },
  ],
}

describe('TracesView 运行遥测页', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('加载并渲染 KPI、路由分布、拒答原因，支持时间窗口、筛选与展开节点瀑布流', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      const url = String(input)
      if (url.includes('/api/traces/summary')) {
        return { ok: true, status: 200, json: async () => SAMPLE_SUMMARY }
      }
      if (url.includes('/api/traces')) {
        return { ok: true, status: 200, json: async () => SAMPLE_LIST }
      }
      return { ok: false, status: 404, text: async () => 'not found' }
    })
    vi.stubGlobal('fetch', fetchMock)

    const w = mount(TracesView)

    await vi.waitFor(() => expect(w.text()).toContain('20,900'))
    // 验证鉴权头 X-API-Key
    const firstOpts = fetchMock.mock.calls[0][1] as RequestInit
    expect((firstOpts.headers as Record<string, string>)['X-API-Key']).toBeTruthy()

    // KPI 与分布卡片（含成功率与校验修订率）
    expect(w.text()).toContain('24')
    expect(w.text()).toContain('成功率')
    expect(w.text()).toContain('79.2%')
    expect(w.text()).toContain('350ms / 1.4s')
    expect(w.text()).toContain('16.7%')
    expect(w.text()).toContain('校验修订率')
    expect(w.text()).toContain('12.5%')
    expect(w.text()).toContain('混合检索')
    expect(w.text()).toContain('财报查数')
    expect(w.text()).toContain('证据缺少年份匹配')

    // 列表行展示及展开瀑布流
    expect(w.text()).toContain('宁德时代 2025 年毛利率是多少？')
    expect(w.text()).toContain('已修订')
    expect(w.text()).toContain('上下文裁剪')

    const rows = w.findAll('button.trace-row-btn')
    expect(rows).toHaveLength(3)
    await rows[0].trigger('click')
    expect(w.find('.wf-panel').exists()).toBe(true)
    expect(w.text()).toContain('节点耗时瀑布流')
    expect(w.text()).toContain('带引用生成')
    expect(w.text()).toContain('涉及已导入财报原件，答案正文已按合规边界脱敏留空')

    // 展开 insufficient 拒答行：展示拒答归因
    await rows[1].trigger('click')
    expect(w.text()).toContain('拒答归因：涉及未来/预测数据')

    // 展开 timeout 异常行：展示超时说明而非脱敏提示，且节点名称完整中文化
    await rows[2].trigger('click')
    expect(w.text()).toContain('异常说明：请求执行超时')
    expect(w.text()).toContain('行业聚合')

    // 切换时间窗口到 24 小时
    const btn24 = w.findAll('.win-btn').find((b) => b.text() === '近 24 小时')
    await btn24!.trigger('click')
    await vi.waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => String(c[0]).includes('window_hours=24'))).toBe(true),
    )

    // 切换筛选条件（校验 status=insufficient 对齐后端正则）
    await w.find('select[aria-label="路由筛选"]').setValue('disclosure')
    await w.find('select[aria-label="状态筛选"]').setValue('insufficient')
    await vi.waitFor(() =>
      expect(
        fetchMock.mock.calls.some((c) =>
          String(c[0]).includes('route=disclosure&status=insufficient'),
        ),
      ).toBe(true),
    )
  })

  it('后端返回 503 时展示友好降级提示，并支持一键重试恢复', async () => {
    let fail = true
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (fail) {
        return { ok: false, status: 503, statusText: 'Service Unavailable', text: async () => 'db down' }
      }
      const url = String(input)
      if (url.includes('/api/traces/summary')) {
        return { ok: true, status: 200, json: async () => SAMPLE_SUMMARY }
      }
      return { ok: true, status: 200, json: async () => SAMPLE_LIST }
    })
    vi.stubGlobal('fetch', fetchMock)

    const w = mount(TracesView)
    await vi.waitFor(() => expect(w.find('[role="alert"]').exists()).toBe(true))
    expect(w.text()).toContain('503')

    fail = false
    await w.find('.retry-btn').trigger('click')
    await vi.waitFor(() => expect(w.text()).toContain('20,900'))
    expect(w.find('[role="alert"]').exists()).toBe(false)
  })

  it('渲染 v2 P99、补检率、估算成本与归因分布，支持 planner/failure_class 筛选，且兼容旧版 summary', async () => {
    const v2Summary: TraceSummary = {
      ...SAMPLE_SUMMARY,
      p99_ms: 2150,
      re_retrieve_count: 3,
      re_retrieve_rate: 3 / 24,
      estimated_total_cost_usd: 0.42,
      estimated_avg_cost_usd: 0.0175,
      by_route: [
        ...SAMPLE_SUMMARY.by_route,
        { route: 'planner', count: 4, avg_ms: 680, p95_ms: 1900 },
      ],
      by_failure_class: [
        { failure_class: 'evidence_gap', count: 3 },
        { failure_class: 'generation_error', count: 1 },
      ],
      by_attribution: [{ attribution: 'recall_error', count: 2 }],
    }
    const v2List: TraceListResponse = {
      total: 1,
      items: [
        {
          ...SAMPLE_LIST.items[0],
          id: 201,
          route: 'planner',
          as_of_date: '2024-04-30',
          failure_class: 'evidence_gap',
          re_retrieved: true,
          estimated_cost_usd: 0.0185,
          node_spans: [
            { node: 'understand_query', latency_ms: 3 },
            { node: 'plan', latency_ms: 28 },
            { node: 're_retrieve', latency_ms: 42 },
          ],
        },
      ],
    }

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/api/traces/summary')) {
        return { ok: true, status: 200, json: async () => v2Summary }
      }
      return { ok: true, status: 200, json: async () => v2List }
    })
    vi.stubGlobal('fetch', fetchMock)

    const w = mount(TracesView)
    await vi.waitFor(() => expect(w.text()).toContain('$0.42'))

    expect(w.text()).toContain('P99 2.1s')
    expect(w.text()).toContain('补检触发率')
    expect(w.text()).toContain('12.5%')
    expect(w.text()).toContain('单次均值 $0.02')
    expect(w.text()).toContain('审核失败归因分布')
    expect(w.text()).toContain('证据缺口')
    expect(w.text()).toContain('召回缺失')
    expect(w.text()).toContain('复合规划')
    expect(w.text()).toContain('时点 2024-04-30')
    expect(w.text()).toContain('已补检')

    // 展开轨迹查看 v2 元数据与新节点名
    await w.find('button.trace-row-btn').trigger('click')
    expect(w.text()).toContain('查询理解')
    expect(w.text()).toContain('执行规划')
    expect(w.text()).toContain('缺口补检')
    expect(w.text()).toContain('估算成本 $0.02')

    // 选择 planner 路由与 failure_class 筛选
    await w.find('select[aria-label="路由筛选"]').setValue('planner')
    await w.find('select[aria-label="失败分类筛选"]').setValue('evidence_gap')
    await vi.waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          (c) =>
            String(c[0]).includes('route=planner') &&
            String(c[0]).includes('failure_class=evidence_gap'),
        ),
      ).toBe(true),
    )

    // 切换回旧版 v1 summary（缺新字段）时安全降级渲染
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/api/traces/summary')) {
          return { ok: true, status: 200, json: async () => SAMPLE_SUMMARY }
        }
        return { ok: true, status: 200, json: async () => SAMPLE_LIST }
      }),
    )
    await w.findAll('.win-btn').find((b) => b.text() === '全部')!.trigger('click')
    await vi.waitFor(() => expect(w.text()).toContain('旧版遥测未上报'))
    expect(w.text()).toContain('当前时间窗口内暂无审核失败归因记录')
  })
})
