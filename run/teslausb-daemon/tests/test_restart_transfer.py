#!/usr/bin/env python3
"""Pi daemon: restart_transfer command creates /tmp/teslausb-trigger-archive only when idle."""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)
import daemon as DM  # noqa: E402


class DaemonRestartTransferTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-restart-daemon-")
        self.mutable = os.path.join(self.tmp, "mutable")
        cfg = {
            "server_url": "http://server:8897", "daemon_token": "t",
            "state_dir": os.path.join(self.mutable, "teslausb-daemon"), "run_dir": os.path.join(self.tmp, "run"),
            "teslacam_link_dir": os.path.join(self.mutable, "TeslaCam"), "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true", "enable_gadget_cmd": "true", "mount_cam_cmd": "true",
            "umount_cam_cmd": "true", "restart_teslausb_cmd": "true", "chime_cmd": "",
            "wifi_iface": "wlan0", "poll_timeout": 2.0, "heartbeat_interval": 1.0,
            "archive_trigger_file": os.path.join(self.tmp, "teslausb-trigger-archive"),
        }
        self.dm = DM.DaemonController(cfg)
        self.trigger = cfg["archive_trigger_file"]
        self.acks = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cmd(self, ctype="restart_transfer", uploading=False, rsync=False, loop=True):
        with mock.patch.object(self.dm, "is_upload_active", return_value=uploading), \
                mock.patch.object(self.dm, "is_rsync_running", return_value=rsync), \
                mock.patch.object(self.dm, "archiveloop_running", return_value=loop):
            return self.dm.execute_command(dict(id="c1", type=ctype, payload={}))

    def test_triggers_when_idle(self):
        st, res = self.run_cmd()
        self.assertEqual(st, "acked")
        self.assertTrue(res["triggered"])
        self.assertTrue(os.path.exists(self.trigger))

    def test_reject_while_uploading(self):
        st, res = self.run_cmd(uploading=True)
        self.assertEqual(st, "failed")
        self.assertEqual(res["error"], "uploading")
        self.assertFalse(os.path.exists(self.trigger))
        st, res = self.run_cmd(rsync=True)
        self.assertEqual(res["error"], "uploading")
        self.assertFalse(os.path.exists(self.trigger))

    def test_reject_when_paused(self):
        self.dm.set_pause_state(True)
        st, res = self.run_cmd()
        self.assertEqual((st, res["error"]), ("failed", "paused"))
        self.assertFalse(os.path.exists(self.trigger))

    def test_reject_when_archiveloop_not_running(self):
        st, res = self.run_cmd(loop=False)
        self.assertEqual((st, res["error"]), ("failed", "archiveloop_not_running"))
        self.assertFalse(os.path.exists(self.trigger))

    def test_existing_trigger_is_idempotent(self):
        open(self.trigger, "w").close()
        st, res = self.run_cmd()
        self.assertEqual(st, "acked")
        self.assertTrue(res.get("already_pending"))

    def test_poll_loop_acks_result(self):
        acks = []
        with mock.patch.object(self.dm, "ack_command", side_effect=lambda cid, st, res: acks.append((cid, st, res))):
            st, res = self.run_cmd()
            self.dm.ack_command("c1", st, res)
        self.assertEqual(acks[0][1], "acked")
        self.assertTrue(os.path.exists(self.trigger))

    def test_does_not_restart_service(self):
        with mock.patch.object(DM, "run_cmd", wraps=DM.run_cmd) as rc:
            self.run_cmd()
        for call in rc.call_args_list:
            self.assertNotIn("systemctl", str(call))


if __name__ == "__main__":
    unittest.main()
