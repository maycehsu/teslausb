"""Upload statistics must include events.tsv entries whose source is the Docker bridge gateway (Option B bridge mode)."""
import os
import shutil
import sys
import tempfile
import time
import unittest

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import teslausb_web as WEB


class UploadStatsSourceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-src-test-")
        self._old_pi = WEB.PI
        self._old_env = os.environ.pop("PI_TAILSCALE_IP", None)
        now = int(time.time())
        self.t_conn = now - 600
        self.t_start = now - 590
        self.t_end = now - 120
        self.t_disc = now - 100
        rows = [
            ("S", "c1", self.t_conn, "172.19.0.1", "mark:connect", "connect"),
            ("E", "c1", self.t_conn, "0", "0", "0", "0"),
            ("S", "r1", self.t_start, "172.19.0.1", "rsync",
             "rsync --server -vlOogDtRe.LsfxCIvu --timeout=60 --size-only --stats . /data/TeslaCam"),
            ("E", "r1", self.t_end, "0", "424268234", "15", "0"),
            ("S", "d1", self.t_disc, "172.19.0.1", "mark:disconnect", "disconnect"),
            ("E", "d1", self.t_disc, "0", "0", "0", "0"),
        ]
        with open(os.path.join(self.tmp, "events.tsv"), "w", encoding="utf-8") as f:
            for r in rows:
                f.write("\t".join(str(x) for x in r) + "\n")

    def tearDown(self):
        WEB.PI = self._old_pi
        if self._old_env is not None:
            os.environ["PI_TAILSCALE_IP"] = self._old_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _build(self):
        return WEB.build(WEB.Source("local", None, self.tmp), 7)

    def _assert_included(self, data):
        self.assertTrue(data["sessions"], "upload session missing")
        self.assertEqual(sum(s["files"] for s in data["sessions"]), 15)
        self.assertEqual(sum(s["bytes"] for s in data["sessions"]), 424268234)
        self.assertEqual(data["marks"]["connect"], self.t_conn)
        self.assertEqual(data["marks"]["disconnect"], self.t_disc)

    def test_docker_gateway_source_counted_when_pi_ip_unset(self):
        WEB.PI = ""
        self._assert_included(self._build())

    def test_docker_gateway_source_counted_when_pi_ip_set(self):
        WEB.PI = "100.64.0.9"   # Pi Tailscale IP configured, but sshd only sees the Docker gateway
        self._assert_included(self._build())

    def test_other_source_still_filtered_when_pi_ip_set(self):
        WEB.PI = "100.64.0.9"
        with open(os.path.join(self.tmp, "events.tsv"), encoding="utf-8") as f:
            txt = f.read().replace("172.19.0.1", "192.168.1.50")
        with open(os.path.join(self.tmp, "events.tsv"), "w", encoding="utf-8") as f:
            f.write(txt)
        data = self._build()
        self.assertEqual(data["sessions"], [])
        self.assertIsNone(data["marks"]["connect"])


if __name__ == "__main__":
    unittest.main()
