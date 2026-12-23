import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIGURE = REPO_ROOT / "setup/pi/configure.sh"


def _extract(src, start_pat):
    """Return the top-level block starting at the line matching start_pat up to its closing line."""
    lines = src.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if re.match(start_pat, line):
            for j in range(i + 1, len(lines)):
                if lines[j].rstrip("\n") == "}":
                    return "".join(lines[i:j + 1])
    raise AssertionError(f"block {start_pat!r} not found in configure.sh")


def _harness():
    src = CONFIGURE.read_text()
    root_line = next(l for l in src.splitlines(keepends=True) if l.startswith('ROOT="${TESLAUSB_ROOT:-}"'))
    return (
        "#!/bin/bash -eu\n"
        + _extract(src, r"^function log_progress \(\)")
        + _extract(src, r"^function check_variable \(\)")
        + root_line
        + _extract(src, r"^function import_preplaced_ble_key \(\)")
        + _extract(src, r"^function check_and_configure_tesla_ble \(\)")
        + 'install_tesla_ble_packages () { :; }\n'
        + 'check_and_configure_tesla_ble "$1"\n'
    ).replace("${TESLA_BLE_VIN^^}", "$TESLA_BLE_VIN")  # macOS /bin/bash 3.2 lacks ^^; only used in later pairing checks


class TestBleBootfsImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fakebin = self.root / "fakebin"
        self.fakebin.mkdir()
        # Debian package tools are not on macOS; pretend bluez is installed.
        self._stub("dpkg-query", 'echo installed\n')
        self._stub("apt-cache", ":\n")
        self._stub("apt-get", 'echo "apt-get should not run" >&2; exit 1\n')
        # Fake Tesla binaries: keygen records that it ran and writes fresh keys.
        self._stub(
            "tesla-keygen",
            'echo ran >> "$(dirname "$0")/tesla-keygen.calls"\n'
            'while [ $# -gt 0 ]; do case "$1" in -key-file) kf="$2"; shift;; -output) of="$2"; shift;; esac; shift; done\n'
            'echo GENERATED-PRIVATE > "$kf"; echo GENERATED-PUBLIC > "$of"\n',
            self.bin,
        )
        self._stub("tesla-control", "exit 1\n", self.bin)
        self.harness = self.root / "harness.sh"
        self.harness.write_text(_harness())

    def tearDown(self):
        self.tmp.cleanup()

    def _stub(self, name, body, where=None):
        p = (where or self.fakebin) / name
        p.write_text("#!/bin/bash\n" + body)
        p.chmod(0o755)

    def _gen_ble_key(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        priv = directory / "ble_key_private.pem"
        pub = directory / "ble_key_public.pem"
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv)], check=True)
        subprocess.run(["openssl", "ec", "-in", str(priv), "-pubout", "-out", str(pub)], check=True, capture_output=True)
        return priv, pub

    def _run(self, extra_env=None):
        env = os.environ.copy()
        env.update({
            "PATH": f"{self.fakebin}:{env['PATH']}",
            "TESLAUSB_ROOT": str(self.root),
            "TESLA_BLE_VIN": "5YJ3E1EA4JF000001",
            "SENTRY_CASE": "2",
        })
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(["bash", str(self.harness), str(self.bin)], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res.stdout + res.stderr

    @property
    def ble(self):
        return self.root / "root/.ble"

    def _assert_not_regenerated(self):
        self.assertFalse((self.bin / "tesla-keygen.calls").exists(), "tesla-keygen must not overwrite an imported key")

    def test_import_private_and_public_from_bootfs(self):
        for boot in ("boot/firmware", "boot", "teslausb"):
            with self.subTest(boot=boot):
                self.tearDown(); self.setUp()
                priv, pub = self._gen_ble_key(self.root / boot)
                priv_data, pub_data = priv.read_bytes(), pub.read_bytes()
                out = self._run()
                self.assertIn("Imported pre-placed BLE key from bootfs", out)
                self.assertEqual((self.ble / "key_private.pem").read_bytes(), priv_data)
                self.assertEqual((self.ble / "key_public.pem").read_bytes(), pub_data)
                self.assertEqual(stat.S_IMODE((self.ble / "key_private.pem").stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((self.ble / "key_public.pem").stat().st_mode), 0o644)
                self.assertFalse(priv.exists(), "private key must be removed from FAT32 bootfs")
                self.assertFalse(pub.exists(), "public key copy must be removed from FAT32 bootfs")
                self._assert_not_regenerated()

    def test_import_private_only_derives_public(self):
        priv, pub = self._gen_ble_key(self.root / "boot/firmware")
        priv_data, pub_data = priv.read_bytes(), pub.read_bytes()
        pub.unlink()
        out = self._run()
        self.assertIn("Imported pre-placed BLE key from bootfs", out)
        self.assertEqual((self.ble / "key_private.pem").read_bytes(), priv_data)
        self.assertEqual((self.ble / "key_public.pem").read_bytes(), pub_data)
        self.assertEqual(stat.S_IMODE((self.ble / "key_private.pem").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.ble / "key_public.pem").stat().st_mode), 0o644)
        self.assertFalse(priv.exists())
        self._assert_not_regenerated()

    def test_no_preplaced_key_generates_new_keys(self):
        (self.root / "boot/firmware").mkdir(parents=True)
        out = self._run()
        self.assertNotIn("Imported pre-placed BLE key", out)
        self.assertIn("Generated keys for Tesla BLE interface.", out)
        self.assertTrue((self.bin / "tesla-keygen.calls").exists())
        self.assertEqual((self.ble / "key_private.pem").read_text(), "GENERATED-PRIVATE\n")
        self.assertEqual(stat.S_IMODE((self.ble / "key_private.pem").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.ble / "key_public.pem").stat().st_mode), 0o644)

    def test_existing_ble_key_is_not_overwritten(self):
        self.ble.mkdir(parents=True)
        (self.ble / "key_private.pem").write_text("EXISTING-PRIVATE\n")
        (self.ble / "key_public.pem").write_text("EXISTING-PUBLIC\n")
        priv, pub = self._gen_ble_key(self.root / "boot/firmware")
        self._run()
        self.assertEqual((self.ble / "key_private.pem").read_text(), "EXISTING-PRIVATE\n")
        self.assertTrue(priv.exists())
        self._assert_not_regenerated()

    def test_ble_disabled_without_vin_leaves_bootfs_alone(self):
        priv, pub = self._gen_ble_key(self.root / "boot/firmware")
        self._run({"TESLA_BLE_VIN": ""})
        self.assertTrue(priv.exists())
        self.assertFalse(self.ble.exists())


if __name__ == "__main__":
    unittest.main()
