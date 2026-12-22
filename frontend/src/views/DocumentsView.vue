<script setup lang="ts">
// 文档与索引管理视图：匹配 TracesView 的浅纸面阅读室视觉风格。
// 状态与 REST 通信下沉到 services/documents.ts 与 composables/useDocuments.ts。
import { computed, onMounted, ref } from 'vue'
import { useDocuments } from '@/composables/useDocuments'
import {
  ALLOWED_DOCUMENT_EXTENSIONS,
  DOCUMENTS_PAGE_SIZE,
  coveragePercent,
  documentTypeLabel,
  formatDocTime,
  formatShortDocId,
  isAllowedDocumentFile,
  isTerminalJobStatus,
  jobKindLabel,
  jobProgressPercent,
  jobStatusLabel,
  type DocumentItem,
} from '@/services/documents'
import { lexicalModeLabel } from '@/services/reducer'
import { formatCount } from '@/services/traces'

const {
  indexStatus,
  list,
  offset,
  loading,
  submittingUpload,
  triggeringReindex,
  reparsingId,
  deletingId,
  errorMessage,
  actionNotice,
  activeJob,
  hasActiveJob,
  loadAll,
  search,
  changePage,
  uploadDocument,
  reparseDocument,
  triggerReindex,
  removeDocument,
  clearMessages,
  dismissJob,
} = useDocuments()

const fileInputRef = ref<HTMLInputElement | null>(null)
const selectedFile = ref<File | null>(null)
const uploadCompany = ref('')
const uploadFilingDate = ref('')
const uploadReportYear = ref('')
// Fail-Closed：默认不勾选外部文本审阅权限
const uploadExternalTextReview = ref(false)
const uploadReparse = ref(false)
const uploadFileError = ref('')

const searchInput = ref('')

const acceptAttr = ALLOWED_DOCUMENT_EXTENSIONS.join(',')

const globalSparsePct = computed(() => {
  if (!indexStatus.value) return 0
  return coveragePercent(indexStatus.value.sparse_chunks, indexStatus.value.total_chunks)
})

const globalBm25Pct = computed(() => {
  if (!indexStatus.value) return 0
  return coveragePercent(indexStatus.value.bm25_chunks, indexStatus.value.total_chunks)
})

const activeJobPct = computed(() => jobProgressPercent(activeJob.value?.progress))

const canSubmitUpload = computed(
  () =>
    Boolean(selectedFile.value) &&
    !uploadFileError.value &&
    !submittingUpload.value &&
    !hasActiveJob.value,
)

function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  selectedFile.value = file
  uploadFileError.value = ''
  if (file && !isAllowedDocumentFile(file.name)) {
    uploadFileError.value = `不支持的文件类型：${file.name}（仅支持 ${ALLOWED_DOCUMENT_EXTENSIONS.join(', ')}）`
  }
}

async function onUploadSubmit() {
  if (!selectedFile.value || uploadFileError.value) return
  const ok = await uploadDocument({
    file: selectedFile.value,
    company: uploadCompany.value,
    filing_date: uploadFilingDate.value,
    report_year: uploadReportYear.value || null,
    external_text_review: uploadExternalTextReview.value,
    reparse: uploadReparse.value,
  })
  if (ok) {
    selectedFile.value = null
    uploadCompany.value = ''
    uploadFilingDate.value = ''
    uploadReportYear.value = ''
    uploadExternalTextReview.value = false
    uploadReparse.value = false
    if (fileInputRef.value) fileInputRef.value.value = ''
  }
}

function onSearchSubmit() {
  void search(searchInput.value)
}

function onClearSearch() {
  searchInput.value = ''
  void search('')
}

function onDeleteClick(doc: DocumentItem) {
  const label = doc.company ? `${doc.company} · ${doc.filename}` : doc.filename
  const confirmed = window.confirm(
    `确认删除「${label}」及其全部衍生索引（向量、BM25、Sparse 与结构化数值）？此操作不可撤销。`,
  )
  if (!confirmed) return
  void removeDocument(doc.id)
}

function askLinkQuery(doc: DocumentItem) {
  const query: Record<string, string> = { document_id: doc.id }
  if (doc.company) query.company = doc.company
  if (doc.filename) query.filename = doc.filename
  return { path: '/', query }
}

onMounted(() => {
  void loadAll()
})
</script>

<template>
  <div class="docs-view">
    <header class="docs-toolbar">
      <div class="toolbar-title">
        <h2>文档与索引</h2>
        <span class="toolbar-sub">管理披露原件解析版本、授权边界与多语言向量 / 稀疏索引健康度</span>
      </div>
      <div class="toolbar-controls">
        <button type="button" class="btn btn-sm" :disabled="loading" @click="loadAll">
          {{ loading ? '加载中…' : '刷新' }}
        </button>
      </div>
    </header>

    <div v-if="errorMessage" class="alert-card error-card rise" role="alert">
      <div class="alert-copy">
        <strong>操作未完成</strong>
        <p>{{ errorMessage }}</p>
      </div>
      <div class="alert-actions">
        <button type="button" class="btn btn-sm retry-btn" @click="loadAll">重试刷新</button>
        <button type="button" class="btn btn-sm" @click="clearMessages">关闭</button>
      </div>
    </div>

    <div v-if="actionNotice" class="alert-card notice-card rise" role="status">
      <div class="alert-copy">
        <strong>状态更新</strong>
        <p>{{ actionNotice }}</p>
      </div>
      <button type="button" class="btn btn-sm notice-btn" @click="clearMessages">收起</button>
    </div>

    <!-- 1. 索引健康 KPI 与一致性告警 -->
    <template v-if="indexStatus">
      <div
        v-if="!indexStatus.index_consistent"
        class="alert-card warn-card rise"
        role="alert"
      >
        <div class="alert-copy">
          <strong>索引配置与库内快照不一致</strong>
          <p v-if="indexStatus.inconsistency_reasons?.length">
            {{ indexStatus.inconsistency_reasons.join('；') }}
          </p>
          <p v-else>当前运行配置与数据库记录的向量模型或维度存在漂移，请执行全量重建索引。</p>
        </div>
        <button
          type="button"
          class="btn btn-sm warn-btn"
          :disabled="triggeringReindex || hasActiveJob"
          @click="triggerReindex('all')"
        >
          立即全量重建
        </button>
      </div>

      <section class="kpi-grid rise" aria-label="索引状态概览">
        <div class="kpi-card">
          <span class="kpi-label">Embedding 模型与维度</span>
          <strong class="kpi-value mono">{{ indexStatus.embedding_model }}</strong>
          <span class="kpi-sub">
            {{ indexStatus.embedding_backend }} · {{ indexStatus.embedding_dim }} 维
            <template v-if="indexStatus.db_embedding_dim && indexStatus.db_embedding_dim !== indexStatus.embedding_dim">
              （库内 {{ indexStatus.db_embedding_dim }} 维）
            </template>
          </span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">生效词法 / 精排</span>
          <strong class="kpi-value">{{ lexicalModeLabel(indexStatus.lexical_mode) }}</strong>
          <span class="kpi-sub">
            <template v-if="indexStatus.rerank_model">
              精排：{{ indexStatus.rerank_model }}
            </template>
            <template v-else>未启用 Stage-2 精排</template>
          </span>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">索引块覆盖（BM25 / Sparse）</span>
          <strong class="kpi-value">
            {{ formatCount(indexStatus.sparse_chunks) }} / {{ formatCount(indexStatus.total_chunks) }}
          </strong>
          <div class="mini-bars" aria-hidden="true">
            <div class="mini-bar-row">
              <span>BM25</span>
              <span class="mini-track"><span class="mini-fill bm25" :style="{ width: globalBm25Pct + '%' }" /></span>
              <em>{{ globalBm25Pct }}%</em>
            </div>
            <div class="mini-bar-row">
              <span>Sparse</span>
              <span class="mini-track"><span class="mini-fill sparse" :style="{ width: globalSparsePct + '%' }" /></span>
              <em>{{ globalSparsePct }}%</em>
            </div>
          </div>
        </div>

        <div class="kpi-card">
          <span class="kpi-label">原件与解析版本</span>
          <strong class="kpi-value" :class="{ warn: indexStatus.outdated_parser_docs > 0 }">
            {{ formatCount(indexStatus.disclosure_documents) }} 份披露原件
          </strong>
          <span class="kpi-sub">
            总文档 {{ formatCount(indexStatus.total_documents) }} · 解析器 v{{ indexStatus.parser_version }}
            <template v-if="indexStatus.outdated_parser_docs > 0">
              · <b class="warn-inline">待重解析 {{ indexStatus.outdated_parser_docs }} 份</b>
            </template>
          </span>
        </div>
      </section>

      <section class="card action-strip rise">
        <div class="action-meta">
          <span class="action-title">索引维护操作</span>
          <span class="action-hint">
            补建 Sparse 仅重算稀疏倒排权重；全量重建会重新计算所有块的 Dense 向量与稀疏权重（无需重跑 OCR）。
          </span>
        </div>
        <div class="action-btns">
          <button
            type="button"
            class="btn btn-sm"
            :disabled="triggeringReindex || hasActiveJob"
            @click="triggerReindex('sparse_only')"
          >
            补建 Sparse 索引
          </button>
          <button
            type="button"
            class="btn btn-sm primary-btn"
            :disabled="triggeringReindex || hasActiveJob"
            @click="triggerReindex('all')"
          >
            全量重建索引
          </button>
        </div>
      </section>
    </template>

    <!-- 异步任务进度条 -->
    <section v-if="activeJob" class="card job-card rise" aria-live="polite">
      <div class="job-head">
        <div class="job-title">
          <span class="job-kind">{{ jobKindLabel(activeJob.kind) }}</span>
          <span class="status-pill" :class="activeJob.status">
            {{ jobStatusLabel(activeJob.status) }}
          </span>
          <span class="job-id">任务 {{ activeJob.job_id.slice(0, 8) }}</span>
        </div>
        <button
          v-if="isTerminalJobStatus(activeJob.status)"
          type="button"
          class="btn btn-sm"
          @click="dismissJob"
        >
          关闭
        </button>
      </div>
      <div v-if="activeJob.progress && activeJob.progress.total > 0" class="job-progress">
        <div class="progress-track" aria-hidden="true">
          <div
            class="progress-fill"
            :class="activeJob.status"
            :style="{ width: activeJobPct + '%' }"
          />
        </div>
        <span class="progress-text">
          {{ activeJob.progress.processed }} / {{ activeJob.progress.total }}（{{ activeJobPct }}%）
        </span>
      </div>
      <p v-if="activeJob.error" class="job-error">{{ activeJob.error }}</p>
    </section>

    <!-- 2. 轻量原件上传卡片 -->
    <section class="card upload-card rise">
      <div class="panel-head">
        <h3>上传披露原件</h3>
        <span>支持 {{ ALLOWED_DOCUMENT_EXTENSIONS.join(' / ') }} · 单文件 ≤ 80 MiB</span>
      </div>
      <form class="upload-form" @submit.prevent="onUploadSubmit">
        <div class="upload-grid">
          <label class="form-field file-field">
            <span>选择原件文件</span>
            <input
              ref="fileInputRef"
              type="file"
              :accept="acceptAttr"
              :disabled="submittingUpload || hasActiveJob"
              @change="onFileChange"
            />
          </label>
          <label class="form-field">
            <span>公司名称（可选）</span>
            <input
              v-model="uploadCompany"
              type="text"
              placeholder="例如：星辰科技"
              :disabled="submittingUpload || hasActiveJob"
            />
          </label>
          <label class="form-field">
            <span>披露日期（可选）</span>
            <input
              v-model="uploadFilingDate"
              type="date"
              :disabled="submittingUpload || hasActiveJob"
            />
          </label>
          <label class="form-field year-field">
            <span>报告年份（可选）</span>
            <input
              v-model="uploadReportYear"
              type="number"
              min="1900"
              max="2099"
              placeholder="2025"
              :disabled="submittingUpload || hasActiveJob"
            />
          </label>
        </div>

        <p v-if="uploadFileError" class="field-error" role="alert">{{ uploadFileError }}</p>

        <div class="upload-footer">
          <div class="upload-checks">
            <label class="check-label">
              <input
                v-model="uploadExternalTextReview"
                type="checkbox"
                :disabled="submittingUpload || hasActiveJob"
              />
              <span>授予外部文本审阅权限</span>
              <em class="check-hint">默认关闭（Fail-Closed）</em>
            </label>
            <label class="check-label">
              <input
                v-model="uploadReparse"
                type="checkbox"
                :disabled="submittingUpload || hasActiveJob"
              />
              <span>同哈希已存在时强制重解析</span>
            </label>
          </div>
          <button type="submit" class="btn primary-btn" :disabled="!canSubmitUpload">
            {{ submittingUpload ? '上传中…' : '上传并导入' }}
          </button>
        </div>
      </form>
    </section>

    <!-- 3. 原件治理列表 -->
    <section class="card list-card rise">
      <div class="list-head">
        <div class="list-title">
          <h3>已导入原件</h3>
          <span>共 {{ formatCount(list.total) }} 份</span>
        </div>
        <form class="search-form" @submit.prevent="onSearchSubmit">
          <input
            v-model="searchInput"
            type="search"
            class="search-input"
            placeholder="按公司或文件名检索…"
            aria-label="搜索原件"
          />
          <button type="submit" class="btn btn-sm" :disabled="loading">搜索</button>
          <button
            v-if="searchInput"
            type="button"
            class="btn btn-sm"
            :disabled="loading"
            @click="onClearSearch"
          >
            清空
          </button>
        </form>
      </div>

      <div v-if="!loading && list.items.length === 0" class="empty-docs">
        <p>暂无匹配的披露原件。</p>
        <span>可通过上方上传区导入 PDF / HTML / DOCX / XLSX 原件并自动建索引。</span>
      </div>

      <div v-else class="table-wrap">
        <table class="docs-table">
          <thead>
            <tr>
              <th>原件与公司</th>
              <th>解析版本</th>
              <th class="num">结构化值 / 待核验</th>
              <th class="num">块数 / Sparse 覆盖</th>
              <th>外部授权</th>
              <th class="actions-col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="doc in list.items" :key="doc.id">
              <td>
                <div class="doc-primary">
                  <span class="doc-company">{{ doc.company || '未标注公司' }}</span>
                  <span class="doc-type-chip">{{ documentTypeLabel(doc.document_type) }}</span>
                  <span v-if="doc.report_year" class="doc-year">{{ doc.report_year }}</span>
                </div>
                <div class="doc-filename" :title="doc.filename">{{ doc.filename }}</div>
                <div class="doc-meta">
                  <span :title="doc.id">ID {{ formatShortDocId(doc.id) }}</span>
                  <span v-if="doc.filing_date">披露 {{ doc.filing_date }}</span>
                  <span>入库 {{ formatDocTime(doc.created_at) }}</span>
                </div>
              </td>
              <td>
                <div class="version-cell">
                  <span class="version-tag">v{{ doc.parser_version }}</span>
                  <span v-if="doc.needs_reparse" class="tag warn">待重解析</span>
                </div>
                <div class="doc-meta">修订 #{{ doc.parse_revision }}</div>
              </td>
              <td class="num">
                <div class="num-main">{{ formatCount(doc.values_count) }}</div>
                <div class="doc-meta" :class="{ 'warn-inline': doc.pending_count > 0 }">
                  待核验 {{ formatCount(doc.pending_count) }}
                </div>
              </td>
              <td class="num">
                <div class="num-main">{{ formatCount(doc.chunks_count) }} 块</div>
                <div class="doc-meta">
                  Sparse {{ formatCount(doc.sparse_chunks_count) }}（{{
                    coveragePercent(doc.sparse_chunks_count, doc.chunks_count)
                  }}%）
                </div>
              </td>
              <td>
                <div class="auth-badges">
                  <span
                    class="auth-badge"
                    :class="doc.external_text_review ? 'on' : 'off'"
                  >
                    文本审阅
                  </span>
                  <span
                    class="auth-badge"
                    :class="doc.external_vision ? 'on' : 'off'"
                  >
                    视觉
                  </span>
                </div>
              </td>
              <td class="actions-col">
                <div class="row-actions">
                  <router-link :to="askLinkQuery(doc)" class="btn btn-sm ask-link">
                    针对提问
                  </router-link>
                  <button
                    type="button"
                    class="btn btn-sm"
                    :class="{ 'reparse-warn-btn': doc.needs_reparse }"
                    :title="doc.needs_reparse ? '当前解析器版本已升级，点击一键重解析' : undefined"
                    :disabled="reparsingId === doc.id || deletingId === doc.id || hasActiveJob"
                    @click="reparseDocument(doc.id)"
                  >
                    {{ reparsingId === doc.id ? '提交中…' : '重解析' }}
                  </button>
                  <button
                    type="button"
                    class="btn btn-sm danger-btn"
                    :disabled="deletingId === doc.id || reparsingId === doc.id"
                    @click="onDeleteClick(doc)"
                  >
                    {{ deletingId === doc.id ? '删除中…' : '删除' }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-if="list.total > DOCUMENTS_PAGE_SIZE" class="pager">
        <button
          type="button"
          class="btn btn-sm"
          :disabled="offset <= 0 || loading"
          @click="changePage(-DOCUMENTS_PAGE_SIZE)"
        >
          上一页
        </button>
        <span class="pager-info">
          第 {{ Math.floor(offset / DOCUMENTS_PAGE_SIZE) + 1 }} 页 · 共
          {{ Math.ceil(list.total / DOCUMENTS_PAGE_SIZE) }} 页
        </span>
        <button
          type="button"
          class="btn btn-sm"
          :disabled="offset + DOCUMENTS_PAGE_SIZE >= list.total || loading"
          @click="changePage(DOCUMENTS_PAGE_SIZE)"
        >
          下一页
        </button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.docs-view {
  display: grid;
  gap: 20px;
}
.docs-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 18px;
}
.toolbar-title h2 { font-size: 1.35rem; color: var(--ink); }
.toolbar-sub { font-size: var(--text-sm); color: var(--ink-dim); }
.toolbar-controls { display: flex; align-items: center; gap: 10px; }

.alert-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 14px 18px;
  border-radius: var(--radius-md);
  font-size: var(--text-sm);
}
.alert-copy strong { display: block; margin-bottom: 2px; }
.alert-copy p { color: var(--ink); }
.alert-actions { display: inline-flex; gap: 8px; }
.error-card {
  border: 1px solid var(--red-border);
  border-left: 3px solid var(--red);
  background: var(--red-soft);
}
.error-card strong { color: var(--red); }
.retry-btn { border-color: var(--red-border); color: var(--red); }
.warn-card {
  border: 1px solid var(--gold-border);
  border-left: 3px solid var(--gold);
  background: var(--gold-soft);
}
.warn-card strong { color: var(--gold); }
.warn-btn { border-color: var(--gold-border); color: var(--gold); }
.notice-card {
  border: 1px solid var(--teal-border);
  border-left: 3px solid var(--teal);
  background: var(--teal-soft);
}
.notice-card strong { color: var(--teal); }
.notice-btn { border-color: var(--teal-border); color: var(--teal); }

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
.kpi-value { font: 700 1.05rem/1.3 var(--sans); color: var(--ink); overflow-wrap: anywhere; }
.kpi-value.mono { font-family: ui-monospace, Consolas, monospace; font-size: 0.92rem; }
.kpi-value.warn { color: var(--gold); }
.kpi-sub { font-size: 0.76rem; color: var(--ink-faint); line-height: 1.45; }
.warn-inline { color: var(--gold); font-weight: 600; }

.mini-bars { display: grid; gap: 5px; margin-top: 2px; }
.mini-bar-row {
  display: grid;
  grid-template-columns: 44px 1fr 34px;
  align-items: center;
  gap: 6px;
  font-size: 0.72rem;
  color: var(--ink-dim);
}
.mini-bar-row em { font-style: normal; text-align: right; color: var(--ink); font-weight: 600; }
.mini-track {
  display: block;
  height: 6px;
  border-radius: 999px;
  background: var(--paper-2);
  overflow: hidden;
}
.mini-fill { display: block; height: 100%; border-radius: 999px; }
.mini-fill.bm25 { background: var(--gold); }
.mini-fill.sparse { background: #6d28d9; }

.action-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 18px;
  padding: 14px 20px;
}
.action-meta { display: grid; gap: 2px; }
.action-title { font-weight: 600; font-size: var(--text-sm); color: var(--ink); }
.action-hint { font-size: 0.78rem; color: var(--ink-dim); }
.action-btns { display: inline-flex; flex-wrap: wrap; gap: 8px; }
.primary-btn {
  background: var(--accent);
  border-color: var(--accent);
  color: #FFFFFF;
}
.primary-btn:hover:enabled {
  background: var(--accent-deep);
  border-color: var(--accent-deep);
  color: #FFFFFF;
}

.job-card { display: grid; gap: 10px; padding: 14px 20px; }
.job-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}
.job-title { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.job-kind { font-weight: 600; font-size: var(--text-sm); color: var(--ink); }
.job-id { font-family: ui-monospace, Consolas, monospace; font-size: 0.76rem; color: var(--ink-faint); }
.status-pill {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 0.74rem;
  font-weight: 600;
  background: var(--paper-2);
  color: var(--ink-dim);
}
.status-pill.queued, .status-pill.running { background: var(--gold-soft); color: var(--gold); }
.status-pill.done { background: var(--teal-soft); color: var(--teal); }
.status-pill.failed { background: var(--red-soft); color: var(--red); }
.job-progress { display: flex; align-items: center; gap: 12px; }
.progress-track {
  flex: 1;
  height: 8px;
  border-radius: 999px;
  background: var(--paper-2);
  overflow: hidden;
}
.progress-fill { height: 100%; border-radius: 999px; background: var(--accent); transition: width .2s var(--ease); }
.progress-fill.done { background: var(--teal); }
.progress-fill.failed { background: var(--red); }
.progress-text { font-size: 0.78rem; color: var(--ink-dim); white-space: nowrap; }
.job-error { font-size: var(--text-sm); color: var(--red); }

.upload-card { display: grid; gap: 16px; }
.upload-form { display: grid; gap: 14px; }
.upload-grid {
  display: grid;
  grid-template-columns: 1.4fr 1fr 0.9fr 0.65fr;
  gap: 12px;
}
.form-field {
  display: grid;
  gap: 5px;
  font-size: var(--text-sm);
  color: var(--ink-dim);
  font-weight: 500;
}
.form-field input[type='text'],
.form-field input[type='date'],
.form-field input[type='number'],
.form-field input[type='file'] {
  min-height: 36px;
  padding: 5px 10px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--paper);
  color: var(--ink);
  font-size: var(--text-sm);
  font-weight: 400;
}
.form-field input:focus {
  border-color: var(--accent);
  background: var(--sheet);
  outline: none;
}
.field-error { font-size: var(--text-sm); color: var(--red); }
.upload-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 18px;
  padding-top: 10px;
  border-top: 1px solid var(--line);
}
.upload-checks {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 18px;
}
.check-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--text-sm);
  color: var(--ink);
  cursor: pointer;
}
.check-hint { font-style: normal; font-size: 0.74rem; color: var(--ink-faint); }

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
.search-form { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.search-input {
  width: 240px;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--paper);
  color: var(--ink);
  font-size: var(--text-sm);
}
.search-input:focus { border-color: var(--accent); background: var(--sheet); outline: none; }

.empty-docs {
  padding: 28px 16px;
  text-align: center;
  display: grid;
  gap: 6px;
}
.empty-docs p { font-weight: 600; color: var(--ink); }
.empty-docs span { font-size: var(--text-sm); color: var(--ink-dim); }

.table-wrap { overflow-x: auto; }
.docs-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--text-sm);
}
.docs-table th, .docs-table td {
  padding: 11px 10px;
  border-bottom: 1px solid var(--line);
  text-align: left;
  vertical-align: top;
}
.docs-table th {
  color: var(--ink-dim);
  font-weight: 600;
  background: var(--paper);
  white-space: nowrap;
}
.docs-table th.num, .docs-table td.num { text-align: right; white-space: nowrap; }
.docs-table th.actions-col, .docs-table td.actions-col { text-align: right; white-space: nowrap; }

.doc-primary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.doc-company { font-weight: 600; color: var(--ink); }
.doc-type-chip {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 0.72rem;
  font-weight: 600;
}
.doc-year { font-size: 0.74rem; color: var(--ink-dim); font-weight: 500; }
.doc-filename {
  margin-top: 2px;
  color: var(--ink);
  font-size: 0.8rem;
  word-break: break-all;
}
.doc-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin-top: 2px;
  font-size: 0.74rem;
  color: var(--ink-faint);
}
.version-cell { display: inline-flex; align-items: center; gap: 6px; }
.version-tag {
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--paper-2);
  color: var(--ink);
  font-family: ui-monospace, Consolas, monospace;
  font-size: 0.74rem;
  font-weight: 600;
}
.tag.warn {
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--gold-soft);
  color: var(--gold);
  font-size: 0.72rem;
  font-weight: 600;
}
.num-main { font-weight: 600; color: var(--ink); }
.auth-badges { display: inline-flex; flex-wrap: wrap; gap: 5px; }
.auth-badge {
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 0.72rem;
  font-weight: 600;
}
.auth-badge.on { background: var(--teal-soft); color: var(--teal); border: 1px solid var(--teal-border); }
.auth-badge.off { background: var(--paper-2); color: var(--ink-faint); border: 1px solid var(--line); }

.row-actions { display: inline-flex; flex-wrap: wrap; justify-content: flex-end; gap: 6px; }
.ask-link { text-decoration: none; color: var(--accent); border-color: var(--accent-ring); }
.ask-link:hover { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
.reparse-warn-btn { color: var(--gold); border-color: var(--gold-border); background: var(--gold-soft); }
.reparse-warn-btn:hover:enabled { background: var(--gold); border-color: var(--gold); color: #FFFFFF; }
.danger-btn { color: var(--red); border-color: var(--red-border); }
.danger-btn:hover:enabled { background: var(--red-soft); border-color: var(--red); color: var(--red); }

.pager {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
}
.pager-info { font-size: var(--text-sm); color: var(--ink-dim); }

@media (max-width: 960px) {
  .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .upload-grid { grid-template-columns: 1fr 1fr; }
}
@media (max-width: 640px) {
  .kpi-grid, .upload-grid { grid-template-columns: 1fr; }
  .search-input { width: 100%; }
}
</style>
