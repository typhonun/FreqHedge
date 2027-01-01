import { createApp } from "vue"
import { createPinia } from "pinia"   // ★ 加这行

import ElementPlus, { ElMessage } from "element-plus"
import "element-plus/dist/index.css"
import "element-plus/theme-chalk/dark/css-vars.css"   // Element Plus 暗色变量（html.dark 驱动）
import "./assets/styles/variables.css"   // 设计变量（--bg-card/--primary-color 等），重构时丢失的 import

import App from "./App.vue"
import router from "./router"
import { useAuthStore } from '@/stores/authStore'
import { usePrefStore } from '@/stores/prefStore'
import { useLicenseStore } from '@/stores/licenseStore'
import { setUnauthorizedHandler, setLicenseErrorHandler } from '@/api/http' // 全局拦截器：所有 axios 请求自动带 token

import { use } from "echarts/core"
import { CanvasRenderer } from "echarts/renderers"
import { LineChart } from "echarts/charts"
import { PieChart } from "echarts/charts"
import {
  GridComponent, TooltipComponent, LegendComponent, DataZoomComponent
} from "echarts/components"

use([
  CanvasRenderer,
  LineChart,
  GridComponent,
  PieChart,
  TooltipComponent,
  LegendComponent,
  DataZoomComponent
])

const app = createApp(App)

app.use(createPinia())   // ★ Pinia 先装
app.use(router)          // ★ Router 后装
app.use(ElementPlus)

// 401 统一处理：清 token 后软跳转登录页（并保留 redirect），
// 不用 location.href 整页刷新，避免刷新瞬间多次 401 放大与循环跳转。
setUnauthorizedHandler(() => {
  const auth = useAuthStore()
  auth.token = ''
  auth.user = null
  if (router.currentRoute.value.name !== 'Login') {
    router.push({ name: 'Login', query: { redirect: router.currentRoute.value.fullPath } }).catch(() => {})
  }
})

// 订阅门控 403：统一提示（FEATURE_LOCKED / QUOTA_EXCEEDED / LICENSE_EXPIRED）
setLicenseErrorHandler((detail) => {
  ElMessage.error(detail.message || '当前套餐未解锁该功能，请前往「设置 → 订阅」升级')
})

// ★ 有 token 时先拉一次用户，再挂载
const auth = useAuthStore()
// 已登录时预取授权状态（仅当后端启用门控时才请求，避免自托管版无谓网络请求）
if (auth.token) {
  useLicenseStore().fetchStatus().catch(() => {})
}
// 载入全局偏好并应用主题色（在挂载前完成，避免主题闪烁）
usePrefStore().load()
auth.fetchMe().finally(() => {
  app.mount("#app")
})