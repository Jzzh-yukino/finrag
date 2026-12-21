<script setup lang="ts">
// 应用外壳：阅读室式报头（品牌/轻导航/连接状态）+ 主阅读区。
// 重构点：报头健康灯不再自带 setInterval——与提问门控共用 useHealth() 单例。
import { computed } from 'vue'
import { useHealth } from '@/composables/useHealth'

const { state: health, probeNow } = useHealth()

const HEALTH_TEXT = computed(() => ({
  probing: '检测中',
  ok: '知识库在线',
  degraded: '服务降级 · 本地限流',
  unreachable: '后端不可达',
}))

const healthTitle = computed(() => {
  if (health.status === 'degraded' && health.degradedReason) {
    return `${health.degradedReason}（点击立即重新探测）`
  }
  return '点击立即重新探测'
})
</script>

<template>
  <div class="app-shell">
    <header class="masthead">
      <div class="masthead-inner">
        <svg class="logo" viewBox="0 0 36 36" fill="none" aria-hidden="true">
          <defs>
            <linearGradient id="finrag-seal" x1="4" y1="2" x2="32" y2="34" gradientUnits="userSpaceOnUse">
              <stop offset="0" stop-color="#163A5F" />
              <stop offset="1" stop-color="#0C2238" />
            </linearGradient>
          </defs>
          <rect width="36" height="36" rx="9" fill="url(#finrag-seal)" />
          <rect x="0.75" y="0.75" width="34.5" height="34.5" rx="8.25" stroke="white" stroke-opacity="0.16" />
          <g stroke="white" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
            <path d="M9.5 26.5V9.5h17" />
            <path d="M14.5 9.5v17" />
            <path d="M9.5 15.5h17" />
            <path d="M9.5 21h11" />
            <path d="M19 12.5h7.5" stroke-opacity="0.72" />
          </g>
        </svg>
        <h1>FinRAG 研报问答</h1>
        <nav class="top-nav" aria-label="主导航">
          <router-link to="/" class="nav-link" exact-active-class="active">研报问答</router-link>
          <router-link to="/documents" class="nav-link" active-class="active">文档与索引</router-link>
          <router-link to="/traces" class="nav-link" active-class="active">运行遥测</router-link>
        </nav>
        <button class="health" :class="health.status" :title="healthTitle" @click="probeNow">
          <span class="dot" />{{ HEALTH_TEXT[health.status] ?? health.status }}
        </button>
      </div>
    </header>
    <main class="reading-room"><router-view /></main>
  </div>
</template>

<style scoped>
.app-shell { min-height: 100dvh; display: flex; flex-direction: column; }
.masthead {
  position: sticky; top: 0; z-index: 20;
  background: rgba(255, 255, 255, .86);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border-bottom: 1px solid var(--line);
}
.masthead-inner, .reading-room { width: min(calc(100% - 48px), 1200px); margin-inline: auto; }
.masthead-inner { min-height: 64px; display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.logo { width: 36px; height: 36px; flex: none; filter: drop-shadow(0 2px 4px rgba(15, 41, 66, 0.16)); }
h1 { font: 700 1.375rem/1.25 var(--serif); letter-spacing: -.02em; color: var(--ink); }
.top-nav {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-left: 8px;
  padding: 3px;
  border-radius: 999px;
  background: var(--paper);
  border: 1px solid var(--line);
}
.nav-link {
  padding: 4px 12px;
  border-radius: 999px;
  font-size: var(--text-sm);
  font-weight: 500;
  color: var(--ink-dim);
  text-decoration: none;
  white-space: nowrap;
  transition: background-color .16s var(--ease), color .16s var(--ease);
}
.nav-link:hover { color: var(--accent); }
.nav-link.active {
  background: var(--sheet);
  color: var(--accent);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.06);
}
.health {
  display: inline-flex; align-items: center; gap: 8px; margin-left: auto;
  padding: 6px 13px; border: 1px solid var(--line-strong); border-radius: 999px;
  background: var(--sheet); color: var(--ink-dim); font-size: var(--text-sm); font-weight: 500; white-space: nowrap;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  transition: background-color .18s var(--ease), border-color .18s var(--ease), color .18s var(--ease), transform .18s var(--ease);
}
.health:hover { transform: translateY(-1px); }
.health.ok { background: var(--teal-soft); border-color: var(--teal-border); color: var(--teal); }
.health.degraded { background: var(--gold-soft); border-color: var(--gold-border); color: var(--gold); }
.health.unreachable { background: var(--red-soft); border-color: var(--red-border); color: var(--red); }
.health.probing { background: var(--gold-soft); border-color: var(--gold-border); color: var(--gold); }
.dot { width: 8px; height: 8px; border-radius: 50%; flex: none; }
.health.ok .dot { background: var(--teal); box-shadow: 0 0 0 3px rgba(13, 122, 102, 0.18); }
.health.degraded .dot { background: var(--gold); box-shadow: 0 0 0 3px rgba(180, 83, 9, 0.18); }
.health.unreachable .dot { background: var(--red); box-shadow: 0 0 0 3px rgba(180, 35, 24, 0.16); }
.health.probing .dot { background: var(--gold); animation: pulse 1.4s ease-in-out infinite; }
.reading-room { flex: 1; padding-block: clamp(24px, 4vw, 48px) 56px; }
@media (max-width: 760px) {
  .masthead-inner, .reading-room { width: calc(100% - 32px); }
  .masthead-inner { min-height: 60px; gap: 10px; padding-block: 8px; }
  h1 { font-size: 1.2rem; }
  .top-nav { margin-left: 0; }
  .health { padding: 5px 11px; }
  .reading-room { padding-block: 20px 40px; }
}
</style>
