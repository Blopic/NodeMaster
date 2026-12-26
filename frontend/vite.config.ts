import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [
    vue(),
    {
      name: 'nodemaster-asset-list',
      apply: 'build',
      // Make lazy chunks visible to the offline package verifier without fetching them on startup.
      transformIndexHtml: {
        order: 'post',
        handler(html, { bundle }) {
          return Object.keys(bundle ?? {}).sort()
            .filter(file => file.startsWith('assets/') && !html.includes('/' + file))
            .map(file => ({ tag: 'meta', attrs: { name: 'nodemaster-asset', content: '/' + file } }))
        },
      },
    },
  ],
  resolve: { preserveSymlinks: true },
  server: { host: '127.0.0.1', proxy: { '/api': 'http://127.0.0.1:8765' } },
  build: { outDir: '../nodemaster/static', emptyOutDir: true },
})
