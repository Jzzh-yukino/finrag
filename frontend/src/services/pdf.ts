// PDF 原页加载、内存缓存与双色高亮坐标映射。
// 后端 pdf.py / vision.py 统一以 pdfplumber 的 top-left PDF 点坐标 [x0, top, x1, bottom]
// 持久化 bbox；前端按 pdfjs-dist 当前缩放倍率映射到画布 CSS 像素，无需后端迁移。
import type { Citation, SourceLocation } from '@/types/events'
import { fetchOriginalBytes } from './api'

export type HighlightRole = 'value' | 'header'

export interface PdfHighlightBox {
  page: number
  bbox: [number, number, number, number]
  role: HighlightRole
  label: string
}

export interface PdfHighlightPlan {
  primaryPage: number
  headerPages: number[]
  highlights: PdfHighlightBox[]
}

export interface OverlayRect {
  left: number
  top: number
  width: number
  height: number
  role: HighlightRole
  label: string
}

export function isPdfCitation(citation: Citation | null | undefined): boolean {
  return Boolean(
    citation?.document_id &&
    citation.location?.kind === 'pdf' &&
    typeof citation.location.page === 'number' &&
    citation.location.page > 0,
  )
}

function validBbox(bbox: unknown): bbox is [number, number, number, number] {
  if (!Array.isArray(bbox) || bbox.length !== 4) return false
  const [x0, y0, x1, y1] = bbox
  return (
    [x0, y0, x1, y1].every((n) => typeof n === 'number' && Number.isFinite(n)) &&
    x1 > x0 &&
    y1 > y0
  )
}

function pushUnique(
  out: PdfHighlightBox[],
  seen: Set<string>,
  loc: SourceLocation | undefined,
  role: HighlightRole,
  label: string,
) {
  if (!loc || (loc.kind !== undefined && loc.kind !== 'pdf') || typeof loc.page !== 'number' || loc.page <= 0) return
  if (!validBbox(loc.bbox)) return
  const key = `${role}:${loc.page}:${loc.bbox.map((v) => v.toFixed(1)).join(',')}`
  if (seen.has(key)) return
  seen.add(key)
  out.push({ page: loc.page, bbox: loc.bbox, role, label })
}

/** 从引用元数据提取数值/段落主框（金框）与表头/单位/标题框（浅蓝虚线框）。 */
export function extractPdfHighlights(citation: Citation): PdfHighlightPlan | null {
  if (!isPdfCitation(citation) || !citation.location) return null
  const loc = citation.location
  const page = loc.page
  if (typeof page !== 'number' || page <= 0) return null
  const highlights: PdfHighlightBox[] = []
  const seen = new Set<string>()

  pushUnique(highlights, seen, loc, 'value', '原文位置')
  if (loc.heading) {
    pushUnique(highlights, seen, loc.heading, 'header', '所属标题')
  }
  for (const header of loc.headers ?? []) {
    pushUnique(highlights, seen, header, 'header', '表头与单位')
  }

  const headerPages = [
    ...new Set(
      highlights
        .filter((h) => h.role === 'header')
        .map((h) => h.page),
    ),
  ].sort((a, b) => a - b)

  return {
    primaryPage: page,
    headerPages,
    highlights,
  }
}

/** 将 pdfplumber top-left 点坐标 [x0, top, x1, bottom] 转为画布 CSS 像素矩形。 */
export function mapBboxToOverlay(
  box: PdfHighlightBox,
  pageWidthPt: number,
  pageHeightPt: number,
  scale: number,
): OverlayRect | null {
  if (pageWidthPt <= 0 || pageHeightPt <= 0 || scale <= 0) return null
  if (!validBbox(box.bbox)) return null
  const [rawX0, rawY0, rawX1, rawY1] = box.bbox
  if (rawX1 <= 0 || rawY1 <= 0 || rawX0 >= pageWidthPt || rawY0 >= pageHeightPt) return null
  const x0 = Math.max(0, Math.min(pageWidthPt, rawX0))
  const y0 = Math.max(0, Math.min(pageHeightPt, rawY0))
  const x1 = Math.max(x0, Math.min(pageWidthPt, rawX1))
  const y1 = Math.max(y0, Math.min(pageHeightPt, rawY1))
  const width = Math.max(6, (x1 - x0) * scale)
  const height = Math.max(6, (y1 - y0) * scale)
  return {
    left: x0 * scale,
    top: y0 * scale,
    width,
    height,
    role: box.role,
    label: box.label,
  }
}

export function clampPdfPage(page: number, totalPages: number): number {
  const safePage = Number.isFinite(page) ? Math.floor(page) : 1
  if (totalPages > 0) return Math.max(1, Math.min(totalPages, safePage))
  return Math.max(1, safePage)
}

export function nextPdfScale(
  scale: number,
  delta: number,
  minScale = 0.7,
  maxScale = 2.4,
): number {
  return Math.round(Math.min(maxScale, Math.max(minScale, scale + delta)) * 100) / 100
}

export function computePageOverlays(
  plan: PdfHighlightPlan | null,
  page: number,
  pageWidthPt: number,
  pageHeightPt: number,
  scale: number,
): OverlayRect[] {
  if (!plan) return []
  return plan.highlights
    .filter((h) => h.page === page)
    .map((box) => mapBboxToOverlay(box, pageWidthPt, pageHeightPt, scale))
    .filter((r): r is OverlayRect => r !== null)
}

// 进程内缓存已下载的 PDF 字节，避免同文档跨页或同文档多条引用反复拉取几十 MB 原件。
const MAX_CACHED_DOCS = 5
const bytesCache = new Map<string, Uint8Array>()

export async function loadPdfBytes(documentId: string): Promise<Uint8Array> {
  const hit = bytesCache.get(documentId)
  if (hit) {
    // 刷新 LRU 顺序
    bytesCache.delete(documentId)
    bytesCache.set(documentId, hit)
    return hit
  }
  const buf = await fetchOriginalBytes(documentId)
  const bytes = new Uint8Array(buf)
  if (bytesCache.size >= MAX_CACHED_DOCS) {
    const oldest = bytesCache.keys().next().value
    if (oldest) bytesCache.delete(oldest)
  }
  bytesCache.set(documentId, bytes)
  return bytes
}

export function clearPdfCache() {
  bytesCache.clear()
}

let workerReady = false

/** 懒加载 pdfjs-dist 并配置本地打包 worker（离线可用，不走外部 CDN）。 */
export async function openPdfDocument(documentId: string) {
  const pdfjs = await import('pdfjs-dist')
  if (!workerReady) {
    const workerMod = await import('pdfjs-dist/build/pdf.worker.min.mjs?url')
    pdfjs.GlobalWorkerOptions.workerSrc = workerMod.default
    workerReady = true
  }
  const cached = await loadPdfBytes(documentId)
  // pdf.js 会把传入的 TypedArray transfer 给 worker，复制一份保留缓存副本完好。
  const task = pdfjs.getDocument({ data: cached.slice() })
  return task.promise
}
