import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ArrowLeft, Gauge, Play, Save, Square } from 'lucide-react';
import { SettingsButton, SettingsModal } from './SettingsModal';
import { LoadPreview } from './LoadPreview';
import { LoadAgentsPanel } from './LoadAgentsPanel';
import { RelayHostsPanel } from './RelayHostsPanel';
import type { LoadConfig, LoadState } from '../types';
import { locale, t } from '../lib/i18n';

// Página de campañas de carga (/load; docs/load-testing.md). Por ahora la fuente de carga (el relay externo en el
// que se publica la emisión, y arrancarla o pararla), los generadores de carga con N a mano y una previsualización con
// @moq/watch. En modo carga solo corre esa rama; DASH, MoQ y WebRTC se paran.

const POLL_MS = 2000;

// Log desplazable: sigue el final mientras se está en él; si se sube para leer, se queda donde está
function LogView({ lines }: { lines: string[] }) {
  const ref = useRef<HTMLPreElement>(null);
  const atBottom = useRef(true);
  const text = lines.join('\n');
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && atBottom.current) el.scrollTop = el.scrollHeight;
  }, [text]);
  return (
    <pre
      ref={ref}
      onScroll={(e) => {
        const el = e.currentTarget;
        atBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 8;
      }}
      className="h-96 overflow-auto rounded-lg bg-slate-950 border border-slate-800 p-3 text-[11px] leading-relaxed text-slate-300 whitespace-pre-wrap"
    >
      {text || t('(vacío)', '(empty)')}
    </pre>
  );
}

async function apiError(res: Response): Promise<string> {
  try {
    const body = await res.json();
    if (typeof body.detail === 'string') return body.detail;
    // Errores de validación de FastAPI: el mensaje, sin el prefijo de pydantic
    if (Array.isArray(body.detail)) return body.detail.map((d: { msg?: string }) => (d.msg ?? '').replace(/^Value error, /, '')).join('; ');
  } catch {
    // sin cuerpo JSON
  }
  return `HTTP ${res.status}`;
}

export const LoadCampaignPage: React.FC = () => {
  const [state, setState] = useState<LoadState | null>(null);
  const [form, setForm] = useState<LoadConfig | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);

  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const res = await fetch('/api/load');
        if (!res.ok) throw new Error(await apiError(res));
        const next: LoadState = await res.json();
        if (!alive) return;
        setState(next);
        setConnected(true);
      } catch {
        if (alive) setConnected(false);
      }
    };
    poll();
    const timer = setInterval(poll, POLL_MS);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, []);

  // El formulario toma lo guardado en el servidor mientras no se esté editando
  useEffect(() => {
    if (state && !dirty) setForm(state.config);
  }, [state, dirty]);

  const call = async (path: string, method: string, body?: LoadConfig) => {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(path, {
        method,
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      });
      if (!res.ok) throw new Error(await apiError(res));
      setState(await res.json());
      if (body) setDirty(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const edit = (patch: Partial<LoadConfig>) => {
    setForm((prev) => (prev ? { ...prev, ...patch } : prev));
    setDirty(true);
  };

  const publishing = !!state?.active && state.running;
  const status = !state
    ? { label: '--', style: 'bg-slate-500/20 text-slate-300 border-slate-500/30' }
    : publishing
      ? { label: t('PUBLICANDO', 'PUBLISHING'), style: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30' }
      : state.active
        ? { label: t('MODO CARGA, SIN PUBLICAR', 'LOAD MODE, NOT PUBLISHING'), style: 'bg-amber-500/20 text-amber-300 border-amber-500/30' }
        : { label: t('DETENIDA', 'STOPPED'), style: 'bg-slate-500/20 text-slate-300 border-slate-500/30' };

  const stream = state?.stream;
  const sourceLabel = stream
    ? stream.source === 'camera'
      ? t('Cámara RTSP', 'RTSP camera')
      : stream.source === 'tos'
        ? 'Tears of Steel'
        : 'Big Buck Bunny'
    : '--';

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 p-6 font-sans">
      <div className="max-w-[1200px] mx-auto space-y-4">
        <header className="flex flex-wrap items-center gap-4 pb-4 border-b border-slate-800">
          <a href="/" className="text-slate-400 hover:text-white flex items-center gap-1 text-xs">
            <ArrowLeft className="w-4 h-4" /> Dashboard
          </a>
          <div className="flex items-center gap-2">
            <span className="p-2 bg-indigo-900/60 border border-indigo-700/50 rounded-lg text-indigo-400">
              <Gauge className="w-5 h-5" />
            </span>
            <div>
              <h1 className="text-xl font-bold tracking-tight text-white">{t('Campañas de carga', 'Load campaigns')}</h1>
              <p className="text-xs text-slate-400">
                {t('Pruebas de sobrecarga de relays MoQ externos (docs/load-testing.md)', 'Overload tests of external MoQ relays (docs/load-testing.md)')}
              </p>
            </div>
          </div>
          <span className={`ml-auto text-xs ${connected ? 'text-emerald-400' : 'text-amber-500'}`}>
            {connected ? t('Servidor conectado', 'Server connected') : t('Servidor desconectado', 'Server disconnected')}
          </span>
          <SettingsButton onClick={() => setSettingsOpen(true)} />
        </header>

        {settingsOpen && <SettingsModal initial="language" onClose={() => setSettingsOpen(false)} />}

        <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-4">
          <div className="flex flex-wrap items-center gap-3">
            <h2 className="text-sm font-semibold text-white">{t('Fuente de carga', 'Load source')}</h2>
            <span className={`px-2 py-0.5 rounded border text-[11px] font-mono font-bold ${status.style}`}>{status.label}</span>
            <span className="text-xs text-slate-400">
              {t(
                'Publica la emisión actual en el relay indicado, con MoQ Transport draft 18 y CMAF. Mientras está activa, DASH, MoQ y WebRTC se paran.',
                'Publishes the current stream to the given relay, with MoQ Transport draft 18 and CMAF. While it is active, DASH, MoQ and WebRTC are stopped.',
              )}
            </span>
          </div>

          {state && !state.cmaf_supported && (
            <div className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-950/40 text-xs text-rose-200">
              {t(
                'Este servidor no tiene el moq-cli de la rama de carga (moq-load) con «import fmp4 --cmaf»: hay que reconstruir el orquestador (MOQ_LOAD_CLI_VERSION en el .env).',
                'This server lacks the load branch’s moq-cli (moq-load) with “import fmp4 --cmaf”: rebuild the orchestrator (MOQ_LOAD_CLI_VERSION in .env).',
              )}
            </div>
          )}

          <div className="grid gap-3 md:grid-cols-[2fr_1fr_auto] items-end">
            <label className="text-xs text-slate-400 space-y-1">
              <span>{t('Relay', 'Relay')}</span>
              <input
                className="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none"
                placeholder="https://relay.example.org"
                value={form?.relay_url ?? ''}
                onChange={(e) => edit({ relay_url: e.target.value })}
                disabled={!form}
                spellCheck={false}
              />
            </label>
            <label className="text-xs text-slate-400 space-y-1">
              <span>Namespace</span>
              <input
                className="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none"
                value={form?.namespace ?? ''}
                onChange={(e) => edit({ namespace: e.target.value })}
                disabled={!form}
                spellCheck={false}
              />
            </label>
            <button
              className="flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg border border-slate-700 text-xs text-slate-200 hover:border-indigo-500 disabled:opacity-40"
              disabled={!form || !dirty || busy}
              onClick={() => form && call('/api/load/config', 'PUT', form)}
              title={t('Guarda el relay y el namespace; con la fuente publicando, la relanza con ellos', 'Saves the relay and namespace; if the source is publishing, restarts it with them')}
            >
              <Save className="w-4 h-4" /> {t('Guardar', 'Save')}
            </button>
          </div>
          <p className="text-[11px] text-slate-500">
            {t(
              'https://host[:puerto][/ruta] para WebTransport, o moqt://host[:puerto][/ruta] para QUIC directo. Sin puerto, el 443. La ruta es la que pida el relay (por ejemplo, su raíz de autorización); si no pide ninguna, se publica en la raíz.',
              'https://host[:port][/path] for WebTransport, or moqt://host[:port][/path] for raw QUIC. Without a port, 443. The path is whatever the relay expects (for example, its authorization root); without one, the broadcast goes to the relay root.',
            )}
          </p>

          <div className="flex flex-wrap gap-3">
            <button
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-sm font-semibold text-white disabled:opacity-40"
              disabled={!form?.relay_url || busy || publishing || !state?.cmaf_supported}
              onClick={() => form && call('/api/load/start', 'POST', form)}
            >
              <Play className="w-4 h-4" /> {t('Iniciar fuente de carga', 'Start load source')}
            </button>
            <button
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-rose-700 hover:bg-rose-600 text-sm font-semibold text-white disabled:opacity-40"
              disabled={!state?.active || busy}
              onClick={() => call('/api/load/stop', 'POST')}
              title={t('Sale del modo carga y para la emisión entera, fuente incluida', 'Leaves load mode and stops the whole stream, source included')}
            >
              <Square className="w-4 h-4" /> {t('Parar', 'Stop')}
            </button>
          </div>

          {error && <div className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-950/40 text-xs text-rose-200">{error}</div>}
        </section>

        {state && (
          <LoadAgentsPanel
            agents={state.agents}
            publishing={publishing}
            onChange={(agents) => setState((prev) => (prev ? { ...prev, agents } : prev))}
            apiError={apiError}
          />
        )}

        {state && (
          <RelayHostsPanel
            state={state.relay_hosts}
            onChange={(relay_hosts) => setState((prev) => (prev ? { ...prev, relay_hosts } : prev))}
            apiError={apiError}
          />
        )}

        {/* Con la configuración guardada (la que usa el publicador), no con la del formulario sin guardar */}
        {state?.config.relay_url ? (
          <LoadPreview relayUrl={state.config.relay_url} namespace={state.config.namespace} streamId={state.stream_id} />
        ) : null}

        <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 grid gap-4 md:grid-cols-2 text-xs">
          <div className="space-y-1.5">
            <h3 className="text-sm font-semibold text-white mb-2">{t('Qué se publica', 'What is published')}</h3>
            <Row label={t('Fuente', 'Source')} value={stream ? `${sourceLabel}, ${stream.fps} fps, GOP ${stream.gop_size}` : '--'} />
            <Row
              label={t('Calidades', 'Renditions')}
              value={stream ? stream.renditions.map((r) => `${r.height}p ${r.bitrate_kbps} kbps`).join(' · ') : '--'}
            />
            <Row label={t('Audio', 'Audio')} value={stream ? (stream.audio ? 'Opus 128 kbps' : t('sin audio', 'none')) : '--'} />
            <Row label={t('Empaquetado', 'Packaging')} value={t('CMAF, un frame por objeto', 'CMAF, one frame per object')} />
            <p className="text-slate-500 pt-1">
              {t(
                'Es la emisión configurada en el dashboard; se cambia allí, fuera del modo carga.',
                'It is the stream configured on the dashboard; change it there, outside load mode.',
              )}
            </p>
          </div>
          <div className="space-y-1.5">
            <h3 className="text-sm font-semibold text-white mb-2">{t('Publicador', 'Publisher')}</h3>
            <Row label="moq-cli" value={state?.publisher ?? '--'} />
            <Row label={t('Versión de MoQ', 'MoQ version')} value={state?.connect_version ?? '--'} />
            <Row label={t('Entrada', 'Input')} value={state ? t(`UDP ${state.port} → MP4 fragmentado`, `UDP ${state.port} → fragmented MP4`) : '--'} />
            <Row label={t('Fuente maestra', 'Master source')} value={state ? (state.source_running ? t('emitiendo', 'running') : t('parada', 'stopped')) : '--'} />
            <Row
              label={t('Publicando desde', 'Publishing since')}
              value={publishing && state?.started_ms ? new Date(state.started_ms).toLocaleTimeString(locale) : '--'}
            />
            <Row label={t('Reinicios automáticos', 'Automatic restarts')} value={state ? String(state.restarts) : '--'} />
            <Row label={t('Anomalías de ingesta', 'Ingest anomalies')} value={state ? String(state.anomalies) : '--'} />
          </div>
        </section>

        <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-2">
          <h3 className="text-sm font-semibold text-white">{t('Log de la rama de carga', 'Load branch log')}</h3>
          <p className="text-[11px] text-slate-500">
            {t(
              'Se conserva entre los relanzamientos del supervisor, que se marcan con una línea «=====»; al iniciar la fuente empieza de nuevo. Si te desplazas hacia arriba, no salta al final.',
              'Kept across supervisor relaunches, which are marked with a "=====" line; starting the source begins a new one. Scrolled up, it does not jump to the end.',
            )}
          </p>
          <LogView lines={state?.log ?? []} />
        </section>
      </div>
    </div>
  );
};

const Row: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <div className="flex gap-2">
    <span className="text-slate-400 min-w-[11rem]">{label}</span>
    <span className="font-mono text-slate-200">{value}</span>
  </div>
);
