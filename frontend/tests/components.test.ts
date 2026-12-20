// @vitest-environment jsdom
// 组件测试：展示契约即产品行为——时间线补偿检索徽标、答案卡流光、Markdown 消毒、
// 金融元数据徽标、VerdictsPanel 溯源、AskForm 时点控件与 AskView 覆盖率/降级横幅。
import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import EventTimeline from '@/components/EventTimeline.vue'
import AnswerCard from '@/components/AnswerCard.vue'
import AskForm from '@/components/AskForm.vue'
import MarkdownBlock from '@/components/MarkdownBlock.vue'
import CitationsPanel from '@/components/CitationsPanel.vue'
import VerdictsPanel from '@/components/VerdictsPanel.vue'
import AskView from '@/views/AskView.vue'
import { useHealth } from '@/composables/useHealth'
import type { Citation, Verdict } from '@/types/events'

describe('EventTimeline', () => {
  it('空轨迹不渲染', () => {
    expect(mount(EventTimeline, { props: { entries: [] } }).find('.timeline').exists()).toBe(false)
  })

  it('节点中文名 + 延迟 + 合计', () => {
    const w = mount(EventTimeline, {
      props: { entries: [{ node: 'retrieve', latency_ms: 30 }, { node: 'verify', latency_ms: 12 }] },
    })
    expect(w.text()).toContain('混合检索')
    expect(w.text()).toContain('引用校验')
    expect(w.text()).toContain('30ms')
    expect(w.text()).toContain('合计 42ms')
  })

  it('retrieve 第二次出现打 ×2 补偿徽标', () => {
    const w = mount(EventTimeline, {
      props: {
        entries: [
          { node: 'retrieve', latency_ms: 30 },
          { node: 'retrieve', latency_ms: 28 },
        ],
      },
    })
    const retry = w.findAll('.tl-retry')
    expect(retry).toHaveLength(1)
    expect(retry[0].text()).toBe('×2')
  })
})

describe('AnswerCard', () => {
  const base = { content: '毛利率 32.5% [c1]', streaming: false, citationCount: 1, retryCount: 0 }

  it('非流式：无光标，显示耗时与引用数', () => {
    const w = mount(AnswerCard, { props: { ...base, totalMs: 90.5 } })
    expect(w.find('.stream-caret').exists()).toBe(false)
    expect(w.text()).toContain('90.5 ms')
    expect(w.text()).toContain('引用 × 1')
  })

  it('流式：显示"生成中"与打字光标', () => {
    const w = mount(AnswerCard, { props: { ...base, streaming: true } })
    expect(w.find('.stream-caret').exists()).toBe(true)
    expect(w.text()).toContain('生成中')
  })

  it('展示答案修订次数', () => {
    const w = mount(AnswerCard, { props: { ...base, retryCount: 1 } })
    expect(w.text()).toContain('答案修订 1 次')
  })
})

describe('MarkdownBlock（LLM 输出消毒）', () => {
  it('渲染 Markdown 加粗与表格', () => {
    const w = mount(MarkdownBlock, { props: { content: '**加粗**\n\n| a | b |\n|---|---|\n| 1 | 2 |' } })
    expect(w.find('strong').text()).toBe('加粗')
    expect(w.find('table').exists()).toBe(true)
  })

  it('剥掉 script 与 onerror（XSS 不执行）', () => {
    const w = mount(MarkdownBlock, {
      props: { content: '<img src=x onerror="window.__xss=1">' },
    })
    expect(w.html()).not.toContain('onerror')
    expect((window as unknown as { __xss?: number }).__xss).toBeUndefined()
  })

  it('将正文 [c1] 转为可点击 .cite-chip 并触发 selectCitation，且不破坏 code 内文本', async () => {
    const w = mount(MarkdownBlock, {
      props: { content: '毛利率为 32.5% [c1]，代码样例 `[c2]` 保持原样。' },
    })
    const chips = w.findAll('button.cite-chip')
    expect(chips).toHaveLength(1)
    expect(chips[0].text()).toBe('[c1]')
    expect(w.find('code').text()).toBe('[c2]')

    await chips[0].trigger('click')
    expect(w.emitted('selectCitation')).toEqual([['c1']])
  })

  it('嵌套标签（<a><code>x</code>[c1]</a>、链接内与 <pre><code>）不误替换，仅纯文本 [c3] 生效且保留 XSS 消毒', () => {
    const w = mount(MarkdownBlock, {
      props: {
        content: [
          '<a><code>x</code>[c1]</a>',
          '[链接 [c1]](https://example.com)',
          '',
          '<pre><code>[c2]</code></pre>',
          '',
          '外部结论 [c3]<img src=x onerror="window.__xss=1">',
        ].join('\n'),
      },
    })
    const chips = w.findAll('button.cite-chip')
    expect(chips).toHaveLength(1)
    expect(chips[0].text()).toBe('[c3]')
    expect(chips[0].attributes('data-cite')).toBe('c3')
    expect(w.find('a')?.text()).toContain('[c1]')
    expect(w.find('pre code').text()).toBe('[c2]')
    expect(w.html()).not.toContain('onerror')
    expect((window as unknown as { __xss?: number }).__xss).toBeUndefined()
  })
})

describe('CitationsPanel', () => {
  const cite: Citation = {
    citation_id: 'c1', source: '2025年报.pdf', section_path: '第三节',
    text: '毛利率 32.5%', score: 0.83,
  }

  it('空引用不渲染面板', () => {
    expect(mount(CitationsPanel, { props: { citations: [] } }).find('.citations').exists()).toBe(false)
  })

  it('显示跨页财务引用的数值页、表头页和原件入口，点击定位原页触发 openPdf', async () => {
    const financialCite = {
      ...cite,
      document_id: 'a'.repeat(64),
      original_url: '/documents/' + 'a'.repeat(64) + '/original',
      location: {
        kind: 'pdf', page: 39, bbox: [4, 5, 28, 39],
        headers: [{ kind: 'pdf', page: 38, bbox: [1, 2, 25, 34] }],
      },
    }
    const wrapper = mount(CitationsPanel, { props: { citations: [financialCite] } })
    expect(wrapper.text()).toContain('第 39 页')
    expect(wrapper.text()).toContain('第 38 页')
    const buttons = wrapper.findAll('button')
    expect(buttons[0].text()).toBe('下载原件')
    expect(buttons[1].text()).toBe('定位原页')

    await buttons[1].trigger('click')
    expect(wrapper.emitted('openPdf')).toEqual([[financialCite]])
  })

  it('渲染序号/来源/章节/分数与占比条', () => {
    const w = mount(CitationsPanel, { props: { citations: [cite, { ...cite, citation_id: 'c2', score: 0.4 }] } })
    expect(w.text()).toContain('2025年报.pdf')
    expect(w.text()).toContain('第三节')
    expect(w.text()).toContain('0.83')
    expect(w.text()).toContain('0.40')
    const bars = w.findAll('.score-bar')
    expect(bars).toHaveLength(2)
    // 最高分（0.83）= 100% 基准，0.4 ≈ 48%
    expect(bars[1].attributes('style')).toContain('48%')
  })

  it('渲染金融治理徽标（经重述/管理层预测/合并/披露日）且不改变原件按钮顺序', () => {
    const govCite: Citation = {
      ...cite,
      document_id: 'b'.repeat(64),
      company: '星辰科技',
      period: '2024年',
      scope: '合并',
      filing_date: '2025-03-28',
      is_restated: true,
      is_forecast: true,
      location: { kind: 'pdf', page: 12 },
    }
    const w = mount(CitationsPanel, { props: { citations: [govCite] } })
    expect(w.text()).toContain('星辰科技')
    expect(w.text()).toContain('2024年')
    expect(w.text()).toContain('合并')
    expect(w.text()).toContain('披露日 2025-03-28')
    expect(w.text()).toContain('经重述')
    expect(w.text()).toContain('管理层预测')
    const buttons = w.findAll('button')
    expect(buttons[0].text()).toBe('下载原件')
    expect(buttons[1].text()).toBe('定位原页')
  })
})

describe('AskForm 历史时点（PIT）控件', () => {
  it('选择与清空 as_of_date 并随 submit 透传', async () => {
    const w = mount(AskForm, { props: { disabled: false } })
    await w.find('textarea').setValue('星辰科技营收是多少？')
    const dateInput = w.find('input[type="date"]')
    await dateInput.setValue('2024-04-30')
    await w.find('form').trigger('submit')

    expect(w.emitted('submit')?.[0]).toEqual(['星辰科技营收是多少？', '2024-04-30'])

    await w.find('button.pit-clear').trigger('click')
    expect((dateInput.element as HTMLInputElement).value).toBe('')
    await w.find('form').trigger('submit')
    expect(w.emitted('submit')?.[1]).toEqual(['星辰科技营收是多少？', ''])
  })

  it('点击时点示例后再点击非时点示例时自动清空 as_of_date 并触发 update:asOfDate', async () => {
    const w = mount(AskForm, { props: { disabled: false } })
    const examples = w.findAll('button.example')
    const pitBtn = examples.find((b) => b.text().includes('时点'))!
    const planBtn = examples.find((b) => b.text().includes('规划'))!
    const dateInput = w.find('input[type="date"]')

    await pitBtn.trigger('click')
    expect((dateInput.element as HTMLInputElement).value).toBe('2024-04-30')

    await planBtn.trigger('click')
    expect((dateInput.element as HTMLInputElement).value).toBe('')
    expect(w.emitted('update:asOfDate')).toEqual([['2024-04-30'], ['']])
  })
})

describe('VerdictsPanel 事实级证据链', () => {
  it('拒答时未发布的原件引用不提供无效跳转', () => {
    const verdicts: Verdict[] = [{
      claim: '第 2 条未通过核验', citation_id: 'c2', supported: false, missing: ['证据不足'],
      evidence_locations: [{ kind: 'pdf', page: 3, citation_id: 'c2' }],
    }]
    const w = mount(VerdictsPanel, { props: { verdicts, availableIds: ['c1'] } })
    expect(w.find('button.cid-btn').attributes('disabled')).toBeDefined()
    expect(w.find('button.loc-chip').exists()).toBe(false)
    expect(w.text()).toContain('未发布')
  })
  it('渲染操作数、failure_class、reason，点击 [cN] 与操作数芯片触发 selectCitation', async () => {
    const verdicts: Verdict[] = [
      {
        claim_id: 'clm-1',
        claim: '2024年营收 120 亿元，同比增长 14.29%',
        citation_id: 'c1+c2',
        cited_ids: ['c1', 'c2'],
        supported: false,
        decision: 'contradicted',
        failure_class: 'evidence_gap',
        reason: '缺少2023年重述期确认',
        missing: ['2023年更正公告'],
        operands: [
          { label: '2024营收', value: '120', unit: '亿元', citation_id: 'c1' },
          { label: '2023重述', value: '105', unit: '亿元', citation_id: 'c2' },
        ],
      },
    ]
    const w = mount(VerdictsPanel, { props: { verdicts } })
    expect(w.text()).toContain('与证据矛盾')
    expect(w.text()).toContain('证据缺口')
    expect(w.text()).toContain('缺少2023年重述期确认')
    expect(w.text()).toContain('2024营收 120亿元')
    expect(w.text()).toContain('2023重述 105亿元')

    const citeButtons = w.findAll('button.cid-btn')
    expect(citeButtons.map((b) => b.text())).toEqual(['[c1]', '[c2]'])
    await citeButtons[0].trigger('click')
    await w.findAll('button.operand-chip')[1].trigger('click')
    expect(w.emitted('selectCitation')).toEqual([['c1'], ['c2']])
  })

  it('渲染 evidence_locations 溯源芯片，含 citation_id 时可点击跳转', async () => {
    const verdicts: Verdict[] = [
      {
        claim_id: 'clm-loc',
        claim: '星辰科技 2024 年营业收入 120 亿元',
        citation_id: 'c1',
        cited_ids: ['c1'],
        supported: true,
        decision: 'supported',
        missing: [],
        evidence_locations: [
          { kind: 'pdf', page: 62, bbox: [72, 180, 520, 198], citation_id: 'c1' },
          { kind: 'excel', sheet: '利润表', cell: 'B4' },
        ],
      },
    ]
    const w = mount(VerdictsPanel, { props: { verdicts } })
    expect(w.text()).toContain('第 62 页')
    expect(w.text()).toContain('利润表!B4')

    const locBtn = w.find('button.loc-chip')
    expect(locBtn.exists()).toBe(true)
    expect(w.findAll('.loc-chip')).toHaveLength(2)
    await locBtn.trigger('click')
    expect(w.emitted('selectCitation')).toEqual([['c1']])
  })
})

describe('AskView 降级提示、时点徽标与覆盖率披露', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('健康 degraded 时展示琥珀横幅且不禁用提问；展示时点徽标与可扩展覆盖率缺失公司', async () => {
    const encoder = new TextEncoder()
    const ssePayload =
      'data: ' +
      JSON.stringify({
        event: 'answer',
        answer: '白酒行业归母净利润前三为公司甲、乙、丙。[c1]',
        route: 'aggregate',
        as_of_date: '2024-04-30',
        total_ms: 120,
        citations: [
          { citation_id: 'c1', source: '白酒年报.html', section_path: '利润表', text: '100亿', score: 0.95 },
        ],
        verdicts: [
          { claim: '公司甲归母净利润居首', citation_id: 'c1', cited_ids: ['c1'], supported: true, missing: [] },
        ],
        coverage_disclosure: {
          industry: '白酒',
          year: 2024,
          metric: '归母净利润',
          scope: '合并',
          covered_companies: 18,
          total_companies: 20,
          coverage_ratio: 0.9,
          missing_companies: ['金种子酒', '皇台酒业'],
          has_ties: true,
        },
      }) +
      '\n\n'

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/health')) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              status: 'degraded',
              dependencies: { postgres: { ok: true }, redis: { ok: false } },
              rate_limiter_mode: 'local_fallback',
            }),
          }
        }
        return {
          ok: true,
          body: new ReadableStream({
            start(ctrl) {
              ctrl.enqueue(encoder.encode(ssePayload))
              ctrl.close()
            },
          }),
        }
      }),
    )

    const w = mount(AskView)
    await useHealth().probeNow()
    await vi.waitFor(() => expect(w.find('.degraded-banner').exists()).toBe(true))

    await w.find('textarea').setValue('2024年白酒行业归母净利润前三')
    expect(w.find('button.submit-btn').attributes('disabled')).toBeUndefined()
    await w.find('input[type="date"]').setValue('2024-04-30')
    await w.find('form').trigger('submit')

    await vi.waitFor(() => expect(w.find('.coverage-bar').exists()).toBe(true))
    expect(w.find('.pit-badge').text()).toBe('时点基准：2024-04-30')
    expect(w.find('.coverage-bar').text()).toContain('基于已核实 18/20 家公司（覆盖率 90%）')
    expect(w.find('.tie-badge').text()).toBe('含并列结果')

    expect(w.find('.coverage-missing').exists()).toBe(false)
    await w.find('button.coverage-toggle').trigger('click')
    expect(w.find('.coverage-missing').text()).toContain('金种子酒、皇台酒业')

    // 点击 VerdictsPanel 中的 [c1] 触发对应引用卡片高亮
    await w.find('aside.audit-col button.cid-btn').trigger('click')
    expect(w.find('#cite-c1').classes()).toContain('focused')
    w.unmount()
  })

  it('VerdictsPanel 正确以中性样式展示 non_claim、过滤伪币种并格式化 chunk 位置', () => {
    const w = mount(VerdictsPanel, {
      props: {
        verdicts: [
          {
            claim_id: 'clm-1',
            claim: '2024年毛利率为25%。',
            citation_id: 'c1',
            cited_ids: ['c1'],
            supported: true,
            decision: 'supported',
            missing: [],
            operands: [
              { label: '毛利率', value: '25', unit: '%', currency: 'PERCENT', citation_id: 'c1' },
            ],
            evidence_locations: [
              { kind: 'chunk', section_path: '经营分析', chunk_index: 0, citation_id: 'c1' },
            ],
          },
          {
            claim_id: 'clm-2',
            claim: '非事实性陈述',
            citation_id: '',
            cited_ids: [],
            supported: false,
            decision: 'non_claim',
            missing: [],
            reason: '非事实性过渡句',
          },
        ],
      },
    })
    expect(w.find('.panel-head .passed').text()).toBe('2/2 通过')
    const rows = w.findAll('.verdict')
    expect(rows[0].classes()).toContain('ok')
    expect(rows[1].classes()).toContain('neutral')
    expect(rows[1].classes()).not.toContain('bad')
    expect(rows[1].find('.mark').text()).toBe('·')
    expect(w.text()).not.toContain('PERCENT')
    expect(w.find('.loc-chip').text()).toContain('经营分析 · 片段 #1')
    expect(w.find('.loc-chip').text()).not.toContain('chunk')
  })
})
