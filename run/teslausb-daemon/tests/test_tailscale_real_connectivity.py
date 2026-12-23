#!/usr/bin/env python3
"""Tailscale state must come from Tailscale itself (status + peer ping), and Step 4 (NAS) must follow Step 3."""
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


def status_json(backend="Running", online=True, health=None):
    return json.dumps({
        "BackendState": backend,
        "Self": {"Online": online, "TailscaleIPs": ["100.119.244.6"], "HostName": "teslausb-m4-test", "Relay": "hkg"},
        "Health": health or [],
    })


class FakeTailscale:
    def __init__(self, status, ping=None):
        self.status = status
        self.ping = ping  # (rc, out, err)
        self.calls = []

    def __call__(self, cmd, extra_args=None, timeout=60):
        self.calls.append(cmd)
        if " status --json" in cmd:
            return 0, self.status, ""
        if " ping --help" in cmd:
            return 0, "FLAGS\n  --c value\n  --timeout value\n", ""
        if " ping " in cmd:
            return self.ping
        raise AssertionError("unexpected cmd %s" % cmd)


class TailscaleRealConnectivityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-ts-real-")
        self.cfg = {
            "server_url": "http://ds918plus.tail049ba5.ts.net:8897",
            "daemon_token": "t",
            "state_dir": os.path.join(self.tmp, "state"),
            "run_dir": os.path.join(self.tmp, "run"),
            "teslacam_link_dir": os.path.join(self.tmp, "TeslaCam"),
            "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true",
            "enable_gadget_cmd": "true",
            "mount_cam_cmd": "true",
            "umount_cam_cmd": "true",
            "restart_teslausb_cmd": "true",
            "chime_cmd": "",
            "wifi_iface": "wlan0",
            "poll_timeout": 2.0,
            "heartbeat_interval": 1.0,
            "wifi_beat_interval": 300.0,
        }
        self.dm = DM.DaemonController(self.cfg)
        self.wifi = {"ssid": "Green_B2", "signal_dbm": "-80", "freq": "2412", "rate": "65"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sample(self, fake):
        with mock.patch.object(DM.shutil, "which", return_value="/usr/bin/tailscale"), mock.patch.object(DM, "run_cmd", side_effect=fake):
            return self.dm.sample_tailscale()

    def connect_all(self, t0):
        ts_up = {"available": True, "online": True, "state": "Running", "ip": "100.119.244.6",
                 "hostname": "teslausb-m4-test", "derp": "hkg", "health": [], "control_online": True, "error": None}
        self.dm.evaluate_connectivity(self.wifi, ts_up, nas_up=True, now=t0)
        return ts_up

    def test_running_control_offline_peer_ping_ok_is_online(self):
        fake = FakeTailscale(status_json(online=False), ping=(0, "pong from ds918plus (100.93.84.89) via 1.2.3.4:41641 in 40ms", ""))
        ts = self.sample(fake)
        self.assertTrue(ts["online"])
        self.assertIs(ts["control_online"], False)
        self.assertTrue(ts["peer_ping"]["ok"])
        self.assertIsNone(ts["error"])
        ping_calls = [c for c in fake.calls if " ping --c 1" in c]
        self.assertEqual(len(ping_calls), 1)
        self.assertIn("--timeout=3s", ping_calls[0])
        self.assertTrue(ping_calls[0].endswith(" ds918plus.tail049ba5.ts.net"))

        t0 = 1766448000.0
        self.connect_all(t0)
        ev = self.dm.evaluate_connectivity(self.wifi, ts, nas_up=True, now=t0 + 15)
        basic = [e for e in ev if e["tier"] == "basic"]
        self.assertEqual(basic, [], "control-plane blip with working peer ping must not create a Basic Tailscale error")
        # NAS step stays allowed: a NAS failure is still attributed to NAS, not Tailscale
        ev2 = self.dm.evaluate_connectivity(self.wifi, ts, nas_up=False, nas_error="timed out", now=t0 + 30)
        self.assertEqual([(e["step"], e["failed_step"]) for e in ev2 if e["tier"] == "basic"], [("error", "nas_connected"), ("nas_disconnected", None)])

    def test_running_control_offline_peer_ping_fail_is_offline_and_blocks_nas_step(self):
        fake = FakeTailscale(status_json(online=False), ping=(1, "", "no reply"))
        ts = self.sample(fake)
        self.assertFalse(ts["online"])
        self.assertIn("tailscale ping", ts["error"])
        self.assertIn("no reply", ts["error"])
        self.assertNotEqual(ts["error"], "Tailscale Running")

        t0 = 1766448000.0
        self.connect_all(t0)
        # NAS heartbeat happens to succeed in the same tick: Step 4 must NOT be emitted while Tailscale is down
        ev = self.dm.evaluate_connectivity(self.wifi, ts, nas_up=True, now=t0 + 15)
        self.assertEqual([e["step"] for e in ev], ["error", "tailscale_disconnected"])
        self.assertEqual(ev[0]["tier"], "basic")
        self.assertEqual(ev[0]["step"], "error")
        self.assertEqual(ev[0]["failed_step"], "tailscale_connected")
        self.assertNotEqual(ev[0]["error"], "Tailscale Running")
        self.assertFalse(any(e["step"] == "nas_connected" for e in ev))

        # Same while NAS is down: still only the Tailscale error, no NAS error
        ev2 = self.dm.evaluate_connectivity(self.wifi, ts, nas_up=False, nas_error="timed out", now=t0 + 30)
        self.assertFalse(any(e["failed_step"] == "nas_connected" or e["step"] == "nas_connected" for e in ev2))

    def test_backend_not_running_reports_state_and_health(self):
        fake = FakeTailscale(status_json(backend="Stopped", online=False, health=["something"]))
        ts = self.sample(fake)
        self.assertFalse(ts["online"])
        self.assertEqual(ts["error"], "Tailscale Stopped (something)")
        self.assertFalse(any(" ping --c" in c for c in fake.calls))

    def test_ordering_tailscale_offline_then_online_then_nas(self):
        t0 = 1766448000.0
        ts_up = self.connect_all(t0)
        ts_down = {"available": True, "online": False, "state": "Running", "ip": "100.119.244.6",
                   "hostname": "teslausb-m4-test", "derp": "hkg", "health": [], "control_online": False,
                   "peer_ping": {"peer": "ds918plus", "ok": False, "detail": "tailscale ping ds918plus failed: no reply"},
                   "error": "tailscale ping ds918plus failed: no reply"}
        seq = []
        seq += self.dm.evaluate_connectivity(self.wifi, ts_up, nas_up=False, nas_error="timed out", now=t0 + 10)
        seq += self.dm.evaluate_connectivity(self.wifi, ts_down, nas_up=False, nas_error="timed out", now=t0 + 20)
        # Tailscale still down but NAS reachable -> no nas_connected yet
        seq += self.dm.evaluate_connectivity(self.wifi, ts_down, nas_up=True, now=t0 + 30)
        # Tailscale back, NAS reachable -> tailscale_connected first, then nas_connected
        seq += self.dm.evaluate_connectivity(self.wifi, ts_up, nas_up=True, now=t0 + 40)
        labels = [e["step"] if e["step"] != "error" else "error:" + e["failed_step"] for e in seq if e["tier"] == "basic"]
        self.assertEqual(labels, [
            "error:nas_connected",
            "nas_disconnected",
            "error:tailscale_connected",
            "tailscale_disconnected",
            "tailscale_connected",
            "nas_connected",
        ])
        self.assertNotIn("Tailscale Running", [e.get("error") for e in seq])


if __name__ == "__main__":
    unittest.main()
