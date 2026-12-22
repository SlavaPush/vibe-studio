import { fileURLToPath } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  base: '/factory/',
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/factory/api': { target: 'http://127.0.0.1:8001', rewrite: (path) => path.slice('/factory'.length) },
    },
  },
  test: {
    environment: 'jsdom',
    env: { BASE_URL: '/factory/' },
    setupFiles: ['./src/test/setup.ts'],
  },
})
