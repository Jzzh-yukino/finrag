<script setup lang="ts">
// 设计系统·卡片（纸感）：统一纸面容器，title 命名 slot + 操作位。
defineProps<{ title?: string; tone?: 'default' | 'ok' | 'warn' | 'err' | 'accent' }>()
</script>

<template>
  <section class="card base-card" :class="tone ?? 'default'">
    <header v-if="title || $slots.title || $slots.actions" class="panel-head">
      <div class="base-card-title">
        <slot name="title">{{ title }}</slot>
      </div>
      <div v-if="$slots.actions" class="base-card-actions"><slot name="actions" /></div>
    </header>
    <slot />
  </section>
</template>

<style scoped>
.base-card.ok { border-left: 3px solid var(--teal); }
.base-card.warn { border-left: 3px solid var(--gold); }
.base-card.err { border-left: 3px solid var(--red); }
.base-card.accent { border-left: 3px solid var(--accent); }
.panel-head { margin-bottom: 14px; }
.base-card-title { font: 600 var(--text-heading)/1.4 var(--serif); }
.base-card-actions { display: flex; align-items: center; gap: 8px; }
</style>
