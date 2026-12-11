"""Pruebas de media.py: cajas CMAF construidas a mano (ISO BMFF) y catálogos."""

import json
import os
import struct
import sys
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media import CatalogStream, decode_catalog, decode_cmaf, looks_like_cmaf, merge_patch, sample_flags  # noqa: E402


def box(t: bytes, body: bytes) -> bytes:
    return struct.pack(">I", 8 + len(body)) + t + body


def full(t: bytes, version: int, flags: int, body: bytes) -> bytes:
    return box(t, bytes([version]) + flags.to_bytes(3, "big") + body)


KEY = 0x02000000  # depends_on = 2 (no depende de otras): keyframe
NONKEY = 0x01010000  # depends_on = 1, sample_is_non_sync_sample


def init_segment() -> bytes:
    mdhd = full(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, 90000, 0, 0x55C4, 0))  # "und"
    hdlr = full(b"hdlr", 0, 0, struct.pack(">I", 0) + b"vide" + b"\0" * 12 + b"\0")
    avc1 = box(b"avc1", b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 16 + struct.pack(">HH", 1920, 1080) + b"\0" * 50)
    stsd = full(b"stsd", 0, 0, struct.pack(">I", 1) + avc1)
    stbl = box(b"stbl", stsd)
    minf = box(b"minf", stbl)
    mdia = box(b"mdia", mdhd + hdlr + minf)
    tkhd = full(b"tkhd", 0, 3, struct.pack(">IIII", 0, 0, 1, 0) + b"\0" * 60 + struct.pack(">II", 1920 << 16, 1080 << 16))
    trak = box(b"trak", tkhd + mdia)
    trex = full(b"trex", 0, 0, struct.pack(">IIIII", 1, 1, 1500, 0, NONKEY))
    mvex = box(b"mvex", trex)
    mvhd = full(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, 1000, 0) + b"\0" * 80)
    moov = box(b"moov", mvhd + trak + mvex)
    ftyp = box(b"ftyp", b"iso6" + struct.pack(">I", 0) + b"iso6cmfc")
    return ftyp + moov


def fragment(seq: int, bmdt: int, samples: int, trun_flags: int, sample_rows: bytes, first_flags=None, tfhd_dur=1500) -> bytes:
    mfhd = full(b"mfhd", 0, 0, struct.pack(">I", seq))
    tfhd_flags = 0x020000 | 0x000008  # default-base-is-moof, duración por defecto
    tfhd = full(b"tfhd", 0, tfhd_flags, struct.pack(">II", 1, tfhd_dur))
    tfdt = full(b"tfdt", 1, 0, struct.pack(">Q", bmdt))
    body = struct.pack(">I", samples) + struct.pack(">i", 0)
    if first_flags is not None:
        body += struct.pack(">I", first_flags)
    trun = full(b"trun", 0, trun_flags, body + sample_rows)
    traf = box(b"traf", tfhd + tfdt + trun)
    moof = box(b"moof", mfhd + traf)
    mdat = box(b"mdat", b"\x00" * 100)
    return moof + mdat


class CmafTest(unittest.TestCase):
    def test_init(self):
        d = decode_cmaf(init_segment())
        s = d["summary"]
        self.assertEqual(s["kind"], "init")
        self.assertEqual(s["tracks"], [{"track_id": 1, "timescale": 90000, "handler": "vide", "codec": "avc1"}])
        self.assertEqual(s["trex"][1]["default_sample_duration"], 1500)
        self.assertEqual([b["type"] for b in d["boxes"]], ["ftyp", "moov"])
        stsd = [b for b in _walk(d["boxes"]) if b["type"] == "stsd"][0]
        self.assertEqual(stsd["fields"]["entries"][0]["width"], 1920)
        mdhd = [b for b in _walk(d["boxes"]) if b["type"] == "mdhd"][0]
        self.assertEqual(mdhd["fields"]["language"], "und")

    def test_fragment_first_sample_flags(self):
        # trun con data_offset (0x1), first_sample_flags (0x4) y tamaño por muestra (0x200):
        # la duración sale de tfhd y los flags del resto, de trex.
        rows = b"".join(struct.pack(">I", 30) for _ in range(3))
        frag = fragment(7, 180000, 3, 0x000001 | 0x000004 | 0x000200, rows, first_flags=KEY)
        init = decode_cmaf(init_segment())
        d = decode_cmaf(frag, trex=init["summary"]["trex"])
        s = d["summary"]
        self.assertEqual(s["kind"], "fragment")
        (f,) = s["fragments"]
        self.assertEqual(f["sequence_number"], 7)
        self.assertEqual(f["base_media_decode_time"], 180000)
        self.assertEqual(f["default_sample_duration"], 1500)
        self.assertEqual(f["sample_count"], 3)
        self.assertEqual(f["duration"], 4500)
        self.assertEqual(f["keyframes"], 1)
        self.assertTrue(f["first_is_keyframe"])
        self.assertEqual(f["mdat_size"], 100)
        trun = [b for b in _walk(d["boxes"]) if b["type"] == "trun"][0]["fields"]
        self.assertEqual([x["flags_source"] for x in trun["samples"]], ["first_sample_flags", "trex", "trex"])
        tfhd = [b for b in _walk(d["boxes"]) if b["type"] == "tfhd"][0]["fields"]
        self.assertTrue(tfhd["default_base_is_moof"])

    def test_fragment_per_sample(self):
        # duración, tamaño, flags y CTO por muestra (0x100|0x200|0x400|0x800), versión 0.
        rows = struct.pack(">IIII", 1500, 50, NONKEY, 3000) + struct.pack(">IIII", 1499, 40, NONKEY, 0)
        d = decode_cmaf(fragment(8, 181500, 2, 0x000F01, rows))
        trun = [b for b in _walk(d["boxes"]) if b["type"] == "trun"][0]["fields"]
        self.assertEqual([x["duration"] for x in trun["samples"]], [1500, 1499])
        self.assertEqual([x["keyframe"] for x in trun["samples"]], [False, False])
        self.assertEqual(trun["samples"][0]["composition_time_offset"], 3000)
        self.assertEqual(trun["total_duration"], 2999)

    def test_truncated(self):
        frag = fragment(1, 0, 1, 0x000001, b"")
        d = decode_cmaf(frag[:-50])
        self.assertTrue(d["boxes"][-1].get("truncated"))
        self.assertTrue(looks_like_cmaf(frag))
        self.assertFalse(looks_like_cmaf(b'{"video":{}}'))

    def test_sample_flags(self):
        self.assertTrue(sample_flags(KEY)["keyframe"])
        self.assertFalse(sample_flags(NONKEY)["keyframe"])


def _walk(boxes):
    for b in boxes:
        yield b
        yield from _walk(b.get("children", []))


def deflate_objects(payloads):
    """Como el publicador de draft-lcurley-moq-flate: un flujo crudo por subgrupo, sync flush por
    objeto y sin la cola 00 00 ff ff."""
    c = zlib.compressobj(6, zlib.DEFLATED, -15)
    out = []
    for p in payloads:
        b = c.compress(p) + c.flush(zlib.Z_SYNC_FLUSH)
        assert b.endswith(b"\x00\x00\xff\xff")
        out.append(b[:-4])
    return out


class CatalogTest(unittest.TestCase):
    HANG = {"video": {"renditions": {"video0": {"codec": "avc1.640028", "codedWidth": 1920}}}, "audio": {}}
    MSF = {"version": 1, "tracks": [{"name": "video", "packaging": "cmaf"}]}

    def test_plain(self):
        d = decode_catalog(json.dumps(self.HANG).encode())
        self.assertEqual((d["format"], d["kind"]), ("json", "hang"))
        self.assertEqual(d["json"], self.HANG)
        d = decode_catalog(json.dumps(self.MSF).encode(), compressed=False)
        self.assertEqual(d["kind"], "msf")

    def test_deflate(self):
        raw = json.dumps(self.HANG).encode()
        (obj,) = deflate_objects([raw])
        d = decode_catalog(obj)
        self.assertEqual(d["format"], "deflate")
        self.assertEqual(d["inflated_size"], len(raw))
        self.assertEqual(d["json"], self.HANG)
        d = decode_catalog(obj, compressed=True)
        self.assertEqual(d["format"], "deflate")

    def test_zlib_gzip_and_garbage(self):
        raw = json.dumps(self.MSF).encode()
        self.assertEqual(decode_catalog(zlib.compress(raw))["format"], "zlib")
        gz = zlib.compressobj(6, zlib.DEFLATED, 31)
        self.assertEqual(decode_catalog(gz.compress(raw) + gz.flush())["format"], "gzip")
        d = decode_catalog(b"\x01\x02\x03")
        self.assertIsNone(d["format"])
        self.assertIn("error", d)
        self.assertEqual(d["hex"], "010203")

    def test_stream_with_patches(self):
        # Primer objeto: instantánea; los siguientes, JSON Merge Patch (moq-json, modo snapshot).
        patch1 = {"video": {"renditions": {"video0": {"codedWidth": 1280}}}}
        patch2 = {"audio": None}
        payloads = [json.dumps(self.HANG).encode(), json.dumps(patch1).encode(), b"", json.dumps(patch2).encode()]
        objs = deflate_objects([p for p in payloads if p])
        objs.insert(2, b"")  # un objeto vacío no pasa por el compresor
        s = CatalogStream(compressed=True)
        out = [s.feed(o) for o in objs]
        self.assertEqual([o.get("role") for o in out], ["snapshot", "patch", None, "patch"])
        self.assertEqual(out[1]["json"]["video"]["renditions"]["video0"]["codedWidth"], 1280)
        self.assertEqual(out[1]["json"]["video"]["renditions"]["video0"]["codec"], "avc1.640028")
        self.assertNotIn("audio", out[3]["json"])
        # El segundo objeto solo no se puede descomprimir sin el primero.
        self.assertNotEqual(decode_catalog(objs[1]).get("json"), out[1]["json"])

    def test_merge_patch(self):
        self.assertEqual(merge_patch({"a": 1, "b": {"c": 2}}, {"b": {"c": None, "d": 3}}), {"a": 1, "b": {"d": 3}})


if __name__ == "__main__":
    unittest.main()
