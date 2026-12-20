#!/usr/bin/env python3
"""teslausb-report: sessions and upload totals for the teslausb Pi, built from
data/events.tsv written by rsync-wrap.sh (runs on the NAS, python 3.8+).

  teslausb-report                 last 15 sessions + daily totals (last 14 days)
  teslausb-report -n 40           last 40 sessions
  teslausb-report --days 30       daily totals for 30 days
  teslausb-report --connections   raw per-SSH-connection list instead of sessions
  teslausb-report --csv           sessions as CSV
  teslausb-report --src IP        other source IP (default: PI_TAILSCALE_IP or all)

Average speed (MB/s, 1 MB = 1048576 bytes) = bytes uploaded / transfer time.
  transfer time = time spent inside the rsync connections that carried data (millisecond timing
  recorded by the wrapper; older records only have whole seconds, so their transfer times are
  rough). Idle gaps between connections and zero-byte connections (marks, probes) are not counted.
  If an rsync log contains a transfer rate reported by rsync itself ("... bytes/sec"), that rate is
  used for that connection instead. '-' means no data-carrying rsync connection.

A *session* = consecutive SSH connections from the Pi whose gaps are <= --gap minutes
(teslausb opens one rsync connection per clip folder, plus tiny probe connections).
"""
import argparse, os, re, sys, time, csv
from datetime import datetime
from collections import OrderedDict

BASE = os.environ.get("STATE_DIR") or os.environ.get("TESLAUSB_MON") or "/data/state"
EV = os.path.join(BASE, "events.tsv")
RL = os.path.join(BASE, "rsynclogs")
PI = os.environ.get("PI_TAILSCALE_IP", "all")

RATE_RE = re.compile(r"\s([\d.,]+)\s*([kMGT]?)(i?)B?/s(?:ec)?\b")
LOG_TS = re.compile(r"^(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) ")
ITEM_FILE = re.compile(r"\] >f")

def log_info(cid):
    """Read the per-connection rsync log written by the wrapper.
    Returns (rate_bps or None, first_ts epoch or None, last_file_ts epoch or None)."""
    path = os.path.join(RL, cid + ".log")
    rate = first = lastf = None
    try:
        with open(path, errors="replace") as f:
            for line in f:
                m = LOG_TS.match(line)
                t = None
                if m:
                    try: t = datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S").timestamp()
                    except ValueError: t = None
                if t is not None and first is None: first = t
                if t is not None and ITEM_FILE.search(line): lastf = t
                if "bytes/sec" in line or "B/s" in line:
                    r = RATE_RE.search(line)
                    if r:
                        v = float(r.group(1).replace(",", ""))
                        mult = {"": 1, "k": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}[r.group(2)]
                        rate = v * mult
    except OSError:
        pass
    return rate, first, lastf

def load():
    conns = OrderedDict()
    if not os.path.exists(EV):
        return []
    with open(EV, errors="replace") as f:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if len(p) < 2:
                continue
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
        if c["end"] is None:  # wrapper killed or still running
            lg = os.path.join(RL, c["id"] + ".log")
            if now - c["start"] < 600:
                c["end"] = int(now); c["rc"] = "run"
            else:
                c["end"] = int(os.path.getmtime(lg)) if os.path.exists(lg) else c["start"]
                c["rc"] = "lost"
    for c in conns.values():
        c["xfer_ms"] = None; c["rate_bps"] = None
        if c["kind"] == "rsync" and c["bytes"] > 0:
            rate, first, lastf = log_info(c["id"])
            if rate: c["rate_bps"] = rate
            if "elapsed_ms" in c:
                ms = c["elapsed_ms"]
                # trim ssh/rsync startup: the first rsync log line (1 s resolution) marks when rsync began
                if first is not None:
                    end_ms = c["start"] * 1000 + ms
                    trimmed = end_ms - first * 1000
                    if 0 < trimmed < ms: ms = trimmed
                c["xfer_ms"] = ms
            else:
                # old records: whole seconds only. Prefer the span of the rsync log when it is longer.
                sec = c["end"] - c["start"]
                if first is not None and lastf is not None and lastf - first > sec: sec = lastf - first
                c["xfer_ms"] = sec * 1000
    return sorted(conns.values(), key=lambda c: c["start"])

def sessions(conns, gap):
    out = []
    for c in conns:
        s = out[-1] if out else None
        if s and c["start"] - s["end"] <= gap:
            s["end"] = max(s["end"], c["end"]); s["conns"].append(c)
        else:
            out.append(dict(start=c["start"], end=c["end"], conns=[c]))
    for s in out:
        cs = s["conns"]
        s["bytes"] = sum(c["bytes"] for c in cs)
        s["files"] = sum(c["files"] for c in cs)
        bad = [c for c in cs if c["rc"] not in (0, 24, "run")]
        if any(c["rc"] == "run" for c in cs): s["status"] = "running"
        elif any(c["rc"] == "lost" for c in cs): s["status"] = "lost-end"
        elif bad: s["status"] = "interrupted" if any(c["partial"] for c in bad) else "error(rc=%s)" % bad[0]["rc"]
        else: s["status"] = "ok"
        s["dur"] = s["end"] - s["start"]
        s["sb"], s["sms"] = speed_parts(cs)
        s["speed"] = avg_speed(s["sb"], s["sms"])
    return out

MB = 1024.0 * 1024.0

def speed_parts(cs):
    """(bytes, milliseconds) of the data-carrying rsync connections."""
    b = ms = 0.0
    for c in cs:
        if c["kind"] != "rsync" or c["bytes"] <= 0 or not c.get("xfer_ms"):
            continue
        if c.get("rate_bps"):          # rsync's own rate: equivalent time = bytes / rate
            b += c["bytes"]; ms += c["bytes"] / c["rate_bps"] * 1000.0
        else:
            b += c["bytes"]; ms += c["xfer_ms"]
    return b, ms

def avg_speed(b, ms):
    return (b / MB) / (ms / 1000.0) if ms > 0 and b > 0 else None

def hs(v):
    return "-" if v is None else "%.2f" % v

def hb(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024

def hd(sec):
    sec = int(sec); h, r = divmod(sec, 3600); m, s = divmod(r, 60)
    return "%dh%02dm%02ds" % (h, m, s) if h else ("%dm%02ds" % (m, s) if m else "%ds" % s)

ts = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))

def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("-n", type=int, default=15); a.add_argument("--days", type=int, default=14)
    a.add_argument("--gap", type=int, default=10, help="minutes between connections that still count as one session")
    a.add_argument("--src", default=PI); a.add_argument("--connections", action="store_true")
    a.add_argument("--csv", action="store_true")
    o = a.parse_args()
    conns = [c for c in load() if o.src == "all" or c["src"] == o.src]
    if not conns:
        print("No connections recorded yet from %s (file: %s)." % (o.src, EV)); return
    if o.connections:
        print("%-19s %-8s %-9s %-6s %5s %10s %10s  %s" % ("start", "dur", "kind", "rc", "files", "bytes", "avg MB/s", "src"))
        for c in conns[-o.n:]:
            sp = avg_speed(*speed_parts([c]))
            print("%-19s %-8s %-9s %-6s %5d %10s %10s  %s" % (ts(c["start"]), hd(c["end"] - c["start"]), c["kind"], c["rc"], c["files"], hb(c["bytes"]), hs(sp), c["src"]))
        return
    ss = sessions(conns, o.gap * 60)
    if o.csv:
        w = csv.writer(sys.stdout); w.writerow(["start", "end", "duration_s", "connections", "files", "bytes", "transfer_s", "avg_speed_MBps", "status"])
        for s in ss: w.writerow([ts(s["start"]), ts(s["end"]), s["dur"], len(s["conns"]), s["files"], s["bytes"], "%.3f" % (s["sms"] / 1000.0), "" if s["speed"] is None else "%.3f" % s["speed"], s["status"]])
        return
    print("teslausb sessions (source %s, gap %d min) -- newest last" % (o.src, o.gap))
    print("%-19s  %-19s  %-9s %5s %5s %10s %10s  %s" % ("start", "end", "duration", "conns", "files", "uploaded", "avg MB/s", "status"))
    for s in ss[-o.n:]:
        print("%-19s  %-19s  %-9s %5d %5d %10s %10s  %s" % (ts(s["start"]), ts(s["end"]), hd(s["dur"]), len(s["conns"]), s["files"], hb(s["bytes"]), hs(s["speed"]), s["status"]))
    print("\nDaily totals (last %d days)" % o.days)
    print("%-10s %8s %9s %5s %10s %10s" % ("date", "sessions", "connected", "files", "uploaded", "avg MB/s"))
    days = OrderedDict()
    for s in ss:
        d = time.strftime("%Y-%m-%d", time.localtime(s["start"]))
        t = days.setdefault(d, [0, 0, 0, 0, 0.0, 0.0]); t[0] += 1; t[1] += s["dur"]; t[2] += s["files"]; t[3] += s["bytes"]; t[4] += s["sb"]; t[5] += s["sms"]
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - o.days * 86400))
    tot = [0, 0, 0, 0, 0.0, 0.0]
    for d, t in days.items():
        if d >= cutoff:
            print("%-10s %8d %9s %5d %10s %10s" % (d, t[0], hd(t[1]), t[2], hb(t[3]), hs(avg_speed(t[4], t[5]))))
            tot = [x + y for x, y in zip(tot, t)]
    print("%-10s %8d %9s %5d %10s %10s" % ("TOTAL", tot[0], hd(tot[1]), tot[2], hb(tot[3]), hs(avg_speed(tot[4], tot[5]))))
    print("\nNote: 'connected' = first-to-last SSH activity of each session, not total time the Pi was on Wi-Fi.")
    print("      'avg MB/s' = uploaded bytes / time inside data-carrying rsync connections (idle gaps excluded); 1 MB = 1048576 bytes.")

if __name__ == "__main__":
    main()
