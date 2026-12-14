import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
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
// Hora del reloj del tap, con milisegundos
const clock = (ms: number) => {
  const d = new Date(ms);
  return `${d.toLocaleTimeString([], { hour12: false })}.${String(d.getMilliseconds()).padStart(3, '0')}`;
};

// Sin mensajes decodificados (moq-lite, otro draft) no se sabe si un cliente publica o reproduce
export const roleLabel = (role: TapSession['role'], decoded = true) =>
  role === 'publisher'
    ? t('Publicador', 'Publisher')
    : role === 'subscriber'
      ? t('Reproductor', 'Player')
      : decoded
        ? t('Sin rol aún', 'No role yet')
        : t('Cliente', 'Client');

// Qué dice el número de stream de QUIC (RFC 9000 §2.1): el bit 0, quién lo abrió (cliente o relay; en la conexión del
// cliente, el tap habla por el relay) y el bit 1, si es unidireccional
const streamKind = (id: number, client: string) =>
  `${id % 2 === 0 ? `${t('lo abrió el cliente', 'opened by the client')} (${client})` : t('lo abrió el relay', 'opened by the relay')}, ${
    id & 2 ? t('unidireccional', 'unidirectional') : t('bidireccional', 'bidirectional')
  } (${id} = 4·${Math.floor(id / 4)} + ${id % 4})`;

// La implementación que se anuncia en SETUP (opción MOQT_IMPLEMENTATION), si la manda
export function implementation(messages: TapMessage[] | null, dir: 'down' | 'up'): string | null {
  const setup = messages?.find((m) => m.dir === dir && m.type === 'SETUP');
  const options = (setup?.fields as { options?: Array<{ name?: string; value?: unknown }> })?.options;
  const impl = options?.find((o) => o.name === 'MOQT_IMPLEMENTATION');
  if (impl) return String(impl.value);
  // moq-lite: parámetro IMPLEMENTATION del SETUP
  const lite = (setup?.fields as { implementation?: unknown })?.implementation;
  return lite ? String(lite) : null;
}

// --- Detalle de una sesión: conexión, mensajes y pistas, en pestañas ---

export const SessionDetail: React.FC<{ id: number }> = ({ id }) => {
  const detail = useJson<TapSessionDetail>(`/api/inspect/tap/sessions/${id}`);
  const [messages, setMessages] = useState<TapMessage[]>([]);
  const [tab, setTab] = useState<'messages' | 'tracks' | 'connection'>('messages');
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

  if (!detail) return <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 text-xs text-slate-500">{t('Cargando...', 'Loading...')}</div>;
  const errors = detail.events.filter((e) => e.event === 'error');
  const tabs: Array<[typeof tab, string]> = [
    ['messages', `${t('Mensajes de control', 'Control messages')} (${messages.length})`],
    ['tracks', `${t('Pistas y objetos', 'Tracks and objects')} (${detail.tracks.length})`],
    ['connection', t('Conexión', 'Connection')],
  ];
  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-3 text-xs min-w-0">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold text-white">
          {t('Sesión', 'Session')} {detail.id} · {roleLabel(detail.role, detail.decoded)}
        </h3>
        <span className="rounded bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 font-mono font-semibold text-emerald-300">{detail.protocol ?? '?'}</span>
        <span className="text-slate-500">{detail.transport === 'quic' ? 'QUIC' : 'WebTransport'}</span>
        {detail.closed && <span className="text-slate-500">· {t('cerrada', 'closed')}</span>}
      </div>
      {!detail.decoded && (
        <div className="px-3 py-2 rounded-lg border border-amber-500/40 bg-amber-950/30 text-amber-200">
          {t(
            `Se negoció ${detail.protocol ?? 'una versión desconocida'}, que el tap no decodifica (solo MoQ Transport draft 18 y moq-lite-07): los mensajes salen como UNKNOWN, solo con su tamaño y sus bytes, y no se ven pistas ni objetos. Para verlo todo, haz que este cliente ofrezca moq-transport-18 o moq-lite-07 (en el publicador, «Versiones que ofrece el publicador»; en el embebido, sus casillas).`,
            `${detail.protocol ?? 'An unknown version'} was negotiated, which the tap does not decode (only MoQ Transport draft 18 and moq-lite-07): messages show as UNKNOWN, with only their size and bytes, and no tracks or objects. To see everything, make this client offer moq-transport-18 or moq-lite-07 (for the publisher, “Versions the publisher offers”; for the embedded player, its checkboxes).`,
          )}
        </div>
      )}
      {errors.map((e, i) => (
        <div key={i} className="px-3 py-2 rounded-lg border border-rose-500/40 bg-rose-950/40 text-rose-200 font-mono">
          {String(e.reason)}
        </div>
      ))}
      <div className="flex gap-1 border-b border-slate-800">
        {tabs.map(([key, label]) => (
          <button
            key={key}
            onClick={() => setTab(key)}
            className={`px-3 py-1.5 -mb-px border-b-2 ${tab === key ? 'border-indigo-500 text-white' : 'border-transparent text-slate-400 hover:text-slate-200'}`}
          >
            {label}
          </button>
        ))}
      </div>
      {tab === 'messages' && <MessageList key={detail.id} messages={messages} started={detail.capture_origin_ms ?? detail.started_ms} client={roleLabel(detail.role, detail.decoded)} />}
      {tab === 'tracks' && <TrackExplorer sessionId={id} tracks={detail.tracks} />}
      {tab === 'connection' && (
        <div className="space-y-3">
          <div className="grid gap-x-6 gap-y-1 md:grid-cols-2">
            <KV k={t('Cliente (SETUP)', 'Client (SETUP)')} v={implementation(messages, 'down') ?? '--'} />
            <KV k={t('Relay (SETUP)', 'Relay (SETUP)')} v={implementation(messages, 'up') ?? '--'} />
            <KV k={t('Versiones que ofrece el cliente', 'Versions the client offers')} v={detail.offered ?? '--'} />
            <KV k={t('Versión elegida', 'Selected version')} v={detail.protocol ?? '--'} />
            <KV k={t('Relay', 'Relay')} v={detail.upstream_url ?? '--'} />
            <KV k={t('Origen de la página', 'Page origin')} v={detail.origin ?? '--'} />
            <KV k={t('Dirección del cliente', 'Client address')} v={detail.peer ?? '--'} />
            <KV
              k={t('Inicio de la sesión', 'Session start')}
              v={`${fmtMs(detail.started_ms - (detail.capture_origin_ms ?? detail.started_ms))} (${clock(detail.started_ms)})`}
            />
            <KV k={t('Bytes hacia el relay / desde el relay', 'Bytes to the relay / from the relay')} v={`${fmtBytes(detail.bytes.down)} / ${fmtBytes(detail.bytes.up)}`} />
          </div>
          {detail.transport === 'quic' && (
            <p className="text-[11px] text-slate-500">
              {t(
                'QUIC directo: la versión es el ALPN y, como el tap tiene que contestar al cliente antes de hablar con el relay, la elige el tap (la primera que ofrece el cliente). Con WebTransport la elige el relay.',
                'Raw QUIC: the version is the ALPN and, as the tap must answer the client before talking to the relay, the tap picks it (the client’s first offer). With WebTransport the relay picks it.',
              )}
            </p>
          )}
          {detail.errors.map((e, i) => (
            <div key={`d${i}`} className="px-3 py-2 rounded-lg border border-amber-500/40 bg-amber-950/30 text-amber-200 font-mono">
              {t('Decodificador', 'Decoder')}: {e}
            </div>
          ))}
          <div className="text-slate-400">{t('Eventos de la conexión (cabeceras del CONNECT y de la respuesta)', 'Connection events (CONNECT and response headers)')}</div>
          <JsonTree value={detail.events} depth={1} />
        </div>
      )}
    </section>
  );
};

const KV: React.FC<{ k: string; v: string }> = ({ k, v }) => (
  <div className="flex gap-2">
    <span className="text-slate-400 min-w-[9rem] shrink-0">{k}</span>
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

const MessageList: React.FC<{ messages: TapMessage[]; started: number; client: string }> = ({ messages, started, client }) => {
  const [open, setOpen] = useState<number | null>(null);
  // Si la lista está abajo del todo, se queda abajo al llegar mensajes nuevos (como una consola); si el usuario sube,
  // se queda donde está. Solo al llegar mensajes: abrir el detalle de uno no la mueve
  const box = useRef<HTMLDivElement>(null);
  const atEnd = useRef<boolean | null>(null); // ¿se veía el final antes de llegar los nuevos? (null: aún sin pintar)
  const seesEnd = (el: HTMLDivElement) => el.scrollHeight - el.scrollTop - el.clientHeight < 8;
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    // Al abrir la sesión se empieza por arriba; mientras cabe entera, se ve el final y la sigue
    if (atEnd.current) el.scrollTop = el.scrollHeight;
    atEnd.current = seesEnd(el);
  }, [messages.length]);
  const onScroll = () => {
    if (box.current) atEnd.current = seesEnd(box.current);
  };
  // Sentido de cada mensaje con los nombres de los extremos: el cliente de esta sesión (publicador o reproductor) y el relay
  const toRelay = `${client} → relay`;
  const fromRelay = `relay → ${client}`;
  return (
    <div className="space-y-3">
      <p className="text-[11px] text-slate-500">
        {t(
          'Tiempo: cuándo recibió el tap los bytes de cada mensaje, con su propio reloj, contado desde el inicio de la captura (el mismo origen en todas las sesiones, así que se pueden comparar entre tramos; pasa el ratón por encima para ver la hora). Los mensajes de control no llevan hora propia. En draft 18 y en moq-lite cada petición (SUBSCRIBE, FETCH...) va por su propio stream bidireccional y la respuesta vuelve por él: la columna Stream los empareja. Pulsa un mensaje para ver sus campos y sus bytes.',
          'Time: when the tap received each message’s bytes, by its own clock, counted from the start of the capture (the same origin for every session, so hops can be compared; hover to see the clock time). Control messages carry no time of their own. In draft 18 and moq-lite each request (SUBSCRIBE, FETCH...) has its own bidirectional stream and the reply comes back on it: the Stream column pairs them. Click a message to see its fields and bytes.',
        )}
      </p>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-400">
        <span>{t('Sentido (el tap está en medio y ve los dos):', 'Direction (the tap sits in between and sees both):')}</span>
        <span className="flex items-center gap-1.5">
          <ArrowRight className="w-3.5 h-3.5 text-sky-400" />
          <span className="font-mono text-sky-300">{toRelay}</span>
          <span>({t('lo envía este cliente', 'sent by this client')})</span>
        </span>
        <span className="flex items-center gap-1.5">
          <ArrowLeft className="w-3.5 h-3.5 text-amber-400" />
          <span className="font-mono text-amber-300">{fromRelay}</span>
          <span>({t('lo envía el relay', 'sent by the relay')})</span>
        </span>
      </div>
      <p className="text-[11px] text-slate-500">
        {t(
          'Stream: el número de QUIC en la conexión entre este cliente y el tap (pasa el ratón para verlo explicado). Su resto al dividir entre 4 dice quién lo abrió y de qué tipo es: 0, bidireccional del cliente; 1, bidireccional del relay; 2, unidireccional del cliente; 3, unidireccional del relay. Cada extremo numera los suyos de 4 en 4, y los primeros los usa HTTP/3 (en WebTransport, el 0 es el CONNECT y 2, 6, 10 y 3, 7, 11 son de control y QPACK). La conexión entre el tap y el relay numera los suyos aparte: el mismo número en otra sesión es otro stream.',
          'Stream: the QUIC number on the connection between this client and the tap (hover for an explanation). Its remainder when divided by 4 tells who opened it and its kind: 0, bidirectional from the client; 1, bidirectional from the relay; 2, unidirectional from the client; 3, unidirectional from the relay. Each end numbers its own in steps of 4, and HTTP/3 takes the first ones (in WebTransport, 0 is the CONNECT and 2, 6, 10 and 3, 7, 11 are control and QPACK). The tap–relay connection numbers its own separately: the same number in another session is another stream.',
        )}
      </p>
      <div ref={box} onScroll={onScroll} className="max-h-[65vh] overflow-auto">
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
                  <td className="pr-3 text-slate-400" title={clock(m.t)}>{fmtMs(m.t - started)}</td>
                  <td className="pr-3" title={m.dir === 'down' ? toRelay : fromRelay}>
                    {m.dir === 'down' ? <ArrowRight className="w-3.5 h-3.5 text-sky-400" /> : <ArrowLeft className="w-3.5 h-3.5 text-amber-400" />}
                  </td>
                  <td className="pr-3 text-slate-400" title={m.stream !== null && m.stream !== undefined ? streamKind(m.stream, client) : undefined}>{m.stream}</td>
                  <td className={`pr-3 font-semibold ${m.type.includes('ERROR') ? 'text-rose-300' : 'text-slate-100'}`}>{m.type}</td>
                  <td className="pr-3 text-slate-300">{m.track ?? ''}</td>
                  <td className="pr-3 text-slate-400 truncate max-w-[32rem]">{summary(m)}</td>
                </tr>
                {open === m.seq && (
                  <tr>
                    <td colSpan={7} className="p-3 bg-slate-950/70">
                      <MessageDetail m={m} />
                    </td>
                  </tr>
                )}
              </React.Fragment>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
};

// --- Pistas, grupos, objetos y contenido ---

const TrackExplorer: React.FC<{ sessionId: number; tracks: TapTrack[] }> = ({ sessionId, tracks }) => {
  const [alias, setAlias] = useState<string | null>(null);
  const [group, setGroup] = useState<number | null>(null);
  const [object, setObject] = useState<number | null>(null);
  const track = tracks.find((tr) => String(tr.alias) === alias) ?? null;
  const isLite = track !== null && !!track.group_key;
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
    <div className="space-y-3">
      <p className="text-[11px] text-slate-500">
        {t(
          'Elige una pista, después un grupo y después un objeto: cada columna se rellena con lo que eliges en la de su izquierda. Se guardan las cabeceras de todos los objetos (hasta 5000 por pista); el contenido (las cajas CMAF o el catálogo), solo del primer grupo de cada pista y de los que se pidan con «Capturar el siguiente grupo» (●).',
          'Pick a track, then a group, then an object: each column fills with what you pick in the one to its left. The headers of every object are kept (up to 5000 per track); the content (CMAF boxes or the catalog), only for each track’s first group and those requested with “Capture next group” (●).',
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
            className={`px-3 py-2 rounded-lg border text-left ${String(tr.alias) === alias ? 'border-indigo-500 bg-indigo-950/60' : 'border-slate-700 hover:border-slate-500'}`}
          >
            <div className="font-mono text-slate-100">{tr.name ?? '?'}</div>
            <div className="text-[11px] text-slate-500 font-mono">
              {typeof tr.alias === 'number' ? `alias ${tr.alias} · ` : tr.namespace ? `${tr.namespace} · ` : ''}
              {tr.objects} obj{tr.id_timescale ? ` · ID_TIMESCALE ${tr.id_timescale}` : ''}
              {tr.timescale !== null && tr.timescale !== undefined ? ` · Timescale ${tr.timescale}` : ''}
            </div>
          </button>
        ))}
        {!tracks.length && <p className="text-slate-500">{t('Sin objetos todavía.', 'No objects yet.')}</p>}
      </div>

      {track && (
        <>
          {isLite && track.group_key === 'sequence' ? (
            <p className="text-[11px] text-slate-500">
              {t(
                `moq-lite-06: un grupo se nombra por su número de secuencia y sus frames por su posición en el grupo (el ID no viaja). Cada frame lleva la diferencia de instante con el anterior, con signo (Δt), en el Timescale de la pista (${track.timescale ?? '?'}); la del primero es su instante absoluto.`,
                `moq-lite-06: a group is named by its sequence number and its frames by their position in the group (the ID does not travel). Each frame carries the signed time difference to the previous one (Δt), in the track's Timescale (${track.timescale ?? '?'}); the first one's is its absolute time.`,
              )}
            </p>
          ) : isLite ? (
            <p className="text-[11px] text-slate-500">
              {t(
                `moq-lite: un grupo se nombra por su inicio, el instante de su frame 0 en el Timescale de la pista (${track.timescale ?? '?'}), y sus frames por su posición en el grupo (el ID no viaja). Cada frame lleva la diferencia de instante con el anterior (Δt), salvo el frame 0.`,
                `moq-lite: a group is named by its start, its frame 0's time in the track's Timescale (${track.timescale ?? '?'}), and its frames by their position in the group (the ID does not travel). Each frame carries the time difference to the previous one (Δt), except frame 0.`,
              )}
            </p>
          ) : track.id_timescale ? (
            <p className="text-[11px] text-slate-500">
              {t(
                `La pista declara ID_TIMESCALE ${track.id_timescale}: el Object ID es el instante del objeto dentro del grupo en esa escala (y el grupo, el de su inicio), así que los IDs no son consecutivos. Un receptor que exija IDs consecutivos solo ve el primero de cada grupo.`,
                `The track declares ID_TIMESCALE ${track.id_timescale}: the Object ID is the object's time within the group on that scale (and the group, its start), so IDs are not consecutive. A receiver that requires consecutive IDs only sees the first object of each group.`,
              )}
            </p>
          ) : null}
          <div className="grid gap-3 xl:grid-cols-[minmax(0,15rem)_minmax(0,21rem)_minmax(0,1fr)] items-start">
            <div className="rounded-lg border border-slate-800 min-w-0">
              <div className="flex items-center gap-2 px-2 py-1.5 border-b border-slate-800">
                <span className="font-semibold text-slate-200">{t('Grupos', 'Groups')}</span>
                <button
                  onClick={captureNext}
                  disabled={track.capture_next}
                  title={t('Guarda y decodifica el contenido del siguiente grupo que llegue', 'Keeps and decodes the content of the next group to arrive')}
                  className="ml-auto flex items-center gap-1 px-2 py-1 rounded border border-slate-700 text-[11px] text-slate-200 hover:border-indigo-500 disabled:opacity-40"
                >
                  <Camera className="w-3 h-3" />
                  {track.capture_next ? t('Esperando...', 'Waiting...') : t('Capturar el siguiente', 'Capture next')}
                </button>
              </div>
              <div className="max-h-[60vh] overflow-auto">
                <table className="w-full font-mono">
                  <thead className="text-slate-500 text-left font-sans sticky top-0 bg-slate-900">
                    <tr>
                      <th className="py-1 px-2">{t('Grupo', 'Group')}</th>
                      <th className="pr-2">obj</th>
                      <th className="pr-2">IDs</th>
                    </tr>
                  </thead>
                  <tbody>
                    {[...track.groups].sort((a, b) => b.group - a.group).map((g) => (
                      <tr
                        key={g.group}
                        onClick={() => {
                          setGroup(g.group);
                          setObject(null);
                        }}
                        title={`${fmtBytes(g.bytes)}`}
                        className={`cursor-pointer border-t border-slate-800 ${group === g.group ? 'bg-indigo-950/60' : 'hover:bg-slate-800/50'}`}
                      >
                        <td className="py-0.5 px-2">
                          {g.group} {g.captured ? <span className="text-emerald-400">●</span> : null}
                        </td>
                        <td className="pr-2">{g.objects}</td>
                        <td className="pr-2 text-slate-400">
                          {g.first_object}…{g.last_object}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            <div className="rounded-lg border border-slate-800 min-w-0">
              <div className="px-2 py-1.5 border-b border-slate-800 font-semibold text-slate-200">
                {t('Objetos', 'Objects')} {group !== null ? `· ${t('grupo', 'group')} ${group}` : ''}
              </div>
              {group === null ? (
                <p className="p-2 text-slate-500">{t('Elige un grupo.', 'Pick a group.')}</p>
              ) : (
                <div className="max-h-[60vh] overflow-auto">
                  <table className="w-full font-mono">
                    <thead className="text-slate-500 text-left font-sans sticky top-0 bg-slate-900">
                      <tr>
                        <th className="py-1 px-2">ID</th>
                        <th
                          className="pr-2"
                          title={isLite ? t('Diferencia de instante con el frame anterior, en el Timescale de la pista', 'Time difference to the previous frame, in the track’s Timescale') : t(
                            'Lo que va en el cable. En un subgrupo, el ID menos el anterior, menos 1 (el primero, el ID); en un FETCH, el ID o la diferencia, sin restar 1',
                            'What goes on the wire. In a subgroup, the ID minus the previous one, minus 1 (the first, the ID itself); in a FETCH, the ID or the difference, without the minus 1',
                          )}
                        >
                          {isLite ? 'Δt' : 'delta'}
                        </th>
                        <th className="pr-2">{t('Tamaño', 'Size')}</th>
                        <th className="pr-2">{t('Vía', 'Via')}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(objects ?? []).map((o) => (
                        <tr
                          key={o.seq}
                          onClick={() => setObject(o.seq)}
                          title={o.timestamp_s !== null ? `${o.timestamp_s.toFixed(3)} s` : undefined}
                          className={`cursor-pointer border-t border-slate-800 ${object === o.seq ? 'bg-indigo-950/60' : 'hover:bg-slate-800/50'}`}
                        >
                          <td className="py-0.5 px-2">
                            {o.object_id ?? '--'} {o.decoded ? <span className="text-emerald-400">●</span> : null}
                          </td>
                          <td className="pr-2 text-slate-400">{isLite ? (((o.properties as Record<string, number> | null)?.timestamp_delta) ?? '--') : (o.id_delta ?? '--')}</td>
                          <td className="pr-2">{o.size !== null ? fmtBytes(o.size) : '--'}</td>
                          <td className="pr-2 font-sans text-slate-400">{o.fetch ? 'FETCH' : o.datagram ? 'datagram' : isLite ? t('grupo', 'group') : 'subgroup'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            <div className="rounded-lg border border-slate-800 min-w-0 p-3">
              {selected ? <ObjectDetail o={selected} /> : <p className="text-slate-500">{t('Elige un objeto.', 'Pick an object.')}</p>}
            </div>
          </div>
        </>
      )}
    </div>
  );
};

const ObjectDetail: React.FC<{ o: TapObject }> = ({ o }) => {
  const d = o.decoded;
  // Una lista (draft 18) o un objeto con sus campos (moq-lite: Δt y tamaño descomprimido)
  const hasProps = !!o.properties && Object.keys(o.properties as object).length > 0;
  return (
    <div className="space-y-3 text-xs">
      <div className="grid gap-y-1">
        <KV k={t('Grupo / objeto', 'Group / object')} v={`${o.group} / ${o.object_id}`} />
        <KV k={t('Instante', 'Time')} v={o.timestamp_s !== null ? `${o.timestamp_s.toFixed(3)} s` : '--'} />
        <KV k={t('Delta en el cable / tamaño', 'Wire delta / size')} v={`${o.id_delta ?? '--'} / ${o.size ?? '--'} B`} />
        <KV k={t('Estado', 'Status')} v={o.status === null || o.status === undefined ? '--' : String(o.status)} />
        <KV k={t('Propiedades', 'Properties')} v={hasProps ? '' : t('ninguna', 'none')} />
      </div>
      {hasProps ? <JsonTree value={o.properties} depth={1} /> : null}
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
// Resaltado cruzado entre campos y bytes (como en Wireshark): los rangos de cada campo, el que está señalado y a quién
// avisar al pasar el ratón por un campo
type Spans = Record<string, [number, number]>;
interface Highlight {
  spans: Spans;
  path: string | null;
  onHover: (path: string | null) => void;
}

// El campo más concreto que contiene ese byte: el de rango más corto y, a igualdad, el más anidado
const fieldAt = (spans: Spans, byte: number): string | null => {
  let best: string | null = null;
  let size = Infinity;
  for (const [path, [a, b]] of Object.entries(spans)) {
    if (byte < a || byte >= b) continue;
    if (b - a < size || (b - a === size && best !== null && path.length > best.length)) {
      best = path;
      size = b - a;
    }
  }
  return best;
};

// Lo que hay que añadir a la línea de un campo con rango: señalarlo al pasar el ratón y marcarlo si es el señalado
const hlProps = (hl: Highlight | undefined, path: string) => {
  if (!hl || !hl.spans[path]) return {};
  return {
    onMouseEnter: () => hl.onHover(path),
    className: hl.path === path ? 'bg-amber-400/25 rounded outline outline-1 outline-amber-400/60' : 'hover:bg-slate-800/80 rounded',
  };
};

// Detalle de un mensaje: cabecera, campos y bytes, con el resaltado cruzado
const MessageDetail: React.FC<{ m: TapMessage }> = ({ m }) => {
  const [hover, setHover] = useState<{ path: string; from: 'tree' | 'bytes' } | null>(null);
  const spans = m.spans ?? {};
  const hex = (m.head_hex ?? '') + m.hex;
  const hl: Highlight = { spans, path: hover?.path ?? null, onHover: (p) => setHover(p ? { path: p, from: 'tree' } : null) };
  const head = (path: string, text: string) => {
    const p = hlProps(hl, path);
    return <span {...p} className={`px-0.5 ${p.className ?? ''}`}>{text}</span>;
  };
  return (
    <div onMouseLeave={() => setHover(null)}>
      <div className="text-[11px] text-slate-500 mb-1 font-sans">
        {head('@type', `${t('Tipo', 'Type')} ${m.type_id !== null ? `0x${m.type_id.toString(16)}` : '--'}`)} ·{' '}
        {head('@length', `${t('longitud', 'length')} ${m.length ?? '--'} B`)}
        {Object.keys(spans).length > 0 && (
          <span className="ml-2 text-slate-600">
            {t('Pasa el ratón por un campo o por un byte para ver su pareja.', 'Hover a field or a byte to see its counterpart.')}
          </span>
        )}
      </div>
      <JsonTree value={m.fields} depth={0} hl={hl} />
      {hex && (
        <Hex
          hex={hex}
          range={hover ? (spans[hover.path] ?? null) : null}
          follow={hover?.from === 'tree'}
          onByte={(i) => {
            const p = i === null ? null : fieldAt(spans, i);
            setHover(p ? { path: p, from: 'bytes' } : null);
          }}
        />
      )}
    </div>
  );
};

export const JsonTree: React.FC<{ value: unknown; depth: number; name?: string; hl?: Highlight; path?: string }> = ({
  value,
  depth,
  name,
  hl,
  path = '',
}) => {
  const label = name !== undefined ? <span className="text-slate-400">{name}: </span> : null;
  const line = hlProps(hl, path);
  if (value === null || typeof value !== 'object') {
    const text = typeof value === 'string' ? (value.length > 300 ? `"${value.slice(0, 300)}…" (${value.length})` : `"${value}"`) : String(value);
    return (
      <div onMouseEnter={line.onMouseEnter} className={`font-mono text-[11px] break-all ${line.className ?? ''}`}>
        {label}
        <span className={typeof value === 'string' ? 'text-emerald-300' : 'text-sky-300'}>{text}</span>
      </div>
    );
  }
  const entries = Array.isArray(value) ? value.map((v, i) => [String(i), v] as const) : Object.entries(value as Record<string, unknown>);
  if (!entries.length) {
    return (
      <div onMouseEnter={line.onMouseEnter} className={`font-mono text-[11px] ${line.className ?? ''}`}>
        {label}
        <span className="text-slate-500">{Array.isArray(value) ? '[]' : '{}'}</span>
      </div>
    );
  }
  return (
    <details open={depth < 3} className="font-mono text-[11px]">
      <summary onMouseEnter={line.onMouseEnter} className={`cursor-pointer ${line.className ?? ''}`}>
        {label}
        <span className="text-slate-500">{Array.isArray(value) ? `[${entries.length}]` : `{${entries.length}}`}</span>
      </summary>
      <div className="pl-4 border-l border-slate-800">
        {entries.map(([k, v]) => (
          <JsonTree key={k} name={k} value={v} depth={depth + 1} hl={hl} path={path ? `${path}.${k}` : k} />
        ))}
      </div>
    </details>
  );
};

// Volcado hex con su columna de texto. Con onByte, cada byte avisa al pasar el ratón y se marcan los de `range`; con
// follow, el volcado se desplaza hasta ellos
const Hex: React.FC<{ hex: string; range?: [number, number] | null; follow?: boolean; onByte?: (i: number | null) => void }> = ({
  hex,
  range = null,
  follow = false,
  onByte,
}) => {
  const bytes = useMemo(() => (hex.match(/../g) ?? []).map((b) => parseInt(b, 16)), [hex]);
  const box = useRef<HTMLPreElement>(null);
  useEffect(() => {
    if (!follow || !range || !box.current) return;
    box.current.querySelector(`[data-i="${range[0]}"]`)?.scrollIntoView({ block: 'nearest' });
  }, [follow, range]);
  const on = (i: number) => range !== null && i >= range[0] && i < range[1];
  const cls = (i: number) => (on(i) ? 'bg-amber-400/35 text-amber-100' : '');
  const rows = [];
  for (let start = 0; start < bytes.length; start += 16) {
    const row = bytes.slice(start, start + 16);
    rows.push(
      <div key={start} className="whitespace-pre">
        <span className="text-slate-600">{start.toString(16).padStart(4, '0')}  </span>
        {row.map((b, j) => (
          <React.Fragment key={j}>
            <span data-i={start + j} className={cls(start + j)}>{b.toString(16).padStart(2, '0')}</span>
            {j < 15 && <span className={on(start + j) && on(start + j + 1) ? 'bg-amber-400/35' : ''}> </span>}
          </React.Fragment>
        ))}
        <span>{'   '.repeat(16 - row.length)}  </span>
        {row.map((b, j) => (
          <span key={j} data-i={start + j} className={`${cls(start + j)} text-slate-500`}>
            {b >= 0x20 && b < 0x7f ? String.fromCharCode(b) : '.'}
          </span>
        ))}
      </div>,
    );
  }
  return (
    <pre
      ref={box}
      onMouseOver={
        onByte
          ? (e) => {
              // Los espacios entre bytes no cambian nada: así no parpadea al pasar de un byte al siguiente
              const i = (e.target as HTMLElement).dataset.i;
              if (i !== undefined) onByte(Number(i));
            }
          : undefined
      }
      onMouseLeave={onByte ? () => onByte(null) : undefined}
      className="mt-1 max-h-48 overflow-auto rounded bg-slate-950 border border-slate-800 p-2 text-[11px] text-slate-400"
    >
      {rows}
    </pre>
  );
};
