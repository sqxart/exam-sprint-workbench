import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 开发时将请求送到本机 FastAPI，生产构建使用同源相对路径。
export default defineConfig({
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: { '/api': 'http://127.0.0.1:8765' },
  },
})
