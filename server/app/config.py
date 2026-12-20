"""Centralized environment-driven configuration for TeslaUSB server."""
import os


def env_path(name, legacy_name, default):
    val = os.environ.get(name)
    if val:
        return val
    if legacy_name:
        val = os.environ.get(legacy_name)
        if val:
            return val
    return default


def state_dir():
    return env_path("STATE_DIR", "TESLAUSB_MON", "/data/state")


def teslacam_dir():
    return env_path("TESLACAM_DIR", "TESLAUSB_CAM_ROOT", "/data/teslacam")


def partial_dir():
    return env_path("PARTIAL_DIR", "TESLAUSB_PARTIAL", "/data/partial")


def chime_dir():
    return env_path("CHIME_DIR", "TESLAUSB_CHIME_DIR", "/data/chimes")


def chime_state_dir():
    return os.environ.get("CHIME_STATE_DIR") or os.environ.get("TESLAUSB_CHIME_STATE") or os.path.join(state_dir(), "chime")


def trash_dir():
    return os.environ.get("TRASH_DIR") or os.environ.get("TESLAUSB_TRASH_DIR") or os.path.join(state_dir(), "trash")


def api_token():
    return os.environ.get("API_TOKEN", "").strip()


def daemon_token():
    tok = os.environ.get("DAEMON_TOKEN", "").strip()
    return tok if tok else api_token()


def web_port():
    return int(os.environ.get("WEB_PORT") or os.environ.get("TESLAUSB_WEB_PORT") or "8897")


def web_bind():
    return os.environ.get("WEB_BIND") or os.environ.get("TESLAUSB_WEB_BIND") or "0.0.0.0"


def pi_ip():
    return os.environ.get("PI_TAILSCALE_IP", "").strip()
