import { defineConfig } from 'vite'
import { readFileSync } from 'node:fs'

// Página aparte de la previsualización de la rama de carga, con su propio @moq/watch (la familia de los relays
// externos), independiente del de la comparación. Se sirve en /load-preview/ y la página /load la abre en un iframe.
// Se construye después de la web principal, dentro de su dist/.
const version = (name) => JSON.parse(readFileSync(new URL(`./node_modules/${name}/package.json`, import.meta.url), 'utf8')).version

export default defineConfig({
  base: '/load-preview/',
  define: {
    __VERSIONS__: JSON.stringify({ watch: version('@moq/watch'), net: version('@moq/net'), hang: version('@moq/hang') }),
  },
  build: { outDir: '../dist/load-preview', emptyOutDir: true },
})
