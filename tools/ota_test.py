"""Drive an OTA update and report the outcome.

Uploads a firmware image to /api/ota, then follows the device through reboot until it is
either running the new image confirmed (fw_pending_verify false) or back on the previous
image (rollback). Run the puller at the same time: a new image confirms itself only after
the server has pulled one of its segments and made an authenticated request (/api/status,
which this script polls, is open and does not count).

Usage: python tools/ota_test.py --host <dome> --bin build/p4_dome.bin [--expect confirm|rollback] [--timeout 420]
"""
import argparse
import json
import os
import time
import urllib.error
import urllib.request

TOKEN = os.environ.get("DOME_TOKEN", "")


def req(url, data=None, method="GET", timeout=10):
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"X-Dome-Token": TOKEN} if TOKEN else {})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return resp.read()


def status(host):
    try:
        return json.loads(req(f"http://{host}/api/status", timeout=3))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--bin", required=True)
    ap.add_argument("--expect", choices=["confirm", "rollback"], default="confirm")
    ap.add_argument("--timeout", type=float, default=420)
    args = ap.parse_args()

    before = status(args.host)
    if not before:
        raise SystemExit("device not reachable")
    print(f"before: fw {before['fw']} built {before.get('fw_built')} slot {before.get('fw_slot')} "
          f"pending {before.get('fw_pending_verify')}")

    image = open(args.bin, "rb").read()
    t0 = time.time()
    print(f"uploading {len(image)} bytes ...")
    print("  ->", req(f"http://{args.host}/api/ota", data=image, method="POST", timeout=180).decode())
    print(f"  upload took {time.time() - t0:.1f} s")

    seen_new = False
    went_down = False
    last = None
    while time.time() - t0 < args.timeout:
        st = status(args.host)
        if st is None:
            if not went_down:
                print(f"{time.time() - t0:6.1f} s  device rebooting")
            went_down = True
        else:
            key = (st["fw_slot"], st["fw_pending_verify"], st["uptime_s"] < 20)
            if key != last:
                print(f"{time.time() - t0:6.1f} s  slot {st['fw_slot']} fw {st['fw']} pending {st['fw_pending_verify']} "
                      f"uptime {st['uptime_s']} s frames {st['recorder']['frames']} reset {st['reset_reason']}")
                last = key
            if went_down and st["fw_slot"] != before["fw_slot"]:
                seen_new = True
            if seen_new and st["fw_slot"] != before["fw_slot"] and not st["fw_pending_verify"]:
                print(f"RESULT: new image confirmed in {st['fw_slot']} after {time.time() - t0:.0f} s")
                raise SystemExit(0 if args.expect == "confirm" else 1)
            if went_down and st["fw_slot"] == before["fw_slot"] and (seen_new or st["uptime_s"] > 5):
                if seen_new or args.expect == "rollback":
                    print(f"RESULT: rolled back to {st['fw_slot']} (fw {st['fw']}) after {time.time() - t0:.0f} s")
                    raise SystemExit(0 if args.expect == "rollback" else 1)
        time.sleep(2)
    print("RESULT: timeout")
    raise SystemExit(1)


if __name__ == "__main__":
    main()
