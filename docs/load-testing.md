# Load testing

The load-testing branch publishes the testbed's stream to an **external MoQ relay**, so that relays from different implementations can be loaded and compared with the same source and the same player. It is driven from the **Load campaigns** page (`/load`). For now the page configures the relay and starts and stops the load source; subscribers, load generators and campaigns are not part of the tool yet.

## Stream modes

The orchestrator runs in one of three modes, shown as `mode` in `GET /api/status`:

| Mode | Branches running | Started from |
| :--- | :--- | :--- |
| `comparison` | LL-DASH, MoQ (to the local relay) and WebRTC | Dashboard, `POST /api/start`, measurement campaigns |
| `load` | Only the load branch, publishing to the configured external relay | Load campaigns page, `POST /api/load/start` |
| `inspect` | Only the MoQ inspector branch, publishing through the tap to an external relay ([inspection.md](inspection.md)) | MoQ inspector page, `POST /api/inspect/start` |

- **The master source is the same process with the same arguments in both modes.** Its `tee` always sends a copy to UDP 5006; outside load mode nobody listens and the kernel drops those datagrams. Only the packagers change with the mode, so the encoder delay measured in one mode holds for the other. The extra output still shares the encoder process (see [architecture.md](architecture.md#master-source)): measure the encoder delay with `POST /api/trace` to confirm it costs nothing.
- **The modes exclude each other.** In load mode, the endpoints that would start the other branches (`POST /api/start`, `/api/config`, `/api/qoe/recordings`, starting, enqueuing or previewing a measurement campaign, resuming the campaign queue) return 409. Load mode does not start while a measurement campaign is running, paused or previewed.
- **Load mode survives orchestrator restarts.** It is saved with its relay and namespace in `media/load-config.json`, and the supervisor relaunches the load branch if it dies, like any other packager (`restarts.load`).
- **Stopping the load source** leaves load mode and stops the whole stream, source included. The other branches come back with **Start** on the dashboard (`POST /api/start`).
- **The stream configuration** (source, ladder, GOP, audio) is the one set on the dashboard; change it there, outside load mode.

## Publishing pipeline

```
master source ──tee──► UDP 5006 ──► tsgate.py 5006 load ──► FFmpeg -c copy (MPEG-TS → fragmented MP4)
                                                              ──► moq import fmp4 --cmaf ──► external relay
```

```bash
python3 -u tsgate.py 5006 load \
  | ffmpeg -fflags nobuffer -analyzeduration 1000000 -i pipe:0 -map 0:v -map 0:a:0 -c copy \
      -video_track_timescale 90000 -movflags +empty_moov+default_base_moof+separate_moof -frag_duration 1000 \
      -flush_packets 1 -f mp4 pipe:1 \
  | moq --connect '<relay URL>' --connect-version moq-transport-18 --broadcast '<namespace>' import fmp4 --cmaf
```

- **TS gate.** The same gate as the other branches (see [architecture.md](architecture.md#ts-gate)): it opens on an IDR, checks continuity and reports each frame's arrival and forwarding times to `trace.py` under the branch name `load`.
- **Remux to fragmented MP4, without re-encoding.** `moq-cli` publishes CMAF only from fragmented MP4 (`import fmp4 --cmaf`); `import ts` always publishes the `legacy` container. One fragment per frame and one `moof` per track (`separate_moof`), so each object carries one frame and none waits for its group to end. Fragments are cut by duration (`-frag_duration 1000`, 1 ms: each track's fragment closes when its next frame arrives), not with `frag_every_frame`: with several tracks (the ladder or audio), FFmpeg's MP4 muxer then repeats a track's `tfdt` at every keyframe and `moq-cli` stops publishing. Measured with the three-rendition ladder, no fragment leaves later with 1 ms fragments than with `frag_every_frame`. The video keeps the MPEG-TS 90 kHz timescale. The Opus audio, when `stream_audio` is on, is copied as is. Every rendition of the ladder is published.
- **Publisher.** `moq-cli` with `import fmp4 --cmaf`, which publishes each fragment whole as a CMAF object, with the init segment in the catalog. It connects offering only MoQ Transport draft 18 (`--connect-version moq-transport-18`), so the relay cannot negotiate moq-lite. This `moq-cli` is a separate binary, `moq-load`: a published release pinned with `MOQ_LOAD_CLI_VERSION` (default 0.22.3), independent of the comparison's publisher (`MOQ_CLI_*`), which it leaves untouched. Its version should belong to the same family as the external relays: `moq-cli` marks each object's time with a moq-dev extension of MoQ Transport (time in the Group and Object IDs) that changed between versions, and with a relay of another version the objects reach `@moq/watch` with timestamp 0 although the CMAF `tfdt` is right (see [limitations.md](limitations.md)). The page and `POST /api/load/start` refuse to start without `moq-load import fmp4 --cmaf`.
- **Catalog.** What `moq-cli` writes: its hang catalog and an MSF catalog (`"version": "draft-01"`), both describing CMAF tracks.
- **Network path.** The publisher connects from the orchestrator container through Docker's bridge and the host's NAT. It does **not** cross the testbed's router: the publisher → relay leg has no network emulation.

## Relay and namespace

- **Relay URL**: `https://host[:port][/path]` for WebTransport or `moqt://host[:port][/path]` for raw QUIC. Without a port, 443 is used and saved in the URL. The path is whatever the relay expects, for example its authorization root; without one the broadcast is published at the relay's root. The relay's certificate must be valid for its name: the publisher does not skip verification.
- **Namespace**: the broadcast path, fields separated by `/` (default `testbed/load.hang`). Over MoQ Transport each field is one element of the namespace tuple. The `.hang` extension tells `moq-cli` and `@moq/watch` which catalog format to use; without it `moq-cli` warns. To watch it with another client, connect to the relay URL as configured and subscribe to the whole namespace: moq-dev's relay also treats the URL path as a namespace prefix (so a client may put part of the namespace in the URL path, as moq.watch does with `https://moq.watch/<first field>/<rest>?relay=…`), but other relays, such as moqtail, do not, and then the broadcast is not found; and some, such as moxygen, refuse WebTransport sessions on any path other than the root, so their relay URL must have no path.
- Saving a new relay or namespace while the load source is publishing restarts the load branch with them.

## Page

The **Load campaigns** page (`/load`, linked from the dashboard header) shows:

- The relay and namespace, with **Save**, **Start load source** and **Stop**.
- What is published: source, frame rate, GOP, renditions and audio of the current stream configuration, and the CMAF packaging.
- The publisher: `moq-cli` version, MoQ version offered, input port, whether the master source runs, publishing since, automatic restarts and ingest anomalies.
- The last 300 lines of the branch's log (gate, FFmpeg and `moq-cli`), kept across supervisor relaunches, each marked with a `=====` line, and the exit code of each stage, to see why it is not publishing.
- **Preview** (closed by default): a separate page, `/load-preview/` (`web/load-preview/`), opened in an iframe, with a published `@moq/watch` of the same family as the external relays and the load publisher (pinned in its own `package-lock.json`, default 0.22.0), not the comparison's build. It subscribes to the saved namespace through the saved relay (`https://` only: browsers do not open raw QUIC) with the video on the left and, on the right, target latency (auto or fixed), rendition (auto or one from the catalog) and the connection state, rendition, relay estimate, applied delay, decoded and late frames, and the timestamp of the last decoded frame, which must advance in a live stream; it also shows the `@moq/watch` and `@moq/net` versions. A separate player is needed because `moq-cli` numbers the objects of a group by their time within it (0, 1500, 3000… at 90 kHz; see [limitations.md](limitations.md)): over MoQ Transport, which is what the browser speaks with relays that do not offer moq-lite, the comparison's `@moq/watch` only accepts consecutive Object IDs and kept only the first object of each group (one frame per second). The preview offers only MoQ Transport draft 18, like the publisher, so no relay can negotiate moq-lite and all are viewed with the same protocol. MoQ Transport has no PROBE, so the player gets no bandwidth estimate from the relay (shown as `--`). The player is built from `@moq/watch`'s `Player` and `Connection`, not its `<moq-watch>` element, which would cap the rendition to the video's on-screen size times `devicePixelRatio`: with no estimate and no size cap, the automatic choice is the best rendition in the catalog; another one can be chosen by hand. When the load source restarts (Start, or a supervisor relaunch), the preview reopens and its counters start from zero. It is one more subscriber of the relay, so close it during measurements. It does not measure glass-to-glass latency. In the iframe's console the player is `window.loadPreviewPlayer`.

While load mode is on, the dashboard shows a notice and does not mount its players.

## API

| Method and path | Description |
| :--- | :--- |
| `GET /api/load` | Load-branch state: `active` (load mode), `config` (`relay_url`, `namespace`), `running`, `source_running`, `stream_id`, `started_ms`, `restarts`, `anomalies`, `connect_version`, `port`, `cmaf_supported`, `publisher` (version of the load branch's `moq-cli`, `moq-load`), `stream` (renditions, audio, fps, GOP, source) and `log` (last lines) |
| `PUT /api/load/config` | Saves `relay_url` and `namespace`; while publishing, restarts the load branch with them |
| `POST /api/load/start` | Enters load mode (optional body: the configuration): stops the other packagers and publishes the current stream. Starts the master source if it was stopped, without restarting it if it runs. 409 with a measurement campaign running, paused or previewed, or without `moq-load import fmp4 --cmaf`; 422 without a relay |
| `POST /api/load/stop` | Leaves load mode and stops the whole stream, source included. Outside load mode it does nothing |

## Declared differences

What a result from the load branch must declare is listed in [limitations.md](limitations.md#load-testing-branch).
