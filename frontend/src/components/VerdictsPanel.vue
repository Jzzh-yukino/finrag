<script setup lang="ts">
// 校验明细：verify.py 的逐论断裁定——金融场景"带病输出比拒答危险"，
// 所以每个含数字的论断都必须被证据词面支持，一个不过就整篇拒答。
import { computed } from 'vue'
import type { Verdict } from '@/types/events'

const props = defineProps<{ verdicts: Verdict[] }>()

const passed = computed(() => props.verdicts.filter((v) => v.supported).length)
const allPassed = computed(() => passed.value === props.verdicts.length)
</script>

<template>
  <div v-if="verdicts.length > 0" class="card verdicts">
    <div class="panel-head">
      <h3>引用校验明细</h3>
      <span :class="allPassed ? 'passed' : 'failed'">{{ passed }}/{{ verdicts.length }} 通过</span>
    </div>
    <div v-for="(v, i) in verdicts" :key="i" class="verdict" :class="v.supported ? 'ok' : 'bad'">
      <span class="mark" aria-hidden="true">{{ v.supported ? '✓' : '✗' }}</span>
      <div class="body">
        <p class="claim">{{ v.claim }}</p>
        <p class="meta">
          <span class="cid">{{ v.citation_id || '无引用' }}</span>
          <span v-if="v.missing.length > 0" class="missing">缺失证据：{{ v.missing.join('、') }}</span>
          <span v-else-if="v.supported" class="en">证据词面支持</span>
          <span v-else class="missing">缺失证据</span>
        </p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.verdict { display: flex; align-items: flex-start; gap: 12px; padding-top: 15px; }
.verdict + .verdict { margin-top: 15px; border-top: 1px solid var(--line); }
.mark {
  display: inline-grid;
  place-items: center;
  width: 22px;
  height: 22px;
  margin-top: 1px;
  border-radius: 50%;
  flex: none;
  font-size: var(--text-sm);
  font-weight: 700;
}
.panel-head > span { font-weight: 600; }
.ok .mark { background: var(--teal-soft); border: 1px solid var(--teal-border); color: var(--teal); }
.bad .mark { background: var(--red-soft); border: 1px solid var(--red-border); color: var(--red); }
.en, .panel-head .passed { color: var(--teal); }
.missing, .panel-head .failed { color: var(--red); }
.body { flex: 1; min-width: 0; }
.claim { line-height: 1.55; color: var(--ink); }
.meta { display: flex; flex-wrap: wrap; gap: 4px 10px; margin-top: 5px; font-size: var(--text-sm); }
.cid { font-weight: 600; color: var(--accent); }
</style>
