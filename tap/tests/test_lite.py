"""Pruebas del decodificador de moq-lite-07 con mensajes construidos según el draft (drafts/draft-lcurley-moq-lite.md
de moq-dev en moq-cli-v0.22.3)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lite  # noqa: E402
from moqt import encode_varint as v  # noqa: E402


def s(text: str) -> bytes:
    raw = text.encode()
    return v(len(raw)) + raw


def msg(body: bytes, type_id: int | None = None) -> bytes:
    return (v(type_id) if type_id is not None else b"") + v(len(body)) + body


def feed_bytewise(dec, data: bytes, *args) -> list:
    out = []
    for i in range(len(data)):
        out += dec.feed(*args, data[i : i + 1]) if args else dec.feed(data[i : i + 1])
    return out


SUBSCRIBE = msg(v(7) + s("testbed/x.hang") + v(0) + bytes([0]) + v(0) + s("0.m4s") + v(1)
                + bytes([10, 1]) + v(3) + v(0) + v(0) + v(0) + bytes([0]))
TRACK_INFO = msg(bytes([2]) + v(0) + v(90000) + v(0) + v(0) + v(0))


class ControlTest(unittest.TestCase):
    def test_setup(self):
        impl = b"moq-cli/0.22.3"
        body = v(2) + v(0x3) + v(1) + v(1) + v(0x6) + v(len(impl)) + impl
        dec = lite.LiteUni(lite.LiteSession(), "down")
        evs = feed_bytewise(dec, v(0x1) + msg(body))
        self.assertEqual(evs[0]["message"]["type"], "STREAM Setup")
        f = evs[1]["message"]["fields"]
        self.assertEqual(evs[1]["message"]["type"], "SETUP")
        self.assertEqual(f["implementation"], "moq-cli/0.22.3")
        self.assertEqual(f["parameters"][0]["value"], "Publisher")

    def test_spans(self):
        """Cada campo apunta a sus bytes, contando desde la cabecera (como en Wireshark)."""
        impl = b"moq-cli/0.22.3"
        body = v(2) + v(0x3) + v(1) + v(1) + v(0x6) + v(len(impl)) + impl
        dec = lite.LiteUni(lite.LiteSession(), "down")
        evs = dec.feed(v(0x1) + msg(body))
        self.assertEqual(evs[0]["message"]["spans"], {"@type": [0, 1]})
        m = evs[1]["message"]
        full = bytes.fromhex(m["head_hex"] + m["hex"])
        sp = m["spans"]
        self.assertEqual(sp["@length"], [0, 1])  # SETUP no lleva tipo
        self.assertNotIn("@type", sp)
        self.assertEqual(full[slice(*sp["parameters"])], body)
        self.assertEqual(full[slice(*sp["parameters.1"])], v(0x6) + v(len(impl)) + impl)
        self.assertNotIn("implementation", sp)  # sale de un parámetro: no tiene bytes propios
        self.assertNotIn("@span", m["fields"]["parameters"][0])
        # Un mensaje con tipo
        bidi = lite.LiteBidi(lite.LiteSession())
        bidi.feed("down", v(0x2) + SUBSCRIBE)
        out = bidi.feed("up", msg(v(0) + v(1) + bytes([0]), type_id=0x4))
        m = out[0]
        full = bytes.fromhex(m["head_hex"] + m["hex"])
        self.assertEqual(m["spans"]["@type"], [0, 1])
        self.assertEqual(full[slice(*m["spans"]["largest_type"])], bytes([0]))

    def test_subscribe_and_reply_share_the_stream(self):
        sess = lite.LiteSession()
        bidi = lite.LiteBidi(sess)
        out = feed_bytewise(bidi, v(0x2) + SUBSCRIBE, "down")
        self.assertEqual([m["type"] for m in out], ["STREAM Subscribe", "SUBSCRIBE"])
        f = out[1]["fields"]
        self.assertEqual((f["subscribe_id"], f["broadcast_path"], f["track_name"]), (7, "testbed/x.hang", "0.m4s"))
        self.assertEqual(f["ranges"][0]["start"]["type"], "Live")
        self.assertEqual(f["ranges"][0]["group_order"], "ascending")
        # La respuesta no repite el tipo de stream, y sus mensajes sí llevan tipo
        start = msg(v(0) + v(1) + bytes([0]), type_id=0x4)
        out = bidi.feed("up", start)
        self.assertEqual(out[0]["type"], "SUBSCRIBE_START")
        self.assertEqual(out[0]["fields"]["largest_type"], "Unknown")
        self.assertEqual(out[0]["track"], "testbed/x.hang/0.m4s")
        self.assertEqual(sess.subscriptions[("down", 7)]["name"], "0.m4s")

    def test_track_info(self):
        sess = lite.LiteSession()
        bidi = lite.LiteBidi(sess)
        bidi.feed("up", v(0x6) + msg(s("testbed/x.hang") + v(0) + bytes([0]) + v(0) + s("catalog.json")))
        out = bidi.feed("down", msg(bytes([2]) + v(0) + v(1000) + v(0) + v(0) + v(1)))
        self.assertEqual(out[0]["type"], "TRACK_INFO")
        self.assertEqual(out[0]["fields"]["compression"], "DEFLATE")
        self.assertEqual(sess.track_info[("testbed/x.hang", "catalog.json")]["timescale"], 1000)

    def test_announce_path_compression(self):
        def start(base, keep, suffix):
            claim = v(1) + v(0) + bytes([0, 255]) + v(0)
            return msg(v(base) + v(keep) + s(suffix) + s("id") + bytes([0]) + v(0) + claim, type_id=0x0)

        dec = lite.LiteUni(lite.LiteSession(), "up")
        evs = dec.feed(v(0x3) + start(0, 0, "testbed/a.hang") + start(1, 1, "b.hang") + msg(v(1) + bytes([0]), 0x1))
        paths = [e["message"]["fields"].get("path") for e in evs[1:]]
        self.assertEqual(paths, ["testbed/a.hang", "testbed/b.hang", "testbed/b.hang"])
        self.assertEqual(evs[3]["message"]["type"], "ANNOUNCE_END")


class GroupTest(unittest.TestCase):
    def setUp(self):
        self.sess = lite.LiteSession()
        bidi = lite.LiteBidi(self.sess)
        bidi.feed("down", v(0x2) + SUBSCRIBE)

    def group_bytes(self):
        frame0 = v(3 + 1) + b"abc"  # frame 0: sin delta de instante
        frame1 = v(2 + 1) + v(1500) + b"de"
        end = v(0) + v(1500)
        return v(0x0) + msg(v(7) + v(90000) + v(0)) + frame0 + frame1 + end

    def test_frames_wait_for_track_info(self):
        dec = lite.LiteUni(self.sess, "up")
        evs = dec.feed(self.group_bytes())
        self.assertEqual([e["kind"] for e in evs], ["group_header"])
        self.assertEqual(evs[0]["track"], "testbed/x.hang/0.m4s")
        # Llega el TRACK_INFO por su stream y el grupo se lee con los bytes siguientes
        self.sess.track_info[("testbed/x.hang", "0.m4s")] = {"timescale": 90000, "compression": "none"}
        evs = dec.feed(b"")
        self.assertEqual([e["kind"] for e in evs], ["object", "object", "group_end"])
        self.assertEqual([e["object_id"] for e in evs[:2]], [0, 1])
        self.assertEqual([e["payload"] for e in evs[:2]], [b"abc", b"de"])
        self.assertEqual(evs[1]["timestamp"], 91500)
        self.assertAlmostEqual(evs[1]["timestamp_s"], 91500 / 90000)
        self.assertEqual(evs[1]["properties"], {"timestamp_delta": 1500})
        self.assertEqual(evs[2]["end"], 93000)

    def test_bytewise(self):
        self.sess.track_info[("testbed/x.hang", "0.m4s")] = {"timescale": 90000, "compression": "none"}
        evs = feed_bytewise(lite.LiteUni(self.sess, "up"), self.group_bytes())
        self.assertEqual([e["kind"] for e in evs], ["group_header", "object", "object", "group_end"])

    def test_scaleless_and_compressed(self):
        self.sess.track_info[("testbed/x.hang", "0.m4s")] = {"timescale": 0, "compression": "DEFLATE"}
        data = v(0x0) + msg(v(7) + v(5) + v(0)) + v(2 + 1) + v(10) + b"zz" + v(1 + 1) + v(4) + b"y"
        evs = lite.LiteUni(self.sess, "up").feed(data)
        self.assertEqual(evs[1]["properties"], {"inflated_size": 10})
        self.assertEqual(evs[2]["payload"], b"y")
        self.assertIsNone(evs[2]["timestamp_s"])

    def test_missing_info_is_reported_at_end(self):
        dec = lite.LiteUni(self.sess, "up")
        dec.feed(self.group_bytes())
        self.assertIn("TRACK_INFO", dec.finish()[0]["reason"])


def q(value: int) -> bytes:
    """Varint de QUIC (moq-lite-06)."""
    for n, prefix in ((1, 0x00), (2, 0x40), (4, 0x80), (8, 0xC0)):
        if value < 1 << (8 * n - 2):
            return (value | (prefix << (8 * n - 8))).to_bytes(n, "big")
    raise ValueError(value)


def qs(text: str) -> bytes:
    raw = text.encode()
    return q(len(raw)) + raw


def qmsg(body: bytes, type_id: int | None = None) -> bytes:
    return (q(type_id) if type_id is not None else b"") + q(len(body)) + body


def zz(signed: int) -> int:
    return (signed << 1) ^ (signed >> 63)


class Lite06Test(unittest.TestCase):
    def setUp(self):
        self.sess = lite.LiteSession("moq-lite-06")

    def test_quic_varint(self):
        for value in (0, 37, 15293, 494878333, 151288809941952652):
            self.assertEqual(lite.read_quic_varint(q(value), 0), (value, len(q(value))))
        self.assertEqual(lite.read_quic_varint(bytes.fromhex("c2197c5eff14e88c"), 0)[0], 151288809941952652)  # RFC 9000 A.1

    def test_setup_hop(self):
        dec = lite.LiteUni(self.sess, "up")
        evs = dec.feed(q(0x1) + qmsg(q(1) + q(0x5) + q(2) + q(300)))
        f = evs[1]["message"]["fields"]
        self.assertEqual((f["parameters"][0]["name"], f["parameters"][0]["value"]), ("HOP", 300))

    def test_subscribe_and_ok(self):
        bidi = lite.LiteBidi(self.sess)
        body = q(3) + qs("testbed/x.hang") + qs("0.m4s") + bytes([5]) + q(1000) + q(0) + q(0) + q(0) + q(0)
        out = feed_bytewise(bidi, q(0x2) + qmsg(body), "down")
        f = out[1]["fields"]
        self.assertEqual((out[1]["type"], f["subscribe_id"], f["track_name"], f["subscriber_max_age_ms"]), ("SUBSCRIBE", 3, "0.m4s", 1000))
        self.assertIsNone(f["group_end"])
        out = bidi.feed("up", qmsg(q(812), 0x0) + qmsg(q(5) + q(6) + q(0), 0x2))
        self.assertEqual([m["type"] for m in out], ["SUBSCRIBE_OK", "SUBSCRIBE_DROP"])
        self.assertEqual(out[0]["fields"]["group"], 812)
        self.assertEqual(out[1]["fields"]["group_end"], 6)

    def test_announce_stream(self):
        bidi = lite.LiteBidi(self.sess)
        out = bidi.feed("up", q(0x1) + qmsg(qs("testbed")))
        self.assertEqual(out[1]["fields"]["prefix"], "testbed")
        start = qmsg(qs("inspect.hang") + q(1) + q(77) + q(0) + q(2 ** 62 - 1), 0x0)
        out = bidi.feed("down", qmsg(q(99) + q(1)) + start + qmsg(q(0), 0x1))
        self.assertEqual([m["type"] for m in out], ["ANNOUNCE_OK", "ANNOUNCE_START", "ANNOUNCE_END"])
        self.assertEqual(out[0]["fields"], {"hop_id": 99, "active_count": 1})
        self.assertEqual(out[1]["fields"]["path"], "testbed/inspect.hang")
        self.assertEqual(out[1]["fields"]["hops"], [77])
        self.assertEqual(out[2]["fields"]["path"], "testbed/inspect.hang")

    def test_group_frames(self):
        bidi = lite.LiteBidi(self.sess)
        bidi.feed("down", q(0x2) + qmsg(q(3) + qs("testbed/x.hang") + qs("0.m4s") + bytes([5]) + q(0) * 5))
        track = lite.LiteBidi(self.sess)
        track.feed("down", q(0x6) + qmsg(qs("testbed/x.hang") + qs("0.m4s")))
        track.feed("up", qmsg(bytes([2]) + q(0) + q(90000)))
        # Grupo 812: el primer frame lleva el instante absoluto; el segundo, +1500; el tercero, -10 (con signo)
        data = q(0x0) + qmsg(q(3) + q(812) + q(0))
        data += q(zz(73080000)) + q(3) + b"abc" + q(zz(1500)) + q(2) + b"de" + q(zz(-10)) + q(1) + b"f"
        evs = feed_bytewise(lite.LiteUni(self.sess, "up"), data)
        self.assertEqual([e["kind"] for e in evs], ["group_header", "object", "object", "object"])
        self.assertEqual(evs[0]["group"], 812)
        self.assertEqual([e["timestamp"] for e in evs[1:]], [73080000, 73081500, 73081490])
        self.assertEqual(evs[2]["properties"], {"timestamp_delta": 1500})
        self.assertAlmostEqual(evs[1]["timestamp_s"], 812.0)
        self.assertEqual(evs[3]["payload"], b"f")

    def test_fetch_reply_is_counted(self):
        bidi = lite.LiteBidi(self.sess)
        out = bidi.feed("down", q(0x3) + qmsg(qs("testbed/x.hang") + qs("0.m4s") + bytes([0]) + q(4) + q(0) + q(0)))
        self.assertEqual((out[1]["type"], out[1]["fields"]["group"]), ("FETCH", 4))
        self.assertEqual(bidi.feed("up", b"\x01\x02\x03"), [])
        self.assertEqual(bidi.fetch_bytes, 3)


if __name__ == "__main__":
    unittest.main()
