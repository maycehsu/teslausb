"""Thread-safe persistent control store for TeslaUSB server (SQLite + wakeup bus).

Manages:
  - Persistent upload pause switch (survives restarts; works when Pi is offline or online)
  - Pi daemon presence & heartbeat metadata
  - Command queue with real-time Condition wakeup for HTTP long-polling
  - Persistent exclude list (for archive-filter on the Pi)
  - Hook lifecycle / push-message event log
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

import wifi_aps as WA

VALID_COMMAND_TYPES = (
    "interrupt_upload",
    "resume_upload",
    "exclude_event",
    "delete_event",
    "sync_chime",
    "restart_transfer",
    "recent_scan",
    "recent_enqueue",
    "recent_cancel",
    "recent_status",
    "custom",
)
VALID_CATEGORIES = ("SentryClips", "SavedClips", "RecentClips")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
DAEMON_ONLINE_TTL = 45.0
PRESENCE_GAPS_KEY = "daemon_presence_gaps"
DEFAULT_SENTRY_SETTINGS = dict(sentry_on_transfer=True, sentry_min_battery_pct=20, updated_at=None, updated_by="system")
CONN_EVENTS_MAX = 2000  # legacy name; retention is now split (see below)
# ssid_scan rows are high-frequency (driving scans) and must never evict real connection events.
CONN_SCAN_MAX = 2000
CONN_NONSCAN_MAX = 5000
SCAN_STEPS = ("ssid_scan", "ssid_scan_detail")
VALID_CONN_TIERS = ("basic", "advanced")
BASIC_CONN_STEPS = ("ssid_scan", "ssid_connected", "tailscale_connected", "nas_connected", "error")
VALID_FAILED_STEPS = ("ssid_scan", "ssid_connected", "tailscale_connected", "nas_connected", "unknown")


def validate_event_ref(category, event_id):
    """Strictly validate (category, event_id) against path traversal."""
    if not isinstance(category, str) or category not in VALID_CATEGORIES:
        raise ValueError("invalid category; expected one of: %s" % ", ".join(VALID_CATEGORIES))
    if not isinstance(event_id, str) or not EVENT_ID_RE.match(event_id):
        raise ValueError("invalid event_id")
    if event_id in (".", "..") or ".." in event_id or "/" in event_id or "\\" in event_id:
        raise ValueError("invalid event_id")
    return category, event_id



FUTURE_TS_TOLERANCE_SEC = 300.0


def _correct_future_ts(ts_epoch, received_at, meta_in=None):
    """Return ts_epoch unless it is more than FUTURE_TS_TOLERANCE_SEC ahead of received_at; then use the
    Pi's pre-shift orig_ts_epoch when that one is sane, otherwise received_at."""
    try:
        ts_epoch = float(ts_epoch)
        received_at = float(received_at)
    except (TypeError, ValueError):
        return ts_epoch
    if ts_epoch <= received_at + FUTURE_TS_TOLERANCE_SEC:
        return ts_epoch
    orig = None
    if isinstance(meta_in, dict) and meta_in.get("orig_ts_epoch") is not None:
        try:
            orig = float(meta_in.get("orig_ts_epoch"))
        except (TypeError, ValueError):
            orig = None
    if orig is not None and 0 < orig <= received_at + FUTURE_TS_TOLERANCE_SEC:
        return orig
    return received_at


class ControlStore:
    def __init__(self, state_dir, on_change=None):
        self.state_dir = state_dir
        os.makedirs(self.state_dir, exist_ok=True)
        self.db_path = os.path.join(self.state_dir, "control.db")
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._version = 1
        self._active_polls = 0
        self._on_change = on_change
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_db()
        try:
            self.archive_connectivity_events()
            import conn_sessions as _CS
            if hasattr(_CS, "backfill_connection_sessions"):
                _CS.backfill_connection_sessions(self)
        except Exception:
            pass

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    @contextmanager
    def connection_session_transaction(self):
        """Serialize a session snapshot and publish all derived state in one transaction.

        The same reentrant lock protects ingest and presence updates, so a rebuild cannot
        label old results with a newer input revision. Session writers defer their commit
        until this scope succeeds; a failed rebuild leaves both rows and signatures intact.
        """
        with self._lock:
            if getattr(self, "_session_sync_depth", 0):
                yield
                return
            self._conn.execute("SAVEPOINT connection_session_sync")
            self._session_sync_depth = 1
            try:
                yield
            except BaseException:
                self._conn.execute("ROLLBACK TO SAVEPOINT connection_session_sync")
                self._conn.execute("RELEASE SAVEPOINT connection_session_sync")
                raise
            else:
                self._conn.execute("RELEASE SAVEPOINT connection_session_sync")
                if self._conn.in_transaction:
                    self._conn.commit()
            finally:
                self._session_sync_depth = 0

    def _commit_session_update(self):
        if not getattr(self, "_session_sync_depth", 0):
            self._conn.commit()

    def _init_db(self):
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA secure_delete=ON")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    dispatched_at REAL,
                    completed_at REAL,
                    result TEXT
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_commands_status_created ON commands(status, created_at)")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS excludes (
                    category TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    delete_from_pi INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    PRIMARY KEY (category, event_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS hook_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS connectivity_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    seq INTEGER NOT NULL DEFAULT 0,
                    timestamp TEXT NOT NULL,
                    ts_epoch REAL NOT NULL,
                    tier TEXT NOT NULL,
                    step TEXT NOT NULL,
                    failed_step TEXT,
                    ssid TEXT,
                    rssi_dbm INTEGER,
                    detail TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    meta TEXT NOT NULL DEFAULT '{}',
                    received_at REAL NOT NULL
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_conn_events_ts ON connectivity_events(ts_epoch DESC, seq DESC, id DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_conn_events_tier_ts ON connectivity_events(tier, ts_epoch DESC, seq DESC, id DESC)")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS connection_sessions (
                    session_id TEXT PRIMARY KEY,
                    start_ts REAL NOT NULL,
                    end_ts REAL,
                    last_ts REAL,
                    ssid TEXT,
                    status TEXT,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    transfer_bytes INTEGER NOT NULL DEFAULT 0,
                    transfer_files INTEGER NOT NULL DEFAULT 0,
                    pending_files INTEGER,
                    pending_events INTEGER,
                    updated_at REAL NOT NULL,
                    payload_json TEXT NOT NULL,
                    source_json TEXT NOT NULL DEFAULT '{}',
                    summary_json TEXT
                )
                """
            )
            cols = {r[1] for r in cur.execute("PRAGMA table_info(connection_sessions)").fetchall()}
            if "summary_json" not in cols:
                cur.execute("ALTER TABLE connection_sessions ADD COLUMN summary_json TEXT")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_connection_sessions_start ON connection_sessions(start_ts DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_connection_sessions_active ON connection_sessions(is_active)")
            # Initialize default pause state if absent
            if cur.execute("SELECT 1 FROM kv WHERE key='upload_paused'").fetchone() is None:
                default_pause = dict(paused=False, updated_at=None, updated_by="system", reason="")
                cur.execute("INSERT INTO kv(key, value) VALUES('upload_paused', ?)", (json.dumps(default_pause),))
            self._conn.commit()

    def _bump(self):
        self._version += 1
        self._cond.notify_all()
        cb = self._on_change
        if cb:
            try:
                cb()
            except Exception:
                pass

    def _kv_get(self, key, default=None):
        row = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return default

    def _kv_set(self, key, val):
        self._conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(val, ensure_ascii=False)),
        )

    # ---- Pause switch ----
    def get_pause(self):
        with self._lock:
            st = self._kv_get("upload_paused") or dict(paused=False, updated_at=None, updated_by="system", reason="")
            return dict(st)

    def set_pause(self, paused, updated_by="api", reason="", interrupt_now=False, resume_now=False):
        paused = bool(paused)
        now = time.time()
        queued_cmd = None
        with self._lock:
            st = dict(
                paused=paused,
                updated_at=now,
                updated_by=str(updated_by or "api")[:64],
                reason=str(reason or "")[:240],
            )
            self._kv_set("upload_paused", st)
            if paused and interrupt_now:
                queued_cmd = self._insert_command("interrupt_upload", dict(reason=st["reason"]))
            elif (not paused) and resume_now:
                queued_cmd = self._insert_command("resume_upload", dict(reason=st["reason"]))
            self._conn.commit()
            self._bump()
        return st, queued_cmd

    # ---- Transfer sentry settings ----
    def get_sentry_settings(self):
        with self._lock:
            st = self._kv_get("sentry_settings")
            if not isinstance(st, dict):
                st = dict(DEFAULT_SENTRY_SETTINGS)
            out = dict(DEFAULT_SENTRY_SETTINGS)
            if isinstance(st.get("sentry_on_transfer"), bool):
                out["sentry_on_transfer"] = st["sentry_on_transfer"]
            pct = st.get("sentry_min_battery_pct")
            if isinstance(pct, int) and not isinstance(pct, bool) and 0 <= pct <= 100:
                out["sentry_min_battery_pct"] = pct
            out["updated_at"] = st.get("updated_at")
            out["updated_by"] = st.get("updated_by") or "system"
            return out

    def set_sentry_settings(self, sentry_on_transfer=None, sentry_min_battery_pct=None, updated_by="api"):
        """Update transfer-sentry settings. Omitted (None) fields keep their current value."""
        if sentry_on_transfer is None and sentry_min_battery_pct is None:
            raise ValueError("sentry_on_transfer or sentry_min_battery_pct required")
        if sentry_on_transfer is not None and not isinstance(sentry_on_transfer, bool):
            raise ValueError("sentry_on_transfer must be a boolean")
        if sentry_min_battery_pct is not None:
            v = sentry_min_battery_pct
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError("sentry_min_battery_pct must be an integer 0-100")
            if not 0 <= v <= 100:
                raise ValueError("sentry_min_battery_pct must be between 0 and 100")
            sentry_min_battery_pct = v
        with self._lock:
            cur = self.get_sentry_settings()
            st = dict(
                sentry_on_transfer=cur["sentry_on_transfer"] if sentry_on_transfer is None else sentry_on_transfer,
                sentry_min_battery_pct=cur["sentry_min_battery_pct"] if sentry_min_battery_pct is None else sentry_min_battery_pct,
                updated_at=time.time(),
                updated_by=str(updated_by or "api")[:64],
            )
            self._kv_set("sentry_settings", st)
            self._conn.commit()
            self._bump()
        return self.sentry_state()

    def sentry_state(self):
        """Settings plus what the Pi daemon last reported it has applied."""
        st = self.get_sentry_settings()
        d = self.get_daemon_status()
        synced_on = d.get("synced_sentry_on_transfer")
        synced_pct = d.get("synced_sentry_min_battery_pct")
        reported = isinstance(synced_on, bool) and isinstance(synced_pct, int)
        st["pi"] = dict(
            reported=reported,
            synced_sentry_on_transfer=synced_on if isinstance(synced_on, bool) else None,
            synced_sentry_min_battery_pct=synced_pct if isinstance(synced_pct, int) and not isinstance(synced_pct, bool) else None,
            in_sync=bool(reported and synced_on == st["sentry_on_transfer"] and synced_pct == st["sentry_min_battery_pct"]),
            connected=bool(d.get("connected")),
            last_seen=d.get("last_seen"),
            last_battery_pct=d.get("last_battery_pct"),
            last_battery_at=d.get("last_battery_at"),
            last_sentry_decision=d.get("last_sentry_decision"),
        )
        return st

    # ---- Daemon presence ----
    def update_heartbeat(self, data):
        now = time.time()
        with self._lock:
            cur = self._kv_get("daemon_presence") or {}
            self._track_presence_locked(cur, data, now)
            cur["last_seen"] = now
            for k in (
                "daemon_version", "current_ssid", "signal_dbm", "freq", "rate",
                "upload_state", "synced_pause_state",
                "tailscale_online", "tailscale_state", "tailscale_ip", "tailscale_hostname", "tailscale_derp",
                "tailscale_path", "tailscale_path_derp",
                "synced_sentry_on_transfer", "synced_sentry_min_battery_pct",
                "last_battery_pct", "last_battery_at", "last_sentry_decision",
            ):
                if k in data and data[k] is not None:
                    cur[k] = data[k]
            rq = data.get("recent_queue")
            if isinstance(rq, dict):
                self._kv_set("recent_progress", dict(rq, received_at=now))
            # Accept "ssid" alias
            if "ssid" in data and data["ssid"] is not None:
                cur["current_ssid"] = data["ssid"]
            self._kv_set("daemon_presence", cur)
            self._wifi_note_heartbeat_locked(data)
            self._conn.commit()
            self._bump()
            return self.get_daemon_status()

    # ---- Server-observed daemon presence: offline gaps (written only on reconnect, not per heartbeat) ----
    PRESENCE_KEEP = 300

    def _track_presence_locked(self, cur, data, now):
        """Remember when the daemon link dropped (last heartbeat before the gap) and when it came back.

        cur is the stored presence BEFORE this heartbeat updates last_seen. A gap is recorded only when the
        daemon comes back after being offline longer than DAEMON_ONLINE_TTL, so there is one write per gap.
        boot_id (new daemons only) lets the session view tell a reboot from a plain Wi-Fi drop.
        """
        prev_seen = cur.get("last_seen")
        prev_boot = cur.get("boot_id")
        boot = data.get("boot_id")
        boot = str(boot)[:64] if boot else None
        try:
            gap = prev_seen is not None and (now - float(prev_seen)) > DAEMON_ONLINE_TTL
        except (TypeError, ValueError):
            gap = False
        if gap:
            gaps = self._kv_get(PRESENCE_GAPS_KEY) or []
            rec = {"offline_ts": float(prev_seen), "online_ts": now,
                   "prev_boot_id": prev_boot, "boot_id": boot}
            if isinstance(data.get("boot_power_loss"), bool):
                rec["power_loss"] = data.get("boot_power_loss")
            gaps.append(rec)
            self._kv_set(PRESENCE_GAPS_KEY, gaps[-self.PRESENCE_KEEP:])
        if boot and not gap:
            gaps = self._kv_get(PRESENCE_GAPS_KEY) or []
            if gaps and not gaps[-1].get("boot_id") and gaps[-1].get("online_ts") and now - float(gaps[-1]["online_ts"]) <= 300:
                gaps[-1]["boot_id"] = boot
                if not gaps[-1].get("prev_boot_id") and prev_boot:
                    gaps[-1]["prev_boot_id"] = prev_boot
                if isinstance(data.get("boot_power_loss"), bool):
                    gaps[-1]["power_loss"] = data.get("boot_power_loss")
                self._kv_set(PRESENCE_GAPS_KEY, gaps)
        if boot:
            cur["boot_id"] = boot
        if isinstance(data.get("boot_power_loss"), bool):
            cur["boot_power_loss"] = data.get("boot_power_loss")

    def get_presence_gaps(self):
        """Offline gaps observed by the Server, plus the current open gap when the daemon is offline now."""
        now = time.time()
        with self._lock:
            gaps = list(self._kv_get(PRESENCE_GAPS_KEY) or [])
            cur = self._kv_get("daemon_presence") or {}
        last_seen = cur.get("last_seen")
        connected = (self._active_polls > 0) or (last_seen is not None and (now - float(last_seen)) <= DAEMON_ONLINE_TTL)
        if last_seen is not None and not connected:
            gaps.append({"offline_ts": float(last_seen), "online_ts": None,
                         "prev_boot_id": cur.get("boot_id"), "boot_id": None, "open": True})
        return gaps

    def get_daemon_status(self):
        now = time.time()
        with self._lock:
            cur = self._kv_get("daemon_presence") or {}
            last_seen = cur.get("last_seen")
            connected = (self._active_polls > 0) or (last_seen is not None and (now - float(last_seen)) <= DAEMON_ONLINE_TTL)
            return dict(
                connected=bool(connected),
                active_polls=self._active_polls,
                last_seen=last_seen,
                daemon_version=cur.get("daemon_version"),
                current_ssid=cur.get("current_ssid"),
                signal_dbm=cur.get("signal_dbm"),
                freq=cur.get("freq"),
                rate=cur.get("rate"),
                upload_state=cur.get("upload_state"),
                synced_pause_state=cur.get("synced_pause_state"),
                tailscale_online=cur.get("tailscale_online"),
                tailscale_state=cur.get("tailscale_state"),
                tailscale_ip=cur.get("tailscale_ip"),
                tailscale_hostname=cur.get("tailscale_hostname"),
                tailscale_derp=cur.get("tailscale_derp"),
                tailscale_path=cur.get("tailscale_path"),
                tailscale_path_derp=cur.get("tailscale_path_derp") or None,
                synced_sentry_on_transfer=cur.get("synced_sentry_on_transfer"),
                synced_sentry_min_battery_pct=cur.get("synced_sentry_min_battery_pct"),
                last_battery_pct=cur.get("last_battery_pct"),
                last_battery_at=cur.get("last_battery_at"),
                last_sentry_decision=cur.get("last_sentry_decision"),
                boot_id=cur.get("boot_id"),
                boot_power_loss=cur.get("boot_power_loss"),
            )

    # ---- Command queue ----
    def _row_to_cmd(self, row):
        if row is None:
            return None
        return dict(
            id=row["id"],
            type=row["type"],
            payload=json.loads(row["payload"]) if row["payload"] else {},
            status=row["status"],
            created_at=row["created_at"],
            dispatched_at=row["dispatched_at"],
            completed_at=row["completed_at"],
            result=json.loads(row["result"]) if row["result"] else None,
        )

    def _insert_command(self, cmd_type, payload=None):
        if cmd_type not in VALID_COMMAND_TYPES:
            raise ValueError("invalid command type; expected one of: %s" % ", ".join(VALID_COMMAND_TYPES))
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        cid = uuid.uuid4().hex[:16]
        now = time.time()
        self._conn.execute(
            "INSERT INTO commands(id, type, payload, status, created_at) VALUES(?, ?, ?, 'queued', ?)",
            (cid, cmd_type, json.dumps(payload, ensure_ascii=False), now),
        )
        return dict(
            id=cid,
            type=cmd_type,
            payload=payload,
            status="queued",
            created_at=now,
            dispatched_at=None,
            completed_at=None,
            result=None,
        )

    def enqueue_command(self, cmd_type, payload=None):
        with self._lock:
            cmd = self._insert_command(cmd_type, payload)
            self._conn.commit()
            self._bump()
            return cmd

    RESTART_STALE_SEC = 180.0

    def restart_transfer_status(self):
        """Latest restart_transfer command (for UI feedback), or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM commands WHERE type='restart_transfer' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return self._row_to_cmd(row)

    def request_restart_transfer(self, updated_by="web-ui", live_uploading=False):
        """Queue a restart_transfer command for the Pi.
        Returns (http_status, payload). Rejects when Pi offline, uploading, paused, or already pending."""
        now = time.time()
        with self._lock:
            ds = self.get_daemon_status()
            if not ds.get("connected"):
                return 409, dict(ok=False, error="offline", message="Pi 目前離線，無法重啟傳輸")
            if ds.get("upload_state") == "uploading" or live_uploading:
                return 409, dict(ok=False, error="uploading", message="目前正在傳輸中")
            if self.get_pause().get("paused"):
                return 409, dict(ok=False, error="paused", message="上傳已暫停，請先恢復上傳")
            rows = self._conn.execute(
                "SELECT * FROM commands WHERE type='restart_transfer' AND status IN ('queued', 'dispatched') ORDER BY created_at ASC"
            ).fetchall()
            for r in rows:
                ref = r["dispatched_at"] or r["created_at"]
                if now - float(ref) > self.RESTART_STALE_SEC:
                    self._conn.execute(
                        "UPDATE commands SET status='failed', completed_at=?, result=? WHERE id=?",
                        (now, json.dumps({"error": "timeout", "message": "Pi 未在時限內回應"}), r["id"]),
                    )
                else:
                    self._conn.commit()
                    return 200, dict(ok=True, duplicate=True, command=self._row_to_cmd(r),
                                     message="已送出重啟傳輸指令，等待 Pi 回應…")
            cmd = self._insert_command("restart_transfer", dict(requested_by=str(updated_by or "web-ui")[:64]))
            self._conn.commit()
            self._bump()
            return 200, dict(ok=True, duplicate=False, command=cmd, message="已送出重啟傳輸指令…")

    # ---- On-demand RecentClips range upload (Pi keeps the durable queue on /mutable) ----
    RECENT_TYPES = ("recent_scan", "recent_enqueue", "recent_cancel", "recent_status")

    def _recent_store_result_locked(self, ctype, status, result, now):
        if not isinstance(result, dict):
            return
        if isinstance(result.get("scan"), dict):
            self._kv_set("recent_scan", dict(result["scan"], received_at=now))
        if isinstance(result.get("queue"), dict):
            self._kv_set("recent_queue", dict(result["queue"], received_at=now, source="command"))
        if ctype == "recent_scan":
            self._kv_set("recent_scan_done", dict(at=now, status=status))

    def store_recent_push(self, data):
        """Pi daemon push (POST /api/v1/daemon/recent-scan): store the scan (and queue, if sent) in the
        same kv entries that recent_state() reads. Raises ValueError on a malformed payload."""
        if not isinstance(data, dict) or not isinstance(data.get("scan"), dict):
            raise ValueError("field 'scan' (object) is required")
        scan = data["scan"]
        if "segments" in scan and not isinstance(scan.get("segments"), list):
            raise ValueError("scan.segments must be a list")
        queue = data.get("queue")
        if queue is not None and not isinstance(queue, dict):
            raise ValueError("field 'queue' must be an object")
        reason = str(data.get("reason") or "auto")[:40]
        now = time.time()
        with self._lock:
            self._kv_set("recent_scan", dict(scan, received_at=now, source="auto", reason=reason))
            if isinstance(queue, dict):
                self._kv_set("recent_queue", dict(queue, received_at=now, source="auto"))
            self._kv_set("recent_scan_done", dict(at=now, status="acked", source="auto"))
            self._conn.commit()
            self._bump()
        return dict(ok=True, received_at=now)

    def recent_state(self):
        """Latest scan + queue as reported by the Pi, plus the latest command of each recent_* type."""
        with self._lock:
            scan = self._kv_get("recent_scan")
            queue = self._kv_get("recent_queue")
            prog = self._kv_get("recent_progress")
            cmds = {}
            for t in self.RECENT_TYPES:
                row = self._conn.execute(
                    "SELECT * FROM commands WHERE type=? ORDER BY created_at DESC LIMIT 1", (t,)).fetchone()
                c = self._row_to_cmd(row)
                if c is not None:
                    c = dict((k, c.get(k)) for k in ("id", "type", "status", "created_at", "completed_at", "payload"))
                    res = self._row_to_cmd(row).get("result")
                    if isinstance(res, dict) and res.get("error"):
                        c["error"] = str(res.get("error"))[:200]
                    if isinstance(res, dict) and "triggered" in res:
                        c["triggered"] = bool(res.get("triggered"))
                cmds[t] = c
            ds = self.get_daemon_status()
        if isinstance(queue, dict) and isinstance(prog, dict) and (prog.get("received_at") or 0) > (queue.get("received_at") or 0):
            by_id = dict((it.get("id"), it) for it in prog.get("items") or [] if isinstance(it, dict))
            items = []
            for it in queue.get("items") or []:
                it = dict(it)
                p = by_id.get(it.get("id"))
                if p:
                    for k in ("status", "done", "pending", "expired", "total", "bytes_done", "bytes_pending", "finished_at"):
                        if p.get(k) is not None:
                            it[k] = p[k]
                items.append(it)
            queue = dict(queue, items=items, active=prog.get("active", queue.get("active")),
                         pending_files=prog.get("pending_files", queue.get("pending_files")),
                         pending_bytes=prog.get("pending_bytes", queue.get("pending_bytes")),
                         received_at=prog.get("received_at"))
        return dict(scan=scan, queue=queue, commands=cmds, connected=bool(ds.get("connected")),
                    upload_state=ds.get("upload_state"), paused=bool(self.get_pause().get("paused")), t=time.time())

    def recent_request(self, ctype, payload=None, updated_by="web-ui"):
        """Queue a recent_* command. Returns (http_status, payload)."""
        if ctype not in self.RECENT_TYPES:
            return 400, dict(ok=False, error="invalid recent command")
        payload = dict(payload or {})
        payload["requested_by"] = str(updated_by or "web-ui")[:64]
        with self._lock:
            ds = self.get_daemon_status()
            if not ds.get("connected"):
                return 409, dict(ok=False, error="offline", message="Pi 目前離線，請等車輛回到 Wi-Fi 範圍後再試")
            if ctype in ("recent_scan", "recent_status"):
                rows = self._conn.execute(
                    "SELECT * FROM commands WHERE type=? AND status IN ('queued', 'dispatched') ORDER BY created_at ASC",
                    (ctype,)).fetchall()
                if rows:
                    return 200, dict(ok=True, duplicate=True, command=self._row_to_cmd(rows[0]),
                                     message="已送出，等待 Pi 回應…")
            cmd = self._insert_command(ctype, payload)
            self._conn.commit()
            self._bump()
        msg = {"recent_scan": "已要求 Pi 掃描循環錄影…", "recent_enqueue": "已送出上傳請求…",
               "recent_cancel": "已送出取消請求…", "recent_status": "已要求 Pi 回報佇列…"}[ctype]
        return 200, dict(ok=True, duplicate=False, command=cmd, message=msg)

    def list_commands(self, status=None, limit=50):
        limit = max(1, min(200, int(limit)))
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM commands WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM commands ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_cmd(r) for r in rows]

    def get_command(self, command_id):
        with self._lock:
            row = self._conn.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            return self._row_to_cmd(row)

    def cancel_command(self, command_id):
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            if row is None:
                return None, "not_found"
            if row["status"] != "queued":
                return self._row_to_cmd(row), "not_queued"
            self._conn.execute(
                "UPDATE commands SET status='canceled', completed_at=? WHERE id=?",
                (now, command_id),
            )
            self._conn.commit()
            self._bump()
            return self.get_command(command_id), "ok"

    def ack_command(self, command_id, status="acked", result=None):
        if status not in ("acked", "failed"):
            raise ValueError("status must be 'acked' or 'failed'")
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE commands SET status=?, completed_at=?, result=? WHERE id=?",
                (status, now, json.dumps(result, ensure_ascii=False) if result is not None else None, command_id),
            )
            if row["type"] in self.RECENT_TYPES:
                self._recent_store_result_locked(row["type"], status, result, now)
            self._conn.commit()
            self._bump()
            return self.get_command(command_id)

    def pending_command_count(self):
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM commands WHERE status IN ('queued', 'dispatched')").fetchone()
            return int(row["n"]) if row else 0

    def _claim_queued_commands(self):
        now = time.time()
        rows = self._conn.execute(
            "SELECT * FROM commands WHERE status='queued' ORDER BY created_at ASC LIMIT 50"
        ).fetchall()
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        for cid in ids:
            self._conn.execute(
                "UPDATE commands SET status='dispatched', dispatched_at=? WHERE id=?",
                (now, cid),
            )
        self._conn.commit()
        claimed = []
        for r in rows:
            c = self._row_to_cmd(r)
            c["status"] = "dispatched"
            c["dispatched_at"] = now
            claimed.append(c)
        return claimed

    def poll_daemon(self, timeout=25.0, since_version=None):
        timeout = max(0.0, min(60.0, float(timeout)))
        deadline = time.monotonic() + timeout
        with self._lock:
            self._active_polls += 1
            cur = self._kv_get("daemon_presence") or {}
            self._track_presence_locked(cur, {}, time.time())
            cur["last_seen"] = time.time()
            self._kv_set("daemon_presence", cur)
            self._conn.commit()
            try:
                while True:
                    cmds = self._claim_queued_commands()
                    changed = since_version is not None and self._version != since_version
                    if cmds or changed:
                        return self._daemon_payload(cmds)
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return self._daemon_payload([])
                    self._cond.wait(timeout=rem)
            finally:
                self._active_polls = max(0, self._active_polls - 1)
                cur = self._kv_get("daemon_presence") or {}
                self._track_presence_locked(cur, {}, time.time())
                cur["last_seen"] = time.time()
                self._kv_set("daemon_presence", cur)
                self._conn.commit()

    def _daemon_payload(self, commands):
        return dict(
            version=self._version,
            upload_paused=self.get_pause(),
            sentry_settings=self.get_sentry_settings(),
            wifi_ap_settings=self.wifi_ap_daemon_payload(),
            excludes=self.list_excludes(),
            commands=commands,
        )

    # ---- Excludes ----
    def list_excludes(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT category, event_id, delete_from_pi, reason, created_at FROM excludes ORDER BY created_at DESC"
            ).fetchall()
            return [
                dict(
                    category=r["category"],
                    event_id=r["event_id"],
                    key="%s/%s" % (r["category"], r["event_id"]),
                    delete_from_pi=bool(r["delete_from_pi"]),
                    reason=r["reason"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def add_exclude(self, category, event_id, delete_from_pi=False, reason=""):
        category, event_id = validate_event_ref(category, event_id)
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO excludes(category, event_id, delete_from_pi, reason, created_at)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(category, event_id) DO UPDATE SET
                    delete_from_pi=MAX(excludes.delete_from_pi, excluded.delete_from_pi),
                    reason=CASE WHEN excluded.reason != '' THEN excluded.reason ELSE excludes.reason END
                """,
                (category, event_id, 1 if delete_from_pi else 0, str(reason or "")[:240], now),
            )
            self._conn.commit()
            self._bump()
            row = self._conn.execute(
                "SELECT category, event_id, delete_from_pi, reason, created_at FROM excludes WHERE category=? AND event_id=?",
                (category, event_id),
            ).fetchone()
            return dict(
                category=row["category"],
                event_id=row["event_id"],
                key="%s/%s" % (row["category"], row["event_id"]),
                delete_from_pi=bool(row["delete_from_pi"]),
                reason=row["reason"],
                created_at=row["created_at"],
            )

    def remove_exclude(self, category, event_id):
        category, event_id = validate_event_ref(category, event_id)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM excludes WHERE category=? AND event_id=?",
                (category, event_id),
            )
            self._conn.commit()
            if cur.rowcount > 0:
                self._bump()
                return True
            return False

    # ---- Hook events ----
    def record_hook_event(self, source, event_type, title="", message="", payload=None):
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO hook_events(source, event_type, title, message, payload, created_at) VALUES(?, ?, ?, ?, ?, ?)",
                (
                    str(source)[:32],
                    str(event_type)[:64],
                    str(title or "")[:240],
                    str(message or "")[:2000],
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                ),
            )
            # Keep table bounded to last 500 events
            self._conn.execute(
                "DELETE FROM hook_events WHERE id NOT IN (SELECT id FROM hook_events ORDER BY id DESC LIMIT 500)"
            )
            self._conn.commit()
            self._bump()
            return dict(
                id=cur.lastrowid,
                source=source,
                event_type=event_type,
                title=title,
                message=message,
                payload=payload or {},
                created_at=now,
            )

    def list_hook_events(self, limit=30):
        limit = max(1, min(200, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM hook_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                dict(
                    id=r["id"],
                    source=r["source"],
                    event_type=r["event_type"],
                    title=r["title"],
                    message=r["message"],
                    payload=json.loads(r["payload"]) if r["payload"] else {},
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    # ---- Structured network connectivity events (Basic & Advanced) ----
    @staticmethod
    def _row_to_conn_event(r):
        if r is None:
            return None
        try:
            meta = json.loads(r["meta"]) if r["meta"] else {}
        except ValueError:
            meta = {}
        return dict(
            id=r["event_id"],
            seq=r["seq"],
            timestamp=r["timestamp"],
            ts_epoch=r["ts_epoch"],
            tier=r["tier"],
            step=r["step"],
            failed_step=r["failed_step"],
            ssid=r["ssid"],
            rssi_dbm=r["rssi_dbm"],
            detail=r["detail"],
            error=r["error"],
            meta=meta,
            received_at=r["received_at"],
        )

    def ingest_connectivity_events(self, events):
        if not isinstance(events, list):
            raise ValueError("events must be a list")
        if len(events) > 200:
            raise ValueError("at most 200 events per batch")
        now = time.time()
        ingested = 0
        duplicates = 0
        rejected = 0
        with self._lock:
            cur = self._conn.cursor()
            for idx, ev in enumerate(events):
                if not isinstance(ev, dict):
                    rejected += 1
                    continue
                step = str(ev.get("step") or "").strip()[:48]
                if not step:
                    rejected += 1
                    continue
                tier = str(ev.get("tier") or ("basic" if step in BASIC_CONN_STEPS else "advanced")).strip().lower()
                if tier not in VALID_CONN_TIERS:
                    tier = "basic" if step in BASIC_CONN_STEPS else "advanced"
                try:
                    seq = int(ev.get("seq", 0))
                except (TypeError, ValueError):
                    seq = 0
                try:
                    ts_epoch = float(ev.get("ts_epoch")) if ev.get("ts_epoch") is not None else now
                except (TypeError, ValueError):
                    ts_epoch = now
                # A Pi event cannot legitimately be stamped in the future relative to when the Server
                # receives it (buffered offline events are older). The Pi clock-jump correction used to
                # mistake suspend/resume for an NTP step and pushed post-wake events (e.g. sentry_on)
                # hours into the future, pinning old sessions as the newest. Undo such a shift.
                fixed = _correct_future_ts(ts_epoch, now, ev.get("meta"))
                corrected = fixed != ts_epoch
                ts_epoch = fixed
                ts_str = str(ev.get("timestamp") or "").strip()[:40]
                if not ts_str or corrected:
                    ts_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_epoch))
                if corrected:
                    meta_c = dict(ev.get("meta")) if isinstance(ev.get("meta"), dict) else {}
                    meta_c["server_ts_corrected"] = True
                    ev = dict(ev, meta=meta_c)
                event_id = str(ev.get("id") or "").strip()[:120]
                if not event_id:
                    event_id = "srv-%d-%d-%s" % (int(ts_epoch * 1000), seq or idx, uuid.uuid4().hex[:8])
                failed_step = ev.get("failed_step")
                if failed_step is not None:
                    failed_step = str(failed_step).strip()[:48] or None
                elif step == "error":
                    failed_step = "unknown"
                ssid = ev.get("ssid")
                if ssid is not None:
                    ssid = str(ssid).strip()[:64] or None
                    if ssid == "-":
                        ssid = None
                rssi_dbm = ev.get("rssi_dbm")
                if rssi_dbm is not None and rssi_dbm != "" and rssi_dbm != "-":
                    try:
                        rssi_dbm = int(rssi_dbm)
                    except (TypeError, ValueError):
                        rssi_dbm = None
                else:
                    rssi_dbm = None
                detail = str(ev.get("detail") or "")[:500]
                error = ev.get("error")
                if error is not None:
                    error = str(error)[:500] or None
                meta = ev.get("meta")
                if not isinstance(meta, dict):
                    meta = {}
                cur.execute(
                    """
                    INSERT OR IGNORE INTO connectivity_events(
                        event_id, seq, timestamp, ts_epoch, tier, step, failed_step,
                        ssid, rssi_dbm, detail, error, meta, received_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id, seq, ts_str, ts_epoch, tier, step, failed_step,
                        ssid, rssi_dbm, detail, error, json.dumps(meta, ensure_ascii=False), now,
                    ),
                )
                if cur.rowcount > 0:
                    ingested += 1
                else:
                    duplicates += 1
            if ingested > 0:
                # Snapshot raw events into the session archive BEFORE any pruning, so connection
                # history survives even if raw rows are later removed.
                try:
                    self._archive_conn_events_locked()
                except Exception:
                    pass
                self._prune_connectivity_locked()
                self._conn.commit()
                self._bump()
            total = self._conn.execute("SELECT COUNT(*) FROM connectivity_events").fetchone()[0]
        if ingested > 0:
            try:
                import conn_sessions as _CS
                _CS.sync_connection_sessions(self, None)
            except Exception:
                pass
        return dict(ingested=ingested, duplicates=duplicates, rejected=rejected, total=total)

    def list_connectivity_events(self, level="basic", limit=100, since_epoch=None):
        lvl = str(level or "basic").strip().lower()
        if lvl not in ("basic", "advanced", "all"):
            lvl = "basic"
        limit = max(1, min(500, int(limit)))
        with self._lock:
            where = []
            params = []
            if lvl == "basic":
                where.append("tier = 'basic'")
            if since_epoch is not None:
                try:
                    where.append("ts_epoch >= ?")
                    params.append(float(since_epoch))
                except (TypeError, ValueError):
                    pass
            sql = "SELECT * FROM connectivity_events"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY ts_epoch DESC, seq DESC, id DESC LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_conn_event(r) for r in rows]

    def get_connectivity_summary(self):
        with self._lock:
            err_row = self._conn.execute(
                "SELECT * FROM connectivity_events WHERE step = 'error' ORDER BY ts_epoch DESC, seq DESC, id DESC LIMIT 1"
            ).fetchone()
            last_error = self._row_to_conn_event(err_row) if err_row else None
            milestones = {}
            for st in ("ssid_scan", "ssid_connected", "tailscale_connected", "nas_connected"):
                row = self._conn.execute(
                    "SELECT * FROM connectivity_events WHERE tier = 'basic' AND step = ? ORDER BY ts_epoch DESC, seq DESC, id DESC LIMIT 1",
                    (st,),
                ).fetchone()
                milestones[st] = self._row_to_conn_event(row) if row else None
            c_basic = self._conn.execute("SELECT COUNT(*) FROM connectivity_events WHERE tier = 'basic'").fetchone()[0]
            c_adv = self._conn.execute("SELECT COUNT(*) FROM connectivity_events WHERE tier = 'advanced'").fetchone()[0]
            c_err = self._conn.execute("SELECT COUNT(*) FROM connectivity_events WHERE step = 'error'").fetchone()[0]
            return dict(
                last_disconnect_step=(last_error.get("failed_step") or "unknown") if last_error else None,
                last_error=last_error,
                milestones=milestones,
                counts=dict(basic=c_basic, advanced=c_adv, total=c_basic + c_adv, errors=c_err),
            )


    # ---- Wi-Fi AP settings (max 4; last-connected AP locked) ----
    def _wifi_cfg_locked(self):
        st = self._kv_get("wifi_ap_settings")
        if not isinstance(st, dict):
            st = {}
        st.setdefault("revision", 0)
        st.setdefault("desired", None)       # pending desired list (may hold passwords) or None
        st.setdefault("reported", None)      # sanitized list last reported by Pi
        st.setdefault("reported_at", None)
        st.setdefault("pi_revision", None)
        st.setdefault("pi_status", None)
        st.setdefault("pi_error", None)
        st.setdefault("pi_locked_ssid", None)
        st.setdefault("last_known_ssid", None)
        st.setdefault("updated_at", None)
        return st

    def _wifi_save_locked(self, st):
        self._kv_set("wifi_ap_settings", st)
        self._conn.commit()
        # Pending passwords may sit in the DB until the Pi acks: keep DB files private.
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(self.db_path + suffix, 0o600)
            except OSError:
                pass
        self._bump()

    def _wifi_locked_ssid_locked(self, st):
        if st.get("pi_locked_ssid"):
            return st["pi_locked_ssid"]
        d = self._kv_get("daemon_presence") or {}
        if d.get("current_ssid") and d.get("current_ssid") != "-":
            return d["current_ssid"]
        if st.get("last_known_ssid"):
            return st["last_known_ssid"]
        try:
            row = self._conn.execute(
                "SELECT ssid FROM connectivity_events WHERE ssid IS NOT NULL AND ssid != '' "
                "AND step IN ('ssid_connected','tailscale_connected','nas_connected') ORDER BY ts_epoch DESC, id DESC LIMIT 1"
            ).fetchone()
            if row and row["ssid"]:
                return row["ssid"]
        except sqlite3.Error:
            pass
        return None

    def _wifi_note_heartbeat_locked(self, data):
        st = self._wifi_cfg_locked()
        changed = False
        ssid = data.get("current_ssid", data.get("ssid"))
        if isinstance(ssid, str) and ssid.strip() and ssid != "-":
            if st.get("last_known_ssid") != ssid:
                st["last_known_ssid"] = ssid
                changed = True
        if "last_connected_ssid" in data:
            v = data.get("last_connected_ssid")
            v = v if isinstance(v, str) and v.strip() and v != "-" else None
            if v and st.get("pi_locked_ssid") != v:
                st["pi_locked_ssid"] = v
                changed = True
        if "wifi_aps" in data and isinstance(data.get("wifi_aps"), list):
            rep = WA.sanitize_reported_aps(data.get("wifi_aps"))
            if rep != st.get("reported"):
                st["reported"] = rep
                changed = True
            st["reported_at"] = time.time()
        rev = data.get("wifi_aps_revision")
        if isinstance(rev, int) and not isinstance(rev, bool):
            st["pi_revision"] = rev
            changed = True
        status = data.get("wifi_aps_status")
        if isinstance(status, str) and status in ("synced", "pending", "error"):
            st["pi_status"] = status
            st["pi_error"] = WA.redact_error(data.get("wifi_aps_error")) if status == "error" else None
            changed = True
        # Pi confirmed applied -> drop pending plaintext passwords from the Server DB.
        if st.get("desired") is not None and st.get("pi_revision") == st.get("revision") and st.get("pi_status") == "synced":
            st["desired"] = None
            changed = True
        if changed or "wifi_aps" in data:
            self._kv_set("wifi_ap_settings", st)
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.chmod(self.db_path + suffix, 0o600)
                except OSError:
                    pass

    def _wifi_current_list_locked(self, st):
        """Editable base list: pending desired if any, else Pi-reported list."""
        if st.get("desired") is not None:
            return [dict(a) for a in st["desired"]], True
        base = []
        for a in st.get("reported") or []:
            base.append(dict(ssid=a["ssid"], source_ssid=a["ssid"], security=a["security"],
                             priority=a.get("priority", 0), has_password=a.get("has_password", False),
                             keep_password=True))
        return base, st.get("reported") is not None

    def wifi_ap_state(self):
        with self._lock:
            st = self._wifi_cfg_locked()
            cur, known = self._wifi_current_list_locked(st)
            locked = self._wifi_locked_ssid_locked(st)
            aps = []
            for a in sorted(cur, key=lambda x: -int(x.get("priority") or 0)):
                p = WA.public_ap(a)
                p["locked"] = bool(locked and a["ssid"] == locked)
                aps.append(p)
            pending = st.get("desired") is not None
            d = self.get_daemon_status()
            if st.get("pi_status") == "error" and pending:
                sync = "error"
            elif pending:
                sync = "pending"
            elif st.get("reported") is not None:
                sync = "synced"
            else:
                sync = "unknown"
            return dict(
                max_aps=WA.MAX_WIFI_APS, count=len(aps), aps=aps, known=known,
                locked_ssid=locked, revision=st.get("revision", 0),
                pending=pending, sync=sync, pi_status=st.get("pi_status"),
                pi_error=st.get("pi_error") if sync == "error" else None,
                pi_connected=bool(d.get("connected")), reported_at=st.get("reported_at"),
                updated_at=st.get("updated_at"),
            )

    def _wifi_check_lock_locked(self, st, *ssids):
        locked = self._wifi_locked_ssid_locked(st)
        if locked and any(s == locked for s in ssids if s):
            raise WA.WifiApError(WA.lock_message(locked))

    def _wifi_commit_locked(self, st, new_list):
        st["desired"] = new_list
        st["revision"] = int(st.get("revision") or 0) + 1
        st["updated_at"] = time.time()
        if st.get("pi_status") == "error":
            st["pi_status"] = "pending"
            st["pi_error"] = None
        self._wifi_save_locked(st)
        return self.wifi_ap_state()

    def wifi_ap_add(self, ssid, security="wpa", password=None, priority=None):
        ssid = WA.validate_ssid(ssid)
        security = WA.validate_security(security if security is not None else "wpa")
        priority = WA.validate_priority(priority)
        pw = WA.validate_password(password, required=(security == "wpa")) if security == "wpa" else None
        with self._lock:
            st = self._wifi_cfg_locked()
            cur, known = self._wifi_current_list_locked(st)
            if not known:
                raise WA.WifiApError("尚未取得 Pi 目前的 AP 清單，請等 Pi 連上 Server 回報後再設定")
            if any(a["ssid"] == ssid for a in cur):
                raise WA.WifiApError("SSID「%s」已存在" % ssid)
            if len(cur) >= WA.MAX_WIFI_APS:
                raise WA.WifiApError("最多只能設定 %d 組 AP" % WA.MAX_WIFI_APS)
            if priority is None:
                priority = (min(int(a.get("priority") or 0) for a in cur) - 10) if cur else 0
            entry = dict(ssid=ssid, source_ssid=None, security=security, priority=priority, keep_password=False)
            if pw is not None:
                entry["password"] = pw
            cur.append(entry)
            return self._wifi_commit_locked(st, cur)

    def wifi_ap_edit(self, ssid, new_ssid=None, security=None, password=None, priority=None):
        if not isinstance(ssid, str) or not ssid:
            raise WA.WifiApError("缺少要修改的 SSID")
        if new_ssid is not None:
            new_ssid = WA.validate_ssid(new_ssid)
        if security is not None:
            security = WA.validate_security(security)
        priority = WA.validate_priority(priority)
        with self._lock:
            st = self._wifi_cfg_locked()
            cur, known = self._wifi_current_list_locked(st)
            idx = next((i for i, a in enumerate(cur) if a["ssid"] == ssid), None)
            if idx is None:
                raise WA.WifiApError("找不到 SSID「%s」" % ssid)
            a = dict(cur[idx])
            self._wifi_check_lock_locked(st, ssid, a.get("source_ssid"), new_ssid)
            target_sec = security if security is not None else a["security"]
            pw = None
            if target_sec == "wpa":
                was_wpa_with_pw = a["security"] == "wpa" and (a.get("keep_password") or a.get("password") or a.get("has_password"))
                pw = WA.validate_password(password, required=not was_wpa_with_pw)
            if new_ssid and new_ssid != ssid and any(b["ssid"] == new_ssid for b in cur):
                raise WA.WifiApError("SSID「%s」已存在" % new_ssid)
            if new_ssid:
                a["ssid"] = new_ssid
            a["security"] = target_sec
            if priority is not None:
                a["priority"] = priority
            if target_sec == "open":
                a.pop("password", None)
                a["keep_password"] = False
                a["has_password"] = False
            elif pw is not None:
                a["password"] = pw
                a["keep_password"] = False
                a["has_password"] = True
            else:
                if not a.get("password"):
                    a["keep_password"] = True
            cur[idx] = a
            return self._wifi_commit_locked(st, cur)

    def wifi_ap_delete(self, ssid):
        if not isinstance(ssid, str) or not ssid:
            raise WA.WifiApError("缺少要刪除的 SSID")
        with self._lock:
            st = self._wifi_cfg_locked()
            cur, known = self._wifi_current_list_locked(st)
            idx = next((i for i, a in enumerate(cur) if a["ssid"] == ssid), None)
            if idx is None:
                raise WA.WifiApError("找不到 SSID「%s」" % ssid)
            self._wifi_check_lock_locked(st, ssid, cur[idx].get("source_ssid"))
            del cur[idx]
            return self._wifi_commit_locked(st, cur)

    def wifi_ap_daemon_payload(self):
        """Desired list for the Pi (includes pending passwords; daemon channel only)."""
        with self._lock:
            st = self._wifi_cfg_locked()
            if st.get("desired") is None:
                return None
            aps = []
            for a in st["desired"]:
                e = dict(ssid=a["ssid"], source_ssid=a.get("source_ssid"), security=a["security"],
                         priority=int(a.get("priority") or 0), keep_password=bool(a.get("keep_password")))
                if a.get("password"):
                    e["password"] = a["password"]
                aps.append(e)
            return dict(revision=st.get("revision", 0), aps=aps, locked_ssid=self._wifi_locked_ssid_locked(st))

    def summary(self):
        with self._lock:
            return dict(
                version=self._version,
                daemon=self.get_daemon_status(),
                upload_paused=self.get_pause(),
                sentry=self.sentry_state(),
                pending_commands=self.pending_command_count(),
                exclude_count=len(self.list_excludes()),
            )

    # ---- connection session persistence (連線階段紀錄) ----
    def _prune_connectivity_locked(self):
        """Retention split by kind: ssid_scan rows are capped separately so a scan flood never evicts
        real connection events (ssid_connected, tailscale_*, nas_*, rsync_*, sentry_*, disconnects, errors)."""
        marks = ",".join("?" for _ in SCAN_STEPS)
        self._conn.execute(
            "DELETE FROM connectivity_events WHERE step IN (%s) AND id NOT IN ("
            "SELECT id FROM connectivity_events WHERE step IN (%s) ORDER BY ts_epoch DESC, seq DESC, id DESC LIMIT ?)"
            % (marks, marks),
            tuple(SCAN_STEPS) + tuple(SCAN_STEPS) + (CONN_SCAN_MAX,),
        )
        self._conn.execute(
            "DELETE FROM connectivity_events WHERE step NOT IN (%s) AND id NOT IN ("
            "SELECT id FROM connectivity_events WHERE step NOT IN (%s) ORDER BY ts_epoch DESC, seq DESC, id DESC LIMIT ?)"
            % (marks, marks),
            tuple(SCAN_STEPS) + tuple(SCAN_STEPS) + (CONN_NONSCAN_MAX,),
        )

    def list_all_connectivity_events(self):
        """Every stored connectivity event (no 500 cap), oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM connectivity_events ORDER BY ts_epoch ASC, seq ASC, id ASC").fetchall()
            return [self._row_to_conn_event(r) for r in rows]

    def _archive_conn_events_locked(self):
        rows = self._conn.execute("SELECT * FROM connectivity_events").fetchall()
        arch = self._kv_get("connection_event_archive") or {}
        if not isinstance(arch, dict):
            arch = {}
        changed = False
        for r in rows:
            ev = self._row_to_conn_event(r)
            key = str(ev.get("id"))
            if key not in arch:
                arch[key] = ev
                changed = True
        if changed:
            self._kv_set("connection_event_archive", arch)
            rev = int(self._kv_get("connection_archive_rev") or 0) + 1
            self._kv_set("connection_archive_rev", rev)
        return arch

    def archive_connectivity_events(self):
        with self._lock:
            arch = self._archive_conn_events_locked()
            self._conn.commit()
            return list(arch.values())

    def get_connection_event_archive(self):
        with self._lock:
            arch = self._kv_get("connection_event_archive") or {}
            return list(arch.values()) if isinstance(arch, dict) else []

    def get_session_sources(self):
        with self._lock:
            src = self._kv_get("connection_session_sources") or {}
            return src if isinstance(src, dict) else {}

    def set_session_sources(self, src):
        with self._lock:
            self._kv_set("connection_session_sources", src)
            self._commit_session_update()

    def get_session_sync_sig(self):
        with self._lock:
            return self._kv_get("connection_session_sig")

    def set_session_sync_sig(self, sig):
        with self._lock:
            self._kv_set("connection_session_sig", sig)
            self._commit_session_update()

    def get_session_fast_sig(self):
        with self._lock:
            return self._kv_get("connection_session_fast_sig")

    def delete_connection_sessions(self, session_ids):
        """Remove superseded derived rows inside the session publication transaction."""
        with self._lock:
            self._conn.executemany("DELETE FROM connection_sessions WHERE session_id=?",
                                   [(sid,) for sid in session_ids])
            self._commit_session_update()

    def set_session_fast_sig(self, sig):
        with self._lock:
            self._kv_set("connection_session_fast_sig", sig)
            self._commit_session_update()

    def get_session_aliases(self):
        with self._lock:
            al = self._kv_get("connection_session_aliases") or {}
            return dict(al) if isinstance(al, dict) else {}

    def set_session_aliases(self, aliases):
        with self._lock:
            self._kv_set("connection_session_aliases", dict(aliases or {}))
            self._commit_session_update()

    def bump_session_sync_rev(self):
        with self._lock:
            cur = self._kv_get("connection_sync_rev")
            try:
                nxt = int(cur or 0) + 1
            except (ValueError, TypeError):
                nxt = 1
            self._kv_set("connection_sync_rev", nxt)
            self._commit_session_update()
            return nxt

    def get_session_inputs_meta(self):
        """Cheap O(1) metadata for dirty-checking connection_sessions without reading multi-MB archives."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(MAX(ts_epoch), 0) FROM connectivity_events"
            ).fetchone()
            sess_cnt = self._conn.execute("SELECT COUNT(*) FROM connection_sessions").fetchone()[0]
            gaps_row = self._conn.execute("SELECT value FROM kv WHERE key=?", (PRESENCE_GAPS_KEY,)).fetchone()
            arch_rev_row = self._conn.execute("SELECT value FROM kv WHERE key='connection_archive_rev'").fetchone()
            sync_rev_row = self._conn.execute("SELECT value FROM kv WHERE key='connection_sync_rev'").fetchone()
        gaps_raw = gaps_row[0] if gaps_row else ""
        try:
            arch_rev = int(json.loads(arch_rev_row[0])) if arch_rev_row else 0
        except (ValueError, TypeError):
            arch_rev = 0
        try:
            sync_rev = int(json.loads(sync_rev_row[0])) if sync_rev_row else 0
        except (ValueError, TypeError):
            sync_rev = 0
        return {
            "ev_count": int(row[0] or 0),
            "ev_max_id": int(row[1] or 0),
            "ev_max_ts": float(row[2] or 0),
            "sess_count": int(sess_cnt or 0),
            "gaps_sig": hashlib.sha1(gaps_raw.encode("utf-8")).hexdigest()[:12],
            "archive_rev": arch_rev,
            "sync_rev": sync_rev,
        }

    def count_connection_sessions(self):
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM connection_sessions").fetchone()[0] or 0)

    @staticmethod
    def _make_summary_dict(payload):
        if not isinstance(payload, dict):
            return {}
        s = {k: v for k, v in payload.items() if k != "events"}
        s["event_count"] = len(payload.get("events") or [])
        return s

    def list_connection_sessions(self, limit=None):
        """Persisted sessions, newest first: list of dict(session_id, payload, source, updated_at)."""
        with self._lock:
            if limit is not None:
                rows = self._conn.execute(
                    "SELECT session_id, payload_json, source_json, updated_at FROM connection_sessions ORDER BY start_ts DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT session_id, payload_json, source_json, updated_at FROM connection_sessions ORDER BY start_ts DESC"
                ).fetchall()
        out = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except ValueError:
                continue
            try:
                source = json.loads(r["source_json"] or "{}")
            except ValueError:
                source = {}
            out.append(dict(session_id=r["session_id"], payload=payload, source=source, updated_at=r["updated_at"]))
        return out

    def list_connection_session_summaries(self, limit=None):
        """Lightweight persisted session summaries (no raw events), newest first."""
        with self._lock:
            if limit is not None:
                rows = self._conn.execute(
                    "SELECT session_id, summary_json, updated_at FROM connection_sessions ORDER BY start_ts DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT session_id, summary_json, updated_at FROM connection_sessions ORDER BY start_ts DESC"
                ).fetchall()
            missing = [r["session_id"] for r in rows if not r["summary_json"]]
            backfilled = {}
            if missing:
                marks = ",".join("?" for _ in missing)
                prows = self._conn.execute(
                    "SELECT session_id, payload_json FROM connection_sessions WHERE session_id IN (%s)" % marks,
                    tuple(missing),
                ).fetchall()
                for pr in prows:
                    try:
                        p = json.loads(pr["payload_json"])
                    except ValueError:
                        continue
                    sdict = self._make_summary_dict(p)
                    sjson = json.dumps(sdict, ensure_ascii=False, default=str)
                    self._conn.execute(
                        "UPDATE connection_sessions SET summary_json=? WHERE session_id=?",
                        (sjson, pr["session_id"]),
                    )
                    backfilled[pr["session_id"]] = sdict
                self._commit_session_update()
        out = []
        for r in rows:
            sid = r["session_id"]
            if sid in backfilled:
                summary = backfilled[sid]
            else:
                try:
                    summary = json.loads(r["summary_json"])
                except (ValueError, TypeError):
                    continue
            out.append(dict(session_id=sid, summary=summary, updated_at=r["updated_at"]))
        return out

    def get_connection_session(self, session_id):
        """Fetch one persisted session full payload by session_id."""
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            r = self._conn.execute(
                "SELECT session_id, payload_json, updated_at FROM connection_sessions WHERE session_id=?",
                (sid,),
            ).fetchone()
            if r is None:
                aliases = self._kv_get("connection_session_aliases") or {}
                if isinstance(aliases, dict):
                    seen = set([sid])
                    cur_id = sid
                    for _ in range(8):
                        nxt_id = aliases.get(cur_id)
                        if not nxt_id or nxt_id in seen:
                            break
                        seen.add(nxt_id)
                        cur_id = str(nxt_id)
                        r = self._conn.execute(
                            "SELECT session_id, payload_json, updated_at FROM connection_sessions WHERE session_id=?",
                            (cur_id,),
                        ).fetchone()
                        if r is not None:
                            break
        if r is None:
            return None
        try:
            payload = json.loads(r["payload_json"])
        except ValueError:
            return None
        return dict(session_id=r["session_id"], payload=payload, updated_at=r["updated_at"])

    def upsert_connection_sessions(self, records):
        """records: list of dict(session_id, payload, source). Upsert by session_id."""
        now = time.time()
        with self._lock:
            for rec in records:
                p = rec["payload"]
                w = p.get("wifi") or {}
                tr = p.get("transfer") or {}
                sdict = self._make_summary_dict(p)
                self._conn.execute(
                    """
                    INSERT INTO connection_sessions(session_id, start_ts, end_ts, last_ts, ssid, status, is_active,
                        transfer_bytes, transfer_files, pending_files, pending_events, updated_at, payload_json, source_json, summary_json)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        start_ts=excluded.start_ts, end_ts=excluded.end_ts, last_ts=excluded.last_ts,
                        ssid=excluded.ssid, status=excluded.status, is_active=excluded.is_active,
                        transfer_bytes=excluded.transfer_bytes, transfer_files=excluded.transfer_files,
                        pending_files=excluded.pending_files, pending_events=excluded.pending_events,
                        updated_at=excluded.updated_at, payload_json=excluded.payload_json,
                        source_json=excluded.source_json, summary_json=excluded.summary_json
                    """,
                    (
                        rec["session_id"], float(p.get("start_ts") or 0), p.get("end_ts"), p.get("last_ts"),
                        w.get("ssid"), p.get("outcome") or p.get("status_title"),
                        1 if p.get("ongoing") else 0,
                        int(tr.get("bytes") or 0), int(tr.get("files") or 0),
                        p.get("pending_reported_files"), p.get("pending_reported_events"),
                        now, json.dumps(p, ensure_ascii=False, default=str),
                        json.dumps(rec.get("source") or {}, ensure_ascii=False, default=str),
                        json.dumps(sdict, ensure_ascii=False, default=str),
                    ),
                )
            self._commit_session_update()
