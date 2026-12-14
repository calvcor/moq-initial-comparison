"""Decodificador de moq-lite (06 y 07) para el inspector.

Biblioteca pura, como moqt.py: el tap le pasa los bytes de cada stream y recibe los mensajes u objetos completos.

Fuentes:
- moq-lite-07: drafts/draft-lcurley-moq-lite.md de moq-dev en el tag moq-cli-v0.22.3 [LITE §x];
- moq-lite-06: el mismo draft en el commit b51e49bae de moq-dev, el último que lo describe [LITE06 §x], contrastado con
  las compuertas de versión de @moq/net 0.22.1 (lite/version.js y los codificadores de lite/), que sigue hablando la 06.
Las versiones anteriores (01 a 05) no se decodifican: se entregan los bytes sin trocear.

La 06 se diferencia de la 07 en casi todo el cable: varint de QUIC (dos bits de longitud) en vez del de unos iniciales;
anuncios por un stream bidireccional (0x1) con la cadena de saltos; FETCH por su propio stream (0x3) con los frames de
respuesta en él; SUBSCRIBE con un intervalo de grupos y frames en vez de rangos; grupos numerados por secuencia; y
FRAME con el delta de instante con signo (zigzag) y el tamaño al final, sin GROUP_END.

Diferencias con MoQ Transport que condicionan la forma de decodificar:
- cada stream empieza con su tipo, pero solo lo escribe quien lo abre: la respuesta de un stream bidireccional no lo
  repite, así que las dos mitades comparten estado (LiteBidi);
- los mensajes del que abre un stream bidireccional no llevan tipo (su tipo es el del stream); los de la respuesta y
  los del stream de anuncios, sí;
- un grupo se nombra por su inicio (el instante de su frame 0 en el Timescale de la pista), no por un número, y sus
  frames, por su posición;
- si un FRAME lleva delta de instante o tamaño descomprimido depende del TRACK_INFO de la pista (Timescale y
  Compression), que llega por otro stream: hasta conocerlo, el stream del grupo se guarda sin decodificar.
"""

from __future__ import annotations

from moqt import SPAN, Fields, Malformed, NeedMore, Reader, collect_spans, read_varint

VERSIONS = {"moq-lite-06": 6, "moq-lite-07": 7}


def lite_draft(version: str | None) -> int | None:
    """6 o 7 si la versión negociada es una moq-lite que se decodifica; None si no."""
    return VERSIONS.get(version.strip().strip('"').lower()) if version else None


def read_quic_varint(buf, pos: int) -> tuple[int, int]:
    """Varint de QUIC (RFC 9000 §16): los dos bits altos dan la longitud, 1, 2, 4 u 8 bytes."""
    if pos >= len(buf):
        raise NeedMore()
    n = 1 << (buf[pos] >> 6)
    if pos + n > len(buf):
        raise NeedMore()
    value = buf[pos] & 0x3F
    for b in buf[pos + 1 : pos + n]:
        value = (value << 8) | b
    return value, pos + n


class QuicReader(Reader):
    """Reader de moqt.py con el varint de QUIC (moq-lite-06)."""

    def varint(self) -> int:
        try:
            value, pos = read_quic_varint(self.data, self.pos)
        except NeedMore:
            raise Malformed("varint cortado") from None
        if pos > self.end:
            raise Malformed("varint cortado")
        self.pos = pos
        return value


def _reader(draft: int):
    return QuicReader if draft == 6 else Reader


def _zigzag(value: int) -> int:
    """[LITE06 §FRAME] signed = (unsigned >> 1) ^ -(unsigned & 1)"""
    return (value >> 1) ^ -(value & 1)


# [LITE §Streams]
BIDI_STREAMS = {0x2: "Subscribe", 0x4: "Probe", 0x5: "Goaway", 0x6: "Track", 0x7: "Auth", 0x8: "Tracks", 0x9: "Datagrams"}
UNI_STREAMS = {0x0: "Group", 0x1: "Setup", 0x3: "Announce"}

# Mensajes con tipo, por stream [LITE §Wire Format]
ANNOUNCE_MESSAGES = {0x0: "ANNOUNCE_START", 0x1: "ANNOUNCE_END", 0x2: "ANNOUNCE_UPDATE", 0x3: "ANNOUNCE_FLOOR",
                     0x4: "SYNCED", 0x5: "ANNOUNCE_REQUEST", 0x6: "ANNOUNCE_OK", 0x7: "ROUTE", 0x8: "ROUTE_END",
                     0x9: "DEAD", 0xA: "DRAIN"}
SUBSCRIBE_REPLIES = {0x1: "SUBSCRIBE_END", 0x2: "SUBSCRIBE_DROP", 0x3: "SUBSCRIBE_SKIP", 0x4: "SUBSCRIBE_START",
                     0x5: "SUBSCRIBE_OLD"}
TRACKS_REPLIES = {0x0: "TRACKS_ADD", 0x1: "TRACKS_REMOVE", 0x2: "TRACKS_FINISH", 0x4: "SYNCED"}
AUTH_REPLIES = {0x0: "AUTH_OK", 0x1: "AUTH_ERROR"}

# Lo que manda quien abre cada stream bidireccional (sin tipo): el primero y los siguientes
OPENER_MESSAGES = {0x2: ("SUBSCRIBE", "SUBSCRIBE_UPDATE"), 0x4: ("PROBE", "PROBE"), 0x5: ("GOAWAY", "GOAWAY"),
                   0x6: ("TRACK", "TRACK"), 0x7: ("AUTH", "AUTH"), 0x8: ("TRACKS", "TRACKS"),
                   0x9: ("DATAGRAMS", "DATAGRAMS_UPDATE")}
# La respuesta: con tipo (tabla) o sin tipo (nombre)
REPLY_MESSAGES = {0x2: SUBSCRIBE_REPLIES, 0x4: "PROBE", 0x5: "GOAWAY", 0x6: "TRACK_INFO", 0x7: AUTH_REPLIES,
                  0x8: TRACKS_REPLIES, 0x9: "DATAGRAMS_INFO"}

# moq-lite-06 [LITE06 §Streams]: los anuncios y el FETCH van por streams bidireccionales
BIDI_STREAMS_06 = {0x1: "Announce", 0x2: "Subscribe", 0x3: "Fetch", 0x4: "Probe", 0x5: "Goaway", 0x6: "Track"}
UNI_STREAMS_06 = {0x0: "Group", 0x1: "Setup"}
OPENER_MESSAGES_06 = {0x1: ("ANNOUNCE_REQUEST", "ANNOUNCE_REQUEST"), 0x2: ("SUBSCRIBE", "SUBSCRIBE_UPDATE"),
                      0x3: ("FETCH", "FETCH"), 0x4: ("PROBE", "PROBE"), 0x5: ("GOAWAY", "GOAWAY"), 0x6: ("TRACK", "TRACK")}
ANNOUNCE_REPLIES_06 = {0x0: "ANNOUNCE_START", 0x1: "ANNOUNCE_END", 0x2: "ANNOUNCE_UPDATE"}  # tras un ANNOUNCE_OK sin tipo
REPLY_MESSAGES_06 = {0x1: ANNOUNCE_REPLIES_06, 0x2: {0x0: "SUBSCRIBE_OK", 0x1: "SUBSCRIBE_END", 0x2: "SUBSCRIBE_DROP"},
                     0x3: None, 0x4: "PROBE", 0x5: "GOAWAY", 0x6: "TRACK_INFO"}  # None: frames del FETCH, solo se cuentan

SETUP_PARAMETERS = {0x1: "PROBE", 0x2: "PATH", 0x3: "ROLE", 0x4: "COST", 0x5: "NODE_ID", 0x6: "IMPLEMENTATION",
                    0x7: "TOKEN"}
PROBE_LEVELS = {0: "None", 1: "Report", 2: "Increase"}
ROLES = {0: "Both", 1: "Publisher", 2: "Subscriber"}
ANCHORS = {0x0: "None", 0x1: "Time", 0x2: "Position", 0x3: "Live", 0x4: "Joined"}
GROUP_ORDERS = {0x0: "descending", 0x1: "ascending"}
COMPRESSIONS = {0x0: "none", 0x1: "DEFLATE"}
LARGEST_TYPES = {0x0: "Unknown", 0x1: "Empty", 0x2: "Largest"}
KINDS = {0x0: "Group Track", 0x1: "Datagram Track"}


def _text(raw: bytes):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"hex": raw.hex()}


def _opt(value: int):
    """opt(i): 0 = ausente o sin límite; si no, el valor más 1 [LITE §Notation]."""
    return None if value == 0 else value - 1


def _string(r: Reader):
    return _text(r.bytes_())


def _node(r: Reader) -> dict:
    relay = r.varint()
    return {"relay": relay} if relay == 0 else {"relay": relay, "marked": r.u8()}


def _target(r: Reader, f: dict) -> None:
    """Cabecera común de TRACK, TRACKS, SUBSCRIBE y DATAGRAMS [LITE §Common Target Header]."""
    f["broadcast_path"] = _string(r)
    identity = r.bytes_()
    f["identity"] = _text(identity) if identity else ""
    f["minted"] = r.u8()
    f["node"] = _node(r)


def _anchor(r: Reader) -> dict:
    kind = r.varint()
    a = {"type": ANCHORS.get(kind, f"0x{kind:x}")}
    if kind == 0x1:
        a["timestamp"] = r.varint()
    elif kind == 0x2:
        a["timestamp"] = r.varint()
        a["frame"] = r.varint()
    elif kind == 0x3:
        a["min_age_ms"] = _opt(r.varint())
        a["max_age_ms"] = _opt(r.varint())
    elif kind == 0x4:
        a["timestamp"] = r.varint()
        a["frame"] = r.varint()
        a["max_age_ms"] = _opt(r.varint())
    elif kind != 0x0:
        raise Malformed(f"Anchor Type desconocido 0x{kind:x}")
    return a


def _range(r: Reader) -> dict:
    priority = r.u8()
    order = r.u8()
    return {"subscriber_priority": priority, "group_order": GROUP_ORDERS.get(order, order), "start": _anchor(r),
            "end": _anchor(r)}


def _track_info(r: Reader, f: dict) -> None:
    """[LITE §TRACK_INFO]"""
    f["publisher_priority"] = r.u8()
    f["publisher_max_age_ms"] = _opt(r.varint())
    f["timescale"] = r.varint()
    f["refresh"] = _opt(r.varint())
    f["refresh_interval_ms"] = _opt(r.varint())
    c = r.varint()
    f["compression"] = COMPRESSIONS.get(c, f"0x{c:x}")


def _claim(r: Reader) -> dict:
    cost = r.varint()
    above = r.varint()
    flags = r.u8()
    priority = r.u8()
    chain = [r.varint() for _ in range(r.varint())]
    return {"cost": cost, "above": above, "flags": flags, "unavailable": bool(flags & 1), "draining": bool(flags & 2),
            "marked": bool(flags & 4), "priority": priority, "chain": chain}


def _setup(r: Reader, f: dict, draft: int = 7) -> None:
    """[LITE §SETUP]: parámetros id, longitud y valor. En la 06, el 0x5 es el Hop ID [LITE06 §Hop Parameter]."""
    params = []
    for _ in range(r.varint()):
        start = r.pos
        pid = r.varint()
        raw = r.bytes_()
        names = SETUP_PARAMETERS if draft == 7 else {**{k: v for k, v in SETUP_PARAMETERS.items() if k < 5}, 0x5: "HOP"}
        p = {"id": pid, "name": names.get(pid, f"0x{pid:x}")}
        v = _reader(draft)(raw)
        try:
            if draft == 6 and pid == 0x5:
                p["value"] = v.varint()
            elif draft == 6 and pid > 0x5:
                p["hex"] = raw.hex()
            elif pid in (0x1, 0x3, 0x4):
                n = v.varint()
                p["value"] = PROBE_LEVELS.get(n, n) if pid == 0x1 else ROLES.get(n, n) if pid == 0x3 else n
            elif pid in (0x2, 0x6):
                p["value"] = _text(raw)
            elif pid == 0x5:
                p["value"] = {"relay": v.varint(), "marked": v.u8()}
            elif pid == 0x7:
                p["value"] = {"length": len(raw)}  # credencial: no se muestra
            else:
                p["hex"] = raw.hex()
        except Malformed:
            p["hex"] = raw.hex()
        p[SPAN] = [r.origin + start, r.origin + r.pos]
        params.append(p)
    f["parameters"] = params
    for p in params:
        if p["name"] == "IMPLEMENTATION":
            f["implementation"] = p.get("value")


def _hops(r: Reader) -> list:
    return [r.varint() for _ in range(r.varint())]


def _decode_06(name: str, r: Reader, f: dict, ctx: dict | None) -> bool:
    """Los mensajes de la 06 que no son como en la 07 [LITE06 §Encoding]. False si no es uno de ellos."""
    if name in ("SUBSCRIBE", "SUBSCRIBE_UPDATE", "FETCH"):
        if name == "SUBSCRIBE":
            f["subscribe_id"] = r.varint()
        if name != "SUBSCRIBE_UPDATE":
            f["broadcast_path"] = _string(r)
            f["track_name"] = _string(r)
        f["subscriber_priority"] = r.u8()
        if name == "FETCH":
            f["group"] = r.varint()
        else:
            f["subscriber_max_age_ms"] = r.varint()
            f["group_start"] = r.varint()  # suelo absoluto (0, sin suelo)
            f["group_end"] = _opt(r.varint())  # inclusivo; ausente = sin fin
        f["frame_start"] = r.varint()
        f["frame_end"] = _opt(r.varint())  # inclusivo; ausente = hasta el final del grupo
    elif name == "TRACK":
        f["broadcast_path"] = _string(r)
        f["track_name"] = _string(r)
    elif name == "TRACK_INFO":
        f["publisher_priority"] = r.u8()
        f["publisher_max_age_ms"] = r.varint()
        f["timescale"] = r.varint()
    elif name == "SUBSCRIBE_OK":
        f["group"] = r.varint()  # primer grupo que se entrega
    elif name == "SUBSCRIBE_DROP":
        f["group_start"] = r.varint()
        f["group_end"] = r.varint()  # inclusivo
        f["error_code"] = r.varint()
    elif name == "ANNOUNCE_REQUEST":
        f["prefix"] = _string(r)
    elif name == "ANNOUNCE_OK":
        f["hop_id"] = r.varint()
        f["active_count"] = r.varint()
    elif name == "ANNOUNCE_START":
        f["route_prefix_suffix"] = _string(r)
        f["hops"] = _hops(r)
        f["warm_route_cost"] = r.varint()
        f["cold_route_cost"] = r.varint()
        if ctx is not None:
            f["path"] = ctx["announce"].start06(ctx.get("prefix"), f["route_prefix_suffix"])
    elif name in ("ANNOUNCE_END", "ANNOUNCE_UPDATE"):
        f["announce_id"] = r.varint()
        if name == "ANNOUNCE_UPDATE":
            f["hops"] = _hops(r)
            f["warm_route_cost"] = r.varint()
            f["cold_route_cost"] = r.varint()
        if ctx is not None:
            f["path"] = ctx["announce"].paths.get(f["announce_id"])
    else:
        return False
    return True


def decode_body(name: str, body: bytes, ctx: dict | None = None, draft: int = 7, origin: int = 0,
                spans: dict | None = None) -> dict:
    """Campos de un mensaje por su nombre. ctx lleva el estado que un mensaje necesita de los anteriores. Con `spans`,
    apunta ahí el rango de bytes de cada campo (moqt.Fields), contando desde `origin`, donde empieza el cuerpo."""
    r = _reader(draft)(body, origin=origin)
    spans = {} if spans is None else spans
    f = Fields(r, spans)
    out = _decode_into(name, r, f, ctx, draft, body)
    out = dict(out)
    collect_spans(out, spans)
    return out


def _decode_into(name: str, r: Reader, f: dict, ctx: dict | None, draft: int, body: bytes) -> dict:
    if draft == 6 and _decode_06(name, r, f, ctx):
        pass
    elif name == "SETUP":
        _setup(r, f, draft)
    elif name in ("TRACK", "TRACKS", "SUBSCRIBE", "DATAGRAMS"):
        if name in ("SUBSCRIBE", "DATAGRAMS"):
            f["subscribe_id"] = r.varint()
        _target(r, f)
        if name != "TRACKS":
            f["track_name"] = _string(r)
        if name == "SUBSCRIBE":
            f["ranges"] = [_range(r) for _ in range(r.varint())]
            f["meta"] = r.u8()
        elif name == "DATAGRAMS":
            f["subscriber_priority"] = r.u8()
    elif name == "SUBSCRIBE_UPDATE":
        f["remove_range_ids"] = [r.varint() for _ in range(r.varint())]
        f["ranges"] = [_range(r) for _ in range(r.varint())]
        f["retunes"] = [{"range_id": r.varint(), "subscriber_priority": r.u8(), "group_order": r.u8(),
                         "max_age_ms": _opt(r.varint())} for _ in range(r.varint())]
        f["wanted_start"] = _opt(r.varint())
    elif name == "TRACK_INFO":
        _track_info(r, f)
    elif name == "DATAGRAMS_INFO":
        f["publisher_priority"] = r.u8()
        f["timescale"] = r.varint()
    elif name == "DATAGRAMS_UPDATE":
        f["subscriber_priority"] = r.u8()
    elif name == "SUBSCRIBE_START":
        f["range_id"] = r.varint()
        f["range_start"] = _opt(r.varint())
        lt = r.u8()
        f["largest_type"] = LARGEST_TYPES.get(lt, lt)
        if lt == 0x2:
            f["largest_group"] = r.varint()
            f["largest_frame"] = r.varint()
            f["largest_ended"] = r.u8()
    elif name == "SUBSCRIBE_END":
        f["group"] = r.varint()
    elif name in ("SUBSCRIBE_DROP", "SUBSCRIBE_SKIP", "SUBSCRIBE_OLD"):
        f["group_start"] = r.varint()
        f["group_end"] = r.varint()
        if name == "SUBSCRIBE_OLD":
            f["max_age_ms"] = r.varint()
    elif name in ("TRACKS_ADD", "TRACKS_REMOVE", "TRACKS_FINISH"):
        kind = r.varint()
        f["kind"] = KINDS.get(kind, kind)
        f["track_name"] = _string(r)
        if name == "TRACKS_ADD":
            info = Reader(r.bytes_())  # TRACK_INFO o DATAGRAMS_INFO con su Message Length
            f["info"] = {}
            if kind == 0x0:
                _track_info(info, f["info"])
            else:
                f["info"] = {"publisher_priority": info.u8(), "timescale": info.varint()}
    elif name == "SYNCED":
        if not r.empty():
            f["prefix_id"] = r.varint()
    elif name == "PROBE":
        f["bitrate_bps"] = r.varint()
        if not r.empty():
            f["rtt_ms"] = r.varint()
    elif name == "GOAWAY":
        f["new_session_uri"] = _string(r)
    elif name == "AUTH":
        f["token_length"] = len(r.bytes_())  # credencial: no se muestra
    elif name == "AUTH_OK":
        f["publish"] = [_string(r) for _ in range(r.varint())]
        f["subscribe"] = [_string(r) for _ in range(r.varint())]
        f["expires_ms"] = r.varint()
    elif name == "AUTH_ERROR":
        f["error_code"] = r.varint()
        f["reason"] = _string(r)
    elif name == "ANNOUNCE_REQUEST":
        f["more"] = r.u8()
        f["remove_prefix_ids"] = [r.varint() for _ in range(r.varint())]
        f["add"] = [{"prefix": _string(r), "hidden": r.u8()} for _ in range(r.varint())]
    elif name == "ANNOUNCE_START":
        f["path_base"] = r.varint()
        f["path_keep"] = r.varint()
        f["claim_prefix_suffix"] = _string(r)
        identity = r.bytes_()
        f["identity"] = _text(identity)
        f["minted"] = r.u8()
        f["epoch"] = r.varint()
        f["claim"] = _claim(r)
        if ctx is not None:
            f["path"] = ctx["announce"].start(f)
    elif name == "ANNOUNCE_END":
        f["announce_id"] = r.varint()
        f["lost"] = r.u8()
        if ctx is not None:
            f["path"] = ctx["announce"].paths.get(f["announce_id"])
    elif name == "ANNOUNCE_UPDATE":
        f["announce_id"] = r.varint()
        f["epoch"] = r.varint()
        f["claim"] = _claim(r)
        if ctx is not None:
            f["path"] = ctx["announce"].paths.get(f["announce_id"])
    elif name == "ANNOUNCE_FLOOR":
        f["route_id"] = r.varint()
        f["revision"] = r.varint()
    elif name == "ROUTE_END":
        f["route_id"] = r.varint()
    elif name in ("ANNOUNCE_OK",):
        pass
    else:
        # ROUTE, DEAD, DRAIN (solo entre relays que enrutan) y lo desconocido: en hex
        r.pos = r.end
        f["hex"] = body.hex()
        return f
    if not r.empty():
        f["trailing_hex"] = r.rest().hex()
    return f


class AnnounceState:
    """IDs implícitos del stream de anuncios: cada ANNOUNCE_START toma el siguiente Announce ID [LITE §edits], y su
    ruta puede copiar segmentos de otro anterior [LITE §Path Compression]."""

    def __init__(self):
        self.next_id = 0
        self.paths: dict[int, str] = {}

    def start(self, f: dict) -> str:
        base, keep, suffix = f["path_base"], f["path_keep"], f["claim_prefix_suffix"]
        prefix = ""
        if base and keep:
            parent = self.paths.get(self.next_id - base, "")
            prefix = "/".join(parent.split("/")[:keep])
        suffix = suffix if isinstance(suffix, str) else ""
        path = "/".join(p for p in (prefix, suffix) if p)
        self.paths[self.next_id] = path
        self.next_id += 1
        return path

    def start06(self, prefix, suffix) -> str:
        """[LITE06 §ANNOUNCE_START] la ruta es el prefijo pedido más el sufijo."""
        parts = [p for p in (prefix, suffix) if isinstance(p, str) and p]
        path = "/".join(parts)
        self.paths[self.next_id] = path
        self.next_id += 1
        return path


def _split(buf: bytearray, typed: bool, rv=read_varint):
    """Un mensaje enmarcado del principio del búfer: (tipo o None, cuerpo, bytes consumidos, cabecera, bytes del tipo).
    NeedMore si falta."""
    pos = 0
    type_id = None
    if typed:
        type_id, pos = rv(buf, pos)
    type_len = pos
    length, pos = rv(buf, pos)
    if len(buf) < pos + length:
        raise NeedMore()
    return type_id, bytes(buf[pos : pos + length]), pos + length, bytes(buf[:pos]), type_len


def _entry(name: str, type_id, body: bytes, ctx: dict | None = None, draft: int = 7, head: bytes = b"",
           type_len: int = 0) -> dict:
    """Un mensaje con sus campos, la cabecera (tipo, si lo lleva, y longitud) y el rango de bytes de cada campo."""
    spans = {"@length": [type_len, len(head)]}
    if type_len:
        spans["@type"] = [0, type_len]
    out = {"type": name, "type_id": type_id, "length": len(body), "hex": body.hex(), "head_hex": head.hex(), "spans": spans}
    try:
        out["fields"] = decode_body(name, body, ctx, draft, origin=len(head), spans=spans)
    except Malformed as e:
        out["fields"] = {"error": str(e)}
    return out


def _stream_row(name: str, stream_type: int, head: bytes) -> dict:
    """La fila del tipo de stream, con su varint como cabecera."""
    return {"type": f"STREAM {name}", "type_id": stream_type, "length": 0, "hex": "", "fields": {},
            "head_hex": head.hex(), "spans": {"@type": [0, len(head)]}}


class LiteSession:
    """Lo que un stream necesita de otros: qué pista pide cada Subscribe ID y el TRACK_INFO de cada pista.

    Los Subscribe ID son de quien se suscribe, así que se guardan con su sentido (down = del cliente al relay).
    """

    def __init__(self, version: str = "moq-lite-07"):
        self.draft = lite_draft(version) or 7
        self.rv = read_quic_varint if self.draft == 6 else read_varint
        self.bidi_streams = BIDI_STREAMS_06 if self.draft == 6 else BIDI_STREAMS
        self.uni_streams = UNI_STREAMS_06 if self.draft == 6 else UNI_STREAMS
        self.opener_messages = OPENER_MESSAGES_06 if self.draft == 6 else OPENER_MESSAGES
        self.reply_messages = REPLY_MESSAGES_06 if self.draft == 6 else REPLY_MESSAGES
        self.subscriptions: dict[tuple, dict] = {}  # (sentido, subscribe id) -> {path, name, meta}
        self.track_info: dict[tuple, dict] = {}  # (ruta, pista) -> TRACK_INFO
        self.announce = {"down": AnnounceState(), "up": AnnounceState()}

    def learn(self, direction: str, name: str, fields: dict, opener: dict | None) -> None:
        if name == "SUBSCRIBE":
            self.subscriptions[(direction, fields.get("subscribe_id"))] = {
                "path": fields.get("broadcast_path"), "name": fields.get("track_name"), "meta": fields.get("meta")}
        elif name == "TRACK_INFO" and opener:
            self.track_info[(opener.get("broadcast_path"), opener.get("track_name"))] = fields
        elif name == "TRACKS_ADD" and opener and fields.get("kind") == KINDS[0]:
            self.track_info.setdefault((opener.get("broadcast_path"), fields.get("track_name")), fields.get("info") or {})

    def subscription(self, direction: str, subscribe_id) -> dict | None:
        """La suscripción de un grupo: la hizo el otro extremo (el grupo va del publicador al suscriptor)."""
        other = "up" if direction == "down" else "down"
        return self.subscriptions.get((other, subscribe_id))

    def info(self, sub: dict | None) -> dict | None:
        if sub is None:
            return None
        return self.track_info.get((sub.get("path"), sub.get("name")))


class LiteBidi:
    """Un stream bidireccional, con sus dos mitades: la de quien lo abre empieza con el tipo de stream."""

    def __init__(self, session: LiteSession):
        self.session = session
        self.opener_dir: str | None = None
        self.stream_type: int | None = None
        self.buf = {"down": bytearray(), "up": bytearray()}
        self.count = {"down": 0, "up": 0}
        self.opener_fields: dict | None = None
        self.announce = AnnounceState()  # 06: los anuncios van por este stream
        self.fetch_bytes = 0  # 06: frames de la respuesta a un FETCH, que solo se cuentan

    def feed(self, direction: str, data: bytes) -> list[dict]:
        if self.opener_dir is None:
            self.opener_dir = direction
        buf = self.buf[direction]
        buf += data
        out = []
        while True:
            try:
                if direction == self.opener_dir and self.stream_type is None:
                    self.stream_type, n = self.session.rv(buf, 0)
                    head = bytes(buf[:n])
                    del buf[:n]
                    name = self.session.bidi_streams.get(self.stream_type, hex(self.stream_type))
                    out.append(_stream_row(name, self.stream_type, head))
                    continue
                if self.stream_type is None or not buf:
                    break
                m = self._message(direction, buf)
            except NeedMore:
                break
            if m is None:
                break
            if m == "skip":
                continue
            out.append(m)
        return out

    def _message(self, direction: str, buf: bytearray):
        opener = direction == self.opener_dir
        sess = self.session
        ctx = {"announce": self.announce, "prefix": (self.opener_fields or {}).get("prefix")}
        if opener:
            names = sess.opener_messages.get(self.stream_type)
            if names is None:
                return self._raw(buf)
            _, body, n, head, tl = _split(buf, False, sess.rv)
            name = names[0] if self.count[direction] == 0 else names[1]
            m = _entry(name, None, body, ctx, sess.draft, head, tl)
            if self.count[direction] == 0:
                self.opener_fields = m["fields"]
        else:
            if sess.draft == 6 and self.stream_type == 0x3:
                # [LITE06 §FETCH] la respuesta son frames sin cabecera: se cuentan, no se decodifican
                self.fetch_bytes += len(buf)
                del buf[:]
                return "skip"
            reply = sess.reply_messages.get(self.stream_type)
            if reply is None and self.stream_type not in sess.reply_messages:
                return self._raw(buf)
            if sess.draft == 6 and self.stream_type == 0x1 and self.count[direction] == 0:
                # [LITE06 §ANNOUNCE_OK] la primera respuesta, sin tipo; después, mensajes con tipo
                type_id = None
                _, body, n, head, tl = _split(buf, False, sess.rv)
                name = "ANNOUNCE_OK"
            elif isinstance(reply, dict):
                type_id, body, n, head, tl = _split(buf, True, sess.rv)
                name = reply.get(type_id, f"UNKNOWN 0x{type_id:x}")
            else:
                type_id = None
                _, body, n, head, tl = _split(buf, False, sess.rv)
                name = reply
            m = _entry(name, type_id, body, ctx, sess.draft, head, tl)
        del buf[:n]
        self.count[direction] += 1
        self.session.learn(direction, m["type"], m["fields"], self.opener_fields)
        # La pista a la que se refiere el mensaje, para la columna de la lista
        f = self.opener_fields or {}
        if f.get("track_name") is not None:
            m["track"] = f"{f.get('broadcast_path')}/{f.get('track_name')}"
        elif f.get("broadcast_path") is not None:
            m["track"] = f.get("broadcast_path")
        return m

    @staticmethod
    def _raw(buf: bytearray) -> dict:
        data = bytes(buf)
        del buf[:]
        return {"type": "UNKNOWN", "type_id": None, "length": len(data), "hex": data.hex(), "fields": {}}


class LiteUni:
    """Un stream unidireccional: SETUP, anuncios o un grupo con sus frames.

    Devuelve eventos como DataStreamDecoder de moqt.py: {"kind": "control", "message": ...} para mensajes, y para un
    grupo "group_header" y un "object" por frame (object_id = su posición en el grupo).
    """

    def __init__(self, session: LiteSession, direction: str):
        self.session = session
        self.direction = direction
        self.buf = bytearray()
        self.stream_type: int | None = None
        self.group: dict | None = None
        self.info: dict | None = None
        self.sub: dict | None = None
        self.frame = 0
        self.timestamp = 0
        self.ended = False
        self.keep_payload = True
        self.id_timescale = None  # compatibilidad con la captura: aquí el instante sale del Timescale

    def feed(self, data: bytes, keep_payload: bool | None = None) -> list[dict]:
        if keep_payload is not None:
            self.keep_payload = keep_payload
        self.buf += data
        out: list[dict] = []
        while True:
            try:
                ev = self._step()
            except NeedMore:
                break
            if ev is None:
                break
            out.append(ev)
        return out

    def waiting(self) -> bool:
        """Un grupo de la 07 cuyos frames no se pueden leer hasta que llegue el TRACK_INFO de su pista."""
        return self.session.draft == 7 and self.stream_type == 0x0 and self.group is not None and self.info is None

    def finish(self) -> list[dict]:
        if self.buf and not self.ended:
            if self.stream_type == 0x0 and self.group is not None and self.info is None and self.session.draft == 7:
                return [{"kind": "truncated", "reason": "sin TRACK_INFO de la pista: no se pueden leer sus frames",
                         "bytes": len(self.buf)}]
            return [{"kind": "truncated", "bytes": len(self.buf)}]
        return []

    def _control(self, name: str, type_id, body: bytes, head: bytes = b"", type_len: int = 0) -> dict:
        ctx = {"announce": self.session.announce[self.direction]}
        m = _entry(name, type_id, body, ctx, self.session.draft, head, type_len)
        return {"kind": "control", "message": m}

    def _step(self) -> dict | None:
        if self.ended or not self.buf:
            return None
        sess = self.session
        if self.stream_type is None:
            self.stream_type, n = sess.rv(self.buf, 0)
            head = bytes(self.buf[:n])
            del self.buf[:n]
            if self.stream_type != 0x0:
                name = sess.uni_streams.get(self.stream_type, hex(self.stream_type))
                return {"kind": "control", "message": _stream_row(name, self.stream_type, head)}
            return self._step()
        if self.stream_type == 0x1:
            _, body, n, head, tl = _split(self.buf, False, sess.rv)
            del self.buf[:n]
            return self._control("SETUP", None, body, head, tl)
        if self.stream_type == 0x3 and sess.draft == 7:
            type_id, body, n, head, tl = _split(self.buf, True, sess.rv)
            del self.buf[:n]
            return self._control(ANNOUNCE_MESSAGES.get(type_id, f"UNKNOWN 0x{type_id:x}"), type_id, body, head, tl)
        if self.stream_type == 0x0:
            return self._group_step()
        data = bytes(self.buf)
        del self.buf[:]
        return {"kind": "control", "message": {"type": "UNKNOWN", "type_id": None, "length": len(data),
                                               "hex": data.hex(), "fields": {}}}

    def _group_step(self) -> dict | None:
        if self.group is None:
            # [LITE §GROUP]
            _, body, n, head, tl = _split(self.buf, False, self.session.rv)
            del self.buf[:n]
            r = _reader(self.session.draft)(body)
            # En la 06, el segundo campo es la secuencia del grupo [LITE06 §GROUP]; en la 07, su inicio
            self.group = {"subscribe_id": r.varint(), "group_start": r.varint(), "frame_start": r.varint()}
            self.frame = self.group["frame_start"]
            # 07: el instante parte del inicio del grupo; 06: el primer delta es desde 0 [LITE06 §FRAME]
            self.timestamp = self.group["group_start"] if self.session.draft == 7 else 0
            self.sub = self.session.subscription(self.direction, self.group["subscribe_id"])
            track = f"{self.sub['path']}/{self.sub['name']}" if self.sub else None
            return {"kind": "group_header", "subscribe_id": self.group["subscribe_id"], "group": self.group["group_start"],
                    "frame_start": self.frame, "track": track, "path": self.sub and self.sub["path"],
                    "name": self.sub and self.sub["name"]}
        if self.info is None:
            self.info = self.session.info(self.sub)
        if self.session.draft == 6:
            return self._frame06()  # la forma del FRAME no depende del TRACK_INFO; el instante en segundos, sí
        if self.info is None:
            return None  # se espera al TRACK_INFO; se reintenta con los bytes siguientes
        return self._frame()

    def _frame06(self) -> dict | None:
        """[LITE06 §FRAME] delta de instante con signo (zigzag), tamaño y payload; el grupo acaba con el FIN."""
        buf = self.buf
        zz, pos = read_quic_varint(buf, 0)
        size, pos = read_quic_varint(buf, pos)
        if len(buf) < pos + size:
            raise NeedMore()
        payload = bytes(buf[pos : pos + size]) if self.keep_payload else None
        del buf[: pos + size]
        delta = _zigzag(zz)
        self.timestamp += delta
        timescale = (self.info or {}).get("timescale") or 0
        obj = {"kind": "object", "group": self.group["group_start"], "subgroup": None, "object_id": self.frame,
               "id_delta": None, "status": None, "payload_len": size, "payload": payload,
               "properties": {"timestamp_delta": delta}, "timestamp": self.timestamp,
               "timestamp_s": self.timestamp / timescale if timescale else None, "compressed": False}
        self.frame += 1
        return obj

    def _frame(self) -> dict | None:
        """[LITE §FRAME, §GROUP_END]"""
        buf = self.buf
        plen, pos = read_varint(buf, 0)
        if plen == 0:
            end_delta, pos = read_varint(buf, pos)
            del buf[:pos]
            self.ended = True
            return {"kind": "group_end", "group": self.group["group_start"], "end": self.timestamp + end_delta,
                    "frames": self.frame - self.group["frame_start"]}
        timescale = self.info.get("timescale") or 0
        first = self.frame == self.group["frame_start"]
        delta = None
        if timescale and not (first and self.group["frame_start"] == 0):
            delta, pos = read_varint(buf, pos)
        meta = bool(self.sub and self.sub.get("meta"))
        compressed = self.info.get("compression") not in (None, "none") and not meta
        inflated = None
        if compressed:
            inflated, pos = read_varint(buf, pos)
        size = 0 if meta else plen - 1
        if len(buf) < pos + size:
            raise NeedMore()
        payload = bytes(buf[pos : pos + size]) if self.keep_payload else None
        del buf[: pos + size]
        if delta is not None:
            self.timestamp += delta
        props = {}
        if delta is not None:
            props["timestamp_delta"] = delta
        if inflated is not None:
            props["inflated_size"] = inflated
        # El ID de un frame es su posición en el grupo: no viaja, así que no hay delta de ID
        obj = {"kind": "object", "group": self.group["group_start"], "subgroup": None, "object_id": self.frame,
               "id_delta": None, "status": None, "payload_len": plen - 1 if meta else size, "payload": payload,
               "properties": props or None,
               "timestamp": self.timestamp, "timestamp_s": self.timestamp / timescale if timescale else None,
               "compressed": compressed}
        self.frame += 1
        return obj
