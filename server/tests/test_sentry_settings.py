#!/usr/bin/env python3
"""Transfer sentry settings: control store, /web + /api/v1 endpoints, /settings card."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import control as CTRL  # noqa: E402
import teslausb_web as WEB  # noqa: E402


class SentryStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sentry-store-")
        self.c = CTRL.ControlStore(self.tmp)

    def tearDown(self):
        self.c.close()

    def test_defaults(self):
        st = self.c.get_sentry_settings()
        self.assertIs(st["sentry_on_transfer"], True)
        self.assertEqual(st["sentry_min_battery_pct"], 20)
        self.assertIn("sentry_settings", self.c._daemon_payload([]))
        self.assertEqual(self.c.summary()["sentry"]["sentry_min_battery_pct"], 20)
        self.assertFalse(self.c.sentry_state()["pi"]["reported"])

    def test_update_persists_and_partial(self):
        st = self.c.set_sentry_settings(False, 30, updated_by="t")
        self.assertIs(st["sentry_on_transfer"], False)
        self.assertEqual(st["sentry_min_battery_pct"], 30)
        self.assertIsNotNone(st["updated_at"])
        self.c.set_sentry_settings(sentry_min_battery_pct=0)
        self.assertIs(self.c.get_sentry_settings()["sentry_on_transfer"], False)
        self.assertEqual(self.c.get_sentry_settings()["sentry_min_battery_pct"], 0)
        self.c.close()
        c2 = CTRL.ControlStore(self.tmp)
        self.assertEqual(c2.get_sentry_settings()["sentry_min_battery_pct"], 0)
        self.assertIs(c2.get_sentry_settings()["sentry_on_transfer"], False)
        c2.close()

    def test_validation(self):
        for bad in (-1, 101, "20", True, 20.5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.c.set_sentry_settings(True, bad)
        with self.assertRaises(ValueError):
            self.c.set_sentry_settings("yes", 20)
        with self.assertRaises(ValueError):
            self.c.set_sentry_settings()
        self.assertEqual(self.c.get_sentry_settings()["sentry_min_battery_pct"], 20)

    def test_pi_sync_report(self):
        self.c.set_sentry_settings(True, 25)
        self.c.update_heartbeat(dict(synced_sentry_on_transfer=True, synced_sentry_min_battery_pct=20,
                                     last_battery_pct=64, last_sentry_decision="enabled"))
        pi = self.c.sentry_state()["pi"]
        self.assertTrue(pi["reported"])
        self.assertFalse(pi["in_sync"])
        self.assertEqual(pi["last_battery_pct"], 64)
        self.c.update_heartbeat(dict(synced_sentry_on_transfer=True, synced_sentry_min_battery_pct=25))
        self.assertTrue(self.c.sentry_state()["pi"]["in_sync"])


class SentryHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tok = os.environ.pop("API_TOKEN", None)
        cls._dtok = os.environ.pop("DAEMON_TOKEN", None)
        cls.tmp = tempfile.mkdtemp(prefix="sentry-http-")
        mk = lambda n: os.path.join(cls.tmp, n)
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=mk("state"), cam_root=mk("cam"))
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

    def test_web_and_api_endpoints(self):
        code, body = self.req("POST", "/web/control/sentry", dict(sentry_on_transfer=False, sentry_min_battery_pct=15))
        self.assertEqual(code, 200, body)
        st = json.loads(body)["sentry"]
        self.assertIs(st["sentry_on_transfer"], False)
        self.assertEqual(st["sentry_min_battery_pct"], 15)
        for bad in (dict(sentry_min_battery_pct=101), dict(sentry_min_battery_pct=-5), dict(sentry_on_transfer="on"),
                    dict(sentry_min_battery_pct="abc"), {}):
            code, body = self.req("POST", "/web/control/sentry", bad)
            self.assertEqual(code, 400, (bad, body))
            code, body = self.req("POST", "/api/v1/control/sentry", bad)
            self.assertEqual(code, 400, (bad, body))
        code, body = self.req("POST", "/web/control/sentry", dict(sentry_on_transfer=True), ui=False)
        self.assertEqual(code, 403)
        code, body = self.req("POST", "/api/v1/control/sentry", dict(sentry_on_transfer=True, sentry_min_battery_pct=30))
        self.assertEqual(code, 200, body)
        code, body = self.req("GET", "/api/v1/control/sentry")
        self.assertEqual(json.loads(body)["sentry_min_battery_pct"], 30)
        code, body = self.req("GET", "/web/control/sentry")
        self.assertEqual(json.loads(body)["sentry_min_battery_pct"], 30)
        state = json.loads(self.req("GET", "/web/control/state")[1])
        self.assertEqual(state["sentry"]["sentry_min_battery_pct"], 30)
        state = json.loads(self.req("GET", "/api/v1/control/state")[1])
        self.assertIs(state["sentry"]["sentry_on_transfer"], True)
        poll = json.loads(self.req("GET", "/api/v1/daemon/poll?timeout=0")[1])
        self.assertEqual(poll["sentry_settings"]["sentry_min_battery_pct"], 30)

    def test_settings_page_card(self):
        code_sh, sh = self.req("GET", "/settings")
        self.assertEqual(code_sh, 200)
        self.assertIn("/web/control/sentry", sh)
        code, html = self.req("GET", "/web/partial/settings")
        self.assertEqual(code, 200)
        for needle in ("傳輸與哨兵模式", "傳輸時開啟哨兵", "電量低於此值不開哨兵", "id='sentry-on'", "id='sentry-pct'",
                       "id='sentry-sync'", "sentrySave()"):
            self.assertIn(needle, html, needle)


if __name__ == "__main__":
    unittest.main()
