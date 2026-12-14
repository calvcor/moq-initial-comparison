"""Decodificador de MoQ Transport (draft-ietf-moq-transport-18) para el inspector.

Biblioteca pura: solo la biblioteca estándar, sin red ni E/S. El tap le pasa los bytes de cada
stream tal como los copia y recibe la lista de mensajes u objetos que se han completado.

Fuentes de cada valor (se anotan junto a cada tabla):
- [D18 §x]: el texto de draft-ietf-moq-transport-18;
- [moq-dev x.rs]: rs/moq-net/src/ietf/x.rs de moq-dev en el tag moq-cli-v0.22.3;
- [TS]: drafts/draft-lcurley-moq-timestamp.md de moq-dev (ID_TIMESCALE, TIMESTAMP_TIE);
- [FLATE]: drafts/draft-lcurley-moq-flate.md de moq-dev (COMPRESSION, INFLATED_SIZE);
- [LOC]: tabla de draft-ietf-moq-loc registrada en D18 §15.8.

Reglas: lo que no se reconoce se entrega en hex, nunca se inventa un campo. Solo el draft 18 se
decodifica campo a campo; con los drafts 20 y 22 (mismo entramado) se entrega el tipo, la longitud
y el contenido en hex.
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------------------------
# Versiones
# ---------------------------------------------------------------------------------------------


def draft_number(version: str | None) -> int | None:
    """Número de draft IETF de un ALPN o nombre de versión ("moqt-18", "moq-transport-18")."""
    if not version:
        return None
    v = version.strip().lower()
    if "lite" in v or v.startswith("moql"):
        return None
    m = re.search(r"(\d+)$", v)
    return int(m.group(1)) if m else None


def _framing(draft: int | None) -> str | None:
    """Cómo va enmarcado un mensaje de control en ese draft.

    [moq-dev version.rs] varint_length(): Message Length de 16 bits en los drafts 18, 20 y 22 y
    varint desde el 23. Todos usan el varint de unos iniciales [moq-dev ../coding/varint.rs].
    Con otros drafts no sabemos ni el entramado: se entrega el contenido sin trocear.
    """
    if draft in (18, 20, 22):
        return "u16"
    if draft == 23:
        return "varint"
    return None


# ---------------------------------------------------------------------------------------------
# Lectura de bajo nivel
# ---------------------------------------------------------------------------------------------


class NeedMore(Exception):
    """Faltan bytes: el decodificador incremental espera al siguiente trozo."""


class Malformed(Exception):
    """Los bytes no siguen el formato del draft."""


def varint_len(first: int) -> int:
    """Longitud de un vi64 por su primer byte: unos iniciales [D18 §1.4.1]."""
    n = 1
    mask = 0x80
    while n < 9 and first & mask:
        n += 1
        mask >>= 1
    return n


def read_varint(buf, pos: int) -> tuple[int, int]:
    """Lee un vi64 [D18 §1.4.1]: 1 a 9 bytes, la longitud la dan los unos iniciales."""
    if pos >= len(buf):
        raise NeedMore
    first = buf[pos]
    n = varint_len(first)
    if pos + n > len(buf):
        raise NeedMore
    if n == 9:
        value = int.from_bytes(bytes(buf[pos + 1 : pos + 9]), "big")
    else:
        value = first & (0xFF >> n)
        for b in buf[pos + 1 : pos + n]:
            value = (value << 8) | b
    return value, pos + n


def encode_varint(value: int, length: int | None = None) -> bytes:
    """Codifica un vi64 [D18 §1.4.1], con la longitud mínima o la pedida (para las pruebas)."""
    if value < 0 or value >= 1 << 64:
        raise ValueError(value)
    if length is None:
        length = 9
        for n in range(1, 9):
            if value < 1 << (7 * n):
                length = n
                break
    if length == 9:
        return b"\xff" + value.to_bytes(8, "big")
    if value >= 1 << (7 * length):
        raise ValueError((value, length))
    prefix = (0xFF << (8 - (length - 1))) & 0xFF if length > 1 else 0
    raw = value.to_bytes(length, "big")
    return bytes([raw[0] | prefix]) + raw[1:]


class Reader:
    """Cursor sobre un cuerpo completo (un mensaje de control, un bloque de propiedades)."""

    def __init__(self, data: bytes, pos: int = 0, end: int | None = None, origin: int = 0):
        self.data = data
        self.pos = pos
        self.end = len(data) if end is None else end
        self.origin = origin  # dónde empiezan estos bytes dentro del mensaje entero (para los rangos de cada campo)
        self.mark = pos  # hasta dónde se ha asignado a algún campo (Fields)

    def empty(self) -> bool:
        return self.pos >= self.end

    def remaining(self) -> int:
        return self.end - self.pos

    def varint(self) -> int:
        try:
            value, pos = read_varint(self.data, self.pos)
        except NeedMore:
            raise Malformed("varint cortado") from None
        if pos > self.end:
            raise Malformed("varint cortado")
        self.pos = pos
        return value

    def u8(self) -> int:
        if self.pos >= self.end:
            raise Malformed("faltan bytes")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > self.end:
            raise Malformed(f"faltan bytes: {n} pedidos, {self.end - self.pos} disponibles")
        out = bytes(self.data[self.pos : self.pos + n])
        self.pos += n
        return out

    def bytes_(self) -> bytes:
        return self.take(self.varint())

    def rest(self) -> bytes:
        return self.take(self.remaining())


class Fields(dict):
    """Campos de un mensaje que apuntan también qué bytes ocupa cada uno, como en Wireshark: el rango de un campo son
    los bytes que el Reader ha leído desde el campo anterior. Los rangos van a `spans` por la ruta del campo
    ("request_id", "parameters.0"), en bytes del mensaje entero (cabecera incluida).

    Un campo que no lee nada (un nombre deducido del valor anterior, "*_name") toma el rango del anterior; uno
    calculado a partir de varios (la ruta completa de un anuncio, por ejemplo) se queda sin rango."""

    def __init__(self, r: "Reader", spans: dict):
        super().__init__()
        self.r = r
        self.spans = spans
        self.last: str | None = None

    def __setitem__(self, key, value):
        r = self.r
        if r.pos > r.mark:
            self.spans[str(key)] = [r.origin + r.mark, r.origin + r.pos]
            self.last = str(key)
        elif str(key).endswith("_name") and self.last is not None:
            self.spans[str(key)] = self.spans[self.last]
        r.mark = r.pos
        super().__setitem__(key, value)


SPAN = "@span"  # rango de una entrada de una lista (un parámetro, una propiedad); collect_spans lo saca a `spans`


def collect_spans(value, spans: dict, path: str = "") -> None:
    """Saca los rangos de las entradas anidadas (la clave SPAN) a `spans`, con su ruta, y los quita de los campos."""
    if isinstance(value, dict):
        span = value.pop(SPAN, None)
        if span is not None and path:
            spans[path] = span
        for k, v in value.items():
            collect_spans(v, spans, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            collect_spans(v, spans, f"{path}.{i}" if path else str(i))


def _text(raw: bytes):
    """Texto UTF-8 si lo es; si no, el hex (marcado como tal)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"hex": raw.hex()}


def _hexid(n: int) -> str:
    return hex(n)


def _grease(n: int) -> bool:
    # Valores reservados para greasing: 0x7f * N + 0x9D [D18 §14, tablas de §15].
    return n >= 0x9D and (n - 0x9D) % 0x7F == 0


# ---------------------------------------------------------------------------------------------
# Tablas del draft 18
# ---------------------------------------------------------------------------------------------

# Tipos de mensaje de control. [D18 §10, Table 5]; los mismos ID en [moq-dev *.rs, const ID].
# En el draft 22 moq-dev llama PUBLISH_SKIPPED al 0x0F [moq-dev subscribe_tracks.rs].
MESSAGE_TYPES = {
    0x2F00: "SETUP",  # [D18 §10.3]
    0x10: "GOAWAY",  # [D18 §10.4], [moq-dev goaway.rs]
    0x03: "SUBSCRIBE",  # [D18 §10.7], [moq-dev subscribe.rs]
    0x04: "SUBSCRIBE_OK",  # [D18 §10.8], [moq-dev subscribe.rs]
    0x1D: "PUBLISH",  # [D18 §10.10], [moq-dev publish.rs]
    0x1E: "PUBLISH_OK",  # [D18 Table 5]; en el texto, PUBLISH_OK es REQUEST_OK (§10.5)
    0x0B: "PUBLISH_DONE",  # [D18 §10.11], [moq-dev publish.rs]
    0x16: "FETCH",  # [D18 §10.12], [moq-dev fetch.rs]
    0x18: "FETCH_OK",  # [D18 §10.13], [moq-dev fetch.rs]
    0x0D: "TRACK_STATUS",  # [D18 §10.14], [moq-dev track.rs]
    0x06: "PUBLISH_NAMESPACE",  # [D18 §10.15], [moq-dev publish_namespace.rs]
    0x50: "SUBSCRIBE_NAMESPACE",  # [D18 §10.18], [moq-dev subscribe_namespace.rs]
    0x51: "SUBSCRIBE_TRACKS",  # [D18 §10.19], [moq-dev subscribe_tracks.rs]
    0x08: "NAMESPACE",  # [D18 §10.16], [moq-dev subscribe_namespace.rs]
    0x0E: "NAMESPACE_DONE",  # [D18 §10.17], [moq-dev subscribe_namespace.rs]
    0x0F: "PUBLISH_BLOCKED",  # [D18 §10.20], [moq-dev subscribe_tracks.rs]
    0x02: "REQUEST_UPDATE",  # [D18 §10.9], [moq-dev subscribe.rs SubscribeUpdate]
    0x07: "REQUEST_OK",  # [D18 §10.5], [moq-dev request.rs]
    0x05: "REQUEST_ERROR",  # [D18 §10.6], [moq-dev request.rs]
}

# Tipos reservados de drafts anteriores [D18 Table 5]: se nombran para que se vea qué son.
RESERVED_MESSAGE_TYPES = {
    0x01: "RESERVED (SETUP for version 00)",
    0x40: "RESERVED (CLIENT_SETUP for <= 10)",
    0x41: "RESERVED (SERVER_SETUP for <= 10)",
    0x20: "RESERVED (CLIENT_SETUP in <= 16)",
    0x21: "RESERVED (SERVER_SETUP in <= 16)",
}

# Opciones de SETUP. [D18 §10.3.1, §15.4] y extensiones de moq-dev [moq-dev parameters.rs].
SETUP_OPTIONS = {
    0x01: "PATH",  # [D18 §10.3.1.2]
    0x03: "AUTHORIZATION_TOKEN",  # [D18 §10.3.1.4]
    0x04: "MAX_AUTH_TOKEN_CACHE_SIZE",  # [D18 §10.3.1.3]
    0x05: "AUTHORITY",  # [D18 §10.3.1.1]
    0x07: "MOQT_IMPLEMENTATION",  # [D18 §10.3.1.5]
    0x40B54: "HOP_ID",  # [moq-dev cluster.rs]
    0x40B56: "RELAY_COST",  # [moq-dev cluster.rs]
    0x40B5A: "SOLICIT",  # [moq-dev solicit.rs]
    0x40B5C: "HIDDEN",  # [moq-dev hidden.rs]
    0x40B64: "ACTIVE_COUNT",  # [moq-dev active_count.rs]
    0x40B6A: "FLATE",  # [moq-dev flate.rs], [FLATE]
}
_SETUP_TEXT = {0x01, 0x05, 0x07}

# Parámetros de mensaje: nombre y codificación del valor. [D18 §10.2, §15.7]. Sin longitud: un
# parámetro desconocido no se puede saltar [D18 §10.2], así que ahí se para y el resto va en hex.
# Codificaciones: "varint", "u8", "location", "bytes" (con longitud), "namespace".
MESSAGE_PARAMETERS = {
    0x02: ("OBJECT_DELIVERY_TIMEOUT", "varint"),  # [D18 §10.2.4]
    0x03: ("AUTHORIZATION_TOKEN", "bytes"),  # [D18 §10.2.2]
    0x04: ("RENDEZVOUS_TIMEOUT", "varint"),  # [D18 §10.2.6]
    0x06: ("SUBGROUP_DELIVERY_TIMEOUT", "varint"),  # [D18 §10.2.3]
    0x08: ("EXPIRES", "varint"),  # [D18 §10.2.10]
    0x09: ("LARGEST_OBJECT", "location"),  # [D18 §10.2.11]
    0x0A: ("FILL_TIMEOUT", "varint"),  # [D18 §10.2.5]
    0x10: ("FORWARD", "u8"),  # [D18 §10.2.12]
    0x20: ("SUBSCRIBER_PRIORITY", "u8"),  # [D18 §10.2.7]
    0x21: ("SUBSCRIPTION_FILTER", "bytes"),  # [D18 §10.2.9]; en 18 con longitud [moq-dev filter.rs]
    0x22: ("GROUP_ORDER", "u8"),  # [D18 §10.2.8]
    0x32: ("NEW_GROUP_REQUEST", "varint"),  # [D18 §10.2.13]
    0x34: ("TRACK_NAMESPACE_PREFIX", "namespace"),  # [D18 §10.2.14]
    # Extensiones de moq-dev, solo si se negociaron en SETUP:
    0x40B57: ("HOP_PATH", "bytes"),  # [moq-dev cluster.rs] impar, con longitud
    0x40B58: ("ROUTE_COST", "varint"),  # [moq-dev cluster.rs]
    0x40B5E: ("HIDDEN", "varint"),  # [moq-dev hidden.rs, subscribe_namespace.rs]
    0x40B66: ("ACTIVE_COUNT", "varint"),  # [moq-dev active_count.rs, request.rs]
}

# Propiedades (Key-Value-Pairs; par = varint, impar = con longitud) [D18 §1.4.3, §2.5, §12].
# Se separan por ámbito porque el mismo número significa cosas distintas (0x06).
TRACK_PROPERTIES = {
    0x02: "OBJECT_DELIVERY_TIMEOUT",  # [D18 §12.2]
    0x04: "MAX_CACHE_DURATION",  # [D18 §12.3]
    0x06: "SUBGROUP_DELIVERY_TIMEOUT",  # [D18 §12.1]
    0x08: "TIMESCALE",  # [LOC] (D18 §15.8); moq-dev lo deja pasar opaco [moq-dev properties.rs]
    0x0B: "IMMUTABLE_PROPERTIES",  # [D18 §12.7]
    0x0E: "DEFAULT_PUBLISHER_PRIORITY",  # [D18 §12.4]
    0x22: "DEFAULT_PUBLISHER_GROUP_ORDER",  # [D18 §12.5]
    0x30: "DYNAMIC_GROUPS",  # [D18 §12.6]
    0x40B64: "ACTIVE_COUNT",  # [moq-dev active_count.rs]
    0x40B6C: "COMPRESSION",  # [FLATE], [moq-dev flate.rs]
    0x40B70: "ID_TIMESCALE",  # [TS], [moq-dev properties.rs TIMESCALE]
}
OBJECT_PROPERTIES = {
    0x06: "TIMESTAMP",  # [LOC] (D18 §15.8)
    0x08: "TIMESCALE",  # [LOC] (D18 §15.8)
    0x0A: "VIDEO_FRAME_MARKING",  # [LOC]
    0x0B: "IMMUTABLE_PROPERTIES",  # [D18 §12.7]
    0x0C: "AUDIO_LEVEL",  # [LOC]
    0x0D: "VIDEO_CONFIG",  # [LOC]
    0x10: "TIMESTAMP",  # LOC más reciente, según [moq-dev group.rs] y [TS]
    0x3C: "PRIOR_GROUP_ID_GAP",  # [D18 §12.8]
    0x3E: "PRIOR_OBJECT_ID_GAP",  # [D18 §12.9]
    0x40B6E: "INFLATED_SIZE",  # [FLATE], [moq-dev flate.rs]
    0x40B72: "TIMESTAMP_TIE",  # [TS], [moq-dev object.rs]
}
ID_TIMESCALE = 0x40B70
TIMESTAMP_TIE = 0x40B72
TIMESCALE_LOC = 0x08
COMPRESSION = 0x40B6C
INFLATED_SIZE = 0x40B6E
IMMUTABLE = 0x0B

# Códigos de REQUEST_ERROR [D18 §15.10.2].
REQUEST_ERROR_CODES = {
    0x0: "INTERNAL_ERROR",
    0x1: "UNAUTHORIZED",
    0x2: "TIMEOUT",
    0x3: "NOT_SUPPORTED",
    0x4: "MALFORMED_AUTH_TOKEN",
    0x5: "EXPIRED_AUTH_TOKEN",
    0x6: "GOING_AWAY",
    0x9: "EXCESSIVE_LOAD",
    0x10: "DOES_NOT_EXIST",
    0x11: "INVALID_RANGE",
    0x12: "MALFORMED_TRACK",
    0x19: "DUPLICATE_SUBSCRIPTION",
    0x20: "UNINTERESTED",
    0x30: "PREFIX_OVERLAP",
    0x31: "NAMESPACE_TOO_LARGE",
    0x32: "INVALID_JOINING_REQUEST_ID",
    0x33: "UNSUPPORTED_EXTENSION",
    0x34: "REDIRECT",
}
REDIRECT = 0x34

# Códigos de PUBLISH_DONE [D18 §15.10.3].
PUBLISH_DONE_CODES = {
    0x0: "INTERNAL_ERROR",
    0x1: "UNAUTHORIZED",
    0x2: "TRACK_ENDED",
    0x3: "SUBSCRIPTION_ENDED",
    0x4: "GOING_AWAY",
    0x5: "TOO_FAR_BEHIND",
    0x6: "EXPIRED",
    0x8: "UPDATE_FAILED",
    0x9: "EXCESSIVE_LOAD",
    0x12: "MALFORMED_TRACK",
}

# Códigos de cierre de sesión [D18 §15.10.1] y de reset de stream [D18 §15.10.4], para el proxy.
SESSION_ERROR_CODES = {
    0x0: "NO_ERROR",
    0x1: "INTERNAL_ERROR",
    0x2: "UNAUTHORIZED",
    0x3: "PROTOCOL_VIOLATION",
    0x4: "INVALID_REQUEST_ID",
    0x5: "DUPLICATE_TRACK_ALIAS",
    0x6: "KEY_VALUE_FORMATTING_ERROR",
    0x8: "INVALID_PATH",
    0x9: "MALFORMED_PATH",
    0x10: "GOAWAY_TIMEOUT",
    0x11: "CONTROL_MESSAGE_TIMEOUT",
    0x12: "DATA_STREAM_TIMEOUT",
    0x13: "AUTH_TOKEN_CACHE_OVERFLOW",
    0x14: "DUPLICATE_AUTH_TOKEN_ALIAS",
    0x15: "VERSION_NEGOTIATION_FAILED",
    0x16: "MALFORMED_AUTH_TOKEN",
    0x17: "UNKNOWN_AUTH_TOKEN_ALIAS",
    0x18: "EXPIRED_AUTH_TOKEN",
    0x19: "INVALID_AUTHORITY",
    0x1A: "MALFORMED_AUTHORITY",
}
STREAM_RESET_CODES = {
    0x0: "INTERNAL_ERROR",
    0x1: "CANCELLED",
    0x2: "DELIVERY_TIMEOUT",
    0x3: "SESSION_CLOSED",
    0x4: "GOING_AWAY",
    0x5: "TOO_FAR_BEHIND",
    0x6: "UNKNOWN_OBJECT_STATUS",
    0x7: "EXPIRED_AUTH_TOKEN",
    0x9: "EXCESSIVE_LOAD",
    0x12: "MALFORMED_TRACK",
}

FETCH_TYPES = {0x1: "STANDALONE", 0x2: "RELATIVE_JOINING", 0x3: "ABSOLUTE_JOINING"}  # [D18 §10.12]
FILTER_TYPES = {  # [D18 §5.1.2]
    0x1: "NEXT_GROUP_START",
    0x2: "LARGEST_OBJECT",
    0x3: "ABSOLUTE_START",
    0x4: "ABSOLUTE_RANGE",
}
GROUP_ORDERS = {0x1: "ASCENDING", 0x2: "DESCENDING"}  # [D18 §10.2.8]
TOKEN_ALIAS_TYPES = {0x0: "DELETE", 0x1: "REGISTER", 0x2: "USE_ALIAS", 0x3: "USE_VALUE"}  # [D18 §10.2.2]
OBJECT_STATUS = {0x0: "NORMAL", 0x3: "END_OF_GROUP", 0x4: "END_OF_TRACK"}  # [D18 §11.2.1.1]

# Tipos de stream unidireccional [D18 §3.4].
STREAM_FETCH_HEADER = 0x05
STREAM_SETUP = 0x2F00
STREAM_PADDING = 0x132B3E28
DATAGRAM_PADDING = 0x132B3E29
# Valores especiales de Serialization Flags en un FETCH [D18 §11.4.4]. moq-dev acepta además
# 0x20C en todos los drafts [moq-dev fetch.rs END_OF_RANGE]; no está en el 18 y no se nombra.
FETCH_END_OF_RANGE = {0x8C: "END_OF_NON_EXISTENT_RANGE", 0x10C: "END_OF_UNKNOWN_RANGE"}


def is_subgroup_type(t: int) -> bool:
    """Tipos de SUBGROUP_HEADER válidos: forma 0b0XX1XXXX sin el modo de subgrupo 0b11 [D18 §11.4.2]."""
    return t < 0x80 and bool(t & 0x10) and (t & 0x06) != 0x06


def message_name(type_id: int, draft: int | None = 18) -> str:
    """Nombre de un tipo de mensaje. Los ID son los mismos en los drafts 18, 20 y 22 en moq-dev
    (const ID de cada mensaje); para otros drafts no se nombra."""
    if draft in (18, 20, 22):
        if draft == 22 and type_id == 0x0F:
            return "PUBLISH_SKIPPED"  # [moq-dev subscribe_tracks.rs]
        if type_id in MESSAGE_TYPES:
            return MESSAGE_TYPES[type_id]
        if type_id in RESERVED_MESSAGE_TYPES:
            return RESERVED_MESSAGE_TYPES[type_id]
    return "UNKNOWN"


# ---------------------------------------------------------------------------------------------
# Estructuras comunes
# ---------------------------------------------------------------------------------------------


def _location(r: Reader) -> dict:
    """Location {Group, Object} [D18 §1.4.2]."""
    return {"group": r.varint(), "object": r.varint()}


def _namespace(r: Reader) -> list:
    """Track Namespace: número de campos y cada campo con su longitud [D18 §2.4.1]."""
    count = r.varint()
    if count > 32:
        raise Malformed(f"Track Namespace con {count} campos (máximo 32)")
    return [_text(r.bytes_()) for _ in range(count)]


def _reason(r: Reader):
    """Reason Phrase: longitud y UTF-8 [D18 §1.4.4]."""
    return _text(r.bytes_())


def decode_token(raw: bytes) -> dict:
    """Estructura Token de AUTHORIZATION TOKEN [D18 §10.2.2]. El valor del token no se muestra:
    puede ser una credencial; solo su longitud."""
    r = Reader(raw)
    out: dict = {}
    try:
        alias_type = r.varint()
        out["alias_type"] = alias_type
        out["alias_type_name"] = TOKEN_ALIAS_TYPES.get(alias_type)
        if alias_type in (0x0, 0x1, 0x2):
            out["alias"] = r.varint()
        if alias_type in (0x1, 0x3):
            out["token_type"] = r.varint()
            out["token_value_length"] = r.remaining()
            r.rest()
        if not r.empty():
            out["trailing_hex"] = r.rest().hex()
    except Malformed as e:
        out["error"] = str(e)
    return out


def decode_filter(raw: bytes) -> dict:
    """Subscription Filter del draft 18 [D18 §5.1.2]; va dentro de un valor con longitud."""
    r = Reader(raw)
    out: dict = {}
    try:
        ftype = r.varint()
        out["filter_type"] = ftype
        out["filter_type_name"] = FILTER_TYPES.get(ftype)
        if ftype in (0x3, 0x4):
            out["start"] = _location(r)
        if ftype == 0x4:
            out["end_group_delta"] = r.varint()
        if not r.empty():
            out["trailing_hex"] = r.rest().hex()
    except Malformed as e:
        out["error"] = str(e)
        out["hex"] = raw.hex()
    return out


def decode_kvps(raw: bytes, names: dict | None = None, *, scope: str = "track", nested: bool = False, origin: int | None = None) -> list:
    """Key-Value-Pairs hasta el final de `raw` [D18 §1.4.3]: tipo en delta, par = varint,
    impar = longitud y bytes. Cada propiedad: id, nombre si se conoce y su valor.

    IMMUTABLE_PROPERTIES (0x0B) se abre y se decodifica dentro [D18 §12.7]. Si el bloque está
    mal formado, lo que falte se entrega como una entrada con `error` y el resto en hex.
    """
    if names is None:
        names = TRACK_PROPERTIES if scope == "track" else OBJECT_PROPERTIES
    # Con origin (mensajes de control), cada entrada lleva su rango de bytes; las propiedades de objeto, no
    r = Reader(raw, origin=origin or 0)
    out = []
    prev = 0
    first = True
    while not r.empty():
        start = r.pos
        try:
            delta = r.varint()
            kid = delta if first else prev + delta
            if kid >= 1 << 64:
                raise Malformed("tipo de propiedad fuera de rango")
            first = False
            prev = kid
            entry: dict = {"id": kid, "id_hex": _hexid(kid), "name": names.get(kid)}
            if entry["name"] is None and _grease(kid):
                entry["name"] = "GREASE"
            if kid % 2 == 0:
                entry["value"] = r.varint()
            else:
                value = r.bytes_()
                entry["length"] = len(value)
                if kid == IMMUTABLE and not nested:
                    entry["properties"] = decode_kvps(value, names, scope=scope, nested=True,
                                                    origin=None if origin is None else origin + r.pos - len(value))
                else:
                    entry["value_hex"] = value.hex()
            if origin is not None:
                entry[SPAN] = [origin + start, origin + r.pos]
            out.append(entry)
        except Malformed as e:
            out.append({"error": str(e), "hex": bytes(raw[start:]).hex()})
            break
    return out


def find_property(props: list, kid: int):
    """Valor de una propiedad en la lista mutable o dentro de IMMUTABLE_PROPERTIES [D18 §12.7]."""
    for p in props or []:
        if p.get("id") == kid and "value" in p:
            return p["value"]
        if p.get("id") == IMMUTABLE and "properties" in p:
            v = find_property(p["properties"], kid)
            if v is not None:
                return v
    return None


def decode_setup_options(raw: bytes, origin: int = 0) -> list:
    """Opciones de SETUP: Key-Value-Pairs hasta el final del mensaje [D18 §10.3]."""
    r = Reader(raw, origin=origin)
    out = []
    prev = 0
    first = True
    while not r.empty():
        start = r.pos
        try:
            delta = r.varint()
            kid = delta if first else prev + delta
            first = False
            prev = kid
            entry: dict = {"id": kid, "id_hex": _hexid(kid), "name": SETUP_OPTIONS.get(kid)}
            if entry["name"] is None and _grease(kid):
                entry["name"] = "GREASE"
            if kid % 2 == 0:
                entry["value"] = r.varint()
            else:
                value = r.bytes_()
                entry["length"] = len(value)
                if kid in _SETUP_TEXT:
                    entry["value"] = _text(value)
                elif kid == 0x03:
                    entry["token"] = decode_token(value)
                else:
                    entry["value_hex"] = value.hex()
            entry[SPAN] = [origin + start, origin + r.pos]
            out.append(entry)
        except Malformed as e:
            out.append({"error": str(e), "hex": bytes(raw[start:]).hex()})
            break
    return out


def decode_parameters(r: Reader) -> tuple[list, bool]:
    """Parámetros de mensaje: número, y cada uno con su tipo en delta y su valor según el tipo
    [D18 §10.2]. Devuelve (lista, completo). Ante un tipo desconocido se para: no hay longitud
    con la que saltarlo, así que el resto del mensaje no se puede interpretar."""
    out = []
    count = r.varint()
    prev = 0
    for i in range(count):
        start = r.pos
        delta = r.varint()
        kid = delta if i == 0 else prev + delta
        prev = kid
        known = MESSAGE_PARAMETERS.get(kid)
        if known is None:
            out.append({"id": kid, "id_hex": _hexid(kid), "name": None, "error": "parámetro desconocido: sin longitud, no se puede saltar",
                        SPAN: [r.origin + start, r.origin + r.pos]})
            return out, False
        name, enc = known
        entry: dict = {"id": kid, "id_hex": _hexid(kid), "name": name}
        if enc == "varint":
            entry["value"] = r.varint()
        elif enc == "u8":
            entry["value"] = r.u8()
            if kid == 0x22:
                entry["value_name"] = GROUP_ORDERS.get(entry["value"])
        elif enc == "location":
            entry["value"] = _location(r)
        elif enc == "namespace":
            entry["value"] = _namespace(r)
        else:
            value = r.bytes_()
            entry["length"] = len(value)
            if kid == 0x03:
                entry["token"] = decode_token(value)
            elif kid == 0x21:
                entry["value"] = decode_filter(value)
            else:
                entry["value_hex"] = value.hex()
        entry[SPAN] = [r.origin + start, r.origin + r.pos]
        out.append(entry)
    return out, True


# ---------------------------------------------------------------------------------------------
# Mensajes de control del draft 18
# ---------------------------------------------------------------------------------------------


def _params_into(f: dict, r: Reader) -> bool:
    params, ok = decode_parameters(r)
    f["parameters"] = params
    if not ok:
        f["undecoded_hex"] = r.rest().hex()
    return ok


def _props_into(f: dict, r: Reader) -> None:
    """Track Properties: lo que queda del mensaje [D18 §2.5]."""
    origin = r.origin + r.pos
    f["track_properties"] = decode_kvps(r.rest(), TRACK_PROPERTIES, scope="track", origin=origin)


def _m_setup(r: Reader, f: dict) -> None:
    origin = r.origin + r.pos
    f["options"] = decode_setup_options(r.rest(), origin=origin)


def _m_goaway(r: Reader, f: dict) -> None:
    f["new_session_uri"] = _text(r.bytes_())
    f["timeout_ms"] = r.varint()
    if not r.empty():  # solo en el stream de control [D18 §10.4]
        f["request_id"] = r.varint()


def _m_subscribe(r: Reader, f: dict) -> None:
    f["request_id"] = r.varint()
    f["track_namespace"] = _namespace(r)
    f["track_name"] = _text(r.bytes_())
    _params_into(f, r)


def _m_subscribe_ok(r: Reader, f: dict) -> None:
    f["track_alias"] = r.varint()
    if _params_into(f, r):
        _props_into(f, r)


def _m_request_update(r: Reader, f: dict) -> None:
    f["request_id"] = r.varint()
    _params_into(f, r)


def _m_publish(r: Reader, f: dict) -> None:
    f["request_id"] = r.varint()
    f["track_namespace"] = _namespace(r)
    f["track_name"] = _text(r.bytes_())
    f["track_alias"] = r.varint()
    if _params_into(f, r):
        _props_into(f, r)


def _m_publish_done(r: Reader, f: dict) -> None:
    code = r.varint()
    f["status_code"] = code
    f["status_name"] = PUBLISH_DONE_CODES.get(code)
    f["stream_count"] = r.varint()
    f["reason"] = _reason(r)


def _m_fetch(r: Reader, f: dict) -> None:
    f["request_id"] = r.varint()
    ftype = r.varint()
    f["fetch_type"] = ftype
    f["fetch_type_name"] = FETCH_TYPES.get(ftype)
    if ftype == 0x1:
        f["track_namespace"] = _namespace(r)
        f["track_name"] = _text(r.bytes_())
        f["start"] = _location(r)
        f["end"] = _location(r)
    elif ftype in (0x2, 0x3):
        f["joining_request_id"] = r.varint()
        f["joining_start"] = r.varint()
    else:
        f["undecoded_hex"] = r.rest().hex()
        return
    _params_into(f, r)


def _m_fetch_ok(r: Reader, f: dict) -> None:
    f["end_of_track"] = r.u8()
    f["end_location"] = _location(r)
    if _params_into(f, r):
        _props_into(f, r)


def _m_namespace_request(r: Reader, f: dict) -> None:
    # PUBLISH_NAMESPACE, SUBSCRIBE_NAMESPACE, SUBSCRIBE_TRACKS [D18 §10.15, §10.18, §10.19]
    f["request_id"] = r.varint()
    f["track_namespace"] = _namespace(r)
    _params_into(f, r)


def _m_namespace_suffix(r: Reader, f: dict) -> None:
    # NAMESPACE y NAMESPACE_DONE [D18 §10.16, §10.17]. Con la extensión MoQ Cluster negociada,
    # moq-dev añade parámetros [moq-dev subscribe_namespace.rs]: quedan en `trailing_hex`.
    f["track_namespace_suffix"] = _namespace(r)


def _m_publish_blocked(r: Reader, f: dict) -> None:
    f["track_namespace_suffix"] = _namespace(r)
    f["track_name"] = _text(r.bytes_())


def _m_request_ok(r: Reader, f: dict) -> None:
    if _params_into(f, r):
        _props_into(f, r)


def _m_request_error(r: Reader, f: dict) -> None:
    code = r.varint()
    f["error_code"] = code
    f["error_name"] = REQUEST_ERROR_CODES.get(code)
    f["retry_interval"] = r.varint()
    f["reason"] = _reason(r)
    if code == REDIRECT and not r.empty():  # [D18 §10.6.1]
        f["redirect"] = {
            "connect_uri": _text(r.bytes_()),
            "track_namespace": _namespace(r),
            "track_name": _text(r.bytes_()),
        }


_DECODERS_18 = {
    0x2F00: _m_setup,
    0x10: _m_goaway,
    0x03: _m_subscribe,
    0x04: _m_subscribe_ok,
    0x02: _m_request_update,
    0x1D: _m_publish,
    0x1E: _m_request_ok,  # PUBLISH_OK tiene el formato de REQUEST_OK [D18 §10.5]
    0x0B: _m_publish_done,
    0x16: _m_fetch,
    0x18: _m_fetch_ok,
    0x0D: _m_subscribe,  # TRACK_STATUS tiene el formato de SUBSCRIBE [D18 §10.14]
    0x06: _m_namespace_request,
    0x50: _m_namespace_request,
    0x51: _m_namespace_request,
    0x08: _m_namespace_suffix,
    0x0E: _m_namespace_suffix,
    0x0F: _m_publish_blocked,
    0x07: _m_request_ok,
    0x05: _m_request_error,
}


def decode_message_18(type_id: int, payload: bytes, origin: int = 0, spans: dict | None = None) -> tuple[dict, str | None]:
    """Campos de un mensaje del draft 18. Devuelve (campos, error). Con error, los campos son los
    que se llegaron a leer, todos reales; el resto queda en `undecoded_hex`. Con `spans`, apunta ahí el rango de
    bytes de cada campo (Fields), contando desde `origin`, donde empieza el cuerpo dentro del mensaje."""
    fn = _DECODERS_18.get(type_id)
    if fn is None:
        return {}, None
    r = Reader(payload, origin=origin)
    spans = {} if spans is None else spans
    f = Fields(r, spans)
    err = None
    try:
        fn(r, f)
    except Malformed as e:
        # Desde el último campo completo: lo que se leyó a medias tampoco se pudo interpretar
        start = r.mark
        r.pos = r.end
        f["undecoded_hex"] = bytes(payload[start:]).hex()
        err = str(e)
    if err is None and not r.empty():
        f["trailing_hex"] = r.rest().hex()
    out = dict(f)
    collect_spans(out, spans)
    return out, err


class ControlDecoder:
    """Mensajes de un stream de control (el unidireccional que empieza por SETUP) o de un stream
    bidireccional de petición, en un sentido. Incremental: guarda lo que llegue a medias.

    Cada mensaje: {"type", "type_id", "length", "fields", "hex"} (`hex` es el payload), más
    `error` si el payload no se pudo leer entero.
    """

    def __init__(self, version: str):
        self.version = version
        self.draft = draft_number(version)
        self.framing = _framing(self.draft)
        self.buf = bytearray()
        self.offset = 0  # bytes ya consumidos del stream

    def feed(self, data: bytes) -> list[dict]:
        if self.framing is None:
            # Sin entramado conocido: el trozo tal cual, sin trocearlo en mensajes.
            if not data:
                return []
            msg = {"type": "UNKNOWN", "type_id": None, "length": len(data), "fields": {}, "hex": bytes(data).hex(), "offset": self.offset}
            self.offset += len(data)
            return [msg]
        self.buf += data
        out = []
        while True:
            msg = self._next()
            if msg is None:
                break
            out.append(msg)
        return out

    def pending(self) -> int:
        """Bytes recibidos que aún no forman un mensaje completo."""
        return len(self.buf)

    def _next(self) -> dict | None:
        buf = self.buf
        try:
            type_id, pos = read_varint(buf, 0)
            self._type_len = pos
            if self.framing == "u16":
                if pos + 2 > len(buf):
                    return None
                length = (buf[pos] << 8) | buf[pos + 1]
                pos += 2
            else:
                length, pos = read_varint(buf, pos)
        except NeedMore:
            return None
        if pos + length > len(buf):
            return None
        payload = bytes(buf[pos : pos + length])
        self._head = bytes(buf[:pos])
        consumed = pos + length
        del buf[:consumed]
        msg: dict = {
            "type": message_name(type_id, self.draft),
            "type_id": type_id,
            "length": length,
            "fields": {},
            "hex": payload.hex(),
            "offset": self.offset,
            "head_hex": self._head.hex(),
            "spans": {"@type": [0, self._type_len], "@length": [self._type_len, len(self._head)]},
        }
        self.offset += consumed
        if self.draft == 18:
            fields, err = decode_message_18(type_id, payload, origin=len(self._head), spans=msg["spans"])
            msg["fields"] = fields
            if err:
                msg["error"] = err
        return msg


# ---------------------------------------------------------------------------------------------
# Streams de datos y datagramas del draft 18
# ---------------------------------------------------------------------------------------------


def _object_status(status: int | None) -> str | None:
    if status is None:
        return None
    return OBJECT_STATUS.get(status)


def _timing(obj: dict, id_timescale: int | None) -> None:
    """Marca de tiempo del objeto si la pista declara ID_TIMESCALE [TS]:
    timestamp = Group ID + Object ID - TIMESTAMP_TIE (0 si no viene)."""
    if not id_timescale or obj.get("group") is None or obj.get("object_id") is None:
        return
    tie = find_property(obj.get("properties"), TIMESTAMP_TIE) or 0
    ticks = obj["group"] + obj["object_id"] - tie
    obj["timestamp_ticks"] = ticks
    obj["timestamp_s"] = ticks / id_timescale


class DataStreamDecoder:
    """Un stream unidireccional: cabecera de subgrupo o de fetch y sus objetos.

    Eventos:
    - {"kind": "subgroup_header", "type_id", "track_alias", "group", "subgroup", "subgroup_mode",
      "priority", "has_properties", "end_of_group", "first_object", ...};
    - {"kind": "fetch_header", "type_id", "request_id"};
    - {"kind": "object", "group", "subgroup", "object_id", "id_delta", "properties", "status",
      "payload_len", "payload", "offset"}; `payload` es None salvo con keep_payload;
    - {"kind": "end_of_range", ...} en un fetch;
    - {"kind": "control_stream"} y luego {"kind": "control", "message": {...}} si el stream es
      el de control (empieza por SETUP, 0x2F00 [D18 §3.4]);
    - {"kind": "padding", "bytes": n} [D18 §11.5.1];
    - {"kind": "unknown_stream", "type_id", "hex"} y {"kind": "raw", "length", "hex"} con un tipo
      desconocido o un draft que no es el 18.

    `id_timescale` (de SUBSCRIBE_OK/PUBLISH, ID_TIMESCALE) añade la marca de tiempo de cada
    objeto; `group_order` (de FETCH, GROUP_ORDER; 1 por defecto [D18 §10.2.8]) hace falta para
    reconstruir el grupo en un fetch descendente.
    """

    RAW_HEX_LIMIT = 256

    def __init__(self, version: str, keep_payload: bool = False, id_timescale: int | None = None, group_order: int = 1):
        self.version = version
        self.draft = draft_number(version)
        self.keep_payload = keep_payload
        self.id_timescale = id_timescale
        self.group_order = group_order
        self.buf = bytearray()
        self.offset = 0  # posición en el stream de buf[0]
        self.kind: str | None = None  # "subgroup", "fetch", "control", "padding", "raw"
        self.header: dict | None = None
        self.control: ControlDecoder | None = None
        # Estado de objetos
        self.prior_object: int | None = None
        self.prior_group: int | None = None
        self.prior_subgroup: int | None = None
        self.prior_priority: int | None = None
        self.count = 0
        self.pending: dict | None = None  # objeto con el payload a medio llegar
        self.pending_left = 0
        self.pending_chunks: list | None = None

    # -- interfaz ---------------------------------------------------------------------------

    def feed(self, data: bytes, keep_payload: bool | None = None) -> list[dict]:
        if keep_payload is not None:
            self.keep_payload = keep_payload
        out: list[dict] = []
        if not data:
            return out
        if self.kind == "control":
            for m in self.control.feed(data):
                out.append({"kind": "control", "message": m})
            return out
        if self.kind == "padding":
            self.offset += len(data)
            return [{"kind": "padding", "bytes": len(data)}]
        if self.kind == "raw":
            return [self._raw(data)]
        # Payload a medio llegar: se consume sin copiarlo al búfer.
        data = memoryview(data)
        if self.pending is not None:
            take = min(self.pending_left, len(data))
            self._payload_bytes(data[:take])
            data = data[take:]
            if self.pending_left == 0:
                out.append(self._finish_pending())
            if not len(data):
                return out
        self.buf += data
        while True:
            ev = self._step()
            if ev is None:
                break
            if isinstance(ev, list):
                out.extend(ev)
            else:
                out.append(ev)
            if self.kind in ("control", "raw", "padding") or self.pending is not None:
                break
        return out

    def finish(self) -> list[dict]:
        """El stream ha terminado (FIN): avisa si quedó algo a medias."""
        if self.pending is not None or self.buf:
            ev = {"kind": "truncated", "offset": self.offset, "buffered": len(self.buf)}
            if self.pending is not None:
                ev["object_id"] = self.pending.get("object_id")
                ev["missing_payload"] = self.pending_left
            if self.buf:
                ev["hex"] = bytes(self.buf[: self.RAW_HEX_LIMIT]).hex()
            return [ev]
        return []

    # -- internos ---------------------------------------------------------------------------

    def _raw(self, data) -> dict:
        ev = {"kind": "raw", "offset": self.offset, "length": len(data), "hex": bytes(data[: self.RAW_HEX_LIMIT]).hex()}
        self.offset += len(data)
        return ev

    def _consume(self, n: int) -> None:
        del self.buf[:n]
        self.offset += n

    def _step(self):
        if self.kind is None:
            return self._header()
        if self.kind == "subgroup":
            return self._subgroup_object()
        if self.kind == "fetch":
            return self._fetch_object()
        return None

    def _header(self):
        buf = self.buf
        try:
            stype, pos = read_varint(buf, 0)
        except NeedMore:
            return None
        if self.draft != 18:
            # Otros drafts: el tipo y los bytes, sin interpretarlos.
            self.kind = "raw"
            data = bytes(buf)
            self.buf = bytearray()
            return [{"kind": "unknown_stream", "type_id": stype, "draft": self.draft}, self._raw(data)]
        if stype == STREAM_SETUP:
            # El stream de control: el tipo de stream es el propio tipo del mensaje SETUP.
            self.kind = "control"
            self.control = ControlDecoder(self.version)
            data = bytes(buf)
            self.buf = bytearray()
            evs = [{"kind": "control_stream", "type_id": stype}]
            evs += [{"kind": "control", "message": m} for m in self.control.feed(data)]
            return evs
        if stype == STREAM_PADDING:
            self.kind = "padding"
            n = len(buf) - pos
            self._consume(len(buf))
            evs = [{"kind": "padding_stream", "type_id": stype}]
            if n:
                evs.append({"kind": "padding", "bytes": n})
            return evs
        if stype == STREAM_FETCH_HEADER:
            try:
                request_id, pos = read_varint(buf, pos)
            except NeedMore:
                return None
            self.kind = "fetch"
            self.header = {"kind": "fetch_header", "type_id": stype, "request_id": request_id}
            self._consume(pos)
            return dict(self.header)
        if is_subgroup_type(stype):
            # SUBGROUP_HEADER [D18 §11.4.2], banderas como en [moq-dev group.rs GroupFlags].
            try:
                alias, pos = read_varint(buf, pos)
                group, pos = read_varint(buf, pos)
                mode = (stype & 0x06) >> 1
                subgroup = None
                if mode == 0b10:
                    subgroup, pos = read_varint(buf, pos)
                elif mode == 0b00:
                    subgroup = 0
                has_priority = not (stype & 0x20)
                priority = None
                if has_priority:
                    if pos >= len(buf):
                        return None
                    priority = buf[pos]
                    pos += 1
            except NeedMore:
                return None
            self.kind = "subgroup"
            self.header = {
                "kind": "subgroup_header",
                "type_id": stype,
                "type_hex": _hexid(stype),
                "track_alias": alias,
                "group": group,
                # None con el modo 0b01: el subgrupo es el Object ID del primer objeto.
                "subgroup": subgroup,
                "subgroup_mode": {0: "ZERO", 1: "FIRST_OBJECT_ID", 2: "EXPLICIT"}[mode],
                "priority": priority,  # None: hereda la del mensaje que abrió la suscripción
                "has_properties": bool(stype & 0x01),
                "end_of_group": bool(stype & 0x08),
                "first_object": bool(stype & 0x40),
            }
            self._consume(pos)
            return dict(self.header)
        # Tipo desconocido [D18 §3.4]: el resto, en hex.
        self.kind = "raw"
        data = bytes(buf)
        self.buf = bytearray()
        return [{"kind": "unknown_stream", "type_id": stype, "draft": self.draft}, self._raw(data)]

    def _props(self, buf, pos: int):
        """Object Properties: longitud y Key-Value-Pairs [D18 §11.2.1.2]."""
        plen, pos = read_varint(buf, pos)
        if pos + plen > len(buf):
            raise NeedMore
        raw = bytes(buf[pos : pos + plen])
        return decode_kvps(raw, OBJECT_PROPERTIES, scope="object"), pos + plen

    def _subgroup_object(self):
        """Campos de objeto de subgrupo [D18 §11.4.2, Figure 25]. El Object ID va como delta:
        el primero es el propio ID y cada siguiente es anterior + delta + 1 [D18 §11.4.2],
        [moq-dev subscriber.rs next_object_id]. Con IDs 0, 1500, 3000 los deltas son 0, 1499, 1499."""
        buf = self.buf
        h = self.header
        try:
            delta, pos = read_varint(buf, 0)
            props = None
            if h["has_properties"]:
                props, pos = self._props(buf, pos)
            plen, pos = read_varint(buf, pos)
            status = None
            if plen == 0:
                status, pos = read_varint(buf, pos)
        except NeedMore:
            return None
        if self.prior_object is None:
            object_id = delta
        else:
            object_id = self.prior_object + delta + 1
        subgroup = h["subgroup"]
        if subgroup is None:
            subgroup = object_id if self.prior_object is None else self.prior_subgroup
        self.prior_subgroup = subgroup
        self.prior_object = object_id
        obj = {
            "kind": "object",
            "offset": self.offset,
            "index": self.count,
            "track_alias": h["track_alias"],
            "group": h["group"],
            "subgroup": subgroup,
            "object_id": object_id,
            "id_delta": delta,
            "priority": h["priority"],
            "properties": props if props is not None else [],
            # Sin campo de estado en la red, el estado es Normal implícito [D18 §11.2.1.1].
            "status": status if status is not None else 0,
            "status_name": _object_status(status if status is not None else 0),
            "status_on_wire": status is not None,
            "payload_len": plen,
            "payload": None,
        }
        self.count += 1
        _timing(obj, self.id_timescale)
        self._consume(pos)
        return self._start_payload(obj, plen)

    def _fetch_object(self):
        """Objeto de un stream de FETCH [D18 §11.4.4, Figure 27; flags en §11.4.4.1]."""
        buf = self.buf
        try:
            flags, pos = read_varint(buf, 0)
            if flags >= 0x80:
                group, pos = read_varint(buf, pos)
                obj_id, pos = read_varint(buf, pos)
                ev = {
                    "kind": "end_of_range",
                    "offset": self.offset,
                    "flags": flags,
                    "flags_hex": _hexid(flags),
                    "name": FETCH_END_OF_RANGE.get(flags),
                    "group": group,
                    "object_id": obj_id,
                }
                self._consume(pos)
                # Tras un End of Range, el anterior es esa posición [D18 §11.4.4.2].
                self.prior_group = group
                self.prior_object = obj_id
                return ev
            group_delta = None
            if flags & 0x08:
                group_delta, pos = read_varint(buf, pos)
            datagram = bool(flags & 0x40)
            sub_mode = flags & 0x03
            sub_wire = None
            if not datagram and sub_mode == 0x03:
                sub_wire, pos = read_varint(buf, pos)
            obj_delta = None
            if flags & 0x04:
                obj_delta, pos = read_varint(buf, pos)
            priority = None
            if flags & 0x10:
                if pos >= len(buf):
                    raise NeedMore
                priority = buf[pos]
                pos += 1
            props = None
            if flags & 0x20:
                props, pos = self._props(buf, pos)
            plen, pos = read_varint(buf, pos)
        except NeedMore:
            return None
        errors = []
        # Grupo: el primero lo trae absoluto; después, anterior ± (delta + 1) según el orden.
        if group_delta is None:
            group = self.prior_group
            if group is None:
                errors.append("el primer objeto no trae Group ID")
        elif self.prior_group is None:
            group = group_delta
        elif self.group_order == 2:
            group = self.prior_group - (group_delta + 1)
        else:
            group = self.prior_group + group_delta + 1
        # Object ID: con Group ID en la red, el delta es el ID; sin él, anterior + delta;
        # sin delta, anterior + 1 [D18 §11.4.4.1]; [moq-dev subscriber.rs, sesgo 0 en el 18].
        if group_delta is not None and obj_delta is not None:
            object_id = obj_delta
        elif self.prior_object is None:
            object_id = obj_delta
            if object_id is None:
                errors.append("el primer objeto no trae Object ID")
        elif obj_delta is not None:
            object_id = self.prior_object + obj_delta
        else:
            object_id = self.prior_object + 1
        if datagram:
            subgroup = None
        elif sub_mode == 0x00:
            subgroup = 0
        elif sub_mode == 0x01:
            subgroup = self.prior_subgroup
        elif sub_mode == 0x02:
            subgroup = None if self.prior_subgroup is None else self.prior_subgroup + 1
        else:
            subgroup = sub_wire
        if priority is None:
            priority = self.prior_priority
        self.prior_group = group
        self.prior_object = object_id
        if not datagram:
            self.prior_subgroup = subgroup
        self.prior_priority = priority
        obj = {
            "kind": "object",
            "offset": self.offset,
            "index": self.count,
            "request_id": self.header["request_id"],
            "flags": flags,
            "group": group,
            "group_delta": group_delta,
            "subgroup": subgroup,
            "datagram": datagram,
            "object_id": object_id,
            "id_delta": obj_delta,
            "priority": priority,
            "properties": props if props is not None else [],
            # En un FETCH no viaja el estado [D18 §11.2.1.1].
            "status": None,
            "status_name": None,
            "status_on_wire": False,
            "payload_len": plen,
            "payload": None,
        }
        if errors:
            obj["error"] = "; ".join(errors)
        self.count += 1
        _timing(obj, self.id_timescale)
        self._consume(pos)
        return self._start_payload(obj, plen)

    def _start_payload(self, obj: dict, plen: int):
        self.pending = obj
        self.pending_left = plen
        self.pending_chunks = [] if self.keep_payload else None
        take = min(plen, len(self.buf))
        if take:
            self._payload_bytes(self.buf[:take])
            del self.buf[:take]
        if self.pending_left == 0:
            return self._finish_pending()
        return []  # el objeto sale cuando llegue todo su payload

    def _payload_bytes(self, chunk) -> None:
        if self.pending_chunks is not None:
            self.pending_chunks.append(bytes(chunk))
        self.pending_left -= len(chunk)
        self.offset += len(chunk)

    def _finish_pending(self) -> dict:
        obj = self.pending
        if self.pending_chunks is not None:
            obj["payload"] = b"".join(self.pending_chunks)
        self.pending = None
        self.pending_chunks = None
        return obj


def decode_datagram(data: bytes, version: str, keep_payload: bool = False, id_timescale: int | None = None) -> dict:
    """Un datagrama OBJECT_DATAGRAM [D18 §11.3.1] o de relleno [D18 §11.5.2]."""
    draft = draft_number(version)
    try:
        dtype, pos = read_varint(data, 0)
    except NeedMore:
        return {"kind": "datagram", "error": "vacío", "hex": bytes(data).hex()}
    if draft != 18:
        return {"kind": "datagram", "type_id": dtype, "length": len(data), "hex": bytes(data[:256]).hex()}
    if dtype == DATAGRAM_PADDING:
        return {"kind": "padding_datagram", "length": len(data)}
    valid = (dtype <= 0x0F or 0x20 <= dtype <= 0x2F) and not ((dtype & 0x20) and (dtype & 0x02))
    if not valid:
        return {"kind": "datagram", "type_id": dtype, "error": "tipo de datagrama no válido en el draft 18", "hex": bytes(data[:256]).hex()}
    r = Reader(data, pos)
    out: dict = {"kind": "datagram", "type_id": dtype, "type_hex": _hexid(dtype)}
    try:
        out["track_alias"] = r.varint()
        out["group"] = r.varint()
        out["object_id"] = 0 if dtype & 0x04 else r.varint()
        out["priority"] = None if dtype & 0x08 else r.u8()
        props = []
        if dtype & 0x01:
            props = decode_kvps(r.bytes_(), OBJECT_PROPERTIES, scope="object")
        out["properties"] = props
        out["end_of_group"] = bool(dtype & 0x02)
        if dtype & 0x20:
            status = r.varint()
            out["status"] = status
            out["status_name"] = _object_status(status)
            out["payload_len"] = 0
            out["payload"] = None
        else:
            out["status"] = 0
            out["status_name"] = "NORMAL"
            payload = r.rest()
            out["payload_len"] = len(payload)
            out["payload"] = payload if keep_payload else None
    except Malformed as e:
        out["error"] = str(e)
        out["hex"] = bytes(data[:256]).hex()
    _timing(out, id_timescale)
    return out


__all__ = [
    "ControlDecoder",
    "DataStreamDecoder",
    "decode_datagram",
    "decode_kvps",
    "decode_message_18",
    "draft_number",
    "encode_varint",
    "find_property",
    "read_varint",
    "message_name",
    "ID_TIMESCALE",
    "TIMESTAMP_TIE",
    "TIMESCALE_LOC",
    "COMPRESSION",
    "INFLATED_SIZE",
]
