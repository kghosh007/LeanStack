"""Run plugin entry points against disposable source, Git history and test fixtures."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class PluginTests(unittest.TestCase):
    """Verify current-source lookup, contracts and truthful failure reporting."""

    def setUp(self) -> None:
        """Create one private working directory for each test."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name: str, source: str) -> Path:
        """Write a fixture relative to the private root and return its path."""
        path = self.root / name
        path.write_text(source, encoding="utf-8")
        return path

    def run_tool(self, tool: str, *args: str) -> subprocess.CompletedProcess[str]:
        """Return actual CLI status and output without importing fixture code into this test."""
        return subprocess.run([sys.executable, "-B", str(SCRIPTS / tool), *args], cwd=self.root,
                              capture_output=True, text=True, timeout=30, check=False)

    def test_discovery_imports_the_candidate_checkout(self) -> None:
        (self.root / "tests").mkdir()
        self.write("candidate_settings.py", "VALUE = 23\n")
        self.write("tests/test_candidate.py",
                   "import unittest\nfrom candidate_settings import VALUE\n"
                   "class Candidate(unittest.TestCase):\n"
                   "    def test_value(self): self.assertEqual(VALUE, 23)\n")
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPTS / "verify.py"), "unittest", "tests"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["passed"], 1)

    def test_languages_and_missing_types(self) -> None:
        """Check named contracts in PHP, JS and an extensionless Bash entry point."""
        self.write("sample.php", """<?php
class Queue {
/** Return count. */
public function count(int $n): int { return $n; }
}
/** Return a name.
 * @param string $name
 * @return string
 */
function name($name) { return $name; }
""")
        self.write("sample.js", """/** Return a name.
 * @param {string} name
 * @returns {string}
 */
export const label = (name = 'hidden-default') => name;
""")
        self.write("entry", """#!/usr/bin/env bash
# Print one line.
# Args: $1 string
# Stdout: text
# Returns: 0 on success
emit() { echo "$1"; }
""")
        good = self.run_tool("catalog.py", "--check", "sample.php", "sample.js", "entry")
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertNotIn("hidden-default", good.stdout)
        self.assertEqual([json.loads(line)["symbol"] for line in good.stdout.splitlines()],
                         ["Queue.count", "name", "label", "emit"])
        self.write("sample.js", "const label = (name) => name;\n")
        bad = self.run_tool("catalog.py", "--check", "sample.js")
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(json.loads(bad.stdout)["missing"], ["doc", "parameter:name", "return"])
        self.write("sample.php", "<?php function incomplete(")
        self.assertEqual(self.run_tool("catalog.py", "--summary", "sample.php").returncode, 2)

    def test_cache_refresh_and_empty_selection(self) -> None:
        """Exercise cache hits, same-size edits, replacement and absent definitions."""
        src = 'def first() -> int:\n    """Return one."""\n    return 1\n'
        path = self.write("one.py", src)
        args = ("--cache-dir", "cache", "--summary", "--symbol", "first", "one.py")
        first = self.run_tool("catalog.py", *args)
        self.assertEqual(json.loads(first.stdout)["cache_hits"], 0)
        self.assertEqual(json.loads(self.run_tool("catalog.py", *args).stdout)["cache_hits"], 1)
        entry = next((self.root / "cache").glob("*.json"))
        damaged = json.loads(entry.read_text())
        damaged["rows"] = [{"end": "invalid"}]
        entry.write_text(json.dumps(damaged))
        self.assertEqual(json.loads(self.run_tool("catalog.py", *args).stdout)["cache_hits"], 0)
        stat = path.stat()
        path.write_text(src.replace("first", "other"), encoding="utf-8")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(self.run_tool("catalog.py", *args).returncode, 1)
        self.write("replacement", src).replace(path)
        self.assertEqual(self.run_tool("catalog.py", *args).returncode, 0)
        path.unlink()
        self.assertEqual(self.run_tool("catalog.py", *args).returncode, 2)

    def test_changed_scope(self) -> None:
        """Gate changed and untracked symbols without charging unrelated historical gaps."""
        original = ('def legacy(x): return x\n\n# Why: Exercise changed scope.\n# Args: None.\n'
                    '# How: Use the fixture constant.\n# Returns: The selected value.\n'
                    'def ok() -> int:\n    """Return one."""\n    return 1\n')
        self.write("input.py", original)
        for args in (["init", "-q"], ["add", "input.py"], ["-c", "user.name=Test", "-c",
                     "user.email=test@example.invalid", "commit", "-qm", "fixture"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, timeout=15)
        args_check = ("--base", "HEAD", "--check", "--summary")
        self.assertEqual(self.run_tool("catalog.py", *args_check, "input.py").returncode, 1)
        self.write("input.py", original.replace("return 1", "return 2"))
        ok = self.run_tool("catalog.py", *args_check, "input.py")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["selected"], 1)
        self.write("added.py", "def added(x): return x\n")
        self.assertEqual(self.run_tool("catalog.py", *args_check, "added.py").returncode, 1)
        self.assertEqual(self.run_tool("catalog.py", "--base", "unknown", "input.py").returncode, 2)

    def test_test_receipts(self) -> None:
        """Prove success, mandatory skips, empty selection and assertion failures."""
        test = "import unittest\nclass C(unittest.TestCase):\n def test_one(self):\n  "
        cmd = ("unittest", ".", "--pattern", "test_data.py")
        self.assertEqual(self.run_tool("verify.py", *cmd).returncode, 1)
        self.write("test_data.py", test + "self.skipTest('unavailable')\n")
        skipped = self.run_tool("verify.py", *cmd)
        self.assertEqual(skipped.returncode, 1)
        self.assertEqual(json.loads(skipped.stdout)["skips"], 1)
        self.write("test_data.py", test + "self.assertTrue(True)\n def test_two(self): self.skipTest('optional')\n")
        self.assertEqual(self.run_tool("verify.py", *cmd).returncode, 0)
        self.assertEqual(self.run_tool("verify.py", *cmd, "--strict-skips").returncode, 1)
        self.write("test_data.py", test + "self.fail('expected')\n")
        self.assertEqual(self.run_tool("verify.py", *cmd).returncode, 1)

    def test_native_syntax(self) -> None:
        """Validate all four native paths, parser rejection and the template boundary."""
        for language, filename, source in (("bash", "a.sh", "echo ok"), ("js", "a.js", "const a = 3;"),
                                           ("php", "a.php", "<?php function f() {}"), ("python", "a.py", "x = 2")):
            self.write(filename, source)
            passed = self.run_tool("verify.py", "syntax", language, filename)
            self.assertEqual(passed.returncode, 0, passed.stderr + passed.stdout)
        self.write("bad.sh", "if then")
        self.assertEqual(self.run_tool("verify.py", "syntax", "bash", "bad.sh").returncode, 1)
        self.write("bad.py", "def :")
        self.assertEqual(self.run_tool("verify.py", "syntax", "python", "bad.py").returncode, 1)
        self.write("a.php.tpl", "<?php")
        self.assertEqual(self.run_tool("verify.py", "syntax", "php", "a.php.tpl").returncode, 2)

    def test_budget(self):
        def run(ms, rss, *workload, runs="1"):
            return self.run_tool("verify.py", "budget", "--max-ms", ms, "--max-rss-kib", rss,
                                 "--runs", runs, "--", *workload)

        command = (sys.executable, "-c", "print(1)")
        good = run("5000", "131072", *command, runs="2")
        self.assertEqual(good.returncode, 0, good.stderr + good.stdout)
        self.assertEqual([json.loads(row)["sample"] for row in good.stdout.splitlines()], [1, 2])
        rss = run("5000", "1", *command)
        self.assertEqual(rss.returncode, 1)
        self.assertGreater(json.loads(rss.stdout)["peak_rss_kib"], 1)
        slow = run("5", "131072", sys.executable, "-c", "import time; time.sleep(0.1)")
        self.assertGreater(json.loads(slow.stdout)["wall_ms"], 5)
        self.assertEqual(slow.returncode, 1)
        failed = run("5000", "131072", sys.executable, "-c", "raise SystemExit(43)")
        self.assertEqual(json.loads(failed.stdout)["exit"], 43)
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(run("0", "1", *command).returncode, 2)
