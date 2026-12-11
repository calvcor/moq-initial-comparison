import { defineConfig } from 'vite'
import { readFileSync } from 'node:fs'

// Reproductor embebido del inspector de MoQ, con su propio @moq/watch, independiente del de la comparación y del de
// /load-preview/. Se sirve en /inspect-preview/ y la página /inspect lo abre en un iframe. Se construye después de la web
// principal, dentro de su dist/.
const version = (name) => JSON.parse(readFileSync(new URL(`./node_modules/${name}/package.json`, import.meta.url), 'utf8')).version

export default defineConfig({
  base: '/inspect-preview/',
  define: {
    __VERSIONS__: JSON.stringify({ watch: version('@moq/watch'), net: version('@moq/net'), hang: version('@moq/hang') }),
  },
  build: { outDir: '../dist/inspect-preview', emptyOutDir: true },
})
