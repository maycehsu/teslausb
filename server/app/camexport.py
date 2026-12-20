"""Optional server-side export: merge an event's cameras into one 2x2 grid MP4 (front/back/left/right).
Runs ffmpeg (SynoCommunity package with libx264) in the background, one job at a time, at low priority.
Output goes to <TESLAUSB_MON>/export/ (never into the TeslaCam folder)."""
import hashlib, json, os, re, subprocess, threading, time
import cam as CAM

BASE = os.environ.get("STATE_DIR") or os.environ.get("TESLAUSB_MON") or "/data/state"
EXPORT_DIR = os.path.join(BASE, "export")
FFMPEG_CANDIDATES = ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg", "/var/packages/ffmpeg/target/bin/ffmpeg")
GRID = ("front", "back", "left_repeater", "right_repeater")
W, H = 640, 480
_lock = threading.Lock()
_job = {}          # id -> dict(state, progress, error, started, file)
_ffmpeg = None


def ffmpeg():
    global _ffmpeg
    if _ffmpeg is None:
        _ffmpeg = ""
        for c in FFMPEG_CANDIDATES:
            if os.path.exists(c):
                try:
                    p = subprocess.run([c, "-hide_banner", "-encoders"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
                    if b"libx264" in p.stdout:
                        _ffmpeg = c; break
                except Exception:
                    pass
    return _ffmpeg or None


def _key(eid): return hashlib.sha1(eid.encode("utf-8")).hexdigest()[:16]
def out_path(eid): return os.path.join(EXPORT_DIR, "event-%s.mp4" % _key(eid))


def status(eid):
    with _lock:
        j = dict(_job.get(eid) or {})
    p = out_path(eid)
    if not j:
        if os.path.isfile(p):
            j = dict(state="done", progress=1.0)
        else:
            j = dict(state="none")
    if j.get("state") == "done" and os.path.isfile(p):
        j["size"] = os.path.getsize(p)
    j["available"] = bool(ffmpeg())
    return j


def busy():
    with _lock:
        return any(v.get("state") == "running" for v in _job.values())


def start(eid):
    ev = CAM.event_detail(eid)
    if not ev:
        raise ValueError("no such event")
    if not ffmpeg():
        raise ValueError("ffmpeg with libx264 is not available on this host")
    with _lock:
        if any(v.get("state") == "running" for v in _job.values()):
            raise ValueError("another export is running")
        _job[eid] = dict(state="running", progress=0.0, started=int(time.time()))
    threading.Thread(target=_run, args=(eid, ev), daemon=True).start()
    return status(eid)


def _run(eid, ev):
    os.makedirs(EXPORT_DIR, exist_ok=True)
    k = _key(eid); tmpdir = os.path.join(EXPORT_DIR, ".tmp-" + k)
    os.makedirs(tmpdir, exist_ok=True)
    segs = ev["segments_detail"]; total = ev["duration"]
    root = os.path.realpath(CAM.CAM_ROOT)
    args = [ffmpeg(), "-hide_banner", "-nostdin", "-y"]
    filt = []; n = 0
    for c in GRID:
        if all(c in s["files"] for s in segs):
            lst = os.path.join(tmpdir, c + ".txt")
            with open(lst, "w") as f:
                for s in segs:
                    p = os.path.realpath(os.path.join(root, s["files"][c]))
                    f.write("file '%s'\n" % p.replace("'", "'\\''"))
            args += ["-f", "concat", "-safe", "0", "-i", lst]
        else:
            args += ["-f", "lavfi", "-i", "color=c=black:s=%dx%d:r=30:d=%.2f" % (W, H, total)]
        filt.append("[%d:v]scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v%d]" % (n, W, H, W, H, n))
        n += 1
    filt.append("[v0][v1][v2][v3]xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0[out]")
    part = out_path(eid) + ".part"
    args += ["-filter_complex", ";".join(filt), "-map", "[out]", "-t", "%.2f" % total, "-an",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p", "-threads", "2",
             "-movflags", "+faststart", "-progress", "pipe:1", "-f", "mp4", part]
    err = None
    try:
        p = subprocess.Popen(["nice", "-n", "19"] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        errbuf = []
        def _drain():
            for line in p.stderr: errbuf.append(line.decode(errors="replace")); del errbuf[:-20]
        threading.Thread(target=_drain, daemon=True).start()
        for line in p.stdout:
            m = re.match(rb"out_time_(?:us|ms)=(\d+)", line)
            if m and total > 0:
                with _lock: _job[eid]["progress"] = min(0.99, int(m.group(1)) / 1e6 / total)
        rc = p.wait(timeout=6 * 3600)
        if rc != 0:
            err = "ffmpeg failed (rc=%d): %s" % (rc, "".join(errbuf)[-300:])
        else:
            os.replace(part, out_path(eid))
    except Exception as e:
        err = str(e)
    finally:
        for fn in os.listdir(tmpdir):
            try: os.remove(os.path.join(tmpdir, fn))
            except OSError: pass
        try: os.rmdir(tmpdir)
        except OSError: pass
        if err and os.path.exists(part):
            try: os.remove(part)
            except OSError: pass
    with _lock:
        _job[eid] = dict(state="error", error=err) if err else dict(state="done", progress=1.0, finished=int(time.time()))
