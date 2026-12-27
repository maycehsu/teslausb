"""Connection-session aggregation for the TeslaUSB diagnostics view and /api/v1/connectivity-sessions.

Merges Pi connectivity events (control.db), NAS transfer sessions (teslausb_report) and the Pi
disconnect mark into chronological "Connection Sessions" (連線階段), newest first.
"""
import time

GAP_SEC = 300            # no activity for > 5 min starts a new session
NAS_START_LEAD = 300     # a NAS session starting this long before the first Pi event can open a session
NAS_MATCH_TAIL = 120     # NAS session may start up to this long after the session's last activity
STALE_SEC = 600          # daemon offline and no activity for this long => the session is over

START_STEPS = ("ssid_scan", "ssid_connected")
END_STEPS = ("wifi_disconnected", "tailscale_disconnected", "nas_disconnected", "pi_sleep", "power_off")
DISC_MAP = {
    "wifi_disconnected": "wifi",
    "tailscale_disconnected": "tailscale",
    "nas_disconnected": "nas",
    "pi_sleep": "sleep",
    "power_off": "sleep",
}
LEGACY_ERR = {"ssid_connected": "wifi", "tailscale_connected": "tailscale", "nas_connected": "nas"}

REASON = {
    "ongoing": ("連線中", "ok", "ongoing"),
    "sync_done": ("同步完成", "ok", "sync_done"),
    "no_files": ("無檔案待傳", "ok", "no_files"),
    "wifi": ("Wi-Fi 斷線（車子移動）", "warn", "wifi_disconnected"),
    "tailscale": ("Tailscale 問題", "bad", "tailscale_problem"),
    "nas": ("Server 問題", "bad", "nas_problem"),
    "sleep": ("Pi 休眠／斷電", "warn", "pi_sleep"),
    "interrupted": ("傳輸中斷", "bad", "transfer_interrupted"),
    "unknown": ("已結束", "off", "ended"),
}

STEP_ZH = {
    "ssid_scan": "掃描 SSID",
    "ssid_connected": "連上 Wi-Fi",
    "tailscale_connected": "連上 Tailscale",
    "nas_connected": "連上 Server",
    "wifi_disconnected": "Wi-Fi 斷線",
    "tailscale_disconnected": "Tailscale 斷線",
    "nas_disconnected": "Server 斷線",
    "pi_sleep": "Pi 休眠／斷電",
    "power_off": "Pi 休眠／斷電",
    "wifi_rssi_update": "訊號更新",
    "ssid_scan_detail": "掃描明細",
    "tailscale_detail": "Tailscale 明細",
    "nas_retry": "Server 重試",
    "daemon_start": "Daemon 啟動",
    "rsync_start": "rsync (SSH) 開始",
    "rsync_ok": "rsync (SSH) 完成",
    "rsync_fail": "rsync (SSH) 失敗",
    "tailscale_path": "Tailscale 路徑",
    "sentry_on": "哨兵模式開啟",
    "sentry_off": "哨兵模式關閉",
    "sentry_on_fail": "哨兵模式開啟失敗",
    "sentry_off_fail": "哨兵模式關閉失敗",
    "sentry_on_skip": "未開啟哨兵模式",
    "sentry_off_skip": "未關閉哨兵模式",
}

PENDING_TITLE = "連線中斷（原因待確認）"


def _f(x, d=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def _disc_kind(ev):
    """Return 'wifi'/'tailscale'/'nas'/'sleep' if the event ends connectivity, else None."""
    step = ev.get("step") or ""
    if step in DISC_MAP:
        return DISC_MAP[step]
    if step == "error":
        return LEGACY_ERR.get(ev.get("failed_step") or "")
    return None


def _label(ev):
    step = ev.get("step") or ""
    if step == "error":
        fs = ev.get("failed_step") or ""
        return {"ssid_scan": "找不到 Wi-Fi", "ssid_connected": "Wi-Fi 斷線",
                "tailscale_connected": "Tailscale 錯誤", "nas_connected": "Server 錯誤"}.get(fs, "錯誤")
    return STEP_ZH.get(step, step)


def _mb(b):
    return "%.1f MB" % ((b or 0) / 1048576.0)


def _new(start):
    return {"start": start, "events": [], "nas": [], "marks": [], "closed": False, "last": start, "boundary": None}


def path_label(path, derp=None):
    """'直連' / '中繼（DERP hkg）' / '中繼（DERP）' -- never a raw address."""
    if path == "direct":
        return "直連"
    if path == "relay":
        d = str(derp or "").strip()
        if d and d != "peer-relay" and d.replace("-", "").replace("_", "").isalnum() and not any(ch.isdigit() for ch in d[:1]):
            return "中繼（DERP %s）" % d
        return "中繼（DERP）"
    return None


def _server_marks(nas_sessions):
    """Server-side SSH marks (connect / push-start / push-finish / disconnect) from the NAS sessions."""
    out = []
    for ns in nas_sessions or []:
        for c in ns.get("conns") or []:
            k = str(c.get("kind") or "")
            if k.startswith("mark:") and _f(c.get("start")) is not None:
                out.append((_f(c["start"]), k[5:]))
    out.sort()
    return out


def build_sessions(events, nas_sessions=None, marks=None, daemon_connected=None, now=None,
                   gap=GAP_SEC, limit=50, daemon_status=None, server_marks=None,
                   presence_gaps=None, plans=None, with_sources=False):
    """Return list of session dicts, newest first.

    events: connectivity event dicts (any order) with ts_epoch, step, tier, ...
    nas_sessions: teslausb_report sessions (start, end, files, bytes, status)
    marks: dict with 'disconnect' epoch (Pi archive-finished mark) or None
    daemon_connected: True/False/None -- whether the daemon link is currently up
    daemon_status: optional live daemon status dict (current_ssid, signal_dbm, tailscale_online).
        Used only to fill stages of the live (ongoing) session that have no evidence yet.
    """
    now = float(now if now is not None else time.time())
    evs = sorted([e for e in (events or []) if _f(e.get("ts_epoch")) is not None],
                 key=lambda e: (_f(e.get("ts_epoch")), e.get("seq") or 0))
    nss = sorted([s for s in (nas_sessions or []) if _f(s.get("start")) is not None], key=lambda s: _f(s["start"]))

    # timeline: ('ev', t, obj) / ('nas', t, obj)
    items = [("ev", _f(e["ts_epoch"]), e) for e in evs] + [("nas", _f(s["start"]), s) for s in nss]
    items.sort(key=lambda x: (x[1], 0 if x[0] == "ev" else 1))

    sessions = []
    cur = None
    for kind, t, obj in items:
        if kind == "nas":
            if cur is not None and not cur["closed"] and t <= cur["last"] + NAS_MATCH_TAIL + gap:
                cur["nas"].append(obj)
                cur["last"] = max(cur["last"], _f(obj.get("end"), t))
                continue
            if cur is not None:
                sessions.append(cur)
            cur = _new(t)
            cur["nas"].append(obj)
            cur["last"] = max(t, _f(obj.get("end"), t))
            continue
        step = obj.get("step") or ""
        if cur is not None and step in ("pi_sleep", "power_off") and cur.get("boundary") != "sleep" and not cur["closed"]:                pass
        elif cur is not None:
            new = False
            if cur["closed"] and not (t - cur.get("ended_at", -1e18) <= 2 and _disc_kind(obj)):
                new = True
            elif cur.get("boundary") == "sleep":
                new = True
            elif t - cur["last"] > gap:
                new = True
            if new:
                sessions.append(cur)
                cur = None
        if cur is None:
            cur = _new(t)
        cur["events"].append(obj)
        cur["last"] = max(cur["last"], t)
        dk = _disc_kind(obj)
        if dk:
            cur["ended_kind"] = dk
            cur["ended_at"] = t
            if dk == "wifi":
                cur["closed"] = True
            if dk == "sleep":
                cur["boundary"] = "sleep"
        elif step in ("ssid_connected", "tailscale_connected", "nas_connected"):
            # recovered / reconnected inside the same session
            if step == "ssid_connected":
                cur["ended_kind"] = None
            elif cur.get("ended_kind") in ("tailscale", "nas"):
                cur["ended_kind"] = None
    if cur is not None:
        sessions.append(cur)

    # a "session" made only of periodic Wi-Fi signal samples (no milestone, no NAS transfer)
    # is not a connection session: fold it into the previous session when close in time, else drop it
    cleaned = []
    for sx in sessions:
        only_rssi = (not sx["nas"]) and sx["events"] and all((e.get("step") or "") == "wifi_rssi_update" for e in sx["events"])
        if only_rssi:
            if cleaned and sx["start"] - cleaned[-1]["last"] <= 3 * gap:
                cleaned[-1]["events"].extend(sx["events"])
                cleaned[-1]["last"] = max(cleaned[-1]["last"], sx["last"])
            continue
        cleaned.append(sx)
    sessions = cleaned

    sessions = _stitch_wifi_down(sessions, gap)

    # disconnect mark (Pi finished archiving) -> belongs to the session covering / just before it
    mk = _f((marks or {}).get("disconnect"))
    if mk is not None:
        for s in sessions:
            if s["start"] - 5 <= mk <= s["last"] + gap:
                s["marks"].append(mk)
                s["last"] = max(s["last"], mk)
                break

    # attach server SSH marks (push-start / push-finish / connect / disconnect) to the session covering them
    for mt, label in (server_marks or []):
        for s in sessions:
            if s["start"] - 5 <= mt <= s["last"] + gap:
                s.setdefault("smarks", []).append((mt, label))
                break

    sessions = _merge_sentry_continuations(sessions)
    _attach_reported_plans(sessions, plans, now, gap)

    out = []
    n = len(sessions)
    for i, s in enumerate(sessions):
        out.append(_summarize(s, i, n, i + 1 < n and sessions[i + 1] or None, daemon_connected, now, gap,
                              daemon_status))
    _add_durations(sessions, out, daemon_connected, daemon_status, presence_gaps, now)
    _add_stage_spans(sessions, out, now)
    for sx, res in zip(sessions, out):
        _apply_pending_report(sx, res)
        if with_sources:
            # Persist actual group membership, including backfilled events moved across
            # a boundary. Timestamp windows cannot represent those moves accurately.
            res["_source"] = {"events": sx["events"], "nas": sx["nas"],
                              "plans": [p for _, p in sx.get("reported_plans") or []]}
    out.reverse()
    return out[:limit] if limit else out


def _merge_live_status(wifi, tailscale, daemon_status):
    """Fill unknown stages of the live session from the Pi's current daemon status.

    Wi-Fi: the daemon reports the SSID it is currently associated with, so a present
    current_ssid (or an SSID already known for the session) means Wi-Fi is up.
    Tailscale: only the daemon's own Tailscale check (tailscale_online is True) counts;
    NAS reachability is never used to infer Tailscale.
    Stages already marked ok/fail from events are left unchanged.
    """
    ds = daemon_status or {}
    if not ds.get("connected"):
        return
    live_ssid = ds.get("current_ssid") or None
    if wifi.get("status") not in ("ok", "fail") and (live_ssid or wifi.get("ssid")):
        wifi["status"] = "ok"
        if not wifi.get("ssid") and live_ssid:
            wifi["ssid"] = live_ssid
        if wifi.get("rssi_dbm") is None and ds.get("signal_dbm") is not None:
            try:
                wifi["rssi_dbm"] = int(ds.get("signal_dbm"))
            except (TypeError, ValueError):
                pass
            if wifi.get("rssi_min") is None:
                wifi["rssi_min"] = wifi["rssi_dbm"]
    if tailscale.get("status") not in ("ok", "fail") and ds.get("tailscale_online") is True:
        tailscale["status"] = "ok"


def _summarize(s, idx, n, nxt, daemon_connected, now, gap, daemon_status=None):
    evs = s["events"]
    start = s["start"]
    end = s["last"]
    for ns in s["nas"]:
        end = max(end, _f(ns.get("end"), end))
    is_last = nxt is None

    # ---- stages
    ssid = None
    rssis = []
    wifi_ok = ts_ok = nas_ok = False
    wifi_fail = ts_fail = nas_fail = False
    scanned = False
    last_disc = None       # last disconnect kind seen (explicit or legacy)
    last_disc_ev = None
    for e in evs:
        step = e.get("step") or ""
        if e.get("ssid") and step in ("ssid_connected", "wifi_rssi_update"):
            ssid = e["ssid"]
        if e.get("rssi_dbm") is not None and step in ("ssid_connected", "wifi_rssi_update", "nas_connected", "tailscale_connected"):
            try:
                rssis.append(int(e["rssi_dbm"]))
            except (TypeError, ValueError):
                pass
        if step == "ssid_scan":
            scanned = True
        if step == "ssid_connected":
            wifi_ok = True
        if step == "tailscale_connected":
            ts_ok = True
        if step == "nas_connected":
            nas_ok = True
        dk = _disc_kind(e)
        if dk:
            last_disc, last_disc_ev = dk, e
            if dk == "wifi":
                wifi_fail = wifi_fail or not wifi_ok
            if step == "error" and e.get("failed_step") == "ssid_scan":
                wifi_fail = True
    for e in evs:
        if e.get("step") == "error" and e.get("failed_step") == "ssid_scan" and not wifi_ok:
            wifi_fail = True
    if s["nas"]:
        nas_ok = True
    if not wifi_ok and any(e.get("step") in ("tailscale_connected", "nas_connected") for e in evs):
        wifi_ok = True
    if not ssid:
        for e in evs:
            if e.get("ssid"):
                ssid = e["ssid"]
                break

    # explicit end events override
    explicit = [e for e in evs if (e.get("step") or "") in END_STEPS]
    last_explicit = explicit[-1] if explicit else None

    # ---- transfer summary
    files = sum(int(ns.get("files") or 0) for ns in s["nas"])
    nbytes = sum(int(ns.get("bytes") or 0) for ns in s["nas"])
    spd_b = sum(float(ns.get("sb") or 0) for ns in s["nas"])
    spd_ms = sum(float(ns.get("sms") or 0) for ns in s["nas"])
    if spd_b > 0 and spd_ms > 0:
        avg_bps = spd_b / (spd_ms / 1000.0)
    else:
        xdur = sum(max(0.0, _f(ns.get("end"), 0) - _f(ns.get("start"), 0)) for ns in s["nas"] if int(ns.get("files") or 0) > 0)
        avg_bps = (nbytes / xdur) if (nbytes > 0 and xdur > 0) else None
    nas_statuses = [ns.get("status") or "" for ns in s["nas"]]
    transfer_running = any(st == "running" for st in nas_statuses)
    transfer_bad = any(st in ("interrupted", "lost-end") or st.startswith("error(") for st in nas_statuses)
    transfer_stalled = any(st == "stalled" for st in nas_statuses)
    reached_nas = nas_ok

    # ---- ongoing?
    # A disconnect that was followed by a reconnect of the same (or a later) stage inside this
    # session is not an end: e.g. a Server heartbeat timeout at 20:51:55, reconnected 20:52:18,
    # and the upload kept running. Only an unrecovered explicit end stops the session being live.
    end_recovered = False
    if last_explicit is not None:
        step = last_explicit.get("step") or ""
        rec = {"nas_disconnected": ("nas_connected",),
               "tailscale_disconnected": ("tailscale_connected", "nas_connected"),
               "wifi_disconnected": ("ssid_connected", "tailscale_connected", "nas_connected")}.get(step, ())
        idx = max(i for i, e in enumerate(evs) if e is last_explicit)
        end_recovered = bool(rec) and any((e.get("step") or "") in rec for e in evs[idx + 1:])
    ongoing = False
    if is_last and daemon_connected and not s["closed"] and (not last_explicit or end_recovered):
        if now - end <= STALE_SEC or transfer_running:
            ongoing = True
        elif last_disc is None or end_recovered:
            ongoing = True
    if is_last and daemon_connected and not s["closed"] and transfer_running:
        # the Server is receiving this upload right now: the session is live whatever earlier events say
        ongoing = True

    # ---- end reason
    if ongoing:
        rk = "ongoing"
    else:
        dk = DISC_MAP.get((last_explicit or {}).get("step") or "") if last_explicit and not end_recovered else None
        # a disconnect followed by recovery within the session is not the end cause
        if dk and last_disc_ev is not None and last_explicit is not last_disc_ev and _f(last_explicit.get("ts_epoch")) < _f(last_disc_ev.get("ts_epoch"), 0):
            dk = None
        if dk is None and not end_recovered and last_disc and last_disc_ev is not None and _f(last_disc_ev.get("ts_epoch"), 0) >= end - 1:
            dk = last_disc
        if dk is None and last_disc and last_explicit is None:
            # legacy: last event of the session is an error
            tail = [e for e in evs if _f(e.get("ts_epoch"), 0) >= (_f(last_disc_ev.get("ts_epoch"), 0))]
            recovered = any((e.get("step") or "") in ("ssid_connected", "tailscale_connected", "nas_connected") for e in tail[1:])
            if not recovered:
                dk = last_disc
        if dk in ("wifi", "tailscale", "nas", "sleep"):
            rk = dk
        elif transfer_stalled:
            rk = "sleep"
        elif transfer_bad:
            rk = "interrupted"
        elif wifi_fail and not wifi_ok:
            rk = "wifi"
        elif files > 0:
            rk = "sync_done"
        elif reached_nas and (s["marks"] or (nas_statuses and all(st == "ok" for st in nas_statuses)
                                             and not any(_disc_kind(e) for e in evs)
                                             and (not evs or _f(evs[-1].get("ts_epoch"), 0) - max(_f(ns.get("end"), 0) for ns in s["nas"]) <= 180))):
            rk = "no_files"
        elif reached_nas and daemon_connected is None and not evs:
            rk = "no_files"
        elif is_last and daemon_connected is False:
            rk = "sleep"
        elif not is_last:
            rk = "sleep"
        else:
            rk = "unknown"
        # a transfer that was running/interrupted when the Pi vanished
        if rk == "sleep" and transfer_running:
            rk = "interrupted"

    if files > 0:
        tsum = "已傳 %d 檔 · %s" % (files, _mb(nbytes))
        tstate = "files"
    elif reached_nas:
        tsum = "傳輸中" if transfer_running else "未傳輸"
        tstate = "not_started"
    else:
        tsum = "未開始"
        tstate = "not_started"

    def st(ok, fail):
        return "ok" if ok else ("fail" if fail else "none")

    ts_failed = (not ts_ok) and (last_disc == "tailscale" or any(
        e.get("step") == "error" and e.get("failed_step") == "tailscale_connected" for e in evs)
        or any(e.get("step") == "tailscale_disconnected" for e in evs))
    nas_failed = (not nas_ok) and (last_disc == "nas" or any(
        e.get("step") == "error" and e.get("failed_step") == "nas_connected" for e in evs)
        or any(e.get("step") == "nas_disconnected" for e in evs))
    wifi_failed = (not wifi_ok) and (wifi_fail or scanned)
    if ts_ok and not wifi_ok:
        wifi_ok = True
        wifi_failed = False

    label, kind, code = REASON[rk]
    wifi_stage = {"status": st(wifi_ok, wifi_failed), "ssid": ssid,
                  "rssi_dbm": rssis[-1] if rssis else None,
                  "rssi_min": min(rssis) if rssis else None}
    ts_stage = {"status": st(ts_ok, ts_failed)}
    if ongoing and is_last and daemon_connected:
        # e.g. the Pi woke up and its NAS sync started a new session while the
        # ssid_connected / tailscale_connected milestones (buffered, old timestamps)
        # were attributed to the previous session.
        _merge_live_status(wifi_stage, ts_stage, daemon_status)
    tl = []
    for e in evs:
        if e.get("tier") == "advanced":
            continue
        tl.append({
            "ts": _f(e.get("ts_epoch")),
            "source": "pi",
            "step": e.get("step"),
            "tier": e.get("tier"),
            "label": _label(e),
            "failed_step": e.get("failed_step"),
            "ssid": e.get("ssid"),
            "rssi_dbm": e.get("rssi_dbm"),
            "detail": e.get("detail") or "",
            "error": e.get("error"),
            "meta": e.get("meta") or {},
        })
    for ns in s["nas"]:
        tl.append({"ts": _f(ns.get("start")), "source": "nas", "step": "transfer_start", "tier": "basic",
                   "label": "Server 傳輸開始", "detail": "", "error": None})
        stt = ns.get("status") or ""
        if stt != "running":
            tl.append({"ts": _f(ns.get("end")), "source": "nas", "step": "transfer_end", "tier": "basic",
                       "label": {"ok": "Server 傳輸結束", "stalled": "Server 傳輸停滯"}.get(stt, "Server 傳輸中斷" if (stt in ("interrupted", "lost-end") or stt.startswith("error(")) else "Server 傳輸結束"),
                       "detail": "%d 檔 · %s · %s" % (int(ns.get("files") or 0), _mb(ns.get("bytes")), stt), "error": None})
    for m in s["marks"]:
        tl.append({"ts": m, "source": "nas", "step": "pi_disconnect_mark", "tier": "basic",
                   "label": "Pi 存檔結束", "detail": "", "error": None})
    tl.sort(key=lambda x: x["ts"] or 0)

    end_ts = None if ongoing else end
    dur_to = now if ongoing else end
    res = _build_result(s, start, end, end_ts, dur_to, ongoing, wifi_stage, ts_stage, nas_ok, nas_failed, st,
                        files, nbytes, tsum, tstate, nas_statuses, label, code, kind, tl)
    res["transfer"]["avg_bps"] = avg_bps
    # plan of the upload (files the Pi planned to send) so an ongoing session can show 「已傳 X / Y 檔」
    plans = [ns["plan"] for ns in s["nas"] if isinstance(ns.get("plan"), dict)]
    if plans:
        res["transfer"]["planned_files"] = int(plans[-1].get("files") or 0)
        res["transfer"]["planned_bytes"] = int(plans[-1].get("bytes") or 0)
        res["transfer"]["planned_done_files"] = int(plans[-1].get("done_files") or 0)
    res.update(_classify_outcome(s, res, daemon_status))
    _apply_rsync_and_pending(s, res, is_last, daemon_connected)
    res.update(_tailscale_path(s, res, is_last, daemon_status))
    # rsync stage (4th stage): only meaningful in the detail view
    rf = [e for e in evs if e.get("step") == "rsync_fail"]
    ro = [e for e in evs if e.get("step") == "rsync_ok"]
    if res.get("failed_stage") == "rsync":
        rst = "fail"
    elif res.get("ongoing") and res["transfer"].get("last_attempt_start_ts") is not None \
            and not res["transfer"].get("completion_confirmed"):
        rst = "running"
    elif res["transfer"].get("completion_confirmed") or _planned_transfer_complete(res):
        rst = "ok"
    else:
        rst = "none"
    res["rsync"] = {"status": rst, "failures": len(rf)}
    _fix_transfer_summary(res)
    return res


def _fix_transfer_summary(res):
    """A 0-file session only says 無檔案待傳 when it really finished with nothing to send.

    pending / interrupted -> 傳輸中斷; failed at rsync -> 傳輸失敗; failed before transfer
    (Wi-Fi / Tailscale / Server) -> 未開始.
    """
    tr = res.get("transfer") or {}
    if int(tr.get("files") or 0) > 0:
        return
    outcome = res.get("outcome")
    fs = res.get("failed_stage")
    if outcome == "pending":
        tr["summary"] = "傳輸中斷"
    elif outcome == "failed":
        if fs == "rsync":
            tr["summary"] = "傳輸失敗"
        elif fs in ("wifi", "tailscale", "nas"):
            tr["summary"] = "未開始"
        else:
            tr["summary"] = "傳輸中斷"
    elif outcome == "ended" and tr.get("summary") == "無檔案待傳" and res.get("end_reason_code") not in ("no_files", "sync_done"):
        # ended without a clean finish and nothing transferred: do not claim there was nothing to send
        tr["summary"] = "未傳輸"


def _rsync_fail_info(e):
    meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
    kind = meta.get("kind") or "transfer"
    rc = meta.get("rc")
    reason = meta.get("reason")
    err = str(e.get("error") or "")
    if not reason:
        reason = err.split("：")[0] if err else ("rsync 失敗 (exit %s)" % rc if rc is not None else "rsync 失敗")
    detail = ""
    if "：" in err:
        detail = err.split("：", 1)[1].strip()
    text = reason + (("：" + detail) if detail and detail not in reason else "")
    return kind, text[:300]


def _transfer_evidence(s, res):
    """Separate transfer progress from a terminal result, ordered by attempt start.

    File counters (including a full plan) are progress, not proof that rsync exited
    successfully. A Pi result or push-finish can arrive before the Server closes
    its aggregate log, so these explicit results outrank that delayed close.
    """
    events = s.get("events") or []
    starts = [_ev_t(e) for e in events if e.get("step") == "rsync_start"]
    oks = [_ev_t(e) for e in events if e.get("step") == "rsync_ok"]
    fails = [_ev_t(e) for e in events if e.get("step") == "rsync_fail"]
    for t, label in s.get("smarks") or []:
        if label == "push-start":
            starts.append(t)
        elif label == "push-finish":
            oks.append(t)
    nas_oks, nas_bad = [], []
    for ns in s.get("nas") or []:
        conns = ns.get("conns")
        status = ns.get("status") or ""
        if (conns and status == "ok" and int(ns.get("files") or 0) == 0
                and not any(c.get("kind") in ("rsync", "push-start", "push-finish") for c in conns)):
            continue  # a successful probe / manifest upload is not a data transfer
        starts.append(_f(ns.get("start"), 0))
        if status == "ok":
            nas_oks.append(_nas_activity_end(ns))
        elif status not in ("", "running"):
            nas_bad.append(_nas_activity_end(ns))
    last_start = max(starts) if starts else None
    last_fail = max(fails) if fails else None
    explicit_ok = max(oks) if oks else None
    nas_ok = max(nas_oks) if nas_oks else None
    def after_attempt(t):
        return t is not None and (last_start is None or t >= last_start) and (last_fail is None or t > last_fail)
    completed = after_attempt(explicit_ok)
    completion_ts = explicit_ok if completed else None
    if not completed and after_attempt(nas_ok) and (not nas_bad or nas_ok > max(nas_bad)):
        completed, completion_ts = True, nas_ok
    failed = not completed and (
        (last_fail is not None and (last_start is None or last_fail >= last_start))
        or bool(nas_bad))
    evidence = {"started": bool(starts or oks or fails), "completed": completed,
                "completion_ts": completion_ts, "last_start": last_start,
                "last_fail": last_fail, "failed": failed}
    tr = res.setdefault("transfer", {})
    tr.update({"completion_confirmed": completed, "completion_ts": completion_ts,
               "last_attempt_start_ts": last_start})
    return evidence


def _planned_transfer_complete(res):
    """True when the Pi's upload plan finished: every planned file was transferred."""
    tr = res.get("transfer") or {}
    planned = int(tr.get("planned_files") or 0)
    if planned <= 0:
        return False
    done = int(tr.get("planned_done_files") or 0)
    files = int(tr.get("files") or 0)
    return done >= planned or files >= planned


def _rsync_recovered_after_fail(s, res):
    """A mid-session rsync_fail that was followed by success: a later rsync_ok, or the whole plan transferred."""
    evs = s["events"]
    fails = [e for e in evs if e.get("step") == "rsync_fail"]
    if not fails:
        return False
    tf = _f(fails[-1].get("ts_epoch"), 0)
    if any(e.get("step") == "rsync_ok" and _f(e.get("ts_epoch"), 0) > tf for e in evs):
        return True
    return bool((res.get("transfer") or {}).get("completion_confirmed")) or _planned_transfer_complete(res)


def _apply_rsync_and_pending(s, res, is_last, daemon_connected):
    """rsync (SSH) failures decide the session result; an unfinished push with no known cause is 'pending'.

    Because sessions are rebuilt from all stored events on every request, Pi events uploaded after a
    reconnect (with their original timestamps) are matched back into the earlier session here and
    replace the pending / unknown result with the real cause.
    """
    evs = s["events"]
    files = int(res["transfer"].get("files") or 0)
    fails = [e for e in evs if e.get("step") == "rsync_fail"]
    if fails:
        last_fail = fails[-1]
        tf = _f(last_fail.get("ts_epoch"), 0)
        recovered = bool(res["transfer"].get("completion_confirmed")) or _planned_transfer_complete(res)
        retrying = res.get("ongoing") and _f(res["transfer"].get("last_attempt_start_ts"), 0) > tf
        if not recovered and not retrying:
            kind, text = _rsync_fail_info(last_fail)
            title = "rsync 連線失敗" if (kind == "connect" and files == 0) else "rsync 傳輸失敗"
            res.update({"outcome": "failed", "status_title": title, "status_kind": "bad",
                        "failed_stage": "rsync", "failed_stage_label": "rsync (SSH)",
                        "failure_reason": text, "pending_reason": False})
            return
        # Retry (or the rest of the plan) finished the transfer: the earlier rsync_fail stays in the
        # timeline, but it did not prevent the transfer, so the session is not a failure.
        if recovered and not res.get("ongoing") and res.get("outcome") in ("failed", "pending", "ended"):
            res.update({"outcome": "success",
                        "status_title": "傳輸完成" if files > 0 else "無檔案待傳",
                        "status_kind": "ok", "failed_stage": None, "failed_stage_label": None,
                        "failure_reason": None, "pending_reason": False})
    if res.get("ongoing") or res.get("outcome") == "failed":
        return
    smarks = sorted(s.get("smarks") or [])
    labels = [lb for _, lb in smarks]
    if "push-start" in labels and files == 0:
        i = len(labels) - 1 - labels[::-1].index("push-start")
        after = labels[i + 1:]
        finished = "push-finish" in after
        if not finished:
            # Pi began pushing but the server never saw the push finish and no file arrived.
            # If the Pi log later explains why (disconnect / sleep / stage error), keep that result.
            explained = any((e.get("step") or "") in ("pi_sleep", "power_off", "wifi_disconnected")
                            or _stage_of_error(e) == "wifi" for e in evs
                            if _f(e.get("ts_epoch"), 0) >= smarks[i][0] - 5)
            if not explained:
                res.update({"outcome": "pending", "status_title": PENDING_TITLE, "status_kind": "warn",
                            "failed_stage": None, "failed_stage_label": None, "failure_reason": None,
                            "pending_reason": True})
                res["transfer"]["summary"] = "傳輸未完成"


def _build_result(s, start, end, end_ts, dur_to, ongoing, wifi_stage, ts_stage, nas_ok, nas_failed, st,
                  files, nbytes, tsum, tstate, nas_statuses, label, code, kind, tl):
    return {
        "id": "s%d" % int(start),
        "start_ts": start,
        "end_ts": end_ts,
        "last_ts": end,
        "duration_sec": max(0, int(round(dur_to - start))),
        "ongoing": ongoing,
        "wifi": wifi_stage,
        "tailscale": ts_stage,
        "nas": {"status": st(nas_ok, nas_failed)},
        "transfer": {"files": files, "bytes": nbytes, "summary": tsum, "state": tstate,
                     "nas_sessions": len(s["nas"]), "statuses": nas_statuses,
                     "avg_bps": None},
        "end_reason": label,
        "end_reason_code": code,
        "end_reason_kind": kind,
        "events": tl,
    }



STAGE_ZH = {"wifi": "Wi-Fi", "tailscale": "Tailscale", "nas": "Server", "transfer": "傳輸", "rsync": "rsync (SSH)"}
FAIL_TITLE = {"wifi": "Wi-Fi 連線失敗", "tailscale": "Tailscale 連線失敗",
              "nas": "Server 連線失敗", "transfer": "傳輸中斷"}


def _ev_reason(e):
    if e is None:
        return ""
    parts = []
    for k in ("error", "detail"):
        v = e.get(k)
        if v and str(v) not in parts:
            parts.append(str(v).strip())
    return " · ".join(parts)[:300]


def _stage_of_error(e):
    """Which connection stage an error/disconnect event belongs to, else None."""
    step = e.get("step") or ""
    if step in DISC_MAP and DISC_MAP[step] != "sleep":
        return DISC_MAP[step]
    if step == "error":
        return LEGACY_ERR.get(e.get("failed_step") or "") or ("wifi" if e.get("failed_step") == "ssid_scan" else None)
    return None


def _classify_outcome(s, res, daemon_status):
    """Decide the single overall status of a session.

    A stage counts as failed only if it failed and the failure was not recovered
    before the session ended, and transfer did not complete cleanly afterwards.
    """
    evs = s["events"]
    ongoing = res["ongoing"]
    tr = res["transfer"]
    statuses = tr.get("statuses") or []
    evidence = _transfer_evidence(s, res)
    transfer_bad = evidence["failed"] or (not ongoing and "running" in statuses and not evidence["completed"])
    transfer_ok = evidence["completed"] and not transfer_bad
    reached_nas = res["nas"]["status"] == "ok"

    # last unrecovered failure per stage (recovered by a later connected event of that stage or a later stage)
    order = {"wifi": 0, "tailscale": 1, "nas": 2}
    recover_steps = {"wifi": ("ssid_connected", "tailscale_connected", "nas_connected"),
                     "tailscale": ("tailscale_connected", "nas_connected"),
                     "nas": ("nas_connected",)}
    fails = {}
    for i, e in enumerate(evs):
        stg = _stage_of_error(e)
        if stg:
            fails[stg] = e
        step = e.get("step") or ""
        for stg2 in list(fails):
            if step in recover_steps[stg2] and not (stg == stg2):
                fails.pop(stg2, None)
        if step == "ssid_connected":
            fails.pop("wifi", None)

    failed_stage = None
    reason = ""
    if transfer_bad:
        # transfer started but broke: blame the stage that failed and stayed failed, else transfer itself
        cand = [k for k in ("wifi", "tailscale", "nas") if k in fails]
        failed_stage = cand[0] if cand else "transfer"
        bad_ns = [ns for ns in s["nas"] if (ns.get("status") or "") != "ok"]
        reason = _ev_reason(fails.get(failed_stage)) if cand else ""
        if not reason:
            reason = "傳輸%s" % {"interrupted": "中斷", "lost-end": "中斷（未收到結束紀錄）", "stalled": "停滯"}.get(
                (bad_ns[-1].get("status") if bad_ns else ""), "發生錯誤")
    elif not transfer_ok and not ongoing:
        if fails:
            # earliest stage that failed and never recovered blocked the later ones
            failed_stage = sorted(fails, key=lambda k: order[k])[0]
            reason = _ev_reason(fails[failed_stage])
        elif not reached_nas:
            if res["wifi"]["status"] == "fail":
                failed_stage = "wifi"
            elif res["tailscale"]["status"] == "fail":
                failed_stage = "tailscale"
            elif res["nas"]["status"] == "fail":
                failed_stage = "nas"
            if failed_stage:
                reason = ""
    if failed_stage and not reason:
        reason = {"wifi": "Wi-Fi 未能連上或中途斷線", "tailscale": "Tailscale 未能建立連線",
                  "nas": "無法連上 Server", "transfer": "傳輸中斷"}[failed_stage]

    succeeded = transfer_ok and not failed_stage

    # stages: a clean success means every stage worked, even if its milestone was not logged in this window
    if succeeded:
        res["wifi"]["status"] = "ok"
        res["nas"]["status"] = "ok"
        live_ts_off = ongoing and (daemon_status or {}).get("tailscale_online") is False
        if res["tailscale"]["status"] != "fail" and not live_ts_off:
            # historical success: the NAS transfer itself ran over Tailscale.
            # live: only trust the daemon's own Tailscale check when no transfer proves it.
            if not ongoing or transfer_ok or (daemon_status or {}).get("tailscale_online") is True \
                    or res["tailscale"]["status"] == "ok":
                res["tailscale"]["status"] = "ok"
        if failed_stage is None:
            for k in ("wifi", "tailscale", "nas"):
                if res[k]["status"] == "fail":
                    res[k]["status"] = "ok"
    if failed_stage in ("wifi", "tailscale", "nas"):
        res[failed_stage]["status"] = "fail"

    if failed_stage:
        outcome, title, kind = "failed", FAIL_TITLE[failed_stage], ("warn" if failed_stage == "wifi" else "bad")
    elif ongoing:
        transferring = "running" in statuses or (daemon_status or {}).get("upload_state") == "uploading"
        outcome, title, kind = "live", ("傳輸中" if transferring else "連線中"), "ok"
    elif succeeded:
        outcome = "success"
        if int(tr.get("files") or 0) > 0:
            title = "傳輸完成"
        else:
            title = "無檔案待傳"
            tr["summary"] = "無檔案待傳"
            tr["state"] = "none"
        kind = "ok"
    elif evidence["started"]:
        outcome, title, kind = "pending", PENDING_TITLE, "warn"
    elif reached_nas and s.get("marks"):
        outcome, title, kind = "success", "無檔案待傳", "ok"
        tr["summary"] = "無檔案待傳"
        tr["state"] = "none"
    else:
        outcome, title, kind = "ended", "已結束", "off"
    if not ongoing and res.get("end_reason_code") in ("sync_done", "no_files"):
        if transfer_ok:
            rk = "sync_done" if int(tr.get("files") or 0) > 0 else "no_files"
        elif evidence["started"]:
            rk = "interrupted"
        elif reached_nas and s.get("marks"):
            rk = "no_files"
        else:
            rk = "unknown"
        res["end_reason"], res["end_reason_kind"], res["end_reason_code"] = REASON[rk]
    return {"outcome": outcome, "status_title": title, "status_kind": kind,
            "failed_stage": failed_stage,
            "failed_stage_label": STAGE_ZH.get(failed_stage) if failed_stage else None,
            "failure_reason": reason if failed_stage else None,
            "pending_reason": outcome == "pending"}


def _tailscale_path(s, res, is_last, daemon_status):
    """Tailscale path (direct / DERP relay) observed during the session."""
    path = derp = None
    for e in s["events"]:
        meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
        if e.get("step") == "tailscale_path" and meta.get("path") in ("direct", "relay"):
            path, derp = meta.get("path"), meta.get("derp")
    if path is None and is_last and res.get("ongoing") and daemon_status:
        if daemon_status.get("tailscale_path") in ("direct", "relay"):
            path, derp = daemon_status.get("tailscale_path"), daemon_status.get("tailscale_path_derp")
    return {"ts_path": path, "ts_path_derp": derp, "ts_path_label": path_label(path, derp)}


def collect(ctrl, data, level="all", limit=None, now=None):
    """Convenience: gather inputs from the control store and report data.

    Sessions are persisted in control.db (connection_sessions); closed history is read from there and only
    refreshed when inputs changed. Falls back to rebuilding from raw events when the store has no persistence.
    """
    if ctrl is not None and hasattr(ctrl, "list_connection_sessions"):
        try:
            return sync_connection_sessions(ctrl, data, now=now, summary_only=False, limit=limit)
        except Exception:
            pass
    events = ctrl.list_connectivity_events(level="all", limit=500) if ctrl is not None else []
    dc = None
    ds = None
    gaps = None
    if ctrl is not None:
        try:
            gaps = ctrl.get_presence_gaps()
        except Exception:
            gaps = None
        try:
            ds = ctrl.get_daemon_status() or {}
            dc = bool(ds.get("connected"))
        except Exception:
            dc = None
            ds = None
    data = data or {}
    return build_sessions(events, data.get("sessions") or [], data.get("marks") or {}, dc, now=now, limit=limit,
                          daemon_status=ds, server_marks=_server_marks(data.get("sessions")),
                          presence_gaps=gaps, plans=_plans_from_data(data))


# ---------------------------------------------------------------------------------------------
# Wi-Fi connection span vs rsync transfer span, Server-side disconnect inference and backfill.
# ---------------------------------------------------------------------------------------------

WIFI_DOWN_TAIL_STEPS = ("wifi_disconnected", "ssid_scan", "ssid_scan_detail", "wifi_rssi_update", "error")
BOOT_STEPS = ("pi_boot", "pi_sleep", "power_off")
CONNECT_STEPS = ("ssid_connected", "tailscale_connected", "nas_connected")
PRESENCE_SLACK = 180     # a Server-observed offline time may sit this far after the session's last record
WIFI_BLIP_SEC = 120      # Wi-Fi back within this time after a drop (no reboot) => brief drop, not the session end
REBOOT_NEAR = 900        # a boot detected this soon after reconnect belongs to that reconnect

DISC_ZH = {
    "online": "仍在線",
    "wifi": "Wi-Fi 斷線（離開範圍或訊號中斷）",
    "power_loss": "已確認斷電重開（車子休眠斷電）",
    "clean_reboot": "正常重開機（關機重開）",
    "reboot": "斷電重開",
    "inferred_done": "傳輸結束後離線（待重連確認，預期可能已斷電）",
    "inferred_failed": "傳輸中斷後離線（待重連確認，預期可能已斷電）",
    "inferred_active": "連線中斷（原因待確認）",
    "inferred_idle": "離線（待重連確認，預期可能已斷電）",
    "server_link": "Server 連線中斷（Wi-Fi 仍連線）",
    "reconnected": "已重新連線（斷線原因待確認）",
    "ended": "已結束（斷線原因未記錄）",
}

STEP_ZH.update({"pi_boot": "Pi 重新開機"})


def _is_wifi_down(e):
    step = e.get("step") or ""
    return step == "wifi_disconnected" or (step == "error" and e.get("failed_step") == "ssid_connected")


def _ev_t(e):
    return _f(e.get("ts_epoch"), 0.0)


def _stitch_wifi_down(sessions, gap):
    """Move a buffered Wi-Fi disconnect that belongs to the END of the previous connection back onto it.

    The Pi can only upload a wifi_disconnected after it reconnects, often long after the previous session's
    last record (beyond the grouping gap), so it may land alone in its own group or at the head of the
    reconnect session. It is attached to the immediately preceding session, never merged with the reconnect.
    """
    i = 1
    while i < len(sessions):
        s = sessions[i]
        prev = sessions[i - 1]
        evs = s["events"]
        if not evs or s["nas"]:
            i += 1
            continue
        # leading run: wifi_down (possibly with scan / error companions) before any connect milestone
        lead = []
        for e in evs:
            st = e.get("step") or ""
            if st in CONNECT_STEPS or st in BOOT_STEPS or st.startswith("rsync_"):
                break
            if st in WIFI_DOWN_TAIL_STEPS:
                lead.append(e)
                continue
            break
        if not any(_is_wifi_down(e) for e in lead):
            i += 1
            continue
        wd = min(_ev_t(e) for e in lead if _is_wifi_down(e))
        if wd < prev["start"] - 5 or wd > s["start"] + 1 and len(lead) < len(evs):
            i += 1
            continue
        # previous session must not already have reconnected after wd
        if any((e.get("step") or "") in CONNECT_STEPS and _ev_t(e) > wd + 1 for e in prev["events"]):
            i += 1
            continue
        rest = evs[len(lead):]
        prev["events"].extend(lead)
        prev["events"].sort(key=lambda e: (_ev_t(e), e.get("seq") or 0))
        prev["backfill_wifi_down"] = True
        if not rest and not s.get("marks"):
            sessions.pop(i)
            continue
        s["events"] = rest
        if rest:
            s["start"] = min(_ev_t(e) for e in rest)
        i += 1
    return sessions


def _nas_activity_end(ns):
    """End of real transfer activity in a NAS session, ignoring mark:* connections (reachable probes after the upload)."""
    ends = [_f(c.get("end"), None) for c in ns.get("conns") or [] if not str(c.get("kind") or "").startswith("mark:")]
    ends = [e for e in ends if e is not None]
    if ends:
        return max(ends)
    if ns.get("conns"):
        return _f(ns.get("start"), 0)
    return _f(ns.get("end"), 0)


def _session_last(s):
    last = s["last"]
    for ns in s["nas"]:
        last = max(last, _nas_activity_end(ns))
    for e in s["events"]:
        last = max(last, _ev_t(e))
    for m in s.get("marks") or []:
        last = max(last, m)
    return last


def _transfer_span(s, res, now):
    """(start, end, ongoing, state) of the rsync transfer inside the session. state: none/done/failed/running."""
    evs = s["events"]
    starts, ends_ok, ends_fail = [], [], []
    for e in evs:
        st = e.get("step") or ""
        if st == "rsync_start":
            starts.append(_ev_t(e))
        elif st == "rsync_ok":
            ends_ok.append(_ev_t(e))
        elif st == "rsync_fail":
            ends_fail.append(_ev_t(e))
    for mt, lb in s.get("smarks") or []:
        if lb == "push-start":
            starts.append(mt)
        elif lb == "push-finish":
            ends_ok.append(mt)
    nas_running = False
    nas_bad_end = []
    nas_ok_end = []
    for ns in s["nas"]:
        starts.append(_f(ns.get("start"), 0))
        stt = ns.get("status") or ""
        if stt == "running":
            nas_running = True
        elif stt == "ok":
            nas_ok_end.append(_nas_activity_end(ns))
        else:
            nas_bad_end.append(_nas_activity_end(ns))
    starts = [x for x in starts if x]
    if not starts:
        return None, None, False, "none"
    t0 = min(starts)
    outcome = res.get("outcome")
    last_ok = max(ends_ok + nas_ok_end) if (ends_ok or nas_ok_end) else None
    last_fail = max(ends_fail) if ends_fail else None
    if nas_running and res.get("ongoing"):
        return t0, None, True, "running"
    if last_fail is not None and (last_ok is None or last_fail > last_ok) and outcome != "success":
        return t0, last_fail, False, "failed"
    if outcome == "live" and not (last_ok or nas_bad_end or last_fail) and (starts or nas_running):
        if res.get("rsync", {}).get("status") == "running":
            return t0, None, True, "running"
    cands = []
    if last_ok is not None:
        cands.append(last_ok)
    if nas_bad_end:
        cands.append(max(nas_bad_end))
    if last_fail is not None:
        cands.append(last_fail)
    # a Wi-Fi drop ends a transfer that never reported its end
    wd = [_ev_t(e) for e in evs if _is_wifi_down(e) and _ev_t(e) >= t0]
    if not cands:
        if outcome == "live":
            return t0, None, True, "running"
        if wd:
            cands.append(min(wd))
        else:
            cands.append(_session_last(s))
    t1 = max(cands)
    # the Server transfer record may close after rsync already finished/failed on the Pi: freeze at the Pi result
    if last_fail is not None and outcome == "failed" and res.get("failed_stage") == "rsync":
        t1 = last_fail
    elif ends_ok and outcome == "success":
        t1 = max(ends_ok)
    recovered = last_fail is not None and (last_ok is None or last_fail > last_ok) and outcome == "success" \
        and _rsync_recovered_after_fail(s, res)
    state = "failed" if (outcome in ("failed", "pending") or (last_fail is not None and (last_ok is None or last_fail > last_ok) and not recovered)) else "done"
    return t0, max(t0, t1), False, state


def _final_wifi_down(s):
    """Timestamp of a Wi-Fi disconnect that ended the session (no reconnect afterwards inside it)."""
    evs = s["events"]
    downs = [e for e in evs if _is_wifi_down(e)]
    if not downs:
        return None, None
    last = downs[-1]
    t = _ev_t(last)
    if s.get("wifi_recovered_after"):
        return None, None
    later = [e for e in evs if _ev_t(e) > t + 1 and ((e.get("step") or "") in CONNECT_STEPS + ("rsync_start",))]
    later_nas = [ns for ns in s["nas"] if _f(ns.get("start"), 0) > t + 1]
    if later or later_nas:
        return None, None
    return t, last


def _boot_evidence(nxt):
    """Boot / sleep evidence reported by the Pi for the reconnect that follows a session."""
    if nxt is None:
        return None
    for e in nxt["events"]:
        st = e.get("step") or ""
        meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
        if st == "pi_boot":
            return {"kind": "boot", "power_loss": meta.get("power_loss"), "clean": meta.get("prev_clean_shutdown")}
        if st == "daemon_start" and (meta.get("reason") == "daemon_restart"):
            return {"kind": "daemon_restart"}
    for e in nxt["events"]:
        if (e.get("step") or "") in ("pi_sleep", "power_off"):
            return {"kind": "sleep"}
    # pi_sleep is stamped at the previous session's last persisted time, so it may sit in the previous session
    return None


def _sleep_in(s):
    return any((e.get("step") or "") in ("pi_sleep", "power_off") for e in s["events"])


def _gap_for(gaps, s_start, s_last, next_start, now):
    best = None
    hi = next_start if next_start is not None else now + 1
    for g in gaps or []:
        off = _f(g.get("offline_ts"))
        if off is None:
            continue
        if s_start - 5 <= off <= hi + 5 and off >= s_start - 5:
            if best is None or off > _f(best.get("offline_ts"), 0):
                best = g
    return best


def _add_durations(sessions, results, daemon_connected, daemon_status, gaps, now):
    """Attach wifi_* / transfer_* / disconnect_* fields to each summarized session (results newest first)."""
    n = len(sessions)
    ds = daemon_status or {}
    for i, s in enumerate(sessions):
        # a Wi-Fi drop followed quickly by Wi-Fi back (next session starts soon, no reboot in between) is a blip
        s["wifi_recovered_after"] = False
        wd, _ = _final_wifi_down(s)
        if wd is not None and i + 1 < n:
            nx = sessions[i + 1]
            first_conn = [e for e in nx["events"] if (e.get("step") or "") == "ssid_connected"]
            reboot = any((e.get("step") or "") in BOOT_STEPS for e in nx["events"])
            if first_conn and not reboot and 0 <= _ev_t(first_conn[0]) - wd <= WIFI_BLIP_SEC:
                s["wifi_recovered_after"] = True
    for i, s in enumerate(sessions):
        res = results[i]
        nxt = sessions[i + 1] if i + 1 < n else None
        is_last = nxt is None
        s_last = _session_last(s)
        ongoing = bool(res.get("ongoing"))

        # ---- transfer span
        t0, t1, t_on, t_state = _transfer_span(s, res, now)
        if t0 is None:
            res.update({"transfer_start_ts": None, "transfer_end_ts": None, "transfer_duration_sec": None,
                        "transfer_ongoing": False, "transfer_span_state": "none"})
        else:
            t_end_calc = now if t_on else t1
            res.update({"transfer_start_ts": t0, "transfer_end_ts": None if t_on else t1,
                        "transfer_duration_sec": max(0, int(round(t_end_calc - t0))),
                        "transfer_ongoing": bool(t_on), "transfer_span_state": t_state})

        # ---- Wi-Fi span and disconnect
        w0 = s["start"]
        wd_ts, wd_ev = _final_wifi_down(s)
        next_start = nxt["start"] if nxt is not None else None
        g = _gap_for(gaps, w0, s_last, next_start, now)
        disc_ts = None
        reason = source = None
        code = None
        w_on = False
        link_note = None
        if wd_ts is not None:
            disc_ts, code, source = wd_ts, "wifi", "pi"
        else:
            boot = _boot_evidence(nxt)
            if boot is None and _sleep_in(s):
                boot = {"kind": "sleep"}
            if boot is None and g is not None and g.get("prev_boot_id") and g.get("boot_id"):
                if g.get("prev_boot_id") != g.get("boot_id"):
                    boot = {"kind": "boot", "power_loss": g.get("power_loss")}
                else:
                    boot = {"kind": "same_boot"}
            if boot is None and nxt is not None:
                # boot evidence can arrive with the reconnect session's first events; also accept a pi_boot a bit later
                for sj in sessions[i + 1:i + 3]:
                    b2 = _boot_evidence(sj)
                    if b2 and b2.get("kind") == "boot" and sj["start"] - (next_start or sj["start"]) <= REBOOT_NEAR:
                        boot = b2
                        break
            if ongoing:
                w_on = True
            elif is_last and daemon_connected:
                # daemon link is up: the session is still connected even if it is not flagged ongoing
                w_on = True
            if w_on:
                code, source = "online", "server"
            elif boot is not None and boot.get("kind") in ("boot", "sleep"):
                if boot.get("kind") == "sleep":
                    code = "power_loss"
                elif boot.get("power_loss") is False or boot.get("clean") is True:
                    code = "clean_reboot"
                elif boot.get("power_loss") is True:
                    code = "power_loss"
                else:
                    code = "reboot"
                source = "pi" if boot.get("kind") != "boot" or boot.get("power_loss") is not None or nxt is None else "server"
                if g is not None and not g.get("open"):
                    source = source or "server"
            if not w_on and code is None:
                if is_last and daemon_connected is False:
                    code = None  # inferred below
                elif nxt is not None:
                    code = None
            # disconnect time
            if not w_on:
                if g is not None:
                    disc_ts = _f(g.get("offline_ts"))
                if disc_ts is None:
                    disc_ts = s_last
                if code is None:
                    if boot is not None and boot.get("kind") in ("daemon_restart", "same_boot"):
                        code, source = "server_link", "server"
                    elif is_last and daemon_connected is False or (nxt is not None):
                        tr_state = res.get("transfer_span_state")
                        active = tr_state == "running" or (t0 is not None and t1 is not None and disc_ts is not None
                                                        and t1 >= disc_ts - 90 and tr_state != "done")
                        if t0 is not None and tr_state == "running":
                            active = True
                        if active and res.get("outcome") not in ("failed",):
                            code = "inferred_active"
                        elif t0 is None:
                            code = "inferred_idle"
                        elif tr_state == "done" and res.get("outcome") == "success":
                            code = "inferred_done"
                        elif res.get("outcome") in ("failed", "pending") or tr_state == "failed":
                            code = "inferred_failed"
                        else:
                            code = "inferred_done" if tr_state == "done" else "inferred_idle"
                        source = "server"
                        if nxt is not None and boot is None and code == "inferred_idle":
                            # reconnected, but nothing told us why the previous link ended
                            code = "reconnected"
                    else:
                        code, source = "ended", "server"
        if w_on:
            w_end = now
        else:
            w_end = disc_ts if disc_ts is not None else s_last
            if w_end < w0:
                w_end = w0
        res.update({
            "wifi_start_ts": w0,
            "wifi_end_ts": None if w_on else w_end,
            "wifi_duration_sec": max(0, int(round(w_end - w0))),
            "wifi_ongoing": bool(w_on),
            "disconnect_ts": None if w_on else disc_ts,
            "disconnect_reason_code": code,
            "disconnect_reason": DISC_ZH.get(code, DISC_ZH["ended"]),
            "disconnect_source": source,
            "disconnect_confirmed": source == "pi" or code in ("wifi", "power_loss", "clean_reboot", "reboot"),
        })
        if (nxt is not None and code in ("inferred_done", "inferred_failed", "inferred_idle", "inferred_active")
                and disc_ts is not None and nxt["start"] > disc_ts + 1):
            res["disconnect_reason"] = {
                "inferred_done": "傳輸結束後離線，之後已重新連線（斷線原因未確認）",
                "inferred_failed": "傳輸中斷後離線，之後已重新連線（斷線原因未確認）",
                "inferred_active": "連線中斷，之後已重新連線（原因未確認）",
                "inferred_idle": "離線後已重新連線（斷線原因未確認）",
            }[code]
        if s.get("wifi_recovered_after"):
            res["wifi_blip"] = True
        if wd_ev is not None:
            det = _ev_reason(wd_ev)
            if det:
                res["disconnect_detail"] = det[:200]
        if s.get("backfill_wifi_down"):
            res["disconnect_backfilled"] = True
        if link_note:
            res["disconnect_note"] = link_note
    return results


# ---------------------------------------------------------------------------------------------
# Wi-Fi drop with nothing to transfer is a normal end; per-stage connection spans for the timeline.
# ---------------------------------------------------------------------------------------------

WIFI_IDLE_TITLE = "無檔案待傳"


def _wifi_drop_idle(s, res):
    """True when a connected session ended by a Wi-Fi drop without any transfer being interrupted.

    The Wi-Fi link coming up and later dropping (car moved away) is not a connection failure when
    no transfer was started or interrupted. Genuine failures stay failures: Wi-Fi never connected,
    rsync failures, or a transfer that was running / interrupted.
    """
    if res.get("ongoing") or res.get("outcome") != "failed":
        return False
    if res.get("failed_stage") not in ("wifi", "tailscale", "nas"):
        return False
    tr = res.get("transfer") or {}
    if int(tr.get("files") or 0) > 0 or int(tr.get("bytes") or 0) > 0:
        return False
    if res.get("transfer_span_state") not in (None, "none"):
        return False
    evs = s["events"]
    if s["nas"] or any((e.get("step") or "").startswith("rsync_") for e in evs):
        return False
    if any(lb in ("push-start", "push-finish") for _, lb in s.get("smarks") or []):
        return False
    wd, _ = _final_wifi_down(s)
    if wd is None and res.get("disconnect_reason_code") != "wifi":
        return False
    connected = any((e.get("step") or "") in CONNECT_STEPS for e in evs)
    if not connected:
        for e in evs:
            st = e.get("step") or ""
            txt = (str(e.get("error") or "") + " " + str(e.get("detail") or "")).lower()
            if st == "wifi_disconnected" or (st == "error" and e.get("failed_step") == "ssid_connected"
                                             and "disconnect" in txt):
                connected = True
                break
    return connected


def _stage_up_down(e, stage):
    """('up'|'down'|None) for Tailscale / Server link from one raw event."""
    st = e.get("step") or ""
    fs = e.get("failed_step") or ""
    if stage == "tailscale":
        if st in ("tailscale_connected", "nas_connected"):
            return "up"
        if st == "tailscale_disconnected" or (st == "error" and fs == "tailscale_connected"):
            return "down"
    else:
        if st == "nas_connected":
            return "up"
        if st == "nas_disconnected" or (st == "error" and fs == "nas_connected"):
            return "down"
        if st == "tailscale_disconnected" or (st == "error" and fs == "tailscale_connected"):
            return "down"
    if _is_wifi_down(e) or st in ("pi_sleep", "power_off"):
        return "down"
    return None


LINK_GAP_MERGE = 90      # heartbeat flaps shorter than this are drawn as one continuous connection
SERVER_EVIDENCE_MARKS = ("connect", "push-start", "push-finish", "reachable")


def _link_segments(s, res, stage, axis0, axis1):
    """Connected intervals [(start, end)] of Tailscale / Server within the session."""
    evs = sorted(s["events"], key=_ev_t)
    trans = [(_ev_t(e), _stage_up_down(e, stage)) for e in evs]
    trans = [(t, k) for t, k in trans if k]
    evidence = [t for t, k in trans if k == "up"]
    if stage == "server":
        for ns in s["nas"]:
            for c in ns.get("conns") or []:
                k = str(c.get("kind") or "")
                if k.startswith("mark:") and k[5:] in SERVER_EVIDENCE_MARKS and _f(c.get("start")) is not None:
                    evidence.append(_f(c["start"]))
                elif k in ("rsync", "rsync-plan") and _f(c.get("start")) is not None:
                    evidence.append(_f(c["start"]))
        for mt, lb in s.get("smarks") or []:
            if lb in SERVER_EVIDENCE_MARKS:
                evidence.append(mt)
        # an rsync transfer proves the Server link while it ran
        if res.get("transfer_start_ts"):
            evidence.append(res["transfer_start_ts"])
    evidence = sorted(t for t in evidence if axis0 - 5 <= t <= axis1 + 5)
    status = (res.get("tailscale") if stage == "tailscale" else res.get("nas") or {}).get("status")
    stage_disc = "tailscale_disconnected" if stage == "tailscale" else "nas_disconnected"
    downs = [t for t, k in trans if k == "down"]
    implied = status == "ok" or any((e.get("step") or "") == stage_disc for e in evs) or (stage == "tailscale" and any(
        "tailscale still connected" in str(e.get("detail") or "").lower() for e in evs))
    if not evidence and not downs:
        return [(axis0, axis1)] if implied else []
    if not evidence and not implied:
        return []
    # walk: explicit up/down transitions plus Server evidence points (which imply the link was up)
    points = sorted([(t, k) for t, k in trans] + [(t, "up") for t in evidence], key=lambda x: (x[0], 0 if x[1] == "down" else 1))
    first_down = min(downs) if downs else None
    first_up = min(evidence) if evidence else None
    segs = []
    if first_down is not None and (first_up is None or first_down < first_up - 0.5) and implied:
        # link was up before its first recorded drop (connected earlier, milestone not logged here)
        state, start = True, axis0
    else:
        state, start = False, None
    for t, k in points:
        if t < axis0 - 1:
            if k == "up":
                state, start = True, axis0
            continue
        t = min(t, axis1)
        if k == "up":
            if not state:
                state, start = True, t
        elif state:
            state = False
            segs.append((start, max(start, t)))
    if state:
        segs.append((start, max(start, axis1)))
    merged = []
    for a, b in segs:
        a, b = max(axis0, a), min(axis1, b)
        if b - a < 1 and merged:
            continue
        if merged and a - merged[-1][1] <= LINK_GAP_MERGE:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        elif b - a >= 1 or not merged:
            merged.append((a, b))
    return merged


def _add_stage_spans(sessions, results, now):
    """Attach timeline axis and per-stage spans (Wi-Fi / Tailscale / Server / rsync) to each result."""
    for s, res in zip(sessions, results):
        _fill_stage_spans(s, res, now)
        if _wifi_drop_idle(s, res):
            res["_pre_idle"] = {k: res.get(k) for k in ("outcome", "status_title", "status_kind", "failed_stage",
                                                     "failed_stage_label", "failure_reason")}
            res["_pre_idle"]["_stages"] = {k: (res[k].get("status") if isinstance(res.get(k), dict) else None)
                                          for k in ("wifi", "tailscale", "nas")}
            res["_pre_idle"]["_summary"] = (res.get("transfer") or {}).get("summary")
            res.update({"outcome": "success", "status_title": WIFI_IDLE_TITLE, "status_kind": "ok",
                        "failed_stage": None, "failed_stage_label": None, "failure_reason": None,
                        "wifi_drop_idle": True})
            for k in ("wifi", "tailscale", "nas"):
                if isinstance(res.get(k), dict) and res[k].get("status") == "fail":
                    res[k]["status"] = "ok" if k == "wifi" else "none"
            if (res.get("transfer") or {}).get("summary") in ("未開始", "未傳輸"):
                res["transfer"]["summary"] = "無檔案待傳"


def _fill_stage_spans(s, res, now):
        ongoing = bool(res.get("ongoing"))
        w0 = res.get("wifi_start_ts") or res["start_ts"]
        axis0 = min(res["start_ts"], w0)
        ends = [res.get("end_ts") or res.get("last_ts") or axis0, res.get("wifi_end_ts") or 0,
                res.get("transfer_end_ts") or 0]
        if res.get("wifi_ongoing") or ongoing:
            ends.append(now)
        axis1 = max(ends)
        if axis1 <= axis0:
            axis1 = axis0 + 1
        wifi_up = (res.get("wifi") or {}).get("status") == "ok" or bool((res.get("wifi") or {}).get("ssid")) \
            or any((e.get("step") or "") in CONNECT_STEPS for e in s["events"])
        w_end = now if res.get("wifi_ongoing") else (res.get("wifi_end_ts") or axis1)
        spans = {"wifi": {"segments": [[w0, max(w0, min(axis1, w_end))]] if wifi_up else [],
                          "ongoing": bool(res.get("wifi_ongoing")),
                          "state": "ok" if wifi_up else ("fail" if (res.get("wifi") or {}).get("status") == "fail" else "none")}}
        link_end = now if res.get("wifi_ongoing") else min(axis1, w_end)
        for stage in ("tailscale", "server"):
            segs = _link_segments(s, res, stage, axis0, link_end)
            stt = (res.get("tailscale") if stage == "tailscale" else res.get("nas") or {}).get("status")
            spans[stage] = {"segments": [[a, b] for a, b in segs],
                            "ongoing": bool(res.get("wifi_ongoing")) and bool(segs) and segs[-1][1] >= link_end - 1,
                            "state": "ok" if segs else ("fail" if stt == "fail" else "none")}
        t0 = res.get("transfer_start_ts")
        tst = res.get("transfer_span_state")
        if t0 and tst != "none" and not (int((res.get("transfer") or {}).get("files") or 0) == 0 and tst == "done"):
            t1 = now if res.get("transfer_ongoing") else (res.get("transfer_end_ts") or t0)
            spans["rsync"] = {"segments": [[t0, max(t0, t1)]], "ongoing": bool(res.get("transfer_ongoing")),
                              "state": tst}
        else:
            spans["rsync"] = {"segments": [], "ongoing": False, "state": "none"}
        res["timeline_start_ts"] = axis0
        res["timeline_end_ts"] = axis1
        res["stage_spans"] = spans


# ---------------------------------------------------------------------------------------------
# Explicit pending-file list reported by the Pi (upload plan, pushed before rsync; an empty plan
# means the Pi scanned and found 0 files to archive). The Server only updates a session's pending
# info after such a report; a session that failed before reporting keeps its failure.
# ---------------------------------------------------------------------------------------------

def _plans_from_data(data):
    """All plans pushed by the Pi: data['plans_all'] (preferred) or plans attached to NAS sessions."""
    data = data or {}
    if isinstance(data.get("plans_all"), list):
        return data["plans_all"]
    return None


def _plan_pending_count(p):
    """Files in a plan that still need data (kinds N/U); T = timestamp-only, already on the Server."""
    n = 0
    for e in p.get("files") or []:
        try:
            kind = e[2]
        except (IndexError, TypeError):
            continue
        if kind in ("N", "U"):
            n += 1
    return n


PENDING_EVENT_CATEGORIES = ("SavedClips", "SentryClips", "TrackClips", "RecentClips")


def _pending_event_key(name):
    """Event folder of a pending file: <Category>/<EventDir>, e.g. SentryClips/2026-12-25_00-31-10 or
    RecentClips/RecentPick_2026-12-24_2355_2357. Files directly inside a category folder (loose RecentClips)
    are grouped by that folder. Returns None when the path is not inside a known clip category."""
    if not isinstance(name, str):
        return None
    parts = [x for x in name.replace("\\", "/").split("/") if x not in ("", ".")]
    if len(parts) >= 3 and parts[-3] in PENDING_EVENT_CATEGORIES:
        return parts[-3] + "/" + parts[-2]
    if len(parts) == 2 and parts[0] in PENDING_EVENT_CATEGORIES:
        return parts[0]
    return None


def _plan_pending_events(p):
    """Distinct events among the files of a plan that still need data (kinds N/U), or None when the plan
    has no usable path list or some pending file cannot be mapped to an event (never guess)."""
    files = p.get("files") if isinstance(p, dict) else None
    if not isinstance(files, (list, tuple)):
        return None
    events = set()
    for e in files:
        try:
            name, kind = e[0], e[2]
        except (IndexError, TypeError, KeyError):
            return None
        if kind not in ("N", "U"):
            continue
        k = _pending_event_key(name)
        if k is None:
            return None
        events.add(k)
    return len(events)


def _plan_ts(p):
    created = _f(p.get("created"))
    received = _f(p.get("received"))
    if created is not None and created > 0:
        if received is None or abs(created - received) <= 3600:
            return created
    return received if received is not None else created


def _session_reached_server_for_plan(s):
    if s.get("nas") or s.get("marks"):
        return True
    for e in s.get("events") or []:
        if (e.get("step") or "") in ("nas_connected", "rsync_start", "rsync_ok", "rsync_fail"):
            return True
    return False


def _attach_reported_plans(sessions, plans, now, gap):
    for s in sessions:
        s["reported_plans"] = []
    if not plans or not sessions:
        return
    seen_keys = set()
    ps = []
    for p in plans:
        t = _plan_ts(p)
        if t is None:
            continue
        dedup_k = (p.get("id"), p.get("created"), p.get("received"))
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)
        ps.append((t, p))
    ps.sort(key=lambda x: x[0])
    n = len(sessions)
    # Build strictly non-overlapping windows so each plan belongs to at most one session.
    windows = []
    for i, s in enumerate(sessions):
        if i == 0:
            lo = s["start"] - 30.0
        else:
            prev_last = sessions[i - 1]["last"]
            lo = min(s["start"], max(prev_last + 1.0, s["start"] - 30.0))
        windows.append([lo, None])
    for i in range(n):
        if i + 1 < n:
            windows[i][1] = windows[i + 1][0]
        else:
            windows[i][1] = max(now, sessions[i]["last"]) + 5.0
    id_map = {}
    for i, s in enumerate(sessions):
        sid = s.get("session_id") or ("s%d" % int(s["start"]))
        id_map[sid] = i
    for t, p in ps:
        target = None
        explicit_sid = p.get("session_id")
        if explicit_sid and explicit_sid in id_map:
            target = id_map[explicit_sid]
        else:
            for i, (lo, hi) in enumerate(windows):
                in_win = (lo <= t < hi) if (i + 1 < n) else (lo <= t <= hi)
                if not in_win:
                    continue
                if t < sessions[i]["start"] and not _session_reached_server_for_plan(sessions[i]):
                    continue
                target = i
                break
        if target is not None:
            sessions[target]["reported_plans"].append((t, p))


PENDING_UNREPORTED_TITLE = "未回報待傳清單"
ZERO_PENDING_LIVE_TITLE = "無待傳檔案"


def _apply_pending_report(s, res):
    rp = s.get("reported_plans") or []
    tr = res.setdefault("transfer", {})
    pre = res.pop("_pre_idle", None)
    if not rp:
        res["pending_reported"] = False
        # Without an explicit plan the Server cannot confirm "nothing to send".
        if res.get("wifi_drop_idle"):
            # restore the failure classification that the idle Wi-Fi drop rule replaced
            prev = pre
            if prev:
                stages = prev.pop("_stages", {})
                summ = prev.pop("_summary", None)
                res.update(prev)
                for k, v in stages.items():
                    if v is not None and isinstance(res.get(k), dict):
                        res[k]["status"] = v
                if summ is not None:
                    res["transfer"]["summary"] = summ
            res["wifi_drop_idle"] = False
        return
    t, p = rp[-1]
    cnt = _plan_pending_count(p)
    res["pending_reported"] = True
    res["pending_reported_files"] = cnt
    res["pending_reported_at"] = t
    res["pending_reports"] = len(rp)
    ev_cnt = _plan_pending_events(p)
    if ev_cnt is not None:
        res["pending_reported_events"] = ev_cnt
    if tr.get("planned_files") is None and cnt > 0:
        tr["planned_files"] = cnt
    if cnt != 0 or int(tr.get("files") or 0) > 0:
        return
    # explicit 0 pending files
    if res.get("failed_stage") in ("rsync", "tailscale", "nas", "transfer"):
        return
    if res.get("outcome") == "failed":
        res.update({"outcome": "success", "status_title": "無檔案待傳", "status_kind": "ok",
                    "failed_stage": None, "failed_stage_label": None, "failure_reason": None})
    if res.get("ongoing"):
        if res.get("status_title") == "連線中":
            res["status_title"] = ZERO_PENDING_LIVE_TITLE
    elif res.get("outcome") in ("success", "ended"):
        res.update({"outcome": "success", "status_title": "無檔案待傳", "status_kind": "ok"})
    if tr.get("summary") in ("未開始", "未傳輸", None, ""):
        tr["summary"] = "無檔案待傳"
    tr["state"] = "none"


def _merge_sentry_continuations(sessions):
    """Sentry Mode off can be sent long after the last transfer event while the Pi is still connected.
    If the previous connection session did not end (no Wi-Fi disconnect / sleep) and the next session
    starts with a Sentry event, both belong to the same connection."""
    out = []
    for s in sessions:
        evs = sorted(s["events"], key=lambda e: _f(e.get("ts_epoch"), 0))
        starts_sentry = bool(evs) and str(evs[0].get("step") or "").startswith("sentry_") and not s["nas"]
        if starts_sentry and out:
            prev = out[-1]
            ended = prev.get("closed") or prev.get("boundary") == "sleep" or \
                any(_disc_kind(e) for e in prev["events"])
            if not ended:
                prev["events"].extend(s["events"])
                prev["nas"].extend(s["nas"])
                prev["marks"].extend(s.get("marks") or [])
                for k in ("closed", "boundary", "ended_kind", "ended_at"):
                    if k in s:
                        prev[k] = s[k]
                prev["last"] = max(prev["last"], s["last"])
                continue
        out.append(s)
    return out


# ---------------------------------------------------------------------------------------------
# Persisted connection sessions (connection_sessions table in control.db).
#
# Raw inputs (Pi connectivity events, Server rsync sessions, plans, marks, presence gaps) are kept in a
# session source archive that is never pruned with connectivity_events. Sessions are rebuilt from that
# archive only when an input changed (signature), then upserted into connection_sessions. Page loads with
# unchanged inputs read the stored rows directly. Stored rows are merged so a poorer rebuild (e.g. raw
# events pruned before they were archived) never erases richer persisted details.
# ---------------------------------------------------------------------------------------------

def _ev_key(e):
    if e.get("id"):
        return "id:" + str(e["id"])
    return "k:%s:%s:%s:%s" % (e.get("ts_epoch"), e.get("seq"), e.get("step"), e.get("ssid"))


def _nas_key(ns):
    return "n:%.3f" % _f(ns.get("start"), 0.0)


def _plan_key(p):
    return "p:%s:%s" % (p.get("id"), p.get("received"))


def _gap_key(g):
    return "g:%s:%s" % (g.get("offline_ts"), g.get("online_ts"))


def _jsonable(x):
    import json
    return json.loads(json.dumps(x, ensure_ascii=False, default=str))


SESSION_SCHEMA_VERSION = 2


def _source_members(source):
    """Stable input identities, not the time span or totals of a derived session."""
    source = source or {}
    return ({("event", _ev_key(e)) for e in source.get("events") or []}
            | {("nas", _nas_key(s)) for s in source.get("nas") or []})


def _merge_sources(ctrl, data, gaps, stored=None):
    """Union archived inputs with current inputs; current version wins for the same key (e.g. running transfer)."""
    src = ctrl.get_session_sources() or {}
    events = {}
    # Each persisted row is also an archive. Recover its inputs before rebuilding,
    # even when the raw retention window or global archive has been cleared.
    for row in stored or []:
        for e in (row.get("source") or {}).get("events") or []:
            events[_ev_key(e)] = e
    for e in src.get("events") or []:
        events[_ev_key(e)] = e
    for e in ctrl.get_connection_event_archive() or []:
        events[_ev_key(e)] = e
    for e in ctrl.list_all_connectivity_events() or []:
        events[_ev_key(e)] = e
    nas = {}
    for row in stored or []:
        for ns in (row.get("source") or {}).get("nas") or []:
            nas[_nas_key(ns)] = ns
    for ns in src.get("nas") or []:
        nas[_nas_key(ns)] = ns
    for ns in (data or {}).get("sessions") or []:
        if _f(ns.get("start")) is not None:
            nas[_nas_key(ns)] = _jsonable(ns)
    plans = {}
    for row in stored or []:
        for p in (row.get("source") or {}).get("plans") or []:
            plans[_plan_key(p)] = p
    for p in src.get("plans") or []:
        plans[_plan_key(p)] = p
    cur_plans = _plans_from_data(data)
    for p in cur_plans or []:
        plans[_plan_key(p)] = _jsonable(p)
    gp = {}
    for g in src.get("gaps") or []:
        gp[_gap_key(g)] = g
    for g in gaps or []:
        gp[_gap_key(g)] = _jsonable(g)
    marks = dict(src.get("marks") or {})
    for k, v in ((data or {}).get("marks") or {}).items():
        if v is not None:
            marks[k] = v
    out = dict(events=sorted(events.values(), key=lambda e: (_f(e.get("ts_epoch"), 0), e.get("seq") or 0)),
               nas=sorted(nas.values(), key=lambda s: _f(s.get("start"), 0)),
               plans=sorted(plans.values(), key=lambda p: _f(p.get("received"), _f(p.get("created"), 0))),
               gaps=sorted(gp.values(), key=lambda g: _f(g.get("offline_ts"), 0)),
               marks=marks,
               plans_known=bool(src.get("plans_known")) or cur_plans is not None or bool(plans))
    return out


def _sources_sig(src, dc, ds):
    import hashlib, json
    ds = ds or {}
    live = {k: ds.get(k) for k in ("current_ssid", "signal_dbm", "tailscale_online", "upload_state",
                                   "tailscale_path", "tailscale_path_derp")} if dc else {
        "last_seen": ds.get("last_seen"), "boot_id": ds.get("boot_id")
    }
    blob = json.dumps([SESSION_SCHEMA_VERSION, src.get("events"), src.get("nas"), src.get("plans"),
                       src.get("gaps"), src.get("marks"), src.get("plans_known"), dc, live],
                      sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _span(p):
    a = _f(p.get("start_ts"), 0.0)
    b = _f(p.get("last_ts"), None)
    if b is None:
        b = _f(p.get("end_ts"), a)
    return a, max(a, b)


def _overlap(p, q):
    a0, a1 = _span(p)
    b0, b1 = _span(q)
    if abs(a0 - b0) <= 2:
        return 1e9 - abs(a0 - b0)
    lo, hi = max(a0, b0), min(a1, b1)
    if hi >= lo and (hi > lo or (a0 <= b0 <= a1) or (b0 <= a0 <= b1)):
        return (hi - lo) + 1.0
    return 0.0


def _pi_events(p):
    return sum(1 for e in (p or {}).get("events") or [] if e.get("source") == "pi")


def _richness(p):
    w = (p or {}).get("wifi") or {}
    score = _pi_events(p)
    if w.get("ssid"):
        score += 1000
    if w.get("rssi_dbm") is not None:
        score += 100
    return score


_KEEP_IF_MISSING = ("pending_reported_files", "pending_reported_events", "pending_reported_at", "pending_reports")


def _merge_payload(old, new):
    """Combine a persisted payload with a freshly rebuilt one without losing richer stored details."""
    if not old:
        return new
    if not new:
        return old
    if _richness(new) >= _richness(old):
        base, other = dict(new), old
    else:
        base, other = dict(old), new
    bw = dict(base.get("wifi") or {})
    ow = other.get("wifi") or {}
    for k in ("ssid", "rssi_dbm", "rssi_min"):
        if bw.get(k) in (None, "") and ow.get(k) not in (None, ""):
            bw[k] = ow[k]
    base["wifi"] = bw
    # transfer totals: keep the larger recorded transfer (rsync logs may rotate)
    bt = dict(base.get("transfer") or {})
    ot = other.get("transfer") or {}
    if int(ot.get("bytes") or 0) > int(bt.get("bytes") or 0) or int(ot.get("files") or 0) > int(bt.get("files") or 0):
        for k in ("files", "bytes", "summary", "state", "avg_bps", "nas_sessions", "statuses"):
            if k in ot:
                bt[k] = ot[k]
        for k in ("transfer_start_ts", "transfer_end_ts", "transfer_duration_sec", "transfer_span_state"):
            if other.get(k) is not None:
                base[k] = other[k]
    base["transfer"] = bt
    # pending report: a stored explicit report is never lost
    if other.get("pending_reported") and not base.get("pending_reported"):
        for k in _KEEP_IF_MISSING + ("pending_reported",):
            if k in other:
                base[k] = other[k]
    elif base.get("pending_reported"):
        for k in _KEEP_IF_MISSING:
            if base.get(k) is None and other.get(k) is not None and other.get("pending_reported"):
                base[k] = other[k]
    # confirmed disconnect reason beats an inferred / unknown one
    if other.get("disconnect_confirmed") and not base.get("disconnect_confirmed") and not base.get("ongoing"):
        for k in ("disconnect_reason_code", "disconnect_reason", "disconnect_source", "disconnect_confirmed",
                  "disconnect_ts", "disconnect_detail", "disconnect_backfilled"):
            if k in other:
                base[k] = other[k]
    if _pi_events(other) > _pi_events(base):
        base["events"] = other.get("events")
    return base



def _session_activity_end(p):
    end = _f(p.get("end_ts"), None)
    last = _f(p.get("last_ts"), None)
    start = _f(p.get("start_ts"), 0.0)
    vals = [v for v in (end, last) if v is not None]
    return max(vals) if vals else start


def _close_stale_payload(p, end_ts, now):
    """Mark one persisted session ended and clear live-only flags."""
    p = dict(p)
    start = _f(p.get("start_ts"), end_ts)
    end_ts = max(start, float(end_ts))
    p["ongoing"] = False
    p["end_ts"] = end_ts
    last = _f(p.get("last_ts"), None)
    if last is None or last > end_ts + 1:
        p["last_ts"] = end_ts
    p["duration_sec"] = max(0, int(round(end_ts - start)))
    w0 = _f(p.get("wifi_start_ts"), start)
    w_end = _f(p.get("disconnect_ts"), None)
    if w_end is None or w_end < w0:
        w_end = _f(p.get("wifi_end_ts"), None)
    if w_end is None or w_end < w0:
        w_end = end_ts
    if end_ts >= w0:
        w_end = min(max(w0, w_end), end_ts)
    else:
        w_end = max(w0, w_end)
    p["wifi_ongoing"] = False
    p["wifi_end_ts"] = w_end
    p["wifi_duration_sec"] = max(0, int(round(w_end - w0)))
    tr = dict(p.get("transfer") or {})
    p["transfer"] = tr
    statuses = tr.get("statuses") or []
    was_running = bool(
        p.get("transfer_ongoing")
        or p.get("transfer_span_state") == "running"
        or ("running" in statuses)
    )
    completion_confirmed = bool(tr.get("completion_confirmed"))
    if p.get("transfer_ongoing") and p.get("transfer_start_ts") is not None and p.get("transfer_end_ts") is None:
        p["transfer_end_ts"] = end_ts
        p["transfer_duration_sec"] = max(0, int(round(end_ts - _f(p.get("transfer_start_ts"), end_ts))))
    if p.get("transfer_span_state") == "running":
        p["transfer_span_state"] = "done" if completion_confirmed else "failed"
    p["transfer_ongoing"] = False
    if p.get("disconnect_reason_code") == "online" or p.get("disconnect_reason") == "仍在線":
        p["disconnect_reason_code"] = "ended"
        p["disconnect_reason"] = DISC_ZH["ended"]
        p["disconnect_source"] = p.get("disconnect_source") or "server"
        if p.get("disconnect_ts") is None:
            p["disconnect_ts"] = end_ts
    if p.get("end_reason_code") == "ongoing" or p.get("end_reason") == "連線中":
        p["end_reason"] = "已結束"
        p["end_reason_code"] = "ended"
        p["end_reason_kind"] = "off"
    files = int(tr.get("files") or 0)
    if p.get("outcome") == "live" or p.get("status_title") in ("傳輸中", "連線中"):
        if p.get("failed_stage"):
            pass
        elif was_running and not completion_confirmed:
            p.update({
                "outcome": "failed",
                "status_title": "傳輸中斷",
                "status_kind": "bad",
                "failed_stage": "transfer",
                "failed_stage_label": STAGE_ZH["transfer"],
                "failure_reason": p.get("failure_reason") or "傳輸中斷（連線中斷時仍在傳輸）",
            })
            p["end_reason"], p["end_reason_kind"], p["end_reason_code"] = REASON["interrupted"]
        elif completion_confirmed or (files > 0 and statuses and all(st == "ok" for st in statuses)):
            p.update({"outcome": "success",
                      "status_title": "傳輸完成" if files > 0 else "無檔案待傳",
                      "status_kind": "ok"})
        elif p.get("pending_reported") and int(p.get("pending_reported_files") or 0) == 0 and files == 0:
            p.update({"outcome": "success", "status_title": "無檔案待傳", "status_kind": "ok"})
        else:
            p.update({"outcome": "ended", "status_title": "已結束", "status_kind": "off"})
            if files == 0 and tr.get("summary") == "無檔案待傳" and not p.get("pending_reported"):
                tr["summary"] = "未傳輸"
    spans = p.get("stage_spans")
    if isinstance(spans, dict):
        spans = dict((k, dict(v) if isinstance(v, dict) else v) for k, v in spans.items())
        for v in spans.values():
            if not isinstance(v, dict):
                continue
            v["ongoing"] = False
            segs = []
            for seg in v.get("segments") or []:
                if isinstance(seg, (list, tuple)) and len(seg) == 2:
                    a = _f(seg[0], start)
                    b = _f(seg[1], end_ts)
                    segs.append([a, min(b, max(a, end_ts))])
                else:
                    segs.append(seg)
            v["segments"] = segs
        p["stage_spans"] = spans
    tl_end = _f(p.get("timeline_end_ts"), None)
    if tl_end is None or tl_end > end_ts + 1:
        p["timeline_end_ts"] = max(start, end_ts)
    return p


def _enforce_closed_sessions(payloads, daemon_connected, now):
    """Single-Pi invariant: only the newest session may stay live, and only while the daemon is online.

    Sync keeps stored sessions that a later rebuild no longer produces, so an earlier session can
    remain ongoing / wifi_ongoing after newer sessions have started and ended. An ended session
    must not keep wifi_ongoing or transfer_ongoing either.
    Returns (payloads, changed ids).
    """
    items = [dict(p) for p in payloads]
    if not items:
        return items, set()
    order = sorted(range(len(items)), key=lambda i: (
        _f(items[i].get("start_ts"), 0), str(items[i].get("session_id") or items[i].get("id") or "")))
    newest = order[-1]
    changed = set()
    for pos, i in enumerate(order):
        p = items[i]
        start = _f(p.get("start_ts"), 0.0)
        activity_end = _session_activity_end(p)
        later_start = None
        for j in order[pos + 1:]:
            st = _f(items[j].get("start_ts"), 0.0)
            if st > start + 2 and st > activity_end + 2:
                later_start = st
                break
        superseded = later_start is not None
        ongoing = bool(p.get("ongoing"))
        open_end = p.get("end_ts") is None
        wifi_on = bool(p.get("wifi_ongoing"))
        tr_on = bool(p.get("transfer_ongoing"))
        live_title = p.get("status_title") in ("傳輸中", "連線中") or p.get("outcome") == "live"
        close = False
        if superseded and (ongoing or open_end or wifi_on or tr_on or live_title):
            close = True
        elif i == newest and daemon_connected is False and (ongoing or open_end):
            close = True
        elif (not ongoing) and (wifi_on or tr_on or (live_title and not open_end)):
            close = True
        if not close:
            continue
        end_ts = _f(p.get("end_ts"), None)
        if end_ts is None:
            end_ts = _f(p.get("last_ts"), start)
        if later_start is not None and end_ts > later_start:
            end_ts = later_start
        if end_ts < start:
            end_ts = start
        fixed = _close_stale_payload(p, end_ts, now)
        sid = fixed.get("session_id") or fixed.get("id")
        items[i] = fixed
        if sid:
            changed.add(sid)
    return items, changed


def _persist_closed_sessions(ctrl, payloads, changed):
    if not changed or ctrl is None or not hasattr(ctrl, "upsert_connection_sessions"):
        return
    stored = dict((r["session_id"], r) for r in ctrl.list_connection_sessions())
    records = []
    for p in payloads:
        sid = p.get("session_id") or p.get("id")
        if sid not in changed or sid not in stored:
            continue
        p = dict(p)
        p["session_id"] = sid
        records.append(dict(session_id=sid, payload=p, source=stored[sid].get("source") or {}))
    if records:
        ctrl.upsert_connection_sessions(records)


def _refresh_live(p, now):
    p = dict(p)
    if not p.get("ongoing"):
        # An ended session is never still connecting or transferring.
        if p.get("wifi_ongoing"):
            p["wifi_ongoing"] = False
        if p.get("transfer_ongoing"):
            p["transfer_ongoing"] = False
    if p.get("ongoing"):
        st = _f(p.get("start_ts"), now)
        p["duration_sec"] = max(0, int(round(now - st)))
        if p.get("wifi_ongoing") and p.get("wifi_start_ts") is not None:
            p["wifi_duration_sec"] = max(0, int(round(now - _f(p["wifi_start_ts"], now))))
        if p.get("transfer_ongoing") and p.get("transfer_start_ts") is not None:
            p["transfer_duration_sec"] = max(0, int(round(now - _f(p["transfer_start_ts"], now))))
    return p


def _assign_sources(src, sessions_sorted):
    """Slice archived inputs per session window (for source_json bookkeeping)."""
    out = []
    n = len(sessions_sorted)
    for i, p in enumerate(sessions_sorted):
        lo = _f(p.get("start_ts"), 0) - 5
        hi = _f(sessions_sorted[i + 1].get("start_ts"), 1e18) - 5 if i + 1 < n else 1e18
        out.append({
            "events": [e for e in src["events"] if lo <= _f(e.get("ts_epoch"), 0) < hi],
            "nas": [s for s in src["nas"] if lo <= _f(s.get("start"), 0) < hi],
        })
    return out


def make_session_summary(payload):
    if not isinstance(payload, dict):
        return {}
    s = {k: v for k, v in payload.items() if k != "events"}
    s["event_count"] = len(payload.get("events") or [])
    return s


def _fast_inputs_sig(meta, data, dc, ds):
    import hashlib, json
    ds = ds or {}
    live = {k: ds.get(k) for k in ("current_ssid", "signal_dbm", "tailscale_online", "upload_state",
                                   "tailscale_path", "tailscale_path_derp")} if dc else {
        "last_seen": ds.get("last_seen"), "boot_id": ds.get("boot_id")
    }
    nas_digest = [
        ns for ns in ((data or {}).get("sessions") or [])
        if _f(ns.get("start")) is not None
    ]
    cur_plans = _plans_from_data(data)
    marks_digest = sorted(
        (k, v) for k, v in ((data or {}).get("marks") or {}).items() if v is not None
    )
    blob = json.dumps([SESSION_SCHEMA_VERSION, meta, nas_digest, cur_plans, marks_digest, dc, live],
                      sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _source_keys(src_obj):
    keys = set()
    if not isinstance(src_obj, dict):
        return keys
    for e in src_obj.get("events") or []:
        keys.add(_ev_key(e))
    for ns in src_obj.get("nas") or []:
        keys.add(_nas_key(ns))
    return keys


def _meta_inputs_equal(a, b):
    if a is None or b is None:
        return True
    for k in ("ev_count", "ev_max_id", "ev_max_ts", "gaps_sig", "archive_rev", "sync_rev"):
        if a.get(k) != b.get(k):
            return False
    return True


def _reconcile_stored_sessions(ctrl, daemon_connected, now):
    """Close stale live flags in connection_sessions and persist the corrections."""
    if ctrl is None or not hasattr(ctrl, "list_connection_sessions"):
        return
    conn = getattr(ctrl, "_conn", None)
    lock = getattr(ctrl, "_lock", None)
    if conn is not None:
        sql = 'SELECT 1 FROM connection_sessions WHERE is_active=1 OR end_ts IS NULL OR summary_json LIKE \'%"ongoing": true%\' OR summary_json LIKE \'%"wifi_ongoing": true%\' OR summary_json LIKE \'%"transfer_ongoing": true%\' OR payload_json LIKE \'%"ongoing": true%\' OR payload_json LIKE \'%"wifi_ongoing": true%\' OR payload_json LIKE \'%"transfer_ongoing": true%\' OR summary_json LIKE \'%"outcome": "live"%\' OR summary_json LIKE \'%"status_title": "傳輸中"%\' OR summary_json LIKE \'%"status_title": "連線中"%\' LIMIT 1'
        try:
            if lock is not None:
                with lock:
                    hit = conn.execute(sql).fetchone()
            else:
                hit = conn.execute(sql).fetchone()
        except Exception:
            hit = True
        if not hit:
            return
    rows = ctrl.list_connection_sessions()
    payloads = []
    for r in rows:
        item = dict(r["payload"])
        item["session_id"] = r["session_id"]
        payloads.append(item)
    fixed, changed = _enforce_closed_sessions(payloads, daemon_connected, now)
    if changed:
        _persist_closed_sessions(ctrl, fixed, changed)


def _plan_session_reconciliation(fresh, fresh_sources, stored, src, dc, now):
    """Reconcile freshly rebuilt sessions against stored rows (1:1, merge M->1, split 1->N, M->N).

    Returns (records_to_upsert, delete_ids, alias_updates).
    """
    n_f = len(fresh)
    n_s = len(stored)
    f_keys = [_source_keys(fresh_sources[fi]) for fi in range(n_f)]
    s_keys = [_source_keys(stored[si].get("source")) for si in range(n_s)]

    f_adj = [set() for _ in range(n_f)]
    s_adj = [set() for _ in range(n_s)]
    edge_score = {}
    for fi in range(n_f):
        for si in range(n_s):
            shared = len(f_keys[fi] & s_keys[si]) if (f_keys[fi] and s_keys[si]) else 0
            ov = _overlap(fresh[fi], stored[si]["payload"])
            if shared > 0 or ov > 0:
                f_adj[fi].add(si)
                s_adj[si].add(fi)
                edge_score[(fi, si)] = (shared, ov)

    seen_f, seen_s = set(), set()
    components = []
    for fi in range(n_f):
        if fi in seen_f:
            continue
        fc, sc = set(), set()
        qf, qs = [fi], []
        seen_f.add(fi)
        while qf or qs:
            while qf:
                u = qf.pop()
                fc.add(u)
                for v in f_adj[u]:
                    if v not in seen_s:
                        seen_s.add(v)
                        qs.append(v)
            while qs:
                v = qs.pop()
                sc.add(v)
                for u in s_adj[v]:
                    if u not in seen_f:
                        seen_f.add(u)
                        qf.append(u)
        components.append((sorted(fc), sorted(sc)))

    taken_ids = set(r["session_id"] for r in stored)
    asc = sorted(range(n_f), key=lambda i: _f(fresh[i].get("start_ts"), 0))
    fallback_srcs = dict(zip(asc, _assign_sources(src, [fresh[i] for i in asc])))

    records = []
    delete_ids = []
    alias_updates = {}
    surviving_by_sid = {}

    for si, r in enumerate(stored):
        if si not in seen_s:
            p = dict(r["payload"])
            p["session_id"] = r["session_id"]
            surviving_by_sid[r["session_id"]] = (p, r.get("source") or {}, False)

    def alloc_id(f_payload):
        sid = "s%d" % int(_f(f_payload.get("start_ts"), 0))
        base, k = sid, 1
        while sid in taken_ids:
            k += 1
            sid = "%s-%d" % (base, k)
        taken_ids.add(sid)
        return sid

    for fc, sc in components:
        if len(fc) == 1 and len(sc) == 0:
            fi = fc[0]
            payload = dict(fresh[fi])
            sid = alloc_id(payload)
            payload["session_id"] = sid
            fsrc = fresh_sources[fi] if fresh_sources[fi] is not None else (fallback_srcs.get(fi) or {})
            surviving_by_sid[sid] = (payload, fsrc, True)
        elif len(fc) == 1 and len(sc) == 1:
            fi, si = fc[0], sc[0]
            r = stored[si]
            sid = r["session_id"]
            payload = dict(_merge_payload(r["payload"], fresh[fi]))
            payload["session_id"] = sid
            fsrc = fresh_sources[fi] if fresh_sources[fi] is not None else (fallback_srcs.get(fi) or {})
            surviving_by_sid[sid] = (payload, fsrc, True)
        else:
            # Regrouping (merge M->1, split 1->N, or M->N): never inherit combined totals via _merge_payload!
            cand = []
            for fi in fc:
                for si in sc:
                    sc_val = edge_score.get((fi, si), (0, 0.0))
                    cand.append((sc_val[0], sc_val[1], -_f(stored[si]["payload"].get("start_ts"), 0), fi, si))
            cand.sort(reverse=True)
            f2s, used_s = {}, set()
            for _, _, _, fi, si in cand:
                if fi in f2s or si in used_s:
                    continue
                f2s[fi] = si
                used_s.add(si)
            fi_to_sid = {}
            for fi in fc:
                payload = dict(fresh[fi])
                if fi in f2s:
                    sid = stored[f2s[fi]]["session_id"]
                else:
                    sid = alloc_id(payload)
                payload["session_id"] = sid
                fi_to_sid[fi] = sid
                fsrc = fresh_sources[fi] if fresh_sources[fi] is not None else (fallback_srcs.get(fi) or {})
                surviving_by_sid[sid] = (payload, fsrc, True)
            for si in sc:
                if si in used_s:
                    continue
                old_sid = stored[si]["session_id"]
                delete_ids.append(old_sid)
                best_fi = max(fc, key=lambda fi: edge_score.get((fi, si), (0, 0.0)))
                target_sid = fi_to_sid[best_fi]
                if target_sid != old_sid:
                    alias_updates[old_sid] = target_sid

    all_sids = list(surviving_by_sid.keys())
    all_payloads = [surviving_by_sid[sid][0] for sid in all_sids]
    fixed_payloads, closed_changed = _enforce_closed_sessions(all_payloads, dc, now)
    for sid, fp in zip(all_sids, fixed_payloads):
        _, fsrc, dirty = surviving_by_sid[sid]
        if dirty or sid in closed_changed:
            fp = dict(fp)
            fp["session_id"] = sid
            records.append(dict(session_id=sid, payload=fp, source=fsrc))
    return records, delete_ids, alias_updates


def sync_connection_sessions(ctrl, data, now=None, force=False, summary_only=False, limit=None):
    """Update connection_sessions from new inputs and return persisted sessions (newest first)."""
    now = float(now if now is not None else time.time())
    data = data or {}
    has_tx = hasattr(ctrl, "connection_session_transaction")

    for _attempt in range(4):
        dc = ds = None
        try:
            ds = ctrl.get_daemon_status() or {}
            dc = bool(ds.get("connected"))
        except Exception:
            dc, ds = None, None
        meta_before = ctrl.get_session_inputs_meta() if hasattr(ctrl, "get_session_inputs_meta") else None
        fast_sig = _fast_inputs_sig(meta_before, data, dc, ds) if meta_before is not None else None
        if (
            not force
            and meta_before is not None
            and meta_before.get("sess_count", 0) > 0
            and hasattr(ctrl, "get_session_fast_sig")
            and ctrl.get_session_fast_sig() == fast_sig
        ):
            _reconcile_stored_sessions(ctrl, dc, now)
            if summary_only and hasattr(ctrl, "list_connection_session_summaries"):
                rows = ctrl.list_connection_session_summaries(limit=limit)
                return [_refresh_live(r["summary"], now) for r in rows]
            rows = ctrl.list_connection_sessions(limit=limit)
            return [_refresh_live(r["payload"], now) for r in rows]

        gaps = None
        try:
            gaps = ctrl.get_presence_gaps()
        except Exception:
            gaps = None
        stored = ctrl.list_connection_sessions()
        src = _merge_sources(ctrl, data, gaps)
        sig = _sources_sig(src, dc, ds)
        if not force and stored and ctrl.get_session_sync_sig() == sig:
            conflict = False
            if has_tx:
                with ctrl.connection_session_transaction():
                    meta_now = ctrl.get_session_inputs_meta() if hasattr(ctrl, "get_session_inputs_meta") else None
                    if not _meta_inputs_equal(meta_before, meta_now):
                        conflict = True
                    elif fast_sig is not None and hasattr(ctrl, "set_session_fast_sig"):
                        ctrl.set_session_fast_sig(fast_sig)
            else:
                if fast_sig is not None and hasattr(ctrl, "set_session_fast_sig"):
                    ctrl.set_session_fast_sig(fast_sig)
            if conflict:
                continue
            _reconcile_stored_sessions(ctrl, dc, now)
            if summary_only and hasattr(ctrl, "list_connection_session_summaries"):
                rows = ctrl.list_connection_session_summaries(limit=limit)
                return [_refresh_live(r["summary"], now) for r in rows]
            stored = ctrl.list_connection_sessions()
            out = [_refresh_live(r["payload"], now) for r in stored]
            return out[:limit] if limit else out

        plans = src["plans"] if src.get("plans_known") else None
        fresh_raw = build_sessions(src["events"], src["nas"], src["marks"], dc, now=now, limit=None,
                                   daemon_status=ds, server_marks=_server_marks(src["nas"]),
                                   presence_gaps=src["gaps"], plans=plans, with_sources=True)
        fresh_sources = [_jsonable(p.pop("_source", None)) for p in fresh_raw]
        fresh = [_jsonable(p) for p in fresh_raw]

        records, delete_ids, alias_updates = _plan_session_reconciliation(
            fresh, fresh_sources, stored, src, dc, now
        )

        # Atomic CAS publication: verify inputs did not change while building outside the lock.
        conflict = False
        if has_tx:
            with ctrl.connection_session_transaction():
                meta_now = ctrl.get_session_inputs_meta() if hasattr(ctrl, "get_session_inputs_meta") else None
                if not _meta_inputs_equal(meta_before, meta_now):
                    conflict = True
                else:
                    if delete_ids and hasattr(ctrl, "delete_connection_sessions"):
                        ctrl.delete_connection_sessions(delete_ids)
                    if alias_updates and hasattr(ctrl, "get_session_aliases") and hasattr(ctrl, "set_session_aliases"):
                        aliases = ctrl.get_session_aliases()
                        aliases.update(alias_updates)
                        ctrl.set_session_aliases(aliases)
                    if records:
                        ctrl.upsert_connection_sessions(records)
                    ctrl.set_session_sources(src)
                    ctrl.set_session_sync_sig(sig)
                    new_sync_rev = ctrl.bump_session_sync_rev() if hasattr(ctrl, "bump_session_sync_rev") else 0
                    if meta_before is not None and hasattr(ctrl, "set_session_fast_sig"):
                        new_cnt = ctrl.count_connection_sessions() if hasattr(ctrl, "count_connection_sessions") else len(records)
                        meta_committed = dict(meta_before, sess_count=new_cnt, sync_rev=new_sync_rev)
                        ctrl.set_session_fast_sig(_fast_inputs_sig(meta_committed, data, dc, ds))
        else:
            if delete_ids and hasattr(ctrl, "delete_connection_sessions"):
                ctrl.delete_connection_sessions(delete_ids)
            if records:
                ctrl.upsert_connection_sessions(records)
            ctrl.set_session_sources(src)
            ctrl.set_session_sync_sig(sig)
            if meta_before is not None and hasattr(ctrl, "set_session_fast_sig"):
                new_cnt = ctrl.count_connection_sessions() if hasattr(ctrl, "count_connection_sessions") else len(records)
                meta_committed = dict(meta_before, sess_count=new_cnt)
                ctrl.set_session_fast_sig(_fast_inputs_sig(meta_committed, data, dc, ds))

        if conflict:
            continue
        break

    if summary_only and hasattr(ctrl, "list_connection_session_summaries"):
        rows = ctrl.list_connection_session_summaries(limit=limit)
        return [_refresh_live(r["summary"], now) for r in rows]
    out = ctrl.list_connection_sessions(limit=limit)
    return [_refresh_live(r["payload"], now) for r in out]


def list_session_summaries(ctrl, data, limit=None, now=None):
    """Fast persisted session summaries (no raw events list) for overview and /diagnostics cards."""
    if ctrl is not None and hasattr(ctrl, "list_connection_session_summaries"):
        try:
            return sync_connection_sessions(ctrl, data, now=now, summary_only=True, limit=limit)
        except Exception:
            pass
    sessions = collect(ctrl, data, limit=limit, now=now)
    return [make_session_summary(s) for s in sessions]


def latest_session(ctrl, data, now=None):
    """Fast read of ONLY the newest single session summary (for / overview)."""
    rows = list_session_summaries(ctrl, data, limit=1, now=now)
    return rows[0] if rows else None


def get_session_detail(ctrl, session_id, data=None, now=None):
    """Fetch full detail payload (including events timeline) for ONE session by session_id."""
    if ctrl is None or not hasattr(ctrl, "get_connection_session"):
        return None
    now = float(now if now is not None else time.time())
    if data is not None:
        try:
            sync_connection_sessions(ctrl, data, now=now, summary_only=True, limit=1)
        except Exception:
            pass
    rec = ctrl.get_connection_session(session_id)
    if rec is None:
        return None
    return _refresh_live(rec["payload"], now)


def backfill_connection_sessions(ctrl, data=None, now=None):
    """Materialize connection_sessions from ALL stored connectivity events + archived inputs."""
    return sync_connection_sessions(ctrl, data or {}, now=now, force=True)
