#!/usr/bin/env python3
"""Server: RecentClips range upload commands, stored Pi state, API + page."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
sys.path.insert(0, APP)
import control as CTRL  # noqa: E402
import recent_upload as RU  # noqa: E402
import teslausb_web as WEB  # noqa: E402


def req(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(url, data=data, headers=headers or {})
    if data is not None:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class RecentServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="recent-server-")
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=cls.tmp)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.ctrl = self.srv.control
        self.ctrl.update_heartbeat({"upload_state": "idle"})

    def ui(self, path, body):
        return req(self.base + path, body, {"X-TeslaUSB-UI": "1"})

    def test_offline_rejected(self):
        c = CTRL.ControlStore(tempfile.mkdtemp(prefix="recent-ctl-"))
        try:
            code, p = c.recent_request("recent_scan")
            self.assertEqual(code, 409)
        finally:
            c.close()

    def test_scan_command_and_ack_stores_scan(self):
        code, body = self.ui("/web/recent/scan", {})
        self.assertEqual(code, 200, body)
        cid = json.loads(body)["command"]["id"]
        cmds = self.ctrl.list_commands()
        self.assertTrue(any(c["id"] == cid and c["type"] == "recent_scan" for c in cmds))
        scan = {"v": 1, "scanned_at": int(time.time()), "clip_count": 8, "bytes": 1, "segments": [
            {"id": 1, "start": 1, "end": 2, "clip_count": 8, "minute_count": 2, "bytes": 1, "minutes": [[1, 4, 1]]}]}
        self.ctrl.ack_command(cid, "acked", {"scan": scan, "queue": {"items": [], "active": 0}})
        st = json.loads(req(self.base + "/web/recent/state")[1])
        self.assertEqual(st["scan"]["clip_count"], 8)
        self.assertEqual(st["commands"]["recent_scan"]["status"], "acked")

    def test_enqueue_validation_and_queue_progress_merge(self):
        code, body = self.ui("/web/recent/enqueue", {"start": "nope", "end": "2026-12-24 10:00"})
        self.assertEqual(code, 400)
        code, body = self.ui("/web/recent/enqueue", {"start": "2026-12-24 10:00", "end": 1798000000})
        self.assertEqual(code, 200, body)
        cid = json.loads(body)["command"]["id"]
        cmd = self.ctrl.get_command(cid)
        self.assertEqual(cmd["payload"]["start"], "2026-12-24 10:00")
        q = {"items": [{"id": "abc123", "status": "pending", "folder": "RecentPick_2026-12-24_1000_1002",
                       "done": 0, "pending": 12, "total": 12}], "active": 1, "pending_files": 12}
        self.ctrl.ack_command(cid, "acked", {"queued": "abc123", "queue": q})
        time.sleep(0.05)
        self.ctrl.update_heartbeat({"recent_queue": {"active": 1, "pending_files": 4,
                                   "items": [{"id": "abc123", "status": "transferring", "done": 8, "pending": 4, "total": 12}]}})
        st = self.ctrl.recent_state()
        it = st["queue"]["items"][0]
        self.assertEqual(it["status"], "transferring")
        self.assertEqual(it["done"], 8)
        self.assertEqual(it["folder"], "RecentPick_2026-12-24_1000_1002")

    def test_cancel_validation_and_csrf(self):
        code, _ = self.ui("/web/recent/cancel", {"id": "../x"})
        self.assertEqual(code, 400)
        code, _ = req(self.base + "/web/recent/cancel", {"id": "abc"})
        self.assertEqual(code, 403)
        code, body = self.ui("/web/recent/cancel", {"id": "abc123"})
        self.assertEqual(code, 200, body)

    def test_api_v1_recent_state(self):
        tok = os.environ.get("API_TOKEN", "").strip()
        hdr = {"Authorization": "Bearer " + tok} if tok else {}
        if tok:
            self.assertEqual(req(self.base + "/api/v1/recent/state")[0], 401)
        code, body = req(self.base + "/api/v1/recent/state", headers=hdr)
        self.assertEqual(code, 200, body)
        code, body = req(self.base + "/api/v1/recent/scan", {}, hdr)
        self.assertIn(code, (200, 409), body)
        self.assertIn("command", json.loads(body))

    def test_pages_have_entry_and_traditional_chinese(self):
        code, html = req(self.base + "/cam/recent")
        self.assertEqual(code, 200)
        for s in ("掃描循環錄影", "加入上傳佇列", "上傳佇列", "開始時間", "結束時間"):
            self.assertIn(s, html)
        self.assertNotIn("NAS", html)
        self.assertNotIn("DS918", html)
        code, cam = req(self.base + "/web/partial/cam")
        self.assertEqual(code, 200)
        self.assertIn("href='/cam/recent'", cam)
        code, home = req(self.base + "/web/partial/overview")
        self.assertIn("href='/cam/recent'", home)

    def test_page_module_wording(self):
        html = RU.recent_page("")
        self.assertIn("挑選循環錄影", html)


if __name__ == "__main__":
    unittest.main()
