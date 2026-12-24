#!/usr/bin/env python3
"""Setup installs the RecentClips upload helper next to daemon.py."""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


class SetupRecentUploadTest(unittest.TestCase):
    def test_configure_installs_helper(self):
        src = open(os.path.join(ROOT, "setup", "pi", "configure-teslausb-daemon.sh"), encoding="utf-8").read()
        self.assertIn('install_src_file "run/teslausb-daemon/recent_upload.py" "${DAEMON_DIR}" 755', src)
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "run", "teslausb-daemon", "recent_upload.py")))


if __name__ == "__main__":
    unittest.main()
