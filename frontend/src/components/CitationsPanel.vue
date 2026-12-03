<script setup lang="ts">
// 引用面板：每个论断的出处（来源报告 / 章节路径 / 相关度 / 原文片段）。
// 相关度用横向占比条可视化——0.83 这种数字不如一根条直观。
import { computed, ref } from 'vue'
import Badge from './base/Badge.vue'
import type { Citation, SourceLocation } from '@/types/events'
import { downloadOriginal } from '@/services/api'

const props = defineProps<{ citations: Citation[] }>()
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
      <Badge tone="accent">共 {{ citations.length }} 条</Badge>
    </div>
    <div v-for="(c, i) in citations" :key="c.citation_id" class="cite rise">
      <div class="cite-head">
        <span class="ord">{{ i + 1 }}</span>
        <span class="cid">[{{ c.citation_id }}]</span>
        <span class="src">{{ c.source }}</span>
        <span v-if="c.section_path" class="sec">§ {{ c.section_path }}</span>
        <span class="score">
          相关度 {{ c.score.toFixed(2) }}
          <span class="score-bar" :style="{ width: Math.round((c.score / maxScore) * 100) + '%' }" />
        </span>
      </div>
      <blockquote class="text">{{ c.text }}</blockquote>
      <div v-if="c.location" class="location">
        <div>{{ position(c.location) }}</div>
        <div v-if="c.location.headers?.length">
          表头与口径出处 {{ [...new Set(c.location.headers.map(position).filter(Boolean))].join(' / ') }}
        </div>
        <button v-if="c.document_id" type="button" class="btn btn-ghost btn-sm" @click="download(c)">
          下载原件
        </button>
      </div>
    </div>
    <p v-if="downloadError" role="alert">{{ downloadError }}</p>
  </div>
</template>

<style scoped>
.panel-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
.panel-head h3 {
  margin: 0; font-size: 13px; letter-spacing: 2px; color: var(--accent-deep);
  text-transform: uppercase; font-weight: 700; font-family: var(--serif);
}
.cite {
  border: 1px solid var(--line); border-left: 3px solid var(--accent);
  border-radius: var(--radius-s); padding: 10px 14px; margin-bottom: 10px; background: var(--paper-2);
}
.cite:last-child { margin-bottom: 0; }
.cite-head { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; font-size: 12.5px; }
.ord {
  width: 18px; height: 18px; border-radius: 50%; background: var(--accent); color: #fff;
  display: inline-grid; place-items: center; font-size: 11px; flex: none;
}
.cid { color: var(--accent-deep); font-family: var(--mono); font-weight: 700; }
.src { color: var(--ink); font-weight: 600; }
.sec { color: var(--ink-dim); font-family: var(--mono); font-size: 12px; }
.score {
  margin-left: auto; display: inline-flex; align-items: center; gap: 7px;
  color: var(--teal); font-family: var(--mono); font-size: 12px;
}
.score-bar {
  display: inline-block; height: 6px; min-width: 8px; max-width: 90px;
  background: linear-gradient(90deg, var(--teal), #6db9a5); border-radius: 3px;
}
.text {
  margin: 7px 0 0; font-size: 13px; color: var(--ink-dim); line-height: 1.7;
  border-left: 2px solid var(--line-strong); padding-left: 12px;
  font-family: var(--serif);
}
.location { margin: 8px 0 0 28px; color: var(--ink-dim); font-size: 12px; line-height: 1.6; }
</style>
