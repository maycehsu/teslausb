#!/usr/bin/env python3
"""連線詳情 「待傳清單」 shows both the event count and the file count of the Pi-reported pending list."""
import os
import sys
import time
import unittest

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import conn_sessions as CS  # noqa: E402
import teslausb_web as WEB  # noqa: E402


def ev(t, step, **kw):
    d = dict(ts_epoch=t, step=step, tier="basic", seq=int(t * 10) % 1000000, failed_step=None, ssid=None,
             rssi_dbm=None, detail="", error=None, meta={})
    d.update(kw)
    return d


def connected(t0):
    return [
        ev(t0, "ssid_connected", ssid="Home", rssi_dbm=-55),
        ev(t0 + 5, "tailscale_connected"),
        ev(t0 + 8, "nas_connected"),
    ]


def event_files(folder, n, kind="N"):
    out = [["%s/2026-12-25_00-31-10-front.mp4" % folder, 1000, kind]][:0]
    for i in range(n):
        out.append(["%s/2026-12-25_00-3%d-10-front.mp4" % (folder, i % 10), 1000, kind])
    out.append(["%s/event.json" % folder, 100, kind])
    return out


def plan(t, files):
    return dict(id="p%d" % int(t), received=int(t), created=int(t), files=files)


def build(t0, plans):
    return CS.build_sessions(connected(t0), [], {}, False, now=t0 + 3600, plans=plans)


def detail_of(ss):
    h = WEB.session_cards_html(ss)
    return h.partition("<template class='dtpl'>")[2]


class PendingEventCountTest(unittest.TestCase):
    def setUp(self):
        self.t0 = time.time() - 3 * 3600

    def test_sentry_saved_and_recentpick_events(self):
        files = (event_files("SentryClips/2026-12-25_00-31-10", 6)
                 + event_files("SentryClips/2026-12-25_01-10-00", 3)
                 + event_files("SavedClips/2026-12-25_07-30-00", 4)
                 + [["RecentClips/RecentPick_2026-12-24_2355_2357/2026-12-24_23-5%d-00-front.mp4" % i, 900, "N"]
                    for i in range(5)]
                 + [["RecentClips/RecentPick_2026-12-24_2300_2302/2026-12-24_23-00-00-back.mp4", 900, "U"]])
        ss = build(self.t0, [plan(self.t0 + 11, files)])
        s = ss[0]
        self.assertTrue(s["pending_reported"])
        self.assertEqual(s["pending_reported_files"], len(files))
        self.assertEqual(s["pending_reported_events"], 5)
        d = detail_of(ss)
        self.assertIn("待傳清單", d)
        self.assertIn("5 個事件、%d 個檔案待傳" % len(files), d)

    def test_retimed_files_not_counted(self):
        files = event_files("SavedClips/2026-12-25_07-30-00", 3) + event_files("SentryClips/2026-12-25_02-00-00", 3, kind="T")
        ss = build(self.t0, [plan(self.t0 + 11, files)])
        s = ss[0]
        self.assertEqual(s["pending_reported_files"], 4)
        self.assertEqual(s["pending_reported_events"], 1)
        self.assertIn("1 個事件、4 個檔案待傳", detail_of(ss))

    def test_loose_recentclips_grouped_by_folder(self):
        files = [["RecentClips/2026-12-24_23-5%d-00-front.mp4" % i, 900, "N"] for i in range(4)]
        self.assertEqual(CS._plan_pending_events(plan(0, files)), 1)

    def test_prefixed_paths(self):
        self.assertEqual(CS._pending_event_key("./TeslaCam/SentryClips/2026-12-25_00-31-10/event.json"),
                         "SentryClips/2026-12-25_00-31-10")

    def test_zero_pending_keeps_existing_wording(self):
        ss = build(self.t0, [plan(self.t0 + 11, [])])
        s = ss[0]
        self.assertEqual(s["pending_reported_files"], 0)
        self.assertEqual(s["pending_reported_events"], 0)
        d = detail_of(ss)
        self.assertIn("0 檔（無待傳檔案）", d)
        self.assertNotIn("0 個事件", d)

    def test_plan_without_paths_degrades_to_file_count(self):
        # legacy / malformed plan: entries without usable paths -> no fabricated event count
        files = [[None, 1000, "N"], ["", 1000, "N"], ["weird-name.mp4", 1000, "N"]]
        self.assertIsNone(CS._plan_pending_events(plan(0, files)))
        self.assertIsNone(CS._plan_pending_events({"received": 0}))
        ss = build(self.t0, [plan(self.t0 + 11, files)])
        s = ss[0]
        self.assertTrue(s["pending_reported"])
        self.assertEqual(s["pending_reported_files"], 3)
        self.assertNotIn("pending_reported_events", s)
        d = detail_of(ss)
        self.assertIn("3 檔待傳", d)
        self.assertNotIn("個事件、", d)

    def test_legacy_session_without_plan_unchanged(self):
        ss = build(self.t0, [])
        s = ss[0]
        self.assertFalse(s.get("pending_reported"))
        self.assertNotIn("pending_reported_events", s)
        d = detail_of(ss)
        self.assertIn("Pi 尚未回報待傳清單", d)
        self.assertNotIn("個事件、", d)

    def test_latest_plan_of_session_is_used(self):
        first = event_files("SentryClips/2026-12-25_00-31-10", 3) + event_files("SavedClips/2026-12-25_07-30-00", 3)
        second = event_files("SavedClips/2026-12-25_07-30-00", 2)
        ss = build(self.t0, [plan(self.t0 + 11, first), plan(self.t0 + 40, second)])
        s = ss[0]
        self.assertEqual(s["pending_reported_files"], 3)
        self.assertEqual(s["pending_reported_events"], 1)
        self.assertIn("1 個事件、3 個檔案待傳", detail_of(ss))


if __name__ == "__main__":
    unittest.main()
