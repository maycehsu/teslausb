#!/usr/bin/env python3
"""Session card face metrics on /diagnostics (傳輸檔案 / 完成度 / 傳輸速率, no failure log on the card),
「隱藏無待傳」 ON by default and time range 「今天」 by default."""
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
import ui_shell as UI  # noqa: E402

MB = 1048576
REASON = "rsync 失敗 (exit 23)：rsync error: some files/attrs were not transferred (code 23) at main.c(1394)"


def sess(start, files=0, nbytes=0, planned=None, done=None, avg_bps=None, outcome="success",
         title="傳輸完成", summary=None, ongoing=False, span="done", failed=False):
    tr = {"files": files, "bytes": nbytes, "avg_bps": avg_bps,
          "summary": summary if summary is not None else ("已傳 %d 檔" % files if files else "無檔案待傳"),
          "state": "files" if files else "none"}
    if planned is not None:
        tr.update(planned_files=planned, planned_done_files=done if done is not None else files, planned_bytes=0)
    s = {"start_ts": start, "end_ts": start + 600, "last_ts": start + 600, "duration_sec": 600,
         "ongoing": ongoing, "outcome": outcome, "status_title": title,
         "status_kind": "bad" if failed else "ok", "wifi": {"ssid": "Green_B2", "rssi_dbm": -70},
         "transfer": tr, "transfer_duration_sec": 300 if span not in (None, "none") else None,
         "transfer_start_ts": start + 10 if span not in (None, "none") else None,
         "transfer_span_state": span, "events": []}
    if failed:
        s.update(failed_stage="rsync", failed_stage_label="rsync (SSH)", failure_reason=REASON)
    return s


def face_and_detail(h):
    face, _, detail = h.partition("<template class='dtpl'>")
    return face, detail


def metrics(face):
    return re.findall("<div class='sm-v[^']*'>([^<]*)</div><div class='sm-l'>([^<]*)</div>", face.split("<div class='sc-metrics'>",1)[1])


class CardMetricsTest(unittest.TestCase):
    def test_labels(self):
        f, _ = face_and_detail(WEB.session_cards_html([sess(time.time(), files=15, nbytes=400 * MB, planned=15, avg_bps=2 * MB)]))
        self.assertEqual([lab for _, lab in metrics(f)], ["傳輸檔案", "完成度", "傳輸速率"])

    def test_completed_transfer(self):
        f, _ = face_and_detail(WEB.session_cards_html([sess(time.time(), files=15, nbytes=400 * MB, planned=15, avg_bps=2 * MB)]))
        self.assertEqual([v for v, _ in metrics(f)], ["15 / 15 檔", "100%", "2.0 MB/s"])

    def test_failed_partial_transfer_shows_metrics_not_log(self):
        s = sess(time.time(), files=7, nbytes=300 * MB, planned=69, done=7, avg_bps=0.14 * MB,
                 outcome="failed", title="Server 連線失敗", failed=True)
        f, d = face_and_detail(WEB.session_cards_html([s]))
        self.assertEqual([v for v, _ in metrics(f)], ["7 / 69 檔", "10%", "143 KB/s"])
        self.assertNotIn("rc-fail", f)
        self.assertNotIn("exit 23", f)
        self.assertNotIn("main.c", f)
        self.assertIn("Server 連線失敗", f)
        # full failure reason stays in the detail view
        self.assertIn("失敗原因", d)
        self.assertIn("exit 23", d)

    def test_failed_before_any_file_with_plan(self):
        s = sess(time.time(), files=0, planned=69, done=0, outcome="failed", title="傳輸中斷",
                 summary="傳輸中斷", failed=True, span="failed")
        f, _ = face_and_detail(WEB.session_cards_html([s]))
        self.assertEqual([v for v, _ in metrics(f)], ["0 / 69 檔", "0%", "—"])

    def test_no_plan_success_and_no_pending(self):
        f, _ = face_and_detail(WEB.session_cards_html([sess(time.time(), files=5, nbytes=100 * MB, avg_bps=MB)]))
        self.assertEqual([v for v, _ in metrics(f)], ["5 檔", "100%", "1.0 MB/s"])
        f, _ = face_and_detail(WEB.session_cards_html([sess(time.time(), title="無檔案待傳", span="none")]))
        self.assertEqual([v for v, _ in metrics(f)], ["0 檔", "—", "—"])

    def test_card_face_has_no_old_footer_and_keeps_timeline_bar(self):
        f, _ = face_and_detail(WEB.session_cards_html([sess(time.time(), files=5, nbytes=100 * MB)]))
        self.assertNotIn("class='rc-stats'", f)
        self.assertNotIn("rc-fail", f)
        self.assertIn("class='tlbar'", f)
        self.assertIn("data-detail='session'", f)
        self.assertNotIn("pipe4", f)

    def test_speed_falls_back_to_bytes_over_transfer_span(self):
        s = sess(time.time(), files=5, nbytes=300 * MB, avg_bps=None)
        s["transfer_duration_sec"] = 300
        self.assertEqual(WEB._card_speed_txt(s), "1.0 MB/s")


class DefaultsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="diag-defaults-")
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

    def test_hide_empty_defaults_on(self):
        head = WEB.connlog_head_html()
        self.assertIn("class='hide-empty-chip on' id='hide-empty' aria-pressed='true'", head)
        self.assertIn("var hide=true", WEB.SPEED_STATS_JS)
        self.assertIn("if(sv==='0') hide=false", WEB.SPEED_STATS_JS)  # saved "off" preference still respected
        self.assertIn("hide-empty", WEB.SPEED_STATS_JS)

    def test_range_defaults_today(self):
        code, body = self.get("/web/partial/diagnostics")
        self.assertEqual(code, 200)
        self.assertIn("<button type='button' class='on' data-filter='today'>今天</button>", body)
        self.assertNotIn("class='on' data-filter='all'", body)
        self.assertIn("applyFilter('today');", UI.SHELL_JS)
        self.assertIn("range='today'", WEB.SPEED_STATS_JS)
        self.assertIn("class='hide-empty-chip on'", body)


if __name__ == "__main__":
    unittest.main()

