"""Validate recorded segments pulled from a dome.

Checks every <uid>_video_YYYYmmdd-HHMMSS.mp4 under <dir>:
  - ffprobe: H.264, 640x480, ~100 frames, ~10 s duration
  - spacing between consecutive file timestamps (the Pfizer concat service expects 9-11 s)
  - optional full decode of every Nth file with ffmpeg (--decode-every N)
Prints a summary with coverage and projected GB/day.

Usage: python tools/soak_check.py --dir server_data/raw/p4d07f25 [--ffprobe PATH] [--decode-every 20]
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import shutil
import subprocess

FFBIN = r"C:\Users\pratz\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.2-full_build\bin"
NAME_RE = re.compile(r"_video_(\d{8}-\d{6})\.mp4$")


def probe(ffprobe, path):
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=codec_name,width,height,nb_read_packets,color_range,profile",
         "-show_entries", "format=duration", "-of", "json", path],
        capture_output=True, text=True)
    if out.returncode != 0:
        return None, out.stderr.strip()
    j = json.loads(out.stdout)
    s = j["streams"][0] if j.get("streams") else {}
    return {
        "codec": s.get("codec_name"),
        "w": s.get("width"),
        "h": s.get("height"),
        "frames": int(s.get("nb_read_packets", 0)),
        "range": s.get("color_range"),
        "profile": s.get("profile"),
        "duration": float(j.get("format", {}).get("duration", 0)),
    }, out.stderr.strip()


def decode_ok(ffmpeg, path):
    out = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-f", "null", "-"], capture_output=True, text=True)
    return out.returncode == 0 and not out.stderr.strip(), out.stderr.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--ffbin", default=FFBIN)
    ap.add_argument("--decode-every", type=int, default=0)
    ap.add_argument("--max-anomalies", type=int, default=40)
    args = ap.parse_args()

    ffprobe = shutil.which("ffprobe") or os.path.join(args.ffbin, "ffprobe.exe")
    ffmpeg = shutil.which("ffmpeg") or os.path.join(args.ffbin, "ffmpeg.exe")
    files = sorted(glob.glob(os.path.join(args.dir, "*_video_*.mp4")))
    if not files:
        print("no segments found")
        return

    anomalies = []
    total_bytes = 0
    total_dur = 0.0
    frames_total = 0
    prev_ts = None
    gaps = 0
    decoded = decode_fail = 0
    first_info = None

    for i, f in enumerate(files):
        name = os.path.basename(f)
        ts = dt.datetime.strptime(NAME_RE.search(name).group(1), "%Y%m%d-%H%M%S")
        size = os.path.getsize(f)
        total_bytes += size
        info, err = probe(ffprobe, f)
        if info is None:
            anomalies.append(f"{name}: ffprobe failed: {err[:120]}")
            prev_ts = ts
            continue
        first_info = first_info or info
        total_dur += info["duration"]
        frames_total += info["frames"]
        if info["codec"] != "h264" or (info["w"], info["h"]) != (640, 480):
            anomalies.append(f"{name}: unexpected stream {info}")
        if not 99 <= info["frames"] <= 101 or not 9.8 <= info["duration"] <= 10.3:
            anomalies.append(f"{name}: {info['frames']} frames, {info['duration']:.2f} s")
        if err:
            anomalies.append(f"{name}: ffprobe warnings: {err[:120]}")
        if prev_ts is not None:
            step = (ts - prev_ts).total_seconds()
            if not 9 <= step <= 11:
                gaps += 1
                anomalies.append(f"{name}: {step:.0f} s after previous file")
        prev_ts = ts
        if args.decode_every and i % args.decode_every == 0:
            ok, derr = decode_ok(ffmpeg, f)
            decoded += 1
            if not ok:
                decode_fail += 1
                anomalies.append(f"{name}: decode errors: {derr[:120]}")

    first = NAME_RE.search(os.path.basename(files[0])).group(1)
    last = NAME_RE.search(os.path.basename(files[-1])).group(1)
    span = (dt.datetime.strptime(last, "%Y%m%d-%H%M%S") - dt.datetime.strptime(first, "%Y%m%d-%H%M%S")).total_seconds() + 10
    print(f"segments      : {len(files)}  ({first} .. {last})")
    print(f"wall span     : {span / 3600:.2f} h, recorded {total_dur / 3600:.2f} h, coverage {100 * total_dur / span:.2f}%")
    print(f"frames        : {frames_total}  (expected {int(span * 10)} at 10 fps)")
    print(f"timestamp gaps: {gaps}")
    print(f"decode checks : {decoded} files, {decode_fail} with errors")
    print(f"size          : {total_bytes / 1e6:.1f} MB, avg {total_bytes / len(files) / 1e3:.1f} KB/segment, "
          f"{total_bytes * 8 / max(total_dur, 1) / 1e3:.1f} kbps, {total_bytes / max(total_dur, 1) * 86400 / 1e9:.2f} GB/day")
    if first_info:
        print(f"stream        : {first_info['codec']} {first_info['profile']} {first_info['w']}x{first_info['h']}, color_range={first_info['range']}")
    print(f"anomalies     : {len(anomalies)}")
    for a in anomalies[: args.max_anomalies]:
        print("  " + a)


if __name__ == "__main__":
    main()
