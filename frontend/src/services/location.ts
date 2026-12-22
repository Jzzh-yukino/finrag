// 原文位置与口径格式化（纯函数）：供 CitationsPanel 与 VerdictsPanel 共用。
import type { Citation, SourceLocation } from '@/types/events'

export const SCOPE_DISPLAY_LABELS: Record<string, string> = {
  single_entity: '单主体口径',
}

export const ACCOUNTING_BASIS_LABELS: Record<string, string> = {
  non_gaap: '非准则口径 (Non-GAAP/IFRS)',
  gaap: '法定准则口径',
}

export const UNCERTAINTY_KIND_LABELS: Record<string, string> = {
  ocr_uncertain: 'OCR 读数待核验',
  parse_incomplete: '解析不完整（原文待复核）',
}

export function hasCitationMeta(c: Citation): boolean {
  return Boolean(
    c.company ||
      c.period ||
      c.fiscal_year_label ||
      c.scope ||
      c.filing_date ||
      c.is_restated ||
      c.is_forecast ||
      c.parent_metric ||
      c.accounting_basis === 'non_gaap' ||
      c.chunk_kind === 'raw_table' ||
      uncertaintyKindLabel(c.uncertainty_kind),
  )
}

export function scopeDisplayLabel(scope?: string | null): string {
  if (!scope) return ''
  return SCOPE_DISPLAY_LABELS[scope] ?? scope
}

export function accountingBasisLabel(basis?: string): string {
  if (!basis) return ''
  return ACCOUNTING_BASIS_LABELS[basis] ?? ''
}

export function uncertaintyKindLabel(kind?: string): string {
  if (!kind) return ''
  return UNCERTAINTY_KIND_LABELS[kind] ?? ''
}

export function formatSourceLocation(loc: SourceLocation): string {
  const parts: string[] = []
  if (loc.kind === 'currency_declaration') parts.push('币种声明')
  if (loc.page) parts.push('第 ' + loc.page + ' 页')
  if (loc.sheet) parts.push(loc.sheet + (loc.cell ? '!' + loc.cell : ''))
  if (loc.table) parts.push('第 ' + loc.table + ' 张表')
  if (loc.row && loc.column) parts.push('第 ' + loc.row + ' 行、第 ' + loc.column + ' 列')
  if (loc.paragraph) parts.push('段落 ' + loc.paragraph)
  if (loc.image) parts.push('图 ' + loc.image)
  if (!parts.length && loc.block) parts.push('文档区块 ' + loc.block)
  if (!parts.length && loc.kind === 'chunk') {
    if (loc.section_path) parts.push(loc.section_path)
    else if (loc.source) parts.push(loc.source)
    if (typeof loc.chunk_index === 'number') parts.push('片段 #' + (loc.chunk_index + 1))
    if (!parts.length) parts.push('研报片段')
  }
  if (loc.bbox) parts.push('区域 ' + loc.bbox.join(', '))
  return parts.join(' · ')
}

export function formatMultiLocations(location?: SourceLocation): string {
  if (!location) return ''
  if (location.locations?.length) {
    const labels = [...new Set(location.locations.map(formatSourceLocation).filter(Boolean))]
    if (labels.length > 0) return labels.join(' / ')
  }
  return formatSourceLocation(location)
}
