<script setup lang="ts">
// 设计系统·按钮（纸感主题）：variant 决定语义色，loading 自转并禁用。
import Spinner from './Spinner.vue'

defineProps<{
  variant?: 'default' | 'primary' | 'ok' | 'err' | 'ghost'
  size?: 'sm' | 'md'
  loading?: boolean
  disabled?: boolean
  type?: 'button' | 'submit'
}>()
const emit = defineEmits<{ (e: 'click', ev: MouseEvent): void }>()
</script>

<template>
  <button
    class="base-btn"
    :class="[variant ?? 'default', size ?? 'md']"
    :disabled="disabled || loading"
    :type="type ?? 'button'"
    @click="emit('click', $event)"
  >
    <Spinner v-if="loading" />
    <slot />
  </button>
</template>

<style scoped>
.base-btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px; flex: none;
  padding: 8px 18px; border-radius: var(--radius-sm); border: 1px solid var(--line-strong);
  color: var(--ink); background: var(--sheet); font-size: var(--text-body); font-weight: 600;
  white-space: nowrap;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  transition: background-color .18s var(--ease), border-color .18s var(--ease), color .18s var(--ease), box-shadow .18s var(--ease), transform .18s var(--ease);
}
.base-btn:hover:enabled { border-color: var(--accent); transform: translateY(-1px); }
.base-btn:active:enabled { transform: translateY(0); }
.sm { padding: 5px 12px; font-size: var(--text-sm); }
.primary {
  background: var(--accent); border-color: var(--accent); color: white;
  box-shadow: 0 1px 2px rgba(10, 29, 48, 0.18), inset 0 1px 0 rgba(255, 255, 255, 0.14);
}
.primary:hover:enabled {
  background: var(--accent-deep); border-color: var(--accent-deep);
  box-shadow: 0 4px 12px -2px rgba(10, 29, 48, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.14);
}
.ok { background: var(--teal); border-color: var(--teal); color: white; }
.err { background: var(--red-soft); border-color: var(--red-border); color: var(--red); }
.ghost { background: transparent; border-color: transparent; color: var(--ink-dim); box-shadow: none; }
.ghost:hover:enabled { background: var(--accent-soft); color: var(--accent); border-color: transparent; transform: none; }
.base-btn:disabled {
  color: var(--ink-faint); background: var(--paper-2); border-color: var(--line);
  box-shadow: none; transform: none;
}
</style>
