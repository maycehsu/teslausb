"""Simplified Wi-Fi history for /diagnostics.

Only three kinds of rows, newest first:
  connected  連上區間            a period connected to one SSID (heartbeats collapsed)
  scan_fail  掃到但連不上        a configured SSID was seen in a scan but the Pi did not connect
  scanned    掃到設定 SSID       a configured SSID was seen while not connected (no failure implied)
Scans that saw no configured SSID are dropped.
"""
import os
import time

GAP_S = 15 * 60          # no sample for longer than this ends a connected interval (Pi off / asleep)
CONNECT_WAIT_S = 180     # a configured SSID seen this long before connecting belongs to that connection
FAIL_AFTER_S = 90        # still not connected this long after seeing a configured SSID => 掃到但連不上
CLUSTER_S = 10 * 60      # repeated sightings of the same SSID within this window collapse into one row


def configured_ssids(wifi_rows, events):
    env = os.environ.get("CONFIGURED_SSIDS", "")
    names = {s.strip() for s in env.split(",") if s.strip()}
    if names:
        return names
    for r in wifi_rows or []:
        if r.get("ssid") and r["ssid"] != "-":
            names.add(r["ssid"])
    for e in events or []:
        if e.get("step") == "ssid_connected" and e.get("ssid"):
            names.add(e["ssid"])
    return names


def _connected_intervals(wifi_rows, events, now):
    ivs = []
    cur = None
    prev_t = None
    # File order is the order the Pi wrote the rows. Timestamps can jump backwards when the Pi clock
    # is corrected after boot, so only sort rows that are clearly out of order by more than a clock step.
    rows = list(wifi_rows or [])
    if all("seq" in r for r in rows):
        rows.sort(key=lambda r: r["seq"])       # order written by the Pi, immune to clock corrections
    for r in rows:
        conn = r.get("ssid") not in (None, "", "-")
        if cur is not None and prev_t is not None and r["t"] - prev_t > GAP_S:
            cur["end"] = prev_t
            ivs.append(cur)
            cur = None
        if not conn:
            if cur is not None:
                cur["end"] = r["t"]
                ivs.append(cur)
                cur = None
        else:
            if cur is not None and cur["ssid"] != r["ssid"]:
                cur["end"] = r["t"]
                ivs.append(cur)
                cur = None
            if cur is None:
                cur = {"ssid": r["ssid"], "start": r["t"], "end": r["t"], "sigs": [], "open": False}
            cur["end"] = r["t"]
            if r.get("sig") is not None:
                cur["sigs"].append(r["sig"])
        prev_t = r["t"]
    if cur is not None:
        cur["open"] = True
        ivs.append(cur)

    # connectivity events: ssid_connected that the Wi-Fi log does not cover (e.g. log not pushed yet)
    evs = sorted([e for e in events or [] if e.get("ts_epoch") is not None], key=lambda e: float(e["ts_epoch"]))
    open_ev = None
    extra = []
    for e in evs:
        t = float(e["ts_epoch"])
        step = e.get("step")
        disc = step in ("wifi_disconnected", "pi_sleep", "power_off") or (
            step == "error" and e.get("failed_step") == "ssid_connected")
        if step == "ssid_connected" and e.get("ssid"):
            if open_ev is not None and open_ev["ssid"] != e["ssid"]:
                open_ev["end"] = t
                extra.append(open_ev)
                open_ev = None
            if open_ev is None:
                open_ev = {"ssid": e["ssid"], "start": t, "end": t, "sigs": [], "open": True}
            if e.get("rssi_dbm") is not None:
                open_ev["sigs"].append(int(e["rssi_dbm"]))
        elif open_ev is not None:
            if disc:
                open_ev["end"] = t
                open_ev["open"] = False
                extra.append(open_ev)
                open_ev = None
            else:
                if t - open_ev["end"] > GAP_S:
                    open_ev["open"] = False
                    extra.append(open_ev)
                    open_ev = None
                else:
                    open_ev["end"] = max(open_ev["end"], t)
                    if e.get("rssi_dbm") is not None and step in ("wifi_rssi_update", "nas_connected", "tailscale_connected"):
                        open_ev["sigs"].append(int(e["rssi_dbm"]))
    if open_ev is not None:
        extra.append(open_ev)
    for x in extra:
        covered = any(iv["ssid"] == x["ssid"] and iv["start"] - 120 <= x["start"] <= iv["end"] + 120 for iv in ivs)
        if not covered:
            ivs.append(x)
    ivs.sort(key=lambda i: i["start"])
    return ivs


def _sightings(events, configured):
    out = []
    for e in events or []:
        if e.get("step") not in ("ssid_scan", "ssid_scan_detail"):
            continue
        t = float(e.get("ts_epoch") or 0)
        cands = (e.get("meta") or {}).get("candidates") or []
        seen = {}
        for c in cands:
            s = c.get("ssid")
            if s in configured:
                try:
                    r = int(c.get("rssi_dbm")) if c.get("rssi_dbm") is not None else None
                except (TypeError, ValueError):
                    r = None
                if s not in seen or (r is not None and (seen[s] is None or r > seen[s])):
                    seen[s] = r
        if not cands and e.get("ssid") in configured:
            seen[e["ssid"]] = e.get("rssi_dbm")
        for s, r in seen.items():
            out.append({"t": t, "ssid": s, "rssi": r})
    out.sort(key=lambda x: x["t"])
    return out


def _in_interval(ivs, t, ssid=None, slack=30):
    for iv in ivs:
        if (ssid is None or iv["ssid"] == ssid) and iv["start"] - slack <= t <= iv["end"] + slack:
            return iv
    return None


def build_wifi_entries(wifi_rows, events, now=None, daemon_connected=None):
    now = float(now if now is not None else time.time())
    configured = configured_ssids(wifi_rows, events)
    ivs = _connected_intervals(wifi_rows, events, now)
    entries = []
    for iv in ivs:
        sg = iv["sigs"]
        ongoing = bool(iv.get("open")) and (daemon_connected is not False) and now - iv["end"] <= GAP_S
        entries.append({
            "kind": "connected", "label": "連上區間", "ssid": iv["ssid"],
            "start_ts": iv["start"], "end_ts": None if ongoing else iv["end"], "last_ts": iv["end"],
            "duration_sec": int(round((now if ongoing else iv["end"]) - iv["start"])), "ongoing": ongoing,
            "rssi_min": min(sg) if sg else None, "rssi_max": max(sg) if sg else None,
            "rssi_avg": round(sum(sg) / len(sg)) if sg else None, "samples": len(sg),
        })
    clusters = []
    for s in _sightings(events, configured):
        if _in_interval(ivs, s["t"], s["ssid"]):
            continue
        connects_soon = any(iv["ssid"] == s["ssid"] and s["t"] <= iv["start"] <= s["t"] + CONNECT_WAIT_S for iv in ivs)
        if connects_soon:
            continue
        if clusters and clusters[-1]["ssid"] == s["ssid"] and s["t"] - clusters[-1]["last"] <= CLUSTER_S:
            c = clusters[-1]
            c["last"] = s["t"]
            c["count"] += 1
            if s["rssi"] is not None and (c["rssi"] is None or s["rssi"] > c["rssi"]):
                c["rssi"] = s["rssi"]
            continue
        clusters.append({"ssid": s["ssid"], "first": s["t"], "last": s["t"], "rssi": s["rssi"], "count": 1})
    for c in clusters:
        later_conn = any(iv["start"] > c["last"] for iv in ivs)
        failed = (now - c["last"] >= FAIL_AFTER_S) or later_conn
        entries.append({
            "kind": "scan_fail" if failed else "scanned",
            "label": "掃到但連不上" if failed else "掃到設定 SSID",
            "ssid": c["ssid"], "start_ts": c["first"], "end_ts": c["last"], "last_ts": c["last"],
            "duration_sec": int(round(c["last"] - c["first"])), "ongoing": False,
            "rssi_min": c["rssi"], "rssi_max": c["rssi"], "rssi_avg": c["rssi"], "samples": c["count"],
        })
    entries.sort(key=lambda x: x["start_ts"], reverse=True)
    return entries
