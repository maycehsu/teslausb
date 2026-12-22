import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
RC_LOCAL = REPO_ROOT / "pi-gen-sources/00-teslausb-tweaks/files/rc.local"


def _make_mock_bin(tmp: Path, visible_ssids: list[str], succeed_on: set[str]) -> tuple[Path, Path]:
    bin_dir = tmp / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    calls_log = tmp / "nmcli_calls.log"

    nmcli = bin_dir / "nmcli"
    visible_body = "\n".join(visible_ssids)
    succeed_list = " ".join(f'"{s}"' for s in succeed_on)
    nmcli.write_text(
        "#!/bin/bash\n"
        + f'printf "%s\\n" "$*" >> "{calls_log}"\n'
        + 'if [ "$1" = "radio" ] && [ "$2" = "wifi" ] && [ "$3" = "on" ]; then exit 0; fi\n'
        + 'if [ "$1" = "device" ] && [ "$2" = "wifi" ] && [ "$3" = "rescan" ]; then exit 0; fi\n'
        + 'if [ "$1" = "-t" ] && [ "$2" = "-f" ] && [ "$3" = "SSID" ]; then\n'
        + "cat <<'SCAN_EOF'\n"
        + visible_body + "\n"
        + "SCAN_EOF\n"
        + "exit 0\nfi\n"
        + 'if [ "$1" = "device" ] && [ "$2" = "wifi" ] && [ "$3" = "connect" ]; then\n'
        + '  target="$4"\n'
        + f"  for ok in {succeed_list}; do\n"
        + '    if [ "$target" = "$ok" ]; then exit 0; fi\n'
        + "  done\n"
        + "  exit 1\nfi\nexit 0\n"
    )
    nmcli.chmod(nmcli.stat().st_mode | stat.S_IEXEC)

    rfkill = bin_dir / "rfkill"
    rfkill.write_text("#!/bin/bash\nexit 0\n")
    rfkill.chmod(rfkill.stat().st_mode | stat.S_IEXEC)
    return bin_dir, calls_log


class TestRcLocalMultiWifi(unittest.TestCase):
    def _run_rc_func(self, bash_snippet: str, env_extra: dict[str, str], bin_dir: Path | None = None):
        env = os.environ.copy()
        if bin_dir is not None:
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["TESLAUSB_RC_LOCAL_FUNCTIONS_ONLY"] = "1"
        env["WIFI_SCAN_SLEEP"] = "0"
        env["WIFI_RETRY_SLEEP"] = "0"
        env["WIFI_CONNECT_TIMEOUT"] = "2"
        env.update(env_extra)
        script = f'source "{RC_LOCAL}"\n{bash_snippet}\n'
        return subprocess.run(["bash", "-ec", script], env=env, capture_output=True, text=True)

    def test_bash_syntax(self):
        r = subprocess.run(["bash", "-n", str(RC_LOCAL)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_primary_unavailable_connects_to_visible_secondary(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            setup_log = tmp / "setup.log"
            bin_dir, calls_log = _make_mock_bin(
                tmp,
                visible_ssids=["NeighborNet", "Eason_iPhone"],
                succeed_on={"Eason_iPhone"},
            )
            r = self._run_rc_func(
                "collect_wifi_candidates; nm_connect_wifi",
                {
                    "SETUP_LOGFILE": str(setup_log),
                    "SSID": "Green_B2",
                    "WIFIPASS": "",
                    "WIFI_SSID_1": "wifi-2-12_EXT",
                    "WIFI_PASS_1": "secret_home_pw_1",
                    "WIFI_SSID_2": "Eason_iPhone",
                    "WIFI_PASS_2": "secret_iphone_pw_2",
                },
                bin_dir=bin_dir,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            calls = calls_log.read_text().splitlines()
            connect_calls = [c for c in calls if c.startswith("device wifi connect ")]
            self.assertEqual(len(connect_calls), 1, f"Should connect immediately to visible SSID: {connect_calls}")
            self.assertEqual(connect_calls[0], "device wifi connect Eason_iPhone password secret_iphone_pw_2")
            self.assertNotIn("hidden yes", connect_calls[0])

            log_text = setup_log.read_text()
            self.assertIn("Trying visible wifi SSID: Eason_iPhone", log_text)
            self.assertIn("Connected to wifi SSID: Eason_iPhone", log_text)
            self.assertNotIn("secret_home_pw_1", log_text)
            self.assertNotIn("secret_iphone_pw_2", log_text)

    def test_open_wifi_primary_visible_connects_without_password(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            setup_log = tmp / "setup.log"
            bin_dir, calls_log = _make_mock_bin(
                tmp,
                visible_ssids=["Green_B2", "Eason_iPhone"],
                succeed_on={"Green_B2"},
            )
            r = self._run_rc_func(
                "collect_wifi_candidates; nm_connect_wifi",
                {
                    "SETUP_LOGFILE": str(setup_log),
                    "SSID": "Green_B2",
                    "WIFIPASS": "",
                    "WIFI_SSID_1": "Eason_iPhone",
                    "WIFI_PASS_1": "secret_pw",
                },
                bin_dir=bin_dir,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            connect_calls = [c for c in calls_log.read_text().splitlines() if c.startswith("device wifi connect ")]
            self.assertEqual(connect_calls, ["device wifi connect Green_B2"])
            self.assertNotIn("password", connect_calls[0])
            self.assertNotIn("hidden", connect_calls[0])

    def test_hidden_ssid_fallback_uses_hidden_yes(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            setup_log = tmp / "setup.log"
            bin_dir, calls_log = _make_mock_bin(
                tmp,
                visible_ssids=["SomeOtherAP"],
                succeed_on={"HiddenCorp"},
            )
            r = self._run_rc_func(
                "collect_wifi_candidates; nm_connect_wifi",
                {
                    "SETUP_LOGFILE": str(setup_log),
                    "SSID": "Green_B2",
                    "WIFIPASS": "",
                    "WIFI_SSID_1": "HiddenCorp",
                    "WIFI_PASS_1": "top_secret_hidden_pw",
                },
                bin_dir=bin_dir,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            connect_calls = [c for c in calls_log.read_text().splitlines() if c.startswith("device wifi connect ")]
            self.assertEqual(
                connect_calls,
                [
                    "device wifi connect Green_B2 hidden yes",
                    "device wifi connect HiddenCorp password top_secret_hidden_pw hidden yes",
                ],
            )
            log_text = setup_log.read_text()
            self.assertIn("Trying fallback wifi SSID (hidden/unscanned): HiddenCorp", log_text)
            self.assertNotIn("top_secret_hidden_pw", log_text)

    def test_placeholder_ssids_skipped_and_wpa_supplicant_multi_ap(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wpa_conf = tmp / "wpa_supplicant.conf"
            r = self._run_rc_func(
                f'collect_wifi_candidates; write_wpa_supplicant_conf "{wpa_conf}"',
                {
                    "SETUP_LOGFILE": str(tmp / "setup.log"),
                    "WIFI_COUNTRY": "TW",
                    "SSID": "Green_B2",
                    "WIFIPASS": "",
                    "WIFI_PRIORITY": "100",
                    "WIFI_SSID_1": "your_ssid",
                    "WIFI_PASS_1": "ignored",
                    "WIFI_SSID_2": "wifi-2-12_EXT",
                    "WIFI_PASS_2": "home_pass",
                    "WIFI_PRIORITY_2": "80",
                    "WIFI_SSID_3": "<PLACEHOLDER>",
                    "WIFI_SSID_4": "Eason_iPhone",
                    "WIFI_PASS_4": "iphone_pass",
                    "WIFI_PRIORITY_4": "60",
                },
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            text = wpa_conf.read_text()
            self.assertIn("country=TW", text)
            self.assertIn('ssid="Green_B2"', text)
            self.assertIn("key_mgmt=NONE", text)
            self.assertIn('ssid="wifi-2-12_EXT"', text)
            self.assertIn('psk="home_pass"', text)
            self.assertIn('ssid="Eason_iPhone"', text)
            self.assertIn('psk="iphone_pass"', text)
            self.assertNotIn("your_ssid", text)
            self.assertNotIn("<PLACEHOLDER>", text)


if __name__ == "__main__":
    unittest.main()
