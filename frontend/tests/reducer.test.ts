import { describe, expect, it } from 'vitest'
import { askReducer, initialState, isReviewIncomplete } from '@/services/reducer'

// 帧序按后端 app/api/main.py + app/rag/graph.py 的真实产出构造：
// answer 中继帧（每次 generate 后一份全量快照）与终态帧（全量 + citations）
// 都不是 token 增量——reducer 必须整体替换，否则答案重复上屏（已修复的 bug）。
describe('finrag askReducer', () => {
  it('节点事件进时间线', () => {
    let s = askReducer(initialState, { type: 'start', question: '毛利率是多少' })
    s = askReducer(s, { type: 'event', ev: { event: 'node', node: 'retrieve', latency_ms: 12.5 } })
    expect(s.timeline[0]).toMatchObject({ node: 'retrieve', latency_ms: 12.5 })
    expect(s.phase).toBe('running')
  })

  it('answer 帧是快照：中继帧整体替换，终态帧带 citations 后落定 done（不重复拼接）', () => {
    let s = askReducer(initialState, { type: 'start', question: 'q' })
    // 真实后端 happy path 帧序：中继（全量答案）→ 终态（同一份全量答案 + citations）
    s = askReducer(s, { type: 'event', ev: { event: 'answer', answer: '宁德润能的毛利率为 32.5%。[c1]' } })
    expect(s.phase).toBe('streaming')
    expect(s.streamed).toBe('宁德润能的毛利率为 32.5%。[c1]')
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'answer', answer: '宁德润能的毛利率为 32.5%。[c1]', total_ms: 90.2,
        citations: [{ citation_id: 'c1', source: '2025年报.pdf', section_path: '第三节', text: '毛利率 32.5%', score: 0.83 }],
      },
    })
    expect(s.phase).toBe('done')
    // 关键断言：答案出现且仅出现一次（旧版拼接语义这里会是两遍）
    expect(s.streamed).toBe('宁德润能的毛利率为 32.5%。[c1]')
    expect(s.citations[0].score).toBe(0.83)
    expect(s.totalMs).toBe(90.2)
  })

  it('补偿检索重试：多份中继快照以最新一份为准', () => {
    let s = askReducer(initialState, { type: 'start', question: 'q' })
    s = askReducer(s, { type: 'event', ev: { event: 'answer', answer: '第一版答案（依据不足）' } })
    s = askReducer(s, { type: 'event', ev: { event: 'status', status: 'insufficient', retry_count: 1 } })
    s = askReducer(s, { type: 'event', ev: { event: 'answer', answer: '第二版答案（改写查询后）' } })
    expect(s.retryCount).toBe(1)
    expect(s.streamed).toBe('第二版答案（改写查询后）') // 不是两版缝在一起
    s = askReducer(s, {
      type: 'event',
      ev: { event: 'answer', answer: '第二版答案（改写查询后）', citations: [], total_ms: 210.5 },
    })
    expect(s.phase).toBe('done')
    expect(s.streamed).toBe('第二版答案（改写查询后）')
  })

  it('refuse 事件落定 refused 并保留 verdicts（answer 快照同步替换）', () => {
    let s = askReducer(initialState, { type: 'start', question: 'q' })
    s = askReducer(s, { type: 'event', ev: { event: 'answer', answer: '带病答案草稿' } })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'refuse', reason: '审核服务稍后恢复',
        refusal_reason: 'answer_review_unavailable',
        verdicts: [{ claim: '毛利率 99%', citation_id: 'c1', supported: false, missing: ['99%'] }],
        answer: '带病答案草稿', total_ms: 40,
      },
    })
    expect(s.phase).toBe('refused')
    expect(s.refusalCode).toBe('answer_review_unavailable')
    expect(s.verdicts[0].supported).toBe(false)
    expect(s.verdicts[0].missing).toEqual(['99%'])
    expect(s.streamed).toBe('带病答案草稿')
  })

  it('status 事件更新 retry_count', () => {
    let s = askReducer(initialState, { type: 'start', question: 'q' })
    s = askReducer(s, { type: 'event', ev: { event: 'status', status: 'done', retry_count: 1 } })
    expect(s.retryCount).toBe(1)
    expect(s.status).toBe('done')
  })

  it('error 事件（后端 detail 字段）', () => {
    let s = askReducer(initialState, { type: 'start', question: 'q' })
    s = askReducer(s, { type: 'event', ev: { event: 'error', detail: '连接池耗尽' } })
    expect(s.phase).toBe('error')
    expect(s.error).toBe('连接池耗尽')
  })

  it('start 清空上一轮（轨迹/答案/引用全重置）', () => {
    let s = askReducer(initialState, { type: 'start', question: 'q1' })
    s = askReducer(s, { type: 'event', ev: { event: 'answer', answer: '某答案', total_ms: 10, citations: [] } })
    expect(s.phase).toBe('done')
    s = askReducer(s, { type: 'start', question: 'q2' })
    expect(s.phase).toBe('running')
    expect(s.streamed).toBe('')
    expect(s.timeline).toHaveLength(0)
    expect(s.citations).toHaveLength(0)
  })

  it('v2 事件流：解析 plan / re_retrieve 节点与终态 verdicts、coverage_disclosure、failure_class', () => {
    let s = askReducer(initialState, {
      type: 'start',
      question: '2024 年新能源净利润前三及增长原因',
      asOfDate: '2025-05-01',
    })
    expect(s.asOfDate).toBe('2025-05-01')

    s = askReducer(s, {
      type: 'event',
      ev: { event: 'node', node: 'understand_query', latency_ms: 2, detail: { as_of_date: '2025-05-01' } },
    })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'plan',
        latency_ms: 35,
        detail: {
          mode: 'planner',
          fallback_level: 'relaxed_year',
          filters_applied: { companies: ['公司戊'], years: [2024] },
          per_entity_counts: { 公司戊: 2 },
          steps: [
            { step_id: 's1', op: 'sql_aggregate', description: '聚合前三', status: 'done', latency_ms: 14 },
            { step_id: 's2', op: 'hybrid_retrieve', description: '检索归因', status: 'running' },
          ],
        },
      },
    })
    expect(s.plan?.mode).toBe('planner')
    expect(s.plan?.steps).toHaveLength(2)
    expect(s.retrievalMeta?.fallback_level).toBe('relaxed_year')
    expect(s.retrievalMeta?.per_entity_counts).toEqual({ 公司戊: 2 })
    expect(s.retrievalMeta?.filters_applied?.years).toEqual([2024])

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'retrieve',
        latency_ms: 40,
        detail: {
          strategy: 'rrf_rerank',
          anchor: null,
          vector_hits: 4,
          keyword_hits: 3,
          both_hits: 2,
          filters_applied: { companies: ['公司A', '公司B'], years: [2024], as_of_date: '2025-05-01' },
          fallback_level: 'relaxed_year',
          per_entity_counts: { 公司A: 3, 公司B: 2 },
        },
      },
    })
    expect(s.retrievalMeta?.filters_applied?.companies).toEqual(['公司A', '公司B'])
    expect(s.retrievalMeta?.fallback_level).toBe('relaxed_year')
    expect(s.retrievalMeta?.per_entity_counts).toEqual({ 公司A: 3, 公司B: 2 })

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 're_retrieve',
        latency_ms: 22,
        detail: { vector_hits: 6, new_evidence_count: 2 },
      },
    })
    expect(s.retrievalMeta?.strategy).toBe('rrf_rerank')
    expect(s.retrievalMeta?.vector_hits).toBe(6)

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'review_answer',
        latency_ms: 60,
        detail: {
          coverage: 'full',
          revised: false,
          verdict_count: 1,
          supported_count: 1,
          issue_count: 0,
          failure_class: null,
          re_retrieved: true,
          new_evidence_count: 2,
        },
      },
    })
    expect(s.reviewMeta?.re_retrieved).toBe(true)
    expect(s.reviewMeta?.new_evidence_count).toBe(2)

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'answer',
        answer: '第一版快照',
      },
    })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'answer',
        answer: '最终核验快照 [c1]',
        citations: [{ citation_id: 'c1', source: '年报.pdf', section_path: '利润表', text: '120亿', score: 0.9 }],
        total_ms: 300,
        route: 'planner',
        as_of_date: '2025-05-01',
        verdicts: [
          {
            claim_id: 'clm-1',
            claim: '营收 120 亿元',
            citation_id: 'c1',
            cited_ids: ['c1'],
            supported: true,
            decision: 'supported',
            missing: [],
          },
        ],
        coverage_disclosure: {
          industry: '新能源',
          year: 2024,
          metric: '归母净利润',
          covered_companies: 4,
          total_companies: 5,
          coverage_ratio: 0.8,
          missing_companies: ['公司C'],
          has_ties: true,
        },
      },
    })
    expect(s.phase).toBe('done')
    expect(s.streamed).toBe('最终核验快照 [c1]')
    expect(s.route).toBe('planner')
    expect(s.verdicts).toHaveLength(1)
    expect(s.coverageDisclosure?.missing_companies).toEqual(['公司C'])
    expect(s.coverageDisclosure?.has_ties).toBe(true)

    // refuse 同样落定 failureClass 与 partial verdicts
    let r = askReducer(initialState, { type: 'start', question: 'q' })
    r = askReducer(r, {
      type: 'event',
      ev: {
        event: 'refuse',
        reason: '缺少2024年现金流量表证据',
        refusal_reason: 'answer_review_insufficient',
        failure_class: 'evidence_gap',
        verdicts: [
          {
            claim: '现金流增长 10%',
            citation_id: 'c1',
            supported: false,
            decision: 'missing',
            failure_class: 'evidence_gap',
            missing: ['现金流量表'],
          },
        ],
      },
    })
    expect(r.phase).toBe('refused')
    expect(r.failureClass).toBe('evidence_gap')
    expect(r.verdicts[0].failure_class).toBe('evidence_gap')
  })

  it('SPEC 0022：提取 prose_quota 与 review_unavailable_reason / review_retries，且保持 Fail-Closed 语义', () => {
    let s = askReducer(initialState, { type: 'start', question: '管理层如何解释毛利率变动？' })
    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'disclosure_fallback_rag',
        latency_ms: 30,
        detail: {
          trigger_reason: 'narrative_attribution',
          strategy: 'rrf',
          prose_quota_applied: true,
          prose_chunks: 6,
          table_chunks: 2,
        },
      },
    })
    expect(s.retrievalMeta?.prose_quota_applied).toBe(true)
    expect(s.retrievalMeta?.prose_chunks).toBe(6)
    expect(s.retrievalMeta?.table_chunks).toBe(2)
    expect(s.retrievalMeta?.strategy).toBe('rrf')

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'disclosure_fallback_rag',
        latency_ms: 25,
        detail: {
          vector_hits: 5,
          prose_quota_applied: true,
          prose_chunks: 5,
          table_chunks: 1,
        },
      },
    })
    expect(s.retrievalMeta?.strategy).toBe('rrf')
    expect(s.retrievalMeta?.vector_hits).toBe(5)
    expect(s.retrievalMeta?.prose_quota_applied).toBe(true)
    expect(s.retrievalMeta?.prose_chunks).toBe(5)
    expect(s.retrievalMeta?.table_chunks).toBe(1)

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'node',
        node: 'review_answer',
        latency_ms: 12000,
        detail: {
          review_incomplete: true,
          review_unavailable_reason: 'review_timeout',
          review_retries: 1,
          failure_class: 'review_unavailable',
        },
      },
    })
    expect(s.reviewMeta?.review_incomplete).toBe(true)
    expect(s.reviewMeta?.review_unavailable_reason).toBe('review_timeout')
    expect(s.reviewMeta?.review_retries).toBe(1)
    expect(s.reviewMeta?.failure_class).toBe('review_unavailable')
    // 未进入 refused + answer_review_unavailable 前不判定为 reviewIncomplete
    expect(isReviewIncomplete(s)).toBe(false)

    s = askReducer(s, {
      type: 'event',
      ev: {
        event: 'refuse',
        reason: '答案校验未完成，暂不展示结论。',
        refusal_reason: 'answer_review_unavailable',
        failure_class: 'review_unavailable',
        verdicts: [],
      },
    })
    expect(isReviewIncomplete(s)).toBe(true)

    // 即使 reviewMeta 带了 review_unavailable_reason，只要 refusalCode 不是 answer_review_unavailable 仍严格为 false
    const otherRefusal = askReducer(s, {
      type: 'event',
      ev: {
        event: 'refuse',
        reason: '证据不足',
        refusal_reason: 'answer_review_insufficient',
        verdicts: [],
      },
    })
    expect(isReviewIncomplete(otherRefusal)).toBe(false)
  })
})
