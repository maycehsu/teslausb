"""Wi-Fi AP (access point) settings shared validation + sanitizing helpers (Server side).

Passwords are write-only: they may be stored temporarily in the pending desired list
until the Pi confirms it applied the change, and are never included in any state
returned to the UI / API.
"""
import re

MAX_WIFI_APS = 4
WIFI_SECURITY = ("wpa", "open")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


class WifiApError(ValueError):
    pass


def lock_message(ssid):
    return "前一個連線的 AP（%s）已鎖定保護，不可修改或刪除，避免改錯無法再連線" % ssid


def validate_ssid(ssid):
    if not isinstance(ssid, str):
        raise WifiApError("SSID 必須是文字")
    if ssid == "" or ssid.strip() == "":
        raise WifiApError("SSID 不可空白")
    if _CTRL_RE.search(ssid):
        raise WifiApError("SSID 不可包含控制字元或換行")
    if len(ssid.encode("utf-8")) > 32:
        raise WifiApError("SSID 長度不可超過 32 bytes")
    return ssid


def validate_security(sec):
    if sec not in WIFI_SECURITY:
        raise WifiApError("加密方式必須是 wpa 或 open")
    return sec


def validate_password(pw, required):
    if pw is None or pw == "":
        if required:
            raise WifiApError("WPA/WPA2 加密的 AP 必須輸入密碼")
        return None
    if not isinstance(pw, str):
        raise WifiApError("密碼格式錯誤")
    if _CTRL_RE.search(pw):
        raise WifiApError("密碼不可包含控制字元或換行")
    if re.fullmatch(r"[0-9A-Fa-f]{64}", pw):
        return pw
    if not 8 <= len(pw) <= 63:
        raise WifiApError("WPA 密碼長度需為 8–63 個字元（或 64 位十六進位）")
    return pw


def validate_priority(p):
    if p is None:
        return None
    if isinstance(p, bool) or not isinstance(p, int):
        if isinstance(p, float) and p.is_integer():
            p = int(p)
        else:
            raise WifiApError("優先順序必須是整數")
    if not -999 <= p <= 999:
        raise WifiApError("優先順序需介於 -999 到 999")
    return p


def sanitize_reported_aps(aps):
    """Keep only ssid / security / has_password / priority from a Pi report."""
    out = []
    if not isinstance(aps, list):
        return out
    for a in aps[:16]:
        if not isinstance(a, dict):
            continue
        ssid = a.get("ssid")
        if not isinstance(ssid, str) or not ssid or _CTRL_RE.search(ssid) or len(ssid.encode("utf-8")) > 32:
            continue
        sec = a.get("security") if a.get("security") in WIFI_SECURITY else "wpa"
        pr = a.get("priority")
        if isinstance(pr, bool) or not isinstance(pr, int):
            pr = 0
        out.append(dict(ssid=ssid, security=sec, has_password=bool(a.get("has_password")), priority=pr))
    return out


def public_ap(a):
    """Sanitized view of a desired/reported AP entry (never includes a password)."""
    return dict(ssid=a["ssid"], security=a.get("security", "wpa"),
                has_password=bool(a.get("has_password")) if "has_password" in a else bool(a.get("password")) or (a.get("security") == "wpa" and bool(a.get("keep_password"))),
                priority=int(a.get("priority") or 0))


def redact_error(msg):
    if not isinstance(msg, str):
        return None
    msg = re.sub(r"(psk|password|passwd)\s*[=:]\s*\S+", r"\1=<redacted>", msg, flags=re.I)
    msg = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "<ip>", msg)
    return msg[:200]
