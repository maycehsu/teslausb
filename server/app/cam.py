"""TeslaCam footage index for the teslausb-monitor web app (Python 3.8+, stdlib only, read-only).

Layout written by teslausb's rsync archive (rsync -R relative to the car's TeslaCam folder):
    <CAM_ROOT>/SentryClips/<YYYY-MM-DD_HH-MM-SS>/<YYYY-MM-DD_HH-MM-SS>-<camera>.mp4, event.json, thumb.png
    <CAM_ROOT>/SavedClips/<event>/...
    <CAM_ROOT>/RecentClips/...   (only if ARCHIVE_RECENTCLIPS=true; files may sit directly in RecentClips or in date folders)
A nested <CAM_ROOT>/TeslaCam/ is also accepted.  Nothing here ever writes into CAM_ROOT.
"""
import json, os, re, struct, threading, time, calendar

CAM_ROOT = os.environ.get("TESLACAM_DIR") or os.environ.get("TESLAUSB_CAM_ROOT") or "/data/teslacam"
TYPES = (("SentryClips", "sentry"), ("SavedClips", "saved"), ("RecentClips", "recent"))
CAMS = ("front", "back", "left_repeater", "right_repeater", "left_pillar", "right_pillar")
CLIP_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)-(front|back|left_repeater|right_repeater|left_pillar|right_pillar)\.mp4$")
SERVE_EXT = {".mp4": "video/mp4", ".png": "image/png", ".json": "application/json", ".jpg": "image/jpeg"}
RECENT_GAP = 90          # RecentClips files directly in a folder: new pseudo-event after a gap this long (s)
_dur_cache = {}
_lock = threading.Lock()


def set_root(path):
    global CAM_ROOT
    CAM_ROOT = path


def _local_epoch(y, mo, d, h, mi, s):
    # clip names are the car's local time (Asia/Taipei here); interpret in the NAS local zone
    return int(time.mktime((y, mo, d, h, mi, s, 0, 0, -1)))


def mp4_duration(path):
    """Duration (s) from the moov/mvhd box, or None. Cached by (size, mtime)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, int(st.st_mtime))
    with _lock:
        if key in _dur_cache:
            return _dur_cache[key]
    dur = None
    try:
        with open(path, "rb") as f:
            pos, end = 0, st.st_size
            while pos + 8 <= end:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8: break
                size, typ = struct.unpack(">I4s", hdr)
                hl = 8
                if size == 1:
                    size = struct.unpack(">Q", f.read(8))[0]; hl = 16
                elif size == 0:
                    size = end - pos
                if size < hl: break
                if typ == b"moov":
                    body = f.read(min(size - hl, 8 * 1024 * 1024))
                    i = 0
                    while i + 8 <= len(body):
                        bs, bt = struct.unpack(">I4s", body[i:i + 8])
                        if bt == b"mvhd":
                            v = body[i + 8]
                            if v == 1:
                                ts, du = struct.unpack(">IQ", body[i + 28:i + 40])
                            else:
                                ts, du = struct.unpack(">II", body[i + 20:i + 28])
                            if ts: dur = du / float(ts)
                            break
                        if bs < 8: break
                        i += bs
                    break
                pos += size
    except (OSError, struct.error, IndexError):
        dur = None
    with _lock:
        if len(_dur_cache) > 20000: _dur_cache.clear()
        _dur_cache[key] = dur
    return dur


def _roots():
    out = [CAM_ROOT]
    nested = os.path.join(CAM_ROOT, "TeslaCam")
    if os.path.isdir(nested): out.append(nested)
    return out


def _rel(p):
    return os.path.relpath(p, CAM_ROOT).replace(os.sep, "/")


def _clips_in(folder):
    """{ts_epoch: {cam: filename}} for clip files directly inside folder."""
    segs = {}
    try:
        names = os.listdir(folder)
    except OSError:
        return segs
    for n in names:
        m = CLIP_RE.match(n)
        if not m: continue
        g = m.groups()
        t = _local_epoch(*[int(x) for x in g[:6]])
        segs.setdefault(t, {})[g[6]] = n
    return segs


def _read_event_json(folder):
    try:
        with open(os.path.join(folder, "event.json"), encoding="utf-8", errors="replace") as f:
            j = json.load(f)
        return j if isinstance(j, dict) else None
    except (OSError, ValueError):
        return None


def _parse_iso_local(s):
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)", s or "")
    return _local_epoch(*[int(x) for x in m.groups()]) if m else None


def _make_event(eid, kind, folder, segs, with_durations=False):
    ts = sorted(segs)
    ev = _read_event_json(folder) if os.path.isdir(folder) else None
    cams = [c for c in CAMS if any(c in segs[t] for t in ts)]
    last_t = ts[-1]
    last_dur = None
    if with_durations or True:
        any_cam = segs[last_t].get("front") or next(iter(segs[last_t].values()))
        last_dur = mp4_duration(os.path.join(folder, any_cam))
    dur = (last_t - ts[0]) + (last_dur if last_dur else 60)
    thumb = os.path.join(folder, "thumb.png")
    trig = _parse_iso_local((ev or {}).get("timestamp")) if ev else None
    out = dict(id=eid, kind=kind, start=ts[0], end=ts[0] + dur, duration=round(dur, 1), segments=len(ts), cameras=cams,
               thumb=_rel(thumb) if os.path.isfile(thumb) else None, trigger=trig,
               reason=(ev or {}).get("reason"), city=(ev or {}).get("city"), street=(ev or {}).get("street"),
               lat=_num((ev or {}).get("est_lat")), lon=_num((ev or {}).get("est_lon")), camera=(ev or {}).get("camera"))
    if with_durations:
        seglist = []
        for t in ts:
            files = segs[t]
            d = None
            for c in ("front",) + CAMS:
                if c in files:
                    d = mp4_duration(os.path.join(folder, files[c]))
                    if d: break
            seglist.append(dict(start=t, offset=t - ts[0], duration=round(d, 3) if d else None,
                                files={c: _rel(os.path.join(folder, fn)) for c, fn in files.items()}))
        # unknown durations: up to the next segment, else 60 s
        for i, s in enumerate(seglist):
            if not s["duration"]:
                s["duration"] = (seglist[i + 1]["offset"] - s["offset"]) if i + 1 < len(seglist) else 60.0
        out["segments_detail"] = seglist
        out["duration"] = round(seglist[-1]["offset"] + seglist[-1]["duration"], 1)
        out["end"] = ts[0] + out["duration"]
        out["event_json"] = _rel(os.path.join(folder, "event.json")) if ev is not None else None
    return out


def _num(x):
    try:
        v = float(x)
        return v if v == v and abs(v) > 0.0001 else None
    except (TypeError, ValueError):
        return None


def _scan(with_durations_for=None):
    events = {}
    for root in _roots():
        for tdir, kind in TYPES:
            base = os.path.join(root, tdir)
            try:
                entries = sorted(os.listdir(base))
            except OSError:
                continue
            # event folders
            for n in entries:
                if n.startswith(".") or n.startswith("@"): continue
                p = os.path.join(base, n)
                if os.path.isdir(p) and not os.path.islink(p):
                    segs = _clips_in(p)
                    if segs:
                        eid = _rel(p)
                        events[eid] = (eid, kind, p, segs)
            # loose clips (RecentClips style): split on gaps
            loose = _clips_in(base)
            if loose:
                group = []; prev = None
                for t in sorted(loose):
                    if prev is not None and t - prev > RECENT_GAP:
                        _add_loose(events, base, kind, group, loose); group = []
                    group.append(t); prev = t
                if group: _add_loose(events, base, kind, group, loose)
    return events


def _add_loose(events, base, kind, group, loose):
    eid = _rel(base) + "/@" + time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(group[0]))
    events[eid] = (eid, kind, base, {t: loose[t] for t in group})


def list_events():
    evs = [_make_event(*v) for v in _scan().values()]
    evs.sort(key=lambda e: e["start"], reverse=True)
    return evs


def event_detail(eid):
    if not isinstance(eid, str) or len(eid) > 300: return None
    v = _scan().get(eid)
    return _make_event(*v, with_durations=True) if v else None


def resolve_file(rel):
    """Map a client path (relative to CAM_ROOT) to a real file inside CAM_ROOT, or None."""
    if not isinstance(rel, str) or not rel or len(rel) > 500 or "\x00" in rel or "\\" in rel:
        return None
    if rel.startswith("/") or any(part in ("", ".", "..") for part in rel.split("/")):
        return None
    ext = os.path.splitext(rel)[1].lower()
    if ext not in SERVE_EXT:
        return None
    root = os.path.realpath(CAM_ROOT)
    p = os.path.realpath(os.path.join(root, rel))
    if not p.startswith(root + os.sep) or not os.path.isfile(p):
        return None
    return p, SERVE_EXT[ext]
