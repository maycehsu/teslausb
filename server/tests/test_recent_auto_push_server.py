#!/usr/bin/env python3
"""Server: Pi daemon auto-push of the RecentClips scan (POST /api/v1/daemon/recent-scan)."""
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
import teslausb_web as WEB  # noqa: E402

DTOK = "daemon-test-token-76"
ATOK = "api-test-token-76"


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


SCAN = dict(v=1, scanned_at=1798000000, scanned_text="2026-12-25 20:00:00", gap_sec=180, clip_count=8, bytes=1600000,
            segments=[dict(id=1, start=1797999000, end=1797999120, start_text="a", end_text="b", clip_count=8,
                           minute_count=2, bytes=1600000, minutes=[[1797999000, 4, 800000], [1797999060, 4, 800000]])])


class DaemonRecentPushTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old = {k: os.environ.get(k) for k in ("DAEMON_TOKEN", "API_TOKEN")}
        os.environ["DAEMON_TOKEN"] = DTOK
        os.environ["API_TOKEN"] = ATOK
        cls.tmp = tempfile.mkdtemp(prefix="recent-push-")
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=cls.tmp)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        for k, v in cls._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def push(self, body, tok=DTOK):
        hdr = {"Authorization": "Bearer " + tok} if tok else {}
        return req(self.base + "/api/v1/daemon/recent-scan", body, hdr)

    def test_auth_requires_daemon_token(self):
        self.assertEqual(self.push(dict(scan=SCAN), tok=None)[0], 401)
        self.assertEqual(self.push(dict(scan=SCAN), tok="wrong")[0], 401)
        self.assertEqual(self.push(dict(scan=SCAN), tok=ATOK)[0], 401)

    def test_bad_payload_rejected(self):
        self.assertEqual(self.push({})[0], 400)
        self.assertEqual(self.push(dict(scan="x"))[0], 400)
        self.assertEqual(self.push(dict(scan=dict(segments="x")))[0], 400)
        self.assertEqual(self.push(dict(scan=SCAN, queue=[]))[0], 400)

    def test_push_persisted_and_visible_while_offline(self):
        ctrl = self.srv.control
        # Pi offline: no heartbeat for this fresh store; state must still show the cached push.
        queue = dict(active=0, pending_files=0, pending_bytes=0, items=[])
        code, body = self.push(dict(scan=SCAN, queue=queue, reason="connect"))
        self.assertEqual(code, 200, body)
        self.assertTrue(json.loads(body)["ok"])
        before = time.time()
        code, body = req(self.base + "/web/recent/state")
        self.assertEqual(code, 200, body)
        st = json.loads(body)
        self.assertEqual(st["scan"]["clip_count"], 8)
        self.assertEqual(st["scan"]["source"], "auto")
        self.assertEqual(st["scan"]["reason"], "connect")
        self.assertLessEqual(abs(st["scan"]["received_at"] - before), 30)
        self.assertEqual(st["queue"]["source"], "auto")
        code, body = req(self.base + "/api/v1/recent/state", headers={"Authorization": "Bearer " + ATOK})
        self.assertEqual(code, 200, body)
        st2 = json.loads(body)
        self.assertEqual(st2["scan"]["segments"][0]["clip_count"], 8)
        self.assertEqual(st2["scan"]["source"], "auto")
        # A later push replaces the cached scan.
        newer = dict(SCAN, clip_count=3, scanned_at=SCAN["scanned_at"] + 600)
        self.assertEqual(self.push(dict(scan=newer, reason="snapshot_change"))[0], 200)
        st3 = json.loads(req(self.base + "/web/recent/state")[1])
        self.assertEqual(st3["scan"]["clip_count"], 3)
        self.assertEqual(st3["scan"]["reason"], "snapshot_change")
        self.assertEqual(st3["queue"]["source"], "auto")   # queue kept when a push omits it
        self.assertIsNotNone(ctrl)

    def test_manual_scan_button_still_queues_command(self):
        self.srv.control.update_heartbeat({"upload_state": "idle"})
        code, body = req(self.base + "/web/recent/scan", {}, {"X-TeslaUSB-UI": "1"})
        self.assertIn(code, (200, 409), body)
        if code == 200:
            self.assertIn("command", json.loads(body))
        code, body = req(self.base + "/cam/recent")
        self.assertEqual(code, 200)
        self.assertIn("掃描循環錄影", body)
        self.assertIn("上次更新", body)
        self.assertIn("自動更新", body)


if __name__ == "__main__":
    unittest.main()
