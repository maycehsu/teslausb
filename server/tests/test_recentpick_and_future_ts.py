#!/usr/bin/env python3
"""RecentClips/RecentPick_<...> folders count as events in live transfer stats, and future-stamped
Pi events (e.g. sentry_on shifted by the clock-jump correction) never pin an old session first."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import control as CTRL  # noqa: E402
import conn_sessions as CS  # noqa: E402
import teslausb_web as WEB  # noqa: E402

PICK = "RecentClips/RecentPick_2026-12-26_0750_0758"


def pick_files(n=54):
    out = []
    for i in range(n):
        cam = ("front", "back", "left_repeater", "right_repeater", "left_pillar", "right_pillar")[i % 6]
        out.append("%s/2026-12-26_07-%02d-%02d-%s.mp4" % (PICK, 50 + i // 6, (i * 7) % 60, cam))
    return out


class RecentPickEventTest(unittest.TestCase):
    def test_event_key_recentpick_vs_loose(self):
        self.assertEqual(WEB.event_key(PICK + "/2026-12-26_07-50-00-front.mp4"), PICK)
        self.assertIsNone(WEB.event_key("RecentClips/2026-12-26_07-50-00-front.mp4"))
        self.assertEqual(WEB.event_key("SentryClips/2026-12-25_00-31-10/2026-12-25_00-31-10-front.mp4"),
                         "SentryClips/2026-12-25_00-31-10")

    def test_recentpick_counts_as_one_event(self):
        files = pick_files(54)
        cs = WEB.clip_stats(files, set())
        self.assertEqual((cs["events"], cs["done_events"], cs["loose"], cs["done_loose"]), (1, 0, 0, 0))
        cs = WEB.clip_stats(files, set(files[:10]))
        self.assertEqual((cs["events"], cs["done_events"]), (1, 0))
        cs = WEB.clip_stats(files, set(files))
        self.assertEqual((cs["events"], cs["done_events"], cs["loose"]), (1, 1, 0))

    def test_loose_recent_and_sentry_unchanged(self):
        loose = ["RecentClips/2026-12-26_07-5%d-00-front.mp4" % i for i in range(3)]
        cs = WEB.clip_stats(loose, set())
        self.assertEqual((cs["events"], cs["loose"]), (0, 3))
        sentry = ["SentryClips/2026-12-25_00-31-10/2026-12-25_00-3%d-10-front.mp4" % i for i in range(3)]
        cs = WEB.clip_stats(sentry + pick_files(6), set())
        self.assertEqual(cs["events"], 2)

    def test_live_card_renders_recentpick_event(self):
        v = dict(state="running", session_start=1798250628, connections=1, failed_connections=0, rate_MBps=1.0,
                 rate_last_MBps=1.0, avg_MBps=1.0, last_data_at=1798250700, interrupted_at=None, detected_at=None,
                 current=None, retimed_files=0, stale_partials=dict(files=0, bytes=0), planned_files=54,
                 planned_bytes=2300 * 1048576, remaining_files=54, remaining_bytes=0, done_files=0, done_bytes=0,
                 planned_clips=9, done_clips=0, remaining_clips=9, planned_events=1, done_events=0,
                 remaining_events=1, planned_loose=0, done_loose=0, remaining_loose=0, done_pct_bytes=0.0,
                 remaining_to_send_bytes=0, inflight_bytes=0, pct_files=0.0, pct_bytes=0.0)
        out = WEB.live_card(v, {"sessions": []})
        self.assertIn("<div class='k'>預計</div><div class='v'>1 個事件</div>", out)
        self.assertIn("<div class='k'>已完成</div><div class='v'>0 個事件</div>", out)
        self.assertIn("<div class='k'>未完成</div><div class='v'>1 個事件</div>", out)


class FutureTimestampTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-future-ts-")
        self.ctrl = CTRL.ControlStore(self.tmp)

    def rows(self):
        return {e["id"]: e for e in self.ctrl.list_all_connectivity_events()}

    def test_correct_future_ts_rules(self):
        recv = 1798244184.0
        # observed sentry_on: shifted +37163 s by the Pi, orig is the true time
        self.assertEqual(CTRL._correct_future_ts(1798281340.268, recv,
                                                 {"orig_ts_epoch": 1798244176.703, "clock_shift_sec": 37163.565}),
                         1798244176.703)
        # future without a usable orig -> clamp to received_at
        self.assertEqual(CTRL._correct_future_ts(recv + 8 * 3600, recv, {}), recv)
        self.assertEqual(CTRL._correct_future_ts(recv + 8 * 3600, recv, {"orig_ts_epoch": recv + 3600}), recv)
        # normal / slightly skewed / offline-buffered events untouched
        self.assertEqual(CTRL._correct_future_ts(recv - 5, recv, {}), recv - 5)
        self.assertEqual(CTRL._correct_future_ts(recv + 60, recv, {}), recv + 60)
        self.assertEqual(CTRL._correct_future_ts(recv - 40000, recv, {}), recv - 40000)

    def test_ingest_corrects_future_sentry_on(self):
        now = time.time()
        orig = now - 8
        self.ctrl.ingest_connectivity_events([
            dict(id="s-1", seq=1643, step="sentry_on", ts_epoch=orig + 37163.565,
                 timestamp="x", meta={"action": "on", "result": "ok", "orig_ts_epoch": orig,
                                       "clock_shift_sec": 37163.565}),
            dict(id="s-2", seq=1700, step="sentry_off", ts_epoch=now + 8 * 3600, timestamp="y"),
            dict(id="s-3", seq=1701, step="sentry_on", ts_epoch=now - 3,
                 timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3))),
        ])
        r = self.rows()
        self.assertAlmostEqual(r["s-1"]["ts_epoch"], orig, places=2)
        self.assertTrue(r["s-1"]["meta"].get("server_ts_corrected"))
        self.assertEqual(r["s-1"]["timestamp"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(orig)))
        self.assertLessEqual(r["s-2"]["ts_epoch"], time.time() + 1)
        self.assertAlmostEqual(r["s-3"]["ts_epoch"], now - 3, places=2)
        self.assertFalse(r["s-3"]["meta"].get("server_ts_corrected"))
        arch = {e["id"]: e for e in self.ctrl.get_connection_event_archive()}
        self.assertAlmostEqual(arch["s-1"]["ts_epoch"], orig, places=2)

    def test_future_event_does_not_pin_old_session(self):
        now = time.time()
        old = now - 1800
        evs = [
            dict(id="a1", seq=1, step="ssid_connected", ts_epoch=old, ssid="Green_B2"),
            dict(id="a2", seq=2, step="nas_connected", ts_epoch=old + 5),
            dict(id="a3", seq=3, step="sentry_on", ts_epoch=now + 8 * 3600,
                 meta={"orig_ts_epoch": old + 10}),
            dict(id="a4", seq=4, step="nas_disconnected", ts_epoch=old + 600),
            dict(id="b1", seq=5, step="ssid_connected", ts_epoch=now - 120, ssid="Green_B2"),
            dict(id="b2", seq=6, step="nas_connected", ts_epoch=now - 115),
        ]
        self.ctrl.ingest_connectivity_events(evs)
        sessions = CS.backfill_connection_sessions(self.ctrl, {})
        self.assertTrue(sessions)
        top = sessions[0]
        self.assertLessEqual(float(top["last_ts"]), time.time() + 300)
        self.assertGreaterEqual(float(top["start_ts"]), now - 200)
        for s in sessions:
            self.assertLessEqual(float(s["last_ts"]), time.time() + 300)


if __name__ == "__main__":
    unittest.main()
