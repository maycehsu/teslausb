#!/usr/bin/env python3
"""Pi side: explicit 0-pending report hook and Sentry Mode on/off event recording."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "run/teslausb-daemon/hooks/report-pending.sh"
DAEMON = ROOT / "run/teslausb-daemon/daemon.py"


class ReportPendingHookTest(unittest.TestCase):
    def run_hook(self, count):
        tmp = tempfile.mkdtemp()
        log = os.path.join(tmp, "calls.txt")
        fake = os.path.join(tmp, "daemon.py")
        with open(fake, "w") as f:
            f.write("import sys, json\n"
                    "a = sys.argv[1:]\n"
                    "body = json.load(open(a[1])) if a[0] == '--post-plan' else None\n"
                    "open(%r, 'a').write(json.dumps([a[0], body]) + '\\n')\n" % log)
        env = dict(os.environ, DAEMON_PY=fake)
        r = subprocess.run(["bash", str(HOOK), count], env=env, capture_output=True, text=True)
        calls = [json.loads(x) for x in open(log)] if os.path.exists(log) else []
        return r.returncode, calls

    def test_zero_posts_empty_plan(self):
        rc, calls = self.run_hook("0")
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "--post-plan")
        self.assertEqual(calls[0][1]["files"], [])
        self.assertEqual(calls[0][1]["v"], 1)

    def test_nonzero_does_nothing(self):
        rc, calls = self.run_hook("4")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])

    def test_archiveloop_calls_hook_only_when_zero(self):
        s = (ROOT / "run/archiveloop").read_text()
        self.assertIn('/root/bin/report-pending.sh 0', s)
        self.assertIn('if [ "$total_count" -eq 0 ] && [ -x /root/bin/report-pending.sh ]', s)


class SentryRecordTest(unittest.TestCase):
    def test_cli_records_events(self):
        tmp = tempfile.mkdtemp()
        env = dict(os.environ, STATE_DIR=tmp, RUN_DIR=os.path.join(tmp, "run"))
        for args in (["on", "ok", ""], ["off", "fail", "Tesla BLE 指令失敗"], ["off", "skip", "維持原狀"]):
            r = subprocess.run([sys.executable, str(DAEMON), "--record-sentry", args[0], "--sentry-result", args[1],
                                "--sentry-reason", args[2]], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        path = os.path.join(tmp, "connectivity_events.jsonl")
        evs = [json.loads(x) for x in open(path)]
        self.assertEqual([e["step"] for e in evs], ["sentry_on", "sentry_off_fail", "sentry_off_skip"])
        self.assertTrue(all(e["tier"] == "basic" for e in evs))
        self.assertIn("Tesla BLE 指令失敗", evs[1]["detail"])

    def test_awake_scripts_report(self):
        self.assertIn("report_sentry_event on", (ROOT / "run/awake_start").read_text())
        self.assertIn("report_sentry_event off", (ROOT / "run/awake_stop").read_text())


if __name__ == "__main__":
    unittest.main()
