import React, { useEffect, useState } from 'react';
import { Play, Square, Trash2, Users } from 'lucide-react';
import type { LoadAgent, LoadAgentsState, LoadTarget } from '../types';
import { t } from '../lib/i18n';

// Generadores de carga (docs/load-testing.md): agentes con moq-loadgen que el orquestador controla por su latido. Aquí se
// fija N (espectadores en total, repartidos a partes iguales entre los elegidos que están conectados) y el modelo de
// calidades, a mano; las campañas de carga lo harán solas.

type Form = Omit<LoadTarget, 'active' | 'seed'> & { seed: string };

const fmt = (v: number | null | undefined, digits = 0) => (v === null || v === undefined || Number.isNaN(v) ? '--' : v.toFixed(digits));

const toForm = (target: LoadTarget): Form => ({ ...target, seed: target.seed === null ? '' : String(target.seed) });

export const LoadAgentsPanel: React.FC<{
  agents: LoadAgentsState;
  publishing: boolean;
  onChange: (next: LoadAgentsState) => void;
  apiError: (res: Response) => Promise<string>;
}> = ({ agents, publishing, onChange, apiError }) => {
  const [form, setForm] = useState<Form>(() => toForm(agents.target));
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!dirty) setForm(toForm(agents.target));
  }, [agents.target, dirty]);

  const edit = (patch: Partial<Form>) => {
    setForm((prev) => ({ ...prev, ...patch }));
    setDirty(true);
  };

  const send = async (path: string, method: string, body?: unknown) => {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(path, {
        method,
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      });
      if (!res.ok) throw new Error(await apiError(res));
      onChange(await res.json());
      return true;
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const apply = async (active: boolean) => {
    const seed = form.seed.trim() === '' ? null : Number(form.seed);
    if (seed !== null && !Number.isInteger(seed)) {
      setError(t('La semilla debe ser un número entero', 'The seed must be an integer'));
      return;
    }
    // Al parar se conserva el resto del objetivo (y la semilla sorteada, para repetirlo)
    const body: LoadTarget = active ? { ...form, seed, active } : { ...agents.target, active: false };
    if (await send('/api/load/agents/target', 'PUT', body)) setDirty(false);
  };

  const toggleChosen = (name: string) => {
    const all = agents.agents.map((a) => a.name);
    const current = form.agents.length ? form.agents : all;
    const next = current.includes(name) ? current.filter((n) => n !== name) : [...current, name].sort();
    edit({ agents: next.length === all.length ? [] : next });
  };

  const totals = agents.totals;
  const active = agents.target.active;

  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <h2 className="text-sm font-semibold text-white flex items-center gap-2">
          <Users className="w-4 h-4 text-indigo-400" /> {t('Generadores de carga', 'Load generators')}
        </h2>
        <span
          className={`px-2 py-0.5 rounded border text-[11px] font-mono font-bold ${
            active ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30' : 'bg-slate-500/20 text-slate-300 border-slate-500/30'
          }`}
        >
          {active ? t(`GENERANDO ${agents.target.flows}`, `GENERATING ${agents.target.flows}`) : t('SIN CARGA', 'NO LOAD')}
        </span>
        <span className="text-xs text-slate-400">
          {t(
            'Espectadores vacíos (moq-loadgen), cada uno con su conexión QUIC. N se reparte a partes iguales entre los generadores elegidos que están conectados; si uno se desconecta, su parte pasa a los demás.',
            'Empty viewers (moq-loadgen), each with its own QUIC connection. N is split evenly among the chosen generators that are connected; if one disconnects, its share goes to the others.',
          )}
        </span>
      </div>

      <div className="grid gap-3 md:grid-cols-[auto_2fr_auto_auto_auto_auto] items-end text-xs text-slate-400">
        <label className="flex flex-col gap-1">
          <span>{t('N (espectadores)', 'N (viewers)')}</span>
          <input
            type="number"
            min={0}
            className="w-28 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none"
            value={form.flows}
            onChange={(e) => edit({ flows: Math.max(0, Math.floor(Number(e.target.value) || 0)) })}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span title={t('Fracción del tiempo en cada calidad: por altura, nombre de pista, top o bottom', 'Share of time on each rendition: by height, track name, top or bottom')}>
            {t('Modelo de calidades', 'Quality model')}
          </span>
          <input
            className="w-full px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none"
            value={form.quality}
            onChange={(e) => edit({ quality: e.target.value })}
            placeholder="1080=0.5,720=0.25,360=0.25"
            spellCheck={false}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span title={t('Permanencia media en una calidad (exponencial); 0, sin cambios', 'Mean time on a rendition (exponential); 0, no switches')}>
            {t('Permanencia (s)', 'Dwell (s)')}
          </span>
          <input
            type="number"
            min={0}
            className="w-24 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none"
            value={form.dwell_s}
            onChange={(e) => edit({ dwell_s: Math.max(0, Number(e.target.value) || 0) })}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span title={t('Altas por segundo, entre todos los generadores', 'New viewers per second, across all generators')}>{t('Altas/s', 'Joins/s')}</span>
          <input
            type="number"
            min={0.1}
            step={0.1}
            className="w-20 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none"
            value={form.ramp_per_s}
            onChange={(e) => edit({ ramp_per_s: Math.max(0.1, Number(e.target.value) || 0.1) })}
          />
        </label>
        <label className="flex flex-col gap-1">
          <span title={t('Vacía: se sortea al aplicar y queda guardada', 'Empty: drawn when applied and kept')}>{t('Semilla', 'Seed')}</span>
          <input
            className="w-28 px-3 py-2 rounded-lg bg-slate-950 border border-slate-700 text-sm font-mono text-slate-100 focus:border-indigo-500 outline-none"
            value={form.seed}
            onChange={(e) => edit({ seed: e.target.value.replace(/[^0-9]/g, '') })}
            placeholder={t('sorteo', 'random')}
          />
        </label>
        <label className="flex items-center gap-2 pb-2">
          <input type="checkbox" checked={form.audio} onChange={(e) => edit({ audio: e.target.checked })} />
          {t('Audio', 'Audio')}
        </label>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <button
          className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-sm font-semibold text-white disabled:opacity-40"
          disabled={busy || !publishing || (active && !dirty)}
          onClick={() => apply(true)}
          title={publishing ? undefined : t('Hace falta la fuente de carga publicando', 'The load source must be publishing')}
        >
          <Play className="w-4 h-4" /> {active ? t('Aplicar cambios', 'Apply changes') : t('Generar carga', 'Generate load')}
        </button>
        <button
          className="flex items-center gap-1.5 px-4 py-2 rounded-lg bg-rose-700 hover:bg-rose-600 text-sm font-semibold text-white disabled:opacity-40"
          disabled={busy || !active}
          onClick={() => apply(false)}
        >
          <Square className="w-4 h-4" /> {t('Parar la carga', 'Stop load')}
        </button>
        {agents.target.seed !== null && (
          <span className="text-[11px] text-slate-500 font-mono">
            {t('semilla', 'seed')} {agents.target.seed}
          </span>
        )}
        {dirty && <span className="text-[11px] text-amber-400">{t('Cambios sin aplicar', 'Unapplied changes')}</span>}
      </div>

      {error && <div className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-950/40 text-xs text-rose-200">{error}</div>}

      {totals && (
        <div className="grid gap-2 grid-cols-2 md:grid-cols-6 text-xs">
          <Stat label={t('Flujos', 'Flows')} value={`${totals.receiving} / ${totals.flows_running} / ${totals.flows_target}`} hint={t('recibiendo / en marcha / objetivo', 'receiving / running / target')} />
          <Stat label="Mbit/s" value={fmt(totals.kbps / 1000, 1)} />
          <Stat label={t('fps por flujo', 'fps per flow')} value={fmt(totals.receiving ? totals.video_fps / totals.receiving : null, 1)} />
          <Stat label={t('Retraso p95 (máx.)', 'Delay p95 (max)')} value={`${fmt(totals.delay_rel_p95_max_ms)} ms`} hint={t('Relativo: llegada menos tiempo de medios, sin el historial de cada unión', 'Relative: arrival minus media time, without the join history')} />
          <Stat label={t('Fallos/s', 'Failures/s')} value={`${totals.connect_failures + totals.setup_failures + totals.disconnects}`} hint={t('conexión + preparación + desconexiones', 'connection + setup + disconnects')} />
          <Stat label={t('CPU máx. de un generador', 'Max generator CPU')} value={`${fmt(totals.cpu_pct_max)} %`} hint={t('de un núcleo', 'of one core')} />
        </div>
      )}

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="text-slate-400 text-left">
            <tr className="border-b border-slate-800">
              <th className="py-1.5 pr-3">{t('Usar', 'Use')}</th>
              <th className="py-1.5 pr-3">{t('Generador', 'Generator')}</th>
              <th className="py-1.5 pr-3">{t('Máquina', 'Machine')}</th>
              <th className="py-1.5 pr-3">{t('Parte', 'Share')}</th>
              <th className="py-1.5 pr-3">{t('Flujos', 'Flows')}</th>
              <th className="py-1.5 pr-3">{t('Calidades', 'Renditions')}</th>
              <th className="py-1.5 pr-3">Mbit/s</th>
              <th className="py-1.5 pr-3">{t('fps/flujo', 'fps/flow')}</th>
              <th className="py-1.5 pr-3">{t('Retraso p95', 'Delay p95')}</th>
              <th className="py-1.5 pr-3">{t('Fallos', 'Failures')}</th>
              <th className="py-1.5 pr-3">CPU</th>
              <th className="py-1.5 pr-3">{t('Binario', 'Binary')}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {agents.agents.length === 0 && (
              <tr>
                <td colSpan={13} className="py-3 text-slate-500">
                  {t(
                    'Ningún generador registrado. Se instala en cada máquina con el instalador de trabajadores y --role loadgen (docs/load-testing.md).',
                    'No generator registered. Install one on each machine with the worker installer and --role loadgen (docs/load-testing.md).',
                  )}
                </td>
              </tr>
            )}
            {agents.agents.map((a) => (
              <AgentRow
                key={a.name}
                agent={a}
                chosen={form.agents.length ? form.agents.includes(a.name) : true}
                onToggle={() => toggleChosen(a.name)}
                onForget={() => send(`/api/load/agents/${encodeURIComponent(a.name)}`, 'DELETE')}
                busy={busy}
                binaryVersion={agents.binary.version}
              />
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-[11px] text-slate-500">
        {t(
          `El orquestador sirve moq-loadgen ${agents.binary.available ? `(${agents.binary.build ?? '?'}, ${agents.binary.platform}/${agents.binary.arch}, ${agents.binary.version})` : '(no disponible en esta imagen)'}; cada generador lo descarga al cambiar de versión. Sin latido durante ${agents.timeout_s} s, un generador cuenta como desconectado.`,
          `The orchestrator serves moq-loadgen ${agents.binary.available ? `(${agents.binary.build ?? '?'}, ${agents.binary.platform}/${agents.binary.arch}, ${agents.binary.version})` : '(not available in this image)'}; each generator downloads it when its version changes. With no heartbeat for ${agents.timeout_s} s, a generator counts as disconnected.`,
        )}
      </p>
    </section>
  );
};

const Stat: React.FC<{ label: string; value: string; hint?: string }> = ({ label, value, hint }) => (
  <div className="rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2" title={hint}>
    <div className="text-slate-400">{label}</div>
    <div className="font-mono text-slate-100 text-sm">{value}</div>
  </div>
);

const AgentRow: React.FC<{
  agent: LoadAgent;
  chosen: boolean;
  onToggle: () => void;
  onForget: () => void;
  busy: boolean;
  binaryVersion: string | null;
}> = ({ agent: a, chosen, onToggle, onForget, busy, binaryVersion }) => {
  const r = a.last;
  const failures = r ? r.connect_failures + r.setup_failures + r.disconnects + r.gaps : null;
  // Solo si es reciente: una línea vieja (p. ej. el fin de un generador anterior) confunde
  const recent = a.log.length && Date.now() - a.log[a.log.length - 1].t_ms < 60_000 ? a.log[a.log.length - 1] : null;
  const lastLog = recent ? recent.line : null;
  const binary = a.info.binary_version === 'local' ? t('local', 'local') : a.info.binary_version === binaryVersion ? t('al día', 'current') : a.info.binary_status ?? '--';
  return (
    <>
      <tr className="border-b border-slate-800/60 font-mono text-slate-200">
        <td className="py-1.5 pr-3">
          <input type="checkbox" checked={chosen} onChange={onToggle} />
        </td>
        <td className="py-1.5 pr-3">
          <span className={`inline-block w-2 h-2 rounded-full mr-1.5 ${a.connected ? 'bg-emerald-400' : 'bg-slate-600'}`} />
          {a.name}
          {a.rivals.length > 0 && (
            <span className="ml-1 text-amber-400" title={t('Otro agente con este nombre espera', 'Another agent with this name is waiting')}>
              ×{a.rivals.length + 1}
            </span>
          )}
        </td>
        <td className="py-1.5 pr-3 text-slate-400">
          {a.info.cpus ? `${a.info.cpus} CPU, ${fmt((a.info.mem_mb ?? 0) / 1024, 1)} GB` : '--'}
          {a.ip ? ` · ${a.ip}` : ''}
        </td>
        <td className="py-1.5 pr-3">{a.share ?? '--'}</td>
        <td className="py-1.5 pr-3">{r ? `${r.receiving}/${r.flows_running}` : '--'}</td>
        <td className="py-1.5 pr-3 text-slate-400">
          {r
            ? Object.entries(r.renditions)
                .map(([k, v]) => `${k}:${v}`)
                .join(' ') || '--'
            : '--'}
        </td>
        <td className="py-1.5 pr-3">{r ? fmt(r.kbps / 1000, 1) : '--'}</td>
        <td className="py-1.5 pr-3">{r ? fmt(r.video_fps_per_receiving, 1) : '--'}</td>
        <td className="py-1.5 pr-3">{r?.delay_rel_ms ? `${fmt(r.delay_rel_ms.p95)} ms` : '--'}</td>
        <td className={`py-1.5 pr-3 ${failures ? 'text-amber-400' : ''}`}>{failures ?? '--'}</td>
        <td className={`py-1.5 pr-3 ${r && r.cpu_pct > 80 ? 'text-amber-400' : ''}`}>{r ? `${fmt(r.cpu_pct)} %` : '--'}</td>
        <td className={`py-1.5 pr-3 ${a.outdated ? 'text-amber-400' : 'text-slate-400'}`}>{a.connected ? binary : '--'}</td>
        <td className="py-1.5 text-right">
          {!a.connected && (
            <button
              className="text-slate-500 hover:text-rose-400 disabled:opacity-40"
              disabled={busy}
              onClick={onForget}
              title={t('Borrar del registro', 'Remove from the registry')}
            >
              <Trash2 className="w-3.5 h-3.5" />
            </button>
          )}
        </td>
      </tr>
      {a.connected && lastLog && (
        <tr className="border-b border-slate-800/60">
          <td />
          <td colSpan={12} className="pb-1.5 text-[11px] text-slate-500 font-mono truncate max-w-0" title={lastLog}>
            {lastLog}
          </td>
        </tr>
      )}
    </>
  );
};
