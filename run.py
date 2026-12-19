#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///
"""Runs both publishers side by side through link scenarios and reports the difference.

    ./run.py                          every scenario, once
    ./run.py cellular_dips --repeat 3
    ./run.py cellular_dips --only cpp control: one publisher alone, same camera and link
    ./run.py cellular_dips --controls together, then each alone, in one report
    ./run.py --report results/<run>   re-analyse an existing run
    ./run.py cellular_dips --view     keep the scenario cycling and watch it in two viewers
    ./run.py rtt_spikes --cameras 1   one camera, dips scaled to match: shows the C++ stall

Needs Docker and uv. See README.md.
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import report

HERE = Path(__file__).resolve().parent
API_KEY, API_SECRET, ROOM = "devkey", "repro-only-secret-0123456789abcdef", "repro"
SETTLE_S = 30  # start-up, keyframe bursts and the bandwidth-estimate ramp are not measured
DRAIN_S = 5  # frames captured up to the end of the window get this long to arrive
VIEW_PORT = 17880  # --view only: SFU signalling, then ICE/TCP and ICE/UDP, on the host's loopback
PUBLISHERS = ("go", "cpp")
DIP_RE = re.compile(r"^(?:(\S+?)-\d+\s+\| )?link dip ([\d.]+)$", re.M)


@dataclass(frozen=True)
class Scenario:
    base: str = "none"  # "<rate> <one-way delay ms> <loss %>" on the uplink
    dip: str = ""
    dip_s: float = 0
    period_s: float = 0
    cycles: int = 0
    steady_s: float = 60

    @property
    def measured_s(self) -> float:
        return 5 + self.cycles * self.period_s if self.cycles else self.steady_s


SCENARIOS = {
    "clean": Scenario(),
    # Good link, short total outages, as in a satellite or cell handover
    "micro_blackouts": Scenario("15mbit 80 0.5", "15mbit 80 100", 0.5, 20, 4),
    # RTT jumps with no loss and no rate change
    "rtt_spikes": Scenario("15mbit 80 0.5", "15mbit 450 0.5", 2, 15, 5),
    # Uplink falls below the ~3 Mbit/s the cameras need for 3 s
    "cellular_dips": Scenario("15mbit 80 0.5", "1500kbit 400 0.5", 3, 20, 4),
}


ALL_CAMERAS = json.loads((HERE / "camera/cameras.json").read_text())
RATE_RE = re.compile(r"^(\d+)(kbit|mbit)$")


def for_cameras(scenario: Scenario, count: int) -> Scenario:
    """With fewer cameras, scales a dip's rate by count/9, so each camera keeps the same share."""
    if count == len(ALL_CAMERAS) or not scenario.dip:
        return scenario
    dip, base = scenario.dip.split(), scenario.base.split()
    kbit = {"kbit": 1, "mbit": 1000}
    rate, unit = RATE_RE.match(dip[0]).groups()
    base_rate, base_unit = RATE_RE.match(base[0]).groups()
    if int(rate) * kbit[unit] >= int(base_rate) * kbit[base_unit]:
        return scenario  # the dip does not change the rate
    scaled = round(int(rate) * kbit[unit] * count / len(ALL_CAMERAS))
    return replace(scenario, dip=" ".join([f"{scaled}kbit"] + dip[1:]))


def join_token(identity: str) -> str:
    def b64(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    claims = {
        "iss": API_KEY, "sub": identity, "nbf": int(time.time()) - 10,
        "exp": int(time.time()) + 3600 * 24,
        "video": {"roomJoin": True, "room": ROOM, "canPublish": True, "canSubscribe": True},
    }
    body = b64(b'{"alg":"HS256","typ":"JWT"}') + b"." + b64(json.dumps(claims).encode())
    return (body + b"." + b64(hmac.new(API_SECRET.encode(), body, hashlib.sha256).digest())).decode()


class Stack:
    """One docker compose run: camera, SFU, receiver and the chosen publishers."""

    def __init__(self, scenario: Scenario, out: Path, start: float, publishers: tuple[str, ...],
                 cameras: int, view: bool = False):
        self.out, self.publishers = out, publishers
        self.files = ["-f", "compose.yaml"] + (["-f", "compose.view.yaml"] if view else [])
        self.cameras = cameras
        cameras = ALL_CAMERAS[:cameras]
        rtc = {"tcp_port": 7881, "udp_port": 7882, "use_external_ip": False}
        if view:
            rtc = {"tcp_port": VIEW_PORT + 1, "udp_port": VIEW_PORT + 2, "use_external_ip": False,
                   "enable_loopback_candidate": True}
        self.env = {
            "RESULTS": str(out.resolve()), "ROOM": ROOM, "API_KEY": API_KEY, "API_SECRET": API_SECRET,
            "SFU_CONFIG": json.dumps({"port": 7880, "keys": {API_KEY: API_SECRET}, "rtc": rtc})
            .replace('"', '\\"'),
            "CPP_TOKEN": join_token("cpp"), "CAMERA_COUNT": str(len(cameras)),
            "GO_CAMERAS": ",".join(f"{c['name']}=camera:{16500 + c['port']}" for c in cameras),
            "CPP_CAMERAS": " ".join(
                f"{c['name']}=camera:{16500 + c['port']}:{c['width']}x{c['height']}" for c in cameras),
            "START_AT": f"{start:.3f}", "BASE": scenario.base, "DIP": scenario.dip,
            "DIP_S": str(scenario.dip_s), "PERIOD_S": str(scenario.period_s),
            "CYCLES": str(scenario.cycles), "VIEW_PORT": str(VIEW_PORT),
            "VIEW_PORT_TCP": str(VIEW_PORT + 1), "VIEW_PORT_UDP": str(VIEW_PORT + 2),
        }

    def compose(self, *args: str, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(["docker", "compose", *self.files, *args], cwd=HERE,
                              env={**os.environ, **self.env}, check=True, **kwargs)

    def up(self) -> None:
        services = ["sfu", "camera", "receiver"] + [f"{p}-publisher" for p in self.publishers]
        self.compose("up", "-d", "--quiet-pull", *services, stderr=subprocess.DEVNULL)

    def down(self) -> None:
        """Stops in an order that keeps every log, collects them, removes the containers."""
        try:
            # The receiver flushes its packet log, then libwebrtc prints its drop totals on teardown.
            self.compose("stop", "receiver", stderr=subprocess.DEVNULL)
            self.compose("stop", *[f"{p}-publisher" for p in self.publishers], stderr=subprocess.DEVNULL)
        finally:
            with open(self.out / "logs.txt", "w") as file:
                self.compose("logs", "--no-color", "--no-log-prefix", "cpp-publisher", stdout=file)
            with open(self.out / "go_logs.txt", "w") as file:
                self.compose("logs", "--no-color", "go-publisher", "receiver", "camera", "sfu", stdout=file)
            self.compose("down", "--timeout", "15", stderr=subprocess.DEVNULL)

    def dip_times(self) -> dict[str, list[float]]:
        """When each publisher's link actually changed, as its shaping script logged it."""
        times: dict[str, list[float]] = {}
        for publisher in self.publishers:
            text = (self.out / ("logs.txt" if publisher == "cpp" else "go_logs.txt")).read_text(errors="replace")
            times[publisher] = [float(at) for service, at in DIP_RE.findall(text)
                                if publisher == "cpp" or service == "go-publisher"]
        return times

    def write_run(self, name: str, scenario: Scenario, start: float, end: float, strict: bool) -> None:
        """Checks both links changed at the same planned times, then records the window."""
        dips = [start + 5 + i * scenario.period_s for i in range(scenario.cycles)
                if start + 5 + i * scenario.period_s < end]
        actual = self.dip_times()
        for publisher, at in actual.items():
            at = at[:len(dips)] if not strict else at
            if len(at) != len(dips) or any(abs(a - b) > 0.2 for a, b in zip(at, dips)):
                sys.exit(f"{name}: {publisher}'s link dips did not run on schedule: {at} vs {dips}")
        (self.out / "run.json").write_text(json.dumps({
            "scenario": name, "start": start, "end": end, "dips": dips, "dip_s": scenario.dip_s,
            "publishers": list(self.publishers), "cameras": self.cameras, "dip": scenario.dip,
            "dips_actual": actual}))


def run(name: str, out: Path, publishers: tuple[str, ...], cameras: int) -> None:
    scenario = for_cameras(SCENARIOS[name], cameras)
    out.mkdir(parents=True)
    start = time.time() + SETTLE_S
    stack = Stack(scenario, out, start, publishers, cameras)
    print(f"{out.name}: {SETTLE_S + scenario.measured_s + DRAIN_S:.0f} s", flush=True)
    try:
        stack.up()
        time.sleep(max(0.0, start + scenario.measured_s + DRAIN_S - time.time()))
    finally:
        stack.down()
    stack.write_run(name, scenario, start, start + scenario.measured_s, strict=True)


def stop(*_) -> None:
    """First Ctrl-C or SIGTERM: ignore any more (uv forwards the same signal) and tear down."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def viewer_commands(subscriber: str, camera: str) -> dict[str, list[str]]:
    """One LiveKit Rust SDK local_video subscriber per publisher, both on the same camera."""
    return {publisher: [subscriber, "--url", f"ws://127.0.0.1:{VIEW_PORT}", "--api-key", API_KEY,
                        "--api-secret", API_SECRET, "--room-name", ROOM,
                        "--identity", f"viewer-{publisher}", "--participant", publisher,
                        "--track-name", camera, "--display-timestamp", "--stats-in-window",
                        "--window-title", f"{report.PUBLISHERS[publisher]} publisher: {camera}"]
            for publisher in PUBLISHERS}


def view(name: str, out: Path, subscriber: str | None, camera: str, cameras: int) -> None:
    """Runs a scenario with the dips repeating until Ctrl-C, with the SFU reachable from the host.

    On exit it writes the same report as a normal run, for the time that was watched."""
    scenario = for_cameras(SCENARIOS[name], cameras)
    if scenario.cycles:
        scenario = replace(scenario, cycles=100_000)
    out.mkdir(parents=True)
    start = time.time() + SETTLE_S
    stack = Stack(scenario, out, start, PUBLISHERS, cameras, view=True)
    viewers: list[subprocess.Popen] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    stopped = time.time()
    try:
        stack.up()
        commands = viewer_commands(subscriber or "subscriber", camera)
        if subscriber:
            for publisher, command in commands.items():
                with open(out / f"viewer-{publisher}.log", "w") as log:
                    viewers.append(subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                                    env={**os.environ, "RUST_LOG": "info"}))
        else:
            print("Start the two viewers (viewer/build.sh builds the subscriber):")
            for command in commands.values():
                print("  RUST_LOG=info " + shlex.join(command))
        if scenario.cycles:
            print(f"{name}: showing {camera}. First dip in {SETTLE_S + 5} s, then every "
                  f"{scenario.period_s:g} s ({scenario.dip}, {scenario.dip_s:g} s). Ctrl-C to stop.",
                  flush=True)
        else:
            print(f"{name}: showing {camera}, no shaping. Ctrl-C to stop.", flush=True)
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        stopped = time.time()
    finally:
        for viewer in viewers:
            viewer.terminate()
        # Keep running a little, so frames captured before Ctrl-C can still arrive.
        time.sleep(max(0.0, min(DRAIN_S, stopped + DRAIN_S - time.time())))
        stack.down()
    end = stopped
    if end - start < 10:
        print(f"Stopped before the measured window. Logs in {out}")
        return
    stack.write_run(name, scenario, start, end, strict=False)
    report.write(out.parent)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("scenarios", nargs="*", help=", ".join(SCENARIOS) + " (default: all)")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", choices=PUBLISHERS,
                        help="run one publisher alone, to check the other is not affecting it")
    parser.add_argument("--controls", action="store_true",
                        help="per scenario: both publishers together, then each alone")
    parser.add_argument("--report", type=Path, metavar="DIR", help="only analyse an existing run")
    parser.add_argument("--view", action="store_true",
                        help="run one scenario until Ctrl-C with the SFU on 127.0.0.1:%d" % VIEW_PORT)
    parser.add_argument("--subscriber", metavar="BIN", default=os.environ.get("LK_SUBSCRIBER"),
                        help="with --view: the patched local_video subscriber (viewer/build.sh) "
                             "to open once per publisher (default $LK_SUBSCRIBER; without it the "
                             "commands are printed)")
    parser.add_argument("--camera", default="cam1", help="with --view: the camera both viewers show (cam1 to cam9)")
    parser.add_argument("--cameras", type=int, choices=range(1, len(ALL_CAMERAS) + 1),
                        default=len(ALL_CAMERAS), metavar="N",
                        help="run only the first N cameras (default all 9). A dip's rate is scaled "
                             "by N/9, so each camera keeps the same share of the link")
    args = parser.parse_args()
    if args.report:
        report.write(args.report)
        return
    if unknown := set(args.scenarios) - set(SCENARIOS):
        sys.exit(f"unknown scenario: {', '.join(sorted(unknown))}")
    if args.view and (len(args.scenarios) != 1 or args.only):
        sys.exit("--view takes exactly one scenario and both publishers")
    if args.view and args.camera not in [c["name"] for c in ALL_CAMERAS[:args.cameras]]:
        sys.exit(f"--camera {args.camera} is not among the first {args.cameras} cameras")
    if args.subscriber and not shutil.which(args.subscriber):
        sys.exit(f"subscriber not found: {args.subscriber}")
    out = HERE / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    build = Stack(Scenario(), Path("/tmp"), 0, PUBLISHERS, args.cameras)
    build.compose("build", "--quiet")
    if args.view:
        view(args.scenarios[0], out / f"{args.scenarios[0]}-view", args.subscriber, args.camera,
             args.cameras)
        return
    if args.controls:
        variants = [PUBLISHERS, ("go",), ("cpp",)]
    else:
        variants = [(args.only,) if args.only else PUBLISHERS]
    for repeat in range(args.repeat):
        for name in args.scenarios or SCENARIOS:
            for publishers in variants:
                suffix = f"-{publishers[0]}-only" if len(publishers) == 1 else ""
                if args.cameras < len(ALL_CAMERAS):
                    suffix += f"-{args.cameras}cam"
                run(name, out / f"{name}{suffix}-{repeat + 1}", publishers, args.cameras)
    report.write(out)


if __name__ == "__main__":
    main()
