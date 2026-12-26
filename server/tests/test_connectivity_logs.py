#!/usr/bin/env python3
"""Unit tests for structured Basic/Advanced connectivity logs API, dedup, dashboard toggle, and Tailscale heartbeat fallback."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(SERVER_ROOT, "app")
sys.path.insert(0, APP_DIR)

import teslausb_web as WEB


class ConnectivityLogsServerTest(unittest.TestCase):
    API_TOK = "test-api-token-conn"
    DAEMON_TOK = "test-daemon-token-conn"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-conn-test-")
        self.state_dir = os.path.join(self.tmp, "state")
        self.cam_dir = os.path.join(self.tmp, "teslacam")
        self.partial_dir = os.path.join(self.tmp, "partial")
        self.chime_dir = os.path.join(self.tmp, "chimes")
        self.trash_dir = os.path.join(self.tmp, "trash")
        for d in (self.state_dir, self.cam_dir, self.partial_dir, self.chime_dir, self.trash_dir):
            os.makedirs(d, exist_ok=True)
        os.environ["API_TOKEN"] = self.API_TOK
        os.environ["DAEMON_TOKEN"] = self.DAEMON_TOK
        self.srv = WEB.create_server(
            bind="127.0.0.1",
            port=0,
            state_dir=self.state_dir,
            cam_root=self.cam_dir,
            partial_dir=self.partial_dir,
            chime_dir=self.chime_dir,
            trash_dir=self.trash_dir,
            start_live=False,
        )
        self.port = self.srv.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv.control.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method, path, body=None, token=None):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                ct = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(raw) if "application/json" in ct else raw)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, raw

    def test_ingest_dedup_auth_and_basic_vs_advanced_filtering(self):
        now = time.time()
        batch = [
            {
                "id": "pi-1-1", "seq": 1, "timestamp": "2026-12-23T00:00:01Z", "ts_epoch": now - 60,
                "tier": "basic", "step": "ssid_scan", "ssid": "Green_B2", "rssi_dbm": -80,
                "detail": "Scanned 2 SSID(s); strongest Green_B2 (-80 dBm)",
                "meta": {"candidates": [{"ssid": "Green_B2", "rssi_dbm": -80}]},
            },
            {
                "id": "pi-1-2", "seq": 2, "timestamp": "2026-12-23T00:00:03Z", "ts_epoch": now - 55,
                "tier": "basic", "step": "ssid_connected", "ssid": "Green_B2", "rssi_dbm": -80,
                "detail": "Connected to Green_B2 (-80 dBm)",
            },
            {
                "id": "pi-1-3", "seq": 3, "timestamp": "2026-12-23T00:00:05Z", "ts_epoch": now - 50,
                "tier": "basic", "step": "tailscale_connected", "ssid": "Green_B2", "rssi_dbm": -80,
                "detail": "Tailscale connected (teslausb-m4-test, DERP=hkg)",
                "meta": {"backend_state": "Running", "derp": "hkg"},
            },
            {
                "id": "pi-1-4", "seq": 4, "timestamp": "2026-12-23T00:00:07Z", "ts_epoch": now - 45,
                "tier": "basic", "step": "nas_connected", "ssid": "Green_B2", "rssi_dbm": -80,
                "detail": "NAS server connected (38 ms)", "meta": {"latency_ms": 38},
            },
            {
                "id": "pi-1-5", "seq": 5, "timestamp": "2026-12-23T00:00:20Z", "ts_epoch": now - 30,
                "tier": "advanced", "step": "wifi_rssi_update", "ssid": "Green_B2", "rssi_dbm": -86,
                "detail": "Wi-Fi signal -86 dBm",
            },
            {
                "id": "pi-1-6", "seq": 6, "timestamp": "2026-12-23T00:00:35Z", "ts_epoch": now - 15,
                "tier": "basic", "step": "error", "failed_step": "tailscale_connected",
                "ssid": "Green_B2", "rssi_dbm": -86,
                "error": "Tailscale DERP timeout", "detail": "Tailscale not connected",
            },
            {
                "id": "pi-1-7", "seq": 7, "timestamp": "2026-12-23T00:00:40Z", "ts_epoch": now - 10,
                "tier": "advanced", "step": "nas_retry", "ssid": "Green_B2", "rssi_dbm": -86,
                "error": "timeout", "detail": "NAS retry",
            },
        ]

        # Auth split: API token cannot POST to daemon endpoint
        st, _ = self._req("POST", "/api/v1/daemon/connectivity-logs", {"events": batch}, token=self.API_TOK)
        self.assertEqual(st, 401)
        # Daemon token succeeds
        st, res = self._req("POST", "/api/v1/daemon/connectivity-logs", {"events": batch}, token=self.DAEMON_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(res["ingested"], 7)
        self.assertEqual(res["duplicates"], 0)

        # Re-posting same batch deduplicates cleanly
        st, res2 = self._req("POST", "/api/v1/daemon/connectivity-logs", {"events": batch}, token=self.DAEMON_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(res2["ingested"], 0)
        self.assertEqual(res2["duplicates"], 7)
        self.assertEqual(res2["total"], 7)

        # Auth split: daemon token cannot GET user connectivity-logs
        st, _ = self._req("GET", "/api/v1/connectivity-logs?level=basic", token=self.DAEMON_TOK)
        self.assertEqual(st, 401)

        # Basic level returns only the 5 basic events
        st, basic = self._req("GET", "/api/v1/connectivity-logs?level=basic", token=self.API_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(basic["level"], "basic")
        self.assertEqual(basic["count"], 5)
        self.assertTrue(all(e["tier"] == "basic" for e in basic["events"]))
        self.assertEqual(basic["summary"]["last_disconnect_step"], "tailscale_connected")
        self.assertEqual(basic["summary"]["last_error"]["error"], "Tailscale DERP timeout")
        self.assertEqual(basic["summary"]["counts"]["basic"], 5)
        self.assertEqual(basic["summary"]["counts"]["advanced"], 2)
        self.assertEqual(basic["summary"]["counts"]["errors"], 1)
        for step in ("ssid_scan", "ssid_connected", "tailscale_connected", "nas_connected"):
            self.assertIsNotNone(basic["summary"]["milestones"][step])

        # Advanced level returns all 7 events (basic + advanced)
        st, adv = self._req("GET", "/api/v1/connectivity-logs?level=advanced", token=self.API_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(adv["level"], "advanced")
        self.assertEqual(adv["count"], 7)
        self.assertIn("wifi_rssi_update", {e["step"] for e in adv["events"]})
        self.assertIn("nas_retry", {e["step"] for e in adv["events"]})

        # Invalid level rejected
        st, _ = self._req("GET", "/api/v1/connectivity-logs?level=invalid", token=self.API_TOK)
        self.assertEqual(st, 400)

        # OpenAPI includes new endpoints
        st, spec = self._req("GET", "/api/v1/openapi.json")
        self.assertEqual(st, 200)
        self.assertIn("/api/v1/connectivity-logs", spec["paths"])
        self.assertIn("/api/v1/daemon/connectivity-logs", spec["paths"])

    def test_tailscale_heartbeat_fallback_and_dashboard_rendering(self):
        # Force local tailscale binary lookup to return None (simulating Docker container)
        orig_ts = self.srv.src._tailscale_local
        self.srv.src._tailscale_local = lambda: None
        try:
            # Post heartbeat with Tailscale telemetry
            st, hb = self._req(
                "POST",
                "/api/v1/daemon/heartbeat",
                {
                    "daemon_version": "1.0.0",
                    "current_ssid": "Green_B2",
                    "signal_dbm": -80,
                    "tailscale_online": True,
                    "tailscale_state": "Running",
                    "tailscale_ip": "100.64.0.42",
                    "tailscale_hostname": "teslausb-m4-test",
                    "tailscale_derp": "hkg",
                },
                token=self.DAEMON_TOK,
            )
            self.assertEqual(st, 200)
            self.assertTrue(hb["daemon"]["tailscale_online"])
            self.assertEqual(hb["daemon"]["tailscale_hostname"], "teslausb-m4-test")

            # Ingest basic + advanced events
            now = time.time()
            self._req(
                "POST",
                "/api/v1/daemon/connectivity-logs",
                {
                    "events": [
                        {"id": "ui-1", "seq": 1, "ts_epoch": now - 20, "tier": "basic", "step": "ssid_connected", "ssid": "Green_B2", "rssi_dbm": -80, "detail": "Connected to Green_B2"},
                        {"id": "ui-2", "seq": 2, "ts_epoch": now - 15, "tier": "advanced", "step": "wifi_rssi_update", "ssid": "Green_B2", "rssi_dbm": -85, "detail": "ADV_ONLY_SIGNAL_MARKER"},
                        {"id": "ui-3", "seq": 3, "ts_epoch": now - 10, "tier": "basic", "step": "error", "failed_step": "nas_connected", "ssid": "Green_B2", "rssi_dbm": -85, "error": "NAS timeout"},
                    ]
                },
                token=self.DAEMON_TOK,
            )

            # GET /api/v1/status reflects tailscale telemetry and connectivity_summary
            st, status_json = self._req("GET", "/api/v1/status", token=self.API_TOK)
            self.assertEqual(st, 200)
            self.assertTrue(status_json["daemon"]["tailscale_online"])
            self.assertEqual(status_json["connectivity_summary"]["last_disconnect_step"], "nas_connected")

            # GET / renders the single Pi status as 已上線 (daemon connected; NOT 未知!); the Basic log view moved to /diagnostics (Phase 1 tabs)
            st, html = self._req("GET", "/web/partial/overview")
            self.assertEqual(st, 200)
            self.assertIn("teslausb-m4-test", html)
            self.assertIn("Pi 已上線", html)
            self.assertNotIn("lk-t", html)
            self.assertNotIn("><i></i>未知<", html)
            st, dhtml = self._req("GET", "/web/partial/diagnostics")
            self.assertEqual(st, 200)
            self.assertIn("上次斷線步驟：連上 Server", dhtml)
            self.assertIn("class='scard", dhtml)   # Basic view now shows connection-session cards
            self.assertNotIn("ADV_ONLY_SIGNAL_MARKER", dhtml)
            st, dhtml = self._req("GET", "/web/partial/diagnostics?level=advanced")
            self.assertEqual(st, 200)
            self.assertIn("② 連上 SSID", dhtml)
            self.assertIn("⑤ 錯誤 · 連上 Server", dhtml)

            # GET /fragment/live?wifi=1&conn_level=advanced shows advanced events too
            st, adv_html = self._req("GET", "/fragment/live?wifi=1&conn_level=advanced")
            self.assertEqual(st, 200)
            self.assertIn("ADV_ONLY_SIGNAL_MARKER", adv_html)
            self.assertIn("訊號更新", adv_html)

            # GET /web/connectivity-logs returns JSON for UI
            st, wjson = self._req("GET", "/web/connectivity-logs?level=basic")
            self.assertEqual(st, 200)
            self.assertEqual(wjson["count"], 2)
        finally:
            self.srv.src._tailscale_local = orig_ts


if __name__ == "__main__":
    unittest.main()
