"""Wi-Fi history from the Pi (pushed via `teslausb-wifi push`) for the teslausb-monitor web page.

data/wifi.tsv lines (same format as the Pi's wifilog.sh):
  YYYY-MM-DD HH:MM:SS <TAB> CHANGE|beat <TAB> SSID ("-" = not associated) <TAB> sig=<dBm|-> <TAB> freq=<MHz|->
  <TAB> rate=<Mbps|-> <TAB> nas=up|down <TAB> rsync|idle
"""
import re, time
from datetime import datetime

LINE = re.compile(
    r"^(\d{4}-(?:0\d|1[0-2])-(?:[0-2]\d|3[01]) (?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)\t(CHANGE|beat)\t([^\t\x00-\x1f\x7f]{1,64})"
    r"\tsig=(-\d{1,3}|-)\tfreq=(\d{1,5}|-)\trate=(?:\d{1,4}(?:\.\d{1,2})?|-)\tnas=(up|down)\t(rsync|idle)$")
GAP_S = 15 * 60          # no log line for longer than this => logger/Pi was off: shown as 無紀錄


def parse(text):
    rows = []
    for line in (text or "").splitlines():
        m = LINE.match(line.rstrip("\r"))
        if not m:
            continue
        try:
            t = int(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp())
        except (ValueError, OverflowError):
            continue
        rows.append(dict(t=t, seq=len(rows), ts=m.group(1), ev=m.group(2), ssid=m.group(3),
                         sig=None if m.group(4) == "-" else int(m.group(4)),
                         freq=None if m.group(5) == "-" else int(m.group(5)),
                         nas=m.group(6), rs=m.group(7)))
    rows.sort(key=lambda r: r["t"])
    return rows


def _new(kind, r):
    return dict(kind=kind, ssid=r["ssid"] if kind == "conn" else None, start=r["t"], end=r["t"], sigs=[], nas_up=0, nas_down=0,
                freq=r["freq"], samples=0, open=False)


def _add(seg, r):
    seg["end"] = r["t"]; seg["samples"] += 1
    if r["sig"] is not None: seg["sigs"].append(r["sig"])
    if r["nas"] == "up": seg["nas_up"] += 1
    else: seg["nas_down"] += 1
    if r["freq"]: seg["freq"] = r["freq"]


def segments(rows, now=None):
    """Connection periods (same SSID) and disconnected periods (SSID '-'), split by long gaps (無紀錄)."""
    out = []
    cur = None
    prev = None
    for r in rows:
        kind = "disc" if r["ssid"] == "-" else "conn"
        if cur is not None and prev is not None and r["t"] - prev["t"] > GAP_S:
            cur["end"] = prev["t"]
            out.append(cur)
            out.append(dict(kind="gap", ssid=None, start=prev["t"], end=r["t"], sigs=[], nas_up=0, nas_down=0, freq=None, samples=0, open=False))
            cur = None
        if cur is None or cur["kind"] != kind or (kind == "conn" and cur["ssid"] != r["ssid"]):
            if cur is not None:
                cur["end"] = r["t"]          # the period ends when the next state begins
                out.append(cur)
            cur = _new(kind, r)
        _add(cur, r)
        prev = r
    if cur is not None:
        cur["open"] = True
        out.append(cur)
    for s in out:
        sg = s["sigs"]
        s["sig_min"] = min(sg) if sg else None
        s["sig_max"] = max(sg) if sg else None
        s["sig_avg"] = round(sum(sg) / len(sg), 1) if sg else None
        s["dur"] = max(0, s["end"] - s["start"])
    return out


def upload_wifi(segs_rows, start, end):
    """SSID(s) and average signal of the Wi-Fi samples during an upload session [start, end]."""
    rows = [r for r in segs_rows if start - 60 <= r["t"] <= end + 60]
    if not rows:
        # fall back to the last known state before the session, if recent
        before = [r for r in segs_rows if r["t"] < start and start - r["t"] <= 3600]
        if not before:
            return None
        rows = [before[-1]]
    ssids = []
    for r in rows:
        s = "斷線" if r["ssid"] == "-" else r["ssid"]
        if s not in ssids: ssids.append(s)
    sigs = [r["sig"] for r in rows if r["sig"] is not None and r["ssid"] != "-"]
    return dict(ssid=" → ".join(ssids), avg=round(sum(sigs) / len(sigs)) if sigs else None)
