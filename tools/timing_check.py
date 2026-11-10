"""Segment timing against the clocks: name spacing, frames per file, files per day, clock drift.

For a directory of pulled segments (<uid>_video_YYYYmmdd-HHMMSS.mp4):
  - spacing between consecutive file names (dome clock, 1 s resolution): 9 / 10 / 11 s counts
  - frames per file (from the MP4 sample table) and the stream's duration
  - sensor frame rate against the dome clock over each unbroken run (frames / name span)
  - files per day that rate implies (8640 would be exactly 10.000 s per file)
  - dome clock against the server clock: file save time (server mtime) minus name time, trend
    over the run (constant lag = latency; a slope = the two clocks drift apart)

Usage: python tools/timing_check.py --dir server_data_soak033/raw/p4d07f25 [--tz-offset-h 0]
Names are local time of the dome; --tz-offset-h converts them to UTC if the dome TZ is not UTC.
"""
import argparse
import calendar
import glob
import os
import re
import struct
import time

NAME_RE = re.compile(r"_video_(\d{8}-\d{6})\.mp4$")


def sample_count(path):
    data = open(path, "rb").read()
    i = data.find(b"stsz")
    if i < 0:
        return None
    return struct.unpack(">I", data[i + 12:i + 16])[0]


def media_duration_s(path):
    data = open(path, "rb").read()
    i = data.find(b"mdhd")
    if i < 0:
        return None
    version = data[i + 4]
    if version == 1:
        scale, dur = struct.unpack(">IQ", data[i + 24:i + 36])
    else:
        scale, dur = struct.unpack(">II", data[i + 16:i + 24])
    return dur / scale


def fit_slope(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--tz-offset-h", type=float, default=0.0)
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.dir, "*_video_*.mp4")))
    rows = []
    for p in files:
        m = NAME_RE.search(p)
        name_t = calendar.timegm(time.strptime(m.group(1), "%Y%m%d-%H%M%S")) - args.tz_offset_h * 3600
        rows.append((name_t, sample_count(p), media_duration_s(p), os.path.getmtime(p), os.path.basename(p)))

    steps = {}
    runs, run = [], [rows[0]]
    for a, b in zip(rows, rows[1:]):
        d = int(b[0] - a[0])
        steps[d] = steps.get(d, 0) + 1
        if 9 <= d <= 11:
            run.append(b)
        else:
            runs.append(run)
            run = [b]
    runs.append(run)

    frames = [r[1] for r in rows]
    durs = [r[2] for r in rows]
    print(f"files: {len(rows)}  ({rows[0][4]} .. {rows[-1][4]})")
    print("name spacing (s): " + ", ".join(f"{k}: {v}" for k, v in sorted(steps.items())))
    print(f"frames per file: " + ", ".join(f"{f}: {frames.count(f)}" for f in sorted(set(frames))))
    print(f"stream duration per file: min {min(durs):.3f} s, max {max(durs):.3f} s")

    total_frames = total_span = 0
    for r in runs:
        if len(r) < 30:
            continue
        span = r[-1][0] - r[0][0]           # name time from the first to the last file of the run
        fr = sum(x[1] for x in r[:-1])      # frames recorded over that span
        total_frames += fr
        total_span += span
        print(f"run {r[0][4][-19:-4]} .. {r[-1][4][-19:-4]}: {len(r)} files, {span:.0f} s, "
              f"{fr / span:.5f} fps by dome clock")
    if total_span:
        fps = total_frames / total_span
        per_file = 100 / fps
        print(f"sensor rate vs dome clock: {fps:.5f} fps ({(fps / 10 - 1) * 1e6:+.0f} ppm); "
              f"a 100-frame file spans {per_file:.4f} s; {86400 / per_file:.1f} files/day "
              f"({86400 / per_file - 8640:+.1f} vs 8640)")

    # Dome clock vs server clock: save time on the server minus the end of the segment by name.
    # Files saved late (an outage backlog) say nothing about the clock: keep the live ones only.
    # Per run: a reboot changes where the segments end relative to the server's polls, which a
    # single fit would read as a trend.
    for r in runs:
        if len(r) < 30:
            continue
        lag_all = [x[3] - (x[0] + x[2]) for x in r]
        floor = sorted(lag_all)[len(lag_all) // 10]
        if floor > 60:
            print(f"run {r[0][4][-19:-4]}: every file saved a minute or more late (backlog), no clock trend")
            continue
        live = [(x[3], l) for x, l in zip(r, lag_all) if l < floor + 3]
        if len(live) < 30:
            continue
        slope = fit_slope([x for x, _ in live], [l for _, l in live])
        print(f"run {r[0][4][-19:-4]}: server save time minus segment end (dome clock), {len(live)} live files "
              f"({len(r) - len(live)} backlog left out): median {sorted(l for _, l in live)[len(live) // 2]:+.2f} s, "
              f"trend {slope * 1e6:+.1f} ppm ({slope * 86400:+.2f} s/day; + = dome clock slower than the server)")


if __name__ == "__main__":
    main()
