import React, { useEffect, useMemo, useState } from 'react';
import { ArrowLeft, ArrowRight, Camera } from 'lucide-react';
import type { TapMessage, TapObject, TapSession, TapSessionDetail, TapTrack } from '../types';
import { t } from '../lib/i18n';

// Vistas del inspector de MoQ (/inspect; docs/inspection.md) sobre lo que captura el tap: las sesiones, sus mensajes de
// control y el zoom pista → grupos → objetos → contenido. Todo es lo que pasó por el tap, decodificado; lo que el
// decodificador no reconoce se muestra en hex, sin inventar nada.

const POLL_MS = 2000;

export function useJson<T>(url: string | null, ms = POLL_MS): T | null {
  const [data, setData] = useState<T | null>(null);
  useEffect(() => {
    setData(null);
    if (!url) return;
    let alive = true;
    const poll = async () => {
      try {
        const res = await fetch(url);
        if (res.ok && alive) setData(await res.json());
      } catch {
        // el siguiente sondeo lo vuelve a intentar
      }
    };
    poll();
    const timer = ms > 0 ? setInterval(poll, ms) : undefined;
    return () => {
      alive = false;
      if (timer) clearInterval(timer);
    };
  }, [url, ms]);
  return data;
}

const fmtBytes = (n: number) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : n >= 1e3 ? `${(n / 1e3).toFixed(1)} kB` : `${n} B`);
const fmtMs = (ms: number) => `${(ms / 1000).toFixed(3)} s`;

export const roleLabel = (role: TapSession['role']) =>
  role === 'publisher' ? t('Publicador', 'Publisher') : role === 'subscriber' ? t('Reproductor', 'Player') : t('Sin rol aún', 'No role yet');

// La implementación que se anuncia en SETUP (opción MOQT_IMPLEMENTATION), si la manda
export function implementation(messages: TapMessage[] | null, dir: 'down' | 'up'): string | null {
  const setup = messages?.find((m) => m.dir === dir && m.type === 'SETUP');
  const options = (setup?.fields as { options?: Array<{ name?: string; value?: unknown }> })?.options;
  const impl = options?.find((o) => o.name === 'MOQT_IMPLEMENTATION');
  return impl ? String(impl.value) : null;
}

// --- Sesiones ---

export const SessionList: React.FC<{
  sessions: TapSession[] | null;
  selected: number | null;
  onSelect: (id: number) => void;
  onForget: () => void;
}> = ({ sessions, selected, onSelect, onForget }) => (
  <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-3">
    <div className="flex items-center gap-3">
      <h3 className="text-sm font-semibold text-white">{t('Sesiones vistas por el tap', 'Sessions seen by the tap')}</h3>
      <button onClick={onForget} className="ml-auto text-[11px] text-slate-400 hover:text-white">
        {t('Olvidar las cerradas', 'Forget closed ones')}
      </button>
    </div>
    <p className="text-[11px] text-slate-500">
      {t(
        'Cada cliente que se conecta al tap (el publicador, el reproductor embebido o uno externo apuntado al tap) abre una sesión, que el tap replica con el relay. Un cliente conectado directamente al relay no pasa por aquí.',
        'Each client that connects to the tap (the publisher, the embedded player or an external one pointed at the tap) opens a session, which the tap replicates with the relay. A client connected straight to the relay does not show up here.',
      )}
    </p>
    {!sessions?.length ? (
      <p className="text-xs text-slate-500">{t('Ninguna todavía.', 'None yet.')}</p>
    ) : (
      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="text-slate-500 text-left">
            <tr>
              <th className="py-1 pr-3">#</th>
              <th className="pr-3">{t('Rol', 'Role')}</th>
              <th className="pr-3">{t('Transporte', 'Transport')}</th>
              <th className="pr-3">{t('Versiones ofrecidas', 'Offered versions')}</th>
              <th className="pr-3">{t('Elegida', 'Selected')}</th>
              <th className="pr-3">{t('Ruta', 'Path')}</th>
              <th className="pr-3">{t('Mensajes', 'Messages')}</th>
              <th className="pr-3">{t('Bytes →relay / ←relay', 'Bytes →relay / ←relay')}</th>
              <th className="pr-3">{t('Estado', 'State')}</th>
            </tr>
          </thead>
          <tbody className="font-mono">
            {sessions.map((s) => (
              <tr
                key={s.id}
                onClick={() => onSelect(s.id)}
                className={`cursor-pointer border-t border-slate-800 ${selected === s.id ? 'bg-indigo-950/60' : 'hover:bg-slate-800/50'}`}
              >
                <td className="py-1 pr-3">{s.id}</td>
                <td className="pr-3 font-sans">{roleLabel(s.role)}</td>
                <td className="pr-3">{s.transport === 'quic' ? 'QUIC (moqt://)' : 'WebTransport'}</td>
                <td className="pr-3">{s.offered ?? '--'}</td>
                <td className="pr-3 text-emerald-300">{s.protocol ?? (s.status && s.status !== '200' ? `HTTP ${s.status}` : '--')}</td>
                <td className="pr-3">{s.path || '--'}</td>
                <td className="pr-3">{s.messages}</td>
                <td className="pr-3">
                  {fmtBytes(s.bytes.down)} / {fmtBytes(s.bytes.up)}
                </td>
                <td className="pr-3 font-sans">
                  {s.closed ? (
                    <span className="text-slate-400">
                      {t('cerrada por', 'closed by')} {s.closed.by === 'cliente' ? t('el cliente', 'the client') : s.closed.by === 'relay' ? 'relay' : 'tap'}
                      {s.closed.reason ? ` (${s.closed.reason})` : ''}
                    </span>
                  ) : (
                    <span className="text-emerald-400">{t('abierta', 'open')}</span>
                  )}
                  {s.errors.length > 0 && <span className="ml-2 text-amber-400" title={s.errors.join('\n')}>⚠ {s.errors.length}</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )}
  </section>
);

// --- Detalle de una sesión: conexión, mensajes y pistas ---

export const SessionDetail: React.FC<{ id: number }> = ({ id }) => {
  const detail = useJson<TapSessionDetail>(`/api/inspect/tap/sessions/${id}`);
  const [messages, setMessages] = useState<TapMessage[]>([]);
  useEffect(() => {
    setMessages([]);
    let alive = true;
    let since = 0;
    const poll = async () => {
      try {
        const res = await fetch(`/api/inspect/tap/sessions/${id}/messages?since=${since}`);
        if (!res.ok || !alive) return;
        const next: TapMessage[] = await res.json();
        if (next.length) {
          since = next[next.length - 1].seq;
          setMessages((prev) => [...prev, ...next]);
        }
      } catch {
        // el siguiente sondeo lo vuelve a intentar
      }
    };
    poll();
    const timer = setInterval(poll, POLL_MS);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [id]);

  if (!detail) return null;
  const errors = detail.events.filter((e) => e.event === 'error');
  return (
    <>
      <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-3 text-xs">
        <h3 className="text-sm font-semibold text-white">
          {t('Sesión', 'Session')} {detail.id} · {roleLabel(detail.role)}
        </h3>
        <div className="grid gap-x-6 gap-y-1 md:grid-cols-2">
          <KV k={t('Cliente (SETUP)', 'Client (SETUP)')} v={implementation(messages, 'down') ?? '--'} />
          <KV k={t('Relay (SETUP)', 'Relay (SETUP)')} v={implementation(messages, 'up') ?? '--'} />
          <KV k={t('Versiones que ofrece el cliente', 'Versions the client offers')} v={detail.offered ?? '--'} />
          <KV k={t('Versión elegida', 'Selected version')} v={detail.protocol ?? '--'} />
          <KV k={t('Relay', 'Relay')} v={detail.upstream_url ?? '--'} />
          <KV k={t('Origen de la página', 'Page origin')} v={detail.origin ?? '--'} />
        </div>
        {detail.transport === 'quic' && (
          <p className="text-[11px] text-slate-500">
            {t(
              'QUIC directo: la versión es el ALPN y, como el tap tiene que contestar al cliente antes de hablar con el relay, la elige el tap (la primera que ofrece el cliente). Con WebTransport la elige el relay.',
              'Raw QUIC: the version is the ALPN and, as the tap must answer the client before talking to the relay, the tap picks it (the client’s first offer). With WebTransport the relay picks it.',
            )}
          </p>
        )}
        {errors.map((e, i) => (
          <div key={i} className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-950/40 text-rose-200 font-mono">
            {String(e.reason)}
          </div>
        ))}
        {detail.errors.map((e, i) => (
          <div key={`d${i}`} className="px-3 py-2 rounded-lg border border-amber-500/40 bg-amber-950/30 text-amber-200 font-mono">
            {t('Decodificador', 'Decoder')}: {e}
          </div>
        ))}
        <details>
          <summary className="cursor-pointer text-slate-400">{t('Eventos de la conexión (cabeceras del CONNECT y de la respuesta)', 'Connection events (CONNECT and response headers)')}</summary>
          <JsonTree value={detail.events} depth={1} />
        </details>
      </section>
      <MessageList messages={messages} started={detail.started_ms} />
      <TrackExplorer sessionId={id} tracks={detail.tracks} />
    </>
  );
};

const KV: React.FC<{ k: string; v: string }> = ({ k, v }) => (
  <div className="flex gap-2">
    <span className="text-slate-400 min-w-[13rem]">{k}</span>
    <span className="font-mono text-slate-200 break-all">{v}</span>
  </div>
);

// --- Mensajes de control ---

function summary(m: TapMessage): string {
  const f = m.fields as Record<string, unknown>;
  const parts: string[] = [];
  for (const key of ['request_id', 'track_alias', 'track_namespace', 'track_namespace_suffix', 'track_name', 'fetch_type_name', 'error_code', 'reason']) {
    if (f[key] !== undefined) parts.push(`${key}=${Array.isArray(f[key]) ? (f[key] as unknown[]).join('/') : JSON.stringify(f[key])}`);
  }
  const largest = (f.parameters as Array<{ name?: string; value?: { group?: number; object?: number } }> | undefined)?.find(
    (p) => p.name === 'LARGEST_OBJECT',
  );
  if (largest?.value) parts.push(`largest=${largest.value.group}:${largest.value.object}`);
  const end = f.end_location as { group?: number; object?: number } | undefined;
  if (end) parts.push(`end=${end.group}:${end.object}`);
  return parts.join('  ');
}

const MessageList: React.FC<{ messages: TapMessage[]; started: number }> = ({ messages, started }) => {
  const [open, setOpen] = useState<number | null>(null);
  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-3">
      <h3 className="text-sm font-semibold text-white">{t('Mensajes de control', 'Control messages')}</h3>
      <p className="text-[11px] text-slate-500">
        {t(
          '→ va del cliente al relay; ← del relay al cliente. En draft 18 cada petición (SUBSCRIBE, FETCH...) va por su propio stream bidireccional y la respuesta vuelve por él: la columna Stream los empareja. Pulsa un mensaje para ver sus campos y sus bytes.',
          '→ goes from the client to the relay; ← from the relay to the client. In draft 18 each request (SUBSCRIBE, FETCH...) has its own bidirectional stream and the reply comes back on it: the Stream column pairs them. Click a message to see its fields and bytes.',
        )}
      </p>
      <div className="max-h-[32rem] overflow-auto">
        <table className="w-full text-xs">
          <thead className="text-slate-500 text-left sticky top-0 bg-slate-900">
            <tr>
              <th className="py-1 pr-3">#</th>
              <th className="pr-3">{t('Tiempo', 'Time')}</th>
              <th className="pr-3" />
              <th className="pr-3">Stream</th>
              <th className="pr-3">{t('Tipo', 'Type')}</th>
              <th className="pr-3">{t('Pista', 'Track')}</th>
              <th className="pr-3">{t('Resumen', 'Summary')}</th>
            </tr>
          </thead>
          <tbody className="font-mono">
            {messages.map((m) => (
              <React.Fragment key={m.seq}>
                <tr
                  onClick={() => setOpen(open === m.seq ? null : m.seq)}
                  className={`cursor-pointer border-t border-slate-800 ${open === m.seq ? 'bg-indigo-950/60' : 'hover:bg-slate-800/50'}`}
                >
                  <td className="py-1 pr-3 text-slate-500">{m.seq}</td>
                  <td className="pr-3 text-slate-400">{fmtMs(m.t - started)}</td>
                  <td className="pr-3">
                    {m.dir === 'down' ? <ArrowRight className="w-3.5 h-3.5 text-sky-400" /> : <ArrowLeft className="w-3.5 h-3.5 text-amber-400" />}
                  </td>
                  <td className="pr-3 text-slate-400">{m.stream}</td>
                  <td className={`pr-3 font-semibold ${m.type.includes('ERROR') ? 'text-rose-300' : 'text-slate-100'}`}>{m.type}</td>
                  <td className="pr-3 text-slate-300">{m.track ?? ''}</td>
                  <td className="pr-3 text-slate-400 truncate max-w-[32rem]">{summary(m)}</td>
                </tr>
                {open === m.seq && (
                  <tr>
                    <td colSpan={7} className="p-3 bg-slate-950/70">
                      <div className="text-[11px] text-slate-500 mb-1 font-sans">
                        {t('Tipo', 'Type')} {m.type_id !== null ? `0x${m.type_id.toString(16)}` : '--'} · {t('longitud', 'length')} {m.length ?? '--'} B
                      </div>
                      <JsonTree value={m.fields} depth={0} />
                      {m.hex && <Hex hex={m.hex} />}
                    </td>
                  </tr>
                )}
              </React.Fragment>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
};

// --- Pistas, grupos, objetos y contenido ---

const TrackExplorer: React.FC<{ sessionId: number; tracks: TapTrack[] }> = ({ sessionId, tracks }) => {
  const [alias, setAlias] = useState<string | null>(null);
  const [group, setGroup] = useState<number | null>(null);
  const [object, setObject] = useState<number | null>(null);
  const track = tracks.find((tr) => String(tr.alias) === alias) ?? null;
  const objectsUrl =
    track && group !== null
      ? `/api/inspect/tap/sessions/${sessionId}/objects?${new URLSearchParams({ track: String(track.alias), group: String(group), limit: '2000' })}`
      : null;
  const objects = useJson<TapObject[]>(objectsUrl, 3000);
  const selected = objects?.find((o) => o.seq === object) ?? null;

  const captureNext = async () => {
    if (track) await fetch(`/api/inspect/tap/sessions/${sessionId}/capture?track=${encodeURIComponent(String(track.alias))}`, { method: 'POST' });
  };

  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-4">
      <h3 className="text-sm font-semibold text-white">{t('Pistas, grupos y objetos', 'Tracks, groups and objects')}</h3>
      <p className="text-[11px] text-slate-500">
        {t(
          'Las cabeceras de todos los objetos (hasta 5000 por pista). El contenido (las cajas CMAF o el catálogo) solo se guarda del primer grupo de cada pista y de los que se pidan con «Capturar el siguiente grupo».',
          'The headers of every object (up to 5000 per track). The content (CMAF boxes or the catalog) is only kept for each track’s first group and for those requested with “Capture next group”.',
        )}
      </p>
      <div className="flex flex-wrap gap-2">
        {tracks.map((tr) => (
          <button
            key={String(tr.alias)}
            onClick={() => {
              setAlias(String(tr.alias));
              setGroup(null);
              setObject(null);
            }}
            className={`px-3 py-2 rounded-lg border text-left text-xs ${String(tr.alias) === alias ? 'border-indigo-500 bg-indigo-950/60' : 'border-slate-700 hover:border-slate-500'}`}
          >
            <div className="font-mono text-slate-100">{tr.name ?? '?'}</div>
            <div className="text-[11px] text-slate-500 font-mono">
              {tr.namespace ?? ''} · alias {String(tr.alias)} · {tr.objects} obj
              {tr.id_timescale ? ` · ID_TIMESCALE ${tr.id_timescale}` : ''}
            </div>
          </button>
        ))}
        {!tracks.length && <p className="text-xs text-slate-500">{t('Sin objetos todavía.', 'No objects yet.')}</p>}
      </div>

      {track && (
        <div className="space-y-2">
          <div className="flex items-center gap-3">
            <h4 className="text-xs font-semibold text-slate-200">{t('Grupos', 'Groups')}</h4>
            <button
              onClick={captureNext}
              disabled={track.capture_next}
              className="ml-auto flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-700 text-xs text-slate-200 hover:border-indigo-500 disabled:opacity-40"
            >
              <Camera className="w-3.5 h-3.5" />
              {track.capture_next ? t('Esperando al siguiente grupo...', 'Waiting for the next group...') : t('Capturar el siguiente grupo', 'Capture next group')}
            </button>
          </div>
          {track.id_timescale ? (
            <p className="text-[11px] text-slate-500">
              {t(
                `La pista declara ID_TIMESCALE ${track.id_timescale}: el Object ID es el instante del objeto dentro del grupo en esa escala (y el grupo, el de su inicio), así que los IDs no son consecutivos. Un receptor que exija IDs consecutivos solo ve el primero de cada grupo.`,
                `The track declares ID_TIMESCALE ${track.id_timescale}: the Object ID is the object's time within the group on that scale (and the group, its start), so IDs are not consecutive. A receiver that requires consecutive IDs only sees the first object of each group.`,
              )}
            </p>
          ) : null}
          <div className="max-h-64 overflow-auto">
            <table className="w-full text-xs font-mono">
              <thead className="text-slate-500 text-left font-sans sticky top-0 bg-slate-900">
                <tr>
                  <th className="py-1 pr-3">{t('Grupo', 'Group')}</th>
                  <th className="pr-3">{t('Objetos', 'Objects')}</th>
                  <th className="pr-3">Bytes</th>
                  <th className="pr-3">{t('Object IDs', 'Object IDs')}</th>
                  <th className="pr-3">{t('Contenido', 'Content')}</th>
                </tr>
              </thead>
              <tbody>
                {[...track.groups].reverse().map((g) => (
                  <tr
                    key={g.group}
                    onClick={() => {
                      setGroup(g.group);
                      setObject(null);
                    }}
                    className={`cursor-pointer border-t border-slate-800 ${group === g.group ? 'bg-indigo-950/60' : 'hover:bg-slate-800/50'}`}
                  >
                    <td className="py-1 pr-3">{g.group}</td>
                    <td className="pr-3">{g.objects}</td>
                    <td className="pr-3">{fmtBytes(g.bytes)}</td>
                    <td className="pr-3">
                      {g.first_object} … {g.last_object}
                    </td>
                    <td className="pr-3 font-sans">{g.captured ? <span className="text-emerald-400">{t('decodificado', 'decoded')}</span> : <span className="text-slate-500">{t('solo cabeceras', 'headers only')}</span>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {objects && (
        <div className="grid gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
          <div className="max-h-[36rem] overflow-auto">
            <table className="w-full text-xs font-mono">
              <thead className="text-slate-500 text-left font-sans sticky top-0 bg-slate-900">
                <tr>
                  <th className="py-1 pr-2">Object ID</th>
                  <th className="pr-2" title={t('Lo que va en el cable. En un subgrupo, el ID menos el anterior, menos 1 (el primero, el ID); en un FETCH, el ID o la diferencia, sin restar 1', 'What goes on the wire. In a subgroup, the ID minus the previous one, minus 1 (the first, the ID itself); in a FETCH, the ID or the difference, without the minus 1')}>
                    delta
                  </th>
                  <th className="pr-2">{t('Subgr.', 'Subgr.')}</th>
                  <th className="pr-2">{t('Tamaño', 'Size')}</th>
                  <th className="pr-2">{t('Instante', 'Time')}</th>
                  <th className="pr-2">{t('Vía', 'Via')}</th>
                </tr>
              </thead>
              <tbody>
                {objects.map((o) => (
                  <tr
                    key={o.seq}
                    onClick={() => setObject(o.seq)}
                    className={`cursor-pointer border-t border-slate-800 ${object === o.seq ? 'bg-indigo-950/60' : 'hover:bg-slate-800/50'}`}
                  >
                    <td className="py-0.5 pr-2">{o.object_id ?? '--'}</td>
                    <td className="pr-2 text-slate-400">{o.id_delta ?? '--'}</td>
                    <td className="pr-2 text-slate-400">{o.subgroup ?? '--'}</td>
                    <td className="pr-2">{o.size !== null ? fmtBytes(o.size) : '--'}</td>
                    <td className="pr-2 text-slate-400">{o.timestamp_s !== null ? `${o.timestamp_s.toFixed(3)} s` : '--'}</td>
                    <td className="pr-2 font-sans text-slate-400">
                      {o.fetch ? 'FETCH' : o.datagram ? 'datagram' : 'subgroup'}
                      {o.decoded ? ' ●' : ''}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="min-w-0">{selected ? <ObjectDetail o={selected} /> : <p className="text-xs text-slate-500">{t('Elige un objeto.', 'Pick an object.')}</p>}</div>
        </div>
      )}
    </section>
  );
};

const ObjectDetail: React.FC<{ o: TapObject }> = ({ o }) => {
  const d = o.decoded;
  return (
    <div className="space-y-3 text-xs">
      <div className="grid gap-y-1">
        <KV k={t('Grupo / objeto', 'Group / object')} v={`${o.group} / ${o.object_id}`} />
        <KV k={t('Estado', 'Status')} v={o.status === null || o.status === undefined ? '--' : String(o.status)} />
        <KV k={t('Propiedades', 'Properties')} v={o.properties && (o.properties as unknown[]).length ? '' : t('ninguna', 'none')} />
      </div>
      {o.properties && (o.properties as unknown[]).length ? <JsonTree value={o.properties} depth={1} /> : null}
      {!d ? (
        <p className="text-slate-500">
          {t(
            'Contenido no guardado: solo se decodifica el primer grupo de cada pista y los que se capturen a mano.',
            'Content not kept: only each track’s first group and manually captured ones are decoded.',
          )}
        </p>
      ) : d.kind === 'cmaf' ? (
        <div>
          <h5 className="text-slate-300 font-semibold mb-1">CMAF</h5>
          <BoxTree boxes={(d.boxes as Box[]) ?? []} />
          {Object.entries(d)
            .filter(([k]) => k !== 'kind' && k !== 'boxes')
            .map(([k, v]) => (
              <div key={k} className="mt-2">
                <div className="text-slate-400">{k}</div>
                <JsonTree value={v} depth={1} />
              </div>
            ))}
        </div>
      ) : (
        <div>
          <h5 className="text-slate-300 font-semibold mb-1">
            {d.kind === 'raw' ? t('Contenido no reconocido', 'Unrecognised content') : `${t('Catálogo', 'Catalog')} (${d.kind})`}
          </h5>
          <JsonTree value={d} depth={0} />
        </div>
      )}
      {o.payload_hex && (
        <div>
          <div className="text-slate-400">{t('Primeros bytes', 'First bytes')}</div>
          <Hex hex={o.payload_hex} />
        </div>
      )}
    </div>
  );
};

interface Box {
  type: string;
  offset: number;
  size: number;
  fields?: Record<string, unknown>;
  children?: Box[];
}

const BoxTree: React.FC<{ boxes: Box[] }> = ({ boxes }) => (
  <ul className="pl-3 border-l border-slate-800 space-y-1">
    {boxes.map((b, i) => (
      <li key={`${b.type}${b.offset}${i}`}>
        <details open>
          <summary className="cursor-pointer font-mono">
            <span className="text-indigo-300 font-semibold">{b.type}</span>
            <span className="text-slate-500">
              {' '}
              @{b.offset} · {b.size} B
            </span>
          </summary>
          {b.fields && <JsonTree value={b.fields} depth={1} />}
          {b.children && <BoxTree boxes={b.children} />}
        </details>
      </li>
    ))}
  </ul>
);

// Árbol JSON plegable: lo que devuelve el decodificador, tal cual
export const JsonTree: React.FC<{ value: unknown; depth: number; name?: string }> = ({ value, depth, name }) => {
  const label = name !== undefined ? <span className="text-slate-400">{name}: </span> : null;
  if (value === null || typeof value !== 'object') {
    const text = typeof value === 'string' ? (value.length > 300 ? `"${value.slice(0, 300)}…" (${value.length})` : `"${value}"`) : String(value);
    return (
      <div className="font-mono text-[11px] break-all">
        {label}
        <span className={typeof value === 'string' ? 'text-emerald-300' : 'text-sky-300'}>{text}</span>
      </div>
    );
  }
  const entries = Array.isArray(value) ? value.map((v, i) => [String(i), v] as const) : Object.entries(value as Record<string, unknown>);
  if (!entries.length) {
    return (
      <div className="font-mono text-[11px]">
        {label}
        <span className="text-slate-500">{Array.isArray(value) ? '[]' : '{}'}</span>
      </div>
    );
  }
  return (
    <details open={depth < 3} className="font-mono text-[11px]">
      <summary className="cursor-pointer">
        {label}
        <span className="text-slate-500">{Array.isArray(value) ? `[${entries.length}]` : `{${entries.length}}`}</span>
      </summary>
      <div className="pl-4 border-l border-slate-800">
        {entries.map(([k, v]) => (
          <JsonTree key={k} name={k} value={v} depth={depth + 1} />
        ))}
      </div>
    </details>
  );
};

const Hex: React.FC<{ hex: string }> = ({ hex }) => {
  const lines = useMemo(() => {
    const out: string[] = [];
    for (let i = 0; i < hex.length; i += 32) {
      const chunk = hex.slice(i, i + 32);
      out.push(`${(i / 2).toString(16).padStart(4, '0')}  ${chunk.match(/../g)?.join(' ') ?? ''}`);
    }
    return out;
  }, [hex]);
  return <pre className="mt-1 max-h-48 overflow-auto rounded bg-slate-950 border border-slate-800 p-2 text-[11px] text-slate-400">{lines.join('\n')}</pre>;
};
