#!/usr/bin/env python3
"""Tests: rsync (SSH) failure logging from archive-clips.sh, Tailscale direct/DERP parsing, clock-jump re-stamping."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)

import daemon as DM

HOOK = os.path.join(DAEMON_DIR, "hooks", "archive-clips.sh")


class ParseTest(unittest.TestCase):
    def test_derp(self):
        self.assertEqual(DM.parse_tailscale_path("pong from srv (100.64.0.1) via DERP(hkg) in 30ms"), {"path": "relay", "derp": "hkg"})

    def test_direct(self):
        self.assertEqual(DM.parse_tailscale_path("pong from srv (100.64.0.1) via 192.168.1.5:41641 in 3ms"), {"path": "direct", "derp": None})
        self.assertEqual(DM.parse_tailscale_path("pong from srv (100.64.0.1) via [fd7a::1]:41641 in 3ms"), {"path": "direct", "derp": None})

    def test_no_pong(self):
        self.assertIsNone(DM.parse_tailscale_path("no reply"))

    def test_rsync_classification(self):
        k, r = DM.classify_rsync_error(255, "ssh: connect to host 100.64.0.1 port 2223: Connection timed out")
        self.assertEqual((k, r), ("connect", "SSH 連線逾時 (exit 255)"))
        k, r = DM.classify_rsync_error(255, "ssh: connect to host x port 2223: Connection refused")
        self.assertEqual((k, r), ("connect", "SSH 連線被拒絕 (exit 255)"))
        k, r = DM.classify_rsync_error(30, "rsync error: timeout in data send/receive (code 30)")
        self.assertEqual(k, "transfer")
        s = DM.rsync_error_snippet("ssh: connect to host 100.64.0.1 port 2223: Connection timed out")
        self.assertNotIn("100.64.0.1", s)
        self.assertIn("<ip>", s)


class DaemonBufferTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-rsync-")
        cfg = DM.load_config()
        cfg["state_dir"] = os.path.join(self.tmp, "st")
        cfg["run_dir"] = os.path.join(self.tmp, "run")
        cfg["server_url"] = ""
        self.cfg = cfg
        self.c = DM.DaemonController(cfg)

    def test_record_rsync_fail_event(self):
        ev = self.c.record_rsync_result("fail", "255", "ssh: connect to host 100.64.0.1 port 2223: Connection timed out\n", duration=51)
        self.assertEqual(ev["step"], "rsync_fail")
        self.assertEqual(ev["failed_step"], "rsync")
        self.assertEqual(ev["meta"]["rc"], 255)
        self.assertEqual(ev["meta"]["kind"], "connect")
        self.assertNotIn("100.64.0.1", ev["error"])
        self.assertTrue(ev["id"])

    def test_spool_ingest(self):
        os.makedirs(self.cfg["state_dir"], exist_ok=True)
        with open(self.c.rsync_spool_file, "w") as f:
            f.write(json.dumps({"result": "fail", "rc": 12, "ts_epoch": 1798000000, "duration_sec": 3, "log": ""}) + "\n")
        self.assertEqual(self.c.ingest_rsync_spool(), 1)
        evs = self.c.read_connectivity_events()
        self.assertEqual(evs[-1]["step"], "rsync_fail")
        self.assertEqual(evs[-1]["ts_epoch"], 1798000000)
        self.assertEqual(self.c.ingest_rsync_spool(), 0)

    def test_clock_jump_restamps_only_unacked(self):
        self.c.emit_connectivity_event("basic", "nas_connected", ts_epoch=1000.0)
        self.c.emit_connectivity_event("basic", "nas_disconnected", ts_epoch=1010.0)
        st = self.c._read_conn_state()
        st["acked_seq"] = 1
        self.c._write_conn_state(st)
        self.assertEqual(self.c.check_clock_jump(now=5000.0, mono=100.0), 0.0)
        self.assertEqual(self.c.check_clock_jump(now=5010.0, mono=110.0), 0.0)
        self.assertAlmostEqual(self.c.check_clock_jump(now=7266.0, mono=120.0), 2246.0)
        evs = self.c.read_connectivity_events()
        self.assertEqual(evs[0]["ts_epoch"], 1000.0)
        self.assertAlmostEqual(evs[1]["ts_epoch"], 3256.0)
        self.assertEqual(evs[1]["meta"]["orig_ts_epoch"], 1010.0)

    def _run_hook(self, fake_body):
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, "SavedClips"), exist_ok=True)
        lst = os.path.join(self.tmp, "list")
        open(lst, "w").write("./SavedClips\n")
        fake = os.path.join(self.tmp, "rsync")
        open(fake, "w").write("#!/bin/bash\n" + fake_body)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        env = dict(os.environ, STATE_DIR=self.cfg["state_dir"], RUN_DIR=self.cfg["run_dir"], RSYNC_BIN=fake,
                   RSYNC_USER="u", RSYNC_SERVER="srv", RSYNC_PATH="/data/TeslaCam", SSH_PORT="2223",
                   TESLAUSB_UPLOAD_LOCK_HELD="1", DAEMON_ENV_FILE="/nonexistent")
        return subprocess.run(["bash", HOOK, src + "/", lst], env=env, capture_output=True, text=True, timeout=60)

    def test_hook_records_failure_and_keeps_exit_1(self):
        p = self._run_hook("echo 'ssh: connect to host 100.64.0.1 port 2223: Connection timed out' >&2\nexit 255\n")
        self.assertEqual(p.returncode, 1)
        steps = [e for e in self.c.read_connectivity_events() if e["step"].startswith("rsync_")]
        self.assertEqual([e["step"] for e in steps], ["rsync_start", "rsync_fail"])
        self.assertEqual(steps[-1]["meta"]["rc"], 255)
        self.assertIn("SSH 連線逾時", steps[-1]["error"])

    def test_hook_records_success(self):
        p = self._run_hook("exit 0\n")
        self.assertEqual(p.returncode, 0)
        steps = [e["step"] for e in self.c.read_connectivity_events() if e["step"].startswith("rsync_")]
        self.assertEqual(steps, ["rsync_start", "rsync_ok"])

    def test_connect_timeout_unchanged(self):
        self.assertIn("ConnectTimeout=5", open(HOOK).read())
        stock = os.path.join(os.path.dirname(DAEMON_DIR), "rsync_archive", "archive-clips.sh")
        self.assertIn("ConnectTimeout=5", open(stock).read())


if __name__ == "__main__":
    unittest.main()


class SuspendClockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-suspend-")
        cfg = DM.load_config()
        cfg["state_dir"] = os.path.join(self.tmp, "st")
        cfg["run_dir"] = os.path.join(self.tmp, "run")
        cfg["server_url"] = ""
        self.c = DM.DaemonController(cfg)

    def test_reference_clock_prefers_boottime(self):
        self.assertGreater(DM._reference_clock(), 0)
        if hasattr(DM.time, "CLOCK_BOOTTIME"):
            self.assertGreaterEqual(DM._reference_clock() + 1, DM.time.clock_gettime(DM.time.CLOCK_BOOTTIME) - 1)

    def test_suspend_resume_is_not_a_clock_jump(self):
        # Across suspend CLOCK_BOOTTIME advances with the wall clock, so no jump is detected and a
        # sentry_on recorded right after wake keeps its (correct) timestamp.
        with mock.patch.object(DM, "_reference_clock") as rc, mock.patch.object(DM.time, "time") as wt:
            wt.return_value = 10000.0; rc.return_value = 500.0
            self.assertEqual(self.c.check_clock_jump(), 0.0)
            self.c.record_sentry_result("on", "ok")
            wt.return_value = 10000.0 + 37163.0 + 30; rc.return_value = 500.0 + 37163.0 + 30
            self.assertEqual(self.c.check_clock_jump(), 0.0)
        ev = [e for e in self.c.read_connectivity_events() if e["step"] == "sentry_on"][-1]
        self.assertNotIn("clock_shift_sec", ev["meta"])

    def test_real_ntp_step_still_detected(self):
        with mock.patch.object(DM, "_reference_clock") as rc, mock.patch.object(DM.time, "time") as wt:
            wt.return_value = 10000.0; rc.return_value = 500.0
            self.assertEqual(self.c.check_clock_jump(), 0.0)
            wt.return_value = 10010.0 + 1200; rc.return_value = 510.0
            self.assertAlmostEqual(self.c.check_clock_jump(), 1200.0)
