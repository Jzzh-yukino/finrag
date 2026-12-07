<script setup lang="ts">
// 提问表单：示例问题覆盖"有据可答 / 跨文档综合"两条路径。
// textarea 随内容长高（4 行封顶）。
import { nextTick, ref, watch } from 'vue'
import BaseButton from './base/BaseButton.vue'

const props = defineProps<{ disabled: boolean; running?: boolean }>()
const emit = defineEmits<{ (e: 'submit', v: string): void }>()
const question = ref('')
const ta = ref<HTMLTextAreaElement | null>(null)

const EXAMPLES = [
  { q: '宁德润能的毛利率是多少？', label: '有据', tone: 'ok' },
  { q: '方衡半导体2025年的净利润是多少？', label: '跨文档', tone: 'cross' },
] as const

async function autosize() {
  await nextTick()
  const el = ta.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 108) + 'px'
}
watch(question, autosize)

function submit() {
  const q = question.value.trim()
  if (q && !props.disabled) emit('submit', q)
}

function onEnter(event: KeyboardEvent) {
  if (event.isComposing) return
  event.preventDefault()
  submit()
}

function selectExample(value: string) {
  question.value = value
  ta.value?.focus()
}
</script>

<template>
  <div class="ask-form">
    <form class="reader-input" @submit.prevent="submit">
      <h2 class="composer-title"><label for="research-question">研报提问</label></h2>
      <div class="question-input">
        <svg class="search-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <circle cx="10.5" cy="10.5" r="6.5" /><path d="m15.5 15.5 5 5" />
        </svg>
        <textarea
          id="research-question"
          ref="ta"
          v-model="question"
          rows="2"
          placeholder="输入研报问题，例如：宁德润能的毛利率是多少？"
          @keydown.enter.exact="onEnter"
        />
      </div>
      <div class="form-actions">
        <span class="hint">
          <kbd class="kbd">Enter</kbd> 提交<span class="hint-secondary"><span class="hint-sep" aria-hidden="true">·</span><kbd class="kbd">Shift</kbd><span class="kbd-plus" aria-hidden="true">+</span><kbd class="kbd">Enter</kbd> 换行</span>
        </span>
        <BaseButton class="submit-btn" variant="primary" type="submit" :loading="running" :disabled="disabled || !question.trim()">
          {{ running ? '检索中' : '提问' }}
          <span v-if="!running" class="submit-arrow" aria-hidden="true">↗</span>
        </BaseButton>
      </div>
    </form>
    <div class="examples" aria-label="示例问题">
      <button
        v-for="e in EXAMPLES"
        :key="e.q"
        type="button"
        class="example"
        :disabled="disabled"
        @click="selectExample(e.q)"
      >
        <span class="example-dot" :class="e.tone" aria-hidden="true" />
        <span class="example-label">{{ e.label }}</span>
        <span class="example-sep" aria-hidden="true">·</span>
        <span class="example-q">{{ e.q }}</span>
        <span class="example-arrow" aria-hidden="true">↗</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.reader-input {
  padding: 20px clamp(18px, 2.5vw, 26px) 16px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-lg);
  background: var(--sheet);
  box-shadow: var(--shadow-elevated);
  transition: border-color .2s var(--ease), box-shadow .2s var(--ease);
}
.reader-input:focus-within {
  border-color: var(--accent);
  box-shadow: var(--shadow-focus);
}
.composer-title { line-height: 1.35; }
.composer-title label { cursor: text; }
.question-input {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  margin: 12px 0 14px;
}
.search-icon {
  flex: none;
  color: var(--ink-faint);
  margin-top: 4px;
  transition: color .18s var(--ease);
}
.reader-input:focus-within .search-icon { color: var(--accent); }
textarea {
  display: block;
  width: 100%;
  min-height: 46px;
  padding: 0;
  border: 0;
  background: transparent;
  line-height: 1.55;
  resize: none;
  outline: none;
}
.form-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--line);
}
.hint {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  color: var(--ink-faint);
  font-size: var(--text-sm);
}
.hint-secondary {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.hint-sep { margin-inline: 2px; color: var(--line-strong); }
.kbd-plus { font-size: var(--text-sm); color: var(--ink-faint); }
.kbd {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border: 1px solid var(--line-strong);
  border-bottom-width: 2px;
  border-radius: 5px;
  background: var(--paper);
  color: var(--ink-dim);
  font-family: var(--sans);
  font-size: var(--text-sm);
  font-weight: 500;
  line-height: 1.3;
}
.submit-arrow {
  display: inline-block;
  transition: transform .18s var(--ease);
}
.submit-btn:hover:enabled .submit-arrow { transform: translate(2px, -2px); }

.examples {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  padding-top: 14px;
}
.example {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 8px 14px;
  border: 1px solid var(--line-strong);
  border-radius: 10px;
  background: var(--sheet);
  color: var(--ink-dim);
  font-size: var(--text-sm);
  line-height: 1.45;
  text-align: left;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  transition: border-color .18s var(--ease), background-color .18s var(--ease), color .18s var(--ease), box-shadow .18s var(--ease), transform .18s var(--ease);
}
.example-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
}
.example-dot.ok { background: var(--teal); }
.example-dot.cross { background: var(--accent); }
.example-label {
  font-weight: 600;
  color: var(--accent);
  white-space: nowrap;
}
.example-dot.ok + .example-label { color: var(--teal); }
.example-sep { color: var(--ink-faint); }
.example-q { color: var(--ink); }
.example-arrow {
  margin-left: 2px;
  color: var(--ink-faint);
  transition: color .18s var(--ease), transform .18s var(--ease);
}
.example:hover:enabled {
  border-color: var(--accent);
  background: var(--sheet);
  box-shadow: 0 6px 16px -6px rgba(15, 41, 66, 0.16);
  transform: translateY(-1px);
}
.example:hover:enabled .example-arrow {
  color: var(--accent);
  transform: translate(1px, -1px);
}
.example:active:enabled { transform: translateY(0); }
.example:disabled { opacity: 0.55; }

@media (max-width: 600px) {
  .hint-secondary { display: none; }
  .examples {
    display: grid;
    grid-template-columns: 1fr;
    gap: 8px;
  }
  .example {
    width: 100%;
    gap: 6px;
    padding: 10px 12px;
  }
  .example-arrow { margin-left: auto; }
}
</style>
