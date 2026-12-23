#!/usr/bin/env python3
"""Daemon syncs Dashboard transfer-sentry settings to /mutable/teslausb-sentry.conf and reports them."""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)
import daemon as DM  # noqa: E402


class DaemonSentrySyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-sentry-daemon-")
        self.mutable = os.path.join(self.tmp, "mutable")
        cfg = {
            "server_url": "http://server:8897", "daemon_token": "t",
            "state_dir": os.path.join(self.mutable, "teslausb-daemon"), "run_dir": os.path.join(self.tmp, "run"),
            "teslacam_link_dir": os.path.join(self.mutable, "TeslaCam"), "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true", "enable_gadget_cmd": "true", "mount_cam_cmd": "true",
            "umount_cam_cmd": "true", "restart_teslausb_cmd": "true", "chime_cmd": "",
            "wifi_iface": "wlan0", "poll_timeout": 2.0, "heartbeat_interval": 1.0,
        }
        self.dm = DM.DaemonController(cfg)
        self.conf = os.path.join(self.mutable, "teslausb-sentry.conf")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def heartbeat(self):
        sent = {}

        def fake_api(method, path, body=None, timeout=None):
            sent.update(body or {})
            return 200, {}
        wifi = {"ssid": "S", "signal_dbm": "-70", "freq": "2412", "rate": "24"}
        with mock.patch.object(self.dm, "api_request", side_effect=fake_api):
            self.dm.send_heartbeat(wifi)
        return sent

    def test_conf_path_is_under_mutable_sibling_of_state_dir(self):
        self.assertEqual(self.dm.sentry_conf_file, self.conf)

    def test_sync_writes_shell_readable_conf(self):
        self.dm.sync_from_poll_payload(dict(version=2, upload_paused=dict(paused=False),
                                            sentry_settings=dict(sentry_on_transfer=True, sentry_min_battery_pct=25)))
        txt = open(self.conf).read()
        self.assertIn("SENTRY_ON_TRANSFER=1\n", txt)
        self.assertIn("SENTRY_MIN_BATTERY_PCT=25\n", txt)
        self.assertEqual(self.dm.read_sentry_conf(), (True, 25))
        body = self.heartbeat()
        self.assertIs(body["synced_sentry_on_transfer"], True)
        self.assertEqual(body["synced_sentry_min_battery_pct"], 25)

    def test_sync_off(self):
        self.dm.sync_from_poll_payload(dict(sentry_settings=dict(sentry_on_transfer=False, sentry_min_battery_pct=0)))
        self.assertIn("SENTRY_ON_TRANSFER=0\n", open(self.conf).read())
        self.assertEqual(self.heartbeat()["synced_sentry_on_transfer"], False)

    def test_invalid_settings_ignored(self):
        self.dm.sync_from_poll_payload(dict(sentry_settings=dict(sentry_on_transfer=True, sentry_min_battery_pct=20)))
        for bad in (dict(sentry_on_transfer="yes", sentry_min_battery_pct=20),
                    dict(sentry_on_transfer=True, sentry_min_battery_pct=150),
                    dict(sentry_on_transfer=True, sentry_min_battery_pct=True), None, "x"):
            self.dm.sync_from_poll_payload(dict(sentry_settings=bad))
        self.assertEqual(self.dm.read_sentry_conf(), (True, 20))

    def test_no_conf_before_first_sync_reports_nothing(self):
        body = self.heartbeat()
        self.assertNotIn("synced_sentry_on_transfer", body)

    def test_battery_state_reported(self):
        with open(os.path.join(self.mutable, "teslausb-battery.state"), "w") as f:
            f.write("LAST_BATTERY_PCT=64\nLAST_BATTERY_AT=1798000000\nLAST_SENTRY_DECISION=enabled\n")
        body = self.heartbeat()
        self.assertEqual(body["last_battery_pct"], 64)
        self.assertEqual(body["last_battery_at"], 1798000000)
        self.assertEqual(body["last_sentry_decision"], "enabled")

    def test_quick_sync_applies_settings(self):
        payload = dict(version=3, sentry_settings=dict(sentry_on_transfer=False, sentry_min_battery_pct=30), commands=[])
        with mock.patch.object(self.dm, "api_request", return_value=(200, payload)):
            self.assertTrue(self.dm.quick_sync())
        self.assertEqual(self.dm.read_sentry_conf(), (False, 30))


if __name__ == "__main__":
    unittest.main()
