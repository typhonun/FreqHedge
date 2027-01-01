// vite.config.js
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'

// 页面路由（Vue Router history 模式）与后端 API 前缀同名冲突：
//   页面: /bots /bots/:id /logs /settings/* /positions /charts …
//   API : /bots/* /logs/* /chart/* /position/* /auth/*
 // 刷新页面时浏览器发 Accept: text/html，必须走 SPA 回退 index.html；
// XHR/fetch 的 API 请求 Accept 不含 text/html，才转发后端。
// 用 bypass 钩子按 Accept 头区分（vite proxy 支持函数式 bypass）。
const isHtmlNavigation = (req) => {
  const accept = req.headers?.accept || ''
  // 浏览器导航请求必带 text/html；API 请求（axios/fetch）不会带
  return accept.includes('text/html')
}

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
      '@features': fileURLToPath(new URL('./src/features', import.meta.url)),
      '@components': fileURLToPath(new URL('./src/components', import.meta.url)),
    }
  },
  server: {
    port: 5173,
    proxy: {
      // 同源部署：前端请求为根路径（API 前缀为空），与后端路由前缀一一对应直转（不剥前缀）。
      // 生产由 nginx 反代处理（见 docker/nginx.conf），保持双端规则一致：
      // 页面导航（Accept: text/html）不代理，交给 vite SPA 回退。
      '^/(auth|bots|position|chart|logs|exchange|combo|license)': {
        target: 'http://127.0.0.1:9000',
        changeOrigin: true,
        bypass: (req) => (isHtmlNavigation(req) ? '/index.html' : null),
      },
      // 后端 risk/scanner 路由本身以 /api 开头（见 main.py），直转不剥离
      '/api': {
        target: 'http://127.0.0.1:9000',
        changeOrigin: true,
        bypass: (req) => (isHtmlNavigation(req) ? '/index.html' : null),
      },
    }
  }
})