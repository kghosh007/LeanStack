"""Run the shipped telemetry endpoint with synthetic events in private storage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen


@unittest.skipUnless(shutil.which("php"), "PHP CLI is required for native HTTP checks")
class TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        """Copy the production endpoint into a new site with an empty writable store."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.site = Path(scratch.name)
        self.data = self.site / "data"
        self.data.mkdir()
        shutil.copytree(Path(__file__).resolve().parents[1] / "site/api", self.site / "api")

    def endpoint(self, json_only: bool) -> str:
        """Start an independent PHP worker and return its loopback URL after it accepts requests."""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        address = f"127.0.0.1:{port}"
        php = ["php", "-n"] if json_only else ["php"]
        server = subprocess.Popen([*php, "-d", "display_errors=0", "-S", address, "-t", str(self.site)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(server.wait, 5)
        self.addCleanup(server.terminate)
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    return f"http://{address}/api/telemetry.php"
            except OSError:
                if server.poll() is not None:
                    self.fail("PHP worker stopped before serving HTTP")
                time.sleep(0.02)
        self.fail("PHP worker did not start")

    def post(self, endpoint: str, number: int) -> tuple[int, bool]:
        """Return the HTTP status and acknowledgement for a numbered synthetic event."""
        payload = json.dumps({"name": str(number)}).encode()
        request = Request(endpoint, data=payload, headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, json.load(response)["ok"]
        except HTTPError as error:
            with error:
                return error.code, json.load(error)["ok"]

    def test_bearer_readback_and_clear(self) -> None:
        (self.data / "passcode.hash").write_text("fixture-only")
        for source in ("json_fallback", "sqlite"):
            with self.subTest(source=source):
                if source == "sqlite" and subprocess.run(["php", "-r", 'exit(class_exists("SQLite3") ? 0 : 1);']).returncode:
                    self.skipTest("PHP SQLite3 extension unavailable")
                url = self.endpoint(source == "json_fallback")
                self.assertEqual(self.post(url, 12), (200, True))
                for method in ("GET", "DELETE"):
                    for auth in ("Bearer invalid", "Other Bearer fixture-only"):
                        with self.assertRaises(HTTPError) as failure:
                            urlopen(Request(url, method=method, headers={"Authorization": auth}), timeout=5)
                        failure.exception.close()
                        self.assertEqual(failure.exception.code, 401)
                headers = {"Authorization": "Bearer fixture-only"}
                with urlopen(Request(url, headers=headers), timeout=5) as response:
                    report = json.load(response)
                self.assertEqual(report["source"], source)
                self.assertEqual([(e["name"], e["ipMasked"]) for e in report["events"]], [("12", "127.0.0.xxx")])
                with urlopen(Request(url, method="DELETE", headers=headers), timeout=5) as response:
                    self.assertTrue(json.load(response)["ok"])
                with urlopen(Request(url, headers=headers), timeout=5) as response:
                    self.assertEqual(json.load(response)["summary"]["totalEvents"], 0)

    def test_json_writers_preserve_acknowledged_events_and_reject_damaged_store(self) -> None:
        """Independent PHP workers retain all accepted events and preserve unreadable history."""
        workers = [self.endpoint(True) for _ in range(4)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(self.post, workers * 12, range(48)))
        self.assertEqual(outcomes, [(200, True)] * 48)
        store = self.data / "events.json"
        self.assertCountEqual([event["name"] for event in json.loads(store.read_bytes())],
                              [str(n) for n in range(48)])
        store.write_bytes(b"[broken")
        self.assertEqual(self.post(workers[0], 49), (503, False))
        self.assertEqual(store.read_bytes(), b"[broken")

    def test_sqlite_rejected_insert_returns_unavailable(self) -> None:
        """Report rejected SQL writes while preserving the previously acknowledged row."""
        if subprocess.run(["php", "-r", 'exit(class_exists("SQLite3") ? 0 : 1);']).returncode:
            self.skipTest("PHP SQLite3 extension unavailable")
        url = self.endpoint(False)
        self.assertEqual(self.post(url, 1), (200, True))
        workers = [url, self.endpoint(False)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(self.post, workers * 8, range(2, 18))), [(200, True)] * 16)
        with closing(sqlite3.connect(self.data / "telemetry.sqlite")) as db:
            db.execute("CREATE TRIGGER rejected BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'fixture'); END")
            self.assertEqual(self.post(url, 18), (503, False))
            self.assertCountEqual([row[0] for row in db.execute("SELECT event_name FROM events")],
                                  [str(n) for n in range(1, 18)])
