"""Lock-chime folder + selection state for the teslausb-monitor web app (Python 3.8+, stdlib only).

Folder (user drops files here via Finder/SMB):   CHIME_DIR   (default /data/chimes)
State (written only by this module):             STATE_DIR   (default <TESLAUSB_MON>/chime)
    active.wav     the exact bytes the Pi will install as LockChime.wav (a copy, or an ffmpeg conversion)
    active.info    "<sha256>\t<size>\t<name>"       (read by the NAS wrapper: `teslausb-chime info`)
    selected.json  details of the last Apply (name, converted, validation, time)
    installed.tsv  "<epoch>\t<sha256>\t<pi ip>"     (appended by the wrapper when the Pi acks an install)
    apply.log      one line per Apply

Tesla requirements used for validation (community-documented; Tesla publishes no formal spec):
    WAV, PCM 16-bit, 44.1 kHz (22.05 / 48 kHz also accepted), mono or stereo,
    <= 1 MB (1,048,576 bytes), <= 5 s, saved on the drive root as LockChime.wav (the Pi does the renaming).
"""
import hashlib, json, os, shutil, subprocess, tempfile, time, wave

CHIME_DIR = os.environ.get("CHIME_DIR") or os.environ.get("TESLAUSB_CHIME_DIR") or "/data/chimes"
BASE = os.environ.get("STATE_DIR") or os.environ.get("TESLAUSB_MON") or "/data/state"
STATE_DIR = os.environ.get("CHIME_STATE_DIR") or os.environ.get("TESLAUSB_CHIME_STATE") or os.path.join(BASE, "chime")
MAX_BYTES = 1024 * 1024
MAX_SECONDS = 5.0
OK_RATES = (44100, 48000, 22050)
AUDIO_EXT = (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac")
MAX_INPUT_BYTES = 100 * 1024 * 1024
FFMPEG = None
for _c in ("/usr/bin/ffmpeg", "/var/packages/ffmpeg/target/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
    if os.path.exists(_c):
        FFMPEG = _c; break

CTYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg", ".flac": "audio/flac"}


def analyze(path):
    """Return dict(size, ext, duration, rate, channels, bits, verdict, notes).
    verdict: ok (can be installed as is) | convertible (ffmpeg can fix it) | invalid."""
    ext = os.path.splitext(path)[1].lower()
    size = os.path.getsize(path)
    r = dict(size=size, ext=ext, duration=None, rate=None, channels=None, bits=None, verdict="invalid", notes=[])
    problems = []
    if ext == ".wav":
        try:
            with wave.open(path, "rb") as w:
                r["channels"] = w.getnchannels(); r["bits"] = w.getsampwidth() * 8; r["rate"] = w.getframerate()
                r["duration"] = w.getnframes() / float(w.getframerate() or 1)
        except (wave.Error, EOFError) as e:
            problems.append("not a plain PCM WAV (%s)" % (e or "bad header"))
        except Exception as e:
            problems.append("unreadable WAV (%s)" % e)
        if not problems:
            if r["bits"] != 16: problems.append("%d-bit, needs 16-bit" % r["bits"])
            if r["rate"] not in OK_RATES: problems.append("%d Hz, needs 44100 Hz" % r["rate"])
            if r["channels"] not in (1, 2): problems.append("%d channels, needs mono or stereo" % r["channels"])
            if r["duration"] > MAX_SECONDS + 0.05: problems.append("%.1f s long, max 5 s" % r["duration"])
            if r["duration"] < 0.05: problems.append("empty / too short")
            if size > MAX_BYTES: problems.append("%.2f MB, max 1 MB" % (size / 1048576.0))
            if r["rate"] in (22050, 48000) and not problems:
                r["notes"].append("%d Hz works, 44100 Hz is safest" % r["rate"])
    else:
        problems.append("%s is not WAV" % (ext or "unknown type"))
    if not problems:
        r["verdict"] = "ok"
    else:
        r["notes"] = problems + r["notes"]
        if FFMPEG and ext in AUDIO_EXT and size <= MAX_INPUT_BYTES:
            r["verdict"] = "convertible"
            if r["duration"] is not None and r["duration"] > MAX_SECONDS:
                r["notes"].append("conversion trims to the first 5 s")
            elif ext != ".wav":
                r["notes"].append("conversion makes 44.1 kHz 16-bit mono WAV, first 5 s")
    return r


def list_files():
    out = []
    try:
        names = sorted(os.listdir(CHIME_DIR), key=lambda s: s.lower())
    except OSError:
        return None
    for n in names:
        if n.startswith(".") or "/" in n or "\t" in n or "\n" in n:
            continue
        p = os.path.join(CHIME_DIR, n)
        if os.path.islink(p) or not os.path.isfile(p):
            continue
        if os.path.splitext(n)[1].lower() not in AUDIO_EXT:
            continue
        try:
            a = analyze(p)
        except OSError:
            continue
        a["name"] = n; a["mtime"] = int(os.path.getmtime(p))
        out.append(a)
    return out


def resolve(name):
    """Map a client-supplied name to a path, only if it is exactly an entry of the folder listing."""
    if not isinstance(name, str) or not name or len(name) > 255:
        return None
    try:
        entries = os.listdir(CHIME_DIR)
    except OSError:
        return None
    if name not in entries:                      # exact match against the real listing: no traversal possible
        return None
    p = os.path.join(CHIME_DIR, name)
    if name.startswith(".") or os.path.islink(p) or not os.path.isfile(p):
        return None
    if os.path.splitext(name)[1].lower() not in AUDIO_EXT:
        return None
    return p


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 16), b""):
            h.update(b)
    return h.hexdigest()


def _convert(src, dst):
    cmd = [FFMPEG, "-nostdin", "-y", "-v", "error", "-i", src, "-t", "5", "-vn", "-map_metadata", "-1",
           "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", "-f", "wav", dst]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    if p.returncode != 0:
        raise ValueError("ffmpeg failed: %s" % p.stderr.decode(errors="replace").strip()[:200])


def apply(name, convert=False, gain=None, normalize=False):
    """Select `name` at the given volume. Returns the new status dict. Raises ValueError with a user-facing message."""
    path = resolve(name)
    if path is None:
        raise ValueError("unknown file")
    mode, db = parse_volume(gain, normalize)
    a = analyze(path)
    os.makedirs(STATE_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".active-", suffix=".wav", dir=STATE_DIR)
    os.close(fd)
    try:
        converted = _produce(path, a, mode, db, convert, tmp)
        final = analyze(tmp)
        sha = sha256_file(tmp)
        size = os.path.getsize(tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(STATE_DIR, "active.wav"))
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    now = int(time.time())
    info_tmp = os.path.join(STATE_DIR, ".active.info.tmp")
    with open(info_tmp, "w") as f:
        f.write("%s\t%d\t%s\n" % (sha, size, name))
    os.replace(info_tmp, os.path.join(STATE_DIR, "active.info"))
    sel = dict(name=name, sha256=sha, size=size, converted=converted, duration=final["duration"], rate=final["rate"],
               channels=final["channels"], applied_at=now, volume_mode=mode, volume_db=db)
    with open(os.path.join(STATE_DIR, "selected.json.tmp"), "w") as f:
        json.dump(sel, f)
    os.replace(os.path.join(STATE_DIR, "selected.json.tmp"), os.path.join(STATE_DIR, "selected.json"))
    with open(os.path.join(STATE_DIR, "apply.log"), "a") as f:
        f.write("%d\t%s\t%s\tconverted=%s\tvolume=%s\n" % (now, sha, name, converted, "max" if mode == "max" else "%+d dB" % int(db or 0)))
    return status()


def status():
    """Current selection and its sync state."""
    sel = None
    try:
        with open(os.path.join(STATE_DIR, "selected.json")) as f:
            sel = json.load(f)
    except (OSError, ValueError):
        sel = None
    installs = []
    try:
        with open(os.path.join(STATE_DIR, "installed.tsv")) as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) >= 2:
                    try: installs.append((int(p[0]), p[1]))
                    except ValueError: pass
    except OSError:
        pass
    if sel:
        vm, vd = sel_volume(sel)
        sel = dict(sel, volume_mode=vm, volume_db=vd, volume_label=volume_label(vm, vd),
                   volume_value="max" if vm == "max" else str(int(vd or 0)))
    out = dict(selected=sel, state="none", installed_at=None, last_installed_sha=installs[-1][1] if installs else None,
               last_installed_at=installs[-1][0] if installs else None, ffmpeg=bool(FFMPEG), folder=CHIME_DIR)
    if sel:
        hit = [t for t, s in installs if s == sel["sha256"] and t >= sel["applied_at"] - 5]
        if hit:
            out["state"] = "installed"; out["installed_at"] = hit[-1]
        else:
            # same sha installed earlier (re-selecting an already installed sound): still on the Pi, but report the earlier time
            earlier = [t for t, s in installs if s == sel["sha256"]]
            if earlier and installs and installs[-1][1] == sel["sha256"]:
                out["state"] = "installed"; out["installed_at"] = earlier[-1]
            else:
                out["state"] = "pending"
    return out


def audio_for(name):
    """(path, content_type) for a name from the listing, or None."""
    p = resolve(name)
    if p is None:
        return None
    return p, CTYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")


def active_audio():
    p = os.path.join(STATE_DIR, "active.wav")
    return (p, "audio/wav") if os.path.isfile(p) else None


# ---------------------------------------------------------------- volume adjustment (reworked 2026-12-11)
# Volume is chosen per chime at Apply time; nothing is ever written into CHIME_DIR.
#   preview: temp file under STATE_DIR/volprev, played in the browser.
#   apply at 0 dB: exactly the old behaviour (original bytes when the file meets spec) -> same sha as before.
#   apply at another volume: processed WAV written to STATE_DIR/active.wav, which is what the Pi fetches
#   (teslausb-chime info/get read active.info/active.wav; their contract is unchanged).
import re as _re

PREVIEW_DIR = os.path.join(STATE_DIR, "volprev")
PREVIEW_TTL = 6 * 3600
GAIN_STEPS = tuple(float(x) for x in range(-6, 7))                # -6 .. +6 dB, 0 = original
NORM_TARGET_DB = -1.0                                            # "normalize to max": peak at about -1 dBFS
PEAK_CEILING_DB = -1.0                                           # limiter ceiling: output peaks never exceed this
LIMITER_DELAY = 220                                              # samples of lookahead delay alimiter adds (5 ms @ 44.1 kHz)
_TOKEN_RE = _re.compile(r"^[0-9a-f]{32}$")


def _ff(args, timeout=90):
    p = subprocess.run([FFMPEG, "-nostdin", "-hide_banner"] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        raise ValueError("ffmpeg failed: %s" % p.stderr.decode(errors="replace").strip()[-200:])
    return p.stderr.decode(errors="replace")


def peak_db(path):
    """Sample peak in dBFS (float), or None if it cannot be measured."""
    err = _ff(["-i", path, "-af", "volumedetect", "-f", "null", "-"])
    m = _re.search(r"max_volume:\s*(-?inf|[-\d.]+)\s*dB", err)
    if not m:
        return None
    try:
        v = float(m.group(1))
    except ValueError:
        return None
    return v if v > -200 else None


def parse_volume(gain=None, normalize=False):
    """Return ("orig", 0.0) for 0 dB / unspecified, ("gain", db) for +-1..6, ("max", None). Raises ValueError."""
    if normalize:
        return ("max", None)
    if gain is None:
        return ("orig", 0.0)
    if isinstance(gain, bool):
        raise ValueError("音量調整值不正確")
    try:
        db = float(gain)
    except (TypeError, ValueError):
        raise ValueError("音量調整值不正確")
    for g in GAIN_STEPS:
        if abs(db - g) < 1e-6:
            return ("orig", 0.0) if g == 0 else ("gain", g)
    raise ValueError("音量只能是 -6 到 +6 dB，或標準化到最大")


def volume_label(mode, db):
    if mode == "max":
        return "標準化到最大"
    db = db or 0
    if db == 0:
        return "原音量"
    return ("+%d dB" if db > 0 else "%d dB") % int(round(db))


def sel_volume(sel):
    """(mode, db) stored with a selection; selections made before this feature count as 0 dB."""
    if not sel:
        return ("orig", 0.0)
    mode = sel.get("volume_mode") or "orig"
    return (mode, sel.get("volume_db") if mode == "gain" else (None if mode == "max" else 0.0))


def _cleanup_previews():
    try:
        now = time.time()
        for n in os.listdir(PREVIEW_DIR):
            p = os.path.join(PREVIEW_DIR, n)
            try:
                if os.path.isfile(p) and now - os.path.getmtime(p) > PREVIEW_TTL:
                    os.unlink(p)
            except OSError:
                pass
    except OSError:
        pass


def _render_adjusted(src, dst, gain_db, src_ok):
    """Write dst = src with gain_db applied and peaks limited to PEAK_CEILING_DB. Keeps format when src already meets spec."""
    lim = "alimiter=limit=%.4f:level=disabled:attack=5:release=50" % (10 ** (PEAK_CEILING_DB / 20.0))
    af = "volume=%.2fdB,%s" % (gain_db, lim)
    if src_ok:
        with wave.open(src, "rb") as w:
            rate = w.getframerate()
        delay = int(round(LIMITER_DELAY * rate / 44100.0))
        # alimiter delays by its lookahead; drop that delay and pad the tail so length/timing stay identical
        af += ",atrim=start_sample=%d,asetpts=PTS-STARTPTS,apad=pad_len=%d" % (delay, delay)
        cmd = ["-y", "-v", "error", "-i", src, "-af", af, "-vn", "-map_metadata", "-1", "-c:a", "pcm_s16le", "-f", "wav", dst]
    else:
        # same recipe as the existing converter (_convert): first 5 s, mono, 44.1 kHz, 16-bit PCM
        af = "atrim=0:5,asetpts=PTS-STARTPTS," + af + ",atrim=start_sample=%d,asetpts=PTS-STARTPTS,apad=pad_len=%d" % (LIMITER_DELAY, LIMITER_DELAY)
        cmd = ["-y", "-v", "error", "-i", src, "-af", af, "-t", "5", "-vn", "-map_metadata", "-1",
               "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", "-f", "wav", dst]
    _ff(cmd)


def _produce(path, a, mode, db, convert, dst):
    """Write into dst what Apply would install for `path` at the given volume. Returns converted flag."""
    if a["verdict"] == "invalid":
        raise ValueError("file does not meet Tesla's requirements: %s" % "; ".join(a["notes"]))
    if mode == "orig":
        if a["verdict"] == "ok":
            shutil.copyfile(path, dst); return False
        if convert:
            _convert(path, dst)
            b = analyze(dst)
            if b["verdict"] != "ok":
                raise ValueError("converted file still invalid: %s" % "; ".join(b["notes"]))
            return True
        raise ValueError("file does not meet Tesla's requirements (%s); use Convert & apply" % "; ".join(a["notes"]))
    if not FFMPEG:
        raise ValueError("Server 上找不到 ffmpeg，無法調整音量")
    src_ok = a["verdict"] == "ok"
    if mode == "max":
        before = peak_db(path)
        if before is None:
            raise ValueError("這個檔案沒有可偵測的聲音")
        gain_db = NORM_TARGET_DB - before
    else:
        gain_db = db
    gain_db = max(-60.0, min(60.0, gain_db))
    _render_adjusted(path, dst, gain_db, src_ok)
    b = analyze(dst)
    if b["verdict"] != "ok" and b["verdict"] == "convertible":
        conv = dst + ".conv.wav"
        try:
            _convert(dst, conv); os.replace(conv, dst)
        finally:
            if os.path.exists(conv): os.unlink(conv)
        b = analyze(dst)
    if b["verdict"] != "ok":
        raise ValueError("調整音量後的檔案不符合 Tesla 規格：%s" % "; ".join(b["notes"]))
    return not src_ok


def make_preview(name, gain=None, normalize=False):
    """Create a preview of `name` at the given volume (temp file). Returns a dict for the UI. Raises ValueError."""
    path = resolve(name)
    if path is None:
        raise ValueError("unknown file")
    mode, db = parse_volume(gain, normalize)
    a = analyze(path)
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    _cleanup_previews()
    token = os.urandom(16).hex()
    out = os.path.join(PREVIEW_DIR, token + ".wav")
    try:
        _produce(path, a, mode, db, True, out)
    except Exception:
        if os.path.exists(out): os.unlink(out)
        raise
    b = analyze(out)
    before = peak_db(path) if FFMPEG else None
    after = peak_db(out) if FFMPEG else None
    return dict(id=token, source=name, mode=mode, db=db, label=volume_label(mode, db),
                peak_before=before, peak_after=after, size=b["size"], duration=b["duration"],
                limited=bool(mode != "orig" and before is not None and after is not None and mode == "gain"
                             and before + db > PEAK_CEILING_DB + 0.15))


def preview_audio(token):
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        return None
    p = os.path.join(PREVIEW_DIR, token + ".wav")
    return (p, "audio/wav") if os.path.isfile(p) else None
