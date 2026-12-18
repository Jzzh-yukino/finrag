<script setup lang="ts">
// 运行遥测视图：轻量展示绑定，状态机与格式化逻辑已下沉到 services/traces.ts 与 composables/useTraces.ts。
import { computed, onMounted, ref, watch } from 'vue'
import { useTraces } from '@/composables/useTraces'
import { formatLatency } from '@/services/timeline'
import {
  buildAttributionSections,
  buildWaterfallRows,
  FAILURE_CLASS_LABELS,
  failureClassLabel,
  formatCostUsd,
  formatCount,
  formatPercent,
  formatTokenCount,
  formatTraceTime,
  refusalReasonLabel,
  ROUTE_LABELS,
  routeLabel,
  STATUS_LABELS,
  statusLabel,
  TRACE_PAGE_SIZE,
  TRACE_WINDOW_OPTIONS,
} from '@/services/traces'

const {
  state,
  loading,
  successRate,
  totalRouteCount,
  maxRefusalCount,
  maxFailureCount,
  loadAll,
  setWindow,
  setFilters,
  changePage,
  toggleExpand,
} = useTraces()

const routeFilter = ref('')
const statusFilter = ref('')
const failureClassFilter = ref('')

const routeOptions = Object.entries(ROUTE_LABELS)
const statusOptions = Object.entries(STATUS_LABELS)
const failureClassOptions = Object.entries(FAILURE_CLASS_LABELS)

const attributionSections = computed(() => buildAttributionSections(state.value.summary))

watch(
  () => [state.value.routeFilter, state.value.statusFilter, state.value.failureClassFilter],
  ([r, s, f]) => {
    routeFilter.value = r
    statusFilter.value = s
    failureClassFilter.value = f
  },
)

function onFilterChange() {
  void setFilters(routeFilter.value, statusFilter.value, failureClassFilter.value)
}

onMounted(() => {
  void loadAll()
})
</script>

<template>
  <div class="traces-view">
    <header class="traces-toolbar">
      <div class="toolbar-title">
        <h2>运行遥测</h2>
        <span class="toolbar-sub">基于本地 PostgreSQL 请求轨迹的延迟、路由与 Token 观测</span>
      </div>
      <div class="toolbar-controls">
        <div class="window-tabs" role="group" aria-label="统计时间窗口">
          <button
            v-for="opt in TRACE_WINDOW_OPTIONS"
            :key="opt.value"
            type="button"
            class="win-btn"
            :class="{ active: state.windowHours === opt.value }"
            :disabled="loading"
            @click="setWindow(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
        <button type="button" class="btn btn-sm" :disabled="loading" @click="loadAll">
          {{ loading ? '加载中…' : '刷新' }}
        </button>
      </div>
    </header>

    <div v-if="state.errorMessage" class="error-card rise" role="alert">
      <div class="error-copy">
        <strong>遥测数据暂不可用</strong>
        <p>{{ state.errorMessage }}</p>
      </div>
      <button type="button" class="btn btn-sm retry-btn" @click="loadAll">重试</button>
    </div>

    <template v-if="state.summary">
      <!-- 第一排：KPI 卡片（含成功率） -->
      <section class="kpi-grid rise" aria-label="核心指标">
        <div class="kpi-card">
          <span class="kpi-label">总请求数</span>
          <strong class="kpi-value">{{ formatCount(state.summary.total_requests) }}</strong>
          <span class="kpi-sub">
            成功 {{ state.summary.done_count }} · 拒答 {{ state.summary.refused_count }} · 失败
            {{ state.summary.error_count }}
          </span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">成功率</span>
          <strong class="kpi-value ok">{{ formatPercent(successRate) }}</strong>
          <span class="kpi-sub">
            完成 {{ state.summary.done_count }} / {{ state.summary.total_requests }} 次
          </span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">P50 / P95 耗时</span>
          <strong class="kpi-value">
            {{ formatLatency(state.summary.p50_ms) }} / {{ formatLatency(state.summary.p95_ms) }}
          </strong>
          <span class="kpi-sub">
            平均 {{ formatLatency(state.summary.avg_ms) }}
            <template v-if="state.summary.p99_ms != null">
              · P99 {{ formatLatency(state.summary.p99_ms) }}
            </template>
          </span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">拒答率</span>
          <strong class="kpi-value">{{ formatPercent(state.summary.refusal_rate) }}</strong>
          <span class="kpi-sub">共 {{ state.summary.refused_count }} 次拒答</span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">校验修订率</span>
          <strong class="kpi-value">{{ formatPercent(state.summary.review_revised_rate) }}</strong>
          <span class="kpi-sub">触发修订 {{ state.summary.review_revised_count }} 次</span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">补检触发率</span>
          <strong class="kpi-value">
            {{ state.summary.re_retrieve_rate != null ? formatPercent(state.summary.re_retrieve_rate) : '—' }}
          </strong>
          <span class="kpi-sub">
            <template v-if="state.summary.re_retrieve_count != null">
              定向补检 {{ state.summary.re_retrieve_count }} 次
            </template>
            <template v-else>旧版遥测未上报</template>
          </span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">估算成本（USD）</span>
          <strong class="kpi-value">
            {{ formatCostUsd(state.summary.estimated_total_cost_usd) }}
          </strong>
          <span class="kpi-sub">
            <template v-if="state.summary.estimated_avg_cost_usd != null">
              单次均值 {{ formatCostUsd(state.summary.estimated_avg_cost_usd) }}
            </template>
            <template v-else>旧版遥测未上报</template>
          </span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">累计 Token</span>
          <strong class="kpi-value">{{ formatTokenCount(state.summary.total_tokens) }}</strong>
          <span class="kpi-sub">
            Prompt {{ formatTokenCount(state.summary.total_prompt_tokens) }} · Completion
            {{ formatTokenCount(state.summary.total_completion_tokens) }}
          </span>
        </div>
      </section>

      <!-- 第二排：双栏分布可视化 -->
      <section class="dist-grid rise">
        <div class="card dist-card">
          <div class="panel-head">
            <h3>路由分支分布</h3>
            <span>共 {{ state.summary.total_requests }} 次请求</span>
          </div>
          <div v-if="state.summary.by_route.length === 0" class="empty-inline">
            当前时间窗口内暂无路由记录
          </div>
          <ul v-else class="bar-list">
            <li v-for="r in state.summary.by_route" :key="r.route" class="bar-item">
              <div class="bar-meta">
                <span class="bar-name">{{ routeLabel(r.route) }}</span>
                <span class="bar-stat">
                  <b>{{ r.count }}</b> 次 · 平均 {{ formatLatency(r.avg_ms) }} · P95
                  {{ formatLatency(r.p95_ms) }}
                </span>
              </div>
              <div class="bar-track" aria-hidden="true">
                <div
                  class="bar-fill"
                  :class="r.route"
                  :style="{ width: Math.max(4, Math.round((r.count / totalRouteCount) * 100)) + '%' }"
                />
              </div>
            </li>
          </ul>
        </div>

        <div class="card dist-card">
          <div class="panel-head">
            <h3>拒答归因排行</h3>
            <span>共 {{ state.summary.refused_count }} 次拒答</span>
          </div>
          <div v-if="state.summary.refusal_reasons.length === 0" class="empty-inline">
            当前时间窗口内暂无拒答记录
          </div>
          <ul v-else class="bar-list">
            <li v-for="r in state.summary.refusal_reasons" :key="r.reason" class="bar-item">
              <div class="bar-meta">
                <span class="bar-name">{{ refusalReasonLabel(r.reason) }}</span>
                <span class="bar-stat"><b>{{ r.count }}</b> 次</span>
              </div>
              <div class="bar-track" aria-hidden="true">
                <div
                  class="bar-fill refusal"
                  :style="{ width: Math.max(4, Math.round((r.count / maxRefusalCount) * 100)) + '%' }"
                />
              </div>
            </li>
          </ul>
        </div>

        <div class="card dist-card dist-card-wide">
          <div class="panel-head">
            <h3>审核失败归因分布</h3>
            <span>Failure Class / Attribution</span>
          </div>
          <div v-if="attributionSections.length === 0" class="empty-inline">
            当前时间窗口内暂无审核失败归因记录
          </div>
          <div v-else class="failure-split">
            <ul v-for="sec in attributionSections" :key="sec.key" class="bar-list">
              <li v-for="item in sec.items" :key="item.key" class="bar-item">
                <div class="bar-meta">
                  <span class="bar-name">{{ item.label }}</span>
                  <span class="bar-stat"><b>{{ item.count }}</b> 次</span>
                </div>
                <div class="bar-track" aria-hidden="true">
                  <div
                    class="bar-fill"
                    :class="sec.barClass"
                    :style="{ width: Math.max(4, Math.round((item.count / maxFailureCount) * 100)) + '%' }"
                  />
                </div>
              </li>
            </ul>
          </div>
        </div>
      </section>
    </template>

    <!-- 第三排：最近查询轨迹列表 -->
    <section class="card list-card rise">
      <div class="list-head">
        <div class="list-title">
          <h3>最近查询轨迹</h3>
          <span>共 {{ state.list.total }} 条</span>
        </div>
        <div class="list-filters">
          <select v-model="routeFilter" aria-label="路由筛选" class="filter-select" @change="onFilterChange">
            <option value="">全部路由</option>
            <option v-for="[value, label] in routeOptions" :key="value" :value="value">
              {{ label }}
            </option>
          </select>
          <select v-model="statusFilter" aria-label="状态筛选" class="filter-select" @change="onFilterChange">
            <option value="">全部状态</option>
            <option v-for="[value, label] in statusOptions" :key="value" :value="value">
              {{ label }}
            </option>
          </select>
          <select v-model="failureClassFilter" aria-label="失败分类筛选" class="filter-select" @change="onFilterChange">
            <option value="">全部归因</option>
            <option v-for="[value, label] in failureClassOptions" :key="value" :value="value">
              {{ label }}
            </option>
          </select>
        </div>
      </div>

      <div v-if="!state.loadingList && state.list.items.length === 0" class="empty-traces">
        <p>暂无匹配的查询轨迹记录。</p>
        <span>前往「研报问答」发起提问后，请求轨迹将自动记录于此。</span>
      </div>

      <div v-else class="trace-rows">
        <div v-for="item in state.list.items" :key="item.id" class="trace-entry">
          <button
            type="button"
            class="trace-row-btn"
            :aria-expanded="state.expandedId === item.id"
            @click="toggleExpand(item.id)"
          >
            <span class="tr-time">{{ formatTraceTime(item.created_at) }}</span>
            <span class="tr-route" :class="item.route">{{ routeLabel(item.route) }}</span>
            <span class="tr-question">{{ item.question }}</span>
            <span class="tr-tags">
              <span v-if="item.as_of_date" class="tag pit">时点 {{ item.as_of_date }}</span>
              <span v-if="item.re_retrieved" class="tag warn">已补检</span>
              <span v-if="item.failure_class" class="tag fail">{{ failureClassLabel(item.failure_class) }}</span>
              <span v-if="item.review_revised" class="tag warn">已修订</span>
              <span v-if="item.context_truncated" class="tag warn">上下文裁剪</span>
              <span class="tr-status" :class="item.status">{{ statusLabel(item.status) }}</span>
            </span>
            <span class="tr-ms">{{ formatLatency(item.total_ms) }}</span>
            <span class="tr-tokens">
              {{ item.total_tokens > 0 ? formatTokenCount(item.total_tokens) + ' tok' : '0 tok' }}
            </span>
          </button>

          <div v-if="state.expandedId === item.id" class="trace-detail">
            <div v-if="item.node_spans?.length" class="wf-panel">
              <h4>节点耗时瀑布流</h4>
              <ol class="wf-list">
                <li v-for="row in buildWaterfallRows(item.node_spans)" :key="row.key" class="wf-row">
                  <span class="wf-label">
                    {{ row.label }}
                    <em v-if="row.attempt > 1" class="wf-retry">×{{ row.attempt }}</em>
                  </span>
                  <span class="wf-track" aria-hidden="true">
                    <span class="wf-bar" :class="row.tone" :style="{ width: row.pct + '%' }" />
                  </span>
                  <span class="wf-ms">{{ formatLatency(row.latency_ms) }}</span>
                </li>
              </ol>
            </div>

            <div class="preview-panel">
              <p v-if="item.answer_preview" class="preview-text">
                <b>答案预览：</b>{{ item.answer_preview }}
              </p>
              <p v-else-if="item.status === 'insufficient'" class="preview-text muted">
                <b>拒答归因：</b>{{ refusalReasonLabel(item.refusal_reason) }}
              </p>
              <p v-else-if="item.status === 'timeout'" class="preview-text error-note">
                <b>异常说明：</b>请求执行超时，未生成完整答案。
              </p>
              <p v-else-if="item.status === 'failed'" class="preview-text error-note">
                <b>异常说明：</b>请求执行失败{{
                  item.refusal_reason ? '（' + refusalReasonLabel(item.refusal_reason) + '）' : '，未生成完整答案。'
                }}
              </p>
              <p v-else class="preview-text muted">
                <b>脱敏提示：</b>涉及已导入财报原件，答案正文已按合规边界脱敏留空。
              </p>
              <div class="detail-meta">
                <span>请求 {{ item.request_id }}</span>
                <span>会话 {{ item.session_id }}</span>
                <span>引用 {{ item.citation_count }} 条</span>
                <span>LLM {{ item.llm_calls }} 次</span>
                <span>
                  Token {{ formatTokenCount(item.prompt_tokens) }} /
                  {{ formatTokenCount(item.completion_tokens) }}
                </span>
                <span v-if="item.as_of_date">时点 {{ item.as_of_date }}</span>
                <span v-if="item.failure_class">失败分类 {{ failureClassLabel(item.failure_class) }}</span>
                <span v-if="item.re_retrieved !== undefined">{{ item.re_retrieved ? '已触发补检' : '未触发补检' }}</span>
                <span v-if="item.estimated_cost_usd != null">估算成本 {{ formatCostUsd(item.estimated_cost_usd) }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div v-if="state.list.total > TRACE_PAGE_SIZE" class="pager">
        <button type="button" class="btn btn-sm" :disabled="state.offset <= 0 || loading" @click="changePage(-TRACE_PAGE_SIZE)">
          上一页
        </button>
        <span class="pager-info">
          第 {{ Math.floor(state.offset / TRACE_PAGE_SIZE) + 1 }} 页 · 共
          {{ Math.ceil(state.list.total / TRACE_PAGE_SIZE) }} 页
        </span>
        <button
          type="button"
          class="btn btn-sm"
          :disabled="state.offset + TRACE_PAGE_SIZE >= state.list.total || loading"
          @click="changePage(TRACE_PAGE_SIZE)"
        >
          下一页
        </button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.traces-view {
  display: grid;
  gap: 20px;
}
.traces-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 18px;
}
.toolbar-title h2 { font-size: 1.35rem; color: var(--ink); }
.toolbar-sub { font-size: var(--text-sm); color: var(--ink-dim); }
.toolbar-controls { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.window-tabs {
  display: inline-flex;
  padding: 3px;
  border-radius: var(--radius-sm);
  background: var(--sheet);
  border: 1px solid var(--line-strong);
  gap: 2px;
}
.win-btn {
  padding: 4px 11px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--ink-dim);
  font-size: var(--text-sm);
  font-weight: 500;
  transition: background-color .15s var(--ease), color .15s var(--ease);
}
.win-btn:hover:enabled { color: var(--accent); }
.win-btn.active {
  background: var(--accent);
  color: #FFFFFF;
}

.error-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 14px 18px;
  border: 1px solid var(--red-border);
  border-left: 3px solid var(--red);
  border-radius: var(--radius-md);
  background: var(--red-soft);
  font-size: var(--text-sm);
}
.error-copy strong { color: var(--red); display: block; margin-bottom: 2px; }
.error-copy p { color: var(--ink); }
.retry-btn { border-color: var(--red-border); color: var(--red); }

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 14px;
}
.kpi-card {
  padding: 16px 18px;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--sheet);
  box-shadow: var(--shadow);
  display: grid;
  gap: 6px;
  align-content: start;
}
.kpi-label { font-size: var(--text-sm); color: var(--ink-dim); font-weight: 500; }
.kpi-value { font: 700 1.25rem/1.25 var(--sans); color: var(--ink); }
.kpi-value.ok { color: var(--teal); }
.kpi-sub { font-size: 0.76rem; color: var(--ink-faint); line-height: 1.45; }

.dist-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}
.dist-card { display: grid; gap: 14px; align-content: start; }
.empty-inline {
  padding: 20px 0;
  text-align: center;
  color: var(--ink-faint);
  font-size: var(--text-sm);
}
.bar-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 12px;
}
.bar-item { display: grid; gap: 5px; }
.bar-meta {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  font-size: var(--text-sm);
}
.bar-name { font-weight: 600; color: var(--ink); }
.bar-stat { color: var(--ink-dim); font-size: 0.78rem; }
.bar-stat b { color: var(--ink); }
.bar-track {
  height: 7px;
  border-radius: 999px;
  background: var(--paper-2);
  overflow: hidden;
}
.bar-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
}
.bar-fill.disclosure { background: var(--teal); }
.bar-fill.aggregate { background: var(--gold); }
.bar-fill.planner { background: #4f46e5; }
.bar-fill.refusal, .bar-fill.failure { background: var(--red); }
.bar-fill.attribution { background: var(--gold); }
.dist-card-wide { grid-column: 1 / -1; }
.failure-split {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 16px;
}

.list-card { display: grid; gap: 14px; }
.list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--line);
}
.list-title { display: flex; align-items: baseline; gap: 10px; }
.list-title span { font-size: var(--text-sm); color: var(--ink-dim); }
.list-filters { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.filter-select {
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--sheet);
  color: var(--ink);
  font-size: var(--text-sm);
}

.empty-traces {
  padding: 28px 16px;
  text-align: center;
  display: grid;
  gap: 6px;
}
.empty-traces p { font-weight: 600; color: var(--ink); }
.empty-traces span { font-size: var(--text-sm); color: var(--ink-dim); }

.trace-rows { display: grid; gap: 8px; }
.trace-entry {
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: var(--sheet);
  overflow: hidden;
}
.trace-row-btn {
  width: 100%;
  display: grid;
  grid-template-columns: 112px 86px minmax(0, 1fr) auto 68px 72px;
  align-items: center;
  gap: 10px;
  padding: 11px 14px;
  border: 0;
  background: transparent;
  text-align: left;
  font-size: var(--text-sm);
  transition: background-color .15s var(--ease);
}
.trace-row-btn:hover { background: var(--paper); }
.tr-time { color: var(--ink-faint); font-size: 0.78rem; }
.tr-route {
  display: inline-flex;
  justify-content: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 0.75rem;
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
}
.tr-route.disclosure { background: var(--teal-soft); color: var(--teal); }
.tr-route.aggregate { background: var(--gold-soft); color: var(--gold); }
.tr-route.planner { background: rgba(79, 70, 229, 0.1); color: #4f46e5; }
.tr-question {
  font-weight: 500;
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tr-tags { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 5px; }
.tag.warn {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--gold-soft);
  color: var(--gold);
  font-size: 0.72rem;
  font-weight: 600;
}
.tag.pit {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 0.72rem;
  font-weight: 600;
}
.tag.fail {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--red-soft);
  color: var(--red);
  font-size: 0.72rem;
  font-weight: 600;
}
.tr-status {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 0.75rem;
  font-weight: 600;
  background: var(--paper-2);
  color: var(--ink-dim);
}
.tr-status.done { background: var(--teal-soft); color: var(--teal); }
.tr-status.insufficient { background: var(--gold-soft); color: var(--gold); }
.tr-status.timeout, .tr-status.failed { background: var(--red-soft); color: var(--red); }
.tr-ms, .tr-tokens { text-align: right; color: var(--ink-dim); font-weight: 500; }

.trace-detail {
  padding: 14px 16px;
  background: var(--paper);
  border-top: 1px solid var(--line);
  display: grid;
  gap: 12px;
}
.wf-panel h4 {
  margin: 0 0 8px;
  font: 600 0.85rem/1.4 var(--sans);
  color: var(--ink-dim);
}
.wf-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 7px;
}
.wf-row {
  display: grid;
  grid-template-columns: 112px 1fr 62px;
  align-items: center;
  gap: 10px;
  font-size: 0.8rem;
}
.wf-label { color: var(--ink); font-weight: 500; }
.wf-retry { font-style: normal; color: var(--gold); margin-left: 4px; font-weight: 600; }
.wf-track {
  display: block;
  height: 7px;
  border-radius: 999px;
  background: var(--paper-2);
  overflow: hidden;
}
.wf-bar {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
}
.wf-bar.teal { background: var(--teal); }
.wf-bar.violet { background: #4f46e5; }
.wf-bar.gold, .wf-bar.warn { background: var(--gold); }
.wf-ms { text-align: right; color: var(--ink-dim); }

.preview-panel { display: grid; gap: 8px; font-size: var(--text-sm); }
.preview-text { color: var(--ink); line-height: 1.55; }
.preview-text.muted { color: var(--ink-dim); }
.preview-text.error-note { color: var(--red); }
.detail-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  font-size: 0.76rem;
  color: var(--ink-faint);
}

.pager {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
}
.pager-info { font-size: var(--text-sm); color: var(--ink-dim); }

@media (max-width: 760px) {
  .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dist-grid { grid-template-columns: 1fr; }
  .trace-row-btn {
    grid-template-columns: 1fr auto;
    gap: 6px 10px;
  }
  .tr-question { grid-column: 1 / -1; white-space: normal; }
}
</style>
