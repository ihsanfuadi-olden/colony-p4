"""Fetch snapshots from the board and print brightness statistics.

Usage: python tools/snapstats.py [--host 169.254.100.2] [--count 5] [--interval 2] [--save captures]
"""
import argparse
import io
import os
import time
import urllib.request

import numpy as np
from PIL import Image


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="169.254.100.2")
    ap.add_argument("--count", type=int, default=5)
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--save", default="")
    args = ap.parse_args()

    for i in range(args.count):
        t0 = time.time()
        data = urllib.request.urlopen(f"http://{args.host}/snapshot.jpg?q=90", timeout=10).read()
        img = Image.open(io.BytesIO(data))
        a = np.asarray(img.convert("RGB"), dtype=np.float32)
        luma = 0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2]
        p = np.percentile(luma, [1, 50, 99])
        print(f"#{i} {img.size[0]}x{img.size[1]} {len(data)}B {1000*(time.time()-t0):.0f}ms "
              f"luma mean={luma.mean():.1f} p1={p[0]:.0f} p50={p[1]:.0f} p99={p[2]:.0f} max={luma.max():.0f} "
              f"rgb_mean=({a[...,0].mean():.0f},{a[...,1].mean():.0f},{a[...,2].mean():.0f})")
        if args.save:
            os.makedirs(args.save, exist_ok=True)
            with open(os.path.join(args.save, f"snap_{int(time.time())}_{i}.jpg"), "wb") as f:
                f.write(data)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
