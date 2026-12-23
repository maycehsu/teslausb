#!/usr/bin/env python3
"""Unit tests for explicit disconnect events and Pi sleep / reboot boundary detection."""
import json
import os
import shutil
import sys
import tempfile
import unittest

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)
import daemon as DM

T0 = 1766448000.0
WIFI = {"ssid": "Green_B2", "signal_dbm": "-78", "freq": "2412", "rate": "24"}
WIFI_DOWN = {"ssid": "-", "signal_dbm": "-", "freq": "-", "rate": "-"}
TS_UP = {"available": True, "online": True, "state": "Running", "ip": "100.119.244.6",
         "hostname": "teslausb-m4-test", "derp": "hkg", "health": [], "control_online": True}
TS_DOWN = dict(TS_UP, online=False, state="Stopped", control_online=False, error="Tailscale Stopped")


class SessionBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-dm-session-")
        self.state_dir = os.path.join(self.tmp, "daemon-state")
        os.makedirs(self.state_dir)
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(self.run_dir)
        self.boot = os.path.join(self.tmp, "boot_id")
        self.set_boot("boot-aaaa")
        self.cfg = {
            "server_url": "http://127.0.0.1:9999", "daemon_token": "x",
            "state_dir": self.state_dir, "run_dir": self.run_dir,
            "teslacam_link_dir": os.path.join(self.tmp, "TeslaCam"), "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true", "enable_gadget_cmd": "true", "mount_cam_cmd": "true",
            "umount_cam_cmd": "true", "restart_teslausb_cmd": "true", "chime_cmd": "",
            "wifi_iface": "wlan0", "poll_timeout": 2.0, "heartbeat_interval": 1.0,
            "wifi_beat_interval": 300.0, "boot_id_file": self.boot,
        }
        self.dm = DM.DaemonController(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_boot(self, v):
        with open(self.boot, "w") as f:
            f.write(v + "\n")

    def connect_all(self, t):
        self.dm.evaluate_connectivity(WIFI, TS_UP, nas_up=True, now=t)

    def steps(self, evs):
        return [e["step"] for e in evs]

    def session(self):
        with open(self.dm.session_file) as f:
            return json.load(f)

    def test_session_file_default_location_is_under_mutable_parent(self):
        self.assertEqual(os.path.dirname(self.dm.session_file), self.tmp)
        self.assertEqual(os.path.basename(self.dm.session_file), "teslausb-daemon-session.json")

    def test_wifi_disconnected_records_last_ssid_and_rssi(self):
        self.connect_all(T0)
        ev = self.dm.evaluate_connectivity(WIFI_DOWN, TS_DOWN, nas_up=False, now=T0 + 15)
        d = [e for e in ev if e["step"] == "wifi_disconnected"]
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["tier"], "basic")
        self.assertEqual(d[0]["ssid"], "Green_B2")
        self.assertEqual(d[0]["rssi_dbm"], -78)
        self.assertEqual(d[0]["meta"]["last_ssid"], "Green_B2")
        self.assertEqual(d[0]["meta"]["last_rssi_dbm"], -78)
        # no tailscale/nas disconnect when Wi-Fi itself dropped
        self.assertNotIn("tailscale_disconnected", self.steps(ev))
        self.assertNotIn("nas_disconnected", self.steps(ev))
        # stays down: no repeat
        ev2 = self.dm.evaluate_connectivity(WIFI_DOWN, TS_DOWN, nas_up=False, now=T0 + 30)
        self.assertNotIn("wifi_disconnected", self.steps(ev2))

    def test_tailscale_disconnected_only_when_wifi_still_up(self):
        self.connect_all(T0)
        ev = self.dm.evaluate_connectivity(WIFI, TS_DOWN, nas_up=False, now=T0 + 15)
        d = [e for e in ev if e["step"] == "tailscale_disconnected"]
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["tier"], "basic")
        self.assertIn("Tailscale Stopped", d[0]["detail"])
        self.assertEqual(d[0]["meta"]["backend_state"], "Stopped")
        self.assertNotIn("wifi_disconnected", self.steps(ev))
        self.assertNotIn("nas_disconnected", self.steps(ev))

    def test_nas_disconnected_only_when_wifi_and_tailscale_up(self):
        self.connect_all(T0)
        ev = self.dm.evaluate_connectivity(WIFI, TS_UP, nas_up=False, nas_error="timed out", now=T0 + 15)
        d = [e for e in ev if e["step"] == "nas_disconnected"]
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["tier"], "basic")
        self.assertIn("timed out", d[0]["detail"])
        self.assertNotIn("tailscale_disconnected", self.steps(ev))

    def test_disconnect_events_are_buffered_in_ring_buffer(self):
        self.connect_all(T0)
        self.dm.evaluate_connectivity(WIFI_DOWN, TS_DOWN, nas_up=False, now=T0 + 15)
        pending = self.dm.get_pending_connectivity_events() if hasattr(self.dm, "get_pending_connectivity_events") else None
        with open(self.dm.conn_events_file) as f:
            stored = [json.loads(l) for l in f if l.strip()]
        self.assertIn("wifi_disconnected", [e["step"] for e in stored])
        if pending is not None:
            self.assertIn("wifi_disconnected", [e["step"] for e in pending])

    def test_session_file_written_on_change_and_throttled(self):
        self.connect_all(T0)
        s = self.session()
        self.assertEqual(s["boot_id"], "boot-aaaa")
        self.assertTrue(s["last_state"]["wifi_up"])
        self.assertTrue(s["last_state"]["nas_up"])
        self.assertEqual(s["last_state"]["ssid"], "Green_B2")
        self.assertEqual(s["last_state"]["rssi_dbm"], -78)
        self.assertFalse(s["ended"])
        first = s["last_ts"]
        self.connect_all(T0 + 15)             # no change, < 60 s -> no write
        self.assertEqual(self.session()["last_ts"], first)
        self.connect_all(T0 + 61)             # heartbeat refresh at most once per 60 s
        self.assertEqual(self.session()["last_ts"], T0 + 61)
        self.dm.evaluate_connectivity(WIFI_DOWN, TS_DOWN, nas_up=False, now=T0 + 70)  # change -> write
        s = self.session()
        self.assertEqual(s["last_ts"], T0 + 70)
        self.assertTrue(s["ended"])
        self.assertFalse(s["last_state"]["wifi_up"])
        self.assertEqual(s["last_state"]["ssid"], "Green_B2")

    def test_reboot_while_connected_emits_pi_sleep_at_last_ts(self):
        self.connect_all(T0)
        self.connect_all(T0 + 61)
        last = self.session()["last_ts"]
        self.set_boot("boot-bbbb")
        dm2 = DM.DaemonController(self.cfg)
        ev = dm2.check_previous_session(now=T0 + 3600)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["step"], "pi_sleep")
        self.assertEqual(ev["tier"], "basic")
        self.assertEqual(ev["ts_epoch"], last)
        self.assertEqual(ev["ssid"], "Green_B2")
        self.assertEqual(ev["rssi_dbm"], -78)
        self.assertEqual(ev["meta"]["reason"], "pi_sleep")
        # not emitted twice after restart of the daemon again
        self.assertIsNone(dm2.check_previous_session(now=T0 + 3700))

    def test_daemon_restart_same_boot_does_not_emit_pi_sleep(self):
        self.connect_all(T0)
        dm2 = DM.DaemonController(self.cfg)
        self.assertIsNone(dm2.check_previous_session(now=T0 + 60))

    def test_reboot_after_wifi_disconnect_does_not_emit_pi_sleep(self):
        self.connect_all(T0)
        self.dm.evaluate_connectivity(WIFI_DOWN, TS_DOWN, nas_up=False, now=T0 + 15)
        self.set_boot("boot-bbbb")
        dm2 = DM.DaemonController(self.cfg)
        self.assertIsNone(dm2.check_previous_session(now=T0 + 3600))

    def test_reboot_after_tailscale_drop_while_wifi_up_still_pi_sleep(self):
        self.connect_all(T0)
        self.dm.evaluate_connectivity(WIFI, TS_DOWN, nas_up=False, now=T0 + 15)
        self.set_boot("boot-bbbb")
        dm2 = DM.DaemonController(self.cfg)
        ev = dm2.check_previous_session(now=T0 + 3600)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["step"], "pi_sleep")

    def test_no_session_file_is_noop(self):
        self.assertIsNone(self.dm.check_previous_session(now=T0))


if __name__ == "__main__":
    unittest.main()
