import { createApp } from "vue"
import { createPinia } from "pinia"   // ★ 加这行

import ElementPlus from "element-plus"
import "element-plus/dist/index.css"

import App from "./App.vue"
import router from "./router"
import { useAuthStore } from '@/stores/authStore'
import { setUnauthorizedHandler } from '@/api/http' // 全局拦截器：所有 axios 请求自动带 token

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

// ★ 有 token 时先拉一次用户，再挂载
const auth = useAuthStore()
auth.fetchMe().finally(() => {
  app.mount("#app")
})