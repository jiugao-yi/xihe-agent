import { defineConfig } from 'vitest/config'
import { resolve } from 'path'
import react from '@vitejs/plugin-react'

// Store-layer tests only (src/tests/) — pure logic against the mocked
// serveClient, no DOM. Component aliasing mirrors electron-vite's renderer
// config so appStore's imports (./lib/desktop, lucide-react CSS-side imports)
// resolve the same way they do in the real renderer build.
export default defineConfig({
  plugins: [react()],
  test: {
    // Per-process-domain tests: src/renderer/tests (store logic), and
    // src/main/tests when main-process coverage arrives. Kept out of the
    // renderer source dirs (src/renderer/src) — tests are not app code.
    include: ['src/renderer/tests/**/*.test.ts', 'src/main/tests/**/*.test.ts'],
    environment: 'node',
  },
  resolve: {
    alias: [
      {
        find: /^@renderer\/(.*)$/,
        replacement: resolve(__dirname, 'src/renderer/src/$1'),
      },
    ],
  },
})
