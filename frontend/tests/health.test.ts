import { afterEach, describe, expect, it, vi } from 'vitest'
import { createHealthMonitor } from '@/services/health'
import { probeHealth } from '@/services/api'

// 手工假定时器 + 可控探针：不依赖真实时钟/网络。
function fakeTimers() {
  const jobs = new Map<number, () => void>()
  let seq = 0
  return {
    setTimeout: (fn: () => void, _ms: number) => {
      jobs.set(++seq, fn)
      return seq
    },
    clearTimeout: (h: unknown) => {
      jobs.delete(h as number)
    },
    pending: () => jobs.size,
    fireAll: async () => {
      const fns = [...jobs.values()]
      jobs.clear()
      for (const f of fns) await f()
    },
  }
}

// 每次探测让出一次微任务，模拟异步完成
const flush = () => new Promise((r) => setTimeout(r, 0))

describe('createHealthMonitor', () => {
  it('探测成功 → ok；探测失败 → unreachable 且持续计数', async () => {
    const timers = fakeTimers()
    let ok = true
    const m = createHealthMonitor({ probe: () => Promise.resolve(ok), intervalMs: 15000, probeTimeoutMs: 6000, ...timers })
    m.start()
    await flush()
    expect(m.state.status).toBe('ok')
    ok = false
    await timers.fireAll()
    await flush()
    expect(m.state.status).toBe('unreachable')
    expect(m.state.fails).toBe(1)
  })

  it('probe 抛错/超时都算 unreachable（不会假装绿）', async () => {
    const timers = fakeTimers()
    const m = createHealthMonitor({
      probe: () => Promise.reject(new Error('boom')),
      intervalMs: 15000,
      probeTimeoutMs: 6000,
      ...timers,
    })
    m.start()
    await flush()
    expect(m.state.status).toBe('unreachable')
  })

  it('unreachable 恢复后翻回 ok 且 fails 归零', async () => {
    const timers = fakeTimers()
    let ok = false
    const m = createHealthMonitor({ probe: () => Promise.resolve(ok), intervalMs: 15000, probeTimeoutMs: 6000, ...timers })
    m.start()
    await flush()
    expect(m.state.status).toBe('unreachable')
    ok = true
    await timers.fireAll()
    await flush()
    expect(m.state.status).toBe('ok')
    expect(m.state.fails).toBe(0)
  })

  it('stop 之后不再探测（无泄漏）', async () => {
    const timers = fakeTimers()
    let calls = 0
    const m = createHealthMonitor({
      probe: () => {
        calls += 1
        return Promise.resolve(true)
      },
      intervalMs: 15000,
      probeTimeoutMs: 6000,
      ...timers,
    })
    m.start()
    await flush()
    m.stop()
    await timers.fireAll()
    await flush()
    expect(calls).toBe(1)
    expect(timers.pending()).toBe(0)
  })

  it('支持 4 态流转：ok → degraded（带原因）→ unreachable → ok', async () => {
    const timers = fakeTimers()
    let mode: 'ok' | 'degraded' | 'unreachable' = 'ok'
    const m = createHealthMonitor({
      probe: async () => {
        if (mode === 'degraded') {
          return {
            status: 'degraded',
            detail: {
              status: 'degraded',
              dependencies: { postgres: { ok: true }, redis: { ok: false } },
              rate_limiter_mode: 'local_fallback',
            },
          }
        }
        return { status: mode }
      },
      intervalMs: 15000,
      probeTimeoutMs: 6000,
      ...timers,
    })

    m.start()
    await flush()
    expect(m.state.status).toBe('ok')
    expect(m.state.degradedReason).toBeUndefined()

    mode = 'degraded'
    await timers.fireAll()
    await flush()
    expect(m.state.status).toBe('degraded')
    expect(m.state.fails).toBe(0)
    expect(m.state.degradedReason).toContain('Redis')

    mode = 'unreachable'
    await timers.fireAll()
    await flush()
    expect(m.state.status).toBe('unreachable')
    expect(m.state.fails).toBe(1)
    expect(m.state.degradedReason).toBeUndefined()

    mode = 'ok'
    await timers.fireAll()
    await flush()
    expect(m.state.status).toBe('ok')
    expect(m.state.fails).toBe(0)
    expect(m.state.degradedReason).toBeUndefined()
  })
})

describe('probeHealth 协议兼容解析', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('兼容旧版 200 无 dependencies 响应，并正确识别 degraded 与 503 unreachable', async () => {
    const ctrl = new AbortController()

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({ status: 'ok', service: 'finrag' }),
      })),
    )
    expect(await probeHealth(ctrl.signal)).toEqual({
      status: 'ok',
      detail: { status: 'ok', service: 'finrag' },
    })

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          status: 'degraded',
          dependencies: { postgres: { ok: true }, redis: { ok: false } },
          rate_limiter_mode: 'local_fallback',
        }),
      })),
    )
    const degraded = await probeHealth(ctrl.signal)
    expect(degraded.status).toBe('degraded')
    expect(degraded.detail?.rate_limiter_mode).toBe('local_fallback')

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: false,
        status: 503,
        json: async () => ({ status: 'unavailable' }),
      })),
    )
    const down = await probeHealth(ctrl.signal)
    expect(down.status).toBe('unreachable')
  })
})
