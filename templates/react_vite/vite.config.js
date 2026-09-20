import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// The platform owns this file (Phase 27.8). The generated app is src/ only.
//
// `base: './'` matters: the built page is served from a plain static server in
// verification and from whatever folder the user puts it in afterwards, so its
// asset URLs must be relative. With the default '/', a build served from a
// subfolder loads nothing and the page is blank.
export default defineConfig({
  plugins: [react()],
  base: './',
  server: {
    // In dev, /api goes to the Python backend, so the frontend can call
    // '/api/...' with no host and no CORS.
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
  build: { outDir: 'dist', emptyOutDir: true },
})
