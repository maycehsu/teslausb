#!/usr/bin/env python3
"""Unit tests covering P1 GitHub Issues #1-#5 on server connection sessions."""
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))

import control as CTRL  # noqa: E402
import conn_sessions as CS  # noqa: E402
import teslausb_web as WEB  # noqa: E402

T0 = 1798100000.0
MB = 1048576


def ev(off, step, eid=None, **kw):
    t = T0 + off
    d = dict(
        id=eid or ("e-%s-%d" % (step, int(off * 100))),
        ts_epoch=t,
        step=step,
        tier=kw.pop("tier", "basic"),
        seq=int(off * 10) + 1,
        ssid=kw.pop("ssid", None),
        rssi_dbm=kw.pop("rssi_dbm", None),
        detail="",
        error=kw.pop("error", None),
        failed_step=kw.pop("failed_step", None),
        meta=kw.pop("meta", {}),
    )
    d.update(kw)
    return d


def nas(start, end, files, mb=10.0, status="ok", **kw):
    b = int(mb * MB) if files else 0
    d = dict(
        start=T0 + start,
        end=T0 + end,
        files=files,
        bytes=b,
        status=status,
        dur=max(1, end - start),
        sb=b,
        sms=max(1.0, (end - start) * 1000.0),
        speed=None,
        conns=[],
    )
    d.update(kw)
    return d


def make_plan(off, files, pid="p1", created=None, received=None):
    c = int(T0 + (created if created is not None else off))
    r = int(T0 + (received if received is not None else off))
    return dict(id=pid, created=c, received=r, files=files)


class P1Issue1RegroupingTest(unittest.TestCase):
    """#1: Late-event merge (2->1) and split (1->2) must remove superseded rows and never double-count."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-p1-1-")
        self.ctrl = CTRL.ControlStore(self.tmp)

    def tearDown(self):
        self.ctrl.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_merge_two_sessions_removes_residual_row_and_keeps_alias(self):
        # Initially two separate sessions: 1000-1100 (2 files) and 2000-2100 (3 files)
        evs1 = [
            ev(1000, "ssid_connected", ssid="Home", rssi_dbm=-62),
            ev(1002, "nas_connected"),
            ev(1100, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-63),
            ev(2000, "ssid_connected", ssid="Home", rssi_dbm=-64),
            ev(2002, "nas_connected"),
            ev(2100, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-65),
        ]
        data = {"sessions": [nas(1010, 1090, 2, 20.0), nas(2010, 2090, 3, 30.0)]}
        self.ctrl.ingest_connectivity_events(evs1)
        s_before = CS.collect(self.ctrl, data, now=T0 + 5000)
        self.assertEqual(len(s_before), 2)
        self.assertEqual(sum(s["transfer"]["files"] for s in s_before), 5)
        old_ids = [s["session_id"] for s in s_before]

        # Late RSSI events bridge the gap so build_sessions produces 1 merged session (5 files)
        bridge = [
            ev(1300, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-64),
            ev(1550, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-64),
            ev(1800, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-64),
        ]
        self.ctrl.ingest_connectivity_events(bridge)
        s_after = CS.collect(self.ctrl, data, now=T0 + 5000)
        self.assertEqual(len(s_after), 1)
        self.assertEqual(s_after[0]["transfer"]["files"], 5)
        self.assertEqual(self.ctrl.count_connection_sessions(), 1)

        # Superseded session ID still resolves via alias
        surviving_id = s_after[0]["session_id"]
        for oid in old_ids:
            detail = CS.get_session_detail(self.ctrl, oid, now=T0 + 5000)
            self.assertIsNotNone(detail)
            self.assertEqual(detail["session_id"], surviving_id)

        # Backfill is idempotent
        s_bf = CS.backfill_connection_sessions(self.ctrl, data, now=T0 + 5000)
        self.assertEqual(len(s_bf), 1)
        self.assertEqual(s_bf[0]["transfer"]["files"], 5)

    def test_split_one_session_does_not_inherit_combined_total(self):
        # Initially one bridged session with 5 files (2 + 3)
        evs = [
            ev(1000, "ssid_connected", ssid="Home", rssi_dbm=-62),
            ev(1002, "nas_connected"),
            ev(1300, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-63),
            ev(1550, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-64),
            ev(1800, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-64),
            ev(2000, "ssid_connected", ssid="Home", rssi_dbm=-64),
            ev(2100, "wifi_rssi_update", tier="advanced", ssid="Home", rssi_dbm=-65),
        ]
        data = {"sessions": [nas(1010, 1090, 2, 20.0), nas(2010, 2090, 3, 30.0)]}
        self.ctrl.ingest_connectivity_events(evs)
        s_before = CS.collect(self.ctrl, data, now=T0 + 5000)
        self.assertEqual(len(s_before), 1)
        self.assertEqual(s_before[0]["transfer"]["files"], 5)

        # Late pi_sleep at 1500 splits into two sessions (2 + 3 = 5, NOT 5 + 3 = 8)
        self.ctrl.ingest_connectivity_events([ev(1500, "pi_sleep")])
        s_after = CS.collect(self.ctrl, data, now=T0 + 5000)
        self.assertEqual(len(s_after), 2)
        self.assertEqual(sorted(s["transfer"]["files"] for s in s_after), [2, 3])
        self.assertEqual(sum(s["transfer"]["files"] for s in s_after), 5)


class P1Issue2AtomicSyncTest(unittest.TestCase):
    """#2: Concurrent sync interleaving must never overwrite newer events with stale payload + new signature."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-p1-2-")
        self.ctrl = CTRL.ControlStore(self.tmp)

    def tearDown(self):
        self.ctrl.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stale_thread_cannot_overwrite_newer_ingest(self):
        self.ctrl.ingest_connectivity_events([ev(100, "ssid_connected", ssid="Home")])

        entered_build = threading.Event()
        allow_commit = threading.Event()
        orig_build = CS.build_sessions
        call_n = {"n": 0}

        def gated_build(*args, **kwargs):
            res = orig_build(*args, **kwargs)
            if threading.current_thread().name == "thread-A" and call_n["n"] == 0:
                call_n["n"] += 1
                entered_build.set()
                allow_commit.wait(timeout=5.0)
            return res

        errors = []

        def run_a():
            try:
                CS.sync_connection_sessions(self.ctrl, {}, now=T0 + 500, force=True)
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(CS, "build_sessions", side_effect=gated_build):
            ta = threading.Thread(target=run_a, name="thread-A")
            ta.start()
            self.assertTrue(entered_build.wait(timeout=5.0))
            # Thread B ingests event B and syncs while Thread A is paused before commit
            self.ctrl.ingest_connectivity_events([ev(110, "nas_connected")])
            allow_commit.set()
            ta.join(timeout=10.0)

        self.assertEqual(errors, [])
        # Ordinary fast-path read MUST see both events (not 1 stale event cached under new fast_sig)
        ss = CS.sync_connection_sessions(self.ctrl, {}, now=T0 + 500)
        self.assertEqual(len(ss), 1)
        steps = [e["step"] for e in ss[0]["events"]]
        self.assertIn("ssid_connected", steps)
        self.assertIn("nas_connected", steps)


class P1Issue3CacheInvalidationTest(unittest.TestCase):
    """#3: Fast signature must invalidate on sms, plan.done_files, plan file N->T, conns, and presence gaps."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="teslausb-p1-3-")
        self.ctrl = CTRL.ControlStore(self.tmp)

    def tearDown(self):
        self.ctrl.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fast_sig_invalidates_on_sms_plan_conns_and_presence_gaps(self):
        self.ctrl.ingest_connectivity_events([
            ev(10, "ssid_connected", ssid="Home"),
            ev(12, "nas_connected"),
        ])
        n1 = nas(15, 115, 2, 10.0, sms=1000.0,
                 plan={"files": 2, "done_files": 1},
                 conns=[{"kind": "rsync", "ts": T0 + 20}])
        p1 = make_plan(14, [["SentryClips/2026-12-27_00-00-00/a-front.mp4", 1, "N"]], pid="p1")
        data1 = {"sessions": [n1], "plans_all": [p1]}

        s1 = CS.collect(self.ctrl, data1, now=T0 + 5000)
        bps1 = s1[0]["transfer"]["avg_bps"]
        self.assertEqual(s1[0]["pending_reported_files"], 1)

        # 1) sms changes (1000 -> 2000): avg_bps must update without force
        n2 = dict(n1, sms=2000.0)
        s2 = CS.collect(self.ctrl, {"sessions": [n2], "plans_all": [p1]}, now=T0 + 5000)
        self.assertNotEqual(s2[0]["transfer"]["avg_bps"], bps1)

        # 2) plan.done_files changes (1 -> 2): planned_done_files must update without force
        n3 = dict(n2, plan={"files": 2, "done_files": 2})
        s3 = CS.collect(self.ctrl, {"sessions": [n3], "plans_all": [p1]}, now=T0 + 5000)
        self.assertEqual(s3[0]["transfer"].get("planned_done_files"), 2)

        # 3) plan file status changes N -> T (same len(files)): pending_reported_files becomes 0
        p2 = make_plan(14, [["SentryClips/2026-12-27_00-00-00/a-front.mp4", 1, "T"]], pid="p1")
        s4 = CS.collect(self.ctrl, {"sessions": [n3], "plans_all": [p2]}, now=T0 + 5000)
        self.assertEqual(s4[0]["pending_reported_files"], 0)

        # 4) presence gaps KV key is daemon_presence_gaps -> gaps_sig must change
        meta_before = self.ctrl.get_session_inputs_meta()
        with self.ctrl._lock:
            self.ctrl._kv_set(CTRL.PRESENCE_GAPS_KEY, [{"offline_ts": T0 + 120, "online_ts": T0 + 400}])
            self.ctrl._conn.commit()
        meta_after = self.ctrl.get_session_inputs_meta()
        self.assertNotEqual(meta_before["gaps_sig"], meta_after["gaps_sig"])


class P1Issue4CompletionEvidenceTest(unittest.TestCase):
    """#4: Outcome, stage statuses, and end_reason must reflect actual completion evidence."""

    def test_running_transfer_when_daemon_offline_is_not_success(self):
        evs = [ev(0, "ssid_connected", ssid="Home"), ev(2, "nas_connected"), ev(5, "rsync_start")]
        n = nas(5, 60, 1, 10.0, status="running", plan={"files": 10, "done_files": 1})
        s = CS.build_sessions(evs, [n], {}, daemon_connected=False, now=T0 + 4000)[0]
        self.assertNotEqual(s["outcome"], "success")
        self.assertNotEqual(s["status_title"], "傳輸完成")
        self.assertNotEqual(s["transfer_span_state"], "done")

    def test_live_wifi_only_does_not_mark_nas_ok(self):
        evs = [ev(0, "ssid_connected", ssid="Home")]
        ds = {"connected": True, "tailscale_online": False, "current_ssid": "Home"}
        s = CS.build_sessions(evs, [], {}, daemon_connected=True, now=T0 + 10, daemon_status=ds)[0]
        self.assertTrue(s["ongoing"])
        self.assertNotEqual(s["nas"]["status"], "ok")

    def test_offline_without_transfer_or_plan_is_not_no_files(self):
        evs = [ev(0, "ssid_connected", ssid="Home"), ev(2, "nas_connected")]
        s = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 4000, plans=[])[0]
        self.assertFalse(s["pending_reported"])
        self.assertNotEqual(s["outcome"], "success")
        self.assertNotEqual(s["status_title"], "無檔案待傳")
        self.assertFalse(WEB.is_no_pending_session(s))

    def test_recovered_nas_disconnect_clears_end_reason(self):
        evs = [
            ev(0, "ssid_connected", ssid="Home"),
            ev(2, "nas_connected"),
            ev(20, "nas_disconnected", error="timed out"),
            ev(30, "nas_connected"),
            ev(40, "rsync_start"),
            ev(100, "rsync_ok"),
        ]
        n = nas(40, 100, 3, 30.0, status="ok")
        s = CS.build_sessions(evs, [n], {}, daemon_connected=False, now=T0 + 4000)[0]
        self.assertEqual(s["outcome"], "success")
        self.assertEqual(s["status_title"], "傳輸完成")
        self.assertNotEqual(s["end_reason_code"], "nas")

    def test_close_stale_payload_running_transfer_marks_interrupted(self):
        p = {
            "session_id": "s1",
            "start_ts": T0,
            "last_ts": T0 + 60,
            "end_ts": None,
            "ongoing": True,
            "wifi_ongoing": True,
            "transfer_ongoing": True,
            "transfer_start_ts": T0 + 10,
            "transfer_end_ts": None,
            "transfer_span_state": "running",
            "outcome": "live",
            "status_title": "傳輸中",
            "status_kind": "ok",
            "transfer": {"files": 1, "bytes": 10 * MB, "statuses": ["running"], "completion_confirmed": False},
            "nas": {"status": "ok"},
        }
        closed = CS._close_stale_payload(p, T0 + 60, T0 + 4000)
        self.assertFalse(closed["ongoing"])
        self.assertEqual(closed["outcome"], "failed")
        self.assertEqual(closed["status_title"], "傳輸中斷")
        self.assertEqual(closed["transfer_span_state"], "failed")


class P1Issue5PlanAttributionTest(unittest.TestCase):
    """#5: Unique non-overlapping plan attribution so prior empty plan cannot mask reconnect failure."""

    def test_prior_empty_plan_does_not_mask_next_session_tailscale_failure(self):
        evs = [
            ev(1000, "ssid_connected", ssid="Home"),
            ev(1001, "nas_connected"),
            ev(1035, "wifi_disconnected", ssid="Home"),
            ev(1040, "ssid_connected", ssid="Home"),
            ev(1050, "error", failed_step="tailscale_connected", error="tailscale failed"),
            ev(1050, "tailscale_disconnected", error="tailscale failed"),
        ]
        empty_plan = make_plan(1030, [], pid="empty-1")
        ss = CS.build_sessions(evs, [], {}, daemon_connected=False, now=T0 + 2000, plans=[empty_plan])
        self.assertEqual(len(ss), 2)
        newest, oldest = ss[0], ss[1]
        # Empty plan at 1030 belongs ONLY to the first session
        self.assertTrue(oldest["pending_reported"])
        self.assertEqual(oldest["pending_reported_files"], 0)
        # Second session stays Tailscale failure and is NOT hidden as 無檔案待傳
        self.assertFalse(newest["pending_reported"])
        self.assertEqual(newest["outcome"], "failed")
        self.assertEqual(newest["failed_stage"], "tailscale")
        self.assertFalse(WEB.is_no_pending_session(newest))


if __name__ == "__main__":
    unittest.main()
