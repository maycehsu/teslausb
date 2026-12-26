#!/usr/bin/env python3
"""Stale ongoing connection sessions must be closed once a newer session exists or the Pi is offline."""
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import control as CTRL  # noqa: E402
import conn_sessions as CS  # noqa: E402
import teslausb_web as WEB  # noqa: E402


def ev(t, step, **kw):
    d = dict(id="e-%s-%d" % (step, int(t * 1000)), ts_epoch=t, step=step, tier="basic",
             seq=int(t) % 1000000, ssid=None, rssi_dbm=None, detail="", error=None, meta={})
    d.update(kw)
    return d


class StaleOngoingSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-stale-")
        self.ctrl = CTRL.ControlStore(self.tmp)
        self.now = time.time()

    def tearDown(self):
        self.ctrl.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def db_rows(self):
        c = sqlite3.connect(os.path.join(self.tmp, "control.db"))
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute(
                "SELECT session_id, start_ts, end_ts, is_active, payload_json FROM connection_sessions ORDER BY start_ts")]
        finally:
            c.close()

    def insert_stale(self, sid, start, last, **flags):
        payload = {
            "id": sid, "session_id": sid, "start_ts": start, "end_ts": None, "last_ts": last,
            "duration_sec": int(self.now - start), "ongoing": True,
            "wifi": {"status": "ok", "ssid": "Home", "rssi_dbm": -70, "rssi_min": -72},
            "tailscale": {"status": "ok"}, "nas": {"status": "ok"},
            "transfer": {"files": 0, "bytes": 0, "summary": "無檔案待傳", "state": "none",
                         "nas_sessions": 0, "statuses": [], "avg_bps": None},
            "end_reason": "連線中", "end_reason_code": "ongoing", "end_reason_kind": "ok",
            "outcome": "live", "status_title": "傳輸中", "status_kind": "ok",
            "wifi_start_ts": start, "wifi_end_ts": None, "wifi_duration_sec": int(self.now - start),
            "wifi_ongoing": True, "transfer_ongoing": False,
            "disconnect_reason_code": "online", "disconnect_reason": "仍在線",
            "events": [],
        }
        payload.update(flags)
        self.ctrl.upsert_connection_sessions([dict(session_id=sid, payload=payload, source={"events": [], "nas": []})])

    def test_superseded_ongoing_session_is_closed_by_sync_and_collect(self):
        old_start = self.now - 4 * 3600
        self.insert_stale("s-old", old_start, old_start + 300)
        newer = old_start + 1200
        self.ctrl.ingest_connectivity_events([
            ev(newer, "ssid_connected", ssid="Home", rssi_dbm=-65),
            ev(newer + 5, "tailscale_connected"),
            ev(newer + 8, "nas_connected"),
            ev(newer + 400, "wifi_disconnected", ssid="Home"),
            ev(newer + 1800, "ssid_connected", ssid="Home", rssi_dbm=-66),
            ev(newer + 1805, "nas_connected"),
            ev(newer + 2000, "pi_sleep"),
        ])
        out = CS.sync_connection_sessions(self.ctrl, {}, now=self.now, force=True)
        by_id = {s.get("session_id"): s for s in out}
        self.assertIn("s-old", by_id)
        old = by_id["s-old"]
        self.assertFalse(old.get("ongoing"))
        self.assertFalse(old.get("wifi_ongoing"))
        self.assertFalse(old.get("transfer_ongoing"))
        self.assertIsNotNone(old.get("end_ts"))
        self.assertNotEqual(old.get("status_title"), "傳輸中")
        self.assertNotEqual(old.get("status_title"), "連線中")
        rows = {r["session_id"]: r for r in self.db_rows()}
        self.assertEqual(rows["s-old"]["is_active"], 0)
        self.assertIsNotNone(rows["s-old"]["end_ts"])
        collected = CS.collect(self.ctrl, {}, now=self.now)
        old2 = [s for s in collected if s.get("session_id") == "s-old"][0]
        self.assertFalse(old2.get("ongoing"))
        self.assertFalse(old2.get("wifi_ongoing"))
        text = WEB._sess_range(old2)
        self.assertNotIn("現在", text)
        card = WEB.session_cards_html([old2])
        self.assertNotIn("– 現在", card)
        self.assertNotIn("Wi-Fi 連線中", card)
        self.assertNotIn(">傳輸中<", card)

    def test_ended_session_clears_wifi_ongoing(self):
        start = self.now - 8 * 3600
        end = start + 668
        self.insert_stale(
            "s-wifi", start, end,
            ongoing=False, end_ts=end, wifi_ongoing=True, transfer_ongoing=False,
            outcome="failed", status_title="rsync 連線失敗", end_reason="已結束",
            end_reason_code="ended", disconnect_ts=start + 388,
            disconnect_reason_code="wifi", disconnect_reason="Wi-Fi 斷線（離開範圍或訊號中斷）",
            wifi_duration_sec=9408,
        )
        later = end + 600
        self.ctrl.ingest_connectivity_events([
            ev(later, "ssid_connected", ssid="Home", rssi_dbm=-60),
            ev(later + 10, "nas_connected"),
            ev(later + 120, "wifi_disconnected", ssid="Home"),
        ])
        out = CS.collect(self.ctrl, {}, now=self.now)
        row = [s for s in out if s.get("session_id") == "s-wifi"][0]
        self.assertFalse(row.get("ongoing"))
        self.assertFalse(row.get("wifi_ongoing"))
        self.assertFalse(row.get("transfer_ongoing"))
        self.assertEqual(row.get("status_title"), "rsync 連線失敗")
        card = WEB.session_cards_html([row])
        self.assertNotIn("Wi-Fi 連線中", card)
        self.assertNotIn("– 現在", card)

    def test_latest_ongoing_closes_when_daemon_offline(self):
        start = self.now - 3600
        self.insert_stale("s-live", start, start + 120)
        # no heartbeat: daemon is offline
        out = CS.sync_connection_sessions(self.ctrl, {}, now=self.now, force=True)
        row = [s for s in out if s.get("session_id") == "s-live"][0]
        self.assertFalse(row.get("ongoing"))
        self.assertFalse(row.get("wifi_ongoing"))
        self.assertIsNotNone(row.get("end_ts"))
        self.assertNotIn(row.get("status_title"), ("傳輸中", "連線中"))
        db = {r["session_id"]: r for r in self.db_rows()}
        self.assertEqual(db["s-live"]["is_active"], 0)

    def test_latest_session_stays_live_while_daemon_online(self):
        start = self.now - 180
        self.ctrl.update_heartbeat({"current_ssid": "Home", "upload_state": "idle", "tailscale_online": True})
        self.ctrl.ingest_connectivity_events([
            ev(start, "ssid_connected", ssid="Home", rssi_dbm=-60),
            ev(start + 4, "tailscale_connected"),
            ev(start + 8, "nas_connected"),
            ev(start + 30, "wifi_rssi_update", ssid="Home", rssi_dbm=-61),
        ])
        self.assertTrue(self.ctrl.get_daemon_status().get("connected"))
        out = CS.collect(self.ctrl, {}, now=time.time())
        self.assertTrue(out)
        live = out[0]
        self.assertTrue(live.get("ongoing"), live.get("status_title"))
        self.assertIsNone(live.get("end_ts"))
        self.assertIn(live.get("status_title"), ("連線中", "傳輸中"))
        self.assertIn("現在", WEB._sess_range(live))
        active = [r for r in self.db_rows() if r["is_active"]]
        self.assertEqual(len(active), 1)


if __name__ == "__main__":
    unittest.main()
