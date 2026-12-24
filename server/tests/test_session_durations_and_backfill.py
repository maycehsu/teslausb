#!/usr/bin/env python3
"""Wi-Fi connection span vs rsync transfer span, Server-side disconnect inference and reconnect backfill."""
import os
import sys
import tempfile
import time
import unittest

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import conn_sessions as CS  # noqa: E402
import control as CTRL  # noqa: E402
import teslausb_web as WEB  # noqa: E402

M = 60
MB = 1048576


def ev(t, step, **kw):
    d = dict(ts_epoch=t, step=step, tier="basic", seq=int(t) % 1000000, failed_step=None, ssid=None,
             rssi_dbm=None, detail="", error=None, meta={})
    d.update(kw)
    return d


class SessionDurationsTest(unittest.TestCase):
    def setUp(self):
        self.t0 = time.time() - 6 * 3600

    def failed_events(self):
        t0 = self.t0
        return [ev(t0, "ssid_connected", ssid="Green_B2"), ev(t0 + 10, "nas_connected"), ev(t0 + 60, "rsync_start"),
                ev(t0 + 20 * M, "rsync_fail", meta={"rc": 255, "kind": "transfer"}, error="SSH 連線中斷 (exit 255)")]

    def failed_nas(self):
        t0 = self.t0
        return [dict(start=t0, end=t0 + 21 * M, files=10, bytes=100 * MB, status="interrupted")]

    def done_events(self):
        t0 = self.t0
        return [ev(t0, "ssid_connected", ssid="Green_B2"), ev(t0 + 10, "nas_connected"), ev(t0 + 60, "rsync_start"),
                ev(t0 + 20 * M, "rsync_ok")]

    def done_nas(self):
        t0 = self.t0
        return [dict(start=t0, end=t0 + 21 * M, files=10, bytes=100 * MB, status="ok")]

    def reconnect(self, at, boot=None):
        out = []
        if boot is not None:
            out.append(ev(at, "pi_boot", meta=boot))
        return out + [ev(at + 3, "ssid_connected", ssid="Green_B2"), ev(at + 8, "nas_connected")]

    # Case 1
    def test_case1_rsync_fail_wifi_stays_online_transfer_frozen(self):
        t0 = self.t0
        ss = CS.build_sessions(self.failed_events(), self.failed_nas(), {}, True, now=t0 + 40 * M,
                               daemon_status={"connected": True})
        s = ss[0]
        self.assertEqual(s["status_title"], "rsync 傳輸失敗")
        self.assertFalse(s["transfer_ongoing"])
        self.assertAlmostEqual(s["transfer_end_ts"], t0 + 20 * M, delta=1)
        self.assertEqual(s["transfer_duration_sec"], 20 * M)
        self.assertTrue(s["wifi_ongoing"])
        self.assertEqual(s["wifi_duration_sec"], 40 * M)
        later = CS.build_sessions(self.failed_events(), self.failed_nas(), {}, True, now=t0 + 50 * M,
                                  daemon_status={"connected": True})[0]
        self.assertEqual(later["transfer_duration_sec"], 20 * M)   # frozen
        self.assertEqual(later["wifi_duration_sec"], 50 * M)       # keeps counting
        self.assertEqual(later["disconnect_reason_code"], "online")
        self.assertIn("Wi-Fi 連線中 · 已連 50 分鐘", WEB.duration_pills_txt(later))
        self.assertIn("傳輸 20 分鐘（已停止）", WEB.duration_pills_txt(later))
        self.assertIn("仍在線", WEB.disconnect_txt(later))

    # Case 2
    def test_case2_rsync_fail_then_offline_server_inferred(self):
        t0 = self.t0
        ss = CS.build_sessions(self.failed_events(), self.failed_nas(), {}, False, now=t0 + 60 * M,
                               daemon_status={"connected": False},
                               presence_gaps=[{"offline_ts": t0 + 45 * M, "online_ts": None, "open": True}])
        s = ss[0]
        self.assertFalse(s["wifi_ongoing"])
        self.assertAlmostEqual(s["disconnect_ts"], t0 + 45 * M, delta=1)
        self.assertEqual(s["wifi_duration_sec"], 45 * M)
        self.assertEqual(s["transfer_duration_sec"], 20 * M)
        self.assertEqual(s["disconnect_reason"], "傳輸中斷後離線（待重連確認，預期可能已斷電）")
        self.assertEqual(s["disconnect_source"], "server")
        self.assertIn("disc-est", WEB.disconnect_html(s))

    # Case 3
    def test_case3_reconnect_after_power_cut_backfills_power_loss(self):
        t0 = self.t0
        evs = self.failed_events() + self.reconnect(t0 + 70 * M, {"power_loss": True, "prev_clean_shutdown": False})
        ss = CS.build_sessions(evs, self.failed_nas(), {}, True, now=t0 + 75 * M, daemon_status={"connected": True},
                               presence_gaps=[{"offline_ts": t0 + 45 * M, "online_ts": t0 + 70 * M}])
        self.assertEqual(len(ss), 2)
        new, prev = ss
        self.assertTrue(new["wifi_ongoing"])
        self.assertAlmostEqual(new["wifi_start_ts"], t0 + 70 * M, delta=1)
        self.assertEqual(prev["disconnect_reason_code"], "power_loss")
        self.assertIn("斷電重開", prev["disconnect_reason"])
        self.assertAlmostEqual(prev["disconnect_ts"], t0 + 45 * M, delta=1)
        self.assertEqual(prev["wifi_duration_sec"], 45 * M)
        self.assertEqual(prev["transfer_duration_sec"], 20 * M)

    def test_case3_boot_id_change_in_heartbeat_gap(self):
        t0 = self.t0
        evs = self.failed_events() + self.reconnect(t0 + 70 * M)
        prev = CS.build_sessions(evs, self.failed_nas(), {}, True, now=t0 + 75 * M, daemon_status={"connected": True},
                                 presence_gaps=[{"offline_ts": t0 + 45 * M, "online_ts": t0 + 70 * M,
                                                 "prev_boot_id": "boot-a", "boot_id": "boot-b", "power_loss": True}])[-1]
        self.assertEqual(prev["disconnect_reason_code"], "power_loss")

    def test_clean_reboot_labelled_clean(self):
        t0 = self.t0
        evs = self.done_events() + self.reconnect(t0 + 70 * M, {"power_loss": False, "prev_clean_shutdown": True})
        prev = CS.build_sessions(evs, self.done_nas(), {}, True, now=t0 + 75 * M, daemon_status={"connected": True})[-1]
        self.assertEqual(prev["disconnect_reason_code"], "clean_reboot")
        self.assertIn("正常重開機", prev["disconnect_reason"])

    # Case 4
    def test_case4_buffered_wifi_down_backfills_previous_session_across_long_gap(self):
        t0 = self.t0
        evs = self.done_events() + [ev(t0 + 50 * M, "wifi_disconnected", detail="Wi-Fi disconnected (was Green_B2)")]
        evs += self.reconnect(t0 + 120 * M)   # both gaps far beyond the grouping window
        ss = CS.build_sessions(evs, self.done_nas(), {}, True, now=t0 + 125 * M, daemon_status={"connected": True},
                               presence_gaps=[{"offline_ts": t0 + 50 * M + 20, "online_ts": t0 + 120 * M}])
        self.assertEqual(len(ss), 2)
        new, prev = ss
        self.assertEqual(prev["status_title"], "傳輸完成")
        self.assertEqual(prev["disconnect_reason_code"], "wifi")
        self.assertEqual(prev["disconnect_reason"], "Wi-Fi 斷線（離開範圍或訊號中斷）")
        self.assertAlmostEqual(prev["wifi_end_ts"], t0 + 50 * M, delta=1)
        self.assertEqual(prev["wifi_duration_sec"], 50 * M)
        self.assertEqual(prev["transfer_duration_sec"], 20 * M)
        self.assertTrue(prev.get("disconnect_backfilled"))
        self.assertAlmostEqual(new["start_ts"], t0 + 120 * M + 3, delta=1)
        self.assertNotEqual(new["disconnect_reason_code"], "wifi")
        self.assertIn("disc-ok", WEB.disconnect_html(prev))

    def test_case4_wifi_down_at_head_of_reconnect_session(self):
        t0 = self.t0
        evs = self.done_events() + [ev(t0 + 50 * M, "wifi_disconnected")] + self.reconnect(t0 + 54 * M)
        ss = CS.build_sessions(evs, self.done_nas(), {}, True, now=t0 + 60 * M, daemon_status={"connected": True})
        self.assertEqual(len(ss), 2)
        self.assertEqual(ss[-1]["disconnect_reason_code"], "wifi")
        self.assertAlmostEqual(ss[0]["start_ts"], t0 + 54 * M + 3, delta=1)

    # Case 5
    def test_case5_completed_then_power_cut(self):
        t0 = self.t0
        before = CS.build_sessions(self.done_events(), self.done_nas(), {}, False, now=t0 + 60 * M,
                                   daemon_status={"connected": False},
                                   presence_gaps=[{"offline_ts": t0 + 45 * M, "online_ts": None, "open": True}])[0]
        self.assertEqual(before["disconnect_reason"], "傳輸結束後離線（待重連確認，預期可能已斷電）")
        self.assertEqual(before["transfer_duration_sec"], 20 * M)
        evs = self.done_events() + self.reconnect(t0 + 90 * M, {"power_loss": True})
        prev = CS.build_sessions(evs, self.done_nas(), {}, True, now=t0 + 95 * M, daemon_status={"connected": True},
                                 presence_gaps=[{"offline_ts": t0 + 45 * M, "online_ts": t0 + 90 * M}])[-1]
        self.assertEqual(prev["disconnect_reason_code"], "power_loss")
        self.assertAlmostEqual(prev["disconnect_ts"], t0 + 45 * M, delta=1)
        self.assertEqual(prev["wifi_duration_sec"], 45 * M)
        self.assertEqual(prev["transfer_duration_sec"], 20 * M)

    def test_case5_pi_sleep_event_counts_as_power_loss(self):
        t0 = self.t0
        evs = self.done_events() + [ev(t0 + 40 * M, "pi_sleep")] + self.reconnect(t0 + 90 * M)
        prev = CS.build_sessions(evs, self.done_nas(), {}, True, now=t0 + 95 * M, daemon_status={"connected": True})[-1]
        self.assertEqual(prev["disconnect_reason_code"], "power_loss")

    def test_wifi_down_wins_over_later_reboot(self):
        t0 = self.t0
        evs = self.done_events() + [ev(t0 + 30 * M, "wifi_disconnected")]
        evs += self.reconnect(t0 + 90 * M, {"power_loss": True})
        prev = CS.build_sessions(evs, self.done_nas(), {}, True, now=t0 + 95 * M, daemon_status={"connected": True})[-1]
        self.assertEqual(prev["disconnect_reason_code"], "wifi")

    # Case 6
    def test_case6_old_daemon_without_boot_id(self):
        t0 = self.t0
        evs = self.failed_events() + self.reconnect(t0 + 70 * M)
        ss = CS.build_sessions(evs, self.failed_nas(), {}, True, now=t0 + 75 * M, daemon_status={"connected": True})
        self.assertEqual(len(ss), 2)
        prev = ss[-1]
        self.assertEqual(prev["transfer_duration_sec"], 20 * M)
        self.assertFalse(prev["wifi_ongoing"])
        self.assertIn(prev["disconnect_source"], ("server",))
        self.assertNotEqual(prev["disconnect_reason_code"], "power_loss")
        self.assertTrue(ss[0]["wifi_ongoing"])

    def test_no_transfer_session(self):
        t0 = self.t0
        s = CS.build_sessions([ev(t0, "ssid_connected", ssid="Green_B2"), ev(t0 + 5, "nas_connected")], [], {}, True,
                              now=t0 + 12 * M, daemon_status={"connected": True})[0]
        self.assertIsNone(s["transfer_duration_sec"])
        self.assertIn("未傳輸", WEB.duration_pills_txt(s))

    def test_detail_rows_render(self):
        t0 = self.t0
        ss = CS.build_sessions(self.failed_events(), self.failed_nas(), {}, True, now=t0 + 40 * M,
                               daemon_status={"connected": True})
        h = WEB.session_cards_html(ss)
        for label in ("Wi-Fi 連線時間", "rsync 傳輸時間", "最後連線／斷線"):
            self.assertIn(label, h)


class PresenceGapTest(unittest.TestCase):
    def test_gap_recorded_only_on_reconnect_after_offline(self):
        tmp = tempfile.mkdtemp(prefix="teslausb-presence-")
        c = CTRL.ControlStore(tmp)
        try:
            c.update_heartbeat({"daemon_version": "t", "boot_id": "boot-a"})
            self.assertEqual(c.get_presence_gaps(), [])
            with c._lock:
                cur = c._kv_get("daemon_presence")
                cur["last_seen"] = time.time() - 600
                c._kv_set("daemon_presence", cur)
                c._conn.commit()
            gaps = c.get_presence_gaps()
            self.assertEqual(len(gaps), 1)
            self.assertTrue(gaps[0].get("open"))
            off = gaps[0]["offline_ts"]
            c.update_heartbeat({"daemon_version": "t", "boot_id": "boot-b", "boot_power_loss": True})
            gaps = c.get_presence_gaps()
            self.assertEqual(len(gaps), 1)
            self.assertAlmostEqual(gaps[0]["offline_ts"], off, delta=1)
            self.assertEqual(gaps[0]["prev_boot_id"], "boot-a")
            self.assertEqual(gaps[0]["boot_id"], "boot-b")
            self.assertTrue(gaps[0]["power_loss"])
            c.update_heartbeat({"daemon_version": "t"})   # old daemon: no boot_id, no crash
            self.assertEqual(len(c.get_presence_gaps()), 1)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()

