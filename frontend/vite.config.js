// vite.config.js
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath, URL } from 'node:url'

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
      // 同源部署：前端请求走相对路径（API 前缀为空），dev 模式下由代理转发到后端根路径。
      // 生产由 nginx 反代处理（见 docker/nginx.conf），/api 前缀统一改写为根。
      '/api': {
        target: 'http://127.0.0.1:9000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
      // 旧路径兼容：后端路由本身以 /api 开头存量很少，统一改写后无需保留
    }
  }
})