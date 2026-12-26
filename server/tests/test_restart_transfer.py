#!/usr/bin/env python3
"""重啟傳輸: queue restart_transfer for the Pi, reject offline/uploading/paused, dedupe, UI button."""
import json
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

import control as CTRL  # noqa: E402
import teslausb_web as WEB  # noqa: E402


class RestartStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="restart-store-")
        self.c = CTRL.ControlStore(self.tmp)

    def tearDown(self):
        self.c.close()

    def online(self, state="idle"):
        self.c.update_heartbeat(dict(upload_state=state, current_ssid="Green_B2"))

    def pending(self):
        return [c for c in self.c.list_commands() if c["type"] == "restart_transfer" and c["status"] in ("queued", "dispatched")]

    def test_enqueue_when_online_idle(self):
        self.online()
        code, p = self.c.request_restart_transfer()
        self.assertEqual(code, 200)
        self.assertEqual(p["command"]["type"], "restart_transfer")
        self.assertEqual(p["command"]["status"], "queued")
        self.assertFalse(p["duplicate"])
        self.assertIn("restart_transfer", CTRL.VALID_COMMAND_TYPES)

    def test_reject_offline(self):
        code, p = self.c.request_restart_transfer()
        self.assertEqual(code, 409)
        self.assertEqual(p["error"], "offline")
        self.assertEqual(self.pending(), [])

    def test_reject_uploading(self):
        self.online("uploading")
        code, p = self.c.request_restart_transfer()
        self.assertEqual((code, p["error"]), (409, "uploading"))
        self.online("idle")
        code, p = self.c.request_restart_transfer(live_uploading=True)
        self.assertEqual((code, p["error"]), (409, "uploading"))
        self.assertEqual(self.pending(), [])

    def test_reject_paused(self):
        self.online()
        self.c.set_pause(True)
        code, p = self.c.request_restart_transfer()
        self.assertEqual((code, p["error"]), (409, "paused"))

    def test_dedupe_pending(self):
        self.online()
        _, p1 = self.c.request_restart_transfer()
        code, p2 = self.c.request_restart_transfer()
        self.assertEqual(code, 200)
        self.assertTrue(p2["duplicate"])
        self.assertEqual(p1["command"]["id"], p2["command"]["id"])
        self.assertEqual(len(self.pending()), 1)

    def test_delivered_to_daemon_poll_and_ack(self):
        self.online()
        _, p = self.c.request_restart_transfer()
        payload = self.c.poll_daemon(timeout=0)
        cmds = [c for c in payload["commands"] if c["type"] == "restart_transfer"]
        self.assertEqual(len(cmds), 1)
        self.c.ack_command(cmds[0]["id"], "acked", {"triggered": True})
        st = self.c.restart_transfer_status()
        self.assertEqual(st["status"], "acked")
        self.assertEqual(st["result"], {"triggered": True})
        # after ack a new request is allowed
        code, p2 = self.c.request_restart_transfer()
        self.assertEqual(code, 200)
        self.assertFalse(p2["duplicate"])

    def test_stale_pending_expires(self):
        self.online()
        _, p = self.c.request_restart_transfer()
        old = time.time() - 600
        self.c._conn.execute("UPDATE commands SET created_at=? WHERE id=?", (old, p["command"]["id"]))
        self.c._conn.commit()
        code, p2 = self.c.request_restart_transfer()
        self.assertEqual(code, 200)
        self.assertFalse(p2["duplicate"])
        self.assertEqual(self.c.get_command(p["command"]["id"])["status"], "failed")


class RestartHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="restart-http-")
        mk = lambda n: os.path.join(cls.tmp, n)
        cls._tok = os.environ.pop("API_TOKEN", None)
        cls._dtok = os.environ.pop("DAEMON_TOKEN", None)
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=mk("state"), cam_root=mk("cam"), start_live=False)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        if cls._tok is not None:
            os.environ["API_TOKEN"] = cls._tok
        if cls._dtok is not None:
            os.environ["DAEMON_TOKEN"] = cls._dtok
        cls.srv.server_close()

    def req(self, method, path, body=None, ui=True):
        data = None if body is None else json.dumps(body).encode()
        headers = {}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if ui:
            headers["X-TeslaUSB-UI"] = "1"
        r = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_flow(self):
        ctrl = self.srv.control
        code, body = self.req("GET", "/web/partial/overview")
        self.assertEqual(code, 200)
        self.assertIn("重啟傳輸", body)
        self.assertIn("data-avail='0' disabled", body)       # offline -> disabled
        code, body = self.req("POST", "/web/control/restart-transfer", {})
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(body)["error"], "offline")
        ctrl.update_heartbeat(dict(upload_state="idle"))
        code, body = self.req("POST", "/web/control/restart-transfer", {}, ui=False)
        self.assertEqual(code, 403)
        code, body = self.req("GET", "/web/partial/overview")
        self.assertIn("class='rtbtn' data-avail='1'", body)
        code, body = self.req("GET", "/web/partial/diagnostics")
        self.assertEqual(code, 200)
        self.assertIn("rtbtn compact", body)
        code, body = self.req("POST", "/web/control/restart-transfer", {})
        self.assertEqual(code, 200, body)
        cid = json.loads(body)["command"]["id"]
        code, body = self.req("POST", "/web/control/restart-transfer", {})
        self.assertTrue(json.loads(body)["duplicate"])
        code, body = self.req("GET", "/web/control/restart-transfer?id=" + cid)
        self.assertEqual(json.loads(body)["command"]["status"], "queued")
        cmds = [c for c in ctrl.poll_daemon(timeout=0)["commands"] if c["type"] == "restart_transfer"]
        self.assertEqual(len(cmds), 1)
        ctrl.ack_command(cid, "acked", {"triggered": True})
        code, body = self.req("GET", "/web/control/restart-transfer?id=" + cid)
        self.assertEqual(json.loads(body)["command"]["status"], "acked")
        for page in ("/web/partial/overview", "/web/partial/diagnostics", "/fragment/overview"):
            code, body = self.req("GET", page)
            self.assertEqual(code, 200)
            self.assertNotIn("NAS", body.replace("NAS_", ""))
        ctrl.update_heartbeat(dict(upload_state="uploading"))
        code, body = self.req("GET", "/web/partial/overview")
        self.assertIn("data-avail='0' disabled", body)
        code, body = self.req("POST", "/web/control/restart-transfer", {})
        self.assertEqual(code, 409)


if __name__ == "__main__":
    unittest.main()
