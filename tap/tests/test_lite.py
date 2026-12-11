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


if __name__ == "__main__":
    unittest.main()
