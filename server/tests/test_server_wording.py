#!/usr/bin/env python3
"""UI wording: pages say Server (never NAS / DS918+) and never show the host filesystem size."""
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import manage as MG  # noqa: E402
import teslausb_web as WEB  # noqa: E402

PAGES = ("/", "/web/partial/overview", "/fragment/overview", "/cam", "/web/partial/cam", "/diagnostics", "/web/partial/diagnostics", "/diagnostics?level=advanced", "/web/partial/diagnostics?level=advanced", "/settings", "/web/partial/settings",
         "/manage/storage", "/fragment/live")
NAS_RE = re.compile(r"\bNAS\b|DS918", re.I)


class ServerWordingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="teslausb-wording-")
        mk = lambda n: os.path.join(cls.tmp, n)
        cam = os.path.join(mk("cam"), "SavedClips", "2026-01-01_00-00-00")
        os.makedirs(cam, exist_ok=True)
        with open(os.path.join(cam, "2026-01-01_00-00-00-front.mp4"), "wb") as f:
            f.write(b"x" * (3 * 1024 * 1024))
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=mk("state"), cam_root=mk("cam"))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        now = __import__("time").time()
        cls.srv.control.ingest_connectivity_events([
            {"id": "w-1", "seq": 1, "ts_epoch": now - 300, "tier": "basic", "step": "ssid_connected", "ssid": "Home", "rssi_dbm": -60},
            {"id": "w-2", "seq": 2, "ts_epoch": now - 250, "tier": "basic", "step": "nas_connected", "ssid": "Home",
             "detail": "NAS server connected (38 ms)"},
            {"id": "w-3", "seq": 3, "ts_epoch": now - 100, "tier": "basic", "step": "error", "failed_step": "nas_connected",
             "ssid": "Home", "error": "NAS timeout", "detail": "NAS server heartbeat failed"},
        ])

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, path):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path), timeout=15) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def _host_sizes(self):
        v = MG.storage(None).get("volume") or {}
        out = []
        for k in ("total", "free"):
            if v.get(k):
                out.append(MG.hb(v[k]))
        return out

    def test_no_nas_or_ds918_in_pages(self):
        checked = 0
        for path in PAGES:
            code, html = self.get(path)
            if code == 404:
                continue
            self.assertEqual(code, 200, path)
            checked += 1
            hits = [html[max(0, m.start() - 50):m.end() + 50] for m in NAS_RE.finditer(html)]
            self.assertEqual(hits, [], (path, hits[:5]))
        self.assertGreaterEqual(checked, 5)
        _, home = self.get("/web/partial/overview")
        self.assertIn("Pi Zero 2 W · Server", home)
        self.assertIn("Pi Zero 2 W · Server", home)
        self.assertNotIn("lk-t", home)

    def test_host_disk_size_not_displayed(self):
        old = os.environ.get("ARCHIVE_QUOTA_GB")
        sizes = self._host_sizes()
        try:
            for quota in ("500", None):
                MG._SIZE_CACHE.clear()
                if quota:
                    os.environ["ARCHIVE_QUOTA_GB"] = quota
                else:
                    os.environ.pop("ARCHIVE_QUOTA_GB", None)
                for path in PAGES:
                    code, html = self.get(path)
                    if code != 200:
                        continue
                    self.assertNotIn("NAS 磁碟", html, path)
                    self.assertNotIn("磁碟</span>", html, path)
                    for s in sizes:
                        self.assertNotIn(s, html, (path, s, quota))
                code, body = self.get("/api/storage")
                self.assertEqual(code, 200)
                self.assertNotIn("volume", json.loads(body))
            MG._SIZE_CACHE.clear()
            os.environ["ARCHIVE_QUOTA_GB"] = "500"
            _, settings = self.get("/web/partial/settings")
            self.assertIn("儲存配額", settings)
            self.assertIn("500.0 GB", settings)
            self.assertIn("剩餘配額", settings)
            os.environ.pop("ARCHIVE_QUOTA_GB", None)
            MG._SIZE_CACHE.clear()
            _, settings = self.get("/web/partial/settings")
            self.assertNotIn("剩餘配額", settings)
            self.assertIn("TeslaCam 合計", settings)
            _, cam = self.get("/web/partial/cam")
            self.assertIn("已用", cam)
            self.assertNotIn("剩餘 ", cam)
        finally:
            if old is None:
                os.environ.pop("ARCHIVE_QUOTA_GB", None)
            else:
                os.environ["ARCHIVE_QUOTA_GB"] = old
            MG._SIZE_CACHE.clear()


if __name__ == "__main__":
    unittest.main()
