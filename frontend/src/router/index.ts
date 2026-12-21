import { createRouter, createWebHistory } from 'vue-router'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'ask', component: () => import('@/views/AskView.vue') },
    { path: '/documents', name: 'documents', component: () => import('@/views/DocumentsView.vue') },
    { path: '/traces', name: 'traces', component: () => import('@/views/TracesView.vue') },
  ],
})

export default router
