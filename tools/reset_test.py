"""Hard resets in the middle of SD writes (stand-in for a power cut).

With the puller stopped, the RAM queue fills (up to its 6-segment cap, 1 minute). /api/reboot
then flushes it to SD back to back, and this script pulls EN low (serial RTS) at a random
moment inside that flush. After each reset it checks the dome comes back, and at the end it
pulls everything and validates every file, so a half-written or corrupted segment shows up.

Note: a real power cut also loses whatever is still only in RAM; this test is about SD
consistency, not about that window.

Usage: python tools/reset_test.py --host <dome> --out server_data_reset [--resets 5] [--port COM4]
Then:  python tools/soak_check.py --dir server_data_reset/raw/<uid>
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.request

import serial

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from puller import Dome, http  # noqa: E402


def status(host):
    try:
        with urllib.request.urlopen(f"http://{host}/api/status", timeout=3) as r:
            return json.loads(r.read())
    except Exception:
        return None


def wait_up(host, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = status(host)
        if st:
            return st
        time.sleep(1)
    return None


def sync_clock(dome):
    t0, m0 = time.time(), time.perf_counter()
    st = status(dome.host)
    if st:
        dome.sync_time(st, t0, time.perf_counter() - m0)
    return st


def hard_reset(port):
    with serial.Serial(port, 115200) as ser:
        ser.dtr = False     # IO0 high: normal boot
        ser.rts = True      # EN low
        time.sleep(0.1)
        ser.rts = False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--out", default="server_data_reset")
    ap.add_argument("--tz", default="UTC0")
    ap.add_argument("--port", default="COM4")
    ap.add_argument("--resets", type=int, default=5)
    ap.add_argument("--fill-segments", type=int, default=5, help="RAM segments to collect before each reboot (cap is 6)")
    args = ap.parse_args()

    dome = Dome(args.host, args.out, args.tz)
    st = wait_up(args.host)
    if not st:
        raise SystemExit("dome not reachable")
    sync_clock(dome)
    for i in range(args.resets):
        print(f"[{i + 1}/{args.resets}] collecting {args.fill_segments} segments in RAM ...")
        while True:
            st = status(args.host)
            if st and st["queue"]["ram_count"] >= args.fill_segments:
                break
            time.sleep(5)
        spilled = st["queue"]["spilled"]
        delay = random.uniform(0.3, 0.9)
        http("GET", f"http://{args.host}/api/reboot")
        time.sleep(delay)
        hard_reset(args.port)
        print(f"  reboot requested, EN pulled {delay * 1000:.0f} ms later (spilled before: {spilled})")
        st = wait_up(args.host)
        if not st:
            raise SystemExit("dome did not come back")
        time.sleep(8)       # let the boot scan finish on a small backlog
        st = status(args.host)
        q = st["queue"]
        print(f"  back: reset {st['reset_reason']}, sd_count {q['sd_count']}, tmp_recovered {q.get('tmp_recovered')}, "
              f"sd_corrupt {q['sd_corrupt']}, sd_errors {q['sd_errors']}")
        sync_clock(dome)

    print("pulling everything ...")
    idle = 0
    while idle < 3:
        before = dome.pulled
        dome.poll()
        st = status(args.host)
        q = st["queue"]
        idle = idle + 1 if dome.pulled == before and q["sd_count"] == 0 and q["ram_count"] <= 1 else 0
        time.sleep(2)
    q = status(args.host)["queue"]
    print(f"done: pulled {dome.pulled}, errors {dome.errors}, dome sd_corrupt {q['sd_corrupt']}, "
          f"tmp_recovered {q.get('tmp_recovered')}, sd_errors {q['sd_errors']}")
    print(f"now run: python tools/soak_check.py --dir {os.path.join(args.out, 'raw', dome.uid)}")


if __name__ == "__main__":
    main()
