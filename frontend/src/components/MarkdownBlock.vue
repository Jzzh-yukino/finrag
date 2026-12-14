<script setup lang="ts">
// 安全渲染 Markdown（LLM 输出按不可信内容处理：marked 转 HTML → DOMPurify 消毒）。
// 消毒后再将纯文本中的 [cN] 转为可点击徽标，[cN] 仅匹配严格正则 c\d+，零 XSS 风险。
import { computed } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'

const props = defineProps<{ content: string }>()
const emit = defineEmits<{ selectCitation: [citationId: string] }>()

function linkifyCitations(sanitizedHtml: string): string {
  if (typeof document === 'undefined') return sanitizedHtml
  const container = document.createElement('div')
  container.innerHTML = sanitizedHtml
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT)
  const targets: Text[] = []
  let current = walker.nextNode()
  while (current) {
    const textNode = current as Text
    const parent = textNode.parentElement
    if (
      parent &&
      !parent.closest('pre, code, a, button') &&
      /\[c\d+\]/.test(textNode.nodeValue ?? '')
    ) {
      targets.push(textNode)
    }
    current = walker.nextNode()
  }
  for (const textNode of targets) {
    const raw = textNode.nodeValue ?? ''
    const frag = document.createDocumentFragment()
    const re = /\[(c\d+)\]/g
    let lastIdx = 0
    let match: RegExpExecArray | null
    while ((match = re.exec(raw)) !== null) {
      if (match.index > lastIdx) {
        frag.appendChild(document.createTextNode(raw.slice(lastIdx, match.index)))
      }
      const cid = match[1]
      const btn = document.createElement('button')
      btn.type = 'button'
      btn.className = 'cite-chip'
      btn.dataset.cite = cid
      btn.title = `定位引用 [${cid}]`
      btn.textContent = `[${cid}]`
      frag.appendChild(btn)
      lastIdx = re.lastIndex
    }
    if (lastIdx < raw.length) {
      frag.appendChild(document.createTextNode(raw.slice(lastIdx)))
    }
    textNode.replaceWith(frag)
  }
  return container.innerHTML
}

const html = computed(() => {
  const sanitized = DOMPurify.sanitize(
    marked.parse(props.content || '', { async: false }) as string,
  )
  return linkifyCitations(sanitized)
})

function onClick(e: MouseEvent) {
  const target = e.target as HTMLElement | null
  const btn = target?.closest<HTMLButtonElement>('button[data-cite]')
  const cid = btn?.dataset.cite
  if (cid) emit('selectCitation', cid)
}
</script>

<template>
  <!-- eslint-disable-next-line vue/no-v-html -->
  <div class="markdown" @click="onClick" v-html="html" />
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
.markdown :deep(.cite-chip) {
  display: inline-flex;
  align-items: center;
  margin-inline: 2px;
  padding: 0 5px;
  border: 1px solid var(--gold-border);
  border-radius: 5px;
  background: var(--gold-soft);
  color: var(--gold);
  font-size: 0.78em;
  font-weight: 600;
  line-height: 1.5;
  vertical-align: baseline;
  transition: background-color .15s var(--ease), border-color .15s var(--ease), color .15s var(--ease);
}
.markdown :deep(.cite-chip:hover) {
  background: var(--gold);
  border-color: var(--gold);
  color: #FFFFFF;
}
</style>
