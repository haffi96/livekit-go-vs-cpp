# LiveKit Go vs C++ publisher repro

Publishes the same nine pre-encoded H.265 cameras through the LiveKit Go SDK and the LiveKit C++
SDK at the same time, over identical emulated uplinks, and compares what reaches a subscriber.

```
                        ┌─ go-publisher  ─[netem]─┐
camera (9 TCP sockets) ─┤                         ├─ livekit-server ─ receiver
                        └─ cpp-publisher ─[netem]─┘
```

Run it (needs Docker and [uv](https://docs.astral.sh/uv/); no sudo. Only `--view` opens host ports):

```
./run.py                            # every scenario once, about 8 minutes
./run.py cellular_dips --repeat 3
./run.py rtt_spikes --cameras 1     # one camera: the quickest way to see the C++ stall (most runs)
./run.py --report results/<run>     # re-analyse

# Watch Go and C++ side by side in the Rust viewer (build it once with viewer/build.sh)
./run.py cellular_dips --view --subscriber viewer/rust-sdks/target/release/subscriber
```

The scripts run through `uv run --script`, which fetches a suitable Python if needed. They use only
the standard library. `uv run run.py ...` works too.

Results go to `results/<time>/report.md`, with the raw packet, stats and publisher logs beside it.

To build the viewer and watch it live, see [Watching it live](#watching-it-live).

## What each part is

| Part | What it is | Details that matter |
|---|---|---|
| `camera/` | GStreamer simulation of a vehicle H.265 camera driver | x265 at 300 kbit/s, hev1, one slice per picture, 10 fps, IDR every 30 frames, LKTS SEI, suffix-SEI end marker, `tcpserversink` with the driver's settings |
| `go/cmd/publisher` | LiveKit Go SDK publisher (pion) | `NewLocalReaderTrack` per camera with packet trailer, single-slice flush and length-prefixed framing. No `WithPacer` |
| `cpp/` | LiveKit C++ SDK publisher (libwebrtc) | Stock SDK 1.13.1 release, `EncodedVideoSource`, `PreEncoded`, 2 Mbit/s / 30 fps limits, 33 ms burst spacing, access units from `cpp/framer.h`. `takeFeedback()` is polled and logged only. No field trials |
| `go/cmd/receiver` | Measurement subscriber | Logs RTP arrival. No jitter buffer or decoder, so it measures the senders, not a player |

## Publisher settings

Each publisher copies a publisher in real use with this camera stream, from reading the TCP socket
to handing frames to the SDK.

| | Go publisher | C++ publisher |
|---|---|---|
| SDK | Same `server-sdk-go`, `protocol` and `pion/webrtc` versions (`go/go.mod`) | Same release, 1.13.1, but its Ubuntu 24.04 build rather than 22.04 |
| Logging | LiveKit at info, pion at error | SDK at warn, `RUST_LOG` unset, so libwebrtc logs only warnings |
| Room | One participant for all nine cameras. Auto-subscribe off, region discovery off | One participant for all nine cameras. Auto-subscribe off, two peer connections (the SDK default is one) |
| Camera socket | A probe connection at startup, then dial on the reader track's first read | Non-blocking connect with a 1 s timeout, 1 MiB receive buffer, `TCP_NODELAY`, poll every 200 ms and drain the socket on each wake-up. Every track is published before any socket opens |
| Framing | The SDK's reader track: length-prefixed input, single-slice flush, packet trailer from the LKTS SEI. No frame duration or NAL size limit | `cpp/framer.h`: hand over each access unit as soon as its slice arrives, drop the suffix SEI and anything before the first keyframe. Checked byte for byte against the framer it copies, with random TCP read sizes and joins on a keyframe and mid-GOP |
| Publishing | Name, camera source, user timestamp and frame id. No dimensions, no `WithPacer`, PLI logged only | `PreEncoded` H.265, no simulcast, 2 Mbit/s / 30 fps, `MaintainFramerateAndResolution`, user timestamp and frame id. 33 ms minimum spacing and monotonic capture times at least 1 ms apart. Frame metadata only when the SEI has it |
| Feedback | None | `getStats()` and `takeFeedback()` every 2 s, logged only |

Left out of both: reconnecting after a camera socket closes (the camera never closes one here),
telemetry export and shutdown ordering. The C++ publisher being copied is part of a larger
application that also sends data messages from the same participant; the Go one sends only video.
Both publishers here send only video.

## The simulated camera

`camera/camera.py` sends nine cameras, `cam1` to `cam9` (`camera/cameras.json`), or the first N
with `--cameras N`. `cam2`, `cam3`, `cam8` and `cam9` are 1920x1536; the rest are 1920x1080.

- **Frames:** a 60 s loop per resolution, straight out of `x265enc` at 300 kbit/s with no changes
  afterwards. `camera/encode_loop.sh` makes it when the image is built. That comes to about
  290 kbit/s per camera: keyframes about 11 KB, deltas about 3.4 KB.
- **Keyframes:** every 30 frames. The cameras start 1/3 s apart, so keyframes are spread evenly
  over each 3 s.
- **Picture:** a moving ball with the loop time drawn large across it, so a frozen viewer is easy
  to see. The 1080p cameras share one loop and the 1536p cameras another; the network does not
  care that the pictures are the same.

Each camera is one pipeline:

```
appsrc (hev1, au) ! queue max-size-buffers=1 leaky=downstream
  ! tcpserversink sync=false sync-method=latest-keyframe recover-policy=keyframe
                  buffers-max=32 buffers-soft-max=30
```

- **Timing:** a frame every 100 ms on a fixed schedule. The report gives the measured spacing for
  every run (p50 100.0 ms, p99 about 102 ms).
- **Capture timestamp:** the moment the frame is handed to the socket. Latency measured from it
  covers the publisher and the network only.
- **Sent log:** every frame goes into `sent.csv`, which the report counts losses against.

Each access unit is laid out as the driver writes it:

| Keyframe | Delta frame |
|---|---|
| AUD, VPS, SPS, PPS, prefix SEI, IDR_W_RADL slice, suffix SEI | AUD, prefix SEI, TRAIL_R slice, suffix SEI |

- The prefix SEI is a 42-byte `user_data_unregistered` NAL: a UUID and an LKTS packet trailer with the
  capture timestamp and frame id (`camera/lkts.py`). The trailer is XOR-ed, so it needs no emulation
  prevention. It is how the receiver and the viewers know which frame arrived and how late.
- The 21-byte suffix SEI holds only the UUID. It marks the end of the access unit.
- x265's own SEI is dropped and its IDR_N_LP slices are marked IDR_W_RADL, as the driver's encoder
  writes them. With no leading pictures the two decode the same.

Why the encode is done once rather than live: on this setup x265 takes about 70 ms of CPU per
1080p frame, so nine live encoders cannot keep to 100 ms and frames go out late.

## Is it a fair comparison?

| Requirement | How it is met | How it is checked |
|---|---|---|
| Same GStreamer pipeline | One camera container. Each camera is one `appsrc ! queue ! tcpserversink`, and both publishers connect to that same sink, so they get the same buffers | Each publisher logs the frame id of every access unit it reads from the socket (`inputs_go.csv`, `inputs_cpp.csv`). The report splits every lost frame into "not read from camera" and "lost after read", and refuses a run where a publisher has no input log or is missing a camera |
| Same network | Each publisher sits behind its own copy of the same emulated link: same script, same parameters, same planned change times | Each link logs the `tc` configuration it applied and the time of every change. `run.py` stops if a change is more than 0.2 s off schedule, and the report gives the largest gap between the two links changing |
| Running together | Both publishers run at the same time, on the same camera, SFU and host | `--controls` also runs each publisher alone, to show neither is affecting the other |
| Rust viewer showing both | `--view` opens the LiveKit Rust SDK `local_video` subscriber once per publisher, both on the same camera | The view session ends with the same report, plus what each viewer received and decoded |

Why two identical links rather than one shared link: on a shared bottleneck, the Go publisher's
unpaced traffic would fill the queue that the C++ bandwidth estimator reacts to. The C++ result
would then partly measure the Go publisher. On a real uplink only one of them would run, so each
gets its own copy here.

What still differs between the two publishers, on purpose:

- **SDK:** pion with no congestion control or pacing (Go), and libwebrtc with GoogCC, its pacer
  and congestion-window frame dropping (C++). This is what the comparison is about.
- **C++ application settings:** 2 Mbit/s / 30 fps encoding limits, `MaintainFramerateAndResolution`,
  and 33 ms minimum spacing for frames that arrive back to back.
- **Go application settings:** the reader track's packet trailer, single-slice flush and
  length-prefixed framing, and no `WithPacer`.

## Scenarios

Only the publisher-to-SFU direction is shaped. All but `clean` start from 15 Mbit/s, 80 ms one way,
0.5% loss. Set them in `run.py`.

| Scenario | Repeated change |
|---|---|
| `clean` | None, no shaping |
| `micro_blackouts` | 0.5 s with no packets at all, every 20 s |
| `rtt_spikes` | 450 ms one way for 2 s, every 15 s |
| `cellular_dips` | 1.5 Mbit/s and 400 ms for 3 s, every 20 s |

These are presets, not a recording of a real satellite or cellular link. `run.py` checks that each
change was applied on schedule and stops if one drifted by more than 0.2 s.

## Reading the report

- **Never arrived**: frames the camera sent that the receiver never got whole. Split into **not read
  from camera** (the publisher never read it from the socket) and **lost after read** (the
  publisher read it, and it was dropped in the publisher or lost on the link).
- **Undecodable**: arrived, but an earlier frame in the same GOP is missing.
- **Latency**: from the camera's capture timestamp to the frame being complete and decodable at the
  receiver. All containers share one clock. Only frames that were shown count, so a publisher that
  drops frames gets no latency penalty for them.
- **Freezes**: gaps over 300 ms between shown frames. **fps**, freezes and frozen time are per camera.
- **C++ sender stats**: from libwebrtc's `getStats()`, which the C++ publisher writes to
  `cpp_stats.csv`. Frames the publisher read against libwebrtc's own `framesSent` over the same
  interval, the lowest bandwidth estimate, and the longest time over which `framesSent` did not
  move at all.
- **Camera**: what the cameras actually sent in the window: bitrate, keyframe and delta sizes, and
  the spacing between frames.

## Results

Latest: two repeats of each dip scenario, both publishers running together with the settings in
[Publisher settings](#publisher-settings):

| Scenario | Go SDK | C++ SDK |
|---|---|---|
| `cellular_dips` | 10 fps, 0% never arrived, p50 83 ms, p95 1.2 s | 5.8–6.2 fps, 38–42% never arrived, p50 1.1–1.3 s, p95 2.0–2.5 s |
| `rtt_spikes` | 10 fps, 0%, p50 83 ms, p95 454 ms | 7.5–8.1 fps, 19–25%, p50 0.5–0.8 s, p95 1.4–2.0 s |

Every lost frame was again lost after the publisher read it. One `cellular_dips` run had the C++
publisher send nothing for 16 s before it recovered. With two runs each, the higher C++ loss in
`cellular_dips` (38–42% against 19–25% before) is not yet shown to be more than run-to-run
variation.

**Fewer cameras** (`--cameras N`, two repeats each, both publishers together; `cellular_dips`
dips to 167 kbit/s for one camera and 500 kbit/s for three, the same share per camera as
1.5 Mbit/s for nine; `rtt_spikes` does not change the rate):

| Cameras | Scenario | Go SDK | C++ SDK | C++ longest time sending nothing |
|---|---|---|---|---|
| 1 | `cellular_dips` | 10 fps, 0% never arrived | 67–91% never arrived | 16 s, 74 s |
| 1 | `rtt_spikes` | 10 fps, 0% | 50–92% | 28 s, 70 s |
| 3 | `cellular_dips` | 10 fps, 0% | 81–92% | 56 s, 76 s |
| 3 | `rtt_spikes` | 10 fps, 0% | 45–92% | 28 s, 72 s |

With one or three cameras the C++ publisher stalled in all eight runs, at the first dip or spike:
its bandwidth estimate fell to 0.05–0.74 Mbit/s and stopped changing, and `framesSent` stopped.
In five runs it had not recovered when the run ended. A ninth run (one camera, `rtt_spikes`) gave
Go 0% and C++ 41% never arrived but no stall longer than 2 s, so the stall is likely rather than
certain. With nine cameras the same scenarios give steady frame drops, and the stall is rare.
Nine cameras is the default because the vehicle has nine; `--cameras 1` is the smallest setup
that shows the stall.

The rest of this section comes from earlier runs, before the current logging and socket handling.
Those runs turned on part of libwebrtc's debug log in the C++ publisher, which this repo no longer
does.

`--controls`, two repeats: each scenario with both publishers together, then each alone (ranges
across repeats). In every run, every frame lost by either publisher was lost after the publisher
had read it from the camera; neither publisher missed a frame at the camera socket.

| Scenario | Run | Go SDK | C++ SDK |
|---|---|---|---|
| `cellular_dips` | Together | 10 fps, 0% never arrived, p50 83–84 ms, p95 1.2 s | 7.5–8.1 fps, 19–25% never arrived, p50 1.35–1.38 s, p95 1.8 s |
| `cellular_dips` | Alone | 10 fps, 0–0.1%, p50 84 ms, p95 1.2 s | 7.7–8.1 fps, 19–23%, p50 1.38–1.40 s, p95 1.7–1.8 s |
| `rtt_spikes` | Together | 10 fps, 0%, p50 83–84 ms, p95 454 ms | 7.5–8.4 fps, 16–25%, p50 434–669 ms, p95 1.4–1.9 s |
| `rtt_spikes` | Alone | 10 fps, 0%, p50 84 ms, p95 454 ms | 7.9 fps, 21%, p50 496 ms, p95 1.9 s (one run; the other stalled, below) |

- **Where C++ loses frames:** over the same interval libwebrtc's `framesSent` is 60–83% of the frames
  the C++ publisher read. The missing frames never left the publisher.
- **Running together:** each publisher alone falls in the same range as when both run, so neither
  is affecting the other. With two repeats, a small effect cannot be ruled out.
- **Same link:** the two links changed within 2 ms of each other in every run.

**One C++ stall.** In one `rtt_spikes` run with the C++ publisher alone, the C++
publisher stopped sending entirely during the second RTT spike and did not recover for the remaining
64 s: 77% of frames never arrived. It kept reading frames from the camera, and the link was back to
an 80 ms RTT, but:

- libwebrtc's GoogCC logged nothing more after the spike, and its bandwidth estimate stayed fixed at
  2.26 Mbit/s;
- every stream reported `encode_fps: 0` and `media_bps: 0` with 9–10 fps going in, and libwebrtc
  counted 2946 congestion-window drops;
- the SFU's receiver reports showed no new packets, and every track's keyframe request stayed set.

That looks like the congestion window filling during the spike, with no feedback ever arriving to
empty it.

It happened again in the first live `--view` session of `cellular_dips`, with both publishers
running: about 45 s in, after the second bandwidth dip, the C++ publisher stopped sending for the
remaining 108 s (85% of frames never arrived, 5355 congestion-window drops), with the same
signature. The Go publisher lost nothing over the same window, and its viewer decoded 1601 frames to
the C++ viewer's 433.

With nine cameras that is 2 stalls that never recovered in 25 C++ runs, plus one 16 s stall that
recovered. With one or three cameras it happened in 8 of 9 runs (see **Fewer cameras** above).
`report.md` shows it as "Longest time sending nothing".

From the earlier three-repeat matrix (both publishers together, before input logging was added):

| Scenario | Go SDK | C++ SDK |
|---|---|---|
| `clean` | 10 fps, p95 2 ms | Same |
| `micro_blackouts` | 10 fps, p95 261 ms, about 8 freezes per camera | 10 fps, p95 207–232 ms, about 4 freezes per camera |

- **Startup:** in every scenario the C++ publisher's first frame arrives about 3 s (one GOP) after the Go
  publisher's.
- **Logging:** the latest runs, with libwebrtc logging only warnings, give the same pattern (see
  the top of this section), so the debug log was not the cause.

What libwebrtc's debug log showed in those earlier runs:

- **Frame drops:** when bytes in flight pass the congestion window, `VideoStreamEncoder` drops a frame
  (`WebRTC.Video.DroppedFrames.CongestionWindow`, 627–1144 per `cellular_dips` run).
- **Held frames:** the passthrough encoder then holds every later delta frame until the next keyframe,
  because the reference chain is broken. That is about four lost frames per window drop.
- **Backlog:** the pacer sends at 1.1× a GoogCC estimate that falls to 0.3–0.4 Mbit/s. The resulting
  backlog of about 1 s does not clear before the next dip.

The Go SDK has no bandwidth estimate, no frame dropping and, without `WithPacer`, no pacing. Every frame
is sent when it arrives, and loss is repaired by NACK.

## Watching it live

`--view` runs one scenario with its dips repeating until Ctrl-C, and makes the SFU reachable from
the host so you can watch both publishers in the LiveKit Rust SDK's `local_video` subscriber (a
libwebrtc receiver with a normal jitter buffer and VideoToolbox / hardware decode).

Build the viewer once:

```
viewer/build.sh                                        # clones livekit/rust-sdks
RUST_SDKS_SRC=~/code/rust-sdks viewer/build.sh         # or from a local checkout
```

It checks out a pinned rust-sdks commit and applies one patch, `viewer/viewer.patch`, which adds three
options. Nothing else in the viewer changes.

- `--track-name`: both viewers show the same camera. The viewer unsubscribes from every other
  track, so it decodes only that one stream.
- `--window-title`: names each viewer's window after its publisher, so the Go and C++ windows can
  be told apart.
- `--stats-in-window`: draws the viewer's stats in a panel above the video, instead of in a second
  window.

Then start the scenario and both viewers:

```
./run.py cellular_dips --view --subscriber viewer/rust-sdks/target/release/subscriber
./run.py rtt_spikes --view --subscriber ...                          # another scenario
./run.py cellular_dips --view --camera cam8 --subscriber ...         # another camera
```

![The C++ and Go viewers side by side during cellular_dips](docs/view-live.png)

A `cellular_dips` session, C++ on the left and Go on the right, both showing `cam1`. The C++
picture is 1.4 s behind (its clock reads 29.6 s against Go's 31.0 s): its frame took 1249 ms from
capture to receive, against 85 ms for Go, and it is running at 8.6 fps against Go's 10.

- **Windows:** one per publisher, `Go SDK publisher: cam1` and `C++ SDK publisher: cam1`. Each
  shows the video with a stats panel above it: codec, resolution, fps and bitrate, plus frame id and
  capture-to-receive latency for the frame on screen. Drag the panel's bottom edge to resize it. The
  windows open on top of each other, so drag them side by side. Without `--subscriber`, the two
  viewer commands are printed for you to run.
- **What to watch:** both video windows show the same camera, with the loop clock drawn large across
  it. When a dip hits, the C++ window's clock stops or jumps while the Go window's keeps running. In
  the stats panels, the C++ fps falls and its latency climbs.
- **Timing:** the first dip comes 35 s after start, then one every period (20 s for
  `cellular_dips`, 15 s for `rtt_spikes`). The terminal prints the schedule.
- **Report:** after Ctrl-C you get the same report as a normal run, covering the time you watched,
  plus each viewer's received and decoded frame counts.
- **Ports:** the SFU is published on `127.0.0.1` only (17880 signalling, 17881 ICE/TCP, 17882 ICE/UDP),
  and also offers a loopback ICE candidate. The publishers still use 172.31.77.10 and their
  shaped links. The viewers' downlink is not shaped.

## Limits

- The camera feeds frames with no encode delay, so absolute latency is lower than on a real camera.
- Both publishers share one SFU and one host, but each has its own emulated link.
- Latency compares a capture time stamped in the camera container with arrival in another container
  (normal runs) or on the Mac (viewers). Docker Desktop keeps the VM clock in step with the Mac, but
  viewer latencies can be off by a few milliseconds in absolute terms. The offset is the same for
  both windows.
- The C++ publisher runs with the SDK's stock logging (warnings only), so the report shows that
  libwebrtc did not send frames (`framesSent`), but not its reason for each one.
