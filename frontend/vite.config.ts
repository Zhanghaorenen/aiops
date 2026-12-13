import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],

  server: {
    port: 5173,

    proxy: {
      // AI 聊天请求转发给 FastAPI
      '/api/rag': { target: process.env.AIOPS_AI_PROXY_TARGET || 'http://127.0.0.1:8000', changeOrigin: true },
      '/api/chat': {
        target: process.env.AIOPS_AI_PROXY_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/api/ai/health': {
        target: process.env.AIOPS_AI_PROXY_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/api/ai/redis': {
        target: process.env.AIOPS_AI_PROXY_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },

      // 默认使用统一 FastAPI。迁移回滚时可显式指定独立业务服务。
      '/api': {
        target: process.env.AIOPS_PROXY_TARGET
          || process.env.AIOPS_AI_PROXY_TARGET
          || 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
})
