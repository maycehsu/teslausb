"""Tests for async page shells, background partial endpoints, on-demand 連線詳情, gzip, and O(1) session perf."""
import gzip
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

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import config as CFG
import conn_sessions as CS
import control as CTRL
import teslausb_web as WEB


class PerfAndFastPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tsusb-perf-")
        self.ctrl = CTRL.ControlStore(self.tmp)
        now = time.time()
        evs = []
        for i in range(12):
            base = now - (12 - i) * 3600
            evs.extend([
                {"id": f"e-{i}-1", "seq": 1, "ts_epoch": base, "tier": "basic", "step": "ssid_connected", "ssid": "Green_B2", "rssi_dbm": -62},
                {"id": f"e-{i}-2", "seq": 2, "ts_epoch": base + 5, "tier": "basic", "step": "tailscale_connected", "ssid": "Green_B2"},
                {"id": f"e-{i}-3", "seq": 3, "ts_epoch": base + 10, "tier": "basic", "step": "nas_connected", "ssid": "Green_B2"},
                {"id": f"e-{i}-4", "seq": 4, "ts_epoch": base + 40, "tier": "basic", "step": "wifi_disconnected", "ssid": "Green_B2"},
            ])
        self.ctrl.ingest_connectivity_events(evs)
        self.data = {
            "sessions": [
                {"start": now - (12 - i) * 3600 + 12, "end": now - (12 - i) * 3600 + 35, "bytes": 10 * 1048576, "files": 4, "status": "ok", "speed": 0.43}
                for i in range(12)
            ],
            "marks": {},
            "plans": [],
        }

    def tearDown(self):
        self.ctrl.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unchanged_fast_path_skips_archive_reads(self):
        # Warm up: first sync materializes connection_sessions + summary_json + fast_sig
        first = CS.list_session_summaries(self.ctrl, self.data)
        self.assertEqual(len(first), 12)
        self.assertNotIn("events", first[0])
        self.assertGreater(first[0].get("event_count", 0), 0)

        # Trap expensive archive reads — they MUST NOT be called when inputs did not change
        def boom(*a, **kw):
            raise AssertionError("Expensive archive read called on unchanged fast path!")

        orig_src = self.ctrl.get_session_sources
        orig_arch = self.ctrl.get_connection_event_archive
        orig_all = self.ctrl.list_all_connectivity_events
        try:
            self.ctrl.get_session_sources = boom
            self.ctrl.get_connection_event_archive = boom
            self.ctrl.list_all_connectivity_events = boom

            summaries = CS.list_session_summaries(self.ctrl, self.data)
            self.assertEqual(len(summaries), 12)

            latest = CS.latest_session(self.ctrl, self.data)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["session_id"], summaries[0]["session_id"])

            detail = CS.get_session_detail(self.ctrl, latest["session_id"], data=self.data)
            self.assertIsNotNone(detail)
            self.assertIn("events", detail)
            self.assertGreater(len(detail["events"]), 0)
        finally:
            self.ctrl.get_session_sources = orig_src
            self.ctrl.get_connection_event_archive = orig_arch
            self.ctrl.list_all_connectivity_events = orig_all

    def test_overview_reads_limited_summaries_not_all_payloads(self):
        CS.list_session_summaries(self.ctrl, self.data)
        calls = {"payloads": 0, "summaries": []}
        orig_list = self.ctrl.list_connection_sessions
        orig_sum = self.ctrl.list_connection_session_summaries

        def track_list(limit=None):
            calls["payloads"] += 1
            return orig_list(limit=limit)

        def track_sum(limit=None):
            calls["summaries"].append(limit)
            return orig_sum(limit=limit)

        try:
            self.ctrl.list_connection_sessions = track_list
            self.ctrl.list_connection_session_summaries = track_sum
            ov_data = dict(self.data, daily={}, error=None, online=False, origin="test", ts_meta={}, live=None)
            html = WEB.overview_html(ov_data, 14, 20, ctrl=self.ctrl)
            self.assertEqual(calls["payloads"], 0)
            # 8 for the hero / latest session, then up to 60 summaries so 最近活動 can skip 無檔案待傳
            self.assertEqual(calls["summaries"], [8, 60])
            self.assertIn("12 段連線", html)
        finally:
            self.ctrl.list_connection_sessions = orig_list
            self.ctrl.list_connection_session_summaries = orig_sum


class AsyncShellsAndGzipHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tsusb-async-http-")
        cls.state = os.path.join(cls.tmp, "state")
        cls.cam = os.path.join(cls.tmp, "cam")
        os.makedirs(cls.state, exist_ok=True)
        os.makedirs(cls.cam, exist_ok=True)
        cls._old_state = os.environ.get("TESLAUSB_MON")
        os.environ["TESLAUSB_MON"] = cls.state
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=cls.state, cam_root=cls.cam)
        cls.port = cls.srv.server_address[1]
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()

        now = time.time()
        cls.srv.control.ingest_connectivity_events([
            {"id": "a-1", "seq": 1, "ts_epoch": now - 120, "tier": "basic", "step": "ssid_connected", "ssid": "Green_B2", "rssi_dbm": -61},
            {"id": "a-2", "seq": 2, "ts_epoch": now - 115, "tier": "basic", "step": "tailscale_connected", "ssid": "Green_B2"},
            {"id": "a-3", "seq": 3, "ts_epoch": now - 110, "tier": "basic", "step": "nas_connected", "ssid": "Green_B2"},
            {"id": "a-4", "seq": 4, "ts_epoch": now - 80, "tier": "basic", "step": "wifi_disconnected", "ssid": "Green_B2"},
        ])

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        if cls._old_state is None:
            os.environ.pop("TESLAUSB_MON", None)
        else:
            os.environ["TESLAUSB_MON"] = cls._old_state
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, path, headers=None):
        r = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_four_main_shells_are_fast_with_skeleton_and_async_loader(self):
        cases = [
            ("/", "/web/partial/overview", "overview"),
            ("/cam", "/web/partial/cam", "cam"),
            ("/diagnostics", "/web/partial/diagnostics", "diagnostics"),
            ("/settings", "/web/partial/settings", "settings"),
        ]
        for path, partial_url, ckey in cases:
            code, _, raw = self.req(path)
            body = raw.decode("utf-8")
            self.assertEqual(code, 200, path)
            self.assertIn("id='tabbar'", body, path)
            self.assertIn("data-async-url='%s'" % partial_url, body, path)
            self.assertIn("data-cache-key='%s'" % ckey, body, path)
            self.assertIn("sk-card", body, path)
            self.assertIn("TSUSB_LOAD_ASYNC", body, path)

    def test_partial_endpoints_and_on_demand_session_detail(self):
        for path in ("/web/partial/overview", "/web/partial/cam", "/web/partial/diagnostics", "/web/partial/settings"):
            code, _, raw = self.req(path)
            self.assertEqual(code, 200, path)
            self.assertGreater(len(raw), 50, path)

        # /web/partial/diagnostics cards should reference on-demand detail URL, NOT embed <template class='dtpl'> for persisted sessions
        code, _, raw = self.req("/web/partial/diagnostics")
        diag = raw.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("data-detail-url='/web/partial/session/", diag)
        # Extract the session_id from data-session-id
        import re
        m = re.search(r"data-session-id='([^']+)'", diag)
        self.assertIsNotNone(m, "Expected data-session-id on persisted session card")
        sid = m.group(1)
        # Session cards with session_id should NOT embed dtpl
        scard_chunk = diag[diag.index("id='connlog-panel'"):diag.index("<h2>Wi-Fi 訊號紀錄</h2>")]
        self.assertNotIn("<template class='dtpl'>", scard_chunk)

        # Fetch on-demand session detail
        code, _, raw = self.req("/web/partial/session/" + sid)
        det = raw.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn("dv-hero", det)
        self.assertIn("Green_B2", det)
        self.assertIn("詳細時間軸與原始紀錄", det)

        # Query alias /web/session-detail?id=...
        code2, _, raw2 = self.req("/web/session-detail?id=" + sid)
        self.assertEqual(code2, 200)
        self.assertEqual(raw, raw2)

        # Unknown session returns 404
        code404, _, _ = self.req("/web/partial/session/does-not-exist")
        self.assertEqual(code404, 404)

    def test_gzip_compression_header_and_roundtrip(self):
        code_raw, h_raw, raw = self.req("/diagnostics")
        self.assertEqual(code_raw, 200)
        self.assertNotEqual(h_raw.get("Content-Encoding"), "gzip")
        self.assertEqual(h_raw.get("Vary"), "Accept-Encoding")

        code_gz, h_gz, gz = self.req("/diagnostics", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(code_gz, 200)
        self.assertEqual(h_gz.get("Content-Encoding"), "gzip")
        self.assertEqual(h_gz.get("Vary"), "Accept-Encoding")
        self.assertLess(len(gz), len(raw))
        self.assertEqual(gzip.decompress(gz), raw)


if __name__ == "__main__":
    unittest.main()
