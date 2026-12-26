#!/usr/bin/env python3
"""Tests: a mid-session rsync_fail that later recovered (retry finished the plan) is not a failure;
overview 最近活動 hides 無檔案待傳 sessions like /diagnostics 隱藏無待傳."""
import os
import re
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app"))

import conn_sessions as CS
import teslausb_web as WEB

T0 = 1798260794.0
MB = 1048576


def ev(t, step, **kw):
    d = dict(ts_epoch=T0 + t, step=step, tier="basic", seq=int(t) + 1000, failed_step=kw.pop("failed_step", None),
             ssid=kw.pop("ssid", None), rssi_dbm=kw.pop("rssi_dbm", None), detail=kw.pop("detail", ""),
             error=kw.pop("error", None), meta=kw.pop("meta", {}))
    d.update(kw)
    return d


def rsync_fail(t):
    reason = "SSH 連線中斷 (exit 255)"
    return ev(t, "rsync_fail", failed_step="rsync", detail="rsync (SSH) failed",
              error=reason + "：rsync: [sender] write error: Broken pipe (32)",
              meta={"rc": 255, "kind": "connect", "reason": reason})


def cycle(t):
    return [ev(t, "ssid_connected", ssid="Green_B2", rssi_dbm=-75),
            ev(t + 5, "tailscale_connected"), ev(t + 9, "nas_connected")]


def build(evs, nss, now):
    return CS.build_sessions(evs, nss, {}, False, now=now, server_marks=CS._server_marks(nss))


class RsyncRetryCompletedTest(unittest.TestCase):
    def live_case(self, done=53, files=53, ok_in_session=False):
        # 12:53 rsync_start -> 13:30 rsync_fail (Broken pipe) -> 13:34 retry -> plan 53/53,
        # Server record closed as interrupted; the rsync_ok landed in a later session.
        evs = [ev(0, "sentry_on")] + cycle(0) + [
            ev(29, "rsync_start"), rsync_fail(2225), ev(2231, "sentry_off"), ev(2398, "sentry_on"),
            ev(2462, "rsync_start"), ev(6531, "wifi_disconnected")]
        if ok_in_session:
            evs.append(ev(6000, "rsync_ok", meta={"rc": 0}))
        n = dict(start=T0 + 2, end=T0 + 11385, files=files, bytes=int(2360.8 * MB) if files else 0,
                 status="interrupted", dur=11383,
                 conns=[dict(start=T0 + 3, kind="mark:connect"), dict(start=T0 + 4, kind="mark:push-start")],
                 plan=dict(files=53, bytes=int(2360.8 * MB), done_files=done))
        return build(evs, [n], T0 + 12000)[0]

    def test_retry_completed_plan_is_success(self):
        s = self.live_case()
        self.assertEqual(s["outcome"], "success")
        self.assertEqual(s["status_title"], "傳輸完成")
        self.assertIsNone(s["failed_stage"])
        self.assertIsNone(s["failure_reason"])
        self.assertEqual(s["rsync"]["status"], "ok")
        self.assertEqual(s["rsync"]["failures"], 1)
        self.assertEqual(s["transfer_span_state"], "done")
        steps = [e.get("step") for e in s["events"]]
        self.assertIn("rsync_fail", steps)
        title, kind, outcome = WEB.session_status(s)
        self.assertEqual((title, outcome), ("傳輸完成", "success"))

    def test_retry_completed_by_file_count_without_done_counter(self):
        s = self.live_case(done=0, files=53)
        self.assertEqual(s["outcome"], "success")
        self.assertIsNone(s["failed_stage"])

    def test_later_rsync_ok_in_session_is_success(self):
        s = self.live_case(done=20, files=20, ok_in_session=True)
        self.assertEqual(s["outcome"], "success")
        self.assertNotEqual(s["status_title"], "rsync 傳輸失敗")

    def test_incomplete_retry_without_rsync_ok_still_failed(self):
        s = self.live_case(done=20, files=20)
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(s["status_title"], "rsync 傳輸失敗")
        self.assertEqual(s["failed_stage"], "rsync")
        self.assertEqual(s["rsync"]["status"], "fail")

    def test_zero_files_rsync_fail_still_failed(self):
        s = self.live_case(done=0, files=0)
        self.assertEqual(s["outcome"], "failed")
        self.assertIn(s["status_title"], ("rsync 傳輸失敗", "rsync 連線失敗"))
        self.assertEqual(s["failed_stage"], "rsync")


def summ(start, outcome="success", title="無檔案待傳", files=0):
    return {"session_id": "s%d" % int(start), "start_ts": start, "end_ts": start + 600, "ongoing": False,
            "outcome": outcome, "status_title": title, "status_kind": "ok" if outcome == "success" else "bad",
            "wifi": {"ssid": "Green_B2"}, "transfer": {"files": files, "bytes": files * MB,
                                                     "summary": "已傳 %d 檔" % files if files else "無檔案待傳"},
            "transfer_ongoing": False}


class FakeCtrl:
    def __init__(self, rows):
        self.rows = rows  # newest first

    def list_connection_session_summaries(self, limit=None):
        return [dict(r) for r in (self.rows[:limit] if limit else self.rows)]

    def count_connection_sessions(self):
        return len(self.rows)

    def get_daemon_status(self):
        return {}

    def get_pause(self):
        return {"paused": False}

    def get_connectivity_summary(self):
        return {}

    def __getattr__(self, name):
        return lambda *a, **k: None


def recent_html(html):
    m = re.search(r"<div class='recent'>.*?</div></div>", html, re.S)
    return m.group(0) if m else ""


class OverviewRecentHideZeroTest(unittest.TestCase):
    def render(self, rows):
        data = {"sessions": [], "daily": {}, "error": None, "online": False, "origin": "test", "ts_meta": {},
                "live": None, "marks": {}, "last_seen": None}
        def fake(data, ctrl, limit=None):
            return [dict(r) for r in (rows[:limit] if limit else rows)]
        with mock.patch.object(WEB, "_sessions_safe", side_effect=fake):
            return WEB.overview_html(data, 14, 20, ctrl=FakeCtrl(rows))

    def test_recent_hides_zero_pending_keeps_transfer_and_failed(self):
        now = time.time()
        rows = [
            summ(now - 600),                                              # 無檔案待傳 -> hidden
            summ(now - 1200, "failed", "Wi-Fi 連線失敗"),                   # failure -> kept
            summ(now - 1800),                                             # hidden
            summ(now - 2400, "success", "傳輸完成", files=53),             # transferred -> kept
            summ(now - 3000, "failed", "rsync 傳輸失敗", files=3),          # kept
            summ(now - 3600),
        ]
        rec = recent_html(self.render(rows))
        self.assertIn("最近活動", rec)
        self.assertEqual(rec.count("class='mini'"), 3)
        self.assertFalse(any("ms %s'>無檔案待傳" % k in rec for k in ('off', 'ok')))
        self.assertFalse(any("ms %s'>無檔案待傳" % k in rec for k in ('off', 'ok')))
        self.assertIn("Wi-Fi 連線失敗", rec)
        self.assertIn("傳輸完成", rec)
        self.assertIn("rsync 傳輸失敗", rec)

    def test_recent_looks_past_first_eight_when_latest_are_zero_pending(self):
        now = time.time()
        rows = [summ(now - 600 * i) for i in range(1, 10)] + [summ(now - 9000, "success", "傳輸完成", files=12)]
        rec = recent_html(self.render(rows))
        self.assertEqual(rec.count("class='mini'"), 1)
        self.assertIn("傳輸完成", rec)

    def test_all_zero_pending_shows_empty_state(self):
        now = time.time()
        rows = [summ(now - 600 * i) for i in range(1, 5)]
        rec = recent_html(self.render(rows))
        self.assertEqual(rec.count("class='mini'"), 0)
        self.assertIn("近期沒有待傳或異常紀錄", rec)


if __name__ == "__main__":
    unittest.main()
