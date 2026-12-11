import React, { useEffect, useRef, useState } from 'react';
import { Eye, EyeOff } from 'lucide-react';
import * as Watch from '@moq/watch';
import * as Net from '@moq/net';
import { Signal } from '@moq/signals';
import { decodedFrame, delayValue, playerProps, toMs } from '../lib/moqApi';
import { t } from '../lib/i18n';

// Previsualización de la emisión de carga (docs/load-testing.md): el mismo @moq/watch de la comparación, suscrito a
// través del relay externo al namespace configurado. Es un suscriptor más del relay, así que no se abre sola: solo
// mientras se mira. No mide latencia glass-to-glass; muestra lo que dice el propio reproductor, incluido el timestamp
// de los frames que entrega al decodificador, para ver si el relay y el reproductor reconstruyen bien los tiempos.

const POLL_MS = 500;

/** Latencias objetivo que se pueden pedir al reproductor (ms; 0 = auto). */
const DELAYS = [0, 250, 500, 1000, 2000];

interface Snapshot {
  status?: string;
  track?: string;
  height?: number;
  frames?: number;
  late?: number;
  lateRate?: number;
  estimateKbps?: number;
  delayMs?: number;
  timestampMs?: number;
  renditions: { name: string; height?: number; bitrate?: number }[];
}

/** Lee un campo numérico de las estadísticas, que cambian de nombre entre versiones de @moq/watch. */
function num(stats: any, ...keys: string[]): number | undefined {
  for (const k of keys) if (typeof stats?.[k] === 'number') return stats[k];
  return undefined;
}

/**
 * streamId: identificador de la emisión de carga (stream_id de /api/load), que cambia cada vez que arranca su publicador
 * (Iniciar, o el supervisor al relanzarla). Al cambiar, el reproductor se abre de nuevo, con sus contadores a cero.
 */
export const LoadPreview: React.FC<{ relayUrl: string; namespace: string; streamId: number }> = ({
  relayUrl,
  namespace,
  streamId,
}) => {
  const [open, setOpen] = useState(false);
  const [delayMs, setDelayMs] = useState(0);
  const [track, setTrack] = useState('');
  const [snap, setSnap] = useState<Snapshot>({ renditions: [] });
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const playerRef = useRef<any>(null);
  const delaySignalRef = useRef<Signal<any> | null>(null);
  const targetSignalRef = useRef<Signal<any> | null>(null);

  // Solo WebTransport: el navegador no abre QUIC directo (moqt://)
  const browsable = relayUrl.startsWith('https://');

  useEffect(() => {
    if (!open || !browsable) return;
    let connection: any;
    let player: any;
    let timer: number | undefined;
    let previous: { late: number; at: number } | undefined;
    try {
      connection = new Net.Connection({ url: new URL(relayUrl), enabled: true });
      // Mantener abierto el canal PROBE para ver la estimación del relay (como en MoqPlayer); no cambia la elección
      const stopProbe = connection.probe.subscribe(() => {});
      const delaySignal = new Signal<any>('auto');
      const targetSignal = new Signal<any>(undefined);
      delaySignalRef.current = delaySignal;
      targetSignalRef.current = targetSignal;
      player = new Watch.Player(
        playerProps(connection, {
          origin: connection.origin,
          name: Net.Path.from(namespace),
          canvas: canvasRef.current || undefined,
          muted: new Signal(true),
          volume: new Signal(0.5),
          delay: delaySignal,
          target: targetSignal,
          switching: undefined,
        }) as any,
      );
      playerRef.current = player;
      (window as any).loadPreviewPlayer = player;
      timer = window.setInterval(() => {
        const stats = player.video?.out?.stats?.peek?.();
        const config = player.video?.source?.out?.config?.peek?.();
        const available = player.video?.source?.out?.available?.peek?.() ?? {};
        const late = num(stats, 'late');
        const now = performance.now();
        let lateRate: number | undefined;
        if (late !== undefined && previous) lateRate = ((late - previous.late) * 1000) / (now - previous.at);
        if (late !== undefined) previous = { late, at: now };
        const frame = decodedFrame(player) as VideoFrame | undefined;
        setSnap({
          status: connection.status?.peek?.(),
          track: player.video?.source?.out?.track?.peek?.(),
          height: config?.codedHeight,
          frames: num(stats, 'frames', 'framesDecoded'),
          late,
          lateRate,
          estimateKbps: connection.probe?.peek?.()?.estimatedRecvRate
            ? Math.round(connection.probe.peek().estimatedRecvRate / 1000)
            : undefined,
          delayMs: toMs(player.sync?.out?.delay?.peek?.()),
          // VideoFrame.timestamp: microsegundos
          timestampMs: frame ? frame.timestamp / 1000 : undefined,
          renditions: Object.entries(available as Record<string, any>).map(([name, c]) => ({
            name,
            height: c?.codedHeight,
            bitrate: c?.bitrate,
          })),
        });
      }, POLL_MS);
      return () => {
        window.clearInterval(timer);
        stopProbe?.();
        try {
          player?.close();
        } catch (_) {}
        try {
          connection?.close();
        } catch (_) {}
        playerRef.current = null;
        if ((window as any).loadPreviewPlayer === player) delete (window as any).loadPreviewPlayer;
        setSnap({ renditions: [] });
      };
    } catch (e) {
      console.warn('[Carga] No se pudo abrir la previsualización:', e);
      window.clearInterval(timer);
      return;
    }
  }, [open, browsable, relayUrl, namespace, streamId]);

  // Latencia objetivo y calidad, sin reabrir el reproductor
  useEffect(() => {
    delaySignalRef.current?.set(delayValue(playerRef.current, delayMs));
  }, [delayMs, open, streamId]);
  useEffect(() => {
    targetSignalRef.current?.set(track ? { name: track } : undefined);
  }, [track, open, streamId]);

  const fmt = (v: number | undefined, digits = 0) => (v === undefined ? '--' : v.toFixed(digits));

  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-white">{t('Previsualización', 'Preview')}</h3>
          <p className="text-[11px] text-slate-500">
            {t(
              'El mismo @moq/watch de la comparación, suscrito al namespace a través del relay. Es un suscriptor más del relay: ciérrala durante las medidas.',
              'The same @moq/watch as the comparison, subscribed to the namespace through the relay. It is one more subscriber of the relay: close it during measurements.',
            )}
          </p>
        </div>
        <button
          type="button"
          disabled={!browsable && !open}
          onClick={() => setOpen((v) => !v)}
          className="flex items-center gap-2 rounded-lg border border-slate-700 bg-slate-800 px-3 py-2 text-xs text-slate-200 hover:bg-slate-700 disabled:opacity-40"
        >
          {open ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
          {open ? t('Cerrar', 'Close') : t('Abrir', 'Open')}
        </button>
      </div>
      {!browsable && (
        <p className="text-[11px] text-amber-400">
          {t(
            'Solo con un relay https:// (WebTransport): el navegador no abre QUIC directo.',
            'Only with an https:// relay (WebTransport): the browser does not open raw QUIC.',
          )}
        </p>
      )}
      {open && (
        <div className="grid gap-4 lg:grid-cols-[2fr_1fr]">
          <canvas ref={canvasRef} className="w-full aspect-video rounded-lg bg-black" />
          <div className="space-y-3 text-xs">
            <label className="block space-y-1">
              <span className="text-slate-400">{t('Latencia objetivo', 'Target latency')}</span>
              <select
                value={delayMs}
                onChange={(e) => setDelayMs(Number(e.target.value))}
                className="w-full rounded-lg bg-slate-950 border border-slate-700 px-2 py-1.5 text-slate-200"
              >
                {DELAYS.map((d) => (
                  <option key={d} value={d}>
                    {d === 0 ? 'auto' : `${d} ms`}
                  </option>
                ))}
              </select>
            </label>
            <label className="block space-y-1">
              <span className="text-slate-400">{t('Calidad', 'Rendition')}</span>
              <select
                value={track}
                onChange={(e) => setTrack(e.target.value)}
                className="w-full rounded-lg bg-slate-950 border border-slate-700 px-2 py-1.5 text-slate-200"
              >
                <option value="">auto</option>
                {snap.renditions.map((r) => (
                  <option key={r.name} value={r.name}>
                    {r.height ? `${r.height}p` : r.name}
                    {r.bitrate ? ` (${(r.bitrate / 1e6).toFixed(1)} Mbit/s)` : ''}
                  </option>
                ))}
              </select>
            </label>
            <dl className="grid grid-cols-2 gap-x-3 gap-y-1 font-mono">
              <dt className="text-slate-500">{t('Conexión', 'Connection')}</dt>
              <dd className="text-slate-200">{snap.status ?? '--'}</dd>
              <dt className="text-slate-500">{t('Calidad', 'Rendition')}</dt>
              <dd className="text-slate-200">{snap.height ? `${snap.height}p` : '--'} {snap.track ? `(${snap.track})` : ''}</dd>
              <dt className="text-slate-500">{t('Estimación del relay', 'Relay estimate')}</dt>
              <dd className="text-slate-200">{snap.estimateKbps !== undefined ? `${snap.estimateKbps} kbit/s` : '--'}</dd>
              <dt className="text-slate-500">{t('Retardo aplicado', 'Applied delay')}</dt>
              <dd className="text-slate-200">{snap.delayMs !== undefined ? `${fmt(snap.delayMs)} ms` : '--'}</dd>
              <dt className="text-slate-500">{t('Frames', 'Frames')}</dt>
              <dd className="text-slate-200">{fmt(snap.frames)}</dd>
              <dt className="text-slate-500">{t('Frames tardíos', 'Late frames')}</dt>
              <dd className="text-slate-200">
                {fmt(snap.late)} {snap.lateRate !== undefined ? `(${fmt(snap.lateRate, 1)}/s)` : ''}
              </dd>
              <dt className="text-slate-500">{t('Timestamp del frame', 'Frame timestamp')}</dt>
              <dd className="text-slate-200">{snap.timestampMs !== undefined ? `${fmt(snap.timestampMs, 1)} ms` : '--'}</dd>
            </dl>
            <p className="text-[11px] text-slate-500">
              {t(
                'El timestamp es el del último frame decodificado; en directo debe avanzar. Al reiniciarse la fuente, el reproductor se abre de nuevo y los contadores vuelven a cero. En la consola, window.loadPreviewPlayer.',
                'The timestamp is that of the last decoded frame; live, it must advance. When the source restarts, the player reopens and its counters start from zero. In the console, window.loadPreviewPlayer.',
              )}
            </p>
          </div>
        </div>
      )}
    </section>
  );
};
