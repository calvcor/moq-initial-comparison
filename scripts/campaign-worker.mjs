#!/usr/bin/env node
// Trabajador de campañas en Chrome headless (docs/campaigns.md), para dejar el equipo midiendo sin una pestaña a la
// vista. Abre /campaign?worker=1 y lo vigila: si Chrome se cae lo vuelve a lanzar, y si la página se cuelga o
// deja de latir con una campaña en marcha, la recarga (la prueba interrumpida la repite el servidor).
//
//   node scripts/campaign-worker.mjs                                  # contra http://localhost
//   node scripts/campaign-worker.mjs --url https://testbed.ejemplo.org
//   node scripts/campaign-worker.mjs --url http://10.0.0.5 --insecure
//   node scripts/campaign-worker.mjs --url https://testbed.ejemplo.org --name lxc-moq
//
// Opciones: --url, --chrome (ruta del ejecutable; también CHROME), --port (depuración remota, 9400),
// --insecure (trata como seguro el origen HTTP de --url: hace falta por IP sin HTTPS, no con localhost) y
// --no-sandbox: Chrome sin su sandbox, solo si no arranca (p. ej. en un LXC sin privilegios y sin nesting=1).
// --software-decode: Chrome decodifica el vídeo por software (--disable-accelerated-video-decode), en los tres
// reproductores. Para equipos cuyo decodificador por hardware falla: en un portátil con Linux Mint e Intel HD 500
// (VA-API, driver iHD), el VideoDecoder de WebCodecs de MoQ daba "Decoding error" tras el primer GOP,
// mientras el <video> de DASH y WebRTC, que pasa solo a software, reproducía. Cuesta más CPU: se anuncia y va a
// cada fila (worker_decode).
// --name: trabajador independiente con ese nombre (docs/campaigns.md, trabajadores independientes), que se anuncia y monta solo los reproductores
// que le asigne una campaña que lo elija; su ventana toma el tamaño que pide el servidor (la calidad más alta de
// la emisión). Sin --name, el trabajador único. Varios en una máquina: un --port distinto cada uno.
// Un trabajador independiente abre Chrome headless y lo relanza en el modo que pida la campaña: headless o
// ventana en quiosco (--kiosk, a pantalla completa y sin barras). Para la ventana hace falta pantalla: en macOS
// la hay siempre; en Linux, la de DISPLAY (o WAYLAND_DISPLAY), p. ej. un Xvfb en el LXC. Lo anuncia al servidor.
// --role loadgen: generador de carga (docs/load-testing.md) en vez de trabajador de campañas. No abre Chrome: descarga
// del orquestador el binario moq-loadgen (cuando cambia su versión), late cada segundo en /api/load/agents/heartbeat
// con las líneas JSON del binario y le pasa por su entrada estándar lo que el orquestador quiere que genere (flujos,
// modelo de calidades). Necesita --name. --loadgen-bin RUTA usa un binario local en vez del del orquestador (p. ej. en
// macOS, para el que no se sirve ninguno). Sin orquestador durante 10 s, cierra los flujos.
// --role relay-host: muestreador de la máquina de un relay (docs/load-testing.md), solo Linux. Lee cada segundo /proc y
// el cgroup del proceso que tiene abierto el puerto UDP del relay (--relay-port, 443; o --relay-pid), guarda las muestras
// en un fichero local (--samples-dir) y las sube al orquestador al terminar cada escalón: durante la prueba solo late
// cada 10 s, sin datos, para no cargar la máquina medida. Conviene que corra con prioridad idle (el instalador lo hace).
// --relay URL dice de qué relay es (por su nombre de máquina); sin ella, sirve para cualquiera.
// Necesita Node 22 (WebSocket y fetch globales). En macOS impide que el equipo se duerma mientras corre.
// Ctrl+C cierra Chrome y borra su perfil desechable.
import { spawn } from 'node:child_process';
import {
  appendFileSync, chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, readlinkSync, renameSync, rmSync,
  unlinkSync, writeFileSync,
} from 'node:fs';
import { execFileSync } from 'node:child_process';
import { cpus, homedir, tmpdir, totalmem } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { randomBytes } from 'node:crypto';

const args = Object.fromEntries(
  process.argv.slice(2).reduce((pairs, arg, i, all) => {
    if (arg.startsWith('--')) pairs.push([arg.slice(2), all[i + 1] && !all[i + 1].startsWith('--') ? all[i + 1] : true]);
    return pairs;
  }, []),
);
const BASE = String(args.url || 'http://localhost').replace(/\/$/, '');
const PORT = Number(args.port || 9400);
const NAME = typeof args.name === 'string' ? args.name : null;
if (NAME && !/^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$/.test(NAME)) throw new Error(`--name no válido: ${NAME}`);
const SOFTWARE_DECODE = !!args['software-decode'];
const ROLE = args.role === undefined ? 'probe' : String(args.role);
if (!['probe', 'loadgen', 'relay-host'].includes(ROLE)) throw new Error(`--role no válido: ${ROLE} (probe, loadgen o relay-host)`);
if (ROLE !== 'probe' && !NAME) throw new Error(`--role ${ROLE} necesita --name`);
if (ROLE === 'relay-host' && process.platform !== 'linux') throw new Error('--role relay-host solo funciona en Linux (lee /proc)');
// Hay pantalla donde abrir una ventana
const HAS_DISPLAY = process.platform === 'darwin' || !!(process.env.DISPLAY || process.env.WAYLAND_DISPLAY);
// Modo de Chrome del trabajador independiente: headless al empezar, y el que pida la campaña después
let browserMode = 'headless';
// Ventana con la que se relanzará (la última que pidió el servidor)
let wantedViewport = { width: 1920, height: 1080 };
const workerUrl = () =>
  `${BASE}/campaign?worker=1${NAME ? `&name=${encodeURIComponent(NAME)}&browser=${browserMode}&display=${HAS_DISPLAY ? 1 : 0}${SOFTWARE_DECODE ? '&decode=software' : ''}` : ''}`;
// Cada cuánto se comprueba que la ventana tiene el tamaño que pide el servidor (trabajador independiente)
const VIEWPORT_MS = 1000;
const CHROME =
  args.chrome ||
  process.env.CHROME ||
  (process.platform === 'darwin' ? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' : 'google-chrome');
// Sin latido del trabajador durante este tiempo, con una campaña en marcha, se recarga la página
const STALE_MS = 60_000;
const CHECK_MS = 10_000;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (...m) => console.log(new Date().toLocaleString(), ...m);

let chrome = null;
// Chrome ha terminado. No vale exitCode: si lo mata una señal (p. ej. SIGKILL), exitCode se queda en null
let chromeExited = false;
let profile = null;
let ws = null;
let stopping = false;
// La pestaña ha desaparecido con Chrome vivo (/json sin páginas). Recargar no sirve: se relanza
let pageLost = false;

// Generador de carga (--role loadgen): el moq-loadgen en marcha
let loadgen = null;

function cleanup() {
  stopping = true;
  if (loadgen && loadgen.exitCode === null && loadgen.signalCode === null) {
    // Sin agente no hay quien lo controle: fuera, aunque también terminaría solo al cerrarse su entrada estándar
    try {
      loadgen.kill('SIGKILL');
    } catch {}
  }
  try {
    ws?.close();
  } catch {}
  if (chrome && !chromeExited) {
    chrome.kill('SIGTERM');
    // Si no se cierra por las buenas, a la fuerza: un Chrome huérfano seguiría reproduciendo y compartiría
    // la cola de emulación con las medidas siguientes
    const pid = chrome.pid;
    setTimeout(() => {
      try {
        process.kill(pid, 0);
        process.kill(pid, 'SIGKILL');
      } catch {}
    }, 2000).unref();
  }
  if (profile) {
    try {
      rmSync(profile, { recursive: true, force: true });
    } catch {}
  }
}
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => {
    log(ROLE === 'loadgen' ? 'Cerrando moq-loadgen y saliendo' : 'Cerrando Chrome y saliendo');
    cleanup();
    setTimeout(() => process.exit(0), 2500);
  });
}
process.on('exit', cleanup);

if (process.platform === 'darwin') {
  // Que el equipo (macOS) no se duerma mientras viva este proceso
  spawn('caffeinate', ['-i', '-s', '-w', String(process.pid)], { stdio: 'ignore' }).unref();
}

// Responde un Chrome en el puerto de depuración
const portInUse = () => fetch(`http://127.0.0.1:${PORT}/json/version`).then(() => true, () => false);

async function launch() {
  // Con otro Chrome ya en este puerto (p. ej. otro trabajador en la misma máquina sin --port propio), este script
  // tomaría su pestaña y le cambiaría la página: un trabajador sin nombre convertiría así en anónimo a uno
  // independiente. Se espera un poco por si es el Chrome anterior que aún se cierra
  for (let i = 0; i < 20 && (await portInUse()); i++) await sleep(500);
  if (await portInUse()) throw new Error(`El puerto de depuración ${PORT} ya lo usa otro Chrome (¿otro trabajador en esta máquina?): elige otro con --port`);
  profile = mkdtempSync(join(tmpdir(), 'campaign-worker-'));
  const kiosk = NAME && browserMode === 'kiosk';
  const flags = [
    ...(kiosk
      ? [
          // Ventana a pantalla completa, sin barras, en la esquina; sin que Chrome la frene si la tapa otra
          '--kiosk',
          '--window-position=0,0',
          `--window-size=${wantedViewport.width},${wantedViewport.height}`,
          '--no-first-run',
          '--disable-infobars',
          '--disable-background-timer-throttling',
          '--disable-renderer-backgrounding',
          '--disable-backgrounding-occluded-windows',
        ]
      : ['--headless=new']),
    // Metal solo existe en macOS; en Linux (p. ej. un LXC sin GPU) Chrome elige lo que haya
    ...(process.platform === 'darwin' ? ['--use-angle=metal'] : []),
    '--enable-gpu',
    '--ignore-gpu-blocklist',
    '--autoplay-policy=no-user-gesture-required',
    // El trabajador independiente empieza con la última ventana pedida y se ajusta a lo que pida el servidor
    // (fitViewport); en quiosco ya la lleva arriba
    ...(kiosk ? [] : [NAME ? `--window-size=${wantedViewport.width},${wantedViewport.height}` : '--window-size=1600,1000']),
    `--user-data-dir=${profile}`,
    `--remote-debugging-port=${PORT}`,
  ];
  if (args.insecure) flags.push(`--unsafely-treat-insecure-origin-as-secure=${new URL(BASE).origin}`);
  if (args['no-sandbox']) flags.push('--no-sandbox');
  if (SOFTWARE_DECODE) flags.push('--disable-accelerated-video-decode');
  // En un escritorio Linux, Chrome guarda sus secretos en el llavero de la sesión (gnome-keyring, KWallet) y, con un
  // perfil nuevo, pide crear uno con contraseña. El perfil es desechable y no
  // guarda nada que proteger: sin llavero
  if (process.platform === 'linux') flags.push('--password-store=basic');
  chrome = spawn(CHROME, [...flags, 'about:blank'], { stdio: 'ignore' });
  chromeExited = false;
  log(`Chrome lanzado (pid ${chrome.pid}${NAME ? `, ${browserMode}` : ''})`);
  chrome.on('exit', (code, signal) => {
    chromeExited = true;
    if (!stopping) log(`Chrome ha terminado (${signal ? `señal ${signal}` : `código ${code}`})`);
  });

  let tabs = null;
  for (let i = 0; i < 80 && !tabs; i++) {
    try {
      tabs = await (await fetch(`http://127.0.0.1:${PORT}/json`)).json();
    } catch {
      await sleep(250);
    }
  }
  const page = tabs?.find((t) => t.type === 'page');
  if (!page) throw new Error('Chrome no ofrece la pestaña por el puerto de depuración');
  ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = reject;
  });
  pageLost = false;
  ws.onclose = () => (pageLost = true);
  let id = 0;
  const pending = new Map();
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.id && pending.has(msg.id)) {
      pending.get(msg.id)(msg);
      pending.delete(msg.id);
    }
    if (msg.method === 'Inspector.targetCrashed') {
      log('La pestaña se ha colgado: se recarga');
      navigate();
    }
  };
  ws.send(JSON.stringify({ id: ++id, method: 'Inspector.enable' }));
  ws.send(JSON.stringify({ id: ++id, method: 'Page.enable' }));
  // Se abre en about:blank y se navega después: abrir la URL directamente ha dado pestañas sin el
  // reproductor de MoQ (CLAUDE.md)
  const navigate = () => {
    navigatedAt = Date.now();
    ws.send(JSON.stringify({ id: ++id, method: 'Page.navigate', params: { url: workerUrl() } }));
  };
  navigateTo = navigate;
  navigate();
  log(`Trabajador abierto en ${workerUrl()}`);
  call = (method, params = {}) =>
    new Promise((resolve) => {
      const i = ++id;
      pending.set(i, resolve);
      ws.send(JSON.stringify({ id: i, method, params }));
      setTimeout(() => pending.delete(i) && resolve(null), 5000);
    });
  return navigate;
}

// Petición por el protocolo de depuración a la pestaña abierta, y volver a abrir en ella la página del trabajador
// (las pone launch)
let call = async () => null;
let navigateTo = () => {};
// Cuándo se abrió por última vez la página: mientras carga no se comprueba su dirección (volver a abrirla abortaría
// la carga y Chrome mostraría su página de error)
let navigatedAt = 0;
const NAVIGATE_GRACE_MS = 10_000;

// Trabajador independiente: la página publica en window.__workerViewport el tamaño que pide el servidor, y aquí
// se le da a la ventana (sin escalado: un píxel CSS por píxel). La página no monta hasta que encaja.
// Con el modo de Chrome (window.__workerBrowser) igual: si pide otro, se cierra Chrome y el bucle principal lo
// relanza en ese modo. Y si la pestaña deja de ser la de este trabajador (otra dirección o sin su nombre), se le
// devuelve: sin su nombre late como trabajador único y el panel lo da por desconectado.
let blindWarned = false;
async function fitViewport() {
  const res = await call('Runtime.evaluate', {
    expression: 'JSON.stringify({ href: location.href, want: window.__workerViewport ?? null, mode: window.__workerBrowser ?? null, w: innerWidth, h: innerHeight })',
    returnByValue: true,
  });
  const value = res?.result?.result?.value;
  if (!value) return;
  const { href, want, mode, w, h } = JSON.parse(value);
  const url = new URL(href);
  const foreign = url.origin !== new URL(BASE).origin || url.searchParams.get('name') !== NAME;
  if (href !== 'about:blank' && foreign && Date.now() - navigatedAt > NAVIGATE_GRACE_MS) {
    log(`La pestaña estaba en ${href}, no en la de este trabajador: se vuelve a abrir`);
    navigateTo();
    return;
  }
  if (want) wantedViewport = want;
  if (mode && mode !== browserMode) {
    if (mode === 'kiosk' && !HAS_DISPLAY) {
      if (!blindWarned) log('La campaña pide una ventana en quiosco y aquí no hay pantalla (DISPLAY): no se monta');
      blindWarned = true;
      return;
    }
    log(`La campaña pide Chrome en modo ${mode}: se relanza`);
    browserMode = mode;
    blindWarned = false;
    chrome.kill('SIGTERM');
    return;
  }
  if (!want || (want.width === w && want.height === h)) return;
  await call('Emulation.setDeviceMetricsOverride', { width: want.width, height: want.height, deviceScaleFactor: 1, mobile: false });
  log(`Ventana a ${want.width}×${want.height} (estaba en ${w}×${h})`);
}

async function main() {
  let navigate = await launch();
  if (NAME) {
    const timer = setInterval(() => !stopping && !chromeExited && fitViewport().catch(() => {}), VIEWPORT_MS);
    timer.unref();
  }
  let staleSince = null;
  let last = '';
  while (!stopping) {
    // Cada CHECK_MS, o antes si Chrome se cierra (p. ej. para relanzarlo en otro modo)
    for (let t = 0; t < CHECK_MS && !stopping && !chromeExited && !pageLost; t += 500) await sleep(500);
    if (stopping) break; // nada de relanzar Chrome mientras se cierra
    if (pageLost && !chromeExited) {
      log('Se ha perdido la pestaña con Chrome vivo: se cierra Chrome para relanzarlo');
      chrome.kill('SIGKILL');
      for (let i = 0; i < 20 && !chromeExited; i++) await sleep(250);
    }
    if (chromeExited) {
      log(`Se vuelve a lanzar Chrome${NAME ? ` (${browserMode})` : ''}`);
      try {
        rmSync(profile, { recursive: true, force: true });
      } catch {}
      await sleep(3000);
      navigate = await launch();
      staleSince = null;
      continue;
    }
    let campaign = null;
    try {
      campaign = (await (await fetch(`${BASE}/api/status`)).json()).campaign;
    } catch {
      continue; // servidor caído: el servidor retoma la campaña al volver y la página se reengancha sola
    }
    // Un trabajador independiente solo vigila las campañas que lo usan (las demás no esperan su latido)
    const mine = NAME ? campaign?.workers?.find((w) => w.name === NAME) : null;
    const connected = NAME ? mine?.connected : campaign?.worker.connected;
    const line = !campaign
      ? 'Sin campaña en marcha'
      : NAME && !mine
        ? `Campaña «${campaign.name}»: ${campaign.state}, sin este trabajador`
        : `Campaña «${campaign.name}»: ${campaign.state}, prueba ${campaign.current ?? '-'}, trabajador ${connected ? (NAME ?? campaign.worker.id) : 'desconectado'}`;
    if (line !== last) log(line);
    last = line;
    if (campaign?.state === 'running' && (!NAME || mine) && !connected) {
      staleSince ??= Date.now();
      if (Date.now() - staleSince > STALE_MS) {
        log('La página no late con la campaña en marcha: se recarga');
        navigate();
        staleSince = null;
      }
    } else {
      staleSince = null;
    }
  }
}

// --- Generador de carga (--role loadgen) ---

const LOADGEN_DIR = typeof args['loadgen-dir'] === 'string' ? args['loadgen-dir'] : join(homedir(), '.moq-loadgen');
const LOADGEN_BIN = typeof args['loadgen-bin'] === 'string' ? args['loadgen-bin'] : null;
const BEAT_MS = 1000;
// Sin respuesta del orquestador durante este tiempo, se cierran los flujos: nadie los controla ni los mide
const ORPHAN_MS = 10_000;
// Líneas pendientes de subir como mucho (si el orquestador no responde, se pierden las más viejas)
const MAX_PENDING = 600;

async function loadgenMain() {
  const agentId = randomBytes(8).toString('hex');
  const pending = [];
  const push = (line) => {
    pending.push(line);
    if (pending.length > MAX_PENDING) pending.splice(0, pending.length - MAX_PENDING);
  };
  let binPath = LOADGEN_BIN;
  let binVersion = LOADGEN_BIN ? 'local' : null;
  let binStatus = LOADGEN_BIN ? 'local' : 'waiting';
  // Lo que se le pasó al arrancar (si cambia, se relanza) y lo último que se le pidió por la entrada estándar
  let runningKey = null;
  let runningVersion = null;
  let sent = null;
  let lastOk = Date.now();
  let lastExit = 0;
  let busyLogged = false;
  let lastLine = '';

  const alive = () => loadgen && loadgen.exitCode === null && loadgen.signalCode === null;
  const stopLoadgen = async (why) => {
    if (!alive()) return;
    log(`Se cierra moq-loadgen: ${why}`);
    const child = loadgen;
    try {
      child.stdin.end(); // con --exit-on-eof, termina solo
    } catch {}
    for (let i = 0; i < 30 && child.exitCode === null && child.signalCode === null; i++) await sleep(100);
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
  };
  const control = (desired) => ({ flows: desired.flows, quality: desired.quality, dwell_s: desired.dwell_s, ramp_per_s: desired.ramp_per_s });
  const startLoadgen = (desired) => {
    const argv = [
      '--url', desired.url, '--broadcast', desired.broadcast, '--version', desired.version,
      '--seed', String(desired.seed), '--flows', String(desired.flows), '--ramp-per-s', String(desired.ramp_per_s),
      '--quality', desired.quality, '--dwell-s', String(desired.dwell_s), '--exit-on-eof',
    ];
    if (!desired.audio) argv.push('--no-audio');
    log(`Se lanza moq-loadgen (${binVersion}): ${desired.flows} flujos contra ${desired.url} ${desired.broadcast}`);
    const child = spawn(binPath, argv, { stdio: ['pipe', 'pipe', 'pipe'], env: { ...process.env, RUST_LOG: process.env.RUST_LOG || 'warn' } });
    loadgen = child;
    sent = control(desired);
    createInterface({ input: child.stdout }).on('line', (text) => {
      try {
        push(JSON.parse(text));
      } catch {
        push({ type: 'log', line: text.slice(0, 500), t_ms: Date.now() });
      }
    });
    // tracing escribe con colores ANSI si cree que hay terminal; se quitan por si acaso
    createInterface({ input: child.stderr }).on('line', (text) =>
      push({ type: 'log', line: text.replace(/\x1b\[[0-9;]*m/g, '').slice(0, 500), t_ms: Date.now() }),
    );
    child.on('error', (e) => push({ type: 'log', line: `moq-loadgen no arranca: ${e.message}`, t_ms: Date.now() }));
    child.on('exit', (code, signal) => {
      lastExit = Date.now();
      const line = `moq-loadgen ha terminado (${signal ?? `código ${code}`})`;
      if (!stopping) log(line);
      push({ type: 'log', line, t_ms: Date.now() });
    });
    child.stdin.on('error', () => {});
  };

  const ensureBinary = async (binary) => {
    if (LOADGEN_BIN || !binary?.available || binary.version === binVersion) return;
    if (binary.platform !== process.platform || binary.arch !== process.arch) {
      if (binStatus !== 'unsupported') log(`El orquestador sirve moq-loadgen para ${binary.platform}/${binary.arch} y esta máquina es ${process.platform}/${process.arch}: usa --loadgen-bin`);
      binStatus = 'unsupported';
      return;
    }
    const path = join(LOADGEN_DIR, `moq-loadgen-${binary.version}`);
    if (!existsSync(path)) {
      log(`Descargando moq-loadgen ${binary.version} (${binary.build ?? '?'})`);
      binStatus = 'downloading';
      const response = await fetch(`${BASE}/api/load/agents/binary`);
      if (!response.ok) throw new Error(`descarga de moq-loadgen: HTTP ${response.status}`);
      mkdirSync(LOADGEN_DIR, { recursive: true });
      writeFileSync(`${path}.part`, Buffer.from(await response.arrayBuffer()));
      chmodSync(`${path}.part`, 0o755);
      renameSync(`${path}.part`, path);
    }
    binPath = path;
    binVersion = binary.version;
    binStatus = 'ready';
  };

  log(`Generador de carga ${NAME} (${agentId}) contra ${BASE}${LOADGEN_BIN ? `, binario local ${LOADGEN_BIN}` : ''}`);
  while (!stopping) {
    const t0 = Date.now();
    let reply = null;
    const lines = pending.splice(0, pending.length);
    try {
      const response = await fetch(`${BASE}/api/load/agents/heartbeat`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: NAME,
          agent_id: agentId,
          info: {
            role: 'loadgen', platform: process.platform, arch: process.arch, cpus: cpus().length,
            mem_mb: Math.round(totalmem() / 1048576), node: process.version,
            binary_version: binVersion, binary_status: binStatus, loadgen_pid: alive() ? loadgen.pid : null,
          },
          lines,
        }),
        signal: AbortSignal.timeout(5000),
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      reply = await response.json();
      lastOk = Date.now();
    } catch (e) {
      pending.unshift(...lines.slice(-MAX_PENDING));
      if (alive() && Date.now() - lastOk > ORPHAN_MS) await stopLoadgen(`sin respuesta del orquestador (${e.message})`);
    }
    if (reply) {
      if (reply.busy) {
        if (!busyLogged) log(`Otro agente usa el nombre ${NAME}: se espera a que lo deje`);
        busyLogged = true;
        await stopLoadgen('otro agente con el mismo nombre');
      } else {
        busyLogged = false;
        try {
          await ensureBinary(reply.binary);
        } catch (e) {
          binStatus = 'error';
          log(`No se pudo descargar moq-loadgen: ${e.message}`);
        }
        const desired = reply.desired;
        const key = desired && JSON.stringify([desired.url, desired.broadcast, desired.version, desired.seed, desired.audio]);
        if (!desired) {
          await stopLoadgen('el orquestador no pide carga');
        } else if (alive() && (key !== runningKey || runningVersion !== binVersion)) {
          await stopLoadgen(key !== runningKey ? 'cambia el relay, la emisión o la semilla' : 'versión nueva del binario');
        }
        if (desired && !alive() && binPath && Date.now() - lastExit > 3000) {
          startLoadgen(desired);
          runningKey = key;
          runningVersion = binVersion;
        } else if (desired && alive()) {
          const want = control(desired);
          if (JSON.stringify(want) !== JSON.stringify(sent)) {
            loadgen.stdin.write(`${JSON.stringify(want)}\n`);
            sent = want;
          }
        }
        const line = !desired ? 'Sin carga que generar' : `Generando: ${desired.flows} flujos, ${desired.quality}, permanencia ${desired.dwell_s} s`;
        if (line !== lastLine) log(line);
        lastLine = line;
      }
    }
    await sleep(Math.max(0, BEAT_MS - (Date.now() - t0)));
  }
}

// --- Muestreador del relay (--role relay-host) ---

const RELAY_PORT = Number(args['relay-port'] || 443);
const RELAY_PID = args['relay-pid'] ? Number(args['relay-pid']) : null;
const RELAY_URL = typeof args.relay === 'string' ? args.relay : null;
const SAMPLES_DIR = typeof args['samples-dir'] === 'string' ? args['samples-dir'] : join(homedir(), '.moq-relay-host');
const SAMPLE_MS = 1000;
// Hilos: cada 5 muestras (con muchos hilos es lo más caro)
const THREADS_EVERY = 5;
const HOST_BEAT_MS = 10_000;
// Muestras en memoria (2 h) y en disco (ficheros por hora, 24 h)
const RING = 7200;
const KEEP_FILES_H = 24;
const UPLOAD_CHUNK = 1800;

const readText = (path) => {
  try {
    return readFileSync(path, 'utf8');
  } catch {
    return null;
  }
};

// Sockets UDP de una tabla de /proc/.../net/udp{,6} en el puerto: inodo, colas y descartes
function udpSockets(text, port) {
  const out = [];
  for (const line of (text ?? '').split('\n').slice(1)) {
    const f = line.trim().split(/\s+/);
    if (f.length < 13) continue;
    if (parseInt(f[1].split(':')[1], 16) !== port) continue;
    const [tx, rx] = f[4].split(':').map((h) => parseInt(h, 16));
    out.push({ inode: f[9], tx_queue: tx, rx_queue: rx, drops: Number(f[12]) || 0 });
  }
  return out;
}

// El proceso que tiene abierto el puerto UDP: busca los inodos en la tabla de cada espacio de red (una vez por espacio) y
// su dueño en /proc/<pid>/fd. Solo al empezar o si el proceso desaparece: recorrer los fd de todos es lo caro
function findRelay(port) {
  if (RELAY_PID) return existsSync(`/proc/${RELAY_PID}`) ? RELAY_PID : null;
  const pids = readdirSync('/proc').filter((d) => /^\d+$/.test(d));
  const seenNs = new Set();
  const inodes = new Set();
  for (const pid of pids) {
    let ns;
    try {
      ns = readlinkSync(`/proc/${pid}/ns/net`);
    } catch {
      continue;
    }
    if (seenNs.has(ns)) continue;
    seenNs.add(ns);
    for (const table of ['udp', 'udp6']) for (const s of udpSockets(readText(`/proc/${pid}/net/${table}`), port)) inodes.add(`socket:[${s.inode}]`);
  }
  if (!inodes.size) return null;
  for (const pid of pids) {
    let fds;
    try {
      fds = readdirSync(`/proc/${pid}/fd`);
    } catch {
      continue;
    }
    for (const fd of fds) {
      try {
        if (inodes.has(readlinkSync(`/proc/${pid}/fd/${fd}`))) return Number(pid);
      } catch {}
    }
  }
  return null;
}

function keyValues(text) {
  const out = {};
  for (const line of (text ?? '').split('\n')) {
    const [k, ...rest] = line.trim().split(/\s+/);
    if (k && rest.length === 1) out[k] = Number(rest[0]);
  }
  return out;
}

// Contadores de la línea Udp de /proc/.../net/snmp (cabecera y valores en dos líneas)
function snmpUdp(text) {
  const lines = (text ?? '').split('\n').filter((l) => l.startsWith('Udp:'));
  if (lines.length < 2) return null;
  const keys = lines[0].split(/\s+/).slice(1);
  const values = lines[1].split(/\s+/).slice(1).map(Number);
  return Object.fromEntries(keys.map((k, i) => [k, values[i]]));
}

// Bytes, paquetes y descartes de todas las interfaces menos lo, en el espacio de red del relay
function netDev(text) {
  const out = { rx_bytes: 0, rx_packets: 0, rx_drop: 0, tx_bytes: 0, tx_packets: 0, tx_drop: 0 };
  for (const line of (text ?? '').split('\n').slice(2)) {
    const [iface, rest] = line.split(':');
    if (!rest || iface.trim() === 'lo') continue;
    const f = rest.trim().split(/\s+/).map(Number);
    out.rx_bytes += f[0]; out.rx_packets += f[1]; out.rx_drop += f[3];
    out.tx_bytes += f[8]; out.tx_packets += f[9]; out.tx_drop += f[11];
  }
  return out;
}

const psiTotal = (text) => {
  const m = /^some .*total=(\d+)/m.exec(text ?? '');
  return m ? Number(m[1]) : null;
};

function cgroupRaw(dir) {
  if (!dir) return null;
  const stat = keyValues(readText(`${dir}/cpu.stat`));
  if (stat.usage_usec === undefined) return null;
  const mem = readText(`${dir}/memory.current`);
  return {
    usage_usec: stat.usage_usec, nr_throttled: stat.nr_throttled ?? 0, throttled_usec: stat.throttled_usec ?? 0,
    cpu_max: (readText(`${dir}/cpu.max`) ?? '').trim() || null, mem_bytes: mem ? Number(mem) : null,
    cpu_psi_us: psiTotal(readText(`${dir}/cpu.pressure`)), mem_psi_us: psiTotal(readText(`${dir}/memory.pressure`)),
  };
}

function hostCpu() {
  const f = (readText('/proc/stat') ?? '').split('\n')[0].trim().split(/\s+/).slice(1).map(Number);
  const idle = (f[3] || 0) + (f[4] || 0);
  return { total: f.reduce((a, b) => a + b, 0), idle };
}

// Una lectura en bruto (contadores acumulados); la muestra son las diferencias con la anterior
function readRaw(pid, withThreads) {
  const stat = readText(`/proc/${pid}/stat`);
  if (!stat) return null;
  const close = stat.lastIndexOf(')');
  const comm = stat.slice(stat.indexOf('(') + 1, close);
  const f = stat.slice(close + 2).split(' ');
  const status = readText(`/proc/${pid}/status`) ?? '';
  const field = (name) => Number((new RegExp(`^${name}:\\s+(\\d+)`, 'm').exec(status) ?? [])[1] ?? NaN);
  const socks = [...udpSockets(readText(`/proc/${pid}/net/udp`), RELAY_PORT), ...udpSockets(readText(`/proc/${pid}/net/udp6`), RELAY_PORT)];
  const cgLine = (readText(`/proc/${pid}/cgroup`) ?? '').split('\n').find((l) => l.startsWith('0::'));
  const cgDir = cgLine ? `/sys/fs/cgroup${cgLine.slice(3).replace(/\/$/, '')}` : null;
  let threads = null;
  if (withThreads) {
    threads = {};
    try {
      for (const tid of readdirSync(`/proc/${pid}/task`)) {
        const t = readText(`/proc/${pid}/task/${tid}/stat`);
        if (!t) continue;
        const g = t.slice(t.lastIndexOf(')') + 2).split(' ');
        threads[tid] = Number(g[11]) + Number(g[12]);
      }
    } catch {}
  }
  const mem = keyValues((readText('/proc/meminfo') ?? '').replace(/:/g, '').replace(/ kB/g, ''));
  return {
    mono: performance.now(), t_ms: Date.now(), pid, comm,
    ticks: Number(f[11]) + Number(f[12]), threads_n: Number(f[17]), rss_kb: field('VmRSS'),
    ctx_vol: field('voluntary_ctxt_switches'), ctx_invol: field('nonvoluntary_ctxt_switches'),
    sockets: socks.length, rx_queue: socks.reduce((a, s) => a + s.rx_queue, 0), tx_queue: socks.reduce((a, s) => a + s.tx_queue, 0),
    sock_drops: socks.reduce((a, s) => a + s.drops, 0),
    udp: snmpUdp(readText(`/proc/${pid}/net/snmp`)), dev: netDev(readText(`/proc/${pid}/net/dev`)),
    cg: cgroupRaw(cgDir), cg_path: cgLine ? cgLine.slice(3) : null, root_cg: cgDir === '/sys/fs/cgroup' ? null : cgroupRaw('/sys/fs/cgroup'),
    host: hostCpu(), load1: Number((readText('/proc/loadavg') ?? '').split(' ')[0]), mem_avail_kb: mem.MemAvailable ?? null,
    threads, self_cpu_us: process.cpuUsage().user + process.cpuUsage().system, self_rss: process.memoryUsage().rss,
  };
}

let clkTck = 100;
try {
  clkTck = Number(execFileSync('getconf', ['CLK_TCK']).toString().trim()) || 100;
} catch {}

function sampleFrom(prev, cur, lastThreads) {
  const dt = (cur.mono - prev.mono) / 1000;
  const d = (a, b) => (a === null || a === undefined || b === null || b === undefined || Number.isNaN(a) || Number.isNaN(b) ? null : a - b);
  const rate = (a, b, k = 1) => {
    const v = d(a, b);
    return v === null ? null : (v * k) / dt;
  };
  const r1 = (v) => (v === null ? null : Math.round(v * 10) / 10);
  const cg = (c, p) =>
    c && p
      ? {
          cpu_pct: r1(rate(c.usage_usec, p.usage_usec, 1e-4)), throttled: d(c.nr_throttled, p.nr_throttled),
          throttled_ms: r1(d(c.throttled_usec, p.throttled_usec) / 1000), cpu_max: c.cpu_max,
          mem_mb: c.mem_bytes === null ? null : r1(c.mem_bytes / 1048576),
          cpu_psi_ms: r1(d(c.cpu_psi_us, p.cpu_psi_us) / 1000), mem_psi_ms: r1(d(c.mem_psi_us, p.mem_psi_us) / 1000),
        }
      : null;
  let threadMax = null;
  let threadsBusy = null;
  if (cur.threads && lastThreads) {
    const tdt = (cur.mono - lastThreads.mono) / 1000;
    const pcts = Object.entries(cur.threads)
      .filter(([tid]) => lastThreads.threads[tid] !== undefined)
      .map(([tid, v]) => ((v - lastThreads.threads[tid]) / clkTck / tdt) * 100);
    threadMax = pcts.length ? r1(Math.max(...pcts)) : null;
    threadsBusy = pcts.filter((p) => p > 90).length;
  }
  const hostTotal = d(cur.host.total, prev.host.total);
  return {
    type: 'relay', t_ms: cur.t_ms, interval_s: Math.round(dt * 1000) / 1000, pid: cur.pid, comm: cur.comm,
    cpu_pct: r1(rate(cur.ticks, prev.ticks, 100 / clkTck)), threads: cur.threads_n, thread_max_pct: threadMax, threads_busy: threadsBusy,
    rss_mb: r1(cur.rss_kb / 1024), ctx_invol: d(cur.ctx_invol, prev.ctx_invol), ctx_vol: d(cur.ctx_vol, prev.ctx_vol),
    sockets: cur.sockets, rx_queue: cur.rx_queue, tx_queue: cur.tx_queue, sock_drops: d(cur.sock_drops, prev.sock_drops),
    udp: cur.udp && prev.udp
      ? Object.fromEntries(['InDatagrams', 'OutDatagrams', 'InErrors', 'RcvbufErrors', 'SndbufErrors', 'NoPorts'].map((k) => [k, d(cur.udp[k], prev.udp[k])]))
      : null,
    net: {
      rx_mbps: r1(rate(cur.dev.rx_bytes, prev.dev.rx_bytes, 8e-6)), tx_mbps: r1(rate(cur.dev.tx_bytes, prev.dev.tx_bytes, 8e-6)),
      rx_pps: Math.round(rate(cur.dev.rx_packets, prev.dev.rx_packets)), tx_pps: Math.round(rate(cur.dev.tx_packets, prev.dev.tx_packets)),
      rx_drop: d(cur.dev.rx_drop, prev.dev.rx_drop), tx_drop: d(cur.dev.tx_drop, prev.dev.tx_drop),
    },
    cgroup: cg(cur.cg, prev.cg), cgroup_path: cur.cg_path, machine_cgroup: cg(cur.root_cg, prev.root_cg),
    host: {
      cpu_busy_pct: hostTotal ? r1((1 - d(cur.host.idle, prev.host.idle) / hostTotal) * 100) : null, load1: cur.load1,
      mem_avail_mb: cur.mem_avail_kb === null ? null : Math.round(cur.mem_avail_kb / 1024),
    },
    // Lo que cuesta el propio muestreador (de un núcleo)
    self: { cpu_pct: r1(rate(cur.self_cpu_us, prev.self_cpu_us, 1e-4)), rss_mb: r1(cur.self_rss / 1048576) },
  };
}

async function relayHostMain() {
  const agentId = randomBytes(8).toString('hex');
  mkdirSync(SAMPLES_DIR, { recursive: true });
  const ring = [];
  let pid = null;
  let prev = null;
  let lastThreads = null;
  let n = 0;
  let lastSearch = 0;
  let offsetMs = null;
  let rttMs = null;
  let lastNote = '';
  const note = (line) => {
    if (line !== lastNote) log(line);
    lastNote = line;
  };
  const fileFor = (t) => join(SAMPLES_DIR, `samples-${new Date(t).toISOString().slice(0, 13).replace(/[-T:]/g, '')}.jsonl`);

  const sample = () => {
    const now = Date.now();
    if (!pid && now - lastSearch > 30_000) {
      lastSearch = now;
      pid = findRelay(RELAY_PORT);
      prev = null;
      note(pid ? `Relay encontrado: PID ${pid} (${(readText(`/proc/${pid}/comm`) ?? '').trim()}), UDP ${RELAY_PORT}` : `Ningún proceso con el puerto UDP ${RELAY_PORT} abierto: se vuelve a buscar cada 30 s`);
    }
    if (!pid) return;
    const withThreads = n % THREADS_EVERY === 0;
    const cur = readRaw(pid, withThreads);
    n++;
    if (!cur) {
      note(`El relay (PID ${pid}) ha desaparecido`);
      pid = null;
      prev = null;
      lastSearch = 0;
      return;
    }
    if (prev) {
      const s = sampleFrom(prev, cur, cur.threads ? lastThreads : null);
      ring.push(s);
      if (ring.length > RING) ring.splice(0, ring.length - RING);
      try {
        appendFileSync(fileFor(s.t_ms), `${JSON.stringify(s)}\n`);
      } catch {}
    }
    if (cur.threads) lastThreads = { mono: cur.mono, threads: cur.threads };
    prev = cur;
  };

  // Las muestras de un tramo (horas locales): de memoria si las tiene, si no de los ficheros
  const samplesIn = (from, to) => {
    if (ring.length && ring[0].t_ms <= from) return ring.filter((s) => s.t_ms >= from && s.t_ms <= to);
    const out = [];
    for (let h = Math.floor(from / 3600000) * 3600000; h <= to; h += 3600000) {
      for (const line of (readText(fileFor(h)) ?? '').split('\n')) {
        if (!line) continue;
        try {
          const s = JSON.parse(line);
          if (s.t_ms >= from && s.t_ms <= to) out.push(s);
        } catch {}
      }
    }
    return out;
  };

  const prune = () => {
    const limit = Date.now() - KEEP_FILES_H * 3600000;
    for (const f of readdirSync(SAMPLES_DIR)) {
      const m = /^samples-(\d{10})\.jsonl$/.exec(f);
      if (!m) continue;
      const t = Date.UTC(+m[1].slice(0, 4), +m[1].slice(4, 6) - 1, +m[1].slice(6, 8), +m[1].slice(8, 10));
      if (t < limit - 3600000) {
        try {
          unlinkSync(join(SAMPLES_DIR, f));
        } catch {}
      }
    }
  };

  const post = async (path, body) => {
    const sent = Date.now();
    const res = await fetch(`${BASE}${path}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(15000),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const reply = await res.json();
    const back = Date.now();
    if (typeof reply.server_ms === 'number') {
      // Reloj del orquestador menos el de esta máquina, a mitad del viaje de ida y vuelta
      rttMs = back - sent;
      offsetMs = Math.round(reply.server_ms - (sent + rttMs / 2));
    }
    return reply;
  };

  const beat = async () => {
    const last = ring[ring.length - 1] ?? null;
    const reply = await post('/api/load/relay-hosts/heartbeat', {
      name: NAME, agent_id: agentId, offset_ms: offsetMs, rtt_ms: rttMs, now_ms: Date.now(),
      info: {
        role: 'relay-host', relay: RELAY_URL, port: RELAY_PORT, pid, comm: last?.comm ?? null, cpus: cpus().length,
        mem_mb: Math.round(totalmem() / 1048576), node: process.version, samples: ring.length,
        last: last && { cpu_pct: last.cpu_pct, rss_mb: last.rss_mb, thread_max_pct: last.thread_max_pct, self: last.self },
      },
    });
    // Subidas pedidas: tramos en hora del orquestador, que se pasan a la de esta máquina
    for (const up of reply.uploads ?? []) {
      if (offsetMs === null) break;
      const samples = samplesIn(up.from_ms - offsetMs, up.to_ms - offsetMs);
      for (let i = 0; i < Math.max(1, samples.length); i += UPLOAD_CHUNK) {
        const chunk = samples.slice(i, i + UPLOAD_CHUNK);
        await post('/api/load/relay-hosts/upload', {
          name: NAME, agent_id: agentId, upload_id: up.id, offset_ms: offsetMs, rtt_ms: rttMs,
          last: i + UPLOAD_CHUNK >= samples.length, samples: chunk,
        });
      }
      log(`Subidas ${samples.length} muestras del escalón ${up.step}`);
    }
  };

  log(`Muestreador del relay ${NAME} (${agentId}) contra ${BASE}; puerto UDP ${RELAY_PORT}${RELAY_URL ? `, relay ${RELAY_URL}` : ''}; muestras en ${SAMPLES_DIR}`);
  let nextBeat = 0;
  let nextPrune = 0;
  let beating = false;
  while (!stopping) {
    const t0 = performance.now();
    try {
      sample();
    } catch (e) {
      note(`Error al muestrear: ${e.message}`);
    }
    const now = Date.now();
    if (now >= nextPrune) {
      nextPrune = now + 3600000;
      try {
        prune();
      } catch {}
    }
    if (now >= nextBeat && !beating) {
      nextBeat = now + HOST_BEAT_MS;
      beating = true;
      // Sin esperarlo: el muestreo sigue a su ritmo aunque el orquestador tarde
      beat()
        .then(() => note('Conectado con el orquestador'))
        .catch((e) => note(`Sin respuesta del orquestador (${e.message}); las muestras siguen guardándose`))
        .finally(() => (beating = false));
    }
    await sleep(Math.max(0, SAMPLE_MS - (performance.now() - t0)));
  }
}

(ROLE === 'loadgen' ? loadgenMain() : ROLE === 'relay-host' ? relayHostMain() : main()).catch((e) => {
  console.error(e);
  cleanup();
  setTimeout(() => process.exit(1), 2500);
});
