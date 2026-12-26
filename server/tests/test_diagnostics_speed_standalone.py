#!/usr/bin/env python3
"""傳輸速率統計 is its own standalone section on /diagnostics, outside 連線階段紀錄."""
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import teslausb_web as WEB  # noqa: E402

MB = 1048576
DAY = 86400


def sess(start, ssid="Green_B2", files=0, nbytes=0, tdur=None, title="傳輸完成"):
    return {
        "start_ts": start, "ongoing": False, "outcome": "success", "status_title": title, "status_kind": "ok",
        "wifi": {"ssid": ssid, "rssi_dbm": -70},
        "transfer": {"files": files, "bytes": nbytes, "avg_bps": None,
                     "summary": "已傳 %d 檔" % files if files else "無檔案待傳",
                     "state": "files" if files else "none"},
        "transfer_duration_sec": tdur, "transfer_ongoing": False,
    }


def spd_blocks(h):
    marks = [(rng, h.index("data-spd-range='%s'" % rng)) for rng in ("today", "week", "all")]
    end_all = h.index("</div><div class='sect connlog-head'")
    out = {}
    for i, (rng, pos) in enumerate(marks):
        nxt = marks[i + 1][1] if i + 1 < len(marks) else end_all
        out[rng] = h[pos:nxt]
    return out


class StandaloneSpeedSectionTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        lt = time.localtime(self.now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        t_today = max(midnight + 60, self.now - 3600)
        self.sessions = [
            sess(t_today, "Green_B2", 10, 100 * MB, tdur=100),
            sess(self.now - 3 * DAY, "wifi-2-12_EXT", 5, 50 * MB, tdur=200),
            sess(self.now - 10 * DAY, "OldNet", 2, 20 * MB, tdur=10),
        ]

    def page(self, sessions):
        orig = WEB._sessions_safe
        WEB._sessions_safe = lambda data, ctrl: sessions
        try:
            return WEB.diagnostics_html({"online": False}, None, "basic")
        finally:
            WEB._sessions_safe = orig

    def test_speed_section_is_standalone_above_connlog(self):
        h = self.page(self.sessions)
        i_speed_head = h.index("<div class='sect spd-sect' id='speed-sect'><h2>傳輸速率統計</h2></div>")
        i_card = h.index("id='ssid-speed'")
        i_conn = h.index("<h2>連線階段紀錄</h2>")
        i_toggle = h.index("id='hide-empty'")
        i_list = h.index("id='connlog-panel'")
        i_wifi = h.index("<h2>Wi-Fi 訊號紀錄</h2>")
        self.assertLess(i_speed_head, i_card)
        self.assertLess(i_card, i_conn)
        self.assertLess(i_conn, i_toggle)
        self.assertLess(i_toggle, i_list)
        self.assertLess(i_list, i_wifi)
        self.assertEqual(h.count("傳輸速率統計"), 1)
        card = h[i_card:i_conn]
        self.assertNotIn("隱藏無待傳", card)
        self.assertNotIn("connlog-head", card[:-40])

    def test_ranges_rendered_for_speed_and_sessions(self):
        h = self.page(self.sessions)
        for rng in ("today", "week", "all"):
            self.assertIn("data-spd-range='%s'" % rng, h)
            self.assertIn("data-filter='%s'" % rng, h)
        b = spd_blocks(h)
        self.assertTrue(all(v is not None for v in b.values()), b)
        self.assertIn("Green_B2", b["today"])
        self.assertNotIn("wifi-2-12_EXT", b["today"])
        self.assertIn("wifi-2-12_EXT", b["week"])
        self.assertNotIn("OldNet", b["week"])
        self.assertIn("OldNet", b["all"])
        self.assertGreaterEqual(h.count("data-rec='s'"), 3)
        self.assertIn("data-spd-range", WEB.SPEED_STATS_JS)
        self.assertIn("[data-filter]", WEB.SPEED_STATS_JS)

    def test_empty_state_inside_standalone_card(self):
        h = self.page([sess(self.now, title="無檔案待傳")])
        i_card = h.index("id='ssid-speed'")
        i_conn = h.index("<h2>連線階段紀錄</h2>")
        self.assertEqual(h[i_card:i_conn].count("此期間沒有實際傳輸資料的紀錄"), 3)
        h2 = self.page([])
        self.assertIn("id='speed-sect'", h2)
        self.assertIn("此期間沒有實際傳輸資料的紀錄", h2)

    def test_hide_empty_toggle_scoped_to_connlog(self):
        js = WEB.SPEED_STATS_JS
        self.assertNotIn("ssid-speed", js)
        self.assertNotIn("spd-card", js)
        self.assertIn("connlog-count", WEB.connlog_head_html())
        self.assertNotIn("隱藏無待傳", WEB.ssid_speed_section_html(self.sessions))


class StandaloneHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="diag-speed-standalone-")
        mk = lambda n: os.path.join(cls.tmp, n)
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=mk("state"), cam_root=mk("cam"))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_diagnostics_serves_standalone_speed_section(self):
        with urllib.request.urlopen("http://127.0.0.1:%d/diagnostics" % self.port, timeout=10) as r:
            shell = r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
        self.assertIn(".spd-sect{", shell)
        with urllib.request.urlopen("http://127.0.0.1:%d/web/partial/diagnostics" % self.port, timeout=10) as r:
            body = r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
        self.assertIn("id='speed-sect'", body)
        self.assertLess(body.index("id='speed-sect'"), body.index("<h2>連線階段紀錄</h2>"))
        self.assertNotIn("Traceback", body)


if __name__ == "__main__":
    unittest.main()
