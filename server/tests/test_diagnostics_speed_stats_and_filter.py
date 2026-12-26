#!/usr/bin/env python3
"""Per-SSID transfer speed statistics and the 隱藏無待傳 filter on /diagnostics."""
import os
import re
import subprocess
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


def sess(start, ssid="Green_B2", files=0, nbytes=0, tdur=None, avg_bps=None, rssi=None,
         outcome="success", title="傳輸完成", summary=None, ongoing=False, transfer_ongoing=False):
    return {
        "start_ts": start, "ongoing": ongoing, "outcome": outcome, "status_title": title, "status_kind": "ok",
        "wifi": {"ssid": ssid, "rssi_dbm": rssi},
        "transfer": {"files": files, "bytes": nbytes, "avg_bps": avg_bps,
                     "summary": summary if summary is not None else ("已傳 %d 檔" % files if files else "無檔案待傳"),
                     "state": "files" if files else "none"},
        "transfer_duration_sec": tdur, "transfer_ongoing": transfer_ongoing,
    }


class SpeedStatsTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        lt = time.localtime(self.now)
        self.midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    def sample(self):
        # today: Green_B2 100 MB in 100 s (1 MB/s), Green_B2 300 MB in 100 s (3 MB/s)
        t_today = max(self.midnight + 60, self.now - 3600)
        return [
            sess(t_today, "Green_B2", 10, 100 * MB, tdur=100, rssi=-70),
            sess(t_today + 1, "Green_B2", 30, 300 * MB, tdur=100, rssi=-80, outcome="failed", title="rsync 傳輸失敗"),
            # 3 days ago: wifi-2-12_EXT 50 MB in 200 s (0.25 MB/s), speed from avg_bps fallback
            sess(self.now - 3 * DAY, "wifi-2-12_EXT", 5, 50 * MB, avg_bps=0.25 * MB, rssi=-85),
            # 10 days ago: no SSID recorded, 20 MB in 10 s (2 MB/s)
            sess(self.now - 10 * DAY, "", 2, 20 * MB, tdur=10),
            # no data: ignored
            sess(t_today + 2, "Green_B2", 0, 0, title="無檔案待傳"),
            # data but no usable duration: ignored
            sess(t_today + 3, "Eason_iPhone", 1, 5 * MB),
        ]

    def test_grouping_weighted_average_min_max_totals_rssi(self):
        st = WEB.ssid_speed_stats(self.sample())
        self.assertEqual([r["ssid"] for r in st], ["Green_B2", "wifi-2-12_EXT", "未記錄 SSID"])
        g = st[0]
        self.assertEqual(g["sessions"], 2)
        self.assertEqual(g["files"], 40)
        self.assertEqual(g["bytes"], 400 * MB)
        self.assertAlmostEqual(g["avg_bps"], 400 * MB / 200.0)       # weighted: 2 MB/s, not mean(1, 3)=2 by chance
        self.assertAlmostEqual(g["min_bps"], 1 * MB)
        self.assertAlmostEqual(g["max_bps"], 3 * MB)
        self.assertAlmostEqual(g["avg_rssi"], -75)
        w = st[1]
        self.assertAlmostEqual(w["avg_bps"], 0.25 * MB)
        self.assertEqual(w["avg_rssi"], -85)
        self.assertIsNone(st[2]["avg_rssi"])

    def test_weighted_differs_from_plain_mean(self):
        ss = [sess(self.now, "A", 1, 10 * MB, tdur=100),     # 0.1 MB/s
              sess(self.now, "A", 1, 300 * MB, tdur=150)]   # 3 MB/s
        g = WEB.ssid_speed_stats(ss)[0]
        self.assertAlmostEqual(g["avg_bps"], 310 * MB / 250.0)
        self.assertNotAlmostEqual(g["avg_bps"], (0.1 + 3) / 2 * MB)

    def test_time_windows(self):
        ss = self.sample()
        today = WEB.ssid_speed_stats(WEB.filter_sessions_range(ss, "today", self.now))
        self.assertEqual([r["ssid"] for r in today], ["Green_B2"])
        week = WEB.ssid_speed_stats(WEB.filter_sessions_range(ss, "week", self.now))
        self.assertEqual([r["ssid"] for r in week], ["Green_B2", "wifi-2-12_EXT"])
        allr = WEB.ssid_speed_stats(WEB.filter_sessions_range(ss, "all", self.now))
        self.assertEqual(len(allr), 3)

    def test_card_html_ranges_units_and_empty_state(self):
        h = WEB.ssid_speed_section_html(self.sample(), self.now)
        self.assertIn("傳輸速率統計", h)
        for rng in ("today", "week", "all"):
            self.assertIn("data-spd-range='%s'" % rng, h)
        self.assertIn("2.0 MB/s", h)            # Green_B2 weighted average
        self.assertIn("1.0 MB/s – 3.0 MB/s", h)  # min – max
        self.assertIn("256 KB/s", h)            # < 1 MB/s shown in KB/s like the rest of /diagnostics
        self.assertIn("平均 -75 dBm", h)
        self.assertIn("2 次傳輸 · 40 檔", h)
        empty = WEB.ssid_speed_card_html([sess(self.now, title="無檔案待傳")], self.now)
        self.assertEqual(empty.count("此期間沒有實際傳輸資料的紀錄"), 3)
        # a range without transfers shows the empty state only for that range
        old = WEB.ssid_speed_card_html([sess(self.now - 10 * DAY, "X", 1, 10 * MB, tdur=10)], self.now)
        self.assertEqual(old.count("此期間沒有實際傳輸資料的紀錄"), 2)

    def test_speed_colors_match_session_bars(self):
        self.assertEqual(WEB._speed_color(2.5 * MB), "#34C759")
        self.assertEqual(WEB._speed_color(1.0 * MB), "#007AFF")
        self.assertEqual(WEB._speed_color(0.2 * MB), "#FF9500")


class HideNoPendingTest(unittest.TestCase):
    def test_hides_only_finished_no_pending_sessions(self):
        now = time.time()
        self.assertTrue(WEB.is_no_pending_session(sess(now, title="無檔案待傳")))
        self.assertTrue(WEB.is_no_pending_session(sess(now, title="已結束", summary="無檔案待傳")))

    def test_keeps_transfers_failures_pending_ongoing(self):
        now = time.time()
        keep = [
            sess(now, files=5, nbytes=50 * MB, tdur=50),                                   # real transfer
            sess(now, outcome="failed", title="Wi-Fi 連線失敗", summary="未開始"),           # failure
            sess(now, files=3, nbytes=9 * MB, outcome="failed", title="rsync 傳輸失敗"),
            sess(now, outcome="pending", title="傳輸中斷", summary="傳輸中斷"),              # interrupted
            sess(now, outcome="live", title="傳輸中", summary="傳輸中", ongoing=True),       # ongoing
            sess(now, outcome="live", title="連線中", ongoing=True),
            sess(now, outcome="ended", title="已結束", summary="未傳輸"),                    # not confirmed empty
        ]
        for s in keep:
            self.assertFalse(WEB.is_no_pending_session(s), s["status_title"])

    def test_cards_carry_empty_flag_and_toggle(self):
        now = time.time()
        h = WEB.session_cards_html([sess(now, title="無檔案待傳"), sess(now - 10, files=2, nbytes=MB, tdur=2)])
        self.assertEqual(len(re.findall(r"data-empty='1'", h)), 1)
        self.assertEqual(len(re.findall(r"data-empty='0'", h)), 1)
        head = WEB.connlog_head_html()
        self.assertIn("隱藏無待傳", head)
        self.assertIn("id='hide-empty'", head)


class DiagnosticsHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="diag-speed-http-")
        mk = lambda n: os.path.join(cls.tmp, n)
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=mk("state"), cam_root=mk("cam"))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path):
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path), timeout=10) as r:
            return r.status, r.read().decode("utf-8")

    def test_diagnostics_has_card_and_toggle_without_ips(self):
        code, body = self.get("/web/partial/diagnostics")
        self.assertEqual(code, 200)
        self.assertIn("傳輸速率統計", body)
        self.assertIn("id='ssid-speed'", body)
        self.assertIn("隱藏無待傳", body)
        code_sh, sh = self.get("/diagnostics")
        self.assertEqual(code_sh, 200)
        self.assertIn("diag.hideEmpty", sh)
        self.assertIn(".spd-card{", sh)
        self.assertNotIn("Traceback", body)
        self.assertIsNone(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", body.replace("127.0.0.1", "")))
        code, adv = self.get("/diagnostics?level=advanced")
        self.assertEqual(code, 200)

    def test_script_mode_defines_helpers_before_main(self):
        src = open(os.path.join(SERVER_ROOT, "app", "teslausb_web.py"), encoding="utf-8").read()
        main_at = src.index('\nif __name__ == "__main__":')
        for name in ("def ssid_speed_stats", "def ssid_speed_card_html", "def is_no_pending_session",
                     "def connlog_head_html", "SPEED_STATS_CSS =", "SPEED_STATS_JS =", "def session_speed_sample"):
            self.assertLess(src.index(name), main_at, name)
        r = subprocess.run([sys.executable, "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read())",
                            os.path.join(SERVER_ROOT, "app", "teslausb_web.py")], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
