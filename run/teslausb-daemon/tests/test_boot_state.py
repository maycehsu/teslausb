#!/usr/bin/env python3
"""Pi daemon boot / power-loss detection via boot_state.json."""
import json
import os
import shutil
import sys
import tempfile
import unittest

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)
import daemon as DM


class BootStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-dm-boot-")
        self.state_dir = os.path.join(self.tmp, "teslausb-daemon")
        os.makedirs(self.state_dir)
        self.boot = os.path.join(self.tmp, "boot_id")
        self.set_boot("boot-aaaa")
        self.cfg = {
            "server_url": "", "daemon_token": "x",
            "state_dir": self.state_dir, "run_dir": os.path.join(self.tmp, "run"),
            "teslacam_link_dir": os.path.join(self.tmp, "TeslaCam"), "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true", "enable_gadget_cmd": "true", "mount_cam_cmd": "true",
            "umount_cam_cmd": "true", "restart_teslausb_cmd": "true", "chime_cmd": "",
            "wifi_iface": "wlan0", "poll_timeout": 2.0, "heartbeat_interval": 1.0,
            "wifi_beat_interval": 300.0, "boot_id_file": self.boot,
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_boot(self, v):
        with open(self.boot, "w") as f:
            f.write(v + "\n")

    def state(self):
        with open(os.path.join(self.state_dir, "boot_state.json")) as f:
            return json.load(f)

    def events(self, dm):
        return dm.read_connectivity_events(0) if hasattr(dm, "read_connectivity_events") else []

    def steps(self, dm):
        path = dm.conn_events_file
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def test_first_start_writes_state_without_event(self):
        dm = DM.DaemonController(self.cfg)
        self.assertIsNone(dm.check_boot_state(now=1000))
        st = self.state()
        self.assertEqual(st["boot_id"], "boot-aaaa")
        self.assertFalse(st["clean_shutdown"])
        self.assertEqual(self.steps(dm), [])

    def test_power_loss_reboot_emits_pi_boot(self):
        dm = DM.DaemonController(self.cfg)
        dm.check_boot_state(now=1000)          # no clean shutdown recorded
        self.set_boot("boot-bbbb")
        dm2 = DM.DaemonController(self.cfg)
        ev = dm2.check_boot_state(now=2000)
        self.assertEqual(ev["step"], "pi_boot")
        self.assertEqual(ev["tier"], "basic")
        self.assertTrue(ev["meta"]["power_loss"])
        self.assertEqual(ev["meta"]["prev_boot_id"], "boot-aaaa")
        self.assertEqual(ev["meta"]["boot_id"], "boot-bbbb")
        self.assertEqual(self.state()["boot_id"], "boot-bbbb")
        self.assertFalse(self.state()["clean_shutdown"])
        self.assertTrue(dm2._boot_power_loss)

    def test_clean_shutdown_then_reboot_is_not_power_loss(self):
        dm = DM.DaemonController(self.cfg)
        dm.check_boot_state(now=1000)
        self.assertTrue(dm.mark_clean_shutdown(now=1500))
        self.assertTrue(self.state()["clean_shutdown"])
        self.set_boot("boot-cccc")
        dm2 = DM.DaemonController(self.cfg)
        ev = dm2.check_boot_state(now=2000)
        self.assertEqual(ev["step"], "pi_boot")
        self.assertFalse(ev["meta"]["power_loss"])
        self.assertFalse(dm2._boot_power_loss)

    def test_daemon_restart_same_boot_is_not_reboot(self):
        dm = DM.DaemonController(self.cfg)
        dm.check_boot_state(now=1000)
        dm2 = DM.DaemonController(self.cfg)
        ev = dm2.check_boot_state(now=1100)
        self.assertEqual(ev["step"], "daemon_start")
        self.assertFalse(any(e["step"] == "pi_boot" for e in self.steps(dm2)))

    def test_missing_boot_id_file_is_graceful(self):
        os.unlink(self.boot)
        dm = DM.DaemonController(self.cfg)
        self.assertIsNone(dm.check_boot_state(now=1000))
        self.set_boot("boot-dddd")
        dm2 = DM.DaemonController(self.cfg)
        self.assertIsNone(dm2.check_boot_state(now=2000))

    def test_heartbeat_includes_boot_id(self):
        dm = DM.DaemonController(self.cfg)
        dm.check_boot_state(now=1000)
        sent = {}

        def fake(method, path, body=None, timeout=10):
            sent.update(body or {})
            return 200, {}
        dm.api_request = fake
        dm.send_heartbeat({"ssid": "Green_B2", "signal_dbm": "-70", "freq": "2412", "rate": "24"})
        self.assertEqual(sent.get("boot_id"), "boot-aaaa")


if __name__ == "__main__":
    unittest.main()

