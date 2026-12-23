#!/usr/bin/env python3
"""Tests for run/rsync_archive/archive-is-reachable.sh (timeouts, unset RSYNC_* fallback, Option B forced-command probe)."""
import os
import stat
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
SCRIPT = os.path.join(REPO, "run", "rsync_archive", "archive-is-reachable.sh")


def _write_exec(path, body):
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class ArchiveIsReachableTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="air-test-")
        self.bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.conf = os.path.join(self.tmp.name, "teslausb_setup_variables.conf")

    def tearDown(self):
        self.tmp.cleanup()

    def stub_ping(self, ok):
        body = '#!/bin/bash\necho "ping $*" >> "%s"\nexit %d\n' % (self.log, 0 if ok else 1)
        _write_exec(os.path.join(self.bin, "ping"), body)

    def stub_ssh(self, exit_ok, mark_ok):
        # Mimic Option B forced command: 'exit' is rejected, 'teslausb-mark ...' may be accepted.
        body = '\n'.join([
            '#!/bin/bash',
            'echo "ssh $*" >> "%s"' % self.log,
            'last="${@: -1}"',
            'prev="${@: -2:1}"',
            'if [ "$last" = "exit" ]; then exit %d; fi' % (0 if exit_ok else 1),
            'if [ "$prev" = "teslausb-mark" ]; then exit %d; fi' % (0 if mark_ok else 1),
            'exit 1',
            '',
        ])
        _write_exec(os.path.join(self.bin, "ssh"), body)

    def run_script(self, env_extra=None):
        env = {"PATH": self.bin + ":/usr/bin:/bin", "TESLAUSB_SETUP_VARIABLES": self.conf}
        if env_extra:
            env.update(env_extra)
        p = subprocess.run(["bash", SCRIPT, "nas.example"], env=env, capture_output=True, text=True, timeout=30)
        calls = ""
        if os.path.exists(self.log):
            with open(self.log, encoding="utf-8") as f:
                calls = f.read()
        return p.returncode, calls

    def test_bash_syntax(self):
        self.assertEqual(subprocess.run(["bash", "-n", SCRIPT]).returncode, 0)

    def test_ping_success_short_circuits(self):
        self.stub_ping(True)
        self.stub_ssh(False, False)
        rc, calls = self.run_script({"RSYNC_USER": "u", "RSYNC_PORT": "2223"})
        self.assertEqual(rc, 0)
        self.assertIn("ping -q -w 2 -c 1 nas.example", calls)
        self.assertNotIn("ssh ", calls)

    def test_ssh_fallback_uses_port_timeout_10_and_exit(self):
        self.stub_ping(False)
        self.stub_ssh(True, False)
        rc, calls = self.run_script({"RSYNC_USER": "u", "RSYNC_PORT": "2223"})
        self.assertEqual(rc, 0)
        self.assertIn("ConnectTimeout=10", calls)
        self.assertIn("-p 2223", calls)
        self.assertNotIn("teslausb-mark", calls)

    def test_option_b_forced_command_rejects_exit_then_mark_probe_succeeds(self):
        self.stub_ping(False)
        self.stub_ssh(False, True)
        rc, calls = self.run_script({"RSYNC_USER": "u", "RSYNC_PORT": "2223"})
        self.assertEqual(rc, 0)
        self.assertIn("teslausb-mark reachable", calls)

    def test_unreachable_when_all_probes_fail(self):
        self.stub_ping(False)
        self.stub_ssh(False, False)
        rc, _ = self.run_script({"RSYNC_USER": "u"})
        self.assertNotEqual(rc, 0)

    def test_unset_rsync_vars_are_loaded_from_conf(self):
        with open(self.conf, "w", encoding="utf-8") as f:
            f.write("export RSYNC_USER=confuser\nexport RSYNC_PORT=2223\n")
        self.stub_ping(False)
        self.stub_ssh(False, True)
        rc, calls = self.run_script()
        self.assertEqual(rc, 0)
        self.assertIn("confuser@nas.example", calls)
        self.assertIn("-p 2223", calls)

    def test_environment_wins_over_conf(self):
        with open(self.conf, "w", encoding="utf-8") as f:
            f.write("export RSYNC_USER=confuser\nexport RSYNC_PORT=2200\n")
        self.stub_ping(False)
        self.stub_ssh(True, False)
        rc, calls = self.run_script({"RSYNC_USER": "envuser"})
        self.assertEqual(rc, 0)
        self.assertIn("envuser@nas.example", calls)
        self.assertIn("-p 2200", calls)

    def test_missing_user_and_conf_fails_cleanly(self):
        self.stub_ping(False)
        self.stub_ssh(True, True)
        rc, calls = self.run_script()
        self.assertNotEqual(rc, 0)
        self.assertNotIn("ssh ", calls)


if __name__ == "__main__":
    unittest.main()
