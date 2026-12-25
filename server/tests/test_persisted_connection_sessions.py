#!/usr/bin/env python3
"""Persisted connection sessions (connection_sessions in control.db)."""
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

T0 = 1798000000.0


def ev(t, step, eid=None, **kw):
    d = dict(id=eid or ("e-%s-%d" % (step, int(t * 1000))), ts_epoch=t, step=step, tier="basic",
             seq=int(t) % 1000000, ssid=None, rssi_dbm=None)
    d.update(kw)
    return d


def nas(start, end, files, mb, status="ok"):
    b = int(mb * 1048576)
    return dict(start=T0 + start, end=T0 + end, files=files, bytes=b, status=status, dur=end - start,
                sb=b, sms=max(1.0, (end - start) * 1000.0), speed=None, conns=[])


def session_events(off, ssid, rssi=-60):
    t = T0 + off
    return [
        ev(t, "ssid_connected", ssid=ssid, rssi_dbm=rssi),
        ev(t + 5, "tailscale_connected"),
        ev(t + 8, "nas_connected"),
        ev(t + 600, "wifi_disconnected", ssid=ssid),
    ]


class PersistedSessionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-persist-")
        self.ctrl = CTRL.ControlStore(self.tmp)

    def tearDown(self):
        self.ctrl.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def rows(self):
        c = sqlite3.connect(os.path.join(self.tmp, "control.db"))
        try:
            return c.execute("SELECT session_id, ssid, is_active, transfer_files FROM connection_sessions ORDER BY start_ts").fetchall()
        finally:
            c.close()

    def wipe_raw(self):
        c = sqlite3.connect(os.path.join(self.tmp, "control.db"))
        c.execute("DELETE FROM connectivity_events")
        c.commit()
        c.close()

    def test_ingest_persists_and_updates_incrementally(self):
        self.ctrl.ingest_connectivity_events(session_events(0, "Home")[:3])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "Home")
        sid = rows[0][0]
        data = {"sessions": [nas(10, 300, 5, 100.0, status="running")]}
        ss = CS.collect(self.ctrl, data, now=T0 + 200)
        self.assertEqual(len(ss), 1)
        self.assertEqual(ss[0]["session_id"], sid)
        self.assertEqual(ss[0]["transfer"]["files"], 5)
        self.ctrl.ingest_connectivity_events([session_events(0, "Home")[3]])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], sid)
        ss = CS.collect(self.ctrl, {"sessions": [nas(10, 300, 5, 100.0)]}, now=T0 + 5000)
        self.assertFalse(ss[0]["ongoing"])

    def test_history_survives_raw_event_wipe(self):
        evs = session_events(0, "wifi-2-12_EXT", -58) + session_events(3000, "Green_B2", -70)
        self.ctrl.ingest_connectivity_events(evs)
        plan = dict(id="p1", received=int(T0 + 20), created=int(T0 + 20),
                    files=[["SentryClips/2026-12-25_00-31-10/a-front.mp4", 1, "N"],
                           ["SavedClips/2026-12-25_01-00-00/b-front.mp4", 1, "N"]])
        data = {"sessions": [nas(10, 300, 5, 100.0), nas(3010, 3300, 3, 50.0)], "plans_all": [plan]}
        before = CS.collect(self.ctrl, data, now=T0 + 9000)
        self.assertEqual(sorted((s["wifi"]["ssid"] for s in before)), ["Green_B2", "wifi-2-12_EXT"])
        self.wipe_raw()
        # also drop the archive to prove the session rows themselves carry the details
        self.ctrl._conn.execute("DELETE FROM kv WHERE key='connection_event_archive'")
        self.ctrl._conn.commit()
        after = CS.collect(self.ctrl, {"sessions": []}, now=T0 + 9000)
        self.assertEqual(len(after), 2)
        by = {s["wifi"]["ssid"]: s for s in after}
        self.assertIn("wifi-2-12_EXT", by)
        self.assertIn("Green_B2", by)
        a = by["wifi-2-12_EXT"]
        self.assertEqual(a["wifi"]["rssi_dbm"], -58)
        self.assertEqual(a["transfer"]["files"], 5)
        self.assertIsNotNone(a["transfer"].get("avg_bps"))
        self.assertEqual(a.get("pending_reported_files"), 2)
        self.assertEqual(a.get("pending_reported_events"), 2)
        self.assertTrue(a.get("disconnect_reason_code"))
        self.assertTrue(a.get("stage_spans"))
        stats = WEB.ssid_speed_stats(after)
        self.assertEqual(sorted(r["ssid"] for r in stats), ["Green_B2", "wifi-2-12_EXT"])

    def test_backfill_recovers_ssid_despite_scan_flood(self):
        evs = session_events(0, "wifi-2-12_EXT") + session_events(7000, "Green_B2")
        # simulate old DB: insert directly, bypassing archive, then flood with scans
        self.ctrl.ingest_connectivity_events(evs)
        scans = [ev(T0 + 8000 + i, "ssid_scan", eid="scan-%d" % i) for i in range(1100)]
        for i in range(0, len(scans), 200):
            self.ctrl.ingest_connectivity_events(scans[i:i + 200])
        # wipe persisted state to emulate upgrade from a DB without connection_sessions
        self.ctrl._conn.execute("DELETE FROM connection_sessions")
        self.ctrl._conn.execute("DELETE FROM kv WHERE key IN ('connection_event_archive','connection_session_sources','connection_session_sig')")
        self.ctrl._conn.commit()
        data = {"sessions": [nas(10, 300, 5, 100.0), nas(7010, 7300, 3, 50.0)]}
        old = CS.build_sessions(self.ctrl.list_connectivity_events(level="all", limit=500), data["sessions"], {}, False, now=T0 + 20000)
        self.assertTrue(any(not (s["wifi"] or {}).get("ssid") for s in old))
        CS.backfill_connection_sessions(self.ctrl, data, now=T0 + 20000)
        ss = CS.collect(self.ctrl, data, now=T0 + 20000)
        self.assertEqual(sorted(s["wifi"]["ssid"] for s in ss if s["transfer"]["files"]), ["Green_B2", "wifi-2-12_EXT"])

    def test_delayed_upload_enriches_and_later_loads_do_not_clobber(self):
        data = {"sessions": [nas(10, 300, 5, 100.0)]}
        ss = CS.collect(self.ctrl, data, now=T0 + 9000)
        self.assertEqual(len(ss), 1)
        self.assertFalse((ss[0]["wifi"] or {}).get("ssid"))
        sid = ss[0]["session_id"]
        # delayed offline upload from the Pi
        self.ctrl.ingest_connectivity_events(session_events(0, "Green_B2", -66))
        ss = CS.collect(self.ctrl, data, now=T0 + 9000)
        self.assertEqual(len(ss), 1)
        self.assertEqual(ss[0]["session_id"], sid)
        self.assertEqual(ss[0]["wifi"]["ssid"], "Green_B2")
        self.wipe_raw()
        self.ctrl._conn.execute("DELETE FROM kv WHERE key='connection_event_archive'")
        self.ctrl._conn.commit()
        for _ in range(3):
            ss = CS.collect(self.ctrl, data, now=T0 + 9500)
            self.assertEqual(len(ss), 1)
            self.assertEqual(ss[0]["wifi"]["ssid"], "Green_B2")
            self.assertEqual(ss[0]["wifi"]["rssi_dbm"], -66)
            self.assertEqual(ss[0]["transfer"]["files"], 5)

    def test_scan_flood_does_not_evict_connection_events(self):
        self.ctrl.ingest_connectivity_events([ev(T0, "ssid_connected", ssid="Home")])
        for b in range(20):
            self.ctrl.ingest_connectivity_events(
                [ev(T0 + 100 + b * 200 + i, "ssid_scan", eid="s-%d-%d" % (b, i)) for i in range(200)])
        c = sqlite3.connect(os.path.join(self.tmp, "control.db"))
        n_conn = c.execute("SELECT COUNT(*) FROM connectivity_events WHERE step='ssid_connected'").fetchone()[0]
        n_scan = c.execute("SELECT COUNT(*) FROM connectivity_events WHERE step='ssid_scan'").fetchone()[0]
        c.close()
        self.assertEqual(n_conn, 1)
        self.assertLessEqual(n_scan, CTRL.CONN_SCAN_MAX)

    def test_separate_sessions_not_merged(self):
        self.ctrl.ingest_connectivity_events(session_events(0, "Home") + session_events(900, "Home"))
        ss = CS.collect(self.ctrl, {}, now=T0 + 9000)
        self.assertEqual(len(ss), 2)
        self.assertEqual(len(self.rows()), 2)


if __name__ == "__main__":
    unittest.main()
