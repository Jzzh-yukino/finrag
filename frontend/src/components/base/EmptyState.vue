<script setup lang="ts">
// 设计系统·空态（纸感）：每个空态都要告诉用户下一步做什么。
defineProps<{ icon?: string; title: string; description?: string }>()
</script>

<template>
  <div class="empty-state">
    <div v-if="icon" class="empty-icon" aria-hidden="true">{{ icon }}</div>
    <p class="empty-title">{{ title }}</p>
    <p v-if="description" class="empty-desc">{{ description }}</p>
    <div v-if="$slots.default" class="empty-actions"><slot /></div>
  </div>
</template>

<style scoped>
.empty-state { padding: 26px 0; border-top: 1px solid var(--line); }
.empty-icon { color: var(--accent); }
.empty-title { margin-block: 4px; font: 600 var(--text-heading)/1.4 var(--serif); }
.empty-desc { max-width: 66ch; font-size: var(--text-sm); color: var(--ink-dim); }
.empty-actions { display: flex; gap: 10px; margin-top: 12px; }
</style>
