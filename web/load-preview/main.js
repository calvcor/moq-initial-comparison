// Previsualización de la emisión de carga (docs/load-testing.md), con un <moq-watch> publicado de la familia de los
// relays externos y del publicador, independiente del de la comparación. La página /load la abre en un iframe con los
// parámetros relay, name y lang (es|en), y ajusta la altura del iframe a la que le manda esta página.
// No mide latencia glass-to-glass: muestra lo que dice el propio reproductor, incluido el timestamp del último frame
// decodificado, para ver si el publicador, el relay y el reproductor reconstruyen bien los tiempos.
import '@moq/watch/element'
import { Duration } from '@moq/clock'

const q = new URLSearchParams(location.search)
const es = q.get('lang') !== 'en'
const t = (spanish, english) => (es ? spanish : english)

const watch = document.createElement('moq-watch')
watch.setAttribute('url', q.get('relay') ?? '')
watch.setAttribute('name', q.get('name') ?? '')
watch.setAttribute('muted', '')
watch.setAttribute('follow', '')
// Solo MoQ Transport draft 18, como el publicador: así el relay no puede negociar moq-lite y todos los relays se miran
// con el mismo protocolo. Con moq-lite (el de moq-dev lo ofrece) el reproductor recibe la estimación de ancho de banda
// del relay (PROBE) y elige calidad con ella; por moq-transport no hay PROBE y solo cuenta el tamaño en pantalla.
const VERSIONS = 'moq-transport-18'
watch.setAttribute('versions', VERSIONS)
watch.append(document.createElement('canvas'))
document.getElementById('video').append(watch)
window.loadPreviewPlayer = watch

const labels = { delay: t('Latencia objetivo', 'Target latency'), rendition: t('Calidad', 'Rendition') }
for (const el of document.querySelectorAll('[data-t]')) el.textContent = labels[el.dataset.t]
document.getElementById('note').textContent = t(
  `El timestamp es el del último frame decodificado; en directo debe avanzar. Al reiniciarse la fuente, el reproductor se abre de nuevo y los contadores vuelven a cero. Reproductor: @moq/watch ${__VERSIONS__.watch} (@moq/net ${__VERSIONS__.net}). En la consola del iframe, window.loadPreviewPlayer.`,
  `The timestamp is that of the last decoded frame; live, it must advance. When the source restarts, the player reopens and its counters start from zero. Player: @moq/watch ${__VERSIONS__.watch} (@moq/net ${__VERSIONS__.net}). In the iframe console, window.loadPreviewPlayer.`,
)

// Latencia objetivo que se pide al reproductor (0 = auto, la suya)
const delay = document.getElementById('delay')
for (const ms of [0, 250, 500, 1000, 2000]) delay.append(new Option(ms ? `${ms} ms` : 'auto', String(ms)))
delay.onchange = () => {
  const ms = Number(delay.value)
  watch.delay = ms ? Duration.millis(ms) : 'auto'
}

// Calidad: auto o una de las del catálogo
const rendition = document.getElementById('rendition')
rendition.append(new Option('auto', ''))
rendition.onchange = () => watch.controls.video.target.set(rendition.value ? { name: rendition.value } : undefined)
let known = ''

const peek = (signal) => {
  try {
    return signal?.peek?.()
  } catch {
    return undefined
  }
}
const fmt = (v, digits = 0) => (v === undefined || v === null ? '--' : v.toFixed(digits))
let prev
setInterval(() => {
  const s = peek(watch.video?.out?.stats)
  const config = peek(watch.video?.source?.out?.config)
  const track = peek(watch.video?.source?.out?.track)
  const delayNow = peek(watch.sync?.out?.delay)
  const ts = peek(watch.video?.out?.timestamp)
  const estimate = peek(watch.connection?.probe)?.estimatedRecvRate
  const available = peek(watch.video?.source?.out?.available) ?? {}

  const names = Object.keys(available)
  if (names.join('|') !== known) {
    known = names.join('|')
    const selected = rendition.value
    rendition.length = 1
    for (const name of names) {
      const c = available[name]
      const text = `${c?.codedHeight ? `${c.codedHeight}p` : name}${c?.bitrate ? ` (${(c.bitrate / 1e6).toFixed(1)} Mbit/s)` : ''}`
      rendition.append(new Option(text, name))
    }
    rendition.value = names.includes(selected) ? selected : ''
  }

  // Frames tardíos por segundo desde la muestra anterior
  const now = performance.now()
  const rate = prev && s ? ((s.late - prev.late) * 1000) / (now - prev.at) : undefined
  if (s) prev = { late: s.late, at: now }
  const rows = [
    [t('Conexión', 'Connection'), peek(watch.connection?.status) ?? '--'],
    [t('Versión ofrecida', 'Offered version'), VERSIONS],
    [t('Calidad', 'Rendition'), `${config?.codedHeight ? `${config.codedHeight}p` : '--'} ${track ? `(${track})` : ''}`],
    [t('Estimación del relay', 'Relay estimate'), estimate ? `${Math.round(estimate / 1000)} kbit/s` : '--'],
    [t('Retardo aplicado', 'Applied delay'), delayNow?.asMillis ? `${fmt(delayNow.asMillis())} ms` : '--'],
    [t('Frames', 'Frames'), fmt(s?.frames)],
    [t('Frames tardíos', 'Late frames'), s ? `${fmt(s.late)} ${rate !== undefined ? `(${fmt(rate, 1)}/s)` : ''}` : '--'],
    [t('Timestamp del frame', 'Frame timestamp'), ts?.asMillis ? `${fmt(ts.asMillis(), 1)} ms` : '--'],
  ]
  const dl = document.getElementById('stats')
  dl.replaceChildren(...rows.flatMap(([k, v]) => {
    const dt = document.createElement('dt')
    const dd = document.createElement('dd')
    dt.textContent = k
    dd.textContent = v
    return [dt, dd]
  }))
}, 500)

// La página /load ajusta la altura del iframe a la de este contenido
new ResizeObserver(() => {
  parent.postMessage({ type: 'load-preview-height', height: document.documentElement.scrollHeight }, location.origin)
}).observe(document.body)
