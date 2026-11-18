"""Host-independent checks for P8.1 acceptance evidence and its guard."""

from copy import deepcopy
import gzip
import hashlib
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INTEGRATION = Path(__file__).resolve().parent / "integration"
SPEC = importlib.util.spec_from_file_location("phase8_lifecycle", INTEGRATION / "phase8_lifecycle.py")
phase8 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(phase8)


def fixture_observations():
    """Build distinct private tenant observations with known sentinel values."""
    observations = {}
    for domain, label in zip(phase8.DOMAINS, "ab"):
        token = f"fixture-{label}-v1"
        observations[domain] = {
            field: f"{field}-{label}" for field in phase8.IDENTITY
        } | {
            "php_version": "8.5", "pool_mode": "ondemand",
            "database": token, "cache": token,
            "upload": hashlib.sha256((token + "\n").encode()).hexdigest(),
        }
    return observations


class TestPhase8Lifecycle(unittest.TestCase):
    def test_guard_rejects_every_guest_action_before_creating_evidence(self):
        env = os.environ | {"LEANSTACK_EXPECTED_MACHINE_ID": "", "LEANSTACK_ORIGIN_MACHINE_ID": ""}
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / "run"
            for action in ("fresh", "baseline", "seed", "repeat-install", "upgrade", "legacy-upgrade",
                           "legacy-prep", "lifecycle", "inspect", "cron", "health", "rotate", "rotate-fast"):
                with self.subTest(action=action):
                    result = subprocess.run(["bash", str(INTEGRATION / "phase8_lifecycle.sh"), action, str(evidence)],
                                            env=env, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(b"REFUSED", result.stderr)
                    self.assertFalse(evidence.exists())

    def test_source_and_installed_hashes_both_must_match(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout, installed = (Path(directory) / name for name in ("checkout", "installed"))
            checkout.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(checkout), *args], text=True).strip()

            git("init", "-q")
            entry = Path(directory) / "install.sh"
            entry.write_text("entry bytes")
            (checkout / "install.sh").write_bytes(entry.read_bytes())
            for source, dest in phase8.PAYLOAD.items():
                for path in (checkout / source, installed / dest):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(source)
            git("add", ".")
            git("-c", "user.email=test@example.test", "-c", "user.name=Test",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
            revision = git("rev-parse", "HEAD")
            check = phase8.verify_payload
            self.assertEqual(len(check(checkout, revision, entry, "HEAD:install.sh", installed)), 64)
            with self.assertRaisesRegex(ValueError, "wrong revision"):
                check(checkout, "0" * 40, entry, "HEAD:install.sh", installed)
            entry.write_text("different entry")
            with self.assertRaisesRegex(ValueError, "entry script differs"):
                check(checkout, revision, entry, "HEAD:install.sh", installed)
            entry.write_text("entry bytes")
            (installed / "etc/lsctl/lib/log_rotation.py").write_text("old deployed file")
            with self.assertRaisesRegex(ValueError, "deployed payload differs"):
                check(checkout, revision, entry, "HEAD:install.sh", installed)

    def test_missing_or_changed_shop_b_cannot_pass(self):
        before = fixture_observations()
        after = deepcopy(before)
        shop_b = phase8.DOMAINS[1]
        phase8.compare(before, after)
        after[shop_b]["php_version"] = "8.4"
        with self.assertRaisesRegex(ValueError, "changed php_version"):
            phase8.compare(before, after, [shop_b])
        del after[shop_b]["cache"]
        with self.assertRaisesRegex(ValueError, "missing required"):
            phase8.compare(before, after, [shop_b])

    def test_marker_reconciliation_rejects_lost_duplicate_and_foreign_requests(self):
        def logged(token):
            return f'127.0.0.1 - - [today] "GET /?phase8_marker={token} HTTP/1.1" 200 10\n'

        with tempfile.TemporaryDirectory() as directory:
            logs = Path(directory)
            expected = ["run-a-0", "run-a-1", "run-a-2"]
            (logs / "access.log.1").write_text(logged(expected[0]))
            (logs / "access.log").write_text(logged(expected[1]))
            with gzip.open(logs / "access.log.2.gz", "wt") as archive:
                archive.write(logged(expected[2]))
            phase8.verify_markers(logs, expected)
            for token in (expected[0], "run-b-0", None):
                (logs / "access.log").write_text(logged(token) if token else "")
                with self.assertRaisesRegex(ValueError, "request markers"):
                    phase8.verify_markers(logs, expected)

    def test_checkout_requires_real_nonce_and_persistent_distinct_orders(self):
        nonce = '<input value="3a4b5c6d7e" name="woocommerce-process-checkout-nonce">'
        self.assertEqual(phase8.checkout_nonce(nonce), "3a4b5c6d7e")
        with self.assertRaisesRegex(ValueError, "checkout did not serve"):
            phase8.checkout_nonce(nonce + nonce)
        order = {"id": 42, "total": "10.00", "status": "on-hold", "items": [["P8.1 fixture", 1]]}
        phase8.checkout_orders([order], [order, order | {"id": 43}])
        with self.assertRaisesRegex(ValueError, "reused"):
            phase8.checkout_orders([order], [order, order])


if __name__ == "__main__":
    unittest.main()
