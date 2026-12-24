#!/usr/bin/env python3
"""Pi daemon Wi-Fi AP config: read/apply NetworkManager keyfiles and wpa_supplicant.conf, lock, ro remount."""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

DAEMON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DAEMON_DIR)
import daemon as DM  # noqa: E402

PW_HOME = "home-secret-pw"
PW_PHONE = "phone-secret-1"
PW_NEW = "brand-new-pw-9"

EXT_KEYFILE = """[connection]
id=wifi-ext
uuid=11111111-1111-1111-1111-111111111111
type=wifi
interface-name=wlan0
autoconnect=true

[wifi]
mode=infrastructure
ssid=HomeNet
hidden=true
bssid=00:00:00:00:00:01
cloned-mac-address=permanent

[wifi-security]
key-mgmt=wpa-psk
psk=%s
pmf=1

[ipv4]
method=auto
""" % PW_HOME

OPEN_KEYFILE = """[connection]
id=Green_B2
uuid=22222222-2222-2222-2222-222222222222
type=wifi
autoconnect=true
autoconnect-priority=10

[wifi]
mode=infrastructure
ssid=Green_B2

[ipv4]
method=auto
"""

USB_KEYFILE = """[connection]
id=usb0-ll
type=ethernet
interface-name=usb0
"""


class FakeRunner(object):
    def __init__(self):
        self.calls = []
        self.fail_rw = False

    def __call__(self, cmd, extra_args=None, timeout=60):
        self.calls.append(cmd)
        if cmd.startswith("systemctl is-active NetworkManager"):
            return 0, "active\n", ""
        if "remount,rw" in cmd and self.fail_rw:
            return 1, "", "fail"
        if cmd.startswith("iw dev"):
            return 0, self.iw, ""
        return 0, "", ""

    iw = ""


class Base(unittest.TestCase):
    backend = "nm"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wifi-ap-pi-")
        self.state = os.path.join(self.tmp, "mutable", "teslausb-daemon")
        os.makedirs(self.state)
        self.nm = os.path.join(self.tmp, "nm")
        os.makedirs(self.nm)
        self.wpa = os.path.join(self.tmp, "wpa_supplicant.conf")
        self.mounts = os.path.join(self.tmp, "mounts")
        with open(self.mounts, "w") as f:
            f.write("/dev/root / ext4 ro,noatime 0 0\n")
        self.run = FakeRunner()
        if self.backend == "nm":
            self.write(os.path.join(self.nm, "wifi-ext.nmconnection"), EXT_KEYFILE)
            self.write(os.path.join(self.nm, "Green_B2.nmconnection"), OPEN_KEYFILE)
            self.write(os.path.join(self.nm, "usb0-ll"), USB_KEYFILE)
        else:
            self.write(self.wpa, 'ctrl_interface=DIR=/var/run/wpa_supplicant\nupdate_config=1\n\nnetwork={\n  ssid="HomeNet"\n  psk="%s"\n  key_mgmt=WPA-PSK\n}\n\nnetwork={\n  ssid="Green_B2"\n  key_mgmt=NONE\n  priority=10\n}\n' % PW_HOME)
        self.mgr = DM.WifiApManager(self.state, nm_dir=self.nm, wpa_conf=self.wpa, runner=self.run,
                                    mounts_file=self.mounts, backend=self.backend)
        self.set_connected("HomeNet")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def write(p, s):
        with open(p, "w") as f:
            f.write(s)

    def set_connected(self, ssid):
        self.run.iw = ("Connected to 00:00:00:00:00:01\n\tSSID: %s\n\tsignal: -60 dBm\n" % ssid) if ssid else "Not connected.\n"

    def profiles(self):
        return {p["ssid"]: p for p in self.mgr.public_list()}

    def all_text(self):
        out = ""
        for d in (self.nm,):
            for fn in os.listdir(d):
                out += open(os.path.join(d, fn)).read()
        if os.path.exists(self.wpa):
            out += open(self.wpa).read()
        return out

    def desired(self, rev, aps, locked=None):
        return dict(revision=rev, aps=aps, locked_ssid=locked)

    base_keep = [dict(ssid="HomeNet", source_ssid="HomeNet", security="wpa", priority=0, keep_password=True),
                 dict(ssid="Green_B2", source_ssid="Green_B2", security="open", priority=10, keep_password=True)]


class NmTest(Base):
    def test_read_profiles(self):
        p = self.profiles()
        self.assertEqual(sorted(p), ["Green_B2", "HomeNet"])
        self.assertEqual(p["HomeNet"]["security"], "wpa")
        self.assertTrue(p["HomeNet"]["has_password"])
        self.assertEqual(p["Green_B2"]["security"], "open")
        self.assertEqual(p["Green_B2"]["priority"], 10)
        self.assertNotIn(PW_HOME, json.dumps(self.mgr.report()))

    def test_add_with_password_and_reload_and_ro(self):
        aps = self.base_keep + [dict(ssid="Phone", source_ssid=None, security="wpa", priority=-10, password=PW_PHONE)]
        st, rev, err = self.mgr.apply_desired(self.desired(1, aps))
        self.assertEqual((st, rev, err), ("synced", 1, None))
        p = self.profiles()
        self.assertIn("Phone", p)
        self.assertEqual(p["Phone"]["priority"], -10)
        self.assertIn(PW_PHONE, self.all_text())
        self.assertIn("nmcli connection reload", self.run.calls)
        self.assertIn("mount -o remount,rw /", self.run.calls)
        self.assertEqual(self.run.calls[-2:] if "reconfigure" in self.run.calls[-1] else None, None)
        self.assertIn("mount -o remount,ro,noatime /", self.run.calls)
        self.assertGreater(self.run.calls.index("mount -o remount,ro,noatime /"), self.run.calls.index("mount -o remount,rw /"))
        # untouched locked profile keeps special options
        self.assertIn("pmf=1", open(os.path.join(self.nm, "wifi-ext.nmconnection")).read())
        f = os.path.join(self.nm, "Phone.nmconnection")
        self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)
        rep = self.mgr.report()
        self.assertEqual(rep["wifi_aps_status"], "synced")
        self.assertEqual(rep["wifi_aps_revision"], 1)
        self.assertNotIn(PW_PHONE, json.dumps(rep))

    def test_ro_restored_on_error(self):
        aps = self.base_keep + [dict(ssid="Phone", security="open", priority=0)]
        with mock.patch.object(self.mgr, "_write_private", side_effect=OSError("disk")):
            st, rev, err = self.mgr.apply_desired(self.desired(2, aps))
        self.assertEqual(st, "error")
        self.assertIn("mount -o remount,ro,noatime /", self.run.calls)
        self.assertEqual(self.mgr.report()["wifi_aps_status"], "error")

    def test_rw_failure_does_not_leave_rw(self):
        self.run.fail_rw = True
        st, _, _ = self.mgr.apply_desired(self.desired(3, self.base_keep + [dict(ssid="Phone", security="open")]))
        self.assertEqual(st, "error")
        self.assertIn("mount -o remount,ro,noatime /", self.run.calls)

    def test_edit_keeps_password_and_extra_options(self):
        self.set_connected("Green_B2")
        aps = [dict(ssid="HomeNet2", source_ssid="HomeNet", security="wpa", priority=5, keep_password=True),
               self.base_keep[1]]
        st, _, err = self.mgr.apply_desired(self.desired(4, aps))
        self.assertEqual(st, "synced", err)
        txt = open(os.path.join(self.nm, "wifi-ext.nmconnection")).read()
        self.assertIn("ssid=HomeNet2", txt)
        self.assertIn("psk=%s" % PW_HOME, txt)
        self.assertIn("pmf=1", txt)
        self.assertIn("hidden=true", txt)
        self.assertIn("autoconnect-priority=5", txt)
        # change password
        aps[0] = dict(ssid="HomeNet2", source_ssid="HomeNet2", security="wpa", priority=5, password=PW_NEW)
        st, _, err = self.mgr.apply_desired(self.desired(5, aps))
        self.assertEqual(st, "synced", err)
        txt = open(os.path.join(self.nm, "wifi-ext.nmconnection")).read()
        self.assertIn("psk=%s" % PW_NEW, txt)
        self.assertNotIn(PW_HOME, txt)

    def test_delete_other(self):
        st, _, err = self.mgr.apply_desired(self.desired(6, [self.base_keep[0]]))
        self.assertEqual(st, "synced", err)
        self.assertEqual(sorted(self.profiles()), ["HomeNet"])
        self.assertTrue(os.path.exists(os.path.join(self.nm, "usb0-ll")))

    def test_lock_rejects_modify_or_delete_locked(self):
        cases = [
            [dict(ssid="HomeNet", source_ssid="HomeNet", security="wpa", priority=0, password=PW_NEW), self.base_keep[1]],
            [dict(ssid="Renamed", source_ssid="HomeNet", security="wpa", priority=0, keep_password=True), self.base_keep[1]],
            [dict(ssid="HomeNet", source_ssid="HomeNet", security="open", priority=0), self.base_keep[1]],
            [dict(ssid="HomeNet", source_ssid="HomeNet", security="wpa", priority=7, keep_password=True), self.base_keep[1]],
            [self.base_keep[1]],
        ]
        before = self.all_text()
        for i, aps in enumerate(cases):
            self.run.calls.clear()
            st, _, err = self.mgr.apply_desired(self.desired(10 + i, aps))
            self.assertEqual(st, "error", aps)
            self.assertEqual(err, "前一個連線的 AP（HomeNet）已鎖定保護，不可修改或刪除，避免改錯無法再連線")
            self.assertEqual(self.all_text(), before)
            self.assertNotIn("mount -o remount,rw /", self.run.calls)

    def test_lock_uses_last_connected_when_disconnected(self):
        self.assertEqual(self.mgr.last_connected_ssid(), "HomeNet")
        self.set_connected(None)
        self.assertEqual(self.mgr.last_connected_ssid(), "HomeNet")
        st, _, err = self.mgr.apply_desired(self.desired(20, [self.base_keep[1]]))
        self.assertEqual(st, "error")
        self.assertIn("HomeNet", err)

    def test_validation(self):
        for aps in (self.base_keep + [dict(ssid="x%d" % i, security="open") for i in range(3)],
                    self.base_keep + [dict(ssid="Green_B2", security="open")],
                    self.base_keep + [dict(ssid="", security="open")],
                    self.base_keep + [dict(ssid="bad\nssid", security="open")],
                    self.base_keep + [dict(ssid="NoPass", security="wpa")]):
            st, _, err = self.mgr.apply_desired(self.desired(30, aps))
            self.assertEqual(st, "error", aps)
        self.assertEqual(sorted(self.profiles()), ["Green_B2", "HomeNet"])


class WpaTest(Base):
    backend = "wpa"

    def test_wpa_add_edit_delete(self):
        self.assertEqual(sorted(self.profiles()), ["Green_B2", "HomeNet"])
        aps = self.base_keep + [dict(ssid="Phone", security="wpa", priority=-10, password=PW_PHONE)]
        st, _, err = self.mgr.apply_desired(self.desired(1, aps))
        self.assertEqual(st, "synced", err)
        self.assertIn(PW_PHONE, open(self.wpa).read())
        self.assertIn("mount -o remount,ro,noatime /", self.run.calls)
        aps = [self.base_keep[0], dict(ssid="Phone", source_ssid="Phone", security="wpa", priority=-5, keep_password=True)]
        st, _, err = self.mgr.apply_desired(self.desired(2, aps))
        self.assertEqual(st, "synced", err)
        txt = open(self.wpa).read()
        self.assertIn(PW_PHONE, txt)
        self.assertNotIn("Green_B2", txt)
        self.assertIn("ctrl_interface", txt)
        self.assertEqual(self.profiles()["Phone"]["priority"], -5)

    def test_wpa_lock(self):
        st, _, err = self.mgr.apply_desired(self.desired(3, [self.base_keep[1]]))
        self.assertEqual(st, "error")
        self.assertIn("已鎖定保護", err)


class DaemonIntegrationTest(Base):
    def test_poll_payload_and_heartbeat(self):
        cfg = {
            "server_url": "http://server:8897", "daemon_token": "t",
            "state_dir": self.state, "run_dir": os.path.join(self.tmp, "run"),
            "teslacam_link_dir": os.path.join(self.tmp, "mutable", "TeslaCam"), "cam_mount": os.path.join(self.tmp, "cam"),
            "disable_gadget_cmd": "true", "enable_gadget_cmd": "true", "mount_cam_cmd": "true",
            "umount_cam_cmd": "true", "restart_teslausb_cmd": "true", "chime_cmd": "",
            "wifi_iface": "wlan0", "poll_timeout": 2.0, "heartbeat_interval": 1.0,
            "nm_conn_dir": self.nm, "wpa_conf_path": self.wpa, "wifi_backend": "nm", "mounts_file": self.mounts,
        }
        dm = DM.DaemonController(cfg)
        dm.wifi_aps.runner = self.run
        payload = dict(version=3, wifi_ap_settings=self.desired(7, self.base_keep + [dict(ssid="Phone", security="wpa", password=PW_PHONE)]))
        dm.sync_from_poll_payload(payload)
        sent = {}

        def fake_api(method, path, body=None, timeout=None):
            sent.update(body or {})
            return 200, {}
        with mock.patch.object(dm, "api_request", side_effect=fake_api):
            dm.send_heartbeat({"ssid": "HomeNet", "signal_dbm": "-60", "freq": "2412", "rate": "24"})
        self.assertEqual(sent["wifi_aps_revision"], 7)
        self.assertEqual(sent["wifi_aps_status"], "synced")
        self.assertEqual(sent["last_connected_ssid"], "HomeNet")
        self.assertEqual(sorted(a["ssid"] for a in sent["wifi_aps"]), ["Green_B2", "HomeNet", "Phone"])
        blob = json.dumps(sent)
        self.assertNotIn(PW_PHONE, blob)
        self.assertNotIn(PW_HOME, blob)


if __name__ == "__main__":
    unittest.main()
