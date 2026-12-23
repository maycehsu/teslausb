#!/usr/bin/env python3
"""Unit tests for connection-session aggregation and the session-card diagnostics view."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app"))

import conn_sessions as CS
import teslausb_web as WEB

T0 = 1798000000.0
MB = 1048576


def ev(t, step, **kw):
    d = dict(ts_epoch=T0 + t, step=step, tier=kw.pop("tier", "basic"), seq=int(t), failed_step=kw.pop("failed_step", None),
             ssid=kw.pop("ssid", None), rssi_dbm=kw.pop("rssi_dbm", None), detail=kw.pop("detail", ""),
             error=kw.pop("error", None), meta=kw.pop("meta", {}))
    d.update(kw)
    return d


def nas(t0, t1, files, mb, status="ok"):
    return dict(start=T0 + t0, end=T0 + t1, files=files, bytes=int(mb * MB), status=status, dur=t1 - t0)


def cycle(t, ssid="Green_B2", rssi=-78):
    return [ev(t, "ssid_scan", ssid=ssid, rssi_dbm=rssi),
            ev(t + 2, "ssid_connected", ssid=ssid, rssi_dbm=rssi),
            ev(t + 5, "tailscale_connected", ssid=ssid, rssi_dbm=rssi),
            ev(t + 9, "nas_connected", ssid=ssid, rssi_dbm=rssi)]


class SessionAggregationTest(unittest.TestCase):
    def test_normal_upload_complete(self):
        evs = cycle(0) + [ev(1000, "pi_sleep", ssid="Green_B2", rssi_dbm=-77, meta={"reason": "pi_sleep"})]
        # pi_sleep after idle is the end; but check the NAS ok end alone first
        evs = cycle(0)
        ss = CS.build_sessions(evs, [nas(12, 600, 15, 404.5)], {"disconnect": T0 + 605}, daemon_connected=False, now=T0 + 4000)
        self.assertEqual(len(ss), 1)
        s = ss[0]
        self.assertEqual(s["end_reason"], "同步完成")
        self.assertEqual(s["transfer"]["summary"], "已傳 15 檔 · 404.5 MB")
        self.assertEqual((s["wifi"]["status"], s["tailscale"]["status"], s["nas"]["status"]), ("ok", "ok", "ok"))
        self.assertEqual(s["wifi"]["ssid"], "Green_B2")
        self.assertEqual(s["wifi"]["rssi_dbm"], -78)
        self.assertFalse(s["ongoing"])
        self.assertTrue(any(e["step"] == "transfer_start" for e in s["events"]))

    def test_no_files_to_transfer(self):
        evs = cycle(0) + [ev(40, "wifi_rssi_update", tier="advanced", ssid="Green_B2", rssi_dbm=-80)]
        ss = CS.build_sessions(evs, [nas(12, 30, 0, 0)], {"disconnect": T0 + 45}, daemon_connected=False, now=T0 + 4000)
        self.assertEqual(len(ss), 1)
        self.assertEqual(ss[0]["end_reason"], "無檔案待傳")
        self.assertEqual(ss[0]["transfer"]["summary"], "無檔案待傳")

    def test_wifi_disconnect_while_driving(self):
        evs = cycle(0) + [nas and ev(300, "error", failed_step="ssid_connected", ssid="Green_B2", rssi_dbm=-88, error="Wi-Fi disconnected (was Green_B2)"),
                          ev(300, "wifi_disconnected", ssid="Green_B2", rssi_dbm=-88)]
        ss = CS.build_sessions(evs, [nas(12, 200, 5, 100.0)], {}, daemon_connected=False, now=T0 + 4000)
        self.assertEqual(len(ss), 1)
        self.assertEqual(ss[0]["end_reason"], "Wi-Fi 斷線（車子移動）")
        self.assertEqual(ss[0]["end_reason_kind"], "warn")
        self.assertEqual(ss[0]["transfer"]["files"], 5)
        self.assertEqual(ss[0]["wifi"]["rssi_dbm"], -78)

    def test_legacy_wifi_error_without_explicit_event(self):
        evs = cycle(0) + [ev(300, "error", failed_step="ssid_connected", ssid="Green_B2", error="Wi-Fi disconnected (was Green_B2)")]
        ss = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 4000)
        self.assertEqual(ss[0]["end_reason"], "Wi-Fi 斷線（車子移動）")

    def test_tailscale_failure(self):
        evs = [ev(0, "ssid_scan"), ev(2, "ssid_connected", ssid="Home", rssi_dbm=-60),
               ev(20, "error", failed_step="tailscale_connected", error="Tailscale Stopped"),
               ev(20, "tailscale_disconnected", error="Tailscale Stopped")]
        ss = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 4000)
        s = ss[0]
        self.assertEqual(s["end_reason"], "Tailscale 問題")
        self.assertEqual(s["tailscale"]["status"], "fail")
        self.assertEqual(s["nas"]["status"], "none")
        self.assertEqual(s["transfer"]["summary"], "未開始")

    def test_nas_failure(self):
        evs = cycle(0)[:3] + [ev(30, "error", failed_step="nas_connected", error="timed out"),
                              ev(30, "nas_disconnected", error="timed out")]
        ss = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 4000)
        s = ss[0]
        self.assertEqual(s["end_reason"], "Server 問題")
        self.assertEqual(s["nas"]["status"], "fail")
        self.assertEqual(s["tailscale"]["status"], "ok")

    def test_pi_sleep_boundary_splits_sessions(self):
        evs = cycle(0) + [ev(900, "pi_sleep", ssid="Green_B2", rssi_dbm=-75, meta={"reason": "pi_sleep"})] + cycle(5000)
        ss = CS.build_sessions(evs, [nas(12, 300, 3, 50.0)], {}, daemon_connected=True, now=T0 + 5060)
        self.assertEqual(len(ss), 2)
        newest, older = ss
        self.assertTrue(newest["ongoing"])
        self.assertEqual(newest["end_reason"], "連線中")
        self.assertEqual(older["end_reason"], "Pi 休眠／斷電")
        self.assertEqual(older["end_ts"], T0 + 900)
        self.assertEqual(older["transfer"]["summary"], "已傳 3 檔 · 50.0 MB")

    def test_silent_disappearance_after_idle_is_sleep(self):
        evs = cycle(0)
        ss = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 7200)
        self.assertEqual(ss[0]["end_reason"], "Pi 休眠／斷電")

    def test_gap_over_five_minutes_starts_new_session(self):
        evs = cycle(0) + cycle(3600)
        ss = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 9000)
        self.assertEqual(len(ss), 2)
        self.assertGreater(ss[0]["start_ts"], ss[1]["start_ts"])

    def test_transfer_interrupted(self):
        evs = cycle(0)
        ss = CS.build_sessions(evs, [nas(12, 100, 2, 20.0, status="interrupted")], {}, daemon_connected=False, now=T0 + 9000)
        self.assertEqual(ss[0]["end_reason"], "傳輸中斷")

    def test_empty(self):
        self.assertEqual(CS.build_sessions([], [], {}, None), [])


class DiagnosticsCardRenderTest(unittest.TestCase):
    def test_cards_html(self):
        evs = cycle(0) + [ev(300, "wifi_disconnected", ssid="Green_B2", rssi_dbm=-88)] + cycle(5000)
        ss = CS.build_sessions(evs, [nas(12, 200, 5, 100.0)], {}, daemon_connected=True, now=T0 + 5060)
        h = WEB.session_cards_html(ss)
        self.assertIn("class='scard", h)
        self.assertIn("連線中", h)
        self.assertNotIn("pipe4", h)
        self.assertIn("class='tlbar'", h)
        self.assertIn("傳輸完成", h)  # transfer of 5 files finished before the Wi-Fi drop
        self.assertIn("已傳 5 檔 · 100.0 MB", h)
        self.assertIn("已傳 5 檔 · 100.0 MB", h)
        self.assertIn("<details", h)
        self.assertLess(h.index("連線中"), h.index("Wi-Fi 斷線（車子移動）"))

    def test_failed_stage_cross(self):
        evs = [ev(0, "ssid_connected", ssid="Home", rssi_dbm=-60), ev(20, "tailscale_disconnected", error="x")]
        h = WEB.session_cards_html(CS.build_sessions(evs, [], {}, False, now=T0 + 9000))
        self.assertNotIn("pipe4", h)
        self.assertIn("Tailscale 連線失敗", h)
        self.assertIn("失敗原因", h)


class LiveSessionDaemonStatusTest(unittest.TestCase):
    """Live session opened by the NAS sync after wake-up, without ssid/tailscale_connected events in it."""

    def live_inputs(self):
        # previous session ends with the buffered wake-up milestones (old timestamps)
        prev = cycle(0) + [ev(20, "pi_sleep", ssid="Green_B2", rssi_dbm=-78)]
        # new session: only the NAS transfer + an advanced RSSI sample
        cur = [ev(3000, "wifi_rssi_update", tier="advanced", ssid="Green_B2", rssi_dbm=-75)]
        return prev + cur, [nas(2990, 3080, 0, 0)]

    def build(self, ds, dc=True):
        evs, nss = self.live_inputs()
        return CS.build_sessions(evs, nss, {"disconnect": T0 + 3090}, daemon_connected=dc, now=T0 + 3200,
                                 daemon_status=ds)

    def test_live_status_fills_wifi_and_tailscale(self):
        ds = {"connected": True, "current_ssid": "Green_B2", "signal_dbm": -76, "tailscale_online": True}
        ss = self.build(ds)
        s = ss[0]
        self.assertTrue(s["ongoing"])
        self.assertEqual(s["end_reason"], "連線中")
        self.assertEqual(s["wifi"]["status"], "ok")
        self.assertEqual(s["wifi"]["ssid"], "Green_B2")
        self.assertIsNotNone(s["wifi"]["rssi_dbm"])
        self.assertEqual(s["tailscale"]["status"], "ok")
        self.assertEqual(s["nas"]["status"], "ok")
        h = WEB.session_cards_html(ss)
        self.assertNotIn("pipe4", h)
        self.assertIn("Green_B2 · -75 dBm", h)
        self.assertEqual(s["status_title"], "連線中")
        # earlier sessions are not rewritten by the live status
        for old in ss[1:]:
            self.assertFalse(old["ongoing"])

    def test_live_status_fills_rssi_from_daemon_when_missing(self):
        ds = {"connected": True, "current_ssid": "Green_B2", "signal_dbm": -76, "tailscale_online": True}
        ss = CS.build_sessions([], [nas(2990, 3080, 0, 0)], {}, daemon_connected=True, now=T0 + 3200, daemon_status=ds)
        s = ss[0]
        self.assertTrue(s["ongoing"])
        self.assertEqual((s["wifi"]["status"], s["wifi"]["ssid"], s["wifi"]["rssi_dbm"]), ("ok", "Green_B2", -76))
        self.assertEqual(s["tailscale"]["status"], "ok")
        self.assertIn("Green_B2 · -76 dBm", WEB.session_cards_html(ss))


    def no_transfer_live(self, ds, dc=True):
        evs = [ev(2995, "ssid_connected", ssid="Green_B2", rssi_dbm=-75),
               ev(3000, "wifi_rssi_update", tier="advanced", ssid="Green_B2", rssi_dbm=-75)]
        return CS.build_sessions(evs, [], {}, daemon_connected=dc, now=T0 + 3060, daemon_status=ds)[0]

    def test_live_no_transfer_tailscale_unknown_is_not_marked_ok(self):
        ds = {"connected": True, "current_ssid": "Green_B2", "signal_dbm": -76, "tailscale_online": None}
        s = self.no_transfer_live(ds)
        self.assertTrue(s["ongoing"])
        self.assertEqual(s["wifi"]["status"], "ok")
        self.assertNotEqual(s["tailscale"]["status"], "ok")

    def test_live_no_transfer_tailscale_offline_is_not_marked_ok(self):
        ds = {"connected": True, "current_ssid": "Green_B2", "signal_dbm": -76, "tailscale_online": False}
        s = self.no_transfer_live(ds)
        self.assertTrue(s["ongoing"])
        self.assertNotEqual(s["tailscale"]["status"], "ok")

    def test_live_no_transfer_no_daemon_status(self):
        s = self.no_transfer_live(None)
        self.assertNotEqual(s["tailscale"]["status"], "ok")

    def test_daemon_offline_does_not_fill(self):
        ds = {"connected": False, "current_ssid": "Green_B2", "signal_dbm": -76, "tailscale_online": True}
        s = self.no_transfer_live(ds, dc=False)
        self.assertFalse(s["ongoing"])
        self.assertNotEqual(s["tailscale"]["status"], "ok")


class OverallOutcomeTest(unittest.TestCase):
    def test_wifi_fail_blocks_transfer(self):
        evs = [ev(0, "ssid_scan", ssid="B2-8", rssi_dbm=-80),
               ev(10, "error", failed_step="ssid_connected", error="Wi-Fi association failed", detail="Wi-Fi not connected")]
        s = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 9000)[0]
        self.assertEqual(s["outcome"], "failed")
        self.assertEqual(s["failed_stage"], "wifi")
        self.assertEqual(s["status_title"], "Wi-Fi 連線失敗")
        self.assertIn("Wi-Fi association failed", s["failure_reason"])
        h = WEB.session_cards_html([s])
        self.assertIn("失敗階段", h)
        self.assertIn("Wi-Fi association failed", h)
        self.assertIn("background:#FF3B30", h)

    def test_tailscale_fail_blocks_transfer(self):
        evs = [ev(0, "ssid_connected", ssid="Home", rssi_dbm=-60),
               ev(20, "error", failed_step="tailscale_connected", error="Tailscale Stopped"),
               ev(20, "tailscale_disconnected", error="Tailscale Stopped")]
        s = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 9000)[0]
        self.assertEqual((s["outcome"], s["failed_stage"], s["status_title"]), ("failed", "tailscale", "Tailscale 連線失敗"))
        self.assertIn("Tailscale Stopped", s["failure_reason"])

    def test_nas_fail_blocks_transfer(self):
        evs = cycle(0)[:3] + [ev(30, "error", failed_step="nas_connected", error="timed out"),
                              ev(30, "nas_disconnected", error="timed out")]
        s = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 9000)[0]
        self.assertEqual((s["outcome"], s["failed_stage"], s["status_title"]), ("failed", "nas", "Server 連線失敗"))
        self.assertIn("timed out", s["failure_reason"])

    def test_transfer_interrupted(self):
        s = CS.build_sessions(cycle(0), [nas(12, 100, 2, 20.0, status="interrupted")], {}, daemon_connected=False, now=T0 + 9000)[0]
        self.assertEqual((s["outcome"], s["status_title"]), ("failed", "傳輸中斷"))

    def test_transient_tailscale_errors_then_clean_transfer_is_success(self):
        evs = cycle(0) + [ev(60, "error", failed_step="tailscale_connected", error="tailscale ping failed: direct connection not established"),
                          ev(60, "tailscale_disconnected", error="x"), ev(80, "tailscale_connected", ssid="Green_B2"),
                          ev(81, "nas_connected", ssid="Green_B2")]
        s = CS.build_sessions(evs, [nas(12, 300, 0, 0)], {"disconnect": T0 + 310}, daemon_connected=False, now=T0 + 9000)[0]
        self.assertEqual(s["outcome"], "success")
        self.assertEqual(s["status_title"], "無檔案待傳")
        self.assertEqual([s[k]["status"] for k in ("wifi", "tailscale", "nas")], ["ok", "ok", "ok"])
        h = WEB.session_cards_html([s])
        self.assertNotIn("Tailscale 問題", h.split("<template")[0])
        self.assertIn("連線結果", h)

    def test_historical_transfer_without_wifi_tailscale_events_all_ok(self):
        s = CS.build_sessions([], [nas(0, 540, 15, 404.6)], {}, daemon_connected=False, now=T0 + 9000)[0]
        self.assertEqual((s["outcome"], s["status_title"]), ("success", "傳輸完成"))
        self.assertEqual([s[k]["status"] for k in ("wifi", "tailscale", "nas")], ["ok", "ok", "ok"])
        self.assertIsNotNone(s["transfer"]["avg_bps"])

    def test_speed_bar_colors(self):
        def color(mb, secs=100):
            n = nas(0, secs, 3, mb)
            ss = CS.build_sessions([], [n], {}, daemon_connected=False, now=T0 + 9000)
            h = WEB.session_cards_html(ss)
            import re
            return re.search(r"tl-track'><i style='width:\d+%;background:(#[0-9A-F]+)", h).group(1)
        self.assertEqual(color(300), "#34C759")   # 3 MB/s
        self.assertEqual(color(100), "#007AFF")   # 1 MB/s
        self.assertEqual(color(20), "#FF9500")    # 0.2 MB/s
        h = WEB.session_cards_html(CS.build_sessions([], [nas(0, 100, 0, 0)], {}, daemon_connected=False, now=T0 + 9000))
        self.assertIn("background:#B8C7D9", h)
        self.assertIn("平均傳輸速度", WEB.session_cards_html(CS.build_sessions([], [nas(0, 100, 3, 300)], {}, daemon_connected=False, now=T0 + 9000)))


class WifiBarTest(unittest.TestCase):
    def test_wifi_bar_colors_and_length(self):
        base = 1798000000
        def e(kind, rssi, dur, i=0):
            return dict(kind=kind, ssid="Green_B2", start_ts=base - i * 3600, end_ts=base - i * 3600 + dur,
                        last_ts=base - i * 3600 + dur, duration_sec=dur, ongoing=False, rssi_min=rssi, rssi_max=rssi,
                        rssi_avg=rssi, samples=3)
        h = WEB.wifi_entries_html([e("connected", -60, 3600), e("connected", -70, 1800, 1), e("connected", -80, 600, 2),
                                   e("connected", -88, 60, 3), e("scanned", -70, 0, 4), e("scan_fail", -80, 0, 5),
                                   e("scanned", None, 0, 6)])
        for c in ("#34C759", "#007AFF", "#FF9500", "#FF3B30", "#B8C7D9"):
            self.assertIn("background:%s" % c, h)
        self.assertIn("width:100%", h)
        self.assertIn("width:50%", h)
        self.assertIn("單次掃描", h)
        self.assertIn("連不上", h)

    def test_lone_rssi_sample_after_gap_does_not_open_session(self):
        evs = [ev(3000, "wifi_rssi_update", tier="advanced", ssid="Green_B2", rssi_dbm=-75),
               ev(3310, "wifi_rssi_update", tier="advanced", ssid="Green_B2", rssi_dbm=-76)]
        ss = CS.build_sessions(evs, [nas(2990, 3080, 0, 0)], {}, daemon_connected=False, now=T0 + 9000)
        self.assertEqual(len(ss), 1)
        self.assertEqual(ss[0]["status_title"], "無檔案待傳")


if __name__ == "__main__":
    unittest.main()
