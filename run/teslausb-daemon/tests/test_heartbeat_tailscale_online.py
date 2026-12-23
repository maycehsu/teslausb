#!/usr/bin/env python3
"""Heartbeat tailscale_online must use the ping-verified Tailscale connectivity."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)
import daemon as DM
from test_tailscale_real_connectivity import FakeTailscale, status_json


class HeartbeatTailscaleOnlineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-hb-ts-")
        cfg = {
            "server_url": "http://100.93.84.89:8897", "daemon_token": "t",
            "state_dir": os.path.join(self.tmp, "state"), "run_dir": os.path.join(self.tmp, "run"),
            "teslacam_link_dir": os.path.join(self.tmp, "TeslaCam"), "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true", "enable_gadget_cmd": "true", "mount_cam_cmd": "true",
            "umount_cam_cmd": "true", "restart_teslausb_cmd": "true", "chime_cmd": "",
            "wifi_iface": "wlan0", "poll_timeout": 2.0, "heartbeat_interval": 1.0,
        }
        self.dm = DM.DaemonController(cfg)
        self.wifi = {"ssid": "Green_B2", "signal_dbm": "-78", "freq": "2412", "rate": "24"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def heartbeat_body(self, fake):
        with mock.patch.object(DM, "run_cmd", fake), mock.patch.object(DM.shutil, "which", return_value="/usr/bin/tailscale"):
            ts = self.dm.sample_tailscale()
        sent = {}

        def fake_api(method, path, body=None, timeout=None):
            sent.update(body or {})
            return 200, {}
        with mock.patch.object(self.dm, "api_request", side_effect=fake_api):
            self.dm.send_heartbeat(self.wifi, ts_sample=ts)
        return sent, fake

    def test_control_offline_derp_pong_rc1_reports_online(self):
        fake = FakeTailscale(status_json(online=False),
                             ping=(1, "pong from ds918plus (100.93.84.89) via DERP(hkg) in 68ms\n", "direct connection not established\n"))
        body, fake = self.heartbeat_body(fake)
        self.assertIs(body["tailscale_online"], True)
        self.assertEqual(body["tailscale_state"], "Running")
        self.assertEqual(sum(1 for c in fake.calls if " ping " in c and "--help" not in c), 1)

    def test_control_offline_peer_ping_ok_reports_online(self):
        fake = FakeTailscale(status_json(online=False), ping=(0, "pong from ds918plus (100.93.84.89) via 192.168.1.2:41641 in 5ms\n", ""))
        body, _ = self.heartbeat_body(fake)
        self.assertIs(body["tailscale_online"], True)

    def test_control_offline_peer_ping_fail_reports_offline(self):
        fake = FakeTailscale(status_json(online=False), ping=(1, "", "ping \"100.93.84.89\" timed out\nno reply\n"))
        body, _ = self.heartbeat_body(fake)
        self.assertIs(body["tailscale_online"], False)

    def test_backend_stopped_reports_offline_without_ping(self):
        fake = FakeTailscale(status_json(backend="Stopped", online=False))
        body, fake = self.heartbeat_body(fake)
        self.assertIs(body["tailscale_online"], False)
        self.assertFalse(any(" ping --c" in c for c in fake.calls))


if __name__ == "__main__":
    unittest.main()
