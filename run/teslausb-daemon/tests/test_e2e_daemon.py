#!/usr/bin/env python3
"""End-to-end integration tests for TeslaUSB Pi Daemon + Hooks (M2) against real M1 Server."""
import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

DAEMON_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(os.path.dirname(DAEMON_ROOT))
SERVER_APP_DIR = os.path.join(REPO_ROOT, "server", "app")
DAEMON_PY = os.path.join(DAEMON_ROOT, "daemon.py")
HOOKS_DIR = os.path.join(DAEMON_ROOT, "hooks")

sys.path.insert(0, SERVER_APP_DIR)
sys.path.insert(0, DAEMON_ROOT)

import daemon as DAEMON_MOD
import teslausb_web as WEB


def make_exec(path, content):
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def wait_until(pred, timeout=8.0, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = pred()
        if val:
            return val
        time.sleep(interval)
    return pred()


class TeslaUSBDaemonE2ETest(unittest.TestCase):
    API_TOK = "e2e-api-token-aaa"
    DAEMON_TOK = "e2e-daemon-token-bbb"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-m2-e2e-")
        # Server dirs
        self.srv_state = os.path.join(self.tmp, "srv_state")
        self.srv_cam = os.path.join(self.tmp, "srv_cam")
        self.srv_partial = os.path.join(self.tmp, "srv_partial")
        self.srv_chime = os.path.join(self.tmp, "srv_chime")
        self.srv_trash = os.path.join(self.tmp, "srv_trash")
        for d in (self.srv_state, self.srv_cam, self.srv_partial, self.srv_chime, self.srv_trash):
            os.makedirs(d, exist_ok=True)

        # Pi sandbox dirs
        self.pi_state = os.path.join(self.tmp, "pi_state")
        self.pi_run = os.path.join(self.tmp, "pi_run")
        self.pi_links = os.path.join(self.tmp, "pi_links")
        self.pi_cam_mnt = os.path.join(self.tmp, "pi_cam_mnt")
        self.mock_bin = os.path.join(self.tmp, "mock_bin")
        self.ops_log = os.path.join(self.tmp, "ops.log")
        for d in (self.pi_state, self.pi_run, self.pi_links, self.pi_cam_mnt, self.mock_bin):
            os.makedirs(d, exist_ok=True)

        # Mock scripts recording exact invocation order
        self.mock_disable = os.path.join(self.mock_bin, "disable_gadget.sh")
        self.mock_enable = os.path.join(self.mock_bin, "enable_gadget.sh")
        self.mock_mount = os.path.join(self.mock_bin, "mount_cam.sh")
        self.mock_umount = os.path.join(self.mock_bin, "umount_cam.sh")
        self.mock_systemctl = os.path.join(self.mock_bin, "systemctl")
        self.mock_rsync = os.path.join(self.mock_bin, "rsync")

        for label, path in [
            ("disable_gadget", self.mock_disable),
            ("enable_gadget", self.mock_enable),
            ("mount", self.mock_mount),
            ("umount", self.mock_umount),
        ]:
            make_exec(
                path,
                "#!/bin/bash\necho '%s' >> '%s'\nexit 0\n" % (label, self.ops_log),
            )

        make_exec(
            self.mock_systemctl,
            "#!/bin/bash\necho \"systemctl $*\" >> '%s'\nexit 0\n" % self.ops_log,
        )

        # Mock rsync: supports --dry-run (outputs PLAN line) and normal run
        make_exec(
            self.mock_rsync,
            "#!/bin/bash\n"
            "for a in \"$@\"; do\n"
            "  if [ \"$a\" = \"--dry-run\" ]; then\n"
            "    echo 'PLAN|<f+++++++++|2048|SentryClips/2026-12-20_11-00-00/front.mp4'\n"
            "    exit 0\n"
            "  fi\n"
            "done\n"
            "echo \"rsync $*\" >> '%s'\n"
            "exit 0\n" % self.ops_log,
        )

        # Start real M1 HTTP server
        os.environ["API_TOKEN"] = self.API_TOK
        os.environ["DAEMON_TOKEN"] = self.DAEMON_TOK
        self.srv = WEB.create_server(
            bind="127.0.0.1",
            port=0,
            state_dir=self.srv_state,
            cam_root=self.srv_cam,
            partial_dir=self.srv_partial,
            chime_dir=self.srv_chime,
            trash_dir=self.srv_trash,
            start_live=False,
        )
        self.port = self.srv.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

        # Write Pi daemon.env
        self.env_file = os.path.join(self.pi_state, "daemon.env")
        with open(self.env_file, "w", encoding="utf-8") as f:
            f.write(
                "\n".join([
                    "SERVER_URL=%s" % self.base,
                    "DAEMON_TOKEN=%s" % self.DAEMON_TOK,
                    "SSH_PORT=2223",
                    "STATE_DIR=%s" % self.pi_state,
                    "RUN_DIR=%s" % self.pi_run,
                    "TESLACAM_LINK_DIR=%s" % self.pi_links,
                    "CAM_MOUNT=%s" % self.pi_cam_mnt,
                    "DISABLE_GADGET_CMD=%s" % self.mock_disable,
                    "ENABLE_GADGET_CMD=%s" % self.mock_enable,
                    "MOUNT_CAM_CMD=%s" % self.mock_mount,
                    "UMOUNT_CAM_CMD=%s" % self.mock_umount,
                    "RESTART_TESLAUSB_CMD=%s restart teslausb.service" % self.mock_systemctl,
                    "POLL_TIMEOUT=3",
                    "HEARTBEAT_INTERVAL=2",
                ]) + "\n"
            )

        self.daemon_proc = None

    def tearDown(self):
        self._stop_daemon()
        try:
            self.srv.shutdown()
            self.srv.control.close()
            self.srv.server_close()
            self.srv_thread.join(timeout=5)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pi_env(self, extra=None):
        env = dict(os.environ)
        env["DAEMON_ENV_FILE"] = self.env_file
        env["DAEMON_PY"] = DAEMON_PY
        env["STATE_DIR"] = self.pi_state
        env["RUN_DIR"] = self.pi_run
        env["SERVER_URL"] = self.base
        env["DAEMON_TOKEN"] = self.DAEMON_TOK
        env["RSYNC_BIN"] = self.mock_rsync
        if extra:
            env.update(extra)
        return env

    def _start_daemon(self):
        self.daemon_proc = subprocess.Popen(
            [sys.executable, DAEMON_PY],
            env=self._pi_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Wait until daemon reports connected to M1
        ok = wait_until(lambda: self.api("GET", "/api/v1/status")[1]["daemon"]["connected"], timeout=6.0)
        self.assertTrue(ok, "daemon did not connect to M1 server")

    def _stop_daemon(self):
        if self.daemon_proc is not None:
            if self.daemon_proc.poll() is None:
                self.daemon_proc.terminate()
                try:
                    self.daemon_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.daemon_proc.kill()
                    self.daemon_proc.wait(timeout=3)
            for s in (self.daemon_proc.stdout, self.daemon_proc.stderr):
                if s:
                    try:
                        s.close()
                    except OSError:
                        pass
            self.daemon_proc = None

    def api(self, method, path, body=None, token=None):
        tok = self.API_TOK if token is None else token
        hdrs = {"Authorization": "Bearer " + tok}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        r = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r, timeout=8) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def run_hook(self, name, args=None, extra_env=None):
        cmd = [os.path.join(HOOKS_DIR, name)] + list(args or [])
        return subprocess.run(
            cmd,
            env=self._pi_env(extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )

    def _read_text(self, path):
        if not os.path.isfile(path):
            return ""
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def _read_ops(self):
        if not os.path.isfile(self.ops_log):
            return []
        with open(self.ops_log, "r", encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip()]

    # ---- Test 1: Offline pause & offline clear ----
    def test_01_offline_pause_and_offline_clear(self):
        # Set pause on M1 while daemon is stopped
        st, _ = self.api("PUT", "/api/v1/control/pause", {"paused": True, "reason": "offline pause"})
        self.assertEqual(st, 200)

        # Start daemon -> verify local pause_state.json syncs paused=True
        self._start_daemon()
        pause_path = os.path.join(self.pi_state, "pause_state.json")
        synced = wait_until(
            lambda: os.path.isfile(pause_path) and DAEMON_MOD.read_json(pause_path, {}).get("paused") is True
        )
        self.assertTrue(synced)

        # connect-archive.sh must exit non-zero (blocks upload)
        r_blocked = self.run_hook("connect-archive.sh")
        self.assertNotEqual(r_blocked.returncode, 0)
        self.assertIn("Upload paused by switch", r_blocked.stderr)

        # Stop daemon -> clear pause on M1 while daemon is offline
        self._stop_daemon()
        st, _ = self.api("PUT", "/api/v1/control/pause", {"paused": False, "reason": "offline clear"})
        self.assertEqual(st, 200)

        # connect-archive.sh does quick 3s sync -> updates local state and exits 0!
        r_ok = self.run_hook("connect-archive.sh")
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        with open(pause_path, "r", encoding="utf-8") as f:
            self.assertFalse(json.load(f)["paused"])

    # ---- Test 2: Real-time interrupt_upload & resume_upload ----
    def test_02_realtime_interrupt_and_resume(self):
        self._start_daemon()

        # Start a mock long-running rsync process and record its PID
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        pid_file = os.path.join(self.pi_run, "rsync.pid")
        with open(pid_file, "w", encoding="utf-8") as f:
            f.write("%d\n" % sleeper.pid)

        try:
            st, body = self.api(
                "PUT",
                "/api/v1/control/pause",
                {"paused": True, "interrupt_now": True, "reason": "stop now"},
            )
            self.assertEqual(st, 200)
            cmd_id = body["queued_command"]["id"]

            # Wait for daemon to kill sleeper and ack command
            acked = wait_until(
                lambda: self.api("GET", "/api/v1/commands/" + cmd_id)[1]["command"]["status"] == "acked"
            )
            self.assertTrue(acked)
            self.assertIsNotNone(sleeper.poll(), "mock rsync process was not killed")
            self.assertFalse(os.path.exists(pid_file), "stale rsync.pid was not cleaned")
            cmd_res = self.api("GET", "/api/v1/commands/" + cmd_id)[1]["command"]["result"]
            self.assertTrue(cmd_res["rsync_killed"])
            self.assertTrue(cmd_res["paused"])

            # Now resume_now -> clears pause and runs mock systemctl restart teslausb.service
            st2, body2 = self.api(
                "PUT",
                "/api/v1/control/pause",
                {"paused": False, "resume_now": True, "reason": "go"},
            )
            self.assertEqual(st2, 200)
            cmd_id2 = body2["queued_command"]["id"]
            acked2 = wait_until(
                lambda: self.api("GET", "/api/v1/commands/" + cmd_id2)[1]["command"]["status"] == "acked"
            )
            self.assertTrue(acked2)
            ops = self._read_ops()
            self.assertIn("systemctl restart teslausb.service", ops)
            with open(os.path.join(self.pi_state, "pause_state.json"), "r", encoding="utf-8") as f:
                self.assertFalse(json.load(f)["paused"])
        finally:
            if sleeper.poll() is None:
                sleeper.kill()
                sleeper.wait()

    # ---- Test 3: exclude_event + archive-filter ----
    def test_03_exclude_and_archive_filter(self):
        self._start_daemon()
        st, _ = self.api("POST", "/api/v1/excludes", {"category": "SentryClips", "event_id": "2026-12-20_09-00-00"})
        self.assertEqual(st, 201)

        excl_path = os.path.join(self.pi_state, "excludes.txt")
        synced = wait_until(
            lambda: os.path.isfile(excl_path)
            and "SentryClips/2026-12-20_09-00-00" in self._read_text(excl_path)
        )
        self.assertTrue(synced)

        cand = os.path.join(self.tmp, "sentrylist.txt")
        with open(cand, "w", encoding="utf-8") as f:
            f.write(
                "\n".join([
                    "SentryClips/2026-12-20_09-00-00/event.json",
                    "SentryClips/2026-12-20_09-00-00/front.mp4",
                    "SentryClips/2026-12-20_09-30-00/front.mp4",
                    "SavedClips/2026-12-20_08-00-00/back.mp4",
                ]) + "\n"
            )

        r = self.run_hook("archive-filter", [cand])
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(cand, "r", encoding="utf-8") as f:
            remaining = [ln.strip() for ln in f if ln.strip()]
        self.assertEqual(
            remaining,
            [
                "SentryClips/2026-12-20_09-30-00/front.mp4",
                "SavedClips/2026-12-20_08-00-00/back.mp4",
            ],
        )

    # ---- Test 4: Two-stage USB-safe delete_event + path traversal rejection ----
    def test_04_two_stage_usb_safe_delete_and_traversal_rejection(self):
        self._start_daemon()
        ev_cat = "SentryClips"
        ev_id = "2026-12-20_10-00-00"

        # Create symlink tree under pi_links and real event dir under pi_cam_mnt/TeslaCam
        link_ev = os.path.join(self.pi_links, ev_cat, ev_id)
        cam_ev = os.path.join(self.pi_cam_mnt, "TeslaCam", ev_cat, ev_id)
        os.makedirs(link_ev, exist_ok=True)
        os.makedirs(cam_ev, exist_ok=True)
        with open(os.path.join(link_ev, "front.mp4"), "w", encoding="utf-8") as f:
            f.write("link-placeholder")
        with open(os.path.join(cam_ev, "front.mp4"), "wb") as f:
            f.write(b"\x00" * 256)

        # Hold RUN_DIR/uploading.lock to simulate active upload
        lock_path = os.path.join(self.pi_run, "uploading.lock")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            st, body = self.api(
                "POST",
                "/api/v1/events/%s/%s/delete" % (ev_cat, ev_id),
                {"scope": "pi_only", "reason": "false alarm"},
            )
            self.assertEqual(st, 200)
            cmd_id = body["queued_command"]["id"]

            acked = wait_until(
                lambda: self.api("GET", "/api/v1/commands/" + cmd_id)[1]["command"]["status"] == "acked"
            )
            self.assertTrue(acked)
            res = self.api("GET", "/api/v1/commands/" + cmd_id)[1]["command"]["result"]
            self.assertTrue(res["deferred_until_idle"])
            self.assertFalse(res["deleted"])

            # Stage 1: immediately in excludes.txt
            with open(os.path.join(self.pi_state, "excludes.txt"), "r", encoding="utf-8") as f:
                self.assertIn("%s/%s" % (ev_cat, ev_id), f.read())
            # Stage 2 deferred: gadget NOT touched, cam_ev still exists!
            self.assertEqual(self._read_ops(), [])
            self.assertTrue(os.path.isdir(cam_ev))
        finally:
            # Stop daemon before releasing lock so we specifically test disconnect-archive.sh flushing
            self._stop_daemon()
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

        # Run disconnect-archive.sh -> flushes pending deletes in exact USB-safe order
        r_disc = self.run_hook("disconnect-archive.sh")
        self.assertEqual(r_disc.returncode, 0, r_disc.stderr)
        self.assertFalse(os.path.exists(link_ev), "symlink tree was not deleted")
        self.assertFalse(os.path.exists(cam_ev), "cam_disk event dir was not deleted")
        self.assertEqual(
            self._read_ops(),
            ["disable_gadget", "mount", "umount", "enable_gadget"],
        )

        # Path traversal rejection (both M1 API and daemon.py validator)
        st_bad, _ = self.api("POST", "/api/v1/events/SentryClips/..%2Fetc/delete", {"scope": "pi_only"})
        self.assertEqual(st_bad, 400)
        with self.assertRaises(ValueError):
            DAEMON_MOD.validate_event("SentryClips", "../etc")
        with self.assertRaises(ValueError):
            DAEMON_MOD.validate_event("OtherDir", "2026-12-20_10-00-00")

    # ---- Test 5: Hooks -> M1 ingestion ----
    def test_05_hooks_to_m1_ingestion(self):
        # push-message-hook.sh (start & finish)
        r1 = self.run_hook("push-message-hook.sh", ["start", "TeslaUSB:", "Archiving 2 files"])
        r2 = self.run_hook("push-message-hook.sh", ["finish", "TeslaUSB:", "Archived 2 files in 5s"])
        self.assertEqual(r1.returncode, 0)
        self.assertEqual(r2.returncode, 0)

        # connect-archive.sh + archive-clips.sh (with plan.sh) + disconnect-archive.sh
        r_conn = self.run_hook("connect-archive.sh")
        self.assertEqual(r_conn.returncode, 0, r_conn.stderr)

        src_dir = os.path.join(self.tmp, "src_cam")
        os.makedirs(src_dir, exist_ok=True)
        flist = os.path.join(self.tmp, "files.txt")
        with open(flist, "w", encoding="utf-8") as f:
            f.write("SentryClips/2026-12-20_11-00-00/front.mp4\n")

        r_clips = self.run_hook(
            "archive-clips.sh",
            [src_dir, flist],
            extra_env={
                "RSYNC_USER": "teslausb",
                "RSYNC_SERVER": "100.64.0.10",
                "RSYNC_PATH": "/data/teslacam",
                "ARCHIVE_RSYNC_CMD_LOG": os.path.join(self.tmp, "rsync-cmd.log"),
                "ARCHIVE_RSYNC_LOG": os.path.join(self.tmp, "rsync.log"),
                "ARCHIVE_ERROR_LOG": os.path.join(self.tmp, "archive-err.log"),
            },
        )
        self.assertEqual(r_clips.returncode, 0, r_clips.stderr)

        r_disc = self.run_hook("disconnect-archive.sh")
        self.assertEqual(r_disc.returncode, 0, r_disc.stderr)

        # Verify M1 recorded push-message (start/finish) and lifecycle (connect/plan/disconnect)
        events = self.srv.control.list_hook_events(limit=20)
        pairs = {(e["source"], e["event_type"]) for e in events}
        self.assertIn(("push-message", "start"), pairs)
        self.assertIn(("push-message", "finish"), pairs)
        self.assertIn(("lifecycle", "connect"), pairs)
        self.assertIn(("lifecycle", "plan"), pairs)
        self.assertIn(("lifecycle", "disconnect"), pairs)

        # Verify plan JSON file was saved on M1
        plans_dir = os.path.join(self.srv_state, "plans")
        self.assertTrue(os.path.isdir(plans_dir))
        plan_files = [fn for fn in os.listdir(plans_dir) if fn.endswith(".json")]
        self.assertGreaterEqual(len(plan_files), 1)

        # Verify Option B SSH_PORT (-p 2223) was passed to rsync
        ops = self._read_ops()
        self.assertTrue(any("ssh -p 2223" in op for op in ops), "Option B SSH_PORT not passed to rsync: %r" % (ops,))


if __name__ == "__main__":
    unittest.main()
