"""HTTP replacements for the SSH commands the Pfizer server runs on Pi domes.

Drop-in helpers for gui.py / cleanup_old_videos.py when the domes are ESP32-P4:

  Pfizer today (SSH)                                         ESP32 dome (this module)
  ---------------------------------------------------------  ------------------------------
  systemctl is-active video-record.service -> fetch_status   fetch_status(host)
  systemctl start video-record + restart video-upload         start_recording(host)
  systemctl stop video-record.service                         stop_recording(host)
  cat ~/exposure.txt                                          get_exposure(host)   (Pi units: 100 us)
  echo N > ~/exposure.txt && v4l2-ctl exposure_time_absolute  set_exposure(host, N)
  touch/rm /dev/shm/upload_paused on every dome               nothing on the dome: the puller reads
                                                              the server's uploads_paused marker
  POST :8080/setup + SSH key exchange (setup_dome.sh)         setup(host, timezone, ntp_server, uid)
  sudo journalctl -u video-upload                             logs(host)
  sudo reboot                                                 reboot(host)

Standard library only.
"""
import http.client
import json
import logging
import os
import urllib.parse
import urllib.request

TIMEOUT = 10
CONNECT_TIMEOUT = 2   # a dome on the LAN accepts at once; a Pi whose firewall drops port 80 never does


def _default_token(path="/etc/default/p4-puller"):
    """The puller's DOME_TOKEN, for tools started without it (the GUI, setup_p4_dome.py).
    "" without the file, None when it exists but cannot be read (onboarding then refuses)."""
    try:
        with open(path) as f:
            token = ""
            for line in f:   # parsed as systemd's EnvironmentFile: spaces around = trimmed, last line wins
                name, eq, value = line.partition("=")
                if eq and name.strip() == "DOME_TOKEN":
                    token = value.strip().strip("\"'")
            return token
    except FileNotFoundError:
        return ""
    except OSError as e:
        logging.warning("cannot read the dome token from %s (%s): requests go without it", path, e)
        return None


TOKEN = os.environ.get("DOME_TOKEN") or _default_token()   # X-Dome-Token, once set with setup(..., token=...)


# Domes are on the rack LAN: never send their requests (and the token) through http_proxy.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _headers(extra=None):
    h = {"X-Dome-Token": TOKEN} if TOKEN else {}
    h.update(extra or {})
    return h


def _get(host, path, timeout=TIMEOUT):
    req = urllib.request.Request(f"http://{host}{path}", headers=_headers())
    with _opener.open(req, timeout=timeout) as r:
        return r.read(), dict(r.headers)


def _json(host, path, timeout=TIMEOUT):
    body, _ = _get(host, path, timeout)
    return json.loads(body)


def status(host, timeout=TIMEOUT):
    """Full /api/status dict, or None if unreachable or not a dome (a reply cut short included).
    Gives up after CONNECT_TIMEOUT when nothing accepts the connection, so the Pi fallback that
    follows is not held up. Sent without the token: /api/status is open, and the host is not
    yet known to be the dome."""
    conn = None
    try:
        conn = http.client.HTTPConnection(host, timeout=CONNECT_TIMEOUT)
        conn.connect()
        conn.sock.settimeout(timeout)
        conn.request("GET", "/api/status")
        r = conn.getresponse()
        st = json.loads(r.read()) if r.status == 200 else None
        return st if isinstance(st, dict) else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        if conn:
            conn.close()


def fetch_status(host):
    """Same strings the Pfizer GUI shows: RECORDING, STOPPED, OFFLINE, VIDEO_RECORD_FAILED - reboot DOME."""
    return status_text(status(host))


def status_text(st):
    """fetch_status for a /api/status dict already fetched (None: OFFLINE)."""
    if st is None:
        return "OFFLINE"
    rec = st["recorder"]
    failed = "VIDEO_RECORD_FAILED - reboot DOME"
    if not st["camera"]["ok"] or rec.get("camera_failed"):
        return failed
    if not rec["enabled"]:
        return "STOPPED"
    # No frame for 5 s while recording: the camera is stuck. The segment age is not checked: right
    # after Start it still counts from before the stop, and the dome itself reboots after 60 s
    # without a segment (camera_failed after repeated tries).
    if rec.get("last_frame_age_ms", 0) > 5000:
        return failed
    return "RECORDING"


SD_ALERTS = {   # sd.health -> (short tag for the GUI, start of the full text)
    "failing": ("SD CARD FAILING", "SD card failing"),
    "missing": ("SD CARD FAULT", "SD card missing or unreadable"),
    "none": ("NO SD CARD", "No SD card"),
}


def sd_alert(st):
    """(tag, text) when a P4 dome has no working SD card, so no backup if the server stops; else None.
    Firmware 0.3.7+ reports sd.health (ok and checking are fine). Older firmware reports only
    sd.mounted (and maybe sd.expected): not mounted is the alert, every production dome has a card."""
    sd = (st or {}).get("sd")
    if not isinstance(sd, dict):
        return None
    health = sd.get("health")
    if health not in ("ok", "checking", *SD_ALERTS):   # older firmware, or a state unknown here
        health = "ok" if sd.get("mounted", True) else "missing" if sd.get("expected") else "none"
    if health not in SD_ALERTS:
        return None
    tag, what = SD_ALERTS[health]
    return tag, f"{what}: no backup if the server stops"


def p4_at(host, uid=None, logger=None):
    """True if a P4 dome answers at host and, given uid, it is that dome. False otherwise: a Pi
    (use SSH), nothing, or another P4 dome at a stale address (never send uid's commands to it)."""
    st = status(host)
    if st is None:
        return False
    if uid and st.get("uid") != uid.strip().lower():
        (logger or logging).warning("%s answers as %s, not %s: command not sent", host, st.get("uid"), uid)
        return False
    return True


def start_recording(host):
    return _json(host, "/api/record?enable=1")["enabled"]


def stop_recording(host):
    return not _json(host, "/api/record?enable=0")["enabled"]


def get_exposure(host):
    """Exposure in the Pi GUI's units (exposure_time_absolute, 100 us steps, 1..1000)."""
    us = _json(host, "/api/camera")["camera"]["exposure_us"]
    return max(1, min(1000, round(us / 100)))


def set_exposure(host, value):
    """value in Pi units (100 us). The dome clamps to its frame time (<= ~99.9 ms at 10 fps)."""
    value = max(1, min(1000, int(value)))
    return _json(host, f"/api/camera?exposure_us={value * 100}")["camera"]["exposure_us"]


def setup(host, timezone=None, ntp_server=None, uid=None, token=None):
    """token: 16-64 chars; once set, every call except /api/status needs it (set DOME_TOKEN)."""
    body = {k: v for k, v in {"timezone": timezone, "ntp_server": ntp_server, "uid": uid,
                              "token": token}.items() if v is not None}
    req = urllib.request.Request(f"http://{host}/api/setup", data=json.dumps(body).encode(),
                                 headers=_headers({"Content-Type": "application/json"}), method="POST")
    with _opener.open(req, timeout=TIMEOUT) as r:
        return json.loads(r.read())


def logs(host, since=0):
    """Returns (text, next_since)."""
    body, headers = _get(host, f"/api/logs?since={since}")
    return body.decode("utf-8", "replace"), int(headers.get("X-Log-Next", since))


def snapshot(host, full=False, quality=85):
    body, _ = _get(host, f"/snapshot.jpg?q={quality}&full={1 if full else 0}")
    return body


def reboot(host):
    _get(host, "/api/reboot")


def ota_confirm(host):
    """Keep a freshly updated image now instead of waiting for its self-check (see README, OTA)."""
    req = urllib.request.Request(f"http://{host}/api/ota/confirm", data=b"", headers=_headers(), method="POST")
    with _opener.open(req, timeout=TIMEOUT) as r:
        return json.loads(r.read())
