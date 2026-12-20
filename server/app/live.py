"""Live view of a running upload, measured on the NAS itself (so it works even when the Pi has dropped off).

A background thread probes every PROBE_EVERY seconds:
  * the receiving rsync processes (rsync --server ... --log-file=<data>/rsynclogs/<id>.log; dry runs have no log file),
  * the temp file being written (rsync's ".<name>.XXXXXX" in the destination folder; /proc/<pid>/fd is unreadable on the NAS) -> the file in flight, its bytes so far and its mtime,
  * the rsync log (files that finished, with their sizes),
  * the partial dir (rsync --partial-dir: data of files cut off by a dropped connection, reused on the next attempt),
  * the upload plans pushed by the Pi (data/plans) for the planned size/kind of the file in flight.
From these it keeps, per connection: live rate (MB/s over the last RATE_WINDOW s), last time any data arrived, the
in-flight file, and "resume credit": bytes a retried file starts with from its partial (copied locally, not sent over
the network), so a resumed file does not show a fake speed spike.
When a connection's rsync process disappears the last numbers are kept (and saved to run/live-state.json), so the page
can keep showing what was transferred before the drop. Read-only except for that one state file. Python 3.8, stdlib only.
"""
import json, os, re, threading, time

LOGFILE_RE = re.compile(r"--log-file=(\S*/rsynclogs/([^/\s]+)\.log)")
TMP_RE = re.compile(r"^\.(.+)\.[A-Za-z0-9_]{6}$")
ITEM_RE = re.compile(r"\] (>f[^|]*)\|(\d+)\|(.*)$")
PROBE_EVERY = 1.0          # while a transfer is running
PROBE_IDLE = 4.0           # no receiving rsync: scanning /proc is the only cost, do it rarely
RATE_WINDOW = 10.0
STALL_AFTER = 20.0          # seconds without any new data while the rsync process is still alive -> "stalled"
KEEP_CONNS = 40
DEFAULT_PARTIAL = "/data/partial"
MB = 1024.0 * 1024.0


def receivers():
    """[(pid, conn_id, log_path, dest_root)] for receiving (non dry-run) rsync server processes."""
    out = []
    try: pids = os.listdir("/proc")
    except OSError: return out
    for pid in pids:
        if not pid.isdigit(): continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f: raw = f.read()
        except OSError: continue
        if b"--log-file=" not in raw: continue
        args = raw.decode("utf-8", "replace").split("\0")
        while args and args[-1] == "": args.pop()
        if not args or os.path.basename(args[0]) != "rsync" or "--server" not in args: continue
        m = None
        for a in args:
            m = LOGFILE_RE.match(a)
            if m: break
        if m: out.append((int(pid), m.group(2), m.group(1), args[-1]))
    return out


def find_temp(dest, kinds, last_name=None):
    """(name relative to dest, bytes so far, mtime) of the temp file the receiver is writing, else None.
    The NAS kernel hides /proc/<pid>/fd of rsync from us, so we look for rsync's ".<name>.XXXXXX" temp file in the folders
    of the planned files (plus the folder of the last finished file); a hard-killed receiver can leave an old one behind,
    so the newest wins."""
    root = os.path.realpath(dest)
    dirs = set(os.path.dirname(n) for n in list(kinds)[:5000])
    if last_name: dirs.add(os.path.dirname(last_name))
    best = None
    for d in sorted(dirs)[:60]:
        try: it = list(os.scandir(os.path.join(root, d) if d else root))
        except OSError: continue
        for e in it:
            if not e.name.startswith("."): continue
            mm = TMP_RE.match(e.name)
            if not mm: continue
            rel = (d + "/" if d else "") + mm.group(1)
            if kinds and rel not in kinds: continue
            try: st = e.stat(follow_symlinks=False)
            except OSError: continue
            if best is None or st.st_mtime > best[2]: best = (rel, st.st_size, st.st_mtime)
    return best


def log_items(path):
    """(data_bytes_done, files_done, mtime) from a per-connection rsync log; data = files that carried data."""
    done = n = 0; mt = None; last = None
    try:
        mt = os.stat(path).st_mtime
        with open(path, errors="replace") as f:
            for line in f:
                m = ITEM_RE.search(line)
                if not m: continue
                n += 1; last = m.group(3)
                fl = m.group(1)
                if "+" in fl or fl[2:4] != "..": done += int(m.group(2))
    except OSError: pass
    return done, n, mt, last


class Plans:
    """Newest upload plans (data/plans/*.json): name -> (size, kind); kinds N/U (need data) win over T (time only)."""
    def __init__(self, d):
        self.dir = d; self.cache = {}

    def kinds(self, now, keep=8, max_age=6 * 3600):
        out = {}
        try: names = sorted(n for n in os.listdir(self.dir) if n.endswith(".json"))[-keep:]
        except OSError: return out
        for n in names:
            d = self.cache.get(n)
            if d is None:
                try:
                    with open(os.path.join(self.dir, n)) as f: d = json.load(f)
                except (OSError, ValueError): continue
                self.cache[n] = d
            try:
                if now - int(d["received"]) > max_age: continue
                for name, size, kind in d["files"]:
                    if kind == "T" and out.get(name, (0, "T"))[1] in ("N", "U"): continue
                    out[name] = (int(size), kind)
            except (KeyError, TypeError, ValueError): continue
        if len(self.cache) > 50:
            for k in sorted(self.cache)[:-20]: self.cache.pop(k, None)
        return out


class LiveMon:
    def __init__(self, base, partial_dir=None):
        self.data = base
        self.plans = Plans(os.path.join(self.data, "plans"))
        self.partial_dir = partial_dir or os.environ.get("PARTIAL_DIR") or os.environ.get("TESLAUSB_PARTIAL") or DEFAULT_PARTIAL
        self.state_file = os.path.join(base, "run", "live-state.json")
        self.lock = threading.Lock()
        self.conns = {}; self.partials = {}; self.prev_partials = {}
        self.thread = None; self.saved_sig = None; self.last_save = 0
        self._load()

    # ---- persistence of the last known numbers (survives a restart of the web app)
    def _load(self):
        try:
            with open(self.state_file) as f: d = json.load(f)
            for cid, c in d.get("conns", {}).items():
                c["samples"] = []; c.setdefault("credit_done", 0); c.setdefault("cur_credit", 0)
                if not c.get("ended"): c["ended"] = c.get("saved_t") or c.get("last_progress") or time.time()
                c["rate"] = 0.0
                self.conns[cid] = c
        except (OSError, ValueError): pass

    def _save(self, now):
        try:
            keep = dict((k, dict((a, b) for a, b in c.items() if a != "samples")) for k, c in self.conns.items())
            sig = json.dumps(keep, sort_keys=True)
            if sig == self.saved_sig and now - self.last_save < 60: return
            for c in keep.values(): c["saved_t"] = now
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f: json.dump(dict(conns=keep), f)
            os.replace(tmp, self.state_file)
            self.saved_sig = sig; self.last_save = now
        except OSError: pass

    # ---- probing
    receiving = False

    def start(self):
        if self.thread: return
        def loop():
            while True:
                try: self.probe_once()
                except Exception: pass
                time.sleep(PROBE_EVERY if self.receiving else PROBE_IDLE)
        self.thread = threading.Thread(target=loop, daemon=True); self.thread.start()

    def _scan_partials(self):
        out = {}
        try:
            for n in os.listdir(self.partial_dir):
                try:
                    st = os.stat(os.path.join(self.partial_dir, n))
                    if os.path.isfile(os.path.join(self.partial_dir, n)): out[n] = (st.st_size, st.st_mtime)
                except OSError: pass
        except OSError: pass
        return out

    def probe_once(self):
        now = time.time()
        rec = receivers()
        self.receiving = bool(rec)
        parts = self._scan_partials()
        kinds = self.plans.kinds(now)
        with self.lock:
            seen = {}
            for pid, cid, logp, dest in rec:
                seen.setdefault(cid, (pid, None, logp, dest))
            for cid, (pid, tmp, logp, dest) in seen.items():
                c = self.conns.get(cid)
                if c is None or c.get("ended"):
                    c = dict(id=cid, first_seen=now, samples=[], credit_done=0, cur=None, cur_credit=0, last_progress=now,
                             last_key=None, rate=0.0, last_rate=0.0, ended=None, inflight=None, net=0)
                    self.conns[cid] = c
                c["pid"] = pid
                done_b, done_n, logm, last_name = log_items(logp)
                tmp = find_temp(dest, kinds, last_name)
                infl = None; infl_net = 0
                if tmp:
                    name, nbytes, mt = tmp
                    if c["cur"] != name:
                        c["credit_done"] += c["cur_credit"]; c["cur"] = name
                        c["cur_credit"] = self.prev_partials.get(os.path.basename(name), (0, 0))[0]
                    size, kind = kinds.get(name, (None, None))
                    infl = dict(name=name, bytes=nbytes, size=size, kind=kind, mtime=mt)
                    if kind != "T": infl_net = max(0, nbytes - c["cur_credit"])
                else:
                    c["credit_done"] += c["cur_credit"]; c["cur"] = None; c["cur_credit"] = 0
                net = max(0, done_b + infl_net - c["credit_done"])
                key = (done_n, infl["name"] if infl else None, infl["bytes"] if infl else None)
                if key != c["last_key"]:
                    c["last_key"] = key; c["last_progress"] = now
                c["net"] = net; c["inflight"] = infl; c["done_n"] = done_n; c["done_bytes"] = done_b
                c["samples"].append((now, net))
                c["samples"] = [s for s in c["samples"] if now - s[0] <= RATE_WINDOW + 4]
                t0, n0 = c["samples"][0]
                for s in c["samples"]:
                    if now - s[0] <= RATE_WINDOW: t0, n0 = s; break
                c["rate"] = max(0.0, (net - n0) / (now - t0) / MB) if now - t0 >= 2 else c["rate"]
                if net == n0 and now - t0 >= 2: c["rate"] = 0.0
                if c["rate"] > 0: c["last_rate"] = c["rate"]
            for cid, c in self.conns.items():
                if cid not in seen and not c.get("ended"):
                    c["ended"] = now; c["rate"] = 0.0
            self.prev_partials = self.partials
            self.partials = parts
            if len(self.conns) > KEEP_CONNS:
                for k in sorted(self.conns, key=lambda k: self.conns[k].get("first_seen", 0))[:-KEEP_CONNS]: self.conns.pop(k, None)
            self._save(now)

    # ---- reading
    def any_active(self):
        with self.lock: return any(not c.get("ended") for c in self.conns.values())

    def snapshot(self):
        now = time.time()
        with self.lock:
            conns = {}
            for cid, c in self.conns.items():
                active = not c.get("ended")
                conns[cid] = dict(id=cid, active=active, first_seen=c.get("first_seen"), ended=c.get("ended"),
                                  last_progress=c.get("last_progress"), rate=c.get("rate", 0.0) if active else 0.0,
                                  last_rate=c.get("last_rate", 0.0), net_bytes=c.get("net", 0), done_files=c.get("done_n", 0),
                                  inflight=dict(c["inflight"]) if c.get("inflight") else None,
                                  stalled=bool(active and now - (c.get("last_progress") or now) > STALL_AFTER))
            parts = [dict(name=n, bytes=v[0], mtime=v[1]) for n, v in sorted(self.partials.items())]
        return dict(t=now, conns=conns, partials=parts, partial_dir=self.partial_dir)
