<script setup lang="ts">
// 安全渲染 Markdown（LLM 输出按不可信内容处理：marked 转 HTML → DOMPurify 消毒）。
import { computed } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'

const props = defineProps<{ content: string }>()
const html = computed(() =>
  DOMPurify.sanitize(marked.parse(props.content || '', { async: false }) as string),
)
</script>

<template>
  <!-- eslint-disable-next-line vue/no-v-html -->
  <div class="markdown" v-html="html" />
</template>

<style scoped>
.markdown { max-width: 66ch; font-size: var(--text-body); line-height: 1.8; overflow-wrap: anywhere; }
.markdown :deep(> * + *) { margin-top: 1em; }
.markdown :deep(:is(h1, h2, h3, h4, h5, h6)) { font: 600 var(--text-heading)/1.4 var(--serif); }
.markdown :deep(table) {
  display: block;
  width: 100%;
  max-width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  border-collapse: collapse;
}
.markdown :deep(:is(th, td)) {
  padding: 9px 14px;
  border-bottom: 1px solid var(--line);
  text-align: start;
  white-space: nowrap;
  overflow-wrap: normal;
}
.markdown :deep(th) {
  background: var(--paper);
  border-top: 1px solid var(--line);
  color: var(--ink-dim);
  font-size: var(--text-sm);
  font-weight: 600;
}
.markdown :deep(tbody tr:hover) { background: rgba(15, 41, 66, 0.025); }
.markdown :deep(code) { padding: 2px 6px; border-radius: 5px; color: var(--accent-deep); background: var(--paper-2); }
.markdown :deep(pre) { padding: 12px 16px; border-radius: var(--radius-sm); background: var(--paper-2); overflow: auto; }
.markdown :deep(pre code) { padding: 0; background: transparent; }
.markdown :deep(blockquote) {
  margin-inline: 0;
  padding: 10px 14px;
  border-left: 3px solid var(--line-strong);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
  background: var(--paper);
  color: var(--ink-dim);
}
.markdown :deep(:is(ul, ol)) { padding-left: 1.5em; }
.markdown :deep(li + li) { margin-top: .35em; }
.markdown :deep(img) { max-width: 100%; }
.markdown :deep(a) { color: var(--accent); text-underline-offset: 3px; }
</style>
