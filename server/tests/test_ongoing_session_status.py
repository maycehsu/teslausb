#!/usr/bin/env python3
"""An ongoing connection session must never show 傳輸完成 / 無檔案待傳 while it is still live.

Live case 12/23 20:51: a Server heartbeat timeout (nas_disconnected) at 20:51:55 was followed by
「連上 Server」 at 20:52:18 and the upload kept running, but the session was treated as ended and the
diagnostics card, 最近活動 and 最近一次同步 all said 傳輸完成 (已傳 3 檔).
"""
import html
import os
import re
import sys
import time
import unittest
from unittest import mock

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import teslausb_web as WEB  # noqa: E402
import conn_sessions as CS  # noqa: E402
from test_pwa_dashboard import PwaDashboardTest  # noqa: E402

MB = 1048576


def ev(t0, dt, step, **kw):
    d = dict(ts_epoch=t0 + dt, step=step, tier="basic", seq=int(dt * 10), failed_step=None, ssid=None,
             rssi_dbm=kw.pop("rssi_dbm", -73), detail="", error=None, meta={})
    d.update(kw)
    return d


def live_case(t0, files=3, status="running", recovered=True):
    evs = [ev(t0, 0, "nas_connected"),
           ev(t0, 23, "error", failed_step="nas_connected", error="<urlopen error timed out>"),
           ev(t0, 23, "nas_disconnected", error="<urlopen error timed out>")]
    if recovered:
        evs.append(ev(t0, 46, "nas_connected"))
    evs.append(ev(t0, 57, "rsync_start", rssi_dbm=None))
    nas = [dict(start=t0, end=t0 + 240, files=files, bytes=files * 60 * MB, status=status, sb=0, sms=0)]
    return evs, nas


def _txt(x):
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<svg.*?</svg>", "", x, flags=re.S)))).strip()


class OngoingSessionStatusTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.t0 = self.now - 250

    def build(self, **kw):
        evs, nas = live_case(self.t0, **kw)
        return CS.build_sessions(evs, nas, {}, True, now=self.now,
                                 daemon_status=dict(connected=True, upload_state="uploading", current_ssid="Green_B2"))

    def test_recovered_server_disconnect_keeps_running_transfer_live(self):
        s = self.build()[0]
        self.assertTrue(s["ongoing"])
        self.assertIsNone(s["end_ts"])
        self.assertEqual(s["status_title"], "傳輸中")
        self.assertEqual(s["outcome"], "live")
        self.assertEqual(s["rsync"]["status"], "running")

    def test_ongoing_transfer_before_first_file_is_not_no_files(self):
        s = self.build(files=0)[0]
        self.assertTrue(s["ongoing"])
        self.assertEqual(s["status_title"], "傳輸中")

    def test_online_idle_session_after_recovered_disconnect_is_connected(self):
        s = self.build(files=3, status="ok")[0]
        # daemon says uploading -> still transferring
        self.assertEqual(s["status_title"], "傳輸中")
        evs, nas = live_case(self.t0, files=3, status="ok")
        s = CS.build_sessions(evs, nas, {}, True, now=self.now, daemon_status=dict(connected=True, upload_state="idle"))[0]
        self.assertTrue(s["ongoing"])
        self.assertEqual(s["status_title"], "連線中")

    def test_unrecovered_disconnect_with_running_transfer_is_live(self):
        s = self.build(recovered=False)[0]
        self.assertTrue(s["ongoing"])
        self.assertEqual(s["status_title"], "傳輸中")

    def test_daemon_offline_is_not_ongoing(self):
        evs, nas = live_case(self.t0, status="lost-end")
        s = CS.build_sessions(evs, nas, {}, False, now=self.now + 4000)[0]
        self.assertFalse(s["ongoing"])
        self.assertNotIn(s["status_title"], ("傳輸中", "連線中", "傳輸完成"))


class OngoingSessionPagesTest(PwaDashboardTest):
    def test_diagnostics_and_overview_show_transferring(self):
        now = time.time()
        evs, nas = live_case(now - 250)
        sessions = CS.build_sessions(evs, nas, {}, True, now=now,
                                     daemon_status=dict(connected=True, upload_state="uploading"))
        with mock.patch.object(WEB, "_sessions_safe", return_value=sessions),                 mock.patch.object(CS, "collect", return_value=sessions):
            ov = self.req("GET", "/web/partial/overview")[2].decode()
            dg = self.req("GET", "/web/partial/diagnostics")[2].decode()
        card = [c for c in re.split(r"(?=<div class='scard[ '])", dg) if c.startswith("<div class='scard ") or c.startswith("<div class='scard'")][0]
        title = html.unescape(re.search(r"<div class='rc-title'>(.*?)</div>", card, re.S).group(1))
        self.assertEqual(title, "傳輸中")
        self.assertIn("– 現在", _txt(card))
        # the last split chunk runs on into the page help text, which mentions 傳輸完成
        body = _txt(card.split("說明", 1)[0].split("<script", 1)[0])
        self.assertNotIn("傳輸完成", body)
        self.assertIn("rsync (SSH) 傳輸中", body)
        self.assertIn("傳輸中", _txt(card.split("<template", 1)[1]) if "<template" in card else "傳輸中")
        mini = re.findall(r"<a class='mini'[^>]*>.*?</a>", ov, re.S)[0]
        self.assertEqual(html.unescape(re.search(r"<div class='ms [^']*'>(.*?)</div>", mini, re.S).group(1)), "傳輸中")
        shorts = [_txt(a) for a in re.findall(r"<a class='short'.*?</a>", ov, re.S)]
        sync = [x for x in shorts if "最近一次同步" in x][0]
        self.assertIn("傳輸中", sync)
        self.assertNotIn("傳輸完成", sync)


if __name__ == "__main__":
    unittest.main()
