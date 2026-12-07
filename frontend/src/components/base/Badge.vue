<script setup lang="ts">
defineProps<{
  tone?: 'neutral' | 'accent' | 'ok' | 'warn' | 'err'
  mono?: boolean
}>()
</script>

<template>
  <span class="badge" :class="[tone ?? 'neutral', { numeric: mono ?? true }]"><slot /></span>
</template>

<style scoped>
.badge {
  display: inline-flex; align-items: center; padding: 2px 9px; border-radius: 999px;
  color: var(--ink-dim); background: var(--paper-2); font-size: var(--text-sm); font-weight: 500;
}
.numeric { font-variant-numeric: tabular-nums; }
.accent { color: var(--accent); background: var(--accent-soft); }
.ok { color: var(--teal); background: var(--teal-soft); }
.warn { color: var(--gold); background: var(--gold-soft); }
.err { color: var(--red); background: var(--red-soft); }
</style>
