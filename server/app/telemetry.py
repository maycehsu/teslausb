"""Driving telemetry (speed, steering, pedals, gear, blinkers, Autopilot, GPS) from Tesla dashcam MP4s.

Tesla firmware 2025.44.25+ (HW3 or newer) embeds one protobuf message per video frame as an H.264 SEI NAL
(user data unregistered; layout: 0x06 0x05 <len> 0x42.. 0x69 <protobuf>). The schema is Tesla's published dashcam.proto
(https://github.com/teslamotors/dashcam). This is a dependency-free reader (Python 3.8, stdlib only): it walks the MP4
boxes with seeks (no full read of the clip), decodes the few protobuf fields by hand, aligns each message with the
frame it belongs to via the stts table, and returns compact column arrays. READ-ONLY on the clip.

  telemetry.extract(path) -> {"v":1,"n":<frames with data>,"frames":<all frames>,"dur":<ms>,"t":[ms..],"sp":[m/s..],"st":[deg..],
                              "ac":[0..100?..],"bk":[0/1],"gr":[0..3],"bl":[0 none,1 left,2 right,3 both],"ap":[0..3],
                              "lat":[..],"lon":[..],"hd":[..]}  (n == 0: no telemetry; lat/lon/hd are left out when the GPS fields are all zero)
"""
import gzip, hashlib, json, os, struct, threading, time

MAX_NALS = 400000


def _varint(b, i):
    r = s = 0
    while i < len(b):
        c = b[i]; i += 1
        r |= (c & 0x7F) << s
        if not c & 0x80: return r, i
        s += 7
        if s > 70: break
    raise ValueError("bad varint")


def decode_sei(b):
    """protobuf SeiMetadata -> dict of field number -> value (floats/doubles decoded, others ints)."""
    out = {}; i = 0; n = len(b)
    while i < n:
        key, i = _varint(b, i)
        f, wt = key >> 3, key & 7
        if wt == 0: v, i = _varint(b, i)
        elif wt == 5:
            if i + 4 > n: raise ValueError("short")
            v = struct.unpack("<f", b[i:i + 4])[0]; i += 4
        elif wt == 1:
            if i + 8 > n: raise ValueError("short")
            v = struct.unpack("<d", b[i:i + 8])[0]; i += 8
        elif wt == 2:
            l, i = _varint(b, i); i += l; continue
        else: raise ValueError("wire type")
        out[f] = v
    return out


def strip_epb(data):
    out = bytearray(); z = 0
    for c in data:
        if z >= 2 and c == 3: z = 0; continue
        out.append(c); z = z + 1 if c == 0 else 0
    return bytes(out)


def sei_payload(nal):
    if len(nal) < 4 or (nal[0] & 0x1F) != 6 or nal[1] != 5: return None
    i = 3
    while i < len(nal) and nal[i] == 0x42: i += 1
    if i <= 3 or i + 1 >= len(nal) or nal[i] != 0x69: return None
    return strip_epb(nal[i + 1:-1])


def _boxes(fp, start, end):
    pos = start
    while pos + 8 <= end:
        fp.seek(pos); h = fp.read(8)
        if len(h) < 8: return
        size, typ = struct.unpack(">I4s", h); hs = 8
        if size == 1:
            size = struct.unpack(">Q", fp.read(8))[0]; hs = 16
        elif size == 0: size = end - pos
        if size < hs: return
        yield typ, pos + hs, min(pos + size, end)
        pos += size


def _find(fp, start, end, name):
    for t, s, e in _boxes(fp, start, end):
        if t == name: return s, e
    return None


def frame_times(fp, moov):
    """cumulative start time (ms) of every frame from mdhd timescale + stts"""
    trak = _find(fp, moov[0], moov[1], b"trak")
    for t, s, e in _boxes(fp, moov[0], moov[1]):      # first video track
        if t != b"trak": continue
        mdia = _find(fp, s, e, b"mdia")
        if not mdia: continue
        hdlr = _find(fp, mdia[0], mdia[1], b"hdlr")
        if hdlr:
            fp.seek(hdlr[0] + 8)
            if fp.read(4) != b"vide": continue
        trak = (s, e); break
    mdia = _find(fp, trak[0], trak[1], b"mdia")
    mdhd = _find(fp, mdia[0], mdia[1], b"mdhd")
    fp.seek(mdhd[0]); ver = fp.read(1)[0]
    fp.seek(mdhd[0] + (20 if ver == 1 else 12)); ts = struct.unpack(">I", fp.read(4))[0] or 1
    minf = _find(fp, mdia[0], mdia[1], b"minf"); stbl = _find(fp, minf[0], minf[1], b"stbl")
    stts = _find(fp, stbl[0], stbl[1], b"stts")
    fp.seek(stts[0] + 4); cnt = struct.unpack(">I", fp.read(4))[0]
    ent = struct.unpack(">%dI" % (cnt * 2), fp.read(8 * cnt))
    times = []; acc = 0
    for k in range(cnt):
        c, d = ent[2 * k], ent[2 * k + 1]
        for _ in range(c):
            times.append(acc * 1000.0 / ts); acc += d
    return times, acc * 1000.0 / ts


def extract(path):
    res = {"v": 1, "n": 0, "frames": 0, "dur": 0}
    with open(path, "rb") as fp:
        size = os.fstat(fp.fileno()).st_size
        moov = mdat = None
        for t, s, e in _boxes(fp, 0, size):
            if t == b"moov": moov = (s, e)
            elif t == b"mdat": mdat = (s, e)
        if not moov or not mdat: return res
        times, dur = frame_times(fp, moov)
        res["dur"] = int(dur)
        cols = {k: [] for k in ("t", "sp", "st", "ac", "bk", "gr", "bl", "ap", "lat", "lon", "hd")}
        frame = 0; pending = None; pos = mdat[0]; end = mdat[1]; nals = 0
        while pos + 4 <= end and nals < MAX_NALS:
            fp.seek(pos); h = fp.read(5)
            if len(h) < 5: break
            ln = struct.unpack(">I", h[:4])[0]
            if ln < 1 or pos + 4 + ln > end: break
            typ = h[4] & 0x1F
            if typ == 6 and ln >= 4:
                fp.seek(pos + 4); nal = fp.read(min(ln, 4096))
                try:
                    pl = sei_payload(nal)
                    pending = decode_sei(pl) if pl else pending
                except (ValueError, struct.error): pass
            elif typ in (1, 5):
                if pending is not None and frame < len(times):
                    m = pending
                    cols["t"].append(int(round(times[frame])))
                    cols["sp"].append(round(m.get(4, 0.0), 2)); cols["st"].append(round(m.get(6, 0.0), 1))
                    cols["ac"].append(round(m.get(5, 0.0), 1)); cols["bk"].append(1 if m.get(9) else 0)
                    cols["gr"].append(int(m.get(2, 0))); cols["bl"].append((1 if m.get(7) else 0) | (2 if m.get(8) else 0))
                    cols["ap"].append(int(m.get(10, 0)))
                    cols["lat"].append(round(m.get(11, 0.0), 6)); cols["lon"].append(round(m.get(12, 0.0), 6))
                    cols["hd"].append(round(m.get(13, 0.0), 1))
                pending = None; frame += 1
            nals += 1; pos += 4 + ln
        res["frames"] = frame
        if cols["t"]:
            res.update(cols); res["n"] = len(cols["t"])
            if not any(cols["lat"]) and not any(cols["lon"]):
                for k in ("lat", "lon", "hd"): res.pop(k, None)
    return res


# ---- cache (own folder under the monitor's data dir, never inside the TeslaCam folder)
CACHE_DIR = None
_locks = {}; _glock = threading.Lock(); _sem = threading.BoundedSemaphore(2); _writes = [0]
KEEP = 3000


def set_cache(d):
    global CACHE_DIR
    CACHE_DIR = d
    try: os.makedirs(d, exist_ok=True)
    except OSError: CACHE_DIR = None


def _prune():
    try:
        fs = sorted((os.stat(os.path.join(CACHE_DIR, f)).st_mtime, f) for f in os.listdir(CACHE_DIR) if f.endswith(".json.gz"))
        for _, f in fs[:max(0, len(fs) - KEEP)]: os.unlink(os.path.join(CACHE_DIR, f))     # only our own cache files
    except OSError: pass


def get(path):
    """gzip'ed JSON bytes of extract(path); cached per (path, size, mtime). Extraction is serialized per clip and at most 2 run at once."""
    st = os.stat(path)
    key = hashlib.sha1(("%s|%d|%d" % (os.path.realpath(path), st.st_size, st.st_mtime_ns)).encode()).hexdigest()
    cf = os.path.join(CACHE_DIR, key + ".json.gz") if CACHE_DIR else None
    if cf:
        try:
            with open(cf, "rb") as f: return f.read()
        except OSError: pass
    with _glock: lk = _locks.setdefault(key, threading.Lock())
    with lk:
        if cf:
            try:
                with open(cf, "rb") as f: return f.read()
            except OSError: pass
        with _sem:
            try: res = extract(path)
            except (OSError, ValueError, struct.error, IndexError, KeyError) as e:
                return gzip.compress(json.dumps({"v": 1, "n": 0, "error": type(e).__name__}).encode(), 3)
        data = gzip.compress(json.dumps(res, separators=(",", ":")).encode(), 6)
        young = time.time() - st.st_mtime < 30          # still being written / just landed: do not cache
        if cf and not young:
            try:
                tmp = cf + ".%d.tmp" % os.getpid()
                with open(tmp, "wb") as f: f.write(data)
                os.replace(tmp, cf)
                _writes[0] += 1
                if _writes[0] % 200 == 1: _prune()
            except OSError: pass
        with _glock: _locks.pop(key, None)
        return data


if __name__ == "__main__":
    import sys
    t0 = time.time(); r = extract(sys.argv[1])
    n = r["n"]; print("frames", r["frames"], "with telemetry", n, "dur_ms", r["dur"], "took %.2fs" % (time.time() - t0))
    for i in [0, n // 4, n // 2, 3 * n // 4, n - 1] if n else []:
        print(i, {k: r[k][i] for k in r if isinstance(r[k], list)})
