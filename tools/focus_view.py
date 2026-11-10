"""Live view of a P4 dome for focusing the lens, with a sharpness score.

Serves a page on this machine that shows the dome's /snapshot.jpg a few times a second (full
1280x960 sensor frame by default) and scores the sharpness of a region (variance of the
Laplacian of the luma): turn the lens until the score peaks. Click the image to move the region.
Exposure and gain sliders set the dome's camera (stored on the dome, so Restore when done).
Image sliders (firmware 0.3.11+) set denoise, sharpening, demosaic, colour matrix, gamma, contrast,
brightness and (0.3.12+) white point live (/api/isp, also stored). With --ref, frames of reference
clips (e.g. Pi recordings) are shown beside the live view with the same brightness, detail and
noise numbers.

The page fetches frames through this script rather than from the dome directly: the dome refuses
requests that browsers mark as coming from a web page on another site. This script refuses them
too (Host, Origin, Sec-Fetch-Site), since it holds the token and can change the camera; camera
changes are POSTs. Recording keeps running; snapshots come from the frames being recorded.
Listens on 127.0.0.1 only.

Usage: python tools/focus_view.py --host 169.254.38.127 [--port 8090] [--ref ../VIdeos]
       then open http://127.0.0.1:8090
Set DOME_TOKEN if the dome has an API token. Standard library only.
"""
import argparse
import glob
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("DOME_TOKEN", "")

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dome Focus</title>
<style>
  :root { --bg: #111214; --panel: #1b1d21; --text: #e8e8ea; --muted: #9a9ca3; --accent: #4fbfae;
          --warn: #f0954f; --line: #2c2f35; }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 14px/1.4 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  .wrap { display: grid; grid-template-columns: minmax(0, 1fr) 320px; gap: 16px; padding: 16px; }
  .view { position: relative; background: #000; border-radius: 8px; overflow: hidden; }
  #frame { display: block; width: 100%; height: auto; cursor: crosshair; }
  .side { display: flex; flex-direction: column; gap: 12px; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 12px; }
  .label { font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); }
  #score { font-size: 44px; font-weight: 650; font-variant-numeric: tabular-nums; line-height: 1.1; }
  #best { color: var(--muted); font-variant-numeric: tabular-nums; }
  .bar { height: 10px; background: var(--line); border-radius: 5px; overflow: hidden; margin-top: 8px; }
  #barfill { height: 100%; width: 0; background: var(--accent); transition: width .15s; }
  #spark, #zoom { display: block; width: 100%; background: #000; border-radius: 6px; }
  #zoom { image-rendering: pixelated; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  button, select { background: var(--line); color: var(--text); border: 1px solid #3a3e46; border-radius: 6px;
                   padding: 6px 10px; font: inherit; cursor: pointer; }
  #info { color: var(--muted); font-size: 12px; font-variant-numeric: tabular-nums; }
  .muted { color: var(--muted); font-size: 12px; }
  .slider { display: grid; grid-template-columns: 40px 1fr 64px; gap: 8px; align-items: center; margin-top: 8px; }
  .slider input { width: 100%; accent-color: var(--accent); }
  .slider b { font-weight: 600; text-align: right; font-variant-numeric: tabular-nums; }
  #bright { margin-top: 8px; font-variant-numeric: tabular-nums; }
  #err { color: var(--warn); font-size: 13px; min-height: 1em; }
  .left { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
  .refgrid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 12px; margin-top: 8px; align-items: start; }
  #refimg { width: 100%; height: auto; background: #000; border-radius: 6px; }
  #cmp { border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; width: 100%; }
  #cmp th, #cmp td { padding: 5px 6px; border-bottom: 1px solid var(--line); text-align: right; }
  #cmp th:first-child, #cmp td:first-child { text-align: left; color: var(--muted); }
  @media (max-width: 900px) { .wrap { grid-template-columns: minmax(0, 1fr); padding: 12px; }
                              .refgrid { grid-template-columns: minmax(0, 1fr); } }
</style>
</head>
<body>
<div class="wrap">
  <div class="left">
    <div class="view"><canvas id="frame" width="1280" height="960"></canvas></div>
    <div class="card">
      <div class="row"><div class="label">Reference</div><select id="ref"></select>
        <span class="muted">compare in "Recorded 640x480"</span></div>
      <div class="refgrid">
        <canvas id="refimg" width="640" height="480"></canvas>
        <table id="cmp">
          <tr><th></th><th>P4 live</th><th>Reference</th></tr>
          <tr><td>Brightness (mean)</td><td id="l_mean">-</td><td id="r_mean">-</td></tr>
          <tr><td>Dark 1% / median / bright 1%</td><td id="l_pct">-</td><td id="r_pct">-</td></tr>
          <tr><td>Detail (Laplacian var.)</td><td id="l_detail">-</td><td id="r_detail">-</td></tr>
          <tr><td>Noise (flat areas)</td><td id="l_noise">-</td><td id="r_noise">-</td></tr>
        </table>
      </div>
    </div>
  </div>
  <div class="side">
    <div class="card">
      <div class="label">Image</div>
      <div id="tune"></div>
      <div class="row" style="margin-top:8px"><button id="tdefaults">Defaults</button><span id="tstate" class="muted"></span></div>
      <div class="muted" style="margin-top:6px">Live on the dome and stored (also in the recorded video). Defaults = the look before tuning.</div>
    </div>
    <div class="card">
      <div class="label">Sharpness (region, 5-frame mean)</div>
      <div id="score">-</div>
      <div id="best">peak -</div>
      <div class="bar"><div id="barfill"></div></div>
      <div class="row" style="margin-top:10px"><button id="reset">Reset peak</button></div>
    </div>
    <div class="card">
      <div class="label">History</div>
      <canvas id="spark" width="296" height="80"></canvas>
    </div>
    <div class="card">
      <div class="label">Region, magnified</div>
      <canvas id="zoom" width="296" height="222"></canvas>
    </div>
    <div class="card">
      <div class="label">Exposure</div>
      <div class="slider"><span>Time</span><input id="exp" type="range" min="1" max="99" step="1" value="30"><b id="expv">-</b></div>
      <div class="slider"><span>Gain</span><input id="gain" type="range" min="1" max="32" step="0.5" value="1"><b id="gainv">-</b></div>
      <div id="bright">brightness -</div>
      <div class="row" style="margin-top:8px"><button id="restore">Restore</button><span id="camstate" class="muted"></span></div>
      <div class="muted" style="margin-top:6px">Also changes the recorded video, and the dome keeps it after a reboot: Restore when done.</div>
    </div>
    <div class="card">
      <div class="row">
        <select id="res"><option value="0">Recorded 640x480</option><option value="1">Sensor 1280x960</option></select>
        <select id="fps"><option value="200">5 fps</option><option value="500">2 fps</option><option value="1000">1 fps</option></select>
        <select id="roi"><option value="0.15">Region small</option><option value="0.25" selected>Region medium</option><option value="0.4">Region large</option></select>
        <button id="pause">Pause</button>
      </div>
      <div id="info" style="margin-top:8px">-</div>
      <div id="err"></div>
    </div>
  </div>
</div>
<script>
const frame = document.getElementById('frame'), fctx = frame.getContext('2d', {willReadFrequently: true});
const zoom = document.getElementById('zoom'), zctx = zoom.getContext('2d');
const spark = document.getElementById('spark'), sctx = spark.getContext('2d');
const $ = id => document.getElementById(id);
let cx = 0.5, cy = 0.5, best = 0, hist = [], raw = [], paused = false, frames = 0, t0 = performance.now();
const restart = () => { best = 0; hist = []; raw = []; };

frame.addEventListener('click', e => {
  const r = frame.getBoundingClientRect();
  cx = (e.clientX - r.left) / r.width; cy = (e.clientY - r.top) / r.height; restart();
});
$('reset').onclick = restart;
$('pause').onclick = () => { paused = !paused; $('pause').textContent = paused ? 'Resume' : 'Pause'; if (!paused) loop(); };
$('res').onchange = $('roi').onchange = restart;

// Exposure and gain on the dome, through this script (the dome refuses requests from web pages).
// Sent when a slider is let go; the dome stores them, so Restore puts back what it had at load.
let original = null;
const showCam = () => {
  $('expv').textContent = `${$('exp').value} ms`;
  $('gainv').textContent = `${parseFloat($('gain').value).toFixed(1)}x`;
};
async function camera(q) {
  const r = await fetch('/camera' + (q ? '?' + q : ''), {method: q ? 'POST' : 'GET', cache: 'no-store'});
  if (!r.ok) throw new Error(await r.text());
  const c = (await r.json()).camera;
  $('exp').value = Math.round(c.exposure_us / 1000);
  $('gain').value = c.gain;
  showCam();
  return c;
}
function sendCam(exposure_us, gain) {
  $('camstate').textContent = 'setting...';
  camera(`exposure_us=${exposure_us}&gain=${gain}`)
    .then(() => { $('camstate').textContent = ''; restart(); })
    .catch(e => { $('camstate').textContent = ''; $('err').textContent = 'Camera: ' + e.message; });
}
$('exp').oninput = $('gain').oninput = showCam;
$('exp').onchange = $('gain').onchange = () => sendCam($('exp').value * 1000, $('gain').value);
// The exact values read at load, not the sliders' rounded ones (the GUI sets 0.1 ms steps).
$('restore').onclick = () => { if (original) sendCam(original.exposure_us, original.gain); };
camera().then(c => { original = c; }).catch(e => { $('err').textContent = 'Camera: ' + e.message; });

// Image tuning on the dome (firmware 0.3.11+), through this script. [key, label, min, max, step, show]
// The firmware's full ranges (isp_tune.h), so a dome value is never shown or sent clamped.
const TUNE = [
  ['denoise', 'Denoise', 0, 20, 1, v => v < 2 ? 'off' : v],
  ['sharpen', 'Sharpen', 0, 7.9, 0.025, v => +v === 0 ? 'off' : (+v).toFixed(3)],
  ['sharpen_floor', 'Sharpen floor', 0, 254, 1, v => v],
  ['demosaic', 'Demosaic', 0, 3.9, 0.1, v => +v === 0 ? 'basic' : (+v).toFixed(1)],
  ['color_matrix', 'Colour matrix', 0, 1, 0.05, v => (+v).toFixed(2)],
  ['gamma', 'Gamma', 0.3, 2.0, 0.01, v => (+v).toFixed(2)],
  ['contrast', 'Contrast', 0, 255, 1, v => v],
  ['brightness', 'Brightness', -127, 127, 1, v => v],
  ['white_point', 'White point', 128, 255, 1, v => v],
];
for (const [k, label, mn, mx, st] of TUNE) {
  $('tune').insertAdjacentHTML('beforeend', `<div id="tr_${k}" class="slider" style="grid-template-columns:96px 1fr 52px">` +
    `<span>${label}</span><input id="t_${k}" type="range" min="${mn}" max="${mx}" step="${st}"><b id="tv_${k}">-</b></div>`);
}
const showTune = () => { for (const [k, , , , , show] of TUNE) $('tv_' + k).textContent = show($('t_' + k).value); };
async function tune(q) {
  const r = await fetch('/isp' + (q ? '?' + q : ''), {method: q ? 'POST' : 'GET', cache: 'no-store'});
  if (!r.ok) throw new Error(await r.text());
  const t = await r.json();
  for (const [k] of TUNE) {                         // white_point: 0.3.12+, hidden before
    $('tr_' + k).style.display = k in t ? '' : 'none';
    if (k in t) $('t_' + k).value = t[k];
  }
  showTune();
  return t;
}
function sendTune(q) {
  $('tstate').textContent = 'setting...';
  tune(q).then(() => { $('tstate').textContent = ''; restart(); })
    .catch(e => { $('tstate').textContent = ''; $('err').textContent = 'Image: ' + e.message; });
}
for (const [k] of TUNE) {
  $('t_' + k).oninput = showTune;
  $('t_' + k).onchange = () => {
    let v = $('t_' + k).value;
    if (k === 'denoise' && +v === 1) v = 0;         // the filter runs at 2..20 or not at all
    sendTune(`${k}=${v}`);
  };
}
$('tdefaults').onclick = () => sendTune('defaults=1');
tune().catch(e => { $('err').textContent = 'Image: ' + e.message + ' (firmware before 0.3.11?)'; });

// Numbers for the live frame and the reference, computed the same way.
function luma(ctx, w, h) {
  const d = ctx.getImageData(0, 0, w, h).data, L = new Float32Array(w * h);
  for (let i = 0, p = 0; i < w * h; i++, p += 4) L[i] = 0.299 * d[p] + 0.587 * d[p + 1] + 0.114 * d[p + 2];
  return L;
}
function frameStats(L, w, h, P) {
  const n = w * h, hg = new Uint32Array(256);
  let s = 0;
  for (let i = 0; i < n; i++) { s += L[i]; hg[Math.min(255, L[i] | 0)]++; }
  const pct = p => { let c = 0; for (let k = 0; k < 256; k++) { c += hg[k]; if (c >= p * n) return k; } return 255; };
  const lap = new Float32Array(n);
  let ls = 0, ls2 = 0, m = 0;
  for (let y = 1; y < h - 1; y++) for (let x = 1; x < w - 1; x++) {
    const i = y * w + x, v = 4 * L[i] - L[i - 1] - L[i + 1] - L[i - w] - L[i + w];
    lap[i] = v; ls += v; ls2 += v * v; m++;
  }
  let noise = null;
  if (P && P.length === n) {                          // frame-to-frame change where the scene is flat
    const sample = [];
    for (let i = w + 1; i < n - w - 1; i += 7) sample.push(Math.abs(lap[i]));
    sample.sort((a, b) => a - b);
    const th = sample[Math.floor(sample.length * 0.35)] || 1;
    let d2 = 0, k = 0;
    for (let i = w + 1; i < n - w - 1; i++) {
      if (Math.abs(lap[i]) < th && L[i] > 15 && L[i] < 235) { const d = L[i] - P[i]; d2 += d * d; k++; }
    }
    noise = Math.sqrt(d2 / Math.max(k, 1) / 2);
  }
  return {mean: s / n, pct: [pct(0.01), pct(0.5), pct(0.99)], detail: ls2 / m - (ls / m) ** 2, noise};
}
function showStats(prefix, st) {
  $(prefix + 'mean').textContent = st.mean.toFixed(0);
  $(prefix + 'pct').textContent = st.pct.join(' / ');
  $(prefix + 'detail').textContent = st.detail.toFixed(0);
  if (st.noise !== null) $(prefix + 'noise').textContent = st.noise.toFixed(2);
}
const refimg = $('refimg'), rctx = refimg.getContext('2d', {willReadFrequently: true});
async function loadRef(i) {
  const bmp = async k => createImageBitmap(await (await fetch(`/ref/${i}/${k}.jpg`)).blob());
  const [a, b] = [await bmp(0), await bmp(1)];
  refimg.width = a.width; refimg.height = a.height;
  rctx.drawImage(b, 0, 0);
  const P = luma(rctx, a.width, a.height);
  rctx.drawImage(a, 0, 0);
  showStats('r_', frameStats(luma(rctx, a.width, a.height), a.width, a.height, P));
}
fetch('/ref/list').then(r => r.json()).then(names => {
  names.forEach((n, i) => $('ref').add(new Option(n, i)));         // text, never markup: names are file names
  if (names.length) loadRef(0); else $('ref').add(new Option('none (--ref)'));
});
$('ref').onchange = () => loadRef($('ref').value);
let prevL = null;

function brightness(w, h) {
  const d = fctx.getImageData(0, 0, w, h).data;
  let s = 0, clip = 0, n = 0;
  for (let p = 0; p < d.length; p += 64) {          // every 16th pixel is enough
    const l = 0.299 * d[p] + 0.587 * d[p + 1] + 0.114 * d[p + 2];
    s += l; clip += l >= 250; n++;
  }
  return [s / n, 100 * clip / n];
}

function region(w, h) {
  const f = parseFloat($('roi').value), rw = Math.round(w * f), rh = Math.round(h * f);
  const x = Math.min(Math.max(Math.round(cx * w - rw / 2), 0), w - rw);
  const y = Math.min(Math.max(Math.round(cy * h - rh / 2), 0), h - rh);
  return [x, y, rw, rh];
}

// Variance of the 4-neighbour Laplacian of the luma: higher = sharper.
function sharpness(x0, y0, w, h) {
  const d = fctx.getImageData(x0, y0, w, h).data, L = new Float32Array(w * h);
  for (let i = 0, p = 0; i < w * h; i++, p += 4) L[i] = 0.299 * d[p] + 0.587 * d[p + 1] + 0.114 * d[p + 2];
  let s = 0, s2 = 0, n = 0;
  for (let y = 1; y < h - 1; y++) for (let x = 1; x < w - 1; x++) {
    const i = y * w + x, v = 4 * L[i] - L[i - 1] - L[i + 1] - L[i - w] - L[i + w];
    s += v; s2 += v * v; n++;
  }
  const m = s / n; return s2 / n - m * m;
}

function drawSpark() {
  sctx.clearRect(0, 0, spark.width, spark.height);
  if (hist.length < 2) return;
  const max = Math.max(...hist, 1e-9);
  sctx.strokeStyle = '#4fbfae'; sctx.lineWidth = 1.5; sctx.beginPath();
  hist.forEach((v, i) => {
    const x = i / (150 - 1) * spark.width, y = spark.height - 4 - v / max * (spark.height - 8);
    i ? sctx.lineTo(x, y) : sctx.moveTo(x, y);
  });
  sctx.stroke();
}

async function loop() {
  if (paused) return;
  const started = performance.now();
  try {
    const r = await fetch(`/frame.jpg?full=${$('res').value}&q=92&t=${Date.now()}`, {cache: 'no-store'});
    if (!r.ok) throw new Error(await r.text());
    const bmp = await createImageBitmap(await r.blob());
    if (frame.width !== bmp.width) { frame.width = bmp.width; frame.height = bmp.height; }
    fctx.drawImage(bmp, 0, 0);
    const L = luma(fctx, bmp.width, bmp.height);     // before the region outline is drawn below
    showStats('l_', frameStats(L, bmp.width, bmp.height, prevL));
    prevL = L;
    const [x, y, w, h] = region(bmp.width, bmp.height);
    raw.push(sharpness(x, y, w, h)); if (raw.length > 5) raw.shift();
    const score = raw.reduce((a, b) => a + b, 0) / raw.length;    // 5-frame mean: sensor and JPEG noise
    best = Math.max(best, score);
    hist.push(score); if (hist.length > 150) hist.shift();
    zctx.imageSmoothingEnabled = false;
    zctx.drawImage(frame, x, y, w, h, 0, 0, zoom.width, zoom.height);
    fctx.strokeStyle = '#4fbfae'; fctx.lineWidth = Math.max(2, bmp.width / 400); fctx.strokeRect(x, y, w, h);
    const [mean, clipped] = brightness(bmp.width, bmp.height);
    $('bright').textContent = `brightness ${mean.toFixed(0)} / 255, ${clipped.toFixed(1)}% clipped`;
    $('score').textContent = score.toFixed(1);
    $('best').textContent = `peak ${best.toFixed(1)}  (${(100 * score / best).toFixed(0)}% of peak)`;
    $('barfill').style.width = `${100 * score / best}%`;
    $('barfill').style.background = score >= 0.97 * best ? '#4fbfae' : '#f0954f';
    drawSpark();
    frames++;
    const secs = (performance.now() - t0) / 1000;
    $('info').textContent = `${bmp.width}x${bmp.height}, ${(r.headers.get('content-length') / 1024 | 0)} KB, ` +
                            `${(frames / secs).toFixed(1)} fps shown`;
    if (secs > 10) { frames = 0; t0 = performance.now(); }
    $('err').textContent = '';
  } catch (e) {
    $('err').textContent = 'No frame: ' + e.message;
  }
  setTimeout(loop, Math.max(0, parseInt($('fps').value) - (performance.now() - started)));
}
loop();
</script>
</body>
</html>
"""


ISP_KEYS = {"denoise", "sharpen", "sharpen_floor", "demosaic", "color_matrix", "gamma", "contrast", "brightness",
            "white_point", "defaults"}


def load_refs(folder):
    """[(name, [jpeg of frame k, jpeg of frame k+1])] from the videos or images in folder: two
    consecutive frames so the page can estimate noise the same way as for the live view."""
    if not folder:
        return []
    try:
        import cv2
    except ImportError:
        print("OpenCV not installed: no reference frames", flush=True)
        return []
    refs = []
    for path in sorted(glob.glob(os.path.join(folder, "*"))):
        ext = os.path.splitext(path)[1].lower()
        frames = []
        if ext in (".mp4", ".mov", ".mkv", ".avi"):
            cap = cv2.VideoCapture(path)
            n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 2
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(n // 2 - 1, 0))
            for _ in range(2):
                ok, f = cap.read()
                if ok:
                    frames.append(f)
            cap.release()
        elif ext in (".png", ".jpg", ".jpeg"):
            img = cv2.imread(path)
            frames = [img, img] if img is not None else []
        if len(frames) == 2:
            refs.append((os.path.basename(path), [cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()
                                                  for f in frames]))
    print(f"{len(refs)} reference clips from {folder}", flush=True)
    return refs


def make_handler(host, port, refs):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def foreign(self):
            """A request from another site (or a DNS-rebinding page): this script holds the dome
            token and can change its camera, so it serves only its own page, as the dome does."""
            own = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if self.headers.get("Host", "") not in own:
                return True
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in own}:
                return True
            return self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none")

        def dome(self, path, ctype):
            req = urllib.request.Request(f"http://{host}{path}", headers={"X-Dome-Token": TOKEN} if TOKEN else {})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return self.send(200, r.read(), ctype)
            except urllib.error.HTTPError as e:
                return self.send(502, f"{host}: {e.code} {e.read().decode('utf-8', 'replace')}".encode(), "text/plain")
            except (urllib.error.URLError, OSError) as e:
                return self.send(502, f"{host}: {e}".encode(), "text/plain")

        def do_GET(self):
            if self.foreign():
                return self.send(403, b"not from other sites", "text/plain")
            u = urllib.parse.urlparse(self.path)
            if u.path == "/":
                return self.send(200, PAGE.encode(), "text/html; charset=utf-8")
            if u.path == "/frame.jpg":
                q = dict(urllib.parse.parse_qsl(u.query))
                full = "1" if q.get("full", "1") == "1" else "0"
                try:
                    quality = min(max(int(q.get("q", "92")), 1), 100)
                except ValueError:
                    return self.send(400, b"q must be a number", "text/plain")
                return self.dome(f"/snapshot.jpg?full={full}&q={quality}", "image/jpeg")
            if u.path == "/camera":
                return self.dome("/api/camera", "application/json")     # read only
            if u.path == "/isp":
                return self.dome("/api/isp", "application/json")        # read only
            if u.path == "/ref/list":
                return self.send(200, json.dumps([name for name, _ in refs]).encode(), "application/json")
            m = re.fullmatch(r"/ref/(\d+)/([01])\.jpg", u.path)
            if m and int(m.group(1)) < len(refs):
                return self.send(200, refs[int(m.group(1))][1][int(m.group(2))], "image/jpeg")
            self.send(404, json.dumps({"error": "not found"}).encode(), "application/json")

        def do_POST(self):
            if self.foreign():
                return self.send(403, b"not from other sites", "text/plain")
            u = urllib.parse.urlparse(self.path)
            if u.path == "/isp":
                # Image tuning keys only, numbers only; the dome checks the ranges.
                fwd = {}
                for k, v in urllib.parse.parse_qsl(u.query):
                    if k not in ISP_KEYS:
                        return self.send(400, f"unknown key {k}".encode(), "text/plain")
                    try:
                        fwd[k] = f"{float(v):g}"
                    except ValueError:
                        return self.send(400, f"{k} must be a number".encode(), "text/plain")
                if not fwd:
                    return self.send(400, b"nothing to set", "text/plain")
                return self.dome(f"/api/isp?{urllib.parse.urlencode(fwd)}", "application/json")
            if u.path != "/camera":
                return self.send(404, json.dumps({"error": "not found"}).encode(), "application/json")
            # Only exposure and gain, range-checked: everything else on /api/camera stays out of reach.
            q = dict(urllib.parse.parse_qsl(u.query))
            fwd = {}
            try:
                if "exposure_us" in q:
                    fwd["exposure_us"] = str(min(max(int(float(q["exposure_us"])), 100), 99000))
                if "gain" in q:
                    fwd["gain"] = f"{min(max(float(q['gain']), 1.0), 63.0):.4f}"
            except ValueError:
                return self.send(400, b"exposure_us and gain must be numbers", "text/plain")
            if not fwd:
                return self.send(400, b"exposure_us or gain required", "text/plain")
            return self.dome(f"/api/camera?{urllib.parse.urlencode(fwd)}", "application/json")

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True, help="dome address, e.g. 169.254.38.127")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--ref", help="folder of reference clips or images (e.g. Pi recordings) to show alongside")
    args = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.host, args.port, load_refs(args.ref)))
    print(f"focus view of {args.host} on http://127.0.0.1:{args.port}  (Ctrl+C to stop)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
