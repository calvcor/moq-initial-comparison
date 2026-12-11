"""Contenido de los objetos de MoQ: fragmentos CMAF (ISO BMFF) y catálogos.

Biblioteca pura, solo con la biblioteca estándar.

Fuentes:
- ISO/IEC 14496-12 (ISO BMFF): cajas y campos de moov/moof;
- catálogo de hang (moq-dev 0.22): `catalog.json`, pista comprimida con DEFLATE de transporte
  (rs/hang/src/catalog/root.rs, `with_compression(Deflate)`) según draft-lcurley-moq-flate: cada
  subgrupo es un flujo DEFLATE crudo con sync flush por objeto y sin el `00 00 ff ff` final; el
  primer objeto de cada grupo es una instantánea JSON y los siguientes, parches JSON Merge Patch
  (RFC 7396) (rs/moq-json, modo snapshot);
- catálogo MSF: JSON sin comprimir.
"""

from __future__ import annotations

import json
import struct
import zlib

# ---------------------------------------------------------------------------------------------
# CMAF / ISO BMFF
# ---------------------------------------------------------------------------------------------

# Cajas que solo contienen otras cajas (ISO/IEC 14496-12).
CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"mvex", b"moof", b"traf", b"edts", b"dinf", b"udta", b"mfra"}
MAX_SAMPLES = 2000  # muestras listadas por trun; el resto solo cuenta


def sample_flags(flags: int) -> dict:
    """sample_flags de ISO BMFF §8.8.3.1. Es keyframe si no lleva sample_is_non_sync_sample."""
    return {
        "is_leading": (flags >> 26) & 0x3,
        "depends_on": (flags >> 24) & 0x3,
        "is_depended_on": (flags >> 22) & 0x3,
        "has_redundancy": (flags >> 20) & 0x3,
        "padding": (flags >> 17) & 0x7,
        "non_sync": bool(flags & 0x10000),
        "degradation_priority": flags & 0xFFFF,
        "keyframe": not (flags & 0x10000),
    }


def _fourcc(b: bytes) -> str:
    try:
        return b.decode("ascii")
    except UnicodeDecodeError:
        return b.hex()


class _Ctx:
    """Valores por defecto que hacen falta al bajar del moov al trun."""

    def __init__(self, trex: dict | None = None):
        self.trex = dict(trex or {})  # track_id -> trex
        self.tfhd: dict | None = None
        self.timescales: dict = {}  # track_id -> timescale de mdhd
        self.track_id: int | None = None


def _full(data: bytes, p: int) -> tuple[int, int, int]:
    v = data[p]
    f = int.from_bytes(data[p + 1 : p + 4], "big")
    return v, f, p + 4


def _parse_fields(btype: bytes, data: bytes, s: int, e: int, ctx: _Ctx) -> dict:
    f: dict = {}
    if btype in (b"ftyp", b"styp"):
        f["major_brand"] = _fourcc(data[s : s + 4])
        f["minor_version"] = struct.unpack(">I", data[s + 4 : s + 8])[0]
        f["compatible_brands"] = [_fourcc(data[i : i + 4]) for i in range(s + 8, e - 3, 4)]
    elif btype == b"mvhd":
        v, _, p = _full(data, s)
        if v == 1:
            f["timescale"], f["duration"] = struct.unpack(">IQ", data[p + 16 : p + 28])
        else:
            f["timescale"], f["duration"] = struct.unpack(">II", data[p + 8 : p + 16])
    elif btype == b"tkhd":
        v, fl, p = _full(data, s)
        f["flags"] = fl
        f["track_id"] = struct.unpack(">I", data[p + (16 if v == 1 else 8) : p + (20 if v == 1 else 12)])[0]
        ctx.track_id = f["track_id"]
        wh = data[e - 8 : e]
        f["width"] = struct.unpack(">I", wh[:4])[0] / 65536
        f["height"] = struct.unpack(">I", wh[4:])[0] / 65536
    elif btype == b"mdhd":
        v, _, p = _full(data, s)
        if v == 1:
            f["timescale"], f["duration"] = struct.unpack(">IQ", data[p + 16 : p + 28])
            lang = struct.unpack(">H", data[p + 28 : p + 30])[0]
        else:
            f["timescale"], f["duration"] = struct.unpack(">II", data[p + 8 : p + 16])
            lang = struct.unpack(">H", data[p + 16 : p + 18])[0]
        f["language"] = "".join(chr(((lang >> sh) & 0x1F) + 0x60) for sh in (10, 5, 0))
        if ctx.track_id is not None:
            ctx.timescales[ctx.track_id] = f["timescale"]
    elif btype == b"hdlr":
        _, _, p = _full(data, s)
        f["handler_type"] = _fourcc(data[p + 4 : p + 8])
    elif btype == b"stsd":
        _, _, p = _full(data, s)
        count = struct.unpack(">I", data[p : p + 4])[0]
        f["entry_count"] = count
        entries = []
        q = p + 4
        for _ in range(count):
            if q + 8 > e:
                break
            size = struct.unpack(">I", data[q : q + 4])[0]
            fmt = data[q + 4 : q + 8]
            entry = {"format": _fourcc(fmt), "size": size}
            # VisualSampleEntry: ancho y alto tras 24 bytes de SampleEntry y reservados.
            if fmt in (b"avc1", b"avc3", b"hvc1", b"hev1", b"av01", b"vp09") and q + 36 <= e:
                entry["width"], entry["height"] = struct.unpack(">HH", data[q + 32 : q + 36])
            elif fmt in (b"mp4a", b"Opus", b"opus", b"fLaC", b"ac-3", b"ec-3") and q + 36 <= e:
                entry["channel_count"], entry["sample_size"] = struct.unpack(">HH", data[q + 24 : q + 28])
                entry["sample_rate"] = struct.unpack(">I", data[q + 32 : q + 36])[0] >> 16
            entries.append(entry)
            if size < 8:
                break
            q += size
        f["entries"] = entries
    elif btype == b"mehd":
        v, _, p = _full(data, s)
        f["fragment_duration"] = struct.unpack(">Q" if v == 1 else ">I", data[p : p + (8 if v == 1 else 4)])[0]
    elif btype == b"trex":
        _, _, p = _full(data, s)
        tid, sdi, dur, size, flags = struct.unpack(">IIIII", data[p : p + 20])
        f.update(
            track_id=tid,
            default_sample_description_index=sdi,
            default_sample_duration=dur,
            default_sample_size=size,
            default_sample_flags=flags,
            default_sample_flags_decoded=sample_flags(flags),
        )
        ctx.trex[tid] = f
    elif btype == b"mfhd":
        _, _, p = _full(data, s)
        f["sequence_number"] = struct.unpack(">I", data[p : p + 4])[0]
    elif btype == b"tfhd":
        _, fl, p = _full(data, s)
        f["flags"] = fl
        f["track_id"] = struct.unpack(">I", data[p : p + 4])[0]
        p += 4
        if fl & 0x000001:
            f["base_data_offset"] = struct.unpack(">Q", data[p : p + 8])[0]
            p += 8
        if fl & 0x000002:
            f["sample_description_index"] = struct.unpack(">I", data[p : p + 4])[0]
            p += 4
        if fl & 0x000008:
            f["default_sample_duration"] = struct.unpack(">I", data[p : p + 4])[0]
            p += 4
        if fl & 0x000010:
            f["default_sample_size"] = struct.unpack(">I", data[p : p + 4])[0]
            p += 4
        if fl & 0x000020:
            f["default_sample_flags"] = struct.unpack(">I", data[p : p + 4])[0]
            f["default_sample_flags_decoded"] = sample_flags(f["default_sample_flags"])
            p += 4
        f["duration_is_empty"] = bool(fl & 0x010000)
        f["default_base_is_moof"] = bool(fl & 0x020000)
        ctx.tfhd = f
    elif btype == b"tfdt":
        v, _, p = _full(data, s)
        f["version"] = v
        f["base_media_decode_time"] = struct.unpack(">Q" if v == 1 else ">I", data[p : p + (8 if v == 1 else 4)])[0]
        tid = (ctx.tfhd or {}).get("track_id")
        ts = ctx.timescales.get(tid)
        if ts:
            f["base_media_decode_time_s"] = f["base_media_decode_time"] / ts
    elif btype == b"trun":
        f.update(_trun(data, s, e, ctx))
    elif btype == b"sidx":
        v, _, p = _full(data, s)
        f["reference_id"], f["timescale"] = struct.unpack(">II", data[p : p + 8])
        p += 8
        if v == 0:
            f["earliest_presentation_time"], f["first_offset"] = struct.unpack(">II", data[p : p + 8])
        else:
            f["earliest_presentation_time"], f["first_offset"] = struct.unpack(">QQ", data[p : p + 16])
    elif btype == b"prft":
        v, fl, p = _full(data, s)
        f["reference_track_id"] = struct.unpack(">I", data[p : p + 4])[0]
        f["ntp_timestamp"] = struct.unpack(">Q", data[p + 4 : p + 12])[0]
        f["media_time"] = struct.unpack(">Q" if v == 1 else ">I", data[p + 12 : p + (20 if v == 1 else 16)])[0]
    return f


def _trun(data: bytes, s: int, e: int, ctx: _Ctx) -> dict:
    """trun con duración, tamaño, flags y CTO por muestra (ISO BMFF §8.8.8). La duración y los
    flags que no vienen en el trun salen de tfhd y, si no, de trex (`*_source` dice de dónde)."""
    v, fl, p = _full(data, s)
    f: dict = {"version": v, "flags": fl}
    count = struct.unpack(">I", data[p : p + 4])[0]
    p += 4
    f["sample_count"] = count
    if fl & 0x000001:
        f["data_offset"] = struct.unpack(">i", data[p : p + 4])[0]
        p += 4
    first_flags = None
    if fl & 0x000004:
        first_flags = struct.unpack(">I", data[p : p + 4])[0]
        f["first_sample_flags"] = first_flags
        p += 4
    tfhd = ctx.tfhd or {}
    trex = ctx.trex.get(tfhd.get("track_id"), {})

    def default(key):
        if key in tfhd:
            return tfhd[key], "tfhd"
        if key in trex:
            return trex[key], "trex"
        return None, None

    d_dur, d_dur_src = default("default_sample_duration")
    d_size, _ = default("default_sample_size")
    d_flags, d_flags_src = default("default_sample_flags")
    samples = []
    total = 0
    keyframes = 0
    unknown_duration = False
    for i in range(count):
        smp: dict = {}
        if fl & 0x000100:
            smp["duration"] = struct.unpack(">I", data[p : p + 4])[0]
            p += 4
        elif d_dur is not None:
            smp["duration"] = d_dur
            smp["duration_source"] = d_dur_src
        if fl & 0x000200:
            smp["size"] = struct.unpack(">I", data[p : p + 4])[0]
            p += 4
        elif d_size is not None:
            smp["size"] = d_size
        if fl & 0x000400:
            sflags = struct.unpack(">I", data[p : p + 4])[0]
            p += 4
            src = "trun"
        elif i == 0 and first_flags is not None:
            sflags, src = first_flags, "first_sample_flags"
        else:
            sflags, src = d_flags, d_flags_src
        if sflags is not None:
            smp["flags"] = sflags
            smp["flags_source"] = src
            smp["keyframe"] = sample_flags(sflags)["keyframe"]
            keyframes += smp["keyframe"]
        if fl & 0x000800:
            raw = data[p : p + 4]
            smp["composition_time_offset"] = struct.unpack(">i" if v == 1 else ">I", raw)[0]
            p += 4
        if "duration" in smp:
            total += smp["duration"]
        else:
            unknown_duration = True
        if i < MAX_SAMPLES:
            samples.append(smp)
    f["samples"] = samples
    if count > MAX_SAMPLES:
        f["samples_truncated"] = count - MAX_SAMPLES
    f["total_duration"] = None if unknown_duration else total
    f["keyframes"] = keyframes
    return f


def _boxes(data: bytes, s: int, e: int, ctx: _Ctx, depth: int = 0) -> list:
    out = []
    p = s
    while p + 8 <= e:
        size = struct.unpack(">I", data[p : p + 4])[0]
        btype = data[p + 4 : p + 8]
        hdr = 8
        if size == 1:
            if p + 16 > e:
                break
            size = struct.unpack(">Q", data[p + 8 : p + 16])[0]
            hdr = 16
        elif size == 0:
            size = e - p
        box: dict = {"type": _fourcc(btype), "offset": p, "size": size}
        end = p + size
        if size < hdr or end > e:
            box["error"] = f"caja cortada: {size} bytes declarados, {e - p} disponibles"
            box["truncated"] = True
            end = e
        body = p + hdr
        if btype == b"mdat":
            box["payload_size"] = end - body
        elif btype in CONTAINERS and depth < 16:
            box["children"] = _boxes(data, body, end, ctx, depth + 1)
        else:
            try:
                fields = _parse_fields(btype, data, body, end, ctx)
            except (struct.error, IndexError) as exc:
                fields = {"error": f"no se pudo leer: {exc}"}
            if fields:
                box["fields"] = fields
        out.append(box)
        if box.get("truncated"):
            break
        p = end
    if p < e and not (out and out[-1].get("truncated")):
        out.append({"type": None, "offset": p, "error": "bytes sobrantes", "hex": data[p : min(e, p + 64)].hex()})
    return out


def _walk(boxes: list):
    for b in boxes:
        yield b
        yield from _walk(b.get("children", []))


def decode_cmaf(payload: bytes, trex: dict | None = None) -> dict:
    """Árbol de cajas de un objeto CMAF (init segment o fragmento moof+mdat).

    `trex` (track_id -> campos de trex, tal como devuelve el init) da los valores por defecto
    cuando el fragmento no los lleva. El resumen junta lo que más se mira: secuencia, tfdt,
    muestras, duración y keyframes, y el tamaño de mdat.
    """
    data = bytes(payload)
    ctx = _Ctx(trex)
    boxes = _boxes(data, 0, len(data), ctx)
    summary: dict = {"kind": None}
    types = [b.get("type") for b in boxes]
    if "moov" in types:
        summary["kind"] = "init"
        summary["tracks"] = []
        for b in _walk(boxes):
            if b.get("type") == "trak":
                t: dict = {}
                for c in _walk(b.get("children", [])):
                    fl = c.get("fields", {})
                    if c["type"] == "tkhd":
                        t["track_id"] = fl.get("track_id")
                    elif c["type"] == "mdhd":
                        t["timescale"] = fl.get("timescale")
                    elif c["type"] == "hdlr":
                        t["handler"] = fl.get("handler_type")
                    elif c["type"] == "stsd" and fl.get("entries"):
                        t["codec"] = fl["entries"][0].get("format")
                summary["tracks"].append(t)
        summary["trex"] = {tid: tr for tid, tr in ctx.trex.items()}
    elif "moof" in types:
        summary["kind"] = "fragment"
        frags = []
        for b in _walk(boxes):
            fl = b.get("fields", {})
            if b.get("type") == "mfhd":
                frags.append({"sequence_number": fl.get("sequence_number")})
            elif b.get("type") == "tfhd" and frags:
                frags[-1]["track_id"] = fl.get("track_id")
                frags[-1]["default_sample_duration"] = fl.get("default_sample_duration")
            elif b.get("type") == "tfdt" and frags:
                frags[-1]["base_media_decode_time"] = fl.get("base_media_decode_time")
            elif b.get("type") == "trun" and frags:
                frags[-1]["sample_count"] = frags[-1].get("sample_count", 0) + fl.get("sample_count", 0)
                frags[-1]["duration"] = fl.get("total_duration")
                frags[-1]["keyframes"] = frags[-1].get("keyframes", 0) + fl.get("keyframes", 0)
                frags[-1]["first_is_keyframe"] = (fl.get("samples") or [{}])[0].get("keyframe")
            elif b.get("type") == "mdat" and frags:
                frags[-1]["mdat_size"] = b.get("payload_size")
        summary["fragments"] = frags
    elif types and all(t is not None for t in types):
        summary["kind"] = "boxes"
    return {"boxes": boxes, "summary": summary}


def looks_like_cmaf(payload: bytes) -> bool:
    """Si el payload empieza por una caja ISO BMFF conocida."""
    if len(payload) < 8:
        return False
    return payload[4:8] in (b"ftyp", b"styp", b"moov", b"moof", b"sidx", b"emsg", b"prft", b"mdat")


# ---------------------------------------------------------------------------------------------
# Catálogo
# ---------------------------------------------------------------------------------------------

SYNC_FLUSH_TAIL = b"\x00\x00\xff\xff"  # draft-lcurley-moq-flate: se quita al enviar, se repone al leer


def _json(raw: bytes):
    return json.loads(raw.decode("utf-8"))


def catalog_kind(value) -> str | None:
    """hang (moq-dev): objeto con `video`/`audio`; MSF: objeto con `tracks` (lista)."""
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("tracks"), list):
        return "msf"
    if "video" in value or "audio" in value:
        return "hang"
    return None


def decode_catalog(payload: bytes, compressed: bool | None = None) -> dict:
    """Un objeto de catálogo: JSON tal cual, o descomprimido si viene comprimido.

    `compressed`: True si la pista declara COMPRESSION (0x40B6C) [FLATE]; False si no; None para
    probar (JSON primero, luego DEFLATE crudo, zlib y gzip). Solo se puede descomprimir aislado
    el primer objeto de un subgrupo; para los siguientes hace falta `CatalogStream`.

    Devuelve {"format", "json"?, "kind"?, "text"?, "error"?, "inflated_size"?}.
    """
    raw = bytes(payload)
    out: dict = {"length": len(raw)}
    attempts = []
    if compressed is not True:
        attempts.append(("json", lambda: raw))
    if compressed is not False:
        attempts.append(("deflate", lambda: zlib.decompressobj(-15).decompress(raw + SYNC_FLUSH_TAIL)))
        attempts.append(("zlib", lambda: zlib.decompress(raw)))
        attempts.append(("gzip", lambda: zlib.decompress(raw, 16 + 15)))
    last = None
    for fmt, fn in attempts:
        try:
            text = fn()
            value = _json(text)
        except (zlib.error, ValueError, UnicodeDecodeError) as e:
            last = f"{fmt}: {e}"
            continue
        out["format"] = fmt
        if fmt != "json":
            out["inflated_size"] = len(text)
        out["json"] = value
        out["kind"] = catalog_kind(value)
        return out
    out["format"] = None
    out["error"] = last or "sin intentos"
    out["hex"] = raw[:256].hex()
    return out


def merge_patch(target, patch):
    """JSON Merge Patch (RFC 7396)."""
    if not isinstance(patch, dict):
        return patch
    if not isinstance(target, dict):
        target = {}
    result = dict(target)
    for k, v in patch.items():
        if v is None:
            result.pop(k, None)
        else:
            result[k] = merge_patch(result.get(k), v)
    return result


class CatalogStream:
    """Los objetos de catálogo de un subgrupo, en orden.

    Con `compressed` (la pista declara COMPRESSION), un único flujo DEFLATE por subgrupo con sync
    flush por objeto [FLATE]. Con `patches` (hang/moq-json en modo snapshot), el primer objeto es
    la instantánea y los siguientes, parches que se aplican sobre ella.
    """

    def __init__(self, compressed: bool = False, patches: bool = True):
        self.compressed = compressed
        self.patches = patches
        self.inflater = zlib.decompressobj(-15) if compressed else None
        self.state = None
        self.count = 0

    def feed(self, payload: bytes) -> dict:
        raw = bytes(payload)
        out: dict = {"index": self.count, "length": len(raw)}
        self.count += 1
        if not raw:  # un objeto vacío no toca la ventana [FLATE]
            out["format"] = "empty"
            return out
        try:
            if self.inflater is not None:
                text = self.inflater.decompress(raw + SYNC_FLUSH_TAIL)
                out["format"] = "deflate"
                out["inflated_size"] = len(text)
            else:
                text = raw
                out["format"] = "json"
            value = _json(text)
        except (zlib.error, ValueError, UnicodeDecodeError) as e:
            out["error"] = str(e)
            out["hex"] = raw[:256].hex()
            return out
        if self.patches and out["index"] > 0 and self.state is not None:
            out["role"] = "patch"
            out["patch"] = value
            self.state = merge_patch(self.state, value)
        else:
            out["role"] = "snapshot"
            self.state = value
        out["json"] = self.state
        out["kind"] = catalog_kind(self.state)
        return out


__all__ = ["decode_cmaf", "decode_catalog", "CatalogStream", "merge_patch", "sample_flags", "looks_like_cmaf", "catalog_kind"]
