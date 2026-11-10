"""Server-side puller: fetches finished segments from domes over HTTP.

Stand-in for the dome-to-server transfer (replaces the Pi's rsync push). For each dome:
  1. keep the dome clock set (it has no RTC battery) via /api/time
  2. pull live segments from RAM first, then SD backlog, oldest first
  3. verify size and SHA-256, write <out>/raw/<uid>/<name> atomically, then DELETE on the dome
     (with the stored size, so the dome never deletes a different file of the same name)
  4. maintain recent_file.txt and backlog_status.txt like the Pi uploader did,
     so the existing concat service and GUI keep working
  5. segments recorded before a dome ever had valid time (power cut while the server was down)
     cannot be named; they go to <out>/unsync/<uid>/ for manual review, not into raw/

Names and uids come from the network and are checked before they touch a path.

Usage: python tools/puller.py --host 169.254.100.2 [--host ...] --out server_data [--tz UTC0]
Set DOME_TOKEN if the domes have an API token. Standard library only.
"""
import argparse
import datetime as dt
import errno
import glob
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 15
TOKEN = os.environ.get("DOME_TOKEN", "")   # X-Dome-Token, if the domes have one set
# Domes are on the rack LAN: never through the server's http_proxy, which would also get the token.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method, url, timeout=TIMEOUT):
    req = urllib.request.Request(url, method=method, headers={"X-Dome-Token": TOKEN} if TOKEN else {})
    with _DIRECT.open(req, timeout=timeout) as r:
        return r.read(), dict(r.headers)


def get_json(base, path):
    body, _ = http("GET", base + path)
    return json.loads(body)


MAX_ITEM_FAILURES = 5          # then set the item aside for SKIP_SECONDS and alert
SKIP_SECONDS = 600
STORED_TTL = 86400             # s a stored segment is remembered while its DELETE on the dome fails
NEVER = float("-inf")          # a time.monotonic() older than any other: due at once
LIST_LIMIT = 100
SD_PAGES = 5                   # SD listing pages per poll when the first ones are all set aside
UNSYNC_EVERY = 300             # s between unsync listings when the dome reports none
SYNC_THRESHOLD_MS = 20         # correct the dome clock when it is further off than this
SYNC_INTERVAL_S = 30           # ... measured at most this often
SYNC_PROBES = 3                # GET /api/time round trips per measurement; the fastest one counts
STEP_AGREE_MS = 50             # a valid clock over 1 s off is stepped only after two measurements agree
UID_RE = re.compile(r"[a-z0-9-]{1,31}")             # always fullmatch: "$" would accept a trailing newline
NAME_RE = re.compile(r"^(?P<prefix>[a-z0-9-]{1,31}_video_)(?P<ts>\d{8}-\d{6})\.mp4$")
UNSYNC_RE = re.compile(r"^[0-9a-f]{8}_\d{13}\.mp4$")
# Where the Pfizer server keeps a dome's files after the concat service has used them.
STORED_DIRS = ("raw", "used_raw_videos", "quarantine")


class WrongDome(Exception):
    """A listing came from another dome than the one checked at the start of the poll."""


def fsync_dir(path):
    """Make a rename durable before the dome deletes its copy. An error propagates, so that DELETE
    never happens; ignored only where a directory cannot be fsynced (Windows, EINVAL/ENOTSUP)."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
    finally:
        os.close(fd)


def write_atomic(path, text):
    """Replace a small file whole, so a reader never sees it empty or half written. A .part left
    by a crash is removed with the segment ones when the puller starts."""
    part = f"{path}.{os.getpid()}.part"
    with open(part, "w") as f:
        f.write(text)
    os.replace(part, path)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def bumped_name(name, seconds):
    """Same naming rule as the dome: resolve collisions by moving the timestamp, never suffixes."""
    m = NAME_RE.fullmatch(name)
    if not m:
        return None
    t = dt.datetime.strptime(m.group("ts"), "%Y%m%d-%H%M%S") + dt.timedelta(seconds=seconds)
    return f"{m.group('prefix')}{t.strftime('%Y%m%d-%H%M%S')}.mp4"


class Dome:
    def __init__(self, host, out_dir, tz, expected_uid=None):
        self.base = f"http://{host}"
        self.host = host
        self.out_dir = out_dir
        self.tz = tz
        self.expected_uid = expected_uid
        self.uid = None
        self.pulled = 0
        self.bytes = 0
        self.errors = 0
        self.online = False
        self.auth_failed = False
        self.wrong_uid = None
        self.failures = {}      # name -> consecutive failures
        self.skip_until = {}    # name -> time.monotonic() until which it is set aside
        # name -> (size, sha256, time.monotonic()) of segments stored here whose DELETE on the dome
        # is not confirmed yet. raw/ alone cannot tell: Pfizer's cleanup moves them out in minutes.
        self.stored = {}
        self.cleaned = False
        self.unsync_checked = NEVER
        self.min_rtt = None
        self.last_sync = NEVER  # time.monotonic() of the last trusted measurement
        self.syncs = 0
        self.clock_offset_ms = None
        self.pending_step_ms = None

    def raw_dir(self):
        d = os.path.join(self.out_dir, "raw", self.uid)
        os.makedirs(d, exist_ok=True)
        if not self.cleaned:
            # .part files are pulls that never finished; the dome still has those segments
            for p in glob.glob(os.path.join(d, "*.part")):
                os.remove(p)
            self.cleaned = True
        return d

    def unsync_dir(self):
        d = os.path.join(self.out_dir, "unsync", self.uid)
        os.makedirs(d, exist_ok=True)
        return d

    def stored_copies(self, name, subdirs=STORED_DIRS):
        """Paths where this dome's file `name` already exists on the server."""
        paths = (os.path.join(self.out_dir, sub, self.uid, name) for sub in subdirs)
        return [p for p in paths if os.path.exists(p)]

    def observe_rtt(self, rtt):
        """Track the smallest /api/time round trip (time.perf_counter(): monotonic, so a server clock
        step cannot make it negative, and fine-grained where time.monotonic() ticks in 15.6 ms
        steps, as on Windows). It may grow slowly, so a route that got slower is learnt again. Only
        /api/time probes count: other replies can be faster (a short reply waits for a delayed ACK
        on firmware without TCP_NODELAY), and a bar set by them would reject every probe."""
        if rtt <= 0:
            return
        self.min_rtt = rtt if self.min_rtt is None else min(rtt, self.min_rtt * 1.01 + 0.0001)

    def trusted(self, rtt):
        return self.min_rtt is not None and rtt <= 2 * self.min_rtt + 0.005

    def measure_clock(self):
        """Dome clock minus server clock (ms) from the fastest of SYNC_PROBES GET /api/time calls,
        which the dome answers at once. Returns (offset_ms, rtt_s)."""
        best = None
        for _ in range(SYNC_PROBES):
            w0, m0 = time.time(), time.perf_counter()
            t = get_json(self.base, "/api/time")
            rtt = time.perf_counter() - m0
            self.observe_rtt(rtt)
            dome_ms = t["epoch_us"] / 1000 if "epoch_us" in t else t["epoch_ms"] + 0.5   # epoch_ms is truncated
            off = dome_ms - (w0 + rtt / 2) * 1000
            if best is None or rtt < best[1]:
                best = (off, rtt)
        return best

    def set_clock(self, tz_only=False):
        """Absolute set, for a dome without valid time (or firmware without adjust_us). The dome
        reads epoch_ms about half a round trip after we send it."""
        q = {"tz": self.tz}
        if not tz_only:
            lead = min(self.min_rtt or 0, 0.1) / 2
            q["epoch_ms"] = int((time.time() + lead) * 1000)
        get_json(self.base, f"/api/time?{urllib.parse.urlencode(q)}")

    def sync_time(self, status, t_sent, rtt):
        """Keep the dome on this server's clock continuously (like timesyncd on a Pi).

        A dome without valid time is set at once. Otherwise the offset is measured every
        SYNC_INTERVAL_S and, when over SYNC_THRESHOLD_MS, corrected by a relative adjustment, so
        a request that waits behind another client's can never set an old time. The dome slews
        corrections under 1 s in at 200 ppm, so names never jump; a valid clock over 1 s off is
        stepped only after two measurements agree."""
        t = status["time"]
        self.clock_offset_ms = t["epoch_ms"] - (t_sent + rtt / 2) * 1000   # rough, for the log
        if not t["valid"]:
            self.set_clock()
            self.last_sync = NEVER  # measure on the next poll
            self.syncs += 1
            logging.info("%s: clock set (was not set)", self.host)
            return
        if t["tz"] != self.tz:
            try:
                self.set_clock(tz_only=True)
            except (urllib.error.URLError, OSError, ValueError) as e:
                logging.error("%s: ALERT timezone %r not accepted: %s", self.host, self.tz, e)
        due = time.monotonic() - self.last_sync >= SYNC_INTERVAL_S
        if not due and abs(self.clock_offset_ms) < 1000 and self.pending_step_ms is None:
            return
        off, prtt = self.measure_clock()
        if not self.trusted(prtt):
            return      # delayed on the way: measure again on the next poll
        self.last_sync = time.monotonic()
        self.clock_offset_ms = off
        if abs(off) <= SYNC_THRESHOLD_MS:
            self.pending_step_ms = None
            return
        if abs(off) > 1000 and (self.pending_step_ms is None or abs(off - self.pending_step_ms) > STEP_AGREE_MS):
            self.pending_step_ms = off
            self.last_sync = NEVER  # confirm on the next poll before stepping
            logging.warning("%s: clock %+.0f ms off, confirming before the step", self.host, off)
            return
        self.pending_step_ms = None
        try:
            r = {} if abs(off) >= 86400e3 else get_json(self.base, f"/api/time?adjust_us={int(round(-off * 1000))}")
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            r = {}              # adjustment refused (out of range): set it outright
        if "adjusted_us" not in r:
            self.set_clock()        # firmware before 0.3.6, or a day or more off
        self.syncs += 1
        log = logging.info if abs(off) > 200 else logging.debug
        log("%s: clock corrected (off %+.0f ms, rtt %.0f ms)", self.host, off, prtt * 1000)

    def target_name(self, name, sha, subdirs=STORED_DIRS):
        """Name to store under, or None if this exact video is already stored. Every candidate is
        checked for a copy first: one stored at +2 s must not get a second copy at a freed +1 s."""
        free = None
        for s in range(0, 10):
            alt = bumped_name(name, s) if s else name
            if not alt:
                break
            copies = self.stored_copies(alt, subdirs)
            if any(sha256_file(p) == sha for p in copies):
                return None     # already stored (e.g. the DELETE was lost last time)
            if not copies and free is None:
                free = alt
        if free is None:
            raise IOError(f"no free name near {name}")
        if free != name:
            # Same name, different video (clock stepped back, DST fall-back): never overwrite.
            logging.warning("%s: %s already stored with different content, saving as %s", self.host, name, free)
        return free

    def pull_one(self, name, size):
        unsync = bool(UNSYNC_RE.fullmatch(name))
        if not unsync and not NAME_RE.fullmatch(name):
            raise IOError(f"refusing unexpected segment name {name!r}")
        # Recorded under an earlier uid of this dome (uid changed since): real video, but it must not
        # be filed under the new uid; keep it for review like pre-sync files.
        review = unsync or not name.startswith(self.uid + "_video_")
        q = urllib.parse.urlencode({"name": name})
        data, headers = http("GET", f"{self.base}/api/segment?{q}", timeout=60)
        want = headers.get("X-SHA256") or headers.get("x-sha256")
        got = hashlib.sha256(data).hexdigest()
        if len(data) != size or (want and want != got):
            raise IOError(f"integrity check failed for {name}: {len(data)}/{size} bytes, sha {got[:12]} vs {str(want)[:12]}")

        known = self.stored.get(name)
        if known and known[1] == got:
            # This very video is stored and durable, only its DELETE failed. The SHA-256 kept here
            # decides, as Pfizer's cleanup may have moved the copy out of raw/ since: no second copy.
            # Another video under the name (clock stepped back) is stored like any new one below.
            final = d = None
        elif review:
            d = self.unsync_dir()
            final = os.path.join(d, name)
            if os.path.exists(final):
                if sha256_file(final) == got:
                    final = None
                else:
                    final = os.path.join(d, f"{name[:-4]}_{got[:8]}.mp4")
            logging.warning("%s: %s %s; kept in %s for review", self.host, name,
                            "was recorded before the dome had valid time" if unsync else
                            f"carries another uid than {self.uid}", d)
        else:
            d = self.raw_dir()
            target = self.target_name(name, got)
            final = os.path.join(d, target) if target else None
        if final:
            fd, part = tempfile.mkstemp(dir=d, prefix=os.path.basename(final) + ".", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(part, final)
            except BaseException:
                if os.path.exists(part):
                    os.remove(part)
                raise
        if d:
            # Also when already stored: a copy whose directory fsync failed last time is made durable now.
            fsync_dir(d)
            self.stored[name] = (len(data), got, time.monotonic())

        if not self.delete(name, len(data)):
            return final
        self.pulled += 1
        self.bytes += len(data)
        return final

    def delete(self, name, size):
        """DELETE a stored segment on the dome, with its size. True once it is gone there, False if
        the dome now holds another file under that name; raises while the dome does not answer."""
        dq = urllib.parse.urlencode({"name": name, "size": size})
        try:
            http("DELETE", f"{self.base}/api/segment?{dq}")
        except urllib.error.HTTPError as e:
            if e.code == 409:
                # The dome now holds a different file under this name: keep both, pull it next round.
                logging.error("%s: %s changed on the dome since it was read, not deleted", self.host, name)
                self.stored.pop(name, None)
                return False
            if e.code != 404:
                raise
            # 404: already gone (an earlier DELETE got through)
        # Gone from the dome: a later listing with this name is another recording, pulled in full.
        self.stored.pop(name, None)
        return True

    def try_pull(self, it):
        """One item; a failure never blocks the rest of the queue. Returns the path it was stored
        under (None if already stored or on failure)."""
        name = it["name"]
        try:
            final = self.pull_one(name, it["size"])
            self.failures.pop(name, None)
            self.skip_until.pop(name, None)
            return final
        except Exception as e:
            self.errors += 1
            n = self.failures.get(name, 0) + 1
            self.failures[name] = n
            logging.error("%s: %s (attempt %d)", self.host, e, n)
            if n >= MAX_ITEM_FAILURES:
                known = self.stored.get(name)
                if known and known[0] == it["size"]:
                    logging.error("%s: ALERT %s (%d bytes, sha %s) is stored, but the retries to DELETE it on "
                                  "the dome failed %d times, set aside for %d s", self.host, name, known[0],
                                  known[1][:12], n, SKIP_SECONDS)
                else:
                    logging.error("%s: ALERT %s failed %d times, set aside for %d s", self.host, name, n, SKIP_SECONDS)
                self.skip_until[name] = time.monotonic() + SKIP_SECONDS
                self.failures[name] = 0
            return None

    def listing(self, query):
        """Items of /api/segments, only if the same dome still answers (the address can change
        owner during a poll, the case expected_uid is for)."""
        r = get_json(self.base, f"/api/segments?{query}")
        if r.get("uid", self.uid) != self.uid:
            raise WrongDome(r.get("uid"))
        return r["items"]

    def list_sd(self, where, limit=20):
        """Oldest SD items not set aside; pages past a stretch of set-aside (failing) files."""
        after = ""
        for _ in range(SD_PAGES):
            q = urllib.parse.urlencode({"where": where, "limit": limit, "after": after})
            items = self.listing(q)
            todo = self.pending(items)
            if todo or len(items) < limit:
                return todo
            after = items[-1]["name"]
        return []

    def pending(self, items):
        now = time.monotonic()
        return [it for it in items if self.skip_until.get(it["name"], NEVER) <= now]

    def has_backlog(self, q, errors):
        """Video still to come: SD backlog, items failed in this poll (self.errors past `errors`) or
        set aside, segments the dome holds until it has valid time, and pre-sync SD files it will name."""
        now = time.monotonic()
        return (q.get("backlog", q["sd_count"] > 0) or self.errors > errors
                or any(t > now for t in self.skip_until.values())
                or q.get("ram_unnamed", 0) > 0 or q.get("sd_unsync_pending", 0) > 0)

    def write_meta(self, recent, backlog):
        """backlog_status.txt first: a fresh recent_file.txt beside a stale "false" would let the
        concat service close a gap that backlog is still to fill."""
        d = self.raw_dir()
        write_atomic(os.path.join(d, "backlog_status.txt"), "true\n" if backlog else "false\n")
        if recent:
            write_atomic(os.path.join(d, "recent_file.txt"), recent + "\n")

    def poll(self, paused=False):
        """paused: server disk full (Pfizer cleanup's uploads_paused marker); keep time in sync, pull nothing."""
        try:
            self._poll(paused)
        except WrongDome as e:
            logging.error("%s: ALERT the address now answers as %s, stopped this poll", self.host, e)
            self.online = False
        except urllib.error.HTTPError as e:
            if e.code == 401:
                if not self.auth_failed:
                    logging.error("%s: ALERT API token rejected (set DOME_TOKEN to the dome's token)", self.host)
                self.auth_failed = True
                return
            raise

    def _poll(self, paused):
        try:
            t_sent, m_sent = time.time(), time.perf_counter()
            status = get_json(self.base, "/api/status")
            rtt = time.perf_counter() - m_sent
        except (urllib.error.URLError, OSError, ValueError) as e:
            if self.online:
                logging.warning("%s: offline (%s)", self.host, e)
            self.online = False
            return
        if not UID_RE.fullmatch(str(status.get("uid", ""))):
            logging.error("%s: ALERT invalid uid %r, not pulling", self.host, status.get("uid"))
            self.online = False
            return
        if self.expected_uid and status["uid"] != self.expected_uid:
            # The address now answers as another dome (DHCP reassigned it): never file its video here.
            if self.wrong_uid != status["uid"]:
                logging.error("%s: ALERT expected dome %s but %s answered, not pulling",
                              self.host, self.expected_uid, status["uid"])
            self.wrong_uid = status["uid"]
            self.online = False
            return
        self.wrong_uid = None
        if not self.online:
            logging.info("%s: online, uid %s, fw %s", self.host, status["uid"], status["fw"])
        self.online = True
        if self.uid != status["uid"]:
            self.uid = status["uid"]
            self.cleaned = False
            self.stored.clear()
        now = time.monotonic()
        self.stored = {n: v for n, v in self.stored.items() if now - v[2] < STORED_TTL}
        try:
            self.sync_time(status, t_sent, rtt)
        except Exception as e:
            logging.error("%s: clock sync failed: %s", self.host, e)
        if paused:
            # Authenticated keepalive: a dome running a fresh update counts it as server contact.
            get_json(self.base, "/api/time")
            return

        errors = self.errors
        # From the status before pulling: the first poll after an outage drains with backlog true.
        self.write_meta(None, self.has_backlog(status["queue"], errors))
        recent, backlog = None, True    # true unless the poll completes
        try:
            ram = self.pending(self.listing(f"where=ram&limit={LIST_LIMIT}"))
            for it in ram:
                stored = self.try_pull(it)
                if stored and os.path.dirname(stored) == self.raw_dir():
                    # The name it was stored under (bumped at a DST fall-back), never a file kept for review
                    recent = os.path.basename(stored)
            if len(ram) < 2:
                sd = self.list_sd("sd")
                for it in sd:
                    self.try_pull(it)
                # Pre-sync files the dome cannot name: whenever it reports some, and every few minutes
                # anyway (files recovered at boot or from boots whose anchor dropped out are not counted).
                if not sd and (status["queue"].get("sd_unsync") or time.monotonic() - self.unsync_checked > UNSYNC_EVERY):
                    self.unsync_checked = time.monotonic()
                    for it in self.list_sd("unsync"):
                        self.try_pull(it)
            status = get_json(self.base, "/api/status")
            self.auth_failed = False
            q = status["queue"]
            backlog = self.has_backlog(q, errors)
        finally:
            # Also when a listing failed: recent_file.txt names what this poll did store.
            self.write_meta(recent, backlog)
        if ram:
            logging.info("%s: pulled %d (total %d files, %.1f MB, errors %d), queue ram=%d sd=%d",
                         self.host, len(ram), self.pulled, self.bytes / 1e6, self.errors,
                         q["ram_count"], q["sd_count"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", action="append", required=True)
    ap.add_argument("--out", default="server_data")
    ap.add_argument("--tz", default="UTC0")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--log", default="")
    ap.add_argument("--pause-file", default="/var/log/pfi-server/uploads_paused",
                    help="marker written by cleanup_old_videos.py when the server disk is full")
    args = ap.parse_args()

    handlers = [logging.StreamHandler()]
    if args.log:
        handlers.append(logging.FileHandler(args.log))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)

    domes = [Dome(h, args.out, args.tz) for h in args.host]
    was_paused = False
    while True:
        paused = os.path.exists(args.pause_file)
        if paused != was_paused:
            logging.warning("server disk %s: pulling %s", "full" if paused else "recovered",
                            "paused" if paused else "resumed")
            was_paused = paused
        for d in domes:
            try:
                d.poll(paused)
            except Exception as e:
                logging.exception("%s: poll failed: %s", d.host, e)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
