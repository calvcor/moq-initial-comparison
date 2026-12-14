# Load testing

The load-testing branch publishes the testbed's stream to an **external MoQ relay**, so that relays from different implementations can be loaded and compared with the same source and the same player. It is driven from the **Load campaigns** page (`/load`). For now the page configures the relay, starts and stops the load source, sets by hand how many empty viewers the load generators open, and collects the relay machine's figures for each load step (below); probes and load campaigns are not part of the tool yet.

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
- **Load generators**: the target (N viewers, quality model, mean dwell, joins per second, audio, seed) with **Generate load**, **Apply changes** and **Stop load**; totals across generators (flows receiving, running and targeted, Mbit/s, frames per second per flow, the highest relative-delay p95, failures per second, the busiest generator's CPU); and one row per generator: whether it is used, connected, its machine, its share, flows, renditions, Mbit/s, fps per flow, delay p95, failures, CPU, binary version and its last log line. A disconnected generator can be removed from the registry.
- **Relay and steps**: the relay samplers (connected, relay and UDP port, the relay process found, machine, last sample, the sampler's own CPU and memory, clock offset and round trip, last upload) and the last 30 steps with their relay summary (samples received out of expected, relay CPU mean and maximum, busiest thread, memory, output Mbit/s, drops, cgroup throttling and the sampler's own CPU).
- The publisher: `moq-cli` version, MoQ version offered, input port, whether the master source runs, publishing since, automatic restarts and ingest anomalies.
- The last 300 lines of the branch's log (gate, FFmpeg and `moq-cli`), kept across supervisor relaunches, each marked with a `=====` line, and the exit code of each stage, to see why it is not publishing.
- **Preview** (closed by default): a separate page, `/load-preview/` (`web/load-preview/`), opened in an iframe, with a published `@moq/watch` of the same family as the external relays and the load publisher (pinned in its own `package-lock.json`, default 0.22.0), not the comparison's build. It subscribes to the saved namespace through the saved relay (`https://` only: browsers do not open raw QUIC) with the video on the left and, on the right, target latency (auto or fixed), rendition (auto or one from the catalog) and the connection state, rendition, relay estimate, applied delay, decoded and late frames, and the timestamp of the last decoded frame, which must advance in a live stream; it also shows the `@moq/watch` and `@moq/net` versions. A separate player is needed because `moq-cli` numbers the objects of a group by their time within it (0, 1500, 3000… at 90 kHz; see [limitations.md](limitations.md)): over MoQ Transport, which is what the browser speaks with relays that do not offer moq-lite, the comparison's `@moq/watch` only accepts consecutive Object IDs and kept only the first object of each group (one frame per second). The preview offers only MoQ Transport draft 18, like the publisher, so no relay can negotiate moq-lite and all are viewed with the same protocol. MoQ Transport has no PROBE, so the player gets no bandwidth estimate from the relay (shown as `--`). The player is built from `@moq/watch`'s `Player` and `Connection`, not its `<moq-watch>` element, which would cap the rendition to the video's on-screen size times `devicePixelRatio`: with no estimate and no size cap, the automatic choice is the best rendition in the catalog; another one can be chosen by hand. When the load source restarts (Start, or a supervisor relaunch), the preview reopens and its counters start from zero. It is one more subscriber of the relay, so close it during measurements. It does not measure glass-to-glass latency. In the iframe's console the player is `window.loadPreviewPlayer`.

While load mode is on, the dashboard shows a notice and does not mount its players.

## Load generator (`moq-loadgen`)

`loadgen/` is a Rust command-line program that loads a relay with empty viewers of the load branch's broadcast. It is built on `moq-net`, `moq-tokio` and `hang` pinned to the versions of `moq-cli` 0.22.3, the load publisher's family, and offers only MoQ Transport draft 18 by default (`--version`).

```bash
cd loadgen && cargo build --release
./target/release/moq-loadgen --url https://relay.example.org:443 --broadcast testbed/load.msf \
  --flows 50 --ramp-per-s 10 --quality "1080=0.5,720=0.25,360=0.25" --dwell-s 20 --seed 1 --duration-s 120
```

- **One flow is one viewer.** Each flow has its own UDP socket and its own QUIC connection (WebTransport with `https://`, raw QUIC with `moqt://`), so the relay sees separate clients; `--shared-socket` puts every connection on one socket instead. A flow reads the hang catalog (`catalog.json`), subscribes to one video rendition and to the audio (unless `--no-audio`), and reads every object without decoding or storing it.
- **Quality model.** `--quality` gives the fraction of time to spend on each rendition, by coded height, track name, `top` or `bottom` (normalised to 1). Each flow draws a rendition with those fractions, stays an exponential time of mean `--dwell-s` (0: never switches) and draws again. A switch subscribes to the new rendition and drops the old one once the new one delivers its first group, as a player would. `--seed` makes the sequence repeatable; without it a random seed is drawn and written in the first output line.
- **Number of flows.** `--flows` at start; a number written on standard input (one per line, optionally `flows N`) changes the target while running. Flows are opened and closed at `--ramp-per-s`, newest first when closing. A flow whose subscription fails ends and is counted; it is not replaced automatically.
- **Output.** One JSON line per `--report-ms` (default 1 s) on standard output or `--output`, after a `start` line with the parameters. Per interval: target, running, connected and receiving flows, flows per rendition, received kbit/s, video frames per second (total and per receiving flow), audio frames, video groups complete and failed, gaps (groups given up), switches, session connects, disconnects and connection failures, setup failures (broadcast not found, catalog unreadable, subscription refused), `join_frames`, `stale_frames`, the relative delay and the process's CPU and memory.
- **Relative delay, without synchronised clocks.** For each video frame, arrival time (the process's monotonic clock) minus media time (the frame's presentation timestamp); `delay_rel_ms` gives its p50, p95 and maximum in the interval minus the minimum seen by the process (`delay_min_raw_us`). It does not give the absolute latency, but it shows whether delivery falls behind. Three kinds of frames are left out of it: the first group of the process's first subscription; `join_frames`, frames older than the newest media time the process had seen when the subscription started, which is history a relay delivers on joining (some deliver more than the current group's head); and `stale_frames`, frames older than one already received on the same subscription. Frames that arrive late after the join are always included, however late.
- **Control line.** Besides a bare number, a line can be a JSON object with any of `flows`, `quality`, `dwell_s` and `ramp_per_s`. A new quality model makes every flow draw again at once (a flow whose broadcast lacks a rendition of the model keeps the old one and counts `model_errors`); invalid lines count `control_errors`.
- **Flows that end** (subscription lost, broadcast not found, model not applicable) are counted in `flow_ends` and replaced as new joins, at the ramp rate.
- **Clients and machine.** The generator's own CPU (`cpu_pct`, of one core) and memory (`rss_mb`; outside Linux, the peak) are reported so that a saturated generator can be told from a saturated relay.

## Load generators

A **load generator** is a machine running the worker agent with the `loadgen` role. It does not open Chrome: it runs `moq-loadgen` and lets the orchestrator drive it.

```bash
curl -fsSL https://testbed.example.org/api/worker/install.sh | bash -s -- --name loadgen1 --role loadgen
```

- **Installation.** The worker installer with `--role loadgen` installs Node 22 and a systemd service, `moq-loadgen-agent` (no Chrome, no display), running `scripts/campaign-worker.mjs --role loadgen` as an unprivileged user with a high open-file limit (one UDP socket per flow). It can sit next to a campaign worker on the same machine. By hand: `node scripts/campaign-worker.mjs --role loadgen --url https://testbed.example.org --name loadgen1`.
- **Binary.** The orchestrator image builds `moq-loadgen` statically (musl, for the server's architecture) and serves it with a content hash as its version. The agent downloads it to `~/.moq-loadgen/` whenever the version changes and restarts its generator with it, so a change to the generator reaches every machine with the next deployment. `--loadgen-bin PATH` uses a local binary instead (for example on macOS, for which none is served); the page shows it as `local`.
- **Heartbeat and desired state.** Every second the agent posts the generator's JSON lines (and its warnings) and receives what it should be generating: relay, namespace, MoQ version, its number of flows, quality model, dwell, ramp and seed. It starts `moq-loadgen` with `--exit-on-eof`, writes changes to flows, model, dwell or ramp on its standard input, and restarts it if the relay, the namespace, the seed, the audio choice or the binary change. With no answer from the orchestrator for 10 s it closes the generator; if the agent dies, the generator ends with its standard input.
- **Sharing N.** The orchestrator splits N evenly among the chosen generators that are connected (the remainder to the first by name), and the ramp rate likewise. A generator with no heartbeat for 5 s is disconnected and its share goes to the others at once. Each generator gets the common seed plus an offset derived from its name, so that two generators do not draw the same sequence and a generator joining or leaving does not change the others' seeds; without a seed one is drawn when the load is applied and kept.
- **When there is load.** Only while the load branch is publishing and the target is active. Leaving load mode stops the target, and so does restarting the orchestrator: the load has to be applied again.
- **Reports.** The orchestrator keeps the last two minutes of each generator's per-second reports in memory (`GET /api/load/agents/{name}/reports`); nothing is written to disk yet.

## Relay sampler and steps

A **step** is a stretch with the same load target: applying an active target opens one, and the next change (another N, another model, stopping the load, leaving load mode or restarting the orchestrator) closes it. Each step is stored in `media/load-steps/<id>/`: `step.json` (target, shares, relay, start and end, uploads and the relay summary), `loadgen.jsonl` (every generator report, with the orchestrator time it was received) and `relay-<sampler>.jsonl` (the relay samples).

The **relay sampler** is the worker agent with the `relay-host` role, running **on the relay's own machine**, so it works the same with any relay, inside a container, a virtual machine or on bare metal. Linux only.

```bash
curl -fsSL https://testbed.example.org/api/worker/install.sh | bash -s -- --name relay1 --role relay-host --relay https://relay.example.org --relay-port 443
```

- **Which process.** The one holding the relay's UDP port (`--relay-port`, default 443): the sampler finds the socket inode in the UDP tables of each network namespace and its owner in `/proc/<pid>/fd`, so it needs no knowledge of the implementation; `--relay-pid` fixes it instead. The search runs only at start and when the process disappears (then every 30 s). `--relay` names the relay the sampler belongs to (by host name): samples are requested only for steps on that relay; without it, for any.
- **What it reads, once a second.** Only small `/proc` text files: the process's CPU time, threads, resident memory and context switches (`/proc/<pid>/stat`, `status`); the queues and drops of its UDP sockets and the UDP counters of its network namespace (`net/udp`, `net/udp6`, `net/snmp`); bytes, packets and drops of its interfaces (`net/dev`); its cgroup's CPU usage, throttling, limit, memory and CPU and memory pressure (`cpu.stat`, `cpu.max`, `memory.current`, `cpu.pressure`, `memory.pressure`); the same for the root of the cgroup tree the sampler sees (the whole container in an LXC, the whole machine on bare metal); the machine's CPU, load and available memory. Every fifth sample it also reads each thread's CPU time, to see one thread saturating while the others are idle. It never reads `smaps`, never uses `perf`, `ptrace` or the relay's own metrics, and opens no connection to the relay.
- **Not getting in the relay's way.** The installer runs it as root (it reads another process's descriptors) at idle CPU and I/O priority (`CPUSchedulingPolicy=idle`, `Nice=19`, `IOSchedulingClass=idle`), optionally pinned to one core (`--cpu`). Every sample includes the sampler's own CPU and memory (`self`), shown on the page per step.
- **Upload at the end of each step.** During a step the sampler only sends a heartbeat every 10 s, with no samples: it says it is alive, which process it found and its last sample, and measures its clock offset to the orchestrator (orchestrator time minus local time at the middle of the round trip). Samples are kept in memory (2 h) and appended to hourly files in `--samples-dir` (kept 24 h), so a crash loses at most the last seconds. When a step closes, the next heartbeat answers with the upload requested (the step's span in orchestrator time); the sampler converts it to its own clock with the offset and uploads the samples in chunks. A failed upload is requested again at the next heartbeat; a step older than 23 h can no longer be requested (`expired`).
- **Times.** Each uploaded sample keeps its local time (`t_ms`) and gets `server_t_ms`, its time on the orchestrator's clock with the offset of that upload, to align it with the generator reports.
- **Summary per step** (`relay` in `step.json`): samples received and expected (one per second of the step) and coverage, process name and PIDs (more than one means the relay restarted), relay CPU (of one core), busiest thread and threads above 90 %, memory, interface Mbit/s, socket drops, UDP buffer and input errors, interface drops, cgroup throttling of the relay and of the machine or container, CPU pressure, machine CPU, minimum available memory and the sampler's own CPU.
- **In a container next to the relay** with its own cgroup namespace, the relay's cgroup path falls outside the sampler's view and its cgroup figures are empty; installed as a service on the relay's machine (or in the relay's own LXC), they are read.

## API

| Method and path | Description |
| :--- | :--- |
| `GET /api/load` | Load-branch state: `active` (load mode), `config` (`relay_url`, `namespace`), `running`, `source_running`, `stream_id`, `started_ms`, `restarts`, `anomalies`, `connect_version`, `port`, `cmaf_supported`, `publisher` (version of the load branch's `moq-cli`, `moq-load`), `stream` (renditions, audio, fps, GOP, source) and `log` (last lines) |
| `PUT /api/load/config` | Saves `relay_url` and `namespace`; while publishing, restarts the load branch with them |
| `POST /api/load/start` | Enters load mode (optional body: the configuration): stops the other packagers and publishes the current stream. Starts the master source if it was stopped, without restarting it if it runs. 409 with a measurement campaign running, paused or previewed, or without `moq-load import fmp4 --cmaf`; 422 without a relay |
| `POST /api/load/stop` | Leaves load mode and stops the whole stream, source included, and stops the load target. Outside load mode it does nothing |
| `GET /api/load/agents` | Load generators (also in `GET /api/load` as `agents`): `target`, `agents` (name, `connected`, `ip`, `info` with CPUs, memory, platform and binary version, `chosen`, `share`, `desired`, `last` report, last log lines, waiting `rivals`, `outdated`), `totals` over the fresh reports, `binary` served (`version`, `build`, `platform`, `arch`, `size`) and `timeout_s` |
| `PUT /api/load/agents/target` | Sets the target: `active`, `flows` (N), `quality`, `dwell_s`, `ramp_per_s`, `audio`, `seed` and `agents` (chosen names; empty, all). 409 if it is activated while the load branch is not publishing; 404 for an unknown generator |
| `GET /api/load/agents/{name}/reports` | That generator's last per-second reports (up to 2 min) |
| `DELETE /api/load/agents/{name}` | Removes a disconnected generator from the registry (409 while connected) |
| `POST /api/load/agents/heartbeat` | The agent's heartbeat: `name`, `agent_id`, `info` and the generator's `lines`; answers `desired` (or `null`), `binary` and `busy` if another agent holds the name |
| `POST /api/load/relay-hosts/heartbeat` | The sampler's heartbeat (every 10 s): `name`, `agent_id`, `info`, `offset_ms`, `rtt_ms`; answers `server_ms`, the `uploads` requested (`id`, `step`, `from_ms`, `to_ms` in orchestrator time) and `busy` if another sampler holds the name |
| `POST /api/load/relay-hosts/upload` | A chunk of a step's samples: `name`, `agent_id`, `upload_id`, `offset_ms`, `rtt_ms`, `last`, `samples`; with `last`, they are stored and summarised |
| `GET /api/load/relay-hosts` | Samplers, the last 30 steps with their uploads and relay summaries, and the open step (also in `GET /api/load` as `relay_hosts`) |
| `DELETE /api/load/relay-hosts/{name}` | Removes a disconnected sampler from the registry |
| `GET /api/load/steps/{id}` | A step's `step.json` |
| `GET /api/load/steps/{id}/relay/{name}` | The relay samples of a step from that sampler |
| `GET /api/load/agents/binary` | The `moq-loadgen` binary of the image (header `X-Loadgen-Version`); 404 if the image has none |

## Declared differences

What a result from the load branch must declare is listed in [limitations.md](limitations.md#load-testing-branch).
