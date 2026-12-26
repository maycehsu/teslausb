#!/usr/bin/env python3
"""teslausb-monitor web dashboard (read-only, Python 3.8+ stdlib only).

Runs unchanged on the NAS (reads the data files locally) or on the Mac mini
(reads them from the NAS over `ssh nas-host`).

  teslausb_web.py [--bind IP] [--port N] [--source auto|local|ssh] [--ssh-host nas-host]

Environment overrides: TESLAUSB_WEB_BIND, TESLAUSB_WEB_PORT, TESLAUSB_WEB_SOURCE, TESLAUSB_SSH_HOST,
                       TESLAUSB_MON (data directory, default /data/state)

Dashcam viewer: "/cam" (event list + synchronized multi-camera player), "/api/cam/events", "/api/cam/event?id=",
"/cam/file?p=<path relative to --cam-root>[&dl=1]" (mp4/png/json only, Range supported, no traversal),
"/api/cam/telemetry?p=<clip path>" (per-frame speed/steering/pedals/gear/blinkers/Autopilot/GPS from the SEI data in the MP4, cached in <TESLAUSB_MON>/data/telemetry),
"/api/cam/export?id=" + POST "/api/cam/export" (optional 2x2 grid MP4 written to <TESLAUSB_MON>/export).
Pages: "/" (single page, mobile first, inline CSS/JS, no CDN), "/fragment/live" (HTML of the status/sessions
sections, polled every 10 s by the page), "/api/summary", "/api/chime", "/chime/audio?name=", "/chime/active.wav"
(HTTP Range supported), "/healthz".

Volume (reworked 2026-12-11): each chime card has a volume selector (-6..+6 dB, 0 = original, or normalize to max).
POST /api/chime/volume/preview {name, gain | normalize:true} writes a temp preview under <TESLAUSB_MON>/chime/volprev,
served by GET /chime/preview.wav?id=. POST /api/chime/apply accepts optional "gain" / "normalize" and writes the
processed WAV to <TESLAUSB_MON>/chime/active.wav (what the Pi fetches). Nothing is written to the lock-chime folder.

Read-only EXCEPT one narrowly scoped endpoint: POST /api/chime/apply (JSON {"name": "<file in the lock-chime
folder>", "convert": bool}). It only records the selection (validated against the folder listing) in
<TESLAUSB_MON>/chime/ and, when asked, makes an ffmpeg-converted copy there. See chime.py.
"""
import ipaddress
import gzip
import argparse, calendar, html, json, os, queue, re, socket, subprocess, sys, threading, time, urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import config as CFG
import teslausb_report as R
import chime as CH
import wifi as WF
import cam as CAM
import camview as CV
import camexport as CX
import manage as MG
import telemetry as TM
import live as LV
import control as CTRL
import api_v1 as API1
import ui_shell as UI
import recent_upload as RU
import conn_sessions as CS
import wifi_summary as WS

NAS_BASE = CFG.state_dir()
PI = CFG.pi_ip()
CACHE_TTL = 15
LIVE = None                # live.LiveMon (NAS-side live measurement of a running upload), set by main()
APPLY_LOCK = threading.Lock()


class Source:
    """Fetches events.tsv + per-connection rsync logs, locally or over ssh."""
    def __init__(self, mode, ssh_host, base):
        self.ssh_host, self.base = ssh_host, base
        if mode == "auto":
            mode = "local"
        self.mode = mode
        self.lock = threading.Lock()
        self.cache = None; self.cache_t = 0

    def _ssh(self, remote_cmd, timeout=25):
        return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self.ssh_host, remote_cmd],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)

    def fetch(self):
        with self.lock:
            ttl = 2 if (LIVE is not None and LIVE.any_active()) else CACHE_TTL      # near real time while an upload runs
            if self.cache and time.time() - self.cache_t < ttl:
                return self.cache
            data = self._fetch_local() if self.mode == "local" else self._fetch_ssh()
            self.cache, self.cache_t = data, time.time()
            return data

    def _fetch_local(self):
        d = self.base
        ev = ""
        try:
            with open(os.path.join(d, "events.tsv"), errors="replace") as f: ev = f.read()
        except OSError: pass
        logs = {}
        ld = os.path.join(d, "rsynclogs")
        try:
            for n in os.listdir(ld):
                if n.endswith(".log"):
                    with open(os.path.join(ld, n), errors="replace") as f: logs[n[:-4]] = f.read()
        except OSError: pass
        wifi = ""
        try:
            with open(os.path.join(d, "wifi.tsv"), errors="replace") as f: wifi = f.read()
        except OSError: pass
        plans = {}                      # upload plans (manifests) pushed by the Pi: data/plans/<id>.json (newest 500)
        pdir = os.path.join(d, "plans")
        try:
            for n in sorted(x for x in os.listdir(pdir) if x.endswith(".json"))[-500:]:
                try:
                    with open(os.path.join(pdir, n), errors="replace") as f: plans[n[:-5]] = f.read()
                except OSError: pass
        except OSError: pass
        return dict(events=ev, logs=logs, wifi=wifi, plans=plans, ts_status=self._tailscale_local(), error=None, origin="local files on this host",
                    active=active_rsync_logs(), partial=(0 if LIVE is not None else partial_bytes(CAM.CAM_ROOT)),
                    log_mtimes=log_mtimes(ld), partial_mtime=(None if LIVE is not None else partial_mtime(CAM.CAM_ROOT)))

    def _fetch_ssh(self):
        # one ssh round trip: events, rsync logs, tailscale status
        cmd = ("cat %s/data/events.tsv 2>/dev/null; echo '@@@WIFI'; cat %s/data/wifi.tsv 2>/dev/null; echo '@@@LOGS'; "
               "for f in %s/data/rsynclogs/*.log; do [ -f \"$f\" ] && { echo \"@@@FILE $(basename \"$f\")\"; cat \"$f\"; }; done; "
               "echo '@@@PLANS'; for f in $(ls %s/data/plans/*.json 2>/dev/null | tail -n 300); do echo \"@@@FILE $(basename \"$f\")\"; cat \"$f\"; echo; done; "
               "echo '@@@TS'; /var/packages/Tailscale/target/bin/tailscale status --json 2>/dev/null") % (NAS_BASE, NAS_BASE, NAS_BASE, NAS_BASE)
        try:
            p = self._ssh(cmd)
            if p.returncode != 0:
                return dict(events="", logs={}, wifi="", ts_status=None, origin="ssh " + self.ssh_host,
                            error="ssh %s failed (rc=%d): %s" % (self.ssh_host, p.returncode, p.stderr.decode(errors="replace").strip()[:200]))
            out = p.stdout.decode(errors="replace")
        except Exception as e:
            return dict(events="", logs={}, wifi="", ts_status=None, origin="ssh " + self.ssh_host, error="ssh error: %s" % e)
        ev, _, rest = out.partition("@@@WIFI\n")
        wifi, _, rest = rest.partition("@@@LOGS\n")
        logs_part, _, ts_part = rest.partition("@@@TS\n")
        logs_part, _, plans_part = logs_part.partition("@@@PLANS\n")
        plans = {}
        for chunk in plans_part.split("@@@FILE ")[1:]:
            name, _, body = chunk.partition("\n")
            if name.endswith(".json"): plans[name[:-5]] = body
        logs = {}
        for chunk in logs_part.split("@@@FILE ")[1:]:
            name, _, body = chunk.partition("\n")
            if name.endswith(".log"): logs[name[:-4]] = body
        tsj = None
        try: tsj = json.loads(ts_part) if ts_part.strip() else None
        except ValueError: tsj = None
        return dict(events=ev, logs=logs, wifi=wifi, plans=plans, ts_status=tsj, error=None, origin="ssh " + self.ssh_host, active=None, partial=0)

    def _tailscale_local(self):
        for exe in ("/var/packages/Tailscale/target/bin/tailscale", "/usr/local/bin/tailscale",
                    "/Applications/Tailscale.app/Contents/MacOS/Tailscale", "tailscale"):
            try:
                p = subprocess.run([exe, "status", "--json"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
                if p.returncode == 0 and p.stdout.strip():
                    return json.loads(p.stdout.decode(errors="replace"))
            except Exception:
                continue
        return None


def pi_online(tsj):
    if not tsj: return None
    peers = list((tsj.get("Peer") or {}).values())
    if (tsj.get("Self") or {}).get("HostName") == "teslausb": return True
    for p in peers:
        if (PI and PI in (p.get("TailscaleIPs") or [])) or p.get("HostName") == "teslausb":
            return bool(p.get("Online"))
    return None


def pi_last_seen(tsj):
    """Epoch of the Pi's Tailscale LastSeen (None when unknown / currently connected)."""
    if not tsj: return None
    for p in list((tsj.get("Peer") or {}).values()):
        if (PI and PI in (p.get("TailscaleIPs") or [])) or p.get("HostName") == "teslausb":
            m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", p.get("LastSeen") or "")
            if m and int(m.group(1)) > 2000:
                return calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0))
    return None


LOGFILE_RE = re.compile(r"--log-file=(\S*/rsynclogs/([^/\s]+)\.log)")


def active_rsync_logs():
    """Ids (log basename without .log) of rsync --server processes running on this host right now."""
    ids = set()
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit(): continue
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f: cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if "rsync" not in cmd: continue
            m = LOGFILE_RE.search(cmd)
            if m: ids.add(m.group(2))
    except OSError:
        return None
    return ids


STALL_AFTER = 120        # seconds without progress (and Pi offline) before a live rsync counts as stalled


def log_mtimes(ld):
    out = {}
    try:
        for n in os.listdir(ld):
            if n.endswith(".log"):
                try: out[n[:-4]] = os.stat(os.path.join(ld, n)).st_mtime
                except OSError: pass
    except OSError:
        pass
    return out


def partial_mtime(root):
    """Newest mtime of rsync temporary files under root (None if there are none)."""
    latest = None
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d != "@eaDir"]
        for n in fns:
            if n.startswith(".") and not n.startswith(".."):
                try: m = os.stat(os.path.join(dp, n)).st_mtime
                except OSError: continue
                if latest is None or m > latest: latest = m
    return latest


def partial_bytes(root):
    """Bytes of rsync temporary files (.<name>.XXXXXX) under root: data received for files still being transferred."""
    total = 0
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d != "@eaDir"]
        for n in fns:
            if n.startswith(".") and not n.startswith(".."):
                try: total += os.stat(os.path.join(dp, n)).st_size
                except OSError: pass
    return total


def is_docker_gateway(src):
    """True for a Docker bridge gateway address (172.16.0.0/12), which is what sshd in a bridge-mode container sees."""
    try:
        ip = ipaddress.ip_address(src)
    except ValueError:
        return False
    return ip.version == 4 and ip in ipaddress.ip_network("172.16.0.0/12")


def build(src_obj, days, ctrl=None):
    raw = src_obj.fetch()
    ls = None
    if LIVE is not None:
        if LIVE.thread is None: LIVE.probe_once()          # no background thread (tests / one-shot use)
        ls = LIVE.snapshot()
    lvmap = None
    if ls is not None:
        lvmap = {}
        for cid, L in ls["conns"].items():
            if L["active"]:
                i = L.get("inflight")
                lvmap[cid] = dict(inflight_bytes=(i["bytes"] if i and i.get("kind") != "T" else 0), last_progress=L["last_progress"])
    conns = parse_events(raw["events"], raw["logs"], raw.get("active"), raw.get("partial", 0),
                         raw.get("log_mtimes"), raw.get("partial_mtime"), pi_online(raw["ts_status"]), live=lvmap)
    # Source filter: only when PI_TAILSCALE_IP is set (legacy host install, where the NAS sshd sees the
    # Pi's real address). When unset (Option B container default) count every source: the container's sshd
    # only accepts the Pi's key, and in Docker bridge mode sshd sees the Docker gateway (e.g. 172.19.0.1)
    # instead of the Pi's Tailscale IP, so an exact match would drop every upload and mark.
    if PI and PI != "all":
        conns = [c for c in conns if c["src"] == PI or is_docker_gateway(c["src"])]
    ss = R.sessions(conns, 10 * 60)
    attach_plans(ss, parse_plans(raw.get("plans")))
    for s in ss:
        if s["status"] != "running" and any(c.get("stalled") for c in s["conns"]):
            s["status"] = "stalled"
            lp = max(c.get("last_progress", c["end"]) for c in s["conns"] if c.get("stalled"))
            s["last_progress"] = lp
    daily = OrderedDict()
    today = time.localtime()
    start_day = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1)) - (days - 1) * 86400
    for i in range(days):
        d = time.strftime("%Y-%m-%d", time.localtime(start_day + i * 86400 + 3600))
        daily[d] = [0, 0, 0, 0, 0.0, 0.0]   # sessions, connected, files, bytes, speed_bytes, speed_ms
    for s in ss:
        d = time.strftime("%Y-%m-%d", time.localtime(s["start"]))
        if d in daily:
            t = daily[d]; t[0] += 1; t[1] += s["dur"]; t[2] += s["files"]; t[3] += s["bytes"]; t[4] += s["sb"]; t[5] += s["sms"]
    marks = {"connect": None, "disconnect": None}
    for c in conns:
        if c["kind"].startswith("mark:"):
            k = c["kind"][5:]
            if k in marks: marks[k] = c["start"]
    live = live_view(ss, ls, raw.get("log_mtimes"), time.time())
    ts_on = pi_online(raw["ts_status"])
    ts_last = pi_last_seen(raw["ts_status"])
    ts_meta = None
    if ctrl is not None:
        ds = ctrl.get_daemon_status()
        if ds.get("tailscale_state") or ds.get("tailscale_hostname") or ds.get("tailscale_derp"):
            ts_meta = dict(
                hostname=ds.get("tailscale_hostname"),
                state=ds.get("tailscale_state"),
                derp=ds.get("tailscale_derp"),
                online=ds.get("tailscale_online"),
            )
        if ts_on is None:
            if ds.get("connected"):
                ts_on = True if ds.get("tailscale_online") is None else bool(ds.get("tailscale_online"))
                ts_last = ds.get("last_seen") or ts_last
            elif ds.get("last_seen") is not None:
                ts_on = False
                ts_last = ds.get("last_seen")
    return dict(live=live, sessions=ss, daily=daily, marks=marks, online=ts_on, last_seen=ts_last, ts_meta=ts_meta,
                error=raw["error"], origin=raw["origin"], generated=int(time.time()), wifi=WF.parse(raw.get("wifi", "")),
                # every upload plan the Pi pushed (incl. explicit empty plans = "0 pending files")
                plans_all=parse_plans(raw.get("plans")))


def parse_events(text, logs, active=None, partial=0, log_mtimes=None, partial_mtime=None, pi_online=None, live=None):
    """Same logic as R.load(), but from strings (so it also works with data fetched over ssh)."""
    conns = OrderedDict()
    for line in text.splitlines():
        p = line.rstrip("\n").split("\t")
        if len(p) < 2: continue
        if p[0] == "S" and len(p) >= 6:
            conns[p[1]] = dict(id=p[1], start=int(p[2]), src=p[3], kind=p[4], cmd=p[5],
                               end=None, rc=None, bytes=0, files=0, partial=0)
        elif p[0] == "E" and p[1] in conns and len(p) >= 6:
            c = conns[p[1]]
            c["end"] = int(p[2]); c["rc"] = int(p[3]); c["bytes"] = int(p[4]); c["files"] = int(p[5])
            c["partial"] = int(p[6]) if len(p) > 6 else 0
            if len(p) > 8 and p[8].strip():
                try: c["elapsed_ms"] = int(p[8])
                except ValueError: pass
    now = time.time()
    for c in conns.values():
        if c["end"] is None:
            lg = logs.get(c["id"])
            # Still open: running if its rsync process is alive (uploads over a slow link can take far longer
            # than 10 min); without process info fall back to the 10 min rule.
            if active is not None and c["kind"] == "rsync":
                alive = c["id"] in active
            else:
                alive = now - c["start"] < 600
            if alive:
                c["end"] = int(now); c["rc"] = "run"
                if c["kind"] == "rsync":
                    # live progress: completed files from the per-connection rsync log + bytes of the temp file in flight
                    # completed files only (the log line is written after a file's data has been fully received);
                    # files that only had their time stamp updated ("..t") carry no data and are counted apart
                    items = parse_items(lg or "")
                    c["items"] = items
                    c["files"] = sum(1 for i in items if i[2])
                    c["retimed"] = sum(1 for i in items if not i[2])
                    lv = (live or {}).get(c["id"])
                    # bytes of the file in flight: measured on the NAS (receiver's open temp file); fallback = temp files scan
                    c["bytes"] = sum(i[1] for i in items if i[2]) + (lv["inflight_bytes"] if lv else (partial or 0))
                    c["live"] = True
                    # last progress = newest of the rsync log mtime and the in-flight temp file mtime
                    lp = [t for t in ((log_mtimes or {}).get(c["id"]), partial_mtime, lv["last_progress"] if lv else None) if t]
                    last_prog = max(lp) if lp else c["start"]
                    last_prog = min(max(last_prog, c["start"]), now)
                    c["last_progress"] = last_prog
                    # actively transferring only if the Pi is online on Tailscale, or progress moved recently
                    if (pi_online is not True and now - last_prog > STALL_AFTER) or (lv is not None and now - last_prog > LV.STALL_AFTER):
                        c["rc"] = "stalled"; c["end"] = int(last_prog); c["stalled"] = True
            else:
                c["end"] = c["start"]; c["rc"] = "lost"
    for c in conns.values():
        # finished rsync connections: recount from the rsync log. The E line of events.tsv counts every itemized file,
        # including already-uploaded files re-sent with only a new time stamp (">f..t"), and for an interrupted
        # connection (no rsync summary) its byte figure is the sum of ALL those file sizes. Keep the real transfers only.
        if c["kind"] == "rsync" and not c.get("live") and c["end"] is not None and c["rc"] != "lost" and logs.get(c["id"]):
            items = parse_items(logs[c["id"]])
            c["items"] = items
            c["files"] = sum(1 for i in items if i[2])
            c["retimed"] = sum(1 for i in items if not i[2])
            if c.get("partial"):
                c["bytes"] = sum(i[1] for i in items if i[2])
    for c in conns.values():
        c["xfer_ms"] = None; c["rate_bps"] = None
        if c["kind"] == "rsync" and c["bytes"] > 0:
            rate, first, lastf = log_info_text(logs.get(c["id"], ""))
            if c.get("live"):
                # stalled: freeze at the last progress so the average does not decay while nothing arrives
                el = (c["last_progress"] if c.get("stalled") else c["end"]) - c["start"]
                if el > 0: c["xfer_ms"] = el * 1000
                continue
            if rate: c["rate_bps"] = rate
            if "elapsed_ms" in c:
                ms = c["elapsed_ms"]
                if first is not None:
                    trimmed = c["start"] * 1000 + ms - first * 1000
                    if 0 < trimmed < ms: ms = trimmed
                c["xfer_ms"] = ms
            else:
                sec = c["end"] - c["start"]
                if first is not None and lastf is not None and lastf - first > sec: sec = lastf - first
                c["xfer_ms"] = sec * 1000
    return sorted(conns.values(), key=lambda c: c["start"])


ITEM_DONE_RE = re.compile(r"\] >f[^|]*\|(\d+)\|")
ITEM_RE = re.compile(r"\] (>f[^|]*)\|(\d+)\|(.*)$")


def parse_items(text):
    """Files the NAS-side rsync finished receiving, from a per-connection rsync log: [(name, size, carried_data)].
    rsync writes an itemize line only after the whole file arrived, so a file cut off by a dropped connection never
    appears. carried_data is False for ">f..t......" (same size already on the NAS, only the time stamp differed:
    the content is compared, not re-sent)."""
    out = []
    for line in (text or "").splitlines():
        m = ITEM_RE.search(line)
        if not m: continue
        fl = m.group(1)
        data = "+" in fl or fl[2:4] != ".."
        out.append((m.group(3), int(m.group(2)), data))
    return out


def parse_plans(raw):
    """Upload plans pushed by the Pi (NAS: data/plans/<id>.json) -> [dict(id, received, created, files=[(name, size, kind)])] oldest first."""
    out = []
    for pid, txt in (raw or {}).items():
        try:
            d = json.loads(txt)
            files = [(str(e[0]), int(e[1]), str(e[2])) for e in d["files"]]
            out.append(dict(id=pid, received=int(d["received"]), created=int(d.get("created") or d["received"]), files=files))
        except (ValueError, KeyError, TypeError, IndexError):
            continue
    out.sort(key=lambda p: p["received"])
    return out


CLIP_RE = re.compile(r"^(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)-.+\.mp4$", re.IGNORECASE)
EVENT_KINDS = ("SavedClips", "SentryClips", "TrackClips")


def clip_key(name):
    """One Tesla clip segment = the per-camera mp4 files sharing a timestamp prefix YYYY-MM-DD_HH-MM-SS inside one folder.
    Returns (folder, prefix) or None for files that are not clip videos (event.json, thumb.png, event.mp4, ...)."""
    folder, _, base = name.replace("\\", "/").rpartition("/")
    m = CLIP_RE.match(base)
    return (folder, m.group(1)) if m else None


def event_key(name):
    """Event folder (SavedClips/<ts>, SentryClips/<ts>, ...) or a picked RecentClips/RecentPick_<...> folder;
    None for loose RecentClips files and other folders."""
    parts = name.replace("\\", "/").split("/")
    if len(parts) >= 3 and parts[-3] in EVENT_KINDS:
        return "/".join(parts[-3:-1])
    if len(parts) >= 3 and parts[-3] == "RecentClips" and parts[-2].startswith("RecentPick_"):
        return "/".join(parts[-3:-1])
    return None


def clip_stats(planned, done):
    """Clip / event counts for a plan. A clip (event) counts as done only when every planned file of it is done."""
    clips, events = {}, {}
    for n in planned:
        ck = clip_key(n)
        if ck is not None: clips.setdefault(ck, []).append(n)
        ek = event_key(n)
        if ek is not None: events.setdefault(ek, []).append(n)
    dc = sum(1 for ms in clips.values() if all(x in done for x in ms))
    de = sum(1 for ms in events.values() if all(x in done for x in ms))
    # loose clips: clip segments outside event folders (RecentClips, loose files directly in SavedClips/SentryClips, ...)
    loose = dict((k, ms) for k, ms in clips.items() if event_key(k[0] + "/x") is None and event_key(ms[0]) is None)
    dl = sum(1 for ms in loose.values() if all(x in done for x in ms))
    return dict(clips=len(clips), done_clips=dc, events=len(events), done_events=de, loose=len(loose), done_loose=dl)


def attach_plans(ss, plans):
    """Per session: files/bytes the Pi planned to upload (kinds N/U, from the dry run before each rsync) versus files
    rsync fully completed. s["plan"] is None when the session has no plan (older sessions)."""
    for s in ss:
        s["_planned"] = {}; s["_retime"] = {}
        s["retimed"] = sum(c.get("retimed", 0) for c in s["conns"])
        # A plan is pushed right before its rsync starts, so it belongs to the session only if that session still has an
        # upload rsync starting at/after it. Plans that arrive after the session's last upload (e.g. a manual dry run while
        # the Pi idles, grouped into the session by the 10 min gap) are not attached to it.
        rs = [c["start"] for c in s["conns"] if c["kind"] == "rsync"]
        last_rs = max(rs) if rs else None
        ps = [p for p in plans if rs and s["start"] - 5 <= p["received"] <= last_rs + 5]
        if not ps:
            s["plan"] = None; continue
        planned, retime = {}, {}
        for p in ps:
            for name, size, kind in p["files"]:
                if kind in ("N", "U"): planned[name] = size
                else: retime[name] = size
        for name in planned: retime.pop(name, None)
        done = set()
        for c in s["conns"]:
            for name, size, data in c.get("items", ()): done.add(name)
        pf, pb = len(planned), sum(planned.values())
        df = sum(1 for n in planned if n in done)
        db = sum(sz for n, sz in planned.items() if n in done)
        s["_planned"] = planned; s["_retime"] = retime
        cs = clip_stats(planned, done)
        s["plan"] = dict(files=pf, bytes=pb, done_files=df, done_bytes=db,
                         clips=cs["clips"], done_clips=cs["done_clips"], events=cs["events"], done_events=cs["done_events"],
                         loose=cs["loose"], done_loose=cs["done_loose"],
                         pct_files=100.0 if pf == 0 else 100.0 * df / pf,
                         pct_bytes=100.0 if pb == 0 else 100.0 * db / pb,
                         retimed=len(retime), retimed_bytes=sum(retime.values()), plans=len(ps), planned_at=ps[0]["received"])


def log_info_text(text):
    from datetime import datetime
    rate = first = lastf = None
    for line in text.splitlines():
        m = R.LOG_TS.match(line); t = None
        if m:
            try: t = datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S").timestamp()
            except ValueError: t = None
        if t is not None and first is None: first = t
        if t is not None and R.ITEM_FILE.search(line): lastf = t
        if "bytes/sec" in line or "B/s" in line:
            r = R.RATE_RE.search(line)
            if r:
                v = float(r.group(1).replace(",", ""))
                rate = v * {"": 1, "k": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}[r.group(2)]
    return rate, first, lastf


# ---------------------------------------------------------------- rendering
def esc(x): return html.escape(str(x))
def fmt_ts(t): return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "尚無紀錄"
def fmt_short(t): return time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "-"

def ago(t, now=None):
    if not t: return "尚無紀錄"
    d = int((now or time.time()) - t)
    if d < 0: d = 0
    if d < 10: return "剛剛"
    if d < 60: return "%d 秒前" % d
    if d < 3600: return "%d 分鐘前" % (d // 60)
    if d < 86400: return "%d 小時前" % (d // 3600)
    return "%d 天前" % (d // 86400)

def hd_zh(sec):
    sec = int(sec); h, r = divmod(sec, 3600); m, s = divmod(r, 60)
    if h: return "%d 小時 %02d 分" % (h, m)
    if m: return "%d 分 %02d 秒" % (m, s)
    return "%d 秒" % s

def speed_txt(v): return "-" if v is None else "%.2f MB/s" % v

STATUS_ZH = {"ok": ("完成", "ok"), "running": ("傳輸中", "run"), "lost-end": ("中斷（無結束紀錄）", "bad"), "interrupted": ("中途中斷", "bad"),
            "stalled": ("已中斷（等待重連）", "warn")}
def status_chip(s):
    if s in STATUS_ZH:
        t, c = STATUS_ZH[s]
    else:
        t, c = ("錯誤 (%s)" % s[6:-1] if s.startswith("error(") else s), "bad"
    return "<span class='chip %s'>%s</span>" % (c, esc(t))


def chart_svg(daily):
    days = list(daily.items())
    W, H, L, Bm, T = 760, 260, 60, 40, 16
    pw, ph = W - L - 70, H - Bm - T
    maxb = max([t[3] for _, t in days] + [1])
    speeds = [R.avg_speed(t[4], t[5]) for _, t in days]
    maxs = max([s for s in speeds if s] + [1])
    n = len(days); slot = pw / max(n, 1); bw = slot * 0.55
    out = ['<svg viewBox="0 0 %d %d" width="100%%" role="img" aria-label="每日上傳量與平均速度" class="chart">' % (W, H)]
    for i in range(5):
        y = T + ph - ph * i / 4
        out.append('<line class="gl" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/>' % (L, y, L + pw, y))
        out.append('<text class="ax" x="%d" y="%.1f" font-size="11" text-anchor="end">%s</text>' % (L - 6, y + 4, esc(R.hb(maxb * i / 4))))
        out.append('<text class="ax2" x="%d" y="%.1f" font-size="11">%.1f</text>' % (L + pw + 6, y + 4, maxs * i / 4))
    pts = []
    for i, (d, t) in enumerate(days):
        x = L + slot * i + (slot - bw) / 2
        h = ph * t[3] / maxb
        out.append('<rect class="bar" x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="2"><title>%s: %s</title></rect>' % (x, T + ph - h, bw, h, d, esc(R.hb(t[3]))))
        if n <= 16 or i % 2 == 0:
            out.append('<text class="ax" x="%.1f" y="%d" font-size="10" text-anchor="middle">%s</text>' % (x + bw / 2, H - Bm + 16, d[5:]))
        s = speeds[i]
        if s is not None:
            pts.append((L + slot * i + slot / 2, T + ph - ph * s / maxs, d, s))
    if len(pts) > 1:
        out.append('<polyline class="ln" fill="none" stroke-width="2" points="%s"/>' % " ".join("%.1f,%.1f" % (p[0], p[1]) for p in pts))
    for x, y, d, s in pts:
        out.append('<circle class="dt" cx="%.1f" cy="%.1f" r="3.5"><title>%s: %.2f MB/s</title></circle>' % (x, y, d, s))
    out.append('<rect class="bar" x="%d" y="%d" width="12" height="12"/><text class="ax" x="%d" y="%d" font-size="11">上傳量（左軸）</text>' % (L, H - 14, L + 16, H - 4))
    out.append('<line class="ln" x1="%d" y1="%d" x2="%d" y2="%d" stroke-width="2"/><text class="ax" x="%d" y="%d" font-size="11">平均速度 MB/s（右軸）</text>' % (L + 170, H - 8, L + 190, H - 8, L + 195, H - 4))
    out.append("</svg>")
    return "".join(out)


CSS = """
:root{color-scheme:dark light;--bg:#0b0f14;--panel:#141a22;--panel2:#1b2430;--line:#263142;--txt:#e8eef6;--mut:#8d9db3;--accent:#4ea1ff;--accent2:#2f6fe0;--ok:#3ddc97;--bad:#ff6b6b;--warn:#f5a524}
@media (prefers-color-scheme:never){:root{--bg:#f2f5f9;--panel:#fff;--panel2:#eef2f7;--line:#dbe2ea;--txt:#15202c;--mut:#5b6a7c;--accent:#1d6fdc;--accent2:#1858b5;--ok:#12804f;--bad:#c62f2f;--warn:#a85f00}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang TC","Noto Sans TC","Microsoft JhengHei","Segoe UI",Helvetica,Arial,sans-serif;padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left)}
main{max-width:1040px;margin:0 auto;padding:16px 14px 48px}
header.top{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:4px 0 14px}
header.top h1{font-size:20px;margin:0;letter-spacing:.2px}
header.top .sub{color:var(--mut);font-size:12px}
.pulse{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--ok);margin-right:6px;vertical-align:middle}
.pulse.stale{background:var(--bad)}
h2{font-size:16px;margin:26px 0 10px;display:flex;align-items:center;gap:8px}
h2 small{color:var(--mut);font-weight:400;font-size:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px 16px}
.grid{display:grid;gap:12px}
.g2{grid-template-columns:repeat(2,minmax(0,1fr))}
.g4{grid-template-columns:repeat(2,minmax(0,1fr))}
@media (min-width:720px){.g4{grid-template-columns:repeat(4,minmax(0,1fr))}.hero{grid-template-columns:1.1fr 1.6fr!important}}
.k{font-size:12px;color:var(--mut)}.v{font-size:19px;font-weight:600;margin-top:2px;word-break:break-word}.v small{font-size:12px;font-weight:400;color:var(--mut)}
.hero{display:grid;grid-template-columns:1fr;gap:12px}
.badge{display:inline-flex;align-items:center;gap:8px;padding:6px 14px;border-radius:999px;font-weight:600;font-size:15px;border:1px solid var(--line);background:var(--panel2)}
.badge i{width:10px;height:10px;border-radius:50%;background:var(--mut);display:inline-block}
.badge.on{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 45%,transparent)}.badge.on i{background:var(--ok);box-shadow:0 0 0 4px color-mix(in srgb,var(--ok) 25%,transparent)}
.badge.off{color:var(--bad)}.badge.off i{background:var(--bad)}
.chip{display:inline-block;padding:1px 9px;border-radius:999px;font-size:12px;border:1px solid var(--line);background:var(--panel2);white-space:nowrap}
.chip.ok{color:var(--ok)}.chip.bad{color:var(--bad)}.chip.run{color:var(--accent)}.chip.warn{color:var(--warn)}
.wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th,td{padding:9px 10px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line)}
th{color:var(--mut);font-weight:500;font-size:12px}
td.l,th.l{text-align:left}tr:last-child td{border-bottom:0}table.sess th,table.sess td{padding:8px 7px;white-space:normal}table.sess td .muted{margin-top:1px}
.muted{color:var(--mut);font-size:12px}
.pbar{height:6px;border-radius:4px;background:var(--panel2);overflow:hidden;margin:4px 0;min-width:110px}.pbar i{display:block;height:100%;background:var(--accent)}.pbar.ok i{background:var(--ok)}.pbar.bad i{background:var(--bad)}
.err{background:color-mix(in srgb,var(--bad) 14%,var(--panel));border:1px solid color-mix(in srgb,var(--bad) 50%,transparent);padding:10px 14px;border-radius:12px;margin-bottom:12px}
/* collapsible 統計 section (collapsed by default) */
.fold{margin:26px 0 0}
.fold>summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:8px;min-height:44px;padding:8px 14px;font-size:16px;font-weight:600;background:var(--panel);border:1px solid var(--line);border-radius:16px;-webkit-tap-highlight-color:transparent;touch-action:manipulation;user-select:none;-webkit-user-select:none}
.fold>summary::-webkit-details-marker{display:none}
.fold>summary::marker{content:""}
.fold>summary:before{content:"▸";display:inline-block;color:var(--mut);transition:transform .2s ease;flex:none}
.fold[open]>summary:before{transform:rotate(90deg)}
.fold>summary small{color:var(--mut);font-weight:400;font-size:12px}
.fold>summary .fold-state{margin-left:auto;color:var(--accent);font-weight:500;font-size:12px;white-space:nowrap}
.fold .fold-state .opened{display:none}.fold[open] .fold-state .opened{display:inline}.fold[open] .fold-state .closed{display:none}
.fold[open]>summary{border-radius:16px 16px 0 0;border-bottom-color:transparent}
.fold>summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.fold-body{display:grid;grid-template-rows:0fr}
.fold[open]>.fold-body{grid-template-rows:1fr;transition:grid-template-rows .25s ease}
.fold-inner{overflow:hidden;min-height:0}
.fold[open]>.fold-body>.fold-inner{padding-top:10px}
@media (prefers-reduced-motion:reduce){.fold[open]>.fold-body,.fold>summary:before{transition:none}}
details.panel>summary{cursor:pointer;font-weight:600;list-style:none}details.panel>summary::-webkit-details-marker{display:none}
details.panel>summary:before{content:"▸";display:inline-block;margin-right:8px;color:var(--mut);transition:transform .15s}details[open].panel>summary:before{transform:rotate(90deg)}
.chart .wl{stroke:var(--accent);fill:none;stroke-width:2}.chart .wd{fill:var(--accent)}.chart .wx{fill:var(--bad)}.chart .wb{fill:var(--bad);opacity:.13}.chart .wg{fill:var(--mut);opacity:.12}
.chart{max-width:900px;margin-top:10px}.chart .gl{stroke:var(--line)}.chart .ax{fill:var(--mut)}.chart .ax2{fill:var(--warn)}.chart .bar{fill:var(--accent)}.chart .ln{stroke:var(--warn)}.chart .dt{fill:var(--warn)}
/* chime gallery */
.applied{display:flex;gap:14px;align-items:center}
.applied .meta{min-width:0;flex:1}
.applied .name{font-size:17px;font-weight:600;word-break:break-all}
.toolbar{display:flex;gap:10px;align-items:center;margin:12px 0}
.toolbar input{flex:1;min-width:0;padding:10px 14px;border-radius:12px;border:1px solid var(--line);background:var(--panel);color:var(--txt);font-size:16px;outline:none}
.toolbar input:focus{border-color:var(--accent)}
.gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:12px}
.chime{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px 14px 12px;overflow:hidden;display:flex;flex-direction:column;gap:10px}
.chime:before{content:"";position:absolute;left:0;top:0;right:0;height:3px;background:hsl(var(--h,210) 70% 55%)}
.chime.active{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset}
.chime .row{display:flex;gap:12px;align-items:center}
.pbtn{flex:none;width:58px;height:58px;border-radius:50%;border:0;background:hsl(var(--h,210) 70% 50%);color:#fff;font-size:22px;display:flex;align-items:center;justify-content:center;cursor:pointer;padding:0;touch-action:manipulation}
.pbtn:active{transform:scale(.95)}
.pbtn .ic-stop{display:none}.playing .pbtn .ic-play{display:none}.playing .pbtn .ic-stop{display:inline}
.playing .pbtn{background:var(--accent2)}
.chime .info{min-width:0;flex:1}
.chime .title{font-weight:600;font-size:16px;line-height:1.3;word-break:break-word}
.chime .fn{font:11.5px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--mut);word-break:break-all}
.chime .desc{font-size:12.5px;color:var(--mut)}
.chime .meta{display:flex;flex-wrap:wrap;gap:6px}
.bar-wrap{height:4px;background:var(--panel2);border-radius:4px;overflow:hidden}.bar-fill{height:100%;width:0;background:var(--accent)}
.chime.playing .bar-fill{transition:width .2s linear}
.act{display:flex;gap:8px;align-items:center;justify-content:space-between}
.abtn{border:1px solid var(--line);background:var(--panel2);color:var(--txt);border-radius:12px;padding:9px 14px;font-size:14px;cursor:pointer;touch-action:manipulation;min-height:40px}
.abtn.primary{background:var(--accent2);border-color:var(--accent2);color:#fff}
.abtn:disabled{opacity:.5}
.tag{font-size:12px;padding:2px 10px;border-radius:999px;background:var(--accent2);color:#fff;font-weight:600}
.msg{min-height:20px;font-size:13px;margin-top:8px}
.msg.bad{color:var(--bad)}.msg.ok{color:var(--ok)}
.vol{border-top:1px dashed var(--line);padding-top:8px}
.vol>summary{cursor:pointer;font-size:13.5px;color:var(--mut);list-style:none;padding:4px 0}.vol>summary::-webkit-details-marker{display:none}
.vol>summary:before{content:"🔊 ";}
.vol .vrow{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px}
.vol select{flex:1;min-width:130px;padding:9px 10px;border-radius:12px;border:1px solid var(--line);background:var(--panel2);color:var(--txt);font-size:15px;min-height:40px}
.vol .vprev{display:flex;gap:10px;align-items:center;margin-top:10px;padding:8px;border-radius:12px;background:var(--panel2)}
.vol .vprev .pbtn{width:44px;height:44px;font-size:17px}
.vol .vinfo{font-size:12.5px;color:var(--mut);flex:1;min-width:0;word-break:break-all}
.banner{display:none;margin:10px 0;padding:10px 14px;border-radius:12px;background:color-mix(in srgb,var(--warn) 16%,var(--panel));border:1px solid var(--warn);cursor:pointer}
.nav{display:flex;gap:8px;flex-wrap:wrap}.nav a{color:var(--txt);text-decoration:none;padding:7px 14px;border-radius:999px;border:1px solid var(--line);background:var(--panel);font-size:14px;white-space:nowrap}.nav a.on{background:var(--accent2);border-color:var(--accent2);color:#fff}
footer{margin-top:28px;color:var(--mut);font-size:12px;line-height:1.6}
"""

# ---------------------------------------------------------------- live fragment (status / sessions / totals)
def count_txt(events, clips, files, nbytes, loose=0):
    """「X 個事件（共 Y 段、Z 個檔案，size）」; loose clip segments outside event folders are appended as 「＋N 段單獨片段」."""
    t = "%d 個事件（共 %d 段、%d 個檔案，%s）" % (events, clips, files, R.hb(nbytes))
    if loose: t += "＋%d 段單獨片段" % loose
    return t


def plan_cell(s):
    """Completeness of one session: files/bytes the Pi planned to upload vs files rsync fully completed."""
    p = s.get("plan")
    st = s["status"]
    bad = st in ("interrupted", "lost-end", "stalled") or st.startswith("error(")
    rt = s.get("retimed", 0)
    if not p:
        return "<span class='muted'>無預估（此次上傳前沒有計畫清單）</span>" + ("<div class='muted'>另 %d 檔僅更新時間</div>" % rt if rt else "")
    left_f, left_b = p["files"] - p["done_files"], p["bytes"] - p["done_bytes"]
    cls = "ok" if left_f == 0 else ("bad" if bad else "run")
    left_txt = count_txt(p["events"] - p["done_events"], p["clips"] - p["done_clips"], left_f, left_b, p["loose"] - p["done_loose"])
    h = ["<div><b>%d%%</b>（容量）</div>" % int(p["pct_bytes"])]
    h.append("<div class='pbar %s'><i style='width:%.1f%%'></i></div>" % (cls, p["pct_bytes"]))
    h.append("<div class='muted'>預計傳輸 %s<br>完成 %s<br>未完成 %s</div>" % (
        esc(count_txt(p["events"], p["clips"], p["files"], p["bytes"], p["loose"])),
        esc(count_txt(p["done_events"], p["done_clips"], p["done_files"], p["done_bytes"], p["done_loose"])),
        esc(left_txt)))
    if left_f > 0 and bad:
        h.append("<div class='muted' style='color:var(--bad)'>⚠ 中斷：還有 %s 沒傳完</div>" % esc(left_txt))
    elif left_f == 0 and bad:
        h.append("<div class='muted' style='color:var(--warn)'>曾中斷，之後重試已把預計的檔案補傳完成</div>")
    elif left_f > 0 and st == "running":
        h.append("<div class='muted'>傳輸中：剩 %s</div>" % esc(left_txt))
    elif left_f > 0:
        h.append("<div class='muted' style='color:var(--warn)'>有 %s 未傳（可能已不在來源）</div>" % esc(left_txt))
    if p["retimed"]:
        h.append("<div class='muted'>另 %d 檔已在 Server，僅更新時間（不需傳資料）</div>" % p["retimed"])
    return "".join(h)


_MONO = {}


def live_view(ss, ls, log_mtimes, now):
    """Numbers for the live panel (newest session), measured on the NAS: state, live rate, plan vs done, file in flight."""
    if not ss: return None
    # newest session that actually contains an upload rsync: a later session made only of marks / wifi pushes / "exit"
    # (e.g. the Pi reconnecting after a boot) must not blank the live panel
    s = None
    for cand in reversed(ss):
        if any(c["kind"] == "rsync" for c in cand["conns"]): s = cand; break
    if s is None: return None
    rcs = [c for c in s["conns"] if c["kind"] == "rsync"]
    c = rcs[-1]
    L = ((ls or {}).get("conns") or {}).get(c["id"]) or {}
    if c.get("stalled"): state = "stalled"
    elif c["rc"] == "run": state = "running"
    elif c["rc"] in (0, 24): state = "done"
    else: state = "interrupted"
    parts = (ls or {}).get("partials") or []
    pmap = dict((p["name"], p) for p in parts)
    planned = s.get("_planned") or {}
    infl = L.get("inflight")
    cur = None
    if infl and state != "done":
        name = infl["name"]; size = infl.get("size") or planned.get(name)
        nbytes = infl["bytes"]; resumable = False
        if state == "interrupted":
            pp = pmap.get(os.path.basename(name))
            if pp: nbytes = pp["bytes"]; resumable = True       # rsync kept the data in the partial dir; the next attempt reuses it
        kind = infl.get("kind") or ("N" if name in planned else None)
        cur = dict(name=name, bytes=nbytes, size=size, pct=(round(100.0 * nbytes / size, 1) if size else None), kind=kind, resumable=resumable)
    other_parts = [p for p in parts if not cur or os.path.basename(cur["name"]) != p["name"]]
    last_data = L.get("last_progress") or (log_mtimes or {}).get(c["id"]) or c["end"]
    v = dict(state=state, session_start=s["start"], connections=len(rcs),
             failed_connections=sum(1 for x in rcs if x["rc"] not in (0, 24, "run", "stalled")),
             rate_MBps=round(L.get("rate", 0.0), 3) if state == "running" else 0.0,
             rate_last_MBps=round(L.get("last_rate") or 0.0, 3), avg_MBps=None if s["speed"] is None else round(s["speed"], 3),
             last_data_at=int(last_data) if last_data else None,
             interrupted_at=int(c["end"]) if state == "interrupted" else None,
             detected_at=int(L["ended"]) if (state == "interrupted" and L.get("ended")) else None,
             current=cur, retimed_files=s.get("retimed", 0),
             stale_partials=dict(files=len(other_parts), bytes=sum(p["bytes"] for p in other_parts)),
             planned_files=None, planned_bytes=None)
    p = s.get("plan")
    if p:
        inflight_b = cur["bytes"] if cur and cur["kind"] in ("N", "U") else 0
        v.update(planned_files=p["files"], planned_bytes=p["bytes"], done_files=p["done_files"], done_bytes=p["done_bytes"],
                 remaining_files=p["files"] - p["done_files"], remaining_bytes=p["bytes"] - p["done_bytes"],
                 planned_clips=p["clips"], done_clips=p["done_clips"], remaining_clips=p["clips"] - p["done_clips"],
                 planned_events=p["events"], done_events=p["done_events"], remaining_events=p["events"] - p["done_events"],
                 planned_loose=p["loose"], done_loose=p["done_loose"], remaining_loose=p["loose"] - p["done_loose"],
                 done_pct_bytes=round(p["pct_bytes"], 1),
                 remaining_to_send_bytes=max(0, p["bytes"] - p["done_bytes"] - inflight_b), inflight_bytes=inflight_b,
                 pct_files=round(p["pct_files"], 1),
                 pct_bytes=round(100.0 if p["bytes"] == 0 else min(100.0, 100.0 * (p["done_bytes"] + inflight_b) / p["bytes"]), 1))
        if state == "running":       # a file that just landed shows up in the rsync log a moment after the next temp file appears: never let "left to send" jump back up
            k = (s["start"], p["files"], p["bytes"])
            prev = _MONO.get(k)
            if prev:
                v["remaining_to_send_bytes"] = min(v["remaining_to_send_bytes"], prev[0]); v["pct_bytes"] = max(v["pct_bytes"], prev[1])
            _MONO.clear() if len(_MONO) > 20 else None
            _MONO[k] = (v["remaining_to_send_bytes"], v["pct_bytes"])
    else:
        v.update(done_files=s["files"], done_bytes=s["bytes"])
    v["sig"] = [state, v["planned_files"], v.get("done_files"), len(rcs), v["failed_connections"], s["start"]]
    return v


def count_sub(clips, files, nbytes, loose=0):
    t = "共 %d 段、%d 個檔案，%s" % (clips, files, R.hb(nbytes))
    if loose: t += "＋%d 段單獨片段" % loose
    return t


def live_panel(v):
    """HTML of the live transfer panel (replaced in place by the SSE stream and by /fragment/live)."""
    if not v: return ""
    st = v["state"]
    hm = lambda t: time.strftime("%H:%M:%S", time.localtime(t)) if t else "-"
    if st == "running":
        chip = "<span class='chip run'>● 傳輸中</span>"
    elif st == "stalled":
        chip = "<span class='chip warn'>⏸ 停滯：%s 起沒有新資料</span>" % esc(hm(v["last_data_at"]))
    elif st == "interrupted":
        chip = "<span class='chip bad'>⚠ 中斷 %s</span> <span class='muted'>（最後收到資料 %s）</span>" % (esc(hm(v["interrupted_at"])), esc(hm(v["last_data_at"])))
    else:
        chip = "<span class='chip ok'>✓ 已完成</span>"
    sub = "第 %d 次連線" % v["connections"]
    if v["failed_connections"]: sub += " · 已中斷 %d 次後續傳" % v["failed_connections"]
    h = ["<h2>即時傳輸</h2><div class='panel'>"]
    h.append("<div style='display:flex;gap:10px;align-items:center;flex-wrap:wrap'>%s <span class='muted'>%s · 本次開始 %s</span></div>" % (chip, esc(sub), esc(hm(v["session_start"]))))
    h.append("<div class='muted fc' style='margin-top:6px'>%s</div>" % esc(live_files_txt(v)))
    if st == "running": rate = "%.2f MB/s" % v["rate_MBps"]; rsub = "平均 %s" % (("%.2f MB/s" % v["avg_MBps"]) if v["avg_MBps"] else "-")
    elif st == "stalled": rate = "0 MB/s"; rsub = "斷線前 %.2f MB/s" % v["rate_last_MBps"]
    elif st == "interrupted": rate = "—"; rsub = "斷線前 %.2f MB/s" % v["rate_last_MBps"]
    else: rate = "—"; rsub = "平均 %s" % (("%.2f MB/s" % v["avg_MBps"]) if v["avg_MBps"] else "-")
    tiles = [("目前速率", rate, rsub)]
    if v["planned_files"] is not None:
        tiles.append(("預計傳輸", "%d 個事件" % v["planned_events"], count_sub(v["planned_clips"], v["planned_files"], v["planned_bytes"], v["planned_loose"])))
        tiles.append(("已成功傳完", "%d 個事件" % v["done_events"], "%s（容量 %d%%）" % (count_sub(v["done_clips"], v["done_files"], v["done_bytes"], v["done_loose"]), int(v["done_pct_bytes"]))))
        extra = "還要傳 %s" % R.hb(v["remaining_to_send_bytes"])
        if v["inflight_bytes"]: extra += "（目前檔案已收 %s）" % R.hb(v["inflight_bytes"])
        tiles.append(("未完成", "%d 個事件" % v["remaining_events"], "%s · %s" % (count_sub(v["remaining_clips"], v["remaining_files"], v["remaining_bytes"], v["remaining_loose"]), extra)))
    else:
        tiles.append(("預計上傳", "—", "此次沒有計畫清單"))
        tiles.append(("已成功傳完", "%d 檔" % v["done_files"], R.hb(v["done_bytes"])))
    h.append("<div class='grid g4' style='margin-top:10px'>%s</div>" % "".join(
        "<div><div class='k'>%s</div><div class='v' style='font-size:17px'>%s</div><div class='muted'>%s</div></div>" % (esc(a), esc(b), esc(c)) for a, b, c in tiles))
    if v["planned_files"] is not None:
        cls = "ok" if st == "done" else ("bad" if st == "interrupted" else "run")
        h.append("<div class='pbar %s' style='margin-top:10px'><i style='width:%.1f%%'></i></div><div class='muted'>整體進度 %.0f%%（容量，含目前檔案已收部分）</div>" % (cls, v["pct_bytes"], v["pct_bytes"]))
    cur = v["current"]
    if cur:
        nm = cur["name"]
        pct = cur["pct"]
        if cur["kind"] == "T":
            line = "核對中（已在 Server，不需傳資料）"
        elif pct is not None:
            line = "%s / %s（%.0f%%）" % (R.hb(cur["bytes"]), R.hb(cur["size"]), pct)
        else:
            line = "已收 %s" % R.hb(cur["bytes"])
        if cur["resumable"]: line += " · 已保留，下次連線續傳"
        h.append("<div style='margin-top:10px'><div class='k'>%s</div><div style='font-size:13.5px;word-break:break-all'>%s</div>"
                 "<div class='pbar %s'><i style='width:%.1f%%'></i></div><div class='muted'>%s</div></div>" % (
                     "目前檔案" if st in ("running", "stalled") else "中斷時的檔案", esc(nm), "bad" if st == "interrupted" else "run", min(100.0, pct or 0.0), esc(line)))
    notes = []
    if v["retimed_files"]: notes.append("另有 %d 檔已在 Server，只更新時間（不需傳資料）" % v["retimed_files"])
    if v["stale_partials"]["files"]: notes.append("Server 暫存的續傳檔 %d 個 / %s（等下次連線續傳）" % (v["stale_partials"]["files"], R.hb(v["stale_partials"]["bytes"])))
    if st == "interrupted": notes.append("Server 偵測到連線中斷；上面的數字是斷線前已完整傳完的部分，Pi 重新連上後會續傳")
    if notes: h.append("<div class='muted' style='margin-top:8px'>%s</div>" % esc("；".join(notes)))
    h.append("</div>")
    return "".join(h)


def live_payload(src):
    """JSON for one SSE event: live numbers + the rendered panel + a signature that changes when the rest of the page should reload."""
    data = build(src, 7)
    v = data.get("live")
    return json.dumps(dict(t=time.time(), live=v, html=live_panel(v), html_overview=live_card(v, data), sig=(v or {}).get("sig"), active=bool(v and v["state"] in ("running", "stalled"))),
                      ensure_ascii=False, separators=(",", ":"))


class Hub:
    """One background computation shared by all SSE viewers (cost does not grow with the number of viewers).
    Computes about once a second while an upload runs (and pushes every tick, the rate/bytes move), every 2 s when idle
    (pushes only on change, plus a heartbeat every 10 s). Sleeps completely when nobody is connected."""
    def __init__(self, src):
        self.src = src; self.cond = threading.Condition()
        self.viewers = 0; self.seq = 0; self.payload = None; self.thread = None
        self.last_emit = 0.0; self.last_body = None
        self._subs = set(); self._sub_lock = threading.Lock()

    def subscribe(self):
        q = queue.Queue(maxsize=16)
        with self._sub_lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._sub_lock:
            self._subs.discard(q)

    def notify_control(self):
        with self._sub_lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait("control")
            except queue.Full:
                pass

    def add(self):
        with self.cond:
            self.viewers += 1
            if self.thread is None:
                self.thread = threading.Thread(target=self._loop, daemon=True); self.thread.start()
            self.cond.notify_all()
        if self.payload is None:
            try: self._tick(force=True)
            except Exception: pass

    def remove(self):
        with self.cond: self.viewers = max(0, self.viewers - 1)

    def wait(self, seq, timeout):
        with self.cond:
            if self.seq <= seq: self.cond.wait(timeout)
            if self.seq > seq: return self.seq, self.payload
            return seq, None

    def _tick(self, force=False):
        body = live_payload(self.src)
        d = json.loads(body); active = d["active"]
        core = json.dumps([d["live"] and dict((k, x) for k, x in d["live"].items() if k != "sig")], sort_keys=True)
        now = time.time()
        changed = core != self.last_body
        if force or active or changed or now - self.last_emit >= 10:
            with self.cond:
                self.seq += 1; self.payload = body; self.last_body = core; self.last_emit = now
                self.cond.notify_all()
        return active

    def _loop(self):
        while True:
            with self.cond:
                while self.viewers == 0: self.cond.wait(30)
            t0 = time.time(); active = False
            try: active = self._tick()
            except Exception: pass
            time.sleep(max(0.1, (1.0 if active else 2.0) - (time.time() - t0)))


FOLD_STATE = "<span class='fold-state'><span class='closed'>點擊展開</span><span class='opened'>點擊收合</span></span>"

def fold_start(fid, title_html, opened):
    """Collapsible section header (collapsed by default); title_html is trusted markup built by the caller."""
    return ("<details class='fold' id='%s'%s><summary>%s%s</summary><div class='fold-body'><div class='fold-inner'>"
            % (fid, " open" if opened else "", title_html, FOLD_STATE))

FOLD_END = "</div></div></details>"


def live_html(data, days, n, stats_open=False, recent_open=False, wifi_open=False, ctrl=None, conn_level='basic'):
    ss = data["sessions"]; daily = data["daily"]; now = time.time()
    wrows = data.get("wifi") or []
    on = data["online"]
    last = ss[-1] if ss else None
    h = []
    if data["error"]:
        h.append('<div class="err">資料來源異常：%s</div>' % esc(data["error"]))
    # ---- current connection status
    badge = ('<span class="badge on"><i></i>線上</span>' if on else
             ('<span class="badge off"><i></i>離線</span>' if on is False else '<span class="badge"><i></i>未知</span>'))
    cands = [t for t in (data.get("last_seen"), data["marks"]["connect"], data["marks"]["disconnect"], last["end"] if last else None) if t]
    seen = "現在" if on else (ago(max(cands), now) if cands else "尚無紀錄")
    h.append("<h2>連線狀態 <small>teslausb → Server</small></h2>")
    ts_meta = data.get("ts_meta") or {}
    ts_sub_parts = []
    if ts_meta.get("hostname"):
        ts_sub_parts.append(ts_meta["hostname"])
    if ts_meta.get("state"):
        ts_sub_parts.append(ts_meta["state"])
    if ts_meta.get("derp"):
        ts_sub_parts.append("DERP:" + str(ts_meta["derp"]))
    ts_sub_html = (" <span class='muted' style='font-size:12px'>" + esc(" · ".join(ts_sub_parts)) + "</span>") if ts_sub_parts else ""
    h.append('<div class="hero"><div class="panel"><div class="k">Pi（Tailscale）</div><div style="margin:8px 0 10px">%s%s</div>'
             '<div class="grid g2"><div><div class="k">最後上線</div><div class="v" style="font-size:16px">%s</div></div>'
             '<div><div class="k">最後連上 / 斷開標記</div><div class="v" style="font-size:13px;font-weight:500">%s<br>%s</div></div></div></div>' % (
                 badge, ts_sub_html, esc(seen), esc(fmt_short(data["marks"]["connect"]) + " 連上"), esc(fmt_short(data["marks"]["disconnect"]) + " 斷開")))
    if last:
        running = last["status"] == "running"
        stalled = last["status"] == "stalled"
        h.append('<div class="panel"><div class="k">%s %s</div><div class="grid g4" style="margin-top:8px">'
                 '<div><div class="k">開始</div><div class="v" style="font-size:16px">%s</div></div>'
                 '<div><div class="k">連線時間</div><div class="v" style="font-size:16px">%s</div></div>'
                 '<div><div class="k">已傳資料</div><div class="v" style="font-size:16px">%s <small>%d 個檔案</small></div></div>'
                 '<div><div class="k">平均速度</div><div class="v" style="font-size:16px">%s</div></div></div>'
                 '<div style="margin-top:10px;border-top:1px solid var(--line);padding-top:8px"><div class="k">完整度（預計上傳 vs 實際完整傳完）</div>%s</div></div>' % (
                     "目前連線" if (running or stalled) else "最近一次傳輸", status_chip(last["status"]), esc(fmt_short(last["start"])),
                     esc(hd_zh(last["dur"] if not running else now - last["start"])), esc(R.hb(last["bytes"])), last["files"], esc(speed_txt(last["speed"])), plan_cell(last)))
        if stalled:
            h.append('<div class="panel muted" style="margin-top:8px">傳輸已中斷：Pi 離線，且 %s 之後沒有收到新資料。已傳的 %s（%d 個檔案）保留在 Server，Pi 重新連線後會自動續傳。</div>' % (
                esc(fmt_short(last.get("last_progress") or last["end"])), esc(R.hb(last["bytes"])), last["files"]))
    else:
        h.append('<div class="panel muted">尚無傳輸紀錄。等 Pi 第一次上傳後會顯示在這裡。</div>')
    h.append("</div>")
    h.append("<div id='livepanel'>%s</div>" % live_panel(data.get("live")))
    # ---- totals
    tot = [0, 0, 0, 0, 0.0, 0.0]
    for t in daily.values():
        tot = [a + b for a, b in zip(tot, t)]
    allb = sum(s["bytes"] for s in ss); allf = sum(s["files"] for s in ss)
    asb = sum(s["sb"] for s in ss); asms = sum(s["sms"] for s in ss)
    # 統計: collapsible, collapsed by default; open state is kept in JS (statsOpen) across the periodic #live refresh
    h.append(fold_start("statsfold", "<span class='fold-title'>統計</span> <small>近 %d 天 / 全部紀錄</small>" % days, stats_open)
             + "<div class='grid g4'>")
    for k, v, sub in (("傳輸次數", "%d" % tot[0], "全部 %d" % len(ss)),
                      ("連線總時間", hd_zh(tot[1]), "全部 %s" % hd_zh(sum(s["dur"] for s in ss))),
                      ("上傳資料量", R.hb(tot[3]), "全部 %s" % R.hb(allb)),
                      ("平均速度", speed_txt(R.avg_speed(tot[4], tot[5])), "全部 %s · %d 檔" % (speed_txt(R.avg_speed(asb, asms)), allf))):
        h.append('<div class="panel"><div class="k">%s</div><div class="v">%s</div><div class="muted">%s</div></div>' % (esc(k), esc(v), esc(sub)))
    h.append("</div>" + FOLD_END)
    # ---- recent sessions (collapsible, collapsed by default)
    h.append(fold_start("recentfold", "<span class='fold-title'>最近傳輸</span> <small>最近 %d 筆</small>" % n, recent_open)
             + ("<div class='panel wrap' style='padding:4px 6px'><table class='sess'><tr><th class='l'>時間 / 時長</th><th>資料量</th><th class='l'>完整度</th><th>平均速度</th><th class='l'>狀態</th>%s</tr>" % ("<th class='l'>Wi-Fi</th>" if wrows else "")))
    for s in reversed(ss[-n:]):
        wcol = ""
        if wrows:
            w = WF.upload_wifi(wrows, s["start"], s["end"])
            wcol = "<td class='l'>%s</td>" % ("<span class='muted'>-</span>" if not w else esc(w["ssid"]) + (("<div class='muted'>平均 %d dBm</div>" % w["avg"]) if w["avg"] is not None else ""))
        h.append("<tr><td class='l'>%s<div class='muted'>%s</div></td><td>%s<div class='muted'>%d 檔</div></td><td class='l'>%s</td><td>%s</td><td class='l'>%s</td>%s</tr>" % (
            esc(fmt_short(s["start"])), esc(hd_zh(s["dur"])), esc(R.hb(s["bytes"])), s["files"], plan_cell(s), esc(speed_txt(s["speed"])), status_chip(s["status"]), wcol))
    if not ss:
        h.append("<tr><td colspan='6' class='l muted'>尚無紀錄</td></tr>")
    h.append("</table></div>" + FOLD_END)
    h.append(wifi_html(data, wifi_open, ctrl=ctrl, conn_level=conn_level))
    # ---- daily
    h.append("<h2>每日統計</h2><details class='panel'><summary>展開 %d 天明細與圖表</summary><div class='wrap'><table><tr><th class='l'>日期</th><th>次數</th><th>連線</th><th>檔案</th><th>資料量</th><th>平均速度</th></tr>" % days)
    for d, t in reversed(list(daily.items())):
        h.append("<tr><td class='l'>%s</td><td>%d</td><td>%s</td><td>%d</td><td>%s</td><td>%s</td></tr>" % (d, t[0], esc(hd_zh(t[1])), t[2], esc(R.hb(t[3])), esc(speed_txt(R.avg_speed(t[4], t[5])))))
    h.append("</table></div>" + chart_svg(daily) + "</details>")
    return "".join(h)


# ---------------------------------------------------------------- Wi-Fi history
def _sig(v): return "-" if v is None else "%d dBm" % round(v)

def wifi_chart_svg(rows):
    if not rows:
        return ""
    t1 = rows[-1]["t"]; t0 = t1 - 24 * 3600
    pts = [r for r in rows if r["t"] >= t0]
    if len(pts) < 1:
        return ""
    W, H, L, Bm, T = 760, 240, 60, 44, 14
    pw, ph = W - L - 20, H - Bm - T
    span = max(t1 - t0, 1)
    top, bot = -20, -100          # dBm range shown
    def X(t): return L + pw * (t - t0) / span
    def Y(v):
        v = max(bot, min(top, v)); return T + ph * (top - v) / (top - bot)
    out = ['<svg viewBox="0 0 %d %d" width="100%%" role="img" aria-label="Wi-Fi 訊號強度（最近 24 小時資料）" class="chart">' % (W, H)]
    # disconnected / gap shading
    segs = WF.segments(pts)
    for sg in segs:
        if sg["kind"] in ("disc", "gap"):
            x0, x1 = X(max(sg["start"], t0)), X(sg["end"])
            out.append('<rect class="%s" x="%.1f" y="%d" width="%.1f" height="%d"><title>%s %s – %s</title></rect>' % (
                "wb" if sg["kind"] == "disc" else "wg", x0, T, max(x1 - x0, 2), ph, "斷線" if sg["kind"] == "disc" else "無紀錄",
                esc(fmt_short(sg["start"])), esc(fmt_short(sg["end"]))))
    for v in (-30, -50, -67, -80, -90):
        y = Y(v)
        out.append('<line class="gl" x1="%d" y1="%.1f" x2="%d" y2="%.1f"/>' % (L, y, L + pw, y))
        out.append('<text class="ax" x="%d" y="%.1f" font-size="11" text-anchor="end">%d dBm</text>' % (L - 6, y + 4, v))
    for i in range(5):
        t = t0 + span * i / 4
        out.append('<text class="ax" x="%.1f" y="%d" font-size="10" text-anchor="%s">%s</text>' % (
            X(t), H - Bm + 16, "start" if i == 0 else ("end" if i == 4 else "middle"), esc(time.strftime("%m-%d %H:%M", time.localtime(t)))))
    line = []; prev = None
    for r in pts:
        if r["ssid"] == "-" or r["sig"] is None:
            if len(line) > 1:
                out.append('<polyline class="wl" points="%s"/>' % " ".join("%.1f,%.1f" % p for p in line))
            line = []
            if r["ssid"] == "-":
                out.append('<path class="wx" d="M%.1f %.1f l8 8 m-8 0 l8 -8" stroke="var(--bad)" stroke-width="2"><title>%s 斷線</title></path>' % (
                    X(r["t"]) - 4, T + ph - 10, esc(fmt_short(r["t"]))))
            prev = r; continue
        if prev is not None and r["t"] - prev["t"] > WF.GAP_S and len(line) > 1:
            out.append('<polyline class="wl" points="%s"/>' % " ".join("%.1f,%.1f" % p for p in line)); line = []
        line.append((X(r["t"]), Y(r["sig"])))
        prev = r
    if len(line) > 1:
        out.append('<polyline class="wl" points="%s"/>' % " ".join("%.1f,%.1f" % p for p in line))
    for r in pts:
        if r["ssid"] != "-" and r["sig"] is not None:
            out.append('<circle class="wd" cx="%.1f" cy="%.1f" r="2.6"><title>%s %s %d dBm，Server %s</title></circle>' % (
                X(r["t"]), Y(r["sig"]), esc(fmt_short(r["t"])), esc(r["ssid"]), r["sig"], "可連" if r["nas"] == "up" else "不可連"))
    ly = H - 6
    out.append('<line class="wl" x1="%d" y1="%d" x2="%d" y2="%d"/><text class="ax" x="%d" y="%d" font-size="11">訊號強度</text>' % (L, ly - 4, L + 20, ly - 4, L + 25, ly))
    out.append('<rect class="wb" x="%d" y="%d" width="16" height="10"/><text class="ax" x="%d" y="%d" font-size="11">斷線</text>' % (L + 95, ly - 9, L + 115, ly))
    out.append('<rect class="wg" x="%d" y="%d" width="16" height="10"/><text class="ax" x="%d" y="%d" font-size="11">無紀錄（Pi 關機或記錄停止）</text>' % (L + 160, ly - 9, L + 180, ly))
    out.append("</svg>")
    return "".join(out)


CONN_STEP_LABELS = {
    "ssid_scan": ("① 掃描 SSID", ""),
    "ssid_connected": ("② 連上 SSID", "ok"),
    "tailscale_connected": ("③ 連上 Tailscale", "ok"),
    "nas_connected": ("④ 連上 Server", "ok"),
    "error": ("⑤ 錯誤", "bad"),
    "wifi_rssi_update": ("訊號更新", ""),
    "ssid_scan_detail": ("掃描明細", ""),
    "tailscale_detail": ("Tailscale 明細", ""),
    "nas_retry": ("Server 重試", "warn"),
    "daemon_start": ("Daemon 啟動", ""),
    "wifi_disconnected": ("Wi-Fi 斷線", "bad"),
    "tailscale_disconnected": ("Tailscale 斷線", "bad"),
    "nas_disconnected": ("Server 斷線", "bad"),
    "pi_sleep": ("Pi 休眠／斷電", "warn"),
    "power_off": ("Pi 休眠／斷電", "warn"),
}

FAILED_STEP_ZH = {
    "ssid_scan": "掃描 SSID",
    "ssid_connected": "連上 SSID",
    "tailscale_connected": "連上 Tailscale",
    "nas_connected": "連上 Server",
    "unknown": "未知步驟",
}


def _fmt_ts_sec(ts):
    if not ts:
        return "-"
    try:
        return time.strftime("%m/%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return str(ts)


def conn_log_html(ctrl, conn_level="basic"):
    if ctrl is None:
        return ""
    lvl = "advanced" if str(conn_level).lower() == "advanced" else "basic"
    summary = ctrl.get_connectivity_summary()
    events = ctrl.list_connectivity_events(level=lvl, limit=100 if lvl == "advanced" else 60)
    counts = summary.get("counts") or {}
    last_err = summary.get("last_error")

    h = ["<div class='panel' id='connlog-panel' style='margin-bottom:10px'>"]
    h.append(
        "<div class='ctrl-head' style='margin-bottom:8px'>"
        "<div style='font-weight:700;font-size:14px'>網路連線 Log <small class='muted'>基本 5 步驟 / 進階完整明細</small></div>"
        "<div class='conn-tabs' role='tablist'>"
        "<button type='button' class='cbtn sm%s' data-conn-level='basic' onclick=\"setConnLevel('basic')\">基本（%d）</button>"
        "<button type='button' class='cbtn sm%s' data-conn-level='advanced' onclick=\"setConnLevel('advanced')\">進階（%d）</button>"
        "</div></div>" % (
            " primary" if lvl == "basic" else "",
            counts.get("basic", 0),
            " primary" if lvl == "advanced" else "",
            counts.get("total", 0),
        )
    )
    if last_err:
        fstep = FAILED_STEP_ZH.get(last_err.get("failed_step") or "unknown", last_err.get("failed_step") or "未知步驟")
        err_parts = [_fmt_ts_sec(last_err.get("ts_epoch"))]
        if last_err.get("ssid"):
            err_parts.append(str(last_err["ssid"]))
        if last_err.get("rssi_dbm") is not None:
            err_parts.append("%d dBm" % int(last_err["rssi_dbm"]))
        if last_err.get("error"):
            err_parts.append(str(last_err["error"]))
        h.append(
            "<div class='conn-err-banner'><strong>上次斷線步驟：%s</strong> <span class='muted'>（%s）</span></div>"
            % (esc(fstep), esc(" · ".join(err_parts)))
        )
    if not events:
        h.append("<div class='muted'>尚無結構化連線紀錄（Pi 下次連線或狀態變化後會自動回報）</div>")
    else:
        h.append("<div class='wrap'><table class='sess'><tr><th class='l'>時間（台北）</th><th class='l'>步驟</th><th class='l'>SSID / 訊號</th><th class='l'>說明 / 錯誤</th></tr>")
        for ev in events:
            step = ev.get("step") or ""
            label, chip_cls = CONN_STEP_LABELS.get(step, (step, ""))
            if step == "error":
                fstep = FAILED_STEP_ZH.get(ev.get("failed_step") or "unknown", ev.get("failed_step") or "未知")
                label = "⑤ 錯誤 · %s" % fstep
            tier_tag = ""
            if lvl == "advanced":
                tier_tag = " <span class='muted' style='font-size:11px'>[%s]</span>" % ("基本" if ev.get("tier") == "basic" else "進階")
            step_html = "<span class='chip %s'>%s</span>%s" % (chip_cls, esc(label), tier_tag)
            ssid_txt = ev.get("ssid") or "-"
            if ev.get("rssi_dbm") is not None:
                ssid_sig = "%s (%d dBm)" % (ssid_txt, int(ev["rssi_dbm"]))
            else:
                ssid_sig = ssid_txt
            detail_parts = []
            if ev.get("error"):
                detail_parts.append("<span class='conn-err-txt'>%s</span>" % esc(ev["error"]))
            if ev.get("detail") and ev.get("detail") != ev.get("error"):
                detail_parts.append(esc(ev["detail"]))
            if lvl == "advanced" and ev.get("meta"):
                meta_s = json.dumps(ev["meta"], ensure_ascii=False)
                if len(meta_s) > 160:
                    meta_s = meta_s[:157] + "..."
                detail_parts.append("<div class='muted' style='font-size:11px'><code>%s</code></div>" % esc(meta_s))
            detail_html = "<br>".join(detail_parts) if detail_parts else "<span class='muted'>-</span>"
            row_cls = " class='conn-row-err'" if step == "error" else ""
            h.append("<tr%s><td class='l' style='white-space:nowrap'>%s</td><td class='l'>%s</td><td class='l'>%s</td><td class='l'>%s</td></tr>" % (
                row_cls, esc(_fmt_ts_sec(ev.get("ts_epoch"))), step_html, esc(ssid_sig), detail_html
            ))
        h.append("</table></div>")
    h.append("</div>")
    return "".join(h)


def wifi_html(data, wifi_open=False, ctrl=None, conn_level="basic"):
    rows = data.get("wifi") or []
    # collapsible, collapsed by default
    h = [fold_start("wififold", "<span class='fold-title'>Wi-Fi &amp; 網路連線 Log</span> <small>5 步驟連線紀錄（基本 / 進階）與訊號強度</small>", wifi_open)]
    h.append(conn_log_html(ctrl, conn_level=conn_level))
    if not rows:
        h.append("<div class='panel muted'>尚無歷史 Wi-Fi 訊號圖表資料（Pi 下次連上會帶回）</div>" + FOLD_END)
        return "".join(h)
    segs = WF.segments(rows)
    last = rows[-1]
    h.append("<div class='panel'><div class='grid g4'>"
             "<div><div class='k'>最後紀錄</div><div class='v' style='font-size:15px'>%s</div></div>"
             "<div><div class='k'>當時 SSID</div><div class='v' style='font-size:15px'>%s</div></div>"
             "<div><div class='k'>訊號</div><div class='v' style='font-size:15px'>%s</div></div>"
             "<div><div class='k'>Server</div><div class='v' style='font-size:15px'>%s</div></div></div></div>" % (
                 esc(fmt_short(last["t"])), esc("斷線（未連上 Wi-Fi）" if last["ssid"] == "-" else last["ssid"]),
                 esc(_sig(last["sig"])), "可連" if last["nas"] == "up" else "不可連"))
    h.append(wifi_chart_svg(rows))
    h.append("<div class='panel wrap' style='padding:4px 6px;margin-top:10px'><table class='sess'><tr><th class='l'>開始 / 結束</th><th class='l'>SSID</th><th>時長</th><th>訊號 最小 / 平均 / 最大</th><th class='l'>Server</th></tr>")
    for sg in reversed(segs[-60:]):
        if sg["kind"] == "conn":
            name = esc(sg["ssid"])
            sig = "%s / %s / %s" % (_sig(sg["sig_min"]), _sig(sg["sig_avg"]), _sig(sg["sig_max"]))
        elif sg["kind"] == "disc":
            name = "<span class='chip bad'>斷線</span>"; sig = "-"
        else:
            name = "<span class='chip'>無紀錄</span>"; sig = "-"
        if sg["kind"] == "gap":
            nas = "-"
        elif sg["nas_down"] == 0:
            nas = "<span class='chip ok'>可連</span>"
        elif sg["nas_up"] == 0:
            nas = "<span class='chip bad'>不可連</span>"
        else:
            nas = "<span class='chip warn'>部分時段不可連</span>"
        end = esc(fmt_short(sg["end"])) + ("（最後紀錄）" if sg["open"] else "")
        h.append("<tr><td class='l'>%s<div class='muted'>至 %s</div></td><td class='l'>%s</td><td>%s</td><td>%s</td><td class='l'>%s</td></tr>" % (
            esc(fmt_short(sg["start"])), end, name, esc(hd_zh(sg["dur"])), esc(sig), nas))
    h.append("</table></div>")
    h.append("<p class='muted'>Pi 每 15 秒檢查一次 Wi-Fi，SSID 或 Server 連線狀態改變時記一筆，平常每 5 分鐘記一次；紀錄在 Pi 下次連上 Server 時帶回。時間是 Pi 的時鐘（離線時可能略有誤差）。共 %d 筆紀錄。</p>" % len(rows))
    h.append(FOLD_END)
    return "".join(h)


# ---------------------------------------------------------------- lock chime gallery
ZH_TITLES = {
    "ff-victory-fanfare": "太空戰士 戰鬥勝利", "mario-coin": "瑪利歐 金幣", "mario-1up": "瑪利歐 1UP", "mario-power-up": "瑪利歐 變大蘑菇",
    "zelda-secret": "薩爾達 發現秘密", "zelda-navi-hey": "薩爾達 導航妖精 Hey!", "pokemon-fanfare": "寶可夢 捕獲成功", "sonic-ring": "音速小子 金環",
    "pacman-waka-waka": "小精靈 Waka Waka", "metal-gear-solid-alert": "潛龍諜影 發現敵人 !", "street-fighter-hadouken": "快打旋風 波動拳",
    "mortal-kombat-finish-him": "真人快打 Finish Him", "star-wars-lightsaber-on": "星際大戰 光劍啟動", "netflix-intro": "Netflix 開場",
    "windows-98-tada": "Windows 98 Tada", "intel-inside": "Intel Inside", "mac-startup": "Mac 開機音", "playstation-trophy": "PlayStation 獎盃",
    "viper-alarm-armed": "Viper 警報器 設防", "among-us-lock-door": "Among Us 鎖門",
    "sample-ding": "範例：叮", "sample-three-notes": "範例：三個音",
}

def pretty_name(fn):
    stem = os.path.splitext(fn)[0]
    if stem in ZH_TITLES: return ZH_TITLES[stem]
    return " ".join(w[:1].upper() + w[1:] for w in stem.replace("_", " ").replace("-", " ").split())

def readme_descriptions():
    """Parse '<file>.wav  4.34s  374 KB  description' lines from the folder's README.txt (best effort)."""
    out = {}
    try:
        with open(os.path.join(CH.CHIME_DIR, "README.txt"), encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"^(\S+\.(?:wav|mp3|m4a|aac|ogg|flac))\s+[\d.]+s\s+\d+\s*KB\s+(.+?)\s*$", line)
                if m: out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out

def hue_of(name): return sum(ord(c) * (i + 3) for i, c in enumerate(name)) % 360

def applied_html(st, local_ok=True):
    sel = st["selected"]
    if not sel:
        return "<div class='muted'>尚未套用任何音效</div>"
    if st["state"] == "installed":
        sync = "<span class='chip ok'>已安裝在 Pi（%s）</span>" % esc(fmt_ts(st["installed_at"]))
    else:
        sync = "<span class='chip warn'>等待 Pi 下載</span> <span class='muted'>teslausb 下次連上 Server 時下載，存檔結束後安裝</span>"
    return ("<div class='applied' data-src='/chime/active.wav?v=%s'><button class='pbtn' type='button' aria-label='試聽目前套用的音效'><span class='ic-play'>▶</span><span class='ic-stop'>■</span></button>"
            "<div class='meta'><div class='k'>目前套用的鎖車音效</div><div class='name'>已套用：%s（%s）%s</div>"
            "<div class='muted'>%s · %s · %.1f 秒 · 套用於 %s</div><div style='margin-top:6px'>%s</div>"
            "<div class='bar-wrap' style='margin-top:8px'><div class='bar-fill'></div></div></div></div>") % (
                esc(sel["applied_at"]), esc(pretty_name(sel["name"])), esc(sel.get("volume_label") or "原音量"), " <span class='chip'>已轉檔</span>" if sel.get("converted") else "",
                esc(sel["name"]), esc("單聲道" if sel.get("channels") == 1 else "立體聲"), sel.get("duration") or 0, esc(fmt_ts(sel["applied_at"])), sync)


VOL_CHOICES = [(-6, "-6 dB（小聲很多）"), (-5, "-5 dB"), (-4, "-4 dB"), (-3, "-3 dB（小聲一些）"), (-2, "-2 dB"), (-1, "-1 dB"),
               (0, "0 dB（原音量）"),
               (1, "+1 dB"), (2, "+2 dB"), (3, "+3 dB（大聲一些）"), (4, "+4 dB"), (5, "+5 dB"), (6, "+6 dB（大聲很多）")]

def vol_html(f, sel_value="0"):
    if f["verdict"] == "invalid":
        return ""
    if not CH.FFMPEG:
        return ""
    opts = "".join("<option value='%d'%s>%s</option>" % (db, " selected" if str(db) == sel_value else "", esc(t)) for db, t in VOL_CHOICES)
    opts += "<option value='max'%s>標準化到最大（峰值約 -1 dB）</option>" % (" selected" if sel_value == "max" else "")
    return ("<div class='vol'><div class='vrow'><span class='muted'>音量</span>"
            "<select class='vsel' aria-label='音量'>%s</select>"
            "<button class='abtn' type='button' data-vprev>試聽此音量</button></div>"
            "<div class='vprev' hidden><button class='pbtn' type='button' aria-label='播放此音量的試聽'><span class='ic-play'>▶</span><span class='ic-stop'>■</span></button>"
            "<div class='vinfo'></div></div>"
            "<div class='desc vmsg'></div></div>") % opts


def chime_section(local):
    if not local:
        return "<h2>鎖車音效</h2><div class='panel muted'>只有在 Server 本機執行時才能選擇鎖車音效。</div>"
    st = CH.status(); files = CH.list_files()
    sel = st["selected"]
    h = ["<h2>鎖車音效 <small>點圓形按鈕試聽，再按「套用」</small></h2>"]
    h.append("<div class='panel' id='applied'>%s</div>" % applied_html(st))
    h.append("<div class='msg' id='chimemsg' role='status'></div>")
    if files is None:
        h.append("<div class='err'>讀不到音效資料夾 %s</div>" % esc(CH.CHIME_DIR))
        return "".join(h)
    desc = readme_descriptions()
    h.append("<div class='banner' id='newfiles'>資料夾內容有變動，點這裡重新載入音效清單</div>")
    h.append("<div class='toolbar'><input id='q' type='search' placeholder='搜尋音效（例如 瑪利歐、fanfare）' autocomplete='off'><span class='muted' id='cnt'>%d 個</span></div>" % len(files))
    h.append("<div class='gallery' id='gallery'>")
    for f in files:
        fn = f["name"]
        is_act = bool(sel and sel["name"] == fn)
        meta = ["<span class='chip'>%s</span>" % esc(("%.1f 秒" % f["duration"]) if f["duration"] is not None else "-"), "<span class='chip'>%s</span>" % esc(R.hb(f["size"]))]
        if f["rate"]:
            meta.append("<span class='chip'>%s</span>" % esc("%.1f kHz %s" % (f["rate"] / 1000.0, "單聲道" if f["channels"] == 1 else "立體聲")))
        if f["verdict"] == "ok":
            btn = "<button class='abtn primary' type='button' data-apply='%s' data-convert='0'>套用為鎖車音效</button>" % esc(fn)
        elif f["verdict"] == "convertible":
            meta.append("<span class='chip warn'>需轉檔</span>")
            btn = "<button class='abtn' type='button' data-apply='%s' data-convert='1'>轉檔並套用</button>" % esc(fn)
        else:
            meta.append("<span class='chip bad'>格式不符</span>")
            btn = ""
        note = ("；".join(f["notes"])) if f["verdict"] != "ok" and f["notes"] else ""
        h.append("<div class='chime%s' data-name='%s' data-src='/chime/audio?name=%s' data-search='%s' style='--h:%d'>"
                 "<div class='row'><button class='pbtn' type='button' aria-label='試聽 %s'><span class='ic-play'>▶</span><span class='ic-stop'>■</span></button>"
                 "<div class='info'><div class='title'>%s</div><div class='fn'>%s</div></div></div>"
                 "<div class='meta'>%s</div>%s%s"
                 "<div class='bar-wrap'><div class='bar-fill'></div></div>"
                 "<div class='act'><span class='tag vtag' style='visibility:%s'>目前套用%s</span>%s</div>%s</div>" % (
                     " active" if is_act else "", esc(fn), esc(urllib.parse.quote(fn)), esc((fn + " " + pretty_name(fn) + " " + desc.get(fn, "")).lower()), hue_of(fn),
                     esc(pretty_name(fn)), esc(pretty_name(fn)), esc(fn), "".join(meta),
                     ("<div class='desc'>%s</div>" % esc(desc[fn])) if fn in desc else "",
                     ("<div class='desc' style='color:var(--warn)'>%s</div>" % esc(note)) if note else "",
                     "visible" if is_act else "hidden", ("（%s）" % esc(sel.get("volume_label"))) if (is_act and sel and sel.get("volume_mode") not in (None, "orig")) else "", btn, vol_html(f, (sel.get("volume_value") or "0") if (is_act and sel) else "0")))
    if not files:
        h.append("<div class='panel muted'>資料夾是空的</div>")
    h.append("</div>")
    h.append("<p class='muted'>把 .wav 檔放進 Server 的 <b>%s</b>（SMB 共用 video → TeslaLockChimes）即可。Tesla 需要 PCM 16-bit WAV、≤ 1 MB、≤ 約 5 秒；"
             "mp3 / m4a / ogg / flac 可用「轉檔並套用」。車內設定：玩具箱 → Boombox → 鎖車音效 → USB。</p>" % esc(CH.CHIME_DIR))
    names = json.dumps([f["name"] for f in files], ensure_ascii=False).replace("</", "<\\/")
    h.append("<script>window.__CHIMES=%s;</script>" % names)
    return "".join(h)


JS = r"""
(function(){
var player=new Audio(); player.preload='auto'; var cur=null;
function $(s,r){return (r||document).querySelector(s)}
function $$(s,r){return Array.prototype.slice.call((r||document).querySelectorAll(s))}
function say(t,cls){var m=$('#chimemsg'); if(m){m.textContent=t||''; m.className='msg'+(cls?' '+cls:'');}}
function bar(el,p){var b=el&&$('.bar-fill',el); if(b)b.style.width=(p*100).toFixed(1)+'%'}
function stopAll(){try{player.pause()}catch(e){} if(cur){cur.classList.remove('playing'); bar(cur,0);} cur=null;}
function toggle(el){
  if(cur===el){stopAll();return;}
  stopAll(); cur=el; el.classList.add('playing'); say('');
  player.src=el.getAttribute('data-src');
  var p; try{p=player.play()}catch(e){p=null}
  if(p&&p.catch)p.catch(function(e){ if(cur===el){stopAll(); say('無法播放：'+(e&&e.message?e.message:e),'bad');} });
}
player.addEventListener('ended',stopAll);
player.addEventListener('error',function(){ if(cur){stopAll(); say('無法載入這個音效檔','bad');} });
player.addEventListener('timeupdate',function(){ if(cur&&player.duration>0)bar(cur,player.currentTime/player.duration); });
document.addEventListener('click',function(ev){
  var t=ev.target; if(!t.closest)return;
  var pb=t.closest('.pbtn'); if(pb){var host=pb.closest('[data-src]'); if(host)toggle(host); return;}
  var ab=t.closest('[data-apply]'); if(ab)applyChime(ab);
});
function fmtT(s){try{return new Date(s*1000).toLocaleString('zh-TW',{timeZone:'Asia/Taipei',hour12:false})}catch(e){return ''+s}}
function applyChime(b){
  var name=b.getAttribute('data-apply'), conv=b.getAttribute('data-convert')==='1';
  var nice=$('.title',b.closest('.chime')); nice=nice?nice.textContent:name;
  var card=b.closest('.chime'), vs=$('.vsel',card), vtxt=vs?'（'+vlabel(vs.value)+'）':'';
  if(!window.confirm('套用「'+nice+'」'+vtxt+'為鎖車音效？\nPi 會在下次連上 Server 時下載並安裝。'))return;
  var body={name:name,convert:conv}; var vb=vbody(card); for(var k in vb)body[k]=vb[k];
  b.disabled=true; say('套用中…');
  fetch('/api/chime/apply',{method:'POST',headers:{'Content-Type':'application/json','X-Chime-Apply':'1'},body:JSON.stringify(body)})
  .then(function(r){return r.json().then(function(j){return [r.ok,j]})})
  .then(function(x){b.disabled=false; if(x[0]){say('已套用，等待 Pi 下次連線時安裝。','ok'); refreshChime();} else say('套用失敗：'+(x[1].error||'error'),'bad');})
  .catch(function(e){b.disabled=false; say('套用失敗：'+e,'bad')});
}
function esc(s){return String(s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function refreshChime(){
  return fetch('/api/chime',{cache:'no-store'}).then(function(r){return r.json()}).then(function(st){
    var sel=st.selected, names=(st.files||[]).map(function(f){return f.name});
    $$('.chime').forEach(function(c){
      var on=!!sel&&c.getAttribute('data-name')===sel.name; c.classList.toggle('active',on);
      var tg=$('.tag',c); if(tg){tg.style.visibility=on?'visible':'hidden'; if(on)tg.textContent='目前套用'+(sel.volume_mode&&sel.volume_mode!=='orig'?'（'+sel.volume_label+'）':'');}
    });
    var box=$('#applied'); var playingActive=cur&&box&&box.contains(cur);
    if(box&&!playingActive){
      if(!sel){box.innerHTML='<div class="muted">尚未套用任何音效</div>';}
      else{
        var sync=st.state==='installed'?'<span class="chip ok">已安裝在 Pi（'+esc(fmtT(st.installed_at))+'）</span>':'<span class="chip warn">等待 Pi 下載</span> <span class="muted">teslausb 下次連上 Server 時下載，存檔結束後安裝</span>';
        var el=$('.chime[data-name="'+sel.name.replace(/"/g,'\\"')+'"] .title'); var nice=el?el.textContent:sel.name;
        box.innerHTML='<div class="applied" data-src="/chime/active.wav?v='+sel.applied_at+'"><button class="pbtn" type="button" aria-label="試聽目前套用的音效"><span class="ic-play">▶</span><span class="ic-stop">■</span></button><div class="meta"><div class="k">目前套用的鎖車音效</div><div class="name">已套用：'+esc(nice)+'（'+esc(sel.volume_label||'原音量')+'）'+(sel.converted?' <span class="chip">已轉檔</span>':'')+'</div><div class="muted">'+esc(sel.name)+' · '+(sel.channels===1?'單聲道':'立體聲')+' · '+(sel.duration||0).toFixed(1)+' 秒 · 套用於 '+esc(fmtT(sel.applied_at))+'</div><div style="margin-top:6px">'+sync+'</div><div class="bar-wrap" style="margin-top:8px"><div class="bar-fill"></div></div></div></div>';
      }
    }
    var old=(window.__CHIMES||[]).join('\n'), now=names.join('\n'); var nb=$('#newfiles'); if(nb)nb.style.display=(old!==now)?'block':'none';
  });
}
/* volume: preview the chime at the selected volume (temp file); Apply uses the same selector */
function vpost(url,body){
  return fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-Chime-Apply':'1'},body:JSON.stringify(body)})
    .then(function(r){return r.json().then(function(j){return [r.ok,j]})});
}
function fdb(x){return (x===null||x===undefined)?'?':((x>0?'+':'')+(+x).toFixed(1)+' dB')}
function vlabel(v){return v==='max'?'標準化到最大':(parseFloat(v)>0?'+'+v+' dB':v+' dB');}
function vbody(card){var s=$('.vsel',card); var body={}; if(!s)return body; if(s.value==='max')body.normalize=true; else body.gain=parseFloat(s.value); return body;}
document.addEventListener('click',function(ev){
  var t=ev.target; if(!t.closest)return;
  var pb=t.closest('[data-vprev]');
  if(pb){
    var box=pb.closest('.vol'), card=pb.closest('.chime'), msg=$('.vmsg',box);
    var body=vbody(card); body.name=card.getAttribute('data-name');
    var lab=vlabel($('.vsel',box).value);
    pb.disabled=true; msg.textContent='處理中…';
    vpost('/api/chime/volume/preview',body).then(function(x){
      pb.disabled=false;
      if(!x[0]){msg.textContent='失敗：'+(x[1].error||'error'); return;}
      var r=x[1], pv=$('.vprev',box); msg.textContent='';
      if(cur&&pv.contains(cur))stopAll();
      pv.hidden=false; pv.setAttribute('data-src','/chime/preview.wav?id='+r.id);
      $('.vinfo',pv).innerHTML='試聽：'+esc(lab)+' · 峰值 '+esc(fdb(r.peak_before))+' → '+esc(fdb(r.peak_after))+(r.limited?'（已限制峰值，避免破音）':'')+'<br>按「套用」即以這個音量套用';
      toggle(pv);
    }).catch(function(e){pb.disabled=false; msg.textContent='失敗：'+e;});
  }
});
document.addEventListener('change',function(ev){
  var s=ev.target; if(!s.classList||!s.classList.contains('vsel'))return;
  var box=s.closest('.vol'), pv=$('.vprev',box);
  if(cur&&pv.contains(cur))stopAll();
  pv.hidden=true; $('.vmsg',box).textContent='';
});
document.addEventListener('click',function(ev){ if(ev.target&&ev.target.id==='newfiles') location.reload(); });
document.addEventListener('input',function(ev){
  if(!ev.target||ev.target.id!=='q') return;
  var v=ev.target.value.trim().toLowerCase(), n=0;
  $$('.chime').forEach(function(c){var ok=!v||c.getAttribute('data-search').indexOf(v)>=0; c.style.display=ok?'':'none'; if(ok)n++;});
  var cnt=$('#cnt'); if(cnt)cnt.textContent=n+' 個';
});
/* Collapsible sections 統計 / 最近傳輸 / Wi-Fi: collapsed by default on every page load. Each chosen state lives here (not in
   the replaced DOM), is sent with /fragment/live so the refreshed fragment is rendered in that state (no flash), and is
   re-applied after every refresh. Each section is independent. */
var foldOpen={statsfold:false, recentfold:false, wififold:false}, foldParam={statsfold:'stats', recentfold:'recent', wififold:'wifi'};
var connLevel='basic';
window.setConnLevel=function(lvl){connLevel=(lvl==='advanced')?'advanced':'basic'; foldOpen.wififold=true; tick();};
function applyFolds(){for(var id in foldOpen){var d=document.getElementById(id); if(d&&live.contains(d)&&d.open!==foldOpen[id])d.open=foldOpen[id];}}
/* periodic refresh: only the status/session area and the badges; the gallery and the player are never replaced */
var live=$('#live'), pulse=$('#pulse'), stamp=$('#stamp'), busy=false, lastFull=0, lastEv=0, lastSig=null;
if(live)live.addEventListener('toggle',function(ev){var d=ev.target; if(d&&d.id&&Object.prototype.hasOwnProperty.call(foldOpen,d.id)&&d.open!==foldOpen[d.id])foldOpen[d.id]=d.open;},true);
function pad(n){return n<10?'0'+n:''+n}
function tick(){
  if(busy||document.hidden)return; busy=true;
  var qs=(location.search||'').replace(/^\?/,'');
  for(var fid in foldOpen){if(foldOpen[fid])qs+=(qs?'&':'')+foldParam[fid]+'=1';}
  if(connLevel==='advanced')qs+=(qs?'&':'')+'conn_level=advanced';
  fetch((live&&live.getAttribute('data-src')||'/fragment/live')+(qs?'?'+qs:''),{cache:'no-store'}).then(function(r){if(!r.ok)throw new Error(r.status);return r.text()})
  .then(function(t){
    var open=$$('details',live).map(function(d){return d.open});
    live.innerHTML=t; lastFull=Date.now(); try{ var ck=live.getAttribute("data-cache-key"); if(ck) sessionStorage.setItem("tsusb_p_v1_"+ck, t); }catch(e){} $$('details',live).forEach(function(d,i){if(open[i])d.open=true;});
    applyFolds();
    if(window.rtApply)window.rtApply();
    var d=new Date(); if(stamp)stamp.textContent='更新於 '+pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds());
    if(pulse)pulse.className='pulse';
    return refreshChime();
  }).catch(function(){if(pulse)pulse.className='pulse stale'; if(stamp)stamp.textContent='無法更新，稍後重試';})
  .then(function(){busy=false});
}
/* push channel (Server-Sent Events): the live panel is replaced in place about once a second while an upload runs; the browser
   reconnects by itself. /fragment/live polling stays as the fallback (every 3 s while no event arrived, otherwise every 10 s). */
function streamOK(){return Date.now()-lastEv<25000}
function startStream(){
  if(!window.EventSource)return;
  var es; try{es=new EventSource('/api/stream')}catch(e){return}
  es.addEventListener('live',function(ev){
    var d; try{d=JSON.parse(ev.data)}catch(e){return}
    lastEv=Date.now();
    var lp=$('#livepanel'); var ov=!!(live&&live.getAttribute('data-src')); var hh=(ov&&typeof d.html_overview==='string')?d.html_overview:d.html; if(lp&&typeof hh==='string')lp.innerHTML=hh;
    var t=new Date(); if(stamp)stamp.textContent='更新於 '+pad(t.getHours())+':'+pad(t.getMinutes())+':'+pad(t.getSeconds())+'（即時）';
    if(pulse)pulse.className='pulse';
    var sg=JSON.stringify(d.sig); if(lastSig!==null&&sg!==lastSig)tick(); lastSig=sg;
  });
  es.onerror=function(){if(pulse&&!streamOK())pulse.className='pulse stale'};
}
if(live){
  startStream();
  setInterval(function(){if(!streamOK()||Date.now()-lastFull>10000)tick()},3000);
  document.addEventListener('visibilitychange',function(){if(!document.hidden)tick()});
}
})();
"""



CONTROL_CSS = """
.ctrl-card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin:14px 0}
.ctrl-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.ctrl-head h2{margin:0;font-size:15px}
.ctrl-badges{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:12px}
.badge{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-weight:600;font-size:12px;border:1px solid var(--line)}
.badge.on{background:rgba(34,197,94,.14);color:#22c55e;border-color:rgba(34,197,94,.35)}
.badge.off{background:rgba(148,163,184,.14);color:var(--muted)}
.badge.warn{background:rgba(245,158,11,.15);color:#f59e0b;border-color:rgba(245,158,11,.35)}
.ctrl-actions{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0}
.cbtn{appearance:none;border:1px solid var(--line);background:var(--bg);color:var(--ink);padding:7px 12px;border-radius:9px;font-size:13px;font-weight:600;cursor:pointer}
.cbtn:hover{border-color:var(--accent)}
.cbtn.danger{border-color:rgba(239,68,68,.45);color:#ef4444}
.cbtn.primary{background:var(--accent);color:#fff;border-color:var(--accent)}
.cbtn.sm{padding:3px 8px;font-size:12px}
.ctrl-list{width:100%;border-collapse:collapse;font-size:12px;margin-top:6px}
.ctrl-list td,.ctrl-list th{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left}
.ctrl-msg{font-size:12px;color:var(--muted);margin-top:6px;min-height:16px}
.conn-tabs{display:inline-flex;gap:6px;align-items:center}
.conn-err-banner{background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.35);color:#ef4444;border-radius:10px;padding:8px 10px;font-size:12px;margin-bottom:8px}
.conn-err-txt{color:#ef4444;font-weight:600}
.conn-row-err{background:rgba(239,68,68,.06)}
"""

def control_section(ctrl):
    if ctrl is None:
        return ""
    d = ctrl.get_daemon_status()
    p = ctrl.get_pause()
    cmds = ctrl.list_commands(limit=12)
    excls = ctrl.list_excludes()
    online_cls = "on" if d.get("connected") else "off"
    online_txt = "Pi Daemon 在線" if d.get("connected") else "Pi Daemon 離線"
    meta_parts = []
    if d.get("tailscale_online") is not None:
        ts_lbl = "Tailscale 在線" if d.get("tailscale_online") else "Tailscale 離線"
        if d.get("tailscale_hostname"):
            ts_lbl += " (%s)" % d["tailscale_hostname"]
        meta_parts.append(esc(ts_lbl))
    if d.get("current_ssid"):
        meta_parts.append("Wi-Fi: %s" % esc(d["current_ssid"]))
    if d.get("signal_dbm") is not None:
        meta_parts.append("%s dBm" % esc(d["signal_dbm"]))
    if d.get("last_seen"):
        meta_parts.append("最後回報 %s" % esc(ago(d["last_seen"])))
    meta_html = ("<span class='muted'> · " + " · ".join(meta_parts) + "</span>") if meta_parts else ""
    paused = bool(p.get("paused"))
    pause_badge = "<span class='badge warn'>已暫停上傳（下次連線也不傳）</span>" if paused else "<span class='badge on'>允許上傳</span>"
    toggle_label = "清除暫停（恢復下次連線自動上傳）" if paused else "暫停上傳（下次連線也不傳）"

    cmd_rows = []
    for c in cmds:
        cmd_rows.append("<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            esc(c["id"][:8]), esc(c["type"]), esc(c["status"]), esc(fmt_short(c["created_at"]))
        ))
    cmd_table = ("<table class='ctrl-list'><thead><tr><th>ID</th><th>指令</th><th>狀態</th><th>時間</th></tr></thead><tbody>%s</tbody></table>" % "".join(cmd_rows)) if cmd_rows else "<div class='muted'>尚無指令紀錄</div>"

    excl_rows = []
    for e in excls:
        excl_rows.append("<tr><td><code>%s</code></td><td>%s</td><td><button class='cbtn sm' onclick=\"ctrlRemoveExclude('%s','%s')\">移除</button></td></tr>" % (
            esc(e["key"]), esc(e.get("reason") or ("含 Pi 實刪" if e.get("delete_from_pi") else "僅排除")),
            esc(e["category"]), esc(e["event_id"])
        ))
    excl_table = ("<table class='ctrl-list'><thead><tr><th>事件</th><th>說明</th><th>操作</th></tr></thead><tbody>%s</tbody></table>" % "".join(excl_rows)) if excl_rows else "<div class='muted'>目前沒有排除上傳的事件</div>"

    pending_n = ctrl.pending_command_count()
    return (
        "<section class='ctrl-card' id='ctrl-panel'>"
        "<div class='ctrl-head'><h2>🎛️ 上傳控制 &amp; Pi 連線</h2>"
        "<div class='ctrl-badges'><span class='badge %s'>%s</span>%s%s</div></div>"
        "<div class='ctrl-actions'>"
        "<button class='cbtn %s' onclick='ctrlSetPause(%s,false,false)'>%s</button>"
        "<button class='cbtn danger' onclick='ctrlSetPause(true,true,false)'>立即中斷上傳</button>"
        "<button class='cbtn' onclick='ctrlSetPause(false,false,true)'>立即重啟上傳</button>"
        "</div>"
        "<div class='ctrl-msg' id='ctrl-msg'></div>"
        "%s%s</div></div></details>"
        "%s%s</div></div></details>"
        "</section>"
    ) % (
        online_cls, online_txt, pause_badge, meta_html,
        "primary" if paused else "", "false" if paused else "true", toggle_label,
        fold_start("f-cmds", "<span>📋 待執行／最近指令（待處理 %d 筆）</span>" % pending_n, False), cmd_table,
        fold_start("f-excl", "<span>🚫 排除上傳清單（%d 件）</span>" % len(excls), False), excl_table,
    )

CONTROL_JS = """
function ctrlApi(path, body){
  var msg=document.getElementById('ctrl-msg');
  if(msg) msg.textContent='處理中...';
  return fetch(path, {
    method:'POST',
    headers:{'Content-Type':'application/json','X-TeslaUSB-UI':'1'},
    body: JSON.stringify(body||{})
  }).then(function(r){ return r.json().then(function(d){ return {ok:r.ok, d:d}; }); })
    .then(function(res){
      if(!res.ok){ if(msg) msg.textContent='失敗：'+(res.d.error||'unknown'); return; }
      if(msg) msg.textContent='已更新';
      location.reload();
    }).catch(function(e){ if(msg) msg.textContent='連線錯誤：'+e; });
}
function ctrlSetPause(paused, interruptNow, resumeNow){
  ctrlApi('/web/control/pause', {paused:paused, interrupt_now:interruptNow, resume_now:resumeNow});
}
function ctrlRemoveExclude(cat, ev){
  ctrlApi('/web/control/exclude/remove', {category:cat, event_id:ev});
}
"""

def page(data, days, n, local=False, ctrl=None):
    return ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
            "<meta name='theme-color' content='#0b0f14'><title>TeslaUSB 監控</title><style>%s</style></head><body><main>"
            "<header class='top'><div><h1>🚗 TeslaUSB 監控</h1><div class='sub'><span class='pulse' id='pulse'></span><span id='stamp'>更新於 %s</span> · 即時推送（斷線自動重連，備援每 3–10 秒輪詢）</div></div><nav class='nav'><a class='on' href='/'>監控</a><a href='/cam'>🎥 行車紀錄</a></nav></header>"
            "%s<div id='live'>%s</div>%s%s"
            "<footer>平均速度 = 上傳位元組 ÷ 實際傳資料的 rsync 連線時間（不含閒置與 0 位元組連線）；1 MB = 1048576 bytes。檔案數與資料量只算「完整傳完」的檔案（rsync 收完一個檔案才記錄，被中斷的那一個不算）；已在 Server、只更新時間的檔案另外標示，不計入。完整度 = 傳輸前 Pi 預估要傳的資料（dry-run 清單）中已完整傳完的容量比例（只看容量，不看檔案數）。事件 = 一個 SentryClips 或 SavedClips 事件資料夾，事件內所有預計檔案都傳完才算完成。1 段 = 約一分鐘的影像，每個鏡頭各一個 mp4（同一資料夾內時間戳記 YYYY-MM-DD_HH-MM-SS 相同的檔案）；一個事件通常約有 10 段。不在事件資料夾內的片段（例如 RecentClips）另外以「＋N 段單獨片段」表示。event.json、thumb.png、event.mp4 只算檔案不算段。時間為台北時間。資料來源：%s。"
            "此頁唯讀，只有「套用為鎖車音效」會寫入選擇（含所選音量；調整後的音效存在監控程式自己的資料夾，不會改動音效資料夾）。</footer>"
            "</main><script>%s</script></body></html>") % (
                CSS + MG.STORAGE_CSS + CONTROL_CSS, esc(time.strftime("%H:%M:%S")), control_section(ctrl), live_html(data, days, n, ctrl=ctrl), MG.storage_panel(CFG.state_dir()) if local else "", chime_section(local), esc(data["origin"]), JS + CONTROL_JS)


def to_json(data):
    ss = data["sessions"]
    return dict(
        generated=data["generated"], origin=data["origin"], error=data["error"], live=data.get("live"),
        pi=dict(tailscale_online=data["online"], last_connect_mark=data["marks"]["connect"], last_disconnect_mark=data["marks"]["disconnect"]),
        sessions=[dict(start=s["start"], end=s["end"], duration_s=s["dur"], connections=len(s["conns"]), files=s["files"], bytes=s["bytes"],
                       transfer_s=round(s["sms"] / 1000.0, 3), avg_speed_MBps=None if s["speed"] is None else round(s["speed"], 3), status=s["status"],
                       retimed_files=s.get("retimed", 0),
                       plan=None if not s.get("plan") else dict(
                           planned_files=s["plan"]["files"], planned_bytes=s["plan"]["bytes"],
                           completed_files=s["plan"]["done_files"], completed_bytes=s["plan"]["done_bytes"],
                           completion_pct_files=round(s["plan"]["pct_files"], 1), completion_pct_bytes=round(s["plan"]["pct_bytes"], 1),
                           already_on_nas_retimed_files=s["plan"]["retimed"], plans=s["plan"]["plans"],
                           planned_clips=s["plan"]["clips"], completed_clips=s["plan"]["done_clips"],
                           planned_events=s["plan"]["events"], completed_events=s["plan"]["done_events"])) for s in ss],
        daily=[dict(date=d, sessions=t[0], connected_s=t[1], files=t[2], bytes=t[3],
                    avg_speed_MBps=None if R.avg_speed(t[4], t[5]) is None else round(R.avg_speed(t[4], t[5]), 3)) for d, t in data["daily"].items()])


_NAS_WORD_RE = re.compile(r"\bNAS\b")


def server_wording(doc):
    """User-facing pages say Server, not NAS / DS918+ (also for detail text recorded by the Pi daemon)."""
    doc = doc.replace("DS918+", "Server")
    return _NAS_WORD_RE.sub("Server", doc)


class H(BaseHTTPRequestHandler):
    server_version = "teslausb-monitor"
    sys_version = ""
    protocol_version = "HTTP/1.1"          # keep-alive; every response below carries an exact Content-Length
    timeout = 60                           # drop idle keep-alive connections
    _head = False

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), fmt % a)); sys.stderr.flush()

    def _send(self, code, body, ctype):
        if "html" in (ctype or "") and isinstance(body, str):
            body = server_wording(body)
        b = body.encode("utf-8")
        ct_low = (ctype or "").lower()
        compressible = ct_low.startswith(("text/", "application/json", "application/javascript", "application/manifest+json", "image/svg+xml"))
        use_gzip = False
        if compressible and len(b) >= 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
            b = gzip.compress(b, compresslevel=5)
            use_gzip = True
        self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not self._head: self.wfile.write(b)

    def _send_bytes(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400"); self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not self._head: self.wfile.write(body)

    def _send_file(self, path, ctype, cache, extra=None):
        """Serve a file with HTTP Range support (Safari / iOS <audio> need 206 + Content-Range + Accept-Ranges)."""
        try:
            st = os.stat(path); size = st.st_size
            rng = self.headers.get("Range")
            start, end, code = 0, size - 1, 200
            if rng and rng.startswith("bytes=") and size > 0:
                a, _, b = rng[6:].split(",")[0].strip().partition("-")
                if a == "" and b:
                    start = max(0, size - int(b))
                else:
                    start = int(a); end = int(b) if b else size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416); self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0"); self.end_headers(); return
                code = 206
            data = b""
            if not self._head:
                with open(path, "rb") as f:
                    f.seek(start); data = f.read(end - start + 1)
        except (OSError, ValueError):
            self._send(404, "not found\n", "text/plain"); return
        self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(end - start + 1 if size else 0))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache)         # NOT no-store: iOS Safari refuses/aborts media served with it
        self.send_header("Last-Modified", self.date_time_string(st.st_mtime))
        self.send_header("X-Content-Type-Options", "nosniff")
        if code == 206: self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers()
        if not self._head: self.wfile.write(data)

    def _chime_ok(self):
        return self.server.src.mode == "local"


    def _manage_ok(self):
        return self.server.src.mode == "local"

    def _blocked_paths(self):
        """Files of an upload that is running (or stalled) right now and not fully received yet."""
        data = build(self.server.src, 14)
        live = data.get("live") or {}
        if live.get("state") not in ("running", "stalled"): return set(), False
        for s in data["sessions"]:
            if s["start"] == live.get("session_start"):
                planned = s.get("_planned") or {}
                done = set()
                for c in s["conns"]:
                    for name, size, carried in c.get("items", ()): done.add(name)
                blocked = set(n for n in planned if n not in done)
                cur = live.get("current") or {}
                if cur.get("name"): blocked.add(cur["name"])
                return blocked, True
        return set(), True

    def _manage_get(self, path):
        base = self.server.state_dir
        if not self._manage_ok():
            self._send(404, "manage is only available on the server\n", "text/plain"); return
        if path != "/api/storage":
            # delete / trash feature is ON HOLD (2026-12-16): its code stays in manage.py but is not reachable
            self._send(404, "not found\n", "text/plain"); return
        if path == "/manage":
            self._send(200, MG.manage_page(CSS, base), "text/html; charset=utf-8")
        elif path == "/manage/storage":
            self._send(200, MG.storage_panel(base, False), "text/html; charset=utf-8")
        elif path == "/api/manage/list":
            blocked, active = self._blocked_paths()
            self._json(200, dict(events=MG.list_library(blocked), upload_active=active, blocked_files=len(blocked)))
        elif path == "/api/manage/trash":
            tb, tn = MG.trash_size()
            self._json(200, dict(batches=MG.trash_list(), bytes=tb, files=tn, dir=MG.TRASH))
        elif path == "/api/storage":
            st = dict(MG.storage(base))
            st.pop("volume", None)   # host filesystem size is never exposed
            self._json(200, st)

    def _manage_post(self, path):
        self.close_connection = True
        if not self._manage_ok():
            self._json(404, dict(error="not available")); return
        host = self.headers.get("Host", ""); origin = self.headers.get("Origin")
        if (self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json"
                or self.headers.get("X-TeslaUSB-Manage") != "1"
                or (origin is not None and origin not in ("http://" + host, "http://" + host.split(":")[0]))):
            self._json(403, dict(error="forbidden")); return
        try:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln <= 0 or ln > 262144: raise ValueError
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            if not isinstance(body, dict): raise ValueError
            action = body.get("action")
            if action not in ("delete", "restore", "purge"): raise ValueError
        except (ValueError, UnicodeDecodeError):
            self._json(400, dict(error="bad request")); return
        try:
            blocked = self._blocked_paths()[0] if action == "delete" else set()
            if path == "/api/manage/preview":
                self._json(200, MG.preview(action, body.get("targets"), blocked)); return
            r = MG.execute(action, body.get("token"), body.get("confirm", ""), blocked)
            sys.stderr.write("%s manage %s: %s from %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), action,
                             json.dumps(dict((k, v) for k, v in r.items() if k != "skipped"), ensure_ascii=True), self.client_address[0]))
            self._json(200, r)
        except MG.Refused as e:
            self._json(409, dict(error=str(e)))
        except OSError as e:
            self._json(500, dict(error="storage error: %s" % (e.strerror or e)))

    def do_HEAD(self):
        self._head = True
        try: self.do_GET()
        finally: self._head = False

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        q = {}
        if "?" in self.path:
            for kv in self.path.split("?", 1)[1].split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1); q[k] = urllib.parse.unquote(v)
        if path.startswith("/api/v1/"):
            API1.handle_api_v1(self, "GET", path, q); return
        if path == "/web/control/state":
            self._json(200, self.server.control.summary()); return
        if path == "/web/control/sentry":
            self._json(200, self.server.control.sentry_state()); return
        if path == "/web/control/wifi-aps":
            self._json(200, self.server.control.wifi_ap_state()); return
        if path == "/web/control/restart-transfer":
            self._json(200, self._restart_transfer_state(q.get("id"))); return
        try: days = max(1, min(90, int(q.get("days", 14))))
        except ValueError: days = 14
        try: n = max(1, min(500, int(q.get("n", 20))))
        except ValueError: n = 20
        if path == "/web/connectivity-logs":
            lvl = str(q.get("level", "basic")).strip().lower()
            if lvl not in ("basic", "advanced"):
                lvl = "basic"
            try:
                lim = max(1, min(500, int(q.get("limit", "100"))))
            except ValueError:
                lim = 100
            evs = self.server.control.list_connectivity_events(level=lvl, limit=lim)
            self._json(200, dict(level=lvl, count=len(evs), summary=self.server.control.get_connectivity_summary(), events=evs))
            return
        if path in ("/", "/index.html"):
            if q.get("sync") == "1":
                self._send(200, overview_page(build(self.server.src, days, self.server.control), days, n, self._chime_ok(), self.server.control), "text/html; charset=utf-8")
            else:
                self._send(200, overview_shell_page(self.server.src, days, n), "text/html; charset=utf-8")
        elif path in ("/fragment/overview", "/web/partial/overview"):
            self._send(200, overview_html(build(self.server.src, days, self.server.control), days, n, self.server.control), "text/html; charset=utf-8")
        elif path in ("/diagnostics", "/diagnostics/"):
            if q.get("sync") == "1":
                self._send(200, diagnostics_page(build(self.server.src, days, self.server.control), self.server.control, q.get("level", "basic")), "text/html; charset=utf-8")
            else:
                self._send(200, diagnostics_shell_page(q.get("level", "basic")), "text/html; charset=utf-8")
        elif path == "/web/partial/diagnostics":
            self._send(200, diagnostics_html(build(self.server.src, days, self.server.control), self.server.control, q.get("level", "basic")), "text/html; charset=utf-8")
        elif path in ("/settings", "/settings/"):
            if q.get("sync") == "1":
                self._send(200, settings_page(self._chime_ok(), self.server.control), "text/html; charset=utf-8")
            else:
                self._send(200, settings_shell_page(), "text/html; charset=utf-8")
        elif path == "/web/partial/settings":
            self._send(200, settings_body_html(self._chime_ok(), self.server.control), "text/html; charset=utf-8")
        elif path == "/web/partial/cam":
            self._send(200, CV.cam_chrome_html() + RU.entry_card_html(), "text/html; charset=utf-8")
        elif path.startswith("/web/partial/session/") or path == "/web/session-detail":
            sid = urllib.parse.unquote(path[len("/web/partial/session/"):]) if path.startswith("/web/partial/session/") else urllib.parse.unquote(q.get("id", ""))
            sess = CS.get_session_detail(self.server.control, sid)
            if sess is None and sid:
                sess = CS.get_session_detail(self.server.control, sid, data=build(self.server.src, days, self.server.control))
            if sess is None:
                self._send(404, "<div class='async-err'><p>找不到這筆連線階段紀錄。</p></div>", "text/html; charset=utf-8")
            else:
                self._send(200, session_detail_html(sess), "text/html; charset=utf-8")
        elif path == "/manifest.webmanifest":
            self._send(200, UI.manifest(), "application/manifest+json; charset=utf-8")
        elif path == "/sw.js":
            self._send(200, UI.SW_JS, "application/javascript; charset=utf-8")
        elif path == "/icon.svg":
            self._send(200, UI.ICON_SVG, "image/svg+xml; charset=utf-8")
        elif path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            self._send_bytes(200, UI.icon_png(180), "image/png")
        elif path == "/icon-512.png":
            self._send_bytes(200, UI.icon_png(512), "image/png")
        elif path == "/cam":
            if q.get("sync") == "1":
                doc = CV.cam_page(CSS, esc, CAM.CAM_ROOT, async_shell=False)
                doc = doc.replace("<div id='camapp'></div>", RU.entry_card_html() + "<div id='camapp'></div>", 1)
            else:
                doc = CV.cam_page(CSS, esc, CAM.CAM_ROOT, async_shell=True)
            self._send(200, doc, "text/html; charset=utf-8")
        elif path in ("/cam/recent", "/cam/recent/"):
            self._send(200, RU.recent_page(CSS), "text/html; charset=utf-8")
        elif path == "/web/recent/state":
            self._json(200, self.server.control.recent_state()); return
        elif path == "/api/cam/events":
            ok = os.path.isdir(CAM.CAM_ROOT)
            self._json(200, dict(root=CAM.CAM_ROOT, events=CAM.list_events() if ok else [], error=None if ok else "找不到影片資料夾 %s" % CAM.CAM_ROOT))
        elif path == "/api/cam/event":
            ev = CAM.event_detail(urllib.parse.unquote(q.get("id", "")))
            if ev: self._json(200, ev)
            else: self._json(404, dict(error="not found"))
        elif path == "/cam/file":
            rel = urllib.parse.unquote(q.get("p", ""))
            a = CAM.resolve_file(rel)
            if not a: self._send(404, "not found\n", "text/plain"); return
            extra = {"Content-Disposition": "attachment; filename=\"%s\"" % os.path.basename(a[0]).replace('"', "")} if q.get("dl") == "1" else None
            self._send_file(a[0], a[1], "private, max-age=3600", extra)
        elif path == "/api/cam/telemetry":
            self._cam_telemetry(urllib.parse.unquote(q.get("p", "")))
        elif path == "/api/cam/export":
            self._json(200, CX.status(urllib.parse.unquote(q.get("id", ""))))
        elif path == "/cam/export/file":
            eid = urllib.parse.unquote(q.get("id", ""))
            p = CX.out_path(eid)
            if CX.status(eid).get("state") != "done" or not os.path.isfile(p): self._send(404, "not found\n", "text/plain"); return
            nm = "tesla-%s.mp4" % re.sub(r"[^A-Za-z0-9_-]+", "_", eid)[-60:]
            self._send_file(p, "video/mp4", "private, max-age=0, must-revalidate",
                            {"Content-Disposition": "attachment; filename=\"%s\"" % nm} if q.get("dl") == "1" else None)
        elif path == "/fragment/live":
            clvl = "advanced" if q.get("conn_level") == "advanced" else "basic"
            self._send(200, live_html(build(self.server.src, days, self.server.control), days, n, q.get("stats") == "1", q.get("recent") == "1", q.get("wifi") == "1", ctrl=self.server.control, conn_level=clvl), "text/html; charset=utf-8")
        elif path == "/api/chime" and self._chime_ok():
            st = CH.status(); st["files"] = CH.list_files()
            self._send(200, json.dumps(st, ensure_ascii=False), "application/json; charset=utf-8")
        elif path == "/chime/audio" and self._chime_ok():
            a = CH.audio_for(urllib.parse.unquote(q.get("name", "")))
            if a: self._send_file(a[0], "audio/wav" if a[1] == "audio/wav" else a[1], "private, max-age=300")
            else: self._send(404, "not found\n", "text/plain")
        elif path == "/chime/preview.wav" and self._chime_ok():
            a = CH.preview_audio(q.get("id", ""))
            if a: self._send_file(a[0], "audio/wav", "private, max-age=0, must-revalidate")
            else: self._send(404, "not found\n", "text/plain")
        elif path == "/chime/active.wav" and self._chime_ok():
            a = CH.active_audio()
            if a: self._send_file(a[0], "audio/wav", "private, max-age=0, must-revalidate")
            else: self._send(404, "not found\n", "text/plain")
        elif path == "/api/summary":
            self._send(200, json.dumps(to_json(build(self.server.src, days)), ensure_ascii=False), "application/json; charset=utf-8")
        elif path == "/favicon.ico":
            self.send_response(204); self.send_header("Content-Length", "0"); self.send_header("Cache-Control", "max-age=86400"); self.end_headers()
        elif path == "/api/stream":
            self._stream()
        elif path in ("/api/manage/list", "/api/manage/trash", "/api/storage"):
            self._manage_get(path)
        elif path in ("/manage", "/manage/storage"):
            if not self._manage_ok():
                self._send(404, "not found\n", "text/plain")
            else:
                self._send(200, storage_page(path), "text/html; charset=utf-8")
        elif path == "/healthz":
            self._send(200, "ok\n", "text/plain")
        else:
            self._send(404, "not found\n", "text/plain")

    def _stream(self):
        """Server-Sent Events: live upload state about once a second while a transfer runs (see Hub)."""
        hub = self.server.hub
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Accel-Buffering", "no"); self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        hub.add()
        seq = -1
        try:
            self.wfile.write(b"retry: 2000\n\n"); self.wfile.flush()
            while True:
                seq, payload = hub.wait(seq, 12)
                if payload is None: msg = b": keepalive\n\n"
                else: msg = ("id: %d\nevent: live\ndata: %s\n\n" % (seq, payload)).encode("utf-8")
                self.wfile.write(msg); self.wfile.flush()
        except (OSError, ValueError):
            pass
        finally:
            hub.remove()

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _cam_telemetry(self, rel):
        """Per-frame driving data (SEI) of one clip, read-only from the TeslaCam folder, cached in <mon>/data/telemetry."""
        a = CAM.resolve_file(rel)
        if not a or a[1] != "video/mp4": self._json(404, dict(error="not found")); return
        try: gz = TM.get(a[0])
        except OSError: self._json(404, dict(error="not found")); return
        hdrs = {}
        if "gzip" in self.headers.get("Accept-Encoding", ""): body = gz; hdrs["Content-Encoding"] = "gzip"
        else:
            import gzip as _gz
            body = _gz.decompress(gz)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=600"); self.send_header("Vary", "Accept-Encoding"); self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in hdrs.items(): self.send_header(k, v)
        self.end_headers()
        if not self._head: self.wfile.write(body)

    def _same_origin_ui_ok(self):
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if self.headers.get("X-TeslaUSB-UI") != "1":
            return False
        if origin is not None and origin not in ("http://" + host, "https://" + host, "http://" + host.split(":")[0]):
            return False
        return True

    def _live_uploading(self):
        try:
            if LIVE is None:
                return False
            ls = LIVE.snapshot()
            return any(c.get("active") for c in (ls.get("conns") or {}).values())
        except Exception:
            return False

    def _restart_transfer_state(self, cid=None):
        ctrl = self.server.control
        cmd = ctrl.get_command(cid) if cid else None
        if cmd is None or cmd.get("type") != "restart_transfer":
            cmd = ctrl.restart_transfer_status()
        ds = ctrl.get_daemon_status()
        return dict(command=cmd, connected=bool(ds.get("connected")), upload_state=ds.get("upload_state"),
                    live_uploading=self._live_uploading(), paused=bool(ctrl.get_pause().get("paused")), t=time.time())

    def _handle_web_control_post(self, path):
        if not self._same_origin_ui_ok():
            self._json(403, dict(error="forbidden")); return
        body, err = API1._read_json_body(self, 8192)
        if err:
            self._json(400, dict(error=err)); return
        ctrl = self.server.control
        if path == "/web/control/pause":
            if "paused" not in body or not isinstance(body["paused"], bool):
                self._json(400, dict(error="paused boolean required")); return
            st, cmd = ctrl.set_pause(
                paused=body["paused"], updated_by="web-ui",
                reason=body.get("reason") or "",
                interrupt_now=bool(body.get("interrupt_now", False)),
                resume_now=bool(body.get("resume_now", False)),
            )
            self._json(200, dict(ok=True, pause=st, queued_command=cmd)); return
        if path in ("/web/control/wifi-aps/add", "/web/control/wifi-aps/edit", "/web/control/wifi-aps/delete"):
            try:
                if path.endswith("/add"):
                    st = ctrl.wifi_ap_add(body.get("ssid"), body.get("security", "wpa"), body.get("password"), body.get("priority"))
                elif path.endswith("/edit"):
                    st = ctrl.wifi_ap_edit(body.get("ssid"), body.get("new_ssid"), body.get("security"),
                                           body.get("password"), body.get("priority"))
                else:
                    st = ctrl.wifi_ap_delete(body.get("ssid"))
            except ValueError as e:
                self._json(400, dict(ok=False, error=str(e), wifi_aps=ctrl.wifi_ap_state())); return
            self._json(200, dict(ok=True, wifi_aps=st)); return
        if path == "/web/control/restart-transfer":
            code, payload = ctrl.request_restart_transfer(updated_by="web-ui", live_uploading=self._live_uploading())
            self._json(code, payload); return
        if path == "/web/control/sentry":
            try:
                st = ctrl.set_sentry_settings(
                    sentry_on_transfer=body.get("sentry_on_transfer"),
                    sentry_min_battery_pct=body.get("sentry_min_battery_pct"),
                    updated_by="web-ui",
                )
            except ValueError as e:
                self._json(400, dict(error=str(e))); return
            self._json(200, dict(ok=True, sentry=st)); return
        if path == "/web/control/exclude/remove":
            try:
                ok = ctrl.remove_exclude(body.get("category"), body.get("event_id"))
            except ValueError as e:
                self._json(400, dict(error=str(e))); return
            self._json(200, dict(ok=ok)); return
        self._json(404, dict(error="unknown web control endpoint"))

    def do_POST(self):
        self.close_connection = True          # error paths below may leave an unread body on a keep-alive socket
        path = self.path.split("?", 1)[0]
        q = {}
        if "?" in self.path:
            for kv in self.path.split("?", 1)[1].split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1); q[k] = urllib.parse.unquote(v)
        if path.startswith("/api/v1/"):
            API1.handle_api_v1(self, "POST", path, q); return
        if path.startswith("/web/control/"):
            self._handle_web_control_post(path); return
        if path.startswith("/web/recent/"):
            if not self._same_origin_ui_ok():
                self._json(403, dict(error="forbidden")); return
            body, err = API1._read_json_body(self, 8192)
            if err:
                self._json(400, dict(error=err)); return
            code, payload = RU.api(self, "POST", path[len("/web/recent/"):], body)
            self._json(code, payload); return
        if path == "/api/cam/export":
            self._cam_export(); return
        if path in ("/api/manage/preview", "/api/manage/do"):
            self.close_connection = True
            self._json(404, dict(error="delete feature on hold")); return
        if path == "/api/chime/volume/preview" and self._chime_ok():
            self._chime_volume(path); return
        if path != "/api/chime/apply" or not self._chime_ok():
            self._send(405, "read-only\n", "text/plain"); return
        # CSRF / cross-site protection: JSON content type + custom header (both force a CORS preflight that we never
        # answer) and, when the browser sends Origin, it must be this very host.
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if (self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json"
                or self.headers.get("X-Chime-Apply") != "1"
                or (origin is not None and origin not in ("http://" + host, "http://" + host.split(":")[0]))):
            self._json(403, dict(error="forbidden")); return
        try:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln <= 0 or ln > 4096: raise ValueError
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            name = body.get("name"); convert = bool(body.get("convert", False))
            gain = body.get("gain"); normalize = bool(body.get("normalize", False))
            if not isinstance(name, str): raise ValueError
        except (ValueError, UnicodeDecodeError):
            self._json(400, dict(error="bad request")); return
        try:
            with APPLY_LOCK:
                st = CH.apply(name, convert, gain, normalize)
            sys.stderr.write("%s chime applied: %s (convert=%s, gain=%s, normalize=%s) from %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), name, convert, gain, normalize, self.client_address[0]))
            self._json(200, dict(ok=True, status=st))
        except ValueError as e:
            self._json(400, dict(error=str(e)))
        except subprocess.TimeoutExpired:
            self._json(500, dict(error="conversion timed out"))
        except OSError as e:
            self._json(500, dict(error="storage error: %s" % e.strerror))

    def _chime_volume(self, path):
        """Volume preview: writes only a temp file under <TESLAUSB_MON>/chime/volprev."""
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if (self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json"
                or self.headers.get("X-Chime-Apply") != "1"
                or (origin is not None and origin not in ("http://" + host, "http://" + host.split(":")[0]))):
            self._json(403, dict(error="forbidden")); return
        try:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln <= 0 or ln > 4096: raise ValueError
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            if not isinstance(body, dict): raise ValueError
        except (ValueError, UnicodeDecodeError):
            self._json(400, dict(error="bad request")); return
        try:
            with APPLY_LOCK:
                r = CH.make_preview(body.get("name"), body.get("gain"), bool(body.get("normalize", False)))
            self._json(200, r)
        except ValueError as e:
            self._json(400, dict(error=str(e)))
        except subprocess.TimeoutExpired:
            self._json(500, dict(error="processing timed out"))
        except OSError as e:
            self._json(500, dict(error="storage error: %s" % e.strerror))

    def _cam_export(self):
        """Second narrowly scoped write: start a background grid export (output only under <TESLAUSB_MON>/export)."""
        host = self.headers.get("Host", ""); origin = self.headers.get("Origin")
        if (self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json"
                or self.headers.get("X-Cam-Export") != "1"
                or (origin is not None and origin not in ("http://" + host, "http://" + host.split(":")[0]))):
            self._json(403, dict(error="forbidden")); return
        try:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln <= 0 or ln > 4096: raise ValueError
            eid = json.loads(self.rfile.read(ln).decode("utf-8")).get("id")
            if not isinstance(eid, str): raise ValueError
        except (ValueError, UnicodeDecodeError, AttributeError):
            self._json(400, dict(error="bad request")); return
        try:
            st = CX.start(eid)
            sys.stderr.write("%s cam export started: %s from %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), eid, self.client_address[0]))
            self._json(200, st)
        except ValueError as e:
            self._json(409, dict(error=str(e)))

    def _dispatch_api_method(self, method):
        self.close_connection = True
        path = self.path.split("?", 1)[0]
        q = {}
        if "?" in self.path:
            for kv in self.path.split("?", 1)[1].split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1); q[k] = urllib.parse.unquote(v)
        if path.startswith("/api/v1/"):
            API1.handle_api_v1(self, method, path, q); return
        self._send(405, "method not allowed\n", "text/plain")

    def do_PUT(self): self._dispatch_api_method("PUT")
    def do_DELETE(self): self._dispatch_api_method("DELETE")
    def do_PATCH(self): self._dispatch_api_method("PATCH")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(bind=None, port=None, state_dir=None, cam_root=None, partial_dir=None,
                  chime_dir=None, trash_dir=None, start_live=True):
    global LIVE, NAS_BASE, PI
    bind = bind if bind is not None else CFG.web_bind()
    port = int(port if port is not None else CFG.web_port())
    state_dir = state_dir or CFG.state_dir()
    cam_root = cam_root or CFG.teslacam_dir()
    partial_dir = partial_dir or CFG.partial_dir()
    chime_dir = chime_dir or CFG.chime_dir()
    trash_dir = trash_dir or CFG.trash_dir()
    os.makedirs(state_dir, exist_ok=True)
    NAS_BASE = state_dir
    PI = CFG.pi_ip()
    CAM.set_root(cam_root)
    MG.set_roots(cam_root, trash_dir)
    CH.CHIME_DIR = chime_dir
    CH.STATE_DIR = os.path.join(state_dir, "chime")
    CX.BASE = state_dir
    TM.set_cache(os.path.join(state_dir, "telemetry"))
    srv = Server((bind, port), H)
    srv.state_dir = state_dir
    srv.cam_root = cam_root
    srv.partial_dir = partial_dir
    srv.trash_dir = trash_dir
    srv.build_summary_fn = build
    srv.src = Source("local", "", state_dir)
    if start_live:
        LIVE = LV.LiveMon(state_dir, partial_dir=partial_dir)
        LIVE.start()
    else:
        LIVE = None
    srv.hub = Hub(srv.src)
    srv.control = CTRL.ControlStore(state_dir, on_change=srv.hub.notify_control)
    return srv


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bind", default=CFG.web_bind())
    ap.add_argument("--port", type=int, default=CFG.web_port())
    ap.add_argument("--state-dir", default=CFG.state_dir())
    ap.add_argument("--cam-root", default=CFG.teslacam_dir())
    ap.add_argument("--partial-dir", default=CFG.partial_dir())
    ap.add_argument("--chime-dir", default=CFG.chime_dir())
    ap.add_argument("--trash-dir", default=CFG.trash_dir())
    o = ap.parse_args()
    if not CFG.api_token():
        sys.stderr.write("WARNING: API_TOKEN is empty; /api/v1/* endpoints are running without Bearer auth (dev mode)\n")
    srv = create_server(
        bind=o.bind, port=o.port, state_dir=o.state_dir, cam_root=o.cam_root,
        partial_dir=o.partial_dir, chime_dir=o.chime_dir, trash_dir=o.trash_dir, start_live=True,
    )
    print("teslausb-server web+api on http://%s:%d/  (state=%s, cam=%s)" % (o.bind, o.port, o.state_dir, o.cam_root), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.control.close()
        srv.server_close()



# ---------------------------------------------------------------- Phase 1: 4-tab pages (總覽 / 影片 / 診斷 / 設定)
PAGE_CSS = """
.hero .badge{font-size:13px;padding:4px 11px}
.hero .badge i{width:8px;height:8px}
.strip{display:flex;align-items:stretch;gap:8px;margin:0 0 14px}
.strip .dots{flex:1;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;min-width:0}
.dot{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:10px 12px;min-width:0;display:flex;flex-direction:column;gap:4px;text-decoration:none;color:inherit}
.dot .k{font-size:11.5px;letter-spacing:.3px}
.dot .st{display:flex;align-items:center;gap:7px;font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dot .st i{width:9px;height:9px;border-radius:50%;background:var(--mut);flex:none}
.dot.on .st{color:var(--txt)}.dot.on .st i{background:var(--ok);box-shadow:0 0 0 3px color-mix(in srgb,var(--ok) 22%,transparent)}
.dot.off .st{color:var(--bad)}.dot.off .st i{background:var(--bad)}
.dot .x{font-size:11.5px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pbtn2{flex:none;min-width:76px;border-radius:16px;border:1px solid var(--line);background:var(--panel);color:var(--txt);font-size:13px;font-weight:600;cursor:pointer;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;padding:8px 12px;touch-action:manipulation}
.pbtn2 .gi{font-size:17px;line-height:1}
.pbtn2.paused{border-color:color-mix(in srgb,var(--warn) 60%,transparent);color:var(--warn)}
.live{background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:18px 18px 16px;margin-bottom:14px}
.live .lh{display:flex;align-items:center;justify-content:space-between;gap:10px}
.live .lh .k{font-size:12px}
.live .big{font-size:40px;font-weight:700;letter-spacing:-1px;line-height:1.1;margin:6px 0 2px;font-variant-numeric:tabular-nums}
.live .big small{font-size:16px;font-weight:500;color:var(--mut);letter-spacing:0;margin-left:4px}
.live .idle{font-size:22px;font-weight:600;margin:6px 0 2px}
.live .sub2{color:var(--mut);font-size:13px}
.live .pbar{height:8px;border-radius:5px;margin:14px 0 6px}
.live .tiles{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:14px;border-top:1px solid var(--line);padding-top:12px}
.live .tiles .v{font-size:16px}
.live .cur{margin-top:12px;font-size:12.5px;color:var(--mut);word-break:break-all}
.live h2{display:none}
.kpis{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
@media (min-width:720px){.kpis{grid-template-columns:repeat(4,minmax(0,1fr))}}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:14px 16px}
.kpi .k{font-size:12px}
.kpi .v{font-size:26px;font-weight:700;letter-spacing:-.5px;margin-top:4px;font-variant-numeric:tabular-nums}
.kpi .v small{font-size:13px;font-weight:500;color:var(--mut);margin-left:3px}
.kpi .x{font-size:12px;color:var(--mut);margin-top:2px}
.sect{display:flex;align-items:baseline;justify-content:space-between;margin:26px 0 8px}
.sect h2{margin:0}
.sect a{color:var(--accent);text-decoration:none;font-size:13px}
.jump{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:14px}
.jump a{display:flex;align-items:center;justify-content:space-between;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px 16px;color:var(--txt);text-decoration:none;min-height:56px;font-weight:600}
.jump a span.x{display:block;font-weight:400;color:var(--mut);font-size:12px;margin-top:2px}
.jump a:after{content:'›';color:var(--mut);font-size:22px;line-height:1}
.spark{display:flex;align-items:flex-end;gap:6px;height:72px;margin-top:6px}
.spark div{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;gap:4px;height:100%;min-width:0}
.spark i{display:block;width:100%;max-width:34px;border-radius:5px 5px 2px 2px;background:var(--accent);opacity:.85;min-height:2px}
.spark small{font-size:10px;color:var(--mut);white-space:nowrap}
.steps{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin:4px 0 2px}
.step{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:10px 8px;text-align:center;min-width:0}
.step .n{width:26px;height:26px;border-radius:50%;margin:0 auto 6px;display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:700;background:var(--panel2);color:var(--mut)}
.step.ok .n{background:color-mix(in srgb,var(--ok) 20%,transparent);color:var(--ok)}
.step.bad{border-color:color-mix(in srgb,var(--bad) 60%,transparent)}.step.bad .n{background:color-mix(in srgb,var(--bad) 20%,transparent);color:var(--bad)}
.step .l{font-size:11.5px;color:var(--txt);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.step .t{font-size:10.5px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.seg{display:inline-flex;padding:3px;border-radius:11px;background:var(--panel);border:1px solid var(--line);gap:2px}
.seg a{color:var(--mut);text-decoration:none;padding:6px 14px;border-radius:8px;font-size:13px;font-weight:500;min-height:34px;display:inline-flex;align-items:center}
.seg a.on{background:var(--panel2);color:var(--txt)}
.banner-bad{background:color-mix(in srgb,var(--bad) 12%,var(--panel));border:1px solid color-mix(in srgb,var(--bad) 40%,transparent);border-radius:16px;padding:12px 16px;margin:12px 0}
.banner-bad b{color:var(--bad)}
.kv{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
@media (min-width:720px){.kv{grid-template-columns:repeat(4,minmax(0,1fr))}}
.kv .panel{padding:12px 14px}
.kv .v{font-size:16px}
.setlist{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden}
.setrow{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line);min-height:52px}
.setrow:last-child{border-bottom:0}
.setrow .lbl{font-size:15px}
.setrow .lbl small{display:block;color:var(--mut);font-size:12px}
.btn{appearance:none;border:1px solid var(--line);background:var(--panel2);color:var(--txt);border-radius:12px;padding:0 14px;min-height:40px;font-size:14px;font-weight:600;cursor:pointer;touch-action:manipulation;white-space:nowrap}
.btn.primary{background:var(--accent2);border-color:var(--accent2);color:#fff}
.btn.danger{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 45%,transparent);background:transparent}
.btnrow{display:flex;gap:8px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;font-weight:600;padding:3px 10px;border-radius:999px;background:var(--panel2);color:var(--mut)}
.pill.ok{color:var(--ok)}.pill.warn{color:var(--warn)}.pill.bad{color:var(--bad)}
.storage .srow{font-size:14px}
@media (max-width:420px){.dot{padding:9px 9px}.dot .st{font-size:14px}.pbtn2{min-width:64px;padding:8px 8px}.live .big{font-size:34px}.step .l{font-size:11px}}
"""


def _tri(v):
    return "on" if v is True else ("off" if v is False else "")


def _tri_txt(v, on="在線", off="離線"):
    return on if v is True else (off if v is False else "未知")


def daemon_live(ctrl):
    """Live status derived ONLY from the long-running teslausb-daemon connection to this NAS server.
    Returns (daemon_connected, tailscale_live) as True/False, or (None, None) when there is no control store."""
    if ctrl is None:
        return None, None
    ds = ctrl.get_daemon_status()
    if not isinstance(ds, dict):
        return None, None
    dc = bool(ds.get("connected"))
    if not dc:
        return False, False          # never trust a stale tailscale_online from an old heartbeat
    t = ds.get("tailscale_online")
    return True, (True if t is None else bool(t))   # daemon reached the NAS over Tailscale


def status_strip(data, ctrl):
    ds = (ctrl.get_daemon_status() if ctrl is not None else None) or {}
    paused = bool(ctrl.get_pause().get("paused")) if ctrl is not None else False
    dc, ts = daemon_live(ctrl)
    if ctrl is None or dc is None:
        pi = ts = data["online"]
        nas = None
    else:
        pi = dc
        nas = dc                     # the daemon's live connection to the NAS IS the Pi -> NAS link
    live = dc is True
    last = ds.get("last_seen")
    pi_x = ("回報 %s" % ago(last)) if last else ""
    meta = data.get("ts_meta") or {}
    ts_x = (meta.get("hostname") or ds.get("tailscale_hostname") or "") if (live or ctrl is None) else ""
    nas_x = (ds.get("current_ssid") or "") if live else ""
    cells = []
    for label, val, extra, href in (("Pi", pi, pi_x, "/diagnostics"), ("Tailscale", ts, ts_x, "/diagnostics"),
                                    ("Server", nas, nas_x, "/diagnostics")):
        cells.append("<a class='dot %s' href='%s'><span class='k'>%s</span><span class='st'><i></i>%s</span>%s</a>" % (
            _tri(val), href, label, _tri_txt(val, "已連線" if label == "Server" else "線上", "未連線" if label == "Server" else "離線"),
            ("<span class='x'>%s</span>" % esc(extra)) if extra else ""))
    btn = ("<button type='button' class='pbtn2%s' id='pausebtn' data-paused='%d' onclick='ovTogglePause(this)'>"
           "<span class='gi'>%s</span><span>%s</span></button>" % (
               " paused" if paused else "", 1 if paused else 0, "▶" if paused else "❚❚", "恢復" if paused else "暫停"))
    return "<div class='strip'><div class='dots'>%s</div>%s</div>" % ("".join(cells), btn if ctrl is not None else "")


def live_files_txt(v):
    """File count of the live transfer: 「已傳 X / Y 檔」 when the Pi sent a plan with files, else 「已傳 X 檔」 (never 「0 / 0」)."""
    done = int(v.get("done_files") or 0)
    total = v.get("planned_files")
    if total is not None and int(total) > 0:
        return "已傳 %d / %d 檔" % (min(done, int(total)), int(total))
    return "已傳 %d 檔" % done


def _session_files_txt(s):
    """Transfer summary of a connection session; an ongoing session whose transfer has a plan shows 「已傳 X / Y 檔」."""
    tr = s.get("transfer") or {}
    base = tr.get("summary") or "—"
    total = tr.get("planned_files")
    if not s.get("ongoing") or not total or int(total) <= 0:
        return base
    files = int(tr.get("files") or 0)
    done = int(tr["planned_done_files"]) if tr.get("planned_done_files") is not None else files
    done = min(done, int(total))
    fc = "已傳 %d / %d 檔" % (done, int(total))
    m = re.match(r"已傳 \d+ 檔", base)
    if files > 0 and m:
        return fc + base[m.end():]
    if files == 0:
        return base + " · " + fc if base not in ("—", "") else fc
    return base


def live_card(v, data):
    hm = lambda t: time.strftime("%H:%M", time.localtime(t)) if t else "-"
    ss = data["sessions"]
    last = ss[-1] if ss else None
    if not v or v.get("state") == "done":
        sub = ""
        if last:
            sub = "上次 %s · %s · %s" % (fmt_short(last["end"] or last["start"]), R.hb(last["bytes"]), speed_txt(last["speed"]))
        chip = "<span class='pill ok'>閒置</span>" if v else "<span class='pill'>尚無紀錄</span>"
        return ("<div class='live' id='livecard'><div class='lh'><span class='k'>傳輸</span>%s</div>"
                "<div class='idle'>目前沒有上傳</div><div class='sub2'>%s</div></div>" % (chip, esc(sub)))
    st = v["state"]
    if st == "running":
        chip = "<span class='pill' style='color:var(--accent)'>● 傳輸中</span>"
        big = "<div class='big'>%.2f<small>MB/s</small></div>" % v["rate_MBps"]
        sub = "平均 %s" % (("%.2f MB/s" % v["avg_MBps"]) if v["avg_MBps"] else "-")
    elif st == "stalled":
        chip = "<span class='pill warn'>停滯</span>"
        big = "<div class='big'>0<small>MB/s</small></div>"
        sub = "%s 起沒有新資料" % hm(v["last_data_at"])
    else:
        chip = "<span class='pill bad'>中斷</span>"
        big = "<div class='big'>—</div>"
        sub = "最後收到資料 %s" % hm(v["last_data_at"])
    h = ["<div class='live' id='livecard'><div class='lh'><span class='k'>傳輸 · 本次開始 %s</span>%s</div>%s<div class='sub2'>%s</div>" % (
        esc(hm(v["session_start"])), chip, big, esc(sub))]
    if v["planned_files"] is not None:
        cls = "bad" if st == "interrupted" else "run"
        h.append("<div class='pbar %s'><i style='width:%.1f%%'></i></div><div class='sub2'>%.0f%% · 已傳 %s / %s · <span class='fc'>%s</span></div>" % (
            cls, v["pct_bytes"], v["pct_bytes"], esc(R.hb(v["done_bytes"])), esc(R.hb(v["planned_bytes"])), esc(live_files_txt(v))))
        h.append("<div class='tiles'><div><div class='k'>預計</div><div class='v'>%d 個事件</div></div>"
                 "<div><div class='k'>已完成</div><div class='v'>%d 個事件</div></div>"
                 "<div><div class='k'>未完成</div><div class='v'>%d 個事件</div></div></div>" % (
                     v["planned_events"], v["done_events"], v["remaining_events"]))
    else:
        h.append("<div class='sub2 fc'>%s · %s</div>" % (esc(live_files_txt(v)), esc(R.hb(v["done_bytes"]))))
        h.append("<div class='tiles'><div><div class='k'>已傳完</div><div class='v'>%d 檔</div></div>"
                 "<div><div class='k'>資料量</div><div class='v'>%s</div></div><div></div></div>" % (v["done_files"], esc(R.hb(v["done_bytes"]))))
    cur = v.get("current")
    if cur and st in ("running", "stalled"):
        h.append("<div class='cur'>%s%s</div>" % (esc(cur["name"]), (" · %.0f%%" % cur["pct"]) if cur.get("pct") is not None else ""))
    h.append("</div>")
    return "".join(h)


def _clip_counts():
    try:
        evs = CAM.list_events()
    except Exception:
        return None
    today = time.strftime("%Y-%m-%d")
    wk = time.time() - 7 * 86400
    t_n = w_n = 0
    t_b = w_b = 0
    for e in evs:
        b = e.get("segments") or 0
        if time.strftime("%Y-%m-%d", time.localtime(e["start"])) == today:
            t_n += 1; t_b += b
        if e["start"] >= wk:
            w_n += 1; w_b += b
    return dict(today=t_n, week=w_n, today_b=t_b, week_b=w_b, total=len(evs))


def overview_html(data, days, n, ctrl=None):
    daily = data["daily"]
    h = []
    if data["error"]:
        h.append('<div class="err">資料來源異常：%s</div>' % esc(data["error"]))
    h.append(status_strip(data, ctrl))
    h.append("<div id='livepanel'>%s</div>" % live_card(data.get("live"), data))
    keys = list(daily.keys())
    today = daily[keys[-1]] if keys else [0, 0, 0, 0, 0, 0]
    wk = [0, 0, 0, 0]
    for d in keys[-7:]:
        t = daily[d]
        wk = [wk[0] + t[0], wk[1] + t[1], wk[2] + t[2], wk[3] + t[3]]
    cc = _clip_counts()
    h.append("<div class='sect'><h2>摘要</h2><a href='/cam'>影片 ›</a></div><div class='kpis'>")
    if cc:
        h.append("<div class='kpi'><div class='k'>今日影片</div><div class='v'>%d<small>個事件</small></div><div class='x'>%s</div></div>" % (cc["today"], ("%d 段" % cc["today_b"]) if cc["today_b"] else "&nbsp;"))
        h.append("<div class='kpi'><div class='k'>近 7 日影片</div><div class='v'>%d<small>個事件</small></div><div class='x'>%s</div></div>" % (cc["week"], ("%d 段" % cc["week_b"]) if cc["week_b"] else "&nbsp;"))
    h.append("<div class='kpi'><div class='k'>今日上傳</div><div class='v'>%s</div><div class='x'>%d 次 · %d 檔</div></div>" % (esc(R.hb(today[3])), today[0], today[2]))
    h.append("<div class='kpi'><div class='k'>近 7 日上傳</div><div class='v'>%s</div><div class='x'>%d 次 · %d 檔</div></div>" % (esc(R.hb(wk[3])), wk[0], wk[2]))
    h.append("</div>")
    last7 = keys[-7:]
    mx = max([daily[d][3] for d in last7] + [1])
    bars = "".join("<div><i style='height:%.0f%%' title='%s'></i><small>%s</small></div>" % (
        100.0 * daily[d][3] / mx, esc(R.hb(daily[d][3])), d[5:].replace("-", "/")) for d in last7)
    h.append("<div class='panel' style='padding:14px 16px;margin-top:10px'><div class='k'>近 7 日上傳量</div><div class='spark'>%s</div></div>" % bars)
    h.append(fold_start("recentfold", "<span class='fold-title'>最近傳輸</span>", False)
             + "<div class='panel wrap' style='padding:4px 6px'><table class='sess'><tr><th class='l'>時間</th><th>資料量</th><th>平均速度</th><th class='l'>狀態</th></tr>")
    for s in reversed(data["sessions"][-n:]):
        h.append("<tr><td class='l'>%s<div class='muted'>%s</div></td><td>%s<div class='muted'>%d 檔</div></td><td>%s</td><td class='l'>%s</td></tr>" % (
            esc(fmt_short(s["start"])), esc(hd_zh(s["dur"])), esc(R.hb(s["bytes"])), s["files"], esc(speed_txt(s["speed"])), status_chip(s["status"])))
    if not data["sessions"]:
        h.append("<tr><td colspan='4' class='l muted'>尚無紀錄</td></tr>")
    h.append("</table></div>" + FOLD_END)
    h.append("<div class='jump'><a href='/cam'><span>影片<span class='x'>%s</span></span></a>"
             "<a href='/diagnostics'><span>連線診斷<span class='x'>%s</span></span></a></div>" % (
                 ("%d 個事件" % cc["total"]) if cc else "行車紀錄", _diag_hint(ctrl)))
    return "".join(h)


def _diag_hint(ctrl):
    if ctrl is None:
        return "連線紀錄"
    s = ctrl.get_connectivity_summary()
    le = s.get("last_error")
    if le:
        return "上次斷線：%s · %s" % (FAILED_STEP_ZH.get(le.get("failed_step") or "unknown", "未知步驟"), _fmt_ts_sec(le.get("ts_epoch")))
    return "無斷線紀錄"


OV_JS = """
function ovTogglePause(b){
  var paused=b.getAttribute('data-paused')==='1';
  if(!paused&&!window.confirm('暫停上傳？下次 Pi 連線時也不會上傳，直到恢復。'))return;
  b.disabled=true;
  fetch('/web/control/pause',{method:'POST',headers:{'Content-Type':'application/json','X-TeslaUSB-UI':'1'},body:JSON.stringify({paused:!paused})})
   .then(function(r){return r.json().then(function(d){return [r.ok,d]})})
   .then(function(x){b.disabled=false; if(!x[0]){alert('失敗：'+(x[1].error||'unknown'));return}
     var p=!!(x[1].pause&&x[1].pause.paused); b.setAttribute('data-paused',p?'1':'0'); b.classList.toggle('paused',p);
     b.innerHTML="<span class='gi'>"+(p?'▶':'❚❚')+"</span><span>"+(p?'恢復':'暫停')+"</span>";})
   .catch(function(e){b.disabled=false; alert('連線錯誤：'+e)});
}
"""

HELP_OVERVIEW = (
    "<h3>狀態</h3><p><b>Pi 已上線</b>：Pi 上的 daemon 目前已連上 Server（代表 Wi-Fi、Tailscale 與 Server 連線都正常）。<b>Pi 離線</b>：daemon 目前沒有連上 Server；連不上期間各階段的狀態與錯誤由 Pi 記錄，下次連線時回報，可在「診斷」查看。</p>"
    "<h3>暫停 / 恢復</h3><p>暫停後，Pi 下次連線也不會上傳，直到按「恢復」。立即中斷與重啟在「設定 → 上傳控制」。</p>"
    "<h3>傳輸</h3><p>速度與進度由 Server 直接量測並即時推送；斷線時自動重連，備援每 3–10 秒輪詢。</p>"
    "<h3>統計定義</h3><p>平均速度 = 上傳位元組 ÷ 實際傳資料的 rsync 連線時間；1 MB = 1048576 bytes。檔案數與資料量只算完整傳完的檔案。"
    "事件 = 一個 SentryClips 或 SavedClips 事件資料夾。時間為台北時間。資料來源：%s。</p>"
)


def overview_shell_page(src_obj=None, days=14, n=20):
    stamp = "<span class='pulse' id='pulse'></span><span id='stamp'>載入中…</span>"
    qs = "?days=%d&n=%d" % (int(days), int(n)) if (int(days) != 14 or int(n) != 20) else ""
    origin = ("本機 " + src_obj.base) if (src_obj is not None and src_obj.mode == "local") else (getattr(src_obj, "ssh_host", "Server") if src_obj is not None else "Server")
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
           "<title>TeslaUSB 監控</title><style>%s</style></head><body><main>"
           "<header class='top'></header>"
           "<div id='live' data-src='/fragment/overview' data-async-url='/web/partial/overview%s' data-cache-key='overview'>%s</div>"
           "</main><script>%s</script></body></html>") % (
        CSS + MG.STORAGE_CSS + CONTROL_CSS + PAGE_CSS + RESTART_CSS, qs, UI.skeleton_overview(), JS + CONTROL_JS + OV_JS + RESTART_JS)
    return UI.decorate(doc, "home", "總覽", HELP_OVERVIEW % esc(origin), subtitle_html=stamp)


def overview_page(data, days, n, local=False, ctrl=None):
    stamp = "<span class='pulse' id='pulse'></span><span id='stamp'>更新於 %s</span>" % esc(time.strftime("%H:%M:%S"))
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
           "<title>TeslaUSB 監控</title><style>%s</style></head><body><main>"
           "<header class='top'></header>"
           "<div id='live' data-src='/fragment/overview'>%s</div>"
           "</main><script>%s</script></body></html>") % (
        CSS + MG.STORAGE_CSS + CONTROL_CSS + PAGE_CSS + RESTART_CSS, overview_html(data, days, n, ctrl), JS + CONTROL_JS + OV_JS + RESTART_JS)
    return UI.decorate(doc, "home", "總覽", HELP_OVERVIEW % esc(data["origin"]), subtitle_html=stamp)



def _ago_sec(t):
    return ago(t) if t else "尚無紀錄"


def diagnostics_html(data, ctrl, level="basic"):
    lvl = "advanced" if level == "advanced" else "basic"
    h = []
    ds = ctrl.get_daemon_status() if ctrl is not None else {}
    summ = ctrl.get_connectivity_summary() if ctrl is not None else {}
    ms = summ.get("milestones") or {}
    le = summ.get("last_error")
    failed = (le or {}).get("failed_step")
    order = [("ssid_scan", "掃描 SSID"), ("ssid_connected", "連上 Wi-Fi"), ("tailscale_connected", "連上 Tailscale"), ("nas_connected", "連上 Server")]
    steps = []
    for key, label in order:
        m = ms.get(key) or {}
        steps.append([key, label, m.get("ts_epoch"), m, "ok" if m.get("ts_epoch") else ""])
    nas_t = (ms.get("nas_connected") or {}).get("ts_epoch") or 0
    if le and (le.get("ts_epoch") or 0) >= nas_t:
        for s in steps:
            if s[0] == failed:
                s[4] = "bad"
    h.append("<div class='sect'><h2>最近連線流程</h2></div><div class='steps'>")
    for i, s in enumerate(steps):
        extra = ""
        if s[3].get("rssi_dbm") is not None and s[0] in ("ssid_scan", "ssid_connected"):
            extra = "%d dBm" % int(s[3]["rssi_dbm"])
        elif s[2]:
            extra = _fmt_ts_sec(s[2])[6:]
        h.append("<div class='step %s'><div class='n'>%s</div><div class='l'>%s</div><div class='t'>%s</div></div>" % (
            s[4], "✕" if s[4] == "bad" else str(i + 1), s[1], esc(extra or "—")))
    h.append("</div>")
    if le:
        fstep = FAILED_STEP_ZH.get(failed or "unknown", failed or "未知步驟")
        parts = [_fmt_ts_sec(le.get("ts_epoch"))]
        if le.get("ssid"):
            parts.append(str(le["ssid"]))
        if le.get("rssi_dbm") is not None:
            parts.append("%d dBm" % int(le["rssi_dbm"]))
        if le.get("error"):
            parts.append(str(le["error"]))
        bcat = categorize_conn(le)[0]
        bdet = "".join("<div>%s</div>" % esc(_redact_ips(x)) for x in parts[1:])
        if le.get("detail") and le.get("detail") != le.get("error"):
            bdet += "<div>%s</div>" % esc(_redact_ips(le["detail"]))
        h.append("<details class='banner-bad banner-d'><summary><b>上次斷線步驟：%s</b> · %s <span class='muted'>%s</span></summary><div class='ld'>%s</div></details>"
                 % (esc(fstep), esc(bcat), esc(parts[0]), bdet or "<div>-</div>"))

    meta = data.get("ts_meta") or {}
    dc, ts_live = daemon_live(ctrl)
    on = data["online"] if dc is None else ts_live
    rows = [
        ("Pi daemon", _tri_txt(dc, "線上", "離線") if dc is not None else "-"),
        ("Tailscale", _tri_txt(on)),
        ("Wi-Fi", ds.get("current_ssid") or "-"),
        ("訊號", ("%s dBm" % ds["signal_dbm"]) if ds.get("signal_dbm") is not None else "-"),
        ("最後回報", _ago_sec(ds.get("last_seen"))),
        ("主機名稱", meta.get("hostname") or ds.get("tailscale_hostname") or "-"),
        ("Tailscale 狀態", meta.get("state") or ds.get("tailscale_state") or "-"),
        ("DERP", meta.get("derp") or ds.get("tailscale_derp") or "-"),
    ]
    h.append("<div class='sect'><h2>Pi 連線</h2></div><div class='kv'>")
    for k, v in rows:
        h.append("<div class='panel'><div class='k'>%s</div><div class='v'>%s</div></div>" % (esc(k), esc(v)))
    h.append("</div>")

    counts = summ.get("counts") or {}
    h.append("<div class='sect'><h2>連線紀錄</h2><div class='seg'>"
             "<a href='/diagnostics?level=basic'%s>基本</a><a href='/diagnostics?level=advanced'%s>進階</a></div></div>" % (
                 " class='on'" if lvl == "basic" else "",
                 " class='on'" if lvl == "advanced" else ""))
    if lvl == "basic":
        try:
            log = session_cards_html(CS.collect(ctrl, data))
        except Exception as e:
            log = "<div class='panel muted'>連線階段讀取失敗：%s</div>" % esc(e)
    else:
        log = diag_log_html(data, ctrl, lvl)
    log = re.sub(r"<div class='ctrl-head'.*?</div></div>", "", log, count=1, flags=re.S)
    h.append(log or "<div class='panel muted'>尚無紀錄</div>")

    try:
        w = wifi_entries_html(wifi_entries_for(data, ctrl))
    except Exception as e:
        w = "<div class='panel muted'>Wi-Fi 紀錄讀取失敗：%s</div>" % esc(e)
    h.append("<div class='sect'><h2>Wi-Fi 訊號紀錄</h2></div>" + w)
    return "".join(h)


HELP_DIAG = ("<h3>5 步驟</h3><ol><li>掃描 SSID（含訊號強度）</li><li>連上 Wi-Fi</li><li>連上 Tailscale</li><li>連上 Server</li><li>錯誤：標示失敗的步驟</li></ol>"
             "<p><b>基本</b>只列出主要步驟；<b>進階</b>另外包含訊號更新、掃描明細、重試等完整明細。</p>"
             "<h3>連線階段（基本）</h3><p>每次 Pi 連線算一個階段。新階段從斷線、休眠或超過 5 分鐘沒有活動後的下一次連線開始。卡片顯示整體連線結果、時間、Wi-Fi 與傳輸摘要；點卡片看細節與事件時間軸。</p>"
             "<p>結束原因：<b>連線中</b>目前仍連線；<b>同步完成</b>正常結束且有傳檔；<b>無檔案待傳</b>正常結束且沒有檔案；<b>Wi-Fi 斷線（車子移動）</b>Pi 仍開著但 Wi-Fi 斷了；<b>Tailscale 問題</b>／<b>Server 問題</b>該階段失敗或中途斷線；<b>Pi 休眠／斷電</b>車子休眠或斷電；<b>傳輸中斷</b>上傳途中中斷且沒有更明確的原因。</p>"
             "<h3>時間條</h3><p>連線階段卡片的橫條：<b>長度</b>代表連線時長（相對於清單中最長的階段），<b>顏色</b>代表傳輸速度：<b>綠</b>高速（≥ 2 MB/s）、<b>藍</b>中速（0.5～2 MB/s）、<b>橘</b>低速（＜ 0.5 MB/s）、<b>灰藍</b>無檔案待傳、<b>紅</b>某個連線階段失敗或傳輸中斷。</p>"
             "<p>Wi-Fi 訊號紀錄卡片的橫條：<b>長度</b>代表連上區間的時長（掃描紀錄為最短），<b>顏色</b>代表訊號強度：<b>綠</b>強（≥ -65 dBm）、<b>藍</b>中等（-66～-75 dBm）、<b>橘</b>弱（-76～-84 dBm）、<b>紅</b>很弱（≤ -85 dBm）或掃到但連不上、<b>灰藍</b>無訊號資料。</p>"
             "<h3>連線結果</h3><p>每張連線階段卡片只顯示一個整體結果：<b>連線中</b>、<b>傳輸完成</b>、<b>無檔案待傳</b>；只有某個階段失敗且因此無法開始傳輸或中斷傳輸時，才顯示 <b>Wi-Fi 連線失敗</b>／<b>Tailscale 連線失敗</b>／<b>Server 連線失敗</b>／<b>傳輸中斷</b>，點卡片可看失敗階段與原因。上方可切換 <b>今天</b>、<b>近 7 日</b>、<b>全部</b>，摘要數字會一起更新。</p>"
             "<h3>Wi-Fi 訊號紀錄</h3><p>只列出三種：<b>連上區間</b>（連上某個 Wi-Fi 的起訖時間、時長與訊號）、<b>掃到設定 SSID</b>（掃到已設定的 Wi-Fi）、<b>掃到但連不上</b>（掃到已設定的 Wi-Fi 但沒有連上）。沒有掃到已設定 Wi-Fi 的掃描不列出。設定的 SSID 預設為 Pi 曾經連上的 SSID，也可用伺服器環境變數 CONFIGURED_SSIDS 指定。</p><p>連線階段與 Wi-Fi 紀錄預設只顯示最近 5 筆，其餘在「顯示更早的紀錄」展開。</p><p>Pi 每 15 秒檢查一次 Wi-Fi，SSID 或 Server 連線狀態改變時記一筆，平常每 5 分鐘記一次；紀錄在 Pi 下次連上 Server 時帶回。時間是 Pi 的時鐘。</p>")


RESTART_CSS = """
.rtbtn{flex:none;min-width:76px;border-radius:16px;border:1px solid color-mix(in srgb,var(--accent) 45%,var(--line));background:color-mix(in srgb,var(--accent) 14%,var(--panel));color:var(--txt);font-size:13px;font-weight:600;cursor:pointer;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;padding:8px 12px;touch-action:manipulation}
.rtbtn .gi{font-size:17px;line-height:1}
.rtbtn:disabled{opacity:.45;cursor:not-allowed}
.rtbtn.attn{border-color:color-mix(in srgb,var(--warn) 70%,transparent);box-shadow:0 0 0 3px color-mix(in srgb,var(--warn) 18%,transparent)}
.rtbtn.compact{flex-direction:row;min-width:0;padding:5px 11px;border-radius:999px;font-size:12.5px;gap:5px}
.rtbtn.compact .gi{font-size:14px}
.rt-msg{margin:8px 2px 0;font-size:12.5px;color:var(--mut)}
.rt-msg.ok{color:var(--ok)}.rt-msg.bad{color:var(--bad)}
.rt-bar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:8px 0 2px}
.rt-bar .rt-msg{margin:0}
"""

RESTART_JS = r"""(function(){
var busy=false, pendingId=null, pendingSince=0, timer=null, msgText='', msgCls='';
function btns(){return Array.prototype.slice.call(document.querySelectorAll('.rtbtn'));}
function showMsg(){Array.prototype.forEach.call(document.querySelectorAll('.rt-msg'),function(m){m.textContent=msgText;m.className='rt-msg'+(msgCls?' '+msgCls:'');m.hidden=!msgText;});}
function setMsg(t,c){msgText=t||'';msgCls=c||'';showMsg();}
function apply(){
  showMsg();
  if(!busy&&!pendingId)return;
  btns().forEach(function(b){b.disabled=true;});
}
window.rtApply=apply;
function stopPoll(){if(timer){clearInterval(timer);timer=null;}pendingId=null;}
function finish(t,c){stopPoll();busy=false;setMsg(t,c);setTimeout(function(){btns().forEach(function(b){ if(b.getAttribute('data-avail')==='1')b.disabled=false;});},1500);}
function poll(){
  if(!pendingId)return;
  fetch('/web/control/restart-transfer?id='+encodeURIComponent(pendingId),{cache:'no-store'}).then(function(r){return r.json();}).then(function(d){
    var c=d.command||{};
    var uploading=(d.upload_state==='uploading')||d.live_uploading;
    if(c.status==='failed'){var res=c.result||{};finish('Pi 無法重啟傳輸：'+(res.message||res.error||'未知原因'),'bad');return;}
    if(c.status==='acked'){
      if(uploading){finish('傳輸已重新開始','ok');return;}
      setMsg('Pi 已收到指令，正在重新開始傳輸…','');
      if(Date.now()-pendingSince>90000){finish('Pi 已收到指令；若沒有開始傳輸，請查看診斷頁紀錄','');}
      return;
    }
    setMsg('已送出重啟傳輸指令，等待 Pi 回應…','');
    if(Date.now()-pendingSince>120000){finish('Pi 尚未回應重啟傳輸指令，請確認 Pi 是否在線','bad');}
  }).catch(function(){});
}
document.addEventListener('click',function(ev){
  var b=ev.target&&ev.target.closest?ev.target.closest('.rtbtn'):null;
  if(!b)return;
  ev.preventDefault();
  if(busy||pendingId||b.disabled)return;
  busy=true; btns().forEach(function(x){x.disabled=true;});
  setMsg('已送出重啟傳輸指令…','');
  fetch('/web/control/restart-transfer',{method:'POST',headers:{'Content-Type':'application/json','X-TeslaUSB-UI':'1'},body:'{}'})
   .then(function(r){return r.json().then(function(d){return [r.ok,d];});})
   .then(function(x){
     var d=x[1]||{};
     if(!x[0]||!d.ok){finish(d.message||('失敗：'+(d.error||'unknown')),'bad');return;}
     pendingId=d.command&&d.command.id; pendingSince=Date.now();
     setMsg('已送出重啟傳輸指令，等待 Pi 回應…','');
     if(timer)clearInterval(timer); timer=setInterval(poll,2000); poll();
   }).catch(function(e){finish('連線錯誤：'+e,'bad');});
});
})();
"""


def restart_transfer_button_html(ctrl, data=None, compact=False, sessions=None):
    if ctrl is None:
        return ""
    ds = ctrl.get_daemon_status() or {}
    online = bool(ds.get("connected"))
    uploading = ds.get("upload_state") == "uploading"
    v = (data or {}).get("live") if isinstance(data, dict) else None
    if v and v.get("state") in ("running", "stalled"):
        uploading = True
    paused = bool(ctrl.get_pause().get("paused"))
    avail = online and not uploading and not paused
    why = "" if avail else ("Pi 離線" if not online else ("傳輸中" if uploading else "上傳已暫停"))
    attn = False
    if avail and sessions:
        try:
            attn = session_status(sessions[0])[2] in ("bad", "warn") or sessions[0].get("outcome") in ("failed", "pending")
        except Exception:
            attn = False
    cls = "rtbtn" + (" compact" if compact else "") + (" attn" if attn else "")
    label = "重啟傳輸"
    title = "讓 Pi 立即重新開始一輪傳輸（不必等待 Wi-Fi 斷線重連）" if avail else ("無法重啟傳輸：" + why)
    return ("<button type='button' class='%s' data-avail='%d'%s title='%s' aria-label='%s'>"
            "<span class='gi'>↻</span><span>%s</span></button>" % (
                cls, 1 if avail else 0, "" if avail else " disabled", esc(title), label, label))


def diagnostics_shell_page(level="basic"):
    lvl = "advanced" if level == "advanced" else "basic"
    qs = "?level=advanced" if lvl == "advanced" else ""
    ck = "diagnostics_adv" if lvl == "advanced" else "diagnostics"
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
           "<title>診斷 · TeslaUSB</title><style>%s</style></head><body><main><header class='top'></header>"
           "<div id='diag-body' data-async-url='/web/partial/diagnostics%s' data-cache-key='%s'>%s</div>"
           "</main><script>%s</script></body></html>") % (
        CSS + MG.STORAGE_CSS + CONTROL_CSS + PAGE_CSS + LOG_CSS + SESSION_CSS + MORE_FOLD_CSS + SPEED_STATS_CSS + RESTART_CSS, qs, ck, UI.skeleton_diagnostics(), CONTROL_JS + SPEED_STATS_JS + RESTART_JS)
    return UI.decorate(doc, "diag", "診斷", HELP_DIAG)


def diagnostics_page(data, ctrl, level="basic"):
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
           "<title>診斷 · TeslaUSB</title><style>%s</style></head><body><main><header class='top'></header>%s"
           "</main><script>%s</script></body></html>") % (
        CSS + MG.STORAGE_CSS + CONTROL_CSS + PAGE_CSS + LOG_CSS + SESSION_CSS + MORE_FOLD_CSS + SPEED_STATS_CSS + RESTART_CSS, diagnostics_html(data, ctrl, level), CONTROL_JS + SPEED_STATS_JS + RESTART_JS)
    return UI.decorate(doc, "diag", "診斷", HELP_DIAG)


def _sentry_sync_badge(st):
    pi = st.get("pi") or {}
    if pi.get("in_sync"):
        return "<span class='pill ok' id='sentry-sync'>已同步到 Pi</span>"
    if pi.get("reported"):
        return "<span class='pill warn' id='sentry-sync'>待 Pi 同步</span>"
    return "<span class='pill' id='sentry-sync'>Pi 尚未回報</span>"


def sentry_settings_html(ctrl):
    if ctrl is None:
        return ""
    st = ctrl.sentry_state()
    on = bool(st.get("sentry_on_transfer"))
    pct = int(st.get("sentry_min_battery_pct", 20))
    pi = st.get("pi") or {}
    presets = "".join(
        "<button type='button' class='preset%s' data-pct='%d' onclick='sentryPreset(%d)'>%s</button>" % (
            " on" if pct == v else "", v, v, "不限制" if v == 0 else "%d%%" % v)
        for v in (0, 15, 20, 30))
    extra = []
    if pi.get("last_battery_pct") is not None:
        extra.append("上次讀到的電量 %s%%" % esc(pi.get("last_battery_pct")))
    if st.get("updated_at"):
        extra.append("更新於 %s" % esc(fmt_short(st.get("updated_at"))))
    return (
        "<div class='sect'><h2>傳輸與哨兵模式</h2>%s</div>"
        "<div class='setlist' id='sentry-card' data-on='%d' data-pct='%d'>"
        "<div class='setrow'><div class='lbl'>傳輸時開啟哨兵<small>上傳期間讓車輛保持喚醒並錄影</small></div>"
        "<label class='sw'><input type='checkbox' id='sentry-on' %s onchange='sentryToggle()' aria-label='傳輸時開啟哨兵'><span></span></label></div>"
        "<div class='setrow sentry-batt%s' id='sentry-batt-row'><div class='lbl'>電量低於此值不開哨兵<small>0%% 表示不限制</small></div>"
        "<div class='pctbox'><input type='number' id='sentry-pct' min='0' max='100' step='1' inputmode='numeric' value='%d' oninput='sentryPctInput()' aria-label='電量門檻'><span>%%</span></div></div>"
        "<div class='setrow sentry-batt%s'><div class='presets'>%s</div>"
        "<button type='button' class='btn primary' id='sentry-save' onclick='sentrySave()'>儲存</button></div>"
        "</div><div class='ctrl-msg' id='sentry-msg'>%s</div>"
    ) % (
        _sentry_sync_badge(st), 1 if on else 0, pct, "checked" if on else "",
        "" if on else " dim", pct, "" if on else " dim", presets, esc(" · ".join(extra)),
    )


SENTRY_CSS = """
.sw{position:relative;display:inline-block;width:51px;height:31px;flex:none}
.sw input{opacity:0;width:0;height:0;position:absolute}
.sw span{position:absolute;inset:0;border-radius:999px;background:var(--panel2);border:1px solid var(--line);transition:background .2s;cursor:pointer}
.sw span:before{content:'';position:absolute;width:27px;height:27px;left:1px;top:1px;border-radius:50%;background:#fff;box-shadow:0 2px 5px rgba(0,0,0,.18);transition:transform .2s}
.sw input:checked+span{background:#34C759;border-color:#34C759}
.sw input:checked+span:before{transform:translateX(20px)}
.sentry-batt.dim{opacity:.45}
.pctbox{display:flex;align-items:center;gap:4px;color:var(--mut)}
.pctbox input{width:72px;min-height:36px;border-radius:10px;border:1px solid var(--line);background:var(--panel2);color:var(--txt);font-size:16px;text-align:center;font-variant-numeric:tabular-nums}
.presets{display:flex;gap:6px;flex-wrap:wrap}
.preset{appearance:none;border:1px solid var(--line);background:var(--panel2);color:var(--txt);border-radius:999px;padding:6px 12px;font-size:13px;font-weight:600;cursor:pointer}
.preset.on{background:var(--accent2);border-color:var(--accent2);color:#fff}
"""

SENTRY_JS = """
function sentryDim(){
  var on=document.getElementById('sentry-on'); if(!on) return;
  document.querySelectorAll('.sentry-batt').forEach(function(r){ r.classList.toggle('dim', !on.checked); });
  var pct=document.getElementById('sentry-pct'); if(pct) pct.disabled=!on.checked;
  document.querySelectorAll('.preset').forEach(function(b){ b.disabled=!on.checked; });
}
function sentryToggle(){ sentryDim(); var m=document.getElementById('sentry-msg'); if(m) m.textContent='尚未儲存'; }
function sentryPctInput(){
  var v=parseInt(document.getElementById('sentry-pct').value,10);
  document.querySelectorAll('.preset').forEach(function(b){ b.classList.toggle('on', parseInt(b.getAttribute('data-pct'),10)===v); });
  var m=document.getElementById('sentry-msg'); if(m) m.textContent='尚未儲存';
}
function sentryPreset(v){ var p=document.getElementById('sentry-pct'); p.value=v; sentryPctInput(); }
function sentrySave(){
  var m=document.getElementById('sentry-msg');
  var on=document.getElementById('sentry-on').checked;
  var raw=document.getElementById('sentry-pct').value;
  var pct=parseInt(raw,10);
  if(raw===''||isNaN(pct)||pct<0||pct>100||String(pct)!==String(raw).trim()){ if(m) m.textContent='電量門檻請輸入 0–100 的整數'; return; }
  if(m) m.textContent='儲存中…';
  fetch('/web/control/sentry',{method:'POST',headers:{'Content-Type':'application/json','X-TeslaUSB-UI':'1'},
    body:JSON.stringify({sentry_on_transfer:on, sentry_min_battery_pct:pct})})
   .then(function(r){ return r.json().then(function(d){ return {ok:r.ok,d:d}; }); })
   .then(function(res){
     if(!res.ok){ if(m) m.textContent='儲存失敗：'+(res.d.error||'unknown'); return; }
     var pi=(res.d.sentry&&res.d.sentry.pi)||{};
     var b=document.getElementById('sentry-sync');
     if(b){ b.className='pill '+(pi.in_sync?'ok':'warn'); b.textContent=pi.in_sync?'已同步到 Pi':'待 Pi 同步'; }
     var v=parseInt(document.getElementById('sentry-pct').value,10);
     document.querySelectorAll('.preset').forEach(function(x){ x.classList.toggle('on', parseInt(x.getAttribute('data-pct'),10)===v); });
     if(m) m.textContent=pi.in_sync?'已儲存，已同步到 Pi':(pi.connected?'已儲存，Pi 連線中，稍後自動同步':'已儲存，Pi 下次連線時自動同步');
   }).catch(function(e){ if(m) m.textContent='連線錯誤：'+e; });
}
document.addEventListener('DOMContentLoaded', sentryDim);
"""


def upload_control_html(ctrl):
    if ctrl is None:
        return ""
    d = ctrl.get_daemon_status()
    p = ctrl.get_pause()
    cmds = ctrl.list_commands(limit=12)
    excls = ctrl.list_excludes()
    paused = bool(p.get("paused"))
    h = ["<div class='sect'><h2>上傳控制</h2><span class='pill %s'>%s</span></div>" % ("warn" if paused else "ok", "已暫停" if paused else "允許上傳")]
    h.append("<div class='setlist'><div class='setrow'><div class='lbl'>上傳<small>Pi Daemon %s</small></div>"
             "<button type='button' class='btn %s' onclick=\"ctrlSetPause(%s,false,false)\">%s</button></div>"
             "<div class='setrow'><div class='lbl'>立即動作</div><div class='btnrow'>"
             "<button type='button' class='btn danger' onclick='ctrlSetPause(true,true,false)'>立即中斷</button>"
             "<button type='button' class='btn' onclick='ctrlSetPause(false,false,true)'>立即重啟</button></div></div></div>"
             "<div class='ctrl-msg' id='ctrl-msg'></div>" % (
                 "在線" if d.get("connected") else "離線",
                 "primary" if paused else "", "false" if paused else "true", "恢復上傳" if paused else "暫停上傳"))
    rows = "".join("<tr><td><code>%s</code></td><td>%s</td><td><button class='cbtn sm' onclick=\"ctrlRemoveExclude('%s','%s')\">移除</button></td></tr>" % (
        esc(e["key"]), esc(e.get("reason") or ("含 Pi 實刪" if e.get("delete_from_pi") else "僅排除")), esc(e["category"]), esc(e["event_id"])) for e in excls)
    h.append(fold_start("f-excl", "<span>排除上傳清單（%d）</span>" % len(excls), False)
             + ("<div class='panel wrap' style='padding:4px 6px'><table class='ctrl-list'>%s</table></div>" % rows if rows else "<div class='panel muted'>目前沒有排除上傳的事件</div>") + FOLD_END)
    crows = "".join("<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
        esc(c["id"][:8]), esc(c["type"]), esc(c["status"]), esc(fmt_short(c["created_at"]))) for c in cmds)
    h.append(fold_start("f-cmds", "<span>最近指令（待處理 %d）</span>" % ctrl.pending_command_count(), False)
             + ("<div class='panel wrap' style='padding:4px 6px'><table class='ctrl-list'><tr><th>ID</th><th>指令</th><th>狀態</th><th>時間</th></tr>%s</table></div>" % crows if crows else "<div class='panel muted'>尚無指令紀錄</div>") + FOLD_END)
    return "".join(h)


HELP_SETTINGS = ("<h3>上傳控制</h3><p>「暫停上傳」會讓 Pi 下次連線也不上傳，直到恢復。「立即中斷」停止目前的上傳；「立即重啟」解除暫停並要求 Pi 重新開始。</p>"
                 "<p>排除清單中的事件不會再被上傳；移除後下次連線會重新上傳。</p>"
                 "<h3>鎖車音效</h3><p>點圓形按鈕試聽，再按「套用」。Pi 會在下次連上 Server 時下載，存檔結束後安裝。</p>"
                 "<p>把 .wav 檔放進 Server 的 TeslaLockChimes 資料夾即可。Tesla 需要 PCM 16-bit WAV、≤ 1 MB、≤ 約 5 秒；mp3 / m4a / ogg / flac 可用「轉檔並套用」。車內設定：玩具箱 → Boombox → 鎖車音效 → USB。</p>"
                 "<h3>儲存空間</h3><p>顯示 Server 上 TeslaCam 各資料夾的佔用容量與剩餘空間。刪除／垃圾桶功能目前暫停開放。</p>")


def settings_body_html(local, ctrl):
    chime = chime_section(local)
    chime = chime.replace("<h2>鎖車音效</h2>", "<div class='sect'><h2>鎖車音效</h2></div>")
    chime = re.sub(r"<p class='muted'>把 \.wav 檔.*?</p>", "", chime, flags=re.S)
    storage = MG.storage_panel(CFG.state_dir()) if local else ""
    storage = storage.replace("<h2>儲存空間 <small>目前佔用容量</small></h2>", "<div class='sect'><h2>儲存空間</h2><a href='/manage/storage'>明細 ›</a></div>")
    return upload_control_html(ctrl) + sentry_settings_html(ctrl) + wifi_aps_settings_html(ctrl) + chime + storage


def settings_shell_page():
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
           "<title>設定 · TeslaUSB</title><style>%s</style></head><body><main><header class='top'></header>"
           "<div id='settings-body' data-async-url='/web/partial/settings' data-cache-key='settings'>%s</div>"
           "</main><script>%s</script></body></html>") % (
        CSS + MG.STORAGE_CSS + CONTROL_CSS + PAGE_CSS + SENTRY_CSS + WIFI_APS_CSS, UI.skeleton_settings(), JS + CONTROL_JS + SENTRY_JS + WIFI_APS_JS)
    return UI.decorate(doc, "settings", "設定", HELP_SETTINGS)


def settings_page(local, ctrl):
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
           "<title>設定 · TeslaUSB</title><style>%s</style></head><body><main><header class='top'></header>%s"
           "</main><script>%s</script></body></html>") % (
        CSS + MG.STORAGE_CSS + CONTROL_CSS + PAGE_CSS + SENTRY_CSS + WIFI_APS_CSS, settings_body_html(local, ctrl), JS + CONTROL_JS + SENTRY_JS + WIFI_APS_JS)
    return UI.decorate(doc, "settings", "設定", HELP_SETTINGS)


def storage_page(path):
    base = CFG.state_dir()
    body = MG.storage_panel(base, False).replace("<h2>儲存空間 <small>目前佔用容量</small></h2>", "<div class='sect'><h2>儲存空間</h2></div>")
    note = "<div class='panel muted' style='margin-top:12px;padding:14px 16px'>刪除與垃圾桶功能目前暫停開放。</div>"
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
           "<title>儲存空間 · TeslaUSB</title><style>%s</style></head><body><main><header class='top'></header>%s%s"
           "</main></body></html>") % (CSS + MG.STORAGE_CSS + PAGE_CSS, body, note)
    return UI.decorate(doc, "clips" if path == "/manage" else "settings", "儲存空間",
                       "<p>顯示 Server 上 TeslaCam 各資料夾的佔用容量與剩餘空間。</p>")



# ---------------------------------------------------------------- diagnostics log: categories + disconnects + tap-to-expand
LOG_CSS = """
.banner-d>summary{cursor:pointer;list-style:none;min-height:44px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.banner-d>summary::-webkit-details-marker{display:none}
.banner-d .ld{font-size:12.5px;color:var(--mut);margin-top:6px;word-break:break-word}
.loglist{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden}
.lrow{border-bottom:1px solid var(--line)}
.lrow:last-child{border-bottom:0}
.lrow>summary,.lrow.plain{list-style:none;display:grid;grid-template-columns:92px minmax(0,1fr) auto;gap:10px;align-items:center;padding:11px 14px;min-height:46px}
.lrow>summary{cursor:pointer;touch-action:manipulation}
.lrow>summary::-webkit-details-marker{display:none}
.lrow .lt{font-size:12px;color:var(--mut);font-variant-numeric:tabular-nums;white-space:nowrap}
.lrow .lc{display:flex;align-items:center;gap:8px;min-width:0;font-size:14.5px;font-weight:500}
.lrow .lc i{width:8px;height:8px;border-radius:50%;background:var(--mut);flex:none}
.lrow.ok .lc i{background:var(--ok)}
.lrow.bad .lc i{background:var(--bad)}
.lrow.warn .lc i{background:var(--warn)}
.lrow.off .lc i{background:var(--mut)}
.lrow .lc span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lrow .ls{font-size:12px;color:var(--mut);white-space:nowrap}
.lrow>summary:after{content:'\2304';color:var(--mut);font-size:14px;margin-left:6px;transition:transform .15s}
.lrow[open]>summary:after{transform:rotate(180deg)}
.lrow .ld{padding:0 14px 12px 116px;font-size:12.5px;color:var(--mut);line-height:1.6;word-break:break-word}
.lrow .ld div{margin-top:2px}
.lrow .ld code{font:11.5px ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap}
@media (max-width:420px){.lrow>summary,.lrow.plain{grid-template-columns:78px minmax(0,1fr) auto;padding:10px 12px;gap:8px}.lrow .ld{padding-left:12px}.lrow .lc{font-size:14px}}
"""


def categorize_conn(ev):
    """Return (short category label, kind) for an error connectivity event."""
    txt = " ".join(str(ev.get(k) or "") for k in ("error", "detail")).lower()
    fs = ev.get("failed_step") or ""
    if any(k in txt for k in ("auth", "permission denied", "unauthori", "host key", "401", "403")):
        return "驗證失敗", "bad"
    if fs == "ssid_scan" or "no wi-fi ssid" in txt or "no ssid" in txt:
        return "找不到 Wi-Fi", "bad"
    if fs == "ssid_connected" or "wi-fi disconnected" in txt:
        return "Wi-Fi 斷線", "bad"
    if "timed out" in txt or "timeout" in txt:
        return "連線逾時", "bad"
    if fs == "tailscale_connected":
        return "Tailscale 斷線", "bad"
    if fs == "nas_connected":
        return "Server 無法連線", "bad"
    return "其他錯誤", "bad"


def _session_disconnects(data):
    """Disconnect rows derived on the server from NAS transfer sessions and the Pi disconnect mark."""
    out = []
    ends = []
    for s in data.get("sessions") or []:
        st = s.get("status") or ""
        if st == "running":
            continue
        end = s.get("end") or s.get("start")
        files = s.get("files") or 0
        if st == "stalled":
            cat, kind = "Pi 休眠／失聯", "warn"
        elif st in ("interrupted", "lost-end") or st.startswith("error("):
            cat, kind = "傳輸中斷", "bad"
        elif files == 0:
            cat, kind = "無檔案待傳", "off"
        else:
            cat, kind = "同步完成", "ok"
        det = ["來源：Server 記錄的傳輸階段結束", "狀態：%s" % st, "連線時間：%s" % hd_zh(s.get("dur") or 0),
               "傳輸：%d 檔 · %s" % (files, R.hb(s.get("bytes") or 0))]
        if s.get("speed") is not None:
            det.append("平均速度：%s" % speed_txt(s["speed"]))
        p = s.get("plan")
        if p:
            det.append("完整度：%d / %d 檔" % (p.get("done_files", 0), p.get("files", 0)))
        ends.append(end)
        out.append(dict(ts=end, cat=cat, kind=kind, ssid=None, rssi=None, details=det, tier_note=""))
    t = (data.get("marks") or {}).get("disconnect")
    if t and not any(abs((e or 0) - t) <= 180 for e in ends):
        out.append(dict(ts=t, cat="同步完成", kind="off", ssid=None, rssi=None,
                        details=["來源：Pi 回報存檔結束（disconnect）"], tier_note=""))
    return out


def diag_log_html(data, ctrl, level="basic"):
    lvl = "advanced" if level == "advanced" else "basic"
    rows = []
    if ctrl is not None:
        for ev in ctrl.list_connectivity_events(level=lvl, limit=150 if lvl == "advanced" else 100):
            step = ev.get("step") or ""
            det = []
            if step == "error":
                cat, kind = categorize_conn(ev)
                fstep = FAILED_STEP_ZH.get(ev.get("failed_step") or "unknown", ev.get("failed_step") or "未知")
                det.append("原始分類：⑤ 錯誤 · %s" % fstep)
            else:
                cat, chip = CONN_STEP_LABELS.get(step, (step, ""))
                kind = "ok" if chip == "ok" else ("warn" if chip == "warn" else "off")
            if ev.get("error"):
                det.append("錯誤：%s" % ev["error"])
            if ev.get("detail") and ev.get("detail") != ev.get("error"):
                det.append("說明：%s" % ev["detail"])
            if ev.get("ssid"):
                det.append("SSID：%s%s" % (ev["ssid"], (" · %d dBm" % int(ev["rssi_dbm"])) if ev.get("rssi_dbm") is not None else ""))
            if ev.get("meta"):
                det.append("meta: " + json.dumps(ev["meta"], ensure_ascii=False))
            tier_note = ""
            if lvl == "advanced":
                tier_note = "基本" if ev.get("tier") == "basic" else "進階"
            rows.append(dict(ts=ev.get("ts_epoch") or 0, cat=cat, kind=kind, ssid=ev.get("ssid"), rssi=ev.get("rssi_dbm"),
                             details=det, tier_note=tier_note))
    rows.extend(_session_disconnects(data))
    rows.sort(key=lambda r: r["ts"], reverse=True)
    rows = rows[:120 if lvl == "advanced" else 80]
    if not rows:
        return "<div class='panel muted' style='padding:14px 16px'>尚無連線紀錄</div>"
    h = ["<div class='loglist' id='connlog-panel'>"]
    for r in rows:
        sig = ""
        if r.get("rssi") is not None:
            sig = "%d dBm" % int(r["rssi"])
        elif r.get("ssid"):
            sig = str(r["ssid"])
        if r.get("tier_note"):
            sig = (sig + " · " if sig else "") + r["tier_note"]
        head = ("<span class='lt'>%s</span><span class='lc'><i></i><span>%s</span></span><span class='ls'>%s</span>"
                % (esc(_fmt_ts_sec(r["ts"])), esc(r["cat"]), esc(sig)))
        if r["details"]:
            body = "".join(("<div><code>%s</code></div>" % esc(_redact_ips(d[6:]))) if d.startswith("meta: ") else ("<div>%s</div>" % esc(_redact_ips(d)))
                           for d in r["details"])
            h.append("<details class='lrow %s'><summary>%s</summary><div class='ld'>%s</div></details>" % (r["kind"], head, body))
        else:
            h.append("<div class='lrow plain %s'>%s</div>" % (r["kind"], head))
    h.append("</div>")
    return "".join(h)



# ---------------------------------------------------------------- connection sessions (連線階段) cards
SESSION_CSS = """
.scards{display:flex;flex-direction:column;gap:10px}
.scard{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden}
.scard>summary{list-style:none;cursor:pointer;padding:13px 15px 12px;touch-action:manipulation;display:block}
.scard>summary::-webkit-details-marker{display:none}
.sc-top{display:flex;justify-content:space-between;align-items:center;gap:8px}
.sc-time{font-size:14.5px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sc-pill{font-size:12px;font-weight:600;padding:3px 9px;border-radius:999px;white-space:nowrap;border:1px solid transparent}
.sc-pill.ok{color:var(--ok);background:rgba(52,199,89,.12)}
.sc-pill.warn{color:var(--warn);background:rgba(255,159,10,.14)}
.sc-pill.bad{color:var(--bad);background:rgba(255,69,58,.14)}
.sc-pill.off{color:var(--mut);background:rgba(255,255,255,.06)}
.sc-pipe{display:flex;flex-wrap:wrap;gap:4px 6px;margin-top:9px;font-size:13px;color:var(--tx)}
.sc-pipe .st{white-space:nowrap}
.sc-pipe .st.ok b{color:var(--ok);font-weight:600}
.sc-pipe .st.fail b{color:var(--bad);font-weight:600}
.sc-pipe .st.none{color:var(--mut)}
.sc-pipe .ar{color:var(--mut)}
.sc-bot{margin-top:7px;font-size:12.5px;color:var(--mut);display:flex;justify-content:space-between}
.sc-bot:after{content:'\2304';transition:transform .15s}
.scard[open] .sc-bot:after{transform:rotate(180deg)}
.sc-tl{border-top:1px solid var(--line);padding:8px 15px 12px}
.sc-ev{display:grid;grid-template-columns:62px minmax(0,1fr);gap:8px;font-size:12.5px;padding:4px 0;color:var(--tx)}
.sc-ev .t{color:var(--mut);font-variant-numeric:tabular-nums}
.sc-ev.bad .l{color:var(--bad)}
.sc-ev.warn .l{color:var(--warn)}
.sc-ev .d{color:var(--mut);font-size:12px;word-break:break-word;margin-top:1px}
"""


def _dur_zh(sec):
    sec = int(sec or 0)
    if sec < 60:
        return "%d 秒" % sec
    m = sec // 60
    if m < 60:
        return "%d 分鐘" % m
    return "%d 小時 %d 分" % (m // 60, m % 60)


def _sess_range(s):
    a = time.localtime(s["start_ts"])
    txt = time.strftime("%m/%d %H:%M", a)
    if s.get("ongoing"):
        txt += " – 現在"
    else:
        b = time.localtime(s.get("end_ts") or s["last_ts"])
        txt += " – " + (time.strftime("%H:%M", b) if (a.tm_year, a.tm_yday) == (b.tm_year, b.tm_yday) else time.strftime("%m/%d %H:%M", b))
    return txt + " · " + _dur_zh(s.get("duration_sec"))


def _stage(status, name):
    mark = {"ok": "✓", "fail": "✕"}.get(status, "·")
    return "<span class='st %s'><b>%s</b> %s</span>" % (status, mark, esc(name))


def session_cards_html(sessions):
    if not sessions:
        return "<div class='panel muted' style='padding:14px 16px'>尚無連線階段</div>"
    cards = []
    h = []
    for s in sessions:
        w = s["wifi"]
        wname = w.get("ssid") or "Wi-Fi"
        if w.get("rssi_dbm") is not None and w["status"] == "ok":
            wname += " (%d dBm)" % int(w["rssi_dbm"])
        pipe = "<span class='ar'>→</span>".join([_stage(w["status"], wname), _stage(s["tailscale"]["status"], "Tailscale"),
                                                 _stage(s["nas"]["status"], "Server")])
        tl = []
        for e in s.get("events") or []:
            step = e.get("step") or ""
            cls = "bad" if step in ("error", "rsync_fail", "sentry_on_fail", "sentry_off_fail") or step.endswith("_disconnected") else ("warn" if step in ("pi_sleep", "power_off", "sentry_on_skip", "sentry_off_skip") else ("sentry" if step in ("sentry_on", "sentry_off") else ""))
            det = []
            if e.get("error"):
                det.append(str(e["error"]))
            if e.get("detail") and e.get("detail") != e.get("error"):
                det.append(str(e["detail"]))
            if e.get("rssi_dbm") is not None:
                det.append("%d dBm" % int(e["rssi_dbm"]))
            lab = e.get("label") or step
            if e.get("tier") == "advanced":
                lab += "（進階）"
            tl.append("<div class='sc-ev %s'><span class='t'>%s</span><div><div class='l'>%s</div>%s</div></div>" % (
                cls, esc(time.strftime("%H:%M:%S", time.localtime(e["ts"] or 0))), esc(lab),
                ("<div class='d'>%s</div>" % esc(" · ".join(det))) if det else ""))
        h.append("<details class='scard%s'><summary><div class='sc-top'><span class='sc-time'>%s</span>"
                 "<span class='sc-pill %s'>%s</span></div><div class='sc-pipe'>%s</div>"
                 "<div class='sc-bot'><span>%s</span></div></summary><div class='sc-tl'>%s</div></details>" % (
                     " live" if s.get("ongoing") else "", esc(_sess_range(s)), esc(s.get("end_reason_kind") or "off"),
                     esc(s.get("end_reason") or ""), pipe, esc(s["transfer"]["summary"]),
                     "".join(tl) or "<div class='muted'>無事件</div>"))
        cards.append(h.pop())
    return "<div id='connlog-panel'>" + fold_older(cards, "scards") + "</div>"


# ---------------------------------------------------------------- latest-5 fold + simplified Wi-Fi history
MORE_FOLD_CSS = """
.more-fold{margin-top:10px}
.more-fold>summary{list-style:none;cursor:pointer;text-align:center;font-size:13px;color:var(--mut);padding:11px 12px;border:1px solid var(--line);border-radius:14px;background:var(--panel);min-height:44px;display:flex;align-items:center;justify-content:center;gap:6px}
.more-fold>summary::-webkit-details-marker{display:none}
.more-fold>summary:after{content:'\2304'}
.more-fold[open]>summary:after{transform:rotate(180deg)}
.more-fold>.scards,.more-fold>.wlist{margin-top:10px}
.wlist{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden}
.wrow{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:center;padding:11px 14px;border-bottom:1px solid var(--line)}
.wrow:last-child{border-bottom:0}
.wrow .wm{font-size:14.5px;font-weight:500;display:flex;align-items:center;gap:8px;min-width:0}
.wrow .wm i{width:8px;height:8px;border-radius:50%;background:var(--mut);flex:none}
.wrow.ok .wm i{background:var(--ok)}
.wrow.bad .wm i{background:var(--bad)}
.wrow .wm span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wrow .ws{font-size:12.5px;color:var(--mut);margin-top:3px;font-variant-numeric:tabular-nums}
.wrow .wk{font-size:12px;color:var(--mut);white-space:nowrap}
.wrow.bad .wk{color:var(--bad)}
"""
SHOW_FIRST = 5


def fold_older(items_html, cls, total_label="顯示更早的紀錄"):
    """items_html: newest-first list of rendered rows. First SHOW_FIRST visible, rest in a <details>."""
    head = "".join(items_html[:SHOW_FIRST])
    rest = items_html[SHOW_FIRST:]
    out = "<div class='%s'>%s</div>" % (cls, head)
    if rest:
        out += ("<details class='more-fold'><summary>%s（共 %d 筆）</summary><div class='%s'>%s</div></details>"
                % (esc(total_label), len(rest), cls, "".join(rest)))
    return out


def _hm(t):
    return time.strftime("%H:%M", time.localtime(t))


def _md_hm(t):
    return time.strftime("%m/%d %H:%M", time.localtime(t))


def wifi_entries_for(data, ctrl):
    events = ctrl.list_connectivity_events(level="all", limit=500) if ctrl is not None else []
    dc = None
    if ctrl is not None:
        try:
            dc = bool(ctrl.get_daemon_status().get("connected"))
        except Exception:
            dc = None
    return WS.build_wifi_entries((data or {}).get("wifi") or [], events, daemon_connected=dc)


def wifi_entries_html(entries):
    if not entries:
        return "<div class='panel muted' style='padding:14px 16px'>尚無 Wi-Fi 紀錄</div>"
    rows = []
    for e in entries:
        ssid = esc(e.get("ssid") or "")
        if e["kind"] == "connected":
            a = e["start_ts"]
            if e.get("ongoing"):
                rng = "%s – 現在" % _md_hm(a)
            else:
                b = e.get("end_ts") or e["last_ts"]
                same = time.localtime(a)[:3] == time.localtime(b)[:3]
                rng = "%s – %s" % (_md_hm(a), _hm(b) if same else _md_hm(b))
            parts = [rng, _dur_zh(e.get("duration_sec"))]
            if e.get("rssi_avg") is not None:
                if e.get("rssi_min") != e.get("rssi_max"):
                    parts.append("%d dBm（%d ～ %d）" % (e["rssi_avg"], e["rssi_min"], e["rssi_max"]))
                else:
                    parts.append("%d dBm" % e["rssi_avg"])
            rows.append("<div class='wrow ok'><div><div class='wm'><i></i><span>%s</span></div><div class='ws'>%s</div></div>"
                        "<span class='wk'>連上區間</span></div>" % (ssid, esc(" · ".join(parts))))
        else:
            parts = [_md_hm(e["start_ts"])]
            if e.get("rssi_avg") is not None:
                parts.append("%d dBm" % e["rssi_avg"])
            bad = e["kind"] == "scan_fail"
            if bad:
                parts.append("掃到但連不上")
            rows.append("<div class='wrow %s'><div><div class='wm'><i></i><span>%s</span></div><div class='ws'>%s</div></div>"
                        "<span class='wk'>%s</span></div>" % ("bad" if bad else "", ssid, esc(" · ".join(parts)),
                                                             "掃到但連不上" if bad else "掃到設定 SSID"))
    return "<div id='wifi-entries'>" + fold_older(rows, "wlist") + "</div>"


# ================================================================ iOS 26 glass redesign: overview + diagnostics record cards
def _isvg(paths, sw="1.9"):
    return ("<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='%s' stroke-linecap='round' "
            "stroke-linejoin='round' aria-hidden='true'>%s</svg>" % (sw, paths))


GI = {
    "disk": "<ellipse cx='12' cy='6' rx='7' ry='3'/><path d='M5 6v12c0 1.7 3.1 3 7 3s7-1.3 7-3V6'/><path d='M5 12c0 1.7 3.1 3 7 3s7-1.3 7-3'/>",
    "video": "<rect x='3' y='6' width='13' height='12' rx='2.5'/><path d='m16 10 5-3v10l-5-3'/>",
    "wifi": "<path d='M2.5 9.5a14 14 0 0 1 19 0'/><path d='M5.5 12.8a9.5 9.5 0 0 1 13 0'/><path d='M8.6 16a5 5 0 0 1 6.8 0'/><circle cx='12' cy='19' r='1'/>",
    "link": "<path d='M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1'/><path d='M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1'/>",
    "clock": "<circle cx='12' cy='12' r='8.5'/><path d='M12 7.5V12l3 2'/>",
    "files": "<path d='M7 3.5h7l4 4V20a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z'/><path d='M14 3.5V8h4'/>",
    "check": "<circle cx='12' cy='12' r='8.5'/><path d='m8.5 12.3 2.4 2.4 4.8-5'/>",
    "alert": "<path d='M12 4 2.8 19.5h18.4z'/><path d='M12 10v4'/><path d='M12 17h.01'/>",
    "moon": "<path d='M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z'/>",
    "gear": "<circle cx='12' cy='12' r='3'/><path d='M12 2.8v3M12 18.2v3M2.8 12h3M18.2 12h3M5.5 5.5l2.1 2.1M16.4 16.4l2.1 2.1M5.5 18.5l2.1-2.1M16.4 7.6l2.1-2.1'/>",
    "pulse": "<path d='M3 12h4l2.5-6 4 12 2.5-6h5'/>",
    "car": "<path d='M4 15.5V12l2-5h12l2 5v3.5'/><path d='M4 15.5h16V18H4z'/><circle cx='7.5' cy='18.5' r='1'/><circle cx='16.5' cy='18.5' r='1'/>",
    "sync": "<path d='M20 12a8 8 0 0 1-14 5.3'/><path d='M4 12a8 8 0 0 1 14-5.3'/><path d='M18 3v4h-4'/><path d='M6 21v-4h4'/>",
}
_KIND_ICON = {"ok": ("green", "check"), "warn": ("orange", "alert"), "bad": ("red", "alert"), "off": ("grey", "clock")}
_STAGE_ZH = {"ok": "正常", "fail": "失敗", "none": "未到達"}


def _stage_cls(st):
    return {"ok": "ok", "fail": "fail"}.get(st, "")


def _info_row(icon, tone, label, value, vcls=""):
    return ("<div class='info-row'><span class='ib sm %s'>%s</span><span class='il'>%s</span><span class='iv %s'>%s</span></div>"
            % (tone, _isvg(GI[icon]), esc(label), vcls, esc(value)))


def _stile(icon, tone, value, label):
    return ("<div class='stile'><span class='ib %s'>%s</span><div><div class='sv'>%s</div><div class='sl'>%s</div></div></div>"
            % (tone, _isvg(GI[icon]), esc(value), esc(label)))


def _full_range(s):
    a = time.localtime(s["start_ts"])
    txt = time.strftime("%m/%d %H:%M", a)
    if s.get("ongoing"):
        return txt + " – 現在"
    b = time.localtime(s.get("end_ts") or s.get("last_ts") or s["start_ts"])
    return txt + " – " + (time.strftime("%H:%M", b) if (a.tm_year, a.tm_yday) == (b.tm_year, b.tm_yday) else time.strftime("%m/%d %H:%M", b))


_IP_UI_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?|\[[0-9a-fA-F:.]+\](?::\d+)?")


def _redact_ips(text):
    """Never show raw IP addresses in the connection-session UI."""
    return _IP_UI_RE.sub("<ip>", str(text or ""))


def session_status(s):
    """Single overall status shared by the diagnostics session cards and the overview.

    Returns (title, kind, outcome): the same label/colour the 連線階段紀錄 card shows.
    """
    outcome = s.get("outcome") or ("live" if s.get("ongoing") else "ended")
    title = s.get("status_title") or s.get("end_reason") or "已結束"
    kind = s.get("status_kind") or s.get("end_reason_kind") or "off"
    return title, kind, outcome


def _hms(t):
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "—"


def wifi_span_txt(s):
    """Wi-Fi connection span of a session: '12/23 20:51:32 – 21:37:10（45 分鐘）' or '... – 現在（連線中 · 已連 X）'."""
    a = s.get("wifi_start_ts") or s["start_ts"]
    head = time.strftime("%m/%d ", time.localtime(a)) + _hms(a)
    if s.get("wifi_ongoing"):
        return "%s – 現在（連線中 · 已連 %s）" % (head, _dur_zh(s.get("wifi_duration_sec")))
    b = s.get("wifi_end_ts")
    return "%s – %s（%s）" % (head, _hms(b) if b else "—", _dur_zh(s.get("wifi_duration_sec")))


def transfer_span_txt(s):
    a = s.get("transfer_start_ts")
    if not a or s.get("transfer_span_state") == "none":
        return "未傳輸"
    if int((s.get("transfer") or {}).get("files") or 0) == 0 and s.get("transfer_span_state") == "done":
        return "未傳輸（無檔案待傳）"
    head = time.strftime("%m/%d ", time.localtime(a)) + _hms(a)
    st = s.get("transfer_span_state")
    if s.get("transfer_ongoing"):
        return "%s – 現在（傳輸中 · %s）" % (head, _dur_zh(s.get("transfer_duration_sec")))
    tail = {"failed": " · 傳輸中斷／失敗時停止計時", "done": ""}.get(st, "")
    b = s.get("transfer_end_ts")
    return "%s – %s（%s%s）" % (head, _hms(b) if b else "—", _dur_zh(s.get("transfer_duration_sec")), tail)


def duration_pills_txt(s):
    """Concise card-face line: 'Wi-Fi 51 分鐘 · 傳輸 34 分鐘' / 'Wi-Fi 連線中 · 已連 51 分鐘 · 傳輸 34 分鐘'."""
    if "wifi_duration_sec" not in s:
        return ""
    if s.get("wifi_ongoing"):
        w = "Wi-Fi 連線中 · 已連 %s" % _dur_zh(s.get("wifi_duration_sec"))
    else:
        w = "Wi-Fi %s" % _dur_zh(s.get("wifi_duration_sec"))
    if not s.get("transfer_start_ts") or s.get("transfer_span_state") == "none":
        t = "未傳輸"
    elif int((s.get("transfer") or {}).get("files") or 0) == 0 and s.get("transfer_span_state") == "done":
        t = "未傳輸"
    elif s.get("transfer_ongoing"):
        t = "傳輸中 %s" % _dur_zh(s.get("transfer_duration_sec"))
    else:
        t = "傳輸 %s" % _dur_zh(s.get("transfer_duration_sec"))
        if s.get("transfer_span_state") == "failed":
            t += "（已停止）"
    return w + " · " + t


DISC_SHORT = {
    "online": "仍在線",
    "wifi": "Wi-Fi 斷線",
    "power_loss": "斷電重開",
    "clean_reboot": "正常重開機",
    "reboot": "斷電重開",
    "inferred_done": "離線",
    "inferred_failed": "離線",
    "inferred_active": "連線中斷",
    "inferred_idle": "離線",
    "server_link": "Server 連線中斷",
    "reconnected": "離線",
    "ended": "已結束",
}


def disconnect_parts(s):
    """(prefix, reason, certainty) with certainty 'confirmed' / 'estimated' / ''.

    Short Traditional Chinese reason only; whether it is confirmed by the Pi log or estimated by the
    Server is shown by style (see .disc-est), not by a long suffix.
    """
    code = s.get("disconnect_reason_code")
    if s.get("wifi_ongoing") or code == "online":
        st = s.get("transfer_span_state")
        if st in ("done", "failed") and not s.get("transfer_ongoing"):
            return "仍在線 · 傳輸已%s，等待哨兵關閉／斷電" % ("結束" if st == "done" else "中斷"), "", ""
        return "仍在線", "", ""
    ts = s.get("disconnect_ts")
    when = (time.strftime("%m/%d ", time.localtime(ts)) + _hms(ts)) if ts else "時間未記錄"
    reason = DISC_SHORT.get(code) or "已結束"
    if "disconnect_confirmed" in s:
        cert = "confirmed" if s.get("disconnect_confirmed") else "estimated"
    else:
        cert = ""
    return when + " · ", reason, cert


def disconnect_txt(s):
    """Plain-text last-connection / disconnect label, e.g. '12/24 14:21:15 · Wi-Fi 斷線'."""
    a, b, _ = disconnect_parts(s)
    return a + b


def disconnect_html(s):
    a, b, cert = disconnect_parts(s)
    if not b or not cert:
        return esc(a + b)
    if cert == "estimated":
        return "%s<span class='disc-est' title='預估：Server 依離線時間推估，Pi 重連上傳紀錄後會更新為已確認'>%s</span>" % (esc(a), esc(b))
    return "%s<span class='disc-ok' title='已確認：依 Pi 上傳的紀錄'>%s</span>" % (esc(a), esc(b))


def _info_row_html(icon, tone, label, value_html, vcls=""):
    return ("<div class='info-row'><span class='ib sm %s'>%s</span><span class='il'>%s</span><span class='iv %s'>%s</span></div>"
            % (tone, _isvg(GI[icon]), esc(label), vcls, value_html))


def _tl_dur(sec):
    return _dur_zh(max(0, int(round(sec or 0))))


def stage_timeline_html(s):
    """Aligned horizontal bars for Wi-Fi / Tailscale / Server / rsync on one shared time axis."""
    spans = s.get("stage_spans")
    if not spans:
        return ""
    a0 = s.get("timeline_start_ts") or s["start_ts"]
    a1 = s.get("timeline_end_ts") or s.get("end_ts") or s.get("last_ts") or a0
    total = max(1.0, float(a1) - float(a0))
    live = bool(s.get("ongoing") or s.get("wifi_ongoing"))
    rows = []
    any_est = False
    names = (("wifi", "Wi-Fi"), ("tailscale", "Tailscale"), ("server", "Server"), ("rsync", "rsync 傳輸"))
    for key, name in names:
        sp = spans.get(key) or {}
        segs = [x for x in (sp.get("segments") or []) if x and x[0] is not None]
        st = sp.get("state")
        bars = []
        for a, b in segs:
            b = b if b is not None else a1
            left = max(0.0, min(100.0, (float(a) - a0) / total * 100))
            width = max(0.0, min(100.0 - left, (float(b) - float(a)) / total * 100))
            bars.append("<i class='st-%s%s' style='left:%.2f%%;width:%.2f%%'></i>" % (
                key, " bad" if st == "failed" else "", left, max(width, 0.8)))
        if segs:
            a = min(float(x[0]) for x in segs)
            b = max(float(x[1] if x[1] is not None else a1) for x in segs)
            dur = sum(max(0.0, float((x[1] if x[1] is not None else a1)) - float(x[0])) for x in segs)
            same_day = time.localtime(a).tm_yday == time.localtime(a0).tm_yday
            fa = _hms(a) if same_day else time.strftime("%m/%d ", time.localtime(a)) + _hms(a)
            if sp.get("ongoing"):
                meta = "%s – 現在 · %s" % (fa, _tl_dur(dur))
            else:
                fb = _hms(b) if time.localtime(b).tm_yday == time.localtime(a0).tm_yday else time.strftime("%m/%d ", time.localtime(b)) + _hms(b)
                meta = "%s – %s · %s" % (fa, fb, _tl_dur(dur))
            if len(segs) > 1:
                meta += " · %d 段" % len(segs)
            if st == "failed":
                meta += " · 中斷"
            cls = ""
        else:
            if key == "rsync":
                meta = "未傳輸"
            elif st == "fail":
                meta = "未連上"
            else:
                meta = "未開始"
            cls = " empty"
        rows.append("<div class='stg-row%s'><div class='stg-name'>%s</div><div class='stg-track'>%s</div>"
                    "<div class='stg-meta'>%s</div></div>" % (cls, esc(name), "".join(bars), esc(meta)))
    tick_a = _hms(a0)
    tick_b = "現在" if live else _hms(a1)
    axis = ("<div class='stg-row stg-axis'><div class='stg-name'></div><div class='stg-ticks'><span>%s</span><span>%s</span></div>"
            "<div class='stg-meta'></div></div>" % (esc(tick_a), esc(tick_b)))
    return ("<div class='dv-sec'>連線時間軸</div><div class='stg-card'>%s%s</div>" % (axis, "".join(rows)))


def session_cards_html(sessions):
    if not sessions:
        return "<div class='panel muted' style='padding:14px 16px'>尚無連線階段</div>"
    cards = []
    h = []
    for s in sessions:
        w = s["wifi"]
        wname = w.get("ssid") or "Wi-Fi"
        if w.get("rssi_dbm") is not None and w["status"] == "ok":
            wname += " (%d dBm)" % int(w["rssi_dbm"])
        pipe = "<span class='ar'>→</span>".join([_stage(w["status"], wname), _stage(s["tailscale"]["status"], "Tailscale"),
                                                 _stage(s["nas"]["status"], "Server")])
        tl = []
        for e in s.get("events") or []:
            step = e.get("step") or ""
            cls = "bad" if step in ("error", "rsync_fail", "sentry_on_fail", "sentry_off_fail") or step.endswith("_disconnected") else ("warn" if step in ("pi_sleep", "power_off", "sentry_on_skip", "sentry_off_skip") else ("sentry" if step in ("sentry_on", "sentry_off") else ""))
            det = []
            if e.get("error"):
                det.append(str(e["error"]))
            if e.get("detail") and e.get("detail") != e.get("error"):
                det.append(str(e["detail"]))
            if e.get("rssi_dbm") is not None:
                det.append("%d dBm" % int(e["rssi_dbm"]))
            lab = e.get("label") or step
            if e.get("tier") == "advanced":
                lab += "（進階）"
            tl.append("<div class='sc-ev %s'><span class='t'>%s</span><div><div class='l'>%s</div>%s</div></div>" % (
                cls, esc(time.strftime("%H:%M:%S", time.localtime(e["ts"] or 0))), esc(lab),
                ("<div class='d'>%s</div>" % esc(" · ".join(det))) if det else ""))
        h.append("<details class='scard%s'><summary><div class='sc-top'><span class='sc-time'>%s</span>"
                 "<span class='sc-pill %s'>%s</span></div><div class='sc-pipe'>%s</div>"
                 "<div class='sc-bot'><span>%s</span></div></summary><div class='sc-tl'>%s</div></details>" % (
                     " live" if s.get("ongoing") else "", esc(_sess_range(s)), esc(s.get("end_reason_kind") or "off"),
                     esc(s.get("end_reason") or ""), pipe, esc(s["transfer"]["summary"]),
                     "".join(tl) or "<div class='muted'>無事件</div>"))
        cards.append(h.pop())
    return "<div id='connlog-panel'>" + fold_older(cards, "scards") + "</div>"


# ---------------------------------------------------------------- latest-5 fold + simplified Wi-Fi history
MORE_FOLD_CSS = """
.more-fold{margin-top:10px}
.more-fold>summary{list-style:none;cursor:pointer;text-align:center;font-size:13px;color:var(--mut);padding:11px 12px;border:1px solid var(--line);border-radius:14px;background:var(--panel);min-height:44px;display:flex;align-items:center;justify-content:center;gap:6px}
.more-fold>summary::-webkit-details-marker{display:none}
.more-fold>summary:after{content:'\2304'}
.more-fold[open]>summary:after{transform:rotate(180deg)}
.more-fold>.scards,.more-fold>.wlist{margin-top:10px}
.wlist{background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden}
.wrow{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:center;padding:11px 14px;border-bottom:1px solid var(--line)}
.wrow:last-child{border-bottom:0}
.wrow .wm{font-size:14.5px;font-weight:500;display:flex;align-items:center;gap:8px;min-width:0}
.wrow .wm i{width:8px;height:8px;border-radius:50%;background:var(--mut);flex:none}
.wrow.ok .wm i{background:var(--ok)}
.wrow.bad .wm i{background:var(--bad)}
.wrow .wm span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wrow .ws{font-size:12.5px;color:var(--mut);margin-top:3px;font-variant-numeric:tabular-nums}
.wrow .wk{font-size:12px;color:var(--mut);white-space:nowrap}
.wrow.bad .wk{color:var(--bad)}
"""
SHOW_FIRST = 5


def fold_older(items_html, cls, total_label="顯示更早的紀錄"):
    """items_html: newest-first list of rendered rows. First SHOW_FIRST visible, rest in a <details>."""
    head = "".join(items_html[:SHOW_FIRST])
    rest = items_html[SHOW_FIRST:]
    out = "<div class='%s'>%s</div>" % (cls, head)
    if rest:
        out += ("<details class='more-fold'><summary>%s（共 %d 筆）</summary><div class='%s'>%s</div></details>"
                % (esc(total_label), len(rest), cls, "".join(rest)))
    return out


def _hm(t):
    return time.strftime("%H:%M", time.localtime(t))


def _md_hm(t):
    return time.strftime("%m/%d %H:%M", time.localtime(t))


def wifi_entries_for(data, ctrl):
    events = ctrl.list_connectivity_events(level="all", limit=500) if ctrl is not None else []
    dc = None
    if ctrl is not None:
        try:
            dc = bool(ctrl.get_daemon_status().get("connected"))
        except Exception:
            dc = None
    return WS.build_wifi_entries((data or {}).get("wifi") or [], events, daemon_connected=dc)


def wifi_entries_html(entries):
    if not entries:
        return "<div class='panel muted' style='padding:14px 16px'>尚無 Wi-Fi 紀錄</div>"
    rows = []
    for e in entries:
        ssid = esc(e.get("ssid") or "")
        if e["kind"] == "connected":
            a = e["start_ts"]
            if e.get("ongoing"):
                rng = "%s – 現在" % _md_hm(a)
            else:
                b = e.get("end_ts") or e["last_ts"]
                same = time.localtime(a)[:3] == time.localtime(b)[:3]
                rng = "%s – %s" % (_md_hm(a), _hm(b) if same else _md_hm(b))
            parts = [rng, _dur_zh(e.get("duration_sec"))]
            if e.get("rssi_avg") is not None:
                if e.get("rssi_min") != e.get("rssi_max"):
                    parts.append("%d dBm（%d ～ %d）" % (e["rssi_avg"], e["rssi_min"], e["rssi_max"]))
                else:
                    parts.append("%d dBm" % e["rssi_avg"])
            rows.append("<div class='wrow ok'><div><div class='wm'><i></i><span>%s</span></div><div class='ws'>%s</div></div>"
                        "<span class='wk'>連上區間</span></div>" % (ssid, esc(" · ".join(parts))))
        else:
            parts = [_md_hm(e["start_ts"])]
            if e.get("rssi_avg") is not None:
                parts.append("%d dBm" % e["rssi_avg"])
            bad = e["kind"] == "scan_fail"
            if bad:
                parts.append("掃到但連不上")
            rows.append("<div class='wrow %s'><div><div class='wm'><i></i><span>%s</span></div><div class='ws'>%s</div></div>"
                        "<span class='wk'>%s</span></div>" % ("bad" if bad else "", ssid, esc(" · ".join(parts)),
                                                             "掃到但連不上" if bad else "掃到設定 SSID"))
    return "<div id='wifi-entries'>" + fold_older(rows, "wlist") + "</div>"


# ================================================================ iOS 26 glass redesign: overview + diagnostics record cards
def _isvg(paths, sw="1.9"):
    return ("<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='%s' stroke-linecap='round' "
            "stroke-linejoin='round' aria-hidden='true'>%s</svg>" % (sw, paths))


GI = {
    "disk": "<ellipse cx='12' cy='6' rx='7' ry='3'/><path d='M5 6v12c0 1.7 3.1 3 7 3s7-1.3 7-3V6'/><path d='M5 12c0 1.7 3.1 3 7 3s7-1.3 7-3'/>",
    "video": "<rect x='3' y='6' width='13' height='12' rx='2.5'/><path d='m16 10 5-3v10l-5-3'/>",
    "wifi": "<path d='M2.5 9.5a14 14 0 0 1 19 0'/><path d='M5.5 12.8a9.5 9.5 0 0 1 13 0'/><path d='M8.6 16a5 5 0 0 1 6.8 0'/><circle cx='12' cy='19' r='1'/>",
    "link": "<path d='M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1'/><path d='M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1'/>",
    "clock": "<circle cx='12' cy='12' r='8.5'/><path d='M12 7.5V12l3 2'/>",
    "files": "<path d='M7 3.5h7l4 4V20a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z'/><path d='M14 3.5V8h4'/>",
    "check": "<circle cx='12' cy='12' r='8.5'/><path d='m8.5 12.3 2.4 2.4 4.8-5'/>",
    "alert": "<path d='M12 4 2.8 19.5h18.4z'/><path d='M12 10v4'/><path d='M12 17h.01'/>",
    "moon": "<path d='M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z'/>",
    "gear": "<circle cx='12' cy='12' r='3'/><path d='M12 2.8v3M12 18.2v3M2.8 12h3M18.2 12h3M5.5 5.5l2.1 2.1M16.4 16.4l2.1 2.1M5.5 18.5l2.1-2.1M16.4 7.6l2.1-2.1'/>",
    "pulse": "<path d='M3 12h4l2.5-6 4 12 2.5-6h5'/>",
    "car": "<path d='M4 15.5V12l2-5h12l2 5v3.5'/><path d='M4 15.5h16V18H4z'/><circle cx='7.5' cy='18.5' r='1'/><circle cx='16.5' cy='18.5' r='1'/>",
    "sync": "<path d='M20 12a8 8 0 0 1-14 5.3'/><path d='M4 12a8 8 0 0 1 14-5.3'/><path d='M18 3v4h-4'/><path d='M6 21v-4h4'/>",
}
_KIND_ICON = {"ok": ("green", "check"), "warn": ("orange", "alert"), "bad": ("red", "alert"), "off": ("grey", "clock")}
_STAGE_ZH = {"ok": "正常", "fail": "失敗", "none": "未到達"}


def _stage_cls(st):
    return {"ok": "ok", "fail": "fail"}.get(st, "")


def _info_row(icon, tone, label, value, vcls=""):
    return ("<div class='info-row'><span class='ib sm %s'>%s</span><span class='il'>%s</span><span class='iv %s'>%s</span></div>"
            % (tone, _isvg(GI[icon]), esc(label), vcls, esc(value)))


def _stile(icon, tone, value, label):
    return ("<div class='stile'><span class='ib %s'>%s</span><div><div class='sv'>%s</div><div class='sl'>%s</div></div></div>"
            % (tone, _isvg(GI[icon]), esc(value), esc(label)))


def _full_range(s):
    a = time.localtime(s["start_ts"])
    txt = time.strftime("%m/%d %H:%M", a)
    if s.get("ongoing"):
        return txt + " – 現在"
    b = time.localtime(s.get("end_ts") or s.get("last_ts") or s["start_ts"])
    return txt + " – " + (time.strftime("%H:%M", b) if (a.tm_year, a.tm_yday) == (b.tm_year, b.tm_yday) else time.strftime("%m/%d %H:%M", b))


_IP_UI_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?|\[[0-9a-fA-F:.]+\](?::\d+)?")


def _redact_ips(text):
    """Never show raw IP addresses in the connection-session UI."""
    return _IP_UI_RE.sub("<ip>", str(text or ""))


def session_status(s):
    """Single overall status shared by the diagnostics session cards and the overview.

    Returns (title, kind, outcome): the same label/colour the 連線階段紀錄 card shows.
    """
    outcome = s.get("outcome") or ("live" if s.get("ongoing") else "ended")
    title = s.get("status_title") or s.get("end_reason") or "已結束"
    kind = s.get("status_kind") or s.get("end_reason_kind") or "off"
    return title, kind, outcome


def _hms(t):
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "—"


def wifi_span_txt(s):
    """Wi-Fi connection span of a session: '12/23 20:51:32 – 21:37:10（45 分鐘）' or '... – 現在（連線中 · 已連 X）'."""
    a = s.get("wifi_start_ts") or s["start_ts"]
    head = time.strftime("%m/%d ", time.localtime(a)) + _hms(a)
    if s.get("wifi_ongoing"):
        return "%s – 現在（連線中 · 已連 %s）" % (head, _dur_zh(s.get("wifi_duration_sec")))
    b = s.get("wifi_end_ts")
    return "%s – %s（%s）" % (head, _hms(b) if b else "—", _dur_zh(s.get("wifi_duration_sec")))


def transfer_span_txt(s):
    a = s.get("transfer_start_ts")
    if not a or s.get("transfer_span_state") == "none":
        return "未傳輸"
    if int((s.get("transfer") or {}).get("files") or 0) == 0 and s.get("transfer_span_state") == "done":
        return "未傳輸（無檔案待傳）"
    head = time.strftime("%m/%d ", time.localtime(a)) + _hms(a)
    st = s.get("transfer_span_state")
    if s.get("transfer_ongoing"):
        return "%s – 現在（傳輸中 · %s）" % (head, _dur_zh(s.get("transfer_duration_sec")))
    tail = {"failed": " · 傳輸中斷／失敗時停止計時", "done": ""}.get(st, "")
    b = s.get("transfer_end_ts")
    return "%s – %s（%s%s）" % (head, _hms(b) if b else "—", _dur_zh(s.get("transfer_duration_sec")), tail)


def duration_pills_txt(s):
    """Concise card-face line: 'Wi-Fi 51 分鐘 · 傳輸 34 分鐘' / 'Wi-Fi 連線中 · 已連 51 分鐘 · 傳輸 34 分鐘'."""
    if "wifi_duration_sec" not in s:
        return ""
    if s.get("wifi_ongoing"):
        w = "Wi-Fi 連線中 · 已連 %s" % _dur_zh(s.get("wifi_duration_sec"))
    else:
        w = "Wi-Fi %s" % _dur_zh(s.get("wifi_duration_sec"))
    if not s.get("transfer_start_ts") or s.get("transfer_span_state") == "none":
        t = "未傳輸"
    elif int((s.get("transfer") or {}).get("files") or 0) == 0 and s.get("transfer_span_state") == "done":
        t = "未傳輸"
    elif s.get("transfer_ongoing"):
        t = "傳輸中 %s" % _dur_zh(s.get("transfer_duration_sec"))
    else:
        t = "傳輸 %s" % _dur_zh(s.get("transfer_duration_sec"))
        if s.get("transfer_span_state") == "failed":
            t += "（已停止）"
    return w + " · " + t


def _card_files_txt(s):
    """Card face 「傳輸檔案數」: 'X / Y 檔' when the Pi reported its upload plan, else 'X 檔'."""
    tr = s.get("transfer") or {}
    files = int(tr.get("files") or 0)
    if files == 0 and s.get("pending_reported") and int(s.get("pending_reported_files") or 0) == 0:
        return "0 檔"
    total = tr.get("planned_files")
    if total is not None and int(total) > 0:
        total = int(total)
        done = int(tr["planned_done_files"]) if tr.get("planned_done_files") is not None else files
        if s.get("ongoing") and files > done:
            done = files
        done = max(0, min(done, total))
        if files == 0 and done == 0 and not s.get("ongoing") and s.get("transfer_span_state") in (None, "none"):
            return "0 檔"
        return "%d / %d 檔" % (done, total)
    return "%d 檔" % files


def _card_completion_txt(s):
    """Card face 「完成度」: done / planned files as a percentage when a plan exists; otherwise 100% for a
    finished successful transfer, 0% when a transfer started but nothing arrived, '—' when unknown / nothing to send."""
    tr = s.get("transfer") or {}
    files = int(tr.get("files") or 0)
    total = tr.get("planned_files")
    outcome = s.get("outcome") or ""
    if files == 0 and s.get("pending_reported") and int(s.get("pending_reported_files") or 0) == 0 \
            and s.get("outcome") != "failed":
        return "無待傳"
    if total is not None and int(total) > 0:
        total = int(total)
        done = int(tr["planned_done_files"]) if tr.get("planned_done_files") is not None else files
        if s.get("ongoing") and files > done:
            done = files
        done = max(0, min(done, total))
        if files == 0 and done == 0 and not s.get("ongoing") and s.get("transfer_span_state") in (None, "none"):
            return "—"
        pct = int(done * 100 // total)
        if done < total and pct == 100:
            pct = 99
        return "%d%%" % pct
    if total is not None and int(total) == 0:
        return "100%" if not s.get("ongoing") else "—"
    if files > 0:
        if outcome == "success":
            return "100%"
        if s.get("ongoing"):
            return "傳輸中"
        return "—"
    if s.get("ongoing"):
        return "—"
    if is_no_pending_session(s) or (tr.get("summary") == "無檔案待傳"):
        return "—"
    if s.get("transfer_start_ts") and s.get("transfer_span_state") not in (None, "none"):
        return "0%"
    return "—"


def _card_speed_txt(s):
    """Card face 「傳輸速率」: average speed of this session's transfer, '—' when nothing was transferred."""
    tr = s.get("transfer") or {}
    if int(tr.get("bytes") or 0) <= 0:
        return "—"
    if tr.get("avg_bps"):
        return _speed_txt(tr.get("avg_bps"))
    smp = session_speed_sample(s)
    return _speed_txt(smp["bps"]) if smp else "—"


def _card_metrics_html(s):
    tone = ""
    comp = _card_completion_txt(s)
    if s.get("outcome") == "failed" and comp not in ("—", "100%"):
        tone = " bad"
    elif comp == "100%":
        tone = " ok"
    cells = ((_card_files_txt(s), "傳輸檔案", ""), (comp, "完成度", tone), (_card_speed_txt(s), "傳輸速率", ""))
    return "<div class='sc-metrics'>%s</div>" % "".join(
        "<div class='sm-cell'><div class='sm-v%s'>%s</div><div class='sm-l'>%s</div></div>" % (t, esc(v), lab)
        for v, lab, t in cells)



def session_detail_html(s):
    w = s.get("wifi") or {}
    title, kind, outcome = session_status(s)
    tone, ic = _KIND_ICON.get(kind, ("grey", "clock"))
    if outcome == "live":
        tone, ic = "green", "pulse"
    failed = outcome == "failed"
    ssid = w.get("ssid") or ""
    rssi = w.get("rssi_dbm")
    tr = s.get("transfer") or {}
    tstate = tr.get("state") or ""
    files = int(tr.get("files") or 0)
    nbytes = int(tr.get("bytes") or 0)
    # ---- detail template
    d = ["<div class='dv-hero'><span class='ib %s'>%s</span><div><b>%s</b><span>%s · %s</span></div></div>" % (
        tone, _isvg(GI[ic]), esc(title), esc(_full_range(s)), esc(_dur_zh(s.get("duration_sec"))))]
    d.append("<div class='dv-sec'>資訊</div><div class='dv-card'>")
    if failed:
        fkind = "warn" if kind == "warn" else "bad"
        d.append(_info_row("alert", "orange" if fkind == "warn" else "red", "連線結果", "失敗", fkind))
        d.append(_info_row("alert", "orange" if fkind == "warn" else "red", "失敗階段",
                           s.get("failed_stage_label") or "—", fkind))
        d.append(_info_row("alert", "orange" if fkind == "warn" else "red", "失敗原因",
                           _redact_ips(s.get("failure_reason") or "—"), fkind))
    else:
        d.append(_info_row("pulse" if outcome == "live" else ("alert" if outcome == "pending" else "check"),
                           "green" if outcome in ("live", "success") else ("orange" if outcome == "pending" else "grey"),
                           "連線結果", (title if title in ("傳輸中", "連線中") else "連線中") if outcome == "live" else ("成功" if outcome == "success" else ("待確認" if outcome == "pending" else "已結束")),
                           "ok" if outcome in ("live", "success") else ("warn" if outcome == "pending" else "off")))
    d.append(_info_row("clock", "blue", "時間區間", "%s（%s）" % (_full_range(s), _dur_zh(s.get("duration_sec")))))
    if "wifi_duration_sec" in s:
        d.append(_info_row("wifi", "blue", "Wi-Fi 連線時間", wifi_span_txt(s)))
        d.append(_info_row("sync", "green" if s.get("transfer_span_state") == "done" else ("orange" if s.get("transfer_span_state") == "failed" else "grey"),
                           "rsync 傳輸時間", transfer_span_txt(s)))
        d.append(_info_row_html("clock", "green" if s.get("wifi_ongoing") else "grey", "最後連線／斷線", disconnect_html(s)))
    wsz = ssid or "—"
    if rssi is not None:
        wsz += " · %d dBm" % int(rssi)
    d.append(_info_row("wifi", "blue" if ssid else "grey", "Wi-Fi", wsz))
    d.append(_info_row("files", "green" if tstate == "files" else "grey", "傳輸", _session_files_txt(s)))
    if s.get("pending_reported"):
        pn = int(s.get("pending_reported_files") or 0)
        evn = s.get("pending_reported_events")
        if pn == 0:
            ptxt = "0 檔（無待傳檔案）"
        elif evn is not None:
            ptxt = "%d 個事件、%d 個檔案待傳" % (int(evn), pn)
        else:
            ptxt = "%d 檔待傳" % pn
        if s.get("pending_reported_at"):
            ptxt += " · %s 回報" % _hms(s["pending_reported_at"])
        d.append(_info_row("files", "green", "待傳清單", ptxt, "ok"))
    elif s.get("pending_reported") is False:
        d.append(_info_row("files", "grey", "待傳清單", "Pi 尚未回報待傳清單", "off"))
    if s.get("pending_reason"):
        d.append(_info_row("alert", "orange", "中斷原因", "尚未確認：Server 看到傳輸開始後連線中斷，等 Pi 下次連線上傳紀錄後更新", "warn"))
    if s.get("ts_path_label"):
        d.append(_info_row("link", "blue", "Tailscale 路徑", s["ts_path_label"]))
    rs = (s.get("rsync") or {}).get("status")
    if rs in ("ok", "fail"):
        d.append(_info_row("sync", "red" if rs == "fail" else "green", "rsync (SSH)", "失敗" if rs == "fail" else "成功",
                           "bad" if rs == "fail" else "ok"))
    elif rs == "running":
        d.append(_info_row("sync", "blue", "rsync (SSH)", "傳輸中", ""))
    if not failed and outcome not in ("pending", "live") and s.get("end_reason") and s.get("end_reason") not in (title, "連線中"):
        d.append(_info_row("clock", "grey", "結束方式", s.get("end_reason"), "off"))
    if disconnect_parts(s)[2] == "estimated":
        d.append("<div class='disc-legend'><span class='disc-est'>斜體灰字</span>＝預估，<span class='disc-ok'>實色</span>＝已確認</div>")
    d.append("</div>")
    d.append(stage_timeline_html(s))
    d.append("<div class='dv-sec'>統計</div><div class='stat-card'><div class='stat-grid'>")
    d.append(_stile("clock", "blue", _dur_zh(s.get("duration_sec")), "連線時長"))
    d.append(_stile("files", "green", "%d 檔" % files, "傳輸檔案"))
    if files > 0 and tr.get("avg_bps"):
        d.append(_stile("sync", "orange", _speed_txt(tr.get("avg_bps")), "平均傳輸速度"))
    else:
        d.append(_stile("sync", "orange", R.hb(nbytes) if nbytes else "0 MB", "傳輸資料量"))
    d.append(_stile("wifi", "blue" if rssi is not None else "grey", ("%d dBm" % int(rssi)) if rssi is not None else "—", "Wi-Fi 訊號"))
    d.append("</div></div>")
    tl = []
    for e in s.get("events") or []:
        step = e.get("step") or ""
        cls = "bad" if step in ("error", "rsync_fail", "sentry_on_fail", "sentry_off_fail") or step.endswith("_disconnected") else ("warn" if step in ("pi_sleep", "power_off", "sentry_on_skip", "sentry_off_skip") else ("sentry" if step in ("sentry_on", "sentry_off") else ""))
        det = []
        if e.get("error"):
            det.append(str(e["error"]))
        if e.get("detail") and e.get("detail") != e.get("error"):
            det.append(str(e["detail"]))
        if e.get("rssi_dbm") is not None:
            det.append("%d dBm" % int(e["rssi_dbm"]))
        lab = e.get("label") or step
        if e.get("tier") == "advanced":
            lab += "（進階）"
        tl.append("<div class='sc-ev %s'><span class='t'>%s</span><div><div class='l'>%s</div>%s</div></div>" % (
            cls, esc(time.strftime("%H:%M:%S", time.localtime(e["ts"] or 0))), esc(lab),
            ("<div class='d'>%s</div>" % esc(_redact_ips(" · ".join(det)))) if det else ""))
    sentry_evs = [e for e in (s.get("events") or []) if str(e.get("step") or "").startswith("sentry_")]
    if sentry_evs:
        d.append("<div class='dv-sec'>哨兵模式</div><div class='dv-card sentry-card'>")
        for e in sentry_evs:
            stp = str(e.get("step") or "")
            lab = {"sentry_on": "開啟哨兵", "sentry_off": "關閉哨兵", "sentry_on_fail": "開啟哨兵失敗",
                   "sentry_off_fail": "關閉哨兵失敗", "sentry_on_skip": "未開啟哨兵", "sentry_off_skip": "未關閉哨兵"}.get(stp, stp)
            tone = "red" if stp.endswith("_fail") else ("grey" if stp.endswith("_skip") else "green")
            vcls = "bad" if stp.endswith("_fail") else ("off" if stp.endswith("_skip") else "ok")
            val = _hms(e.get("ts"))
            det = str(e.get("detail") or "")
            if "：" in det:
                val += " · " + det.split("：", 1)[1]
            d.append(_info_row("pulse" if stp == "sentry_on" else "clock", tone, lab, val, vcls))
        d.append("</div>")
    d.append("<details class='dv-raw'><summary>詳細時間軸與原始紀錄（%d）</summary><div class='sc-tl'>%s</div></details>" % (
        len(tl), "".join(tl) or "<div class='muted'>無事件</div>"))
    return "".join(d)


def session_cards_html(sessions, inline_detail=False):
    if not sessions:
        return "<div class='panel muted' style='padding:16px'>尚無連線階段</div>"
    cards = []
    max_dur = max([int(x.get("duration_sec") or 0) for x in sessions] or [0])
    for s in sessions:
        w = s.get("wifi") or {}
        title, kind, outcome = session_status(s)
        tone, ic = _KIND_ICON.get(kind, ("grey", "clock"))
        if outcome == "live":
            tone, ic = "green", "pulse"
        failed = outcome == "failed"
        tr = s.get("transfer") or {}
        bad = "1" if failed else "0"
        files = int(tr.get("files") or 0)
        nbytes = int(tr.get("bytes") or 0)
        sid = str(s.get("session_id") or "").strip()
        sub = _full_range(s)
        if s.get("ts_path_label"):
            sub += " · " + s["ts_path_label"]
        fail_line = _session_bar(s, max_dur)
        det_attrs = ""
        if sid:
            det_attrs = " data-session-id='%s' data-detail-url='/web/partial/session/%s'" % (esc(sid), esc(urllib.parse.quote(sid, safe="")))
        tpl_html = ("<template class='dtpl'>%s</template>" % session_detail_html(s)) if (inline_detail or not sid) else ""
        cards.append(
            "<div class='scard%s' role='button' tabindex='0' data-detail='session' data-dv-title='連線詳情' data-rec='s' data-ts='%d' data-bad='%s'"
            " data-outcome='%s' data-files='%d' data-bytes='%d' data-empty='%s'%s>"
            "<div class='rc-top'><span class='ib %s'>%s</span><div class='rc-h'><div class='rc-title'>%s</div><div class='rc-sub'>%s</div></div>"
            "<span class='rc-time'>%s</span></div>"
            "%s"
            "%s"
            "%s</div>" % (
                " live" if s.get("ongoing") else "", int(s["start_ts"]), bad, esc(outcome), files, nbytes,
                "1" if is_no_pending_session(s) else "0", det_attrs,
                tone, _isvg(GI[ic]), esc(title), esc(sub), esc(_md_hm(s["start_ts"])),
                fail_line,
                _card_metrics_html(s),
                tpl_html))
    return "<div id='connlog-panel'>" + fold_older(cards, "scards") + "</div>"


MB_ = 1048576.0


def _bar_pct(dur, max_dur):
    if not max_dur or max_dur <= 0:
        return 10
    return int(max(10, min(100, round(float(dur or 0) / float(max_dur) * 100))))


def _speed_txt(bps):
    if not bps:
        return "—"
    mb = bps / MB_
    if mb >= 1:
        return "%.1f MB/s" % mb
    return "%.0f KB/s" % (bps / 1024.0)


def _session_bar(s, max_dur):
    tr = s.get("transfer") or {}
    files = int(tr.get("files") or 0)
    nbytes = int(tr.get("bytes") or 0)
    bps = tr.get("avg_bps")
    if s.get("outcome") == "failed":
        color, left = "#FF3B30", (s.get("failed_stage_label") or "") + "失敗" if s.get("failed_stage") != "transfer" else "傳輸中斷"
    elif files > 0 and nbytes > 0:
        mb = (bps or 0) / MB_
        if not bps:
            color = "#007AFF"
        elif mb >= 2:
            color = "#34C759"
        elif mb >= 0.5:
            color = "#007AFF"
        else:
            color = "#FF9500"
        left = _speed_txt(bps) if bps else "已傳 %d 檔" % files
    elif s.get("outcome") == "pending":
        color, left = "#FF9500", tr.get("summary") or "傳輸中斷"
    else:
        color, left = "#B8C7D9", (tr.get("summary") or "無檔案待傳") if (tr.get("state") != "not_started") else "未傳輸"
    pct = _bar_pct(s.get("duration_sec"), max_dur)
    return ("<div class='tlbar'><span class='tl-l'>%s</span><span class='tl-track'><i style='width:%d%%;background:%s'></i></span>"
            "<span class='tl-r'>%s</span></div>" % (esc(left), pct, color, esc(_dur_zh(s.get("duration_sec")))))


def _wifi_bar(e, max_dur):
    k = e["kind"]
    rssi = e.get("rssi_avg")
    if k == "scan_fail":
        color, left = "#FF3B30", "連不上"
    elif rssi is None:
        color, left = "#B8C7D9", "—"
    else:
        r = float(rssi)
        color = "#34C759" if r >= -65 else ("#007AFF" if r >= -75 else ("#FF9500" if r >= -84 else "#FF3B30"))
        left = "%d dBm" % int(round(r))
    if k == "connected":
        pct = _bar_pct(e.get("duration_sec"), max_dur)
        right = _dur_zh(e.get("duration_sec"))
    else:
        pct = 10
        right = "單次掃描"
    return ("<div class='tlbar'><span class='tl-l'>%s</span><span class='tl-track'><i style='width:%d%%;background:%s'></i></span>"
            "<span class='tl-r'>%s</span></div>" % (esc(left), pct, color, esc(right)))


def _sig_pct(rssi):
    if rssi is None:
        return 0
    return int(max(6, min(100, round((float(rssi) + 95) * 100 / 55))))


def wifi_entries_html(entries):
    if not entries:
        return "<div class='panel muted' style='padding:16px'>尚無 Wi-Fi 紀錄</div>"
    rows = []
    max_dur = max([int(x.get("duration_sec") or 0) for x in entries if x["kind"] == "connected"] or [0])
    for e in entries:
        ssid = e.get("ssid") or ""
        k = e["kind"]
        rssi = e.get("rssi_avg")
        if k == "connected":
            a = e["start_ts"]
            if e.get("ongoing"):
                rng = "%s – 現在" % _md_hm(a)
            else:
                b = e.get("end_ts") or e["last_ts"]
                same = time.localtime(a)[:3] == time.localtime(b)[:3]
                rng = "%s – %s" % (_md_hm(a), _hm(b) if same else _md_hm(b))
            tone, ic, title, kl = ("green", "wifi", "連上區間", "connected")
            bar = _wifi_bar(e, max_dur)
            line_l = rng
            line_r = _dur_zh(e.get("duration_sec"))
        else:
            rng = _md_hm(e["start_ts"])
            if k == "scan_fail":
                tone, ic, title = "red", "alert", "掃到但連不上"
            else:
                tone, ic, title = "blue", "wifi", "掃到設定 SSID"
            bar = _wifi_bar(e, max_dur)
            line_l = rng
            line_r = ""
        if rssi is not None:
            if k == "connected" and e.get("rssi_min") is not None and e.get("rssi_min") != e.get("rssi_max"):
                sig = "%d dBm（%d ～ %d）" % (rssi, e["rssi_min"], e["rssi_max"])
            else:
                sig = "%d dBm" % rssi
        else:
            sig = "—"
        d = ["<div class='dv-hero'><span class='ib %s'>%s</span><div><b>%s</b><span>%s</span></div></div>" % (tone, _isvg(GI[ic]), esc(title), esc(ssid)),
             "<div class='dv-sec'>資訊</div><div class='dv-card'>",
             _info_row("wifi", "blue", "SSID", ssid or "—"),
             _info_row("check", tone, "類型", title),
             _info_row("clock", "blue", "時間" if k != "connected" else "時間區間", rng + ((" – " + _hm(e.get("end_ts"))) if k != "connected" and e.get("end_ts") and e.get("end_ts") != e["start_ts"] else "")),
             "</div>",
             "<div class='dv-sec'>統計</div><div class='stat-card'><div class='stat-grid'>",
             _stile("clock", "blue", _dur_zh(e.get("duration_sec")) if k == "connected" else ("%d 次" % int(e.get("samples") or 0)), "持續時長" if k == "connected" else "掃描次數"),
             _stile("wifi", "green" if k == "connected" else "grey", sig, "平均訊號" if k == "connected" else "訊號"),
             _stile("pulse", "orange", ("%d dBm" % e["rssi_min"]) if e.get("rssi_min") is not None else "—", "最弱訊號"),
             _stile("files", "grey", "%d" % int(e.get("samples") or 0), "取樣數"),
             "</div></div>"]
        rows.append(
            "<div class='wcard' role='button' tabindex='0' data-detail='wifi' data-dv-title='Wi-Fi 詳情' data-rec='w' data-ts='%d' data-bad='%s' data-kind='%s'>"
            "<div class='rc-top'><span class='ib %s'>%s</span><div class='rc-h'><div class='rc-title'>%s</div><div class='rc-sub'>%s</div></div>"
            "<span class='rc-time'>%s</span></div>%s"
            "<div class='rc-line'><span>%s</span><span class='muted'>%s</span></div>"
            "<template class='dtpl'>%s</template></div>" % (
                int(e["start_ts"]), "1" if k == "scan_fail" else "0", esc(k),
                tone, _isvg(GI[ic]), esc(ssid), esc(title), esc(_md_hm(e["start_ts"])), bar,
                esc(line_l), esc(" · ".join(x for x in (line_r, sig if rssi is not None else "") if x)),
                "".join(d)))
    return "<div id='wifi-entries'>" + fold_older(rows, "wlist") + "</div>"


def _sessions_safe(data, ctrl, limit=None):
    try:
        return CS.list_session_summaries(ctrl, data, limit=limit)
    except Exception:
        return []


def _session_summaries_safe(data, ctrl, limit=None):
    try:
        return _sessions_safe(data, ctrl, limit=limit)
    except TypeError:
        return _sessions_safe(data, ctrl)[:limit] if limit else _sessions_safe(data, ctrl)


def overview_html(data, days, n, ctrl=None):
    daily = data["daily"]
    h = []
    if data["error"]:
        h.append('<div class="err">資料來源異常：%s</div>' % esc(data["error"]))
    ds = (ctrl.get_daemon_status() if ctrl is not None else None) or {}
    paused = bool(ctrl.get_pause().get("paused")) if ctrl is not None else False
    dc, ts = daemon_live(ctrl)
    if ctrl is None or dc is None:
        pi = ts = data["online"]
        nas = None
    else:
        pi = dc
        nas = dc
    live = pi is True
    last = ds.get("last_seen")
    cc = _clip_counts()
    sessions = _session_summaries_safe(data, ctrl, limit=8)
    total_sessions = len(sessions)
    if ctrl is not None and hasattr(ctrl, "count_connection_sessions"):
        try:
            c_cnt = ctrl.count_connection_sessions()
            if c_cnt > total_sessions:
                total_sessions = c_cnt
        except Exception:
            pass
    # ---- hero
    chips = []
    if cc:
        chips.append("<span class='chip2'>%d 個事件</span>" % cc["total"])
    if total_sessions:
        chips.append("<span class='chip2'>%d 段連線</span>" % total_sessions)
    meta = data.get("ts_meta") or {}
    host = (meta.get("hostname") or ds.get("tailscale_hostname") or "") if (live or ctrl is None) else ""
    if host:
        chips.append("<span class='chip2'>%s</span>" % esc(host))
    if live:
        state = "<span class='opill' id='pi-online' data-online='1'><i></i>Pi 已上線</span>"
        dur = ("回報 %s" % ago(last)) if last else ""
    else:
        state = "<span class='opill off' id='pi-online' data-online='0'><i></i>Pi 離線</span>"
        dur = ("最後回報 %s" % ago(last)) if last else ""
    pend_line = ""
    if sessions and sessions[0].get("pending_reported"):
        _pn = int(sessions[0].get("pending_reported_files") or 0)
        _pt = sessions[0].get("pending_reported_at")
        _evn = sessions[0].get("pending_reported_events")
        if _pn == 0:
            pend_line = "無待傳檔案"
        elif _evn is not None:
            pend_line = "待傳 %d 個事件、%d 個檔案（已取得清單）" % (int(_evn), _pn)
        else:
            pend_line = "待傳 %d 檔（已取得清單）" % _pn
        if _pt:
            pend_line += " · " + time.strftime("%m/%d %H:%M", time.localtime(_pt))
    elif sessions and live and sessions[0].get("ongoing") and sessions[0].get("pending_reported") is False:
        pend_line = "尚未回報待傳清單"
    btn = ""
    if ctrl is not None:
        btn = ("<button type='button' class='pbtn2%s' id='pausebtn' data-paused='%d' onclick='ovTogglePause(this)'>"
               "<span class='gi'>%s</span><span>%s</span></button>" % (
                   " paused" if paused else "", 1 if paused else 0, "▶" if paused else "❚❚", "恢復" if paused else "暫停"))
    if ctrl is not None:
        btn = restart_transfer_button_html(ctrl, data, sessions=sessions) + btn
    rt_msg = "<div class='rt-msg' hidden></div>" if ctrl is not None else ""
    # KPI 1: quota
    k1v, k1l = "—", "儲存配額使用率"
    try:
        stg = MG.storage(CFG.state_dir())
        q = stg.get("quota")
        if q and q.get("bytes"):
            k1v = "%.1f<small>%%</small>" % q["pct"]
            k1l = "%s / %s" % (MG.hb(q["used"]), MG.hb(q["bytes"]))
        else:
            k1v = esc(MG.hb(stg["teslacam"]["bytes"]))
            k1l = "TeslaCam 已用"
    except Exception:
        pass
    # KPI 2: clips / latest sync
    lastsess = sessions[0] if sessions else None
    if lastsess:
        tr0 = lastsess.get("transfer") or {}
        if tr0.get("state") == "files":
            k2v = "%d<small> 檔</small>" % int(tr0.get("files") or 0)
        elif tr0.get("state") == "none":
            k2v = "<span style='font-size:17px'>無待傳</span>"
        else:
            k2v = "<span style='font-size:17px'>未開始</span>"
        k2l = "最新同步 · %s" % _md_hm(lastsess["start_ts"])[6:]
    elif cc:
        k2v = "%d<small> 個</small>" % cc["today"]
        k2l = "今日影片"
    else:
        k2v, k2l = "—", "最新同步"
    # KPI 3: wifi
    ssid = ds.get("current_ssid") if live else None
    sig = ds.get("signal_dbm") if live else None
    if live and ssid:
        k3v = esc(ssid)
        k3l = ("Wi-Fi · %d dBm" % int(sig)) if sig is not None else "Wi-Fi 已連線"
    elif live:
        k3v, k3l = "已連線", "Wi-Fi"
    else:
        k3v, k3l = "離線", "Wi-Fi / 連線狀態"
    h.append(
        "<div class='hero'><div class='hero-top'><div><div class='hero-name'>TeslaUSB</div><div class='hero-sub'>Pi Zero 2 W · Server</div></div>"
        "<div class='chips'>%s</div></div>"
        "<div class='hero-mid'><div class='hero-state'>%s<span class='hero-dur'>%s</span></div><div class='hero-acts'>%s</div></div>"
        "%s"
        "%s"
        "<hr>"
        "<div class='kpi3'>"
        "<div><span class='ki ib blue'>%s</span><div class='kv'>%s</div><div class='kl'>%s</div></div>"
        "<div><span class='ki ib green'>%s</span><div class='kv'>%s</div><div class='kl'>%s</div></div>"
        "<div><span class='ki ib orange'>%s</span><div class='kv'>%s</div><div class='kl'>%s</div></div>"
        "</div></div>" % (
            "".join(chips), state, esc(dur), btn, rt_msg,
            ("<div class='hero-pending muted' style='font-size:13px;margin-top:6px'>%s</div>" % esc(pend_line)) if pend_line else "",
            _isvg(GI["disk"]), k1v, esc(k1l),
            _isvg(GI["video"]), k2v, esc(k2l),
            _isvg(GI["wifi"]), k3v, esc(k3l)))
    # live transfer
    v = data.get("live")
    if v and v.get("state") != "done":
        h.append("<div id='livepanel'>%s</div>" % live_card(v, data))
    else:
        h.append("<div id='livepanel' hidden>%s</div>" % live_card(v, data))
    # recent activity (mini cards of connection sessions), hiding 無檔案待傳 sessions like
    # the default 隱藏無待傳 filter on /diagnostics
    recent_pool = sessions
    if len(sessions) >= 8:
        more = _session_summaries_safe(data, ctrl, limit=60)
        if len(more) > len(recent_pool):
            recent_pool = more
    recent = [s for s in recent_pool if not is_no_pending_session(s)][:8]
    minis = []
    for s in recent:
        title, kind, outcome = session_status(s)
        dur = duration_pills_txt(s)
        minis.append("<a class='mini' href='/diagnostics' data-outcome='%s'><div class='mt'>%s</div><div class='mv'>%s</div>%s<div class='ms %s'>%s</div></a>" % (
            esc(outcome), esc(_full_range(s)), esc(_session_files_txt(s)),
            ("<div class='mt'>%s</div>" % esc(dur)) if dur else "", esc(kind), esc(title)))
    if not minis and not recent_pool:
        for s in reversed(data["sessions"][-8:]):
            minis.append("<a class='mini' href='/diagnostics'><div class='mt'>%s</div><div class='mv'>%s</div><div class='ms'>%d 檔</div></a>" % (
                esc(fmt_short(s["start"])), esc(R.hb(s["bytes"])), s["files"]))
    empty_txt = "近期沒有待傳或異常紀錄" if recent_pool else "尚無紀錄"
    h.append("<div class='recent'><div class='rh'><b>最近活動</b><a href='/diagnostics'>全部 ›</a></div><div class='mini-row'>%s</div></div>" % (
        "".join(minis) or "<div class='muted' style='padding:8px 0 4px'>%s</div>" % empty_txt))
    # 7-day upload spark
    keys = list(daily.keys())
    last7 = keys[-7:]
    mx = max([daily[d][3] for d in last7] + [1])
    bars = "".join("<div><i style='height:%.0f%%' title='%s'></i><small>%s</small></div>" % (
        100.0 * daily[d][3] / mx, esc(R.hb(daily[d][3])), d[5:].replace("-", "/")) for d in last7)
    wk_b = sum(daily[d][3] for d in last7)
    h.append("<div class='spark-card'><div class='k'>近 7 日上傳量 · %s</div><div class='spark'>%s</div></div>" % (esc(R.hb(wk_b)), bars))
    # 2x2 shortcuts
    lib = ("%d 個事件" % cc["total"]) if cc else "行車紀錄"
    if cc and cc.get("week"):
        lib = "近 7 日 %d 個事件 · 共 %d" % (cc["week"], cc["total"])
    if lastsess:
        lt = session_status(lastsess)[0]
        lsum = _session_files_txt(lastsess) if lastsess.get("transfer") else ""
        ls = lt if (not lsum or lsum == lt) else "%s · %s" % (lt, lsum)
    else:
        ls = "尚無同步紀錄"
    def short(href, tone, icon, title, summ, attrs=""):
        return ("<a class='short' href='%s'%s><div class='sh-top'><span class='ib %s'>%s</span><span class='chev'>›</span></div>"
                "<b>%s</b><span class='ss'>%s</span></a>" % (href, attrs, tone, _isvg(GI[icon]), esc(title), esc(summ)))
    h.append("<div class='short4'>%s%s%s%s</div>" % (
        short("/cam", "blue", "video", "影片庫", lib),
        short("/diagnostics", "green", "pulse", "連線診斷", _diag_hint(ctrl)),
        short("/diagnostics", "orange", "sync", "最近一次同步", ls),
        short("/settings", "grey", "gear", "系統設定", ("上傳已暫停" if paused else "上傳控制 · 鎖車音效 · 儲存空間"))))
    h.append(RU.entry_card_html())
    return "".join(h)


def diagnostics_html(data, ctrl, level="basic"):
    lvl = "advanced" if level == "advanced" else "basic"
    h = []
    ds = ctrl.get_daemon_status() if ctrl is not None else {}
    dc, ts_live = daemon_live(ctrl)
    sessions = _session_summaries_safe(data, ctrl)
    try:
        wentries = wifi_entries_for(data, ctrl)
    except Exception:
        wentries = []
    if lvl == "basic":
        now = time.time()
        wk = [s for s in sessions if now - s["start_ts"] <= 7 * 86400]
        ok_n = sum(1 for s in sessions if s.get("outcome") in ("success", "live") or (s.get("outcome") is None and s.get("end_reason_kind") == "ok"))
        bad_n = sum(1 for s in sessions if s.get("outcome") == "failed")
        files = sum(int((s.get("transfer") or {}).get("files") or 0) for s in sessions)
        nbytes = sum(int((s.get("transfer") or {}).get("bytes") or 0) for s in sessions)
        conn_n = sum(1 for e in wentries if e["kind"] == "connected")
        h.append(
            "<div class='sumcard'><div class='segp' role='tablist'>"
            "<button type='button' class='on' data-filter='today'>今天</button>"
            "<button type='button' data-filter='week'>近 7 日</button>"
            "<button type='button' data-filter='all'>全部</button></div>"
            "<div class='mgrid'>"
            "<div><div class='mv' data-metric='sessions'>%d</div><div class='ml'>連線階段</div></div>"
            "<div><div class='mv' data-metric='ok'>%d</div><div class='ml'>正常結束</div></div>"
            "<div><div class='mv' data-metric='bad'>%d</div><div class='ml'>失敗／中斷</div></div>"
            "<div><div class='mv' data-metric='files'>%d</div><div class='ml'>傳輸檔案</div></div>"
            "<div><div class='mv' data-metric='bytes'>%s</div><div class='ml'>傳輸資料量</div></div>"
            "<div><div class='mv' data-metric='wifi'>%d</div><div class='ml'>Wi-Fi 連上區間</div></div>"
            "</div>"
            "<details class='dv-raw' id='pistate'><summary style='color:var(--accent)'>Pi 目前狀態與最近連線流程 ›</summary>%s</details>"
            "</div>" % (len(sessions), ok_n, bad_n, files, esc(R.hb(nbytes)), conn_n, _diag_state_html(data, ctrl)))
        if ctrl is not None:
            h.append("<div class='rt-bar'>%s<span class='rt-msg' hidden></span></div>" % restart_transfer_button_html(ctrl, data, compact=True, sessions=sessions))
        try:
            h.append(ssid_speed_section_html(sessions))
        except Exception:
            pass
        h.append(connlog_head_html())
        h.append(session_cards_html(sessions) if sessions or ctrl is not None else "<div class='panel muted' style='padding:16px'>尚無連線階段</div>")
        h.append("<div class='sect'><h2>Wi-Fi 訊號紀錄</h2></div>" + wifi_entries_html(wentries))
        h.append("<details class='adv-disc'><summary><a href='/diagnostics?level=advanced'>進階：原始逐筆連線紀錄 ›</a></summary></details>")
    else:
        h.append("<div class='sect'><h2>進階：原始逐筆連線紀錄</h2><a href='/diagnostics'>‹ 基本</a></div>")
        h.append(_diag_state_html(data, ctrl))
        log = diag_log_html(data, ctrl, lvl)
        log = re.sub(r"<div class='ctrl-head'.*?</div></div>", "", log, count=1, flags=re.S)
        h.append(log or "<div class='panel muted'>尚無紀錄</div>")
    return "".join(h)


def _diag_state_html(data, ctrl):
    h = []
    ds = ctrl.get_daemon_status() if ctrl is not None else {}
    summ = ctrl.get_connectivity_summary() if ctrl is not None else {}
    ms = summ.get("milestones") or {}
    le = summ.get("last_error")
    failed = (le or {}).get("failed_step")
    order = [("ssid_scan", "掃描 SSID"), ("ssid_connected", "連上 Wi-Fi"), ("tailscale_connected", "連上 Tailscale"), ("nas_connected", "連上 Server")]
    steps = []
    for key, label in order:
        m = ms.get(key) or {}
        steps.append([key, label, m.get("ts_epoch"), m, "ok" if m.get("ts_epoch") else ""])
    nas_t = (ms.get("nas_connected") or {}).get("ts_epoch") or 0
    if le and (le.get("ts_epoch") or 0) >= nas_t:
        for s in steps:
            if s[0] == failed:
                s[4] = "bad"
    h.append("<div class='steps' style='box-shadow:none;background:var(--panel2);margin:6px 0'>")
    for i, s in enumerate(steps):
        extra = ""
        if s[3].get("rssi_dbm") is not None and s[0] in ("ssid_scan", "ssid_connected"):
            extra = "%d dBm" % int(s[3]["rssi_dbm"])
        elif s[2]:
            extra = _fmt_ts_sec(s[2])[6:]
        h.append("<div class='step %s'><div class='n'>%s</div><div class='l'>%s</div><div class='t'>%s</div></div>" % (
            s[4], "✕" if s[4] == "bad" else str(i + 1), s[1], esc(extra or "—")))
    h.append("</div>")
    if le:
        fstep = FAILED_STEP_ZH.get(failed or "unknown", failed or "未知步驟")
        parts = [_fmt_ts_sec(le.get("ts_epoch"))]
        if le.get("ssid"):
            parts.append(str(le["ssid"]))
        if le.get("rssi_dbm") is not None:
            parts.append("%d dBm" % int(le["rssi_dbm"]))
        if le.get("error"):
            parts.append(str(le["error"]))
        bcat = categorize_conn(le)[0]
        bdet = "".join("<div>%s</div>" % esc(_redact_ips(x)) for x in parts[1:])
        if le.get("detail") and le.get("detail") != le.get("error"):
            bdet += "<div>%s</div>" % esc(_redact_ips(le["detail"]))
        h.append("<details class='banner-bad banner-d'><summary><b>上次斷線步驟：%s</b> · %s <span class='muted'>%s</span></summary><div class='ld'>%s</div></details>"
                 % (esc(fstep), esc(bcat), esc(parts[0]), bdet or "<div>-</div>"))
    meta = data.get("ts_meta") or {}
    dc, ts_live = daemon_live(ctrl)
    on = data["online"] if dc is None else ts_live
    live = dc is True
    rows = [
        ("Pi daemon", _tri_txt(dc, "線上", "離線") if dc is not None else "-"),
        ("Tailscale", _tri_txt(on)),
        ("Wi-Fi", (ds.get("current_ssid") or "-") if (live or ctrl is None) else "-"),
        ("訊號", ("%s dBm" % ds["signal_dbm"]) if (ds.get("signal_dbm") is not None and (live or ctrl is None)) else "-"),
        ("最後回報", _ago_sec(ds.get("last_seen"))),
        ("主機名稱", (meta.get("hostname") or ds.get("tailscale_hostname") or "-") if (live or ctrl is None) else "-"),
    ]
    h.append("<div class='dv-card' style='margin:8px 0 10px'>")
    for k, v in rows:
        h.append("<div class='info-row'><span class='il'>%s</span><span class='iv'>%s</span></div>" % (esc(k), esc(v)))
    h.append("</div>")
    return "".join(h)


# ---- Wi-Fi AP settings card ----
def _wifi_sync_badge(st):
    sync = st.get("sync")
    if sync == "synced":
        return "<span class='pill ok' id='wifi-sync'>已與 Pi 同步</span>"
    if sync == "pending":
        return "<span class='pill warn' id='wifi-sync'>待 Pi 上線套用</span>"
    if sync == "error":
        return "<span class='pill bad' id='wifi-sync'>Pi 套用失敗</span>"
    return "<span class='pill' id='wifi-sync'>Pi 尚未回報</span>"


def wifi_aps_rows_html(st):
    rows = []
    for a in st.get("aps") or []:
        ssid = a.get("ssid") or ""
        sec = "開放網路（無密碼）" if a.get("security") == "open" else ("WPA/WPA2 密碼" + ("" if a.get("has_password") else "（未設定密碼）"))
        sub = "%s · 優先順序 %s" % (sec, esc(a.get("priority", 0)))
        if a.get("locked"):
            rows.append(
                "<div class='setrow wifi-ap locked' data-ssid=\"%s\"><div class='lbl'>%s <span class='pill lock'>🔒 最近連線・已鎖定</span>"
                "<small>%s</small></div><div class='btnrow'><button type='button' class='btn' disabled aria-disabled='true'>修改</button>"
                "<button type='button' class='btn danger' disabled aria-disabled='true'>刪除</button></div></div>"
                % (esc(ssid), esc(ssid), esc(sub)))
        else:
            rows.append(
                "<div class='setrow wifi-ap' data-ssid=\"%s\"><div class='lbl'>%s<small>%s</small></div><div class='btnrow'>"
                "<button type='button' class='btn' onclick='wifiEdit(this)'>修改</button>"
                "<button type='button' class='btn danger' onclick='wifiDelete(this)'>刪除</button></div></div>"
                % (esc(ssid), esc(ssid), esc(sub)))
    if not rows:
        rows.append("<div class='setrow'><div class='lbl muted'>%s</div></div>" % (
            "尚未設定 AP" if st.get("known") else "等待 Pi 連上 Server 回報目前的 AP 清單"))
    return "".join(rows)


def wifi_aps_settings_html(ctrl):
    if ctrl is None:
        return ""
    st = ctrl.wifi_ap_state()
    full = st["count"] >= st["max_aps"]
    err = ("<div class='ctrl-msg bad' id='wifi-err'>Pi 套用失敗：%s</div>" % esc(st.get("pi_error") or "")) if st.get("sync") == "error" else "<div class='ctrl-msg' id='wifi-err' hidden></div>"
    return (
        "<div class='sect'><h2>Wi-Fi 基地台（AP）設定</h2><span class='wifi-badges'><span class='pill' id='wifi-count'>%d / %d</span> %s</span></div>"
        "<div class='setlist' id='wifi-list'>%s</div>"
        "<div class='wifi-note'>前一個連線的 AP 無法修改或刪除，避免改錯斷聯。</div>"
        "<div class='btnrow wifi-actions'><button type='button' class='btn primary' id='wifi-add-btn' onclick='wifiAdd()' %s>新增 AP</button></div>"
        "<div class='setlist wifi-form' id='wifi-form' hidden>"
        "<div class='setrow'><div class='lbl' id='wifi-form-title'>新增 AP</div></div>"
        "<div class='setrow'><label class='lbl' for='wifi-ssid'>SSID</label><input type='text' id='wifi-ssid' maxlength='32' autocomplete='off' autocapitalize='off' spellcheck='false'></div>"
        "<div class='setrow'><label class='lbl' for='wifi-sec'>加密方式</label><select id='wifi-sec' onchange='wifiSecChange()'>"
        "<option value='wpa'>WPA/WPA2 密碼</option><option value='open'>開放網路（無密碼）</option></select></div>"
        "<div class='setrow' id='wifi-pw-row'><label class='lbl' for='wifi-pw'>密碼<small id='wifi-pw-hint'>8–63 個字元</small></label>"
        "<input type='password' id='wifi-pw' autocomplete='new-password'></div>"
        "<div class='setrow'><label class='lbl' for='wifi-prio'>優先順序<small>數字越大越優先</small></label>"
        "<input type='number' id='wifi-prio' min='-999' max='999' step='1' inputmode='numeric' placeholder='自動'></div>"
        "<div class='setrow'><div class='btnrow'><button type='button' class='btn' onclick='wifiCancel()'>取消</button>"
        "<button type='button' class='btn primary' id='wifi-save' onclick='wifiSave()'>儲存</button></div></div>"
        "</div>"
        "<div class='ctrl-msg' id='wifi-msg'></div>%s"
    ) % (st["count"], st["max_aps"], _wifi_sync_badge(st), wifi_aps_rows_html(st),
         "disabled" if (full or not st.get("known")) else "", err)


WIFI_APS_CSS = """
.wifi-badges{display:inline-flex;gap:6px;align-items:center}
.pill.lock{color:var(--accent);background:color-mix(in srgb,var(--accent) 14%%,transparent)}
.wifi-ap .lbl{min-width:0;overflow-wrap:anywhere}
.wifi-ap.locked .btn[disabled]{opacity:.35;cursor:not-allowed}
.wifi-note{font-size:12px;color:var(--mut);margin:6px 4px 0}
.wifi-actions{margin-top:10px;justify-content:flex-end}
.wifi-form{margin-top:10px}
.wifi-form input[type=text],.wifi-form input[type=password],.wifi-form input[type=number],.wifi-form select{min-height:38px;border-radius:10px;border:1px solid var(--line);background:var(--panel2);color:var(--txt);font-size:16px;padding:0 10px;max-width:60%%;min-width:0}
.wifi-form .lbl{flex:none}
.ctrl-msg.bad{color:var(--bad)}
"""

WIFI_APS_JS = r"""
var wifiEditSsid=null, wifiEditHadPw=false, wifiState=null;
function wifiEsc(s){ return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];}); }
function wifiMsg(t,bad){ var m=document.getElementById('wifi-msg'); if(m){ m.textContent=t||''; m.className='ctrl-msg'+(bad?' bad':''); } }
function wifiRender(st){
  if(!st) return; wifiState=st;
  var list=document.getElementById('wifi-list'); if(!list) return;
  var h='';
  (st.aps||[]).forEach(function(a){
    var sec=a.security==='open'?'開放網路（無密碼）':('WPA/WPA2 密碼'+(a.has_password?'':'（未設定密碼）'));
    var sub=wifiEsc(sec)+' · 優先順序 '+wifiEsc(a.priority);
    if(a.locked){
      h+="<div class='setrow wifi-ap locked' data-ssid=\""+wifiEsc(a.ssid)+"\"><div class='lbl'>"+wifiEsc(a.ssid)+" <span class='pill lock'>🔒 最近連線・已鎖定</span><small>"+sub+"</small></div><div class='btnrow'><button type='button' class='btn' disabled aria-disabled='true'>修改</button><button type='button' class='btn danger' disabled aria-disabled='true'>刪除</button></div></div>";
    }else{
      h+="<div class='setrow wifi-ap' data-ssid=\""+wifiEsc(a.ssid)+"\"><div class='lbl'>"+wifiEsc(a.ssid)+"<small>"+sub+"</small></div><div class='btnrow'><button type='button' class='btn' onclick='wifiEdit(this)'>修改</button><button type='button' class='btn danger' onclick='wifiDelete(this)'>刪除</button></div></div>";
    }
  });
  if(!h) h="<div class='setrow'><div class='lbl'>"+(st.known?'尚未設定 AP':'等待 Pi 連上 Server 回報目前的 AP 清單')+"</div></div>";
  list.innerHTML=h;
  var c=document.getElementById('wifi-count'); if(c) c.textContent=st.count+' / '+st.max_aps;
  var b=document.getElementById('wifi-sync');
  if(b){ var m={synced:['ok','已與 Pi 同步'],pending:['warn','待 Pi 上線套用'],error:['bad','Pi 套用失敗'],unknown:['','Pi 尚未回報']}[st.sync]||['','Pi 尚未回報']; b.className='pill '+m[0]; b.textContent=m[1]; }
  var add=document.getElementById('wifi-add-btn'); if(add) add.disabled=(st.count>=st.max_aps)||!st.known;
  var e=document.getElementById('wifi-err'); if(e){ if(st.sync==='error'){ e.hidden=false; e.className='ctrl-msg bad'; e.textContent='Pi 套用失敗：'+(st.pi_error||''); } else { e.hidden=true; } }
}
function wifiRefresh(){ fetch('/web/control/wifi-aps').then(function(r){return r.json();}).then(wifiRender).catch(function(){}); }
function wifiRowSsid(btn){ return btn.closest('.wifi-ap').getAttribute('data-ssid'); }
function wifiFind(ssid){ var l=(wifiState&&wifiState.aps)||[]; for(var i=0;i<l.length;i++) if(l[i].ssid===ssid) return l[i]; return null; }
function wifiSecChange(){ var o=document.getElementById('wifi-sec').value==='open'; document.getElementById('wifi-pw-row').style.display=o?'none':''; }
function wifiShowForm(title){ document.getElementById('wifi-form-title').textContent=title; document.getElementById('wifi-form').hidden=false; wifiSecChange(); }
function wifiAdd(){
  wifiEditSsid=null; wifiEditHadPw=false;
  document.getElementById('wifi-ssid').value=''; document.getElementById('wifi-sec').value='wpa';
  document.getElementById('wifi-pw').value=''; document.getElementById('wifi-prio').value='';
  document.getElementById('wifi-pw-hint').textContent='8–63 個字元';
  wifiShowForm('新增 AP'); wifiMsg('');
}
function wifiEdit(btn){
  var ssid=wifiRowSsid(btn); var a=wifiFind(ssid)||{ssid:ssid,security:'wpa'};
  wifiEditSsid=ssid; wifiEditHadPw=!!a.has_password;
  document.getElementById('wifi-ssid').value=ssid; document.getElementById('wifi-sec').value=a.security||'wpa';
  document.getElementById('wifi-pw').value=''; document.getElementById('wifi-prio').value=(a.priority==null?'':a.priority);
  document.getElementById('wifi-pw-hint').textContent=wifiEditHadPw?'留空代表維持原密碼':'8–63 個字元';
  wifiShowForm('修改 AP'); wifiMsg('');
}
function wifiCancel(){ document.getElementById('wifi-form').hidden=true; document.getElementById('wifi-pw').value=''; wifiEditSsid=null; }
function wifiPost(path,body,okText){
  wifiMsg('儲存中…');
  return fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-TeslaUSB-UI':'1'},body:JSON.stringify(body)})
   .then(function(r){ return r.json().then(function(d){ return {ok:r.ok,d:d}; }); })
   .then(function(res){
     if(res.d&&res.d.wifi_aps) wifiRender(res.d.wifi_aps);
     if(!res.ok){ wifiMsg(res.d.error||'儲存失敗',true); return false; }
     var st=res.d.wifi_aps||{};
     wifiMsg(st.sync==='pending'?(st.pi_connected?'已儲存，Pi 連線中，稍後自動套用':'已儲存，待 Pi 上線套用'):okText);
     return true;
   }).catch(function(e){ wifiMsg('連線錯誤：'+e,true); return false; });
}
function wifiSave(){
  var ssid=document.getElementById('wifi-ssid').value;
  var sec=document.getElementById('wifi-sec').value;
  var pw=document.getElementById('wifi-pw').value;
  var pr=document.getElementById('wifi-prio').value.trim();
  if(!ssid.trim()){ wifiMsg('SSID 不可空白',true); return; }
  var body={ssid:ssid,security:sec};
  if(pr!==''){ var n=parseInt(pr,10); if(isNaN(n)||String(n)!==pr){ wifiMsg('優先順序請輸入整數',true); return; } body.priority=n; }
  if(sec==='wpa'&&pw!=='') body.password=pw;
  var p;
  if(wifiEditSsid===null){
    if(sec==='wpa'&&pw===''){ wifiMsg('WPA/WPA2 加密的 AP 必須輸入密碼',true); return; }
    p=wifiPost('/web/control/wifi-aps/add',body,'已儲存');
  }else{
    body.ssid=wifiEditSsid; body.new_ssid=ssid;
    p=wifiPost('/web/control/wifi-aps/edit',body,'已儲存');
  }
  p.then(function(ok){ if(ok) wifiCancel(); });
}
function wifiDelete(btn){
  var ssid=wifiRowSsid(btn);
  if(!confirm('確定要刪除 AP「'+ssid+'」？')) return;
  wifiPost('/web/control/wifi-aps/delete',{ssid:ssid},'已刪除');
}
var _wifiTimer=null; function wifiInit(){ if(document.getElementById('wifi-list')){ wifiRefresh(); if(!_wifiTimer) _wifiTimer=setInterval(wifiRefresh, 15000); } } window.wifiInit=wifiInit; document.addEventListener('DOMContentLoaded', wifiInit);
"""


# ---------------------------------------------------------------- diagnostics: per-SSID transfer speed stats + 隱藏無待傳 filter
UNKNOWN_SSID = "未記錄 SSID"


def _speed_color(bps):
    """Same palette as the session card time bars: green >= 2 MB/s, blue 0.5-2 MB/s, orange < 0.5 MB/s."""
    mb = (bps or 0) / MB_
    if mb >= 2:
        return "#34C759"
    if mb >= 0.5:
        return "#007AFF"
    return "#FF9500"


def session_speed_sample(s):
    """Transfer sample of one session for the per-SSID stats, or None if it moved no data / has no usable duration.

    Returns dict(ssid, bytes, files, sec, bps, rssi, ts). Speed = bytes / rsync transfer span (fallback: the
    session average speed recorded by the Server).
    """
    tr = s.get("transfer") or {}
    nbytes = int(tr.get("bytes") or 0)
    if nbytes <= 0:
        return None
    sec = None
    tdur = s.get("transfer_duration_sec")
    if tdur and float(tdur) > 0 and not s.get("transfer_ongoing"):
        sec = float(tdur)
    elif tr.get("avg_bps"):
        sec = nbytes / float(tr["avg_bps"])
    elif s.get("transfer_start_ts"):
        end = s.get("transfer_end_ts") or s.get("last_ts")
        if end and end > s["transfer_start_ts"]:
            sec = float(end - s["transfer_start_ts"])
    if not sec or sec <= 0:
        return None
    w = s.get("wifi") or {}
    ssid = (w.get("ssid") or "").strip() or UNKNOWN_SSID
    rssi = w.get("rssi_dbm")
    return {"ssid": ssid, "bytes": nbytes, "files": int(tr.get("files") or 0), "sec": sec,
            "bps": nbytes / sec, "rssi": int(rssi) if rssi is not None else None,
            "ts": float(s.get("start_ts") or 0)}


def ssid_speed_stats(sessions):
    """Group data-bearing transfer sessions by SSID.

    Per SSID: weighted average speed (total bytes / total transfer seconds), min/max session speed, session count,
    total files/bytes, average RSSI. Sorted by total bytes (desc), then weighted speed (desc), then SSID.
    """
    groups = {}
    for s in sessions or []:
        smp = session_speed_sample(s)
        if not smp:
            continue
        g = groups.setdefault(smp["ssid"], {"ssid": smp["ssid"], "sessions": 0, "files": 0, "bytes": 0,
                                          "sec": 0.0, "speeds": [], "rssis": [], "last_ts": 0.0})
        g["sessions"] += 1
        g["files"] += smp["files"]
        g["bytes"] += smp["bytes"]
        g["sec"] += smp["sec"]
        g["speeds"].append(smp["bps"])
        if smp["rssi"] is not None:
            g["rssis"].append(smp["rssi"])
        g["last_ts"] = max(g["last_ts"], smp["ts"])
    out = []
    for g in groups.values():
        out.append({
            "ssid": g["ssid"], "sessions": g["sessions"], "files": g["files"], "bytes": g["bytes"],
            "sec": g["sec"], "avg_bps": g["bytes"] / g["sec"] if g["sec"] > 0 else None,
            "min_bps": min(g["speeds"]), "max_bps": max(g["speeds"]),
            "avg_rssi": (sum(g["rssis"]) / float(len(g["rssis"]))) if g["rssis"] else None,
            "last_ts": g["last_ts"],
        })
    out.sort(key=lambda r: (-r["bytes"], -(r["avg_bps"] or 0), r["ssid"]))
    return out


def filter_sessions_range(sessions, rng, now=None):
    """Same windows as the client-side 今天 / 近 7 日 / 全部 filter (by session start)."""
    now = time.time() if now is None else now
    if rng == "today":
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        return [s for s in sessions if float(s.get("start_ts") or 0) >= midnight]
    if rng == "week":
        return [s for s in sessions if now - float(s.get("start_ts") or 0) <= 7 * 86400]
    return list(sessions)


def _dur_short(sec):
    sec = int(round(sec or 0))
    if sec < 60:
        return "%d 秒" % sec
    if sec < 3600:
        return "%d 分鐘" % int(round(sec / 60.0))
    return "%d 小時 %d 分" % (sec // 3600, int(round((sec % 3600) / 60.0)))


def ssid_speed_rows_html(stats):
    if not stats:
        return "<div class='muted spd-empty'>此期間沒有實際傳輸資料的紀錄</div>"
    top = max([r["avg_bps"] or 0 for r in stats] or [0])
    rows = []
    for r in stats:
        avg = r["avg_bps"] or 0
        pct = int(max(4, min(100, round(avg / top * 100)))) if top > 0 else 4
        rng = (_speed_txt(r["min_bps"]) if abs(r["max_bps"] - r["min_bps"]) < 1 else
               "%s – %s" % (_speed_txt(r["min_bps"]), _speed_txt(r["max_bps"])))
        meta = "%d 次傳輸 · %d 檔 · %s · 傳輸 %s" % (r["sessions"], r["files"], R.hb(int(r["bytes"])), _dur_short(r["sec"]))
        if r["avg_rssi"] is not None:
            meta += " · 平均 %d dBm" % int(round(r["avg_rssi"]))
        rows.append(
            "<div class='spd-row'><div class='spd-top'><b>%s</b><span class='spd-avg'>%s</span></div>"
            "<div class='spd-track'><i style='width:%d%%;background:%s'></i></div>"
            "<div class='spd-meta'><span>%s</span><span>範圍 %s</span></div></div>" % (
                esc(_redact_ips(r["ssid"])), esc(_speed_txt(avg)), pct, _speed_color(avg), esc(meta), esc(rng)))
    return "".join(rows)


def ssid_speed_card_html(sessions, now=None):
    """傳輸速率統計 card: one block per time range; the range filter shows the matching block."""
    blocks = []
    for rng in ("today", "week", "all"):
        stats = ssid_speed_stats(filter_sessions_range(sessions or [], rng, now))
        blocks.append("<div class='spd-range' data-spd-range='%s'%s>%s</div>" % (
            rng, "" if rng == "all" else " hidden", ssid_speed_rows_html(stats)))
    return ("<div class='spd-card panel' id='ssid-speed'><div class='spd-head'>"
            "<small>依 SSID · 平均 = 總資料量 ÷ 總傳輸時間</small></div>%s</div>" % "".join(blocks))


def ssid_speed_section_html(sessions, now=None):
    """Standalone 傳輸速率統計 section: its own section header + card, placed above 連線階段紀錄.

    Follows the 今天 / 近 7 日 / 全部 range filter; independent of the 隱藏無待傳 toggle (which only
    affects the 連線階段紀錄 cards).
    """
    return ("<div class='sect spd-sect' id='speed-sect'><h2>傳輸速率統計</h2></div>"
            + ssid_speed_card_html(sessions, now))


def is_no_pending_session(s):
    """True for a finished session that simply had nothing to send (無檔案待傳).

    Failures, interruptions / pending, ongoing sessions and anything that moved data are never hidden.
    """
    tr = s.get("transfer") or {}
    if int(tr.get("files") or 0) > 0 or int(tr.get("bytes") or 0) > 0:
        return False
    if s.get("ongoing"):
        return False
    title, kind, outcome = session_status(s)
    if outcome in ("failed", "pending", "live"):
        return False
    if s.get("transfer_ongoing"):
        return False
    return title == "無檔案待傳" or (tr.get("summary") == "無檔案待傳" and outcome == "success")


def connlog_head_html():
    return ("<div class='sect connlog-head'><h2>連線階段紀錄</h2>"
            "<button type='button' class='hide-empty-chip on' id='hide-empty' aria-pressed='true'>隱藏無待傳</button></div>"
            "<div class='connlog-count muted' id='connlog-count' hidden></div>"
            "<div class='panel muted connlog-none' id='connlog-none' style='padding:16px' hidden>此期間的紀錄都是無檔案待傳，已全部隱藏</div>")


SPEED_STATS_CSS = """
.spd-card{background:var(--panel);border:0;border-radius:var(--card-r,22px);box-shadow:var(--card-sh,0 2px 12px rgba(0,0,0,.04));padding:14px 16px;margin-top:0}
.spd-sect{margin-bottom:8px}
.spd-head{display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap}
.spd-head b{font-size:16px}.spd-head small{font-size:12px;color:var(--mut)}
.spd-row{margin-top:12px}
.spd-top{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.spd-top b{font-size:14.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.spd-avg{font-size:15px;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}
.spd-track{height:8px;border-radius:999px;background:#EDEDF2;overflow:hidden;margin-top:6px}
.spd-track i{display:block;height:100%;border-radius:999px}
.spd-meta{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--mut);margin-top:5px;font-variant-numeric:tabular-nums}
.spd-empty{padding:12px 0 2px;font-size:13.5px}
.connlog-head{align-items:center}
.hide-empty-chip{border:1px solid var(--line);background:var(--panel);color:var(--txt);font:inherit;font-size:13px;font-weight:600;border-radius:999px;padding:5px 12px;min-height:30px;cursor:pointer;touch-action:manipulation;white-space:nowrap}
.hide-empty-chip.on{background:var(--accent,#007AFF);border-color:transparent;color:#fff}
.connlog-count{font-size:12.5px;margin:-4px 4px 8px}
.sc-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)}
.sc-metrics .sm-cell{min-width:0;text-align:center;padding:2px 2px}
.sc-metrics .sm-v{font-size:16px;font-weight:700;letter-spacing:-.2px;font-variant-numeric:tabular-nums;white-space:nowrap;color:var(--txt)}
.sc-metrics .sm-v.ok{color:#248A3D}.sc-metrics .sm-v.bad{color:#D70015}
.sc-metrics .sm-l{font-size:11.5px;color:var(--mut);margin-top:2px;white-space:nowrap}
@media (max-width:340px){.sc-metrics .sm-v{font-size:14.5px}}
.scard .rc-sub{white-space:normal;overflow:visible;text-overflow:clip}
.hidden-e{display:none!important}
"""

SPEED_STATS_JS = """(function(){
var KEY='diag.hideEmpty';
var hide=true;
try{ var sv=localStorage.getItem(KEY); if(sv==='0') hide=false; }catch(e){}
var range='today';
function syncRange(){ var on=document.querySelector('.segp [data-filter].on'); if(on) range=on.getAttribute('data-filter')||'all'; }
function inRange(ts){
  var now=Date.now()/1000;
  if(range==='week') return (now-ts)<=7*86400;
  if(range==='today'){ var mid=new Date(); mid.setHours(0,0,0,0); return ts>=mid.getTime()/1000; }
  return true;
}
function refresh(){
  var chip=document.getElementById('hide-empty'); if(!chip) return;
  syncRange();
  chip.classList.toggle('on',hide); chip.setAttribute('aria-pressed',hide?'true':'false');
  var shown=0, hidden=0, total=0;
  document.querySelectorAll("[data-rec='s']").forEach(function(c){
    var ts=parseFloat(c.getAttribute('data-ts')||'0');
    var empty=c.getAttribute('data-empty')==='1';
    c.classList.toggle('hidden-e', hide&&empty);
    if(!inRange(ts)) return;
    total++;
    if(hide&&empty) hidden++; else shown++;
  });
  var cnt=document.getElementById('connlog-count'), none=document.getElementById('connlog-none');
  if(cnt){
    if(hide){ cnt.hidden=false; cnt.textContent='顯示 '+shown+' 筆，已隱藏 '+hidden+' 筆無待傳'; }
    else { cnt.hidden=true; cnt.textContent=''; }
  }
  if(none) none.hidden=!(hide&&total>0&&shown===0);
  document.querySelectorAll('[data-spd-range]').forEach(function(b){ b.hidden=b.getAttribute('data-spd-range')!==range; });
  if(hide){ document.querySelectorAll('#connlog-panel .more-fold').forEach(function(d){ d.open=true; }); }
}
document.addEventListener('click',function(ev){
  var c=ev.target.closest&&ev.target.closest('#hide-empty');
  if(c){
    hide=!hide;
    try{ localStorage.setItem(KEY,hide?'1':'0'); }catch(e){}
    refresh();
    return;
  }
  var t=ev.target.closest&&ev.target.closest('[data-filter]');
  if(!t) return;
  range=t.getAttribute('data-filter')||'all';
  setTimeout(refresh,0);
});
window.TSUSB_INIT_CONNLOG=refresh;
refresh();
})();"""



if __name__ == "__main__":
    main()

