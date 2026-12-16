"""Exercise the disposable-host gate without marking or mutating this host."""

import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


GUARD = Path(__file__).resolve().parents[1] / "tests/integration/guard.sh"
VM_ID = "1" * 32
ORIGIN_ID = "2" * 32
OTHER_ID = "3" * 32


class TestIntegrationGuard(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ls-guard-")
        self.addCleanup(temporary.cleanup)
        self.work = temporary.name
        root = Path(self.work)
        self.machine_id = root / "machine-id"
        self.marker = root / "disposable-host"
        self.machine_id.write_text(VM_ID + "\n")
        self.marker.write_text("leanstack-disposable-v1:" + VM_ID + "\n")
        # Redirect only a temporary copy. The real guard has no path override.
        source = GUARD.read_text()
        for original, temporary in [
            ("/etc/machine-id", self.machine_id),
            ("/etc/leanstack-integration-host", self.marker),
        ]:
            self.assertEqual(source.count(original), 1)
            source = source.replace(original, str(temporary))
        self.guard = root / "guard.sh"
        self.guard.write_text(source)
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        self.detector = self.bin_dir / "systemd-detect-virt"
        self.detector.write_text(
            '#!/bin/bash\n'
            'case "$1" in\n'
            '  --container) exit "${FAKE_CONTAINER:-1}" ;;\n'
            '  --vm) exit "${FAKE_VM:-0}" ;;\n'
            '  *) exit 1 ;;\n'
            'esac\n'
        )
        self.detector.chmod(0o700)
        self.env = os.environ.copy()
        self.env.update(PATH=str(self.bin_dir), FAKE_CONTAINER="1", FAKE_VM="0")

    def run_guard(self, expected=VM_ID, origin=ORIGIN_ID):
        return subprocess.run(
            ["/bin/bash", "-c",
             'set -euo pipefail; source "$1"; '
             'leanstack_require_disposable_host "$2" "$3"; '
             'printf "guarded-payload-ran\\n"',
             "test-guard", str(self.guard), expected, origin],
            env=self.env, cwd=self.work, capture_output=True, text=True, timeout=5,
        )

    def assert_rejected(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("guarded-payload-ran", result.stdout)
        self.assertIn("REFUSED:", result.stderr)
        self.assertNotIn(VM_ID, result.stdout + result.stderr)
        self.assertNotIn(ORIGIN_ID, result.stdout + result.stderr)

    def test_accepts_marked_vm_and_direct_invocation(self):
        result = self.run_guard()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "guarded-payload-ran\n")
        direct = subprocess.run(
            ["/bin/bash", str(self.guard), VM_ID, ORIGIN_ID], env=self.env,
            cwd=self.work, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(direct.returncode, 0, direct.stderr)

    def test_rejects_missing_invalid_or_symlinked_marker(self):
        self.marker.unlink()
        self.assert_rejected(self.run_guard())
        for value in ["", "unmarked\n", "leanstack-disposable-v1:" + OTHER_ID,
                      "leanstack-disposable-v1:" + VM_ID + "\nextra\n"]:
            with self.subTest(marker=value):
                self.marker.write_text(value)
                self.assert_rejected(self.run_guard())
        target = Path(self.work) / "marker-target"
        target.write_text("leanstack-disposable-v1:" + VM_ID + "\n")
        self.marker.unlink()
        self.marker.symlink_to(target)
        self.assert_rejected(self.run_guard())

    def test_rejects_wrong_or_missing_machine_id(self):
        self.assert_rejected(self.run_guard(expected=OTHER_ID))
        self.machine_id.unlink()
        self.assert_rejected(self.run_guard())

    def test_rejects_development_host_identity(self):
        self.assert_rejected(self.run_guard(origin=VM_ID))

    def test_density_drivers_reject_the_development_host(self):
        evidence = Path(self.work) / "pressure"
        env = dict(os.environ, LEANSTACK_EXPECTED_MACHINE_ID=VM_ID, LEANSTACK_ORIGIN_MACHINE_ID=VM_ID)
        for command in ([sys.executable, GUARD.with_name("cache_density.py")],
                        [sys.executable, GUARD.with_name("shop_density.py")],
                        ["bash", GUARD.with_name("host_pressure.sh"), evidence]):
            self.assert_rejected(subprocess.run(command, env=env, capture_output=True, text=True, timeout=5))
            self.assertFalse(evidence.exists())

    def test_mariadb_patch_refuses_before_allocating_evidence(self):
        evidence = Path(self.work) / "evidence"
        result = subprocess.run(
            ["bash", str(GUARD.with_name("mariadb_patch.sh")), "unused.deb", str(evidence)],
            env=dict(os.environ, LEANSTACK_EXPECTED_MACHINE_ID=VM_ID, LEANSTACK_ORIGIN_MACHINE_ID=VM_ID),
            cwd=self.work, capture_output=True, text=True, timeout=5,
        )
        self.assert_rejected(result)
        self.assertFalse(evidence.exists())

    def test_cron_density_refuses_before_starting_a_worker(self):
        result = subprocess.run(
            [sys.executable, str(GUARD.with_name("cron_density.py"))],
            env=dict(os.environ, LEANSTACK_EXPECTED_MACHINE_ID=VM_ID, LEANSTACK_ORIGIN_MACHINE_ID=VM_ID),
            cwd=self.work, capture_output=True, text=True, timeout=5,
        )
        self.assert_rejected(result)

    def test_density_timer_caps_dispatch_before_controller_polls(self):
        timer_batches = runpy.run_path(str(GUARD.with_name("cron_density.py")))["timer_batches"]
        root = Path(self.work)
        queue = root / "queue"
        queue.write_text("#!/bin/sh\necho '{}'\nexit 1\n")
        queue.chmod(0o700)
        run = subprocess.run

        def service(args, **kwargs):
            if args[0] == "systemd-run":
                command = args[args.index("/bin/bash"):]
                for _ in range(5):
                    run(command, timeout=5)
            if args[:2] == ["systemctl", "stop"] and args[-1].endswith(".service"):
                return subprocess.CompletedProcess(args, 5)
            if args[:2] == ["systemctl", "show"]:
                return subprocess.CompletedProcess(args, 0, stdout="not-found\n")
            return subprocess.CompletedProcess(args, 0)

        with patch.object(subprocess, "run", side_effect=service):
            records = timer_batches(queue, root)
        self.assertEqual([(status, report) for status, report, _ in records], [(1, {})] * 4)

    def test_rejects_missing_or_invalid_expected_identity(self):
        for arguments in [[], [VM_ID], [VM_ID, ORIGIN_ID, OTHER_ID]]:
            with self.subTest(argument_count=len(arguments)):
                result = subprocess.run(
                    ["/bin/bash", str(self.guard), *arguments], env=self.env,
                    cwd=self.work, capture_output=True, text=True, timeout=5,
                )
                self.assert_rejected(result)
        for value in ["", "not-an-id", "0" * 32, VM_ID + "\nextra"]:
            with self.subTest(expected=value):
                self.assert_rejected(self.run_guard(expected=value))
            with self.subTest(origin=value):
                self.assert_rejected(self.run_guard(origin=value))

    def test_rejects_non_vm_container_and_missing_detector(self):
        self.env["FAKE_VM"] = "1"
        self.assert_rejected(self.run_guard())
        self.env.update(FAKE_VM="0", FAKE_CONTAINER="0")
        self.assert_rejected(self.run_guard())
        self.env["FAKE_CONTAINER"] = "2"
        self.assert_rejected(self.run_guard())
        self.detector.unlink()
        self.assert_rejected(self.run_guard())


if __name__ == "__main__":
    unittest.main()
