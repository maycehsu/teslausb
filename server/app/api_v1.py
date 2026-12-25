"""REST / SSE / Long-Poll API v1 for TeslaUSB Server (Web, iOS App, Pi Daemon & Hooks)."""
import hmac
import json
import os
import re
import shutil
import time
import urllib.parse

import cam as CAM
import config as CFG
import control as CTRL
import conn_sessions as CS
import manage as MG
import recent_upload as RU

PLAN_SEG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 _.+()@,=-]{0,200}$")
WIFI_LINE_RE = re.compile(
    r"^(\d{4}-(0\d|1[0-2])-([0-2]\d|3[01]) ([01]\d|2[0-3]):[0-5]\d:[0-5]\d)\t(CHANGE|beat)\t([^\t\x00-\x1f\x7f]{1,64})"
    r"\tsig=(-\d{1,3}|-)\tfreq=(\d{1,5}|-)\trate=(\d{1,4}(\.\d{1,2})?|-)\tnas=(up|down)\t(rsync|idle)$"
)


def _bearer_token(handler):
    auth = handler.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return ""
    return auth[7:].strip()


def _check_auth(handler, role="api"):
    """Verify Bearer token. role='api' uses API_TOKEN; role='daemon' uses DAEMON_TOKEN (falls back to API_TOKEN)."""
    expected = CFG.daemon_token() if role == "daemon" else CFG.api_token()
    if not expected:
        return True
    got = _bearer_token(handler)
    if not got or not hmac.compare_digest(got, expected):
        handler._json(401, dict(error="unauthorized", detail="missing or invalid Bearer token"))
        return False
    return True


def _read_json_body(handler, max_bytes=524288):
    try:
        ln = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        return None, "invalid Content-Length"
    if ln < 0 or ln > max_bytes:
        return None, "request body too large"
    if ln == 0:
        return {}, None
    raw = handler.rfile.read(ln)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "invalid JSON body"
    if not isinstance(data, dict):
        return None, "JSON body must be an object"
    return data, None


def _append_mark_event(state_dir, label, src_ip="http"):
    ev_path = os.path.join(state_dir, "events.tsv")
    t0ms = int(time.time() * 1000)
    t0 = t0ms // 1000
    cid = "%d-%d" % (t0, os.getpid())
    safe_label = re.sub(r"[^a-zA-Z0-9_:-]", "", str(label))[:32] or "mark"
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(ev_path, "a", encoding="utf-8") as f:
            f.write("S\t%s\t%d\t%s\tmark:%s\t%s\t%d\n" % (cid, t0, src_ip, safe_label, safe_label, t0ms))
            f.write("E\t%s\t%d\t0\t0\t0\t0\t%d\t0\n" % (cid, t0, t0ms))
    except OSError:
        pass


def _save_plan(state_dir, body):
    files_in = body.get("files")
    if not isinstance(files_in, list) or len(files_in) > 20000:
        raise ValueError("files must be a list of [name, size, kind]")
    files, rej = [], 0
    for e in files_in:
        ok = (
            isinstance(e, list)
            and len(e) == 3
            and isinstance(e[0], str)
            and isinstance(e[1], int)
            and not isinstance(e[1], bool)
            and 0 <= e[1] < 2**42
            and e[2] in ("N", "U", "T")
            and len(e[0]) <= 400
        )
        if ok:
            ok = all(PLAN_SEG_RE.match(s) and s not in (".", "..") for s in e[0].split("/"))
        if ok:
            files.append([e[0], e[1], e[2]])
        else:
            rej += 1
    recv = int(time.time())
    created = body.get("created")
    if not isinstance(created, int) or isinstance(created, bool) or abs(created - recv) > 86400:
        created = recv
    pid = "%d-%d" % (recv, os.getpid())
    pd = os.path.join(state_dir, "plans")
    os.makedirs(pd, exist_ok=True)
    out = {"v": 1, "id": pid, "received": recv, "created": created, "files": files, "rejected": rej}
    tmp = os.path.join(pd, "." + pid + ".tmp")
    final = os.path.join(pd, pid + ".json")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=True, separators=(",", ":"))
    os.rename(tmp, final)
    return dict(id=pid, files=len(files), rejected=rej)


def _append_wifi_lines(state_dir, lines):
    if not isinstance(lines, list) or len(lines) > 10000:
        raise ValueError("lines must be a list of strings")
    wf = os.path.join(state_dir, "wifi.tsv")
    seen = set()
    try:
        with open(wf, encoding="utf-8", errors="replace") as f:
            for l in f:
                seen.add(l.rstrip("\n"))
    except OSError:
        pass
    acc = dup = rej = 0
    new = []
    for raw in lines:
        if not isinstance(raw, str):
            rej += 1
            continue
        line = raw.rstrip("\r\n")
        if not line:
            continue
        if not WIFI_LINE_RE.match(line):
            rej += 1
            continue
        if line in seen:
            dup += 1
            continue
        seen.add(line)
        new.append(line)
        acc += 1
    if new:
        os.makedirs(state_dir, exist_ok=True)
        with open(wf, "a", encoding="utf-8") as f:
            f.write("".join(l + "\n" for l in new))
    return dict(accepted=acc, duplicate=dup, rejected=rej)


def _delete_nas_event(cam_root, trash_dir, category, event_id):
    """Safely move a TeslaCam event folder on NAS into trash_dir. Returns True if moved, False if absent."""
    category, event_id = CTRL.validate_event_ref(category, event_id)
    root_real = os.path.realpath(cam_root)
    target = os.path.join(root_real, category, event_id)
    if not os.path.exists(target):
        return False
    target_real = os.path.realpath(target)
    # Strict containment check
    if not target_real.startswith(root_real + os.sep):
        raise ValueError("path escapes TeslaCam root")
    if os.path.islink(target):
        raise ValueError("refusing to delete symlink")
    batch = time.strftime("%Y%m%d-%H%M%S")
    dst_dir = os.path.join(trash_dir, "api-" + batch, category)
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, event_id)
    if os.path.exists(dst):
        dst = dst + "-" + str(int(time.time()))
    shutil.move(target_real, dst)
    return True


def _decode_event_segments(parts):
    """Decode and validate (category, event_id) from raw URL path segments.
    Rejects encoded path separators or traversal before validation.
    """
    if len(parts) != 2:
        raise ValueError("expected /<category>/<event_id>")
    raw_cat, raw_ev = parts
    # Reject raw or percent-encoded slashes/backslashes/dotdot
    for raw in (raw_cat, raw_ev):
        low = raw.lower()
        if "%2f" in low or "%5c" in low or ".." in low:
            raise ValueError("invalid path segment")
    cat = urllib.parse.unquote(raw_cat)
    ev = urllib.parse.unquote(raw_ev)
    return CTRL.validate_event_ref(cat, ev)


def build_openapi_spec():
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "TeslaUSB Server API",
            "version": "1.0.0",
            "description": "REST, SSE, and Long-Poll API for TeslaUSB Web Dashboard, iOS App, Pi Daemon, and Hooks.",
        },
        "components": {
            "securitySchemes": {
                "ApiBearerAuth": {"type": "http", "scheme": "bearer"},
                "DaemonBearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
        "paths": {
            "/api/v1/health": {
                "get": {"summary": "Health check", "responses": {"200": {"description": "OK"}}}
            },
            "/api/v1/openapi.json": {
                "get": {"summary": "OpenAPI 3.0 specification", "responses": {"200": {"description": "OpenAPI JSON"}}}
            },
            "/api/v1/status": {
                "get": {
                    "summary": "Consolidated status for iOS App and Web Dashboard",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"200": {"description": "Status object"}, "401": {"description": "Unauthorized"}},
                }
            },
            "/api/v1/stream": {
                "get": {
                    "summary": "Server-Sent Events live status stream",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"200": {"description": "text/event-stream"}, "401": {"description": "Unauthorized"}},
                }
            },
            "/api/v1/control/pause": {
                "get": {
                    "summary": "Get persistent upload pause switch",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"200": {"description": "Pause state"}},
                },
                "put": {
                    "summary": "Set persistent upload pause switch and optionally interrupt/resume immediately",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"200": {"description": "Updated pause state"}},
                },
            },
            "/api/v1/commands": {
                "get": {
                    "summary": "List queued and recent commands",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"200": {"description": "Command list"}},
                },
                "post": {
                    "summary": "Enqueue a command for the Pi daemon",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"201": {"description": "Created command"}},
                },
            },
            "/api/v1/commands/{id}": {
                "get": {
                    "summary": "Get a command by ID",
                    "security": [{"ApiBearerAuth": []}],
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Command"}, "404": {"description": "Not found"}},
                },
                "delete": {
                    "summary": "Cancel a queued command",
                    "security": [{"ApiBearerAuth": []}],
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Canceled"}, "404": {"description": "Not found"}, "409": {"description": "Already dispatched/completed"}},
                },
            },
            "/api/v1/excludes": {
                "get": {
                    "summary": "List excluded events (for Pi archive-filter)",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"200": {"description": "Exclude list"}},
                },
                "post": {
                    "summary": "Add an event to the exclude list",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"201": {"description": "Excluded event"}},
                },
            },
            "/api/v1/excludes/{category}/{event_id}": {
                "delete": {
                    "summary": "Remove an event from the exclude list",
                    "security": [{"ApiBearerAuth": []}],
                    "parameters": [
                        {"name": "category", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "event_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "Removed"}, "404": {"description": "Not found"}},
                }
            },
            "/api/v1/events": {
                "get": {
                    "summary": "List TeslaCam events on NAS with exclude status",
                    "security": [{"ApiBearerAuth": []}],
                    "responses": {"200": {"description": "Event list"}},
                }
            },
            "/api/v1/events/{category}/{event_id}": {
                "get": {
                    "summary": "Get TeslaCam event details and clips",
                    "security": [{"ApiBearerAuth": []}],
                    "parameters": [
                        {"name": "category", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "event_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "Event details"}, "404": {"description": "Not found"}},
                }
            },
            "/api/v1/events/{category}/{event_id}/delete": {
                "post": {
                    "summary": "Exclude and/or delete a TeslaCam event (pi_only, nas_only, or both)",
                    "security": [{"ApiBearerAuth": []}],
                    "parameters": [
                        {"name": "category", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "event_id", "in": "path", "required": True, "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "Deletion/exclusion scheduled"}},
                }
            },
            "/api/v1/hooks/push-message": {
                "post": {
                    "summary": "Receive TeslaUSB send-push-message hook (structured JSON or generic {value1, value2})",
                    "security": [{"DaemonBearerAuth": []}],
                    "responses": {"200": {"description": "Recorded"}},
                }
            },
            "/api/v1/hooks/lifecycle": {
                "post": {
                    "summary": "Receive lifecycle hook (connect, disconnect, plan, wifi)",
                    "security": [{"DaemonBearerAuth": []}],
                    "responses": {"200": {"description": "Recorded"}},
                }
            },
            "/api/v1/daemon/poll": {
                "get": {
                    "summary": "HTTP Long-Poll for Pi daemon to receive pause state, excludes, and queued commands",
                    "security": [{"DaemonBearerAuth": []}],
                    "parameters": [
                        {"name": "timeout", "in": "query", "schema": {"type": "number", "default": 25}},
                        {"name": "since", "in": "query", "schema": {"type": "integer"}},
                    ],
                    "responses": {"200": {"description": "Daemon sync payload"}},
                }
            },
            "/api/v1/daemon/ack": {
                "post": {
                    "summary": "Acknowledge completion or failure of a dispatched command",
                    "security": [{"DaemonBearerAuth": []}],
                    "responses": {"200": {"description": "Acknowledged"}, "404": {"description": "Not found"}},
                }
            },
            "/api/v1/connectivity-logs": {
                "get": {
                    "summary": "Get structured network connectivity logs (Basic 5 milestones or Advanced full timeline)",
                    "parameters": [
                        {"name": "level", "in": "query", "schema": {"type": "string", "enum": ["basic", "advanced"], "default": "basic"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 100, "maximum": 500}},
                        {"name": "since", "in": "query", "schema": {"type": "number", "description": "Optional unix epoch seconds filter"}},
                    ],
                    "responses": {"200": {"description": "Connectivity events + last disconnect summary"}},
                }
            },
            "/api/v1/daemon/connectivity-logs": {
                "post": {
                    "summary": "Ingest structured connectivity events from Pi daemon (deduplicated by event id)",
                    "security": [{"DaemonBearerAuth": []}],
                    "responses": {"200": {"description": "Ingested counts"}, "400": {"description": "Invalid payload"}},
                }
            },
            "/api/v1/daemon/heartbeat": {
                "post": {
                    "summary": "Report Pi daemon telemetry (SSID, signal, Tailscale status, upload state, synced pause state)",
                    "security": [{"DaemonBearerAuth": []}],
                    "responses": {"200": {"description": "Presence updated"}},
                }
            },
        },
    }


def _status_payload(server):
    ctrl = server.control
    data = server.build_summary_fn(server.src, 14)
    wifi_rows = data.get("wifi") or []
    latest_wifi = None
    if wifi_rows:
        last = wifi_rows[-1]
        latest_wifi = dict(
            ts=last.get("ts"),
            ssid=last.get("ssid"),
            signal_dbm=last.get("sig"),
            freq=last.get("freq"),
            rate=last.get("rate"),
            nas=last.get("nas"),
            rsync=last.get("rsync"),
        )
    storage = None
    try:
        storage = MG.storage_info(server.state_dir)
    except Exception:
        storage = None
    live_data = data.get("live")
    active_upload = bool(live_data and live_data.get("active"))
    return dict(
        generated=time.time(),
        daemon=ctrl.get_daemon_status(),
        upload_paused=ctrl.get_pause(),
        pending_commands=ctrl.pending_command_count(),
        exclude_count=len(ctrl.list_excludes()),
        active_upload=active_upload,
        live=live_data,
        storage=storage,
        latest_wifi=latest_wifi,
        recent_hooks=ctrl.list_hook_events(limit=10),
        connectivity_summary=ctrl.get_connectivity_summary(),
    )


def handle_api_v1(handler, method, raw_path, qs):
    """Dispatch /api/v1/* requests. Returns True if handled."""
    if not raw_path.startswith("/api/v1/"):
        return False

    ctrl = handler.server.control
    state_dir = handler.server.state_dir
    sub = raw_path[len("/api/v1/"):]

    # Public endpoints
    if method == "GET" and sub == "health":
        handler._json(200, dict(ok=True, service="teslausb-server", version="1.0.0", time=time.time()))
        return True
    if method == "GET" and sub == "openapi.json":
        handler._json(200, build_openapi_spec())
        return True

    # Auth split: daemon & hooks use DAEMON_TOKEN; everything else uses API_TOKEN
    is_daemon_route = sub.startswith("daemon/") or sub.startswith("hooks/")
    if not _check_auth(handler, role="daemon" if is_daemon_route else "api"):
        return True

    # ---- Status & Stream ----
    if method == "GET" and sub == "status":
        handler._json(200, _status_payload(handler.server))
        return True

    if method == "GET" and sub == "connectivity-logs":
        level = str(qs.get("level", "basic")).strip().lower()
        if level not in ("basic", "advanced"):
            handler._json(400, dict(error="level must be 'basic' or 'advanced'"))
            return True
        try:
            limit = max(1, min(500, int(qs.get("limit", "100"))))
        except ValueError:
            limit = 100
        since_epoch = None
        if qs.get("since"):
            try:
                since_epoch = float(qs["since"])
            except ValueError:
                handler._json(400, dict(error="since must be a unix timestamp"))
                return True
        events = ctrl.list_connectivity_events(level=level, limit=limit, since_epoch=since_epoch)
        handler._json(
            200,
            dict(
                level=level,
                count=len(events),
                summary=ctrl.get_connectivity_summary(),
                events=events,
            ),
        )
        return True

    if method == "GET" and sub == "connectivity-sessions":
        try:
            limit = max(1, min(200, int(qs.get("limit", "50"))))
        except ValueError:
            limit = 50
        try:
            import teslausb_web as WEB
            data = WEB.build(handler.server.src, 14, ctrl)
        except Exception:
            data = {}
        sessions = CS.collect(ctrl, data, limit=limit)
        handler._json(200, dict(count=len(sessions), sessions=sessions))
        return True

    if method == "GET" and sub == "stream":
        q = handler.server.hub.subscribe()
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("X-Accel-Buffering", "no")
            handler.end_headers()
            handler.wfile.write(("event: status\ndata: %s\n\n" % json.dumps(_status_payload(handler.server), ensure_ascii=False)).encode("utf-8"))
            handler.wfile.flush()
            while True:
                try:
                    q.get(timeout=15)
                    payload = _status_payload(handler.server)
                    handler.wfile.write(("event: status\ndata: %s\n\n" % json.dumps(payload, ensure_ascii=False)).encode("utf-8"))
                except Exception:
                    handler.wfile.write(b": keepalive\n\n")
                handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            handler.server.hub.unsubscribe(q)
        return True

    # ---- Web-UI aliases (same payloads as /web/control/*), for clients of /api/v1 ----
    if method == "GET" and sub == "control/state":
        handler._json(200, ctrl.summary())
        return True
    if sub == "control/sentry":
        if method == "GET":
            handler._json(200, ctrl.sentry_state())
            return True
        if method in ("POST", "PUT"):
            body, err = _read_json_body(handler, 8192)
            if err:
                handler._json(400, dict(error=err))
                return True
            try:
                st = ctrl.set_sentry_settings(
                    sentry_on_transfer=body.get("sentry_on_transfer"),
                    sentry_min_battery_pct=body.get("sentry_min_battery_pct"),
                    updated_by=body.get("updated_by") or "api",
                )
            except ValueError as e:
                handler._json(400, dict(error=str(e)))
                return True
            handler._json(200, dict(ok=True, sentry=st))
            return True
        handler._json(405, dict(error="method not allowed"))
        return True
    if method == "POST" and sub == "control/pause":
        body, err = _read_json_body(handler, 8192)
        if err:
            handler._json(400, dict(error=err))
            return True
        if "paused" not in body or not isinstance(body["paused"], bool):
            handler._json(400, dict(error="paused boolean required"))
            return True
        st, cmd = ctrl.set_pause(
            paused=body["paused"],
            updated_by=body.get("updated_by") or "api",
            reason=body.get("reason") or "",
            interrupt_now=bool(body.get("interrupt_now", False)),
            resume_now=bool(body.get("resume_now", False)),
        )
        handler._json(200, dict(ok=True, pause=st, queued_command=cmd))
        return True
    if sub == "control/excludes" or sub.startswith("control/excludes/"):
        if sub == "control/excludes" and method == "GET":
            handler._json(200, dict(excludes=ctrl.list_excludes()))
            return True
        handler._json(405, dict(error="method not allowed"))
        return True
    if method == "POST" and sub == "control/exclude/remove":
        body, err = _read_json_body(handler, 8192)
        if err:
            handler._json(400, dict(error=err))
            return True
        try:
            ok = ctrl.remove_exclude(body.get("category"), body.get("event_id"))
        except ValueError as e:
            handler._json(400, dict(error=str(e)))
            return True
        handler._json(200, dict(ok=ok))
        return True
    if method == "POST" and sub == "control/exclude/add":
        body, err = _read_json_body(handler, 8192)
        if err:
            handler._json(400, dict(error=err))
            return True
        try:
            ex = ctrl.add_exclude(
                body.get("category"),
                body.get("event_id"),
                delete_from_pi=bool(body.get("delete_from_pi", False)),
                reason=body.get("reason") or "",
            )
        except ValueError as e:
            handler._json(400, dict(error=str(e)))
            return True
        handler._json(201, dict(ok=True, exclude=ex))
        return True

    # ---- Pause switch ----
    if sub == "control/pause":
        if method == "GET":
            handler._json(200, ctrl.get_pause())
            return True
        if method == "PUT":
            body, err = _read_json_body(handler, 8192)
            if err:
                handler._json(400, dict(error=err))
                return True
            if "paused" not in body or not isinstance(body["paused"], bool):
                handler._json(400, dict(error="field 'paused' (boolean) is required"))
                return True
            st, cmd = ctrl.set_pause(
                paused=body["paused"],
                updated_by=body.get("updated_by") or "api",
                reason=body.get("reason") or "",
                interrupt_now=bool(body.get("interrupt_now", False)),
                resume_now=bool(body.get("resume_now", False)),
            )
            handler._json(200, dict(ok=True, pause=st, queued_command=cmd))
            return True
        handler._json(405, dict(error="method not allowed"))
        return True

    # ---- Commands ----
    if sub == "recent/state" and method == "GET":
        handler._json(200, ctrl.recent_state())
        return True
    if sub.startswith("recent/") and sub != "recent/state":
        action = sub[len("recent/"):]
        body = {}
        if method == "POST":
            body, err = _read_json_body(handler, 8192)
            if err:
                handler._json(400, dict(error=err))
                return True
        code, payload = RU.api(handler, method, action, body)
        handler._json(code, payload)
        return True

    if sub == "commands":
        if method == "GET":
            status_f = qs.get("status")
            try:
                limit = int(qs.get("limit", "50"))
            except ValueError:
                limit = 50
            handler._json(200, dict(commands=ctrl.list_commands(status=status_f, limit=limit)))
            return True
        if method == "POST":
            body, err = _read_json_body(handler, 32768)
            if err:
                handler._json(400, dict(error=err))
                return True
            try:
                cmd = ctrl.enqueue_command(body.get("type"), body.get("payload"))
            except ValueError as e:
                handler._json(400, dict(error=str(e)))
                return True
            handler._json(201, dict(ok=True, command=cmd))
            return True
        handler._json(405, dict(error="method not allowed"))
        return True

    if sub.startswith("commands/"):
        cid = sub[len("commands/"):]
        if "/" in cid or not cid:
            handler._json(400, dict(error="invalid command id"))
            return True
        if method == "GET":
            cmd = ctrl.get_command(cid)
            if not cmd:
                handler._json(404, dict(error="command not found"))
                return True
            handler._json(200, dict(command=cmd))
            return True
        if method == "DELETE":
            cmd, state = ctrl.cancel_command(cid)
            if state == "not_found":
                handler._json(404, dict(error="command not found"))
                return True
            if state == "not_queued":
                handler._json(409, dict(error="command is not queued", command=cmd))
                return True
            handler._json(200, dict(ok=True, command=cmd))
            return True
        handler._json(405, dict(error="method not allowed"))
        return True

    # ---- Excludes ----
    if sub == "excludes":
        if method == "GET":
            handler._json(200, dict(excludes=ctrl.list_excludes()))
            return True
        if method == "POST":
            body, err = _read_json_body(handler, 8192)
            if err:
                handler._json(400, dict(error=err))
                return True
            try:
                ex = ctrl.add_exclude(
                    body.get("category"),
                    body.get("event_id"),
                    delete_from_pi=bool(body.get("delete_from_pi", False)),
                    reason=body.get("reason") or "",
                )
            except ValueError as e:
                handler._json(400, dict(error=str(e)))
                return True
            handler._json(201, dict(ok=True, exclude=ex))
            return True
        handler._json(405, dict(error="method not allowed"))
        return True

    if sub.startswith("excludes/"):
        parts = sub[len("excludes/"):].split("/")
        if method != "DELETE":
            handler._json(405, dict(error="method not allowed"))
            return True
        try:
            cat, ev = _decode_event_segments(parts)
        except ValueError as e:
            handler._json(400, dict(error=str(e)))
            return True
        removed = ctrl.remove_exclude(cat, ev)
        if not removed:
            handler._json(404, dict(error="exclude entry not found"))
            return True
        handler._json(200, dict(ok=True, removed="%s/%s" % (cat, ev)))
        return True

    # ---- Events ----
    if sub == "events" and method == "GET":
        excl_keys = set(x["key"] for x in ctrl.list_excludes())
        ev_list = CAM.list_events(handler.server.cam_root)
        items = []
        for e in ev_list:
            e_copy = dict(e)
            eid = e_copy.get("id", "")
            e_copy["excluded"] = eid in excl_keys
            items.append(e_copy)
        handler._json(200, dict(events=items, count=len(items)))
        return True

    if sub.startswith("events/"):
        rest = sub[len("events/"):]
        if method == "POST" and rest.endswith("/delete"):
            parts = rest[:-len("/delete")].split("/")
            try:
                cat, ev = _decode_event_segments(parts)
            except ValueError as e:
                handler._json(400, dict(error=str(e)))
                return True
            body, err = _read_json_body(handler, 8192)
            if err:
                handler._json(400, dict(error=err))
                return True
            scope = body.get("scope", "both")
            if scope not in ("pi_only", "nas_only", "both"):
                handler._json(400, dict(error="scope must be 'pi_only', 'nas_only', or 'both'"))
                return True
            reason = str(body.get("reason") or "")[:240]
            excluded = None
            queued_cmd = None
            nas_deleted = False
            if scope in ("pi_only", "both"):
                excluded = ctrl.add_exclude(cat, ev, delete_from_pi=True, reason=reason)
                queued_cmd = ctrl.enqueue_command(
                    "delete_event",
                    dict(category=cat, event_id=ev, key="%s/%s" % (cat, ev), reason=reason),
                )
            if scope in ("nas_only", "both"):
                try:
                    nas_deleted = _delete_nas_event(handler.server.cam_root, handler.server.trash_dir, cat, ev)
                except ValueError as e:
                    handler._json(400, dict(error=str(e)))
                    return True
            handler._json(
                200,
                dict(
                    ok=True,
                    category=cat,
                    event_id=ev,
                    scope=scope,
                    excluded=excluded,
                    queued_command=queued_cmd,
                    nas_deleted=nas_deleted,
                ),
            )
            return True

        if method == "GET":
            parts = rest.split("/")
            try:
                cat, ev = _decode_event_segments(parts)
            except ValueError as e:
                handler._json(400, dict(error=str(e)))
                return True
            key = "%s/%s" % (cat, ev)
            detail = CAM.get_event(key, handler.server.cam_root)
            if not detail:
                handler._json(404, dict(error="event not found"))
                return True
            excl_keys = set(x["key"] for x in ctrl.list_excludes())
            detail = dict(detail)
            detail["excluded"] = key in excl_keys
            handler._json(200, dict(event=detail))
            return True

        handler._json(405, dict(error="method not allowed"))
        return True

    # ---- Hooks ----
    if sub == "hooks/push-message" and method == "POST":
        body, err = _read_json_body(handler, 32768)
        if err:
            handler._json(400, dict(error=err))
            return True
        # Support both structured {title, message, type} and TeslaUSB generic webhook {value1, value2}
        if "title" in body or "message" in body or "type" in body:
            title = str(body.get("title") or "")
            message = str(body.get("message") or "")
            ev_type = str(body.get("type") or "generic")
        elif "value1" in body or "value2" in body:
            title = str(body.get("value1") or "")
            message = str(body.get("value2") or "")
            ev_type = "generic-webhook"
            low = (title + " " + message).lower()
            if "finish" in low or "archived" in low or "complete" in low:
                ev_type = "finish"
            elif "start" in low or "archiving" in low:
                ev_type = "start"
        else:
            handler._json(400, dict(error="expected {title, message, type} or {value1, value2}"))
            return True
        rec = ctrl.record_hook_event("push-message", ev_type, title=title, message=message, payload=body)
        _append_mark_event(state_dir, "push-%s" % ev_type, handler.client_address[0])
        handler._json(200, dict(ok=True, event=rec))
        return True

    if sub == "hooks/lifecycle" and method == "POST":
        body, err = _read_json_body(handler, 524288)
        if err:
            handler._json(400, dict(error=err))
            return True
        ev_type = str(body.get("event") or "").strip().lower()
        if ev_type not in ("connect", "disconnect", "plan", "wifi"):
            handler._json(400, dict(error="event must be one of: connect, disconnect, plan, wifi"))
            return True
        extra = {}
        try:
            if ev_type in ("connect", "disconnect"):
                _append_mark_event(state_dir, ev_type, handler.client_address[0])
            elif ev_type == "plan":
                extra = _save_plan(state_dir, body)
            elif ev_type == "wifi":
                extra = _append_wifi_lines(state_dir, body.get("lines", []))
        except ValueError as e:
            handler._json(400, dict(error=str(e)))
            return True
        rec = ctrl.record_hook_event("lifecycle", ev_type, title=ev_type, message=json.dumps(extra), payload=extra or body)
        handler._json(200, dict(ok=True, event=rec, result=extra))
        return True

    # ---- Daemon endpoints ----
    if sub == "daemon/poll" and method == "GET":
        try:
            timeout = float(qs.get("timeout", "25"))
        except ValueError:
            timeout = 25.0
        since = None
        if "since" in qs and qs["since"] != "":
            try:
                since = int(qs["since"])
            except ValueError:
                since = None
        payload = ctrl.poll_daemon(timeout=timeout, since_version=since)
        handler._json(200, payload)
        return True

    if sub == "daemon/ack" and method == "POST":
        body, err = _read_json_body(handler, 1048576)
        if err:
            handler._json(400, dict(error=err))
            return True
        cid = body.get("command_id")
        st = body.get("status", "acked")
        if not isinstance(cid, str) or not cid:
            handler._json(400, dict(error="command_id is required"))
            return True
        try:
            cmd = ctrl.ack_command(cid, status=st, result=body.get("result"))
        except ValueError as e:
            handler._json(400, dict(error=str(e)))
            return True
        if not cmd:
            handler._json(404, dict(error="command not found"))
            return True
        handler._json(200, dict(ok=True, command=cmd))
        return True

    if sub == "daemon/heartbeat" and method == "POST":
        body, err = _read_json_body(handler, 16384)
        if err:
            handler._json(400, dict(error=err))
            return True
        presence = ctrl.update_heartbeat(body)
        handler._json(200, dict(ok=True, daemon=presence))
        return True

    if sub == "daemon/recent-scan" and method == "POST":
        body, err = _read_json_body(handler, 4194304)
        if err:
            handler._json(400, dict(error=err))
            return True
        try:
            res = ctrl.store_recent_push(body)
        except ValueError as e:
            handler._json(400, dict(error=str(e)))
            return True
        handler._json(200, res)
        return True

    if sub == "daemon/connectivity-logs" and method == "POST":
        body, err = _read_json_body(handler, 524288)
        if err:
            handler._json(400, dict(error=err))
            return True
        events = body.get("events")
        if not isinstance(events, list):
            handler._json(400, dict(error="field 'events' (list) is required"))
            return True
        try:
            stats = ctrl.ingest_connectivity_events(events)
        except ValueError as e:
            handler._json(400, dict(error=str(e)))
            return True
        handler._json(200, dict(ok=True, **stats))
        return True

    handler._json(404, dict(error="unknown api v1 endpoint"))
    return True
