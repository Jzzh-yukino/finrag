<script setup lang="ts">
// PDF 原页双色高亮抽屉：金色实线标数值/段落，浅蓝虚线标表头/单位/标题；
// 跨页续表提供顶部一键切换表头页与数值页。
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import type { Citation } from '@/types/events'
import { downloadOriginal } from '@/services/api'
import {
  clampPdfPage,
  computePageOverlays,
  extractPdfHighlights,
  nextPdfScale,
  openPdfDocument,
  type OverlayRect,
} from '@/services/pdf'

export interface PdfPageLike {
  getViewport: (opts: { scale: number }) => { width: number; height: number }
  render: (opts: { canvasContext: CanvasRenderingContext2D; viewport: unknown }) => {
    promise: Promise<void>
    cancel?: () => void
  }
}

export interface PdfDocLike {
  numPages: number
  getPage: (pageNumber: number) => Promise<PdfPageLike>
  destroy?: () => Promise<void> | void
}

const props = withDefaults(
  defineProps<{
    citation: Citation | null
    loadDocument?: (documentId: string) => Promise<PdfDocLike>
  }>(),
  {
    loadDocument: (id: string) => openPdfDocument(id) as unknown as Promise<PdfDocLike>,
  },
)

const emit = defineEmits<{ close: [] }>()

const canvasRef = ref<HTMLCanvasElement | null>(null)
const stageRef = ref<HTMLDivElement | null>(null)
const currentPage = ref(1)
const totalPages = ref(0)
const scale = ref(1.2)
const pageCssWidth = ref(0)
const pageCssHeight = ref(0)
const overlays = ref<OverlayRect[]>([])
const loading = ref(false)
const errorMessage = ref('')

let activeDoc: PdfDocLike | null = null
let activeDocId = ''
let activeRenderTask: { cancel?: () => void } | null = null
let renderSeq = 0

const plan = computed(() => (props.citation ? extractPdfHighlights(props.citation) : null))

const crossHeaderPages = computed(() => {
  if (!plan.value) return []
  return plan.value.headerPages.filter((p) => p !== plan.value!.primaryPage)
})

const hasHeaderOverlay = computed(() =>
  Boolean(plan.value?.highlights.some((h) => h.role === 'header')),
)

function shortName(source: string) {
  return source.split('/').at(-1) || source
}

async function ensureDoc(documentId: string): Promise<PdfDocLike> {
  if (activeDoc && activeDocId === documentId) return activeDoc
  if (activeDoc?.destroy) {
    try {
      await activeDoc.destroy()
    } catch {
      /* ignore destroy error */
    }
  }
  activeDoc = null
  activeDocId = ''
  const doc = await props.loadDocument(documentId)
  activeDoc = doc
  activeDocId = documentId
  totalPages.value = doc.numPages
  return doc
}

async function renderCurrentPage() {
  const citation = props.citation
  const currentPlan = plan.value
  if (!citation?.document_id || !currentPlan) return

  const seq = ++renderSeq
  loading.value = true
  errorMessage.value = ''
  if (activeRenderTask?.cancel) {
    try {
      activeRenderTask.cancel()
    } catch {
      /* ignore cancel error */
    }
    activeRenderTask = null
  }

  try {
    const doc = await ensureDoc(citation.document_id)
    if (seq !== renderSeq) return
    const targetPage = clampPdfPage(currentPage.value, doc.numPages)
    currentPage.value = targetPage
    const page = await doc.getPage(targetPage)
    if (seq !== renderSeq) return

    const baseViewport = page.getViewport({ scale: 1 })
    const cssViewport = page.getViewport({ scale: scale.value })
    pageCssWidth.value = cssViewport.width
    pageCssHeight.value = cssViewport.height

    overlays.value = computePageOverlays(
      currentPlan,
      targetPage,
      baseViewport.width,
      baseViewport.height,
      scale.value,
    )

    await nextTick()
    if (seq !== renderSeq) return

    const canvas = canvasRef.value
    if (canvas) {
      const dpr = typeof window !== 'undefined' ? Math.min(window.devicePixelRatio || 1, 2) : 1
      const renderViewport = page.getViewport({ scale: scale.value * dpr })
      canvas.width = Math.max(1, Math.floor(renderViewport.width))
      canvas.height = Math.max(1, Math.floor(renderViewport.height))
      const ctx = canvas.getContext('2d')
      if (ctx) {
        const task = page.render({ canvasContext: ctx, viewport: renderViewport })
        activeRenderTask = task
        await task.promise
        activeRenderTask = null
      }
    }

    if (seq !== renderSeq) return
    // 自动把首个高亮框滚到可视区域中上部，方便直接核对数字
    const first = overlays.value.find((o) => o.role === 'value') ?? overlays.value[0]
    if (first && stageRef.value) {
      stageRef.value.scrollTo?.({
        top: Math.max(0, first.top - 120),
        left: Math.max(0, first.left - 48),
        behavior: 'smooth',
      })
    }
  } catch (err) {
    if (seq !== renderSeq) return
    const msg = err instanceof Error ? err.message : 'PDF 渲染失败'
    if (msg.toLowerCase().includes('cancel')) return
    errorMessage.value = msg || '未能加载 PDF 原页，请尝试下载原件查看。'
  } finally {
    if (seq === renderSeq) loading.value = false
  }
}

function goToPage(page: number) {
  const next = clampPdfPage(page, totalPages.value)
  if (next === currentPage.value && page !== currentPage.value) return
  currentPage.value = next
  renderCurrentPage()
}

function zoom(delta: number) {
  const next = nextPdfScale(scale.value, delta)
  if (next === scale.value) return
  scale.value = next
  renderCurrentPage()
}

async function onDownload() {
  if (!props.citation?.document_id) return
  try {
    await downloadOriginal(props.citation.document_id, props.citation.source)
  } catch {
    errorMessage.value = '下载原件失败，请稍后重试。'
  }
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && props.citation) emit('close')
}

watch(
  () => [
    props.citation?.document_id,
    props.citation?.citation_id,
    props.citation?.location?.page,
    props.citation?.location?.bbox?.join(','),
  ],
  () => {
    if (!props.citation || !plan.value) {
      overlays.value = []
      errorMessage.value = ''
      return
    }
    currentPage.value = plan.value.primaryPage
    renderCurrentPage()
  },
  { immediate: true },
)

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  activeRenderTask?.cancel?.()
  activeDoc?.destroy?.()
})
</script>

<template>
  <div v-if="citation && plan" class="pdf-backdrop" role="dialog" aria-modal="true" aria-label="PDF 原页溯源">
    <div class="pdf-scrim" @click="emit('close')" />
    <aside class="pdf-drawer rise">
      <header class="drawer-head">
        <div class="drawer-title">
          <span class="drawer-cid">[{{ citation.citation_id }}]</span>
          <h3 :title="citation.source">{{ shortName(citation.source) }}</h3>
        </div>
        <div class="drawer-actions">
          <button type="button" class="btn btn-sm" @click="onDownload">下载原件</button>
          <button type="button" class="btn btn-sm close-btn" aria-label="关闭预览" @click="emit('close')">
            关闭
          </button>
        </div>
      </header>

      <div class="toolbar">
        <div class="nav-group">
          <button type="button" class="btn btn-sm" :disabled="currentPage <= 1 || loading" @click="goToPage(currentPage - 1)">
            上一页
          </button>
          <span class="page-indicator">
            第 <b>{{ currentPage }}</b><template v-if="totalPages"> / {{ totalPages }}</template> 页
          </span>
          <button
            type="button"
            class="btn btn-sm"
            :disabled="(totalPages > 0 && currentPage >= totalPages) || loading"
            @click="goToPage(currentPage + 1)"
          >
            下一页
          </button>
        </div>

        <div class="zoom-group">
          <button type="button" class="btn btn-sm" :disabled="scale <= 0.7 || loading" aria-label="缩小" @click="zoom(-0.2)">−</button>
          <span class="zoom-val">{{ Math.round(scale * 100) }}%</span>
          <button type="button" class="btn btn-sm" :disabled="scale >= 2.4 || loading" aria-label="放大" @click="zoom(0.2)">+</button>
        </div>
      </div>

      <div v-if="crossHeaderPages.length > 0 || hasHeaderOverlay" class="jump-bar">
        <div v-if="crossHeaderPages.length > 0" class="jump-pills">
          <button
            type="button"
            class="pill"
            :class="{ active: currentPage === plan.primaryPage }"
            @click="goToPage(plan.primaryPage)"
          >
            <span class="swatch swatch-value" />
            数值页（第 {{ plan.primaryPage }} 页）
          </button>
          <button
            v-for="hp in crossHeaderPages"
            :key="hp"
            type="button"
            class="pill"
            :class="{ active: currentPage === hp }"
            @click="goToPage(hp)"
          >
            <span class="swatch swatch-header" />
            表头页（第 {{ hp }} 页）
          </button>
        </div>
        <div class="legend">
          <span><i class="swatch swatch-value" /> 数值 / 原文位置</span>
          <span v-if="hasHeaderOverlay"><i class="swatch swatch-header" /> 表头 / 单位 / 标题</span>
        </div>
      </div>

      <div ref="stageRef" class="stage">
        <div v-if="errorMessage" class="state-box error" role="alert">
          <p>{{ errorMessage }}</p>
          <div class="state-actions">
            <button type="button" class="btn btn-sm" @click="renderCurrentPage">重新加载</button>
            <button type="button" class="btn btn-sm" @click="onDownload">下载原件</button>
          </div>
        </div>

        <div
          v-else
          class="page-frame"
          :style="{ width: pageCssWidth ? pageCssWidth + 'px' : undefined, height: pageCssHeight ? pageCssHeight + 'px' : undefined }"
        >
          <canvas
            ref="canvasRef"
            class="pdf-canvas"
            :style="{ width: pageCssWidth ? pageCssWidth + 'px' : undefined, height: pageCssHeight ? pageCssHeight + 'px' : undefined }"
          />
          <div class="overlay-layer" aria-label="原页高亮标注">
            <div
              v-for="(box, idx) in overlays"
              :key="idx"
              class="hl-box"
              :class="box.role === 'value' ? 'hl-value' : 'hl-header'"
              :title="box.label"
              :style="{
                left: box.left + 'px',
                top: box.top + 'px',
                width: box.width + 'px',
                height: box.height + 'px',
              }"
            />
          </div>
          <div v-if="loading" class="loading-mask">正在渲染第 {{ currentPage }} 页…</div>
        </div>
      </div>

      <footer class="drawer-foot">
        <span class="excerpt-label">摘录</span>
        <p class="excerpt-text">{{ citation.text }}</p>
      </footer>
    </aside>
  </div>
</template>

<style scoped>
.pdf-backdrop {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  justify-content: flex-end;
}
.pdf-scrim {
  position: absolute;
  inset: 0;
  background: rgba(15, 23, 42, 0.36);
  backdrop-filter: blur(2px);
}
.pdf-drawer {
  position: relative;
  z-index: 1;
  width: min(760px, 94vw);
  height: 100dvh;
  display: flex;
  flex-direction: column;
  background: var(--sheet);
  border-left: 1px solid var(--line-strong);
  box-shadow: -12px 0 40px rgba(15, 23, 42, 0.18);
}
.drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 18px;
  border-bottom: 1px solid var(--line);
}
.drawer-title {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.drawer-cid {
  font-size: var(--text-sm);
  font-weight: 700;
  color: var(--gold);
  background: var(--gold-soft);
  border: 1px solid var(--gold-border);
  border-radius: 6px;
  padding: 2px 7px;
  flex: none;
}
.drawer-title h3 {
  font-size: 1rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.drawer-actions { display: flex; align-items: center; gap: 8px; flex: none; }
.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding: 10px 18px;
  background: var(--paper);
  border-bottom: 1px solid var(--line);
}
.nav-group, .zoom-group { display: flex; align-items: center; gap: 8px; }
.page-indicator, .zoom-val { font-size: var(--text-sm); color: var(--ink-dim); min-width: 52px; text-align: center; }
.jump-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 14px;
  padding: 9px 18px;
  background: #FAFBFD;
  border-bottom: 1px solid var(--line);
}
.jump-pills { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid var(--line-strong);
  border-radius: 999px;
  background: var(--sheet);
  color: var(--ink-dim);
  font-size: var(--text-sm);
  transition: border-color .16s var(--ease), color .16s var(--ease), background-color .16s var(--ease);
}
.pill:hover { border-color: var(--accent); color: var(--accent); }
.pill.active {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
  font-weight: 600;
}
.legend { display: flex; align-items: center; gap: 12px; font-size: 0.78rem; color: var(--ink-dim); }
.legend span { display: inline-flex; align-items: center; gap: 5px; }
.swatch { display: inline-block; width: 12px; height: 9px; border-radius: 2px; }
.swatch-value { background: rgba(217, 119, 6, 0.24); border: 2px solid #D97706; }
.swatch-header { background: rgba(37, 99, 235, 0.14); border: 1.5px dashed #2563EB; }
.stage {
  flex: 1;
  overflow: auto;
  padding: 20px;
  background: #E7ECF2;
  display: flex;
  justify-content: center;
  align-items: flex-start;
}
.page-frame {
  position: relative;
  background: #FFFFFF;
  box-shadow: 0 6px 24px rgba(15, 23, 42, 0.16);
  flex: none;
}
.pdf-canvas { display: block; }
.overlay-layer { position: absolute; inset: 0; pointer-events: none; }
.hl-box { position: absolute; border-radius: 3px; pointer-events: auto; }
.hl-value {
  background: rgba(245, 158, 11, 0.22);
  border: 2px solid #D97706;
  box-shadow: 0 0 0 2px rgba(245, 158, 11, 0.18);
}
.hl-header {
  background: rgba(37, 99, 235, 0.12);
  border: 1.5px dashed #2563EB;
}
.loading-mask {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  background: rgba(255, 255, 255, 0.76);
  color: var(--accent);
  font-size: var(--text-sm);
  font-weight: 500;
}
.state-box {
  margin: auto;
  padding: 20px 24px;
  border-radius: var(--radius-md);
  background: var(--sheet);
  border: 1px solid var(--red-border);
  color: var(--red);
  text-align: center;
  display: grid;
  gap: 10px;
  justify-items: center;
}
.state-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.drawer-foot {
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding: 12px 18px;
  border-top: 1px solid var(--line);
  background: var(--paper);
}
.excerpt-label {
  font-size: 0.75rem;
  font-weight: 600;
  color: var(--accent);
  background: var(--accent-soft);
  padding: 2px 7px;
  border-radius: 5px;
  flex: none;
}
.excerpt-text {
  font-size: var(--text-sm);
  color: var(--ink-dim);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
</style>
