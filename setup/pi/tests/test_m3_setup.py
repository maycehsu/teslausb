import email.utils
import http.server
import os
import socketserver
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


class _DateHeaderHandler(http.server.BaseHTTPRequestHandler):
    date_epoch = 1797800000

    def do_HEAD(self):
        self.send_response_only(204)
        self.send_header("Date", email.utils.formatdate(self.date_epoch, usegmt=True))
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class TestM3Setup(unittest.TestCase):
    def _run_script(self, rel_path, extra_env=None, check=True):
        env = os.environ.copy()
        env["TESLAUSB_DRY_RUN"] = "1"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(REPO_ROOT / rel_path)],
            env=env,
            capture_output=True,
            text=True,
            check=check,
        )

    def test_01_bash_syntax_all_m3_scripts(self):
        scripts = [
            "setup/pi/configure-wifi.sh",
            "setup/pi/configure-tailscale.sh",
            "setup/pi/configure-clock-sync.sh",
            "setup/pi/configure-rsync-ssh.sh",
            "setup/pi/configure-teslausb-daemon.sh",
            "setup/pi/setup-teslausb",
            "setup/pi/configure.sh",
            "setup/pi/make-root-fs-readonly.sh",
            "pi-gen-sources/00-teslausb-tweaks/files/rc.local",
            "pi-gen-sources/00-teslausb-tweaks/files/teslausb_setup_variables.conf.sample",
            "run/rsync_archive/archive-is-reachable.sh",
            "run/rsync_archive/archive-clips.sh",
            "run/send-push-message",
            "run/teslausb-daemon/hooks/connect-archive.sh",
            "run/teslausb-daemon/hooks/archive-filter",
            "run/teslausb-daemon/hooks/archive-clips.sh",
            "run/teslausb-daemon/hooks/plan.sh",
            "run/teslausb-daemon/hooks/disconnect-archive.sh",
            "run/teslausb-daemon/hooks/push-message-hook.sh",
        ]
        bash_bin = "/opt/homebrew/bin/bash" if Path("/opt/homebrew/bin/bash").is_file() else "bash"
        ver_out = subprocess.check_output([bash_bin, "-c", "echo ${BASH_VERSINFO[0]}"], text=True).strip()
        bash_major = int(ver_out) if ver_out.isdigit() else 3
        for rel in scripts:
            # Upstream setup/pi/setup-teslausb uses Bash 4+ ';&' fallthrough; skip only on macOS Bash 3.2
            if rel == "setup/pi/setup-teslausb" and bash_major < 4:
                continue
            res = subprocess.run(
                [bash_bin, "-n", str(REPO_ROOT / rel)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"bash -n failed for {rel}: {res.stderr}")

    def test_02_multi_ap_wifi_nm_and_wpa(self):
        # NetworkManager backend: WPA2 + WPA2 + Open Wi-Fi
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "etc/NetworkManager/system-connections").mkdir(parents=True)
            self._run_script(
                "setup/pi/configure-wifi.sh",
                {
                    "TESLAUSB_ROOT": str(root),
                    "WIFI_BACKEND": "nm",
                    "SSID": "HomeNet",
                    "WIFIPASS": "home-secret-pass",
                    "WIFI_PRIORITY": "100",
                    "WIFI_SSID_2": "BackupNet",
                    "WIFI_PASS_2": "backup-secret-pass",
                    "WIFI_PRIORITY_2": "80",
                    "WIFI_SSID_3": "GarageOpen",
                    "WIFI_PASS_3": "",
                    "WIFI_PRIORITY_3": "60",
                },
            )
            nm_dir = root / "etc/NetworkManager/system-connections"
            files = sorted(nm_dir.glob("teslausb-wifi-*.nmconnection"))
            self.assertEqual(len(files), 3)
            for f in files:
                self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)

            c1 = files[0].read_text()
            self.assertIn("ssid=HomeNet", c1)
            self.assertIn("autoconnect-priority=100", c1)
            self.assertIn("[wifi-security]", c1)
            self.assertIn("psk=home-secret-pass", c1)

            c3 = files[2].read_text()
            self.assertIn("ssid=GarageOpen", c3)
            self.assertIn("autoconnect-priority=60", c3)
            self.assertNotIn("[wifi-security]", c3)
            self.assertNotIn("psk=", c3)

        # wpa_supplicant fallback backend
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._run_script(
                "setup/pi/configure-wifi.sh",
                {
                    "TESLAUSB_ROOT": str(root),
                    "WIFI_BACKEND": "wpa",
                    "WIFI_COUNTRY": "TW",
                    "SSID": "HomeNet",
                    "WIFIPASS": "home-secret-pass",
                    "WIFI_PRIORITY": "100",
                    "WIFI_SSID_2": "GarageOpen",
                    "WIFI_PASS_2": "",
                    "WIFI_PRIORITY_2": "50",
                },
            )
            wpa = root / "etc/wpa_supplicant/wpa_supplicant.conf"
            self.assertEqual(stat.S_IMODE(wpa.stat().st_mode), 0o600)
            text = wpa.read_text()
            self.assertIn("country=TW", text)
            self.assertIn('ssid="HomeNet"', text)
            self.assertIn("key_mgmt=WPA-PSK", text)
            self.assertIn("priority=100", text)
            self.assertIn('ssid="GarageOpen"', text)
            self.assertIn("key_mgmt=NONE", text)
            self.assertIn("priority=50", text)

    def test_03_tailscale_ro_rootfs_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_ts = root / "var/lib/tailscale"
            old_ts.mkdir(parents=True)
            (old_ts / "tailscaled.state").write_text("dummy-state")

            self._run_script(
                "setup/pi/configure-tailscale.sh",
                {
                    "TESLAUSB_ROOT": str(root),
                    "TAILSCALE_ENABLED": "true",
                    "TAILSCALE_HOSTNAME": "teslausb-test",
                    "TAILSCALE_EXTRA_ARGS": "--ssh",
                },
            )
            # Must be a real directory (mountpoint for the bind mount), never a symlink:
            # systemd StateDirectory=tailscale fails with 238/STATE_DIRECTORY on a symlink.
            self.assertFalse(old_ts.is_symlink())
            self.assertTrue(old_ts.is_dir())
            fstab = (root / "etc/fstab").read_text()
            self.assertIn("/mutable/tailscale /var/lib/tailscale none bind", fstab)
            mutable_ts = root / "mutable/tailscale"
            self.assertEqual(stat.S_IMODE(mutable_ts.stat().st_mode), 0o700)
            self.assertEqual((mutable_ts / "tailscaled.state").read_text(), "dummy-state")

            dropin = root / "etc/systemd/system/tailscaled.service.d/10-teslausb-mutable.conf"
            self.assertTrue(dropin.is_file())
            self.assertIn("After=mutable.mount", dropin.read_text())
            self.assertIn("Requires=mutable.mount", dropin.read_text())
            self.assertIn("var-lib-tailscale.mount", dropin.read_text())

            # Idempotent re-run keeps a single fstab bind entry
            self._run_script(
                "setup/pi/configure-tailscale.sh",
                {"TESLAUSB_ROOT": str(root), "TAILSCALE_ENABLED": "true"},
            )
            self.assertEqual(
                (root / "etc/fstab").read_text().count("/mutable/tailscale /var/lib/tailscale"), 1
            )

        # Disabled mode is a clean no-op
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._run_script(
                "setup/pi/configure-tailscale.sh",
                {"TESLAUSB_ROOT": str(root), "TAILSCALE_ENABLED": "false", "TAILSCALE_AUTHKEY": ""},
            )
            self.assertFalse((root / "mutable/tailscale").exists())

    def test_03b_tailscale_legacy_symlink_is_converted_to_bind_mount(self):
        """Regression: the old symlink layout broke tailscaled (238/STATE_DIRECTORY)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mutable_ts = root / "mutable/tailscale"
            mutable_ts.mkdir(parents=True)
            (mutable_ts / "tailscaled.state").write_text("persisted-state")
            (root / "var/lib").mkdir(parents=True)
            old_ts = root / "var/lib/tailscale"
            old_ts.symlink_to("/mutable/tailscale")

            self._run_script(
                "setup/pi/configure-tailscale.sh",
                {"TESLAUSB_ROOT": str(root), "TAILSCALE_ENABLED": "true"},
            )
            self.assertFalse(old_ts.is_symlink())
            self.assertTrue(old_ts.is_dir())
            self.assertEqual((mutable_ts / "tailscaled.state").read_text(), "persisted-state")
            self.assertIn(
                "/mutable/tailscale /var/lib/tailscale none bind",
                (root / "etc/fstab").read_text(),
            )

        # make-root-fs-readonly.sh must not re-introduce the symlink
        ro = (REPO_ROOT / "setup/pi/make-root-fs-readonly.sh").read_text()
        self.assertNotIn("ln -s /mutable/tailscale /var/lib/tailscale", ro)
        self.assertIn("mount --bind /mutable/tailscale /var/lib/tailscale", ro)

    def test_04_clock_sync_monotonic_and_http_date_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "etc/cron.hourly").mkdir(parents=True)
            (root / "etc/network/if-up.d").mkdir(parents=True)
            self._run_script("setup/pi/configure-clock-sync.sh", {"TESLAUSB_ROOT": str(root)})

            # Verify symlink, timer, dispatcher, and generated script syntax
            etc_clock = root / "etc/fake-hwclock.data"
            self.assertTrue(etc_clock.is_symlink())
            self.assertEqual(os.readlink(etc_clock), "/mutable/fake-hwclock.data")
            timer_txt = (root / "etc/systemd/system/teslausb-clock-save.timer").read_text()
            self.assertIn("OnBootSec=3min", timer_txt)
            self.assertIn("OnUnitActiveSec=15min", timer_txt)
            disp = root / "etc/NetworkManager/dispatcher.d/90-teslausb-timesync"
            self.assertTrue(os.access(disp, os.X_OK))
            self.assertIn("dhcp4-change", disp.read_text())

            clock_save = root / "root/bin/clock-save.sh"
            timesync = root / "root/bin/timesync.sh"
            for s in (clock_save, timesync, disp):
                r = subprocess.run(["bash", "-n", str(s)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, f"bash -n failed for {s}: {r.stderr}")

            # Monotonic forward-only tests
            clock_file = root / "mutable/fake-hwclock.data"
            clock_file.write_text("2026-12-20 12:00:00\n")
            base_epoch = 1797768000  # 2026-12-20 12:00:00 UTC

            # Regression attempt (earlier than saved) -> must NOT overwrite
            subprocess.run(
                [str(clock_save)],
                env={**os.environ, "FAKE_HWCLOCK_FILE": str(clock_file), "CLOCK_SAVE_NOW_EPOCH": str(base_epoch - 3600)},
                check=True,
            )
            self.assertEqual(clock_file.read_text().strip(), "2026-12-20 12:00:00")

            # Pre-2024 epoch -> must NOT overwrite
            subprocess.run(
                [str(clock_save)],
                env={**os.environ, "FAKE_HWCLOCK_FILE": str(clock_file), "CLOCK_SAVE_NOW_EPOCH": "1600000000"},
                check=True,
            )
            self.assertEqual(clock_file.read_text().strip(), "2026-12-20 12:00:00")

            # Forward advance (+600s) -> MUST update
            subprocess.run(
                [str(clock_save)],
                env={**os.environ, "FAKE_HWCLOCK_FILE": str(clock_file), "CLOCK_SAVE_NOW_EPOCH": str(base_epoch + 600)},
                check=True,
            )
            self.assertEqual(clock_file.read_text().strip(), "2026-12-20 12:10:00")

            # HTTP HEAD Date: timesync tests against local mock HTTP server
            server = _ThreadingHTTPServer(("127.0.0.1", 0), _DateHeaderHandler)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                remote_ep = base_epoch + 3600  # 2026-12-20 13:00:00 UTC
                _DateHeaderHandler.date_epoch = remote_ep
                set_log = root / "set.log"
                ts_log = root / "tailscaled.log"
                base_env = {
                    **os.environ,
                    "TIMESYNC_URLS": f"http://127.0.0.1:{port}/generate_204",
                    "FAKE_HWCLOCK_FILE": str(clock_file),
                    "CLOCK_SAVE_BIN": str(clock_save),
                    "TIMESYNC_SET_CMD": f"echo >> {set_log}",
                    "TIMESYNC_RESTART_TAILSCALED_CMD": f"echo restarted >> {ts_log}",
                }

                # Case A: drift 10s (<=30s) -> no set, no restart
                subprocess.run([str(timesync)], env={**base_env, "TIMESYNC_LOCAL_EPOCH": str(remote_ep - 10)}, check=True)
                self.assertFalse(set_log.exists())
                self.assertFalse(ts_log.exists())

                # Case B: drift 45s (>30s, <=60s) -> sets clock & saves, no tailscaled restart
                subprocess.run([str(timesync)], env={**base_env, "TIMESYNC_LOCAL_EPOCH": str(remote_ep - 45)}, check=True)
                self.assertTrue(set_log.exists())
                self.assertIn(str(remote_ep), set_log.read_text())
                self.assertEqual(clock_file.read_text().strip(), "2026-12-20 13:00:00")
                self.assertFalse(ts_log.exists())

                # Case C: drift 120s (>60s) -> sets clock AND restarts tailscaled
                subprocess.run([str(timesync)], env={**base_env, "TIMESYNC_LOCAL_EPOCH": str(remote_ep - 120)}, check=True)
                self.assertTrue(ts_log.exists())
                self.assertIn("restarted", ts_log.read_text())
            finally:
                server.shutdown()
                server.server_close()

    def test_05_option_b_rsync_ssh_and_bwlimit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "teslausb").mkdir(parents=True)
            env_opt_b = {
                "TESLAUSB_ROOT": str(root),
                "ARCHIVE_SYSTEM": "rsync",
                "RSYNC_USER": "teslausb",
                "RSYNC_SERVER": "100.64.0.10",
                "RSYNC_PORT": "2223",
                "RSYNC_SSH_HOST_KEY": "[100.64.0.10]:2223 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleKey",
            }
            # Run twice to verify idempotency
            self._run_script("setup/pi/configure-rsync-ssh.sh", env_opt_b)
            self._run_script("setup/pi/configure-rsync-ssh.sh", env_opt_b)

            key = root / "mutable/ssh/id_ed25519"
            self.assertTrue(key.is_file())
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            self.assertTrue((root / "teslausb/teslausb_ssh_key.pub").is_file())

            cfg = (root / "root/.ssh/config").read_text()
            self.assertEqual(stat.S_IMODE((root / "root/.ssh/config").stat().st_mode), 0o600)
            self.assertEqual(cfg.count("# BEGIN TESLAUSB OPTION B RSYNC"), 1)
            self.assertIn("Port 2223", cfg)
            self.assertIn("UserKnownHostsFile /mutable/ssh/known_hosts", cfg)
            self.assertIn("StrictHostKeyChecking yes", cfg)

            kh = (root / "mutable/ssh/known_hosts").read_text()
            self.assertEqual(kh.count("AAAAC3NzaC1lZDI1NTE5AAAAIExampleKey"), 1)

        # Backward compatibility: no RSYNC_PORT, no RSYNC_SSH_HOST_KEY
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._run_script(
                "setup/pi/configure-rsync-ssh.sh",
                {
                    "TESLAUSB_ROOT": str(root),
                    "ARCHIVE_SYSTEM": "rsync",
                    "RSYNC_USER": "legacyuser",
                    "RSYNC_SERVER": "nas.local",
                },
            )
            cfg = (root / "root/.ssh/config").read_text()
            self.assertNotIn("Port ", cfg)
            self.assertIn("StrictHostKeyChecking accept-new", cfg)

        # Verify archive-clips.sh hook honors RSYNC_BWLIMIT from daemon.env
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args_log = root / "rsync_args.log"
            stub_rsync = root / "stub_rsync.sh"
            stub_rsync.write_text(f"#!/bin/bash\nprintf '%s\n' \"$@\" > {args_log}\nexit 0\n")
            stub_rsync.chmod(0o755)
            env_file = root / "daemon.env"
            env_file.write_text(f"STATE_DIR={root}/state\nRUN_DIR={root}/run\nSSH_PORT=2223\nRSYNC_BWLIMIT=800\n")
            flist = root / "files.txt"
            flist.write_text("SavedClips/2026-12-20_10-00-00/front.mp4\n")
            subprocess.run(
                [str(REPO_ROOT / "run/teslausb-daemon/hooks/archive-clips.sh"), str(root), str(flist)],
                env={
                    **os.environ,
                    "DAEMON_ENV_FILE": str(env_file),
                    "RSYNC_BIN": str(stub_rsync),
                    "RSYNC_USER": "teslausb",
                    "RSYNC_SERVER": "100.64.0.10",
                    "RSYNC_PATH": "/data/TeslaCam",
                    "ARCHIVE_RSYNC_CMD_LOG": str(root / "cmd.log"),
                    "ARCHIVE_RSYNC_LOG": str(root / "rsync.log"),
                    "ARCHIVE_ERROR_LOG": str(root / "err.log"),
                },
                check=True,
            )
            recorded = args_log.read_text()
            self.assertIn("--bwlimit=800", recorded)
            self.assertIn("ssh -p 2223", recorded)

    def test_06_daemon_installer_and_hook_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._run_script(
                "setup/pi/configure-teslausb-daemon.sh",
                {
                    "TESLAUSB_ROOT": str(root),
                    "SOURCE_DIR": str(REPO_ROOT),
                    "TESLAUSB_API_URL": "http://100.64.0.10:8897",
                    "TESLAUSB_API_TOKEN": "test-daemon-token-123",
                    "TESLAUSB_DEVICE_ID": "teslausb-pi",
                    "RSYNC_PORT": "2223",
                    "RSYNC_BWLIMIT": "800",
                },
            )

            # Verify daemon.py and service file paths match 100%
            daemon_py = root / "root/bin/teslausb-daemon/daemon.py"
            service = root / "etc/systemd/system/teslausb-daemon.service"
            env_file = root / "mutable/teslausb-daemon/daemon.env"
            self.assertTrue(daemon_py.is_file() and os.access(daemon_py, os.X_OK))
            self.assertTrue(service.is_file())
            self.assertEqual(stat.S_IMODE(service.stat().st_mode), 0o644)
            svc_txt = service.read_text()
            self.assertIn("ExecStart=/usr/bin/python3 /root/bin/teslausb-daemon/daemon.py", svc_txt)
            self.assertIn("EnvironmentFile=-/mutable/teslausb-daemon/daemon.env", svc_txt)

            # Verify daemon.env permissions & contents
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            env_txt = env_file.read_text()
            self.assertIn("SERVER_URL=http://100.64.0.10:8897", env_txt)
            self.assertIn("DAEMON_TOKEN=test-daemon-token-123", env_txt)
            self.assertIn("SSH_PORT=2223", env_txt)
            self.assertIn("RSYNC_BWLIMIT=800", env_txt)
            self.assertIn("TESLAUSB_DEVICE_ID=teslausb-pi", env_txt)

            # Verify all 6 archiveloop hooks are installed and executable in /root/bin/
            expected_hooks = [
                "connect-archive.sh",
                "archive-filter",
                "archive-clips.sh",
                "plan.sh",
                "disconnect-archive.sh",
                "push-message-hook.sh",
                "report-pending.sh",
            ]
            for h in expected_hooks:
                hp = root / "root/bin" / h
                self.assertTrue(hp.is_file() and os.access(hp, os.X_OK), f"Missing or non-executable hook: {h}")

        # Missing token when enabled must fail clearly
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run_script(
                "setup/pi/configure-teslausb-daemon.sh",
                {
                    "TESLAUSB_ROOT": tmp,
                    "SOURCE_DIR": str(REPO_ROOT),
                    "TESLAUSB_API_URL": "http://100.64.0.10:8897",
                    "TESLAUSB_API_TOKEN": "",
                    "TESLAUSB_DAEMON_TOKEN": "",
                },
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("TESLAUSB_API_TOKEN", res.stdout + res.stderr)


    def _gen_test_key(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "teslausb-test", "-f", str(path)],
            check=True,
        )
        path.with_name(path.name + ".pub").unlink()

    def test_07_bootfs_private_key_auto_import_and_cleanup(self):
        base_env = {
            "ARCHIVE_SYSTEM": "rsync",
            "RSYNC_USER": "teslausb",
            "RSYNC_SERVER": "100.64.0.10",
            "RSYNC_PORT": "2223",
        }

        # Case A: key dropped on bootfs (/boot/firmware), RSYNC_SSH_PRIVATE_KEY unset
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "teslausb").mkdir(parents=True)
            boot_key = root / "boot/firmware/teslausb_ssh_key"
            self._gen_test_key(boot_key)
            expected_pub = subprocess.check_output(["ssh-keygen", "-y", "-P", "", "-f", str(boot_key)], text=True).split()[:2]

            self._run_script(
                "setup/pi/configure-rsync-ssh.sh",
                {**base_env, "TESLAUSB_ROOT": str(root), "RSYNC_SSH_PRIVATE_KEY": ""},
            )
            key = root / "mutable/ssh/id_ed25519"
            self.assertTrue(key.is_file())
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            pub = root / "mutable/ssh/id_ed25519.pub"
            self.assertTrue(pub.is_file())
            self.assertEqual(stat.S_IMODE(pub.stat().st_mode), 0o644)
            self.assertEqual(pub.read_text().split()[:2], expected_pub)
            exported = root / "teslausb/teslausb_ssh_key.pub"
            self.assertTrue(exported.is_file())
            self.assertEqual(exported.read_text().split()[:2], expected_pub)
            self.assertFalse(boot_key.exists(), "private key must be removed from FAT32 bootfs")
            # Idempotent rerun keeps the imported key
            self._run_script(
                "setup/pi/configure-rsync-ssh.sh",
                {**base_env, "TESLAUSB_ROOT": str(root), "RSYNC_SSH_PRIVATE_KEY": ""},
            )
            self.assertEqual(pub.read_text().split()[:2], expected_pub)

        # Case B: explicit absolute RSYNC_SSH_PRIVATE_KEY=/boot/teslausb_ssh_key with ROOT prefix
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "teslausb").mkdir(parents=True)
            boot_key = root / "boot/teslausb_ssh_key"
            self._gen_test_key(boot_key)
            expected_pub = subprocess.check_output(["ssh-keygen", "-y", "-P", "", "-f", str(boot_key)], text=True).split()[:2]
            self._run_script(
                "setup/pi/configure-rsync-ssh.sh",
                {**base_env, "TESLAUSB_ROOT": str(root), "RSYNC_SSH_PRIVATE_KEY": "/boot/teslausb_ssh_key"},
            )
            self.assertEqual((root / "mutable/ssh/id_ed25519.pub").read_text().split()[:2], expected_pub)
            self.assertFalse(boot_key.exists())

        # Case C: auto-detect on /teslausb (bootfs mount), and a key outside boot locations is kept
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "teslausb").mkdir(parents=True)
            boot_key = root / "teslausb/teslausb_ssh_key"
            self._gen_test_key(boot_key)
            self._run_script(
                "setup/pi/configure-rsync-ssh.sh",
                {**base_env, "TESLAUSB_ROOT": str(root), "RSYNC_SSH_PRIVATE_KEY": ""},
            )
            self.assertTrue((root / "mutable/ssh/id_ed25519").is_file())
            self.assertFalse(boot_key.exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "keys/custom_key"
            self._gen_test_key(outside)
            self._run_script(
                "setup/pi/configure-rsync-ssh.sh",
                {**base_env, "TESLAUSB_ROOT": str(root), "RSYNC_SSH_PRIVATE_KEY": str(outside)},
            )
            self.assertEqual(stat.S_IMODE((root / "mutable/ssh/id_ed25519").stat().st_mode), 0o600)
            self.assertTrue(outside.exists(), "keys outside FAT32 boot locations must not be deleted")

if __name__ == "__main__":
    unittest.main()
