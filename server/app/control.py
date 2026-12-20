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

    # ---- Daemon presence ----
    def update_heartbeat(self, data):
        now = time.time()
        with self._lock:
            cur = self._kv_get("daemon_presence") or {}
            cur["last_seen"] = now
            for k in ("daemon_version", "current_ssid", "signal_dbm", "freq", "rate", "upload_state", "synced_pause_state"):
                if k in data and data[k] is not None:
                    cur[k] = data[k]
            # Accept "ssid" alias
            if "ssid" in data and data["ssid"] is not None:
                cur["current_ssid"] = data["ssid"]
            self._kv_set("daemon_presence", cur)
            self._conn.commit()
            self._bump()
            return self.get_daemon_status()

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
                cur["last_seen"] = time.time()
                self._kv_set("daemon_presence", cur)
                self._conn.commit()

    def _daemon_payload(self, commands):
        return dict(
            version=self._version,
            upload_paused=self.get_pause(),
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

    def summary(self):
        with self._lock:
            return dict(
                version=self._version,
                daemon=self.get_daemon_status(),
                upload_paused=self.get_pause(),
                pending_commands=self.pending_command_count(),
                exclude_count=len(self.list_excludes()),
            )
