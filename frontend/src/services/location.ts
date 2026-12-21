// 原文位置与口径格式化（纯函数）：供 CitationsPanel 与 VerdictsPanel 共用。
import type { SourceLocation } from '@/types/events'

export const SCOPE_DISPLAY_LABELS: Record<string, string> = {
  single_entity: '单主体口径',
}

export function scopeDisplayLabel(scope?: string | null): string {
  if (!scope) return ''
  return SCOPE_DISPLAY_LABELS[scope] ?? scope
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
