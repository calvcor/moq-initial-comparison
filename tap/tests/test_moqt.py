"""Pruebas del decodificador de MoQ Transport (draft 18) con vectores escritos a mano.

Cada vector se escribe en hex a partir de las figuras del draft-ietf-moq-transport-18; los
comentarios dicen qué campo es cada byte.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import moqt  # noqa: E402
from moqt import ControlDecoder, DataStreamDecoder, decode_datagram, encode_varint, read_varint  # noqa: E402


def h(s: str) -> bytes:
    return bytes.fromhex(s.replace(" ", ""))


def feed_bytewise(dec, data: bytes) -> list:
    out = []
    for i in range(len(data)):
        out += dec.feed(data[i : i + 1])
    return out


class VarintTest(unittest.TestCase):
    def test_draft_examples(self):
        # [D18 §1.4.1, Table 2]
        cases = {
            "25": 37,
            "8025": 37,
            "bbbd": 15293,
            "ed7f3e7d": 226442877,
            "faa1a0e403d8": 2893212287960,
            "fc8998abc66bc0": 151288809941952,
            "fefa318fa8e3ca11": 70423237261249041,
            "ffffffffffffffffff": 18446744073709551615,
        }
        for hexs, value in cases.items():
            data = h(hexs)
            self.assertEqual(read_varint(data, 0), (value, len(data)), hexs)

    def test_round_trip(self):
        for v in [0, 1, 127, 128, 1499, 16383, 16384, 0x2F00, 0x40B70, 90000, 2**28, 2**56 - 1, 2**56, 2**64 - 1]:
            enc = encode_varint(v)
            self.assertEqual(read_varint(enc, 0), (v, len(enc)))
        self.assertEqual(encode_varint(1499), h("85db"))
        self.assertEqual(encode_varint(0x40B70), h("c40b70"))
        self.assertEqual(encode_varint(0x2F00), h("af00"))

    def test_short(self):
        with self.assertRaises(moqt.NeedMore):
            read_varint(h("85"), 0)


class ControlTest(unittest.TestCase):
    def test_setup(self):
        # SETUP [D18 §10.3]: tipo 0x2F00 (af00), longitud de 16 bits, opciones KVP.
        # PATH (0x01) "/anon"; MOQT_IMPLEMENTATION (delta 6 -> 0x07) "moq/0.22";
        # FLATE (0x40B6A, delta 0x40B63 desde 0x07) = 1 [moq-dev flate.rs].
        payload = h("01 05 2f616e6f6e") + h("06 08") + b"moq/0.22" + encode_varint(0x40B6A - 0x07) + h("01")
        data = h("af00") + len(payload).to_bytes(2, "big") + payload
        msgs = feed_bytewise(ControlDecoder("moqt-18"), data)
        self.assertEqual(len(msgs), 1)
        m = msgs[0]
        self.assertEqual(m["type"], "SETUP")
        self.assertEqual(m["type_id"], 0x2F00)
        self.assertEqual(m["length"], len(payload))
        self.assertEqual(m["hex"], payload.hex())
        opts = m["fields"]["options"]
        self.assertEqual([(o["name"], o.get("value")) for o in opts], [("PATH", "/anon"), ("MOQT_IMPLEMENTATION", "moq/0.22"), ("FLATE", 1)])

    def test_subscribe_with_filter(self):
        # SUBSCRIBE [D18 §10.7]: Request ID 0, namespace ("anon"), nombre "catalog.json",
        # 3 parámetros: FORWARD (0x10) u8 1; SUBSCRIBER_PRIORITY (delta 0x10 -> 0x20) u8 0x80;
        # SUBSCRIPTION_FILTER (delta 1 -> 0x21) con longitud 1: tipo 0x2 LARGEST_OBJECT.
        payload = h("00") + h("01 04 616e6f6e") + h("0c") + b"catalog.json" + h("03 10 01 10 80 01 01 02")
        data = h("03") + len(payload).to_bytes(2, "big") + payload
        (m,) = ControlDecoder("moqt-18").feed(data)
        f = m["fields"]
        self.assertEqual(m["type"], "SUBSCRIBE")
        self.assertEqual(f["request_id"], 0)
        self.assertEqual(f["track_namespace"], ["anon"])
        self.assertEqual(f["track_name"], "catalog.json")
        p = {x["name"]: x for x in f["parameters"]}
        self.assertEqual(p["FORWARD"]["value"], 1)
        self.assertEqual(p["SUBSCRIBER_PRIORITY"]["value"], 0x80)
        self.assertEqual(p["SUBSCRIPTION_FILTER"]["value"]["filter_type_name"], "LARGEST_OBJECT")
        self.assertNotIn("error", m)
        self.assertNotIn("trailing_hex", f)

    def test_subscribe_ok_id_timescale(self):
        # SUBSCRIBE_OK [D18 §10.8] como el de moq-cli 0.22: Track Alias 1; 1 parámetro,
        # LARGEST_OBJECT (0x09) {5, 0}; Track Properties: DEFAULT_PUBLISHER_PRIORITY (0x0E) = 128
        # (varint 8080), DEFAULT_PUBLISHER_GROUP_ORDER (delta 0x14 -> 0x22) = 2,
        # ID_TIMESCALE (delta 0x40B4E -> 0x40B70) = 90000 (c15f90).
        data = h("04 0010 01 01 09 05 00 0e 8080 14 02 c40b4e c15f90")
        (m,) = ControlDecoder("moqt-18").feed(data)
        self.assertEqual(m["type"], "SUBSCRIBE_OK")
        self.assertEqual(m["length"], 16)
        f = m["fields"]
        self.assertEqual(f["track_alias"], 1)
        self.assertEqual(f["parameters"][0]["name"], "LARGEST_OBJECT")
        self.assertEqual(f["parameters"][0]["value"], {"group": 5, "object": 0})
        props = f["track_properties"]
        self.assertEqual([(p["name"], p["value"]) for p in props], [("DEFAULT_PUBLISHER_PRIORITY", 128), ("DEFAULT_PUBLISHER_GROUP_ORDER", 2), ("ID_TIMESCALE", 90000)])
        self.assertEqual(props[2]["id_hex"], "0x40b70")
        self.assertEqual(moqt.find_property(props, moqt.ID_TIMESCALE), 90000)

    def test_subscribe_ok_loc_timescale_and_unknown_property(self):
        # moq-cli 0.14 declara TIMESCALE de LOC (0x08) y no ID_TIMESCALE. Una propiedad impar
        # desconocida (0x3F, rango de aplicación) sale con su id y su valor en hex.
        data = h("04 000b 02 00 08 c15f90 37 03 aabbcc")
        (m,) = ControlDecoder("moqt-18").feed(data)
        props = m["fields"]["track_properties"]
        self.assertEqual(props[0]["name"], "TIMESCALE")
        self.assertEqual(props[0]["value"], 90000)
        self.assertIsNone(props[1]["name"])
        self.assertEqual(props[1]["id"], 0x3F)
        self.assertEqual(props[1]["value_hex"], "aabbcc")
        self.assertIsNone(moqt.find_property(props, moqt.ID_TIMESCALE))

    def test_immutable_properties(self):
        # IMMUTABLE_PROPERTIES (0x0B) con ID_TIMESCALE dentro [D18 §12.7].
        inner = encode_varint(0x40B70) + h("c15f90")
        data = h("04") + (4 + len(inner)).to_bytes(2, "big") + h("01 00 0b") + bytes([len(inner)]) + inner
        (m,) = ControlDecoder("moqt-18").feed(data)
        props = m["fields"]["track_properties"]
        self.assertEqual(props[0]["name"], "IMMUTABLE_PROPERTIES")
        self.assertEqual(props[0]["properties"][0]["name"], "ID_TIMESCALE")
        self.assertEqual(moqt.find_property(props, moqt.ID_TIMESCALE), 90000)

    def test_fetch_joining_and_fetch_ok(self):
        # FETCH [D18 §10.12]: Request ID 2, tipo 0x2 (relative joining), Joining Request ID 0,
        # Joining Start 0; 1 parámetro: SUBSCRIBER_PRIORITY (0x20) u8 0.
        fetch = h("16 0007 02 02 00 00 01 20 00")
        # FETCH_OK [D18 §10.13]: End Of Track 0, End Location {180000 (c2bf20), 1}, 0 parámetros,
        # Track Properties: ID_TIMESCALE = 90000.
        fetch_ok = h("18 000c 00 c2bf20 01 00 c40b70 c15f90")
        dec = ControlDecoder("moqt-18")
        msgs = dec.feed(fetch + fetch_ok[:5]) + dec.feed(fetch_ok[5:])
        self.assertEqual([m["type"] for m in msgs], ["FETCH", "FETCH_OK"])
        f = msgs[0]["fields"]
        self.assertEqual((f["request_id"], f["fetch_type_name"], f["joining_request_id"], f["joining_start"]), (2, "RELATIVE_JOINING", 0, 0))
        self.assertEqual(f["parameters"][0]["name"], "SUBSCRIBER_PRIORITY")
        g = msgs[1]["fields"]
        self.assertEqual(g["end_of_track"], 0)
        self.assertEqual(g["end_location"], {"group": 180000, "object": 1})
        self.assertEqual(g["parameters"], [])
        self.assertEqual(g["track_properties"][0]["name"], "ID_TIMESCALE")

    def test_fetch_standalone(self):
        payload = h("04 01 01 04 616e6f6e 0c") + b"catalog.json" + h("00 00 01 00 00")
        (m,) = ControlDecoder("moqt-18").feed(h("16") + len(payload).to_bytes(2, "big") + payload)
        f = m["fields"]
        self.assertEqual(f["fetch_type_name"], "STANDALONE")
        self.assertEqual(f["start"], {"group": 0, "object": 0})
        self.assertEqual(f["end"], {"group": 1, "object": 0})

    def test_request_error_redirect_and_goaway(self):
        # REQUEST_ERROR [D18 §10.6.2]: código 0x34 REDIRECT, retry 0, motivo "x", Redirect con
        # URI vacía, namespace ("a") y nombre "b".
        err = h("05 000a 34 00 01 78 00 01 01 61 01 62")
        # GOAWAY [D18 §10.4]: URI vacía, timeout 1000 ms (83e8), Request ID 4.
        goaway = h("10 0004 00 83e8 04")
        msgs = ControlDecoder("moqt-18").feed(err + goaway)
        self.assertEqual(msgs[0]["fields"]["error_name"], "REDIRECT")
        self.assertEqual(msgs[0]["fields"]["reason"], "x")
        self.assertEqual(msgs[0]["fields"]["redirect"], {"connect_uri": "", "track_namespace": ["a"], "track_name": "b"})
        self.assertEqual(msgs[1]["fields"], {"new_session_uri": "", "timeout_ms": 1000, "request_id": 4})

    def test_publish_namespace_and_request_ok(self):
        pn = h("06 0008 01 01 04 616e6f6e 00")
        ok = h("07 0001 00")
        msgs = ControlDecoder("moqt-18").feed(pn + ok)
        self.assertEqual(msgs[0]["type"], "PUBLISH_NAMESPACE")
        self.assertEqual(msgs[0]["fields"]["track_namespace"], ["anon"])
        self.assertEqual(msgs[1]["type"], "REQUEST_OK")
        self.assertEqual(msgs[1]["fields"], {"parameters": [], "track_properties": []})

    def test_unknown_parameter_stops(self):
        # Un parámetro desconocido no tiene longitud: se para y el resto va en hex [D18 §10.2].
        data = h("02 0005 00 01 3e 05 07")
        (m,) = ControlDecoder("moqt-18").feed(data)
        f = m["fields"]
        self.assertEqual(f["request_id"], 0)
        self.assertIsNone(f["parameters"][0]["name"])
        self.assertEqual(f["undecoded_hex"], "0507")

    def test_unknown_type_and_malformed(self):
        msgs = ControlDecoder("moqt-18").feed(h("7e 0002 aabb") + h("04 0002 01 05"))
        self.assertEqual(msgs[0]["type"], "UNKNOWN")
        self.assertEqual(msgs[0]["fields"], {})
        self.assertEqual(msgs[0]["hex"], "aabb")
        # SUBSCRIBE_OK cortado: el alias sí, los parámetros (count 5) no.
        self.assertEqual(msgs[1]["fields"]["track_alias"], 1)
        self.assertIn("error", msgs[1])

    def test_other_versions_only_hex(self):
        data = h("04 0010 01 01 09 05 00 0e 8080 14 02 c40b4e c15f90")
        (m,) = ControlDecoder("moqt-22").feed(data)
        self.assertEqual(m["type"], "SUBSCRIBE_OK")
        self.assertEqual(m["fields"], {})
        self.assertEqual(m["length"], 16)
        # Draft 23: longitud varint.
        (m,) = ControlDecoder("moqt-23").feed(h("04 03 aabbcc"))
        self.assertEqual(m["type"], "UNKNOWN")
        self.assertEqual((m["length"], m["hex"]), (3, "aabbcc"))
        # moq-lite: sin entramado conocido.
        (m,) = ControlDecoder("moql").feed(h("0102"))
        self.assertEqual((m["type"], m["type_id"], m["hex"]), ("UNKNOWN", None, "0102"))


class SpansTest(unittest.TestCase):
    def test_subscribe_spans(self):
        """Cada campo apunta a sus bytes, contando desde la cabecera; los nombres deducidos, a los del valor."""
        ns = encode_varint(1) + encode_varint(3) + b"abc"
        params = encode_varint(1) + encode_varint(0x22) + bytes([2])  # GROUP_ORDER = 2
        body = encode_varint(9) + ns + encode_varint(2) + b"tn" + params
        data = encode_varint(0x03) + len(body).to_bytes(2, "big") + body
        (m,) = ControlDecoder("moqt-18").feed(data)
        full = bytes.fromhex(m["head_hex"] + m["hex"])
        sp = m["spans"]
        self.assertEqual((sp["@type"], sp["@length"]), ([0, 1], [1, 3]))
        self.assertEqual(full[slice(*sp["request_id"])], encode_varint(9))
        self.assertEqual(full[slice(*sp["track_namespace"])], ns)
        self.assertEqual(full[slice(*sp["track_name"])], encode_varint(2) + b"tn")
        self.assertEqual(full[slice(*sp["parameters"])], params)
        self.assertEqual(full[slice(*sp["parameters.0"])], encode_varint(0x22) + bytes([2]))
        self.assertNotIn("@span", m["fields"]["parameters"][0])

    def test_object_properties_have_no_spans(self):
        props = moqt.decode_kvps(encode_varint(2) + encode_varint(5), scope="object")
        self.assertNotIn("@span", props[0])


class SubgroupTest(unittest.TestCase):
    # SUBGROUP_HEADER [D18 §11.4.2]: tipo 0x59 = FIRST_OBJECT (0x40) | 0x10 | END_OF_GROUP (0x08)
    # | PROPERTIES (0x01), modo de subgrupo 00 (subgrupo 0) y prioridad presente.
    # Track Alias 1, Group 180000 (c2bf20), prioridad 0x80.
    HEADER = h("59 01 c2bf20 80")
    # Objetos (Figure 25): delta, propiedades (longitud + KVP), longitud del payload, payload.
    OBJECTS = (
        h("00 00 04 aabbccdd")  # ID 0
        + h("85db 00 02 eeff")  # delta 1499 -> ID 1500
        + h("85db 04 c40b72 01 01 11")  # delta 1499 -> ID 3000, TIMESTAMP_TIE = 1
        + h("00 00 00 03")  # delta 0 -> ID 3001, payload vacío, estado END_OF_GROUP
    )

    def check(self, events, keep):
        hdr = events[0]
        self.assertEqual(hdr["kind"], "subgroup_header")
        self.assertEqual((hdr["track_alias"], hdr["group"], hdr["subgroup"], hdr["priority"]), (1, 180000, 0, 0x80))
        self.assertTrue(hdr["has_properties"] and hdr["end_of_group"] and hdr["first_object"])
        objs = [e for e in events if e["kind"] == "object"]
        self.assertEqual([o["object_id"] for o in objs], [0, 1500, 3000, 3001])
        self.assertEqual([o["id_delta"] for o in objs], [0, 1499, 1499, 0])
        self.assertEqual([o["payload_len"] for o in objs], [4, 2, 1, 0])
        self.assertEqual(objs[2]["properties"][0]["name"], "TIMESTAMP_TIE")
        self.assertEqual(objs[3]["status_name"], "END_OF_GROUP")
        self.assertTrue(objs[3]["status_on_wire"])
        self.assertEqual(objs[0]["status_name"], "NORMAL")
        self.assertFalse(objs[0]["status_on_wire"])
        if keep:
            self.assertEqual(objs[0]["payload"], h("aabbccdd"))
            self.assertEqual(objs[1]["payload"], h("eeff"))
        else:
            self.assertTrue(all(o["payload"] is None for o in objs))
        return objs

    def test_whole(self):
        dec = DataStreamDecoder("moqt-18", keep_payload=True)
        self.check(dec.feed(self.HEADER + self.OBJECTS), keep=True)
        self.assertEqual(dec.finish(), [])

    def test_bytewise(self):
        dec = DataStreamDecoder("moqt-18", keep_payload=True)
        self.check(feed_bytewise(dec, self.HEADER + self.OBJECTS), keep=True)

    def test_no_payload_and_timing(self):
        dec = DataStreamDecoder("moqt-18", id_timescale=90000)
        data = self.HEADER + self.OBJECTS
        objs = self.check(dec.feed(data[:9]) + dec.feed(data[9:]), keep=False)
        # timestamp = Group ID + Object ID - TIMESTAMP_TIE [TS]
        self.assertEqual([o["timestamp_ticks"] for o in objs], [180000, 181500, 182999, 183001])
        self.assertAlmostEqual(objs[1]["timestamp_s"], 181500 / 90000)

    def test_keep_payload_per_feed(self):
        dec = DataStreamDecoder("moqt-18")
        evs = dec.feed(self.HEADER) + dec.feed(self.OBJECTS, keep_payload=True)
        self.assertEqual([e["payload"] for e in evs if e["kind"] == "object"][0], h("aabbccdd"))

    def test_consecutive_ids(self):
        # moq-cli 0.14: IDs consecutivos, delta 0 en todos. Tipo 0x10: sin propiedades.
        data = h("10 02 05 80") + h("00 01 aa") * 3
        objs = [e for e in DataStreamDecoder("moqt-18").feed(data) if e["kind"] == "object"]
        self.assertEqual([o["object_id"] for o in objs], [0, 1, 2])
        self.assertEqual([o["id_delta"] for o in objs], [0, 0, 0])

    def test_subgroup_modes(self):
        # 0x34: subgrupo explícito (modo 10) y sin prioridad (0x20).
        (hdr,) = DataStreamDecoder("moqt-18").feed(h("34 01 02 07"))
        self.assertEqual((hdr["subgroup"], hdr["priority"], hdr["subgroup_mode"]), (7, None, "EXPLICIT"))
        # 0x12: subgrupo = Object ID del primer objeto (modo 01).
        evs = DataStreamDecoder("moqt-18").feed(h("12 01 02 80 05 01 aa 00 01 bb"))
        objs = [e for e in evs if e["kind"] == "object"]
        self.assertIsNone(evs[0]["subgroup"])
        self.assertEqual([(o["object_id"], o["subgroup"]) for o in objs], [(5, 5), (6, 5)])

    def test_truncated(self):
        dec = DataStreamDecoder("moqt-18")
        dec.feed(self.HEADER + h("00 00 04 aabb"))
        (ev,) = dec.finish()
        self.assertEqual(ev["kind"], "truncated")
        self.assertEqual(ev["missing_payload"], 2)

    def test_large_payload_not_buffered(self):
        dec = DataStreamDecoder("moqt-18")
        evs = dec.feed(h("10 01 00 80") + h("00") + encode_varint(100000))
        self.assertEqual([e["kind"] for e in evs], ["subgroup_header"])
        for _ in range(9):
            self.assertEqual(dec.feed(b"\0" * 10000), [])
        self.assertEqual(len(dec.buf), 0)
        (obj,) = dec.feed(b"\0" * 10000)
        self.assertEqual((obj["object_id"], obj["payload_len"], obj["payload"]), (0, 100000, None))


class FetchStreamTest(unittest.TestCase):
    def test_fetch_stream(self):
        # FETCH_HEADER [D18 §11.4.4]: tipo 0x05, Request ID 2.
        data = h("05 02")
        # Objeto 1: flags 0x1C = Group ID Delta (0x08) | Object ID Delta (0x04) | prioridad (0x10),
        # subgrupo 0 (00). Primer objeto: grupo y objeto absolutos. Grupo 180000, objeto 0, prio 0x80.
        data += h("1c c2bf20 00 80 03 aabbcc")
        # Objeto 2: flags 0x04, mismo grupo, Object ID = anterior + delta (sin +1): 0 + 1500 (85dc).
        data += h("04 85dc 01 dd")
        # Objeto 3: flags 0x00: anterior + 1 = 1501.
        data += h("00 01 ee")
        # Objeto 4: flags 0x0C: grupo = anterior + delta + 1 = 180000 + 179999 + 1 = 360000; ID 0.
        data += h("0c") + encode_varint(179999) + h("00 00")
        # End of Non-Existent Range (0x8C, varint 808c) hasta {360000, 5}.
        data += h("808c") + encode_varint(360000) + h("05")
        evs = feed_bytewise(DataStreamDecoder("moqt-18", keep_payload=True), data)
        self.assertEqual(evs[0], {"kind": "fetch_header", "type_id": 5, "request_id": 2})
        objs = [e for e in evs if e["kind"] == "object"]
        self.assertEqual([(o["group"], o["object_id"]) for o in objs], [(180000, 0), (180000, 1500), (180000, 1501), (360000, 0)])
        self.assertEqual([o["priority"] for o in objs], [0x80] * 4)
        self.assertEqual([o["subgroup"] for o in objs], [0, 0, 0, 0])
        self.assertEqual(objs[0]["payload"], h("aabbcc"))
        self.assertIsNone(objs[0]["status"])
        end = evs[-1]
        self.assertEqual((end["kind"], end["name"], end["group"], end["object_id"]), ("end_of_range", "END_OF_NON_EXISTENT_RANGE", 360000, 5))

    def test_descending(self):
        data = h("05 00 0c 0a 00 00 0c 01 00 00")
        objs = [e for e in DataStreamDecoder("moqt-18", group_order=2).feed(data) if e["kind"] == "object"]
        self.assertEqual([o["group"] for o in objs], [10, 8])


class OtherStreamsTest(unittest.TestCase):
    def test_control_stream(self):
        # El stream de control empieza por SETUP: el tipo de stream es el del mensaje [D18 §3.4].
        payload = h("01 01 2f")
        evs = DataStreamDecoder("moqt-18").feed(h("af00") + len(payload).to_bytes(2, "big") + payload)
        self.assertEqual(evs[0]["kind"], "control_stream")
        self.assertEqual(evs[1]["message"]["type"], "SETUP")
        self.assertEqual(evs[1]["message"]["fields"]["options"][0]["value"], "/")

    def test_padding_and_unknown(self):
        evs = DataStreamDecoder("moqt-18").feed(encode_varint(0x132B3E28) + b"\0" * 5)
        self.assertEqual([e["kind"] for e in evs], ["padding_stream", "padding"])
        evs = DataStreamDecoder("moqt-18").feed(h("06 aabb"))
        self.assertEqual(evs[0]["kind"], "unknown_stream")
        self.assertEqual(evs[1]["hex"], "06aabb")

    def test_other_draft(self):
        dec = DataStreamDecoder("moqt-22")
        evs = dec.feed(h("59 01 02"))
        self.assertEqual(evs[0], {"kind": "unknown_stream", "type_id": 0x59, "draft": 22})
        self.assertEqual(evs[1]["length"], 3)
        self.assertEqual(dec.feed(h("ff"))[0]["kind"], "raw")


class DatagramTest(unittest.TestCase):
    def test_datagram(self):
        # Tipo 0x00: Object ID y prioridad presentes, sin propiedades, con payload [D18 §11.3.1].
        d = decode_datagram(h("00 01 05 02 80 aabb"), "moqt-18", keep_payload=True)
        self.assertEqual((d["track_alias"], d["group"], d["object_id"], d["priority"], d["payload"]), (1, 5, 2, 0x80, h("aabb")))
        # Tipo 0x2C: estado (0x20), Object ID 0 (0x04), prioridad por defecto (0x08). Estado 4.
        d = decode_datagram(h("2c 01 05 04"), "moqt-18")
        self.assertEqual((d["object_id"], d["priority"], d["status_name"]), (0, None, "END_OF_TRACK"))
        d = decode_datagram(h("22 01 05"), "moqt-18")
        self.assertIn("error", d)


if __name__ == "__main__":
    unittest.main()
