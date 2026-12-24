#!/usr/bin/env python3
"""archiveloop manual restart-transfer trigger (/tmp/teslausb-trigger-archive).

Extracts wait_for_archive_to_be_unreachable() and archive_clips() from run/archiveloop and runs
them with bash >= 4 inside a Debian container (archiveloop uses bash 4 syntax)."""
import os
import re
import subprocess
import unittest

RUN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVELOOP = os.path.join(RUN_DIR, "archiveloop")
IMAGE = os.environ.get("AWAKE_TEST_DOCKER_IMAGE", "debian:bookworm")


def extract(name):
    src = open(ARCHIVELOOP, encoding="utf-8").read()
    m = re.search(r"^function %s \(\) \{.*?^\}\n" % re.escape(name), src, re.S | re.M)
    assert m, name
    return m.group(0)


def run(script):
    return subprocess.run(["docker", "run", "--rm", "-i", IMAGE, "bash", "-c", script],
                          capture_output=True, text=True, timeout=120)


def out(p):
    return p.stdout + "\n" + p.stderr


PRE = """
T=$(mktemp -d)
LOG_FILE=$T/log; : > "$LOG_FILE"
log(){ echo "$*" >> "$LOG_FILE"; }
"""
WAIT = 'timeout %d bash -c "$(declare -f wait_for_archive_to_be_unreachable log retry archive_is_reachable); LOG_FILE=$LOG_FILE; wait_for_archive_to_be_unreachable"'


class ArchiveloopTriggerTest(unittest.TestCase):
    def test_trigger_file_breaks_post_archive_wait(self):
        s = PRE + extract("wait_for_archive_to_be_unreachable") + """
archive_is_reachable(){ return 0; }
retry(){ "$@"; }
touch /tmp/teslausb-trigger-archive
""" + (WAIT % 10) + """
echo rc=$?
[ -e /tmp/teslausb-trigger-archive ] && echo still-there || echo consumed
cat "$LOG_FILE"
"""
        p = run(s)
        self.assertIn("rc=0", out(p), out(p))
        self.assertIn("consumed", out(p))
        self.assertIn("Manual restart-transfer requested", out(p))

    def test_wait_continues_without_trigger(self):
        s = PRE + extract("wait_for_archive_to_be_unreachable") + """
archive_is_reachable(){ return 0; }
retry(){ "$@"; }
rm -f /tmp/teslausb-trigger-archive
""" + (WAIT % 3) + """
echo rc=$?
"""
        p = run(s)
        self.assertIn("rc=124", out(p), out(p))

    def test_unreachable_archive_does_not_consume_trigger(self):
        s = PRE + extract("wait_for_archive_to_be_unreachable") + """
archive_is_reachable(){ return 1; }
retry(){ "$@"; }
touch /tmp/teslausb-trigger-archive
""" + (WAIT % 10) + """
echo rc=$?
[ -e /tmp/teslausb-trigger-archive ] && echo still-there || echo consumed
cat "$LOG_FILE"
"""
        p = run(s)
        self.assertIn("rc=0", out(p), out(p))
        self.assertIn("still-there", out(p))
        self.assertIn("Archive is unreachable.", out(p))

    def test_archive_clips_clears_stale_trigger(self):
        s = PRE + extract("archive_clips") + """
has_cam_disk(){ return 1; }
timeout(){ return 1; }
mkdir -p /root/bin
printf '#!/bin/bash\nexit 0\n' > /root/bin/connect-archive.sh
printf '#!/bin/bash\nexit 0\n' > /root/bin/disconnect-archive.sh
chmod +x /root/bin/connect-archive.sh /root/bin/disconnect-archive.sh
touch /tmp/teslausb-trigger-archive
archive_clips
[ -e /tmp/teslausb-trigger-archive ] && echo still-there || echo cleared
cat "$LOG_FILE"
"""
        p = run(s)
        self.assertIn("cleared", out(p), out(p))

    def test_trigger_is_in_tmp_and_cycle_uses_awake_start(self):
        src = open(ARCHIVELOOP, encoding="utf-8").read()
        self.assertIn("rm -f /tmp/teslausb-trigger-archive\n", src)
        loop = src[src.index("while true\ndo\n  slowblink"):]
        self.assertLess(loop.index("wait_for_archive_to_be_reachable"), loop.index("awake_start"))
        self.assertLess(loop.index("awake_start"), loop.index("archive_clips"))
        self.assertLess(loop.index("archive_clips"), loop.index("wait_for_archive_to_be_unreachable"))


if __name__ == "__main__":
    unittest.main()
