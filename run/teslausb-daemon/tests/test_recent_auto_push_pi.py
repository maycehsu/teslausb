#!/usr/bin/env python3
"""Pi daemon: automatic RecentClips scan push on connect / reconnect / link farm change."""
import os
import shutil
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_recent_upload_pi as T  # noqa: E402
import recent_upload as RU  # noqa: E402


class AutoPushTest(T.Base):
    def setUp(self):
        super().setUp()
        cfg = {
            "server_url": "http://server:8897", "daemon_token": "t",
            "state_dir": os.path.join(self.mutable, "teslausb-daemon"), "run_dir": os.path.join(self.tmp, "run"),
            "teslacam_link_dir": self.links, "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true", "enable_gadget_cmd": "true", "mount_cam_cmd": "true",
            "umount_cam_cmd": "true", "restart_teslausb_cmd": "true", "chime_cmd": "",
            "wifi_iface": "wlan0", "poll_timeout": 2.0, "heartbeat_interval": 1.0,
            "archive_trigger_file": os.path.join(self.tmp, "teslausb-trigger-archive"),
        }
        self.dm = T.DM.DaemonController(cfg)
        self.calls = []
        self.status = 200
        self.raise_exc = None

    def fake_api(self, method, path, body=None, timeout=10):
        self.calls.append((method, path, body))
        if self.raise_exc:
            raise self.raise_exc
        return self.status, {"ok": True}

    def tick(self, up, now=None):
        with mock.patch.object(self.dm, "api_request", side_effect=self.fake_api):
            r = self.dm.recent_auto_tick(up, now=now)
            t = self.dm._recent_push_thread
            if t is not None:
                t.join(10)
        return r

    def pushes(self):
        return [c for c in self.calls if c[1] == "/api/v1/daemon/recent-scan"]

    def remove_one_link(self):
        root = os.path.join(self.links, "RecentClips")
        for d in sorted(os.listdir(root)):
            dd = os.path.join(root, d)
            for n in sorted(os.listdir(dd)):
                os.unlink(os.path.join(dd, n))
                return

    def test_signature_tracks_link_farm_changes(self):
        self.minutes("2026-12-24 10:00:00", 2)
        s1 = RU.link_farm_signature()
        self.assertEqual(s1, RU.link_farm_signature())
        self.minutes("2026-12-24 10:05:00", 1)
        s2 = RU.link_farm_signature()
        self.assertNotEqual(s1, s2)
        # snapshot released -> its links removed
        self.remove_one_link()
        self.assertNotEqual(s2, RU.link_farm_signature())
        # signature never follows symlinks: dangling links are fine
        shutil.rmtree(self.snaps)
        self.assertIsInstance(RU.link_farm_signature(), str)

    def test_initial_connect_pushes(self):
        self.minutes("2026-12-24 10:00:00", 3)
        self.assertIsNone(self.tick(False))
        self.assertEqual(self.pushes(), [])
        self.assertEqual(self.tick(True), "connect")
        p = self.pushes()
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0][0], "POST")
        self.assertEqual(p[0][2]["reason"], "connect")
        self.assertEqual(len(p[0][2]["scan"]["segments"]), 1)
        self.assertIn("queue", p[0][2])
        self.assertTrue(os.path.exists(RU.scan_path()))

    def test_no_spam_while_unchanged(self):
        self.minutes("2026-12-24 10:00:00", 3)
        self.tick(True)
        t0 = time.time()
        for i in range(1, 6):
            self.assertIsNone(self.tick(True, now=t0 + i * 61))
        self.assertEqual(len(self.pushes()), 1)

    def test_reconnect_pushes_again(self):
        self.minutes("2026-12-24 10:00:00", 3)
        self.tick(True)
        self.tick(False)
        self.tick(False)
        self.assertEqual(self.tick(True), "reconnect")
        p = self.pushes()
        self.assertEqual(len(p), 2)
        self.assertEqual(p[1][2]["reason"], "reconnect")

    def test_snapshot_change_while_online_pushes(self):
        self.minutes("2026-12-24 10:00:00", 3)
        self.tick(True)
        t0 = time.time()
        self.minutes("2026-12-24 11:00:00", 2)
        self.assertIsNone(self.tick(True, now=t0 + 20))   # throttled: signature not checked yet
        self.assertEqual(len(self.pushes()), 1)
        self.assertEqual(self.tick(True, now=t0 + 120), "snapshot_change")
        p = self.pushes()
        self.assertEqual(len(p), 2)
        self.assertEqual(p[1][2]["reason"], "snapshot_change")
        self.assertEqual(len(p[1][2]["scan"]["segments"]), 2)
        self.assertIsNone(self.tick(True, now=t0 + 300))
        self.assertEqual(len(self.pushes()), 2)

    def test_server_error_retries_later_not_every_tick(self):
        self.minutes("2026-12-24 10:00:00", 3)
        self.raise_exc = OSError("connection refused")
        self.assertEqual(self.tick(True), "connect")
        self.assertEqual(len(self.pushes()), 1)
        self.assertIsNone(self.dm._recent_pushed_sig)
        t0 = time.time()
        self.assertIsNone(self.tick(True, now=t0 + 5))
        self.assertEqual(len(self.pushes()), 1)
        self.raise_exc = None
        self.status = 500
        self.tick(True, now=t0 + 120)
        self.assertEqual(len(self.pushes()), 2)
        self.status = 200
        self.tick(True, now=t0 + 300)
        self.assertEqual(len(self.pushes()), 3)
        self.assertIsNotNone(self.dm._recent_pushed_sig)
        self.tick(True, now=t0 + 600)
        self.assertEqual(len(self.pushes()), 3)

    def test_failed_push_retried_on_reconnect(self):
        self.minutes("2026-12-24 10:00:00", 3)
        self.status = 503
        self.tick(True)
        self.tick(False)
        self.status = 200
        self.assertEqual(self.tick(True), "reconnect")
        self.assertEqual(len(self.pushes()), 2)
        self.assertIsNotNone(self.dm._recent_pushed_sig)

    def test_manual_scan_command_unchanged(self):
        self.minutes("2026-12-24 10:00:00", 3)
        st, res = self.dm.execute_command(dict(id="c1", type="recent_scan", payload={}))
        self.assertEqual(st, "acked")
        self.assertEqual(len(res["scan"]["segments"]), 1)


if __name__ == "__main__":
    unittest.main()
