#!/usr/bin/env python3
"""On-demand upload of selected RecentClips time ranges (Pi side).

Python 3 stdlib only. Read-only rootfs safe: all persistent state lives on /mutable.

  * scan      : list RecentClips available through the teslausb snapshot link farm
                (/mutable/TeslaCam/RecentClips/<YYYY-MM-DD>/<clip>.mp4 -> read-only snapshot, mounted
                on demand by autofs). Never touches the USB gadget or cam_disk.bin.
  * queue     : durable upload queue in /mutable/recent_upload_queue.json (survives reboot / power loss).
  * prepare   : called by archiveloop after it built its pending list (/tmp/sentry_files): adds every
                still-pending queued clip to that same list, staged in the overlay upper layer as
                RecentClips/<event folder>/<clip>.mp4 so rsync -R stores it in a clean event folder on
                the Server that /cam lists as one "recent" event.
  * finalize  : called by archiveloop after rsync: staged links that rsync removed (--remove-source-files)
                were transferred -> done. Files still pending stay queued and resume next cycle.

CLI (used by archiveloop):
  recent_upload.py prepare  <overlaymerged> <sentrylist>
  recent_upload.py finalize <overlaymerged> <sentrylist>
"""
import contextlib
import fcntl
import json
import os
import re
import stat as stat_mod
import sys
import tempfile
import time
import uuid

CLIP_RE = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)-(front|back|left_repeater|right_repeater|left_pillar|right_pillar)\.mp4$")
DATE_DIR_RE = re.compile(r"^\d{4}-\d\d-\d\d$")
FOLDER_RE = re.compile(r"^RecentPick_\d{4}-\d\d-\d\d_\d{4}_\d{4}(_\d+)?$")
SEGMENT_GAP_SEC = 180          # gap > 3 min between consecutive clip timestamps starts a new segment
CLIP_SEC = 60                  # one RecentClips file is about one minute
MIN_CLIP_BYTES = 100000        # archiveloop skips mp4 smaller than this
KEEP_FINISHED = 40             # finished queue items kept for the UI history
ACTIVE = ("pending", "transferring")


def queue_path():
    return os.environ.get("RECENT_QUEUE_FILE", "/mutable/recent_upload_queue.json")


def scan_path():
    return os.environ.get("RECENT_SCAN_FILE", "/mutable/recent_scan.json")


def link_dir():
    return os.environ.get("TESLACAM_LINK_DIR", "/mutable/TeslaCam")


def _epoch(y, mo, d, h, mi, s):
    return int(time.mktime((y, mo, d, h, mi, s, 0, 0, -1)))


def clip_epoch(name):
    m = CLIP_RE.match(name)
    if not m:
        return None
    return _epoch(*[int(x) for x in m.groups()[:6]])


def fmt_local(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def atomic_write_json(path, obj):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".recent-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


@contextlib.contextmanager
def queue_lock():
    qp = queue_path()
    os.makedirs(os.path.dirname(os.path.abspath(qp)), exist_ok=True)
    fd = os.open(qp + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def load_queue():
    q = read_json(queue_path(), None)
    if not isinstance(q, dict) or not isinstance(q.get("items"), list):
        q = {"v": 1, "items": []}
    return q


def save_queue(q):
    atomic_write_json(queue_path(), q)


# ---------------------------------------------------------------- scan
def list_recent_files(base=None):
    """Sorted list of dicts {t, name, rel, size, cam} for clips reachable via the link farm."""
    base = base or link_dir()
    root = os.path.join(base, "RecentClips")
    found = {}
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return []
    cands = []
    for n in entries:
        p = os.path.join(root, n)
        if CLIP_RE.match(n):
            cands.append(("RecentClips/" + n, p, n))
        elif DATE_DIR_RE.match(n) and os.path.isdir(p):
            try:
                for m in sorted(os.listdir(p)):
                    if CLIP_RE.match(m):
                        cands.append(("RecentClips/%s/%s" % (n, m), os.path.join(p, m), m))
            except OSError:
                continue
    for rel, p, name in cands:
        t = clip_epoch(name)
        if t is None:
            continue
        try:
            size = os.stat(p).st_size       # follows the snapshot symlink (autofs mounts it read-only)
        except OSError:
            continue                        # dangling link: snapshot released
        if size < MIN_CLIP_BYTES:
            continue
        cam = name.rsplit("-", 1)[1][:-4]
        prev = found.get(name)
        if prev is None or size > prev["size"]:
            found[name] = dict(t=t, name=name, rel=rel, size=size, cam=cam)
    return sorted(found.values(), key=lambda c: (c["t"], c["name"]))


def build_scan(clips, now=None):
    now = int(now if now is not None else time.time())
    segments = []
    cur = None
    prev_t = None
    for c in clips:
        if cur is None or c["t"] - prev_t > SEGMENT_GAP_SEC:
            cur = dict(clips=[])
            segments.append(cur)
        cur["clips"].append(c)
        prev_t = c["t"]
    out = []
    for i, seg in enumerate(segments):
        by_t = {}
        for c in seg["clips"]:
            b = by_t.setdefault(c["t"], [0, 0])
            b[0] += 1
            b[1] += c["size"]
        stamps = sorted(by_t)
        start, last = stamps[0], stamps[-1]
        out.append(dict(
            id=i + 1,
            start=start, end=last + CLIP_SEC,
            start_text=fmt_local(start), end_text=fmt_local(last + CLIP_SEC),
            clip_count=len(seg["clips"]),
            minute_count=len(stamps),
            bytes=sum(c["size"] for c in seg["clips"]),
            minutes=[[t, by_t[t][0], by_t[t][1]] for t in stamps],
        ))
    out.reverse()   # newest segment first
    return dict(v=1, scanned_at=now, scanned_text=fmt_local(now), gap_sec=SEGMENT_GAP_SEC,
                clip_count=len(clips), bytes=sum(c["size"] for c in clips), segments=out)


def scan(save=True):
    res = build_scan(list_recent_files())
    if save:
        try:
            atomic_write_json(scan_path(), res)
        except OSError:
            pass
    return res


def link_farm_signature(base=None):
    """Cheap change signature of the RecentClips snapshot link farm.

    Uses only directory listings, lstat and readlink, so snapshot symlinks are never followed and
    autofs never mounts a snapshot. Changes whenever make_snapshot.sh adds/retargets links or
    release_snapshot.sh removes links of a released snapshot."""
    import hashlib
    base = base or link_dir()
    root = os.path.join(base, "RecentClips")
    h = hashlib.sha256()

    def add(path, label):
        try:
            st = os.lstat(path)
        except OSError:
            h.update((label + "|?" + chr(10)).encode("utf-8", "surrogateescape"))
            return
        target = ""
        if stat_mod.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(path)
            except OSError:
                target = "?"
        h.update(("%s|%d|%d|%s" % (label, st.st_mtime_ns, st.st_ino, target) + chr(10)).encode("utf-8", "surrogateescape"))

    try:
        entries = sorted(os.listdir(root))
        rst = os.lstat(root)
        h.update(("root|%d" % rst.st_mtime_ns + chr(10)).encode())
    except OSError:
        return "missing"
    for n in entries:
        p = os.path.join(root, n)
        if CLIP_RE.match(n):
            add(p, n)
        elif DATE_DIR_RE.match(n):
            try:
                dst = os.lstat(p)
            except OSError:
                continue
            if not stat_mod.S_ISDIR(dst.st_mode):
                continue
            h.update(("%s/|%d" % (n, dst.st_mtime_ns) + chr(10)).encode())
            try:
                names = sorted(os.listdir(p))
            except OSError:
                continue
            for m in names:
                add(os.path.join(p, m), "%s/%s" % (n, m))
    return h.hexdigest()


def latest_scan():
    return read_json(scan_path(), None)


# ---------------------------------------------------------------- time parsing
def parse_time(v, is_end=False):
    """Epoch seconds from epoch number or 'YYYY-MM-DD HH:MM[:SS]' / ISO 'T' local time.
    A minute-precision end value covers the whole minute (HH:MM:59)."""
    if isinstance(v, bool):
        raise ValueError("invalid time")
    if isinstance(v, (int, float)):
        return int(v)
    if not isinstance(v, str):
        raise ValueError("invalid time")
    s = v.strip()
    if re.match(r"^\d{9,11}$", s):
        return int(s)
    m = re.match(r"^(\d{4})-(\d\d)-(\d\d)[T _](\d\d):(\d\d)(?::(\d\d))?$", s)
    if not m:
        raise ValueError("時間格式錯誤，請使用 YYYY-MM-DD HH:MM")
    y, mo, d, h, mi = [int(x) for x in m.groups()[:5]]
    sec = m.group(6)
    s_ = (59 if is_end else 0) if sec is None else int(sec)
    if not (1 <= mo <= 12 and 1 <= d <= 31 and h <= 23 and mi <= 59 and s_ <= 59):
        raise ValueError("時間格式錯誤")
    try:
        return _epoch(y, mo, d, h, mi, s_)
    except (OverflowError, ValueError):
        raise ValueError("invalid time")


# ---------------------------------------------------------------- queue helpers
def _folder_name(start, end, existing):
    base = "RecentPick_%s_%s" % (time.strftime("%Y-%m-%d_%H%M", time.localtime(start)),
                               time.strftime("%H%M", time.localtime(end)))
    name, n = base, 2
    while name in existing:
        name = "%s_%d" % (base, n)
        n += 1
    return name


def _refresh_status(item, now):
    if item.get("status") == "cancelled":
        return
    files = item.get("files") or []
    pend = [f for f in files if f.get("st") == "pending"]
    done = [f for f in files if f.get("st") == "done"]
    if pend:
        item["status"] = "transferring" if item.get("started_at") else "pending"
        return
    item["status"] = "completed" if done else "expired"
    if not item.get("finished_at"):
        item["finished_at"] = now


def _prune_history(q):
    fin = [it for it in q["items"] if it.get("status") not in ACTIVE]
    if len(fin) > KEEP_FINISHED:
        drop = set(id(it) for it in sorted(fin, key=lambda x: x.get("finished_at") or 0)[:len(fin) - KEEP_FINISHED])
        q["items"] = [it for it in q["items"] if id(it) not in drop]


def enqueue(start, end, now=None):
    """Resolve clips with start <= clip time <= end and append a durable queue item."""
    now = int(now if now is not None else time.time())
    s = parse_time(start, is_end=False)
    e = parse_time(end, is_end=True)
    if e < s:
        raise ValueError("結束時間必須晚於開始時間")
    clips = [c for c in list_recent_files() if s <= c["t"] <= e]
    if not clips:
        raise ValueError("這個時段沒有可上傳的循環錄影片段")
    with queue_lock():
        q = load_queue()
        folder = _folder_name(clips[0]["t"], clips[-1]["t"], set(it.get("folder") for it in q["items"]))
        item = dict(
            id=uuid.uuid4().hex[:12],
            created_at=now,
            start=s, end=e,
            clip_start=clips[0]["t"], clip_end=clips[-1]["t"] + CLIP_SEC,
            folder=folder,
            status="pending",
            files=[dict(src=c["rel"], name=c["name"], size=c["size"], t=c["t"], st="pending") for c in clips],
        )
        q["items"].append(item)
        _prune_history(q)
        save_queue(q)
    return item


def cancel(item_id, now=None):
    now = int(now if now is not None else time.time())
    if not isinstance(item_id, str) or not re.match(r"^[A-Za-z0-9]{1,32}$", item_id):
        raise ValueError("invalid queue item id")
    with queue_lock():
        q = load_queue()
        for it in q["items"]:
            if it.get("id") == item_id:
                if it.get("status") not in ACTIVE:
                    raise ValueError("這個項目已結束，無法取消")
                it["status"] = "cancelled"
                it["finished_at"] = now
                for f in it.get("files") or []:
                    if f.get("st") == "pending":
                        f["st"] = "cancelled"
                save_queue(q)
                return it
    raise ValueError("找不到這個佇列項目")


def _src_available(src_rel):
    base = link_dir()
    if not isinstance(src_rel, str) or not src_rel.startswith("RecentClips/") or ".." in src_rel.split("/"):
        return False
    p = os.path.join(base, src_rel)
    try:
        return os.path.isfile(p) and os.stat(p).st_size >= MIN_CLIP_BYTES
    except OSError:
        return False


def refresh_expired(now=None):
    """Mark queued files whose snapshot link disappeared as expired (without staging)."""
    now = int(now if now is not None else time.time())
    with queue_lock():
        q = load_queue()
        changed = False
        for it in q["items"]:
            if it.get("status") not in ACTIVE:
                continue
            for f in it.get("files") or []:
                if f.get("st") == "pending" and not _src_available(f.get("src")):
                    f["st"] = "expired"
                    changed = True
            before = it.get("status")
            _refresh_status(it, now)
            changed = changed or before != it.get("status")
        if changed:
            save_queue(q)
        return q


def queue_summary(q=None, check_sources=False):
    if q is None:
        q = refresh_expired() if check_sources else load_queue()
    items = []
    for it in q["items"]:
        files = it.get("files") or []
        cnt = dict(pending=0, done=0, expired=0, cancelled=0)
        byt = dict(pending=0, done=0, expired=0, cancelled=0)
        for f in files:
            st = f.get("st", "pending")
            cnt[st] = cnt.get(st, 0) + 1
            byt[st] = byt.get(st, 0) + int(f.get("size") or 0)
        cs = it.get("clip_start") or it.get("start") or 0
        ce = it.get("clip_end") or it.get("end") or 0
        items.append(dict(
            id=it.get("id"), status=it.get("status"), folder=it.get("folder"),
            cam_id="RecentClips/" + str(it.get("folder")),
            created_at=it.get("created_at"), started_at=it.get("started_at"), finished_at=it.get("finished_at"),
            start=it.get("start"), end=it.get("end"),
            clip_start=cs, clip_end=ce,
            clip_start_text=fmt_local(cs), clip_end_text=fmt_local(ce),
            total=len(files), bytes_total=sum(int(f.get("size") or 0) for f in files),
            done=cnt["done"], pending=cnt["pending"], expired=cnt["expired"], cancelled=cnt["cancelled"],
            bytes_done=byt["done"], bytes_pending=byt["pending"],
        ))
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    active = [x for x in items if x["status"] in ACTIVE]
    return dict(v=1, updated_at=int(time.time()), items=items[:KEEP_FINISHED + 20],
                active=len(active), pending_files=sum(x["pending"] for x in active),
                pending_bytes=sum(x["bytes_pending"] for x in active))


def has_pending():
    q = load_queue()
    return any(it.get("status") in ACTIVE and any(f.get("st") == "pending" for f in it.get("files") or [])
               for it in q["items"])


# ---------------------------------------------------------------- archiveloop integration
def _read_list(path):
    try:
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
            return [ln.rstrip("\n") for ln in f if ln.strip()]
    except OSError:
        return []


def _dst_rel(item, f):
    return "RecentClips/%s/%s" % (item["folder"], f["name"])


def prepare(overlay, list_path, now=None):
    """Stage queued clips in the overlay and append them to archiveloop's pending list."""
    now = int(now if now is not None else time.time())
    added = []
    with queue_lock():
        q = load_queue()
        existing = set(ln.lstrip("./") for ln in _read_list(list_path))
        changed = False
        for it in q["items"]:
            if it.get("status") not in ACTIVE or not FOLDER_RE.match(str(it.get("folder", ""))):
                continue
            staged_any = False
            for f in it.get("files") or []:
                if f.get("st") != "pending":
                    continue
                if not _src_available(f.get("src")):
                    f["st"] = "expired"
                    changed = True
                    continue
                dst_rel = _dst_rel(it, f)
                dst = os.path.join(overlay, dst_rel)
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if not os.path.lexists(dst):
                        os.symlink(os.path.realpath(os.path.join(link_dir(), f["src"])), dst)
                except OSError:
                    continue
                staged_any = True
                f["staged"] = True
                if dst_rel not in existing:
                    added.append(dst_rel)
                    existing.add(dst_rel)
            if staged_any:
                if not it.get("started_at"):
                    it["started_at"] = now
                changed = True
            before = it.get("status")
            _refresh_status(it, now)
            changed = changed or before != it.get("status")
        if added:
            with open(list_path, "a", encoding="utf-8", errors="surrogateescape") as out:
                for rel in added:
                    out.write(rel + "\n")
        if changed:
            save_queue(q)
    return added


def finalize(overlay, list_path=None, now=None):
    """After rsync: staged links removed by rsync --remove-source-files were transferred."""
    now = int(now if now is not None else time.time())
    done = 0
    with queue_lock():
        q = load_queue()
        changed = False
        for it in q["items"]:
            if it.get("status") not in ACTIVE or not FOLDER_RE.match(str(it.get("folder", ""))):
                continue
            for f in it.get("files") or []:
                if f.get("st") != "pending":
                    continue
                dst = os.path.join(overlay, _dst_rel(it, f))
                if f.get("staged") and not os.path.lexists(dst):
                    f["st"] = "done"
                    f.pop("staged", None)
                    done += 1
                    changed = True
                elif not _src_available(f.get("src")):
                    f["st"] = "expired"
                    f.pop("staged", None)
                    changed = True
            before = it.get("status")
            _refresh_status(it, now)
            changed = changed or before != it.get("status")
        _prune_history(q)
        if changed:
            save_queue(q)
    return done


def main(argv):
    if len(argv) >= 3 and argv[1] in ("prepare", "finalize"):
        overlay = argv[2]
        lst = argv[3] if len(argv) > 3 else None
        if not os.path.isdir(overlay):
            return 0
        try:
            if argv[1] == "prepare":
                if lst:
                    prepare(overlay, lst)
            else:
                finalize(overlay, lst)
        except Exception as e:  # never break archiveloop
            sys.stderr.write("recent_upload %s failed: %s\n" % (argv[1], e))
        return 0
    if len(argv) >= 2 and argv[1] == "scan":
        print(json.dumps(scan(), ensure_ascii=False))
        return 0
    if len(argv) >= 2 and argv[1] == "status":
        print(json.dumps(queue_summary(check_sources=True), ensure_ascii=False))
        return 0
    sys.stderr.write("usage: recent_upload.py prepare|finalize <overlay> <list> | scan | status\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
