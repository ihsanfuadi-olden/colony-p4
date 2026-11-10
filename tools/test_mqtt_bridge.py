"""Tests for server/p4_mqtt_bridge.py with a local MQTT broker (amqtt) and a fake dome.

Checks the Gen2 topic scheme end to end: availability (retained), telemetry shape, camera
get/set, service start/stop/status, one dome's commands in arrival order, a restart whose stop or
start fails, a payload that breaks the JSON parser, status, version, date, timezone, firmware
update via install_update (fake OTA), an unreachable dome going offline, and a broker unreachable
at startup (retried and logged). With --live <host> it also
bridges the real dome READ-ONLY (telemetry, exposure, status, version; no writes).

Usage: python tools/test_mqtt_bridge.py [--live 169.254.38.127]
Needs: pip install paho-mqtt amqtt
"""
import argparse
import asyncio
import hashlib
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paho.mqtt.client as mqtt
from amqtt.broker import Broker

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "server"))
import p4_mqtt_bridge as bridge_mod  # noqa: E402

PORT = 18830


def start_broker():
    loop = asyncio.new_event_loop()
    config = {"listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{PORT}"}},
              "sys_interval": 0, "auth": {"allow-anonymous": True}, "topic-check": {"enabled": False}}
    broker = Broker(config, loop=loop)
    ready = threading.Event()

    def run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(broker.start())
        ready.set()
        loop.run_forever()
    threading.Thread(target=run, daemon=True).start()
    ready.wait(10)


class FakeDome:
    def __init__(self):
        self.recording = True
        self.exposure_us = 30000
        self.tz = "UTC0"
        self.fw, self.slot, self.pending = "0.3.3", "ota_0", False
        self.ota_bytes = None
        self.reboots = 0
        self.uid = "p4-fake"
        self.boot_t = time.time() - 100
        self.rollback = False       # next OTA: the new image fails and the bootloader goes back
        self.record_delay = {}      # "0"/"1" -> s the /api/record?enable= call takes
        self.fail_start = False     # /api/record?enable=1 answers 500
        self.fail_stop = False      # /api/record?enable=0 is applied, then answers 500 (a lost reply)

    def status(self):
        return {"uid": self.uid, "fw": self.fw, "fw_slot": self.slot, "fw_pending_verify": self.pending,
                "uptime_s": int(time.time() - self.boot_t), "chip_temp_c": 43.0,
                "time": {"valid": True, "epoch_ms": int(time.time() * 1000), "local": "20261105-120000", "tz": self.tz},
                "camera": {"ok": True, "exposure_us": self.exposure_us},
                "recorder": {"enabled": self.recording, "camera_failed": False, "last_frame_age_ms": 50,
                             "last_segment_age_ms": 3000},
                "queue": {"ram_count": 1, "sd_count": 0, "sd_errors": 0, "sd_corrupt": 0},
                "sd": {"mounted": True, "total_mb": 7423, "free_mb": 5930}}


def fake_handler(dome):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path == "/api/status":
                return self.reply(dome.status())
            if u.path == "/api/record":
                if "enable" in q:
                    time.sleep(dome.record_delay.get(q["enable"], 0))
                    if q["enable"] == "1" and dome.fail_start:
                        self.send_response(500)
                        self.end_headers()
                        return
                    dome.recording = q["enable"] == "1"
                    if q["enable"] == "0" and dome.fail_stop:
                        self.send_response(500)
                        self.end_headers()
                        return
                return self.reply({"enabled": dome.recording})
            if u.path == "/api/camera":
                if "exposure_us" in q:
                    dome.exposure_us = int(q["exposure_us"])
                return self.reply({"camera": {"exposure_us": dome.exposure_us}})
            if u.path == "/api/reboot":
                dome.reboots += 1
                return self.reply({"rebooting": True})
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(n)
            if self.path == "/api/setup":
                dome.tz = json.loads(body).get("timezone", dome.tz)
                return self.reply({"timezone": dome.tz})
            if self.path == "/api/ota":
                dome.ota_bytes = body
                if not dome.rollback:     # A/B: the image goes to the other slot, "confirmed" at once
                    dome.fw, dome.pending = "0.3.4", False
                    dome.slot = "ota_1" if dome.slot == "ota_0" else "ota_0"
                dome.boot_t = time.time()                                       # after a restart
                return self.reply({"updated": True})
            self.send_response(404)
            self.end_headers()
    return H


class Image(BaseHTTPRequestHandler):
    data = b"\xe9" + os.urandom(4096)

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.data)))
        self.end_headers()
        self.wfile.write(self.data)


def silent_listener():
    """Accepts connections and never answers, like a dome that hangs."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(64)
    held = []
    threading.Thread(target=lambda: [held.append(s.accept()) for _ in iter(int, 1)], daemon=True).start()
    return f"127.0.0.1:{s.getsockname()[1]}"


def relay(port, to_port):
    """From now on, pipes each connection to `port` through to `to_port` (a broker coming up)."""
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.listen(4)

    def pipe(a, b):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
        except OSError:
            pass
        finally:
            a.close()
            b.close()

    def accept():
        while True:
            c, _ = s.accept()
            u = socket.create_connection(("127.0.0.1", to_port))
            threading.Thread(target=pipe, args=(c, u), daemon=True).start()
            threading.Thread(target=pipe, args=(u, c), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()


def serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"127.0.0.1:{srv.server_address[1]}"


class Observer:
    def __init__(self):
        self.msgs = []
        self.lock = threading.Lock()
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="observer", protocol=mqtt.MQTTv311)
        self.c.on_message = self.on_message
        self.c.connect("127.0.0.1", PORT)
        self.c.subscribe("rpi/#", qos=1)
        self.c.loop_start()

    def on_message(self, c, u, m):
        try:
            payload = json.loads(m.payload)
        except (ValueError, RecursionError):
            payload = m.payload
        with self.lock:
            self.msgs.append((m.topic, payload, m.retain))

    def send(self, topic, payload):
        self.c.publish(topic, json.dumps(payload), qos=1)

    def wait(self, topic, pred=lambda p: True, timeout=10, since=0):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                for t, p, _ in self.msgs[since:]:
                    if t == topic and pred(p):
                        return p
            time.sleep(0.1)
        return None

    def mark(self):
        with self.lock:
            return len(self.msgs)


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        check.failed = True


check.failed = False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", default="", help="real dome host for read-only checks")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    bridge_mod.TELEMETRY_EVERY = 2

    start_broker()
    dome = FakeDome()
    _, fake_host = serve(fake_handler(dome))
    _, img_host = serve(Image)
    hung_host = silent_listener()
    domes = {"p4-fake": fake_host, "p4-gone": "127.0.0.1:9", "p4-hung": hung_host}
    live_uid = None
    if args.live:
        live_st = json.loads(urllib.request.urlopen(f"http://{args.live}/api/status", timeout=10).read())
        live_uid = live_st["uid"]
        domes[live_uid] = args.live

    obs = Observer()
    time.sleep(0.5)

    class Args:
        no_tls = True
        mqtt311 = True      # amqtt has no MQTT 5
    client = bridge_mod.make_client("rack-test", Args)
    b = bridge_mod.Bridge(client, "rack-test", static=domes)
    client.on_message = b.on_message
    client.on_connect = b.on_connect
    client.connect("127.0.0.1", PORT)
    client.loop_start()
    threading.Thread(target=b.run_telemetry, daemon=True).start()

    rack = obs.wait("rpi/rack-test/availability")
    check(rack and rack["state"] == "online" and rack["domes"] == sorted(domes), "rack availability online, lists its domes")
    avail = obs.wait("rpi/p4-fake/availability")
    check(avail and avail["state"] == "online" and avail["via"] == "rack-test", "availability online (via rack)")
    tel = obs.wait("rpi/p4-fake/telemetry")
    check(tel is not None and set(tel) >= {"hardware", "os_health", "network", "services", "pipeline"}
          and tel["services"]["recorder_active"] == 1 and tel["hardware"]["temp_c"] == 43.0
          and tel["p4"]["uid"] == "p4-fake", "telemetry in Gen2 shape, recorder_active, raw p4 block")
    gone = obs.wait("rpi/p4-gone/availability")
    check(gone and gone["state"] == "offline", "unreachable dome published offline")
    hung = obs.wait("rpi/p4-hung/availability", timeout=15)
    m0 = obs.mark()
    time.sleep(9)
    with obs.lock:
        tels = [t for t, p, _ in obs.msgs[m0:] if t == "rpi/p4-fake/telemetry"]
    check(hung and hung["state"] == "offline" and len(tels) >= 2,
          f"dome that never answers: offline after the poll timeout; others keep telemetry ({len(tels)} in 9 s)")

    m = obs.mark()
    obs.send("rpi/p4-fake/camera/exposure", {"correlation_id": "c1"})
    r = obs.wait("rpi/p4-fake/response/camera", lambda p: p.get("correlation_id") == "c1", since=m)
    check(r and r["exposure"] == 300, "get exposure in Pi units (300)")

    obs.send("rpi/p4-fake/command/camera/set_exposure", {"exposure": 450, "correlation_id": "c2"})
    r = obs.wait("rpi/p4-fake/response/camera", lambda p: p.get("correlation_id") == "c2", since=m)
    check(r and r["exposure"] == 450 and dome.exposure_us == 45000, "set exposure 450 -> 45 ms on the dome")

    obs.send("rpi/p4-fake/command/camera/set_settings", {"exposure": 300, "contrast": 60, "correlation_id": "c3"})
    r = obs.wait("rpi/p4-fake/response/camera", lambda p: p.get("correlation_id") == "c3", since=m)
    check(r and r["applied"] == {"exposure": 300} and "contrast" in r["errors"], "set_settings: exposure applied, contrast reported unsupported")

    obs.send("rpi/p4-fake/command/service/stop", {"service": "oldenlabs-video-ffmpeg-recorder", "correlation_id": "c4"})
    r = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "c4", since=m)
    check(r and r["success"] and r["status"] == "inactive" and not dome.recording, "service stop = recording off")
    obs.send("rpi/p4-fake/command/service/start", {"service": "oldenlabs-video-ffmpeg-recorder", "correlation_id": "c5"})
    r = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "c5", since=m)
    check(r and r["status"] == "active" and dome.recording, "service start = recording on")

    # One dome's commands run in arrival order: a slow stop is never overtaken by the start after it.
    dome.record_delay = {"0": 1.5}
    m1 = obs.mark()
    obs.send("rpi/p4-fake/command/service/stop", {"service": "oldenlabs-video-ffmpeg-recorder", "correlation_id": "o1"})
    obs.send("rpi/p4-fake/command/service/start", {"service": "oldenlabs-video-ffmpeg-recorder", "correlation_id": "o2"})
    r1 = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "o1", since=m1)
    r2 = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "o2", since=m1)
    with obs.lock:
        order = [p.get("correlation_id") for t, p, _ in obs.msgs[m1:] if t == "rpi/p4-fake/response/service"]
    dome.record_delay = {}
    check(r1 and r2 and order == ["o1", "o2"] and dome.recording,
          "stop then start for one dome: run in that order, recording on at the end")

    dome.fail_start = True
    obs.send("rpi/p4-fake/command/service/restart", {"service": "oldenlabs-video-ffmpeg-recorder", "correlation_id": "o3"})
    r = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "o3", since=m1)
    dome.fail_start = False
    check(r and r["success"] is False and "start failed" in r.get("error", "") and r["status"] == "inactive"
          and not dome.recording, "restart whose start fails: answered with the failure, not silent")
    obs.send("rpi/p4-fake/command/service/start", {"service": "oldenlabs-video-ffmpeg-recorder", "correlation_id": "o4"})
    r = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "o4", since=m1)
    check(r and dome.recording, "recording on again after the failed restart")

    dome.fail_stop = True
    obs.send("rpi/p4-fake/command/service/restart", {"service": "oldenlabs-video-ffmpeg-recorder", "correlation_id": "o5"})
    r = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "o5", since=m1)
    dome.fail_stop = False
    check(r and r["success"] is False and "stop failed" in r.get("error", "") and r["status"] == "active"
          and dome.recording, "restart whose stop reply is lost: start still sent, recording on, answered")

    # A payload that breaks the JSON parser must not end the bridge's network thread.
    obs.c.publish("rpi/p4-fake/system/version/current", "[" * 100000 + "]" * 100000, qos=1)
    obs.send("rpi/p4-fake/system/version/current", {"correlation_id": "o6"})
    r = obs.wait("rpi/p4-fake/response/system", lambda p: p.get("correlation_id") == "o6", since=m1)
    check(r and r["version"] == "0.3.3", "deeply nested JSON payload: dropped, the next command still answered")

    obs.send("rpi/p4-fake/status", {"correlation_id": "c6"})
    r = obs.wait("rpi/p4-fake/response/status", lambda p: p.get("correlation_id") == "c6", since=m)
    check(r and r["status"] == "RECORDING", "status = RECORDING (GUI string)")

    obs.send("rpi/p4-fake/system/version/current", {"correlation_id": "c7"})
    r = obs.wait("rpi/p4-fake/response/system", lambda p: p.get("correlation_id") == "c7", since=m)
    check(r and r["version"] == "0.3.3", "version")

    obs.send("rpi/p4-fake/command/system/reboot", {"correlation_id": "r1"})
    obs.send("rpi/p4-fake/command/system/reboot", {"correlation_id": "r1"})     # QoS 1 redelivery
    time.sleep(2)
    check(dome.reboots == 1, "redelivered command (same correlation_id) runs once")

    obs.send("rpi/p4-fake/command/system/set_timezone", {"timezone": "EST5EDT,M3.2.0,M11.1.0", "correlation_id": "c8"})
    r = obs.wait("rpi/p4-fake/response/system", lambda p: p.get("correlation_id") == "c8", since=m)
    check(r and r["success"] is False and r["timezone"] == "UTC0" and dome.tz == "UTC0",
          "set timezone refused: the rack server owns it (dome unchanged)")

    obs.send("rpi/p4-fake/command/get_services", {"correlation_id": "c8b"})
    r = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "c8b", since=m)
    check(r and r["services"] == {"oldenlabs-video-ffmpeg-recorder": "active", "oldenlabs-video-uploader": "inactive"},
          "get_services answers (recorder active, uploader inactive without pulls)")
    obs.send("rpi/p4-fake/command/service/status", {"service": "oldenlabs-video-uploader", "correlation_id": "c8c"})
    r = obs.wait("rpi/p4-fake/response/service", lambda p: p.get("correlation_id") == "c8c", since=m)
    check(r and r["status"] == "inactive", "uploader service status answers")

    sha = hashlib.sha256(Image.data).hexdigest()
    obs.send("rpi/p4-fake/command/system/install_update",
             {"url": f"http://{img_host}/fw.bin", "sha256": sha, "correlation_id": "c9"})
    r = obs.wait("rpi/p4-fake/update/state", lambda p: p.get("state") in ("success", "failed", "failed_rolled_back"),
                 timeout=30, since=m)
    check(r and r["state"] == "success" and dome.ota_bytes == Image.data, "install_update: downloaded, checked, OTA'd, confirmed")
    obs.send("rpi/p4-fake/command/system/install_update",
             {"url": f"http://{img_host}/fw.bin", "sha256": "00" * 32, "correlation_id": "c10"})
    r = obs.wait("rpi/p4-fake/update/state", lambda p: p.get("correlation_id") == "c10" and p.get("state") == "failed",
                 timeout=15, since=m)
    check(r and "sha256" in r["reason"], "install_update: wrong sha256 refused")
    obs.send("rpi/p4-fake/command/system/install_update",
             {"url": f"http://{img_host}/fw.bin", "sha256": sha, "correlation_id": "c10"})
    r = obs.wait("rpi/p4-fake/update/state", lambda p: p.get("correlation_id") == "c10"
                 and p.get("state") in ("success", "failed_rolled_back") , timeout=30, since=m)
    check(r and r["state"] == "success", "install_update retried with the same correlation_id after a failure: runs again")
    obs.send("rpi/p4-fake/command/system/install_update", {"url": f"http://{img_host}/fw.bin", "correlation_id": "c12"})
    r = obs.wait("rpi/p4-fake/update/state", lambda p: p.get("correlation_id") == "c12", timeout=15, since=m)
    check(r and r["state"] == "failed" and "sha256" in r["reason"], "install_update without a sha256: refused")
    obs.send("rpi/p4-fake/command/system/install_update",
             {"url": "file:///etc/passwd", "sha256": sha, "correlation_id": "c13"})
    r = obs.wait("rpi/p4-fake/update/state", lambda p: p.get("correlation_id") == "c13", timeout=15, since=m)
    check(r and r["state"] == "failed", "install_update from a file:// url: refused")

    dome.rollback = True
    dome.boot_t = time.time() - 100     # up a while before this update
    obs.send("rpi/p4-fake/command/system/install_update",
             {"url": f"http://{img_host}/fw.bin", "sha256": sha, "correlation_id": "c14"})
    r = obs.wait("rpi/p4-fake/update/state", lambda p: p.get("correlation_id") == "c14"
                 and p.get("state") in ("success", "failed", "failed_rolled_back"), timeout=30, since=m)
    check(r and r["state"] == "failed_rolled_back", "install_update: image that rolls back reported as rolled back")
    dome.rollback = False

    check(bridge_mod.dome_client.p4_at(fake_host, "p4-fake") and not bridge_mod.dome_client.p4_at(fake_host, "p4-other")
          and not bridge_mod.dome_client.p4_at("127.0.0.1:9", "p4-fake"),
          "GUI guard p4_at: true only for the expected dome")

    # Another dome now answers at p4-fake's address: no commands, no telemetry under p4-fake.
    dome.uid = "p4-intruder"
    reboots = dome.reboots
    obs.send("rpi/p4-fake/command/system/reboot", {"correlation_id": "w1"})
    time.sleep(13)
    m3 = obs.mark()
    time.sleep(6)
    with obs.lock:
        tel_after = [p for t, p, _ in obs.msgs[m3:] if t == "rpi/p4-fake/telemetry"]
    check(dome.reboots == reboots and not tel_after,
          "wrong dome at the address: reboot not sent to it, no telemetry published as p4-fake")
    dome.uid = "p4-fake"
    obs.send("rpi/p4-gone/command/system/install_update",
             {"url": f"http://{img_host}/fw.bin", "sha256": sha, "correlation_id": "c11"})
    r = obs.wait("rpi/p4-gone/update/state", lambda p: p.get("correlation_id") == "c11", timeout=15, since=m)
    check(r and r["state"] == "failed", "install_update without the dome's status: failed, never reported as success")

    # Broker unreachable when the bridge starts: it keeps running and connects once the broker answers.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        late_port = s.getsockname()[1]
    m4 = obs.mark()
    proc = subprocess.Popen([sys.executable, bridge_mod.__file__, "--rack", "rack-late", "--broker", "127.0.0.1",
                             "--port", str(late_port), "--no-tls", "--mqtt311", "--dome", "p4-late=127.0.0.1:9"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        time.sleep(6)       # a refused connect takes up to ~2 s on Windows (it retries the SYN)
        alive = proc.poll() is None
        relay(late_port, PORT)
        r = obs.wait("rpi/rack-late/availability", lambda p: p.get("state") == "online", timeout=20, since=m4)
    finally:
        proc.kill()
        err = proc.communicate()[1].decode("utf-8", "replace")
    check(alive and r, "broker unreachable at startup: bridge keeps retrying, connects once the broker answers")
    check("broker unreachable, retrying" in err, "failed broker connection attempts are logged")

    if args.live:
        tel = obs.wait(f"rpi/{live_uid}/telemetry", timeout=15)
        check(tel and tel["p4"]["uid"] and tel["services"]["recorder_active"] == 1, f"LIVE telemetry from {args.live} (recording)")
        obs.send(f"rpi/{live_uid}/camera/exposure", {"correlation_id": "L1"})
        r = obs.wait(f"rpi/{live_uid}/response/camera", lambda p: p.get("correlation_id") == "L1", since=m)
        check(r and r["exposure"] == 300, "LIVE get exposure = 300")
        obs.send(f"rpi/{live_uid}/status", {"correlation_id": "L2"})
        r = obs.wait(f"rpi/{live_uid}/response/status", lambda p: p.get("correlation_id") == "L2", since=m)
        check(r and r["status"] == "RECORDING", "LIVE status = RECORDING")
        obs.send(f"rpi/{live_uid}/system/version/current", {"correlation_id": "L3"})
        r = obs.wait(f"rpi/{live_uid}/response/system", lambda p: p.get("correlation_id") == "L3", since=m)
        check(r and r["version"], f"LIVE version = {r and r['version']}")

    b.stop.set()
    print("ALL PASS" if not check.failed else "SOME TESTS FAILED")
    sys.exit(1 if check.failed else 0)


if __name__ == "__main__":
    main()
