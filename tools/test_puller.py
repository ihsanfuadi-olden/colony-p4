"""Offline tests for tools/puller.py against a fake dome (no hardware needed).

Covers: pull + SHA check + DELETE with size, already-stored copies in used_raw_videos,
same-name-different-content bumping, 503 retry, wrong uid at an address, token rejection,
items set aside after repeated failures, SD paging past set-aside files, names that try to
leave the output directory, pre-sync files kept for review, keepalive while paused, clock sync
(relative adjustment, confirmed steps, fallback for firmware without adjust_us, unset clock),
a stored segment whose DELETE keeps failing, a lost DELETE reply followed by another video under
the same name, identical copies at bumped names, backlog_status.txt and recent_file.txt (also
when a listing fails), directory fsync errors, and server/p4_puller.py (a changed or briefly
unreadable server timezone, a failed name lookup).

Usage: python tools/test_puller.py
"""
import errno
import hashlib
import json
import logging
import os
import stat
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import puller  # noqa: E402


class FakeDome:
    def __init__(self, uid="p4-test"):
        self.uid = uid
        self.ram = {}           # name -> bytes
        self.sd = {}
        self.unsync = {}
        self.time_calls = 0
        self.deleted = []
        self.token = ""
        self.fail_get = {}      # name -> HTTP code to return on GET
        self.size_on_delete = {}
        self.clock_off_us = 0   # dome clock minus real time
        self.clock_valid = True
        self.tz = "UTC0"
        self.adjust_ok = True   # firmware 0.3.6+ understands adjust_us
        self.reject_tz = False
        self.listing_uid = None     # uid in /api/segments replies (another dome took the address mid-poll)
        self.sets = []          # ("epoch", ms) / ("adjust", us)
        self.time_delay_s = 0   # /api/time reply held after the clock is read (delayed ACK)
        self.fail_delete = {}   # name -> HTTP code to return on DELETE
        self.delete_then_fail = {}  # name -> HTTP code returned after the DELETE was applied (lost reply)
        self.fail_list = {}     # where -> HTTP code to return on /api/segments
        self.gets = []          # names served by GET /api/segment
        self.ram_unnamed = 0
        self.sd_unsync_pending = 0

    def epoch_us(self):
        return int(time.time() * 1e6) + self.clock_off_us

    def time_json(self):
        t = {"valid": self.clock_valid, "epoch_ms": self.epoch_us() // 1000, "tz": self.tz}
        if self.adjust_ok:
            t["epoch_us"] = self.epoch_us()
        return t

    def status(self):
        return {"uid": self.uid, "fw": "test", "time": self.time_json(),
                "queue": {"ram_count": len(self.ram), "sd_count": len(self.sd), "sd_unsync": len(self.unsync),
                          "backlog": bool(self.sd), "ram_unnamed": self.ram_unnamed,
                          "sd_unsync_pending": self.sd_unsync_pending}}

    def store(self, name):
        for st in (self.ram, self.sd, self.unsync):
            if name in st:
                return st
        return None


def make_handler(dome):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body=b"", headers=None):
            self.send_response(code)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def guarded(self):
            if dome.token and self.headers.get("X-Dome-Token") != dome.token:
                self.reply(401, b'{"error":"X-Dome-Token required"}')
                return False
            return True

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path == "/api/status":
                return self.reply(200, json.dumps(dome.status()).encode())
            if not self.guarded():
                return
            if u.path == "/api/time":
                dome.time_calls += 1
                extra = {}
                if "epoch_ms" in q:
                    dome.clock_off_us = int(q["epoch_ms"]) * 1000 - int(time.time() * 1e6)
                    dome.clock_valid = True
                    dome.sets.append(("epoch", int(q["epoch_ms"])))
                if "tz" in q and dome.reject_tz and len(q) == 1:
                    return self.reply(400, b"bad tz")
                if "adjust_us" in q and dome.adjust_ok:
                    if abs(int(q["adjust_us"])) > 86400 * 10**6:
                        return self.reply(400, b"bad adjust_us")
                    dome.clock_off_us += int(q["adjust_us"])
                    dome.sets.append(("adjust", int(q["adjust_us"])))
                    extra["adjusted_us"] = int(q["adjust_us"])
                if "tz" in q:
                    dome.tz = q["tz"]
                body = json.dumps({**dome.time_json(), **extra}).encode()
                time.sleep(dome.time_delay_s)
                return self.reply(200, body)
            if u.path == "/api/segments":
                where = q.get("where", "ram")
                if where in dome.fail_list:
                    return self.reply(dome.fail_list[where], b"{}")
                st = {"ram": dome.ram, "sd": dome.sd, "unsync": dome.unsync}[where]
                after, limit = q.get("after", ""), int(q.get("limit", 20))
                items = [{"name": n, "size": len(d), "where": where}
                         for n, d in sorted(st.items()) if not after or n > after][:limit]
                return self.reply(200, json.dumps({"uid": dome.listing_uid or dome.uid, "items": items}).encode())
            if u.path == "/api/segment":
                name = q["name"]
                if name in dome.fail_get:
                    return self.reply(dome.fail_get[name], b"{}")
                st = dome.store(name)
                if st is None:
                    return self.reply(404)
                data = st[name]
                dome.gets.append(name)
                return self.reply(200, data, {"X-SHA256": hashlib.sha256(data).hexdigest()})
            self.reply(404)

        def do_DELETE(self):
            if not self.guarded():
                return
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            name, size = q["name"], int(q.get("size", 0))
            if name in dome.fail_delete:
                return self.reply(dome.fail_delete[name], b"{}")
            st = dome.store(name)
            if st is None:
                return self.reply(404)
            if size and size != len(st[name]):
                return self.reply(409)
            del st[name]
            dome.deleted.append(name)
            if name in dome.delete_then_fail:
                return self.reply(dome.delete_then_fail[name], b"{}")
            self.reply(200, b'{"deleted":true}')
    return H


def serve(dome):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(dome))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"127.0.0.1:{srv.server_address[1]}"


def seg(n, tag=b""):
    return b"\x00\x00\x00\x18ftyp" + tag + os.urandom(64 + n)


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        check.failed = True


check.failed = False


class Capture(logging.Handler):
    """Error lines the puller logs, for the ALERT checks."""
    def __init__(self):
        super().__init__(logging.ERROR)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def main():
    logging.basicConfig(level=logging.ERROR)
    if "-v" not in sys.argv:
        logging.getLogger().handlers[0].setLevel(logging.CRITICAL)
    cap = Capture()
    logging.getLogger().addHandler(cap)
    out = tempfile.mkdtemp(prefix="puller_test_")
    dome = FakeDome()
    srv, host = serve(dome)
    d = puller.Dome(host, out, "UTC0", expected_uid="p4-test")
    raw = os.path.join(out, "raw", "p4-test")

    # 1. normal pull
    a = "p4-test_video_20261105-010000.mp4"
    dome.ram[a] = seg(10)
    d.poll()
    check(os.path.exists(os.path.join(raw, a)) and a in dome.deleted, "pulls, stores, deletes")
    check(open(os.path.join(raw, "recent_file.txt")).read().strip() == a, "recent_file.txt written")
    check(not [f for f in os.listdir(raw) if f.endswith(".part")], "no .part left behind")

    # 2. already stored in used_raw_videos with the same content (DELETE lost last time)
    b = "p4-test_video_20261105-010010.mp4"
    data = seg(20)
    used = os.path.join(out, "used_raw_videos", "p4-test")
    os.makedirs(used)
    open(os.path.join(used, b), "wb").write(data)
    dome.ram[b] = data
    d.poll()
    check(b in dome.deleted and not os.path.exists(os.path.join(raw, b)), "same copy in used_raw_videos: deleted, not duplicated")

    # 3. same name, different content -> stored under the next free second
    c = "p4-test_video_20261105-010020.mp4"
    open(os.path.join(raw, c), "wb").write(seg(5))
    dome.ram[c] = seg(30)
    d.poll()
    check(os.path.exists(os.path.join(raw, "p4-test_video_20261105-010021.mp4")) and c in dome.deleted,
          "different content: bumped to +1 s, original kept")
    check(open(os.path.join(raw, "recent_file.txt")).read().strip() == "p4-test_video_20261105-010021.mp4",
          "recent_file.txt names the bumped file the server stored")

    # 4. 503 on read: counted as failure, retried, not deleted
    e = "p4-test_video_20261105-010030.mp4"
    dome.ram[e] = seg(40)
    dome.fail_get[e] = 503
    for _ in range(puller.MAX_ITEM_FAILURES):
        d.poll()
    check(e in dome.ram and e in d.skip_until, "503 x5: kept on dome, set aside")
    check(0 < d.skip_until[e] - time.monotonic() <= puller.SKIP_SECONDS,
          "set aside on the monotonic clock (a server clock step cannot stretch or end it)")
    del dome.fail_get[e]
    d.poll()
    check(e in dome.ram, "set-aside item not retried before SKIP_SECONDS")
    d.skip_until[e] = 0
    d.poll()
    check(e in dome.deleted, "retried after the set-aside expires")

    # 5. wrong uid answers at the address
    dome.uid = "p4-other"
    dome.ram["p4-other_video_20261105-010040.mp4"] = seg(50)
    d.poll()
    check("p4-other_video_20261105-010040.mp4" in dome.ram and not d.online, "wrong uid: nothing pulled")
    dome.uid = "p4-test"
    dome.ram.clear()

    # 6. token required but not configured
    dome.token = "x" * 20
    f = "p4-test_video_20261105-010050.mp4"
    dome.ram[f] = seg(60)
    d.poll()
    check(d.auth_failed and f in dome.ram, "401: flagged, nothing deleted")
    puller.TOKEN = dome.token
    d.poll()
    check(not d.auth_failed and f in dome.deleted, "with DOME_TOKEN: pulls again")

    # 7. a name that tries to leave the output directory is refused, nothing written or deleted
    puller.TOKEN = dome.token
    evil = "../../evil_video_20261105-010100.mp4"
    dome.ram[evil] = seg(10)
    d.poll()
    check(evil in dome.ram and not os.path.exists(os.path.join(out, "evil_video_20261105-010100.mp4")),
          "path traversal name refused")
    dome.ram.clear()
    d.failures.clear()
    d.skip_until.clear()

    # 8. SD paging: the 20 oldest files keep failing, newer ones still drain
    bad = [f"p4-test_video_20261105-02{i:02d}00.mp4" for i in range(20)]
    good = "p4-test_video_20261105-030000.mp4"
    for n in bad:
        dome.sd[n] = seg(5)
        dome.fail_get[n] = 503
        d.skip_until[n] = time.monotonic() + 600
    dome.sd[good] = seg(5)
    d.poll()
    check(good in dome.deleted and all(n in dome.sd for n in bad), "pages past 20 set-aside SD files")
    dome.sd.clear()
    d.skip_until.clear()

    # 9. pre-sync file of a boot that never had valid time -> unsync/<uid>/, not raw/
    u = "0a1b2c3d_0000012345678.mp4"
    dome.unsync[u] = seg(15)
    d.poll()
    check(os.path.exists(os.path.join(out, "unsync", "p4-test", u)) and u in dome.deleted
          and not os.path.exists(os.path.join(raw, u)), "pre-sync file kept for review in unsync/")

    # 10. paused: nothing pulled, but an authenticated call keeps the dome's server contact fresh
    calls = dome.time_calls
    h = "p4-test_video_20261105-040000.mp4"
    dome.ram[h] = seg(10)
    d.poll(paused=True)
    check(h in dome.ram and dome.time_calls > calls, "paused: no pull, authenticated keepalive sent")

    # 11. backlog recorded under an earlier uid of this dome -> unsync/<uid>/ for review, drained
    dome.ram.clear()
    old = "p4-oldname_video_20261105-005000.mp4"
    dome.sd[old] = seg(12)
    d.poll()
    check(old in dome.deleted and os.path.exists(os.path.join(out, "unsync", "p4-test", old))
          and not os.path.exists(os.path.join(raw, old)), "earlier-uid file kept for review, not in raw/")

    # 12. clock sync (an absolute set includes the request's one-way delay: allow for a busy machine)
    ABS_SET_SLACK_US = 100_000
    dome.sd.clear()
    dome.ram.clear()

    def poll_due():
        d.last_sync = puller.NEVER
        d.poll()

    dome.sets.clear()
    dome.clock_off_us = 300_000
    poll_due()
    check(abs(dome.clock_off_us) < 10_000 and [k for k, _ in dome.sets] == ["adjust"],
          "300 ms off: one relative adjustment, no absolute set")
    dome.sets.clear()
    dome.clock_off_us = 5_000
    poll_due()
    check(not dome.sets, "5 ms off: left alone (under the threshold)")
    dome.clock_off_us = -5_000_000
    poll_due()
    first = list(dome.sets)
    d.poll()
    check(not first and abs(dome.clock_off_us) < 10_000 and [k for k, _ in dome.sets] == ["adjust"],
          "valid clock 5 s off: stepped only after a second measurement agrees")
    dome.sets.clear()
    dome.adjust_ok = False
    dome.clock_off_us = 400_000
    poll_due()
    check(abs(dome.clock_off_us) < ABS_SET_SLACK_US and [k for k, _ in dome.sets] == ["epoch"],
          "firmware without adjust_us: falls back to the absolute set")
    dome.adjust_ok = True
    dome.sets.clear()
    dome.clock_valid = False
    dome.clock_off_us = -10**12
    d.poll()
    check(dome.clock_valid and abs(dome.clock_off_us) < ABS_SET_SLACK_US and [k for k, _ in dome.sets] == ["epoch"],
          "unset clock: set at once")
    dome.tz = "EST5EDT"
    d.poll()
    check(dome.tz == "UTC0", "timezone restored")
    dome.sets.clear()
    dome.clock_off_us = 3 * 86400 * 10**6
    poll_due()
    d.poll()
    check(abs(dome.clock_off_us) < ABS_SET_SLACK_US and [k for k, _ in dome.sets] == ["epoch"],
          "valid clock 3 days off: confirmed, then set outright (beyond the adjust range)")
    dome.sets.clear()
    dome.reject_tz = True
    dome.tz = "BAD"
    dome.clock_off_us = 250_000
    poll_due()
    check(abs(dome.clock_off_us) < 10_000 and [k for k, _ in dome.sets] == ["adjust"],
          "timezone the dome rejects: alert, clock still corrected")
    dome.reject_tz = False
    # /api/time slower than /api/status (seen on the board: 46-62 ms against 16 ms, a short reply
    # waiting for a delayed ACK): the fast status polls must not make every probe look delayed
    dome.sets.clear()
    dome.time_delay_s = 0.05
    dome.clock_off_us = 300_000
    d.min_rtt = None
    for _ in range(3):
        d.poll()
    poll_due()
    check([k for k, _ in dome.sets] == ["adjust"] and abs(dome.clock_off_us) < 60_000,
          f"/api/time slower than status: still corrected ({dome.clock_off_us / 1000:+.0f} ms left)")
    dome.time_delay_s = 0
    d.min_rtt = 0.002
    d.observe_rtt(-3.0)
    d.observe_rtt(0.0)
    check(d.min_rtt == 0.002, "zero or negative round trips ignored")

    # 13. the address changes owner between the status and the listing: nothing pulled or deleted
    x = "p4-other_video_20261105-050000.mp4"
    dome.ram[x] = seg(10)
    dome.listing_uid = "p4-other"
    deleted = len(dome.deleted)
    d.poll()
    check(x in dome.ram and len(dome.deleted) == deleted and not d.online,
          "listing from another dome mid-poll: nothing pulled or deleted")
    dome.listing_uid = None

    def copies_of(data):
        sha = hashlib.sha256(data).hexdigest()
        return [f for f in sorted(os.listdir(raw)) if f.endswith(".mp4") and puller.sha256_file(os.path.join(raw, f)) == sha]

    # 14. stored, but the DELETE keeps failing, and Pfizer's cleanup then takes the copy out of raw/:
    # the SHA-256 remembered for it decides, the segment is never stored a second time
    d.poll()
    k = "p4-test_video_20261105-060000.mp4"
    data_k = seg(10)
    dome.ram[k] = data_k
    dome.fail_delete[k] = 503
    cap.lines.clear()
    for _ in range(puller.MAX_ITEM_FAILURES):
        d.poll()
    check(k in dome.ram and any("ALERT" in s and k in s and "DELETE" in s for s in cap.lines),
          "stored segment whose DELETE keeps failing: ALERT")
    os.remove(os.path.join(raw, k))
    d.skip_until[k] = 0
    d.poll()
    check(k in dome.ram and not copies_of(data_k), "after the set-aside, copy gone from raw/: not stored again")
    del dome.fail_delete[k]
    d.poll()
    check(k not in dome.ram and k not in d.stored and not copies_of(data_k),
          "DELETE retried once the dome accepts it, still no second copy")

    # 15. the DELETE was applied but its reply lost, then the name returns with another video of the
    # same size (clock stepped back): fetched and stored like any new segment, never deleted unseen
    n = "p4-test_video_20261105-062000.mp4"
    first = seg(300)
    dome.ram[n] = first
    dome.delete_then_fail[n] = 500
    d.poll()
    del dome.delete_then_fail[n]
    d.poll()
    second = first[:8] + os.urandom(len(first) - 8)
    dome.ram[n] = second
    d.poll()
    check(n not in dome.ram and copies_of(first) == [n] and copies_of(second) == [puller.bumped_name(n, 1)],
          "same name and size after a lost DELETE reply: the new video is stored before its DELETE")

    # 16. a copy at +2 s while +1 s is free (trimmed since): found, not stored a third time at +1 s
    nm = "p4-test_video_20261105-064000.mp4"
    va, vb = seg(10), seg(20)
    open(os.path.join(raw, nm), "wb").write(va)
    open(os.path.join(raw, puller.bumped_name(nm, 2)), "wb").write(vb)
    dome.ram[nm] = vb
    d.poll()
    check(nm not in dome.ram and copies_of(vb) == [puller.bumped_name(nm, 2)],
          "identical copy further along the bumped names: no second copy")

    # 17. backlog_status.txt: replaced whole, never truncated in place; true while video is still to come
    status_file = os.path.join(raw, "backlog_status.txt")
    seen = []
    real_replace = os.replace

    def spy_replace(src, dst):
        if dst == status_file:
            seen.append(open(dst).read())
        real_replace(src, dst)
    os.replace = spy_replace
    try:
        d.poll()
    finally:
        os.replace = real_replace
    check(seen and all(seen) and not [f for f in os.listdir(raw) if f.endswith(".part")],
          "backlog_status.txt written to a temp file and renamed over the old one")
    check(open(status_file).read() == "false\n", "nothing left: backlog false")
    dome.ram_unnamed = 1
    d.poll()
    check(open(status_file).read() == "true\n", "segments waiting for valid time (ram_unnamed): backlog true")
    dome.ram_unnamed = 0
    dome.sd_unsync_pending = 2
    d.poll()
    check(open(status_file).read() == "true\n", "pre-sync files the dome will name (sd_unsync_pending): backlog true")
    dome.sd_unsync_pending = 0
    v = "p4-test_video_20261105-061000.mp4"
    dome.ram[v] = seg(10)
    dome.fail_get[v] = 503
    d.poll()
    check(open(status_file).read() == "true\n", "item failed in this poll: backlog true")
    d.skip_until[v] = time.monotonic() + 600
    d.poll()
    check(open(status_file).read() == "true\n", "item set aside: backlog true")
    del dome.fail_get[v]
    d.skip_until.clear()
    d.poll()
    check(v in dome.deleted and open(status_file).read() == "false\n", "drained: backlog false again")
    # a failing SD listing after a RAM segment was stored: recent_file.txt still names it
    recent_file = os.path.join(raw, "recent_file.txt")
    r1 = "p4-test_video_20261105-063000.mp4"
    dome.ram[r1] = seg(10)
    dome.fail_list["sd"] = 503
    try:
        d.poll()
    except urllib.error.HTTPError:
        pass
    del dome.fail_list["sd"]
    check(r1 in dome.deleted and open(recent_file).read().strip() == r1 and open(status_file).read() == "true\n",
          "SD listing fails after a RAM pull: recent_file.txt names it, backlog true")
    # the first poll after an outage: backlog true from the first status while RAM segments land
    d.poll()
    for i in range(3):
        dome.ram[f"p4-test_video_20261105-06500{i}.mp4"] = seg(10)
    dome.sd["p4-test_video_20261105-064500.mp4"] = seg(10)
    landed = []

    def spy_landed(src, dst):
        if dst.endswith(".mp4"):
            landed.append(open(status_file).read())
        real_replace(src, dst)
    os.replace = spy_landed
    try:
        d.poll()
    finally:
        os.replace = real_replace
    check(len(landed) == 3 and all(s == "true\n" for s in landed),
          "first poll after an outage, SD backlog waiting: backlog true while RAM segments land")
    d.poll()
    check(not dome.sd and open(status_file).read() == "false\n", "SD backlog drained: backlog false")

    # 18. a directory fsync error leaves the segment on the dome (POSIX; Windows cannot fsync a directory)
    real_fsync = os.fsync
    dir_errno = [errno.EIO]

    def dir_fsync_fails(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(dir_errno[0], os.strerror(dir_errno[0]))
        real_fsync(fd)
    os.fsync = dir_fsync_fails
    try:
        g = "p4-test_video_20261105-070000.mp4"
        dome.ram[g] = seg(10)
        d.poll()
        check((g in dome.ram) == (os.name != "nt"), "directory fsync error: segment not deleted on the dome")
        dir_errno[0] = errno.EINVAL
        d.poll()
        check(g in dome.deleted and dome.gets.count(g) <= 2, "directory fsync unsupported (EINVAL): ignored, deleted")
    finally:
        os.fsync = real_fsync

    # 19. server/p4_puller.py: a corrected server timezone reaches the domes without a restart
    lookup = {"ip": host}
    src = types.ModuleType("src")
    src.utils = types.ModuleType("src.utils")
    src.utils.get_ip_from_uid = lambda uid: lookup["ip"]
    src.utils.get_uid_mappings = lambda videos: {}
    src.utils.get_videos_dir = lambda: out
    sys.modules.update({"src": src, "src.utils": src.utils})
    sys.path.insert(0, os.path.join(HERE, "..", "server"))
    import p4_puller  # noqa: E402
    real_tz = p4_puller.server_posix_tz
    p4_puller.POLL_INTERVAL = 0.2
    p4_puller.server_posix_tz = lambda current="UTC0": "UTC0"
    w = p4_puller.DomeWorker("p4-test", out, "UTC0")
    workers = {"p4-test": w}
    w.start()
    new_tz = "EST5EDT,M3.2.0,M11.1.0"
    p4_puller.server_posix_tz = lambda current="UTC0": new_tz
    tz = p4_puller.follow_tz("UTC0", workers)
    end = time.monotonic() + 5
    while dome.tz != new_tz and time.monotonic() < end:
        time.sleep(0.05)
    w.stop.set()
    w.join(5)
    check(tz == new_tz and dome.tz == new_tz, "p4_puller: changed server timezone set on a running dome worker")

    def no_localtime(*a, **k):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), "/etc/localtime")
    p4_puller.server_posix_tz = real_tz
    p4_puller.open = no_localtime       # mid `ln -sf`: the link is unlinked before it is made again
    try:
        tz = p4_puller.follow_tz(new_tz, workers)
    finally:
        del p4_puller.open
    check(tz == new_tz and w.tz == new_tz, "p4_puller: /etc/localtime briefly unreadable, domes keep the zone")

    # a failed name lookup (dome off the network a while) keeps the Dome and what it remembers
    w2 = p4_puller.DomeWorker("p4-test", out, "UTC0")
    w2.resolve()
    kept = w2.dome
    kept.stored["x"] = (1, "ab", time.monotonic())
    lookup["ip"] = None
    lost = not w2.resolve() and not getattr(w2, "addressed", True)
    lookup["ip"] = host
    w2.resolve()
    check(lost and w2.dome is kept and "x" in kept.stored and getattr(w2, "addressed", False),
          "p4_puller: a failed name lookup stops polling but keeps the dome's state")

    srv.shutdown()
    print("ALL PASS" if not check.failed else "SOME TESTS FAILED")
    sys.exit(1 if check.failed else 0)


if __name__ == "__main__":
    main()
