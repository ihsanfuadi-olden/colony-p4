"""Read a set of OV5647 registers over the bring-up HTTP API.

Usage: python tools/regdump.py [--host 169.254.100.2] 0x3406 0x3400 ...
Without addresses, dumps the AWB / BLC / sensor-ISP registers.
"""
import argparse
import json
import urllib.request

DEFAULT = {
    "0x5000": "ISP ctrl00 (LENC/BPC/WPC)", "0x5001": "ISP ctrl01 (bit0 AWB)",
    "0x3406": "AWB manual (bit0)",
    "0x3400": "AWB R gain hi", "0x3401": "AWB R gain lo",
    "0x3402": "AWB G gain hi", "0x3403": "AWB G gain lo",
    "0x3404": "AWB B gain hi", "0x3405": "AWB B gain lo",
    "0x4000": "BLC ctrl00", "0x4001": "BLC start line", "0x4004": "BLC line num",
    "0x4005": "BLC ctrl05", "0x4009": "BLC target",
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="169.254.100.2")
    ap.add_argument("addrs", nargs="*")
    args = ap.parse_args()
    addrs = args.addrs or list(DEFAULT)
    for a in addrs:
        r = json.loads(urllib.request.urlopen(f"http://{args.host}/api/reg?addr={a}", timeout=5).read())
        print(f"{r['addr']} = {r['val']}  {DEFAULT.get(a, '')}")


if __name__ == "__main__":
    main()
