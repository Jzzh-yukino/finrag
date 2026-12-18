// FinRAG 后端客户端（X-API-Key 鉴权；CORS 后端收紧到前端源，dev 仍走 proxy）。
import { createSseParser, type SseFrame } from './sse'
import type { HealthPayload, HealthProbeResult } from './health'
import type { AskOptions, RagEvent } from '@/types/events'

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
    this.name = 'ApiError'
  }
}

/** API 基址：dev 留空走 Vite proxy；生产由 VITE_API_BASE 指向网关。
 *  导出它是为了让健康探测（useHealth）打到同一个后端。 */
export const API_BASE: string = import.meta.env.VITE_API_BASE ?? ''

/** API Key（FR-8）：dev 默认与后端 .env.example 的 dev-key-001 对齐；
 *  生产由 VITE_API_KEY 注入，绝不把真实 key 写进仓库。 */
export const API_KEY: string = import.meta.env.VITE_API_KEY ?? 'dev-key-001'

export function isValidAsOfDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false
  const [y, m, d] = value.split('-').map(Number)
  const dt = new Date(Date.UTC(y, m - 1, d))
  return (
    dt.getUTCFullYear() === y &&
    dt.getUTCMonth() === m - 1 &&
    dt.getUTCDate() === d
  )
}

export async function probeHealth(signal: AbortSignal): Promise<HealthProbeResult> {
  try {
    const res = await fetch(API_BASE + '/health', { signal })
    let detail: HealthPayload | undefined
    if (typeof res.json === 'function') {
      try {
        const raw = (await res.json()) as unknown
        if (raw && typeof raw === 'object' && 'status' in raw) {
          detail = raw as HealthPayload
        }
      } catch {
        // 忽略非 JSON 或空响应体
      }
    }
    if (!res.ok || res.status === 503 || detail?.status === 'unavailable') {
      return { status: 'unreachable', detail }
    }
    if (detail?.status === 'degraded') {
      return { status: 'degraded', detail }
    }
    return { status: 'ok', detail }
  } catch {
    return { status: 'unreachable' }
  }
}

export async function fetchOriginalBytes(documentId: string): Promise<ArrayBuffer> {
  if (!/^[a-f0-9]{64}$/.test(documentId)) throw new Error('无效的原件标识')
  const response = await fetch(API_BASE + '/documents/' + documentId + '/original', {
    headers: { 'X-API-Key': API_KEY },
  })
  if (!response.ok) throw new Error('原件加载失败，请稍后重试')
  return response.arrayBuffer()
}

export async function downloadOriginal(documentId: string, filename: string) {
  const bytes = await fetchOriginalBytes(documentId)
  const url = URL.createObjectURL(new Blob([bytes]))
  const link = document.createElement('a')
  link.href = url
  link.download = filename.split('/').at(-1) || '原件'
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export async function* askStream(
  question: string,
  sessionId: string,
  signal?: AbortSignal,
  options?: AskOptions,
): AsyncGenerator<RagEvent> {
  const payloadBody: Record<string, string> = { question, session_id: sessionId }
  const docId = options?.documentId?.trim()
  if (docId) payloadBody.document_id = docId
  const rawAsOf = options?.asOfDate?.trim()
  if (rawAsOf) {
    if (!isValidAsOfDate(rawAsOf)) {
      throw new Error(`无效的历史时点日期（需为 YYYY-MM-DD 合法日期）：${rawAsOf}`)
    }
    payloadBody.as_of_date = rawAsOf
  }

  const res = await fetch(API_BASE + '/ask', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-API-Key': API_KEY },
    body: JSON.stringify(payloadBody),
    signal,
  })
  if (!res.ok || !res.body) {
    throw new ApiError(res.status, await safeText(res))
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  const queue: RagEvent[] = []

  const parser = createSseParser((frame: SseFrame) => {
    if (!frame.data) return
    let payload: Record<string, unknown>
    try {
      payload = JSON.parse(frame.data)
    } catch {
      return
    }
    // finrag：event 类型在 payload 里（帧无 event: 行）
    queue.push(payload as unknown as RagEvent)
  })

  // 朴素 read 循环：解析器同步，块内多帧同轮 yield 完，块间靠 read() 天然同步。
  // 曾经的坑（与 datacrew 前端同款事故）：wake/notify 跨块信号量会死锁——notify 只在
  // feed 时触发，feed 只在 read 之后，循环却在等 wake 才 read：首个块 yield 完生成器
  // 永不收敛，30s 看门狗把已显示的答案误报成错误。回归见 tests/api.stream.test.ts。
  try {
    while (true) {
      const { value, done: streamDone } = await reader.read()
      if (value) parser.feed(decoder.decode(value, { stream: true }))
      while (queue.length > 0) yield queue.shift() as RagEvent
      if (streamDone) break
    }
    const tail = decoder.decode()
    if (tail) parser.feed(tail)
    while (queue.length > 0) yield queue.shift() as RagEvent
  } finally {
    reader.cancel().catch(() => undefined)
  }
}

async function safeText(res: Response): Promise<string> {
  try {
    return await res.text()
  } catch {
    return res.statusText
  }
}
