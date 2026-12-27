#!/usr/bin/env python3
"""TeslaUSB Pi Daemon — active Tailscale Long-Poll client, Wi-Fi telemetry, and USB-safe controller.

Python 3 stdlib only (zero pip dependencies). Read-only rootfs compatible:
  - Persistent state lives under STATE_DIR (default /mutable/teslausb-daemon)
  - Ephemeral locks & PIDs live under RUN_DIR (default /run/teslausb-daemon)
"""
import argparse
import fcntl
import json
import logging
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DAEMON_VERSION = "1.0.0"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import recent_upload as RU  # on-demand RecentClips range upload queue
except ImportError:  # pragma: no cover
    RU = None
VALID_CATEGORIES = ("SavedClips", "SentryClips")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
WIFI_MAX_BYTES = 2 * 1024 * 1024
WIFI_PUSH_CHUNK = 64 * 1024
# Unacknowledged events are a durable outbox; never evict them to enforce a ring limit.
CONN_LOG_MAX_EVENTS = 1000  # legacy configuration name (no longer drops unsent events)
CONN_PUSH_BATCH = 100
CONN_RSSI_DELTA_DBM = 5
TS_PATH_PING_INTERVAL = 60.0     # how often to probe the Tailscale path (direct vs DERP relay) to the server
CLOCK_JUMP_SEC = 30.0            # wall-clock jump (vs monotonic) that triggers re-stamping buffered events
RSYNC_SPOOL_NAME = "rsync_events.jsonl"

_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?|\[[0-9a-fA-F:.]+\](?::\d+)?|\b(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{0,4}\b")


def redact_ips(text):
    """Replace IP addresses (optionally with :port) by <ip> so logs/UI never show raw addresses."""
    return _IP_RE.sub("<ip>", str(text or ""))


def parse_tailscale_path(text):
    """Parse the path from a 'tailscale ping' pong line.

    'pong from x (ip) via DERP(hkg) in 30ms'  -> {"path": "relay", "derp": "hkg"}
    'pong from x (ip) via 1.2.3.4:41641 ...'  -> {"path": "direct", "derp": None}
    'pong from x (ip) via peer-relay(...)'    -> {"path": "relay", "derp": "peer-relay"}
    Returns None when no pong/path is present.
    """
    for ln in str(text or "").splitlines():
        low = ln.lower()
        if "pong from" not in low:
            continue
        m = re.search(r"via DERP\(([^)]*)\)", ln, re.I)
        if m:
            region = re.sub(r"[^A-Za-z0-9_-]", "", m.group(1))[:16]
            return {"path": "relay", "derp": region or None}
        if re.search(r"via peer-relay", ln, re.I):
            return {"path": "relay", "derp": "peer-relay"}
        if re.search(r"via \S+", ln):
            return {"path": "direct", "derp": None}
    return None


def classify_rsync_error(rc, text):
    """Return (kind, short_reason) for a failed rsync.

    kind: 'connect' when the SSH connection itself could not be established / was lost before any
    transfer, else 'transfer'. The reason is a short Traditional-Chinese label plus the exit code.
    """
    t = str(text or "")
    low = t.lower()
    try:
        rc = int(rc)
    except (TypeError, ValueError):
        rc = -1
    table = [
        (("connection refused",), "SSH 連線被拒絕"),
        (("connection timed out", "operation timed out", "connect to host", "timed out"), "SSH 連線逾時"),
        (("no route to host", "network is unreachable", "could not resolve hostname", "name or service not known"), "SSH 無法到達主機"),
        (("host key verification failed", "remote host identification has changed"), "SSH 主機金鑰驗證失敗"),
        (("permission denied",), "SSH 驗證失敗"),
        (("connection closed", "connection reset", "broken pipe", "connection unexpectedly closed"), "SSH 連線中斷"),
        (("timeout, server", "io timeout", "timeout in data send"), "rsync 傳輸逾時"),
    ]
    for keys, label in table:
        if any(k in low for k in keys):
            kind = "connect" if label.startswith("SSH") else "transfer"
            return kind, "%s (exit %d)" % (label, rc)
    if rc == 255:
        return "connect", "SSH 連線失敗 (exit 255)"
    if rc == 30:
        return "transfer", "rsync 傳輸逾時 (exit 30)"
    if rc == 35:
        return "connect", "SSH 連線逾時 (exit 35)"
    if rc in (10, 12):
        return "transfer", "rsync 傳輸中斷 (exit %d)" % rc
    return "transfer", "rsync 失敗 (exit %d)" % rc


def rsync_error_snippet(text, limit=200):
    """Concise stderr snippet: the most relevant ssh/rsync error lines, IPs redacted."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    keys = ("ssh:", "connection", "timed out", "refused", "no route", "unreachable", "host key",
            "permission denied", "rsync error", "rsync:", "broken pipe", "closed", "resolve")
    pick = [ln for ln in lines if any(k in ln.lower() for k in keys)]
    if not pick:
        pick = lines[-2:]
    out = []
    for ln in pick:
        ln = redact_ips(ln)
        if ln not in out:
            out.append(ln)
        if len(out) >= 3:
            break
    return " · ".join(out)[:limit]

LOG = logging.getLogger("teslausb-daemon")


def load_env_file(path):
    """Parse KEY=VALUE lines from an env file without overriding existing os.environ keys."""
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if not k:
                    continue
                if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                    v = v[1:-1]
                if k not in os.environ:
                    os.environ[k] = v
    except OSError as e:
        LOG.warning("Could not read env file %s: %s", path, e)


def load_config():
    env_file = os.environ.get("DAEMON_ENV_FILE", "/mutable/teslausb-daemon/daemon.env")
    load_env_file(env_file)
    return {
        "server_url": os.environ.get("SERVER_URL", "").rstrip("/"),
        "daemon_token": os.environ.get("DAEMON_TOKEN", ""),
        "state_dir": os.environ.get("STATE_DIR", "/mutable/teslausb-daemon"),
        "run_dir": os.environ.get("RUN_DIR", "/run/teslausb-daemon"),
        "teslacam_link_dir": os.environ.get("TESLACAM_LINK_DIR", "/mutable/TeslaCam"),
        "cam_mount": os.environ.get("CAM_MOUNT", "/mnt/cam"),
        "disable_gadget_cmd": os.environ.get("DISABLE_GADGET_CMD", "/root/bin/disable_gadget.sh"),
        "enable_gadget_cmd": os.environ.get("ENABLE_GADGET_CMD", "/root/bin/enable_gadget.sh"),
        "mount_cam_cmd": os.environ.get("MOUNT_CAM_CMD", "mount /mnt/cam"),
        "umount_cam_cmd": os.environ.get("UMOUNT_CAM_CMD", "umount /mnt/cam"),
        "restart_teslausb_cmd": os.environ.get("RESTART_TESLAUSB_CMD", "systemctl restart teslausb.service"),
        "chime_cmd": os.environ.get("CHIME_CMD", ""),
        "wifi_iface": os.environ.get("WIFI_IFACE", "wlan0"),
        "poll_timeout": float(os.environ.get("POLL_TIMEOUT", "25")),
        "heartbeat_interval": float(os.environ.get("HEARTBEAT_INTERVAL", "15")),
        "wifi_beat_interval": float(os.environ.get("WIFI_BEAT_INTERVAL", "300")),
        "session_file": os.environ.get("SESSION_FILE", ""),
        "boot_id_file": os.environ.get("BOOT_ID_FILE", "/proc/sys/kernel/random/boot_id"),
    }


def validate_event(category, event_id):
    """Strictly validate (category, event_id) against path traversal."""
    if not isinstance(category, str) or category not in VALID_CATEGORIES:
        raise ValueError("invalid category: %r (allowed: %s)" % (category, ", ".join(VALID_CATEGORIES)))
    if not isinstance(event_id, str) or not EVENT_ID_RE.match(event_id):
        raise ValueError("invalid event_id: %r" % (event_id,))
    if event_id in (".", "..") or ".." in event_id or "/" in event_id or "\\" in event_id:
        raise ValueError("invalid event_id: %r" % (event_id,))
    return category, event_id


def parse_event_ref(payload):
    """Extract and validate (category, event_id) from command payload."""
    cat = payload.get("category")
    ev = payload.get("event_id")
    if (not cat or not ev) and isinstance(payload.get("key"), str) and "/" in payload["key"]:
        parts = payload["key"].split("/")
        if len(parts) == 2:
            cat, ev = parts[0], parts[1]
    return validate_event(cat, ev)


def atomic_write_text(path, content):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        # The rename must survive power loss too, not only the file contents.
        parent_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path, obj):
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def read_json(path, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def safe_subpath(base_dir, *parts):
    """Resolve path under base_dir and verify it cannot escape base_dir."""
    base_real = os.path.realpath(base_dir)
    target = os.path.join(base_real, *parts)
    # Check normalized lexical path (target itself may be a symlink tree, so don't follow final leaf)
    target_norm = os.path.normpath(target)
    if target_norm == base_real or not target_norm.startswith(base_real + os.sep):
        raise ValueError("path escapes base directory: %s" % target_norm)
    return target_norm


def run_cmd(cmd_str, extra_args=None, timeout=60):
    args = shlex.split(cmd_str)
    if extra_args:
        args.extend(extra_args)
    if not args:
        return 0, "", ""
    proc = subprocess.run(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


class _FileLock(object):
    """Cross-process exclusive lock (daemon service vs archive-clips.sh hook invocations)."""

    def __init__(self, path, parent):
        self.path, self.parent, self.fd = path, parent, None

    def __enter__(self):
        try:
            os.makedirs(self.parent, exist_ok=True)
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except OSError:
            if self.fd is not None:
                os.close(self.fd)
            self.fd = None
            raise
        return self

    def __exit__(self, *a):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None
        return False


# ---------------------------------------------------------------------------
# Wi-Fi AP management (Dashboard settings -> NetworkManager keyfiles / wpa_supplicant)
# ---------------------------------------------------------------------------
WIFI_AP_MAX = 4
NM_CONN_DIR = "/etc/NetworkManager/system-connections"
WPA_CONF_PATH = "/etc/wpa_supplicant/wpa_supplicant.conf"
_WIFI_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


class WifiApApplyError(Exception):
    pass


def _wifi_lock_msg(ssid):
    return "前一個連線的 AP（%s）已鎖定保護，不可修改或刪除，避免改錯無法再連線" % ssid


def _nm_unescape(v):
    out = []
    i = 0
    while i < len(v):
        c = v[i]
        if c == "\\" and i + 1 < len(v):
            n = v[i + 1]
            out.append({"s": " ", "n": "\n", "t": "\t", "r": "\r"}.get(n, n))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _nm_escape(v):
    v = v.replace("\\", "\\\\")
    if v.startswith(" ") or v.endswith(" "):
        v = ("\\ " if v.startswith(" ") else "") + v[1:-1] + ("\\ " if v.endswith(" ") else "")
    return v


def _nm_decode_ssid(v):
    v = v.strip()
    if re.fullmatch(r"(\d{1,3};)+", v):
        try:
            return bytes(int(x) for x in v.split(";") if x != "").decode("utf-8", "replace")
        except ValueError:
            return v
    return _nm_unescape(v)


def _nm_encode_ssid(ssid):
    b = ssid.encode("utf-8")
    if ssid != ssid.strip() or ";" in ssid or any(c < 0x20 for c in b):
        return "".join("%d;" % c for c in b)
    return _nm_escape(ssid)


def _parse_ini_sections(text):
    """Return list of [name, [(key, value, rawline)]] preserving order; keeps preamble as section ''."""
    sections = [["", []]]
    for line in text.splitlines():
        s = line.strip()
        m = re.match(r"^\[(.+)\]$", s)
        if m:
            sections.append([m.group(1).strip(), []])
            continue
        if s and not s.startswith("#") and "=" in s:
            k, v = s.split("=", 1)
            sections[-1][1].append([k.strip(), v, line])
        else:
            sections[-1][1].append([None, None, line])
    return sections


def _ini_get(sections, sec, key):
    for name, items in sections:
        if name == sec:
            for k, v, _ in items:
                if k == key:
                    return v
    return None


def _serialize_sections(sections):
    lines = []
    for name, items in sections:
        if name:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append("[%s]" % name)
        for _, _, raw in items:
            lines.append(raw)
    return "\n".join(lines).rstrip("\n") + "\n"


def _set_ini(sections, sec, key, value):
    for s in sections:
        if s[0] == sec:
            for it in s[1]:
                if it[0] == key:
                    it[1] = value
                    it[2] = "%s=%s" % (key, value)
                    return
            s[1].append([key, value, "%s=%s" % (key, value)])
            return
    sections.append([sec, [[key, value, "%s=%s" % (key, value)]]])


def _del_ini_section(sections, sec):
    sections[:] = [s for s in sections if s[0] != sec]


def _del_ini_key(sections, sec, key):
    for s in sections:
        if s[0] == sec:
            s[1][:] = [it for it in s[1] if it[0] != key]


class WifiApManager(object):
    """Reads / applies the Dashboard Wi-Fi AP list on the Pi. Never logs passwords."""

    def __init__(self, state_dir, iface="wlan0", nm_dir=None, wpa_conf=None, runner=None, mounts_file="/proc/mounts",
                 backend=None):
        self.state_dir = state_dir
        self.iface = iface or "wlan0"
        self.nm_dir = nm_dir or os.environ.get("NM_CONN_DIR") or NM_CONN_DIR
        self.wpa_conf = wpa_conf or os.environ.get("WPA_CONF_PATH") or WPA_CONF_PATH
        self.runner = runner or run_cmd
        self.mounts_file = mounts_file
        self.backend_override = backend or os.environ.get("WIFI_BACKEND") or None
        self.state_file = os.path.join(state_dir, "wifi_ap_state.json")
        self.last_ssid_file = os.path.join(state_dir, "wifi_last_ssid.json")
        self.backup_root = os.path.join(os.path.dirname(os.path.abspath(state_dir)), "wifi-ap-backups")

    # ---- backend detection ----
    def backend(self):
        if self.backend_override in ("nm", "wpa"):
            return self.backend_override
        rc, out, _ = self.runner("systemctl is-active NetworkManager", timeout=5)
        if rc == 0 and "active" in (out or "") and os.path.isdir(self.nm_dir):
            return "nm"
        if os.path.isdir(self.nm_dir) and any(f.endswith(".nmconnection") for f in os.listdir(self.nm_dir)):
            return "nm"
        if os.path.isfile(self.wpa_conf):
            return "wpa"
        return "nm" if os.path.isdir(self.nm_dir) else "wpa"

    # ---- current SSID / last connected ----
    def current_ssid(self):
        try:
            if True:  # runner reports failure when iw is missing
                rc, out, _ = self.runner("iw dev %s link" % shlex.quote(self.iface), timeout=5)
                if rc == 0 and out:
                    m = re.search(r"^\s*SSID:\s*(.+)$", out, re.M)
                    if m and m.group(1).strip():
                        return m.group(1).strip()
        except Exception:
            pass
        return None

    def note_connected(self, ssid):
        if ssid and ssid != "-":
            cur = read_json(self.last_ssid_file, {})
            if not isinstance(cur, dict) or cur.get("ssid") != ssid:
                try:
                    atomic_write_json(self.last_ssid_file, dict(ssid=ssid, at=int(time.time())))
                except OSError:
                    pass

    def last_connected_ssid(self):
        cur = self.current_ssid()
        if cur:
            self.note_connected(cur)
            return cur
        st = read_json(self.last_ssid_file, {})
        if isinstance(st, dict) and isinstance(st.get("ssid"), str) and st["ssid"]:
            return st["ssid"]
        return None

    # ---- read profiles ----
    def read_profiles(self):
        return self._read_nm() if self.backend() == "nm" else self._read_wpa()

    def _read_nm(self):
        out = []
        if not os.path.isdir(self.nm_dir):
            return out
        for fn in sorted(os.listdir(self.nm_dir)):
            path = os.path.join(self.nm_dir, fn)
            if not os.path.isfile(path) or fn.startswith("."):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            secs = _parse_ini_sections(text)
            if (_ini_get(secs, "connection", "type") or "").strip() not in ("wifi", "802-11-wireless"):
                continue
            mode = (_ini_get(secs, "wifi", "mode") or "infrastructure").strip()
            if mode not in ("infrastructure", ""):
                continue
            raw_ssid = _ini_get(secs, "wifi", "ssid")
            if raw_ssid is None:
                continue
            ssid = _nm_decode_ssid(raw_ssid)
            km = (_ini_get(secs, "wifi-security", "key-mgmt") or "").strip()
            sec = "open" if (km in ("", "none")) else "wpa"
            psk = _ini_get(secs, "wifi-security", "psk")
            flags = (_ini_get(secs, "wifi-security", "psk-flags") or "0").strip()
            has_pw = sec == "wpa" and (bool(psk) or flags not in ("0", ""))
            try:
                prio = int((_ini_get(secs, "connection", "autoconnect-priority") or "0").strip())
            except ValueError:
                prio = 0
            out.append(dict(ssid=ssid, security=sec, has_password=has_pw, priority=prio, path=path, text=text,
                            _psk=psk))
        return out

    def _read_wpa(self):
        out = []
        if not os.path.isfile(self.wpa_conf):
            return out
        with open(self.wpa_conf, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        for i, m in enumerate(re.finditer(r"network\s*=\s*\{(.*?)\n\}", text, re.S)):
            body = m.group(1)
            sm = re.search(r"^\s*ssid\s*=\s*(.+)$", body, re.M)
            if not sm:
                continue
            raw = sm.group(1).strip()
            if raw.startswith('"') and raw.endswith('"'):
                ssid = raw[1:-1]
            elif re.fullmatch(r"[0-9a-fA-F]+", raw) and len(raw) % 2 == 0:
                try:
                    ssid = bytes.fromhex(raw).decode("utf-8", "replace")
                except ValueError:
                    ssid = raw
            else:
                ssid = raw
            km = re.search(r"^\s*key_mgmt\s*=\s*(\S+)", body, re.M)
            kmv = km.group(1) if km else ""
            has_psk = re.search(r"^\s*(psk|wep_key0)\s*=", body, re.M) is not None
            sec = "open" if (kmv == "NONE" and not has_psk) or (not kmv and not has_psk) else "wpa"
            pm = re.search(r"^\s*priority\s*=\s*(-?\d+)", body, re.M)
            out.append(dict(ssid=ssid, security=sec, has_password=bool(has_psk), priority=int(pm.group(1)) if pm else 0,
                            span=(m.start(), m.end()), text=text, idx=i))
        return out

    def public_list(self):
        return [dict(ssid=p["ssid"], security=p["security"], has_password=bool(p["has_password"]), priority=p["priority"])
                for p in self.read_profiles()]

    # ---- validation of desired list ----
    @staticmethod
    def _validate_desired(aps):
        if not isinstance(aps, list):
            raise WifiApApplyError("AP 清單格式錯誤")
        if len(aps) > WIFI_AP_MAX:
            raise WifiApApplyError("最多只能設定 %d 組 AP" % WIFI_AP_MAX)
        seen = set()
        out = []
        for a in aps:
            if not isinstance(a, dict):
                raise WifiApApplyError("AP 項目格式錯誤")
            ssid = a.get("ssid")
            if not isinstance(ssid, str) or not ssid.strip() or _WIFI_CTRL_RE.search(ssid) or len(ssid.encode("utf-8")) > 32:
                raise WifiApApplyError("SSID 不合法")
            if ssid in seen:
                raise WifiApApplyError("SSID 重複")
            seen.add(ssid)
            sec = a.get("security", "wpa")
            if sec not in ("wpa", "open"):
                raise WifiApApplyError("加密方式不合法")
            pw = a.get("password")
            if pw is not None and (not isinstance(pw, str) or _WIFI_CTRL_RE.search(pw)):
                raise WifiApApplyError("密碼格式錯誤")
            pr = a.get("priority", 0)
            if isinstance(pr, bool) or not isinstance(pr, int):
                pr = 0
            src = a.get("source_ssid")
            if src is not None and not isinstance(src, str):
                src = None
            out.append(dict(ssid=ssid, source_ssid=src, security=sec, priority=pr,
                            password=pw if pw else None, keep_password=bool(a.get("keep_password"))))
        return out

    def plan(self, desired, locked):
        """Compute changes. Raises WifiApApplyError if the locked AP would be modified/deleted."""
        profiles = self.read_profiles()
        by_ssid = {}
        for p in profiles:
            by_ssid.setdefault(p["ssid"], p)
        matched = set()
        writes = []   # (profile or None, desired)
        for d in desired:
            src = None
            if d["source_ssid"] and d["source_ssid"] in by_ssid:
                src = by_ssid[d["source_ssid"]]
            elif d["ssid"] in by_ssid:
                src = by_ssid[d["ssid"]]
            if src is not None:
                matched.add(id(src))
            is_locked = locked and ((src is not None and src["ssid"] == locked) or d["ssid"] == locked)
            if src is None:
                if locked and d["ssid"] == locked:
                    raise WifiApApplyError(_wifi_lock_msg(locked))
                if d["security"] == "wpa" and not d["password"]:
                    raise WifiApApplyError("新增的 WPA AP「%s」缺少密碼" % d["ssid"])
                writes.append((None, d, True))
                continue
            changed = (src["ssid"] != d["ssid"] or src["security"] != d["security"] or int(src["priority"]) != int(d["priority"])
                       or bool(d["password"]))
            if is_locked and changed:
                raise WifiApApplyError(_wifi_lock_msg(locked))
            if d["security"] == "wpa" and not d["password"] and src["security"] != "wpa":
                raise WifiApApplyError("AP「%s」改為 WPA 加密需輸入密碼" % d["ssid"])
            if d["security"] == "wpa" and not d["password"] and not src["has_password"]:
                raise WifiApApplyError("AP「%s」沒有已儲存的密碼，請輸入密碼" % d["ssid"])
            writes.append((src, d, changed))
        deletes = []
        for p in profiles:
            if id(p) in matched:
                continue
            if locked and p["ssid"] == locked:
                raise WifiApApplyError(_wifi_lock_msg(locked))
            deletes.append(p)
        if locked and locked in by_ssid and not any(d["ssid"] == locked for d in desired):
            raise WifiApApplyError(_wifi_lock_msg(locked))
        return writes, deletes

    # ---- read-only root handling ----
    def _mount_entry(self, path):
        best = None
        try:
            with open(self.mounts_file, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) < 4:
                        continue
                    mp = parts[1].replace("\\040", " ")
                    rp = os.path.abspath(path)
                    if rp == mp or rp.startswith(mp.rstrip("/") + "/") or mp == "/":
                        if best is None or len(mp) > len(best[0]):
                            best = (mp, parts[3].split(","))
        except OSError:
            return None
        return best

    def _with_writable(self, path, fn):
        ent = self._mount_entry(path)
        need_rw = bool(ent and "ro" in ent[1])
        mp = ent[0] if ent else "/"
        try:
            if need_rw:
                rc, _, err = self.runner("mount -o remount,rw %s" % shlex.quote(mp), timeout=15)
                if rc != 0:
                    raise WifiApApplyError("無法將檔案系統切換為可寫入")
            return fn()
        finally:
            if need_rw:
                try:
                    os.sync()
                except AttributeError:
                    pass
                opts = "ro,noatime" if "noatime" in ent[1] else "ro"
                self.runner("mount -o remount,%s %s" % (opts, shlex.quote(mp)), timeout=15)

    # ---- apply ----
    def _backup(self, paths):
        try:
            d = os.path.join(self.backup_root, time.strftime("%Y%m%d-%H%M%S"))
            os.makedirs(d, mode=0o700, exist_ok=True)
            for p in paths:
                if p and os.path.isfile(p):
                    dst = os.path.join(d, os.path.basename(p))
                    shutil.copy2(p, dst)
                    os.chmod(dst, 0o600)
        except OSError as e:
            LOG.warning("Wi-Fi AP backup failed: %s", e)

    def _nm_new_text(self, d):
        uid = str(uuid.uuid4())
        lines = ["[connection]", "id=%s" % _nm_escape(d["ssid"]), "uuid=%s" % uid, "type=wifi",
                 "interface-name=%s" % self.iface, "autoconnect=true", "autoconnect-priority=%d" % d["priority"], "",
                 "[wifi]", "mode=infrastructure", "ssid=%s" % _nm_encode_ssid(d["ssid"]), ""]
        if d["security"] == "wpa":
            lines += ["[wifi-security]", "key-mgmt=wpa-psk", "psk=%s" % _nm_escape(d["password"]), ""]
        lines += ["[ipv4]", "method=auto", "", "[ipv6]", "method=auto", ""]
        return "\n".join(lines)

    def _nm_update_text(self, src, d):
        secs = _parse_ini_sections(src["text"])
        if src["ssid"] != d["ssid"]:
            _set_ini(secs, "wifi", "ssid", _nm_encode_ssid(d["ssid"]))
            cid = _ini_get(secs, "connection", "id")
            if cid is not None and _nm_unescape(cid.strip()) == src["ssid"]:
                _set_ini(secs, "connection", "id", _nm_escape(d["ssid"]))
        if int(src["priority"]) != int(d["priority"]):
            _set_ini(secs, "connection", "autoconnect-priority", str(int(d["priority"])))
        if d["security"] == "open":
            if src["security"] != "open":
                _del_ini_section(secs, "wifi-security")
        else:
            if src["security"] == "open":
                _set_ini(secs, "wifi-security", "key-mgmt", "wpa-psk")
            if d["password"]:
                _set_ini(secs, "wifi-security", "psk", _nm_escape(d["password"]))
                _del_ini_key(secs, "wifi-security", "psk-flags")
        return _serialize_sections(secs)

    def _nm_free_path(self, ssid):
        base = re.sub(r"[^A-Za-z0-9._-]+", "_", ssid).strip("._") or "wifi"
        cand = os.path.join(self.nm_dir, base + ".nmconnection")
        n = 1
        while os.path.exists(cand):
            n += 1
            cand = os.path.join(self.nm_dir, "%s-%d.nmconnection" % (base, n))
        return cand

    @staticmethod
    def _write_private(path, text):
        parent = os.path.dirname(os.path.abspath(path))
        fd, tmp = tempfile.mkstemp(prefix=".tmp-wifi-", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _apply_nm(self, writes, deletes):
        touched = [p["path"] for p, _, ch in writes if p is not None and ch] + [p["path"] for p in deletes]
        self._backup(touched)

        def do():
            for p in deletes:
                os.unlink(p["path"])
            for src, d, ch in writes:
                if not ch:
                    continue
                if src is None:
                    self._write_private(self._nm_free_path(d["ssid"]), self._nm_new_text(d))
                else:
                    self._write_private(src["path"], self._nm_update_text(src, d))
        self._with_writable(self.nm_dir, do)
        self.runner("nmcli connection reload", timeout=15)

    @staticmethod
    def _wpa_quote(v):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _wpa_block(self, d, old_body=None):
        if old_body is None:
            lines = ["network={", "  ssid=%s" % self._wpa_quote(d["ssid"])]
            if d["security"] == "wpa":
                lines += ["  psk=%s" % self._wpa_quote(d["password"]), "  key_mgmt=WPA-PSK"]
            else:
                lines += ["  key_mgmt=NONE"]
            lines += ["  priority=%d" % d["priority"], "}"]
            return "\n".join(lines)
        body = old_body
        body = re.sub(r"^(\s*)ssid\s*=.*$", lambda m: m.group(1) + "ssid=" + self._wpa_quote(d["ssid"]), body, count=1, flags=re.M)
        if d["security"] == "open":
            body = re.sub(r"^\s*(psk|key_mgmt)\s*=.*\n?", "", body, flags=re.M)
            body = body.rstrip("\n") + "\n  key_mgmt=NONE\n"
        else:
            if d["password"]:
                body = re.sub(r"^\s*(psk|key_mgmt)\s*=.*\n?", "", body, flags=re.M)
                body = body.rstrip("\n") + "\n  psk=%s\n  key_mgmt=WPA-PSK\n" % self._wpa_quote(d["password"])
            elif not re.search(r"^\s*key_mgmt\s*=", body, re.M):
                body = body.rstrip("\n") + "\n  key_mgmt=WPA-PSK\n"
        if re.search(r"^\s*priority\s*=", body, re.M):
            body = re.sub(r"^(\s*)priority\s*=.*$", lambda m: m.group(1) + "priority=%d" % d["priority"], body, count=1, flags=re.M)
        else:
            body = body.rstrip("\n") + "\n  priority=%d\n" % d["priority"]
        return "network={" + body.rstrip("\n") + "\n}"

    def _apply_wpa(self, writes, deletes):
        self._backup([self.wpa_conf])
        with open(self.wpa_conf, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        edits = []  # (start, end, replacement)
        for p in deletes:
            edits.append((p["span"][0], p["span"][1], ""))
        adds = []
        for src, d, ch in writes:
            if not ch:
                continue
            if src is None:
                adds.append(self._wpa_block(d))
            else:
                s, e = src["span"]
                inner = text[s:e]
                body = inner[inner.index("{") + 1: inner.rindex("}")]
                edits.append((s, e, self._wpa_block(d, body)))
        for s, e, rep in sorted(edits, key=lambda x: -x[0]):
            text = text[:s] + rep + text[e:]
        if adds:
            text = text.rstrip("\n") + "\n\n" + "\n\n".join(adds) + "\n"
        text = re.sub(r"\n{3,}", "\n\n", text)
        self._with_writable(self.wpa_conf, lambda: self._write_private(self.wpa_conf, text))
        self.runner("wpa_cli -i %s reconfigure" % shlex.quote(self.iface), timeout=15)

    def apply_desired(self, payload):
        """Apply server desired list. Returns (status, revision, error)."""
        rev = payload.get("revision") if isinstance(payload, dict) else None
        st = read_json(self.state_file, {})
        if not isinstance(st, dict):
            st = {}
        try:
            if not isinstance(rev, int) or isinstance(rev, bool):
                raise WifiApApplyError("revision 不合法")
            desired = self._validate_desired(payload.get("aps"))
            locked = self.last_connected_ssid()
            srv_locked = payload.get("locked_ssid")
            if not locked and isinstance(srv_locked, str) and srv_locked:
                locked = srv_locked
            writes, deletes = self.plan(desired, locked)
            if any(ch for _, _, ch in writes) or deletes:
                if self.backend() == "nm":
                    self._apply_nm(writes, deletes)
                else:
                    self._apply_wpa(writes, deletes)
                # verify
                now = {p["ssid"]: p for p in self.read_profiles()}
                for d in desired:
                    if d["ssid"] not in now:
                        raise WifiApApplyError("套用後找不到 AP「%s」" % d["ssid"])
                LOG.info("Wi-Fi AP settings applied (revision %d, %d APs)", rev, len(desired))
            st.update(revision=rev, status="synced", error=None, at=int(time.time()))
            atomic_write_json(self.state_file, st)
            return "synced", rev, None
        except WifiApApplyError as e:
            msg = str(e)
        except Exception as e:
            msg = "套用失敗：%s" % type(e).__name__
        msg = redact_ips(msg)
        LOG.warning("Wi-Fi AP settings not applied (revision %s): %s", rev, msg)
        st.update(revision=rev if isinstance(rev, int) else st.get("revision"), status="error", error=msg[:200], at=int(time.time()))
        try:
            atomic_write_json(self.state_file, st)
        except OSError:
            pass
        return "error", rev, msg[:200]

    def report(self):
        out = {}
        try:
            out["wifi_aps"] = self.public_list()
        except Exception as e:
            LOG.debug("wifi ap list failed: %s", e)
        last = self.last_connected_ssid()
        if last:
            out["last_connected_ssid"] = last
        st = read_json(self.state_file, {})
        if isinstance(st, dict) and isinstance(st.get("revision"), int) and st.get("status") in ("synced", "error"):
            out["wifi_aps_revision"] = st["revision"]
            out["wifi_aps_status"] = st["status"]
            if st.get("status") == "error" and st.get("error"):
                out["wifi_aps_error"] = st["error"]
        return out


def _reference_clock():
    """Monotonic seconds that keep advancing while the system is suspended (CLOCK_BOOTTIME on Linux)."""
    bt = getattr(time, "CLOCK_BOOTTIME", None)
    if bt is not None:
        try:
            return time.clock_gettime(bt)
        except (OSError, ValueError):
            pass
    return time.monotonic()


class DaemonController:
    def __init__(self, cfg):
        self.cfg = cfg
        self.state_dir = cfg["state_dir"]
        self.run_dir = cfg["run_dir"]
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.run_dir, exist_ok=True)

        self.pause_file = os.path.join(self.state_dir, "pause_state.json")
        self.excludes_file = os.path.join(self.state_dir, "excludes.txt")
        self.pending_deletes_file = os.path.join(self.state_dir, "pending_deletes.json")
        self.wifi_log_file = os.path.join(self.state_dir, "wifi.log")
        self.wifi_sent_file = os.path.join(self.state_dir, "wifi.sent")

        self.upload_lock_file = os.path.join(self.run_dir, "uploading.lock")
        self.cam_op_lock_file = os.path.join(self.run_dir, "cam_op.lock")
        self.rsync_pid_file = os.path.join(self.run_dir, "rsync.pid")

        self._state_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._poll_version = None
        self._last_wifi_key = ""
        self._last_wifi_beat = 0.0
        self.conn_events_file = os.path.join(self.state_dir, "connectivity_events.jsonl")
        self.conn_state_file = os.path.join(self.state_dir, "connectivity_state.json")
        self.conn_lock_file = os.path.join(self.state_dir, "connectivity_events.lock")
        self.rsync_spool_file = os.path.join(self.state_dir, RSYNC_SPOOL_NAME)
        self.rsync_spool_lock_file = os.path.join(self.state_dir, "rsync_events.lock")
        self._conn_lock = threading.RLock()
        try:
            self._node_id = re.sub(r"[^A-Za-z0-9._-]+", "-", socket.gethostname())[:40] or "teslausb"
        except Exception:
            self._node_id = "teslausb"
        self._boot_ts = int(time.time())
        self._last_heartbeat_error = None
        self._last_heartbeat_latency_ms = None
        self._ts_ping_timeout_flag = None
        self._ts_path = None            # last known Tailscale path to the server: {"path","derp"}
        self._ts_path_checked = 0.0
        self._clk_wall = None
        self._clk_mono = None
        # Dashboard "transfer sentry" settings, written where the read-only rootfs scripts can read them
        # (/mutable is the writable data partition; STATE_DIR defaults to /mutable/teslausb-daemon).
        mutable_dir = os.path.dirname(os.path.abspath(self.state_dir))
        self.sentry_conf_file = cfg.get("sentry_conf_file") or os.environ.get("SENTRY_CONF_FILE") or os.path.join(
            mutable_dir, "teslausb-sentry.conf")
        self.battery_state_file = cfg.get("battery_state_file") or os.environ.get("BATTERY_STATE_FILE") or os.path.join(
            mutable_dir, "teslausb-battery.state")
        self.wifi_aps = WifiApManager(
            self.state_dir, iface=self.cfg.get("wifi_iface", "wlan0"), nm_dir=cfg.get("nm_conn_dir"),
            wpa_conf=cfg.get("wpa_conf_path"), backend=cfg.get("wifi_backend"),
            mounts_file=cfg.get("mounts_file", "/proc/mounts"))
        self.session_file = cfg.get("session_file") or os.path.join(
            os.path.dirname(os.path.abspath(self.state_dir)), "teslausb-daemon-session.json")
        self._session_last_write = 0.0
        self._session_last_key = None
        self._conn_tracker = {
            "initialized": False,
            "wifi_ssid": None,
            "wifi_rssi": None,
            "ts_online": None,
            "ts_state": None,
            "ts_derp": None,
            "nas_up": None,
            "last_scan_sig": "",
            "last_scan_ts": 0.0,
            "last_rssi_log_ts": 0.0,
            "last_error_key": "",
            "last_nas_retry_ts": 0.0,
        }
        # Automatic RecentClips scan push (on connect / reconnect / snapshot link farm change)
        self._recent_auto_lock = threading.Lock()
        self._recent_srv_up = False
        self._recent_ever_up = False
        self._recent_need = None
        self._recent_need_seq = 0
        self._recent_pushed_sig = None
        self._recent_sig_checked = 0.0
        self._recent_push_busy = False
        self._recent_retry_at = 0.0
        self._recent_push_thread = None

    # ---- HTTP client ----
    def api_request(self, method, path, body=None, timeout=10):
        base = self.cfg["server_url"]
        if not base:
            raise RuntimeError("SERVER_URL is not configured")
        url = base + path
        headers = {"Accept": "application/json"}
        tok = self.cfg["daemon_token"]
        if tok:
            headers["Authorization"] = "Bearer " + tok
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(raw) if raw else {}

    # ---- Pause state ----
    def get_pause_state(self):
        with self._state_lock:
            st = read_json(self.pause_file, None)
            if isinstance(st, dict) and isinstance(st.get("paused"), bool):
                return st
            return {"paused": False, "updated_at": None, "updated_by": "local", "reason": ""}

    def set_pause_state(self, paused, updated_at=None, updated_by="daemon", reason=""):
        with self._state_lock:
            st = {
                "paused": bool(paused),
                "updated_at": updated_at if updated_at is not None else time.time(),
                "updated_by": str(updated_by or "daemon"),
                "reason": str(reason or ""),
            }
            atomic_write_json(self.pause_file, st)
            return st

    # ---- Excludes ----
    def read_excludes(self):
        with self._state_lock:
            if not os.path.isfile(self.excludes_file):
                return []
            out = []
            try:
                with open(self.excludes_file, "r", encoding="utf-8") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line or line.startswith("#") or "/" not in line:
                            continue
                        parts = line.split("/")
                        if len(parts) != 2:
                            continue
                        try:
                            cat, ev = validate_event(parts[0], parts[1])
                            out.append("%s/%s" % (cat, ev))
                        except ValueError:
                            continue
            except OSError:
                return []
            return sorted(set(out))

    def write_excludes(self, keys):
        with self._state_lock:
            valid = set()
            for k in keys:
                if not isinstance(k, str) or "/" not in k:
                    continue
                parts = k.split("/")
                if len(parts) != 2:
                    continue
                try:
                    cat, ev = validate_event(parts[0], parts[1])
                    valid.add("%s/%s" % (cat, ev))
                except ValueError:
                    continue
            # Ensure any pending_deletes stay excluded until flushed
            for item in self.read_pending_deletes():
                valid.add(item["key"])
            sorted_keys = sorted(valid)
            content = ("\n".join(sorted_keys) + "\n") if sorted_keys else ""
            atomic_write_text(self.excludes_file, content)
            return sorted_keys

    def add_exclude(self, category, event_id):
        cat, ev = validate_event(category, event_id)
        key = "%s/%s" % (cat, ev)
        with self._state_lock:
            cur = set(self.read_excludes())
            cur.add(key)
            self.write_excludes(cur)
        return key

    # ---- Pending deletes ----
    def read_pending_deletes(self):
        with self._state_lock:
            items = read_json(self.pending_deletes_file, [])
            if not isinstance(items, list):
                return []
            valid = []
            seen = set()
            for it in items:
                if not isinstance(it, dict):
                    continue
                try:
                    cat, ev = validate_event(it.get("category"), it.get("event_id"))
                except ValueError:
                    continue
                key = "%s/%s" % (cat, ev)
                if key in seen:
                    continue
                seen.add(key)
                valid.append({
                    "category": cat,
                    "event_id": ev,
                    "key": key,
                    "reason": str(it.get("reason") or ""),
                    "queued_at": it.get("queued_at") or time.time(),
                })
            return valid

    def queue_pending_delete(self, category, event_id, reason=""):
        cat, ev = validate_event(category, event_id)
        key = "%s/%s" % (cat, ev)
        with self._state_lock:
            items = self.read_pending_deletes()
            if not any(it["key"] == key for it in items):
                items.append({
                    "category": cat,
                    "event_id": ev,
                    "key": key,
                    "reason": str(reason or ""),
                    "queued_at": time.time(),
                })
                atomic_write_json(self.pending_deletes_file, items)
        return key

    # ---- Runtime upload/rsync status ----
    def is_upload_locked(self):
        """Return True if archive-clips.sh currently holds uploading.lock."""
        if not os.path.exists(self.upload_lock_file):
            return False
        fd = None
        try:
            fd = os.open(self.upload_lock_file, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except OSError:
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def is_overlay_mounted(self):
        """Check /proc/mounts on Linux for an active TeslaCam overlay mount."""
        if not os.path.isfile("/proc/mounts"):
            return False
        try:
            with open("/proc/mounts", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 3 and parts[2] == "overlay" and "teslacam" in parts[1].lower():
                        return True
        except OSError:
            pass
        return False

    def is_upload_active(self):
        return self.is_upload_locked() or self.is_overlay_mounted()

    def get_rsync_pid(self):
        if not os.path.isfile(self.rsync_pid_file):
            return None
        try:
            with open(self.rsync_pid_file, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            pid = int(raw)
            return pid if pid > 1 else None
        except (OSError, ValueError):
            return None

    def is_pid_alive(self, pid):
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # Treat zombie processes as no longer alive
        proc_stat = "/proc/%d/stat" % pid
        if os.path.isfile(proc_stat):
            try:
                with open(proc_stat, "r", encoding="utf-8") as f:
                    st = f.read()
                rparen = st.rfind(")")
                if rparen > 0:
                    state = st[rparen + 2 : rparen + 3]
                    if state in ("Z", "X"):
                        return False
            except OSError:
                return False
        else:
            try:
                rc, out, _ = run_cmd("ps -o state= -p %d" % pid, timeout=2)
                if rc != 0 or not out or out.startswith("Z"):
                    return False
            except Exception:
                pass
        return True

    def is_rsync_running(self):
        pid = self.get_rsync_pid()
        if pid and self.is_pid_alive(pid):
            return True
        return False

    def kill_active_rsync(self):
        pid = self.get_rsync_pid()
        if not pid:
            return False, None, "no active rsync.pid"
        if not self.is_pid_alive(pid):
            try:
                os.unlink(self.rsync_pid_file)
            except OSError:
                pass
            return False, pid, "cleaned stale rsync.pid"
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self.is_pid_alive(pid):
            time.sleep(0.1)
        if self.is_pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            time.sleep(0.2)
        alive_after = self.is_pid_alive(pid)
        try:
            os.unlink(self.rsync_pid_file)
        except OSError:
            pass
        return (not alive_after), pid, "killed" if not alive_after else "still alive after SIGKILL"

    # ---- Transfer sentry settings (Dashboard -> /mutable/teslausb-sentry.conf) ----
    @staticmethod
    def _read_kv_file(path):
        out = {}
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip("'\"")
        except OSError:
            return {}
        return out

    def read_sentry_conf(self):
        """Return (on: bool|None, pct: int|None) currently stored for awake_start."""
        kv = self._read_kv_file(self.sentry_conf_file)
        on = kv.get("SENTRY_ON_TRANSFER")
        pct = kv.get("SENTRY_MIN_BATTERY_PCT")
        on_b = {"1": True, "0": False}.get(on)
        pct_i = None
        if pct is not None and re.match(r"^\d{1,3}$", pct) and 0 <= int(pct) <= 100:
            pct_i = int(pct)
        return on_b, pct_i

    def apply_sentry_settings(self, st):
        if not isinstance(st, dict):
            return False
        on = st.get("sentry_on_transfer")
        pct = st.get("sentry_min_battery_pct")
        if isinstance(pct, float) and pct.is_integer():
            pct = int(pct)
        if not isinstance(on, bool) or isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= 100:
            LOG.warning("Ignoring invalid sentry settings from server")
            return False
        cur_on, cur_pct = self.read_sentry_conf()
        if cur_on == on and cur_pct == pct:
            return True
        content = (
            "# Written by teslausb-daemon from Dashboard settings. Do not edit.\n"
            "SENTRY_ON_TRANSFER=%d\n"
            "SENTRY_MIN_BATTERY_PCT=%d\n"
        ) % (1 if on else 0, pct)
        try:
            atomic_write_text(self.sentry_conf_file, content)
            LOG.info("Sentry settings synced: SENTRY_ON_TRANSFER=%d SENTRY_MIN_BATTERY_PCT=%d", 1 if on else 0, pct)
        except OSError as e:
            LOG.warning("Cannot write %s: %s", self.sentry_conf_file, e)
            return False
        return True

    def battery_report(self):
        """Last battery reading / sentry decision recorded by awake_start, if any."""
        kv = self._read_kv_file(self.battery_state_file)
        out = {}
        pct = kv.get("LAST_BATTERY_PCT")
        if pct is not None and re.match(r"^\d{1,3}$", pct) and int(pct) <= 100:
            out["last_battery_pct"] = int(pct)
        at = kv.get("LAST_BATTERY_AT")
        if at is not None and re.match(r"^\d{1,12}$", at):
            out["last_battery_at"] = int(at)
        dec = kv.get("LAST_SENTRY_DECISION")
        if dec and re.match(r"^[a-z_]{1,40}$", dec):
            out["last_sentry_decision"] = dec
        return out

    # ---- Sync from server poll payload ----
    def sync_from_poll_payload(self, payload):
        if not isinstance(payload, dict):
            return
        if isinstance(payload.get("version"), int):
            self._poll_version = payload["version"]
        up = payload.get("upload_paused")
        if isinstance(up, dict) and isinstance(up.get("paused"), bool):
            self.set_pause_state(
                paused=up["paused"],
                updated_at=up.get("updated_at"),
                updated_by=up.get("updated_by") or "server",
                reason=up.get("reason") or "",
            )
        if "sentry_settings" in payload:
            self.apply_sentry_settings(payload.get("sentry_settings"))
        wa = payload.get("wifi_ap_settings")
        if isinstance(wa, dict):
            try:
                self.wifi_aps.apply_desired(wa)
            except Exception as e:
                LOG.warning("Wi-Fi AP sync failed: %s", type(e).__name__)
        excl = payload.get("excludes")
        if isinstance(excl, list):
            keys = []
            for item in excl:
                if isinstance(item, dict) and isinstance(item.get("key"), str):
                    keys.append(item["key"])
                elif isinstance(item, str):
                    keys.append(item)
            self.write_excludes(keys)

    def quick_sync(self, timeout=3.0):
        """Non-blocking server sync (poll?timeout=0) with short HTTP timeout.
        Also safely processes/acks any commands claimed when the main daemon is offline."""
        if not self.cfg["server_url"]:
            return False
        try:
            status, payload = self.api_request("GET", "/api/v1/daemon/poll?timeout=0", timeout=timeout)
            if status == 200 and isinstance(payload, dict):
                self.sync_from_poll_payload(payload)
                for cmd in payload.get("commands") or []:
                    ctype = cmd.get("type", "")
                    cid = cmd.get("id", "")
                    cpayload = cmd.get("payload") or {}
                    if ctype == "resume_upload":
                        # Already inside connect-archive.sh; clear pause and ack without restarting service
                        self.set_pause_state(False, updated_by="quick_sync", reason=str(cpayload.get("reason") or ""))
                        self.ack_command(cid, "acked", {"paused": False, "restarted": False, "via": "quick_sync"})
                    elif ctype == "delete_event":
                        # Defer USB delete until disconnect-archive.sh flushes
                        try:
                            cat, ev = parse_event_ref(cpayload)
                            key = self.add_exclude(cat, ev)
                            self.queue_pending_delete(cat, ev, reason=str(cpayload.get("reason") or ""))
                            self.ack_command(cid, "acked", {"excluded": key, "deferred_until_idle": True, "deleted": False})
                        except Exception as ex:
                            self.ack_command(cid, "failed", {"error": str(ex)})
                    else:
                        st, res = self.execute_command(cmd)
                        self.ack_command(cid, st, res)
                return True
        except Exception as e:
            LOG.debug("quick_sync failed (falling back to local state): %s", e)
        return False

    # ---- Two-stage USB-safe deletion ----
    def flush_pending_deletes(self):
        os.makedirs(self.run_dir, exist_ok=True)
        lock_fd = os.open(self.cam_op_lock_file, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            items = self.read_pending_deletes()
            if not items:
                return {"flushed": 0, "completed": [], "errors": [], "remaining": 0}
            if self.is_upload_active():
                LOG.info("Upload active; deferring %d pending delete(s)", len(items))
                return {"flushed": 0, "deferred": True, "completed": [], "errors": [], "remaining": len(items)}

            link_dir = self.cfg["teslacam_link_dir"]
            cam_mount = self.cfg["cam_mount"]
            cam_teslacam = os.path.join(cam_mount, "TeslaCam")

            # Stage 2a: remove symlink tree under TESLACAM_LINK_DIR
            link_removed = []
            for it in items:
                cat, ev = it["category"], it["event_id"]
                if os.path.isdir(link_dir):
                    try:
                        target_link = safe_subpath(link_dir, cat, ev)
                        if os.path.islink(target_link) or os.path.isfile(target_link):
                            os.unlink(target_link)
                            link_removed.append(it["key"])
                        elif os.path.isdir(target_link):
                            shutil.rmtree(target_link)
                            link_removed.append(it["key"])
                    except Exception as e:
                        LOG.warning("Failed removing link tree %s: %s", it["key"], e)

            # Stage 2b: disable gadget -> mount -> delete from cam_disk -> umount -> ALWAYS enable gadget
            completed = []
            errors = []
            rc_dis, _, err_dis = run_cmd(self.cfg["disable_gadget_cmd"])
            if rc_dis != 0:
                LOG.error("disable_gadget failed (rc=%d): %s", rc_dis, err_dis)
                return {
                    "flushed": 0,
                    "completed": [],
                    "errors": ["disable_gadget rc=%d: %s" % (rc_dis, err_dis)],
                    "remaining": len(items),
                }
            try:
                rc_mnt, _, err_mnt = run_cmd(self.cfg["mount_cam_cmd"])
                if rc_mnt != 0:
                    LOG.error("mount_cam failed (rc=%d): %s", rc_mnt, err_mnt)
                    errors.append("mount_cam rc=%d: %s" % (rc_mnt, err_mnt))
                else:
                    try:
                        for it in items:
                            cat, ev = it["category"], it["event_id"]
                            try:
                                if os.path.isdir(cam_teslacam):
                                    target = safe_subpath(cam_teslacam, cat, ev)
                                    if os.path.islink(target) or os.path.isfile(target):
                                        os.unlink(target)
                                    elif os.path.isdir(target):
                                        shutil.rmtree(target)
                                completed.append(it["key"])
                            except Exception as e:
                                errors.append("%s: %s" % (it["key"], e))
                    finally:
                        rc_umnt, _, err_umnt = run_cmd(self.cfg["umount_cam_cmd"])
                        if rc_umnt != 0:
                            LOG.error("umount_cam failed (rc=%d): %s", rc_umnt, err_umnt)
                            errors.append("umount_cam rc=%d: %s" % (rc_umnt, err_umnt))
            finally:
                rc_en, _, err_en = run_cmd(self.cfg["enable_gadget_cmd"])
                if rc_en != 0:
                    LOG.error("enable_gadget failed (rc=%d): %s", rc_en, err_en)
                    errors.append("enable_gadget rc=%d: %s" % (rc_en, err_en))

            # Update pending_deletes.json (remove completed)
            done_set = set(completed)
            remaining = [it for it in items if it["key"] not in done_set]
            with self._state_lock:
                atomic_write_json(self.pending_deletes_file, remaining)

            return {
                "flushed": len(completed),
                "completed": completed,
                "links_removed": link_removed,
                "errors": errors,
                "remaining": len(remaining),
            }
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    # ---- Manual restart transfer (Dashboard "重啟傳輸") ----
    def archiveloop_running(self):
        try:
            rc, out, _ = run_cmd("pgrep -f archiveloop", timeout=5)
            return rc == 0 and bool(out.strip())
        except Exception:
            return False

    def restart_transfer(self):
        """Ask archiveloop to leave its post-archive wait and start a new archive cycle.

        archiveloop waits in wait_for_archive_to_be_unreachable() after every archive cycle
        (success or failure) until the archive becomes unreachable (Wi-Fi disconnect).
        Touching /tmp/teslausb-trigger-archive makes that wait return, and the normal loop then
        runs wait_for_archive_to_be_reachable -> awake_start (sentry/BLE) -> snapshot -> archive_clips,
        exactly like a reconnect. Never starts a second rsync while one is running."""
        trigger = self.cfg.get("archive_trigger_file") or "/tmp/teslausb-trigger-archive"
        if self.is_upload_active() or self.is_rsync_running():
            return "failed", {"triggered": False, "error": "uploading", "message": "目前正在傳輸，無需重啟"}
        if self.get_pause_state().get("paused"):
            return "failed", {"triggered": False, "error": "paused", "message": "上傳已暫停，請先恢復上傳"}
        if not self.archiveloop_running():
            return "failed", {"triggered": False, "error": "archiveloop_not_running", "message": "Pi 的 archiveloop 未執行"}
        if os.path.exists(trigger):
            return "acked", {"triggered": True, "already_pending": True}
        try:
            with open(trigger, "a"):
                pass
        except OSError as e:
            return "failed", {"triggered": False, "error": "trigger_write_failed", "message": str(e)}
        # Re-check: if a cycle started meanwhile, archiveloop clears the trigger at the end of the cycle.
        if self.is_upload_active() or self.is_rsync_running():
            LOG.info("restart_transfer: archive cycle became active; trigger left for archiveloop to clear")
        LOG.info("restart_transfer: created %s", trigger)
        return "acked", {"triggered": True, "trigger": os.path.basename(trigger)}

    # ---- On-demand RecentClips range upload ----
    def recent_available(self):
        return RU is not None

    def recent_maybe_trigger(self):
        """When queued RecentClips are waiting and archiveloop is idle (waiting after a cycle), ask it to
        run a new archive cycle via the manual restart trigger. Throttled; never while uploading/paused."""
        if RU is None:
            return False
        try:
            if not RU.has_pending():
                return False
            now = time.time()
            if now - getattr(self, "_recent_last_trigger", 0.0) < 120.0:
                return False
            st, _ = self.restart_transfer()
            if st == "acked":
                self._recent_last_trigger = now
                LOG.info("recent upload queue: requested an archive cycle")
                return True
        except Exception as e:
            LOG.debug("recent trigger check failed: %s", e)
        return False

    # ---- Automatic RecentClips scan push ----
    RECENT_SIG_CHECK_SEC = 60.0     # how often the (cheap, non-following) link farm signature is checked while online
    RECENT_PUSH_RETRY_SEC = 60.0    # retry delay after a failed push while still connected

    def _recent_signature(self):
        if self.cfg.get("teslacam_link_dir"):
            os.environ.setdefault("TESLACAM_LINK_DIR", self.cfg["teslacam_link_dir"])
        return RU.link_farm_signature()

    def recent_auto_tick(self, server_up, now=None):
        """Called once per telemetry cycle with the heartbeat result. Never blocks: the scan and the
        HTTP push run in a short-lived background thread."""
        if RU is None or not self.cfg.get("server_url"):
            return None
        now = time.time() if now is None else now
        start = None
        try:
            with self._recent_auto_lock:
                was = self._recent_srv_up
                self._recent_srv_up = bool(server_up)
                if not server_up:
                    return None
                if not was:
                    self._recent_need = "connect" if not self._recent_ever_up else "reconnect"
                    self._recent_need_seq += 1
                    self._recent_ever_up = True
                    self._recent_retry_at = 0.0
                elif (self._recent_need is None and not self._recent_push_busy
                      and now - self._recent_sig_checked >= self.RECENT_SIG_CHECK_SEC):
                    self._recent_sig_checked = now
                    try:
                        sig = self._recent_signature()
                    except Exception as e:
                        LOG.debug("recent signature failed: %s", e)
                        sig = None
                    if sig is not None and self._recent_pushed_sig is not None and sig != self._recent_pushed_sig:
                        self._recent_need = "snapshot_change"
                        self._recent_need_seq += 1
                if self._recent_need and not self._recent_push_busy and now >= self._recent_retry_at:
                    start = self._recent_need
                    self._recent_push_busy = True
            if start:
                t = threading.Thread(target=self._recent_push_worker, args=(start,),
                                     name="recent-auto-scan", daemon=True)
                self._recent_push_thread = t
                t.start()
        except Exception as e:
            LOG.debug("recent auto tick failed: %s", e)
        return start

    def _recent_push_worker(self, reason):
        ok = False
        sig = None
        seq = None
        try:
            if self.cfg.get("teslacam_link_dir"):
                os.environ.setdefault("TESLACAM_LINK_DIR", self.cfg["teslacam_link_dir"])
            with self._recent_auto_lock:
                seq = self._recent_need_seq
            sig = RU.link_farm_signature()
            scan = RU.scan()
            body = {"scan": scan, "reason": reason, "signature": sig, "daemon_version": DAEMON_VERSION}
            try:
                body["queue"] = RU.queue_summary()
            except Exception as e:
                LOG.debug("recent queue summary failed: %s", e)
            status, _ = self.api_request("POST", "/api/v1/daemon/recent-scan", body, timeout=20)
            ok = status == 200
            if ok:
                LOG.info("recent auto scan pushed (%s): %d segments, %d clips", reason,
                         len(scan.get("segments") or []), int(scan.get("clip_count") or 0))
            else:
                LOG.info("recent auto scan push failed (%s): HTTP %s", reason, status)
        except Exception as e:
            LOG.info("recent auto scan push failed (%s): %s", reason, e)
        finally:
            with self._recent_auto_lock:
                self._recent_push_busy = False
                if ok:
                    self._recent_pushed_sig = sig
                    self._recent_sig_checked = time.time()
                    # Clear the request only if nothing newer was requested while we were pushing.
                    if self._recent_need_seq == seq:
                        self._recent_need = None
                    self._recent_retry_at = 0.0
                else:
                    if self._recent_need is None:
                        self._recent_need = reason
                    self._recent_retry_at = time.time() + self.RECENT_PUSH_RETRY_SEC

    def recent_command(self, ctype, payload):
        if RU is None:
            return "failed", {"error": "recent_upload module not installed"}
        # The link farm path is configurable; keep the helper in sync with this daemon's config.
        if self.cfg.get("teslacam_link_dir"):
            os.environ.setdefault("TESLACAM_LINK_DIR", self.cfg["teslacam_link_dir"])
        if ctype == "recent_scan":
            res = RU.scan()
            return "acked", {"scan": res, "queue": RU.queue_summary(check_sources=True)}
        if ctype == "recent_status":
            return "acked", {"queue": RU.queue_summary(check_sources=True), "scan": RU.latest_scan()}
        if ctype == "recent_enqueue":
            try:
                item = RU.enqueue(payload.get("start"), payload.get("end"))
            except ValueError as e:
                return "failed", {"error": str(e), "queue": RU.queue_summary()}
            triggered = False
            if not (self.is_upload_active() or self.is_rsync_running()):
                st, _ = self.restart_transfer()
                triggered = st == "acked"
                if triggered:
                    self._recent_last_trigger = time.time()
            return "acked", {"queued": item.get("id"), "folder": item.get("folder"),
                              "files": len(item.get("files") or []), "triggered": triggered,
                              "queue": RU.queue_summary()}
        if ctype == "recent_cancel":
            try:
                item = RU.cancel(payload.get("id"))
            except ValueError as e:
                return "failed", {"error": str(e), "queue": RU.queue_summary()}
            return "acked", {"cancelled": item.get("id"), "queue": RU.queue_summary()}
        return "failed", {"error": "unsupported command type: %s" % ctype}

    # ---- Command execution ----
    def execute_command(self, cmd):
        cid = cmd.get("id", "")
        ctype = cmd.get("type", "")
        payload = cmd.get("payload") or {}
        LOG.info("Executing command id=%s type=%s", cid, ctype)
        try:
            if ctype == "interrupt_upload":
                self.set_pause_state(True, updated_by="command", reason=str(payload.get("reason") or ""))
                killed, pid, detail = self.kill_active_rsync()
                return "acked", {"paused": True, "rsync_killed": killed, "pid": pid, "detail": detail}

            if ctype == "resume_upload":
                self.set_pause_state(False, updated_by="command", reason=str(payload.get("reason") or ""))
                restarted = False
                rc = 0
                err = ""
                if not self.is_rsync_running():
                    rc, _, err = run_cmd(self.cfg["restart_teslausb_cmd"])
                    restarted = (rc == 0)
                    if rc != 0:
                        return "failed", {"paused": False, "restarted": False, "rc": rc, "error": err}
                return "acked", {"paused": False, "restarted": restarted, "rc": rc}

            if ctype == "exclude_event":
                cat, ev = parse_event_ref(payload)
                key = self.add_exclude(cat, ev)
                restarted = False
                if payload.get("interrupt_if_active") and self.is_rsync_running():
                    self.kill_active_rsync()
                    rc, _, _ = run_cmd(self.cfg["restart_teslausb_cmd"])
                    restarted = (rc == 0)
                return "acked", {"excluded": key, "restarted": restarted}

            if ctype == "delete_event":
                cat, ev = parse_event_ref(payload)
                # Stage 1: immediately add to excludes.txt
                key = self.add_exclude(cat, ev)
                # Stage 2: queue for USB-safe deletion
                self.queue_pending_delete(cat, ev, reason=str(payload.get("reason") or ""))
                if self.is_upload_active():
                    return "acked", {"excluded": key, "deferred_until_idle": True, "deleted": False}
                res = self.flush_pending_deletes()
                ok = key in res.get("completed", []) and not res.get("errors")
                return ("acked" if ok else "failed"), {
                    "excluded": key,
                    "deferred_until_idle": False,
                    "deleted": key in res.get("completed", []),
                    "flush": res,
                }

            if ctype == "restart_transfer":
                return self.restart_transfer()

            if ctype in ("recent_scan", "recent_enqueue", "recent_cancel", "recent_status"):
                return self.recent_command(ctype, payload)

            if ctype == "sync_chime":
                chime_cmd = self.cfg["chime_cmd"]
                if not chime_cmd or not os.path.isfile(chime_cmd):
                    return "acked", {"skipped": True, "reason": "CHIME_CMD not configured"}
                rc1, out1, err1 = run_cmd(chime_cmd, ["fetch"])
                rc2 = 0
                if rc1 == 0 and not self.is_upload_active():
                    rc2, _, _ = run_cmd(chime_cmd, ["install", "--reconnect"])
                return ("acked" if rc1 == 0 and rc2 == 0 else "failed"), {
                    "fetch_rc": rc1,
                    "install_rc": rc2,
                    "stdout": out1[:200],
                    "stderr": err1[:200],
                }

            return "failed", {"error": "unsupported command type: %s" % ctype}
        except Exception as e:
            LOG.exception("Command %s (%s) failed", cid, ctype)
            return "failed", {"error": str(e)}

    def ack_command(self, command_id, status, result):
        try:
            self.api_request(
                "POST",
                "/api/v1/daemon/ack",
                {"command_id": command_id, "status": status, "result": result},
                timeout=10,
            )
        except Exception as e:
            LOG.warning("Failed to ack command %s: %s", command_id, e)

    # ---- Wi-Fi telemetry & Heartbeat ----
    def sample_wifi(self):
        iface = self.cfg["wifi_iface"]
        ssid, sig, freq, rate = "-", "-", "-", "-"
        if shutil.which("iw"):
            try:
                rc, out, _ = run_cmd("iw dev %s link" % shlex.quote(iface), timeout=5)
                if rc == 0 and out:
                    m = re.search(r"^\s*SSID:\s*(.+)$", out, re.M)
                    if m:
                        ssid = m.group(1).strip().replace("\t", " ")[:64] or "-"
                    m = re.search(r"^\s*signal:\s*(-?\d+)", out, re.M)
                    if m:
                        sig = m.group(1)
                    m = re.search(r"^\s*freq:\s*(\d+)", out, re.M)
                    if m:
                        freq = m.group(1)
                    m = re.search(r"^\s*tx bitrate:\s*(\d+(?:\.\d+)?)", out, re.M)
                    if m:
                        rate = m.group(1)
            except Exception:
                pass
        return {"ssid": ssid, "signal_dbm": sig, "freq": freq, "rate": rate}

    def record_wifi_sample(self, sample, nas_up):
        now = time.time()
        nas = "up" if nas_up else "down"
        rs = "rsync" if self.is_rsync_running() else "idle"
        state_key = "%s|%s" % (sample["ssid"], nas)
        ev = ""
        if state_key != self._last_wifi_key:
            ev = "CHANGE"
        elif (now - self._last_wifi_beat) >= self.cfg["wifi_beat_interval"]:
            ev = "beat"
        if not ev:
            return None
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        line = "%s\t%s\t%s\tsig=%s\tfreq=%s\trate=%s\tnas=%s\t%s\n" % (
            ts, ev, sample["ssid"], sample["signal_dbm"], sample["freq"], sample["rate"], nas, rs
        )
        try:
            with open(self.wifi_log_file, "a", encoding="utf-8") as f:
                f.write(line)
            if os.path.getsize(self.wifi_log_file) > WIFI_MAX_BYTES:
                os.replace(self.wifi_log_file, self.wifi_log_file + ".1")
        except OSError as e:
            LOG.warning("Could not write wifi.log: %s", e)
        self._last_wifi_key = state_key
        self._last_wifi_beat = now
        return line.strip()

    def push_wifi_log(self):
        """Push unsent lines from wifi.log to POST /api/v1/hooks/lifecycle (event='wifi')."""
        if not self.cfg["server_url"] or not os.path.isfile(self.wifi_log_file):
            return 0
        sent_ino, sent_off = 0, 0
        if os.path.isfile(self.wifi_sent_file):
            try:
                with open(self.wifi_sent_file, "r", encoding="utf-8") as f:
                    parts = f.read().strip().split()
                    if len(parts) == 2:
                        sent_ino, sent_off = int(parts[0]), int(parts[1])
            except (OSError, ValueError):
                pass
        try:
            st = os.stat(self.wifi_log_file)
        except OSError:
            return 0
        off = sent_off if (st.st_ino == sent_ino and st.st_size >= sent_off) else 0
        if st.st_size <= off:
            return 0
        with open(self.wifi_log_file, "rb") as f:
            f.seek(off)
            chunk = f.read(WIFI_PUSH_CHUNK)
        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            return 0
        chunk = chunk[: last_nl + 1]
        lines = [ln for ln in chunk.decode("utf-8", "replace").splitlines() if ln.strip()]
        if not lines:
            return 0
        try:
            status, _ = self.api_request("POST", "/api/v1/hooks/lifecycle", {"event": "wifi", "lines": lines}, timeout=10)
            if status == 200:
                atomic_write_text(self.wifi_sent_file, "%d %d\n" % (st.st_ino, off + len(chunk)))
                return len(lines)
        except Exception as e:
            LOG.debug("push_wifi_log failed: %s", e)
        return 0

    @staticmethod
    def _parse_int_or_none(val):
        if val is None or val == "" or val == "-":
            return None
        try:
            return int(float(val))
        except (TypeError, ValueError):
            return None

    def scan_wifi(self, active=False):
        """Scan nearby Wi-Fi SSIDs and RSSI (dBm). Passive dump by default to avoid disrupting active link."""
        iface = self.cfg["wifi_iface"]
        best = {}
        err_msg = None
        if shutil.which("iw"):
            cmd = "iw dev %s %s" % (shlex.quote(iface), "scan" if active else "scan dump")
            try:
                rc, out, err = run_cmd(cmd, timeout=10)
                if rc == 0 and out:
                    cur_sig = None
                    cur_freq = None
                    for raw in out.splitlines():
                        line = raw.strip()
                        if line.startswith("BSS "):
                            cur_sig = None
                            cur_freq = None
                        elif line.startswith("freq:"):
                            cur_freq = self._parse_int_or_none(line.split(":", 1)[1].strip())
                        elif line.startswith("signal:"):
                            m = re.search(r"(-?\d+(?:\.\d+)?)", line)
                            if m:
                                cur_sig = int(round(float(m.group(1))))
                        elif line.startswith("SSID:"):
                            ssid = line.split(":", 1)[1].strip().replace("\t", " ")[:64]
                            if ssid:
                                prev = best.get(ssid)
                                if prev is None or (cur_sig is not None and (prev["rssi_dbm"] is None or cur_sig > prev["rssi_dbm"])):
                                    best[ssid] = {"ssid": ssid, "rssi_dbm": cur_sig, "freq": cur_freq}
                elif rc != 0:
                    err_msg = err or ("iw scan rc=%d" % rc)
            except Exception as e:
                err_msg = str(e)
        if not best and shutil.which("nmcli"):
            try:
                rescan = "yes" if active else "no"
                rc, out, err = run_cmd("nmcli -t -f SSID,SIGNAL,FREQ dev wifi list --rescan %s" % rescan, timeout=10)
                if rc == 0 and out:
                    err_msg = None
                    for raw in out.splitlines():
                        parts = raw.rsplit(":", 2)
                        if len(parts) != 3:
                            continue
                        ssid = parts[0].strip().replace("\t", " ")[:64]
                        if not ssid:
                            continue
                        pct = self._parse_int_or_none(parts[1])
                        # Approximate dBm from nmcli 0..100 quality if iw was not available
                        sig = int(round((pct / 2.0) - 100.0)) if pct is not None else None
                        m_f = re.search(r"(\d+)", parts[2])
                        freq = int(m_f.group(1)) if m_f else None
                        prev = best.get(ssid)
                        if prev is None or (sig is not None and (prev["rssi_dbm"] is None or sig > prev["rssi_dbm"])):
                            best[ssid] = {"ssid": ssid, "rssi_dbm": sig, "freq": freq}
                elif rc != 0 and not err_msg:
                    err_msg = err or ("nmcli scan rc=%d" % rc)
            except Exception as e:
                if not err_msg:
                    err_msg = str(e)
        networks = sorted(
            best.values(),
            key=lambda x: (x["rssi_dbm"] is not None, x["rssi_dbm"] if x["rssi_dbm"] is not None else -999),
            reverse=True,
        )
        ok = (len(networks) > 0) or (err_msg is None)
        return {"ok": ok, "networks": networks, "error": err_msg}

    def _tailscale_peer_host(self):
        """Tailscale peer to probe: host of SERVER_URL (the NAS over Tailscale)."""
        url = self.cfg.get("server_url") or ""
        try:
            host = urllib.parse.urlparse(url).hostname
        except ValueError:
            host = None
        return host

    def _tailscale_ping_peer(self, ts_bin, peer):
        """Probe the real Tailscale data path to `peer` with `tailscale ping --c 1`.

        Returns (ok, detail). Uses --timeout when the installed CLI supports it;
        otherwise relies on the subprocess timeout.
        """
        if not peer:
            return False, "no Tailscale peer configured (SERVER_URL host unknown)"
        if self._ts_ping_timeout_flag is None:
            try:
                _rc, hout, herr = run_cmd("%s ping --help" % shlex.quote(ts_bin), timeout=5)
                self._ts_ping_timeout_flag = "--timeout" in ((hout or "") + (herr or ""))
            except Exception:
                self._ts_ping_timeout_flag = False
        cmd = "%s ping --c 1" % shlex.quote(ts_bin)
        if self._ts_ping_timeout_flag:
            cmd += " --timeout=3s"
        cmd += " %s" % shlex.quote(peer)
        try:
            rc, out, err = run_cmd(cmd, timeout=6)
        except subprocess.TimeoutExpired:
            return False, "tailscale ping %s timed out" % peer
        except Exception as e:
            return False, "tailscale ping %s error: %s" % (peer, e)
        text = "\n".join(x for x in (out, err) if x)
        # `tailscale ping` exits 1 with "direct connection not established" even when the peer
        # answered via DERP relay; a pong line means the Tailscale data path works.
        if "pong from" in text.lower():
            pong = next((ln.strip() for ln in text.splitlines() if "pong" in ln.lower()), "pong")
            return True, pong
        reason = " ".join(ln.strip() for ln in text.splitlines() if ln.strip() and "pong" not in ln.lower())
        if not reason:
            reason = "no pong (rc=%d)" % rc
        return False, "tailscale ping %s failed: %s" % (peer, reason[:200])

    def sample_tailscale(self):
        """Query local tailscaled status and verify real Tailscale connectivity.

        Tailscale state comes only from Tailscale itself (never inferred from NAS reachability):
        - BackendState != Running -> offline.
        - Running and Self.Online -> online.
        - Running but Self.Online False (control-plane heartbeat lost) -> confirm the data path
          with `tailscale ping` to the NAS peer; pong -> online (control_online False).
        """
        ts_bin = shutil.which("tailscale") or ("/usr/bin/tailscale" if os.path.exists("/usr/bin/tailscale") else None)
        base = {
            "available": True,
            "online": False,
            "state": None,
            "ip": None,
            "hostname": None,
            "derp": None,
            "health": [],
            "control_online": None,
            "peer_ping": None,
            "error": None,
        }
        if not ts_bin:
            res = dict(base)
            res.update({"available": False, "online": None})
            return res

        def health_text(health):
            items = [str(h) for h in health if h] if isinstance(health, list) else []
            return ("; ".join(items))[:200]

        try:
            rc, out, err = run_cmd("%s status --json" % shlex.quote(ts_bin), timeout=5)
            if rc != 0 or not out:
                res = dict(base)
                res.update({"state": "Error", "error": err or ("tailscale status rc=%d" % rc)})
                return res
            data = json.loads(out)
            backend_state = data.get("BackendState") or "Unknown"
            self_node = data.get("Self") or {}
            control_online = bool(self_node.get("Online"))
            ips = self_node.get("TailscaleIPs") or []
            health = data.get("Health") or []
            if not isinstance(health, list):
                health = [str(health)]
            res = dict(base)
            res.update({
                "state": backend_state,
                "ip": ips[0] if ips else None,
                "hostname": self_node.get("HostName") or None,
                "derp": self_node.get("Relay") or None,
                "health": health,
                "control_online": control_online,
            })
            htxt = health_text(health)
            if backend_state != "Running":
                res["online"] = False
                res["error"] = "Tailscale %s" % backend_state + (" (%s)" % htxt if htxt else "")
                return res
            if control_online:
                res["online"] = True
                return res
            peer = self._tailscale_peer_host()
            ok, detail = self._tailscale_ping_peer(ts_bin, peer)
            res["peer_ping"] = {"peer": peer, "ok": ok, "detail": detail}
            if ok:
                res["online"] = True
                return res
            res["online"] = False
            res["error"] = detail + ("; health: %s" % htxt if htxt else "")
            return res
        except Exception as e:
            res = dict(base)
            res.update({"state": "Error", "error": str(e)})
            return res

    def probe_tailscale_path(self, ts_sample, now=None):
        """Check whether the Tailscale path to the server is direct or relayed via DERP.

        Runs 'tailscale ping --c 1 <server>' at most every TS_PATH_PING_INTERVAL seconds while
        Tailscale is online, and reuses the ping already done by sample_tailscale when present.
        Returns {"path": "direct"|"relay", "derp": region|None} or None when unknown.
        """
        t = float(now) if now is not None else time.time()
        if not ts_sample or not ts_sample.get("available") or not ts_sample.get("online"):
            return self._ts_path
        pp = ts_sample.get("peer_ping") or {}
        if pp.get("ok") and pp.get("detail"):
            got = parse_tailscale_path(pp["detail"])
            if got:
                self._ts_path = got
                self._ts_path_checked = t
                return got
        if self._ts_path is not None and (t - self._ts_path_checked) < TS_PATH_PING_INTERVAL:
            return self._ts_path
        self._ts_path_checked = t
        ts_bin = shutil.which("tailscale") or ("/usr/bin/tailscale" if os.path.exists("/usr/bin/tailscale") else None)
        peer = self._tailscale_peer_host()
        if not ts_bin or not peer:
            return self._ts_path
        try:
            ok, detail = self._tailscale_ping_peer(ts_bin, peer)
        except Exception:
            ok, detail = False, ""
        got = parse_tailscale_path(detail) if ok else None
        if got:
            self._ts_path = got
        return self._ts_path

    # ---- Clock jump correction (Pi without RTC boots with a stale clock, then NTP steps it) ----
    def check_clock_jump(self, now=None, mono=None):
        """Detect a wall-clock step and re-stamp buffered (not yet acknowledged) connectivity events.

        Events recorded before the step carry the stale clock; shifting them by the jump puts them on
        the corrected timeline so the server matches them to the right session. Returns the jump in
        seconds (0 when none).

        The reference clock is CLOCK_BOOTTIME (includes suspend time) where available: with plain
        CLOCK_MONOTONIC a suspend/resume looked like a huge forward clock jump and shifted events
        recorded after wake (e.g. sentry_on) into the future.
        """
        wall = float(now) if now is not None else time.time()
        m = float(mono) if mono is not None else _reference_clock()
        if self._clk_wall is None:
            self._clk_wall, self._clk_mono = wall, m
            return 0.0
        jump = (wall - self._clk_wall) - (m - self._clk_mono)
        self._clk_wall, self._clk_mono = wall, m
        if abs(jump) < CLOCK_JUMP_SEC:
            return 0.0
        n = self.shift_unacked_events(jump, detected_at=wall)
        LOG.info("Clock jump of %.0f s detected; re-stamped %d buffered connectivity event(s)", jump, n)
        return jump

    def shift_unacked_events(self, jump, detected_at=None):
        with self._conn_lock, self._conn_file_lock():
            if not os.path.isfile(self.conn_events_file):
                return 0
            acked = self._read_conn_state()["acked_seq"]
            out = []
            n = 0
            try:
                with open(self.conn_events_file, "r", encoding="utf-8") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(ev, dict) and int(ev.get("seq", 0)) > acked and ev.get("ts_epoch") is not None:
                            old = float(ev["ts_epoch"])
                            new = old + jump
                            meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
                            meta.setdefault("orig_ts_epoch", round(old, 3))
                            meta["clock_shift_sec"] = round(float(meta.get("clock_shift_sec") or 0) + jump, 3)
                            ev["meta"] = meta
                            ev["ts_epoch"] = round(new, 3)
                            ev["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(new))
                            n += 1
                        out.append(json.dumps(ev, ensure_ascii=False) + "\n")
                if n:
                    atomic_write_text(self.conn_events_file, "".join(out))
            except (OSError, ValueError, TypeError) as e:
                LOG.warning("Could not re-stamp connectivity events: %s", e)
                return 0
            return n

    # ---- rsync (SSH) results recorded by archive-clips.sh ----
    def ingest_rsync_spool(self):
        """Durably hand off spool records; a failed/crashed handoff is safe to replay.

        The producer takes the same dedicated lock. Never lock the spool inode itself:
        atomic replacement changes that inode. Stable IDs are persisted before delivery,
        including for older spool records that did not yet have an ID.
        """
        if not os.path.isfile(self.rsync_spool_file):
            return 0
        with _FileLock(self.rsync_spool_lock_file, self.state_dir):
            with open(self.rsync_spool_file, "r", encoding="utf-8") as f:
                lines = f.readlines()
            records = []
            changed = False
            for raw in lines:
                try:
                    rec = json.loads(raw)
                    if not isinstance(rec, dict):
                        raise ValueError("expected an object")
                    if not rec.get("event_id"):
                        rec["event_id"] = "rsync-" + uuid.uuid4().hex
                        raw = json.dumps(rec, ensure_ascii=False) + "\n"
                        changed = True
                except (ValueError, TypeError):
                    rec = None
                records.append((raw, rec))
            if changed:
                atomic_write_text(self.rsync_spool_file, "".join(raw for raw, _ in records))
            remaining = []
            n = 0
            for i, (raw, rec) in enumerate(records):
                if rec is None:
                    # Retain bad input for inspection without blocking later valid events.
                    remaining.append(raw)
                    LOG.warning("Retained malformed rsync spool record")
                    continue
                try:
                    self.record_rsync_result(rec.get("result"), rec.get("rc"), rec.get("log", ""),
                                             ts_epoch=rec.get("ts_epoch"), duration=rec.get("duration_sec"),
                                             event_id=rec["event_id"])
                except (ValueError, TypeError, OverflowError):
                    remaining.append(raw)
                    LOG.warning("Retained invalid rsync spool record")
                    continue
                except OSError:
                    # Destination is not durable. Keep this and all later source records.
                    remaining.extend(r for r, _ in records[i:])
                    break
                n += 1
            if n:
                atomic_write_text(self.rsync_spool_file, "".join(remaining))
            return n

    def record_rsync_result(self, result, rc, log_text="", ts_epoch=None, duration=None, event_id=None):
        result = str(result or "").lower()
        step = {"ok": "rsync_ok", "start": "rsync_start", "fail": "rsync_fail"}.get(result, "rsync_fail")
        try:
            rc_i = int(rc)
        except (TypeError, ValueError):
            rc_i = None
        meta = {"rc": rc_i}
        if duration is not None:
            try:
                meta["duration_sec"] = int(float(duration))
            except (TypeError, ValueError):
                pass
        error = None
        if step == "rsync_fail":
            kind, reason = classify_rsync_error(rc_i, log_text)
            meta["kind"] = kind
            meta["reason"] = reason
            snippet = rsync_error_snippet(log_text)
            error = reason + (("：" + snippet) if snippet else "")
            detail = "rsync (SSH) failed"
        elif step == "rsync_ok":
            detail = "rsync (SSH) finished (exit %s)" % (rc_i if rc_i is not None else 0)
        else:
            detail = "rsync (SSH) started"
        return self.emit_connectivity_event("basic", step, detail=detail, error=error, meta=meta,
                                            failed_step="rsync" if step == "rsync_fail" else None,
                                            ts_epoch=ts_epoch, event_id=event_id)

    # ---- Sentry Mode on/off results recorded by awake_start / awake_stop ----
    def record_sentry_result(self, action, result, reason=""):
        action = "off" if str(action).lower() == "off" else "on"
        result = str(result or "ok").lower()
        if result not in ("ok", "fail", "skip"):
            result = "ok"
        step = "sentry_%s" % action if result == "ok" else "sentry_%s_%s" % (action, result)
        zh = "開啟" if action == "on" else "關閉"
        detail = {"ok": "哨兵模式%s" % zh, "fail": "哨兵模式%s失敗" % zh,
                  "skip": "未%s哨兵模式" % zh}[result]
        reason = str(reason or "").strip()[:200]
        if reason:
            detail += "：" + reason
        return self.emit_connectivity_event("basic", step, detail=detail,
                                            error=detail if result == "fail" else None,
                                            meta={"action": action, "result": result})

    # ---- Durable connectivity event outbox (offline-safe under STATE_DIR) ----
    def _conn_file_lock(self):
        return _FileLock(self.conn_lock_file, self.state_dir)

    def _read_conn_state(self):
        try:
            with open(self.conn_state_file, "r", encoding="utf-8") as f:
                st = json.load(f)
        except FileNotFoundError:
            return {"seq": 0, "acked_seq": 0}
        if not isinstance(st, dict):
            raise ValueError("invalid connectivity state")
        return {
            "seq": max(0, int(st.get("seq", 0)), int(st.get("acked_seq", 0))),
            "acked_seq": max(0, int(st.get("acked_seq", 0))),
        }

    def _write_conn_state(self, st):
        atomic_write_json(self.conn_state_file, {"seq": int(st["seq"]), "acked_seq": int(st["acked_seq"])})

    def emit_connectivity_event(
        self,
        tier,
        step,
        ssid=None,
        rssi_dbm=None,
        detail="",
        error=None,
        failed_step=None,
        meta=None,
        ts_epoch=None,
        event_id=None,
    ):
        """Durably enqueue one event, or raise so the producer can retry/fall back."""
        if event_id is not None and (not isinstance(event_id, str) or not EVENT_ID_RE.fullmatch(event_id)):
            raise ValueError("invalid connectivity event ID")
        now = float(ts_epoch) if ts_epoch is not None else time.time()
        tier_norm = "basic" if str(tier).lower() == "basic" else "advanced"
        ssid_norm = None if (ssid is None or ssid == "" or ssid == "-") else str(ssid)[:64]
        rssi_norm = self._parse_int_or_none(rssi_dbm)
        with self._conn_lock, self._conn_file_lock():
            st = self._read_conn_state()
            text, events = self._read_conn_log_locked()
            # Also recover the high-water mark from queues written by older versions
            # that appended before persisting their state.
            st["seq"] = max([st["seq"], st["acked_seq"]] + [int(e.get("seq", 0)) for e in events])
            if event_id is not None:
                existing = next((e for e in events if e.get("id") == event_id), None)
                if existing is not None:
                    return existing
            seq = st["seq"] + 1
            st["seq"] = seq
            ev = {
                "id": event_id or "%s-%d-%d" % (self._node_id, self._boot_ts, seq),
                "seq": seq,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "ts_epoch": round(now, 3),
                "tier": tier_norm,
                "step": str(step)[:48],
                "failed_step": str(failed_step)[:48] if failed_step else ("unknown" if step == "error" else None),
                "ssid": ssid_norm,
                "rssi_dbm": rssi_norm,
                "detail": str(detail or "")[:500],
                "error": str(error)[:500] if error else None,
                "meta": meta if isinstance(meta, dict) else {},
            }
            # Reserve sequence numbers first: a failed append can leave a gap, never
            # reuse a sequence. Atomic replacement cannot leave a partial JSON line.
            self._write_conn_state(st)
            if text and not text.endswith("\n"):
                text += "\n"
            atomic_write_text(self.conn_events_file, text + json.dumps(ev, ensure_ascii=False) + "\n")
            return ev

    def _read_conn_log_locked(self):
        """Read a consistent outbox snapshot. Caller holds both connectivity locks."""
        try:
            with open(self.conn_events_file, "r", encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            return "", []
        out = []
        for raw in text.splitlines():
            try:
                ev = json.loads(raw)
                if isinstance(ev, dict) and int(ev.get("seq", 0)) > 0:
                    out.append(ev)
            except (ValueError, TypeError):
                continue
        return text, out

    def read_connectivity_events(self, since_seq=0):
        with self._conn_lock, self._conn_file_lock():
            _, events = self._read_conn_log_locked()
            return [e for e in events if int(e.get("seq", 0)) > int(since_seq)]

    def _prune_acked_conn_events_locked(self, event_ids):
        """Remove only IDs in a successfully delivered batch, never a sequence range."""
        ids = set(event_ids)
        text, _ = self._read_conn_log_locked()
        keep = []
        removed = 0
        for raw in text.splitlines(keepends=True):
            try:
                ev = json.loads(raw)
                delivered = isinstance(ev, dict) and ev.get("id") in ids
            except (ValueError, TypeError):
                delivered = False
            if delivered:
                removed += 1
            else:
                keep.append(raw)
        if removed:
            atomic_write_text(self.conn_events_file, "".join(keep))
        return removed

    def _prune_acked_conn_events(self, event_ids):
        with self._conn_lock, self._conn_file_lock():
            return self._prune_acked_conn_events_locked(event_ids)

    def push_connectivity_events(self):
        """Sync unsent structured connectivity events to POST /api/v1/daemon/connectivity-logs."""
        if not self.cfg["server_url"] or not os.path.isfile(self.conn_events_file):
            return 0
        pushed = 0
        while True:
            with self._conn_lock, self._conn_file_lock():
                # The outbox, not acked_seq, is the source of pending work. A crash
                # after ACK state persistence but before pruning must replay safely.
                _, pending = self._read_conn_log_locked()
            if not pending:
                break
            batch = pending[:CONN_PUSH_BATCH]
            try:
                status, _ = self.api_request(
                    "POST",
                    "/api/v1/daemon/connectivity-logs",
                    {"events": batch},
                    timeout=10,
                )
                if status == 200:
                    new_acked = max(int(e["seq"]) for e in batch)
                    with self._conn_lock, self._conn_file_lock():
                        cur_st = self._read_conn_state()
                        if new_acked > cur_st["acked_seq"]:
                            cur_st["acked_seq"] = new_acked
                            cur_st["seq"] = max(cur_st["seq"], new_acked)
                            self._write_conn_state(cur_st)
                        self._prune_acked_conn_events_locked(e["id"] for e in batch)
                    pushed += len(batch)
                    if len(batch) < CONN_PUSH_BATCH:
                        break
                else:
                    break
            except Exception as e:
                LOG.debug("push_connectivity_events failed: %s", e)
                break
        return pushed

    # ---- Session boundary tracking (disconnect events + sleep/reboot detection) ----
    def _boot_id(self):
        try:
            with open(self.cfg.get("boot_id_file") or "/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return None

    def check_previous_session(self, now=None):
        """On startup: if the Pi rebooted while the previous session was still connected (no recorded
        disconnect), emit a basic 'pi_sleep' event stamped at the last persisted time."""
        t = float(now) if now is not None else time.time()
        prev = read_json(self.session_file, None)
        if not isinstance(prev, dict):
            return None
        cur_boot = self._boot_id()
        prev_boot = prev.get("boot_id")
        if not cur_boot or not prev_boot or cur_boot == prev_boot:
            return None                      # daemon restart within the same boot: not a sleep boundary
        st = prev.get("last_state") or {}
        if prev.get("ended"):
            return None                      # previous session already ended with a recorded disconnect
        if not (st.get("wifi_up") or st.get("nas_up")):
            return None
        last_ts = prev.get("last_ts") or t
        try:
            last_ts = float(last_ts)
        except (TypeError, ValueError):
            last_ts = t
        ssid = st.get("ssid")
        rssi = st.get("rssi_dbm")
        ev = self.emit_connectivity_event(
            "basic",
            "pi_sleep",
            ssid=ssid,
            rssi_dbm=rssi,
            detail="Pi powered off / slept while connected%s; detected after reboot" % ((" to %s" % ssid) if ssid else ""),
            meta={"reason": "pi_sleep", "last_ssid": ssid, "last_rssi_dbm": rssi,
                  "prev_wifi_up": bool(st.get("wifi_up")), "prev_ts_up": bool(st.get("ts_up")),
                  "prev_nas_up": bool(st.get("nas_up")), "detected_at": round(t, 3)},
            ts_epoch=last_ts,
        )
        try:
            prev["ended"] = True
            prev["boot_id"] = cur_boot
            atomic_write_json(self.session_file, prev)
        except OSError:
            pass
        return ev

    # ---- Boot / power-loss detection (boot_state.json: one write per daemon start + one on clean stop) ----
    def _uptime_sec(self):
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                return round(float(f.read().split()[0]), 1)
        except (OSError, ValueError, IndexError):
            return None

    def check_boot_state(self, now=None):
        """On daemon startup: compare the kernel boot_id with boot_state.json.

        boot_id changed  -> the Pi rebooted: emit a buffered basic 'pi_boot' event with
                            power_loss = previous run did not stop cleanly (no SIGTERM/SIGINT).
        same boot_id     -> daemon restarted within the same boot: emit 'daemon_start' (advanced).
        Writes boot_state.json once per daemon start (clean_shutdown False).
        """
        t = float(now) if now is not None else time.time()
        path = os.path.join(self.state_dir, "boot_state.json")
        self._boot_state_file = path
        cur = self._boot_id()
        self._cur_boot_id = cur
        prev = read_json(path, None)
        ev = None
        if isinstance(prev, dict) and cur and prev.get("boot_id") and prev.get("boot_id") != cur:
            clean = bool(prev.get("clean_shutdown"))
            self._boot_power_loss = not clean
            self._boot_prev_clean = clean
            meta = {"reason": "pi_boot", "prev_boot_id": prev.get("boot_id"), "boot_id": cur,
                    "power_loss": not clean, "prev_clean_shutdown": clean,
                    "prev_started_ts": prev.get("started_ts"), "prev_shutdown_ts": prev.get("shutdown_ts"),
                    "uptime_sec": self._uptime_sec()}
            ev = self.emit_connectivity_event(
                "basic", "pi_boot",
                detail=("Pi rebooted after %s" % ("clean shutdown" if clean else "power loss / unclean shutdown")),
                meta=meta, ts_epoch=t)
        elif isinstance(prev, dict) and cur and prev.get("boot_id") == cur:
            self._boot_power_loss = None
            ev = self.emit_connectivity_event(
                "advanced", "daemon_start", detail="Daemon restarted (same boot)",
                meta={"reason": "daemon_restart", "boot_id": cur}, ts_epoch=t)
        try:
            atomic_write_json(path, {"boot_id": cur, "started_ts": round(t, 3), "clean_shutdown": False})
        except OSError as e:
            LOG.debug("Could not write boot_state.json: %s", e)
        return ev

    def mark_clean_shutdown(self, now=None):
        """SIGTERM/SIGINT (systemd stop, reboot, shutdown): remember this stop was clean."""
        t = float(now) if now is not None else time.time()
        path = getattr(self, "_boot_state_file", None) or os.path.join(self.state_dir, "boot_state.json")
        st = read_json(path, None)
        if not isinstance(st, dict):
            st = {"boot_id": self._boot_id(), "started_ts": None}
        st["clean_shutdown"] = True
        st["shutdown_ts"] = round(t, 3)
        try:
            atomic_write_json(path, st)
            return True
        except OSError as e:
            LOG.debug("Could not write boot_state.json: %s", e)
            return False

    def persist_session_state(self, wifi_up, ts_up, nas_up, ssid, rssi, ended, now=None):
        """Write the tiny session file on state change, and at most once per 60 s otherwise."""
        t = float(now) if now is not None else time.time()
        state = {"wifi_up": bool(wifi_up), "ts_up": bool(ts_up), "nas_up": bool(nas_up),
                 "ssid": ssid, "rssi_dbm": rssi}
        key = (state["wifi_up"], state["ts_up"], state["nas_up"], ssid, bool(ended))
        if key == self._session_last_key and (t - self._session_last_write) < 60.0:
            return False
        try:
            atomic_write_json(self.session_file, {"boot_id": self._boot_id(), "last_ts": round(t, 3),
                                                  "last_state": state, "ended": bool(ended)})
        except OSError as e:
            LOG.debug("Could not persist session state: %s", e)
            return False
        self._session_last_key = key
        self._session_last_write = t
        return True

    def evaluate_connectivity(self, wifi_sample, ts_sample, nas_up, nas_error=None, scan_result=None, now=None):
        """Evaluate the 4 connectivity milestones + errors and emit Basic/Advanced events without steady-state spam."""
        t = float(now) if now is not None else time.time()
        tr = self._conn_tracker
        emitted = []

        ssid = None if (not wifi_sample or wifi_sample.get("ssid") in (None, "", "-")) else str(wifi_sample["ssid"])
        rssi = self._parse_int_or_none(wifi_sample.get("signal_dbm") if wifi_sample else None)
        freq = wifi_sample.get("freq") if wifi_sample else None
        rate = wifi_sample.get("rate") if wifi_sample else None
        wifi_connected = ssid is not None
        prev_wifi_ssid = tr["wifi_ssid"]
        prev_wifi_rssi = tr["wifi_rssi"]
        prev_ts_online = tr["ts_online"]
        prev_nas_up = tr["nas_up"]

        # Step 1: SSID scan
        if scan_result is not None:
            nets = scan_result.get("networks") or []
            if scan_result.get("ok") and nets:
                top = nets[0]
                sig_key = "%s:%s" % (top.get("ssid"), top.get("rssi_dbm"))
                should_basic = (not tr["initialized"]) or (not wifi_connected and (sig_key != tr["last_scan_sig"] or (t - tr["last_scan_ts"]) >= 120.0))
                if should_basic:
                    emitted.append(self.emit_connectivity_event(
                        "basic",
                        "ssid_scan",
                        ssid=top.get("ssid"),
                        rssi_dbm=top.get("rssi_dbm"),
                        detail="Scanned %d SSID(s); strongest %s (%s dBm)" % (
                            len(nets), top.get("ssid"), top.get("rssi_dbm") if top.get("rssi_dbm") is not None else "?"
                        ),
                        meta={"candidates": nets[:8]},
                        ts_epoch=t,
                    ))
                    tr["last_scan_sig"] = sig_key
                    tr["last_scan_ts"] = t
                elif sig_key != tr["last_scan_sig"]:
                    emitted.append(self.emit_connectivity_event(
                        "advanced",
                        "ssid_scan_detail",
                        ssid=top.get("ssid"),
                        rssi_dbm=top.get("rssi_dbm"),
                        detail="Background scan: %d SSID(s)" % len(nets),
                        meta={"candidates": nets[:8]},
                        ts_epoch=t,
                    ))
                    tr["last_scan_sig"] = sig_key
                    tr["last_scan_ts"] = t
            elif (not scan_result.get("ok")) or (not wifi_connected and not nets):
                scan_err = scan_result.get("error") or "No Wi-Fi SSIDs found in scan"
                err_key = "ssid_scan:%s" % scan_err
                if tr["last_error_key"] != err_key:
                    emitted.append(self.emit_connectivity_event(
                        "basic",
                        "error",
                        failed_step="ssid_scan",
                        error=scan_err,
                        detail="SSID scan failed",
                        ts_epoch=t,
                    ))
                    tr["last_error_key"] = err_key

        # Step 2: SSID connected / disconnected
        prev_ssid = tr["wifi_ssid"]
        prev_rssi = tr["wifi_rssi"]
        if wifi_connected:
            if prev_ssid != ssid:
                emitted.append(self.emit_connectivity_event(
                    "basic",
                    "ssid_connected",
                    ssid=ssid,
                    rssi_dbm=rssi,
                    detail="Connected to %s (%s dBm)" % (ssid, rssi if rssi is not None else "?"),
                    meta={"freq": None if freq == "-" else freq, "rate": None if rate == "-" else rate},
                    ts_epoch=t,
                ))
                tr["last_rssi_log_ts"] = t
                if tr["last_error_key"].startswith(("ssid_scan:", "ssid_connected:")):
                    tr["last_error_key"] = ""
            else:
                rssi_changed = (rssi is not None and prev_rssi is not None and abs(rssi - prev_rssi) >= CONN_RSSI_DELTA_DBM)
                beat_due = (t - tr["last_rssi_log_ts"]) >= self.cfg["wifi_beat_interval"]
                if rssi_changed or beat_due:
                    emitted.append(self.emit_connectivity_event(
                        "advanced",
                        "wifi_rssi_update",
                        ssid=ssid,
                        rssi_dbm=rssi,
                        detail="Wi-Fi signal %s dBm (freq=%s, rate=%s)" % (
                            rssi if rssi is not None else "?", freq, rate
                        ),
                        meta={"freq": None if freq == "-" else freq, "rate": None if rate == "-" else rate},
                        ts_epoch=t,
                    ))
                    tr["last_rssi_log_ts"] = t
        else:
            if prev_ssid is not None:
                err_msg = "Wi-Fi disconnected (was %s)" % prev_ssid
                err_key = "ssid_connected:%s" % prev_ssid
                emitted.append(self.emit_connectivity_event(
                    "basic",
                    "error",
                    failed_step="ssid_connected",
                    ssid=prev_ssid,
                    rssi_dbm=prev_rssi,
                    error=err_msg,
                    detail=err_msg,
                    ts_epoch=t,
                ))
                tr["last_error_key"] = err_key
        tr["wifi_ssid"] = ssid
        tr["wifi_rssi"] = rssi

        # Step 3: Tailscale connected / error
        ts_avail = bool(ts_sample and ts_sample.get("available"))
        ts_online = bool(ts_sample.get("online")) if ts_avail else None
        ts_state = ts_sample.get("state") if ts_avail else None
        ts_derp = ts_sample.get("derp") if ts_avail else None
        if ts_avail:
            if ts_online:
                if tr["ts_online"] is not True:
                    emitted.append(self.emit_connectivity_event(
                        "basic",
                        "tailscale_connected",
                        ssid=ssid,
                        rssi_dbm=rssi,
                        detail="Tailscale connected (%s, state=%s, DERP=%s)" % (
                            ts_sample.get("hostname") or self._node_id, ts_state, ts_derp or "direct"
                        ),
                        meta={
                            "backend_state": ts_state,
                            "hostname": ts_sample.get("hostname"),
                            "derp": ts_derp,
                            "control_online": ts_sample.get("control_online"),
                        },
                        ts_epoch=t,
                    ))
                    if tr["last_error_key"].startswith("tailscale_connected:"):
                        tr["last_error_key"] = ""
                elif ts_sample.get("control_online") is False and tr.get("ts_control_online") is not False:
                    pp = ts_sample.get("peer_ping") or {}
                    emitted.append(self.emit_connectivity_event(
                        "advanced",
                        "tailscale_detail",
                        ssid=ssid,
                        rssi_dbm=rssi,
                        detail="Tailscale control plane reports offline, but peer ping to %s succeeded; Tailscale data path is up" % (pp.get("peer") or "peer"),
                        meta={"backend_state": ts_state, "control_online": False, "peer_ping": pp},
                        ts_epoch=t,
                    ))
                elif ts_derp != tr["ts_derp"] or ts_state != tr["ts_state"]:
                    emitted.append(self.emit_connectivity_event(
                        "advanced",
                        "tailscale_detail",
                        ssid=ssid,
                        rssi_dbm=rssi,
                        detail="Tailscale transition (state=%s, DERP=%s)" % (ts_state, ts_derp or "direct"),
                        meta={"backend_state": ts_state, "derp": ts_derp},
                        ts_epoch=t,
                    ))
            else:
                ts_err = ts_sample.get("error") or ("Tailscale offline (state=%s)" % (ts_state or "Unknown"))
                err_key = "tailscale_connected:%s" % ts_err
                if (tr["ts_online"] is True or wifi_connected) and tr["last_error_key"] != err_key:
                    emitted.append(self.emit_connectivity_event(
                        "basic",
                        "error",
                        failed_step="tailscale_connected",
                        ssid=ssid,
                        rssi_dbm=rssi,
                        error=ts_err,
                        detail="Tailscale not connected",
                        meta={"backend_state": ts_state, "control_online": ts_sample.get("control_online"), "peer_ping": ts_sample.get("peer_ping")},
                        ts_epoch=t,
                    ))
                    tr["last_error_key"] = err_key
            tr["ts_online"] = ts_online
            tr["ts_control_online"] = ts_sample.get("control_online")
            tr["ts_state"] = ts_state
            tr["ts_derp"] = ts_derp

        # Tailscale path to the server: direct vs DERP relay (advanced event on first observation / change)
        ts_path = ts_sample.get("path") if ts_avail else None
        if ts_online and ts_path in ("direct", "relay"):
            ts_path_derp = ts_sample.get("path_derp")
            if tr.get("ts_path") != ts_path or tr.get("ts_path_derp") != ts_path_derp:
                label = "直連" if ts_path == "direct" else ("中繼（DERP %s）" % ts_path_derp if ts_path_derp and ts_path_derp != "peer-relay" else "中繼（DERP）")
                emitted.append(self.emit_connectivity_event(
                    "advanced",
                    "tailscale_path",
                    ssid=ssid,
                    rssi_dbm=rssi,
                    detail="Tailscale 路徑：%s" % label,
                    meta={"path": ts_path, "derp": ts_path_derp},
                    ts_epoch=t,
                ))
                tr["ts_path"] = ts_path
                tr["ts_path_derp"] = ts_path_derp

        # Step 4: NAS server connected / error
        ts_ready_for_nas = (ts_online is True) if ts_avail else wifi_connected
        if nas_up and ts_ready_for_nas:
            if tr["nas_up"] is not True:
                lat = self._last_heartbeat_latency_ms
                emitted.append(self.emit_connectivity_event(
                    "basic",
                    "nas_connected",
                    ssid=ssid,
                    rssi_dbm=rssi,
                    detail="NAS server connected%s" % ((" (%d ms)" % lat) if lat is not None else ""),
                    meta={"latency_ms": lat},
                    ts_epoch=t,
                ))
                if tr["last_error_key"].startswith("nas_connected:"):
                    tr["last_error_key"] = ""
        else:
            if self.cfg["server_url"] and ts_ready_for_nas:
                n_err = nas_error or self._last_heartbeat_error or "NAS server unreachable"
                err_key = "nas_connected:%s" % n_err[:80]
                if tr["nas_up"] is True or tr["last_error_key"] != err_key:
                    emitted.append(self.emit_connectivity_event(
                        "basic",
                        "error",
                        failed_step="nas_connected",
                        ssid=ssid,
                        rssi_dbm=rssi,
                        error=n_err,
                        detail="NAS server heartbeat failed",
                        ts_epoch=t,
                    ))
                    tr["last_error_key"] = err_key
                    tr["last_nas_retry_ts"] = t
                elif (t - tr["last_nas_retry_ts"]) >= 60.0:
                    emitted.append(self.emit_connectivity_event(
                        "advanced",
                        "nas_retry",
                        ssid=ssid,
                        rssi_dbm=rssi,
                        error=n_err,
                        detail="NAS server still unreachable (retrying)",
                        ts_epoch=t,
                    ))
                    tr["last_nas_retry_ts"] = t
        # While Tailscale is not confirmed up, Step 4 is not evaluated; keep the previous
        # NAS state so the NAS connect/disconnect is recorded once Tailscale is back.
        if ts_ready_for_nas or not nas_up:
            tr["nas_up"] = bool(nas_up)
        tr["initialized"] = True
        # Explicit disconnect events (in addition to the legacy basic 'error' events above)
        prev_connected = bool(prev_wifi_ssid is not None)
        if (not wifi_connected) and prev_connected:
            emitted.append(self.emit_connectivity_event(
                "basic", "wifi_disconnected", ssid=prev_wifi_ssid, rssi_dbm=prev_wifi_rssi,
                detail="Wi-Fi disconnected (was %s, last %s dBm)" % (prev_wifi_ssid, prev_wifi_rssi if prev_wifi_rssi is not None else "?"),
                meta={"reason": "wifi_disconnected", "last_ssid": prev_wifi_ssid, "last_rssi_dbm": prev_wifi_rssi},
                ts_epoch=t))
            tr["disc_wifi"] = True
        elif wifi_connected and prev_ts_online is True and ts_avail and not ts_online:
            reason = (ts_sample.get("error") if ts_sample else None) or ("Tailscale offline (state=%s)" % (ts_state or "Unknown"))
            emitted.append(self.emit_connectivity_event(
                "basic", "tailscale_disconnected", ssid=ssid, rssi_dbm=rssi,
                detail="Tailscale disconnected while Wi-Fi still connected: %s" % reason,
                error=reason,
                meta={"reason": "tailscale_disconnected", "backend_state": ts_state,
                      "peer_ping": (ts_sample or {}).get("peer_ping")},
                ts_epoch=t))
            tr["disc_ts"] = True
        elif wifi_connected and ts_ready_for_nas and prev_nas_up is True and not nas_up and self.cfg["server_url"]:
            reason = nas_error or self._last_heartbeat_error or "NAS server unreachable"
            emitted.append(self.emit_connectivity_event(
                "basic", "nas_disconnected", ssid=ssid, rssi_dbm=rssi,
                detail="NAS disconnected while Wi-Fi and Tailscale still connected: %s" % reason,
                error=reason, meta={"reason": "nas_disconnected"}, ts_epoch=t))
            tr["disc_nas"] = True
        if wifi_connected and (prev_wifi_ssid != ssid or prev_wifi_ssid is None):
            tr["disc_wifi"] = False
        if ts_online:
            tr["disc_ts"] = False
        if nas_up:
            tr["disc_nas"] = False
        ended = bool(tr.get("disc_wifi") or not wifi_connected)
        self.persist_session_state(wifi_connected, bool(ts_online) if ts_avail else False, bool(nas_up),
                                   ssid if wifi_connected else (prev_wifi_ssid or tr.get("last_ssid")),
                                   rssi if wifi_connected else prev_wifi_rssi, ended, now=t)
        if wifi_connected:
            tr["last_ssid"] = ssid
        return emitted

    def send_heartbeat(self, sample, ts_sample=None):
        sig_val = self._parse_int_or_none(sample.get("signal_dbm") if sample else None)
        body = {
            "daemon_version": DAEMON_VERSION,
            "current_ssid": None if sample["ssid"] == "-" else sample["ssid"],
            "signal_dbm": sig_val,
            "freq": None if sample["freq"] == "-" else sample["freq"],
            "rate": None if sample["rate"] == "-" else sample["rate"],
            "upload_state": "uploading" if self.is_upload_active() else "idle",
            "synced_pause_state": self.get_pause_state().get("paused", False),
        }
        boot_id = getattr(self, "_cur_boot_id", None) or self._boot_id()
        if boot_id:
            body["boot_id"] = boot_id
        if getattr(self, "_boot_power_loss", None) is not None:
            body["boot_power_loss"] = bool(self._boot_power_loss)
        s_on, s_pct = self.read_sentry_conf()
        if s_on is not None and s_pct is not None:
            body["synced_sentry_on_transfer"] = s_on
            body["synced_sentry_min_battery_pct"] = s_pct
        body.update(self.battery_report())
        try:
            cur_ssid = body.get("current_ssid")
            if cur_ssid:
                self.wifi_aps.note_connected(cur_ssid)
            body.update(self.wifi_aps.report())
        except Exception as e:
            LOG.debug("wifi ap report failed: %s", type(e).__name__)
        if RU is not None:
            try:
                qs = RU.queue_summary()
                body["recent_queue"] = dict(active=qs["active"], pending_files=qs["pending_files"],
                                           pending_bytes=qs["pending_bytes"],
                                           items=[dict((k, it.get(k)) for k in (
                                               "id", "status", "done", "pending", "expired", "total",
                                               "bytes_done", "bytes_pending", "finished_at"))
                                                  for it in qs["items"][:30]])
            except Exception as e:
                LOG.debug("recent queue heartbeat failed: %s", e)
        if ts_sample and ts_sample.get("available"):
            body["tailscale_online"] = ts_sample.get("online")
            body["tailscale_state"] = ts_sample.get("state")
            body["tailscale_ip"] = ts_sample.get("ip")
            body["tailscale_hostname"] = ts_sample.get("hostname")
            body["tailscale_derp"] = ts_sample.get("derp")
            if ts_sample.get("path") in ("direct", "relay"):
                body["tailscale_path"] = ts_sample.get("path")
                body["tailscale_path_derp"] = ts_sample.get("path_derp") or ""
        t0 = time.monotonic()
        try:
            status, _ = self.api_request("POST", "/api/v1/daemon/heartbeat", body, timeout=8)
            self._last_heartbeat_latency_ms = int(round((time.monotonic() - t0) * 1000))
            if status == 200:
                self._last_heartbeat_error = None
                return True
            self._last_heartbeat_error = "HTTP %d" % status
            return False
        except Exception as e:
            self._last_heartbeat_latency_ms = int(round((time.monotonic() - t0) * 1000))
            self._last_heartbeat_error = str(e)
            raise

    # ---- Worker loops ----
    def poll_loop(self):
        backoff = 2.0
        while not self._stop_event.is_set():
            if not self.cfg["server_url"]:
                self._stop_event.wait(5.0)
                continue
            qs = "timeout=%d" % int(self.cfg["poll_timeout"])
            if self._poll_version is not None:
                qs += "&since=%d" % self._poll_version
            try:
                status, payload = self.api_request(
                    "GET",
                    "/api/v1/daemon/poll?" + qs,
                    timeout=self.cfg["poll_timeout"] + 10.0,
                )
                if status == 200 and isinstance(payload, dict):
                    backoff = 2.0
                    self.sync_from_poll_payload(payload)
                    for cmd in payload.get("commands") or []:
                        st, res = self.execute_command(cmd)
                        self.ack_command(cmd["id"], st, res)
                    # If idle and pending deletes exist, flush them safely
                    if not self.is_upload_active() and self.read_pending_deletes():
                        self.flush_pending_deletes()
            except Exception as e:
                LOG.warning("Poll error (retry in %.0fs): %s", backoff, e)
                self._stop_event.wait(backoff)
                backoff = min(30.0, backoff * 2.0)

    def telemetry_loop(self):
        interval = max(1.0, self.cfg["heartbeat_interval"])
        while not self._stop_event.is_set():
            sample = self.sample_wifi()
            wifi_disconnected = (sample.get("ssid") in (None, "", "-"))
            scan_res = None
            if (not self._conn_tracker["initialized"]) or wifi_disconnected:
                scan_res = self.scan_wifi(active=wifi_disconnected)
            self.check_clock_jump()
            ts_sample = self.sample_tailscale()
            try:
                self.probe_tailscale_path(ts_sample)
            except Exception as e:
                LOG.debug("probe_tailscale_path failed: %s", e)
            if isinstance(ts_sample, dict) and self._ts_path:
                ts_sample["path"] = self._ts_path.get("path")
                ts_sample["path_derp"] = self._ts_path.get("derp")
            try:
                self.ingest_rsync_spool()
            except Exception as e:
                LOG.debug("ingest_rsync_spool failed: %s", e)
            nas_up = False
            nas_err = None
            if self.cfg["server_url"]:
                try:
                    nas_up = self.send_heartbeat(sample, ts_sample=ts_sample)
                    if not nas_up:
                        nas_err = self._last_heartbeat_error
                except Exception as e:
                    nas_err = str(e)
                    LOG.debug("Heartbeat failed: %s", e)
            self.evaluate_connectivity(sample, ts_sample, nas_up, nas_error=nas_err, scan_result=scan_res)
            self.record_wifi_sample(sample, nas_up)
            self.recent_maybe_trigger()
            try:
                self.recent_auto_tick(bool(nas_up))
            except Exception as e:
                LOG.debug("recent auto tick failed: %s", e)
            if nas_up:
                self.push_wifi_log()
                self.push_connectivity_events()
            self._stop_event.wait(interval)

    def run_forever(self):
        def _handle_sig(signum, _frame):
            LOG.info("Received signal %d; shutting down", signum)
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

        try:
            self.check_previous_session()
        except Exception as e:
            LOG.warning("check_previous_session failed: %s", e)

        try:
            self.check_boot_state()
        except Exception as e:
            LOG.warning("check_boot_state failed: %s", e)

        t_poll = threading.Thread(target=self.poll_loop, name="poll-loop", daemon=True)
        t_tel = threading.Thread(target=self.telemetry_loop, name="telemetry-loop", daemon=True)
        t_poll.start()
        t_tel.start()
        LOG.info("TeslaUSB Pi Daemon v%s started (server=%s)", DAEMON_VERSION, self.cfg["server_url"] or "<unset>")
        while not self._stop_event.is_set():
            self._stop_event.wait(1.0)
        t_poll.join(timeout=3.0)
        t_tel.join(timeout=3.0)
        try:
            self.mark_clean_shutdown()
        except Exception as e:
            LOG.warning("mark_clean_shutdown failed: %s", e)


def run_with_upload_lock(ctrl, argv):
    """Hold RUN_DIR/uploading.lock exclusively while running child command."""
    os.makedirs(ctrl.run_dir, exist_ok=True)
    fd = os.open(ctrl.upload_lock_file, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        proc = subprocess.run(argv)
        return proc.returncode
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def main(argv=None):
    logging.basicConfig(
        level=os.environ.get("DAEMON_LOG_LEVEL", "INFO"),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "--with-upload-lock":
        cmd = raw_argv[1:]
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            return 2
        cfg = load_config()
        ctrl = DaemonController(cfg)
        return run_with_upload_lock(ctrl, cmd)
    parser = argparse.ArgumentParser(description="TeslaUSB Pi Daemon & Hook CLI")
    parser.add_argument("--check-pause", action="store_true", help="Sync with server (3s) and exit 1 if paused, 0 if not")
    parser.add_argument("--flush-deletes", action="store_true", help="Run USB-safe pending deletes if idle")
    parser.add_argument("--record-rsync", choices=["start", "ok", "fail"],
                        help="Record an rsync (SSH) result from archive-clips.sh into the connectivity log")
    parser.add_argument("--rsync-rc", default=None, help="rsync exit code for --record-rsync")
    parser.add_argument("--rsync-log", default=None, help="rsync output/stderr file for --record-rsync")
    parser.add_argument("--rsync-duration", default=None, help="rsync duration in seconds for --record-rsync")
    parser.add_argument("--record-sentry", choices=["on", "off"], help="Record a Sentry Mode on/off result into the connectivity log")
    parser.add_argument("--sentry-result", choices=["ok", "fail", "skip"], default="ok", help="Result for --record-sentry")
    parser.add_argument("--sentry-reason", default="", help="Short reason for --record-sentry")
    parser.add_argument("--push-wifi", action="store_true", help="Push unsent wifi.log lines to server")
    parser.add_argument("--post-lifecycle", choices=["connect", "disconnect"], help="Post lifecycle event to server")
    parser.add_argument("--post-plan", metavar="JSON_FILE", help="Post plan manifest JSON file to server")
    parser.add_argument("--post-push-message", nargs=3, metavar=("TYPE", "TITLE", "MESSAGE"), help="Post push-message hook")
    parser.add_argument("--with-upload-lock", nargs=argparse.REMAINDER, help="Run command while holding uploading.lock")
    args = parser.parse_args(argv)

    cfg = load_config()
    ctrl = DaemonController(cfg)

    if args.check_pause:
        ctrl.quick_sync(timeout=3.0)
        paused = ctrl.get_pause_state().get("paused", False)
        return 1 if paused else 0

    if args.record_sentry:
        try:
            ctrl.record_sentry_result(args.record_sentry, args.sentry_result, args.sentry_reason)
        except Exception as e:
            LOG.warning("record-sentry failed: %s", e)
            return 1
        return 0

    if args.record_rsync:
        text = ""
        if args.rsync_log:
            try:
                with open(args.rsync_log, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()[-8000:]
            except OSError:
                text = ""
        try:
            ctrl.record_rsync_result(args.record_rsync, args.rsync_rc, text, duration=args.rsync_duration)
        except Exception as e:
            LOG.warning("record-rsync failed: %s", e)
            return 1
        return 0

    if args.flush_deletes:
        res = ctrl.flush_pending_deletes()
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.push_wifi:
        n = ctrl.push_wifi_log()
        print(json.dumps({"pushed": n}))
        return 0

    if args.post_lifecycle:
        try:
            ctrl.api_request("POST", "/api/v1/hooks/lifecycle", {"event": args.post_lifecycle}, timeout=5)
        except Exception as e:
            LOG.warning("post-lifecycle %s failed: %s", args.post_lifecycle, e)
        return 0

    if args.post_plan:
        try:
            with open(args.post_plan, "r", encoding="utf-8") as f:
                body = json.load(f)
            if isinstance(body, dict):
                body["event"] = "plan"
                ctrl.api_request("POST", "/api/v1/hooks/lifecycle", body, timeout=10)
        except Exception as e:
            LOG.warning("post-plan failed: %s", e)
        return 0

    if args.post_push_message:
        ev_type, title, msg = args.post_push_message
        try:
            ctrl.api_request(
                "POST",
                "/api/v1/hooks/push-message",
                {"type": ev_type, "title": title, "message": msg},
                timeout=5,
            )
        except Exception as e:
            LOG.warning("post-push-message failed: %s", e)
        return 0

    if args.with_upload_lock:
        cmd = args.with_upload_lock
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            return 2
        return run_with_upload_lock(ctrl, cmd)

    ctrl.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
