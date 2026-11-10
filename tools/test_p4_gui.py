#!/usr/bin/env python3
"""Headless tests of the Pfizer GUI patched for ESP32-P4 domes (server/pfizer_p4/gui.py).

Runs the real GUI (offscreen Qt) against fake domes on 127.0.0.1, on Linux (WSL Ubuntu here,
standalone Ubuntu on the server). Covers: status strings (RECORDING, STOPPED, failed camera,
stuck pipeline, API down, no ping, no address, another dome at the address), SD card alert
(0.3.6 not mounted, 0.3.7 health missing / failing / checking, table flag, badge next to the
selected uid, cleared when a card is in, never Pi domes), the dome probe (reply cut short,
address that drops connections), Start/Stop per dome, Start All, Stop All with its confirm and
past a dome that refuses (401), exposure read/write in Pi units, preview path resolution (raw,
used_raw_videos, quarantine, missing), cable-swap alert, disk bar, constants watcher, Add devices
(ESP32 setup, rack token, Pi uids handed to the Pi script, unparsable constants.py rebuilt).

--live UID=ADDR is READ-ONLY against a real dome: status, exposure read (dialog cancelled),
preview of a segment copied from --copy-from. Every dome write and SSH call raises instead.

Usage: ~/.venvs/p4-gui/bin/python tools/test_p4_gui.py [--dir DIR] [--shot gui.png]
       ~/.venvs/p4-gui/bin/python tools/test_p4_gui.py --live p4d07f25=169.254.38.127 \
           [--copy-from server_data_soak033/raw/p4d07f25] [--shot live.png]
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_p4_gui  # noqa: E402

FAILED = "VIDEO_RECORD_FAILED - reboot DOME"
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))


class FakeDome:
    """The /api/status, /api/record, /api/camera and /api/setup parts of the dome API."""

    def __init__(self, uid, recording=True, camera_ok=True, frame_age_ms=3, exposure_us=30010, sd=True):
        self.uid, self.recording, self.camera_ok = uid, recording, camera_ok
        self.frame_age_ms, self.exposure_us = frame_age_ms, exposure_us
        self.calls = []
        self.setup_body = None
        self.token = None   # when set, everything but /api/status needs X-Dome-Token
        self.cut = False    # when set, /api/status replies are cut short
        self.junk = False   # when set, /api/status answers a JSON array (another device at the address)
        self.status_tokens = []   # X-Dome-Token of each /api/status request
        self.sd = {"mounted": True, "total_mb": 30436, "free_mb": 29001} if sd is True else sd

    def status(self):
        st = {"uid": self.uid, "fw": "test",
              "camera": {"ok": self.camera_ok, "exposure_us": self.exposure_us},
              "recorder": {"enabled": self.recording, "camera_failed": False,
                           "last_frame_age_ms": self.frame_age_ms, "last_segment_age_ms": 3000}}
        if self.sd is not None:   # None: firmware before the sd block
            st["sd"] = self.sd
        return st


def make_handler(dome):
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
            dome.calls.append(self.path)
            u = urllib.parse.urlparse(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path == "/api/status" and dome.cut:
                body = json.dumps(dome.status()).encode()   # connection closes halfway through the body
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[:len(body) // 2])
                self.close_connection = True
                return
            if u.path == "/api/status":
                dome.status_tokens.append(self.headers.get("X-Dome-Token"))
                return self.reply([] if dome.junk else dome.status())
            if dome.token and self.headers.get("X-Dome-Token") != dome.token:
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if u.path == "/api/record":
                if "enable" in q:
                    dome.recording = q["enable"] == "1"
                return self.reply({"enabled": dome.recording})
            if u.path == "/api/camera":
                if "exposure_us" in q:
                    dome.exposure_us = min(int(q["exposure_us"]), 99900)  # firmware clamps to the frame time
                return self.reply({"camera": dome.status()["camera"], "restart_required": False})
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            dome.calls.append(self.path)
            dome.setup_body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.reply({"device_uid": dome.uid, "timezone": dome.setup_body.get("timezone", ""),
                        "ntp_server": dome.setup_body.get("ntp_server", ""), "auth_required": False})
    return H


def serve(dome):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(dome))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"127.0.0.1:{srv.server_address[1]}"


def dropping_port():
    """An address whose connection attempts go unanswered, like a firewall that drops them:
    a listening socket whose backlog is full. Returns (address, sockets to keep open)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(0)
    addr = srv.getsockname()
    held = [srv]
    for _ in range(8):
        c = socket.socket()
        c.settimeout(0.5)
        try:
            c.connect(addr)
            held.append(c)
        except OSError:
            c.close()
            return f"127.0.0.1:{addr[1]}", held
    raise RuntimeError("could not fill the backlog")


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"127.0.0.1:{port}"


class Popen:
    """Stands in for VLC: records the command line."""
    calls = []

    def __init__(self, cmd, **kw):
        Popen.calls.append(cmd)

    def poll(self):
        return 0


def start_gui(run, domes, live=False):
    """Import the GUI from the run folder with the same environment run_p4_gui.py gives it."""
    run, videos, env = run_p4_gui.prepare(run, domes=domes)
    os.environ.update(env)
    os.chdir(run)
    sys.path.insert(0, run)
    from PyQt5.QtWidgets import QApplication, QMessageBox
    app = QApplication.instance() or QApplication(sys.argv)
    import gui

    boxes = []
    answer = {"question": QMessageBox.No}
    QMessageBox.warning = staticmethod(lambda parent, title, text, *a: boxes.append(("warning", title, text)))
    QMessageBox.information = staticmethod(lambda parent, title, text, *a: boxes.append(("information", title, text)))
    QMessageBox.question = staticmethod(lambda parent, title, text, *a: boxes.append(("question", title, text))
                                        or answer["question"])
    if live:
        def refuse(*a, **kw):
            boxes.append(("blocked", "", repr(a)))
            raise RuntimeError("write blocked in --live mode")
        for name in ("start_recording", "stop_recording", "set_exposure", "setup", "reboot", "ota_confirm"):
            setattr(gui.dome_client, name, refuse)
        gui.run_remote_command = refuse
    window = gui.VideoControlGUI()
    window.show()
    return app, gui, window, videos, boxes, answer


def waiter(app):
    def wait(cond, timeout=30, what="condition"):
        end = time.time() + timeout
        while time.time() < end:
            app.processEvents()
            if cond():
                return True
            time.sleep(0.02)
        check(f"no timeout waiting for {what}", False, f"{timeout} s")   # a stuck GUI fails the suite
        return False
    return wait


def idle(w):
    return not w._all_fetch_pending and not w._status_fetch_in_progress


def select(w, wait, uid):
    w.uid_dropdown.setCurrentText(uid)
    wait(lambda: idle(w), what=f"status of {uid}")


def table_text(w, uid):
    for row in range(w.status_table.rowCount()):
        if w.status_table.item(row, 0).text() == uid:
            return w.status_table.item(row, 1).text()
    return None


def write_constants(run, uids):
    lines = ["'''", "This file is generated by setup_dome.sh script", "'''", "", "UID_TO_HOSTNAME_MAPPINGS = {"]
    lines += [f'    "{u}": "{u}",' for u in uids] + ["}", ""]
    with open(os.path.join(run, "src", "constants.py"), "w") as f:
        f.write("\n".join(lines))


def offline(args):
    stale = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "make_pfizer_p4.py"),
                            "--check"], capture_output=True, text=True)
    check("server/pfizer_p4 matches the generator (else this tests stale code)", stale.returncode == 0,
          stale.stdout.strip())
    run = args.dir or tempfile.mkdtemp(prefix="p4gui-")
    no_card = {"mounted": False, "total_mb": 0, "free_mb": 0}            # firmware 0.3.6: no health field
    card = {"mounted": True, "expected": True, "total_mb": 30436, "free_mb": 29001}
    fakes = {
        "p4aaaa01": FakeDome("p4aaaa01"),
        "p4aaaa02": FakeDome("p4aaaa02", recording=False, sd=dict(no_card)),
        "p4aaaa03": FakeDome("p4aaaa03", camera_ok=False, sd=None),
        "p4aaaa04": FakeDome("p4aaaa04", frame_age_ms=9000, sd=dict(no_card, expected=True, health="missing")),
    }
    failing = "p4-00000000000a"
    others = {failing: FakeDome(failing, sd=dict(card, health="failing")),
              "p4aaaa11": FakeDome("p4aaaa11", sd=dict(card, health="checking"))}
    domes = {u: serve(d) for u, d in fakes.items()}
    domes["p4aaaa05"] = closed_port()       # answers ping, no dome API (and no SSH): the Pi fallback runs
    domes["p4aaaa06"] = "192.0.2.1"         # TEST-NET-1: no ping
    domes["p4aaaa09"] = domes["p4aaaa01"]   # stale address: another dome answers there
    domes.update({u: serve(d) for u, d in others.items()})
    new = "p4-a1b2c3d4e5f6"                 # current uid format: p4- and 12 hex
    newcomer = FakeDome(new)
    hosts = dict(domes, a1b2c3d4=closed_port())
    hosts[new] = serve(newcomer)
    run_p4_gui.prepare(run, domes=hosts)
    longest = "p4-rack1-cage-row12-col08-abcde"   # 31 characters, the dome's limit
    write_constants(run, list(domes) + ["p4aaaa07", longest])   # p4aaaa07 and longest: no address at all
    app, gui, w, videos, boxes, answer = start_gui(run, {})
    wait = waiter(app)
    print(f"run folder {run}")

    # --- status strings
    wait(lambda: idle(w), timeout=60, what="first status round")
    expect = {"p4aaaa01": "RECORDING", "p4aaaa02": "STOPPED", "p4aaaa03": FAILED, "p4aaaa04": FAILED,
              "p4aaaa05": "OFFLINE", "p4aaaa06": "OFFLINE", "p4aaaa07": "OFFLINE",
              "p4aaaa09": "WRONG DOME AT ADDRESS"}
    for uid, want in expect.items():
        check(f"status {uid} = {want}", w.status_mappings.get(uid) == want, w.status_mappings.get(uid))
    check("table row shows RECORDING", table_text(w, "p4aaaa01") == "●  RECORDING", table_text(w, "p4aaaa01"))
    check("selected dome label", w.status_label.text() == "● RECORDING", w.status_label.text())
    check("Stop enabled, Start disabled while recording", w.stop_btn.isEnabled() and not w.start_btn.isEnabled())

    # --- SD card alert: P4 domes without a working card; never Pi domes, older firmware or a card
    # still in its self-test
    def row(uid):
        return next(r for r in range(w.status_table.rowCount()) if w.status_table.item(r, 0).text() == uid)

    def flagged(uid, tag):
        cell = w.status_table.item(row(uid), 0)
        return table_text(w, uid).endswith("  ·  " + tag) and cell.background().color().name() == "#ff6b35"

    def tip(uid):
        return w.status_table.item(row(uid), 0).toolTip()
    check("SD not mounted (0.3.6): row flagged, full text on hover", flagged("p4aaaa02", "NO SD CARD")
          and table_text(w, "p4aaaa02") == "■  STOPPED  ·  NO SD CARD"
          and w.status_table.item(row("p4aaaa02"), 1).toolTip() == "No SD card: no backup if the server stops",
          f"{table_text(w, 'p4aaaa02')} | {tip('p4aaaa02')}")
    check("SD health missing: 'SD CARD FAULT', missing or unreadable", flagged("p4aaaa04", "SD CARD FAULT")
          and tip("p4aaaa04") == "SD card missing or unreadable: no backup if the server stops", tip("p4aaaa04"))
    check("SD health failing: flagged", flagged(failing, "SD CARD FAILING")
          and tip(failing) == "SD card failing: no backup if the server stops", tip(failing))
    check("SD mounted, checking, no sd block (older firmware), Pi dome: not flagged",
          not any(w.status_table.item(row(u), 0).background().color().name() == "#ff6b35" or tip(u)
                  or "·" in table_text(w, u) for u in ("p4aaaa01", "p4aaaa11", "p4aaaa03", "p4aaaa05")))
    app.processEvents()
    if args.shot:
        w.grab().save(args.shot)
    w.status_table.selectRow(row("p4aaaa02"))
    app.processEvents()
    rect = w.status_table.visualItemRect(w.status_table.item(row("p4aaaa02"), 0))
    color = w.status_table.viewport().grab().toImage().pixelColor(rect.left() + 4, rect.center().y()).name()
    check("a selected row keeps its SD flag colour", color == "#ff6b35", color)
    w.status_table.clearSelection()
    check("no badge for a dome with a card", not w.sd_badge.isVisible())
    for uid, tag, label in (("p4aaaa02", "NO SD CARD", "● STOPPED"),
                            ("p4aaaa04", "SD CARD FAULT", "● VIDEO_RECORD_FAILED - rebo…")):
        select(w, wait, uid)
        app.processEvents()
        b = w.sd_badge
        check(f"SD badge next to the selected {uid}, fully shown, status label unchanged", b.isVisible()
              and b.text() == tag and b.width() >= b.sizeHint().width() and w.status_label.text() == label
              and b.toolTip() == tip(uid), f"{b.isVisible()} {b.text()} {b.width()}/{b.sizeHint().width()} "
              f"{w.status_label.text()}")
    select(w, wait, "p4aaaa01")
    app.processEvents()
    table_w = w.status_table.width()
    select(w, wait, failing)   # widest tag next to a p4-<12 hex> uid, a 31-character uid in the list
    app.processEvents()
    from PyQt5.QtWidgets import QStyle, QStyleOptionComboBox
    opt = QStyleOptionComboBox()
    w.uid_dropdown.initStyleOption(opt)
    field = w.uid_dropdown.style().subControlRect(QStyle.CC_ComboBox, opt, QStyle.SC_ComboBoxEditField, w.uid_dropdown)
    need = w.uid_dropdown.fontMetrics().horizontalAdvance(failing)
    check("badge takes no width from the table, p4- uid still fits the dropdown",
          w.sd_badge.isVisible() and w.status_table.width() == table_w and need <= field.width(),
          f"table {table_w} -> {w.status_table.width()}, uid {need} px in a {field.width()} px field")
    if args.shot:
        w.grab().save(args.shot.replace(".png", "_badge.png"))
    select(w, wait, "p4aaaa02")
    check("Start still offered on a stopped dome without a card", w.start_btn.isEnabled())
    fakes["p4aaaa02"].sd = dict(card, health="ok")
    w.update_status()
    wait(lambda: idle(w), what="status after card inserted")
    check("card inserted: flag and badge cleared on refresh", table_text(w, "p4aaaa02") == "■  STOPPED"
          and not tip("p4aaaa02") and w.status_label.text() == "● STOPPED" and not w.sd_badge.isVisible())

    # --- dome probe: a reply cut short, an address that never answers
    fakes["p4aaaa01"].cut = True
    check("status reply cut short: not a dome, no exception", gui.dome_client.status(domes["p4aaaa01"]) is None
          and not gui.dome_client.p4_at(domes["p4aaaa01"], "p4aaaa01"))
    fakes["p4aaaa01"].cut = False
    addr, held = dropping_port()
    t0 = time.time()
    st = gui.dome_client.status(addr)
    took = time.time() - t0
    check("address that drops connections: given up after the connect timeout", st is None
          and took < gui.dome_client.CONNECT_TIMEOUT + 1, f"{took:.1f} s")
    for s in held:
        s.close()
    st = FakeDome("p4aaaa01").status()
    st["recorder"]["last_segment_age_ms"] = 45000   # until the first frame after Start: the age from before the stop
    check("recording just started after a long stop: RECORDING, not failed",
          gui.dome_client.status_text(st) == "RECORDING", gui.dome_client.status_text(st))
    proxied = FakeDome("p4aaaa12", recording=False)
    addr = serve(proxied)
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "no_proxy")}
    out = subprocess.run([sys.executable, "-c", f"from src import dome_client as d; "
                          f"print(d.start_recording('{addr}'), d.get_exposure('{addr}'))"],
                         cwd=run, capture_output=True, text=True, env=dict(env, http_proxy="http://" + closed_port()))
    check("dome commands bypass the server's http_proxy", out.stdout.split() == ["True", "300"] and proxied.recording,
          (out.stdout + out.stderr)[-300:])

    # --- the rest needs domes that answer quickly: drop the unreachable ones (constants watcher)
    write_constants(run, ["p4aaaa01", "p4aaaa02", "p4aaaa03", "p4aaaa04", "p4aaaa05"])
    wait(lambda: w.uid_dropdown.count() == 5 and idle(w), what="constants reload")
    check("constants watcher drops removed domes", w.uid_dropdown.count() == 5 and w.status_table.rowCount() == 5)

    # --- Start / Stop on one dome
    select(w, wait, "p4aaaa02")
    check("Start enabled on a stopped dome", w.start_btn.isEnabled() and not w.stop_btn.isEnabled())
    w.start_btn.click()
    wait(lambda: fakes["p4aaaa02"].recording and idle(w) and w.status_mappings["p4aaaa02"] == "RECORDING",
         what="start")
    check("Start: dome records, GUI shows RECORDING", fakes["p4aaaa02"].recording
          and w.status_mappings["p4aaaa02"] == "RECORDING" and "/api/record?enable=1" in fakes["p4aaaa02"].calls)
    check("Start: action label", "Started recording on p4aaaa02" in w.action_label.text(), w.action_label.text())
    w.stop_btn.click()
    wait(lambda: not fakes["p4aaaa02"].recording and idle(w) and w.status_mappings["p4aaaa02"] == "STOPPED",
         what="stop")
    check("Stop: dome stopped, GUI shows STOPPED", not fakes["p4aaaa02"].recording
          and w.status_mappings["p4aaaa02"] == "STOPPED")
    # a refresh (↻, timer) while a Start/Stop worker holds the status lock across its network calls
    held, done = threading.Event(), threading.Event()
    hold = threading.Thread(target=lambda: (w.status_lock.acquire(), held.set(), done.wait(5), w.status_lock.release()))
    hold.start()
    locked = held.wait(5)
    t0 = time.time()
    w.update_status()
    took = time.time() - t0
    done.set()
    hold.join()
    check("refresh during a Start/Stop returns at once: GUI not frozen", locked and took < 1,
          f"lock held {locked}, {took:.1f} s")

    # --- Stop All: No keeps recording, Yes stops every dome
    select(w, wait, "p4aaaa01")
    answer["question"] = gui.QMessageBox.No
    w.stop_all_btn.click()
    check("Stop All asks to confirm", boxes and boxes[-1][0] == "question" and "ALL" in boxes[-1][2])
    check("Stop All, No: nothing stopped", fakes["p4aaaa01"].recording)
    answer["question"] = gui.QMessageBox.Yes
    ssh_calls, real_ssh = [], gui.run_remote_command
    gui.run_remote_command = lambda *a, **kw: ssh_calls.append(kw) or real_ssh(*a, **kw)
    try:
        w.stop_all_btn.click()
        wait(lambda: w.stop_all_btn.text() == "■  Stop All" and idle(w)
             and w.status_mappings["p4aaaa01"] == "STOPPED", what="stop all")
    finally:
        gui.run_remote_command = real_ssh
    check("Stop All, Yes: every dome stopped", not any(d.recording for d in fakes.values()))
    check("Stop All: SSH fallback for a dome without the API gives up connecting after 10 s",
          ssh_calls and all(c.get("connection_timeout") == 10 for c in ssh_calls), ssh_calls)
    check("Stop All: table refreshed", w.status_mappings["p4aaaa01"] == "STOPPED", w.status_mappings["p4aaaa01"])

    # --- Start All
    w.start_all_btn.click()
    wait(lambda: w.start_all_btn.text() == "●  Start All" and idle(w)
         and w.status_mappings["p4aaaa02"] == "RECORDING", what="start all")
    check("Start All: every dome records", all(d.recording for d in fakes.values()))
    check("Start All: table refreshed", w.status_mappings["p4aaaa02"] == "RECORDING"
          and w.status_mappings["p4aaaa05"] == "OFFLINE")

    # --- a dome that refuses the command (token set, GUI without it): logged, the others still stop
    fakes["p4aaaa01"].token = "t" * 16
    answer["question"] = gui.QMessageBox.Yes
    w.stop_all_btn.click()
    done = wait(lambda: w.stop_all_btn.text() == "■  Stop All" and idle(w)
                and w.status_mappings["p4aaaa04"] == "STOPPED", what="stop all past a failing dome")
    check("Stop All past a 401 dome: GUI not stuck, later domes stopped", done and w.stop_all_btn.isEnabled()
          and fakes["p4aaaa01"].recording and not any(d.recording for u, d in fakes.items() if u != "p4aaaa01"))
    select(w, wait, "p4aaaa01")
    w.stop_btn.click()
    done = wait(lambda: w.stop_btn.text() == "■  Stop" and idle(w), what="stop on a failing dome")
    check("Stop on a 401 dome: buttons come back", done and w.stop_btn.isEnabled() and w.uid_dropdown.isEnabled())
    fakes["p4aaaa01"].token = None
    w.start_all_btn.click()
    wait(lambda: w.start_all_btn.text() == "●  Start All" and idle(w)
         and w.status_mappings["p4aaaa02"] == "RECORDING", what="start all")
    token_file = os.path.join(run, "p4-puller.env")
    cases = {'RACK=1\nDOME_TOKEN="abcdefghijklmnop"\n': "abcdefghijklmnop",
             "DOME_TOKEN= abcdefghijklmnop\n": "abcdefghijklmnop",
             "  DOME_TOKEN = abcdefghijklmnop \n# DOME_TOKEN=commented-out-00000\n": "abcdefghijklmnop",
             "DOME_TOKEN=first-token-00000000\nDOME_TOKEN=abcdefghijklmnop\n": "abcdefghijklmnop"}
    got = []
    for text in cases:
        with open(token_file, "w") as f:
            f.write(text)
        got.append(gui.dome_client._default_token(token_file))
    check("token read from the puller's env file as systemd reads it (spaces, comments, last line wins)",
          got == list(cases.values()) and gui.dome_client._default_token(token_file + ".missing") == "", got)
    os.chmod(token_file, 0)   # root 0600 on a rack: systemd reads it, the GUI user cannot
    unreadable = gui.dome_client._default_token(token_file)
    os.chmod(token_file, 0o600)
    check("token file the GUI user cannot read: None (onboarding refuses), not 'no token'", unreadable is None,
          repr(unreadable))

    # --- exposure in Pi units (100 us)
    def settings(uid):
        n = len(boxes)
        d = gui.SettingsDialog(uid, w)
        wait(lambda: not d._loading or len(boxes) > n, what="exposure fetch")
        return d
    d = settings("p4aaaa01")
    check("exposure read 30010 us -> 300", d.slider.value() == 300 and d.input_text.text() == "300",
          f"{d.slider.value()} {d.input_text.text()}")
    d.input_text.setText("450")
    d.save_btn.click()
    wait(lambda: d.result() == d.Accepted, what="exposure save")
    check("exposure write 450 -> 45000 us", fakes["p4aaaa01"].exposure_us == 45000
          and "/api/camera?exposure_us=45000" in fakes["p4aaaa01"].calls)
    check("exposure re-read 450", settings("p4aaaa01").slider.value() == 450)
    d = settings("p4aaaa01")
    d.input_text.setText("1000")
    d.save_btn.click()
    wait(lambda: d.result() == d.Accepted, what="exposure save")
    check("exposure 1000 clamped by the dome, reads 999", settings("p4aaaa01").slider.value() == 999)
    n = len(boxes)
    settings("p4aaaa05")
    check("exposure of a dome without API: error box", len(boxes) > n and boxes[-1][2] == "Device is offline or unreachable",
          boxes[-1:])

    # --- preview path resolution
    raw = os.path.join(videos, "raw", "p4aaaa01")
    n = len(boxes)
    w.uid_dropdown.setCurrentText("p4aaaa01")
    wait(lambda: idle(w), what="status")
    w.handle_preview()
    check("preview without recent_file.txt: 'No video recorded.'", boxes[n:] and boxes[-1][2] == "No video recorded.")
    name = "p4aaaa01_20261105_120000.mp4"
    with open(os.path.join(raw, "recent_file.txt"), "w") as f:
        f.write(name + "\n")
    n = len(boxes)
    w.handle_preview()
    check("preview of a missing file: warning", boxes[n:] and "is missing" in boxes[-1][2], boxes[n:])
    # Popen is patched only while no status fetch runs: ping goes through it too
    gui.subprocess.Popen, real_popen = Popen, gui.subprocess.Popen
    try:
        for sub in ("raw", "used_raw_videos", "quarantine"):
            for other in ("raw", "used_raw_videos", "quarantine"):
                p = os.path.join(videos, other, "p4aaaa01", name)
                if os.path.exists(p):
                    os.remove(p)
            path = os.path.join(videos, sub, "p4aaaa01", name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "wb").close()
            Popen.calls.clear()
            n = len(boxes)
            w.handle_preview()
            wait(lambda: Popen.calls, timeout=5, what="vlc")
            played = Popen.calls[0][-1] if Popen.calls else None
            check(f"preview plays the file from {sub}/", played == f"{videos}/{sub}/p4aaaa01/{name}"
                  and Popen.calls[0][0] == "vlc" and not boxes[n:], played)
    finally:
        gui.subprocess.Popen = real_popen
    w.uid_dropdown.setCurrentText("p4aaaa05")
    wait(lambda: idle(w), what="status")
    shutil.copy(os.path.join(raw, "recent_file.txt"), os.path.join(videos, "raw", "p4aaaa05"))
    open(os.path.join(videos, "raw", "p4aaaa05", name), "wb").close()
    n = len(boxes)
    gui.subprocess.Popen = Popen
    try:
        w.handle_preview()
        wait(lambda: len(Popen.calls) > 1, timeout=5, what="vlc")
    finally:
        gui.subprocess.Popen = real_popen
    check("preview of an OFFLINE dome warns about old footage, still plays", boxes[n:]
          and "offline" in boxes[-1][2] and len(Popen.calls) > 1)

    # --- cable swap alert and disk bar
    alert = os.path.join(os.environ["PFI_LOG_DIR"], "cable_swap_alert.txt")
    open(alert, "w").close()
    w.check_cable_swap_alert()
    box = w._cable_swap_alert_box
    check("cable swap alert shown and file consumed", box is not None and box.isVisible() and not os.path.exists(alert))
    w.check_cable_swap_alert()
    check("cable swap alert closes when the file stays away", not box.isVisible())
    w.update_disk_usage()
    check("disk bar filled", re.fullmatch(r"\d+\.\d GB / \d+\.\d GB", w.disk_label.text()) is not None
          and w.disk_pct_label.text().endswith("%)"), w.disk_label.text())

    # --- Add devices: ESP32 setup; Pi uids go to the Pi script (a stub here, the real one SSHes)
    with open(os.path.join(run, "setup_domes_batch.sh"), "w") as f:
        f.write('#!/bin/bash\nfor u in "$@"; do echo ">>> ERROR: $u setup failed."; done\nexit 1\n')
    from PyQt5.QtTest import QTest
    dlg = gui.AddDeviceDialog(w)
    dlg.device_added.connect(w.on_devices_added)
    QTest.keyClicks(dlg.uid_text, "x" * 40)
    check("Add dialog stops at the dome's 31-character uid limit", len(dlg.uid_text.toPlainText()) == 31)
    dlg.uid_text.clear()
    QTest.keyClicks(dlg.uid_text, new + "_ ")
    check("Add dialog takes p4- uids, rejects other characters", dlg.uid_text.toPlainText() == new,
          dlg.uid_text.toPlainText())
    n = len(boxes)
    dlg.add_btn.click()
    wait(lambda: boxes[n:] or dlg.result() == dlg.Accepted, timeout=60, what="setup")
    wait(lambda: w.uid_dropdown.findText(new) >= 0 and idle(w), what="new dome listed")
    check("Add: dome got timezone and NTP server", newcomer.setup_body is not None
          and newcomer.setup_body.get("ntp_server") == "127.0.0.1", newcomer.setup_body)
    check("Add: success box, dialog closed", dlg.result() == dlg.Accepted and boxes[n:]
          and boxes[n][0] == "information", boxes[n:])
    check("Add: new dome in the list with its status", w.status_mappings.get(new) == "RECORDING"
          and all(os.path.isdir(os.path.join(videos, s, new))
                  for s in ("raw", "concatenated", "used_raw_videos", "quarantine")))
    with open(os.path.join(run, "server.conf"), "a") as f:
        f.write('NTP_SERVER="rack-server.local"\n')
    dlg = gui.AddDeviceDialog(w)
    dlg.uid_text.setPlainText(f"{new}\na1b2c3d4")
    n = len(boxes)
    dlg.add_btn.click()
    wait(lambda: boxes[n:] and dlg.add_btn.isEnabled(), timeout=60, what="setup failure")
    out = dlg.output_text.toPlainText()
    check("Add: Pi uid handed to the Pi script, listed as failed", "already in constants.py" in out
          and ">>> ERROR: a1b2c3d4" in out and dlg.uid_text.toPlainText() == "a1b2c3d4"
          and boxes[n:] and boxes[-1][0] == "warning", out)
    check("Add: NTP_SERVER in server.conf wins over the route address",
          newcomer.setup_body.get("ntp_server") == "rack-server.local", newcomer.setup_body)
    run_p4_gui.prepare(run)
    check("launcher keeps NTP_SERVER in server.conf", 'NTP_SERVER="rack-server.local"' in open(os.path.join(run, "server.conf")).read())

    # --- onboarding with a broken constants.py: rebuilt from the raw folders, as setup_dome.sh does
    constants = os.path.join(run, "src", "constants.py")
    with open(constants, "a") as f:
        f.write("{ broken\n")
    out = subprocess.run([sys.executable, "setup_p4_dome.py", new], cwd=run, capture_output=True, text=True,
                         env=dict(os.environ, DOME_TOKEN="rack-token-0123456789")).stdout
    text = open(constants).read()
    check("Add with an unparsable constants.py: rebuilt, dome listed", ">>> SUCCESS: " + new in out
          and '"p4aaaa01": "p4aaaa01"' in text and f'"{new}": "{new}"' in text and "broken" not in text, out)
    check("Add sets the rack's DOME_TOKEN on the dome", newcomer.setup_body.get("token") == "rack-token-0123456789",
          newcomer.setup_body)
    check("status checks never carry the token (it goes only to a dome that proved its uid)",
          newcomer.status_tokens and not any(newcomer.status_tokens), newcomer.status_tokens)
    newcomer.junk = True
    junk = gui.dome_client.status(hosts[new]), gui.dome_client.p4_at(hosts[new], new)
    newcomer.junk = False
    check("JSON that is no status object (another device at the address): not a dome", junk == (None, False), junk)
    newcomer.setup_body = None
    out = subprocess.run([sys.executable, "setup_p4_dome.py", new], cwd=run, capture_output=True, text=True,
                         env=dict(os.environ, DOME_TOKEN="short")).stdout
    check("Add with a rack token of the wrong length: clear ERROR line, dome untouched",
          f">>> ERROR: {new} the API token" in out and newcomer.setup_body is None, out)

    def onboard(token="rack-token-0123456789"):
        return subprocess.run([sys.executable, "setup_p4_dome.py", new], cwd=run, capture_output=True, text=True,
                              env=dict(os.environ, DOME_TOKEN=token)).stdout
    out = onboard("abcdefgh ijklmnop")
    check("Add with a rack token containing a space: ERROR line, dome untouched",
          f">>> ERROR: {new} the API token" in out and newcomer.setup_body is None, out)
    out = onboard('abcdefgh"ijklmnop')
    check("Add with a rack token containing a quote (systemd reads it differently): ERROR line, dome untouched",
          f">>> ERROR: {new} the API token" in out and newcomer.setup_body is None, out)
    with open(os.path.join(run, "server.conf"), "a") as f:
        f.write("NTP_SERVER=192.168.4.1   # rack server\n")
    out = onboard()
    check("NTP_SERVER read as the shell reads server.conf (comment dropped, last line wins)",
          (newcomer.setup_body or {}).get("ntp_server") == "192.168.4.1", out)
    newcomer.setup_body = None
    with open(os.path.join(run, "server.conf"), "a") as f:
        f.write('NTP_SERVER="rack server"\n')
    out = onboard()
    check("NTP_SERVER that is no host name: clear ERROR line, dome untouched",
          f">>> ERROR: {new} NTP_SERVER" in out and newcomer.setup_body is None, out)

    # --- startup: status answers that come back while the window is still being built must land
    real_fetch = gui.fetch_status
    gui.fetch_status = lambda uid: "RECORDING"
    try:
        w2 = gui.VideoControlGUI()
        check("startup with instant status answers: GUI not stuck on Fetching",
              wait(lambda: idle(w2), timeout=5, what="startup status round"))
        w2.close()
    finally:
        gui.fetch_status = real_fetch

    w.close()
    gui.cleanup(w)


def live(args):
    uid, addr = args.live.split("=", 1)
    run = args.dir or tempfile.mkdtemp(prefix="p4gui-live-")
    app, gui, w, videos, boxes, _ = start_gui(run, {uid: addr}, live=True)
    wait = waiter(app)
    print(f"run folder {run} (dome writes and SSH blocked)")
    wait(lambda: idle(w), timeout=60, what="status")
    st = w.status_mappings.get(uid)
    check(f"live status {uid} = RECORDING", st == "RECORDING", st)
    check("live table row", table_text(w, uid) == "●  RECORDING", table_text(w, uid))
    if args.shot:
        w.grab().save(args.shot)
    n = len(boxes)
    d = gui.SettingsDialog(uid, w)
    wait(lambda: not d._loading or len(boxes) > n, what="exposure fetch")
    want = max(1, min(1000, round(gui.dome_client.status(addr)["camera"]["exposure_us"] / 100)))
    check(f"live exposure read = {want} (the dome's exposure_us in Pi units)", not d._loading
          and d.slider.value() == want, d.slider.value())
    d.reject()
    check("live settings dialog cancelled", d.result() == d.Rejected and not d.isVisible())
    check("live: no dome write or SSH call attempted", not any(b[0] == "blocked" for b in boxes), boxes)
    if args.copy_from:
        recent = open(os.path.join(args.copy_from, "recent_file.txt")).read().strip()
        raw = os.path.join(videos, "raw", uid)
        for n in ("recent_file.txt", recent):
            shutil.copy(os.path.join(args.copy_from, n), raw)
        gui.subprocess.Popen, real_popen = Popen, gui.subprocess.Popen
        try:
            n = len(boxes)
            w.handle_preview()
            wait(lambda: Popen.calls, timeout=5, what="vlc")
        finally:
            gui.subprocess.Popen = real_popen
        played = Popen.calls[0][-1] if Popen.calls else None
        check(f"live preview plays the newest pulled segment {recent}",
              played == f"{videos}/raw/{uid}/{recent}" and not boxes[n:], played)
    w.close()
    gui.cleanup(w)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", help="run folder (default: a new temp folder)")
    ap.add_argument("--live", metavar="UID=ADDR", help="read-only checks against a real dome")
    ap.add_argument("--copy-from", help="--live: raw/<uid> folder of a running puller, read only")
    ap.add_argument("--shot", help="save a screenshot of the main window")
    args = ap.parse_args()
    if os.name == "nt":
        sys.exit("run this in Linux (WSL Ubuntu), like the server")
    if args.copy_from:
        args.copy_from = os.path.abspath(args.copy_from)
    if args.shot:
        args.shot = os.path.abspath(args.shot)
    (live if args.live else offline)(args)
    print(f"{sum(results)}/{len(results)} passed", flush=True)
    os._exit(0 if all(results) else 1)   # daemon status threads may still wait on the dead addresses


if __name__ == "__main__":
    main()
