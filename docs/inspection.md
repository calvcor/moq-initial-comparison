# MoQ inspector

The MoQ inspector (`/inspect`) shows the MoQ protocol as it actually flows between a publisher, an external relay and any number of players: which version is negotiated on each leg, every control message with its fields, and, zooming in, each track's groups, objects and their content (CMAF boxes or the catalog). It is meant for understanding why implementations do or do not interoperate. **It measures nothing**: it has no latency, QoE or throughput figures, and its numbers must not be mixed with those of the comparison or the load tests.

## How it works

```
master source ─UDP 5006─► TS gate ─► [FFmpeg] ─► moq-cli <version> ──► TAP ──► external relay
                                                                        ▲
                               player (embedded or external) ───────────┘
```

- **Inspect mode** is a third stream mode, exclusive like load mode ([load-testing.md](load-testing.md)): while it is active only the inspector branch runs; DASH, MoQ, WebRTC and the load branch are stopped. It reuses the master source's UDP 5006 output.
- **Publisher**: a published moq-cli release chosen on the page. The orchestrator downloads it on demand from the moq-dev GitHub releases into `/data/inspect/moq-cli/<version>/`, reads from its `--help` which input formats (`import` subcommands and options) and MoQ versions it supports, and offers only those. Depending on the input format, an FFmpeg stage sits between the gate and moq-cli: `fmp4-cmaf` and `fmp4` remux to fragmented MP4 as the load branch does; `ts` and `ts-passthrough` pass the gate's MPEG-TS as is; `h264`/`avc3` extract H.264 Annex-B from the first video track (the highest rendition, no audio); `flv` remuxes that track to FLV. The publisher can offer all the MoQ versions it knows (the relay picks) or only one.
- **Tap** (`moq-tap` service, `tap/`): a transparent proxy written with aioquic. Every session a client opens with it is replicated towards the configured relay, and the bytes of every stream and datagram are copied unchanged in both directions while a decoder reads them on the side. Forwarding never depends on the decoder: if it fails, the error is noted and the bytes still pass.
  - **WebTransport** (`https://`): the tap opens a WebTransport session with the relay with the same path and the same `wt-available-protocols`, and returns to the client the relay's status and selected `wt-protocol`. The relay picks the version, exactly as without the tap.
  - **Raw QUIC** (`moqt://`): the MoQ version is the ALPN, and the tap has to complete the client's handshake before it can talk to the relay, so the tap picks: the client's first offered version. It then connects to the relay offering only that one. If the relay does not support it, the session fails even if the client offered others the relay supports.
  - The transport towards the relay is always the client's; only the host and port come from the configured relay URL.
- **Players**: the embedded one is a separate page, `/inspect-preview/` (`web/inspect-preview/`), with its own pinned `@moq/watch`, independent of the comparison's and of `/load-preview/`; the versions it offers are set on the page. External players (moq.watch, player.moqtail.dev or any other) are pointed at the **tap's address instead of the relay's**; their session then goes through the tap and shows up on the page. A player connected straight to the relay is not seen.

## The page

- **Chain**: relay URL, namespace, moq-cli version (with its download state), input format and offered MoQ versions; Save, Start, Restart and Stop. Start begins the capture from scratch, and so does Save while publishing (the chain restarts with the new settings and players reconnect through it); Stop keeps the capture, to be read afterwards. Restart, while inspecting, restarts the whole chain with the saved configuration: the tap closes every open session and forgets what it captured, and the master source (the video from its beginning), the gate and the publisher start again; players connected to the tap reconnect by themselves with new sessions. A namespace ending in `.hang` makes moq-cli publish hang's catalog (`catalog.json`); ending in `.msf`, MSF's (`catalog`).
- **Players**: the embedded player, with checkboxes for the versions it offers (those its `@moq/net` supports; `moq-transport-23` is a partial port the library offers only when named), and the addresses to give an external one.
- **Sessions** (left column, fixed while scrolling): the relay, the publisher session and each player session, each with its transport, the negotiated version, the offered ones and the implementations both ends announce in SETUP (`MOQT_IMPLEMENTATION` in MoQ Transport, `IMPLEMENTATION` in moq-lite). The publisher is recognised by its address (the orchestrator's container), so it is labelled even when its version is not decoded. Closed sessions are folded away.
- **The selected session** (right), in tabs:
  - control messages, in order (scrolled to the bottom, the list follows new messages; scrolled up, it stays put), with their time, direction (an arrow; the legend above the table names the two ends, such as `Player → relay` and `relay → Player`), the stream they travel on (its QUIC number on the client–tap connection, whose remainder modulo 4 tells who opened it and whether it is bidirectional, explained on hover; the tap–relay connection numbers its streams separately; in both protocols each request has its own bidirectional stream and its reply comes back on it; in moq-lite each stream also starts with its type, shown as a `STREAM` row), the track they refer to and a summary; a click shows every field and the whole message in hex, header included, with its text alongside; as in Wireshark, hovering a field highlights its bytes and hovering a byte highlights the field it belongs to (the most specific one), the type and length of the header included. Control messages carry no time of their own: the time is when the tap received the message's bytes, by the tap's clock, counted from the start of the capture (the tap starting, Start or Restart), the same origin for every session, so a message can be followed from one hop to the other (hovering shows the clock time); the Connection tab gives each session's start on the same scale;
  - tracks and objects, in adjacent columns: the track's groups, the objects of the chosen group (Object ID, the delta that travels on the wire, size, subgroup, FETCH or datagram) and the chosen object's detail (its time when the track declares `ID_TIMESCALE`, its properties and, when its content was kept, the CMAF box tree or the catalog JSON). In moq-lite a track is identified by its broadcast path and name and a frame by its position in the group; a group is named by its start (its first frame's time in the track's `Timescale`, from TRACK_INFO) in moq-lite-07 and by its sequence number in moq-lite-06; the delta column is then each frame's time difference to the previous one (Δt, signed in moq-lite-06);
  - connection: offered and selected versions, relay URL, page origin, client address, bytes each way and the CONNECT and response headers.
- What each end sends is shown as it is, including choices of the implementations: `moq-cli` 0.22 over moq-lite-06 numbers its groups with their start time (at 90 kHz) instead of 0, 1, 2…, and a moq-dev 0.22 relay sends a moq-lite-06 subscriber every frame time as 0 with a `Timescale` of 1000, so the times shown on that hop are 0.
- When the negotiated version is not decoded (moq-lite before 06, other drafts), the session says so: its messages appear as `UNKNOWN` with their size and bytes, and no tracks or objects are shown. A moq-dev relay picks moq-lite-07 for a client of the same family that offers all its versions; to see MoQ Transport instead, offer only `moq-transport-18`.
- **Publisher: command and log**, and what the chosen moq-cli supports.

## What is kept

All in memory in the tap, nothing on disk, and lost when it restarts:

- every control message (up to 5000 per session);
- the headers of up to 5000 objects per track and session;
- object content only for the first group of each track in each session, plus any group requested with **Capture next group**;
- up to 50 sessions; the oldest closed ones are forgotten first, and **Forget closed ones** clears them.

The decoder covers MoQ Transport draft 18 (control messages, setup options, parameters, track and object properties, subgroup, FETCH and datagram objects) and moq-lite-06 and 07 (setup, announce, subscribe, track, probe and goaway streams, 07's tracks and auth streams, and group streams with their frames). Anything else, including other drafts, moq-lite 01 to 05, moq-lite datagrams and the frames moq-lite-06 returns on a FETCH stream, is shown as type, length and hex or only counted; nothing is guessed. Its details are in `tap/DECODER.md`.

## Addresses and certificates

The tap listens on **4434/udp** (sessions) and **4434/tcp** (certificate fingerprint).

- **Server mode** (`SERVER_HOST`): the tap uses the server's certificate. The embedded player connects to `https://<SERVER_HOST>:4434`, and external players can too: for example `https://moq.watch/<namespace>?relay=https://<SERVER_HOST>:4434`, or `moqt://<SERVER_HOST>:4434` as the Relay URL of player.moqtail.dev. The relay URL's path is appended to the tap's address.
- **Local mode**: the tap generates a self-signed ECDSA certificate valid for 13 days at every start and serves its SHA-256 at `http://<host>:4434/certificate.sha256`. The embedded player uses an `http://` address, fetches the fingerprint and pins it, as with the local relay. External players cannot pin it and need server mode.
- The publisher connects to the tap inside the Compose network, with TLS verification disabled for that hop only.

## Limitations

- The tap adds a hop: one more QUIC connection, with its own congestion control and handshake, between each client and the relay. Timings seen through it are not those of a direct connection.
- The relay sees the server's address, not the player's, and every session as coming from the same host.
- With raw QUIC the tap, not the relay, picks the version (see above).
- A browser on a page served from a public origin that connects to a tap on a private address asks for local network access, as with any private relay.
- External players that add their own path to the relay URL send it to the tap, which forwards it unchanged; relays that only accept the root then reject the session, as they would without the tap.
- Only MoQ Transport draft 18 and moq-lite-06 and 07 are decoded in full. A moq-lite-07 group stream is read once its track's TRACK_INFO (or TRACKS_ADD) has been seen on the same session, since the frame layout depends on its `Timescale` and `Compression`; a group that ends first waits for it.

## API

| Method and path | Description |
| :--- | :--- |
| `GET /api/inspect` | Inspect-mode state: chain, chosen moq-cli and its capabilities, publisher command, tap state and the last log lines |
| `PUT /api/inspect/config` | Saves the chain; passes the relay to the tap and, while publishing, clears the tap's capture and restarts the branch |
| `POST /api/inspect/start` | Enters inspect mode (optionally with a chain in the body), clears the tap's capture and publishes through the tap |
| `POST /api/inspect/restart` | Restarts the whole chain while inspecting: tap sessions closed and capture cleared, master source, gate and publisher started again. 409 when not inspecting |
| `POST /api/inspect/stop` | Leaves inspect mode; resumes the comparison if it was running when inspect mode started, otherwise stops the whole stream |
| `GET /api/inspect/versions` | Published moq-cli releases, their download state and what each downloaded one supports (`?refresh=true` lists them again) |
| `POST /api/inspect/versions/{version}/download` | Downloads a release in the background |
| `GET /api/inspect/tap/sessions` | Sessions seen by the tap |
| `GET /api/inspect/tap/sessions/{id}` | One session: connection events and tracks with their groups |
| `GET /api/inspect/tap/sessions/{id}/messages?since=<seq>` | Its control messages after `seq` |
| `GET /api/inspect/tap/sessions/{id}/objects?track=<alias>&group=<n>&limit=<n>` | Object headers of a track (of one group), with the decoded content when it was kept |
| `POST /api/inspect/tap/sessions/{id}/capture?track=<alias>` | Keep and decode the content of that track's next group |
| `DELETE /api/inspect/tap/sessions` | Forget closed sessions; with `?all=1`, also close the open ones and clear the whole capture (what Start and Restart do) |

While inspect mode is active, the endpoints that would start other branches return **409**, as in load mode.
