#!/usr/bin/env python3
"""Tests for the Phase 1 dashboard redesign: 4-tab shell, PWA assets, /diagnostics, /settings, /api/v1 aliases."""
import json
import re
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import teslausb_web as WEB  # noqa: E402


class PwaDashboardTest(unittest.TestCase):
    API_TOK = "test-api-token-pwa"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-pwa-test-")
        self._old = os.environ.get("API_TOKEN")
        os.environ["API_TOKEN"] = self.API_TOK
        mk = lambda n: os.path.join(self.tmp, n)
        for n in ("state", "cam", "partial", "chimes"):
            os.makedirs(mk(n), exist_ok=True)
        self.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=mk("state"), cam_root=mk("cam"),
                                     partial_dir=mk("partial"), chime_dir=mk("chimes"),
                                     trash_dir=os.path.join(mk("state"), "trash"), start_live=False)
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.control.close()
        if self._old is None:
            os.environ.pop("API_TOKEN", None)
        else:
            os.environ["API_TOKEN"] = self._old

    def req(self, method, path, body=None, headers=None, token=None):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=data, method=method)
        for k, v in (headers or {}).items():
            r.add_header(k, v)
        if token:
            r.add_header("Authorization", "Bearer " + token)
        if data is not None and "Content-Type" not in (headers or {}):
            r.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", ""), e.read()

    def test_new_routes_status_and_types(self):
        for path, ctype in (("/diagnostics", "text/html"), ("/settings", "text/html"),
                            ("/manifest.webmanifest", "application/manifest+json"),
                            ("/sw.js", "application/javascript"), ("/apple-touch-icon.png", "image/png"),
                            ("/icon.svg", "image/svg+xml"), ("/icon-512.png", "image/png"),
                            ("/fragment/overview", "text/html"), ("/manage", "text/html"), ("/manage/storage", "text/html")):
            st, ct, body = self.req("GET", path)
            self.assertEqual(st, 200, path)
            self.assertTrue(ct.startswith(ctype), (path, ct))
            self.assertTrue(body, path)
        st, ct, body = self.req("HEAD", "/apple-touch-icon.png")
        self.assertEqual(st, 200)
        png = self.req("GET", "/apple-touch-icon.png")[2]
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(int.from_bytes(png[16:20], "big"), 180)
        m = json.loads(self.req("GET", "/manifest.webmanifest")[2])
        self.assertEqual(m["name"], "TeslaUSB 監控")
        self.assertEqual(m["short_name"], "TeslaUSB")
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["start_url"], "/")
        self.assertTrue(m["icons"])
        sw = self.req("GET", "/sw.js")[2].decode()
        self.assertIn("addEventListener('fetch'", sw)
        self.assertNotIn("respondWith", sw)

    def test_shared_nav_and_pwa_tags_on_all_pages(self):
        for path in ("/", "/cam", "/diagnostics", "/settings", "/manage", "/manage/storage"):
            html = self.req("GET", path)[2].decode()
            self.assertIn("class='tabs-top'", html, path)
            self.assertIn("class='tabbar'", html, path)
            for label in ("總覽", "影片", "診斷", "設定"):
                self.assertIn(">%s</a>" % label, html, (path, label))
            self.assertIn("aria-current='page'", html, path)
            for tag in ("rel='manifest'", "apple-mobile-web-app-capable", "apple-mobile-web-app-status-bar-style",
                        "apple-mobile-web-app-title", "apple-touch-icon", "name='theme-color'", "viewport-fit=cover",
                        "serviceWorker.register('/sw.js'", "id='helpsheet'", "data-help-open", "safe-area-inset-bottom"):
                self.assertIn(tag, html, (path, tag))
            self.assertNotIn("<footer>", html, path)
            self.assertNotIn("<nav class='nav'>", html, path)

    def test_overview_is_clean_and_settings_holds_details(self):
        shell = self.req("GET", "/")[2].decode()
        self.assertIn("data-src='/fragment/overview'", shell)
        self.assertIn("data-async-url='/web/partial/overview'", shell)
        self.assertNotIn("由 NAS 直接量測", shell.split("id='helpsheet'")[0])
        home = self.req("GET", "/web/partial/overview")[2].decode()
        self.assertIn("id='pausebtn'", home)
        self.assertNotIn("id='gallery'", home)          # chime editor lives in settings
        self.assertNotIn("connlog-panel", home)         # raw connectivity log lives in diagnostics
        st_shell = self.req("GET", "/settings")[2].decode()
        self.assertIn("data-async-url='/web/partial/settings'", st_shell)
        st = self.req("GET", "/web/partial/settings")[2].decode()
        self.assertIn("上傳控制", st)
        self.assertIn("Pi Daemon", st)
        self.assertIn("鎖車音效", st)
        self.assertIn("排除上傳清單", st)
        self.assertIn("儲存空間", st)
        cam = self.req("GET", "/cam")[2].decode()
        self.assertIn("data-async-url='/web/partial/cam'", cam)
        self.assertIn("/api/cam/events", cam)
        cam_chrome = self.req("GET", "/web/partial/cam")[2].decode()
        self.assertIn("cambar", cam_chrome)

    def test_diagnostics_levels_and_legacy_routes(self):
        now = time.time()
        self.srv.control.ingest_connectivity_events([
            {"id": "p-1", "seq": 1, "ts_epoch": now - 20, "tier": "basic", "step": "ssid_connected", "ssid": "Home", "rssi_dbm": -60},
            {"id": "p-2", "seq": 2, "ts_epoch": now - 15, "tier": "advanced", "step": "wifi_rssi_update", "ssid": "Home", "rssi_dbm": -66, "detail": "ADV_MARK_PWA"},
            {"id": "p-3", "seq": 3, "ts_epoch": now - 10, "tier": "basic", "step": "error", "failed_step": "nas_connected", "ssid": "Home", "error": "NAS timeout"},
        ])
        basic = self.req("GET", "/web/partial/diagnostics")[2].decode()
        self.assertIn("上次斷線步驟：連上 Server", basic)
        self.assertIn("class='scard", basic)
        self.assertIn("Home", basic)
        self.assertNotIn("ADV_MARK_PWA", basic)
        adv = self.req("GET", "/web/partial/diagnostics?level=advanced")[2].decode()
        self.assertIn("ADV_MARK_PWA", adv)
        self.assertEqual(self.req("GET", "/web/connectivity-logs")[0], 200)
        self.assertIn("ADV_MARK_PWA", self.req("GET", "/fragment/live?conn_level=advanced")[2].decode())

    def test_api_v1_aliases_match_web_routes(self):
        self.assertEqual(self.req("GET", "/api/v1/control/state")[0], 401)
        a = json.loads(self.req("GET", "/api/v1/control/state", token=self.API_TOK)[2])
        b = json.loads(self.req("GET", "/web/control/state")[2])
        for k in ("daemon", "upload_paused", "pending_commands", "exclude_count"):
            self.assertEqual(a[k], b[k], k)
        st, _, body = self.req("POST", "/api/v1/control/pause", {"paused": True}, token=self.API_TOK)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["pause"]["paused"])
        self.assertTrue(json.loads(self.req("GET", "/web/control/state")[2])["upload_paused"]["paused"])
        self.assertEqual(self.req("POST", "/api/v1/control/pause", {"paused": "x"}, token=self.API_TOK)[0], 400)
        # legacy PUT still works
        self.assertEqual(self.req("PUT", "/api/v1/control/pause", {"paused": False}, token=self.API_TOK)[0], 200)
        self.srv.control.add_exclude("SavedClips", "2026-01-01_00-00-00")
        ex = json.loads(self.req("GET", "/api/v1/control/excludes", token=self.API_TOK)[2])
        self.assertEqual(len(ex["excludes"]), 1)
        st, _, body = self.req("POST", "/api/v1/control/exclude/remove",
                               {"category": "SavedClips", "event_id": "2026-01-01_00-00-00"}, token=self.API_TOK)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(self.srv.control.list_excludes(), [])
        c1 = json.loads(self.req("GET", "/api/v1/connectivity-logs?level=basic", token=self.API_TOK)[2])
        c2 = json.loads(self.req("GET", "/web/connectivity-logs?level=basic")[2])
        self.assertEqual(c1["count"], c2["count"])
        self.assertEqual(c1["events"], c2["events"])

    def test_delete_feature_still_on_hold(self):
        self.assertEqual(self.req("GET", "/api/manage/list")[0], 404)
        self.assertEqual(self.req("POST", "/api/manage/do", {"action": "delete"})[0], 404)

    def _pi_status(self, html):
        import re
        m = re.findall(r"<span class='opill( off)?' id='pi-online' data-online='([01])'><i></i>([^<]*)</span>", html)
        self.assertEqual(len(m), 1, m)
        off, flag, txt = m[0]
        return txt, flag

    def _assert_no_link_strip(self, html, path=""):
        # The overview no longer shows separate Pi / Tailscale / Server status cells.
        for bad in ("class='links3'", "class='lk ", "lk-t", "lk-s", "class='strip'", "class='dots'"):
            self.assertNotIn(bad, html, (path, bad))
        for label in ("Pi", "Tailscale", "Server"):
            self.assertNotIn("<span class='lk-t'>%s</span>" % label, html, (path, label))

    def _history(self):
        now = time.time()
        self.srv.control.ingest_connectivity_events([
            {"id": "h-1", "seq": 1, "ts_epoch": now - 600, "tier": "basic", "step": "nas_connected", "ssid": "OldWifi", "rssi_dbm": -55},
        ])

    def test_status_strip_daemon_disconnected_is_offline_everywhere(self):
        self._history()
        c = self.srv.control
        c.update_heartbeat({"daemon_version": "t", "current_ssid": "OldWifi", "signal_dbm": -55,
                            "tailscale_online": True, "tailscale_hostname": "teslausb-test"})
        with c._lock:   # make the last heartbeat older than the online TTL -> daemon disconnected, stale tailscale_online=True
            cur = c._kv_get("daemon_presence")
            cur["last_seen"] = time.time() - 3600
            c._kv_set("daemon_presence", cur)
            c._conn.commit()
        self.assertFalse(c.get_daemon_status()["connected"])
        self.assertTrue(c.get_daemon_status()["tailscale_online"])
        for path in ("/web/partial/overview", "/fragment/overview"):
            html = self.req("GET", path)[2].decode()
            self.assertEqual(self._pi_status(html), ("Pi 離線", "0"), path)
            self._assert_no_link_strip(html, path)
            strip = html.split("<div class='hero'>", 1)[1].split("<div id='livepanel'>", 1)[0]
            self.assertNotIn("OldWifi", strip, path)
            self.assertNotIn("teslausb-test", strip, path)
        diag = self.req("GET", "/web/partial/diagnostics")[2].decode()
        self.assertIn("<span class='il'>Tailscale</span><span class='iv'>離線</span>", diag)

    def test_status_strip_daemon_connected(self):
        c = self.srv.control
        c.update_heartbeat({"daemon_version": "t", "current_ssid": "LiveWifi", "tailscale_online": True})
        self.assertTrue(c.get_daemon_status()["connected"])
        html = self.req("GET", "/web/partial/overview")[2].decode()
        self.assertEqual(self._pi_status(html), ("Pi 已上線", "1"))
        self._assert_no_link_strip(html)
        self.assertIn("LiveWifi", html)
        # connected daemon reporting Tailscale offline -> still a single "Pi 已上線" (daemon reached the Server)
        c.update_heartbeat({"tailscale_online": False})
        html = self.req("GET", "/web/partial/overview")[2].decode()
        self.assertEqual(self._pi_status(html), ("Pi 已上線", "1"))
        self._assert_no_link_strip(html)

    def test_overview_single_pi_online_status_only(self):
        """Overview shows exactly one Pi online/offline status driven by the daemon connection to the Server."""
        c = self.srv.control
        # never connected -> offline
        html = self.req("GET", "/web/partial/overview")[2].decode()
        self.assertEqual(self._pi_status(html), ("Pi 離線", "0"))
        self._assert_no_link_strip(html)
        # daemon connected -> online
        c.update_heartbeat({"daemon_version": "t", "current_ssid": "LiveWifi", "tailscale_online": True})
        for path in ("/web/partial/overview", "/fragment/overview"):
            html = self.req("GET", path)[2].decode()
            self.assertEqual(self._pi_status(html), ("Pi 已上線", "1"), path)
            self._assert_no_link_strip(html, path)
            self.assertNotIn("Pi 離線", html, path)
        # daemon disconnected -> offline
        with c._lock:
            cur = c._kv_get("daemon_presence")
            cur["last_seen"] = time.time() - 3600
            c._kv_set("daemon_presence", cur)
            c._conn.commit()
        self.assertFalse(c.get_daemon_status()["connected"])
        for path in ("/web/partial/overview", "/fragment/overview"):
            html = self.req("GET", path)[2].decode()
            self.assertEqual(self._pi_status(html), ("Pi 離線", "0"), path)
            self._assert_no_link_strip(html, path)
            self.assertNotIn("Pi 已上線", html, path)
        # shell keeps background loading; diagnostics keeps the multi-stage Pi state details
        shell = self.req("GET", "/")[2].decode()
        self.assertIn("/web/partial/overview", shell)
        diag = self.req("GET", "/web/partial/diagnostics")[2].decode()
        self.assertIn("id='pistate'", diag)
        self.assertIn("Pi daemon", diag)

    def test_archive_quota(self):
        import manage as MG
        cam = os.path.join(self.tmp, "cam", "SavedClips", "2026-01-01_00-00-00")
        os.makedirs(cam, exist_ok=True)
        with open(os.path.join(cam, "2026-01-01_00-00-00-front.mp4"), "wb") as f:
            f.write(b"x" * (5 * 1024 * 1024))
        MG._SIZE_CACHE.clear()
        old = os.environ.get("ARCHIVE_QUOTA_GB")
        try:
            os.environ["ARCHIVE_QUOTA_GB"] = "500"
            MG._SIZE_CACHE.clear()
            st = json.loads(self.req("GET", "/api/storage")[2])
            q = st["quota"]
            self.assertEqual(q["bytes"], 500 * 1024 ** 3)
            self.assertEqual(q["used"], st["teslacam"]["bytes"] + st["trash"]["bytes"])
            self.assertGreaterEqual(q["used"], 5 * 1024 * 1024)
            self.assertAlmostEqual(q["pct"], round(100.0 * q["used"] / (500 * 1024 ** 3), 2))
            self.assertNotIn("volume", st)   # host disk size is never exposed
            for path in ("/web/partial/cam", "/web/partial/settings", "/manage/storage"):
                html = self.req("GET", path)[2].decode()
                self.assertIn("已用", html, path)
                self.assertIn("500.0 GB", html, path)
            os.environ.pop("ARCHIVE_QUOTA_GB", None)
            st = json.loads(self.req("GET", "/api/storage")[2])
            self.assertIsNone(st["quota"])
            self.assertNotIn("儲存配額", self.req("GET", "/web/partial/settings")[2].decode())
            os.environ["ARCHIVE_QUOTA_GB"] = "abc"
            self.assertIsNone(json.loads(self.req("GET", "/api/storage")[2])["quota"])
        finally:
            if old is None:
                os.environ.pop("ARCHIVE_QUOTA_GB", None)
            else:
                os.environ["ARCHIVE_QUOTA_GB"] = old
            MG._SIZE_CACHE.clear()

    def test_diagnostics_categories_disconnects_and_expandable_details(self):
        now = time.time()
        self.srv.control.ingest_connectivity_events([
            {"id": "c-1", "seq": 1, "ts_epoch": now - 50, "tier": "basic", "step": "error", "failed_step": "nas_connected",
             "ssid": "Home", "rssi_dbm": -70, "error": "<urlopen error timed out>", "detail": "NAS server heartbeat failed"},
            {"id": "c-2", "seq": 2, "ts_epoch": now - 40, "tier": "basic", "step": "error", "failed_step": "tailscale_connected",
             "error": "tailscale ping RAW_TS_DETAIL failed"},
            {"id": "c-3", "seq": 3, "ts_epoch": now - 30, "tier": "basic", "step": "error", "failed_step": "ssid_connected",
             "ssid": "Home", "error": "Wi-Fi disconnected (was Home)"},
            {"id": "c-4", "seq": 4, "ts_epoch": now - 20, "tier": "basic", "step": "error", "failed_step": "ssid_scan",
             "error": "No Wi-Fi SSIDs found in scan"},
            {"id": "c-5", "seq": 5, "ts_epoch": now - 10, "tier": "basic", "step": "error", "failed_step": "nas_connected",
             "error": "Permission denied (publickey) RAW_AUTH"},
        ])
        bhtml = self.req("GET", "/web/partial/diagnostics")[2].decode()
        self.assertIn("class='scard", bhtml)
        html = self.req("GET", "/web/partial/diagnostics?level=advanced")[2].decode()   # raw per-event categories live in Advanced
        log = html.split("id='connlog-panel'", 1)[1].split("<div class='sect'><h2>Wi-Fi", 1)[0]
        summaries = re.findall(r"<summary>(.*?)</summary>", log, re.S)
        labels = [re.sub(r"<[^>]+>", "|", x) for x in summaries]
        joined = " ".join(labels)
        for cat in ("連線逾時", "Tailscale 斷線", "Wi-Fi 斷線", "找不到 Wi-Fi", "驗證失敗"):
            self.assertIn(cat, joined)
        # raw technical strings are not in the visible summary line, only inside the expandable details
        self.assertNotIn("RAW_TS_DETAIL", joined)
        self.assertNotIn("RAW_AUTH", joined)
        self.assertNotIn("urlopen", joined)
        self.assertIn("RAW_TS_DETAIL", log)
        self.assertIn("<details class='lrow", log)
        self.assertIn("⑤ 錯誤 · 連上 Server", log)   # original classification kept in details

    def test_session_disconnect_categories(self):
        data = {"sessions": [
            {"start": 1000, "end": 1100, "dur": 100, "status": "ok", "files": 0, "bytes": 0, "speed": None},
            {"start": 2000, "end": 2300, "dur": 300, "status": "ok", "files": 12, "bytes": 5000, "speed": 1.5},
            {"start": 3000, "end": 3100, "dur": 100, "status": "interrupted", "files": 2, "bytes": 50, "speed": None},
            {"start": 4000, "end": 4100, "dur": 100, "status": "stalled", "files": 1, "bytes": 5, "speed": None},
            {"start": 5000, "end": 5100, "dur": 10, "status": "running", "files": 0, "bytes": 0, "speed": None},
        ], "marks": {"disconnect": None}}
        cats = {r["ts"]: r["cat"] for r in WEB._session_disconnects(data)}
        self.assertEqual(cats, {1100: "無檔案待傳", 2300: "同步完成", 3100: "傳輸中斷", 4100: "Pi 休眠／失聯"})


if __name__ == "__main__":
    unittest.main()
