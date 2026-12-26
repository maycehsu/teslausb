
#!/usr/bin/env python3
"""Overview 最近活動 / 最近一次同步 must show the same overall status as the diagnostics 連線階段紀錄 cards."""
import html
import os
import re
import sys
import unittest
from unittest import mock

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import teslausb_web as WEB  # noqa: E402
from test_pwa_dashboard import PwaDashboardTest  # noqa: E402


def _sess(i, end_reason, end_kind, title, kind, outcome, summary="無檔案待傳", files=0):
    t0 = 1798000000 - i * 3600
    return dict(id="s%d" % t0, start_ts=t0, end_ts=t0 + 600, last_ts=t0 + 600, duration_sec=600, ongoing=outcome == "live",
                wifi=dict(status="ok", ssid="Green_B2", rssi_dbm=-74), tailscale=dict(status="ok"), nas=dict(status="ok"),
                transfer=dict(summary=summary, files=files, bytes=files * 1048576, state="files" if files else "none",
                              avg_bps=None),
                end_reason=end_reason, end_reason_kind=end_kind, status_title=title, status_kind=kind, outcome=outcome,
                failed_stage="wifi" if outcome == "failed" else None,
                failed_stage_label="Wi-Fi" if outcome == "failed" else None,
                failure_reason="Wi-Fi 未能連上或中途斷線" if outcome == "failed" else None, events=[])


SESSIONS = [
    # live record of 12/23 18:03-18:30: legacy end reason says Tailscale problem, overall result is success
    _sess(0, "Tailscale 問題", "bad", "無檔案待傳", "ok", "success"),
    _sess(1, "Pi 休眠／斷電", "warn", "Wi-Fi 連線失敗", "warn", "failed", summary="未開始"),
    _sess(2, "同步完成", "ok", "傳輸完成", "ok", "success", summary="已傳 3 檔 · 3.0 MB", files=3),
]


def _txt(x):
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<svg.*?</svg>", "", x, flags=re.S)))).strip()


class OverviewDiagnosticsSyncTest(PwaDashboardTest):
    def test_recent_activity_uses_same_status_as_session_cards(self):
        with mock.patch.object(WEB, "_sessions_safe", return_value=SESSIONS):
            ov = self.req("GET", "/web/partial/overview")[2].decode()
            dg = self.req("GET", "/web/partial/diagnostics")[2].decode()
        minis = re.findall(r"<a class='mini'[^>]*>.*?</a>", ov, re.S)
        cards = [c for c in re.split(r"(?=<div class='scard)", dg) if c.startswith("<div class='scard'")]
        # 最近活動 hides 無檔案待傳 sessions (same rule as /diagnostics 隱藏無待傳)
        shown = [s for s in SESSIONS if not WEB.is_no_pending_session(s)]
        self.assertEqual(len(minis), len(shown))
        self.assertLess(len(shown), len(SESSIONS))
        self.assertGreaterEqual(len(cards), len(SESSIONS))
        cards = [c for s, c in zip(SESSIONS, cards) if s in shown]
        for s, mini, card in zip(shown, minis, cards):
            m_status = re.search(r"<div class='ms ([^']*)'>(.*?)</div>", mini, re.S)
            c_title = re.search(r"<div class='rc-title'>(.*?)</div>", card, re.S)
            self.assertEqual(html.unescape(m_status.group(2)), html.unescape(c_title.group(1)))
            self.assertEqual(m_status.group(1), s["status_kind"])
            self.assertEqual(html.unescape(m_status.group(2)), s["status_title"])
            self.assertIn("data-outcome='%s'" % s["outcome"], mini)
            self.assertIn("data-outcome='%s'" % s["outcome"], card)
        recent = ov.split("最近活動", 1)[1].split("spark-card", 1)[0]
        self.assertNotIn("Tailscale 問題", recent)

    def test_latest_sync_shortcut_uses_overall_status(self):
        with mock.patch.object(WEB, "_sessions_safe", return_value=SESSIONS):
            ov = self.req("GET", "/web/partial/overview")[2].decode()
        shorts = [_txt(a) for a in re.findall(r"<a class='short'.*?</a>", ov, re.S)]
        sync = [x for x in shorts if "最近一次同步" in x]
        self.assertEqual(len(sync), 1)
        self.assertIn("無檔案待傳", sync[0])
        self.assertNotIn("Tailscale 問題", sync[0])

    def test_session_status_falls_back_to_end_reason(self):
        self.assertEqual(WEB.session_status(dict(end_reason="同步完成", end_reason_kind="ok")), ("同步完成", "ok", "ended"))
        self.assertEqual(WEB.session_status(dict(ongoing=True)), ("已結束", "off", "live"))


if __name__ == "__main__":
    unittest.main()
