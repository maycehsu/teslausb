#!/usr/bin/env python3
"""連線詳情 refinements: idle Wi-Fi drop is not a failure, short disconnect reason with
confirmed/estimated styling, and aligned stage timeline bars."""
import os
import re
import sys
import time
import unittest

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import conn_sessions as CS  # noqa: E402
import teslausb_web as WEB  # noqa: E402

M = 60
MB = 1048576


def ev(t, step, **kw):
    d = dict(ts_epoch=t, step=step, tier="basic", seq=int(t) % 1000000, failed_step=None, ssid=None,
             rssi_dbm=None, detail="", error=None, meta={})
    d.update(kw)
    return d


def idle_wifi_drop(t0):
    """Like the real 12/24 14:20 session: connected to Green_B2, Server heartbeat lost, Wi-Fi dropped, nothing to send."""
    return [
        ev(t0, "ssid_connected", ssid="Green_B2", rssi_dbm=-90),
        ev(t0 + 24, "error", failed_step="nas_connected", error="<urlopen error timed out>",
           detail="NAS server heartbeat failed", rssi_dbm=-92),
        ev(t0 + 24, "nas_disconnected", error="<urlopen error timed out>",
           detail="NAS disconnected while Wi-Fi and Tailscale still connected: <urlopen error timed out>"),
        ev(t0 + 56, "ssid_scan"),
        ev(t0 + 56, "error", failed_step="ssid_connected", error="Wi-Fi disconnected (was Green_B2)",
           detail="Wi-Fi disconnected (was Green_B2)", ssid="Green_B2"),
        ev(t0 + 56, "wifi_disconnected", ssid="Green_B2", rssi_dbm=-92,
           detail="Wi-Fi disconnected (was Green_B2, last -92 dBm)"),
    ]


class IdleWifiDropTest(unittest.TestCase):
    def setUp(self):
        self.t0 = time.time() - 5 * 3600

    def test_wifi_drop_without_transfer_and_without_plan_stays_failure(self):
        # Since explicit pending-list reporting: without a plan from the Pi the Server cannot say
        # "nothing to send", so a failure before the pending list stays a failure with its reason.
        t0 = self.t0
        ss = CS.build_sessions(idle_wifi_drop(t0), [], {}, False, now=t0 + 3600, daemon_status={"connected": False})
        s = ss[0]
        self.assertEqual(s["outcome"], "failed")
        self.assertFalse(s.get("wifi_drop_idle"))
        h = WEB.session_cards_html(ss)
        self.assertIn("失敗原因", h)
        self.assertFalse(WEB.is_no_pending_session(s))
        self.assertIn("data-empty='0'", h)

    def test_wifi_drop_after_explicit_zero_plan_is_not_failure(self):
        t0 = self.t0
        plans = [dict(id="p0", received=int(t0 + 10), created=int(t0 + 10), files=[])]
        ss = CS.build_sessions(idle_wifi_drop(t0), [], {}, False, now=t0 + 3600, daemon_status={"connected": False},
                               plans=plans)
        s = ss[0]
        self.assertNotEqual(s["outcome"], "failed")
        self.assertEqual(s["status_title"], "無檔案待傳")
        self.assertTrue(WEB.is_no_pending_session(s))

    def test_wifi_never_connected_stays_failure(self):
        evs = [ev(self.t0, "ssid_scan", ssid="B2-8", rssi_dbm=-80),
               ev(self.t0 + 10, "error", failed_step="ssid_connected", error="Wi-Fi association failed",
                  detail="Wi-Fi not connected")]
        s = CS.build_sessions(evs, [], {}, False, now=self.t0 + 9000)[0]
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(s["status_title"], "Wi-Fi 連線失敗")

    def test_wifi_drop_during_transfer_stays_failure(self):
        t0 = self.t0
        evs = [ev(t0, "ssid_connected", ssid="Green_B2"), ev(t0 + 5, "nas_connected"), ev(t0 + 20, "rsync_start"),
               ev(t0 + 10 * M, "wifi_disconnected", ssid="Green_B2", detail="Wi-Fi disconnected (was Green_B2)")]
        nas = [dict(start=t0 + 20, end=t0 + 10 * M, files=3, bytes=50 * MB, status="interrupted")]
        s = CS.build_sessions(evs, nas, {}, False, now=t0 + 3600)[0]
        self.assertEqual(s["outcome"], "failed")

    def test_rsync_failure_without_files_stays_failure(self):
        t0 = self.t0
        evs = [ev(t0, "ssid_connected", ssid="Green_B2"), ev(t0 + 5, "nas_connected"), ev(t0 + 20, "rsync_start"),
               ev(t0 + 60, "rsync_fail", meta={"rc": 10, "kind": "connect"}, error="SSH 連線中斷 (exit 10)"),
               ev(t0 + 120, "wifi_disconnected", ssid="Green_B2")]
        s = CS.build_sessions(evs, [], {}, False, now=t0 + 3600)[0]
        self.assertEqual(s["outcome"], "failed")


class DisconnectLabelTest(unittest.TestCase):
    def base(self, **kw):
        s = dict(disconnect_ts=time.time() - 600, wifi_ongoing=False)
        s.update(kw)
        return s

    def test_confirmed_short_label(self):
        s = self.base(disconnect_reason_code="wifi", disconnect_confirmed=True, disconnect_source="pi",
                      disconnect_detail="Wi-Fi disconnected (was Green_B2, last -92 dBm)", disconnect_backfilled=True)
        h = WEB.disconnect_html(s)
        self.assertIn("class='disc-ok'", h)
        self.assertIn(">Wi-Fi 斷線</span>", h)
        for bad in ("Wi-Fi disconnected", "Pi 紀錄確認", "重連後回補", "離開範圍", "disc-est"):
            self.assertNotIn(bad, h)
        self.assertNotIn("Pi 紀錄確認", WEB.disconnect_txt(s))

    def test_estimated_italic_label(self):
        s = self.base(disconnect_reason_code="inferred_idle", disconnect_confirmed=False, disconnect_source="server")
        h = WEB.disconnect_html(s)
        self.assertIn("class='disc-est'", h)
        self.assertIn(">離線</span>", h)
        self.assertNotIn("推估）", h)
        self.assertTrue(WEB.disconnect_txt(s).endswith("· 離線"))

    def test_power_loss_short(self):
        s = self.base(disconnect_reason_code="power_loss", disconnect_confirmed=True)
        self.assertTrue(WEB.disconnect_txt(s).endswith("· 斷電重開"))

    def test_css_styles(self):
        import ui_shell as UI
        css = "".join(v for k, v in vars(UI).items() if isinstance(v, str) and ".disc-est" in v)
        self.assertRegex(css, r"\.disc-est\{[^}]*font-style:italic")
        self.assertRegex(css, r"\.disc-ok\{[^}]*font-style:normal")


class StageTimelineTest(unittest.TestCase):
    def setUp(self):
        self.t0 = time.time() - 5 * 3600

    def test_idle_drop_timeline(self):
        t0 = self.t0
        s = CS.build_sessions(idle_wifi_drop(t0), [], {}, False, now=t0 + 3600)[0]
        sp = s["stage_spans"]
        self.assertEqual(len(sp["wifi"]["segments"]), 1)
        self.assertAlmostEqual(sp["wifi"]["segments"][0][1], t0 + 56, delta=1)
        self.assertEqual(len(sp["tailscale"]["segments"]), 1)
        self.assertAlmostEqual(sp["server"]["segments"][0][1], t0 + 24, delta=1)
        self.assertEqual(sp["rsync"]["segments"], [])
        h = WEB.stage_timeline_html(s)
        self.assertIn("連線時間軸", h)
        for name in ("Wi-Fi", "Tailscale", "Server", "rsync 傳輸"):
            self.assertIn("<div class='stg-name'>%s</div>" % name, h)
        self.assertIn("left:0.00%;width:100.00%", h)          # Wi-Fi spans the whole axis
        self.assertRegex(h, r"st-server' style='left:0\.00%;width:4[0-9]\.\d\d%'")
        self.assertIn("未傳輸", h)
        self.assertIn("stg-ticks", h)

    def test_transfer_session_timeline_in_detail(self):
        t0 = self.t0
        evs = [ev(t0, "ssid_connected", ssid="Green_B2"), ev(t0 + 5, "tailscale_connected"), ev(t0 + 6, "nas_connected"),
               ev(t0 + 30, "rsync_start"), ev(t0 + 20 * M, "rsync_ok")]
        nas = [dict(start=t0, end=t0 + 21 * M, files=10, bytes=100 * MB, status="ok")]
        ss = CS.build_sessions(evs, nas, {}, True, now=t0 + 30 * M, daemon_status={"connected": True})
        s = ss[0]
        self.assertTrue(s["stage_spans"]["rsync"]["segments"])
        h = WEB.session_cards_html(ss)
        self.assertIn("連線時間軸", h)
        self.assertIn("st-rsync", h)
        self.assertLess(h.index("連線時間軸"), h.index("<div class='dv-sec'>統計</div>"))
        for left, width in re.findall(r"left:([\d.]+)%;width:([\d.]+)%", h):
            self.assertLessEqual(float(left) + float(width), 100.01)


if __name__ == "__main__":
    unittest.main()
