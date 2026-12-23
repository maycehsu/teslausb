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
                   gap=GAP_SEC, limit=50, daemon_status=None, server_marks=None):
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

    out = []
    n = len(sessions)
    for i, s in enumerate(sessions):
        out.append(_summarize(s, i, n, i + 1 < n and sessions[i + 1] or None, daemon_connected, now, gap,
                              daemon_status))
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
        dk = DISC_MAP.get((last_explicit or {}).get("step") or "") if last_explicit else None
        # a disconnect followed by recovery within the session is not the end cause
        if dk and last_disc_ev is not None and last_explicit is not last_disc_ev and _f(last_explicit.get("ts_epoch")) < _f(last_disc_ev.get("ts_epoch"), 0):
            dk = None
        if dk is None and last_disc and last_disc_ev is not None and _f(last_disc_ev.get("ts_epoch"), 0) >= end - 1:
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
    elif reached_nas and (s["nas"] or rk in ("no_files", "sync_done") or ongoing):
        tsum = "無檔案待傳" if not transfer_running else "傳輸中"
        tstate = "none"
    elif reached_nas:
        tsum = "無檔案待傳"
        tstate = "none"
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
    elif res.get("ongoing") and "running" in nas_statuses:
        rst = "running"
    elif ro or files > 0:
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
        recovered = any(e.get("step") == "rsync_ok" and _f(e.get("ts_epoch"), 0) > tf for e in evs)
        if not recovered:
            kind, text = _rsync_fail_info(last_fail)
            title = "rsync 連線失敗" if (kind == "connect" and files == 0) else "rsync 傳輸失敗"
            res.update({"outcome": "failed", "status_title": title, "status_kind": "bad",
                        "failed_stage": "rsync", "failed_stage_label": "rsync (SSH)",
                        "failure_reason": text, "pending_reason": False})
            return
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
    transfer_bad = any(st in ("interrupted", "lost-end", "stalled") or str(st).startswith("error(") for st in statuses)
    transfer_ok = bool(s["nas"]) and not transfer_bad and all(st in ("ok", "running") for st in statuses)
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

    succeeded = (transfer_ok or (reached_nas and not transfer_bad)) and not failed_stage
    if ongoing and not failed_stage:
        succeeded = True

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
        title = "傳輸完成" if int(tr.get("files") or 0) > 0 else "無檔案待傳"
        kind = "ok"
    else:
        outcome, title, kind = "ended", "已結束", "off"
    return {"outcome": outcome, "status_title": title, "status_kind": kind,
            "failed_stage": failed_stage,
            "failed_stage_label": STAGE_ZH.get(failed_stage) if failed_stage else None,
            "failure_reason": reason if failed_stage else None}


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


def collect(ctrl, data, level="all", limit=50, now=None):
    """Convenience: gather inputs from the control store and report data."""
    events = ctrl.list_connectivity_events(level="all", limit=500) if ctrl is not None else []
    dc = None
    ds = None
    if ctrl is not None:
        try:
            ds = ctrl.get_daemon_status() or {}
            dc = bool(ds.get("connected"))
        except Exception:
            dc = None
            ds = None
    data = data or {}
    return build_sessions(events, data.get("sessions") or [], data.get("marks") or {}, dc, now=now, limit=limit,
                          daemon_status=ds, server_marks=_server_marks(data.get("sessions")))
