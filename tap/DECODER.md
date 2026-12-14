# MoQ inspector decoder

`moqt.py` (MoQ Transport), `lite.py` (moq-lite-06 and 07) and `media.py` (payloads) decode what the tap copies, as a pure library: Python 3.12 standard library only, no network or file I/O. The tap feeds each stream's bytes in the order it forwards them and gets back the messages or objects that completed. Run the tests with `python3 -m unittest discover tap/tests`.

The reference is the text of draft-ietf-moq-transport-18 and moq-dev's implementation (`rs/moq-net/src/ietf` at tag `moq-cli-v0.22.3`); every table in `moqt.py` notes where its values come from. For moq-lite the reference is `drafts/draft-lcurley-moq-lite.md` in moq-dev: at the same tag for moq-lite-07, and at commit `b51e49bae`, the last one describing it, for moq-lite-06, checked against the version gates of `@moq/net` 0.22.1 (`lite/version.js` and the encoders in `lite/`), which still speaks it. Nothing is guessed: whatever is not recognised is returned as hex, and a field that could not be read is absent, never filled in.

## Interface

- `ControlDecoder(version).feed(data) -> list[dict]` for the control stream and for each direction of a bidirectional request stream. Each message is `{"type", "type_id", "length", "fields", "hex", "offset"}`, where `hex` is the payload; `error` and `undecoded_hex` are added when the payload could not be read to the end. Every message also carries `head_hex` (its type and length) and `spans`, the byte range `[start, end)` of each field counted from the start of `head_hex`: `@type` and `@length` for the header, a field by its name (`request_id`) and an entry of a list by its path (`parameters.0`, `track_properties.1.properties.0`). A field's range is what the decoder read since the previous field; a name derived from the previous value (`*_name`) shares its range, and a value computed from several fields (a moq-lite announce path, the SETUP implementation) has none. The same holds for moq-lite messages, including the `STREAM` rows, whose `head_hex` is the stream type.
- `DataStreamDecoder(version, keep_payload=False, id_timescale=None, group_order=1).feed(data, keep_payload=None) -> list[dict]` for unidirectional streams, and `.finish()` at FIN, which reports a stream cut in the middle of an object. Events: `subgroup_header`, `fetch_header`, `object`, `end_of_range`, `control_stream` and `control` (the control stream is a unidirectional stream that starts with SETUP), `padding_stream` and `padding`, `unknown_stream` and `raw`, `truncated`. An object is emitted when its whole payload has arrived; the payload is kept only with `keep_payload`, otherwise it is skipped without buffering.
- `decode_datagram(data, version, keep_payload=False, id_timescale=None) -> dict`.
- `media.decode_cmaf(payload, trex=None)`, `media.decode_catalog(payload, compressed=None)` and `media.CatalogStream(compressed, patches)`.

`version` is the negotiated ALPN or WebTransport protocol, such as `moqt-18`.

moq-lite (`lite.py`):

- `LiteSession(version)`, with the negotiated `moq-lite-06` or `moq-lite-07`, holds what one stream needs from others: the track each Subscribe ID names, each track's TRACK_INFO and the announce stream's implicit IDs.
- `LiteBidi(session).feed(direction, data)` for both halves of a bidirectional stream. Only its opener writes the stream type, and its replies do not repeat it, so one decoder serves both directions: the first to send bytes is the opener. Messages have the same shape as `ControlDecoder`'s, plus `track` (`path/name`).
- `LiteUni(session, direction).feed(data, keep_payload=None)` and `.finish()` for unidirectional streams: SETUP, announce messages, or a group (`group_header`, one `object` per frame with `object_id` = its position, `group_end`).

## Wire format points that matter

- Every integer is draft 18's `vi64`, whose length is given by the leading one bits (1 to 9 bytes), not a QUIC varint. Control messages carry a 16-bit length.
- In a subgroup the first Object ID is sent as is and each later one as `previous + delta + 1`, so Object IDs 0, 1500, 3000 travel as deltas 0, 1499, 1499 and consecutive IDs as 0, 0, 0 (draft 18 §11.4.2; moq-dev `next_object_id`). Each object reports both `object_id` and the wire `id_delta`.
- In a FETCH stream the rule is different (draft 18 §11.4.4.1): with a Group ID Delta present, the Object ID Delta is the absolute ID; without it, the ID is `previous + delta` (no `+ 1`) or `previous + 1` when the delta is absent. Groups advance as `previous + delta + 1`, or go back with a descending GROUP_ORDER, which the caller passes as `group_order`.
- With `id_timescale` (the track's ID_TIMESCALE), objects also carry `timestamp_ticks = Group ID + Object ID - TIMESTAMP_TIE` and `timestamp_s` (draft-lcurley-moq-timestamp).
- Message Parameters have no length, so an unknown one cannot be skipped: decoding stops there and the rest of the message goes to `undecoded_hex`. Track and object properties are Key-Value-Pairs and are always walked to the end.

## Decoded on draft 18

Control messages, with all their fields: SETUP (0x2F00), GOAWAY (0x10), SUBSCRIBE (0x03), SUBSCRIBE_OK (0x04), REQUEST_UPDATE (0x02), PUBLISH (0x1D), PUBLISH_OK (0x1E, REQUEST_OK format), PUBLISH_DONE (0x0B), FETCH (0x16, standalone and both joining types), FETCH_OK (0x18), TRACK_STATUS (0x0D, SUBSCRIBE format), PUBLISH_NAMESPACE (0x06), SUBSCRIBE_NAMESPACE (0x50), SUBSCRIBE_TRACKS (0x51), NAMESPACE (0x08), NAMESPACE_DONE (0x0E), PUBLISH_BLOCKED (0x0F), REQUEST_OK (0x07) and REQUEST_ERROR (0x05, with the Redirect structure). Error and status codes are named from the draft's IANA tables.

Setup options: PATH, AUTHORIZATION_TOKEN (the Token structure; the token value is reported by length only), MAX_AUTH_TOKEN_CACHE_SIZE, AUTHORITY, MOQT_IMPLEMENTATION, and moq-dev's extension options HOP_ID, RELAY_COST, SOLICIT, HIDDEN, ACTIVE_COUNT and FLATE. Unknown options are listed with their id and value; GREASE values are labelled as such.

Message parameters: OBJECT_DELIVERY_TIMEOUT, AUTHORIZATION_TOKEN, RENDEZVOUS_TIMEOUT, SUBGROUP_DELIVERY_TIMEOUT, EXPIRES, LARGEST_OBJECT, FILL_TIMEOUT, FORWARD, SUBSCRIBER_PRIORITY, SUBSCRIPTION_FILTER (with its filter type, start and end group delta), GROUP_ORDER, NEW_GROUP_REQUEST, TRACK_NAMESPACE_PREFIX, and moq-dev's HOP_PATH (hex), ROUTE_COST, HIDDEN and ACTIVE_COUNT.

Track properties: OBJECT_DELIVERY_TIMEOUT (0x02), MAX_CACHE_DURATION (0x04), SUBGROUP_DELIVERY_TIMEOUT (0x06), LOC's TIMESCALE (0x08), IMMUTABLE_PROPERTIES (0x0B, opened and decoded), DEFAULT_PUBLISHER_PRIORITY (0x0E), DEFAULT_PUBLISHER_GROUP_ORDER (0x22), DYNAMIC_GROUPS (0x30), ACTIVE_COUNT (0x40B64), COMPRESSION (0x40B6C) and ID_TIMESCALE (0x40B70).

Object properties: LOC's TIMESTAMP (0x06, and 0x10 as moq-dev reads it), TIMESCALE (0x08), VIDEO_FRAME_MARKING (0x0A), AUDIO_LEVEL (0x0C) and VIDEO_CONFIG (0x0D), IMMUTABLE_PROPERTIES (0x0B), PRIOR_GROUP_ID_GAP (0x3C), PRIOR_OBJECT_ID_GAP (0x3E), INFLATED_SIZE (0x40B6E) and TIMESTAMP_TIE (0x40B72). Any other property is listed with its id and its value (an integer for even ids, hex for odd ones).

Data: SUBGROUP_HEADER (every valid type: subgroup ID mode, properties, end of group, default priority and FIRST_OBJECT bits), subgroup objects (ID and wire delta, properties, payload length, status), FETCH_HEADER, fetch objects (every serialization flag, End of Non-Existent Range 0x8C and End of Unknown Range 0x10C), OBJECT_DATAGRAM (every valid type) and padding streams and datagrams.

## Media

- `decode_cmaf` returns the box tree with the fields of `ftyp`/`styp`, `mvhd`, `tkhd`, `mdhd` (timescale), `hdlr`, `stsd` (sample entry format, size of video, channels and rate of audio), `mehd`, `trex`, `mfhd`, `tfhd` (including the default sample duration, size and flags and `default-base-is-moof`), `tfdt`, `trun` (per-sample duration, size, flags and composition offset, and whether each sample is a keyframe from `sample_flags`, with the source of each default: trun, first_sample_flags, tfhd or trex), `sidx`, `prft` and the size of `mdat`, plus a summary of the init segment or fragment. Other boxes appear with their type, offset and size only. Pass the `trex` of the init segment so fragments can resolve their defaults.
- `decode_catalog` returns the JSON as is, or inflated when compressed. moq-dev 0.22's hang publishes `catalog.json` as a compressed track (COMPRESSION = 1, draft-lcurley-moq-flate): each subgroup is one raw DEFLATE stream, sync-flushed per object and without the trailing `00 00 ff ff`. Only a subgroup's first object can be inflated alone; `CatalogStream` keeps the window across a subgroup's objects and applies the JSON Merge Patch deltas (RFC 7396) that follow the first object's snapshot. A relay inflates the track for a peer that did not offer FLATE in SETUP, so the same catalog can be compressed on one hop and plain on the next. `kind` tells a hang catalog (`video`/`audio`) from an MSF one (`tracks`).

## moq-lite-07 points that matter

- Integers are the same leading-ones varint as draft 18 (earlier moq-lite versions use QUIC varints and another FRAME layout, so only 07 is decoded).
- The opener's messages carry no type (the stream type says what they are: SUBSCRIBE then SUBSCRIBE_UPDATE, TRACK, TRACKS...); replies and announce messages carry a type. Every message has a length, so a field read wrongly cannot desynchronise the stream.
- A group is named by its start, its frame 0's time in the track's `Timescale`; frames carry no ID. A FRAME's timestamp delta is present except on a stream's frame 0 and when `Timescale` is 0, and its inflated size only when the track is compressed, both known only from the track's TRACK_INFO (or TRACKS_ADD). Until then a group stream is buffered undecoded; the capture retries it when the TRACK_INFO arrives.
- `ANNOUNCE_START` may copy segments of an earlier announce's path (`Path Base`, `Path Keep`); the full path is rebuilt and reported as `path`.
- Token values (SETUP `TOKEN`, AUTH) are reported by length only.

## moq-lite-06 points that matter

- Integers are QUIC varints (two length bits), not the leading-ones form.
- Announcements travel on a bidirectional stream (0x1): ANNOUNCE_REQUEST with the prefix, an untyped ANNOUNCE_OK (Hop ID, Active Count), then typed ANNOUNCE_START (suffix, hop chain, warm and cold route costs), ANNOUNCE_END and ANNOUNCE_UPDATE. The path is the requested prefix plus the suffix.
- SUBSCRIBE carries priority, max age and one span of groups and frames (end fields are value + 1, 0 = unbounded); its first reply is type 0x0 with the first group delivered (SUBSCRIBE_OK in that draft), and SUBSCRIBE_DROP has an inclusive end and an error code. TRACK_INFO is priority, max age and timescale.
- A FETCH (0x3) is answered with FRAMEs on the same stream without a header; those bytes are only counted.
- GROUP names a group by sequence. A FRAME is a zigzag-encoded signed timestamp delta, the payload size and the payload; the first frame's delta is from 0, so it is the absolute time. There is no GROUP_END: a group ends with its stream.

## Left as hex

- Every message, stream and datagram of any version other than draft 18: drafts 20 and 22 are framed (type, 16-bit length, payload hex) and named by moq-dev's message IDs, which are the same in drafts 18 to 22; draft 23 is framed with its varint length; moq-lite 01 to 05 and unknown versions are passed through as raw chunks; moq-lite datagrams and moq-lite-06 FETCH replies are only counted, and ROUTE, DEAD and DRAIN (sent only between routing relays) are left as hex.
- Unknown message types, unknown message parameters and everything after them in the message, and any bytes left over after a message's last field (`trailing_hex`).
- Unknown properties, unknown setup options, the HOP_PATH parameter and the parameters moq-dev appends to NAMESPACE with the MoQ Cluster extension.
- Unknown unidirectional stream types and datagram types, which are reported as invalid.
- Media payloads that are neither CMAF nor a catalog, and the contents of CMAF boxes not listed above.
