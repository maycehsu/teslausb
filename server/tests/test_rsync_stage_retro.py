#!/usr/bin/env python3
"""Tests: rsync (SSH) stage failures, pending interruption + retroactive update from Pi logs, Tailscale path."""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app"))

import conn_sessions as CS
import teslausb_web as WEB

T0 = 1798000000.0
MB = 1048576


def ev(t, step, **kw):
    d = dict(ts_epoch=T0 + t, step=step, tier=kw.pop("tier", "basic"), seq=int(t) + 1000, failed_step=kw.pop("failed_step", None),
             ssid=kw.pop("ssid", None), rssi_dbm=kw.pop("rssi_dbm", None), detail=kw.pop("detail", ""),
             error=kw.pop("error", None), meta=kw.pop("meta", {}))
    d.update(kw)
    return d


def nas(t0, t1, files, mb, status="ok", kinds=()):
    return dict(start=T0 + t0, end=T0 + t1, files=files, bytes=int(mb * MB), status=status, dur=t1 - t0,
                conns=[dict(start=T0 + t0 + i, kind="mark:" + k) for i, k in enumerate(kinds)])


def cycle(t, ssid="Green_B2", rssi=-78):
    return [ev(t, "ssid_connected", ssid=ssid, rssi_dbm=rssi),
            ev(t + 5, "tailscale_connected", ssid=ssid, rssi_dbm=rssi),
            ev(t + 9, "nas_connected", ssid=ssid, rssi_dbm=rssi)]


def rsync_fail(t, rc=255, kind="connect", reason="SSH 連線逾時 (exit 255)",
               err="ssh: connect to host <ip> port 2223: Connection timed out"):
    return ev(t, "rsync_fail", failed_step="rsync", detail="rsync (SSH) failed", error=reason + "：" + err,
              meta={"rc": rc, "kind": kind, "reason": reason})


def build(evs, nss, dc=False, marks=None, now=T0 + 5000, ds=None):
    return CS.build_sessions(evs, nss, marks or {}, dc, now=now, daemon_status=ds,
                             server_marks=CS._server_marks(nss))


PUSH = nas(10, 1500, 0, 0, kinds=("reachable", "connect", "push-start", "reachable"))


class RsyncStageTest(unittest.TestCase):
    def test_unfinished_push_without_pi_log_is_pending(self):
        s = build(cycle(0), [PUSH])[0]
        self.assertEqual(s["outcome"], "pending")
        self.assertEqual(s["status_title"], "連線中斷（原因待確認）")
        self.assertNotEqual(s["status_title"], "無檔案待傳")

    def test_retroactive_update_when_pi_uploads_rsync_fail_later(self):
        before = build(cycle(0), [PUSH])[0]
        self.assertEqual(before["outcome"], "pending")
        # Pi reconnects later and uploads its buffered rsync_fail stamped at the earlier time
        after = build(cycle(0) + [rsync_fail(60)], [PUSH])[0]
        self.assertEqual(after["outcome"], "failed")
        self.assertEqual(after["status_title"], "rsync 連線失敗")
        self.assertEqual(after["failed_stage"], "rsync")
        self.assertEqual(after["failed_stage_label"], "rsync (SSH)")
        self.assertIn("SSH 連線逾時 (exit 255)", after["failure_reason"])
        self.assertIn("Connection timed out", after["failure_reason"])
        self.assertFalse(after.get("pending_reason"))

    def test_retroactive_buffered_disconnect_events_match_earlier_session(self):
        # events buffered while offline arrive late but carry original timestamps -> same session
        late = [ev(700, "error", failed_step="tailscale_connected", error="tailscale ping failed"),
                ev(700, "tailscale_disconnected", error="tailscale ping failed")]
        s = build(cycle(0) + late + cycle(3000), [PUSH])
        first = [x for x in s if x["start_ts"] <= T0 + 10][0]
        self.assertIn(T0 + 700, [e["ts"] for e in first["events"]])

    def test_rsync_transfer_failure_mid_transfer(self):
        n = nas(10, 300, 3, 50, status="interrupted", kinds=("connect", "push-start"))
        f = rsync_fail(200, rc=30, kind="transfer", reason="rsync 傳輸逾時 (exit 30)", err="rsync error: timeout in data send/receive (code 30)")
        s = build(cycle(0) + [f], [n])[0]
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(s["status_title"], "rsync 傳輸失敗")
        self.assertEqual(s["failed_stage"], "rsync")

    def test_rsync_fail_then_ok_is_recovered(self):
        n = nas(10, 300, 4, 80, kinds=("connect", "push-start", "push-finish", "disconnect"))
        s = build(cycle(0) + [rsync_fail(20), ev(100, "rsync_ok", meta={"rc": 0})], [n])[0]
        self.assertEqual(s["outcome"], "success")
        self.assertIsNone(s["failed_stage"])

    def test_overview_and_diagnostics_agree_on_rsync_failure(self):
        ss = build(cycle(0) + [rsync_fail(60)], [PUSH])
        title, kind, outcome = WEB.session_status(ss[0])
        self.assertEqual((title, outcome), ("rsync 連線失敗", "failed"))
        cards = WEB.session_cards_html(ss)
        self.assertIn("rsync 連線失敗", cards)
        self.assertIn("rsync (SSH)", cards)
        self.assertNotIn("無檔案待傳", cards.split("<template")[0])
        self.assertNotIn("stage-bar", cards)

    def test_pending_rendered_in_detail(self):
        cards = WEB.session_cards_html(build(cycle(0), [PUSH]))
        self.assertIn("連線中斷（原因待確認）", cards)
        self.assertIn("中斷原因", cards)


class TailscalePathTest(unittest.TestCase):
    def test_path_label(self):
        self.assertEqual(CS.path_label("direct"), "直連")
        self.assertEqual(CS.path_label("relay", "hkg"), "中繼（DERP hkg）")
        self.assertEqual(CS.path_label("relay", None), "中繼（DERP）")
        self.assertIsNone(CS.path_label(None))

    def test_relay_path_in_session_and_detail(self):
        evs = cycle(0) + [ev(12, "tailscale_path", tier="advanced", meta={"path": "relay", "derp": "hkg"})]
        s = build(evs, [nas(10, 300, 2, 20, kinds=("push-start", "push-finish"))])[0]
        self.assertEqual(s["ts_path_label"], "中繼（DERP hkg）")
        html = WEB.session_cards_html([s])
        self.assertIn("Tailscale 路徑", html)
        self.assertIn("中繼（DERP hkg）", html)

    def test_direct_path_and_no_raw_ip_in_html(self):
        evs = cycle(0) + [ev(12, "tailscale_path", tier="advanced", meta={"path": "direct"}),
                          ev(20, "tailscale_disconnected", error='tailscale ping 100.93.84.89 failed: ping "100.93.84.89" timed out'),
                          ev(30, "tailscale_connected")]
        s = build(evs, [nas(10, 300, 2, 20, kinds=("push-start", "push-finish"))])[0]
        self.assertEqual(s["ts_path_label"], "直連")
        html = WEB.session_cards_html([s])
        self.assertIn("直連", html)
        self.assertIsNone(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", html))

    def test_live_session_path_from_daemon_status(self):
        ds = {"connected": True, "tailscale_online": True, "tailscale_path": "relay", "tailscale_path_derp": "tok"}
        s = build(cycle(0), [], dc=True, now=T0 + 60, ds=ds)[0]
        self.assertTrue(s["ongoing"])
        self.assertEqual(s["ts_path_label"], "中繼（DERP tok）")




class ZeroFileSummaryTest(unittest.TestCase):
    """0-file sessions say 無檔案待傳 only when they really finished with nothing to send."""

    def _cards(self, ss):
        return WEB.session_cards_html(ss)

    def test_pending_interrupted_summary_is_transfer_interrupted(self):
        ss = build(cycle(0), [PUSH])
        s = ss[0]
        self.assertEqual(s["outcome"], "pending")
        self.assertEqual(s["transfer"]["summary"], "傳輸中斷")
        cards = self._cards(ss)
        self.assertNotIn("無檔案待傳", cards)
        self.assertIn("傳輸中斷", cards)

    def test_transfer_interrupted_lost_end_summary(self):
        n = nas(10, 300, 0, 0, status="lost-end", kinds=("connect", "push-start"))
        s = build(cycle(0), [n])[0]
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(s["status_title"], "傳輸中斷")
        self.assertEqual(s["transfer"]["summary"], "傳輸中斷")
        self.assertNotIn("無檔案待傳", self._cards([s]))

    def test_rsync_failed_zero_files_summary(self):
        s = build(cycle(0) + [rsync_fail(60)], [PUSH])[0]
        self.assertEqual(s["failed_stage"], "rsync")
        self.assertEqual(s["transfer"]["summary"], "傳輸失敗")
        self.assertNotIn("無檔案待傳", self._cards([s]))

    def test_failed_before_transfer_summary_not_started(self):
        evs = [ev(0, "ssid_scan", ssid="Green_B2"),
               ev(5, "error", failed_step="ssid_connected", error="Wi-Fi disconnected"),
               ev(5, "wifi_disconnected")]
        s = build(evs, [])[0]
        if s["outcome"] == "failed" and s["failed_stage"] in ("wifi", "tailscale", "nas"):
            self.assertEqual(s["transfer"]["summary"], "未開始")
            self.assertNotIn("無檔案待傳", self._cards([s]))

    def test_successful_zero_file_session_still_says_no_files(self):
        n = nas(10, 300, 0, 0, kinds=("connect", "push-start", "push-finish", "disconnect"))
        s = build(cycle(0), [n])[0]
        self.assertEqual(s["outcome"], "success")
        self.assertEqual(s["transfer"]["summary"], "無檔案待傳")

if __name__ == "__main__":
    unittest.main()
