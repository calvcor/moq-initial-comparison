"""Captura del tap: lo que pasa por cada sesión, decodificado, en memoria.

Por sesión se guardan:
- las cabeceras del CONNECT (con las versiones ofrecidas y la elegida);
- todos los mensajes de control, en los dos sentidos;
- las cabeceras de los objetos, en un búfer circular por pista;
- el contenido decodificado (CMAF o catálogo) solo del primer grupo de cada pista, o del que se pida después.

El reenvío no depende de nada de esto: si el decodificador falla, se anota el error y los bytes siguen pasando.
"""
import logging
import os
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from aioquic.quic.connection import stream_is_unidirectional

import lite as moqlite
import media
import moqt
from tap import Observer, Session

logger = logging.getLogger("tap.capture")

MAX_OBJECTS_PER_TRACK = 5000
MAX_MESSAGES = 5000
MAX_SESSIONS = 50
HEX_PREVIEW = 64  # bytes del principio de cada payload que se muestran en hex
ID_TIMESCALE = 0x40B70
COMPRESSION = 0x40B6C  # la pista va comprimida (DEFLATE por subgrupo)

# El publicador del inspector corre en el orquestador: sus sesiones se reconocen por la IP de ese contenedor, aunque
# el protocolo negociado (moq-lite) no se decodifique
PUBLISHER_HOST = os.environ.get("TAP_PUBLISHER_HOST", "orchestrator")
_publisher_ips = {"at": 0.0, "ips": set()}


def publisher_ips() -> set:
    now = time.time()
    if now - _publisher_ips["at"] > 30:
        _publisher_ips["at"] = now
        try:
            _publisher_ips["ips"] = set(socket.gethostbyname_ex(PUBLISHER_HOST)[2])
        except OSError:
            pass
    return _publisher_ips["ips"]


# Sentido de un stream: down = del cliente al relay, up = del relay al cliente
DIRECTIONS = ("down", "up")


def now_ms() -> float:
    return round(time.time() * 1000, 1)


def find_value(obj, keys: tuple) -> Optional[object]:
    """Primer valor de alguna de esas claves, buscando en dicts y listas anidados."""
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, ""):
                return obj[k]
        for v in obj.values():
            found = find_value(v, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = find_value(v, keys)
            if found is not None:
                return found
    return None


def find_property(obj, prop_id: int) -> Optional[object]:
    """Valor de una propiedad (por su id) en cualquier lista de propiedades de los campos de un mensaje."""
    if isinstance(obj, dict):
        if obj.get("id") == prop_id or obj.get("type_id") == prop_id:
            return obj.get("value")
        for v in obj.values():
            found = find_property(v, prop_id)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = find_property(v, prop_id)
            if found is not None:
                return found
    return None


def name_text(value) -> Optional[str]:
    """Un namespace o nombre de pista, que puede venir como texto, lista de partes o dict con su texto."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [name_text(v) for v in value]
        return "/".join(p for p in parts if p is not None)
    if isinstance(value, dict):
        for k in ("text", "utf8", "value", "hex"):
            if k in value:
                return name_text(value[k])
    return str(value)


def jsonable(value):
    """Lo que devuelve el decodificador, apto para JSON: bytes como hex."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


@dataclass
class Track:
    """Una pista vista en una sesión, por su alias (los objetos solo llevan el alias)."""
    alias: int
    name: Optional[str] = None
    namespace: Optional[str] = None
    id_timescale: Optional[int] = None
    timescale: Optional[int] = None  # moq-lite: el del TRACK_INFO (el grupo se nombra por su inicio en esa escala)
    compressed: bool = False
    objects: deque = field(default_factory=lambda: deque(maxlen=MAX_OBJECTS_PER_TRACK))
    groups: dict = field(default_factory=dict)  # grupo -> resumen
    first_group: Optional[int] = None
    capture_next: bool = False
    captured_groups: set = field(default_factory=set)
    kept: dict = field(default_factory=dict)  # grupo -> si se guarda su contenido (se decide con su primer objeto)
    catalog: Optional[media.CatalogStream] = None  # el del grupo en curso: un flujo por subgrupo
    catalog_group: Optional[int] = None


@dataclass
class StreamState:
    direction: str
    stream_id: int
    uni: bool
    decoder: object
    track: Optional[Track] = None
    group: Optional[int] = None
    keep: bool = True
    request_id: Optional[int] = None  # cabecera de fetch


@dataclass
class Capture:
    """Lo capturado de una sesión."""
    session: Session
    started_ms: float = field(default_factory=now_ms)
    events: list = field(default_factory=list)  # conexión: connect, respuesta del relay, cierre...
    messages: list = field(default_factory=list)
    next_seq: int = 1
    protocol: Optional[str] = None
    transport: str = "webtransport"
    offered: Optional[str] = None
    origin: Optional[str] = None
    user_agent: Optional[str] = None
    status: Optional[str] = None
    upstream_url: Optional[str] = None
    closed: Optional[dict] = None
    streams: dict = field(default_factory=dict)  # (sentido, stream) -> StreamState
    tracks: dict = field(default_factory=dict)  # alias -> Track
    requests: dict = field(default_factory=dict)  # request id -> {namespace, name}
    object_seq: int = 1
    bytes: dict = field(default_factory=lambda: {"down": 0, "up": 0})
    errors: list = field(default_factory=list)
    lite: Optional[moqlite.LiteSession] = None  # estado de moq-lite (06 o 07), si es la versión negociada
    bidi: dict = field(default_factory=dict)  # moq-lite: stream (id del lado del cliente) -> LiteBidi
    lite_pending: list = field(default_factory=list)  # moq-lite-07: grupos ya cerrados que esperan el TRACK_INFO

    def role(self) -> Optional[str]:
        """Publicador si es el del inspector (por su IP), si anuncia o publica, o si el relay le pide pistas; reproductor si
        se suscribe."""
        if self.session.peer and self.session.peer in publisher_ips():
            return "publisher"
        sent = {m["type"] for m in self.messages if m["dir"] == "down"}
        received = {m["type"] for m in self.messages if m["dir"] == "up"}
        if any(t.startswith("PUBLISH") or t in ("NAMESPACE", "ANNOUNCE_START") for t in sent) or received & {"SUBSCRIBE", "FETCH"}:
            return "publisher"
        if sent & {"SUBSCRIBE", "FETCH"}:
            return "subscriber"
        return None


class CaptureObserver(Observer):
    def __init__(self):
        self.captures: dict[int, Capture] = {}
        self.first_id = 0  # las sesiones anteriores a un reinicio no se capturan aunque llegue algún evento suyo
        # Origen común de tiempos: todas las horas las pone el tap con su reloj al recibir los bytes, y la página las
        # cuenta desde aquí (el arranque del tap o el último reinicio de la captura) para comparar sesiones
        self.origin_ms = now_ms()

    def forget_before(self, first_id: int) -> None:
        self.first_id = first_id
        self.captures.clear()
        self.origin_ms = now_ms()

    # --- conexión ---

    def session(self, session: Session, event: str, info: dict) -> None:
        logger.info(f"sesión {session.id} {event} {info}")
        if session.id < self.first_id:
            return
        c = self.captures.get(session.id)
        if c is None:
            c = self.captures[session.id] = Capture(session=session)
            self._trim()
        c.events.append({"t": now_ms(), "event": event, **jsonable(info)})
        headers = dict(info.get("headers") or [])
        if event == "connect" and info.get("transport") == "quic":
            # QUIC directo: la versión es el ALPN, y la elige el tap (la primera que ofrece el cliente)
            c.transport = "quic"
            c.offered = ", ".join(info.get("offered") or [])
            c.protocol = info.get("alpn")
        elif event == "connect":
            c.offered = headers.get("wt-available-protocols")
            c.origin = headers.get("origin")
            c.user_agent = headers.get("user-agent")
        elif event == "upstream-connect":
            c.upstream_url = info.get("url")
        elif event == "upstream-response" and "alpn" in info:
            c.status = "200"
        elif event == "upstream-response":
            c.status = headers.get(":status")
            protocol = headers.get("wt-protocol")
            c.protocol = protocol.strip('"') if protocol else None
        elif event == "closed":
            c.closed = {"t": now_ms(), **jsonable(info)}
        elif event == "error":
            c.errors.append(info.get("reason"))

    def _trim(self) -> None:
        """Se olvidan las sesiones cerradas más antiguas cuando hay demasiadas."""
        if len(self.captures) <= MAX_SESSIONS:
            return
        for sid in sorted(self.captures):
            if len(self.captures) <= MAX_SESSIONS:
                break
            if self.captures[sid].closed:
                del self.captures[sid]

    # --- streams ---

    def stream_data(self, session: Session, direction: str, stream_id: int, uni: bool, data: bytes, end: bool) -> None:
        c = self.captures.get(session.id)
        if c is None:
            return
        c.bytes[direction] += len(data)
        if moqlite.lite_draft(c.protocol):
            self._lite_stream(c, direction, stream_id, uni, data, end)
            return
        key = (direction, stream_id)
        st = c.streams.get(key)
        version = c.protocol or "moqt-18"
        try:
            if st is None:
                decoder = moqt.DataStreamDecoder(version, keep_payload=True) if uni else moqt.ControlDecoder(version)
                st = c.streams[key] = StreamState(direction, stream_id, uni, decoder)
            if uni:
                events = st.decoder.feed(data, keep_payload=st.keep)
                for ev in events:
                    self._data_event(c, st, ev)
            else:
                for m in st.decoder.feed(data):
                    self._message(c, direction, stream_id, m)
        except Exception as e:
            # Un fallo del decodificador no corta nada: se anota y ese stream deja de decodificarse
            c.errors.append(f"stream {stream_id} ({direction}): {e!r}")
            st = c.streams.get(key)
            if st is not None:
                st.decoder = _Ignore()
        if end and key in c.streams:
            st = c.streams.pop(key)
            if uni and hasattr(st.decoder, "finish"):
                try:
                    # Un stream cortado a mitad de un objeto se anota como truncado
                    for ev in st.decoder.finish() or []:
                        self._data_event(c, st, ev)
                except Exception as e:
                    c.errors.append(f"stream {stream_id} ({direction}): {e!r}")

    def _lite_stream(self, c: Capture, direction: str, stream_id: int, uni: bool, data: bytes, end: bool) -> None:
        """moq-lite-07: los unidireccionales, como en draft 18; los bidireccionales, con un decodificador para sus dos
        mitades, porque la respuesta no repite el tipo de stream."""
        if c.lite is None:
            c.lite = moqlite.LiteSession(c.protocol)
        try:
            if uni:
                key = (direction, stream_id)
                st = c.streams.get(key)
                if st is None:
                    st = c.streams[key] = StreamState(direction, stream_id, uni, moqlite.LiteUni(c.lite, direction))
                for ev in st.decoder.feed(data, keep_payload=st.keep):
                    self._data_event(c, st, ev)
                if end:
                    c.streams.pop(key, None)
                    if st.decoder.waiting():
                        # El TRACK_INFO de su pista puede llegar después del FIN del grupo (van por streams distintos)
                        c.lite_pending.append(st)
                        if len(c.lite_pending) > 64:
                            old = c.lite_pending.pop(0)
                            for ev in old.decoder.finish() or []:
                                self._data_event(c, old, ev)
                    else:
                        for ev in st.decoder.finish() or []:
                            self._data_event(c, st, ev)
                return
            canonical = stream_id if direction == "down" else c.session.up_to_down.get(stream_id, stream_id)
            bidi = c.bidi.get(canonical)
            if bidi is None:
                bidi = c.bidi[canonical] = moqlite.LiteBidi(c.lite)
                bidi.ended = set()
            for m in bidi.feed(direction, data):
                self._message(c, direction, stream_id, m)
                if m["type"] in ("TRACK_INFO", "TRACKS_ADD"):
                    self._lite_retry(c)
            if end:
                bidi.ended.add(direction)
                if len(bidi.ended) == 2:
                    del c.bidi[canonical]
        except Exception as e:
            c.errors.append(f"stream {stream_id} ({direction}): {e!r}")
            st = c.streams.get((direction, stream_id))
            if st is not None:
                st.decoder = _Ignore()

    def _lite_retry(self, c: Capture) -> None:
        """Grupos que esperaban el TRACK_INFO de su pista para leer sus frames."""
        for st in list(c.streams.values()) + list(c.lite_pending):
            if isinstance(st.decoder, moqlite.LiteUni) and st.decoder.waiting():
                for ev in st.decoder.feed(b"", keep_payload=st.keep):
                    self._data_event(c, st, ev)
        for st in [st for st in c.lite_pending if not st.decoder.waiting()]:
            c.lite_pending.remove(st)
            for ev in st.decoder.finish() or []:
                self._data_event(c, st, ev)

    def datagram(self, session: Session, direction: str, data: bytes) -> None:
        c = self.captures.get(session.id)
        if c is None:
            return
        c.bytes[direction] += len(data)
        if moqlite.lite_draft(c.protocol):
            return  # los datagramas de moq-lite solo se cuentan
        try:
            ev = moqt.decode_datagram(data, c.protocol or "moqt-18")
        except Exception as e:
            c.errors.append(f"datagram ({direction}): {e!r}")
            return
        alias = ev.get("track_alias")
        track = self._track(c, alias) if alias is not None else None
        if track is not None and ev.get("object_id") is not None:
            self._object(c, track, {"kind": "object", **ev}, direction, None, datagram=True)

    # --- mensajes ---

    def _message(self, c: Capture, direction: str, stream_id: int, m: dict) -> None:
        # Petición y respuesta van por el mismo stream bidireccional, con un id distinto a cada lado del tap: se
        # identifica por el del lado del cliente
        canonical = stream_id if direction == "down" else c.session.up_to_down.get(stream_id, stream_id)
        entry = {"seq": c.next_seq, "t": now_ms(), "dir": direction, "stream": canonical,
                 "type": m.get("type", "UNKNOWN"), "type_id": m.get("type_id"), "length": m.get("length"),
                 "fields": jsonable(m.get("fields") or {}), "hex": (m.get("hex") or "")[: 4 * 1024],
                 # Cabecera (tipo y longitud) y qué bytes ocupa cada campo, contando desde el principio de la cabecera
                 "head_hex": m.get("head_hex") or "", "spans": m.get("spans") or {}}
        c.next_seq += 1
        c.messages.append(entry)
        if len(c.messages) > MAX_MESSAGES:
            del c.messages[: len(c.messages) - MAX_MESSAGES]
        if c.lite is not None:
            entry["track"] = m.get("track")
        else:
            self._learn(c, entry)

    def _learn(self, c: Capture, entry: dict) -> None:
        """Relaciona peticiones, alias y nombres de pista, y el ID_TIMESCALE de cada una.

        En draft 18 cada petición (SUBSCRIBE, FETCH, PUBLISH...) abre su stream bidireccional y la respuesta
        (SUBSCRIBE_OK...) vuelve por él: el nombre de la pista se toma de la petición de ese stream.
        """
        f = entry["fields"]
        req = c.requests.setdefault(entry["stream"], {})
        if "request_id" in f:
            req["request_id"] = f["request_id"]
            c.requests[("rid", f["request_id"])] = req
        if "track_name" in f:
            req["name"] = name_text(f["track_name"])
            req["namespace"] = name_text(f.get("track_namespace"))
        if "joining_request_id" in f:
            # Un FETCH de unión es de la pista de la suscripción a la que se une
            joined = c.requests.get(("rid", f["joining_request_id"]), {})
            req.update({k: joined[k] for k in ("name", "namespace", "alias") if k in joined})
        alias = f.get("track_alias")
        if alias is not None:
            req["alias"] = alias
            track = self._track(c, alias)
            track.name = track.name or req.get("name")
            track.namespace = track.namespace or req.get("namespace")
            ts = find_property(f, ID_TIMESCALE)
            if isinstance(ts, int):
                track.id_timescale = ts
            if find_property(f, COMPRESSION) is not None:
                track.compressed = True
        entry["track"] = req.get("name")

    def _track(self, c: Capture, alias) -> Track:
        track = c.tracks.get(alias)
        if track is None:
            track = c.tracks[alias] = Track(alias=alias)
        return track

    # --- datos ---

    def _data_event(self, c: Capture, st: StreamState, ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "control":
            self._message(c, st.direction, st.stream_id, ev["message"])
        elif kind == "subgroup_header":
            st.track = self._track(c, ev.get("track_alias"))
            st.group = ev.get("group")
            if st.track.id_timescale is not None:
                st.decoder.id_timescale = st.track.id_timescale
        elif kind == "group_header" and "frame_start" in ev:
            # moq-lite: la pista se identifica por su ruta y su nombre (cada suscripción lleva su Subscribe ID)
            key = ev.get("track") or f"sub:{ev.get('subscribe_id')}"
            st.track = self._track(c, key)
            st.track.name = st.track.name or ev.get("name")
            st.track.namespace = st.track.namespace or ev.get("path")
            st.group = ev.get("group")
        elif kind == "group_end":
            g = st.track.groups.get(ev.get("group")) if st.track else None
            if g is not None:
                g["end"] = ev.get("end")
        elif kind == "truncated":
            c.errors.append(f"stream {st.stream_id} ({st.direction}) terminó a mitad de un objeto: {jsonable(ev)}")
        elif kind == "fetch_header":
            st.request_id = ev.get("request_id")
            st.keep = True
        elif kind == "object":
            track = st.track
            if track is None and st.request_id is not None:
                # Un fetch no lleva alias: se busca la pista por su petición
                req = c.requests.get(("rid", st.request_id), {})
                if req.get("alias") is not None:
                    track = self._track(c, req["alias"])
                else:
                    track = self._track(c, f"fetch:{st.request_id}")
                    track.name = track.name or req.get("name")
                    track.namespace = track.namespace or req.get("namespace")
                st.track = track
                if track.id_timescale is not None:
                    st.decoder.id_timescale = track.id_timescale
            if track is not None:
                if isinstance(st.decoder, moqlite.LiteUni) and st.decoder.info:
                    track.timescale = st.decoder.info.get("timescale")
                    track.compressed = bool(ev.get("compressed"))
                self._object(c, track, ev, st.direction, st)

    def _wants_payload(self, track: Track, group) -> bool:
        if track.first_group is None:
            track.first_group = group
        if group == track.first_group or group in track.captured_groups:
            return True
        if track.capture_next:
            track.capture_next = False
            track.captured_groups.add(group)
            return True
        return False

    def _object(self, c: Capture, track: Track, ev: dict, direction: str, st: Optional[StreamState],
                datagram: bool = False) -> None:
        group = ev.get("group")
        payload = ev.get("payload")
        # El decodificador siempre devuelve el payload; aquí se decide si se guarda: el primer grupo de la pista y los
        # que se pidan a mano. La decisión se toma con el primer objeto que llega de cada grupo
        keep = track.kept.get(group)
        if keep is None:
            keep = track.kept[group] = self._wants_payload(track, group)
            if len(track.kept) > 4000:
                del track.kept[next(iter(track.kept))]
        if not keep:
            payload = None
        if ev.get("timestamp_s") is None and track.id_timescale:
            # Un fetch no conoce su pista hasta su primer objeto: el instante se calcula aquí
            ev = dict(ev)
            moqt._timing(ev, track.id_timescale)
        obj = {"seq": c.object_seq, "t": now_ms(), "dir": direction, "group": group,
               "subgroup": ev.get("subgroup"), "object_id": ev.get("object_id"), "id_delta": ev.get("id_delta"),
               "status": ev.get("status"), "size": ev.get("payload_len"), "properties": jsonable(ev.get("properties")),
               "timestamp_s": ev.get("timestamp_s"), "fetch": st is not None and st.request_id is not None,
               "datagram": datagram, "stream": st.stream_id if st else None}
        c.object_seq += 1
        if payload:
            obj["payload_hex"] = bytes(payload[:HEX_PREVIEW]).hex()
            obj["decoded"] = self._decode_payload(track, group, payload)
        track.objects.append(obj)
        g = track.groups.get(group)
        if g is None:
            g = track.groups[group] = {"group": group, "objects": 0, "bytes": 0, "first_object": ev.get("object_id"),
                                       "last_object": None, "first_t": obj["t"], "captured": False}
            if len(track.groups) > 2000:
                del track.groups[next(iter(track.groups))]
        g["objects"] += 1
        g["bytes"] += obj["size"] or 0
        oid = ev.get("object_id")
        if oid is not None:
            g["first_object"] = oid if g["first_object"] is None else min(g["first_object"], oid)
            g["last_object"] = oid if g["last_object"] is None else max(g["last_object"], oid)
        g["captured"] = g["captured"] or bool(payload)

    def _decode_payload(self, track: Track, group, payload: bytes) -> dict:
        try:
            if track.name and "catalog" in track.name:
                if track.catalog is None or track.catalog_group != group:
                    track.catalog = media.CatalogStream(compressed=track.compressed)
                    track.catalog_group = group
                return {"kind": "catalog", **jsonable(track.catalog.feed(bytes(payload)))}
            if media.looks_like_cmaf(bytes(payload)):
                return {"kind": "cmaf", **jsonable(media.decode_cmaf(bytes(payload)))}
        except Exception as e:
            return {"kind": "error", "error": repr(e)}
        return {"kind": "raw"}

    # --- consultas de la API ---

    def summary(self, c: Capture) -> dict:
        s = c.session
        return {"id": s.id, "path": s.path, "peer": s.peer, "inspector_publisher": bool(s.peer and s.peer in publisher_ips()),
                "capture_origin_ms": self.origin_ms, "decoded": bool(c.protocol and (moqt.draft_number(c.protocol) == 18 or moqlite.lite_draft(c.protocol))), "started_ms": c.started_ms, "role": c.role(), "transport": c.transport, "offered": c.offered,
                "protocol": c.protocol, "status": c.status, "origin": c.origin, "user_agent": c.user_agent,
                "upstream_url": c.upstream_url, "closed": c.closed, "bytes": c.bytes, "messages": len(c.messages),
                "tracks": len(c.tracks), "errors": c.errors[-5:]}

    def tracks(self, c: Capture) -> list:
        out = []
        for t in c.tracks.values():
            out.append({"alias": t.alias, "name": t.name, "namespace": t.namespace, "id_timescale": t.id_timescale,
                        "timescale": t.timescale,
                        # moq-lite: la 07 nombra cada grupo por su inicio (un instante); la 06, por su secuencia
                        "group_key": None if c.lite is None else ("sequence" if c.lite.draft == 6 else "start"),
                        "objects": len(t.objects), "groups": list(t.groups.values())[-200:],
                        "first_group": t.first_group, "capture_next": t.capture_next})
        return out


class _Ignore:
    """Decodificador de un stream en el que el de verdad falló: se traga los datos."""
    keep_payload = False
    id_timescale = None

    def feed(self, data, keep_payload=None):
        return []
