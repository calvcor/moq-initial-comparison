// Previsualización de la emisión de carga (docs/load-testing.md), con el <moq-watch> publicado de la familia de los
// relays externos y su interfaz (<moq-watch-ui>: calidad, estadísticas). Parámetros: relay, name, lang (es|en).
// No mide latencia glass-to-glass: muestra lo que dice el propio reproductor, incluido el timestamp del último frame
// decodificado, para ver si el publicador, el relay y el reproductor reconstruyen bien los tiempos.
import '@moq/watch/element'
import '@moq/watch/ui'
import { Duration } from '@moq/clock'

const q = new URLSearchParams(location.search)
const es = q.get('lang') !== 'en'
const t = (spanish, english) => (es ? spanish : english)
const relay = q.get('relay') ?? ''
const name = q.get('name') ?? ''

const ui = document.createElement('moq-watch-ui')
const watch = document.createElement('moq-watch')
watch.setAttribute('url', relay)
watch.setAttribute('name', name)
watch.setAttribute('muted', '')
watch.setAttribute('follow', '')
watch.append(document.createElement('canvas'))
ui.append(watch)
document.getElementById('player').append(ui)
window.loadPreviewPlayer = watch

// Latencia objetivo que se pide al reproductor (0 = auto, la suya)
const DELAYS = [0, 250, 500, 1000, 2000]
const bar = document.getElementById('bar')
const select = document.createElement('select')
for (const ms of DELAYS) select.append(new Option(ms ? `${ms} ms` : t('auto', 'auto'), String(ms)))
select.onchange = () => {
  const ms = Number(select.value)
  watch.delay = ms ? Duration.millis(ms) : 'auto'
}
const label = document.createElement('span')
label.textContent = t('Latencia objetivo ', 'Target latency ')
label.append(select)
const stats = document.createElement('span')
stats.style.display = 'contents'
const versions = document.createElement('span')
versions.className = 'muted'
versions.textContent = `@moq/watch ${__VERSIONS__.watch} (@moq/net ${__VERSIONS__.net})`
bar.append(label, stats, versions)

const peek = (signal) => {
  try {
    return signal?.peek?.()
  } catch {
    return undefined
  }
}
const field = (title, value) => `<span>${title}: <b>${value ?? '--'}</b></span>`
let prev
setInterval(() => {
  const s = peek(watch.video?.out?.stats)
  const config = peek(watch.video?.source?.out?.config)
  const track = peek(watch.video?.source?.out?.track)
  const delay = peek(watch.sync?.out?.delay)
  const ts = peek(watch.video?.out?.timestamp)
  const now = performance.now()
  // Frames tardíos por segundo desde la muestra anterior
  const rate = prev && s ? ((s.late - prev.late) * 1000) / (now - prev.at) : undefined
  if (s) prev = { late: s.late, at: now }
  stats.innerHTML = [
    field(t('Estado', 'Status'), peek(watch.connection?.status)),
    field(t('Calidad', 'Rendition'), config?.codedHeight ? `${config.codedHeight}p (${track})` : track),
    field(t('Frames', 'Frames'), s?.frames),
    field(t('Tardíos', 'Late'), s ? `${s.late}${rate !== undefined ? ` (${rate.toFixed(1)}/s)` : ''}` : undefined),
    field(t('Retardo aplicado', 'Applied delay'), delay?.asMillis ? `${Math.round(delay.asMillis())} ms` : undefined),
    field(t('Timestamp', 'Timestamp'), ts?.asMillis ? `${(ts.asMillis() / 1000).toFixed(3)} s` : undefined),
  ].join('')
}, 500)
