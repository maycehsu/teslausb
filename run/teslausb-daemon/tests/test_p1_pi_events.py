#!/usr/bin/env python3
"""Unit tests covering P1 GitHub Issues #6 and #7 on Pi connectivity events & rsync spool."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)

import daemon as D  # noqa: E402


class P1PiEventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-p1-pi-")
        self.state_dir = os.path.join(self.tmp, "state")
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.run_dir, exist_ok=True)
        self.cfg = dict(D.load_config())
        self.cfg["state_dir"] = self.state_dir
        self.cfg["run_dir"] = self.run_dir
        self.cfg["server_url"] = "http://127.0.0.1:9"
        self.cfg["auth_token"] = "test-tok"
        self.ctrl = D.DaemonController(self.cfg)
        self.cli_ctrl = D.DaemonController(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- #6: Cross-process ACK race, monotonic seq, and ID-based pruning ----
    def test_ack_interleaving_does_not_regress_seq_or_drop_unsent_event(self):
        # Emit event A (seq=1)
        ev_a = self.ctrl.emit_connectivity_event("basic", "ssid_connected", ssid="Home")
        self.assertEqual(ev_a["seq"], 1)

        delivered = []

        def fake_api(method, path, payload, timeout=10):
            batch = payload["events"]
            delivered.extend(e["id"] for e in batch)
            # While daemon is awaiting HTTP response for event A, separate CLI process emits B & C
            if len(delivered) == 1:
                ev_b = self.cli_ctrl.emit_connectivity_event("basic", "rsync_start")
                self.assertEqual(ev_b["seq"], 2)
            return 200, {"ok": True}

        with mock.patch.object(D, "CONN_PUSH_BATCH", 1),              mock.patch.object(self.ctrl, "api_request", side_effect=fake_api):
            pushed = self.ctrl.push_connectivity_events()

        self.assertEqual(pushed, 2)
        self.assertEqual(len(delivered), 2)
        # Emit event C after ACK: seq must be 3 (never regressed to 2)
        ev_c = self.cli_ctrl.emit_connectivity_event("basic", "rsync_ok")
        self.assertEqual(ev_c["seq"], 3)
        st = self.ctrl._read_conn_state()
        self.assertEqual(st["seq"], 3)
        self.assertEqual(st["acked_seq"], 2)
        # Event C is still in outbox and not pruned
        rem = self.ctrl.read_connectivity_events(since_seq=0)
        self.assertEqual([e["id"] for e in rem], [ev_c["id"]])

    # ---- #7: Durable rsync spool handoff & CLI non-zero exit code ----
    def test_ingest_rsync_spool_retains_records_on_write_failure_and_dedups_replay(self):
        lines = [
            json.dumps({"event_id": "rsync-test-1", "result": "start", "rc": 0, "ts_epoch": 1700000001, "duration_sec": 0, "log": ""}),
            json.dumps({"event_id": "rsync-test-2", "result": "ok", "rc": 0, "ts_epoch": 1700000010, "duration_sec": 9, "log": ""}),
        ]
        with open(self.ctrl.rsync_spool_file, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        # Failure on first record: spool must remain intact (2 records)
        with mock.patch.object(self.ctrl, "record_rsync_result", side_effect=OSError("disk full")):
            n = self.ctrl.ingest_rsync_spool()
        self.assertEqual(n, 0)
        with open(self.ctrl.rsync_spool_file, "r", encoding="utf-8") as f:
            self.assertEqual(len(f.readlines()), 2)

        # Failure on second record: first is persisted, second stays in spool
        orig_rec = self.ctrl.record_rsync_result
        calls = {"n": 0}

        def fail_second(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("ENOSPC")
            return orig_rec(*a, **kw)

        with mock.patch.object(self.ctrl, "record_rsync_result", side_effect=fail_second):
            n = self.ctrl.ingest_rsync_spool()
        self.assertEqual(n, 1)
        with open(self.ctrl.rsync_spool_file, "r", encoding="utf-8") as f:
            rem_lines = f.readlines()
        self.assertEqual(len(rem_lines), 1)
        self.assertIn("rsync-test-2", rem_lines[0])

        # Retry succeeds and hands off second record cleanly
        n2 = self.ctrl.ingest_rsync_spool()
        self.assertEqual(n2, 1)
        evs = self.ctrl.read_connectivity_events(since_seq=0)
        self.assertEqual([e["id"] for e in evs], ["rsync-test-1", "rsync-test-2"])

        # Replaying same event_id does not create duplicate event
        dup = self.ctrl.record_rsync_result("ok", 0, "", ts_epoch=1700000010, duration=9, event_id="rsync-test-2")
        self.assertEqual(dup["id"], "rsync-test-2")
        self.assertEqual(len(self.ctrl.read_connectivity_events(since_seq=0)), 2)

    def test_ingest_rsync_spool_retains_malformed_without_blocking_valid(self):
        with open(self.ctrl.rsync_spool_file, "w", encoding="utf-8") as f:
            f.write("{not-json\n")
            f.write(json.dumps({"event_id": "rsync-valid-1", "result": "ok", "rc": 0, "ts_epoch": 1700000020, "duration_sec": 3, "log": ""}) + "\n")
        n = self.ctrl.ingest_rsync_spool()
        self.assertEqual(n, 1)
        with open(self.ctrl.rsync_spool_file, "r", encoding="utf-8") as f:
            rem = f.read()
        self.assertIn("{not-json", rem)
        self.assertNotIn("rsync-valid-1", rem)

    def test_emit_propagates_oserror_and_cli_returns_nonzero(self):
        with mock.patch.object(D, "atomic_write_text", side_effect=OSError("read-only fs")):
            with self.assertRaises(OSError):
                self.ctrl.emit_connectivity_event("basic", "rsync_ok")

        with mock.patch.object(D, "load_config", return_value=self.cfg),              mock.patch.object(D.DaemonController, "record_rsync_result", side_effect=OSError("disk full")):
            rc = D.main(["--record-rsync", "ok", "--rsync-rc", "0", "--rsync-duration", "5"])
        self.assertNotEqual(rc, 0)

    def test_hook_fallback_writes_locked_spool_with_event_id_and_preserves_connect_timeout(self):
        hook_path = os.path.join(DAEMON_DIR, "hooks", "archive-clips.sh")
        with open(hook_path, "r", encoding="utf-8") as f:
            hook_src = f.read()
        self.assertIn("ConnectTimeout=5", hook_src)
        self.assertIn("rsync_events.lock", hook_src)

        # Exercise record_rsync fallback with a failing DAEMON_PY
        fn_lines = []
        in_fn = False
        for line in hook_src.splitlines():
            if line.startswith("record_rsync()"):
                in_fn = True
            if in_fn:
                fn_lines.append(line)
                if line == "}":
                    break
        script = f"""
set -eu
STATE_DIR_VAL={json.dumps(self.state_dir)}
DAEMON_PY=/nonexistent/daemon.py
{chr(10).join(fn_lines)}
record_rsync fail 255 /dev/null 12
"""
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        spool = os.path.join(self.state_dir, "rsync_events.jsonl")
        self.assertTrue(os.path.isfile(spool))
        with open(spool, "r", encoding="utf-8") as f:
            rec = json.loads(f.readline())
        self.assertEqual(rec["result"], "fail")
        self.assertEqual(rec["rc"], 255)
        self.assertEqual(rec["duration_sec"], 12)
        self.assertTrue(str(rec.get("event_id", "")).startswith("rsync-"))


if __name__ == "__main__":
    unittest.main()
