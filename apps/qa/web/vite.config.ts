import { fileURLToPath } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'
import { mockApi } from './scripts/mock-api.ts'
import { traceViewer } from './scripts/trace-viewer.ts'

export default defineConfig(({ mode }) => ({
  base: '/qa/',
  plugins: [react(), tailwindcss(), traceViewer(), ...(mode === 'mock' ? [mockApi()] : [])],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 5175,
    strictPort: true,
    proxy: mode === 'mock' ? undefined : {
      '/qa/api': { target: 'http://127.0.0.1:8003', rewrite: (path) => path.slice('/qa'.length) },
    },
  },
  test: {
    environment: 'jsdom',
    env: { BASE_URL: '/qa/' },
    setupFiles: ['./src/test/setup.ts'],
  },
}))
