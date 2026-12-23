"""Thread-safe persistent control store for TeslaUSB server (SQLite + wakeup bus).

Manages:
  - Persistent upload pause switch (survives restarts; works when Pi is offline or online)
  - Pi daemon presence & heartbeat metadata
  - Command queue with real-time Condition wakeup for HTTP long-polling
  - Persistent exclude list (for archive-filter on the Pi)
  - Hook lifecycle / push-message event log
"""
import json
import os
import re
import sqlite3
import threading
import time
import uuid

VALID_COMMAND_TYPES = (
    "interrupt_upload",
    "resume_upload",
    "exclude_event",
    "delete_event",
    "sync_chime",
    "custom",
)
VALID_CATEGORIES = ("SentryClips", "SavedClips", "RecentClips")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
DAEMON_ONLINE_TTL = 45.0
DEFAULT_SENTRY_SETTINGS = dict(sentry_on_transfer=True, sentry_min_battery_pct=20, updated_at=None, updated_by="system")
CONN_EVENTS_MAX = 2000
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

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_db(self):
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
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
            # Accept "ssid" alias
            if "ssid" in data and data["ssid"] is not None:
                cur["current_ssid"] = data["ssid"]
            self._kv_set("daemon_presence", cur)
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
            gaps = self._kv_get("daemon_presence_gaps") or []
            rec = {"offline_ts": float(prev_seen), "online_ts": now,
                   "prev_boot_id": prev_boot, "boot_id": boot}
            if isinstance(data.get("boot_power_loss"), bool):
                rec["power_loss"] = data.get("boot_power_loss")
            gaps.append(rec)
            self._kv_set("daemon_presence_gaps", gaps[-self.PRESENCE_KEEP:])
        if boot and not gap:
            gaps = self._kv_get("daemon_presence_gaps") or []
            if gaps and not gaps[-1].get("boot_id") and gaps[-1].get("online_ts") and now - float(gaps[-1]["online_ts"]) <= 300:
                gaps[-1]["boot_id"] = boot
                if not gaps[-1].get("prev_boot_id") and prev_boot:
                    gaps[-1]["prev_boot_id"] = prev_boot
                if isinstance(data.get("boot_power_loss"), bool):
                    gaps[-1]["power_loss"] = data.get("boot_power_loss")
                self._kv_set("daemon_presence_gaps", gaps)
        if boot:
            cur["boot_id"] = boot
        if isinstance(data.get("boot_power_loss"), bool):
            cur["boot_power_loss"] = data.get("boot_power_loss")

    def get_presence_gaps(self):
        """Offline gaps observed by the Server, plus the current open gap when the daemon is offline now."""
        now = time.time()
        with self._lock:
            gaps = list(self._kv_get("daemon_presence_gaps") or [])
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
                ts_str = str(ev.get("timestamp") or "").strip()[:40]
                if not ts_str:
                    ts_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_epoch))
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
                self._conn.execute(
                    """
                    DELETE FROM connectivity_events
                    WHERE id NOT IN (
                        SELECT id FROM connectivity_events
                        ORDER BY ts_epoch DESC, seq DESC, id DESC
                        LIMIT ?
                    )
                    """,
                    (CONN_EVENTS_MAX,),
                )
                self._conn.commit()
                self._bump()
            total = self._conn.execute("SELECT COUNT(*) FROM connectivity_events").fetchone()[0]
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
