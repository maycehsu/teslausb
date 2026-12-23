#!/usr/bin/env python3
"""The live 「傳輸中」 card (overview + SSE/polling updates), the /fragment/live panel and ongoing session cards show the file count."""
import html
import json
import os
import re
import sys
import unittest
from unittest import mock

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import teslausb_web as WEB  # noqa: E402
import conn_sessions as CS  # noqa: E402


def _live(planned=69, done=3, state="running"):
    v = dict(state=state, session_start=1798026174, connections=1, failed_connections=0, rate_MBps=0.19, rate_last_MBps=0.2,
             avg_MBps=0.13, last_data_at=1798026600, interrupted_at=None, detected_at=None,
             current=dict(name="SavedClips/e/a-front.mp4", bytes=1000, size=4000, pct=25.0, kind="N", resumable=False),
             retimed_files=0, stale_partials=dict(files=0, bytes=0), planned_files=None, planned_bytes=None,
             done_files=done, done_bytes=done * 40 * 1048576)
    if planned is not None:
        v.update(planned_files=planned, planned_bytes=3000 * 1048576, remaining_files=planned - done,
                 remaining_bytes=0, planned_clips=11, done_clips=0, remaining_clips=11, planned_events=1, done_events=0,
                 remaining_events=1, planned_loose=0, done_loose=0, remaining_loose=0, done_pct_bytes=4.0,
                 remaining_to_send_bytes=0, inflight_bytes=1000, pct_files=4.0, pct_bytes=4.3)
    return v


def _txt(x):
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", x))).strip()


def _sess(ongoing=True, files=3, planned=None, planned_done=None, summary=None):
    t0 = 1798026174
    tr = dict(summary=summary or ("已傳 %d 檔 · 120.0 MB" % files if files else "傳輸中"), files=files,
              bytes=files * 40 * 1048576, state="files" if files else "none", avg_bps=131072)
    if planned is not None:
        tr["planned_files"] = planned
        if planned_done is not None:
            tr["planned_done_files"] = planned_done
    return dict(id="s%d" % t0, start_ts=t0, end_ts=None if ongoing else t0 + 600, last_ts=t0 + 600, duration_sec=600,
                ongoing=ongoing, wifi=dict(status="ok", ssid="Green_B2", rssi_dbm=-74), tailscale=dict(status="ok"),
                nas=dict(status="ok"), transfer=tr, end_reason="連線中" if ongoing else "同步完成",
                end_reason_kind="ok", status_title="連線中" if ongoing else "傳輸完成", status_kind="ok",
                outcome="live" if ongoing else "success", failed_stage=None, failed_stage_label=None,
                failure_reason=None, events=[])


class LiveFileCountTest(unittest.TestCase):
    data = {"sessions": []}

    def test_card_with_plan_shows_done_over_total(self):
        out = _txt(WEB.live_card(_live(69, 3), self.data))
        self.assertIn("傳輸中", out)
        self.assertIn("已傳 3 / 69 檔", out)
        self.assertIn("MB/s", out)            # speed / bytes info kept
        self.assertIn("個事件", out)

    def test_card_without_plan_shows_done_only(self):
        out = _txt(WEB.live_card(_live(None, 4), self.data))
        self.assertIn("已傳 4 檔", out)
        self.assertNotIn("/ 0 檔", out)
        self.assertNotIn("0 / 0", out)

    def test_card_with_empty_plan_never_shows_zero_over_zero(self):
        out = _txt(WEB.live_card(_live(0, 0), self.data))
        self.assertIn("已傳 0 檔", out)
        self.assertNotIn("0 / 0", out)

    def test_card_stalled_and_interrupted_keep_count(self):
        for st in ("stalled", "interrupted"):
            self.assertIn("已傳 3 / 69 檔", _txt(WEB.live_card(_live(69, 3, st), self.data)))

    def test_live_panel_fragment(self):
        self.assertIn("已傳 3 / 69 檔", _txt(WEB.live_panel(_live(69, 3))))
        self.assertIn("已傳 2 檔", _txt(WEB.live_panel(_live(None, 2))))

    def test_sse_payload_matches_server_html(self):
        v = _live(69, 5)
        data = {"live": v, "sessions": []}
        with mock.patch.object(WEB, "build", return_value=data):
            p = json.loads(WEB.live_payload(None))
        self.assertEqual(p["html_overview"], WEB.live_card(v, data))
        self.assertEqual(p["html"], WEB.live_panel(v))
        self.assertIn("已傳 5 / 69 檔", _txt(p["html_overview"]))
        self.assertIn("已傳 5 / 69 檔", _txt(p["html"]))
        self.assertIn("livepanel", WEB.JS)
        self.assertIn("html_overview", WEB.JS)

    def test_ongoing_session_cards_show_plan_total(self):
        s = _sess(True, 3, planned=69, planned_done=3)
        self.assertIn("已傳 3 / 69 檔 · 120.0 MB", _txt(WEB.session_cards_html([s])))
        ov = WEB.overview_html.__doc__  # noqa: F841
        self.assertEqual(WEB._session_files_txt(s), "已傳 3 / 69 檔 · 120.0 MB")

    def test_ongoing_session_without_files_yet(self):
        s = _sess(True, 0, planned=69, planned_done=0, summary="傳輸中")
        self.assertEqual(WEB._session_files_txt(s), "傳輸中 · 已傳 0 / 69 檔")

    def test_finished_or_unplanned_sessions_unchanged(self):
        self.assertEqual(WEB._session_files_txt(_sess(False, 3, planned=69, planned_done=3)), "已傳 3 檔 · 120.0 MB")
        self.assertEqual(WEB._session_files_txt(_sess(True, 3)), "已傳 3 檔 · 120.0 MB")
        self.assertEqual(WEB._session_files_txt(_sess(True, 3, planned=0)), "已傳 3 檔 · 120.0 MB")

    def test_conn_sessions_carry_plan(self):
        now = 1798026600.0
        nas = [dict(start=1798026174, end=now, files=3, bytes=1000, status="running", sb=0, sms=0,
                    plan=dict(files=69, bytes=3000, done_files=3))]
        out = CS.build_sessions([], nas, {}, True, now=now)
        self.assertTrue(out)
        self.assertEqual(out[0]["transfer"].get("planned_files"), 69)
        self.assertEqual(out[0]["transfer"].get("planned_done_files"), 3)


if __name__ == "__main__":
    unittest.main()
