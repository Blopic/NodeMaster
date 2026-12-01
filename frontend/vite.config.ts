import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  resolve: { preserveSymlinks: true },
  server: { host: '127.0.0.1', proxy: { '/api': 'http://127.0.0.1:8765' } },
  build: { outDir: '../nodemaster/static', emptyOutDir: true },
})
