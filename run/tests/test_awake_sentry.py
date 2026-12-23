#!/usr/bin/env python3
"""awake_start / awake_stop transfer-sentry settings tests (mock tesla-control, no BLE).

Runs the real scripts with bash; uses a bash >= 4 when available (the scripts use VAR^^),
otherwise runs them inside a Debian container via docker.
"""
import os
import shutil
import subprocess
import tempfile
import unittest

RUN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AWAKE_START = os.path.join(RUN_DIR, "awake_start")
AWAKE_STOP = os.path.join(RUN_DIR, "awake_stop")


def _bash():
    for cand in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", shutil.which("bash") or "bash"):
        if cand and os.path.exists(cand):
            out = subprocess.run([cand, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True).stdout.strip()
            if out.isdigit() and int(out) >= 4:
                return cand
    return None


BASH = _bash()
DOCKER_IMAGE = os.environ.get("AWAKE_TEST_DOCKER_IMAGE", "debian:bookworm")

CHARGE_JSON = '''{
  "chargeState": {
    "chargingState": {
      "Disconnected": {}
    },
    "batteryLevel": %d,
    "usableBatteryLevel": %d
  }
}
'''

MOCK = '''#!/bin/bash
echo "$@" >> "$MOCK_LOG"
case " $* " in
  *" state charge "*)
    if [ "${MOCK_CHARGE_FAIL:-0}" = "1" ]; then echo "error: vehicle not connected" >&2; exit 1; fi
    if [ -n "${MOCK_CHARGE_RAW:-}" ]; then printf '%s\n' "$MOCK_CHARGE_RAW"; exit 0; fi
    printf '%s\n' "$MOCK_CHARGE_JSON"; exit 0 ;;
  *" sentry-mode on "*) echo on >> "$MOCK_SENTRY_LOG"; exit 0 ;;
  *" sentry-mode off "*) echo off >> "$MOCK_SENTRY_LOG"; exit 0 ;;
esac
exit 0
'''


@unittest.skipIf(BASH is None and shutil.which("docker") is None, "needs bash >= 4 or docker")
class AwakeSentryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="awake-sentry-")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        mock = os.path.join(self.bin, "tesla-control")
        with open(mock, "w") as f:
            f.write(MOCK)
        os.chmod(mock, 0o755)
        self.conf = os.path.join(self.tmp, "teslausb-sentry.conf")
        self.battery = os.path.join(self.tmp, "teslausb-battery.state")
        self.flag = os.path.join(self.tmp, "flag")
        self.log = os.path.join(self.tmp, "archiveloop.log")
        self.calls = os.path.join(self.tmp, "calls.log")
        self.sentry = os.path.join(self.tmp, "sentry.log")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_conf(self, on, pct):
        with open(self.conf, "w") as f:
            f.write("# test\nSENTRY_ON_TRANSFER=%s\nSENTRY_MIN_BATTERY_PCT=%s\n" % (on, pct))

    def run_script(self, script, battery=50, charge_fail=False, sentry_case="2", raw=None):
        env = dict(
            PATH=self.bin + ":/usr/local/bin:/usr/bin:/bin",
            TESLA_BLE_VIN="testvin",
            SENTRY_CASE=sentry_case,
            TESLA_CONTROL_BIN=os.path.join(self.bin, "tesla-control"),
            TESLA_BLE_KEY_FILE=os.path.join(self.tmp, "key.pem"),
            TESLAUSB_SENTRY_CONF=self.conf,
            TESLAUSB_BATTERY_STATE=self.battery,
            TESLAUSB_SENTRY_FLAG=self.flag,
            MOCK_LOG=self.calls,
            MOCK_SENTRY_LOG=self.sentry,
            MOCK_CHARGE_JSON=CHARGE_JSON % (battery, battery),
            MOCK_CHARGE_FAIL="1" if charge_fail else "0",
            LOG_FILE=self.log,
        )
        if raw is not None:
            env["MOCK_CHARGE_RAW"] = raw
        prelude = 'log(){ echo "$(date): $*" >> "$LOG_FILE"; }; export -f log; '
        if BASH:
            cmd = [BASH, "-c", prelude + 'exec bash "$0"', script]
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
        else:
            denv = []
            for k, v in env.items():
                denv += ["-e", "%s=%s" % (k, v)]
            cmd = ["docker", "run", "--rm", "-v", "%s:%s" % (self.tmp, self.tmp),
                   "-v", "%s:%s:ro" % (RUN_DIR, RUN_DIR)] + denv + [DOCKER_IMAGE, "bash", "-c", prelude + 'exec bash "$0"', script]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def sentry_calls(self):
        if not os.path.exists(self.sentry):
            return []
        return open(self.sentry).read().split()

    def call_log(self):
        if not os.path.exists(self.calls):
            return ""
        return open(self.calls).read()

    def logtext(self):
        return open(self.log).read() if os.path.exists(self.log) else ""

    def test_disabled_toggle_skips_sentry(self):
        self.write_conf(0, 20)
        self.run_script(AWAKE_START)
        self.assertEqual(self.sentry_calls(), [])
        self.assertNotIn("state charge", self.call_log())
        self.assertFalse(os.path.exists(self.flag))
        self.assertIn("disabled by Dashboard setting", self.logtext())
        self.run_script(AWAKE_STOP)
        self.assertEqual(self.sentry_calls(), [])
        self.assertIn("leaving Sentry Mode unchanged", self.logtext())

    def test_battery_above_threshold_enables_and_stop_disables(self):
        self.write_conf(1, 20)
        self.run_script(AWAKE_START, battery=55)
        self.assertEqual(self.sentry_calls(), ["on"])
        self.assertTrue(os.path.exists(self.flag))
        self.assertIn("LAST_BATTERY_PCT=55", open(self.battery).read())
        self.assertIn("LAST_SENTRY_DECISION=enabled", open(self.battery).read())
        self.run_script(AWAKE_STOP)
        self.assertEqual(self.sentry_calls(), ["on", "off"])
        self.assertFalse(os.path.exists(self.flag))

    def test_battery_equal_threshold_enables(self):
        self.write_conf(1, 20)
        self.run_script(AWAKE_START, battery=20)
        self.assertEqual(self.sentry_calls(), ["on"])

    def test_battery_below_threshold_skips(self):
        self.write_conf(1, 20)
        self.run_script(AWAKE_START, battery=15)
        self.assertEqual(self.sentry_calls(), [])
        self.assertFalse(os.path.exists(self.flag))
        self.assertIn("Battery 15% < 20%, skipping Sentry Mode", self.logtext())
        self.assertIn("LAST_SENTRY_DECISION=skipped_low_battery", open(self.battery).read())
        self.run_script(AWAKE_STOP)
        self.assertEqual(self.sentry_calls(), [])

    def test_threshold_zero_skips_battery_check(self):
        self.write_conf(1, 0)
        self.run_script(AWAKE_START, battery=3)
        self.assertNotIn("state charge", self.call_log())
        self.assertEqual(self.sentry_calls(), ["on"])

    def test_battery_unreadable_with_floor_skips(self):
        self.write_conf(1, 20)
        self.run_script(AWAKE_START, charge_fail=True)
        self.assertEqual(self.sentry_calls(), [])
        self.assertIn("Battery level unavailable", self.logtext())

    def test_snake_case_battery_field(self):
        self.write_conf(1, 20)
        self.run_script(AWAKE_START, raw='{"charge_state": {"battery_level": 12}}')
        self.assertEqual(self.sentry_calls(), [])
        self.assertIn("Battery 12% < 20%", self.logtext())

    def test_no_conf_legacy_case2_enables_and_stop_disables(self):
        self.run_script(AWAKE_START)
        self.assertEqual(self.sentry_calls(), ["on"])
        self.assertNotIn("state charge", self.call_log())
        self.run_script(AWAKE_STOP)
        self.assertEqual(self.sentry_calls(), ["on", "off"])

    def test_no_conf_legacy_case1_stop_still_disables(self):
        self.run_script(AWAKE_START, sentry_case="1")
        self.assertEqual(self.sentry_calls(), [])
        self.run_script(AWAKE_STOP, sentry_case="1")
        self.assertEqual(self.sentry_calls(), ["off"])

    def test_invalid_conf_falls_back_to_sentry_case(self):
        with open(self.conf, "w") as f:
            f.write("SENTRY_ON_TRANSFER=maybe\n")
        self.run_script(AWAKE_START)
        self.assertEqual(self.sentry_calls(), ["on"])
        self.assertIn("invalid; using SENTRY_CASE", self.logtext())

    def test_conf_content_is_not_executed(self):
        marker = os.path.join(self.tmp, "pwned")
        with open(self.conf, "w") as f:
            f.write("SENTRY_ON_TRANSFER=0\nEVIL=$(touch %s)\n" % marker)
        self.run_script(AWAKE_START)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(self.sentry_calls(), [])


if __name__ == "__main__":
    unittest.main()
