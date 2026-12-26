#!/usr/bin/env python3
"""Unit tests for Pi daemon structured connectivity logging (5 basic milestones, advanced logs, offline ring buffer, reconnect sync + dedup, Tailscale heartbeat)."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(os.path.dirname(DAEMON_DIR))
SERVER_APP_DIR = os.path.join(REPO_ROOT, "server", "app")
sys.path.insert(0, DAEMON_DIR)
sys.path.insert(0, SERVER_APP_DIR)

import daemon as DM
import teslausb_web as WEB


class ConnectivityDaemonTest(unittest.TestCase):
    API_TOK = "test-api-token-dm-conn"
    DAEMON_TOK = "test-daemon-token-dm-conn"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-dm-conn-")
        self.state_dir = os.path.join(self.tmp, "daemon-state")
        self.run_dir = os.path.join(self.tmp, "daemon-run")
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.run_dir, exist_ok=True)
        self.cfg = {
            "server_url": "",
            "daemon_token": self.DAEMON_TOK,
            "state_dir": self.state_dir,
            "run_dir": self.run_dir,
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

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_all_five_basic_milestones_and_no_steady_state_spam(self):
        t0 = 1766448000.0
        scan = {"ok": True, "networks": [{"ssid": "Green_B2", "rssi_dbm": -79, "freq": 2412}], "error": None}
        wifi = {"ssid": "Green_B2", "signal_dbm": "-80", "freq": "2412", "rate": "65"}
        ts_up = {"available": True, "online": True, "state": "Running", "ip": "100.64.0.9", "hostname": "teslausb-m4-test", "derp": "hkg", "health": [], "error": None}

        # 1) Initial full connect emits 4 basic milestones: ssid_scan, ssid_connected, tailscale_connected, nas_connected
        self.dm._last_heartbeat_latency_ms = 35
        ev1 = self.dm.evaluate_connectivity(wifi, ts_up, nas_up=True, scan_result=scan, now=t0)
        self.assertEqual([e["step"] for e in ev1], ["ssid_scan", "ssid_connected", "tailscale_connected", "nas_connected"])
        self.assertTrue(all(e["tier"] == "basic" for e in ev1))
        self.assertEqual(ev1[0]["rssi_dbm"], -79)
        self.assertEqual(ev1[1]["ssid"], "Green_B2")
        self.assertEqual(ev1[1]["rssi_dbm"], -80)

        # 2) Steady-state ticks with small RSSI jitter (<= 2 dBm) emit ZERO events (no spam!)
        ev2 = self.dm.evaluate_connectivity(
            {"ssid": "Green_B2", "signal_dbm": "-81", "freq": "2412", "rate": "65"},
            ts_up, nas_up=True, now=t0 + 15
        )
        self.assertEqual(ev2, [])

        # 3) Significant RSSI drop (>= 5 dBm) emits advanced wifi_rssi_update only
        ev3 = self.dm.evaluate_connectivity(
            {"ssid": "Green_B2", "signal_dbm": "-87", "freq": "2412", "rate": "24"},
            ts_up, nas_up=True, now=t0 + 30
        )
        self.assertEqual(len(ev3), 1)
        self.assertEqual(ev3[0]["tier"], "advanced")
        self.assertEqual(ev3[0]["step"], "wifi_rssi_update")
        self.assertEqual(ev3[0]["rssi_dbm"], -87)

        # 4) NAS error while Wi-Fi + Tailscale still up -> basic error with failed_step='nas_connected'
        self.dm.cfg["server_url"] = "http://127.0.0.1:9999"
        wifi_weak = {"ssid": "Green_B2", "signal_dbm": "-87", "freq": "2412", "rate": "24"}
        ev4 = self.dm.evaluate_connectivity(wifi_weak, ts_up, nas_up=False, nas_error="timed out", now=t0 + 45)
        # legacy error event is kept; the explicit nas_disconnected event is appended after it
        self.assertEqual([e["step"] for e in ev4], ["error", "nas_disconnected"])
        self.assertEqual(ev4[0]["tier"], "basic")
        self.assertEqual(ev4[0]["step"], "error")
        self.assertEqual(ev4[0]["failed_step"], "nas_connected")

        # 5) Tailscale drops -> basic error with failed_step='tailscale_connected'
        ts_down = {"available": True, "online": False, "state": "Stopped", "ip": None, "hostname": "teslausb-m4-test", "derp": None, "health": [], "error": "Tailscale Stopped"}
        ev5 = self.dm.evaluate_connectivity(wifi_weak, ts_down, nas_up=False, now=t0 + 60)
        # legacy error event is kept; the explicit tailscale_disconnected event is appended after it
        self.assertEqual([e["step"] for e in ev5], ["error", "tailscale_disconnected"])
        self.assertEqual(ev5[0]["tier"], "basic")
        self.assertEqual(ev5[0]["step"], "error")
        self.assertEqual(ev5[0]["failed_step"], "tailscale_connected")

        # 6) Wi-Fi drops -> basic error with failed_step='ssid_connected'
        wifi_down = {"ssid": "-", "signal_dbm": "-", "freq": "-", "rate": "-"}
        ev6 = self.dm.evaluate_connectivity(wifi_down, ts_down, nas_up=False, now=t0 + 75)
        # legacy error event is kept; the explicit wifi_disconnected event is appended after it
        self.assertEqual([e["step"] for e in ev6], ["error", "wifi_disconnected"])
        self.assertEqual(ev6[0]["tier"], "basic")
        self.assertEqual(ev6[0]["step"], "error")
        self.assertEqual(ev6[0]["failed_step"], "ssid_connected")
        self.assertEqual(ev6[0]["ssid"], "Green_B2")

    def test_offline_persistence_reconnect_sync_dedup_and_tailscale_heartbeat(self):
        # Record events while completely offline (server_url empty)
        t0 = time.time() - 30
        self.dm.evaluate_connectivity(
            {"ssid": "Green_B2", "signal_dbm": "-82", "freq": "2412", "rate": "54"},
            {"available": True, "online": False, "state": "Starting", "ip": None, "hostname": "teslausb-m4-test", "derp": None, "health": [], "error": "Tailscale Starting"},
            nas_up=False,
            scan_result={"ok": True, "networks": [{"ssid": "Green_B2", "rssi_dbm": -82, "freq": 2412}], "error": None},
            now=t0,
        )
        # Verify offline ring buffer persisted under STATE_DIR
        self.assertTrue(os.path.isfile(self.dm.conn_events_file))
        stored = self.dm.read_connectivity_events(since_seq=0)
        self.assertEqual(len(stored), 3)  # ssid_scan, ssid_connected, error(tailscale_connected)

        # Now bring up a real teslausb-server and reconnect
        srv_tmp = tempfile.mkdtemp(prefix="teslausb-srv-e2e-conn-")
        os.environ["API_TOKEN"] = self.API_TOK
        os.environ["DAEMON_TOKEN"] = self.DAEMON_TOK
        srv = WEB.create_server(
            bind="127.0.0.1",
            port=0,
            state_dir=os.path.join(srv_tmp, "state"),
            cam_root=os.path.join(srv_tmp, "cam"),
            partial_dir=os.path.join(srv_tmp, "partial"),
            chime_dir=os.path.join(srv_tmp, "chime"),
            trash_dir=os.path.join(srv_tmp, "trash"),
            start_live=False,
        )
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            self.dm.cfg["server_url"] = "http://127.0.0.1:%d" % srv.server_address[1]
            ts_up = {"available": True, "online": True, "state": "Running", "ip": "100.64.0.77", "hostname": "teslausb-m4-test", "derp": "hkg", "health": [], "error": None}
            wifi = {"ssid": "Green_B2", "signal_dbm": "-80", "freq": "2412", "rate": "65"}

            # Heartbeat sends Tailscale status
            ok = self.dm.send_heartbeat(wifi, ts_sample=ts_up)
            self.assertTrue(ok)
            self.dm.evaluate_connectivity(wifi, ts_up, nas_up=True, now=t0 + 15)

            # Sync all offline + new events
            pushed = self.dm.push_connectivity_events()
            self.assertEqual(pushed, 5)
            # Second push sends 0 because acked_seq advanced
            self.assertEqual(self.dm.push_connectivity_events(), 0)

            # Acknowledged events are pruned from the local ring buffer after the successful push
            self.assertEqual(self.dm.read_connectivity_events(since_seq=0), [])
            # Server-side dedup by event id still protects against re-delivery (e.g. crash before ack write)
            self.assertEqual(self.dm.push_connectivity_events(), 0)

            # Query server API to confirm exact count (no duplicates) and Tailscale heartbeat fields
            req = urllib.request.Request(
                self.dm.cfg["server_url"] + "/api/v1/connectivity-logs?level=basic",
                headers={"Authorization": "Bearer " + self.API_TOK},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["count"], 5)
            self.assertEqual(data["summary"]["last_disconnect_step"], "tailscale_connected")

            req2 = urllib.request.Request(
                self.dm.cfg["server_url"] + "/api/v1/status",
                headers={"Authorization": "Bearer " + self.API_TOK},
            )
            with urllib.request.urlopen(req2, timeout=5) as resp:
                status_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(status_data["daemon"]["tailscale_online"])
            self.assertEqual(status_data["daemon"]["tailscale_state"], "Running")
            self.assertEqual(status_data["daemon"]["tailscale_ip"], "100.64.0.77")
            self.assertEqual(status_data["daemon"]["tailscale_hostname"], "teslausb-m4-test")
        finally:
            srv.shutdown()
            srv.server_close()
            srv.control.close()
            shutil.rmtree(srv_tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
