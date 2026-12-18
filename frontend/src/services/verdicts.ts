// 事实级核验明细展示逻辑（纯函数，不依赖 Vue/DOM）。
import { formatSourceLocation } from './location'
import type { Verdict, VerdictEvidenceLocation, VerdictOperand } from '@/types/events'

const NON_CURRENCY_TAGS = new Set(['PERCENT', 'MULTIPLE', 'UNSPECIFIED', 'INVALID'])

export const DECISION_LABELS: Record<string, string> = {
  supported: '已核实',
  contradicted: '与证据矛盾',
  missing: '证据缺失',
  non_claim: '非事实陈述',
}

export type VerdictTone = 'ok' | 'neutral' | 'bad'

export interface VerdictSummary {
  passed: number
  total: number
  allPassed: boolean
}

export function isVerdictNonClaim(v: Verdict): boolean {
  return v.decision === 'non_claim'
}

export function isVerdictPassing(v: Verdict): boolean {
  return v.supported || isVerdictNonClaim(v)
}

export function verdictTone(v: Verdict): VerdictTone {
  if (isVerdictNonClaim(v)) return 'neutral'
  return v.supported ? 'ok' : 'bad'
}

export function verdictMark(v: Verdict): string {
  const tone = verdictTone(v)
  if (tone === 'neutral') return '·'
  return tone === 'ok' ? '✓' : '✗'
}

export function summarizeVerdicts(verdicts: Verdict[]): VerdictSummary {
  const passed = verdicts.filter(isVerdictPassing).length
  return {
    passed,
    total: verdicts.length,
    allPassed: passed === verdicts.length,
  }
}

export function citationIdsFor(v: Verdict): string[] {
  if (v.cited_ids?.length) {
    return v.cited_ids.map((id) => id.replace(/^\[|\]$/g, '').trim()).filter(Boolean)
  }
  if (!v.citation_id) return []
  return v.citation_id
    .split(/[+,\s]+/)
    .map((id) => id.replace(/^\[|\]$/g, '').trim())
    .filter(Boolean)
}

export function decisionLabel(decision?: string): string {
  if (!decision) return ''
  return DECISION_LABELS[decision] ?? decision
}

export function formatOperand(op: VerdictOperand): string {
  const unit = op.unit ?? ''
  const rawCur = op.currency?.trim() ?? ''
  const showCur = rawCur && !NON_CURRENCY_TAGS.has(rawCur) && !unit.includes(rawCur)
  return `${op.label} ${op.value}${unit}${showCur ? ' ' + rawCur : ''}`
}

export function formatEvidenceLocation(loc: VerdictEvidenceLocation): string {
  const formatted = formatSourceLocation(loc)
  if (formatted) return formatted
  if (loc.text) return loc.text
  return loc.kind === 'chunk' ? '研报片段' : loc.kind
}
