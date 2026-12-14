import React, { useState } from 'react';
import { Activity, Trash2 } from 'lucide-react';
import type { LoadStep, RelayHostsState, RelayStats, RelaySummary } from '../types';
import { locale, t } from '../lib/i18n';

// Muestreadores del relay y escalones de carga (docs/load-testing.md). El muestreador corre en la máquina del relay y
// sube sus muestras al terminar cada escalón: durante el escalón aquí solo se ve que está vivo y su última muestra.

const fmt = (v: number | null | undefined, digits = 0) => (v === null || v === undefined || Number.isNaN(v) ? '--' : v.toFixed(digits));
const meanMax = (s: RelayStats | null, digits = 0, unit = '') => (s ? `${fmt(s.mean, digits)} / ${fmt(s.max, digits)}${unit}` : '--');

export const RelayHostsPanel: React.FC<{
  state: RelayHostsState;
  onChange: (next: RelayHostsState) => void;
  apiError: (res: Response) => Promise<string>;
}> = ({ state, onChange, apiError }) => {
  const [error, setError] = useState<string | null>(null);

  const forget = async (name: string) => {
    setError(null);
    try {
      const res = await fetch(`/api/load/relay-hosts/${encodeURIComponent(name)}`, { method: 'DELETE' });
      if (!res.ok) throw new Error(await apiError(res));
      onChange(await res.json());
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <h2 className="text-sm font-semibold text-white flex items-center gap-2">
          <Activity className="w-4 h-4 text-indigo-400" /> {t('Relay y escalones', 'Relay and steps')}
        </h2>
        <span className="text-xs text-slate-400">
          {t(
            'El muestreador corre en la máquina del relay con prioridad idle y lee /proc y el cgroup cada segundo. Durante un escalón solo late cada 10 s; sus muestras se suben al cerrarse el escalón (al cambiar o parar la carga).',
            'The sampler runs on the relay machine at idle priority and reads /proc and the cgroup every second. During a step it only sends a heartbeat every 10 s; its samples are uploaded when the step closes (when the load changes or stops).',
          )}
        </span>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="text-slate-400 text-left">
            <tr className="border-b border-slate-800">
              <th className="py-1.5 pr-3">{t('Muestreador', 'Sampler')}</th>
              <th className="py-1.5 pr-3">{t('Relay', 'Relay')}</th>
              <th className="py-1.5 pr-3">{t('Proceso', 'Process')}</th>
              <th className="py-1.5 pr-3">{t('Máquina', 'Machine')}</th>
              <th className="py-1.5 pr-3">{t('Última muestra', 'Last sample')}</th>
              <th className="py-1.5 pr-3">{t('Coste propio', 'Own cost')}</th>
              <th className="py-1.5 pr-3">{t('Reloj', 'Clock')}</th>
              <th className="py-1.5 pr-3">{t('Última subida', 'Last upload')}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {state.hosts.length === 0 && (
              <tr>
                <td colSpan={9} className="py-3 text-slate-500">
                  {t(
                    'Ningún muestreador registrado. Se instala en la máquina del relay con el instalador de trabajadores y --role relay-host (docs/load-testing.md). Sin él, los escalones no tienen datos del relay.',
                    'No sampler registered. Install one on the relay machine with the worker installer and --role relay-host (docs/load-testing.md). Without it, steps have no relay data.',
                  )}
                </td>
              </tr>
            )}
            {state.hosts.map((h) => (
              <tr key={h.name} className="border-b border-slate-800/60 font-mono text-slate-200">
                <td className="py-1.5 pr-3">
                  <span className={`inline-block w-2 h-2 rounded-full mr-1.5 ${h.connected ? 'bg-emerald-400' : 'bg-slate-600'}`} />
                  {h.name}
                </td>
                <td className={`py-1.5 pr-3 ${h.matches ? 'text-slate-400' : 'text-amber-400'}`} title={h.matches ? undefined : t('No es el relay configurado: no se le piden muestras', 'Not the configured relay: no samples are requested')}>
                  {h.info.relay ?? t('cualquiera', 'any')} · UDP {h.info.port ?? '--'}
                </td>
                <td className={`py-1.5 pr-3 ${h.connected && !h.info.pid ? 'text-amber-400' : ''}`}>
                  {h.info.pid ? `${h.info.comm ?? '?'} (${h.info.pid})` : h.connected ? t('no encontrado', 'not found') : '--'}
                </td>
                <td className="py-1.5 pr-3 text-slate-400">{h.info.cpus ? `${h.info.cpus} CPU, ${fmt((h.info.mem_mb ?? 0) / 1024, 1)} GB` : '--'}</td>
                <td className="py-1.5 pr-3">
                  {h.info.last ? `CPU ${fmt(h.info.last.cpu_pct)} %, ${fmt(h.info.last.rss_mb)} MB` : '--'}
                </td>
                <td className="py-1.5 pr-3 text-slate-400" title={t('CPU (de un núcleo) y memoria del muestreador', 'Sampler CPU (of one core) and memory')}>
                  {h.info.last?.self ? `${fmt(h.info.last.self.cpu_pct, 1)} %, ${fmt(h.info.last.self.rss_mb)} MB` : '--'}
                </td>
                <td className="py-1.5 pr-3 text-slate-400" title={t('Diferencia con el reloj del orquestador (ida y vuelta)', 'Offset from the orchestrator clock (round trip)')}>
                  {h.offset_ms === null ? '--' : `${h.offset_ms > 0 ? '+' : ''}${fmt(h.offset_ms)} ms (${fmt(h.rtt_ms)})`}
                </td>
                <td className="py-1.5 pr-3 text-slate-400">
                  {h.last_upload ? `${h.last_upload.step}: ${h.last_upload.samples}` : '--'}
                </td>
                <td className="py-1.5 text-right">
                  {!h.connected && (
                    <button className="text-slate-500 hover:text-rose-400" onClick={() => forget(h.name)} title={t('Borrar del registro', 'Remove from the registry')}>
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {error && <div className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-950/40 text-xs text-rose-200">{error}</div>}

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="text-slate-400 text-left">
            <tr className="border-b border-slate-800">
              <th className="py-1.5 pr-3">{t('Escalón', 'Step')}</th>
              <th className="py-1.5 pr-3">N</th>
              <th className="py-1.5 pr-3">{t('Modelo', 'Model')}</th>
              <th className="py-1.5 pr-3">{t('Duración', 'Duration')}</th>
              <th className="py-1.5 pr-3">{t('Muestras', 'Samples')}</th>
              <th className="py-1.5 pr-3" title={t('Media / máximo, de un núcleo', 'Mean / max, of one core')}>{t('CPU relay', 'Relay CPU')}</th>
              <th className="py-1.5 pr-3" title={t('El hilo más ocupado: media / máximo', 'Busiest thread: mean / max')}>{t('Hilo máx.', 'Top thread')}</th>
              <th className="py-1.5 pr-3">{t('Memoria', 'Memory')}</th>
              <th className="py-1.5 pr-3">{t('Salida Mbit/s', 'Out Mbit/s')}</th>
              <th className="py-1.5 pr-3" title={t('Descartes del socket, errores de búfer UDP y descartes de la interfaz', 'Socket drops, UDP buffer errors and interface drops')}>
                {t('Descartes', 'Drops')}
              </th>
              <th className="py-1.5 pr-3" title={t('Veces que el cgroup limitó la CPU (del relay y de la máquina o el contenedor)', 'Times the cgroup throttled the CPU (relay, and machine or container)')}>
                {t('Limitado', 'Throttled')}
              </th>
              <th className="py-1.5 pr-3">{t('Coste muestreador', 'Sampler cost')}</th>
            </tr>
          </thead>
          <tbody>
            {state.steps.length === 0 && (
              <tr>
                <td colSpan={12} className="py-3 text-slate-500">
                  {t('Todavía no hay escalones: cada vez que se aplica una carga se abre uno.', 'No steps yet: applying a load opens one.')}
                </td>
              </tr>
            )}
            {state.steps.map((s) => (
              <StepRows key={s.id} step={s} current={s.id === state.current} />
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-[11px] text-slate-500">
        {t(
          'Cada escalón se guarda en media/load-steps/<id>/ con los informes de los generadores y las muestras del relay (GET /api/load/steps/<id>).',
          'Each step is stored in media/load-steps/<id>/ with the generators’ reports and the relay samples (GET /api/load/steps/<id>).',
        )}
      </p>
    </section>
  );
};

const StepRows: React.FC<{ step: LoadStep; current: boolean }> = ({ step: s, current }) => {
  const duration = s.ended_ms ? (s.ended_ms - s.started_ms) / 1000 : null;
  const names = Array.from(new Set([...Object.keys(s.uploads), ...Object.keys(s.relay)]));
  const head = (
    <>
      <td className="py-1.5 pr-3">
        {new Date(s.started_ms).toLocaleTimeString(locale)}
        {current && <span className="ml-1.5 text-emerald-400">{t('en curso', 'running')}</span>}
        {s.interrupted && <span className="ml-1.5 text-amber-400" title={t('Cerrado por un reinicio del orquestador', 'Closed by an orchestrator restart')}>!</span>}
      </td>
      <td className="py-1.5 pr-3">{s.target.flows}</td>
      <td className="py-1.5 pr-3 text-slate-400">
        {s.target.quality}
        {s.target.dwell_s ? `, ${s.target.dwell_s} s` : ''}
      </td>
      <td className="py-1.5 pr-3">{duration === null ? '--' : `${fmt(duration)} s`}</td>
    </>
  );
  if (!names.length)
    return (
      <tr className="border-b border-slate-800/60 font-mono text-slate-200">
        {head}
        <td colSpan={8} className="py-1.5 pr-3 text-slate-500">
          {current ? t('las muestras llegan al cerrarse', 'samples arrive when it closes') : t('sin muestreador', 'no sampler')}
        </td>
      </tr>
    );
  return (
    <>
      {names.map((name, i) => {
        const up = s.uploads[name];
        const r: RelaySummary | undefined = s.relay[name];
        const drops = r ? (r.sock_drops ?? 0) + (r.udp_rcvbuf_errors ?? 0) + (r.udp_sndbuf_errors ?? 0) + (r.net_drops ?? 0) : null;
        const throttled = r ? (r.cgroup_throttled ?? 0) + (r.machine_throttled ?? 0) : null;
        return (
          <tr key={name} className="border-b border-slate-800/60 font-mono text-slate-200">
            {i === 0 ? head : <td colSpan={4} />}
            <td className={`py-1.5 pr-3 ${r && r.coverage !== null && r.coverage < 0.95 ? 'text-amber-400' : ''}`} title={name}>
              {r ? `${r.samples}/${r.expected}` : up ? stateLabel(up.state) : '--'}
            </td>
            <td className="py-1.5 pr-3">{r ? meanMax(r.cpu_pct, 0, ' %') : '--'}</td>
            <td className={`py-1.5 pr-3 ${r?.threads_busy_max ? 'text-amber-400' : ''}`}>{r ? meanMax(r.thread_max_pct, 0, ' %') : '--'}</td>
            <td className="py-1.5 pr-3">{r?.rss_mb ? `${fmt(r.rss_mb.max)} MB` : '--'}</td>
            <td className="py-1.5 pr-3">{r ? meanMax(r.tx_mbps, 1) : '--'}</td>
            <td className={`py-1.5 pr-3 ${drops ? 'text-amber-400' : ''}`}>{drops ?? '--'}</td>
            <td className={`py-1.5 pr-3 ${throttled ? 'text-amber-400' : ''}`}>{throttled ?? '--'}</td>
            <td className="py-1.5 pr-3 text-slate-400">{r ? meanMax(r.self_cpu_pct, 1, ' %') : '--'}</td>
          </tr>
        );
      })}
    </>
  );
};

const stateLabel = (state: string) =>
  state === 'pending'
    ? t('pendiente', 'pending')
    : state === 'receiving'
      ? t('subiendo', 'uploading')
      : state === 'expired'
        ? t('caducado', 'expired')
        : state;
