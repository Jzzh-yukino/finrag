<script setup lang="ts">
// 答案纸面：终态显示耗时、引用数和答案修订次数。
// 复制按钮：答案可一键复制（金融场景要粘进报告里），剪贴板不可用时静默降级。
// 注意：streamed 是最新一份全量快照（reducer 的快照语义，见 services/reducer.ts 注释）——
// 流式中继帧到达即整体刷新，不是字符串拼接。
import { computed, ref } from 'vue'
import MarkdownBlock from './MarkdownBlock.vue'

const props = defineProps<{
  content: string
  streaming: boolean
  totalMs?: number
  citationCount: number
  retryCount: number
}>()
const emit = defineEmits<{ selectCitation: [citationId: string] }>()
const copied = ref(false)

const meta = computed(() => {
  const items: string[] = []
  if (props.totalMs != null) items.push(props.totalMs + ' ms')
  if (props.citationCount > 0) items.push('引用 × ' + props.citationCount)
  if (props.retryCount > 0) items.push('答案修订 ' + props.retryCount + ' 次')
  return items
})

async function copy() {
  try {
    await navigator.clipboard.writeText(props.content)
    copied.value = true
    setTimeout(() => { copied.value = false }, 1500)
  } catch {
    /* 剪贴板不可用（非安全上下文）：静默 */
  }
}
</script>

<template>
  <div class="card answer rise">
    <div class="answer-head">
      <h3>答案</h3>
      <span class="meta">
        <span v-for="m in meta" :key="m" class="meta-item">{{ m }}</span>
        <span v-if="streaming" class="hint">生成中<span class="stream-caret" /></span>
      </span>
      <button type="button" class="btn btn-sm copy-btn" :class="{ copied }" :disabled="streaming" @click="copy">
        <svg v-if="!copied" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <rect x="9" y="9" width="13" height="13" rx="2" />
          <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
        </svg>
        <svg v-else width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="m20 6-11 11-5-5" />
        </svg>
        {{ copied ? '已复制 ✓' : '复制' }}
      </button>
    </div>
    <MarkdownBlock :content="content" @select-citation="emit('selectCitation', $event)" />
  </div>
</template>

<style scoped>
.answer {
  border-color: rgba(15, 41, 66, 0.13);
  box-shadow: var(--shadow-elevated);
}
.answer-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding-bottom: 13px;
  margin-bottom: 18px;
  border-bottom: 1px solid var(--line);
}
.meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin-left: auto;
  font-size: var(--text-sm);
  color: var(--ink-dim);
}
.meta-item + .meta-item::before {
  content: '·';
  margin-right: 10px;
  color: var(--ink-faint);
}
.hint { color: var(--gold); font-weight: 500; }
.stream-caret {
  display: inline-block;
  width: 2px;
  height: 1em;
  margin-left: 4px;
  vertical-align: middle;
  background: var(--accent);
  animation: pulse 1s ease-in-out infinite;
}
.copy-btn.copied {
  color: var(--teal);
  border-color: var(--teal-border);
  background: var(--teal-soft);
}
</style>
