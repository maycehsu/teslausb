#!/usr/bin/env python3
"""Explicit pending-list reports (incl. 0 pending files) and Sentry Mode on/off events inside connection sessions."""
import os
import sys
import time
import unittest

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import conn_sessions as CS  # noqa: E402
import teslausb_web as WEB  # noqa: E402

M = 60


def ev(t, step, **kw):
    d = dict(ts_epoch=t, step=step, tier="basic", seq=int(t * 10) % 1000000, failed_step=None, ssid=None,
             rssi_dbm=None, detail="", error=None, meta={})
    d.update(kw)
    return d


def plan(t, n=0):
    files = [["SavedClips/2026-12-24_10-00-00/x-%d.mp4" % i, 1000, "N"] for i in range(n)]
    return dict(id="p%d" % int(t), received=int(t), created=int(t), files=files)


def idle_wifi_drop(t0):
    return [
        ev(t0, "ssid_connected", ssid="Green_B2", rssi_dbm=-90),
        ev(t0 + 24, "error", failed_step="nas_connected", error="timeout", detail="NAS server heartbeat failed"),
        ev(t0 + 24, "nas_disconnected", detail="NAS disconnected"),
        ev(t0 + 56, "wifi_disconnected", ssid="Green_B2", detail="Wi-Fi disconnected (was Green_B2)"),
    ]


def checked_zero(t0):
    """Pi connected, scanned, reported an empty plan (0 pending), finished archiving."""
    return [
        ev(t0, "ssid_connected", ssid="Home", rssi_dbm=-55),
        ev(t0 + 5, "tailscale_connected"),
        ev(t0 + 8, "nas_connected"),
    ]


class ZeroPendingTest(unittest.TestCase):
    def setUp(self):
        self.t0 = time.time() - 3 * 3600

    def test_explicit_zero_plan_confirms_no_pending(self):
        t0 = self.t0
        nas = [dict(start=t0 + 9, end=t0 + 14, files=0, bytes=0, status="ok",
                    conns=[dict(kind="mark:connect", start=t0 + 9, end=t0 + 9), dict(kind="mark:disconnect", start=t0 + 14, end=t0 + 14)])]
        ss = CS.build_sessions(checked_zero(t0), nas, {"disconnect": t0 + 14}, False, now=t0 + 3600, plans=[plan(t0 + 11, 0)])
        s = ss[0]
        self.assertTrue(s["pending_reported"])
        self.assertEqual(s["pending_reported_files"], 0)
        self.assertNotEqual(s["outcome"], "failed")
        self.assertEqual(s["status_title"], "無檔案待傳")
        self.assertTrue(WEB.is_no_pending_session(s))
        h = WEB.session_cards_html(ss)
        self.assertIn("data-empty='1'", h)
        face, _, detail = h.partition("<template class='dtpl'>")
        self.assertIn(">0 檔<", face)
        self.assertIn("無待傳", face)
        self.assertIn("待傳清單", detail)
        self.assertIn("Pi 已檢查，無待傳檔案", detail)

    def test_live_session_with_zero_plan_shows_checked(self):
        t0 = time.time() - 120
        ss = CS.build_sessions(checked_zero(t0), [], {}, True, now=time.time(),
                               daemon_status={"connected": True, "tailscale_online": True}, plans=[plan(t0 + 11, 0)])
        s = ss[0]
        self.assertTrue(s["pending_reported"])
        if s.get("ongoing"):
            self.assertEqual(s["status_title"], "無待傳檔案（已檢查）")

    def test_live_session_without_plan_is_not_confirmed(self):
        t0 = time.time() - 120
        ss = CS.build_sessions(checked_zero(t0), [], {}, True, now=time.time(),
                               daemon_status={"connected": True}, plans=[])
        s = ss[0]
        self.assertFalse(s["pending_reported"])
        self.assertNotEqual(s["status_title"], "無待傳檔案（已檢查）")

    def test_failure_before_plan_stays_failure(self):
        t0 = self.t0
        ss = CS.build_sessions(idle_wifi_drop(t0), [], {}, False, now=t0 + 3600, daemon_status={"connected": False}, plans=[])
        s = ss[0]
        self.assertFalse(s["pending_reported"])
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(s["status_title"], "Wi-Fi 連線失敗")
        self.assertTrue(s.get("failure_reason"))
        self.assertFalse(WEB.is_no_pending_session(s))
        h = WEB.session_cards_html(ss)
        self.assertIn("data-empty='0'", h)
        self.assertIn("data-bad='1'", h)
        self.assertIn("失敗原因", h)

    def test_plan_from_other_session_does_not_confirm(self):
        t0 = self.t0
        ss = CS.build_sessions(idle_wifi_drop(t0), [], {}, False, now=t0 + 3600, plans=[plan(t0 - 3 * 3600, 0)])
        self.assertEqual(ss[0]["outcome"], "failed")

    def test_nonzero_plan_sets_planned_files(self):
        t0 = self.t0
        ss = CS.build_sessions(checked_zero(t0), [], {}, False, now=t0 + 3600, plans=[plan(t0 + 11, 5)])
        s = ss[0]
        self.assertTrue(s["pending_reported"])
        self.assertEqual(s["pending_reported_files"], 5)
        self.assertEqual(s["transfer"].get("planned_files"), 5)

    def test_empty_plan_parsed_from_raw(self):
        raw = {"123-1": '{"v":1,"id":"123-1","received":123,"created":123,"files":[],"pending":0}'}
        ps = WEB.parse_plans(raw)
        self.assertEqual(len(ps), 1)
        self.assertEqual(ps[0]["files"], [])


class SentryEventsTest(unittest.TestCase):
    def test_sentry_events_in_session_detail(self):
        t0 = time.time() - 3 * 3600
        evs = checked_zero(t0) + [
            ev(t0 + 3, "sentry_on", detail="哨兵模式開啟"),
            ev(t0 + 15 * M, "sentry_off", detail="哨兵模式關閉"),
            ev(t0 + 40 * M, "wifi_disconnected", ssid="Home"),
        ]
        ss = CS.build_sessions(evs, [], {}, False, now=t0 + 3 * 3600, plans=[plan(t0 + 11, 0)])
        self.assertEqual(len(ss), 1)
        steps = [e["step"] for e in ss[0]["events"]]
        self.assertIn("sentry_on", steps)
        self.assertIn("sentry_off", steps)
        h = WEB.session_cards_html(ss)
        face, _, detail = h.partition("<template class='dtpl'>")
        self.assertNotIn("開啟哨兵", face)
        self.assertIn("哨兵模式", detail)
        self.assertIn("開啟哨兵", detail)
        self.assertIn("關閉哨兵", detail)
        self.assertIn("哨兵模式開啟", detail)

    def test_sentry_failure_and_skip_labels(self):
        t0 = time.time() - 3 * 3600
        evs = checked_zero(t0) + [
            ev(t0 + 3, "sentry_on_fail", detail="哨兵模式開啟失敗：Tesla BLE 指令失敗", error="x"),
            ev(t0 + 60, "sentry_off_skip", detail="未關閉哨兵模式：本次傳輸未開啟哨兵，維持原狀"),
        ]
        ss = CS.build_sessions(evs, [], {}, False, now=t0 + 3 * 3600)
        detail = WEB.session_cards_html(ss).partition("<template class='dtpl'>")[2]
        self.assertIn("開啟哨兵失敗", detail)
        self.assertIn("Tesla BLE 指令失敗", detail)
        self.assertIn("未關閉哨兵", detail)


if __name__ == "__main__":
    unittest.main()
