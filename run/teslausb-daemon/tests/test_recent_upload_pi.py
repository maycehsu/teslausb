#!/usr/bin/env python3
"""Pi: on-demand RecentClips scan, durable queue, staging into archiveloop's pending list."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)
import recent_upload as RU  # noqa: E402
import daemon as DM  # noqa: E402

CAMS = ("front", "back", "left_repeater", "right_repeater")


def ts(s):
    return int(time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S")))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="recent-pi-")
        self.mutable = os.path.join(self.tmp, "mutable")
        self.links = os.path.join(self.mutable, "TeslaCam")
        self.snaps = os.path.join(self.tmp, "snapshots")
        os.makedirs(os.path.join(self.links, "RecentClips"))
        os.makedirs(self.snaps)
        self.env = mock.patch.dict(os.environ, {
            "RECENT_QUEUE_FILE": os.path.join(self.mutable, "recent_upload_queue.json"),
            "RECENT_SCAN_FILE": os.path.join(self.mutable, "recent_scan.json"),
            "TESLACAM_LINK_DIR": self.links,
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add_clip(self, stamp, cams=CAMS, size=200000, snap="snap-000001"):
        """Create snapshot files and link-farm symlinks like make_snapshot.sh does."""
        date = stamp[:10]
        sd = os.path.join(self.snaps, snap, "mnt", "TeslaCam", "RecentClips")
        ld = os.path.join(self.links, "RecentClips", date)
        os.makedirs(sd, exist_ok=True)
        os.makedirs(ld, exist_ok=True)
        stamp_us = stamp.replace(" ", "_").replace(":", "-")
        for c in cams:
            name = "%s-%s.mp4" % (stamp_us, c)
            real = os.path.join(sd, name)
            with open(real, "wb") as f:
                f.write(b"x" * size)
            ln = os.path.join(ld, name)
            if not os.path.lexists(ln):
                os.symlink(real, ln)

    def minutes(self, start, n, step=60):
        t0 = ts(start)
        for i in range(n):
            self.add_clip(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0 + i * step)))


class ScanTest(Base):
    def test_segments_split_on_gap_over_3_min(self):
        self.minutes("2026-12-24 10:00:00", 5)            # 10:00..10:04
        self.minutes("2026-12-24 10:07:00", 2)            # gap 3 min -> same segment
        self.minutes("2026-12-24 10:12:00", 3)            # gap 4 min -> new segment
        res = RU.scan()
        self.assertEqual(len(res["segments"]), 2)
        newest, older = res["segments"]
        self.assertEqual(older["minute_count"], 7)
        self.assertEqual(older["clip_count"], 28)
        self.assertEqual(older["bytes"], 28 * 200000)
        self.assertEqual(older["start"], ts("2026-12-24 10:00:00"))
        self.assertEqual(older["end"], ts("2026-12-24 10:08:00") + 60)
        self.assertEqual(newest["minute_count"], 3)
        self.assertEqual(len(older["minutes"]), 7)
        self.assertEqual(older["minutes"][0][1:], [4, 800000])
        self.assertEqual(RU.latest_scan()["clip_count"], 40)

    def test_scan_skips_small_dangling_and_foreign_files(self):
        self.add_clip("2026-12-24 11:00:00", size=200000)
        self.add_clip("2026-12-24 11:01:00", size=1000)
        d = os.path.join(self.links, "RecentClips", "2026-12-24")
        os.symlink(os.path.join(self.tmp, "missing.mp4"), os.path.join(d, "2026-12-24_11-02-00-front.mp4"))
        with open(os.path.join(d, "thumb.png"), "wb") as f:
            f.write(b"p")
        clips = RU.list_recent_files()
        self.assertEqual(len(clips), 4)


class QueueTest(Base):
    def test_enqueue_persists_and_resolves_files(self):
        self.minutes("2026-12-24 10:00:00", 10)
        it = RU.enqueue("2026-12-24 10:02", "2026-12-24 10:04")   # minute precision end covers 10:04:59
        self.assertEqual(len(it["files"]), 12)
        self.assertTrue(it["folder"].startswith("RecentPick_2026-12-24_1002_1004"))
        self.assertTrue(os.path.isfile(os.environ["RECENT_QUEUE_FILE"]))
        # simulate reboot: fresh read from disk
        q = json.load(open(os.environ["RECENT_QUEUE_FILE"]))
        self.assertEqual(q["items"][0]["status"], "pending")
        s = RU.queue_summary()
        self.assertEqual(s["active"], 1)
        self.assertEqual(s["pending_files"], 12)

    def test_enqueue_validation(self):
        self.minutes("2026-12-24 10:00:00", 2)
        with self.assertRaises(ValueError):
            RU.enqueue("2026-12-24 10:05", "2026-12-24 10:01")
        with self.assertRaises(ValueError):
            RU.enqueue("2026-12-24 12:00", "2026-12-24 12:30")
        with self.assertRaises(ValueError):
            RU.enqueue("bad", "2026-12-24 12:30")

    def test_cancel_pending(self):
        self.minutes("2026-12-24 10:00:00", 2)
        it = RU.enqueue(ts("2026-12-24 10:00:00"), ts("2026-12-24 10:01:30"))
        RU.cancel(it["id"])
        self.assertEqual(RU.queue_summary()["items"][0]["status"], "cancelled")
        self.assertFalse(RU.has_pending())
        with self.assertRaises(ValueError):
            RU.cancel(it["id"])
        with self.assertRaises(ValueError):
            RU.cancel("../x")

    def test_expired_when_snapshot_links_gone(self):
        self.minutes("2026-12-24 10:00:00", 2)
        RU.enqueue("2026-12-24 10:00", "2026-12-24 10:01")
        shutil.rmtree(os.path.join(self.links, "RecentClips"))
        s = RU.queue_summary(check_sources=True)
        self.assertEqual(s["items"][0]["status"], "expired")
        self.assertEqual(s["items"][0]["expired"], 8)


class PipelineTest(Base):
    def setUp(self):
        super().setUp()
        self.overlay = os.path.join(self.tmp, "merged")
        os.makedirs(os.path.join(self.overlay, "SavedClips"))
        self.lst = os.path.join(self.tmp, "sentry_files")
        with open(self.lst, "w") as f:
            f.write("SavedClips/2026-12-24_09-00-00/2026-12-24_09-00-00-front.mp4\n")

    def staged(self):
        out = []
        for root, _, files in os.walk(os.path.join(self.overlay, "RecentClips")):
            for n in files:
                out.append(os.path.join(root, n))
        return out

    def test_prepare_merges_into_pending_list_and_finalize_marks_done(self):
        self.minutes("2026-12-24 10:00:00", 3)
        it = RU.enqueue("2026-12-24 10:00", "2026-12-24 10:02")
        added = RU.prepare(self.overlay, self.lst)
        self.assertEqual(len(added), 12)
        lines = open(self.lst).read().split()
        self.assertEqual(len(lines), 13)          # existing SavedClips entry kept + queued clips
        folder = it["folder"]
        self.assertTrue(all(a.startswith("RecentClips/%s/" % folder) for a in added))
        for p in self.staged():
            self.assertTrue(os.path.islink(p))
            self.assertTrue(os.path.isfile(p))   # resolves to the snapshot file
        self.assertEqual(RU.queue_summary()["items"][0]["status"], "transferring")
        # second prepare in same overlay does not duplicate list entries
        self.assertEqual(RU.prepare(self.overlay, self.lst), [])
        # rsync transfers 8 of 12 and removes those staged links; 4 remain (interrupted)
        st = sorted(self.staged())
        for p in st[:8]:
            os.unlink(p)
        self.assertEqual(RU.finalize(self.overlay, self.lst), 8)
        s = RU.queue_summary()["items"][0]
        self.assertEqual((s["done"], s["pending"], s["status"]), (8, 4, "transferring"))
        # next cycle: fresh overlay, only the 4 remaining are re-added (resume)
        shutil.rmtree(self.overlay)
        os.makedirs(self.overlay)
        with open(self.lst, "w") as f:
            pass
        added = RU.prepare(self.overlay, self.lst)
        self.assertEqual(len(added), 4)
        for p in self.staged():
            os.unlink(p)
        RU.finalize(self.overlay, self.lst)
        s = RU.queue_summary()["items"][0]
        self.assertEqual((s["done"], s["pending"], s["status"]), (12, 0, "completed"))
        self.assertEqual(s["cam_id"], "RecentClips/" + folder)

    def test_interrupted_before_any_transfer_keeps_all_pending(self):
        self.minutes("2026-12-24 10:00:00", 2)
        RU.enqueue("2026-12-24 10:00", "2026-12-24 10:01")
        RU.prepare(self.overlay, self.lst)
        RU.finalize(self.overlay, self.lst)       # nothing removed
        s = RU.queue_summary()["items"][0]
        self.assertEqual((s["done"], s["pending"]), (0, 8))

    def test_missing_sources_are_pruned_without_breaking_list(self):
        self.minutes("2026-12-24 10:00:00", 2)
        RU.enqueue("2026-12-24 10:00", "2026-12-24 10:01")
        # one minute ages out of the snapshots
        d = os.path.join(self.links, "RecentClips", "2026-12-24")
        for n in os.listdir(d):
            if "10-01-00" in n:
                os.unlink(os.path.join(d, n))
        added = RU.prepare(self.overlay, self.lst)
        self.assertEqual(len(added), 4)
        s = RU.queue_summary()["items"][0]
        self.assertEqual(s["expired"], 4)
        for p in self.staged():
            os.unlink(p)
        RU.finalize(self.overlay, self.lst)
        s = RU.queue_summary()["items"][0]
        self.assertEqual(s["status"], "completed")

    def test_cancelled_items_are_not_staged(self):
        self.minutes("2026-12-24 10:00:00", 2)
        it = RU.enqueue("2026-12-24 10:00", "2026-12-24 10:01")
        RU.cancel(it["id"])
        self.assertEqual(RU.prepare(self.overlay, self.lst), [])
        self.assertEqual(len(open(self.lst).read().split()), 1)


class DaemonCommandTest(Base):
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
        self.dm = DM.DaemonController(cfg)
        self.trigger = cfg["archive_trigger_file"]

    def cmd(self, ctype, payload=None):
        with mock.patch.object(self.dm, "is_upload_active", return_value=False), \
                mock.patch.object(self.dm, "is_rsync_running", return_value=False), \
                mock.patch.object(self.dm, "archiveloop_running", return_value=True):
            return self.dm.execute_command(dict(id="c1", type=ctype, payload=payload or {}))

    def test_scan_enqueue_status_cancel(self):
        self.minutes("2026-12-24 10:00:00", 4)
        st, res = self.cmd("recent_scan")
        self.assertEqual(st, "acked")
        self.assertEqual(len(res["scan"]["segments"]), 1)
        st, res = self.cmd("recent_enqueue", {"start": "2026-12-24 10:01", "end": "2026-12-24 10:02"})
        self.assertEqual(st, "acked")
        self.assertTrue(res["triggered"])
        self.assertTrue(os.path.exists(self.trigger))
        qid = res["queued"]
        st, res = self.cmd("recent_status")
        self.assertEqual(res["queue"]["items"][0]["id"], qid)
        st, res = self.cmd("recent_cancel", {"id": qid})
        self.assertEqual(st, "acked")
        self.assertEqual(res["queue"]["items"][0]["status"], "cancelled")

    def test_enqueue_empty_range_fails(self):
        st, res = self.cmd("recent_enqueue", {"start": "2026-12-24 10:01", "end": "2026-12-24 10:02"})
        self.assertEqual(st, "failed")
        self.assertIn("沒有", res["error"])


if __name__ == "__main__":
    unittest.main()
