#!/usr/bin/env python3
"""archiveloop + setup wiring for the on-demand RecentClips upload queue."""
import os
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class ArchiveloopRecentWiringTest(unittest.TestCase):
    def test_prepare_before_count_and_finalize_after_rsync(self):
        src = open(os.path.join(ROOT, "run", "archiveloop"), encoding="utf-8").read()
        i_filter = src.index('filterfile "${sentrylist}"')
        i_prep = src.index("recent_upload.py prepare")
        i_count = src.index('sentry_count=$(grep -c -v TeslaTrackMode "$sentrylist")')
        i_rsync = src.index('/root/bin/archive-clips.sh "$overlaymerged"')
        i_fin = src.index("recent_upload.py finalize")
        i_save = src.index("# copy the list of archived files back to /mutable")
        self.assertTrue(i_filter < i_prep < i_count)
        self.assertTrue(i_rsync < i_fin < i_save)
        # helper failures never abort archiveloop
        for line in src.splitlines():
            if "recent_upload.py" in line and "python3" in line:
                self.assertIn("|| true", line)

    def test_bash_syntax(self):
        p = subprocess.run(["docker", "run", "--rm", "-v", "%s:/src:ro" % ROOT, "debian:bookworm", "bash", "-n",
                            "/src/run/archiveloop"], capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
