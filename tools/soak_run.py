"""Soak test: run the puller for hours with scripted faults, logging device health.

Timeline (minutes from start, configurable):
  outage   puller stops pulling for --outage-min (server down); >5 min forces SD spillover
  reboot   soft reboot via /api/reboot (clock should survive; queue on SD should be kept)
Every minute it records /api/status to <out>/soak_status.jsonl.

Usage: python tools/soak_run.py --host 169.254.100.2 --out server_data --hours 5
Then:  python tools/soak_check.py --dir server_data/raw/<uid> --decode-every 30
"""
import argparse
import json
import logging
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from puller import Dome, get_json  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="169.254.100.2")
    ap.add_argument("--out", default="server_data")
    ap.add_argument("--tz", default="UTC0")
    ap.add_argument("--hours", type=float, default=5)
    ap.add_argument("--outage-at-min", type=float, default=60)
    ap.add_argument("--outage-min", type=float, default=15)
    ap.add_argument("--reboot-at-min", type=float, default=150)
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(os.path.join(args.out, "soak.log"))])
    dome = Dome(args.host, args.out, args.tz)
    start = time.time()
    end = start + args.hours * 3600
    outage = (start + args.outage_at_min * 60, start + (args.outage_at_min + args.outage_min) * 60)
    reboot_at = start + args.reboot_at_min * 60
    rebooted = False
    in_outage = False
    next_status = start
    logging.info("soak start: %.1f h, outage at %.0f min for %.0f min, reboot at %.0f min",
                 args.hours, args.outage_at_min, args.outage_min, args.reboot_at_min)

    status_file = open(os.path.join(args.out, "soak_status.jsonl"), "a")
    while time.time() < end:
        now = time.time()
        if outage[0] <= now < outage[1]:
            if not in_outage:
                logging.info("EVENT outage start (server stops pulling)")
                in_outage = True
        else:
            if in_outage:
                logging.info("EVENT outage end (server resumes)")
                in_outage = False
            try:
                dome.poll()
            except Exception as e:
                logging.error("poll failed: %s", e)

        if not rebooted and now >= reboot_at:
            try:
                urllib.request.urlopen(f"http://{args.host}/api/reboot", timeout=5).read()
                logging.info("EVENT soft reboot requested")
            except Exception as e:
                logging.error("reboot request failed: %s", e)
            rebooted = True

        if now >= next_status:
            try:
                st = get_json(f"http://{args.host}", "/api/status")
                st["host_time"] = now
                status_file.write(json.dumps(st) + "\n")
                status_file.flush()
                q, r = st["queue"], st["recorder"]
                logging.info("health: up %ds fps %.2f gaps %d maxint %dms segs %d errs %d ram %d sd %d spilled %d heap %d psram %d temp %.1f",
                             st["uptime_s"], r["fps"], r["frame_gaps"], r["max_interval_ms"], r["segments"],
                             r["segment_errors"], q["ram_count"], q["sd_count"], q["spilled"], st["heap_free"],
                             st["psram_free"], st.get("chip_temp_c", 0))
            except Exception as e:
                logging.warning("status unavailable: %s", e)
            next_status = now + 60
        time.sleep(2)

    logging.info("soak end: pulled %d files, %.1f MB, %d errors", dome.pulled, dome.bytes / 1e6, dome.errors)


if __name__ == "__main__":
    main()
