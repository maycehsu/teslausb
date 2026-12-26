#!/usr/bin/env python3
"""After a successful push_connectivity_events(), acknowledged events are pruned from connectivity_events.jsonl."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)

import daemon as DM


class PruneAckedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-prune-")
        cfg = DM.load_config()
        cfg["state_dir"] = os.path.join(self.tmp, "st")
        cfg["run_dir"] = os.path.join(self.tmp, "run")
        cfg["server_url"] = "http://127.0.0.1:9"
        self.c = DM.DaemonController(cfg)
        os.makedirs(cfg["state_dir"], exist_ok=True)

    def lines(self):
        with open(self.c.conn_events_file, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def test_success_prunes_all_acked(self):
        for i in range(3):
            self.c.emit_connectivity_event("basic", "ssid_scan")
        with mock.patch.object(self.c, "api_request", return_value=(200, {})):
            self.assertEqual(self.c.push_connectivity_events(), 3)
        self.assertEqual(self.lines(), [])
        with open(self.c.conn_events_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), "")
        self.assertEqual(self.c._read_conn_state()["acked_seq"], 3)
        # seq keeps increasing after the file was emptied
        ev = self.c.emit_connectivity_event("basic", "ssid_connected")
        self.assertEqual(ev["seq"], 4)
        self.assertEqual([e["seq"] for e in self.lines()], [4])

    def test_partial_ack_keeps_unacked(self):
        for i in range(3):
            self.c.emit_connectivity_event("basic", "ssid_scan")
        calls = []

        def fake(method, path, body, timeout=10):
            calls.append(len(body["events"]))
            if len(calls) == 1:
                return 200, {}
            # events recorded while the first batch was in flight stay unacked
            return 500, {}

        with mock.patch.object(DM, "CONN_PUSH_BATCH", 2), mock.patch.object(self.c, "api_request", side_effect=fake):
            self.c.push_connectivity_events()
        self.assertEqual([e["seq"] for e in self.lines()], [3])

    def test_failure_keeps_unsent(self):
        for i in range(3):
            self.c.emit_connectivity_event("basic", "ssid_scan")
        with mock.patch.object(self.c, "api_request", return_value=(503, {})):
            self.assertEqual(self.c.push_connectivity_events(), 0)
        self.assertEqual([e["seq"] for e in self.lines()], [1, 2, 3])
        with mock.patch.object(self.c, "api_request", side_effect=OSError("offline")):
            self.assertEqual(self.c.push_connectivity_events(), 0)
        self.assertEqual([e["seq"] for e in self.lines()], [1, 2, 3])
        self.assertEqual(self.c._read_conn_state()["acked_seq"], 0)


if __name__ == "__main__":
    unittest.main()
