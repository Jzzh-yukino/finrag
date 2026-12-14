<script setup lang="ts">
// 引用面板：每个论断的出处（来源报告 / 章节路径 / 相关度 / 原文片段）。
// 相关度用横向占比条可视化——0.83 这种数字不如一根条直观。
import { computed, ref } from 'vue'
import type { Citation, SourceLocation } from '@/types/events'
import { downloadOriginal } from '@/services/api'
import { isPdfCitation } from '@/services/pdf'

const props = defineProps<{
  citations: Citation[]
  activeCitationId?: string | null
}>()
const emit = defineEmits<{ openPdf: [citation: Citation] }>()
// 最高分作为 100% 基准：面板内相对可比，不和外部比绝对
const maxScore = computed(() => Math.max(...props.citations.map((c) => c.score), 0.0001))
const downloadError = ref('')

function position(loc: SourceLocation) {
  const parts = []
  if (loc.page) parts.push('第 ' + loc.page + ' 页')
  if (loc.sheet) parts.push(loc.sheet + (loc.cell ? '!' + loc.cell : ''))
  if (loc.table) parts.push('第 ' + loc.table + ' 张表')
  if (loc.row && loc.column) parts.push('第 ' + loc.row + ' 行、第 ' + loc.column + ' 列')
  if (loc.paragraph) parts.push('段落 ' + loc.paragraph)
  if (loc.image) parts.push('图 ' + loc.image)
  if (!parts.length && loc.block) parts.push('文档区块 ' + loc.block)
  if (loc.bbox) parts.push('区域 ' + loc.bbox.join(', '))
  return parts.join(' · ')
}

async function download(citation: Citation) {
  if (!citation.document_id) return
  downloadError.value = ''
  try {
    await downloadOriginal(citation.document_id, citation.source)
  } catch {
    downloadError.value = '未能下载原件，请稍后重试。'
  }
}
</script>

<template>
  <div v-if="citations.length > 0" class="card citations">
    <div class="panel-head">
      <h3>引用来源</h3>
      <span>共 {{ citations.length }} 条</span>
    </div>
    <div
      v-for="(c, i) in citations"
      :id="'cite-' + c.citation_id"
      :key="c.citation_id"
      class="cite rise"
      :class="{ focused: activeCitationId === c.citation_id }"
    >
      <div class="cite-head">
        <span class="ord">{{ i + 1 }}</span>
        <span class="cid">[{{ c.citation_id }}]</span>
        <span class="src">{{ c.source }}</span>
        <span v-if="c.section_path" class="sec">§ {{ c.section_path }}</span>
        <span class="score">
          相关度 {{ c.score.toFixed(2) }}
          <span class="score-track" aria-hidden="true">
            <span class="score-bar" :style="{ width: Math.round((c.score / maxScore) * 100) + '%' }" />
          </span>
        </span>
      </div>
      <blockquote class="text">{{ c.text }}</blockquote>
      <div v-if="c.location" class="location">
        <div>{{ position(c.location) }}</div>
        <div v-if="c.location.headers?.length">
          表头与口径出处 {{ [...new Set(c.location.headers.map(position).filter(Boolean))].join(' / ') }}
        </div>
        <div v-if="c.document_id" class="loc-actions">
          <button type="button" class="btn btn-sm download-btn" @click="download(c)">
            下载原件
          </button>
          <button
            v-if="isPdfCitation(c)"
            type="button"
            class="btn btn-sm preview-btn"
            @click="emit('openPdf', c)"
          >
            定位原页
          </button>
        </div>
      </div>
    </div>
    <p v-if="downloadError" role="alert">{{ downloadError }}</p>
  </div>
</template>

<style scoped>
.cite { padding-top: 18px; }
.cite + .cite { border-top: 1px solid var(--line); margin-top: 18px; }
.cite-head { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px; }
.ord {
  display: inline-grid;
  place-items: center;
  min-width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--accent-soft);
}
.ord, .cid { font-size: var(--text-sm); font-weight: 600; color: var(--accent); }
.src { font-weight: 600; color: var(--ink); }
.sec, .score, .location { font-size: var(--text-sm); color: var(--ink-dim); }
.score { margin-left: auto; text-align: right; }
.score-track {
  display: block;
  width: 96px;
  height: 5px;
  margin-top: 4px;
  margin-left: auto;
  border-radius: 999px;
  background: var(--paper-2);
  overflow: hidden;
}
.score-bar {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--accent), #255888);
  transition: width .24s var(--ease);
}
.text {
  margin: 14px 0;
  padding: 12px 16px;
  font: var(--text-body)/1.8 var(--serif);
  color: var(--ink);
  background: var(--paper);
  border-left: 3px solid var(--accent);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
}
.location { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 12px; }
.loc-actions { display: inline-flex; align-items: center; gap: 8px; margin-left: auto; }
.download-btn { color: var(--accent); }
.preview-btn {
  color: var(--gold);
  border-color: var(--gold-border);
  background: var(--gold-soft);
}
.preview-btn:hover:enabled {
  background: var(--gold);
  border-color: var(--gold);
  color: #FFFFFF;
}
.cite.focused {
  background: var(--gold-soft);
  border-radius: var(--radius-sm);
  padding: 14px 12px 12px;
  margin-inline: -12px;
}
[role='alert'] { color: var(--red); margin-top: 10px; font-size: var(--text-sm); }
</style>
