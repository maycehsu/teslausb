#!/usr/bin/env python3
"""Wi-Fi AP settings: CRUD (max 4), last-connected lock, password secrecy, Pi sync ack."""
import json
import os
import sqlite3
import stat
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

PW1 = "secretpw-one-1"
PW2 = "secretpw-two-2"
PW3 = "secretpw-three"


def report(c, aps, last="HomeNet", **kw):
    body = dict(current_ssid=last, last_connected_ssid=last, wifi_aps=aps)
    body.update(kw)
    c.update_heartbeat(body)


BASE = [
    dict(ssid="HomeNet", security="wpa", has_password=True, priority=0),
    dict(ssid="Green_B2", security="open", has_password=False, priority=10),
]


class WifiApStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wifi-ap-store-")
        self.c = CTRL.ControlStore(self.tmp)
        report(self.c, BASE)

    def tearDown(self):
        self.c.close()

    def ssids(self):
        return sorted(a["ssid"] for a in self.c.wifi_ap_state()["aps"])

    def test_initial_state_from_pi_report(self):
        st = self.c.wifi_ap_state()
        self.assertEqual(st["count"], 2)
        self.assertEqual(st["max_aps"], 4)
        self.assertEqual(st["locked_ssid"], "HomeNet")
        self.assertEqual(st["sync"], "synced")
        locked = [a for a in st["aps"] if a["locked"]]
        self.assertEqual([a["ssid"] for a in locked], ["HomeNet"])
        self.assertIsNone(self.c.wifi_ap_daemon_payload())

    def test_add_edit_delete_and_max_four(self):
        self.c.wifi_ap_add("Cafe", "open")
        self.c.wifi_ap_add("Phone", "wpa", PW1)
        self.assertEqual(self.c.wifi_ap_state()["count"], 4)
        with self.assertRaises(ValueError) as cm:
            self.c.wifi_ap_add("Fifth", "open")
        self.assertIn("最多", str(cm.exception))
        self.c.wifi_ap_edit("Cafe", new_ssid="Cafe2", priority=5)
        self.assertIn("Cafe2", self.ssids())
        self.c.wifi_ap_delete("Phone")
        self.assertEqual(self.ssids(), ["Cafe2", "Green_B2", "HomeNet"])
        st = self.c.wifi_ap_state()
        self.assertEqual(st["sync"], "pending")
        p = self.c.wifi_ap_daemon_payload()
        self.assertEqual(p["revision"], st["revision"])
        self.assertEqual(self.c._daemon_payload([])["wifi_ap_settings"]["revision"], st["revision"])

    def test_validation(self):
        for bad in ("", "   ", "a\nb", "x\x00", "a" * 33, "熱點" * 6):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.c.wifi_ap_add(bad, "open")
        with self.assertRaises(ValueError):
            self.c.wifi_ap_add("Green_B2", "open")  # duplicate
        with self.assertRaises(ValueError):
            self.c.wifi_ap_add("NoPw", "wpa", "")
        with self.assertRaises(ValueError):
            self.c.wifi_ap_add("Short", "wpa", "1234567")
        with self.assertRaises(ValueError):
            self.c.wifi_ap_add("BadSec", "wep", PW1)
        with self.assertRaises(ValueError):
            self.c.wifi_ap_add("CtlPw", "wpa", "abcd\nefgh")
        with self.assertRaises(ValueError):
            self.c.wifi_ap_delete("Nope")

    def test_lock_enforced_on_server(self):
        msg = "前一個連線的 AP（HomeNet）已鎖定保護，不可修改或刪除，避免改錯無法再連線"
        for fn in (lambda: self.c.wifi_ap_edit("HomeNet", new_ssid="Other"),
                   lambda: self.c.wifi_ap_edit("HomeNet", password=PW2),
                   lambda: self.c.wifi_ap_edit("HomeNet", security="open"),
                   lambda: self.c.wifi_ap_edit("HomeNet", priority=50),
                   lambda: self.c.wifi_ap_delete("HomeNet"),
                   lambda: self.c.wifi_ap_edit("Green_B2", new_ssid="HomeNet")):
            with self.assertRaises(ValueError) as cm:
                fn()
            self.assertEqual(str(cm.exception), msg)
        self.assertIsNone(self.c.wifi_ap_daemon_payload())
        # other APs editable
        self.c.wifi_ap_edit("Green_B2", priority=20)
        self.c.wifi_ap_delete("Green_B2")
        self.assertEqual(self.ssids(), ["HomeNet"])

    def test_lock_falls_back_to_server_known_ssid(self):
        c2 = CTRL.ControlStore(tempfile.mkdtemp(prefix="wifi-ap-fb-"))
        try:
            c2.update_heartbeat(dict(current_ssid="OldPi", wifi_aps=BASE + [dict(ssid="OldPi", security="open", has_password=False, priority=0)]))
            self.assertEqual(c2.wifi_ap_state()["locked_ssid"], "OldPi")
            with self.assertRaises(ValueError):
                c2.wifi_ap_delete("OldPi")
        finally:
            c2.close()

    def test_locked_counts_toward_max(self):
        self.c.wifi_ap_add("A3", "open")
        self.c.wifi_ap_add("A4", "open")
        with self.assertRaises(ValueError):
            self.c.wifi_ap_add("A5", "open")

    def test_password_rules_and_keep(self):
        self.c.wifi_ap_add("Phone", "wpa", PW1)
        p = self.c.wifi_ap_daemon_payload()
        self.assertEqual([a for a in p["aps"] if a["ssid"] == "Phone"][0]["password"], PW1)
        # edit with empty password keeps existing
        self.c.wifi_ap_edit("Phone", priority=3, password="")
        e = [a for a in self.c.wifi_ap_daemon_payload()["aps"] if a["ssid"] == "Phone"][0]
        self.assertEqual(e.get("password"), PW1)
        # existing reported WPA edited without password -> keep_password
        self.c.wifi_ap_edit("Green_B2", security="wpa", password=PW2)
        self.c.wifi_ap_edit("Green_B2", priority=11)
        e = [a for a in self.c.wifi_ap_daemon_payload()["aps"] if a["ssid"] == "Green_B2"][0]
        self.assertEqual(e.get("password"), PW2)
        # open -> no password kept
        self.c.wifi_ap_edit("Phone", security="open")
        e = [a for a in self.c.wifi_ap_daemon_payload()["aps"] if a["ssid"] == "Phone"][0]
        self.assertNotIn("password", e)
        self.assertFalse([a for a in self.c.wifi_ap_state()["aps"] if a["ssid"] == "Phone"][0]["has_password"])

    def test_open_to_wpa_requires_password(self):
        with self.assertRaises(ValueError):
            self.c.wifi_ap_edit("Green_B2", security="wpa")

    def test_state_never_contains_password(self):
        self.c.wifi_ap_add("Phone", "wpa", PW1)
        blob = json.dumps(self.c.wifi_ap_state(), ensure_ascii=False)
        self.assertNotIn(PW1, blob)
        self.assertNotIn("password\"", blob.replace("has_password\"", ""))
        self.assertTrue([a for a in self.c.wifi_ap_state()["aps"] if a["ssid"] == "Phone"][0]["has_password"])

    def test_ack_clears_pending_password_from_db(self):
        st = self.c.wifi_ap_add("Phone", "wpa", PW1)
        rev = st["revision"]
        mode = stat.S_IMODE(os.stat(self.c.db_path).st_mode)
        self.assertEqual(mode, 0o600)
        # wrong revision ack does not clear
        report(self.c, BASE, wifi_aps_revision=rev - 1, wifi_aps_status="synced")
        self.assertIsNotNone(self.c.wifi_ap_daemon_payload())
        # error keeps pending for retry
        report(self.c, BASE, wifi_aps_revision=rev, wifi_aps_status="error", wifi_aps_error="psk=leak 10.1.2.3 failed")
        s = self.c.wifi_ap_state()
        self.assertEqual(s["sync"], "error")
        self.assertNotIn("leak", s["pi_error"])
        self.assertNotIn("10.1.2.3", s["pi_error"])
        self.assertIsNotNone(self.c.wifi_ap_daemon_payload())
        applied = BASE + [dict(ssid="Phone", security="wpa", has_password=True, priority=-10, password=PW1)]
        report(self.c, applied, wifi_aps_revision=rev, wifi_aps_status="synced")
        self.assertIsNone(self.c.wifi_ap_daemon_payload())
        s = self.c.wifi_ap_state()
        self.assertEqual(s["sync"], "synced")
        self.assertEqual(s["count"], 3)
        self.c.close()
        for suffix in ("", "-wal"):
            path = os.path.join(self.tmp, "control.db" + suffix)
            if os.path.exists(path):
                with open(path, "rb") as f:
                    self.assertNotIn(PW1.encode(), f.read())
        self.c = CTRL.ControlStore(self.tmp)

    def test_reported_passwords_are_stripped(self):
        report(self.c, [dict(ssid="HomeNet", security="wpa", has_password=True, priority=0, password=PW3, psk=PW3)])
        self.assertNotIn(PW3, json.dumps(self.c.wifi_ap_state()))
        raw = json.dumps(self.c._kv_get("wifi_ap_settings"))
        self.assertNotIn(PW3, raw)

    def test_no_edit_before_pi_reports(self):
        c2 = CTRL.ControlStore(tempfile.mkdtemp(prefix="wifi-ap-none-"))
        try:
            with self.assertRaises(ValueError):
                c2.wifi_ap_add("X", "open")
            self.assertFalse(c2.wifi_ap_state()["known"])
        finally:
            c2.close()


class WifiApHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="wifi-ap-http-")
        mk = lambda n: os.path.join(cls.tmp, n)
        cls._tok = os.environ.pop("API_TOKEN", None)
        cls._dtok = os.environ.pop("DAEMON_TOKEN", None)
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=mk("state"), cam_root=mk("cam"))
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()
        report(cls.srv.control, BASE)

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

    def test_crud_lock_and_secrecy_over_http(self):
        code, body = self.req("POST", "/web/control/wifi-aps/add", dict(ssid="Phone", security="wpa", password=PW1))
        self.assertEqual(code, 200, body)
        self.assertNotIn(PW1, body)
        code, body = self.req("POST", "/web/control/wifi-aps/add", dict(ssid="Phone", security="wpa", password=PW1), ui=False)
        self.assertEqual(code, 403)
        code, body = self.req("POST", "/web/control/wifi-aps/edit", dict(ssid="HomeNet", priority=99))
        self.assertEqual(code, 400)
        self.assertIn("已鎖定保護", json.loads(body)["error"])
        code, body = self.req("POST", "/web/control/wifi-aps/delete", dict(ssid="HomeNet"))
        self.assertEqual(code, 400)
        self.assertIn("前一個連線的 AP（HomeNet）", json.loads(body)["error"])
        code, body = self.req("POST", "/web/control/wifi-aps/edit", dict(ssid="Phone", password=""))
        self.assertEqual(code, 200, body)
        for path in ("/web/control/wifi-aps", "/web/control/state", "/settings", "/web/partial/settings"):
            code, body = self.req("GET", path)
            self.assertEqual(code, 200, path)
            self.assertNotIn(PW1, body, path)
        code, html = self.req("GET", "/web/partial/settings")
        for needle in ("Wi-Fi 基地台（AP）設定", "最近連線・已鎖定", "前一個連線的 AP 無法修改或刪除，避免改錯斷聯。",
                       "新增 AP", "id='wifi-count'", "待 Pi 上線套用", "開放網路"):
            self.assertIn(needle, html, needle)
        self.assertNotIn("NAS", html)
        code, body = self.req("POST", "/web/control/wifi-aps/delete", dict(ssid="Phone"))
        self.assertEqual(code, 200, body)


if __name__ == "__main__":
    unittest.main()
