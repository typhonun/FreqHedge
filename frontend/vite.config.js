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
      // 同源部署：前端请求为根路径（API 前缀为空），与后端路由前缀一一对应直转（不剥前缀）。
      // 生产由 nginx 正则反代处理（见 docker/nginx.conf），保持双端规则一致。
      '^/(auth|bots|position|chart|logs|exchange|combo)': {
        target: 'http://127.0.0.1:9000',
        changeOrigin: true,
      },
      // 后端 risk/scanner 路由本身以 /api 开头（见 main.py），直转不剥离
      '/api': {
        target: 'http://127.0.0.1:9000',
        changeOrigin: true,
      },
    }
  }
})