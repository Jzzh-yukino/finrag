<script setup lang="ts">
// 执行时间线：问答图的节点耗时与补偿检索次数一目了然。
// 展示规则在 services/timeline.ts（纯函数，有单测），组件只渲染。
import { computed } from 'vue'
import { buildTimelineRows, formatLatency, totalLatency } from '@/services/timeline'
import type { TimelineEntry } from '@/services/reducer'

const props = defineProps<{ entries: TimelineEntry[] }>()
const rows = computed(() => buildTimelineRows(props.entries))
const total = computed(() => totalLatency(rows.value))
</script>

<template>
  <div v-if="rows.length > 0" class="card timeline">
    <div class="panel-head">
      <h3>执行轨迹</h3>
      <span class="tl-meta">{{ rows.length }} 节点 · 合计 {{ formatLatency(total) }}</span>
    </div>
    <ol class="tl-list">
      <li v-for="row in rows" :key="row.key" class="tl-row">
        <span class="tl-dot" :class="row.tone" :title="row.node" />
        <div class="tl-body">
          <div class="tl-line">
            <span class="tl-label">{{ row.label }}</span>
            <span v-if="row.attempt > 1" class="tl-retry" title="节点执行次数">×{{ row.attempt }}</span>
            <span class="tl-node">{{ row.node }}</span>
            <span class="tl-latency">{{ formatLatency(row.latency_ms) }}</span>
          </div>
          <div v-if="row.detail.length > 0" class="tl-detail">
            <span v-for="[k, v] in row.detail" :key="k" class="tl-pair"><b>{{ k }}</b>{{ v }}</span>
          </div>
        </div>
      </li>
    </ol>
  </div>
</template>

<style scoped>
.tl-list { margin: 0; padding: 16px 0 0; list-style: none; }
.tl-row { position: relative; display: flex; gap: 13px; }
.tl-row + .tl-row { margin-top: 15px; }
.tl-row:not(:last-child)::before {
  content: '';
  position: absolute;
  left: 5px;
  top: 18px;
  bottom: -20px;
  width: 1.5px;
  background: var(--line-strong);
}
.tl-dot {
  position: relative;
  width: 11px;
  height: 11px;
  border-radius: 50%;
  flex: none;
  margin-top: 6px;
  background: var(--accent);
  box-shadow: 0 0 0 3px var(--sheet), 0 0 0 4px var(--line);
}
.tl-dot.teal { background: var(--teal); }
.tl-dot.violet { background: #4f46e5; }
.tl-dot.gold, .tl-dot.warn { background: var(--gold); }
.tl-body { flex: 1; min-width: 0; }
.tl-line, .tl-detail { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
.tl-label { font-weight: 600; color: var(--ink); }
.tl-retry, .tl-node, .tl-latency, .tl-detail { font-size: var(--text-sm); }
.tl-retry {
  padding: 0 7px;
  border-radius: 999px;
  background: var(--gold-soft);
  color: var(--gold);
  font-weight: 600;
}
.tl-node, .tl-pair b { color: var(--ink-faint); }
.tl-latency { margin-left: auto; color: var(--ink-dim); font-weight: 500; }
.tl-detail { margin-top: 4px; column-gap: 12px; color: var(--ink-dim); }
.tl-pair b { margin-right: 5px; font-weight: 500; }
</style>
