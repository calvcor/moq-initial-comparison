import React, { useEffect, useRef, useState } from 'react';
import { ArrowLeft, Download, Eye, EyeOff, Microscope, Play, RotateCcw, Save, Square } from 'lucide-react';
import { SettingsButton, SettingsModal } from './SettingsModal';
import { JsonTree, SessionDetail, implementation, roleLabel, useJson } from './InspectViews';
import type { InspectConfig, InspectState, InspectVersions, TapMessage, TapSession } from '../types';
import { lang, locale, t } from '../lib/i18n';

// Inspector de MoQ (/inspect; docs/inspection.md). Página independiente: no mide nada. Se elige la cadena (la fuente
// maestra, un moq-cli de la versión que se quiera y con el formato de entrada que admita, y un relay externo) y se ve el
// protocolo tal como pasa por el tap, un proxy transparente entre cada cliente y el relay: versiones negociadas, mensajes
// de control y, bajando, pistas, grupos, objetos y su contenido. Modo exclusivo: con él activo, el resto de ramas se paran.

const POLL_MS = 2000;

async function apiError(res: Response): Promise<string> {
  try {
    const body = await res.json();
    if (typeof body.detail === 'string') return body.detail;
    if (Array.isArray(body.detail)) return body.detail.map((d: { msg?: string }) => (d.msg ?? '').replace(/^Value error, /, '')).join('; ');
  } catch {
    // sin cuerpo JSON
  }
  return `HTTP ${res.status}`;
}

// Qué recibe moq-cli con cada formato de entrada (lo que el orquestador pone entre la compuerta y moq-cli)
const FORMAT_LABELS: Record<string, [string, string]> = {
  'fmp4-cmaf': ['fMP4 con --cmaf: cada frame, un objeto con su moof+mdat', 'fMP4 with --cmaf: each frame one object with its moof+mdat'],
  fmp4: ['fMP4 sin --cmaf: moq-cli saca las muestras del MP4', 'fMP4 without --cmaf: moq-cli extracts the samples'],
  ts: ['MPEG-TS: moq-cli lo desempaqueta', 'MPEG-TS: moq-cli demuxes it'],
  'ts-passthrough': ['MPEG-TS publicado tal cual (passthrough)', 'MPEG-TS published as is (passthrough)'],
  h264: ['H.264 Annex-B (import h264)', 'H.264 Annex-B (import h264)'],
  avc3: ['H.264 Annex-B (import avc3)', 'H.264 Annex-B (import avc3)'],
  flv: ['FLV', 'FLV'],
};
const formatLabel = (f: string) => (FORMAT_LABELS[f] ? t(FORMAT_LABELS[f][0], FORMAT_LABELS[f][1]) : f);

const inputClass =
  'w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none disabled:opacity-50';

// Dirección del tap para un navegador, con la ruta del relay (el tap la reenvía tal cual). Sin SERVER_HOST, http://: el
// reproductor pide la huella del certificado autofirmado del tap (GET /certificate.sha256) y la fija.
function tapBrowserUrl(state: InspectState): string {
  const path = (() => {
    try {
      const p = new URL(state.config.relay_url.replace(/^moqt:/, 'https:')).pathname;
      return p === '/' ? '' : p;
    } catch {
      return '';
    }
  })();
  const host = state.tap.public_host;
  return host ? `https://${host}:${state.tap.public_port}${path}` : `http://${location.hostname}:${state.tap.public_port}${path}`;
}

export const InspectPage: React.FC = () => {
  const [state, setState] = useState<InspectState | null>(null);
  const [form, setForm] = useState<InspectConfig | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
  const [versionsTick, setVersionsTick] = useState(0);

  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const res = await fetch('/api/inspect');
        if (!res.ok) throw new Error(await apiError(res));
        const next: InspectState = await res.json();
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

  useEffect(() => {
    if (state && !dirty) setForm(state.config);
  }, [state, dirty]);

  // Versiones publicadas de moq-cli: más a menudo mientras alguna se está descargando
  const versions = useJson<InspectVersions>(`/api/inspect/versions?tick=${versionsTick}`, 5000);
  const sessions = useJson<TapSession[]>(state?.active ? '/api/inspect/tap/sessions' : null);

  const call = async (path: string, method: string, body?: InspectConfig, fresh = false) => {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(path, {
        method,
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      });
      if (!res.ok) throw new Error(await apiError(res));
      const next = await res.json();
      if (next && 'config' in next) setState(next);
      if (body) setDirty(false);
      // Iniciar, Reiniciar y Guardar publicando empiezan la captura de cero: se deja de mostrar la sesión elegida, que ya no existe
      if (fresh) setSelected(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const edit = (patch: Partial<InspectConfig>) => {
    setForm((prev) => (prev ? { ...prev, ...patch } : prev));
    setDirty(true);
  };

  const chosenVersion = form?.publisher_version || versions?.default_version || '';
  const release = versions?.releases.find((r) => r.version === chosenVersion);
  const caps = release?.capabilities ?? null;
  const formats = caps?.formats ?? [];
  const connectVersions = caps?.connect_versions ?? [];

  const download = async (ver: string) => {
    setError(null);
    const res = await fetch(`/api/inspect/versions/${encodeURIComponent(ver)}/download?lang=${lang}`, { method: 'POST' });
    if (!res.ok) setError(await apiError(res));
    setVersionsTick((n) => n + 1);
  };

  const publishing = !!state?.active && state.running;
  const status = !state
    ? { label: '--', style: 'bg-slate-500/20 text-slate-300 border-slate-500/30' }
    : publishing
      ? { label: t('PUBLICANDO A TRAVÉS DEL TAP', 'PUBLISHING THROUGH THE TAP'), style: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30' }
      : state.active
        ? { label: t('MODO INSPECCIÓN, SIN PUBLICAR', 'INSPECT MODE, NOT PUBLISHING'), style: 'bg-amber-500/20 text-amber-300 border-amber-500/30' }
        : { label: t('DETENIDO', 'STOPPED'), style: 'bg-slate-500/20 text-slate-300 border-slate-500/30' };

  const ready = release?.state === 'ready';
  const known = (sessions ?? []).some((s) => s.id === selected);
  const firstOpen = (sessions ?? []).find((s) => !s.closed && s.role !== 'publisher') ?? (sessions ?? []).find((s) => !s.closed);
  const shownSelected = known ? selected : (firstOpen?.id ?? null);

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 p-6 font-sans">
      <div className="max-w-[1400px] mx-auto space-y-4">
        <header className="flex flex-wrap items-center gap-4 pb-4 border-b border-slate-800">
          <a href="/" className="text-slate-400 hover:text-white flex items-center gap-1 text-xs">
            <ArrowLeft className="w-4 h-4" /> Dashboard
          </a>
          <div className="flex items-center gap-2">
            <span className="p-2 bg-indigo-900/60 border border-indigo-700/50 rounded-lg text-indigo-400">
              <Microscope className="w-5 h-5" />
            </span>
            <div>
              <h1 className="text-xl font-bold tracking-tight text-white">{t('Inspector de MoQ', 'MoQ inspector')}</h1>
              <p className="text-xs text-slate-400">
                {t(
                  'El protocolo tal como pasa entre publicador, relay y reproductor. No mide nada (docs/inspection.md)',
                  'The protocol as it flows between publisher, relay and player. It measures nothing (docs/inspection.md)',
                )}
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
            <h2 className="text-sm font-semibold text-white">{t('Cadena', 'Chain')}</h2>
            <span className={`px-2 py-0.5 rounded border text-[11px] font-mono font-bold ${status.style}`}>{status.label}</span>
            <span className="text-xs text-slate-400">
              {t(
                'La fuente maestra, publicada con el moq-cli elegido en el tap, que la reenvía al relay. Mientras está activo, DASH, MoQ, WebRTC y la rama de carga se paran.',
                'The master source, published with the chosen moq-cli to the tap, which forwards it to the relay. While active, DASH, MoQ, WebRTC and the load branch are stopped.',
              )}
            </span>
          </div>

          <div className="grid gap-3 md:grid-cols-[2fr_1fr]">
            <label className="text-xs text-slate-400 space-y-1">
              <span>{t('Relay', 'Relay')}</span>
              <input
                className={inputClass}
                placeholder="https://relay.example.org"
                value={form?.relay_url ?? ''}
                onChange={(e) => edit({ relay_url: e.target.value })}
                disabled={!form}
                spellCheck={false}
              />
            </label>
            <label className="text-xs text-slate-400 space-y-1">
              <span>Namespace</span>
              <input className={inputClass} value={form?.namespace ?? ''} onChange={(e) => edit({ namespace: e.target.value })} disabled={!form} spellCheck={false} />
            </label>
          </div>
          <p className="text-[11px] text-slate-500">
            {t(
              'https://host[:puerto][/ruta] o moqt://host[:puerto][/ruta]. El publicador va al tap con el mismo esquema y la misma ruta, y el tap abre con el relay una sesión igual. Terminado en .hang, el catálogo es el de hang (catalog.json); en .msf, el de MSF (catalog).',
              'https://host[:port][/path] or moqt://host[:port][/path]. The publisher goes to the tap with the same scheme and path, and the tap opens the same session with the relay. Ending in .hang, the catalog is hang’s (catalog.json); in .msf, MSF’s (catalog).',
            )}
          </p>

          <div className="grid gap-3 md:grid-cols-3">
            <label className="text-xs text-slate-400 space-y-1">
              <span>{t('Publicador: moq-cli', 'Publisher: moq-cli')}</span>
              <div className="flex gap-2">
                <select
                  className={inputClass}
                  value={form?.publisher_version ?? ''}
                  onChange={(e) => edit({ publisher_version: e.target.value, input_format: '', connect_version: '' })}
                  disabled={!form}
                >
                  <option value="">
                    {t('Por defecto', 'Default')} ({versions?.default_version ?? '--'})
                  </option>
                  {versions?.releases.map((r) => (
                    <option key={r.version} value={r.version} disabled={!r.available && r.state !== 'ready'}>
                      {r.version}
                      {r.state === 'ready' ? ' ✓' : r.state === 'downloading' ? ` (${t('descargando', 'downloading')})` : r.state === 'error' ? ' (error)' : ''}
                      {r.published_at ? ` · ${r.published_at.slice(0, 10)}` : ''}
                    </option>
                  ))}
                </select>
                {release && release.state !== 'ready' && (
                  <button
                    onClick={() => download(release.version)}
                    disabled={release.state === 'downloading'}
                    title={t('Descarga esa release al servidor', 'Downloads that release to the server')}
                    className="flex items-center gap-1 px-3 rounded-lg border border-slate-700 text-xs text-slate-200 hover:border-indigo-500 disabled:opacity-40"
                  >
                    <Download className="w-4 h-4" />
                  </button>
                )}
              </div>
              {release?.error && <span className="text-rose-300">{release.error}</span>}
              {caps?.problems?.length ? <span className="text-amber-300">{caps.problems.join('; ')}</span> : null}
            </label>
            <label className="text-xs text-slate-400 space-y-1">
              <span>{t('Formato de entrada', 'Input format')}</span>
              <select className={inputClass} value={form?.input_format ?? ''} onChange={(e) => edit({ input_format: e.target.value })} disabled={!form || !ready}>
                <option value="">
                  {t('Por defecto', 'Default')} ({formats[0] ?? '--'})
                </option>
                {formats.map((f) => (
                  <option key={f} value={f}>
                    {f} · {formatLabel(f)}
                  </option>
                ))}
              </select>
            </label>
            <label className="text-xs text-slate-400 space-y-1">
              <span>{t('Versiones que ofrece el publicador', 'Versions the publisher offers')}</span>
              <select className={inputClass} value={form?.connect_version ?? ''} onChange={(e) => edit({ connect_version: e.target.value })} disabled={!form || !ready}>
                <option value="">{t('Todas las que conoce (elige el relay)', 'All it knows (the relay picks)')}</option>
                {connectVersions.map((v) => (
                  <option key={v} value={v}>
                    {t('Solo', 'Only')} {v}
                  </option>
                ))}
              </select>
            </label>
          </div>
          {!ready && release && (
            <p className="text-[11px] text-amber-300">
              {t(
                'Esa versión no está descargada en el servidor: descárgala para ver qué formatos y versiones admite.',
                'That version is not downloaded on the server: download it to see which formats and versions it supports.',
              )}
            </p>
          )}

          <div className="flex flex-wrap gap-3">
            <button
              className="flex items-center gap-1.5 px-3 py-2 rounded-lg border border-slate-700 text-xs text-slate-200 hover:border-indigo-500 disabled:opacity-40"
              disabled={!form || !dirty || busy}
              onClick={() => form && call(`/api/inspect/config?lang=${lang}`, 'PUT', form, publishing)}
              title={t('Guarda la cadena; publicando, la relanza con ella', 'Saves the chain; if publishing, restarts it with it')}
            >
              <Save className="w-4 h-4" /> {t('Guardar', 'Save')}
            </button>
            <button
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-sm font-semibold text-white disabled:opacity-40"
              disabled={!form?.relay_url || busy || publishing}
              onClick={() => form && call(`/api/inspect/start?lang=${lang}`, 'POST', form, true)}
            >
              <Play className="w-4 h-4" /> {t('Iniciar', 'Start')}
            </button>
            <button
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg border border-amber-600/60 text-sm font-semibold text-amber-200 hover:bg-amber-950/40 disabled:opacity-40"
              disabled={!state?.active || busy}
              onClick={() => call(`/api/inspect/restart?lang=${lang}`, 'POST', undefined, true)}
              title={t(
                'Reinicia toda la cadena: el tap cierra todas las sesiones y empieza la captura de cero, y la fuente (desde el principio) y el publicador vuelven a arrancar. Los reproductores vuelven a conectar solos.',
                'Restarts the whole chain: the tap closes every session and starts capturing from scratch, and the source (from the beginning) and the publisher start again. Players reconnect by themselves.',
              )}
            >
              <RotateCcw className="w-4 h-4" /> {t('Reiniciar', 'Restart')}
            </button>
            <button
              className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-rose-700 hover:bg-rose-600 text-sm font-semibold text-white disabled:opacity-40"
              disabled={!state?.active || busy}
              onClick={() => call(`/api/inspect/stop?lang=${lang}`, 'POST')}
              title={t('Sale del modo inspección', 'Leaves inspect mode')}
            >
              <Square className="w-4 h-4" /> {t('Parar', 'Stop')}
            </button>
          </div>
          {error && <div className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-950/40 text-xs text-rose-200">{error}</div>}
          {state?.tap.error && (
            <div className="px-3 py-2 rounded-lg border border-amber-500/40 bg-amber-950/30 text-xs text-amber-200">
              {t('El tap no responde', 'The tap does not answer')}: {state.tap.error}
            </div>
          )}
        </section>

        {state?.active && state.config.relay_url && <Players state={state} />}

        {/* Maestro-detalle: las sesiones a la izquierda (fijas al desplazarse) y lo de la elegida a su derecha */}
        {state?.active && (
          <div className="grid gap-4 lg:grid-cols-[22rem_minmax(0,1fr)] items-start">
            <div className="lg:sticky lg:top-4">
              <SessionsColumn state={state} sessions={sessions} selected={shownSelected} onSelect={setSelected} />
            </div>
            {shownSelected !== null ? (
              <SessionDetail key={shownSelected} id={shownSelected} />
            ) : (
              <div className="rounded-xl border border-dashed border-slate-800 p-5 text-xs text-slate-500">
                {t('Elige una sesión a la izquierda.', 'Pick a session on the left.')}
              </div>
            )}
          </div>
        )}

        {state && (
          <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-2">
            <details>
              <summary className="cursor-pointer text-sm font-semibold text-white">{t('Publicador: comando y log', 'Publisher: command and log')}</summary>
              <div className="mt-3 space-y-2 text-xs">
                <div className="font-mono text-slate-300 break-all">{state.publisher_command ?? '--'}</div>
                <div className="text-slate-400">
                  {t('Publicando desde', 'Publishing since')}: {publishing && state.started_ms ? new Date(state.started_ms).toLocaleTimeString(locale) : '--'} ·{' '}
                  {t('reinicios', 'restarts')}: {state.restarts}
                </div>
                <pre className="h-72 overflow-auto rounded-lg bg-slate-950 border border-slate-800 p-3 text-[11px] text-slate-300 whitespace-pre-wrap">
                  {state.log.join('\n') || t('(vacío)', '(empty)')}
                </pre>
                {state.capabilities && (
                  <details>
                    <summary className="cursor-pointer text-slate-400">{t('Lo que admite esta versión de moq-cli', 'What this moq-cli version supports')}</summary>
                    <JsonTree value={state.capabilities} depth={1} />
                  </details>
                )}
              </div>
            </details>
          </section>
        )}
      </div>
    </div>
  );
};

// --- Esquema de la cadena con lo negociado en cada tramo ---

// "moqt-18", "moq-lite-07" o la lista de wt-available-protocols ("\"moqt-18\", \"moq-lite-07\""), como etiquetas
const versionList = (offered: string | null) =>
  (offered ?? '')
    .split(',')
    .map((v) => v.trim().replace(/^"|"$/g, ''))
    .filter(Boolean);

const SessionsColumn: React.FC<{
  state: InspectState;
  sessions: TapSession[] | null;
  selected: number | null;
  onSelect: (id: number) => void;
}> = ({ state, sessions, selected, onSelect }) => {
  const [showClosed, setShowClosed] = useState(false);
  const all = sessions ?? [];
  const open = all.filter((s) => !s.closed);
  const closed = all.filter((s) => s.closed);
  const publishers = open.filter((s) => s.role === 'publisher');
  const players = open.filter((s) => s.role !== 'publisher');
  const relay = (() => {
    try {
      return new URL(state.config.relay_url.replace(/^moqt:/, 'https:')).host;
    } catch {
      return state.config.relay_url || '--';
    }
  })();
  const source = state.stream.source === 'camera' ? t('Cámara', 'Camera') : state.stream.source === 'tos' ? 'Tears of Steel' : 'Big Buck Bunny';
  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-4 space-y-3 text-xs">
      <div>
        <h3 className="text-sm font-semibold text-white">{t('Sesiones', 'Sessions')}</h3>
        <p className="text-[11px] text-slate-500">
          {t(
            'Cada cliente conectado al tap y su sesión con el relay: la versión negociada, las que ofrecía y qué implementación es cada extremo.',
            'Each client connected to the tap and its session with the relay: the negotiated version, the ones it offered and which implementation each end is.',
          )}
        </p>
      </div>
      <div className="rounded-lg border border-slate-700 bg-slate-950/60 p-3">
        <div className="text-[11px] uppercase tracking-wide text-slate-500 font-semibold">{t('Relay', 'Relay')}</div>
        <div className="font-semibold text-slate-100 break-words">{relay}</div>
        <div className="text-slate-400 font-mono break-words">{state.config.namespace}</div>
      </div>

      <ColumnTitle>{t('Publicador', 'Publisher')}</ColumnTitle>
      <div className="text-slate-400">
        moq-cli {state.publisher_version ?? '--'} · {source}, {state.stream.fps} fps → <span className="font-mono">{state.input_format ?? '--'}</span> ·{' '}
        {state.config.connect_version ? `${t('ofrece solo', 'offers only')} ${state.config.connect_version}` : t('ofrece todas sus versiones', 'offers all its versions')}
      </div>
      {publishers.map((s) => (
        <LegCard key={s.id} s={s} selected={selected === s.id} onSelect={onSelect} />
      ))}
      {!publishers.length && <Empty>{state.running ? t('Conectando...', 'Connecting...') : t('El publicador no está en marcha', 'The publisher is not running')}</Empty>}

      <ColumnTitle>{t('Reproductores', 'Players')}</ColumnTitle>
      {players.map((s) => (
        <LegCard key={s.id} s={s} selected={selected === s.id} onSelect={onSelect} />
      ))}
      {!players.length && <Empty>{t('Ninguno conectado al tap', 'None connected to the tap')}</Empty>}

      {closed.length > 0 && (
        <div className="space-y-1 pt-1 border-t border-slate-800">
          <div className="flex items-center gap-2">
            <button onClick={() => setShowClosed((v) => !v)} className="text-slate-400 hover:text-white">
              {showClosed ? '▾' : '▸'} {t(`Cerradas (${closed.length})`, `Closed (${closed.length})`)}
            </button>
            <button onClick={() => fetch('/api/inspect/tap/sessions', { method: 'DELETE' })} className="ml-auto text-[11px] text-slate-500 hover:text-white">
              {t('Olvidarlas', 'Forget them')}
            </button>
          </div>
          {showClosed &&
            closed.map((s) => (
              <button
                key={s.id}
                onClick={() => onSelect(s.id)}
                className={`w-full flex gap-2 rounded px-2 py-1 text-left ${selected === s.id ? 'bg-indigo-950/60' : 'hover:bg-slate-800/50'}`}
              >
                <span className="text-slate-400">#{s.id}</span>
                <span className="text-slate-300">{roleLabel(s.role, s.decoded)}</span>
                <span className="ml-auto font-mono text-slate-500">{s.protocol ?? '?'}</span>
              </button>
            ))}
        </div>
      )}
    </section>
  );
};

const ColumnTitle: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div className="text-[11px] uppercase tracking-wide text-slate-500 font-semibold">{children}</div>
);

const Empty: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div className="rounded-lg border border-dashed border-slate-800 p-3 text-slate-500">{children}</div>
);

const LegCard: React.FC<{ s: TapSession; selected: boolean; onSelect: (id: number) => void }> = ({ s, selected, onSelect }) => {
  const messages = useJson<TapMessage[]>(s.decoded ? `/api/inspect/tap/sessions/${s.id}/messages?since=0` : null, 5000);
  const offered = versionList(s.offered);
  const client = implementation(messages, 'down');
  const relay = implementation(messages, 'up');
  return (
    <button
      onClick={() => onSelect(s.id)}
      className={`w-full rounded-lg border px-3 py-2 text-left space-y-1 ${selected ? 'border-indigo-400 bg-indigo-900/40' : 'border-slate-700 bg-slate-950/40 hover:border-indigo-500'}`}
    >
      <div className="flex items-center gap-2 min-w-0">
        <span className="text-slate-500 font-mono">#{s.id}</span>
        <span className="font-semibold text-slate-100 truncate">{roleLabel(s.role, s.decoded)}</span>
        <span className="ml-auto shrink-0 whitespace-nowrap rounded bg-emerald-500/15 border border-emerald-500/30 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-emerald-300">
          {s.protocol ?? '?'}
        </span>
      </div>
      <div className="text-[11px] text-slate-500">
        {s.transport === 'quic' ? 'QUIC' : 'WebTransport'}
        {offered.length > 0 && (
          <>
            {' · '}
            {t('ofrecía', 'offered')}{' '}
            {offered.map((v, i) => (
              <React.Fragment key={v}>
                {i > 0 && ', '}
                <span className={`font-mono ${v === s.protocol ? 'text-emerald-300' : 'text-slate-400'}`}>{v}</span>
              </React.Fragment>
            ))}
          </>
        )}
      </div>
      {s.decoded
        ? (client || relay) && (
            <div className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-2 text-[11px]">
              {client && (
                <>
                  <span className="text-slate-500">{t('cliente', 'client')}</span>
                  <span className="font-mono text-slate-300 truncate" title={client}>{client}</span>
                </>
              )}
              {relay && (
                <>
                  <span className="text-slate-500">relay</span>
                  <span className="font-mono text-slate-300 truncate" title={relay}>{relay}</span>
                </>
              )}
            </div>
          )
        : (
          <div className="text-[11px] text-amber-300/90">
            {t('Esta versión no se decodifica: solo se cuentan los bytes.', 'This version is not decoded: only bytes are counted.')}
          </div>
        )}
    </button>
  );
};

// --- Reproductores: el embebido y cómo apuntar uno externo al tap ---

// Las versiones que admite el @moq/net de /inspect-preview/ (web/inspect-preview/package-lock.json), en su orden de
// preferencia (VERSIONS en connection/connect.js). La 23 es un port parcial que la librería solo ofrece si se nombra.
// Si se cambia la versión de @moq/watch de esa página, hay que revisar esta lista.
const PLAYER_VERSIONS = [
  'moq-lite-07',
  'moq-lite-06',
  'moq-lite-05',
  'moq-lite-04',
  'moq-lite-03',
  'moq-lite-02',
  'moq-lite-01',
  'moq-transport-23',
  'moq-transport-22',
  'moq-transport-20',
  'moq-transport-18',
];
const PLAYER_DEFAULT = PLAYER_VERSIONS.filter((v) => v !== 'moq-transport-23');

const Players: React.FC<{ state: InspectState }> = ({ state }) => {
  const [open, setOpen] = useState(false);
  const [offered, setOffered] = useState<string[]>(['moq-transport-18']);
  const versions = PLAYER_VERSIONS.filter((v) => offered.includes(v)).join(',');
  const toggle = (v: string) => setOffered((prev) => (prev.includes(v) ? prev.filter((x) => x !== v) : [...prev, v]));
  const [height, setHeight] = useState(360);
  const frameRef = useRef<HTMLIFrameElement>(null);
  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      if (e.origin !== location.origin || e.source !== frameRef.current?.contentWindow) return;
      if (e.data?.type === 'inspect-preview-height' && typeof e.data.height === 'number') setHeight(e.data.height);
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, []);

  const tapUrl = tapBrowserUrl(state);
  const ns = state.config.namespace;
  const src = `/inspect-preview/?${new URLSearchParams({ relay: tapUrl, name: ns, versions, lang: lang === 'en' ? 'en' : 'es' })}`;
  const host = state.tap.public_host;
  const moqWatch = host ? `https://moq.watch/${ns}?relay=${encodeURIComponent(`https://${host}:${state.tap.public_port}`)}` : null;

  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="text-sm font-semibold text-white">{t('Reproductores', 'Players')}</h3>

        <button
          type="button"
          disabled={!offered.length && !open}
          onClick={() => setOpen((v) => !v)}
          className="ml-auto flex items-center gap-2 rounded-lg disabled:opacity-40 border border-slate-700 bg-slate-800 px-3 py-2 text-xs text-slate-200 hover:bg-slate-700"
        >
          {open ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
          {open ? t('Cerrar', 'Close') : t('Abrir el embebido', 'Open embedded')}
        </button>
      </div>
      <p className="text-[11px] text-slate-500">
        {t(
          `Embebido: un @moq/watch propio (/inspect-preview/) conectado al tap (${tapUrl}), que abre la misma sesión con el relay. Ofrece las versiones marcadas y elige el relay; al cambiarlas, el reproductor abierto se conecta de nuevo.`,
          `Embedded: its own @moq/watch (/inspect-preview/) connected to the tap (${tapUrl}), which opens the same session with the relay. It offers the checked versions and the relay picks; changing them reconnects an open player.`,
        )}
      </p>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-xs">
        <span className="text-slate-400">{t('Versiones que ofrece', 'Versions it offers')}:</span>
        {PLAYER_VERSIONS.map((v) => (
          <label key={v} className="flex items-center gap-1 font-mono text-slate-300 cursor-pointer">
            <input type="checkbox" checked={offered.includes(v)} onChange={() => toggle(v)} className="accent-indigo-500" />
            {v}
          </label>
        ))}
        <button onClick={() => setOffered(['moq-transport-18'])} className="text-[11px] text-slate-400 hover:text-white">
          {t('Solo draft 18', 'Draft 18 only')}
        </button>
        <button onClick={() => setOffered(PLAYER_DEFAULT)} className="text-[11px] text-slate-400 hover:text-white">
          {t('Las de @moq/watch por defecto', '@moq/watch defaults')}
        </button>
      </div>
      <div className="text-[11px] text-slate-400 space-y-1">
        <div className="font-semibold text-slate-300">{t('Reproductores externos', 'External players')}</div>
        {host ? (
          <>
            <div>
              moq.watch:{' '}
              <a className="font-mono text-indigo-300 hover:underline break-all" href={moqWatch ?? '#'} target="_blank" rel="noreferrer">
                {moqWatch}
              </a>
            </div>
            <div>
              player.moqtail.dev, Relay URL: <span className="font-mono text-slate-200">moqt://{host}:{state.tap.public_port}</span>
            </div>
            <div className="text-slate-500">
              {t(
                'Se les da la dirección del tap en lugar de la del relay: así su sesión pasa por el tap y aparece abajo. Uno conectado directamente al relay no se ve.',
                'Give them the tap’s address instead of the relay’s: their session then goes through the tap and shows up below. One connected straight to the relay is not seen.',
              )}
            </div>
          </>
        ) : (
          <div className="text-slate-500">
            {t(
              'Sin SERVER_HOST el tap usa un certificado autofirmado que solo el reproductor embebido sabe fijar: los externos necesitan el servidor con nombre y certificado.',
              'Without SERVER_HOST the tap uses a self-signed certificate only the embedded player can pin: external players need the server with a name and certificate.',
            )}
          </div>
        )}
      </div>
      {open && (
        <iframe
          ref={frameRef}
          key={`${state.stream_id}|${src}`}
          src={src}
          title={t('Reproductor embebido del inspector', 'Inspector embedded player')}
          allow="autoplay; fullscreen"
          style={{ height }}
          className="w-full max-w-[60rem] border-0 bg-transparent"
        />
      )}
    </section>
  );
};
