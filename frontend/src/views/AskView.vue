<script setup lang="ts">
// 问答主页面：接线层（判断逻辑在 reducer/api/解析器中，均有单测覆盖）。
// 重构点：
//   1. 答案抽出 AnswerCard（流式光标/复制按钮）；
//   2. 面向普通用户的简洁阅读布局（不暴露内部耗时遥测）；
//   3. 健康门控与报头灯共用 useHealth 单例，附"立即重试"。
import { computed, onUnmounted, ref } from 'vue'
import AskForm from '@/components/AskForm.vue'
import AnswerCard from '@/components/AnswerCard.vue'
import CitationsPanel from '@/components/CitationsPanel.vue'
import PdfPreviewDrawer from '@/components/PdfPreviewDrawer.vue'
import RetrievalInspectorDrawer from '@/components/RetrievalInspectorDrawer.vue'
import VerdictsPanel from '@/components/VerdictsPanel.vue'
import { useAsk } from '@/composables/useAsk'
import { isPdfCitation } from '@/services/pdf'
import { isReviewIncomplete } from '@/services/reducer'
import type { Citation } from '@/types/events'

const {
  state, running, errorMessage, sessionId, setSessionId, healthDown, healthState, probeNow,
  ask, cancel, reset,
} = useAsk()

const previewCitation = ref<Citation | null>(null)
const inspectorOpen = ref(false)
const focusedCitationId = ref<string | null>(null)
let focusTimer: number | undefined

function onAsk(question: string) {
  previewCitation.value = null
  inspectorOpen.value = false
  focusedCitationId.value = null
  ask(question)
}

function onReset() {
  previewCitation.value = null
  inspectorOpen.value = false
  focusedCitationId.value = null
  reset()
}

function onSelectCitation(citationId: string) {
  const found = state.value.citations.find((c) => c.citation_id === citationId)
  if (!found) return
  if (isPdfCitation(found)) {
    previewCitation.value = found
    return
  }
  focusedCitationId.value = citationId
  window.clearTimeout(focusTimer)
  focusTimer = window.setTimeout(() => {
    focusedCitationId.value = null
  }, 2400)
  document.getElementById('cite-' + citationId)?.scrollIntoView?.({
    behavior: 'smooth',
    block: 'center',
  })
}

// 不可达持续多久：给用户"等了多久"的实感
const downSeconds = ref(0)
const timer = window.setInterval(() => {
  downSeconds.value = Math.max(0, Math.round((Date.now() - healthState.since) / 1000))
}, 1000)
onUnmounted(() => {
  window.clearInterval(timer)
  window.clearTimeout(focusTimer)
})

const PHASE_LABEL: Record<string, string> = {
  idle: '待命',
  running: '检索中',
  streaming: '生成中',
  done: '已完成',
  refused: '已拒答',
  error: '失败',
  cancelled: '已取消',
}
const hasAudit = computed(() => state.value.verdicts.length > 0)
const reviewIncomplete = computed(() => isReviewIncomplete(state.value))
const showInspectorButton = computed(
  () =>
    state.value.timeline.length > 0 ||
    state.value.phase === 'done' ||
    state.value.phase === 'refused' ||
    state.value.phase === 'error',
)
const phaseLabel = computed(() => {
  if (running.value && state.value.timeline.at(-1)?.node === 'generate') return '正在核对原文'
  if (reviewIncomplete.value) return '校验未完成'
  return PHASE_LABEL[state.value.phase] ?? state.value.phase
})
</script>

<template>
  <div class="ask-view">
    <div class="inquiry">
      <div class="utility-strip">
        <div class="utility-controls">
          <label class="field">
            <span>会话 ID</span>
            <input
              :value="sessionId"
              placeholder="local-001"
              @input="setSessionId(($event.target as HTMLInputElement).value)"
            />
          </label>
          <button type="button" class="btn utility-btn" :disabled="running" @click="onReset">清空本轮</button>
        </div>
        <p class="session-hint">
          单轮问答模式，<b>每次提问请说明完整公司、年份与指标口径</b>。
        </p>
      </div>

      <div v-if="healthDown" class="banner health-banner">
        <div class="banner-text">
          <b>后端不可达{{ healthState.status === 'probing' ? '（探测中）' : '已 ' + downSeconds + 's' }}</b>
          <span>提问已临时禁用。检查后端进程（<code>python -m app.main</code> :8001）或容器是否被暂停。</span>
        </div>
        <button type="button" class="btn retry-btn btn-sm" @click="probeNow">立即重试</button>
      </div>

      <AskForm :running="running" :disabled="running || healthDown" @submit="onAsk" />

      <div v-if="errorMessage" class="banner error-banner">
        <b>出错了</b><span>{{ errorMessage }}</span>
      </div>
    </div>

    <template v-if="state.phase !== 'idle'">
      <div class="question-line rise">
        <span class="q-tag">问</span>
        <h2 class="q-text">{{ state.question }}</h2>
        <span class="phase-tag" :class="state.phase">
          {{ phaseLabel }}
        </span>
        <button
          v-if="showInspectorButton"
          type="button"
          class="btn btn-sm inspector-btn"
          :aria-expanded="inspectorOpen"
          @click="inspectorOpen = !inspectorOpen"
        >
          检索透视
        </button>
        <span v-if="running" class="running">
          <button type="button" class="btn btn-sm" @click="cancel">取消</button>
        </span>
      </div>

      <div v-if="state.phase === 'refused'" class="refuse-banner rise">
        <div class="stamp">{{ reviewIncomplete ? '未完成' : '证据不足' }}</div>
        <div class="refuse-body">
          <b>{{ state.refusalReason || '现有证据无法核实所问结论。' }}</b>
        </div>
      </div>

      <p v-if="state.phase === 'cancelled'" class="banner cancel-banner rise">本轮已取消。下方保留已产出的部分内容供参考。</p>

      <div class="workspace-grid" :class="{ split: hasAudit }">
        <div class="primary-col">
          <AnswerCard
            v-if="state.streamed"
            :content="state.streamed"
            :streaming="running && state.phase === 'streaming'"
            :citation-count="0"
            :retry-count="0"
            @select-citation="onSelectCitation"
          />

          <CitationsPanel
            :citations="state.citations"
            :active-citation-id="focusedCitationId"
            @open-pdf="previewCitation = $event"
          />
        </div>
        <aside v-if="hasAudit" class="audit-col" aria-label="论断核验明细">
          <VerdictsPanel :verdicts="state.verdicts" />
        </aside>
      </div>
    </template>

    <div v-else class="empty">
      <h2>如何使用</h2>
      <div class="paths">
        <div class="path ok">
          <div class="path-head">
            <svg class="path-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z" />
              <path d="m9 12 2 2 4-4" />
            </svg>
            <h3>有据可查</h3>
          </div>
          <p>“宁德润能的毛利率是多少？”</p>
          <span class="path-flow">定位研报原文与表格页码，结论逐条可追溯。</span>
        </div>
        <div class="path err">
          <div class="path-head">
            <svg class="path-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="m16 16 3-8 3 8c-.87.65-1.92 1-3 1s-2.13-.35-3-1Z" />
              <path d="m2 16 3-8 3 8c-.87.65-1.92 1-3 1s-2.13-.35-3-1Z" />
              <path d="M7 21h10" />
              <path d="M12 3v18" />
              <path d="M3 7h2c2 0 5-1 7-2 2 1 5 2 7 2h2" />
            </svg>
            <h3>严谨留白</h3>
          </div>
          <p>证据不足时如实说明</p>
          <span class="path-flow">原文未披露或缺乏数据时直接留白，不臆测结论。</span>
        </div>
      </div>
    </div>

    <PdfPreviewDrawer :citation="previewCitation" @close="previewCitation = null" />
    <RetrievalInspectorDrawer :open="inspectorOpen" :state="state" @close="inspectorOpen = false" />
  </div>
</template>

<style scoped>
.inquiry, .empty, .workspace-grid { max-width: 880px; margin-inline: auto; }
.utility-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px 18px;
  padding-bottom: 16px;
  font-size: var(--text-sm);
  color: var(--ink-dim);
}
.utility-controls {
  display: flex;
  align-items: center;
  gap: 10px;
  flex: none;
}
.field {
  display: flex;
  align-items: center;
  gap: 8px;
  white-space: nowrap;
  font-weight: 500;
}
.field input {
  width: 164px;
  height: 36px;
  padding: 6px 11px;
  background: var(--sheet);
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  font-size: var(--text-sm);
  color: var(--ink);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
  transition: border-color .18s var(--ease), box-shadow .18s var(--ease);
}
.field input:focus {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
  outline: none;
}
.utility-btn {
  height: 36px;
  padding: 0 13px;
  white-space: nowrap;
}
.session-hint {
  margin-left: auto;
  max-width: 48ch;
  line-height: 1.55;
  color: var(--ink-dim);
  text-align: right;
}
.session-hint b { font-weight: 600; color: var(--ink); }

.empty { margin-top: 32px; }
.empty h2 { color: var(--ink); }
.paths {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  margin-top: 14px;
}
.path {
  padding: 20px 22px;
  border: 1px solid var(--line);
  border-top: 2px solid var(--teal);
  border-radius: var(--radius-md);
  background: rgba(255, 255, 255, 0.88);
  box-shadow: var(--shadow);
}
.path.err { border-top-color: var(--red); }
.path-head {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--teal);
}
.path.err .path-head { color: var(--red); }
.path-icon { flex: none; }
.path h3 {
  color: inherit;
  font: 600 var(--text-sm)/1.4 var(--sans);
}
.path p {
  margin: 10px 0 6px;
  font: 600 var(--text-heading)/1.45 var(--serif);
  color: var(--ink);
}
.path-flow {
  display: block;
  font-size: var(--text-sm);
  line-height: 1.6;
  color: var(--ink-dim);
}

.question-line {
  max-width: 880px;
  margin: 28px auto 20px;
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  padding: 14px 18px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--sheet);
  box-shadow: var(--shadow);
}
.workspace-grid.split { max-width: none; }
.q-tag {
  flex: none;
  background: var(--accent);
  color: white;
  padding: 2px 9px;
  border-radius: var(--radius-sm);
  font-family: var(--serif);
  font-weight: 600;
}
.q-text { flex: 1; min-width: 12ch; overflow-wrap: anywhere; color: var(--ink); }
.phase-tag {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 4px 11px;
  border-radius: 999px;
  background: var(--paper-2);
  font-size: var(--text-sm);
  font-weight: 500;
  color: var(--ink-dim);
}
.phase-tag::before { content: ''; width: 7px; height: 7px; background: currentColor; border-radius: 50%; }
.phase-tag.running, .phase-tag.streaming { background: var(--gold-soft); color: var(--gold); }
.phase-tag.running::before, .phase-tag.streaming::before { animation: pulse 1.3s ease-in-out infinite; }
.phase-tag.done { background: var(--teal-soft); color: var(--teal); }
.phase-tag.refused, .phase-tag.error { background: var(--red-soft); color: var(--red); }

.banner, .refuse-banner {
  max-width: 880px;
  margin: 14px auto;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 14px;
  padding: 14px 18px;
  border: 1px solid var(--red-border);
  border-left: 3px solid var(--red);
  border-radius: var(--radius-md);
  background: var(--red-soft);
  font-size: var(--text-sm);
  overflow-wrap: anywhere;
}
.banner-text {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 10px;
  flex: 1;
  min-width: 18ch;
}
.banner b { color: var(--red); }
.retry-btn {
  margin-left: auto;
  border-color: var(--red-border);
  color: var(--red);
  background: var(--sheet);
}
.retry-btn:hover:enabled {
  border-color: var(--red);
  background: var(--sheet);
  color: var(--red);
}
.cancel-banner {
  border-color: var(--line-strong);
  border-left-color: var(--ink-dim);
  background: var(--sheet);
  color: var(--ink-dim);
}
.refuse-banner { flex-wrap: nowrap; padding: 18px 20px; }
.stamp {
  flex: none;
  border: 1.5px solid var(--red);
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.72);
  color: var(--red);
  padding: 4px 10px;
  font-size: var(--text-sm);
  font-weight: 700;
  transform: rotate(-2deg);
}
.refuse-body { line-height: 1.6; }

.workspace-grid, .primary-col, .audit-col { display: grid; min-width: 0; gap: 20px; }
.primary-col:empty { display: none; }

@media (min-width: 1024px) {
  .workspace-grid.split {
    max-width: none;
    grid-template-columns: minmax(0, 1.55fr) minmax(300px, .95fr);
    gap: 24px;
    align-items: start;
  }
  .workspace-grid.split ~ *, .question-line:has(~ .workspace-grid.split .primary-col:not(:empty)), .refuse-banner:has(~ .workspace-grid.split .primary-col:not(:empty)), .cancel-banner:has(~ .workspace-grid.split .primary-col:not(:empty)) {
    max-width: none;
  }
  .audit-col { position: sticky; top: 82px; }
  .primary-col:empty + .audit-col { grid-column: 1 / -1; width: min(100%, 880px); margin-inline: auto; }
}
@media (max-width: 760px) {
  .utility-strip { flex-direction: column; align-items: stretch; gap: 10px; }
  .utility-controls { justify-content: space-between; }
  .field { flex: 1; }
  .field input { width: 100%; min-width: 0; }
  .session-hint { margin: 0; max-width: none; width: 100%; text-align: left; }
}
@media (max-width: 580px) {
  .paths { grid-template-columns: 1fr; gap: 12px; }
  .path { padding: 16px 18px; }
  .empty { margin-top: 24px; }
  .refuse-banner { flex-wrap: wrap; gap: 10px; }
}
</style>
