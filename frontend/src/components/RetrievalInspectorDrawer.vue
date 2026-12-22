<script setup lang="ts">
// 单次「检索透视」抽屉：展示本次问答的路由、Token、上下文保险丝、节点耗时瀑布流、
// 混合检索命中明细与答案审核摘要。默认折叠，不打扰普通阅读。
import { computed, onMounted, onUnmounted } from 'vue'
import {
  answerStanceLabel,
  chunkKindLabel,
  hasProseQuota as checkProseQuota,
  hasRetrievalConstraints as checkRetrievalConstraints,
  lexicalModeLabel,
  planOpLabel,
  planStatusLabel,
  retrievalStrategyLabel,
  retrievalViaLabel,
  reviewCoverageLabel,
  type AskState,
} from '@/services/reducer'
import { formatLatency, totalLatency } from '@/services/timeline'
import {
  buildWaterfallRows,
  failureClassLabel,
  formatCount,
  formatTokenCount,
  reviewUnavailableReasonLabel,
  routeLabel,
} from '@/services/traces'

const props = defineProps<{
  open: boolean
  state: AskState
}>()

const emit = defineEmits<{ close: [] }>()

const timelineRows = computed(() => buildWaterfallRows(props.state.timeline))
const effectiveTotalMs = computed(
  () => props.state.totalMs ?? totalLatency(timelineRows.value),
)

const isMockUsage = computed(() => {
  const u = props.state.usage
  return Boolean(u && u.prompt_tokens === 0 && u.completion_tokens === 0 && u.total_tokens === 0)
})

const hasRetrievalConstraints = computed(() =>
  checkRetrievalConstraints(props.state.retrievalMeta),
)
const hasProseQuota = computed(() =>
  checkProseQuota(props.state.retrievalMeta),
)

const opLabel = planOpLabel
const strategyLabel = retrievalStrategyLabel
const coverageLabel = reviewCoverageLabel
const viaLabel = retrievalViaLabel
const lexModeLabel = lexicalModeLabel
const stanceLabel = answerStanceLabel
const kindLabel = chunkKindLabel
const reviewReasonLabel = reviewUnavailableReasonLabel

const isSparseLexical = computed(
  () => props.state.retrievalMeta?.lexical_mode === 'bge_m3_sparse',
)
const secondHitLabel = computed(() => (isSparseLexical.value ? 'Sparse 命中' : 'BM25 命中'))
const secondHitCount = computed(() => {
  const meta = props.state.retrievalMeta
  if (!meta) return 0
  return isSparseLexical.value
    ? (meta.sparse_hits ?? meta.keyword_hits ?? 0)
    : (meta.keyword_hits ?? 0)
})

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && props.open) emit('close')
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div
    v-if="open"
    class="inspector-backdrop"
    role="dialog"
    aria-modal="true"
    aria-label="检索透视"
  >
    <div class="inspector-scrim" @click="emit('close')" />
    <aside class="inspector-drawer rise">
      <header class="drawer-head">
        <div class="drawer-title">
          <span class="drawer-badge">检索透视</span>
          <h3>单轮执行与证据链路</h3>
        </div>
        <button type="button" class="btn btn-sm" aria-label="关闭检索透视" @click="emit('close')">
          关闭
        </button>
      </header>

      <div class="drawer-body">
        <!-- 1. 执行概览 -->
        <section class="panel-section">
          <div class="section-head">
            <h4>执行概览</h4>
            <span class="route-pill" :class="state.route || 'default'">
              {{ routeLabel(state.route) }}
            </span>
          </div>

          <div class="overview-grid">
            <div class="stat-tile">
              <span class="stat-label">总耗时</span>
              <strong class="stat-value">{{ formatLatency(effectiveTotalMs) }}</strong>
            </div>

            <div class="stat-tile">
              <span class="stat-label">LLM 调用与 Token</span>
              <template v-if="state.usage">
                <strong class="stat-value">
                  {{ state.usage.llm_calls }} 次 ·
                  <span v-if="isMockUsage" class="mock-tag">本地 Mock / 0 Token</span>
                  <span v-else>{{ formatTokenCount(state.usage.total_tokens) }} Token</span>
                </strong>
                <span v-if="!isMockUsage" class="stat-sub">
                  Prompt {{ formatTokenCount(state.usage.prompt_tokens) }} / Completion
                  {{ formatTokenCount(state.usage.completion_tokens) }}
                </span>
              </template>
              <strong v-else class="stat-value muted">等待终态统计…</strong>
            </div>

            <div v-if="state.contextMeta" class="stat-tile wide">
              <div class="stat-row">
                <span class="stat-label">生成上下文预算</span>
                <span
                  v-if="state.contextMeta.context_truncated"
                  class="warn-pill"
                >
                  已触发保险丝裁剪
                </span>
              </div>
              <strong class="stat-value">
                {{ formatCount(state.contextMeta.context_chars ?? 0) }} 字符
                <template v-if="state.contextMeta.kept_chunks != null">
                  · 保留 {{ state.contextMeta.kept_chunks }} 块
                </template>
                <template v-if="state.contextMeta.dropped_chunks">
                  · 丢弃 {{ state.contextMeta.dropped_chunks }} 块
                </template>
              </strong>
            </div>
          </div>
        </section>

        <!-- 2. 执行计划（Planner DAG） -->
        <section v-if="state.plan?.steps?.length" class="panel-section">
          <div class="section-head">
            <h4>执行计划（Planner DAG）</h4>
            <span class="chip planner-chip">
              {{ state.plan.mode === 'fast_path' ? '快速路径' : 'DAG 复合规划' }} · {{ state.plan.steps.length }} 步
            </span>
          </div>
          <ol class="plan-steps">
            <li v-for="(step, idx) in state.plan.steps" :key="step.step_id || idx" class="plan-step">
              <span class="step-idx">{{ step.step_id || `s${idx + 1}` }}</span>
              <span class="step-op">{{ opLabel(step.op) }}</span>
              <span class="step-desc">{{ step.description }}</span>
              <span class="step-status" :class="step.status">{{ planStatusLabel(step.status) }}</span>
              <span v-if="step.latency_ms != null" class="step-ms">{{ formatLatency(step.latency_ms) }}</span>
            </li>
          </ol>
        </section>

        <!-- 3. 节点耗时瀑布流 -->
        <section v-if="timelineRows.length > 0" class="panel-section">
          <div class="section-head">
            <h4>节点耗时瀑布流</h4>
            <span class="section-meta">{{ timelineRows.length }} 步</span>
          </div>
          <ol class="waterfall">
            <li v-for="row in timelineRows" :key="row.key" class="wf-row">
              <div class="wf-name">
                <span>{{ row.label }}</span>
                <span v-if="row.attempt > 1" class="wf-retry">×{{ row.attempt }}</span>
              </div>
              <div class="wf-track" aria-hidden="true">
                <div class="wf-bar" :class="row.tone" :style="{ width: row.pct + '%' }" />
              </div>
              <span class="wf-ms">{{ formatLatency(row.latency_ms) }}</span>
            </li>
          </ol>
        </section>

        <!-- 3. 检索命中明细 -->
        <section v-if="state.retrievalMeta" class="panel-section">
          <div class="section-head">
            <h4>检索命中明细</h4>
            <div class="meta-pills">
              <span class="chip">{{ strategyLabel(state.retrievalMeta.strategy) }}</span>
              <span
                v-if="state.retrievalMeta.lexical_mode"
                class="chip lexical-chip"
                :class="state.retrievalMeta.lexical_mode"
              >
                {{ lexModeLabel(state.retrievalMeta.lexical_mode) }}
              </span>
              <span
                v-if="state.retrievalMeta.embedding_model"
                class="chip model-chip"
                :title="state.retrievalMeta.embedding_backend || undefined"
              >
                向量：{{ state.retrievalMeta.embedding_model }}
              </span>
              <span
                v-if="state.retrievalMeta.rerank_model"
                class="chip model-chip"
              >
                重排：{{ state.retrievalMeta.rerank_model }}
              </span>
              <span
                class="chip"
                :class="state.retrievalMeta.anchor ? 'anchor-on' : 'anchor-off'"
              >
                {{
                  state.retrievalMeta.anchor
                    ? `实体锚定：${state.retrievalMeta.anchor}`
                    : '未触发实体锚定'
                }}
              </span>
              <span v-if="hasProseQuota" class="chip prose-quota-chip">
                <template
                  v-if="
                    state.retrievalMeta.prose_chunks != null ||
                    state.retrievalMeta.table_chunks != null
                  "
                >
                  正文优先配额：正文 {{ state.retrievalMeta.prose_chunks ?? 0 }} / 表格
                  {{ state.retrievalMeta.table_chunks ?? 0 }}
                </template>
                <template v-else>正文优先配额</template>
              </span>
              <span
                v-if="(state.retrievalMeta.raw_table_hits ?? 0) > 0"
                class="chip raw-table-chip"
              >
                原表块命中 {{ state.retrievalMeta.raw_table_hits }}
              </span>
            </div>
          </div>

          <div v-if="hasRetrievalConstraints" class="constraints-box">
            <div class="constraints-row">
              <span
                v-if="state.retrievalMeta.filters_applied?.as_of_date"
                class="chip constraint-chip"
              >
                时点约束 ≤ {{ state.retrievalMeta.filters_applied.as_of_date }}
              </span>
              <span
                v-if="state.retrievalMeta.filters_applied?.companies?.length"
                class="chip constraint-chip"
              >
                公司：{{ state.retrievalMeta.filters_applied.companies.join('、') }}
              </span>
              <span
                v-if="state.retrievalMeta.filters_applied?.industries?.length"
                class="chip constraint-chip"
              >
                行业：{{ state.retrievalMeta.filters_applied.industries.join('、') }}
              </span>
              <span
                v-if="state.retrievalMeta.filters_applied?.years?.length"
                class="chip constraint-chip"
              >
                年份：{{ state.retrievalMeta.filters_applied.years.join('、') }}
              </span>
              <span
                v-if="state.retrievalMeta.fallback_level === 'relaxed_year'"
                class="warn-pill"
              >
                已触发年份回退（放宽年度硬过滤）
              </span>
              <span
                v-else-if="state.retrievalMeta.fallback_level && state.retrievalMeta.fallback_level !== 'none'"
                class="warn-pill"
              >
                检索回退：{{ state.retrievalMeta.fallback_level }}
              </span>
            </div>
            <div v-if="state.retrievalMeta.per_entity_counts && Object.keys(state.retrievalMeta.per_entity_counts).length" class="quota-row">
              <span class="quota-title">分实体召回配额：</span>
              <span
                v-for="(cnt, entity) in state.retrievalMeta.per_entity_counts"
                :key="entity"
                class="chip quota-chip"
              >
                {{ entity }} {{ cnt }} 条
              </span>
            </div>
          </div>

          <div class="hit-counts">
            <div class="hit-box">
              <span>向量命中</span>
              <b>{{ state.retrievalMeta.vector_hits ?? 0 }}</b>
            </div>
            <div class="hit-box">
              <span>{{ secondHitLabel }}</span>
              <b>{{ secondHitCount }}</b>
            </div>
            <div class="hit-box">
              <span>双路命中</span>
              <b>{{ state.retrievalMeta.both_hits ?? 0 }}</b>
            </div>
          </div>

          <div v-if="state.retrievalMeta.items?.length" class="evidence-table-wrap">
            <table class="evidence-table">
              <thead>
                <tr>
                  <th>编号</th>
                  <th>来源与章节</th>
                  <th>召回路径</th>
                  <th>锚定</th>
                  <th class="num">得分</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in state.retrievalMeta.items" :key="item.citation_id">
                  <td><span class="cid">[{{ item.citation_id }}]</span></td>
                  <td>
                    <div class="ev-src-row">
                      <span class="ev-src">{{ item.source }}</span>
                      <span
                        v-if="kindLabel(item.kind)"
                        class="kind-tag"
                        :class="item.kind"
                      >
                        {{ kindLabel(item.kind) }}
                      </span>
                    </div>
                    <div v-if="item.section_path" class="ev-sec">{{ item.section_path }}</div>
                  </td>
                  <td>
                    <div class="via-tags">
                      <span
                        v-for="v in item.via"
                        :key="v"
                        class="via-tag"
                        :class="v.toLowerCase()"
                      >
                        {{ viaLabel(v) }}
                      </span>
                    </div>
                  </td>
                  <td>
                    <span v-if="item.anchor_hit" class="anchor-hit">命中</span>
                    <span v-else class="muted">—</span>
                  </td>
                  <td class="num">
                    <div class="fused-score">{{ item.score.toFixed(4) }}</div>
                    <div v-if="item.rerank_score != null" class="rerank-score">
                      精排 {{ item.rerank_score.toFixed(4) }}
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <!-- 5. 答案校验 -->
        <section v-if="state.reviewMeta" class="panel-section">
          <div class="section-head">
            <h4>答案校验</h4>
            <div class="meta-pills">
              <span
                v-if="state.reviewMeta.answer_stance"
                class="chip stance-chip"
                :class="state.reviewMeta.answer_stance === 'declined_missing_evidence' ? 'declined' : 'ok'"
              >
                {{ stanceLabel(state.reviewMeta.answer_stance) }}
              </span>
              <span
                v-if="state.reviewMeta.failure_class"
                class="chip failure-chip"
              >
                {{ failureClassLabel(state.reviewMeta.failure_class) }}
              </span>
              <span
                v-if="state.reviewMeta.review_unavailable_reason"
                class="chip failure-chip"
              >
                {{ reviewReasonLabel(state.reviewMeta.review_unavailable_reason) }}
              </span>
              <span
                v-if="state.reviewMeta.review_retries"
                class="chip warn"
              >
                审核重试 {{ state.reviewMeta.review_retries }} 次
              </span>
              <span
                v-if="state.reviewMeta.re_retrieved"
                class="chip warn"
              >
                已触发缺口补检<template v-if="state.reviewMeta.new_evidence_count != null">（新增 {{ state.reviewMeta.new_evidence_count }} 条）</template>
              </span>
              <span
                class="chip"
                :class="state.reviewMeta.revised ? 'warn' : 'ok'"
              >
                {{ state.reviewMeta.revised ? '已触发修订' : '无需修订' }}
              </span>
            </div>
          </div>
          <div class="review-grid">
            <div class="stat-tile">
              <span class="stat-label">证据覆盖度</span>
              <strong class="stat-value">{{ coverageLabel(state.reviewMeta.coverage) }}</strong>
            </div>
            <div class="stat-tile">
              <span class="stat-label">论断核验</span>
              <strong class="stat-value">
                支持 {{ state.reviewMeta.supported_count ?? 0 }} / 问题
                {{ state.reviewMeta.issue_count ?? 0 }}
                <template v-if="state.reviewMeta.verdict_count != null">
                  （共 {{ state.reviewMeta.verdict_count }} 条）
                </template>
              </strong>
            </div>
            <div v-if="state.reviewMeta.answer_stance" class="stat-tile wide">
              <span class="stat-label">作答立场</span>
              <strong
                class="stat-value stance-text"
                :class="state.reviewMeta.answer_stance === 'declined_missing_evidence' ? 'declined' : 'ok'"
              >
                {{ stanceLabel(state.reviewMeta.answer_stance) }}
              </strong>
            </div>
            <div v-if="state.reviewMeta.re_retrieved !== undefined || state.reviewMeta.failure_class" class="stat-tile wide">
              <span class="stat-label">审核归因与补检</span>
              <strong class="stat-value">
                <template v-if="state.reviewMeta.failure_class">
                  分类：{{ failureClassLabel(state.reviewMeta.failure_class) }}
                </template>
                <template v-if="state.reviewMeta.failure_class && state.reviewMeta.re_retrieved !== undefined"> · </template>
                <template v-if="state.reviewMeta.re_retrieved !== undefined">
                  {{ state.reviewMeta.re_retrieved ? '已执行定向补检' : '未触发补检' }}
                  <template v-if="state.reviewMeta.re_retrieved && state.reviewMeta.new_evidence_count != null">
                    （新增证据 {{ state.reviewMeta.new_evidence_count }} 条）
                  </template>
                </template>
              </strong>
            </div>
          </div>
          <p v-if="state.reviewMeta.review_incomplete" class="review-incomplete-note">
            注：答案校验未完成，部分论断待人工复核<template v-if="state.reviewMeta.review_unavailable_reason">（原因：{{ reviewReasonLabel(state.reviewMeta.review_unavailable_reason) }}）</template><template v-if="state.reviewMeta.review_retries">，已重试 {{ state.reviewMeta.review_retries }} 次</template>。
          </p>
        </section>
      </div>
    </aside>
  </div>
</template>

<style scoped>
.inspector-backdrop {
  position: fixed;
  inset: 0;
  z-index: 55;
  display: flex;
  justify-content: flex-end;
}
.inspector-scrim {
  position: absolute;
  inset: 0;
  background: rgba(15, 23, 42, 0.34);
  backdrop-filter: blur(2px);
}
.inspector-drawer {
  position: relative;
  z-index: 1;
  width: min(640px, 94vw);
  height: 100dvh;
  display: flex;
  flex-direction: column;
  background: var(--sheet);
  border-left: 1px solid var(--line-strong);
  box-shadow: -12px 0 38px rgba(15, 23, 42, 0.16);
}
.drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 18px;
  border-bottom: 1px solid var(--line);
}
.drawer-title {
  display: flex;
  align-items: center;
  gap: 10px;
}
.drawer-badge {
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-ring);
  color: var(--accent);
  font-size: var(--text-sm);
  font-weight: 600;
}
.drawer-title h3 { font-size: 1rem; color: var(--ink); }
.drawer-body {
  flex: 1;
  overflow-y: auto;
  padding: 18px;
  display: grid;
  gap: 18px;
  align-content: start;
  background: var(--paper);
}
.panel-section {
  background: var(--sheet);
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  padding: 15px 16px;
  display: grid;
  gap: 12px;
}
.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}
.section-head h4 {
  margin: 0;
  font: 600 0.95rem/1.4 var(--serif);
  color: var(--ink);
}
.section-meta { font-size: var(--text-sm); color: var(--ink-dim); }
.route-pill {
  padding: 2px 10px;
  border-radius: 999px;
  font-size: var(--text-sm);
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent-ring);
}
.route-pill.disclosure { background: var(--teal-soft); color: var(--teal); border-color: var(--teal-border); }
.route-pill.aggregate { background: var(--gold-soft); color: var(--gold); border-color: var(--gold-border); }
.route-pill.planner { background: rgba(79, 70, 229, 0.1); color: #4f46e5; border-color: rgba(79, 70, 229, 0.25); }

.plan-steps {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 8px;
}
.plan-step {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 8px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line);
  background: var(--paper);
  font-size: var(--text-sm);
}
.step-idx {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 0.74rem;
  font-weight: 700;
}
.step-op {
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(79, 70, 229, 0.09);
  color: #4f46e5;
  font-size: 0.74rem;
  font-weight: 600;
}
.step-desc { flex: 1; min-width: 14ch; color: var(--ink); }
.step-status {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 0.73rem;
  font-weight: 600;
  background: var(--paper-2);
  color: var(--ink-dim);
}
.step-status.done { background: var(--teal-soft); color: var(--teal); }
.step-status.running { background: var(--gold-soft); color: var(--gold); }
.step-status.failed { background: var(--red-soft); color: var(--red); }
.step-ms { color: var(--ink-dim); font-size: 0.76rem; font-weight: 500; }

.constraints-box {
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--line);
  background: var(--paper);
  display: grid;
  gap: 8px;
}
.constraints-row, .quota-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.quota-title { font-size: 0.76rem; color: var(--ink-dim); font-weight: 500; }
.chip.constraint-chip {
  background: var(--sheet);
  border: 1px solid var(--line-strong);
  color: var(--ink);
}
.chip.quota-chip {
  background: var(--accent-soft);
  border: 1px solid var(--accent-ring);
  color: var(--accent);
}
.chip.planner-chip {
  background: rgba(79, 70, 229, 0.1);
  color: #4f46e5;
  border: 1px solid rgba(79, 70, 229, 0.24);
}
.chip.failure-chip {
  background: var(--red-soft);
  color: var(--red);
  border: 1px solid var(--red-border);
}
.chip.prose-quota-chip {
  background: rgba(109, 40, 217, 0.08);
  color: #6d28d9;
  border: 1px solid rgba(109, 40, 217, 0.24);
}
.chip.raw-table-chip {
  background: var(--teal-soft);
  color: var(--teal);
  border: 1px solid var(--teal-border);
}

.overview-grid, .review-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.stat-tile {
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: var(--paper);
  border: 1px solid var(--line);
  display: grid;
  gap: 4px;
}
.stat-tile.wide { grid-column: 1 / -1; }
.stat-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.stat-label { font-size: 0.78rem; color: var(--ink-dim); }
.stat-value { font-size: var(--text-sm); color: var(--ink); font-weight: 600; }
.stat-sub { font-size: 0.76rem; color: var(--ink-dim); }
.mock-tag { color: var(--ink-dim); font-weight: 500; }
.muted { color: var(--ink-faint); font-weight: 400; }
.warn-pill {
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--gold-soft);
  border: 1px solid var(--gold-border);
  color: var(--gold);
  font-size: 0.75rem;
  font-weight: 600;
}

.waterfall {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 9px;
}
.wf-row {
  display: grid;
  grid-template-columns: 112px 1fr 60px;
  align-items: center;
  gap: 10px;
  font-size: var(--text-sm);
}
.wf-name { display: flex; align-items: center; gap: 5px; color: var(--ink); font-weight: 500; }
.wf-retry {
  padding: 0 5px;
  border-radius: 999px;
  background: var(--gold-soft);
  color: var(--gold);
  font-size: 0.72rem;
  font-weight: 600;
}
.wf-track {
  height: 8px;
  border-radius: 999px;
  background: var(--paper-2);
  overflow: hidden;
}
.wf-bar {
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
}
.wf-bar.teal { background: var(--teal); }
.wf-bar.violet { background: #4f46e5; }
.wf-bar.gold, .wf-bar.warn { background: var(--gold); }
.wf-ms { text-align: right; color: var(--ink-dim); font-weight: 500; }

.meta-pills { display: flex; flex-wrap: wrap; gap: 6px; }
.chip {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 0.76rem;
  font-weight: 500;
  background: var(--paper-2);
  color: var(--ink-dim);
}
.chip.anchor-on, .chip.ok { background: var(--teal-soft); color: var(--teal); border: 1px solid var(--teal-border); }
.chip.warn { background: var(--gold-soft); color: var(--gold); border: 1px solid var(--gold-border); }
.chip.declined { background: var(--red-soft); color: var(--red); border: 1px solid var(--red-border); }
.chip.lexical-chip.bge_m3_sparse {
  background: rgba(109, 40, 217, 0.09);
  color: #6d28d9;
  border: 1px solid rgba(109, 40, 217, 0.24);
}
.chip.lexical-chip.bm25 {
  background: var(--gold-soft);
  color: var(--gold);
  border: 1px solid var(--gold-border);
}
.chip.model-chip {
  background: var(--sheet);
  color: var(--ink-dim);
  border: 1px solid var(--line-strong);
  font-family: ui-monospace, Consolas, monospace;
  font-size: 0.72rem;
}
.stance-text.ok { color: var(--teal); }
.stance-text.declined { color: var(--red); }

.hit-counts {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.hit-box {
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--paper);
  border: 1px solid var(--line);
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  font-size: var(--text-sm);
}
.hit-box span { color: var(--ink-dim); }
.hit-box b { color: var(--accent); font-size: 0.95rem; }

.evidence-table-wrap { overflow-x: auto; }
.evidence-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.8rem;
}
.evidence-table th, .evidence-table td {
  padding: 7px 8px;
  border-bottom: 1px solid var(--line);
  text-align: left;
  vertical-align: top;
}
.evidence-table th {
  color: var(--ink-dim);
  font-weight: 600;
  background: var(--paper);
}
.evidence-table th.num, .evidence-table td.num { text-align: right; }
.cid { font-weight: 700; color: var(--accent); }
.ev-src-row { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.ev-src { font-weight: 500; color: var(--ink); }
.ev-sec { font-size: 0.75rem; color: var(--ink-dim); }
.kind-tag {
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 0.7rem;
  font-weight: 600;
  background: var(--paper-2);
  color: var(--ink-dim);
  white-space: nowrap;
}
.kind-tag.raw_table {
  background: var(--teal-soft);
  color: var(--teal);
  border: 1px solid var(--teal-border);
}
.kind-tag.table {
  background: var(--accent-soft);
  color: var(--accent);
}
.kind-tag.text {
  background: var(--paper-2);
  color: var(--ink-dim);
}
.via-tags { display: flex; flex-wrap: wrap; gap: 4px; }
.via-tag {
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 0.72rem;
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
}
.via-tag.keyword, .via-tag.bm25 {
  background: var(--gold-soft);
  color: var(--gold);
}
.via-tag.sparse {
  background: rgba(109, 40, 217, 0.1);
  color: #6d28d9;
}
.via-tag.rerank {
  background: var(--teal-soft);
  color: var(--teal);
}
.rerank-score {
  margin-top: 2px;
  font-size: 0.71rem;
  color: var(--teal);
  white-space: nowrap;
}
.anchor-hit {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--teal-soft);
  color: var(--teal);
  font-size: 0.72rem;
  font-weight: 600;
}
.review-incomplete-note {
  font-size: var(--text-sm);
  color: var(--red);
}
@media (max-width: 580px) {
  .overview-grid, .review-grid, .hit-counts { grid-template-columns: 1fr; }
  .wf-row { grid-template-columns: 88px 1fr 54px; }
}
</style>
