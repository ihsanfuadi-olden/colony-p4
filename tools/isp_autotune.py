"""Search the dome's live image tuning (/api/isp, firmware 0.3.11+) for the setting that looks most
like a reference (Pi recordings), on whatever static scene the camera sees.

Each trial sets the tuning, then measures recorded-size (640x480) snapshots with numbers that do
not depend much on the scene, and compares them with the same numbers from the reference clips:
  sharp  gradient across strong edges divided by that edge's contrast (higher = crisper)
  halo   how far edges overshoot the smoothed plateau, divided by the edge's contrast
  noise  frame-to-frame change in flat areas, relative to the median brightness (snapshot noise
         is scaled by NOISE_H264 to what the recording keeps, since the reference is recorded video)
  tone   1st / 50th / 99th percentile of brightness, and clipped pixels
Score: same sharpness as the reference, no more halo, no more relative noise, a similar tone
spread, no clipping. Lower is better.

Search: per stage, a coarse sweep of each parameter across its range (5 levels), then coordinate
descent: each parameter up or down by a step, kept if the score improves by more than the
measurement noise; a round without improvement halves the steps. Sharpening, denoise and colour
matrix first, then the tone curve, then one joint round. Exposure and gain stay as they are.
The scene must stay still while it runs (3 to 4 minutes).

Point the dome at a scene like the reference's (the cage floor at the real mounting distance,
under the real lighting) after focusing: crispness depends on focus and scene depth, and the tone
curve on the lighting. On a different scene the result is only a starting point.

Usage:   python tools/isp_autotune.py --host 169.254.38.127 --ref ../VIdeos [--out autotune]
Restore: python tools/isp_autotune.py --host 169.254.38.127 --restore autotune/before.json
Writes before.json, best.json, trials.csv and compare.png (before | after | reference) to --out.
"""
import argparse
import csv
import glob
import json
import math
import os
import time
import urllib.parse
import urllib.request

import cv2
import numpy as np

TOKEN = os.environ.get("DOME_TOKEN", "")
FRAMES = 3                  # snapshots per trial (averaged for structure, differenced for noise)
SETTLE_S = 0.35             # the ISP change lands on the next frame
# Snapshots are taken before H.264, the reference clips after it, and the encoder (QP 25 to 28)
# smooths fine noise away: recorded segments measured 0.19x the snapshot noise (0.0097 against
# 0.052, same scene and settings, 2026-11-06), while sharpness, halo and tone matched within 2%.
NOISE_H264 = 0.19

# name: (min, max, first step). denoise 1 is not a valid level (the filter runs at 2..20 or off).
SPACE = {
    "color_matrix": (0.0, 1.0, 0.25),
    "denoise": (0, 20, 3),
    "sharpen": (0.0, 4.0, 0.3),
    "sharpen_floor": (0, 64, 6),
    "gamma": (0.3, 1.5, 0.08),
    "contrast": (64, 255, 12),
    "brightness": (-64, 64, 8),
}
STAGES = [["color_matrix", "denoise", "sharpen", "sharpen_floor"], ["gamma", "contrast", "brightness"]]
INTS = {"denoise", "sharpen_floor", "contrast", "brightness"}


def tuning(d):
    """The settings in an /api/isp answer, without its state flags (applied, custom)."""
    return {k: v for k, v in d.items() if not isinstance(v, bool)}


class Dome:
    def __init__(self, host):
        self.base = f"http://{host}"

    def get(self, path, timeout=10):
        req = urllib.request.Request(self.base + path, headers={"X-Dome-Token": TOKEN} if TOKEN else {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()

    def isp(self, settings=None):
        q = "?" + urllib.parse.urlencode({k: f"{v:g}" for k, v in settings.items()}) if settings else ""
        return json.loads(self.get("/api/isp" + q))

    def snap(self):
        for _ in range(10):         # the dome makes one snapshot at a time (a viewer may be fetching too)
            try:
                img = cv2.imdecode(np.frombuffer(self.get("/snapshot.jpg?full=0&q=95"), np.uint8), cv2.IMREAD_GRAYSCALE)
                if img is not None:
                    return img.astype(np.float32)
            except OSError:
                pass
            time.sleep(0.25)
        raise RuntimeError("no snapshot from the dome")


def measure(frames):
    a = np.mean(frames, axis=0)
    gx = cv2.Sobel(a, cv2.CV_32F, 1, 0, ksize=3) / 8
    gy = cv2.Sobel(a, cv2.CV_32F, 0, 1, ksize=3) / 8
    grad = np.hypot(gx, gy)
    k = np.ones((7, 7), np.uint8)
    rng = cv2.dilate(a, k) - cv2.erode(a, k)
    edges = (grad >= np.percentile(grad, 97)) & (rng > 24)
    if edges.sum() < 50:
        edges = grad >= np.percentile(grad, 99)
    sharp = float(np.median(grad[edges] / np.maximum(rng[edges], 1)))
    smooth = cv2.GaussianBlur(a, (0, 0), 2.5)
    over = np.maximum(cv2.dilate(a, k) - cv2.dilate(smooth, k), 0) + np.maximum(cv2.erode(smooth, k) - cv2.erode(a, k), 0)
    halo = float(np.median(over[edges] / np.maximum(rng[edges], 1)))
    detail = np.abs(cv2.Laplacian(cv2.GaussianBlur(a, (5, 5), 1.5), cv2.CV_32F))
    flat = (detail < np.percentile(detail, 35)) & (a > 12) & (a < 240)
    d = np.concatenate([(frames[i + 1] - frames[i])[flat] for i in range(len(frames) - 1)])
    d = d[np.abs(d) <= np.percentile(np.abs(d), 99)]        # drop motion (mice, people)
    noise = float(np.std(d) / math.sqrt(2)) if d.size else 0.0
    p1, p50, p99 = (float(v) for v in np.percentile(a, [1, 50, 99]))
    return {"sharp": sharp, "halo": halo, "noise": noise, "rel_noise": noise / max(p50, 8.0),
            "p1": p1, "p50": p50, "p99": p99, "clip": float(np.mean(a >= 250) * 100), "img": a}


def reference(folder):
    ms = []
    for path in sorted(glob.glob(os.path.join(folder, "*.mp4"))):
        cap = cv2.VideoCapture(path)
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or FRAMES
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(n // 2 - 1, 0))
        frames = []
        while len(frames) < FRAMES:
            ok, f = cap.read()
            if not ok:
                break
            frames.append(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32))
        cap.release()
        if len(frames) == FRAMES:
            m = measure(frames)
            m["name"] = os.path.basename(path)
            ms.append(m)
    if not ms:
        raise SystemExit(f"no reference clips in {folder}")
    ref = {k: float(np.median([m[k] for m in ms])) for k in ("sharp", "halo", "noise", "rel_noise", "p1", "p50", "p99", "clip")}
    ref["img"] = ms[len(ms) // 2]["img"]
    return ref, ms


def score(m, ref):
    j = 4.0 * math.log(max(m["sharp"], 1e-4) / max(ref["sharp"], 1e-4)) ** 2      # as crisp as the reference
    j += 3.0 * max(0.0, m["halo"] / max(ref["halo"], 1e-3) - 1.0) ** 2             # no more halo
    j += 3.0 * max(0.0, math.log(max(m["rel_noise"] * NOISE_H264, 1e-4) / max(ref["rel_noise"], 1e-4)))  # no noisier once recorded
    j += ((m["p99"] - ref["p99"]) / 48) ** 2 + ((m["p1"] - ref["p1"]) / 24) ** 2 + 0.5 * ((m["p50"] - ref["p50"]) / 64) ** 2
    j += 0.3 * m["clip"]                                                           # % of pixels at white
    return j


def clamp(name, v):
    lo, hi, _ = SPACE[name]
    v = min(max(v, lo), hi)
    if name in INTS:
        v = int(round(v))
    if name == "denoise" and v == 1:
        v = 0
    return round(v, 3)


class Search:
    def __init__(self, dome, ref, out):
        self.dome, self.ref, self.n = dome, ref, 0
        self.log = csv.writer(open(os.path.join(out, "trials.csv"), "w", newline=""))
        self.log.writerow(["trial", "score", *SPACE, "sharp", "halo", "rel_noise", "p1", "p50", "p99", "clip"])

    def evaluate(self, s):
        self.dome.isp(s)
        time.sleep(SETTLE_S)
        self.dome.snap()                                            # a frame that may predate the change
        m = measure([self.dome.snap() for _ in range(FRAMES)])
        j = score(m, self.ref)
        self.n += 1
        self.log.writerow([self.n, f"{j:.4f}", *(s[k] for k in SPACE), *(f"{m[k]:.4f}" for k in
                           ("sharp", "halo", "rel_noise", "p1", "p50", "p99", "clip"))])
        print(f"{self.n:3d}  score {j:7.3f}  " + " ".join(f"{k} {s[k]:g}" for k in SPACE) +
              f"  | sharp {m['sharp']:.3f} halo {m['halo']:.3f} noise {m['rel_noise']:.4f} "
              f"p1/50/99 {m['p1']:.0f}/{m['p50']:.0f}/{m['p99']:.0f} clip {m['clip']:.2f}%", flush=True)
        return j, m

    def sweep(self, state, best, keys, eps, levels=5):
        """Each parameter across its whole range first: a small step can show nothing above the
        measurement noise even where a large change helps (sharpening does that)."""
        for k in keys:
            lo, hi, _ = SPACE[k]
            for i in range(levels):
                cand = dict(state)
                cand[k] = clamp(k, lo + (hi - lo) * i / (levels - 1))
                if cand[k] == state[k]:
                    continue
                j, m = self.evaluate(cand)
                if j < best[0] - eps:
                    state, best = cand, (j, m)
        return state, best

    def descend(self, state, best, keys, steps, eps, rounds):
        for _ in range(rounds):
            improved = False
            for k in keys:
                for sign in (1, -1):
                    cand = dict(state)
                    cand[k] = clamp(k, state[k] + sign * steps[k])
                    if cand[k] == state[k]:
                        continue
                    j, m = self.evaluate(cand)
                    if j < best[0] - eps:
                        state, best, improved = cand, (j, m), True
                        break
            if not improved:
                for k in keys:
                    steps[k] /= 2
        return state, best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True)
    ap.add_argument("--ref", help="folder of reference clips (e.g. Pi recordings)")
    ap.add_argument("--out", default="autotune")
    ap.add_argument("--rounds", type=int, default=4)
    ap.add_argument("--restore", help="a before.json / best.json to put back, then exit")
    args = ap.parse_args()
    dome = Dome(args.host)
    if args.restore:
        print("restored:", dome.isp(tuning(json.load(open(args.restore)))))
        return
    if not args.ref:
        raise SystemExit("--ref is required (the look to aim for)")
    os.makedirs(args.out, exist_ok=True)

    ref, clips = reference(args.ref)
    for c in clips:
        print(f"reference {c['name']}: sharp {c['sharp']:.3f} halo {c['halo']:.3f} noise {c['rel_noise']:.4f} "
              f"p1/50/99 {c['p1']:.0f}/{c['p50']:.0f}/{c['p99']:.0f}")
    print(f"target (median): sharp {ref['sharp']:.3f} halo {ref['halo']:.3f} noise {ref['rel_noise']:.4f} "
          f"p1/50/99 {ref['p1']:.0f}/{ref['p50']:.0f}/{ref['p99']:.0f}")

    before = tuning(dome.isp())
    json.dump(before, open(os.path.join(args.out, "before.json"), "w"), indent=1)
    state = {k: clamp(k, before[k]) for k in SPACE}
    for k in SPACE:
        if abs(state[k] - before[k]) > 1e-3:
            print(f"note: {k} {before[k]:g} is outside the search range; the start score uses {state[k]:g}")
    search = Search(dome, ref, args.out)
    j0, m0 = search.evaluate(state)
    j1, _ = search.evaluate(state)
    eps = max(0.01, 2 * abs(j1 - j0))                # repeat-measurement noise of the score
    print(f"start score {j0:.3f} (repeat {j1:.3f}, improvements must beat {eps:.3f})")
    best = (min(j0, j1), m0)
    steps = {k: SPACE[k][2] for k in SPACE}
    try:
        for keys in STAGES:
            state, best = search.sweep(state, best, keys, eps)
            state, best = search.descend(state, best, keys, steps, eps, args.rounds)
        state, best = search.descend(state, best, list(SPACE), {k: steps[k] for k in SPACE}, eps, 1)
    finally:
        final = dome.isp(state)                       # leave the best found applied (also on Ctrl+C)
    json.dump(tuning(final), open(os.path.join(args.out, "best.json"), "w"), indent=1)

    m1 = best[1]
    tiles = [m0["img"], m1["img"], cv2.resize(ref["img"], (m0["img"].shape[1], m0["img"].shape[0]))]
    labels = ["before", "after", "reference"]
    row = []
    for img, label in zip(tiles, labels):
        t = cv2.cvtColor(np.clip(img, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)
        cv2.putText(t, label, (12, 34), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (80, 220, 200), 2, cv2.LINE_AA)
        row.append(t)
    cv2.imwrite(os.path.join(args.out, "compare.png"), np.hstack(row))
    print(f"\n{search.n} trials. score {j0:.3f} -> {best[0]:.3f}")
    for name, m in (("before", m0), ("after", m1), ("target", ref)):
        print(f"{name:9s} sharp {m['sharp']:.3f} halo {m['halo']:.3f} noise {m['rel_noise']:.4f} "
              f"p1/50/99 {m['p1']:.0f}/{m['p50']:.0f}/{m['p99']:.0f} clip {m['clip']:.2f}%")
    print("applied:", json.dumps(final))
    print(f"restore the old look: python tools/isp_autotune.py --host {args.host} --restore {args.out}/before.json")


if __name__ == "__main__":
    main()
