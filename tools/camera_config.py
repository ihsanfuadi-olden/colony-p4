"""Web page to tune a P4 dome's camera: a slider per setting, a reset button per setting, reset all.

Settings: exposure and gain (/api/camera) and the ISP image look (/api/isp: denoise, sharpen,
sharpen_floor, demosaic, color_matrix, gamma, contrast, brightness, white_point). Changes apply
live and are stored on the dome (NVS). A live preview shows the recorded 640x480 frame or the
full 1280x960 sensor frame. "Save backup" downloads the current values as JSON; "Restore" loads
such a file back.

The page talks to this script, which talks to the dome: the dome refuses requests that browsers
mark as coming from a web page, and this script keeps the token (DOME_TOKEN) out of the page.
No Host/Origin check: it listens on all interfaces and serves anyone who can reach the port
(internal use). Use --bind 127.0.0.1 to keep it to this machine.

Defaults: SETTINGS below, copied from DEFAULTS in main/isp_tune.c and config.c. "Reset all"
asks the dome for its own ISP defaults (/api/isp?defaults=1), so a later firmware default wins.

Usage: python tools/camera_config.py --host 169.254.38.127 [--port 8091] [--bind ADDR]
       then open http://<this machine's IP or name>:8091
Set DOME_TOKEN if the dome has an API token. Standard library only.
"""
import argparse
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("DOME_TOKEN", "")
# Domes are on the LAN: never through the server's http_proxy, which would also get the token.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# key: UI name. api: "camera" or "isp". dome: the dome's query key. scale: UI value * scale = dome
# value. integer: the dome refuses fractions. The dome checks the ranges itself; those here only
# bound the slider and the values this script forwards.
SETTINGS = [
    dict(key="exposure_ms", label="Exposure (ms)", api="camera", dome="exposure_us", scale=1000,
         min=1, max=99, step=0.1, default=30, integer=False,
         hint="Fixed exposure. 30 ms is the Pi's. The dome limits it to the frame time (about 99.9 ms)."),
    dict(key="gain", label="Gain (x)", api="camera", dome="gain", scale=1,
         min=1, max=64, step=0.0625, default=1, integer=False, hint="Sensor gain, 1 = base."),
    dict(key="denoise", label="Denoise", api="isp", dome="denoise", scale=1,
         min=0, max=20, step=1, default=5, integer=True, hint="0 = off, otherwise 2 to 20."),
    dict(key="sharpen", label="Sharpen", api="isp", dome="sharpen", scale=1,
         min=0, max=7.9, step=0.025, default=0.625, integer=False, hint="0 = off, up to 7.9."),
    dict(key="sharpen_floor", label="Sharpen floor", api="isp", dome="sharpen_floor", scale=1,
         min=0, max=254, step=1, default=10, integer=True,
         hint="Detail below this level is not sharpened (mostly noise)."),
    dict(key="demosaic", label="Demosaic ratio", api="isp", dome="demosaic", scale=1,
         min=0, max=3.9, step=0.1, default=0, integer=False, hint="0 = the ISP's reset ratio (1.0), else 0.1 to 3.9."),
    dict(key="color_matrix", label="Colour matrix", api="isp", dome="color_matrix", scale=1,
         min=0, max=1, step=0.05, default=1, integer=False, hint="0 = none (grey needs none), 1 = Espressif's matrix."),
    dict(key="gamma", label="Gamma", api="isp", dome="gamma", scale=1,
         min=0.3, max=2.0, step=0.005, default=0.7205, integer=False, hint="Below 1 lifts the shadows."),
    dict(key="contrast", label="Contrast", api="isp", dome="contrast", scale=1,
         min=0, max=255, step=1, default=134, integer=True, hint="128 = unchanged."),
    dict(key="brightness", label="Brightness", api="isp", dome="brightness", scale=1,
         min=-127, max=127, step=1, default=0, integer=True, hint=""),
    dict(key="white_point", label="White point", api="isp", dome="white_point", scale=1,
         min=128, max=255, step=1, default=240, integer=True, hint="Input level mapped to full white (firmware 0.3.12+)."),
]
BY_KEY = {s["key"]: s for s in SETTINGS}


def dome_get(host, path, timeout=8):
    """(status, body bytes) of GET path on the dome; errors come back as (code, text)."""
    req = urllib.request.Request(f"http://{host}{path}", headers={"X-Dome-Token": TOKEN} if TOKEN else {})
    try:
        with _DIRECT.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        return 502, f"{host}: {e}".encode()


def to_dome(path_key, value):
    """UI value -> (api, dome key, query string value), or raises ValueError."""
    s = BY_KEY[path_key]
    v = float(value)
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError(f"{path_key}: not a number")
    if v < s["min"] or v > s["max"]:
        raise ValueError(f"{path_key}: must be {s['min']} to {s['max']}")
    d = v * s["scale"]
    if s["integer"]:
        if d != int(d):
            raise ValueError(f"{path_key}: whole numbers only")
        return s["api"], s["dome"], str(int(d))
    if s["dome"] == "exposure_us":
        return s["api"], s["dome"], str(int(round(d)))
    return s["api"], s["dome"], f"{d:.4f}".rstrip("0").rstrip(".") or "0"


def split(query):
    """{key: value} from the query, split by API into {"camera": {...}, "isp": {...}} (dome keys)."""
    out = {"camera": {}, "isp": {}}
    for k, v in urllib.parse.parse_qsl(query):
        if k not in BY_KEY:
            raise ValueError(f"unknown setting {k}")
        api, dk, dv = to_dome(k, v)
        out[api][dk] = dv
    return out


def state(host):
    """Current values in UI units, plus the dome's raw answers or the first error."""
    code, cam = dome_get(host, "/api/camera")
    if code != 200:
        return code, cam
    code, isp = dome_get(host, "/api/isp")
    if code != 200:
        return code, isp
    cam = json.loads(cam)["camera"]
    isp = json.loads(isp)
    values = {}
    for s in SETTINGS:
        src = cam if s["api"] == "camera" else isp
        if s["dome"] in src:
            raw = src[s["dome"]]
            values[s["key"]] = round(raw / s["scale"], 4)
    flags = {k: isp.get(k) for k in ("applied", "custom", "stored")}
    return 200, json.dumps({"values": values, "flags": flags, "camera": cam}).encode()


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dome camera config</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--mut:#667085;--line:#d9dde3;--acc:#1f6feb;--ok:#1a7f37;--bad:#c62828}
@media (prefers-color-scheme:dark){:root{--bg:#14171b;--card:#1d2127;--ink:#e6e8eb;--mut:#98a2b3;--line:#333a44;--acc:#5b9dff;--ok:#4cc16f;--bad:#ff6b6b}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.4 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px;display:grid;gap:16px;grid-template-columns:minmax(0,1fr) minmax(0,420px)}
@media (max-width:820px){main{grid-template-columns:1fr}}
h1{font-size:18px;margin:0 0 4px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px}
button{font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:5px 10px;cursor:pointer}
button:hover{border-color:var(--acc)}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
.row{display:grid;grid-template-columns:130px 1fr 70px 64px;gap:8px;align-items:center;padding:6px 0;border-top:1px solid var(--line)}
.row:first-of-type{border-top:0}
.row label{font-weight:600}
.row small{grid-column:2 / 5;color:var(--mut);margin-top:-4px}
.row input[type=range]{width:100%}
.row input[type=number]{width:70px;font:inherit;background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:4px;padding:3px}
.row.changed label::after{content:" \\2022";color:var(--acc)}
.row.bad input[type=number]{border-color:var(--bad)}
#msg{min-height:20px;color:var(--mut)}
#msg.err{color:var(--bad)}#msg.ok{color:var(--ok)}
img{width:100%;border-radius:6px;background:#000;display:block}
.pre label{margin-right:12px}
@media (max-width:520px){.row{grid-template-columns:1fr 70px 64px}.row label{grid-column:1 / 4}.row input[type=range]{grid-column:1 / 2}.row small{grid-column:1 / 4}}
</style></head><body><main>
<section class="card">
  <h1>Dome camera config</h1>
  <div class="bar">
    <button id="resetAll" class="primary">Reset all</button>
    <button id="refresh">Refresh</button>
    <button id="backup">Save backup</button>
    <button id="restore">Restore</button>
    <input id="file" type="file" accept="application/json" hidden>
  </div>
  <div id="msg"></div>
  <div id="rows"></div>
</section>
<section class="card pre">
  <div class="bar">
    <label><input type="radio" name="full" value="0" checked> 640x480 (recorded)</label>
    <label><input type="radio" name="full" value="1"> 1280x960 (sensor)</label>
    <label><input type="checkbox" id="live" checked> live</label>
  </div>
  <img id="frame" alt="preview">
</section>
</main>
<script>
"use strict";
let SETTINGS = [], values = {}, saved = {}, timers = {};
const $ = id => document.getElementById(id);
const msg = (t, cls) => { $("msg").textContent = t; $("msg").className = cls || ""; };
const fmt = (s, v) => String(+Number(v).toFixed(4));

async function api(path, opts) {
  const r = await fetch(path, opts);
  const t = await r.text();
  if (!r.ok) throw new Error(t || r.status);
  return t ? JSON.parse(t) : {};
}

function build() {
  $("rows").innerHTML = "";
  for (const s of SETTINGS) {
    const row = document.createElement("div");
    row.className = "row"; row.id = "row-" + s.key;
    row.innerHTML = `<label for="n-${s.key}">${s.label}</label>
      <input type="range" id="r-${s.key}" min="${s.min}" max="${s.max}" step="${s.step}">
      <input type="number" id="n-${s.key}" min="${s.min}" max="${s.max}" step="${s.step}">
      <button id="x-${s.key}" title="Reset to ${s.default}">Reset</button>
      <small>${s.hint || ""} Default ${s.default}.</small>`;
    $("rows").appendChild(row);
    $("r-" + s.key).addEventListener("input", e => edit(s, e.target.value));
    $("n-" + s.key).addEventListener("input", e => edit(s, e.target.value));
    $("x-" + s.key).addEventListener("click", () => resetOne(s));
  }
}

function show(s, v) {
  $("r-" + s.key).value = v;
  if (document.activeElement !== $("n-" + s.key)) $("n-" + s.key).value = fmt(s, v);
  $("row-" + s.key).classList.toggle("changed", Math.abs(v - s.default) > s.step / 2);
}

function edit(s, raw) {
  const v = parseFloat(raw);
  const bad = !isFinite(v) || v < s.min || v > s.max;
  $("row-" + s.key).classList.toggle("bad", bad);
  if (bad) return;
  values[s.key] = v; show(s, v);
  clearTimeout(timers[s.key]);
  timers[s.key] = setTimeout(() => send({[s.key]: v}), 250);   // each ISP write can tear a frame
}

async function send(obj) {
  try {
    const q = new URLSearchParams(obj).toString();
    const r = await api("/set?" + q, {method: "POST"});
    adopt(r);
    msg(flagText(r.flags), r.flags && r.flags.applied && r.flags.stored ? "ok" : "err");
  } catch (e) { msg(e.message, "err"); await load(true); }
}

const flagText = f => !f ? "" : (f.applied ? "applied" : "NOT applied") + ", " + (f.stored ? "stored" : "NOT stored") +
  (f.custom ? ", custom image tuning" : ", ISP at defaults");

function adopt(r) {
  for (const s of SETTINGS) if (s.key in r.values) { values[s.key] = r.values[s.key]; show(s, values[s.key]); }
}

async function resetOne(s) { clearTimeout(timers[s.key]); await send({[s.key]: s.default}); }

async function resetAll() {
  try {
    const r = await api("/reset", {method: "POST"});
    adopt(r); msg("all settings reset. " + flagText(r.flags), "ok");
  } catch (e) { msg(e.message, "err"); }
}

async function load(quiet) {
  try {
    const r = await api("/state");
    adopt(r); if (!quiet) msg(flagText(r.flags));
  } catch (e) { msg(e.message, "err"); }
}

function backup() {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(values, null, 2)], {type: "application/json"}));
  a.download = "dome-camera-" + new Date().toISOString().slice(0, 19).replace(/[:T]/g, "") + ".json";
  a.click(); URL.revokeObjectURL(a.href);
}

async function restore(file) {
  try {
    const d = JSON.parse(await file.text());
    const o = {};
    for (const s of SETTINGS) if (typeof d[s.key] === "number") o[s.key] = d[s.key];
    if (!Object.keys(o).length) throw new Error("no settings in that file");
    await send(o);
  } catch (e) { msg(e.message, "err"); }
}

let loop = 0;      // generation: a restarted preview makes the old loop stop
function startFrames() { loop++; frame(loop); }
function frame(gen) {
  if (gen !== loop || !$("live").checked) return;
  const full = document.querySelector("input[name=full]:checked").value;
  const img = new Image();
  img.onload = () => { if (gen === loop) { $("frame").src = img.src; setTimeout(frame, 800, gen); } };
  img.onerror = () => setTimeout(frame, 3000, gen);
  img.src = "/frame.jpg?full=" + full + "&q=80&t=" + Date.now();
}

async function init() {
  SETTINGS = (await api("/settings")).settings;
  build(); await load();
  $("resetAll").onclick = resetAll; $("refresh").onclick = () => load();
  $("backup").onclick = backup;
  $("restore").onclick = () => $("file").click();
  $("file").onchange = e => { if (e.target.files[0]) restore(e.target.files[0]); e.target.value = ""; };
  $("live").onchange = startFrames;
  document.querySelectorAll("input[name=full]").forEach(r => r.onchange = startFrames);
  startFrames();
}
init().catch(e => msg(e.message, "err"));
</script></body></html>
"""


def make_handler(host, port):

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            if isinstance(body, str):
                body = body.encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass    # the browser gave up on this request (a newer preview frame replaced it)

        def fail(self, code, text):
            self.send(code, text, "text/plain; charset=utf-8")

        def reply_state(self):
            code, body = state(host)
            if code != 200:
                return self.fail(502, f"{host}: {code} {body.decode('utf-8', 'replace')}")
            return self.send(200, body)

        def apply(self, parts):
            """Forward {"camera": {...}, "isp": {...}} (dome keys) and answer with the new state."""
            for api_name in ("camera", "isp"):
                if parts[api_name]:
                    code, body = dome_get(host, f"/api/{api_name}?{urllib.parse.urlencode(parts[api_name])}")
                    if code != 200:
                        return self.fail(502, f"{host}: {code} {body.decode('utf-8', 'replace')}")
            return self.reply_state()

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/":
                return self.send(200, PAGE, "text/html; charset=utf-8")
            if u.path == "/settings":
                return self.send(200, json.dumps({"settings": SETTINGS}))
            if u.path == "/state":
                return self.reply_state()
            if u.path == "/frame.jpg":
                q = dict(urllib.parse.parse_qsl(u.query))
                full = "1" if q.get("full") == "1" else "0"
                try:
                    quality = min(max(int(q.get("q", "80")), 1), 100)
                except ValueError:
                    return self.fail(400, "q must be a number")
                code, body = dome_get(host, f"/snapshot.jpg?full={full}&q={quality}")
                if code != 200:
                    return self.fail(502, f"{host}: {code}")
                return self.send(200, body, "image/jpeg")
            self.fail(404, "not found")

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/set":
                try:
                    parts = split(u.query)
                except ValueError as e:
                    return self.fail(400, str(e))
                if not (parts["camera"] or parts["isp"]):
                    return self.fail(400, "nothing to set")
                return self.apply(parts)
            if u.path == "/reset":
                # The dome's own ISP defaults, then exposure and gain (stored on the dome, so sent).
                code, body = dome_get(host, "/api/isp?defaults=1")
                if code != 200:
                    return self.fail(502, f"{host}: {code} {body.decode('utf-8', 'replace')}")
                cam = {}
                for s in SETTINGS:
                    if s["api"] == "camera":
                        _, dk, dv = to_dome(s["key"], s["default"])
                        cam[dk] = dv
                return self.apply({"camera": cam, "isp": {}})
            self.fail(404, "not found")

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True, help="dome address, e.g. 169.254.38.127")
    ap.add_argument("--port", type=int, default=8091)
    ap.add_argument("--bind", default="0.0.0.0", help="address to listen on (127.0.0.1 = this machine only)")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.bind, args.port), make_handler(args.host, args.port))
    print(f"camera config of {args.host} on http://{args.bind}:{args.port}  (Ctrl+C to stop)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
