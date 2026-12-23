#!/usr/bin/env python3
"""Tests for the simplified Wi-Fi history and the latest-5 fold on /diagnostics."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app"))

import wifi_summary as WS
import teslausb_web as WEB

T0 = 1798000000.0


def w(t, ssid, sig=-79):
    return dict(t=T0 + t, ssid=ssid, sig=None if ssid == "-" else sig)


def ev(t, step, **kw):
    d = dict(ts_epoch=T0 + t, step=step, tier=kw.pop("tier", "basic"), ssid=kw.pop("ssid", None),
             rssi_dbm=kw.pop("rssi_dbm", None), failed_step=kw.pop("failed_step", None), meta=kw.pop("meta", {}))
    d.update(kw)
    return d


def scan(t, cands, tier="basic"):
    top = max(cands, key=lambda c: c[1]) if cands else (None, None)
    return ev(t, "ssid_scan", tier=tier, ssid=top[0], rssi_dbm=top[1],
              meta={"candidates": [{"ssid": s, "rssi_dbm": r} for s, r in cands]})


class WifiSummaryTest(unittest.TestCase):
    def test_connected_interval_collapses_heartbeats(self):
        rows = [w(0, "Green_B2", -77)] + [w(300 * i, "Green_B2", -80) for i in range(1, 8)] + [w(2400, "-"), w(2500, "-")]
        out = WS.build_wifi_entries(rows, [], now=T0 + 9000, daemon_connected=False)
        conn = [e for e in out if e["kind"] == "connected"]
        self.assertEqual(len(conn), 1)
        self.assertEqual(conn[0]["ssid"], "Green_B2")
        self.assertEqual(conn[0]["start_ts"], T0)
        self.assertEqual(conn[0]["end_ts"], T0 + 2400)
        self.assertEqual(conn[0]["rssi_min"], -80)
        self.assertEqual(conn[0]["rssi_max"], -77)

    def test_configured_ssid_scanned_recently_not_failed_yet(self):
        rows = [w(0, "Green_B2")]
        evs = [scan(5000, [("Green_B2", -70), ("Other", -60)])]
        out = WS.build_wifi_entries(rows, evs, now=T0 + 5030, daemon_connected=False)
        kinds = [e["kind"] for e in out]
        self.assertIn("scanned", kinds)
        e = [e for e in out if e["kind"] == "scanned"][0]
        self.assertEqual((e["ssid"], e["rssi_avg"]), ("Green_B2", -70))

    def test_scanned_but_failed_to_connect(self):
        rows = [w(0, "Green_B2"), w(100, "-")]
        evs = [scan(600, [("Green_B2", -84), ("Other", -60)]), scan(900, [("Green_B2", -82)])]
        out = WS.build_wifi_entries(rows, evs, now=T0 + 1500, daemon_connected=False)
        fails = [e for e in out if e["kind"] == "scan_fail"]
        self.assertEqual(len(fails), 1)            # repeated sightings collapse into one row
        self.assertEqual(fails[0]["ssid"], "Green_B2")
        self.assertEqual(fails[0]["rssi_avg"], -82)
        self.assertEqual(fails[0]["label"], "掃到但連不上")

    def test_non_configured_and_empty_noise_filtered(self):
        rows = [w(0, "Green_B2"), w(100, "-"), w(200, "-")]
        evs = [scan(600, [("YoyoWiFi-2G", -64), ("PENG", -71)]), scan(700, []),
               ev(800, "error", failed_step="ssid_scan")]
        out = WS.build_wifi_entries(rows, evs, now=T0 + 5000, daemon_connected=False)
        self.assertEqual([e["kind"] for e in out], ["connected"])
        self.assertNotIn("YoyoWiFi-2G", [e["ssid"] for e in out])

    def test_scan_right_before_connect_is_part_of_interval(self):
        rows = [w(0, "-"), w(120, "Green_B2")]
        evs = [scan(60, [("Green_B2", -75)])]
        out = WS.build_wifi_entries(rows, evs, now=T0 + 5000, daemon_connected=False)
        self.assertEqual([e["kind"] for e in out], ["connected"])


class LatestFiveFoldTest(unittest.TestCase):
    def _sessions(self, n):
        return [dict(start_ts=T0 - i * 3600, end_ts=T0 - i * 3600 + 600, last_ts=T0 - i * 3600 + 600, duration_sec=600,
                     ongoing=False, wifi=dict(status="ok", ssid="S%d" % i, rssi_dbm=-70),
                     tailscale=dict(status="ok"), nas=dict(status="ok"),
                     transfer=dict(summary="無檔案待傳"), end_reason="無檔案待傳", end_reason_kind="ok", events=[])
                for i in range(n)]

    def test_session_cards_fold_after_five(self):
        h = WEB.session_cards_html(self._sessions(8))
        self.assertEqual(h.count("data-detail='session'"), 8)
        self.assertIn("<details class='more-fold'><summary>顯示更早的紀錄（共 3 筆）</summary>", h)
        fold = h.index("more-fold")
        self.assertLess(h.index("S4"), fold)
        self.assertGreater(h.index("S5"), fold)

    def test_session_cards_no_fold_for_five(self):
        h = WEB.session_cards_html(self._sessions(5))
        self.assertNotIn("more-fold", h)

    def test_wifi_entries_fold_after_five(self):
        entries = [dict(kind="connected", ssid="W%d" % i, start_ts=T0 - i * 3600, end_ts=T0 - i * 3600 + 60,
                        last_ts=T0 - i * 3600 + 60, duration_sec=60, ongoing=False, rssi_min=-70, rssi_max=-70,
                        rssi_avg=-70) for i in range(7)]
        h = WEB.wifi_entries_html(entries)
        self.assertIn("顯示更早的紀錄（共 2 筆）", h)
        fold = h.index("more-fold")
        self.assertLess(h.index(">W4<"), fold)
        self.assertGreater(h.index(">W5<"), fold)
        self.assertNotIn("more-fold", WEB.wifi_entries_html(entries[:5]))


if __name__ == "__main__":
    unittest.main()
