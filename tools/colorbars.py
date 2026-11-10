"""Check the OV5647 colour-bar test pattern for correct Bayer order.

Turns the sensor test pattern on, grabs a snapshot, prints the mean colour of each of the
8 bars next to the expected OmniVision sequence, then turns the pattern off.
Usage: python tools/colorbars.py [--host 169.254.100.2] [--save captures/bars.jpg]
"""
import argparse
import io
import time
import urllib.request

import numpy as np
from PIL import Image

EXPECTED = ["white", "yellow", "cyan", "green", "magenta", "red", "blue", "black"]


def name_rgb(r, g, b):
    hi = [c > 128 for c in (r, g, b)]
    return {
        (1, 1, 1): "white", (1, 1, 0): "yellow", (0, 1, 1): "cyan", (0, 1, 0): "green",
        (1, 0, 1): "magenta", (1, 0, 0): "red", (0, 0, 1): "blue", (0, 0, 0): "black",
    }[tuple(int(x) for x in hi)]


def get(url):
    return urllib.request.urlopen(url, timeout=10).read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="169.254.100.2")
    ap.add_argument("--save", default="")
    args = ap.parse_args()
    base = f"http://{args.host}"

    get(f"{base}/api/reg?addr=0x503d&val=0x80")
    time.sleep(0.5)
    data = get(f"{base}/snapshot.jpg?q=90")
    get(f"{base}/api/reg?addr=0x503d&val=0x00")
    if args.save:
        open(args.save, "wb").write(data)

    a = np.asarray(Image.open(io.BytesIO(data)).convert("RGB"), dtype=np.float32)
    h, w, _ = a.shape
    bar_w = w // 8
    ok = 0
    for i, exp in enumerate(EXPECTED):
        # sample the middle half of each bar to avoid edges
        region = a[h // 4: 3 * h // 4, i * bar_w + bar_w // 4: (i + 1) * bar_w - bar_w // 4]
        r, g, b = region.reshape(-1, 3).mean(axis=0)
        std = region.reshape(-1, 3).std(axis=0).mean()
        got = name_rgb(r, g, b)
        ok += got == exp
        print(f"bar {i}: expected {exp:8s} got {got:8s} rgb=({r:3.0f},{g:3.0f},{b:3.0f}) texture={std:4.1f}")
    print(f"{ok}/8 bars correct")


if __name__ == "__main__":
    main()
