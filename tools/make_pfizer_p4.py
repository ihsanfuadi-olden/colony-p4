"""Build server/pfizer_p4: the Pfizer server code patched for a mixed Pi / ESP32-P4 fleet.

Starts from server/pfizer_ref (extracted from the code dump) and applies exact, checked
replacements. Every dome call tries the ESP32 HTTP API first; if the dome does not answer
HTTP (a Pi), the original SSH command runs (Start and Stop with a 10 s connect timeout). Concat is untouched; the GUI gains an SD
card flag and badge; the DHCP pool is wider. Adds the puller service (install.sh installs it)
and an ESP32 onboarding script.
Bench hooks (default off): PFI_LOG_DIR moves the GUI log, DOME_HOSTS maps uids without mDNS.

Usage: python tools/make_pfizer_p4.py           (rewrites server/pfizer_p4)
       python tools/make_pfizer_p4.py --check   (exit 1 if server/pfizer_p4 is out of date)
"""
import difflib
import filecmp
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.normpath(os.path.join(HERE, "..", "server"))
REF = os.path.join(SERVER, "pfizer_ref")
OUT = os.path.join(SERVER, "pfizer_p4")

START_SSH = ("run_remote_command('ACTIVE=$(systemctl is-active video-record.service); if [ \"$ACTIVE\" != \"active\" ]; "
             "then sudo systemctl start video-record.service; fi; sudo systemctl restart video-upload.service;', "
             "hostname=ip, port=DOME_SSH_PORT, username=DOME_USER, logger=logger, wait_until_done=True, sudo=False)")
STOP_SSH = ("run_remote_command('sudo systemctl stop video-record.service', hostname=ip, port=DOME_SSH_PORT, "
            "username=DOME_USER, logger=logger, wait_until_done=True, sudo=False)")

PATCHES = {
    "gui.py": [
        ("from src.utils import smart_print, run_remote_command,",
         "from src import dome_client\nfrom src.utils import smart_print, run_remote_command,", 1),

        ("import threading\n", "import threading\nimport contextlib\n", 1),

        ("    def update_status(self):\n        with self.status_lock:\n            if self._status_fetch_in_progress:\n",
         "    def update_status(self):\n"
         "        # A Start/Stop worker holds the lock across its network calls and its done handler fetches\n"
         "        # the status again: never wait for it on the GUI thread.\n"
         "        if not self.status_lock.acquire(blocking=False):\n"
         "            return\n"
         "        with contextlib.ExitStack() as held:\n"
         "            held.callback(self.status_lock.release)\n"
         "            if self._status_fetch_in_progress:\n", 1),

        # PFI_LOG_DIR moves the GUI log and alert files (bench runs, tests); default unchanged.
        ('PHASE3_ALERT_FILE = "/var/log/pfi-server/phase3_alert.txt"\n'
         'CABLE_SWAP_ALERT_FILE = "/var/log/pfi-server/cable_swap_alert.txt"\n',
         'LOG_DIR = os.environ.get("PFI_LOG_DIR", "/var/log/pfi-server")\n'
         'PHASE3_ALERT_FILE = os.path.join(LOG_DIR, "phase3_alert.txt")\n'
         'CABLE_SWAP_ALERT_FILE = os.path.join(LOG_DIR, "cable_swap_alert.txt")\n', 1),

        ('    "/var/log/pfi-server/log_gui.txt",', '    os.path.join(LOG_DIR, "log_gui.txt"),', 1),

        # Add devices: ESP32-P4 uids are "p4-" + 12 hex (or any [a-z0-9-] up to 31 set at setup);
        # setup_p4_dome.py hands Pi uids to the Pi script.
        ("                    # only allow hex chars (0123456789abcdefABCDEF)\n"
         "                    if text not in '0123456789abcdefABCDEF':\n"
         "                        return True\n"
         "\n"
         "                    # limit to 8 chars per line\n"
         "                    if len(self.uid_text.textCursor().block().text()) >= 8:",
         "                    # hex Pi uids, and ESP32-P4 uids (p4-<12 hex>, or any a-z 0-9 - set at setup)\n"
         "                    if text not in '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-':\n"
         "                        return True\n"
         "\n"
         "                    # limit to 31 chars per line (the dome's uid limit)\n"
         "                    if len(self.uid_text.textCursor().block().text()) >= 31:", 1),

        ('        cmd = ["bash", script_path] + uids\n',
         '        cmd = [sys.executable, "-u", os.path.join(os.path.dirname(script_path), "setup_p4_dome.py"),\n'
         '               "--pi-script", script_path, "--"] + uids\n', 1),

        ('    result = subprocess.run(["ping", "-c", "1", "-W", "1", ip], capture_output=True)\n',
         '    host = ip.split(":")[0] if ip.count(":") == 1 else ip   # DOME_HOSTS may give host:port (bench)\n'
         '    result = subprocess.run(["ping", "-c", "1", "-W", "1", host], capture_output=True)\n', 1),

        ('def fetch_status(uid):\n    # can be RECORDING, STOPPED, OFFLINE\n',
         '# uid -> SD card alert of an ESP32-P4 dome (no card means no backup if the server stops)\n'
         'sd_alerts = {}\n\n\n'
         'def fetch_status(uid):\n    # can be RECORDING, STOPPED, OFFLINE\n'
         '    sd_alerts.pop(uid, None)\n', 1),

        ('    smart_print(f"Device {ip} is reachable, checking systemctl status", sp_logger=logger, level="debug")\n',
         '    # ESP32-P4 domes answer over HTTP; Pi domes fall through to SSH below.\n'
         '    st = dome_client.status(ip)\n'
         '    if st is not None:\n'
         '        if st.get("uid") != uid.strip().lower():\n'
         '            smart_print(f"{ip} answers as {st.get(\'uid\')}, not {uid}", sp_logger=logger, level="warning")\n'
         '            return "WRONG DOME AT ADDRESS"\n'
         '        sd_alerts[uid] = dome_client.sd_alert(st)\n'
         '        return dome_client.status_text(st)\n\n'
         '    smart_print(f"Device {ip} is reachable, checking systemctl status", sp_logger=logger, level="debug")\n', 1),

        # SD card alert in the table: tag after the status, device cell in the alert colour, full text on hover
        ('        item.setForeground(QColor(STATUS_TABLE_FG.get(status, "#1a1a1a")))\n'
         '        self.status_table.setItem(row, 1, item)\n',
         '        item.setForeground(QColor(STATUS_TABLE_FG.get(status, "#1a1a1a")))\n'
         '        tag, tip = sd_alerts.get(uid) or ("", "")\n'
         '        if tag:\n'
         '            item.setText(f"{text}  ·  {tag}")\n'
         '        item.setToolTip(tip)\n'
         '        uid_item = self.status_table.item(row, 0)\n'
         '        if uid_item:\n'
         '            uid_item.setToolTip(tip)\n'
         '            if tag:\n'
         '                uid_item.setBackground(QColor("#FF6B35"))\n'
         '                uid_item.setForeground(QColor("#ffffff"))\n'
         '            else:\n'
         '                uid_item.setData(Qt.BackgroundRole, None)\n'
         '                uid_item.setData(Qt.ForegroundRole, None)\n'
         '        self.status_table.setItem(row, 1, item)\n', 1),

        # ... and as a badge next to the selected uid: the status row has no room left for long statuses.
        # The dropdown takes the width the badge leaves (a p4-<12 hex> uid still fits) instead of
        # sizing for its longest entry, so the badge never takes width from the status table.
        ('        dropdown_row = QHBoxLayout()\n'
         '        dropdown_row.addWidget(self.uid_dropdown)\n',
         '        self.uid_dropdown.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)\n'
         '        self.uid_dropdown.setMinimumContentsLength(8)\n'
         '        self.sd_badge = QLabel()\n'
         '        self.sd_badge.setFixedHeight(DROP_H)\n'
         '        self.sd_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)\n'
         '        # same orange as the flagged table cell\n'
         '        self.sd_badge.setStyleSheet("background-color: #FF6B35; color: #ffffff; padding: 0 8px; "\n'
         '                                    "font-size: 12px; font-weight: bold; border-radius: 6px;")\n'
         '        self.sd_badge.hide()\n\n'
         '        dropdown_row = QHBoxLayout()\n'
         '        dropdown_row.addWidget(self.uid_dropdown)\n'
         '        dropdown_row.addWidget(self.sd_badge)\n', 1),

        ('        self.status_label.setText(f"● {display}")\n',
         '        self.status_label.setText(f"● {display}")\n'
         '        tag, tip = sd_alerts.get(self.uid_dropdown.currentText()) or ("", "")\n'
         '        self.sd_badge.setText(tag)\n'
         '        self.sd_badge.setToolTip(tip)\n'
         '        self.sd_badge.setVisible(bool(tag))\n', 1),

        ('                self.status_label.setText(f"{self._spinner_frames[0]} Fetching…")\n'
         '                self.status_label.setStyleSheet(STYLE_LABEL_FETCHING)\n',
         '                self.status_label.setText(f"{self._spinner_frames[0]} Fetching…")\n'
         '                self.status_label.setStyleSheet(STYLE_LABEL_FETCHING)\n'
         '                self.sd_badge.hide()   # may belong to the dome selected before\n', 1),
        ('\n            self.status_label.setText("● None")\n',
         '\n            self.status_label.setText("● None")\n            self.sd_badge.hide()\n', 1),

        # init_ui starts the first status fetches; an ESP32 dome answers within milliseconds, before
        # init_ui returns, and a reply sent with nothing connected is lost: the GUI stays on "Fetching…"
        # with its buttons disabled. Connect first (SSH status on Pi domes was too slow to hit this).
        ('        self.init_ui()\n'
         '        self.status_updated.connect(self.on_status_updated)\n'
         '        self.all_device_status_updated.connect(self.on_single_device_status_updated)\n',
         '        self.status_updated.connect(self.on_status_updated)\n'
         '        self.all_device_status_updated.connect(self.on_single_device_status_updated)\n'
         '        self.init_ui()\n', 1),

        # a selected row keeps its SD flag colour (the delegate already does this for the status column)
        ('        if index.column() == 1:  # column 2\n',
         '        if index.column() == 1 or index.data(Qt.BackgroundRole) is not None:  # column 2, or a flagged device cell\n', 1),

        ('            if ip:\n                success, output = run_remote_command(\n                    "cat ~/exposure.txt",',
         '            if ip and dome_client.p4_at(ip, self.uid, logger):\n'
         '                self.value_fetched.emit(dome_client.get_exposure(ip))\n'
         '                return\n'
         '            if ip:\n                success, output = run_remote_command(\n                    "cat ~/exposure.txt",', 1),

        ("            if ip:\n                success, output = run_remote_command(\n                    f\"echo '{self.current_value}' > ~/exposure.txt",
         "            if ip and dome_client.p4_at(ip, self.uid, logger):\n"
         "                dome_client.set_exposure(ip, self.current_value)\n"
         "                self.save_finished.emit(True, \"Saved\")\n"
         "                return\n"
         "            if ip:\n                success, output = run_remote_command(\n                    f\"echo '{self.current_value}' > ~/exposure.txt", 1),

        # A failed HTTP call (dome rebooting, token not set) is logged like a failed SSH command:
        # it must not end the worker thread, which would leave the buttons disabled and skip the
        # remaining domes of Start All / Stop All. The SSH fallback gets the 10 s connect timeout
        # the ref's status and exposure SSH use: a dead dome costs 10 s, not paramiko's 2 min.
        ("                " + START_SSH + "\n",
         "                if dome_client.p4_at(ip, uid, logger):\n"
         "                    try:\n"
         "                        dome_client.start_recording(ip)\n"
         "                    except Exception as e:\n"
         "                        smart_print(f\"Start failed on {uid} ({ip}): {e}\", sp_logger=logger, level=\"error\")\n"
         "                else:\n"
         "                    " + START_SSH.replace("logger=logger,", "logger=logger, connection_timeout=10,") + "\n", 2),

        ("                " + STOP_SSH + "\n",
         "                if dome_client.p4_at(ip, uid, logger):\n"
         "                    try:\n"
         "                        dome_client.stop_recording(ip)\n"
         "                    except Exception as e:\n"
         "                        smart_print(f\"Stop failed on {uid} ({ip}): {e}\", sp_logger=logger, level=\"error\")\n"
         "                else:\n"
         "                    " + STOP_SSH.replace("logger=logger,", "logger=logger, connection_timeout=10,") + "\n", 2),
    ],
    os.path.join("src", "utils.py"): [
        ('    uid = uid.strip()\n    try:\n        return resolve_hostname(uid, logger)\n',
         '    uid = uid.strip()\n'
         '    # Networks without mDNS (WSL bench, tests): DOME_HOSTS="p4d07f25=169.254.38.127,uid2=host:port"\n'
         '    static = dict(p.strip().split("=", 1) for p in os.environ.get("DOME_HOSTS", "").split(",") if "=" in p)\n'
         '    if uid in static:\n'
         '        return static[uid]\n'
         '    try:\n        return resolve_hostname(uid, logger)\n', 1),
    ],
    os.path.join("scripts", "setup_dhcp_server.sh"): [
        ('    local RANGE_START="192.168.4.100"\n    local RANGE_END="192.168.4.200"\n',
         '    # 96 domes per rack plus switch DHCP clients and swapped domes whose old lease is still held\n'
         '    # (up to 48 h) need more than 101 addresses; .2-.19 stay free for static gear\n'
         '    local RANGE_START="192.168.4.20"\n    local RANGE_END="192.168.4.250"\n', 1),
    ],
    # The puller fetches the ESP32 domes' recordings; without it Preview and concat get nothing.
    "install.sh": [
        ('    systemctl daemon-reload > /dev/null 2>&1 || exit 1\n\n'
         '    systemctl enable video-concat.service > /dev/null 2>&1 || exit 1\n'
         '    systemctl enable video-cleanup.service > /dev/null 2>&1 || exit 1\n\n'
         '    systemctl restart video-concat.service > /dev/null 2>&1 || exit 1\n'
         '    systemctl restart video-cleanup.service > /dev/null 2>&1 || exit 1\n',
         '    sed -e "s|@SERVER_USER@|$SUDO_USER|g; s|@APP_PATH@|$APP_PATH|g" "$APP_PATH/services/p4-puller.service" \\\n'
         '        > /etc/systemd/system/p4-puller.service || exit 1\n\n'
         '    systemctl daemon-reload > /dev/null 2>&1 || exit 1\n\n'
         '    systemctl enable video-concat.service > /dev/null 2>&1 || exit 1\n'
         '    systemctl enable video-cleanup.service > /dev/null 2>&1 || exit 1\n'
         '    systemctl enable p4-puller.service > /dev/null 2>&1 || exit 1\n\n'
         '    systemctl restart video-concat.service > /dev/null 2>&1 || exit 1\n'
         '    systemctl restart video-cleanup.service > /dev/null 2>&1 || exit 1\n'
         '    systemctl restart p4-puller.service > /dev/null 2>&1 || exit 1\n', 1),
    ],
    os.path.join("scripts", "cleanup_old_videos.py"): [
        ("from src.utils import (",
         "from src import dome_client\nfrom src.utils import (", 1),
        # The marker is what pauses ESP32 domes (the puller checks it): write it before the loop,
        # which can take minutes when Pi domes are offline (mDNS and SSH per dome).
        ('        level="error",\n    )\n    for uid, hostname in get_uid_mappings(BASE_DIR).items():\n',
         '        level="error",\n    )\n'
         '    with open(UPLOADS_PAUSED_MARKER, "w"):   # ESP32 domes pause now, Pi domes one by one below\n'
         '        pass\n'
         '    for uid, hostname in get_uid_mappings(BASE_DIR).items():\n', 1),
        ('        run_remote_command(\n            f"touch {UPLOAD_PAUSE_FLAG}",',
         '        if dome_client.status(dome_addr) is not None:\n'
         '            continue  # ESP32 dome: the puller stops pulling while the marker file exists\n'
         '        run_remote_command(\n            f"touch {UPLOAD_PAUSE_FLAG}",', 1),
        ('        run_remote_command(\n            f"rm -f {UPLOAD_PAUSE_FLAG}",',
         '        if dome_client.status(dome_addr) is not None:\n'
         '            continue\n'
         '        run_remote_command(\n            f"rm -f {UPLOAD_PAUSE_FLAG}",', 1),
    ],
    # services/p4_mqtt_bridge.py (rack MQTT bridge to the Gen2 topic scheme)
    "requirements.txt": [
        ("PyYAML==6.0.3\n", "PyYAML==6.0.3\npaho-mqtt==2.1.0\n", 1),
    ],
}


def build(out, diff_path):
    if os.path.exists(out):
        shutil.rmtree(out)
    shutil.copytree(REF, out)
    shutil.copy2(os.path.join(SERVER, "dome_client.py"), os.path.join(out, "src", "dome_client.py"))
    shutil.copy2(os.path.join(HERE, "puller.py"), os.path.join(out, "services", "puller.py"))
    for name in ("p4_puller.py", "p4-puller.service", "p4_mqtt_bridge.py", "p4-mqtt-bridge.service"):
        shutil.copy2(os.path.join(SERVER, name), os.path.join(out, "services", name))
    shutil.copy2(os.path.join(SERVER, "setup_p4_dome.py"), os.path.join(out, "setup_p4_dome.py"))

    diffs = []
    for rel, patches in PATCHES.items():
        path = os.path.join(out, rel)
        before = open(path, encoding="utf-8").read()
        text = before
        for old, new, count in patches:
            found = text.count(old)
            if found != count:
                raise SystemExit(f"{rel}: expected {count} match(es), found {found}:\n{old[:120]}")
            text = text.replace(old, new)
        open(path, "w", encoding="utf-8", newline="\n").write(text)
        name = rel.replace(os.sep, "/")   # same diff from Windows and Linux
        diffs.extend(difflib.unified_diff(before.splitlines(True), text.splitlines(True),
                                          f"pfizer_ref/{name}", f"pfizer_p4/{name}"))
    with open(diff_path, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(diffs)
    return len(diffs)


def same_tree(a, b):
    cmp = filecmp.dircmp(a, b)
    if cmp.left_only or cmp.right_only or cmp.funny_files:
        return False
    _, mismatch, errors = filecmp.cmpfiles(a, b, cmp.common_files, shallow=False)
    return not mismatch and not errors and all(same_tree(os.path.join(a, d), os.path.join(b, d))
                                               for d in cmp.common_dirs)


def main():
    if "--check" in sys.argv:
        with tempfile.TemporaryDirectory() as tmp:
            build(os.path.join(tmp, "pfizer_p4"), os.path.join(tmp, "pfizer_p4.diff"))
            fresh = same_tree(os.path.join(tmp, "pfizer_p4"), OUT) and filecmp.cmp(
                os.path.join(tmp, "pfizer_p4.diff"), os.path.join(SERVER, "pfizer_p4.diff"), shallow=False)
        print("server/pfizer_p4 is up to date" if fresh else "server/pfizer_p4 is STALE: run tools/make_pfizer_p4.py")
        sys.exit(0 if fresh else 1)
    n = build(OUT, os.path.join(SERVER, "pfizer_p4.diff"))
    print(f"wrote {OUT} and server/pfizer_p4.diff ({n} diff lines)")


if __name__ == "__main__":
    main()
