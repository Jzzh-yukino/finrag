<script setup lang="ts">
// 校验明细：事实级证据链逐论断裁定——支持可点击 [cN] 引用联动、
// 决策与失败分类徽标、中文核验理由与计算操作数溯源芯片条。
import { computed } from 'vue'
import { failureClassLabel } from '@/services/traces'
import {
  citationIdsFor,
  decisionLabel,
  formatEvidenceLocation,
  formatOperand,
  isVerdictNonClaim,
  summarizeVerdicts,
  verdictMark,
  verdictTone,
} from '@/services/verdicts'
import type { Verdict } from '@/types/events'

const props = defineProps<{ verdicts: Verdict[]; availableIds?: string[] }>()
const available = (id: string) => props.availableIds?.includes(id) ?? true
const emit = defineEmits<{ selectCitation: [citationId: string] }>()

const summary = computed(() => summarizeVerdicts(props.verdicts))
const passed = computed(() => summary.value.passed)
const allPassed = computed(() => summary.value.allPassed)
</script>

<template>
  <div v-if="verdicts.length > 0" class="card verdicts">
    <div class="panel-head">
      <h3>引用校验明细</h3>
      <span :class="allPassed ? 'passed' : 'failed'">{{ passed }}/{{ verdicts.length }} 通过</span>
    </div>
    <div v-for="(v, i) in verdicts" :key="v.claim_id || i" class="verdict" :class="verdictTone(v)">
      <span class="mark" aria-hidden="true">{{ verdictMark(v) }}</span>
      <div class="body">
        <p class="claim">{{ v.claim }}</p>
        <div class="meta">
          <template v-if="citationIdsFor(v).length > 0">
            <button
              v-for="cid in citationIdsFor(v)"
              :key="cid"
              type="button"
              class="cid-btn"
              :disabled="!available(cid)"
              :title="available(cid) ? `定位引用 [${cid}]` : '该证据未发布，无法定位'"
              @click="emit('selectCitation', cid)"
            >
              [{{ cid }}]{{ available(cid) ? '' : ' 未发布' }}
            </button>
          </template>
          <span v-else class="cid">无引用</span>

          <span v-if="v.decision" class="tag-pill" :class="v.decision">
            {{ decisionLabel(v.decision) }}
          </span>
          <span v-if="v.failure_class" class="tag-pill failure">
            {{ failureClassLabel(v.failure_class) }}
          </span>

          <span v-if="v.missing.length > 0" class="missing">缺失证据：{{ v.missing.join('、') }}</span>
          <span v-else-if="isVerdictNonClaim(v)" class="neutral-note">过渡或说明句</span>
          <span v-else-if="v.supported && !v.reason" class="en">证据词面支持</span>
          <span v-else-if="!v.supported && !v.reason" class="missing">缺失证据</span>
        </div>

        <p v-if="v.reason" class="reason">{{ v.reason }}</p>

        <div v-if="v.operands?.length" class="operands-strip" aria-label="计算操作数溯源">
          <template v-for="(op, idx) in v.operands" :key="idx">
            <button
              v-if="op.citation_id && available(op.citation_id)"
              type="button"
              class="operand-chip clickable"
              :title="`定位 [${op.citation_id}] 原文`"
              @click="emit('selectCitation', op.citation_id)"
            >
              <span>{{ formatOperand(op) }}</span>
              <span class="op-cid">[{{ op.citation_id }}]</span>
            </button>
            <span v-else class="operand-chip">
              <span>{{ formatOperand(op) }}</span>
            </span>
          </template>
        </div>

        <div v-if="v.evidence_locations?.length" class="locations-strip" aria-label="证据原文位置">
          <template v-for="(loc, idx) in v.evidence_locations" :key="idx">
            <button
              v-if="loc.citation_id && available(loc.citation_id)"
              type="button"
              class="loc-chip clickable"
              :title="`定位 [${loc.citation_id}] 原页`"
              @click="emit('selectCitation', loc.citation_id)"
            >
              <span>{{ formatEvidenceLocation(loc) }}</span>
              <span class="op-cid">[{{ loc.citation_id }}]</span>
            </button>
            <span v-else class="loc-chip">
              <span>{{ formatEvidenceLocation(loc) }}</span>
            </span>
          </template>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.cid-btn:disabled { cursor: default; color: var(--ink-dim); text-decoration: none; }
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
.neutral .mark { background: var(--paper-2); border: 1px solid var(--line); color: var(--ink-dim); }
.bad .mark { background: var(--red-soft); border: 1px solid var(--red-border); color: var(--red); }
.neutral-note { color: var(--ink-dim); }
.en, .panel-head .passed { color: var(--teal); }
.missing, .panel-head .failed { color: var(--red); }
.body { flex: 1; min-width: 0; }
.claim { line-height: 1.55; color: var(--ink); }
.meta { display: flex; align-items: center; flex-wrap: wrap; gap: 5px 8px; margin-top: 6px; font-size: var(--text-sm); }
.cid { font-weight: 600; color: var(--accent); }
.cid-btn {
  padding: 1px 6px;
  border: 1px solid var(--accent-ring);
  border-radius: 5px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 0.78rem;
  font-weight: 600;
  line-height: 1.35;
  transition: background-color .15s var(--ease), border-color .15s var(--ease), color .15s var(--ease);
}
.cid-btn:hover {
  background: var(--accent);
  border-color: var(--accent);
  color: #FFFFFF;
}
.tag-pill {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 0.74rem;
  font-weight: 600;
  background: var(--paper-2);
  color: var(--ink-dim);
}
.tag-pill.supported { background: var(--teal-soft); color: var(--teal); border: 1px solid var(--teal-border); }
.tag-pill.contradicted, .tag-pill.missing, .tag-pill.failure {
  background: var(--red-soft);
  color: var(--red);
  border: 1px solid var(--red-border);
}
.reason {
  margin-top: 6px;
  font-size: var(--text-sm);
  line-height: 1.5;
  color: var(--ink-dim);
}
.operands-strip,
.locations-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.operand-chip,
.loc-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 6px;
  border: 1px solid var(--line-strong);
  background: var(--paper);
  color: var(--ink-dim);
  font-size: 0.76rem;
  line-height: 1.4;
}
.loc-chip {
  border-color: var(--gold-border);
  background: var(--gold-soft);
  color: var(--gold);
}
.operand-chip.clickable,
.loc-chip.clickable {
  cursor: pointer;
  transition: border-color .15s var(--ease), background-color .15s var(--ease), color .15s var(--ease);
}
.operand-chip.clickable:hover {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--accent);
}
.loc-chip.clickable:hover {
  border-color: var(--gold);
  background: var(--gold);
  color: #FFFFFF;
}
.loc-chip.clickable:hover .op-cid { color: #FFFFFF; }
.op-cid { font-weight: 600; color: var(--accent); }
</style>
