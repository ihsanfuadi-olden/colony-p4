#!/usr/bin/env python3
"""Rack MQTT bridge: makes every P4 dome of this server look like a Gen2 (edge 3.0.x) device.

One MQTT connection per server (rack) instead of certificates and a broker session on every
dome. For each dome the bridge publishes and answers on the Gen2 topic scheme
(`fleet_agent/mqtt_router.py`, `telemetry_publisher.py`, `topic_handlers.py`), so existing
Gen2 fleet tooling can show and command DOME racks:

  rpi/<uid>/telemetry            every 15 s, Gen2 payload shape (+ "p4": raw /api/status, "via": rack)
  rpi/<uid>/availability         retained, online/offline as the bridge sees the dome
  rpi/<rack>/availability        retained, the bridge itself (its last will says offline)
  rpi/<uid>/command/system/reboot
  rpi/<uid>/command/camera/set_exposure | set_settings      -> response/camera
  rpi/<uid>/camera/exposure | camera/settings               -> response/camera
  rpi/<uid>/command/service/start | stop | restart | status -> response/service
  rpi/<uid>/command/get_services                            -> response/service
  rpi/<uid>/status                                          -> response/status
  rpi/<uid>/system/version/current | system/date | system/timezone -> response/system
  rpi/<uid>/command/system/set_timezone                     -> response/system
  rpi/<uid>/command/system/install_update {"url", "sha256"} -> update/state (retained)

Services map onto the dome: "oldenlabs-video-ffmpeg-recorder" (or "video-record") = recording,
"oldenlabs-video-uploader" = the server's puller pulling from this dome. Brightness, contrast
and sharpness are reported as not supported until the firmware has them. A retained per-dome
"online" stays after the bridge dies; consumers should also check rpi/<rack>/availability.

Usage (on the Pfizer server, next to p4_puller.py):
  MQTT_BROKER_IP=<endpoint> MQTT_CA_CERTS=... MQTT_CERTFILE=... MQTT_KEYFILE=... \\
      python3 services/p4_mqtt_bridge.py --rack <rack-id>
Development: --dome <uid>=<host> (repeatable) instead of the server's dome list; --no-tls.
"""
import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import paho.mqtt.client as mqtt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
try:
    import dome_client  # noqa: E402
except ImportError:     # inside the Pfizer server bundle: src/dome_client.py
    from src import dome_client  # noqa: E402

PREFIX = "rpi"
TELEMETRY_EVERY = 15        # Gen2 TelemetryPublisher interval
RESOLVE_EVERY = 60
RESOLVE_RETRY = 30          # an unreachable dome's name is looked up again at most this often
LIST_EVERY = 30
POLL_TIMEOUT = 5            # per-dome status timeout, so dead domes cannot stretch the cycle
OFFLINE_AFTER = 3           # missed polls in a row before a dome is published offline (a busy
                            # dome serves one request at a time, e.g. during an OTA upload)
POLL_WORKERS = 16
SEEN_IDS = 64               # recent correlation ids per dome: a QoS 1 redelivery runs once
UPLOAD_ACTIVE_S = 60        # pulled within this long = "uploader active"
NEVER = float("-inf")       # a time.monotonic() older than any other: due at once
NAME_TS = re.compile(r"_video_(\d{8}-\d{6})\.mp4$")
RECORDER_SERVICES = {"oldenlabs-video-ffmpeg-recorder", "video-record", "recorder"}
UPLOADER_SERVICES = {"oldenlabs-video-uploader", "video-upload", "uploader"}


def iso_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def correlation_id(payload):
    try:
        return (json.loads(payload) if payload else {}).get("correlation_id")
    except Exception:       # also RecursionError from deeply nested JSON
        return None


class Dome:
    def __init__(self, uid, host=None):
        self.uid = uid
        self.host = host
        self.resolved_at = NEVER    # time.monotonic() of the last name lookup
        self.status = None          # last /api/status, None while unreachable
        self.online = None          # last published availability
        self.update_busy = False
        self.busy_lock = threading.Lock()
        self.misses = 0
        self.seen_ids = deque(maxlen=SEEN_IDS)
        # One worker: this dome's commands run in arrival order (a stop is never overtaken by the
        # start after it); other domes have their own. The thread starts with the first command.
        self.commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"cmd-{uid}")


class Bridge:
    def __init__(self, client, rack, videos_dir=None, static=None, resolver=None, uid_source=None):
        self.client = client
        self.rack = rack
        self.videos_dir = videos_dir
        self.static = static or {}
        self.resolver = resolver
        self.uid_source = uid_source
        self.domes = {uid: Dome(uid, host) for uid, host in self.static.items()}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=POLL_WORKERS, thread_name_prefix="poll")

    # ---- dome list and addresses ----

    def refresh_domes(self):
        if not self.uid_source:
            return
        uids = set(self.uid_source())
        with self.lock:
            for uid in uids - self.domes.keys():
                logging.info("bridging dome %s", uid)
                self.domes[uid] = Dome(uid)
            for uid in self.domes.keys() - uids:
                logging.info("dome %s left the list", uid)
                d = self.domes.pop(uid)
                d.commands.shutdown(wait=False)
                self.publish_availability(d, False)

    def host_of(self, d):
        if d.uid in self.static:
            return self.static[d.uid]
        age = time.monotonic() - d.resolved_at
        if self.resolver and (age > RESOLVE_EVERY or ((not d.host or not d.status) and age > RESOLVE_RETRY)):
            d.resolved_at = time.monotonic()
            d.host = self.resolver(d.uid)
        return d.host

    # ---- publishing ----

    def topic(self, uid, suffix):
        return f"{PREFIX}/{uid}/{suffix}"

    def publish(self, uid, suffix, payload, qos=1, retain=False):
        self.client.publish(self.topic(uid, suffix), json.dumps(payload), qos=qos, retain=retain)

    def publish_availability(self, d, online):
        if d.online == online:
            return
        d.online = online
        self.publish(d.uid, "availability", {
            "state": "online" if online else "offline", "timestamp": iso_now(), "client_id": d.uid,
            "status_code": 0 if online else 2, "reason": None if online else "unreachable",
            "version": (d.status or {}).get("fw"), "via": self.rack,
        }, retain=True)

    def last_uploaded_epoch(self, uid, st):
        """From the puller's recent_file.txt in <videos>/raw/<uid>/. File names are in the dome's
        local time, so they are compared with the dome's own local time, not the server's."""
        if not self.videos_dir:
            return None
        try:
            with open(os.path.join(self.videos_dir, "raw", uid, "recent_file.txt")) as f:
                m = NAME_TS.search(f.read().strip())
            if not m:
                return None
            name_t = dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
            dome_t = dt.datetime.strptime(st["time"]["local"], "%Y%m%d-%H%M%S")
            return int(st["time"]["epoch_ms"] / 1000 - (dome_t - name_t).total_seconds())
        except (OSError, KeyError, ValueError):
            return None

    def telemetry(self, d):
        """Gen2 telemetry shape (`metrics_collector.py`) filled from the dome's /api/status.
        Fields the dome has no equivalent for are null; the raw status rides along in "p4"."""
        st = d.status
        rec, q, sd = st["recorder"], st["queue"], st["sd"]
        recording = rec["enabled"] and not rec.get("camera_failed") and rec.get("last_frame_age_ms", 1e9) < 5000
        disk_pct = round(100 * (1 - sd["free_mb"] / sd["total_mb"]), 1) if sd.get("mounted") and sd.get("total_mb") else None
        device_epoch = int(st["time"]["epoch_ms"] / 1000)
        last_up = self.last_uploaded_epoch(d.uid, st)
        return {
            "hardware": {"cpu_percent": None, "ram_percent": None, "temp_c": st.get("chip_temp_c"),
                         "disk_percent": disk_pct},
            "os_health": {"swap_percent": None, "tmpfs_percent": None, "fs_read_only": int(not sd.get("mounted")),
                          "packager_throttled": 0, "is_paused": int(not rec["enabled"]),
                          "disk_error_strikes": q.get("sd_errors", 0)},
            "network": {"wifi_signal_dbm": None, "tx_kbps": None, "rx_kbps": None},
            "services": {"recorder_active": int(recording),
                         "uploader_active": int(last_up is not None and device_epoch - last_up < UPLOAD_ACTIVE_S + 10),
                         "restart_flags": {}},
            "pipeline": {"mp4_queue_count": q["ram_count"] + q["sd_count"], "failed_queue_count": q.get("sd_corrupt", 0),
                         "staging_queue_count": q["sd_count"], "ram_staging_queue_count": 0,
                         "ram_ready_queue_count": q["ram_count"], "oldest_unuploaded_file_age_sec": None,
                         "last_uploaded_video_epoch": last_up, "device_epoch": device_epoch,
                         "sec_since_last_uploaded_video": max(0, device_epoch - last_up) if last_up else None},
            "agent_status": "healthy",
            "via": self.rack,
            "p4": st,
        }

    def poll_dome(self, d):
        if d.update_busy:
            return      # install_update follows the dome itself; it is busy taking the image
        host = self.host_of(d)
        st = dome_client.status(host, POLL_TIMEOUT) if host else None
        if st is not None and st.get("uid") != d.uid:
            # A stale or reassigned address: never publish another dome's state as this one.
            logging.warning("%s: %s answers as %s", d.uid, host, st.get("uid"))
            d.resolved_at = NEVER   # look the name up again next time
            st = None
        if st is None:
            d.misses += 1
            if d.misses >= OFFLINE_AFTER or d.online is None:
                d.status = None
                self.publish_availability(d, False)
            return
        d.misses = 0
        d.status = st
        self.publish_availability(d, True)
        self.publish(d.uid, "telemetry", self.telemetry(d), qos=0)

    def run_telemetry(self):
        last_list = NEVER
        while not self.stop.is_set():
            if time.monotonic() - last_list > LIST_EVERY:
                last_list = time.monotonic()
                try:
                    self.refresh_domes()
                except Exception as e:
                    logging.error("dome list refresh failed: %s", e)
            with self.lock:
                domes = list(self.domes.values())
            started = time.monotonic()
            # In parallel: a few unreachable domes must not stretch the cycle for the rack.
            for d, f in [(d, self.pool.submit(self.poll_dome, d)) for d in domes]:
                try:
                    f.result()
                except Exception as e:
                    logging.error("%s: telemetry failed: %s", d.uid, e)
            self.stop.wait(max(1, TELEMETRY_EVERY - (time.monotonic() - started)))

    # ---- broker connection and commands ----

    def on_connect(self, c, userdata, flags, reason_code, properties):
        if reason_code != 0:
            logging.error("broker refused: %s", reason_code)
            return
        logging.info("connected as %s", self.rack)
        c.subscribe([(f"{PREFIX}/+/command/#", 1), (f"{PREFIX}/+/status", 1),
                     (f"{PREFIX}/+/system/#", 1), (f"{PREFIX}/+/camera/#", 1)])
        with self.lock:
            c.publish(f"{PREFIX}/{self.rack}/availability",
                      json.dumps({"state": "online", "timestamp": iso_now(), "client_id": self.rack, "status_code": 0,
                                  "domes": sorted(self.domes)}), qos=1, retain=True)
            for d in self.domes.values():
                d.online = None     # republish availability after a reconnect

    def on_connect_fail(self, c, userdata):
        logging.warning("broker unreachable, retrying")

    def on_disconnect(self, c, userdata, flags, reason_code, properties):
        if reason_code != 0:
            logging.warning("broker connection lost (%s), reconnecting", reason_code)

    def on_message(self, client, userdata, msg):
        # Nothing may escape: an exception here ends paho's network thread for good, and the
        # process would stay up but deaf.
        try:
            self._on_message(msg)
        except Exception as e:
            logging.error("message on %s dropped: %r", msg.topic, e)

    def _on_message(self, msg):
        parts = msg.topic.split("/", 2)
        if len(parts) != 3 or parts[0] != PREFIX:
            return
        uid, path = parts[1], parts[2]
        with self.lock:
            d = self.domes.get(uid)
        if d is None:
            return      # not one of ours (or our own response echoed back)
        if msg.retain:
            return      # a retained message would run again after every bridge restart
        payload = msg.payload.decode("utf-8", "replace")
        handler = HANDLERS.get(path)
        if not handler:
            if not path.startswith(("response/", "telemetry", "availability", "update/")):
                logging.warning("%s: no handler for %s", uid, path)
            return
        cid = correlation_id(payload)
        if cid is not None:
            with d.busy_lock:
                if cid in d.seen_ids:
                    logging.info("%s: %s %s already handled (redelivery)", uid, path, cid)
                    return
                d.seen_ids.append(cid)
        # Never block the network loop on a dome call. install_update follows the dome for up to an
        # hour and refuses a second install itself: it gets its own thread rather than holding the
        # dome's other commands that long and running them late.
        if handler is h_install_update:
            threading.Thread(target=self._run_handler, args=(handler, d, payload, cid), daemon=True).start()
        else:
            d.commands.submit(self._run_handler, handler, d, payload, cid)

    def _run_handler(self, handler, d, payload, cid=None):
        try:
            handler(self, d, payload)
        except Exception as e:
            logging.error("%s: command failed: %s", d.uid, e)
            self.forget(d, cid)

    def forget(self, d, cid):
        """A command that did not complete: a retry with the same correlation id may run."""
        if cid is None:
            return
        with d.busy_lock:
            if cid in d.seen_ids:
                d.seen_ids.remove(cid)

    def host_or_raise(self, d):
        """Address of d, checked before every command: the dome answering there must be d, or
        a stale or reassigned address would send d's commands (reboot, update) to another dome."""
        for attempt in range(2):
            host = self.host_of(d)
            st = dome_client.status(host, POLL_TIMEOUT) if host else None
            if st is not None and st.get("uid") == d.uid:
                return host
            d.resolved_at = NEVER   # wrong dome, no answer or no address: look the name up once more
        raise RuntimeError(f"no answer from {d.uid}" if st is None else
                           f"{host} answers as {st.get('uid')}, not {d.uid}")


# Each handler replies on the Gen2 response topic with the request's correlation_id.

def h_reboot(b, d, payload):
    logging.warning("%s: reboot requested over MQTT", d.uid)
    dome_client.reboot(b.host_or_raise(d))


def h_set_exposure(b, d, payload):
    data = json.loads(payload or "{}")
    value = dome_client.set_exposure(b.host_or_raise(d), int(data["exposure"]))
    b.publish(d.uid, "response/camera", {"exposure": round(value / 100), "correlation_id": data.get("correlation_id")})


def h_set_settings(b, d, payload):
    data = json.loads(payload or "{}")
    applied, errors = {}, {}
    if "exposure" in data:
        applied["exposure"] = round(dome_client.set_exposure(b.host_or_raise(d), int(data["exposure"])) / 100)
    for key in ("brightness", "contrast", "sharpness"):
        if key in data:
            errors[key] = "not supported by this dome firmware"
    b.publish(d.uid, "response/camera", {"applied": applied, "errors": errors,
                                         "correlation_id": data.get("correlation_id")})


def h_get_exposure(b, d, payload):
    b.publish(d.uid, "response/camera", {"exposure": dome_client.get_exposure(b.host_or_raise(d)),
                                         "correlation_id": correlation_id(payload)})


def h_get_settings(b, d, payload):
    b.publish(d.uid, "response/camera", {"exposure": dome_client.get_exposure(b.host_or_raise(d)),
                                         "brightness": None, "contrast": None, "sharpness": None,
                                         "correlation_id": correlation_id(payload)})


def _service(payload):
    data = json.loads(payload or "{}")
    return data.get("service", ""), data.get("correlation_id")


def _service_state(b, d, name):
    st = dome_client.status(b.host_or_raise(d))
    if st is None:
        return "unknown"
    if name in RECORDER_SERVICES:
        return "active" if st["recorder"]["enabled"] and not st["recorder"].get("camera_failed") else "inactive"
    if name in UPLOADER_SERVICES:
        last = b.last_uploaded_epoch(d.uid, st)
        now = st["time"]["epoch_ms"] / 1000
        return "active" if last and now - last < UPLOAD_ACTIVE_S + 10 else "inactive"
    return "unknown"


def h_service(action):
    def handler(b, d, payload):
        name, cid = _service(payload)
        result = {"service": name, "action": action, "correlation_id": cid}
        if name not in RECORDER_SERVICES | UPLOADER_SERVICES:
            result.update(success=False, error="unknown service on a P4 dome")
        elif action in ("start", "stop", "restart") and name in UPLOADER_SERVICES:
            result.update(success=False, error="the server pulls from P4 domes; control it on the server")
        elif action == "start":
            result.update(success=dome_client.start_recording(b.host_or_raise(d)))
        elif action == "stop":
            result.update(success=dome_client.stop_recording(b.host_or_raise(d)))
        elif action == "restart":
            # Both steps always run and the outcome is always answered: a stop that timed out may
            # still have been applied, and recording must never stay off unseen.
            errors = []
            try:
                dome_client.stop_recording(b.host_or_raise(d))
            except Exception as e:
                errors.append(f"stop failed: {e}")
            try:
                result["success"] = dome_client.start_recording(b.host_or_raise(d))
            except Exception as e:
                errors.append(f"start failed: {e}")
            if errors:
                logging.error("%s: restart: %s", d.uid, "; ".join(errors))
                result.update(success=False, error="; ".join(errors))
                b.forget(d, cid)    # not done: a retry with the same id may run
        try:
            result["status"] = _service_state(b, d, name)
        except Exception:
            if "error" not in result:
                raise
            result["status"] = "unknown"    # the dome stopped answering: still report the failure
        b.publish(d.uid, "response/service", result)
    return handler


def h_get_services(b, d, payload):
    b.publish(d.uid, "response/service", {
        "services": {"oldenlabs-video-ffmpeg-recorder": _service_state(b, d, "oldenlabs-video-ffmpeg-recorder"),
                     "oldenlabs-video-uploader": _service_state(b, d, "oldenlabs-video-uploader")},
        "correlation_id": correlation_id(payload)})


def h_status(b, d, payload):
    host = b.host_or_raise(d)
    st = dome_client.status(host)
    b.publish(d.uid, "response/status", {"status": dome_client.fetch_status(host) if st else "OFFLINE",
                                         "system": st, "correlation_id": correlation_id(payload)})


def h_version(b, d, payload):
    st = dome_client.status(b.host_or_raise(d)) or {}
    b.publish(d.uid, "response/system", {"version": st.get("fw"), "slot": st.get("fw_slot"),
                                         "pending_verify": st.get("fw_pending_verify"),
                                         "correlation_id": correlation_id(payload)})


def h_date(b, d, payload):
    st = dome_client.status(b.host_or_raise(d)) or {}
    t = st.get("time", {})
    b.publish(d.uid, "response/system", {"date": t.get("local"), "epoch_ms": t.get("epoch_ms"),
                                         "valid": t.get("valid"), "correlation_id": correlation_id(payload)})


def h_get_timezone(b, d, payload):
    st = dome_client.status(b.host_or_raise(d)) or {}
    b.publish(d.uid, "response/system", {"timezone": st.get("time", {}).get("tz"),
                                         "correlation_id": correlation_id(payload)})


def h_set_timezone(b, d, payload):
    # The rack server sets every dome's timezone (the puller's --tz, kept on every poll), so a
    # change here would be undone within seconds and name segments in between in the wrong zone.
    data = json.loads(payload or "{}")
    st = dome_client.status(b.host_or_raise(d)) or {}
    b.publish(d.uid, "response/system", {"timezone": st.get("time", {}).get("tz"), "success": False,
                                         "error": "the rack server sets the timezone of its domes",
                                         "correlation_id": data.get("correlation_id")})


def h_install_update(b, d, payload):
    """{"url": firmware .bin, "sha256": hex, "version": label}: download, check, POST /api/ota, then
    follow the dome until the new image confirms itself or the dome rolls back. Progress goes to
    update/state (retained) with Gen2's state names."""
    data = json.loads(payload or "{}")
    cid = data.get("correlation_id")

    def state(s, **kw):
        b.publish(d.uid, "update/state", {"state": s, "timestamp": iso_now(), "correlation_id": cid, **kw},
                  retain=True)
        if s == "failed":
            b.forget(d, cid)    # not done: a retry with the same id may run

    with d.busy_lock:
        busy, d.update_busy = d.update_busy, True
    if busy:
        # Not retained: the retained state stays the running install's.
        b.publish(d.uid, "update/state", {"state": "failed", "timestamp": iso_now(), "correlation_id": cid,
                                          "reason": "install already in progress"})
        b.forget(d, cid)
        return
    try:
        url, sha = str(data.get("url", "")), str(data.get("sha256", ""))
        if not url.startswith(("http://", "https://")) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
            state("failed", reason="needs an http(s) url and the image's sha256")
            return
        host = b.host_or_raise(d)
        before = dome_client.status(host)
        if not before or "fw_slot" not in before or before.get("uid") != d.uid:
            state("failed", reason="dome status unavailable before the update")
            return
        state("downloading", url=url)
        with urllib.request.urlopen(url, timeout=120) as r:
            image = r.read()
        if hashlib.sha256(image).hexdigest() != sha.lower():
            state("failed", reason="sha256 mismatch")
            return
        state("installing", bytes=len(image), from_version=before.get("fw"))
        if b.host_or_raise(d) != host:     # the download took a while: still the same dome there?
            state("failed", reason="the dome's address changed during the download")
            return
        req = urllib.request.Request(f"http://{host}/api/ota", data=image, method="POST",
                                     headers=dome_client._headers())
        # Straight to the dome on the rack LAN, never through http_proxy (the download above may use it).
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=300) as r:
            r.read()
        state("validating")
        deadline = time.monotonic() + 3900     # the dome waits for the server as long as it takes; report after an hour
        rebooted = False
        last_up = before.get("uptime_s", 0)
        while time.monotonic() < deadline:
            time.sleep(5)
            st = dome_client.status(host)
            if st is None or st.get("uid") != d.uid:
                continue            # restarting (or not our dome at that address)
            # A restart shows as the uptime going down or the other slot running; a missed
            # status alone (a busy dome) is not one.
            rebooted = rebooted or st["uptime_s"] < last_up or st["fw_slot"] != before["fw_slot"]
            last_up = st["uptime_s"]
            if not rebooted:
                continue
            if st["fw_slot"] != before["fw_slot"] and not st["fw_pending_verify"]:
                state("success", version=st["fw"])
                return
            if st["fw_slot"] == before["fw_slot"]:
                state("failed_rolled_back", version=st["fw"])
                return
        state("failed", reason="not confirmed within an hour: the dome keeps the new image until the server "
                               "pulls from it, or rolls back at its next restart")
    except Exception as e:
        state("failed", reason=str(e))
    finally:
        d.update_busy = False


HANDLERS = {
    "command/system/reboot": h_reboot,
    "command/camera/set_exposure": h_set_exposure,
    "command/camera/set_settings": h_set_settings,
    "camera/exposure": h_get_exposure,
    "camera/settings": h_get_settings,
    "command/service/start": h_service("start"),
    "command/service/stop": h_service("stop"),
    "command/service/restart": h_service("restart"),
    "command/service/status": h_service("status"),
    "command/get_services": h_get_services,
    "status": h_status,
    "system/version/current": h_version,
    "system/date": h_date,
    "system/timezone": h_get_timezone,
    "command/system/set_timezone": h_set_timezone,
    "command/system/install_update": h_install_update,
}


def make_client(rack, args):
    protocol = mqtt.MQTTv311 if getattr(args, "mqtt311", False) else mqtt.MQTTv5     # Gen2 uses v5
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=rack, protocol=protocol)
    if not args.no_tls:
        client.tls_set(ca_certs=os.getenv("MQTT_CA_CERTS"), certfile=os.getenv("MQTT_CERTFILE"),
                       keyfile=os.getenv("MQTT_KEYFILE"))
    if os.getenv("MQTT_USERNAME"):
        client.username_pw_set(os.getenv("MQTT_USERNAME"), os.getenv("MQTT_PASSWORD"))
    client.will_set(f"{PREFIX}/{rack}/availability",
                    json.dumps({"state": "offline", "client_id": rack, "status_code": 2, "reason": "network"}),
                    qos=1, retain=True)
    client.reconnect_delay_set(min_delay=5, max_delay=60)
    client.suppress_exceptions = True       # a callback error is logged, never the end of the network thread
    paho_log = logging.getLogger("paho.mqtt.client")
    paho_log.setLevel(logging.WARNING)
    client.enable_logger(paho_log)
    return client


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rack", required=True, help="client id of this server on the broker")
    ap.add_argument("--broker", default=os.getenv("MQTT_BROKER_IP", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.getenv("MQTT_BROKER_PORT", 8883)))
    ap.add_argument("--no-tls", action="store_true", help="local test broker only")
    ap.add_argument("--mqtt311", action="store_true", help="MQTT 3.1.1 for brokers without v5 (default v5, as Gen2)")
    ap.add_argument("--dome", action="append", default=[], help="<uid>=<host>, instead of the server's dome list")
    ap.add_argument("--videos", default=None, help="server videos dir (for recent_file.txt)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    static = dict(s.split("=", 1) for s in args.dome)
    resolver = uid_source = None
    videos = args.videos
    if not static:
        # On the Pfizer server: same dome list and mDNS lookup as the puller.
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        sys.path.insert(0, root)
        from src.utils import get_ip_from_uid, get_videos_dir  # noqa: E402
        from p4_puller import dome_uids  # noqa: E402
        videos = videos or get_videos_dir()
        resolver = get_ip_from_uid
        uid_source = lambda: dome_uids(videos)  # noqa: E731

    client = make_client(args.rack, args)
    bridge = Bridge(client, args.rack, videos_dir=videos, static=static, resolver=resolver, uid_source=uid_source)

    logging.info("connecting to %s:%d as %s", args.broker, args.port, args.rack)
    client.on_connect = bridge.on_connect
    client.on_connect_fail = bridge.on_connect_fail
    client.on_disconnect = bridge.on_disconnect
    client.on_message = bridge.on_message
    # Connects in the network thread, which retries (reconnect_delay_set) while the broker is
    # unreachable, at startup as after a disconnect, instead of the bridge exiting.
    client.connect_async(args.broker, args.port, keepalive=60)
    client.loop_start()
    try:
        bridge.run_telemetry()
    except KeyboardInterrupt:
        pass
    finally:
        client.publish(f"{PREFIX}/{args.rack}/availability",
                       json.dumps({"state": "offline", "client_id": args.rack, "status_code": 1, "reason": "shutdown"}),
                       qos=1, retain=True)
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()
