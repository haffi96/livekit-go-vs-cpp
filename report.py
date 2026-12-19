"""Turns the camera's sent log and the receiver's packet log into per-publisher frame results."""

import csv
import json
import re
from collections import defaultdict
from pathlib import Path

PUBLISHERS = {"go": "Go SDK", "cpp": "C++ SDK"}
FREEZE_MS = 300  # 3 missed frames at 10 fps
VIEWER_TRACK_RE = re.compile(r"Subscribed to video track: (\S+) .* from (\S+) ")
VIEWER_HEALTH_RE = re.compile(r"Decode health: received=(\d+), decoded=(\d+), keyframes_decoded=(\d+)")


def trailer(tail: bytes) -> tuple[int, int] | None:
    """(frame id, capture time) from the LKTS packet trailer at the end of a frame."""
    if tail[-4:] != b"LKTS":
        return None
    length = tail[-5] ^ 0xFF
    body = bytes(b ^ 0xFF for b in tail[-length:-5])
    fields, pos = {}, 0
    while pos + 2 <= len(body):
        tag, size = body[pos], body[pos + 1]
        fields[tag] = int.from_bytes(body[pos + 2:pos + 2 + size], "big")
        pos += 2 + size
    return (fields[2], fields[1]) if 1 in fields and 2 in fields else None


def arrived_frames(packets: list[tuple]) -> dict[int, int]:
    """frame id -> time its last missing packet arrived, for frames received whole."""
    ordered: dict[int, tuple] = {}
    previous = None
    for packet in packets:  # arrival order: unwrap the 16-bit sequence number
        seq = packet[1]
        if previous is not None:
            seq = previous + ((seq - previous + 0x8000) & 0xFFFF) - 0x8000
        previous = seq if previous is None else max(previous, seq)
        ordered.setdefault(seq, packet)
    frames: dict[int, int] = {}
    group: list[tuple] = []
    last = None
    for seq in sorted(ordered):
        if last is not None and seq != last + 1:
            group = []
        last = seq
        group.append(ordered[seq])
        arrival, _, marker, head, tail = ordered[seq]
        if not marker:
            continue
        # A frame that lost its first packets now starts mid-slice (a fragment without S bit).
        nal_type = (group[0][3][0] >> 1) & 0x3F
        whole = nal_type != 49 or bool(head and group[0][3][2] & 0x80)
        if len(group) > 1 and len(tail) < 24:  # trailer split over the last two fragments
            tail = group[-2][4] + tail[3:]
        meta = trailer(tail)
        if whole and meta:
            frames[meta[0]] = max(p[0] for p in group)
        group = []
    return frames


def percentile(values: list[float], p: float) -> float:
    return sorted(values)[min(len(values) - 1, int(p * len(values)))] if values else float("nan")


def analyse(path: Path) -> dict:
    meta = json.loads((path / "run.json").read_text())
    start, end = meta["start"] * 1e6, meta["end"] * 1e6
    sent: dict[str, list[tuple[int, int, bool]]] = defaultdict(list)
    with open(path / "sent.csv") as file:
        for row in csv.DictReader(file):
            sent[row["camera"]].append((int(row["frame_id"]), int(row["capture_us"]), row["key"] == "1"))
    packets: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    with open(path / "packets.csv") as file:
        for row in csv.DictReader(file):
            packets[row["publisher"], row["camera"]].append((
                int(row["arrival_us"]), int(row["seq"]), row["marker"] == "1",
                bytes.fromhex(row["head"]), bytes.fromhex(row["tail"])))

    reads: dict[str, dict[tuple[str, int], int]] = {}
    for publisher in meta.get("publishers", list(PUBLISHERS)):
        reads[publisher] = {}
        if not (path / f"inputs_{publisher}.csv").exists():
            raise SystemExit(f"{path.name}: {publisher} wrote no input log, so losses cannot be attributed")
        with open(path / f"inputs_{publisher}.csv") as file:
            for row in csv.DictReader(file):
                reads[publisher].setdefault((row["camera"], int(row["frame_id"])), int(row["read_us"]))
        # Both publishers must carry every camera, or they are not doing the same job.
        if silent := sorted(set(sent) - {camera for camera, _ in reads[publisher]}
                            | {c for c in sent if not packets[publisher, c]}):
            raise SystemExit(f"{path.name}: {publisher} read or delivered nothing for {', '.join(silent)}")

    result = {**meta, "publishers": {}}
    for publisher in reads:
        total = missing = not_read = undecodable = freezes = 0
        frozen_ms = 0.0
        latencies: list[float] = []
        points: list[tuple[float, float]] = []  # (capture s from start, latency ms)
        for camera, frames in sent.items():
            arrived = arrived_frames(packets[publisher, camera])
            shown_at: list[float] = []
            chain, shown = False, 0.0
            for frame_id, capture, key in frames:
                at = arrived.get(frame_id)
                # Every frame references the previous one, so after a gap nothing decodes
                # until the next keyframe.
                chain = at is not None and (key or chain)
                if chain:
                    shown = max(shown, at)
                if not start <= capture < end:
                    continue
                total += 1
                if at is None:
                    missing += 1
                    not_read += (camera, frame_id) not in reads[publisher]
                elif not chain:
                    undecodable += 1
                else:
                    shown_at.append(shown)
                    latency = (shown - capture) / 1000
                    latencies.append(latency)
                    points.append((round((capture - start) / 1e6, 2), round(latency, 1)))
            for a, b in zip(shown_at, shown_at[1:]):
                if (b - a) / 1000 > FREEZE_MS:
                    freezes += 1
                    frozen_ms += (b - a) / 1000 - 100
        seconds = meta["end"] - meta["start"]
        result["publishers"][publisher] = {
            "frames": total,
            "never_arrived_pct": 100 * missing / total,
            "not_read_pct": 100 * not_read / total,
            "lost_after_read_pct": 100 * (missing - not_read) / total,
            "undecodable_pct": 100 * undecodable / total,
            "fps": len(latencies) / seconds / len(sent),
            "p50_ms": percentile(latencies, 0.5),
            "p95_ms": percentile(latencies, 0.95),
            "max_ms": max(latencies, default=float("nan")),
            "freezes": freezes / len(sent),
            "frozen_s": frozen_ms / 1000 / len(sent),
            "points": sorted(points),
        }
    if "cpp" in reads:
        result["sender"] = sender_stats(path, start, end, reads["cpp"])
    actual = meta.get("dips_actual", {})
    if len(actual) == 2:
        result["dip_skew_ms"] = max((abs(a - b) * 1000 for a, b in zip(*actual.values())), default=0.0)
    result["viewers"] = viewer_stats(path)
    result["camera"] = camera_stats(path, start, end)
    return result


def camera_stats(path: Path, start: float, end: float) -> dict:
    """What the cameras actually sent in the window: bitrate, frame sizes and frame spacing."""
    by_camera: dict[str, list[tuple[int, bool, int]]] = defaultdict(list)
    with open(path / "sent.csv") as file:
        for row in csv.DictReader(file):
            if start <= int(row["capture_us"]) < end:
                by_camera[row["camera"]].append((int(row["capture_us"]), row["key"] == "1", int(row["bytes"])))
    keys = [size for rows in by_camera.values() for _, key, size in rows if key]
    deltas = [size for rows in by_camera.values() for _, key, size in rows if not key]
    gaps = [(b[0] - a[0]) / 1000 for rows in by_camera.values() for a, b in zip(rows, rows[1:])]
    frames = sum(len(rows) for rows in by_camera.values())
    seconds = (end - start) / 1e6
    return {
        "kbps": (sum(keys) + sum(deltas)) * 8 / 1000 / seconds / max(1, len(by_camera)),
        "key_kb": sum(keys) / max(1, len(keys)) / 1000,
        "delta_kb": sum(deltas) / max(1, len(deltas)) / 1000,
        "fps": frames / seconds / max(1, len(by_camera)),
        "gap_p50_ms": percentile(gaps, 0.5), "gap_p99_ms": percentile(gaps, 0.99),
        "gap_max_ms": max(gaps, default=float("nan")),
    }


def viewer_stats(path: Path) -> dict:
    """What each Rust SDK viewer window received and decoded, from its own log."""
    viewers = {}
    for log in sorted(path.glob("viewer-*.log")):
        text = log.read_text(errors="replace")
        track = VIEWER_TRACK_RE.search(text)
        health = VIEWER_HEALTH_RE.findall(text)
        if track and health:
            received, decoded, keyframes = map(int, health[-1])
            viewers[track[2]] = {"camera": track[1], "received": received, "decoded": decoded,
                                 "keyframes": keyframes}
    return viewers


def frames_handed_over(path: Path, start: float, end: float, reads: dict) -> tuple[int, int]:
    """(frames the C++ publisher read from the cameras, frames libwebrtc sent), between the two
    stats polls closest to the window, counted over the same interval."""
    sent: dict[str, list[tuple[int, int]]] = defaultdict(list)
    with open(path / "cpp_stats.csv") as file:
        for row in csv.DictReader(file):
            if row["camera"].startswith("mid") and row["frames_sent"]:
                sent[row["camera"]].append((int(row["time_us"]), int(row["frames_sent"])))
    polls = sorted({t for samples in sent.values() for t, _ in samples})
    before = [t for t in polls if t <= start]
    t0, t1 = (before[-1] if before else polls[0]), max(t for t in polls if t <= end)
    total = 0
    for samples in sent.values():
        at = dict(samples)
        total += at.get(t1, 0) - at.get(t0, 0)
    read = sum(1 for at in reads.values() if t0 < at <= t1)
    return read, total


def longest_silence(path: Path, start: float, end: float) -> float:
    """Longest stretch in the window over which libwebrtc's framesSent, summed over all
    cameras, did not move: the C++ publisher sent no frame at all."""
    totals: dict[int, int] = defaultdict(int)
    with open(path / "cpp_stats.csv") as file:
        for row in csv.DictReader(file):
            if row["camera"].startswith("mid") and row["frames_sent"]:
                totals[int(row["time_us"])] += int(row["frames_sent"])
    polls = [t for t in sorted(totals) if start <= t <= end]
    longest, since = 0.0, None
    for before, after in zip(polls, polls[1:]):
        if totals[after] == totals[before]:
            since = before if since is None else since
            longest = max(longest, (after - since) / 1e6)
        else:
            since = None
    return longest


def sender_stats(path: Path, start: float, end: float, reads: dict) -> dict:
    """What libwebrtc itself reports through getStats(), from the C++ publisher's stats log."""
    with open(path / "cpp_stats.csv") as file:
        estimates = [((int(row["time_us"]) - start) / 1e6, float(row["available_bps"]) / 1e6)
                     for row in csv.DictReader(file)
                     if row["available_bps"] and start <= int(row["time_us"]) < end]
    read, sent = frames_handed_over(path, start, end, reads) if reads else (0, 0)
    return {
        "longest_silence_s": longest_silence(path, start, end),
        "frames_read": read,
        "frames_sent": sent,
        "estimate_mbps": estimates,
        "min_estimate_mbps": min((e for _, e in estimates), default=float("nan")),
    }


def write(out: Path) -> None:
    runs = [analyse(path.parent) for path in sorted(out.glob("*/run.json"))]
    lines = ["Frames the camera sent during the measured window, per publisher. A frame that never "
             "arrived was either never read from the camera socket or lost after the publisher "
             "read it.", "",
             "| Run | Publisher | fps | Never arrived | of which not read from camera "
             "| of which lost after read | Undecodable | p50 ms | p95 ms | max ms "
             "| Freezes/cam | Frozen s/cam |", "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for path, run in zip(sorted(out.glob("*/run.json")), runs):
        for key, r in run["publishers"].items():
            lines.append(
                f"| {path.parent.name} | {PUBLISHERS[key]} | {r['fps']:.1f} | {r['never_arrived_pct']:.1f}% "
                f"| {r['not_read_pct']:.1f}% | {r['lost_after_read_pct']:.1f}% "
                f"| {r['undecodable_pct']:.1f}% | {r['p50_ms']:.0f} | {r['p95_ms']:.0f} "
                f"| {r['max_ms']:.0f} | {r['freezes']:.1f} | {r['frozen_s']:.1f} |")
    lines += ["", "C++ sender, from libwebrtc's getStats(). Frames read and sent are counted between "
              "the stats polls nearest the window.", "",
              "| Run | Frames read | Frames sent (framesSent) | Lowest bandwidth estimate "
              "| Longest time sending nothing |",
              "|---|---|---|---|---|"]
    for path, run in zip(sorted(out.glob("*/run.json")), runs):
        if s := run.get("sender"):
            lines.append(f"| {path.parent.name} | {s['frames_read']} | {s['frames_sent']} "
                         f"| {s['min_estimate_mbps']:.2f} Mbit/s | {s['longest_silence_s']:.0f} s |")
    lines += ["", "What the cameras sent in the window, per camera. Both publishers read these same "
              "frames.", "", "| Run | kbit/s | fps | Keyframe | Delta frame "
              "| Frame spacing p50 / p99 / max |", "|---|---|---|---|---|---|"]
    for path, run in zip(sorted(out.glob("*/run.json")), runs):
        c = run["camera"]
        lines.append(f"| {path.parent.name} | {c['kbps']:.0f} | {c['fps']:.1f} "
                     f"| {c['key_kb']:.1f} KB | {c['delta_kb']:.1f} KB "
                     f"| {c['gap_p50_ms']:.1f} / {c['gap_p99_ms']:.1f} / {c['gap_max_ms']:.1f} ms |")
    skews = [(path.parent.name, run["dip_skew_ms"]) for path, run in
             zip(sorted(out.glob("*/run.json")), runs) if run.get("dips") and "dip_skew_ms" in run]
    if skews:
        lines += ["", "Largest gap between the two links changing, per run: "
                  + ", ".join(f"{name} {skew:.0f} ms" for name, skew in skews) + "."]
    for path, run in zip(sorted(out.glob("*/run.json")), runs):
        if run["viewers"]:
            lines += ["", f"Rust SDK viewers ({path.parent.name}, whole session):", "",
                      "| Viewer | Camera | Frames received | Frames decoded | Keyframes decoded |",
                      "|---|---|---|---|---|"]
            for key, v in run["viewers"].items():
                lines.append(f"| {PUBLISHERS.get(key, key)} | {v['camera']} | {v['received']} "
                             f"| {v['decoded']} | {v['keyframes']} |")
    text = "\n".join(lines)
    (out / "report.md").write_text(text + "\n")
    (out / "report.json").write_text(json.dumps(runs))
    print(f"\n{text}\n\nWrote {out / 'report.md'}")
