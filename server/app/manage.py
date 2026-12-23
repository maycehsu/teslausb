#!/usr/bin/env python3
"""teslausb-monitor: storage usage + soft delete of SentryClips/SavedClips events and clips (2026-12-16).

Soft delete = move into <video volume>/.teslausb-trash/<batch>/ keeping the path relative to TeslaCam, with a
manifest.json per batch. Nothing is removed for good until the trash is emptied (separate confirmation).

Every deleted path is also written to <trash>/deleted-paths.txt (one rsync exclude pattern per line, paths relative
to the TeslaCam root). The Pi fetches that list before each plan/upload ("teslausb-deleted get", served by
rsync-wrap.sh) and passes it to rsync with --exclude-from, so a deleted event/clip is not copied again while the Pi
still holds it. Restoring an item removes its patterns again.

Only paths under TeslaCam/SavedClips and TeslaCam/SentryClips are accepted:
  event:  SavedClips/<event folder>            (or SentryClips/...)
  clip:   SavedClips/<event folder>/<YYYY-MM-DD_HH-MM-SS>   = the per-camera mp4 files of one timestamp
Python 3.8+, stdlib only.
"""
import errno, fcntl, json, os, re, secrets, shutil, stat, threading, time
from contextlib import contextmanager
import config as CFG

CAM_ROOT = os.environ.get("TESLACAM_DIR") or os.environ.get("TESLAUSB_CAM_ROOT") or "/data/teslacam"
TRASH = os.environ.get("TRASH_DIR") or os.environ.get("TESLAUSB_TRASH_DIR") or os.path.join(os.environ.get("STATE_DIR", "/data/state"), "trash")
KINDS = ("SavedClips", "SentryClips")
EVENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,120}$")
CLIP_RE = re.compile(r"^(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)-(.+)\.mp4$", re.IGNORECASE)
TS_RE = re.compile(r"^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d$")
BATCH_RE = re.compile(r"^\d{8}-\d{6}(-\d+)?$")
TOKEN_TTL = 600
LOCK = threading.Lock()
_TOKENS = {}
_SIZE_CACHE = {}


def set_roots(cam_root=None, trash=None):
    global CAM_ROOT, TRASH
    if cam_root: CAM_ROOT = cam_root
    TRASH = trash or os.environ.get("TRASH_DIR") or os.environ.get("TESLAUSB_TRASH_DIR") or os.path.join(os.environ.get("STATE_DIR", "/data/state"), "trash")
    _SIZE_CACHE.clear()


class Refused(Exception):
    pass


@contextmanager
def locked():
    with LOCK:
        os.makedirs(TRASH, exist_ok=True)
        with open(os.path.join(TRASH, ".lock"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try: yield
            finally: fcntl.flock(f, fcntl.LOCK_UN)


# ------------------------------------------------------------------ path safety
def _no_symlink_chain(root, rel):
    p = root
    for part in rel.split("/"):
        p = os.path.join(p, part)
        if os.path.islink(p): raise Refused("不接受符號連結：%s" % rel)
    return p


def parse_target(t):
    """Validate a selection string. Returns (kind, event, clip_ts or None)."""
    if not isinstance(t, str) or len(t) > 300 or "\x00" in t or "\\" in t:
        raise Refused("路徑格式錯誤")
    parts = t.split("/")
    if len(parts) not in (2, 3) or parts[0] not in KINDS:
        raise Refused("只能選擇 SavedClips 或 SentryClips 底下的事件或影片：%s" % t)
    if not EVENT_RE.match(parts[1]) or parts[1] in (".", "..") or parts[1].startswith("."):
        raise Refused("事件資料夾名稱不合法：%s" % t)
    clip = None
    if len(parts) == 3:
        if not TS_RE.match(parts[2]): raise Refused("影片時間戳記不合法：%s" % t)
        clip = parts[2]
    return parts[0], parts[1], clip


def _event_dir(kind, ev):
    rel = kind + "/" + ev
    p = _no_symlink_chain(CAM_ROOT, rel)
    if not os.path.isdir(p): raise Refused("找不到事件資料夾：%s" % rel)
    rp = os.path.realpath(p)
    base = os.path.realpath(os.path.join(CAM_ROOT, kind))
    if os.path.dirname(rp) != base: raise Refused("路徑超出允許範圍：%s" % rel)
    return p


def _files_in(d):
    out = []
    try:
        for n in sorted(os.listdir(d)):
            if n == "@eaDir": continue
            p = os.path.join(d, n)
            st = os.lstat(p)
            if stat.S_ISREG(st.st_mode): out.append((n, st.st_size))
    except OSError:
        pass
    return out


def resolve(t):
    """Selection -> dict(target, type, rel_files=[...], bytes, files)."""
    kind, ev, clip = parse_target(t)
    d = _event_dir(kind, ev)
    files = _files_in(d)
    if clip is None:
        rels = [kind + "/" + ev + "/" + n for n, _ in files]
        return dict(target=t, type="event", rel=kind + "/" + ev, files=len(files), bytes=sum(s for _, s in files), rel_files=rels)
    sel = [(n, s) for n, s in files if (CLIP_RE.match(n) and CLIP_RE.match(n).group(1) == clip)]
    if not sel: raise Refused("找不到這段影片：%s" % t)
    for n, _ in sel: _no_symlink_chain(CAM_ROOT, kind + "/" + ev + "/" + n)
    return dict(target=t, type="clip", rel=kind + "/" + ev + "/" + clip, files=len(sel),
                bytes=sum(s for _, s in sel), rel_files=[kind + "/" + ev + "/" + n for n, _ in sel])


# ------------------------------------------------------------------ listing
def list_library(blocked=None):
    blocked = blocked or set()
    out = []
    for kind in KINDS:
        kd = os.path.join(CAM_ROOT, kind)
        if os.path.islink(kd) or not os.path.isdir(kd): continue
        for ev in sorted(os.listdir(kd), reverse=True):
            d = os.path.join(kd, ev)
            if ev.startswith(".") or os.path.islink(d) or not os.path.isdir(d) or not EVENT_RE.match(ev): continue
            files = _files_in(d)
            clips = {}
            meta = []
            for n, s in files:
                m = CLIP_RE.match(n)
                if m: clips.setdefault(m.group(1), []).append((n, s))
                else: meta.append((n, s))
            evrel = kind + "/" + ev
            cl = []
            for ts in sorted(clips):
                rels = [evrel + "/" + n for n, _ in clips[ts]]
                cl.append(dict(target=evrel + "/" + ts, ts=ts, files=len(rels), bytes=sum(s for _, s in clips[ts]),
                               blocked=any(r in blocked for r in rels)))
            allrel = [evrel + "/" + n for n, _ in files]
            ej = None
            try:
                with open(os.path.join(d, "event.json"), encoding="utf-8") as f: ej = json.load(f)
            except Exception:
                ej = None
            out.append(dict(target=evrel, kind=kind, event=ev, files=len(files), bytes=sum(s for _, s in files),
                            clips=cl, meta_files=len(meta), blocked=any(r in blocked for r in allrel),
                            reason=(ej or {}).get("reason") if isinstance(ej, dict) else None,
                            mtime=int(os.stat(d).st_mtime)))
    return out


# ------------------------------------------------------------------ deleted list (for the Pi)
def deleted_list_path():
    return os.path.join(TRASH, "deleted-paths.txt")


def _patterns_for(item):
    if item["type"] == "event":
        return [item["rel"] + "/***"]
    return list(item["rel_files"])


def _read_deleted():
    pats = []
    try:
        with open(deleted_list_path(), encoding="utf-8") as f:
            for l in f:
                l = l.rstrip("\n")
                if l and not l.startswith("#"): pats.append(l)
    except OSError:
        pass
    return pats


def _write_deleted(pats):
    os.makedirs(TRASH, exist_ok=True)
    tmp = deleted_list_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# teslausb-monitor deleted paths (rsync exclude patterns, relative to TeslaCam). Do not edit by hand.\n")
        for p in sorted(set(pats)): f.write(p + "\n")
    os.chmod(tmp, 0o644)
    os.rename(tmp, deleted_list_path())


# ------------------------------------------------------------------ trash batches
def _batches():
    try: names = sorted(os.listdir(TRASH))
    except OSError: return []
    return [n for n in names if BATCH_RE.match(n) and os.path.isdir(os.path.join(TRASH, n)) and not os.path.islink(os.path.join(TRASH, n))]


def _manifest(b):
    try:
        with open(os.path.join(TRASH, b, "manifest.json"), encoding="utf-8") as f: return json.load(f)
    except Exception:
        return None


def _tree_size(p):
    tot = 0; n = 0
    for dp, dns, fns in os.walk(p):
        for f in fns:
            try:
                st = os.lstat(os.path.join(dp, f))
                if stat.S_ISREG(st.st_mode): tot += st.st_size; n += 1
            except OSError: pass
    return tot, n


def trash_list():
    out = []
    for b in reversed(_batches()):
        m = _manifest(b) or {}
        size, n = _tree_size(os.path.join(TRASH, b))
        items = m.get("items", [])
        out.append(dict(batch=b, deleted_at=m.get("deleted_at"), items=items, bytes=size, files=n,
                        events=sum(1 for i in items if i.get("type") == "event"),
                        clips=sum(1 for i in items if i.get("type") == "clip")))
    return out


def trash_size():
    if not os.path.isdir(TRASH): return 0, 0
    tot = 0; n = 0
    for b in _batches():
        s, k = _tree_size(os.path.join(TRASH, b)); tot += s; n += k
    return tot, n


# ------------------------------------------------------------------ preview / delete / restore / empty
def _prune_tokens():
    now = time.time()
    for k in [k for k, v in _TOKENS.items() if now - v["t"] > TOKEN_TTL]: _TOKENS.pop(k, None)


def _norm_selection(targets):
    if not isinstance(targets, list) or not targets or len(targets) > 2000 or not all(isinstance(t, str) for t in targets):
        raise Refused("請先選擇要處理的項目")
    sel = list(dict.fromkeys(targets))
    events = set(t for t in sel if t.count("/") == 1)
    # a clip inside a selected event is covered by the event
    return [t for t in sel if not (t.count("/") == 2 and t.rsplit("/", 1)[0] in events)]


def preview(action, targets, blocked=None):
    blocked = blocked or set()
    _prune_tokens()
    if action == "delete":
        sel = _norm_selection(targets)
        items = [resolve(t) for t in sel]
        busy = sorted(set(r for it in items for r in it["rel_files"] if r in blocked))
        if busy:
            raise Refused("目前上傳中的檔案不能刪除（%d 個尚未傳完）：%s%s" % (len(busy), "、".join(busy[:3]), " …" if len(busy) > 3 else ""))
        res = dict(action=action, items=[dict(target=i["target"], type=i["type"], files=i["files"], bytes=i["bytes"]) for i in items],
                   count=len(items), files=sum(i["files"] for i in items), bytes=sum(i["bytes"] for i in items),
                   events=sum(1 for i in items if i["type"] == "event"), clips=sum(1 for i in items if i["type"] == "clip"))
    elif action == "restore":
        sel = _norm_selection_batches(targets)
        res = _batch_summary(action, sel)
    elif action == "purge":
        sel = _norm_selection_batches(targets) if targets else _batches()
        res = _batch_summary(action, sel)
    else:
        raise Refused("未知的動作")
    tok = secrets.token_hex(8)
    _TOKENS[tok] = dict(t=time.time(), action=action, sel=sel, count=res["count"])
    res["token"] = tok
    res["confirm_hint"] = str(res["count"])
    return res


def _norm_selection_batches(targets):
    if not isinstance(targets, list) or not targets or not all(isinstance(t, str) and BATCH_RE.match(t) for t in targets):
        raise Refused("請先選擇垃圾桶裡的批次")
    have = set(_batches())
    for t in targets:
        if t not in have: raise Refused("找不到垃圾桶批次：%s" % t)
    return list(dict.fromkeys(targets))


def _batch_summary(action, batches):
    items = []; files = 0; nbytes = 0
    for b in batches:
        m = _manifest(b) or {}
        s, n = _tree_size(os.path.join(TRASH, b))
        files += n; nbytes += s
        for it in m.get("items", []):
            items.append(dict(target=it.get("target"), type=it.get("type"), files=it.get("files"), bytes=it.get("bytes"), batch=b))
    return dict(action=action, batches=batches, items=items, count=len(batches), files=files, bytes=nbytes)


def _check_token(token, action, confirm):
    _prune_tokens()
    tk = _TOKENS.get(token) if isinstance(token, str) else None
    if not tk or tk["action"] != action: raise Refused("確認已過期，請重新選擇")
    if str(confirm).strip() != str(tk["count"]): raise Refused("確認數字不符（請輸入 %d）" % tk["count"])
    return _TOKENS.pop(token)


def _move(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst): raise Refused("目的地已存在，未覆蓋：%s" % dst)
    os.rename(src, dst)


def execute(action, token, confirm, blocked=None):
    blocked = blocked or set()
    with locked():
        tk = _check_token(token, action, confirm)
        if action == "delete": return _do_delete(tk["sel"], blocked)
        if action == "restore": return _do_restore(tk["sel"])
        if action == "purge": return _do_purge(tk["sel"])
        raise Refused("未知的動作")


def _do_delete(sel, blocked):
    items = [resolve(t) for t in sel]          # re-validate at execution time
    busy = [r for it in items for r in it["rel_files"] if r in blocked]
    if busy: raise Refused("目前上傳中的檔案不能刪除（%d 個尚未傳完）" % len(busy))
    base = time.strftime("%Y%m%d-%H%M%S")
    b = base; i = 1
    while os.path.exists(os.path.join(TRASH, b)):
        i += 1; b = "%s-%d" % (base, i)
    bd = os.path.join(TRASH, b)
    os.makedirs(bd)
    moved = []; done = []
    try:
        for it in items:
            if it["type"] == "event":
                src = os.path.join(CAM_ROOT, it["rel"])
                _move(src, os.path.join(bd, it["rel"]))
                moved.append((os.path.join(bd, it["rel"]), src))
            else:
                for r in it["rel_files"]:
                    src = os.path.join(CAM_ROOT, r)
                    _move(src, os.path.join(bd, r))
                    moved.append((os.path.join(bd, r), src))
            done.append(it)
    except Exception:
        for dst, src in reversed(moved):          # roll back
            try: os.makedirs(os.path.dirname(src), exist_ok=True); os.rename(dst, src)
            except OSError: pass
        raise
    man = dict(v=1, batch=b, deleted_at=int(time.time()),
               items=[dict(target=i["target"], type=i["type"], rel=i["rel"], files=i["files"], bytes=i["bytes"], rel_files=i["rel_files"]) for i in done])
    with open(os.path.join(bd, "manifest.json"), "w", encoding="utf-8") as f: json.dump(man, f, ensure_ascii=True)
    pats = _read_deleted()
    for it in done: pats += _patterns_for(it)
    _write_deleted(pats)
    _SIZE_CACHE.clear()
    return dict(ok=True, batch=b, count=len(done), files=sum(i["files"] for i in done), bytes=sum(i["bytes"] for i in done))


def _do_restore(batches):
    restored = 0; skipped = []
    pats = _read_deleted()
    for b in batches:
        bd = os.path.join(TRASH, b)
        m = _manifest(bd and b) or {}
        left = []
        for it in m.get("items", []):
            try:
                kind, ev, clip = parse_target(it["target"])
                if it["type"] == "event":
                    src = os.path.join(bd, it["rel"]); dst = os.path.join(CAM_ROOT, it["rel"])
                    if not os.path.isdir(src): raise Refused("垃圾桶裡找不到")
                    if os.path.lexists(dst): raise Refused("原位置已有同名資料夾")
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    os.rename(src, dst)
                else:
                    for r in it["rel_files"]:
                        if os.path.lexists(os.path.join(CAM_ROOT, r)): raise Refused("原位置已有同名檔案")
                    for r in it["rel_files"]:
                        src = os.path.join(bd, r); dst = os.path.join(CAM_ROOT, r)
                        if os.path.isfile(src):
                            os.makedirs(os.path.dirname(dst), exist_ok=True)
                            os.rename(src, dst)
                restored += 1
                drop = set(_patterns_for(it))
                pats = [p for p in pats if p not in drop]
            except (Refused, OSError, KeyError) as e:
                skipped.append("%s：%s" % (it.get("target"), e)); left.append(it)
        if left:
            m["items"] = left
            with open(os.path.join(bd, "manifest.json"), "w", encoding="utf-8") as f: json.dump(m, f, ensure_ascii=True)
        else:
            shutil.rmtree(bd)
    _write_deleted(pats)
    _SIZE_CACHE.clear()
    return dict(ok=True, restored=restored, skipped=skipped)


def _do_purge(batches):
    n = 0; size = 0
    for b in batches:
        bd = os.path.join(TRASH, b)
        if not BATCH_RE.match(b) or os.path.islink(bd) or not os.path.isdir(bd): continue
        s, _ = _tree_size(bd)
        shutil.rmtree(bd); n += 1; size += s
    _SIZE_CACHE.clear()
    return dict(ok=True, purged=n, bytes=size)      # deleted-paths.txt stays: purged items must still not be re-uploaded


# ------------------------------------------------------------------ storage
def _cached(key, ttl, fn):
    now = time.time()
    c = _SIZE_CACHE.get(key)
    if c and now - c[0] < ttl: return c[1]
    v = fn(); _SIZE_CACHE[key] = (now, v)
    return v


def storage(mon_base):
    def sizes():
        r = {}
        for kind in KINDS + ("RecentClips",):
            d = os.path.join(CAM_ROOT, kind)
            r[kind] = _tree_size(d) if os.path.isdir(d) else (0, 0)
        r["total"] = _tree_size(CAM_ROOT) if os.path.isdir(CAM_ROOT) else (0, 0)
        return r
    s = _cached("cam", 60, sizes)
    tb, tn = _cached("trash", 30, trash_size)
    try:
        vu = shutil.disk_usage(os.path.dirname(CAM_ROOT.rstrip("/")))
        vol = dict(total=vu.total, free=vu.free, used=vu.used)
    except OSError:
        vol = None
    quota = None
    qb = CFG.archive_quota_bytes()
    if qb:
        used = s["total"][0] + tb          # trash still occupies the archive quota
        quota = dict(bytes=qb, used=used, free=max(0, qb - used), pct=round(100.0 * used / qb, 2))
    return dict(cam_root=CAM_ROOT, trash_dir=TRASH, quota=quota,
                teslacam=dict(bytes=s["total"][0], files=s["total"][1]),
                saved=dict(bytes=s["SavedClips"][0], files=s["SavedClips"][1]),
                sentry=dict(bytes=s["SentryClips"][0], files=s["SentryClips"][1]),
                recent=dict(bytes=s["RecentClips"][0], files=s["RecentClips"][1]),
                trash=dict(bytes=tb, files=tn, batches=len(_batches())),
                volume=vol)


# ------------------------------------------------------------------ UI
def hb(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return ("%d %s" % (n, u)) if u == "B" else ("%.1f %s" % (n, u))
        n /= 1024


def _bar(used, total):
    pct = 0 if not total else max(0.0, min(100.0, 100.0 * used / total))
    return "<div class='sbar'><i style='width:%.1f%%'></i></div>" % pct


def storage_panel(mon_base, manage_link=False):
    import html as _h
    e = _h.escape
    s = storage(mon_base)
    rows = []
    tc = s["teslacam"]
    rows.append("<div class='srow'><span>TeslaCam 合計</span><b>%s</b><span class='muted'>%d 檔</span></div>" % (hb(tc["bytes"]), tc["files"]))
    rows.append("<div class='srow sub'><span>SentryClips</span><b>%s</b><span class='muted'>%d 檔</span></div>" % (hb(s["sentry"]["bytes"]), s["sentry"]["files"]))
    rows.append("<div class='srow sub'><span>SavedClips</span><b>%s</b><span class='muted'>%d 檔</span></div>" % (hb(s["saved"]["bytes"]), s["saved"]["files"]))
    if s["recent"]["files"]:
        rows.append("<div class='srow sub'><span>RecentClips</span><b>%s</b><span class='muted'>%d 檔</span></div>" % (hb(s["recent"]["bytes"]), s["recent"]["files"]))
    t = s["trash"]
    rows.append("<div class='srow'><span>垃圾桶</span><b>%s</b><span class='muted'>%d 批</span></div>" % (hb(t["bytes"]), t["batches"]))
    v = s["volume"]
    q = s.get("quota")
    if q:
        rows.append("<div class='srow'><span>封存配額</span><b>已用 %s / %s（%.1f%%）</b><span class='muted'>剩餘 %s</span></div>%s" % (
            hb(q["used"]), hb(q["bytes"]), q["pct"], hb(q["free"]), _bar(min(q["used"], q["bytes"]), q["bytes"])))
        if v:
            rows.append("<div class='srow sub'><span>NAS 磁碟</span><b>剩 %s</b><span class='muted'>共 %s</span></div>" % (hb(v["free"]), hb(v["total"])))
    elif v:
        rows.append("<div class='srow'><span>儲存空間</span><b>剩 %s</b><span class='muted'>共 %s</span></div>%s" % (hb(v["free"]), hb(v["total"]), _bar(v["used"], v["total"])))
    rows.append("<div class='srow'><span>Pi 行車紀錄碟 / /backingfiles</span><b class='muted'>未知</b><span class='muted'>Pi 目前沒有回報容量</span></div>")
    link = " <a href='/manage'>管理影片 / 垃圾桶 →</a>" if manage_link else ""
    return ("<h2>儲存空間 <small>目前佔用容量%s</small></h2><div class='panel storage'>%s</div>" % (link, "".join(rows)))


STORAGE_CSS = (".storage .srow{display:grid;grid-template-columns:minmax(0,1.3fr) auto minmax(0,1fr);gap:8px;align-items:baseline;padding:5px 0;border-bottom:1px solid var(--line);font-size:14px}"
               ".storage .srow:last-child{border-bottom:0}.storage .srow span:last-child{text-align:right}.storage .srow.sub{padding-left:14px;color:var(--mut)}"
               ".storage .srow b{font-variant-numeric:tabular-nums;white-space:nowrap}"
               ".sbar{grid-column:1/-1;height:6px;border-radius:3px;background:var(--panel2);overflow:hidden;margin:-2px 0 4px}.sbar i{display:block;height:100%;background:var(--accent)}"
               "@media (max-width:420px){.storage .srow{font-size:13px;grid-template-columns:minmax(0,1.2fr) auto minmax(0,.9fr)}}")


MANAGE_CSS = STORAGE_CSS + """
.mtabs{display:flex;gap:8px;margin:12px 0}.mtabs button{padding:6px 14px;border-radius:8px;border:1px solid var(--line);background:var(--panel);color:var(--txt);cursor:pointer}
.mtabs button.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.kind{margin:14px 0 6px;font-weight:600}
.ev{border:1px solid var(--line);border-radius:10px;background:var(--panel);margin:8px 0;padding:8px 10px}
.ev .hd{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.ev .hd label{display:flex;gap:8px;align-items:center;flex:1;min-width:0;cursor:pointer}
.ev .nm{font-weight:600;word-break:break-all}.ev .meta{color:var(--mut);font-size:12.5px}
.ev details{margin-top:6px}.ev summary{cursor:pointer;color:var(--accent);font-size:13px}
.cl{display:flex;gap:8px;align-items:center;padding:4px 0 4px 22px;border-top:1px dashed var(--line);font-size:13.5px}
.chip.blk{background:rgba(198,47,47,.15);color:var(--bad)}
.mbar{position:sticky;bottom:0;background:var(--bg);border-top:1px solid var(--line);padding:10px 0;display:flex;gap:10px;align-items:center;flex-wrap:wrap;z-index:5}
.mbtn{padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--panel);color:var(--txt);cursor:pointer;font-size:14px}
.mbtn.danger{background:var(--bad);border-color:var(--bad);color:#fff}.mbtn:disabled{opacity:.45;cursor:not-allowed}
dialog{border:1px solid var(--line);border-radius:12px;background:var(--panel);color:var(--txt);max-width:520px;width:calc(100% - 24px);padding:16px}
dialog::backdrop{background:rgba(0,0,0,.55)}
dialog ul{max-height:40vh;overflow:auto;padding-left:18px;margin:8px 0;font-size:13.5px}
dialog input{font-size:16px;padding:6px 8px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--txt);width:8em}
.msg{margin:8px 0;font-size:14px}.msg.bad{color:var(--bad)}.msg.ok{color:var(--ok)}
input[type=checkbox]{width:18px;height:18px;flex:none}
"""

MANAGE_JS = r"""
(function(){
var $=function(s,r){return (r||document).querySelector(s)}, $$=function(s,r){return Array.prototype.slice.call((r||document).querySelectorAll(s))};
function hb(n){var u=['B','KB','MB','GB','TB'],i=0;n=+n||0;while(n>=1024&&i<4){n/=1024;i++;}return (i?'':Math.round(n))+(i?n.toFixed(1):n)+' '+u[i];}
function api(path, body){
  var opt={method: body?'POST':'GET', headers: body?{'Content-Type':'application/json','X-TeslaUSB-Manage':'1'}:{}};
  if(body) opt.body=JSON.stringify(body);
  return fetch(path,opt).then(function(r){return r.json().then(function(j){if(!r.ok) throw new Error(j.error||('HTTP '+r.status)); return j;});});
}
function msg(t, cls){var m=$('#msg'); m.textContent=t||''; m.className='msg '+(cls||'');}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
var LIB=null, TRASH=null;
function kindName(k){return k==='SentryClips'?'SentryClips（哨兵模式）':'SavedClips（手動保存）';}
function renderLib(){
  var h='', last=null, evs=(LIB&&LIB.events)||[];
  if(!evs.length) h='<div class="panel muted">沒有事件資料夾</div>';
  evs.forEach(function(e){
    if(e.kind!==last){h+='<div class="kind">'+esc(kindName(e.kind))+'</div>'; last=e.kind;}
    var blk=e.blocked?' <span class="chip blk">上傳中，暫不能刪除</span>':'';
    h+='<div class="ev"><div class="hd"><label><input type="checkbox" class="sel" data-t="'+esc(e.target)+'" data-b="'+e.bytes+'"'+(e.blocked?' disabled':'')+'>'+
       '<span class="nm">'+esc(e.event)+'</span></label>'+blk+'</div>'+
       '<div class="meta">'+e.clips.length+' 段影片 · '+e.files+' 個檔案 · '+hb(e.bytes)+(e.reason?' · '+esc(e.reason):'')+'</div>';
    if(e.clips.length){
      h+='<details><summary>展開各段影片</summary>';
      e.clips.forEach(function(c){
        h+='<div class="cl"><input type="checkbox" class="sel clip" data-ev="'+esc(e.target)+'" data-t="'+esc(c.target)+'" data-b="'+c.bytes+'"'+(c.blocked?' disabled':'')+'>'+
           '<span>'+esc(c.ts.slice(11).replace(/-/g,':'))+'</span><span class="muted">'+c.files+' 檔 · '+hb(c.bytes)+'</span>'+(c.blocked?'<span class="chip blk">上傳中</span>':'')+'</div>';
      });
      h+='</details>';
    }
    h+='</div>';
  });
  $('#lib').innerHTML=h;
  $$('#lib input.sel').forEach(function(i){i.addEventListener('change', function(){
    if(!i.classList.contains('clip') && i.checked){ $$('#lib input.clip').forEach(function(c){ if(c.dataset.ev===i.dataset.t) c.checked=false; }); }
    if(i.classList.contains('clip') && i.checked){ $$('#lib input.sel').forEach(function(p){ if(!p.classList.contains('clip') && p.dataset.t===i.dataset.ev) p.checked=false; }); }
    upd();
  });});
  upd();
}
function selected(scope){return $$(scope+' input.sel:checked');}
function upd(){
  var s=selected('#lib'), b=0; s.forEach(function(i){b+=+i.dataset.b;});
  $('#selinfo').textContent=s.length?('已選 '+s.length+' 項 · '+hb(b)):'尚未選擇';
  $('#delbtn').disabled=!s.length;
  var t=selected('#trash'), tb=0; t.forEach(function(i){tb+=+i.dataset.b;});
  $('#trinfo').textContent=t.length?('已選 '+t.length+' 批 · '+hb(tb)):'尚未選擇';
  $('#resbtn').disabled=!t.length; $('#purgebtn').disabled=!t.length;
}
function renderTrash(){
  var bs=(TRASH&&TRASH.batches)||[], h='';
  $('#trsum').textContent='垃圾桶共 '+hb(TRASH?TRASH.bytes:0)+'，'+bs.length+' 批';
  if(!bs.length) h='<div class="panel muted">垃圾桶是空的</div>';
  bs.forEach(function(b){
    h+='<div class="ev"><div class="hd"><label><input type="checkbox" class="sel" data-t="'+esc(b.batch)+'" data-b="'+b.bytes+'">'+
       '<span class="nm">'+esc(b.batch)+'</span></label></div><div class="meta">'+b.events+' 個事件 · '+b.clips+' 段影片 · '+b.files+' 個檔案 · '+hb(b.bytes)+'</div><ul style="margin:4px 0 0;padding-left:18px;font-size:13px">';
    (b.items||[]).forEach(function(it){h+='<li>'+esc(it.target)+(it.type==='clip'?'（一段影片）':'（整個事件）')+' · '+it.files+' 檔 · '+hb(it.bytes)+'</li>';});
    h+='</ul></div>';
  });
  $('#trash').innerHTML=h;
  $$('#trash input.sel').forEach(function(i){i.addEventListener('change', upd);});
  $('#emptyall').disabled=!bs.length;
  upd();
}
function load(){
  return Promise.all([api('/api/manage/list'), api('/api/manage/trash')]).then(function(r){LIB=r[0]; TRASH=r[1]; renderLib(); renderTrash();
    $('#uploadnote').textContent = LIB.upload_active ? '目前有上傳進行中：尚未傳完的檔案不能刪除。' : '';
  }).catch(function(e){msg('讀取失敗：'+e.message,'bad');});
}
var pending=null;
function ask(action, targets, title){
  msg('');
  api('/api/manage/preview',{action:action,targets:targets}).then(function(p){
    pending={action:action, token:p.token, count:p.count};
    var what = action==='delete' ? '移到垃圾桶' : (action==='restore' ? '從垃圾桶還原' : '永久刪除');
    var h='<h3 style="margin-top:0">確認'+what+'</h3>';
    if(action==='delete') h+='<p>將把 <b>'+p.events+'</b> 個事件、<b>'+p.clips+'</b> 段影片移到垃圾桶，共 <b>'+p.count+'</b> 項、'+p.files+' 個檔案、<b>'+hb(p.bytes)+'</b>。</p>';
    else h+='<p>將'+what+' <b>'+p.count+'</b> 批，共 '+p.files+' 個檔案、<b>'+hb(p.bytes)+'</b>。'+(action==='purge'?'<br><b>永久刪除後無法復原。</b>':'')+'</p>';
    h+='<ul>'+p.items.map(function(it){return '<li>'+esc(it.target)+(it.type==='clip'?'（一段影片）':(it.type==='event'?'（整個事件）':''))+' · '+it.files+' 檔 · '+hb(it.bytes)+'</li>';}).join('')+'</ul>';
    h+='<p>請輸入數量 <b>'+p.count+'</b> 以確認： <input id="cf" inputmode="numeric" autocomplete="off"></p>';
    h+='<div style="display:flex;gap:8px;justify-content:flex-end"><button class="mbtn" id="cfno" type="button">取消</button><button class="mbtn '+(action==='restore'?'':'danger')+'" id="cfyes" type="button" disabled>'+what+'</button></div>';
    var d=$('#dlg'); d.innerHTML=h; d.showModal();
    $('#cf').addEventListener('input', function(){ $('#cfyes').disabled = this.value.trim()!==String(p.count); });
    $('#cfno').addEventListener('click', function(){ d.close(); pending=null; });
    $('#cfyes').addEventListener('click', function(){
      var c=$('#cf').value.trim(); d.close();
      api('/api/manage/do',{action:action, token:pending.token, confirm:c}).then(function(r){
        pending=null;
        var t = action==='delete' ? ('已移到垃圾桶 '+r.count+' 項（'+r.files+' 個檔案，'+hb(r.bytes)+'），批次 '+r.batch)
              : action==='restore' ? ('已還原 '+r.restored+' 項'+(r.skipped&&r.skipped.length?'；未還原：'+r.skipped.join('；'):''))
              : ('已永久刪除 '+r.purged+' 批（'+hb(r.bytes)+'）');
        msg(t, (r.skipped&&r.skipped.length)?'bad':'ok'); load(); refreshStorage();
      }).catch(function(e){pending=null; msg('失敗：'+e.message,'bad'); load();});
    });
  }).catch(function(e){msg('無法執行：'+e.message,'bad');});
}
function refreshStorage(){ fetch('/manage/storage').then(function(r){return r.text();}).then(function(t){$('#storage').innerHTML=t;}).catch(function(){}); }
$('#delbtn').addEventListener('click', function(){ ask('delete', selected('#lib').map(function(i){return i.dataset.t;})); });
$('#resbtn').addEventListener('click', function(){ ask('restore', selected('#trash').map(function(i){return i.dataset.t;})); });
$('#purgebtn').addEventListener('click', function(){ ask('purge', selected('#trash').map(function(i){return i.dataset.t;})); });
$('#emptyall').addEventListener('click', function(){ ask('purge', []); });
$$('.mtabs button').forEach(function(b){b.addEventListener('click', function(){
  $$('.mtabs button').forEach(function(x){x.classList.toggle('on', x===b);});
  var tr=b.dataset.tab==='trash'; $('#libwrap').hidden=tr; $('#trashwrap').hidden=!tr;
});});
load();
})();
"""


def manage_page(css, mon_base):
    return ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark light'>"
            "<title>管理影片 · TeslaUSB 監控</title><style>%s</style></head><body><main>"
            "<header class='top'><div><h1>🗂 管理影片</h1><div class='sub'>刪除的影片會先移到垃圾桶，可還原</div></div>"
            "<nav class='nav'><a href='/'>監控</a><a href='/cam'>🎥 行車紀錄</a><a class='on' href='/manage'>管理影片</a></nav></header>"
            "<div id='storage'>%s</div>"
            "<div id='msg' class='msg'></div><div id='uploadnote' class='muted'></div>"
            "<div class='mtabs'><button type='button' class='on' data-tab='lib'>影片</button><button type='button' data-tab='trash'>垃圾桶</button></div>"
            "<div id='libwrap'><div id='lib'></div><div class='mbar'><span id='selinfo'>尚未選擇</span><button class='mbtn danger' id='delbtn' type='button' disabled>刪除（移到垃圾桶）</button></div></div>"
            "<div id='trashwrap' hidden><div class='panel'><span id='trsum'></span> <button class='mbtn danger' id='emptyall' type='button'>清空垃圾桶</button>"
            "<div class='muted' style='font-size:12.5px;margin-top:4px'>垃圾桶位置：%s。已刪除的路徑會記在 deleted-paths.txt，Pi 上傳時會略過，清空垃圾桶後也不會重新上傳。</div></div>"
            "<div id='trash'></div><div class='mbar'><span id='trinfo'>尚未選擇</span><button class='mbtn' id='resbtn' type='button' disabled>還原</button>"
            "<button class='mbtn danger' id='purgebtn' type='button' disabled>永久刪除</button></div></div>"
            "<dialog id='dlg'></dialog>"
            "</main><script>%s</script></body></html>") % (css + MANAGE_CSS, storage_panel(mon_base, False), _esc(TRASH), MANAGE_JS)


def _esc(s):
    import html as _h
    return _h.escape(str(s))
