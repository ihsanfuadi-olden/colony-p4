#!/usr/bin/env python3
"""Pfizer server service: pull recordings from ESP32-P4 domes into dome_videos/raw/<uid>/.

Replaces the Pi domes' rsync push. Uses the server's own dome list (src/constants.py, re-read
every cycle) and mDNS resolution (<uid>.local), so domes onboarded with setup_p4_dome.py are
picked up without a restart. Pi domes in the same list do not answer HTTP and are skipped.

  - one thread per dome, so a slow or unreachable dome never delays the others
  - keeps each dome's clock and timezone in step with the server
  - pulls live segments first, then SD backlog, oldest first
  - verifies size + SHA-256, writes atomically, then deletes on the dome
  - checks the dome answering at an address is the expected uid before filing its video
  - writes recent_file.txt / backlog_status.txt for the GUI and the concat service
  - pauses while /var/log/pfi-server/uploads_paused exists (cleanup service, disk full)

Installed as services/p4-puller.service (API token, if any: DOME_TOKEN in /etc/default/p4-puller).
"""
import ast
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.utils import get_ip_from_uid, get_uid_mappings, get_videos_dir  # noqa: E402
from puller import NEVER, Dome  # noqa: E402

LOG_DIR = "/var/log/pfi-server"
PAUSE_MARKER = os.path.join(LOG_DIR, "uploads_paused")
CONSTANTS = os.path.join(ROOT, "src", "constants.py")
POLL_INTERVAL = 2
RESOLVE_EVERY = 60          # re-resolve <uid>.local this often, and after every failed poll
OFFLINE_RETRY = 10
LIST_EVERY = 10


def server_posix_tz(current="UTC0"):
    """POSIX TZ rule from the footer of /etc/localtime (TZif v2+); the domes have no tz database.
    `current` when it cannot be read: `ln -sf` replaces the link by unlinking it first."""
    try:
        with open("/etc/localtime", "rb") as f:
            footer = f.read().rstrip(b"\n").rsplit(b"\n", 1)[-1].decode("ascii")
        return footer or current
    except (OSError, UnicodeDecodeError):
        return current


def dome_uids(videos):
    """UIDs from constants.py, read fresh (the imported module would never see new domes)."""
    try:
        with open(CONSTANTS) as f:
            tree = ast.parse(f.read())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "UID_TO_HOSTNAME_MAPPINGS"
                                                    for t in node.targets):
                return set(ast.literal_eval(node.value))
    except (OSError, SyntaxError, ValueError):
        pass
    return set(get_uid_mappings(videos))     # Pfizer fallback: rebuilds from dome_videos/raw/


def follow_tz(tz, workers):
    """The server's timezone, read again every cycle: a corrected zone reaches the domes (each poll
    sets it) without a restart, and newly onboarded domes are never put back on the old one."""
    new = server_posix_tz(tz)
    if new != tz:
        logging.info("server timezone now %s (was %s), setting it on the domes", new, tz)
        for w in workers.values():
            w.tz = new
    return new


class DomeWorker(threading.Thread):
    def __init__(self, uid, videos, tz):
        super().__init__(name=f"dome-{uid}", daemon=True)
        self.uid = uid
        self.dome = None
        self.addressed = False  # self.dome's address is from the last lookup, which succeeded
        self.videos = videos
        self.tz = tz            # set by main when the server's timezone changes
        self.stop = threading.Event()
        self.resolved_at = NEVER    # time.monotonic() of the last lookup

    def resolve(self):
        self.resolved_at = time.monotonic()
        ip = get_ip_from_uid(self.uid)
        if not ip:
            # Never keep polling an address that may now be another dome, but keep the Dome and
            # what it remembers (segments stored whose DELETE failed) for when the name resolves.
            self.addressed = False
            if self.dome:
                self.dome.online = False    # logged as online again once it answers
            return False
        if not self.dome:
            self.dome = Dome(ip, self.videos, self.tz, expected_uid=self.uid)
        self.dome.host, self.dome.base = ip, f"http://{ip}"
        self.addressed = True
        return True

    def run(self):
        while not self.stop.is_set():
            stale = not self.addressed or not self.dome.online or time.monotonic() - self.resolved_at > RESOLVE_EVERY
            if stale and time.monotonic() - self.resolved_at >= OFFLINE_RETRY and not self.resolve():
                self.stop.wait(OFFLINE_RETRY)
                continue
            if self.addressed:
                self.dome.tz = self.tz
                try:
                    self.dome.poll(os.path.exists(PAUSE_MARKER))
                except Exception as e:
                    logging.error("%s: poll failed: %s", self.uid, e)
            self.stop.wait(POLL_INTERVAL if self.addressed and self.dome.online else OFFLINE_RETRY)


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
                        handlers=[logging.StreamHandler(),
                                  RotatingFileHandler(os.path.join(LOG_DIR, "p4_puller.txt"),
                                                      maxBytes=10 * 1024 * 1024, backupCount=10)])
    videos = get_videos_dir()
    tz = server_posix_tz()
    logging.info("p4 puller: videos %s, timezone %s", videos, tz)

    workers = {}        # uid -> DomeWorker
    was_paused = False
    while True:
        paused = os.path.exists(PAUSE_MARKER)
        if paused != was_paused:
            logging.warning("server disk %s: pulling %s", "full" if paused else "recovered",
                            "paused" if paused else "resumed")
            was_paused = paused

        tz = follow_tz(tz, workers)
        uids = dome_uids(videos)
        for uid in uids - workers.keys():
            logging.info("watching dome %s", uid)
            workers[uid] = DomeWorker(uid, videos, tz)
            workers[uid].start()
        for uid in workers.keys() - uids:
            logging.info("dome %s removed from the list", uid)
            workers.pop(uid).stop.set()
        time.sleep(LIST_EVERY)


if __name__ == "__main__":
    main()
