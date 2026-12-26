#!/usr/bin/env python3
"""Comprehensive tests for TeslaUSB Server M1 (API v1, Auth, Persistence, Long-Poll, Excludes, Hooks, rsync-wrap.sh)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(SERVER_ROOT, "app")
WRAP_SH = os.path.join(SERVER_ROOT, "bin", "rsync-wrap.sh")
ENTRY_SH = os.path.join(SERVER_ROOT, "entrypoint.sh")
sys.path.insert(0, APP_DIR)

import teslausb_web as WEB


class TeslaUSBServerTest(unittest.TestCase):
    API_TOK = "test-api-token-12345"
    DAEMON_TOK = "test-daemon-token-67890"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-srv-test-")
        self.state_dir = os.path.join(self.tmp, "state")
        self.cam_dir = os.path.join(self.tmp, "teslacam")
        self.partial_dir = os.path.join(self.tmp, "partial")
        self.chime_dir = os.path.join(self.tmp, "chimes")
        self.trash_dir = os.path.join(self.tmp, "trash")
        for d in (self.state_dir, self.cam_dir, self.partial_dir, self.chime_dir, self.trash_dir):
            os.makedirs(d, exist_ok=True)
        # Seed one fake TeslaCam event
        self.ev_cat = "SentryClips"
        self.ev_id = "2026-12-20_10-00-00"
        ev_path = os.path.join(self.cam_dir, self.ev_cat, self.ev_id)
        os.makedirs(ev_path, exist_ok=True)
        with open(os.path.join(ev_path, "event.json"), "w", encoding="utf-8") as f:
            json.dump({"timestamp": "2026-12-20T10:00:00", "reason": "sentry_aware_object_detection"}, f)
        with open(os.path.join(ev_path, "2026-12-20_10-00-00-front.mp4"), "wb") as f:
            f.write(b"\x00" * 1024)

        os.environ["API_TOKEN"] = self.API_TOK
        os.environ["DAEMON_TOKEN"] = self.DAEMON_TOK
        self._start_server()

    def _start_server(self):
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

    def _stop_server(self):
        self.srv.shutdown()
        self.srv.control.close()
        self.srv.server_close()
        self.thread.join(timeout=5)

    def tearDown(self):
        try:
            self._stop_server()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, token=None, headers=None, timeout=10):
        hdrs = dict(headers or {})
        if token is not None:
            hdrs["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        r = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    return resp.status, json.loads(raw)
                except ValueError:
                    return resp.status, raw
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, raw

    # ---- 1. Auth & OpenAPI ----
    def test_auth_and_openapi(self):
        code, d = self.req("GET", "/api/v1/health")
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])

        code, spec = self.req("GET", "/api/v1/openapi.json")
        self.assertEqual(code, 200)
        self.assertEqual(spec["openapi"], "3.0.3")
        for p in ("/api/v1/status", "/api/v1/control/pause", "/api/v1/commands", "/api/v1/excludes",
                  "/api/v1/daemon/poll", "/api/v1/daemon/ack", "/api/v1/hooks/push-message"):
            self.assertIn(p, spec["paths"])

        # Missing / wrong / cross-role tokens rejected with 401
        self.assertEqual(self.req("GET", "/api/v1/status")[0], 401)
        self.assertEqual(self.req("GET", "/api/v1/status", token="wrong")[0], 401)
        self.assertEqual(self.req("GET", "/api/v1/status", token=self.DAEMON_TOK)[0], 401)
        self.assertEqual(self.req("GET", "/api/v1/status", token=self.API_TOK)[0], 200)

        # Daemon & hooks routes require DAEMON_TOKEN, reject API_TOKEN
        self.assertEqual(self.req("POST", "/api/v1/daemon/heartbeat", body={"ssid": "TestAP"})[0], 401)
        self.assertEqual(self.req("POST", "/api/v1/daemon/heartbeat", body={"ssid": "TestAP"}, token=self.API_TOK)[0], 401)
        code, hb = self.req("POST", "/api/v1/daemon/heartbeat", body={"ssid": "TestAP", "signal_dbm": -62}, token=self.DAEMON_TOK)
        self.assertEqual(code, 200)
        self.assertTrue(hb["daemon"]["connected"])
        self.assertEqual(hb["daemon"]["current_ssid"], "TestAP")

    # ---- 2. Pause switch persistence across restart + interrupt/resume commands ----
    def test_pause_switch_persistence_and_commands(self):
        code, st = self.req("GET", "/api/v1/control/pause", token=self.API_TOK)
        self.assertEqual(code, 200)
        self.assertFalse(st["paused"])

        # Set paused + interrupt_now
        code, res = self.req(
            "PUT", "/api/v1/control/pause",
            body={"paused": True, "interrupt_now": True, "reason": "parked at weak AP"},
            token=self.API_TOK,
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["pause"]["paused"])
        self.assertEqual(res["queued_command"]["type"], "interrupt_upload")

        # Restart server against same state_dir -> pause state & command persist
        self._stop_server()
        self._start_server()

        code, st2 = self.req("GET", "/api/v1/control/pause", token=self.API_TOK)
        self.assertEqual(code, 200)
        self.assertTrue(st2["paused"])
        self.assertEqual(st2["reason"], "parked at weak AP")

        # Clear pause + resume_now
        code, res2 = self.req(
            "PUT", "/api/v1/control/pause",
            body={"paused": False, "resume_now": True, "reason": "back home"},
            token=self.API_TOK,
        )
        self.assertEqual(code, 200)
        self.assertFalse(res2["pause"]["paused"])
        self.assertEqual(res2["queued_command"]["type"], "resume_upload")

    # ---- 3. Long-poll daemon wakeup & command ack/cancel lifecycle ----
    def test_long_poll_wakeup_and_ack(self):
        # Start long-poll in background thread (5s timeout)
        poll_out = {}
        t0 = time.monotonic()

        def do_poll():
            poll_out["res"] = self.req("GET", "/api/v1/daemon/poll?timeout=5", token=self.DAEMON_TOK, timeout=10)
            poll_out["elapsed"] = time.monotonic() - t0

        th = threading.Thread(target=do_poll)
        th.start()
        time.sleep(0.15)

        # Enqueue a command -> should wake long-poll immediately (<1.5s)
        code, created = self.req("POST", "/api/v1/commands", body={"type": "sync_chime", "payload": {"force": True}}, token=self.API_TOK)
        self.assertEqual(code, 201)
        cid = created["command"]["id"]

        th.join(timeout=6)
        self.assertIn("res", poll_out)
        pcode, pdata = poll_out["res"]
        self.assertEqual(pcode, 200)
        self.assertLess(poll_out["elapsed"], 2.0, "long-poll should wake immediately on new command")
        self.assertEqual(len(pdata["commands"]), 1)
        self.assertEqual(pdata["commands"][0]["id"], cid)
        self.assertEqual(pdata["commands"][0]["status"], "dispatched")

        # Cannot cancel already dispatched command (409)
        self.assertEqual(self.req("DELETE", "/api/v1/commands/" + cid, token=self.API_TOK)[0], 409)

        # Daemon acks command
        code, ack = self.req("POST", "/api/v1/daemon/ack", body={"command_id": cid, "status": "acked", "result": {"ok": True}}, token=self.DAEMON_TOK)
        self.assertEqual(code, 200)
        self.assertEqual(ack["command"]["status"], "acked")
        self.assertEqual(ack["command"]["result"], {"ok": True})

        # Cancel a queued command works
        code, c2 = self.req("POST", "/api/v1/commands", body={"type": "custom", "payload": {}}, token=self.API_TOK)
        self.assertEqual(code, 201)
        cid2 = c2["command"]["id"]
        code, canc = self.req("DELETE", "/api/v1/commands/" + cid2, token=self.API_TOK)
        self.assertEqual(code, 200)
        self.assertEqual(canc["command"]["status"], "canceled")

    # ---- 4. Excludes CRUD & event delete + path traversal protection ----
    def test_excludes_and_event_delete_security(self):
        # Add exclude
        code, ex = self.req("POST", "/api/v1/excludes", body={"category": "SavedClips", "event_id": "2026-12-20_09-00-00", "reason": "false alarm"}, token=self.API_TOK)
        self.assertEqual(code, 201)
        self.assertEqual(ex["exclude"]["key"], "SavedClips/2026-12-20_09-00-00")

        code, lst = self.req("GET", "/api/v1/excludes", token=self.API_TOK)
        self.assertEqual(code, 200)
        self.assertEqual(len(lst["excludes"]), 1)

        # Remove exclude
        code, _ = self.req("DELETE", "/api/v1/excludes/SavedClips/2026-12-20_09-00-00", token=self.API_TOK)
        self.assertEqual(code, 200)

        # Path traversal attacks must be rejected with 400
        for bad in (
            "/api/v1/events/SentryClips/..%2F..%2Fetc/delete",
            "/api/v1/events/SentryClips/..foo/delete",
            "/api/v1/events/BadCategory/2026-12-20_10-00-00/delete",
        ):
            code, _ = self.req("POST", bad, body={"scope": "both"}, token=self.API_TOK)
            self.assertEqual(code, 400, "Expected 400 for path traversal: " + bad)

        # Delete seeded event with scope="both"
        code, d = self.req("POST", "/api/v1/events/%s/%s/delete" % (self.ev_cat, self.ev_id), body={"scope": "both", "reason": "unwanted"}, token=self.API_TOK)
        self.assertEqual(code, 200)
        self.assertTrue(d["nas_deleted"])
        self.assertEqual(d["queued_command"]["type"], "delete_event")
        self.assertFalse(os.path.exists(os.path.join(self.cam_dir, self.ev_cat, self.ev_id)))

    # ---- 5. Push-message & lifecycle hooks ----
    def test_hooks(self):
        # Structured push-message
        code, r1 = self.req("POST", "/api/v1/hooks/push-message", body={"title": "TeslaUSB", "message": "Archiving 5 clips", "type": "start"}, token=self.DAEMON_TOK)
        self.assertEqual(code, 200)
        self.assertEqual(r1["event"]["event_type"], "start")

        # Generic TeslaUSB webhook {value1, value2}
        code, r2 = self.req("POST", "/api/v1/hooks/push-message", body={"value1": "TeslaUSB", "value2": "Finished archiving 5 clips"}, token=self.DAEMON_TOK)
        self.assertEqual(code, 200)
        self.assertEqual(r2["event"]["event_type"], "finish")

        # Lifecycle connect + plan + wifi
        code, _ = self.req("POST", "/api/v1/hooks/lifecycle", body={"event": "connect"}, token=self.DAEMON_TOK)
        self.assertEqual(code, 200)
        code, pl = self.req("POST", "/api/v1/hooks/lifecycle", body={"event": "plan", "files": [["SentryClips/a/f.mp4", 1234, "N"]]}, token=self.DAEMON_TOK)
        self.assertEqual(code, 200)
        self.assertEqual(pl["result"]["files"], 1)

        wifi_line = "2026-12-20 10:00:00\tCHANGE\tTestSSID\tsig=-65\tfreq=2412\trate=72.2\tnas=up\tidle"
        code, wf = self.req("POST", "/api/v1/hooks/lifecycle", body={"event": "wifi", "lines": [wifi_line, wifi_line, "bad line"]}, token=self.DAEMON_TOK)
        self.assertEqual(code, 200)
        self.assertEqual(wf["result"], {"accepted": 1, "duplicate": 1, "rejected": 1})

    # ---- 6. Web Dashboard HTML & same-origin UI control ----
    def test_dashboard_and_web_control(self):
        code, html_body = self.req("GET", "/web/partial/settings")   # upload control moved from / to /settings (Phase 1 tabs)
        self.assertEqual(code, 200)
        self.assertIn("上傳控制", html_body)
        self.assertIn("Pi Daemon", html_body)

        # Missing CSRF header -> 403
        self.assertEqual(self.req("POST", "/web/control/pause", body={"paused": True})[0], 403)
        # With CSRF header -> 200
        code, res = self.req("POST", "/web/control/pause", body={"paused": True}, headers={"X-TeslaUSB-UI": "1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["pause"]["paused"])

    # ---- 7. Shell scripts & rsync-wrap.sh ----
    def test_rsync_wrap_and_entrypoint(self):
        for sh in (WRAP_SH, ENTRY_SH):
            p = subprocess.run(["bash", "-n", sh], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(p.returncode, 0, sh + " failed bash -n: " + p.stderr.decode())

        env = dict(os.environ)
        env.update({
            "STATE_DIR": self.state_dir,
            "TESLACAM_DIR": self.cam_dir,
            "PARTIAL_DIR": self.partial_dir,
            "SSH_CONNECTION": "100.64.0.1 54321 100.64.0.2 2223",
            "RSYNC_WRAP_DRY_VALIDATE_ONLY": "1",
        })

        # teslausb-mark
        e1 = dict(env, SSH_ORIGINAL_COMMAND="teslausb-mark connect")
        p = subprocess.run([WRAP_SH], env=e1, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        with open(os.path.join(self.state_dir, "events.tsv"), encoding="utf-8") as f:
            self.assertIn("mark:connect", f.read())

        # teslausb-plan push
        e2 = dict(env, SSH_ORIGINAL_COMMAND="teslausb-plan push")
        manifest = json.dumps({"v": 1, "created": int(time.time()), "files": [["SentryClips/a/f.mp4", 42, "N"]]}).encode()
        p = subprocess.run([WRAP_SH], input=manifest, env=e2, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        self.assertIn(b"ok id=", p.stdout)

        # Valid rsync --server inside TESLACAM_DIR
        e3 = dict(env, SSH_ORIGINAL_COMMAND="rsync --server -vlogDtpre.iLsfxCIvu --partial-dir=%s . %s" % (self.partial_dir, self.cam_dir))
        p = subprocess.run([WRAP_SH], env=e3, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        self.assertIn(b"validated kind=rsync", p.stdout)

        # Disallowed rsync target outside TESLACAM_DIR -> must fail
        e4 = dict(env, SSH_ORIGINAL_COMMAND="rsync --server -vlogDtpr . /etc/passwd")
        p = subprocess.run([WRAP_SH], env=e4, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(p.returncode, 0)

        # Shell metacharacter injection -> must fail
        e5 = dict(env, SSH_ORIGINAL_COMMAND="teslausb-mark connect; id")
        p = subprocess.run([WRAP_SH], env=e5, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(p.returncode, 0)

        # Unknown command -> must fail
        e6 = dict(env, SSH_ORIGINAL_COMMAND="cat /etc/shadow")
        p = subprocess.run([WRAP_SH], env=e6, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
