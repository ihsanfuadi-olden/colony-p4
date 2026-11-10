"""Recording before the clock is valid, across resets (no server, then the server returns).

A hard reset through the EN line also clears the chip's clock, like a power cut. Sequence:
  boot A: reset, no server for --minutes (segments beyond the 6-segment RAM cap go to unsync/A/)
  boot B: reset again, still no server (A never had valid time: its files cannot be named)
  then:   puller starts, sets the clock; B's files are named exactly and pulled into raw/,
          A's files are pulled into unsync/<uid>/ for review
Checks the counts the dome reports at each step and the files the puller wrote.

Usage: python tools/presync_test.py --host <dome> --out server_data_presync [--minutes 2] [--port COM4]
"""
import argparse
import glob
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from puller import Dome  # noqa: E402
from reset_test import hard_reset, status, wait_up  # noqa: E402


def show(label, st):
    q = st["queue"]
    print(f"{label}: time valid {st['time']['valid']}, ram {q['ram_count']} (unnamed {q['ram_unnamed']}), "
          f"backlog {q['sd_count']}, unsync {q['sd_unsync']} + pending {q['sd_unsync_pending']}, spilled {q['spilled']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--out", default="server_data_presync")
    ap.add_argument("--tz", default="UTC0")
    ap.add_argument("--port", default="COM4")
    ap.add_argument("--minutes", type=float, default=2.0)
    args = ap.parse_args()

    for boot in ("A", "B"):
        hard_reset(args.port)
        time.sleep(3)
        st = wait_up(args.host)
        if not st:
            raise SystemExit("dome did not come back")
        if st["time"]["valid"]:
            raise SystemExit("clock survived the EN reset; this test needs an invalid clock")
        print(f"boot {boot}: recording without a server for {args.minutes} min ...")
        time.sleep(args.minutes * 60)
        show(f"boot {boot} end", status(args.host))

    dome = Dome(args.host, args.out, args.tz)
    print("server back: puller running ...")
    t0 = time.time()
    idle = 0
    while time.time() - t0 < 600 and idle < 5:
        before = dome.pulled
        dome.poll()
        st = status(args.host)
        q = st["queue"]
        done = q["sd_count"] == 0 and q["sd_unsync"] == 0 and q["sd_unsync_pending"] == 0 and q["ram_count"] <= 1
        idle = idle + 1 if done and dome.pulled == before else 0
        time.sleep(2)
    show("after pulling", status(args.host))
    raw = glob.glob(os.path.join(args.out, "raw", dome.uid, "*_video_*.mp4"))
    unsync = glob.glob(os.path.join(args.out, "unsync", dome.uid, "*.mp4"))
    print(f"server: {len(raw)} named segments in raw/, {len(unsync)} unnameable in unsync/ (expected: boot A's spills)")
    print(f"next: python tools/soak_check.py --dir {os.path.join(args.out, 'raw', dome.uid)}")


if __name__ == "__main__":
    main()
