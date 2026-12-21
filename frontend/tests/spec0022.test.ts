// @vitest-environment jsdom
import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import CitationsPanel from '@/components/CitationsPanel.vue'
import RetrievalInspectorDrawer from '@/components/RetrievalInspectorDrawer.vue'
import AskView from '@/views/AskView.vue'
import { formatSourceLocation, scopeDisplayLabel } from '@/services/location'
import { hasProseQuota, initialState, type AskState } from '@/services/reducer'
import { reviewUnavailableReasonLabel } from '@/services/traces'
import type { Citation } from '@/types/events'

describe('SPEC 0022 格式化辅助函数', () => {
  it('reviewUnavailableReasonLabel 映射已知错误码并透传未知值/空值', () => {
    expect(reviewUnavailableReasonLabel('review_timeout')).toBe('审核超时')
    expect(reviewUnavailableReasonLabel('review_schema_error')).toBe('审核格式异常')
    expect(reviewUnavailableReasonLabel('review_api_error')).toBe('审核服务异常')
    expect(reviewUnavailableReasonLabel('review_unauthorized')).toBe('未授权外部文本审阅')
    expect(reviewUnavailableReasonLabel('custom_code')).toBe('custom_code')
    expect(reviewUnavailableReasonLabel(null)).toBe('')
    expect(reviewUnavailableReasonLabel(undefined)).toBe('')
  })

  it('scopeDisplayLabel 将 single_entity 映射为单主体口径，其余原样保留', () => {
    expect(scopeDisplayLabel('single_entity')).toBe('单主体口径')
    expect(scopeDisplayLabel('合并')).toBe('合并')
    expect(scopeDisplayLabel('母公司')).toBe('母公司')
    expect(scopeDisplayLabel(null)).toBe('')
    expect(scopeDisplayLabel(undefined)).toBe('')
  })

  it('formatSourceLocation 格式化 currency_declaration 并保留页码与段落', () => {
    expect(formatSourceLocation({ kind: 'currency_declaration', page: 3, paragraph: 2 })).toBe(
      '币种声明 · 第 3 页 · 段落 2',
    )
    expect(formatSourceLocation({ kind: 'currency_declaration', page: 1 })).toBe(
      '币种声明 · 第 1 页',
    )
    expect(formatSourceLocation({ kind: 'currency_declaration' })).toBe('币种声明')
  })

  it('hasProseQuota 在 services/reducer 中派生正文配额存在状态', () => {
    expect(hasProseQuota(undefined)).toBe(false)
    expect(hasProseQuota({ strategy: 'rrf' })).toBe(false)
    expect(hasProseQuota({ prose_quota_applied: true })).toBe(true)
    expect(hasProseQuota({ prose_chunks: 6, table_chunks: 2 })).toBe(true)
  })
})

describe('SPEC 0022 CitationsPanel', () => {
  it('渲染 single_entity 口径、财年标签与 currency_declaration 表头出处', () => {
    const cite: Citation = {
      citation_id: 'c1',
      source: 'W04_annual_report.pdf',
      section_path: 'Financial Statements',
      text: 'Operating surplus $12,340 thousand',
      score: 0.91,
      period: '2024',
      fiscal_year_label: '2023/24',
      scope: 'single_entity',
      location: {
        kind: 'pdf',
        page: 18,
        headers: [{ kind: 'currency_declaration', page: 3, paragraph: 2 }],
      },
    }
    const w = mount(CitationsPanel, { props: { citations: [cite] } })
    expect(w.text()).toContain('单主体口径')
    expect(w.text()).not.toContain('single_entity')
    expect(w.text()).toContain('财年 2023/24')
    expect(w.text()).toContain('表头与口径出处 币种声明 · 第 3 页 · 段落 2')
  })

  it('fiscal_year_label 与 period 相同时不重复渲染财年徽标', () => {
    const cite: Citation = {
      citation_id: 'c2',
      source: 'report.pdf',
      section_path: 'Notes',
      text: 'Revenue 100',
      score: 0.8,
      period: '2023/24',
      fiscal_year_label: '2023/24',
      scope: '合并',
    }
    const w = mount(CitationsPanel, { props: { citations: [cite] } })
    expect(w.text()).toContain('2023/24')
    expect(w.text()).not.toContain('财年 2023/24')
    expect(w.text()).toContain('合并')
  })
})

describe('SPEC 0022 RetrievalInspectorDrawer', () => {
  it('渲染正文优先配额、审核不可用细粒度原因与重试次数', () => {
    const state: AskState = {
      ...initialState,
      phase: 'refused',
      route: 'retrieve',
      refusalCode: 'answer_review_unavailable',
      retrievalMeta: {
        strategy: 'rrf',
        anchor: null,
        vector_hits: 6,
        keyword_hits: 2,
        both_hits: 1,
        prose_quota_applied: true,
        prose_chunks: 6,
        table_chunks: 2,
      },
      reviewMeta: {
        coverage: 'none',
        revised: false,
        verdict_count: 0,
        supported_count: 0,
        issue_count: 0,
        review_incomplete: true,
        review_unavailable_reason: 'review_schema_error',
        review_retries: 1,
        failure_class: 'review_unavailable',
      },
    }
    const w = mount(RetrievalInspectorDrawer, {
      props: { open: true, state },
    })
    expect(w.text()).toContain('正文优先配额：正文 6 / 表格 2')
    expect(w.text()).toContain('审核格式异常')
    expect(w.text()).toContain('审核重试 1 次')
    expect(w.find('.review-incomplete-note').text()).toContain('原因：审核格式异常')
    expect(w.find('.review-incomplete-note').text()).toContain('已重试 1 次')
  })
})

describe('SPEC 0022 AskView 审核不可用细粒度拒答子原因', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('answer_review_unavailable 时在拒答横幅追加人类可读原因', async () => {
    const encoder = new TextEncoder()
    const ssePayload = [
      {
        event: 'node',
        node: 'review_answer',
        latency_ms: 12000,
        detail: {
          review_incomplete: true,
          review_unavailable_reason: 'review_timeout',
          review_retries: 0,
          failure_class: 'review_unavailable',
        },
      },
      {
        event: 'refuse',
        reason: '答案校验未完成，暂不展示结论。',
        refusal_reason: 'answer_review_unavailable',
        failure_class: 'review_unavailable',
        verdicts: [],
      },
    ]
      .map((ev) => 'data: ' + JSON.stringify(ev) + '\n\n')
      .join('')

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/health')) return { ok: true }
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
    await vi.waitFor(() => expect(w.find('textarea').attributes('disabled')).toBeUndefined())
    await w.find('textarea').setValue('管理层如何解释毛利率变化？')
    await w.find('form').trigger('submit')

    await vi.waitFor(() => expect(w.find('.refuse-banner').exists()).toBe(true))
    expect(w.find('.refuse-banner .stamp').text()).toBe('未完成')
    expect(w.find('.refuse-banner').text()).toContain('答案校验未完成，暂不展示结论。')
    expect(w.find('.refuse-banner .refuse-subreason').text()).toContain('原因：审核超时')
    w.unmount()
  })

  it('非 answer_review_unavailable 拒答时不显示审核不可用子原因', async () => {
    const encoder = new TextEncoder()
    const ssePayload = [
      {
        event: 'node',
        node: 'review_answer',
        latency_ms: 800,
        detail: {
          review_incomplete: false,
          review_unavailable_reason: 'review_timeout',
        },
      },
      {
        event: 'refuse',
        reason: '证据不足以核实结论。',
        refusal_reason: 'answer_review_insufficient',
        verdicts: [],
      },
    ]
      .map((ev) => 'data: ' + JSON.stringify(ev) + '\n\n')
      .join('')

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input)
        if (url.includes('/health')) return { ok: true }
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
    await vi.waitFor(() => expect(w.find('textarea').attributes('disabled')).toBeUndefined())
    await w.find('textarea').setValue('测试非超时拒答')
    await w.find('form').trigger('submit')

    await vi.waitFor(() => expect(w.find('.refuse-banner').exists()).toBe(true))
    expect(w.find('.refuse-banner .stamp').text()).toBe('证据不足')
    expect(w.find('.refuse-banner .refuse-subreason').exists()).toBe(false)
    w.unmount()
  })
})
