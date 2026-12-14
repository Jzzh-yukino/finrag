// 遥测页面响应式组合函数：包装 services/traces.ts 纯状态控制器。
import { computed, ref } from 'vue'
import {
  computeSuccessRate,
  createTracesController,
  type TracesControllerState,
} from '@/services/traces'

export function useTraces() {
  const state = ref<TracesControllerState>({
    windowHours: 168,
    routeFilter: '',
    statusFilter: '',
    offset: 0,
    summary: null,
    list: { total: 0, items: [] },
    loadingSummary: false,
    loadingList: false,
    errorMessage: '',
    expandedId: null,
  })

  const controller = createTracesController({
    onStateChange: (s) => {
      state.value = { ...s }
    },
  })

  const loading = computed(() => state.value.loadingSummary || state.value.loadingList)
  const successRate = computed(() => computeSuccessRate(state.value.summary))
  const totalRouteCount = computed(() => {
    const sum = (state.value.summary?.by_route ?? []).reduce((acc, r) => acc + r.count, 0)
    return Math.max(sum, 1)
  })
  const maxRefusalCount = computed(() => {
    const max = Math.max(...(state.value.summary?.refusal_reasons ?? []).map((r) => r.count), 0)
    return Math.max(max, 1)
  })

  return {
    state,
    loading,
    successRate,
    totalRouteCount,
    maxRefusalCount,
    loadAll: () => controller.loadAll(),
    setWindow: (hours: number) => controller.setWindow(hours),
    setFilters: (route: string, status: string) => controller.setFilters(route, status),
    changePage: (delta: number) => controller.changePage(delta),
    toggleExpand: (id: number) => controller.toggleExpand(id),
  }
}
