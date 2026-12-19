#!/usr/bin/env python3
"""Nine H.265 cameras that send like the vehicle camera driver.

  * Frames: a 60 s loop per resolution straight out of x265 at 300 kbit/s, 10 fps, a keyframe
    every 30 frames (encode_loop.sh, run when the image is built). Frame sizes are whatever
    x265's rate control made. The cameras start 1/3 s apart, so their keyframes are spread
    evenly over each 3 s.
  * Access-unit layout: AUD, VPS/SPS/PPS (keyframes only), prefix SEI with the LKTS capture
    timestamp + frame id, one slice, suffix SEI end-of-AU marker. hev1, 4-byte lengths.
  * Frames leave every 100 ms on a fixed schedule. The capture timestamp in the SEI is the
    moment the frame is handed to the socket, so latency measured from it covers the publisher
    and the network only.
  * Delivery: queue max-size-buffers=1 leaky=downstream ! tcpserversink with the driver's
    latest-keyframe / recover-policy=keyframe / 30-32 buffer limits, one port per camera.
  * Every frame is logged to the sent log, which the report counts losses against.

Both publishers connect to the same sockets, so they get identical frames.
"""

import argparse
import csv
import json
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

from lkts import SEI_UUID, append_packet_trailer

HERE = Path(__file__).resolve().parent
FPS, GOP = 10, 30
AUD = bytes([0x46, 0x01, 0x50])
# Suffix SEI (type 40) holding only the UUID: the driver's end-of-access-unit marker.
END_OF_AU = bytes([0x50, 0x01, 5, 16]) + SEI_UUID + b"\x80"
SINK = (
    "appsrc name=src is-live=true format=time do-timestamp=true block=false "
    "caps=video/x-h265,stream-format=hev1,alignment=au "
    "! queue max-size-buffers=1 leaky=downstream "
    "! tcpserversink host=0.0.0.0 port={port} sync=false sync-method=latest-keyframe "
    "recover-policy=keyframe buffers-max=32 buffers-soft-max=30"
)


def hev1(nal: bytes) -> bytes:
    return len(nal).to_bytes(4, "big") + nal


def nal_type(nal: bytes) -> int:
    return (nal[0] >> 1) & 0x3F


def metadata_sei(capture_us: int, frame_id: int) -> bytes:
    # Same 42-byte NAL as the driver: no emulation prevention, because the trailer is XOR-ed.
    payload = SEI_UUID + append_packet_trailer(capture_us, frame_id)
    return bytes([0x4E, 0x01, 5, len(payload)]) + payload + b"\x80"


def access_unit(params: bytes, picture: bytes, capture_us: int, frame_id: int) -> bytes:
    return hev1(AUD) + params + hev1(metadata_sei(capture_us, frame_id)) + hev1(picture) + hev1(END_OF_AU)


def load_pictures(path: Path) -> list[tuple[bytes, bytes]]:
    """(framed parameter sets, slice NAL) for each picture of an x265 hev1 file.

    x265's own SEI is dropped (the driver's encoder sends none), and its IDR_N_LP slices are
    marked IDR_W_RADL like the driver's; with no leading pictures the two decode the same."""
    data, pos, pictures, params = path.read_bytes(), 0, [], {}
    while pos < len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        nal = data[pos + 4:pos + 4 + size]
        pos += 4 + size
        if 32 <= nal_type(nal) <= 34:
            params[nal_type(nal)] = nal
        elif nal_type(nal) < 32:
            if nal_type(nal) == 20:
                nal = bytes([19 << 1]) + nal[1:]
            pictures.append((b"".join(hev1(params[t]) for t in sorted(params)), nal))
            params = {}
    if len(pictures) % GOP or any((nal_type(p) == 19) != (i % GOP == 0) for i, (_, p) in enumerate(pictures)):
        raise SystemExit(f"{path.name}: expected a keyframe exactly every {GOP} pictures")
    return pictures


class Camera(threading.Thread):
    """Sends one camera's access units to its socket in fixed 100 ms slots and logs each one."""

    def __init__(self, spec: dict, base_port: int, log: csv.writer, lock: threading.Lock,
                 start: float, pictures: list[tuple[bytes, bytes]]):
        super().__init__(name=spec["name"], daemon=True)
        self.spec, self.log, self.lock = spec, log, lock
        self.start_time, self.pictures = start, pictures
        self.sink = Gst.parse_launch(SINK.format(port=base_port + spec["port"]))
        self.src = self.sink.get_by_name("src")
        self.sink.set_state(Gst.State.PLAYING)
        self.late = 0

    def run(self) -> None:
        index = 0
        while True:
            params, picture = self.pictures[index % len(self.pictures)]
            key = nal_type(picture) == 19
            slot = self.start_time + index / FPS
            if (wait := slot - time.time()) > 0:
                time.sleep(wait)
            else:
                self.late += 1
            sent_us = time.time_ns() // 1000
            unit = access_unit(params, picture, sent_us, index + 1)
            buffer = Gst.Buffer.new_wrapped(unit)
            if not key:
                buffer.set_flags(Gst.BufferFlags.DELTA_UNIT)  # lets tcpserversink find keyframes
            self.src.emit("push-buffer", buffer)
            with self.lock:
                self.log.writerow([self.name, index + 1, sent_us, int(key), len(unit), int(slot * 1e6)])
            index += 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-port", type=int, default=16500)
    parser.add_argument("--sent-log", default="/results/sent.csv")
    parser.add_argument("--cameras", type=int, default=0, help="serve only the first N cameras")
    args = parser.parse_args()

    Gst.init(None)
    specs = json.loads((HERE / "cameras.json").read_text())
    specs = specs[:args.cameras] if args.cameras else specs
    with open(args.sent_log, "w", newline="", buffering=1) as file:
        log = csv.writer(file)
        log.writerow(["camera", "frame_id", "capture_us", "key", "bytes", "slot_us"])
        epoch, lock = time.time() + 1.0, threading.Lock()
        loops = {f"{s['width']}x{s['height']}": load_pictures(HERE / f"loop_{s['width']}x{s['height']}.hev1")
                 for s in specs}
        spacing = GOP / FPS / len(specs)
        cameras = [Camera(spec, args.base_port, log, lock, epoch + i * spacing,
                          loops[f"{spec['width']}x{spec['height']}"])
                   for i, spec in enumerate(specs)]
        for camera in cameras:
            camera.start()
        Path("/tmp/serving").touch()  # container health check: the publishers start after this
        print(f"serving {len(cameras)} cameras", flush=True)
        while all(camera.is_alive() for camera in cameras):
            time.sleep(10)
            if late := {c.name: c.late for c in cameras if c.late}:
                print(f"frames sent after their slot so far: {late}", flush=True)
        raise SystemExit("a camera stopped")


if __name__ == "__main__":
    main()
