"""Print JSON evidence for development tools, native syntax checks or unittest discovery."""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Sequence


class Result(unittest.TestResult):
    """Count successful test methods separately from skipped tests and subtests."""

    successes: int = 0

    # Why: An entirely skipped selection must never receive a passing result.
    # Args: test is the completed unittest case.
    # How: Increment the count of successful cases and delegate standard result handling.
    # Returns: None. The result object holds the updated count.
    def addSuccess(self, test: unittest.TestCase) -> None:
        """Count one success and preserve unittest result handling."""
        self.successes += 1
        super().addSuccess(test)


class Options(argparse.Namespace):
    """Name the values configured on each argparse subcommand."""

    command: str
    root: Path
    pattern: str
    strict_skips: bool
    language: str
    files: list[Path]
    runs: int
    max_ms: int
    max_rss_kib: int
    workload: list[str]


# Why: Empty or fully skipped discovery cannot prove behavior.
# Args: root selects the directory, pattern selects test names and strict_skips makes every skip fail.
# How: Discover and run the suite, count outcomes, then print a JSON receipt.
# Returns: Zero for a passing selection and one for insufficient or failing coverage.
def tests(root: Path, pattern: str, strict_skips: bool) -> int:
    """Run selected tests; report counts and require at least one successful test."""
    # Match python -m unittest when the plugin script lives outside the candidate checkout.
    search_path = sys.path.copy()
    try:
        sys.path.insert(0, str(Path.cwd()))
        with contextlib.redirect_stdout(sys.stderr):
            suite = unittest.TestLoader().discover(str(root), pattern=pattern)
            selected = suite.countTestCases()
            result = Result()
            suite.run(result)
    finally:
        sys.path[:] = search_path
    for _, traceback in [*result.errors, *result.failures]:
        print(traceback, file=sys.stderr)
    passed = result.wasSuccessful() and result.successes > 0 and not (strict_skips and result.skipped)
    print(json.dumps({"check": "unittest", "scope": str(root), "pattern": pattern,
                      "selected": selected, "tests_run": result.testsRun, "passed": result.successes,
                      "skips": len(result.skipped), "failures": len(result.failures),
                      "errors": len(result.errors), "expected_failures": len(result.expectedFailures),
                      "unexpected_successes": len(result.unexpectedSuccesses), "ok": bool(passed)}))
    return 0 if passed else 1


# Why: Verification must reject invalid inputs without executing application logic.
# Args: language selects the checker and paths identifies the files to parse.
# How: Use the Python AST or native syntax-only CLI and reject unrendered templates.
# Returns: Zero for valid source and one for a syntax error.
def syntax(language: str, paths: Sequence[Path]) -> int:
    """Check native syntax without running source. Reject templates until rendered."""
    commands = {"php": ["php", "-l"], "js": ["node", "--check"], "bash": ["bash", "-n"]}
    for path in paths:
        if path.name.endswith(".tpl"):
            raise ValueError(f"{path}: pass the rendered output of the LeanStack deployment path")
        if language == "python":
            try:
                ast.parse(path.read_bytes(), filename=str(path))
            except SyntaxError as error:
                print(json.dumps({"check": "syntax", "file": str(path), "ok": False,
                                  "line": error.lineno, "error": error.msg}))
                return 1
        else:
            command = [*commands[language], str(path.resolve())]
            run = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            if run.returncode:
                print((run.stderr or run.stdout).decode(errors="replace")[:800], file=sys.stderr)
                print(json.dumps({"check": "syntax", "file": str(path), "ok": False, "exit": run.returncode}))
                return 1
    print(json.dumps({"check": "syntax", "language": language, "files": len(paths), "ok": True}))
    return 0


def budget(workload: Sequence[str], runs: int, max_ms: int, max_rss_kib: int) -> int:
    """Check elapsed time and peak RSS for a repeatable Linux CLI workload.

    Why: A change can save CPU while increasing peak memory beyond the host's budget.
    Args: workload is the command argv, runs the sample count, max_ms and max_rss_kib the per-run ceilings.
    How: Start a fresh process per sample under GNU time and a bounded GNU timeout.
    Returns: Zero if every sample completes within both limits, one on a failed sample.
    """
    if not workload or min(runs, max_ms, max_rss_kib) <= 0:
        raise ValueError("provide a workload and positive runs, max-ms and max-rss-kib")
    with tempfile.TemporaryDirectory() as folder:
        peak = Path(folder) / "rss"
        for sample in range(1, runs + 1):
            peak.unlink(missing_ok=True)
            start = time.monotonic_ns()
            result = subprocess.run(
                ["timeout", "--kill-after=1s", f"{(max_ms + 999) // 1000 + 1}s",
                 "/usr/bin/time", "-f", "%M", "-o", str(peak), "--", *workload],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=False,
            )
            elapsed_ns = time.monotonic_ns() - start
            rss = int(peak.read_text().strip()) if result.returncode == 0 else None
            passed = rss is not None and 0 < rss <= max_rss_kib and elapsed_ns <= max_ms * 1_000_000
            print(json.dumps({"check": "budget", "sample": sample, "exit": result.returncode,
                              "wall_ms": round(elapsed_ns / 1_000_000, 3), "peak_rss_kib": rss,
                              "max_ms": max_ms, "max_rss_kib": max_rss_kib, "ok": passed}), flush=True)
            if not passed:
                return 1
    return 0


# Why: CI consumes machine-readable results and needs actionable tool failures.
# Args: argv supplies the subcommand, target and its options.
# How: Dispatch the selected verifier and report expected tool errors as JSON.
# Returns: The checker exit status, or two for invalid input or unavailable tools.
def main(argv: Sequence[str]) -> int:
    """Parse a verification request. Return 2 for unavailable inputs or tools."""
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    test = subs.add_parser("unittest")
    test.add_argument("root", type=Path)
    test.add_argument("--pattern", default="test_*.py")
    test.add_argument("--strict-skips", action="store_true")
    native = subs.add_parser("syntax")
    native.add_argument("language", choices=("bash", "php", "js", "python"))
    native.add_argument("files", type=Path, nargs="+")
    measure = subs.add_parser("budget", help="check a repeatable single-process Linux workload")
    measure.add_argument("--runs", type=int, default=5)
    measure.add_argument("--max-ms", type=int, required=True)
    measure.add_argument("--max-rss-kib", type=int, required=True)
    measure.add_argument("workload", nargs=argparse.REMAINDER)
    subs.add_parser("doctor", help="report CLI presence on PATH; service and MCP connectivity need direct probes")
    opt = parser.parse_args(argv, namespace=Options())
    try:
        if opt.command == "budget":
            args = opt.workload[1:] if opt.workload[:1] == ["--"] else opt.workload
            return budget(args, opt.runs, opt.max_ms, opt.max_rss_kib)
        if opt.command == "unittest":
            return tests(opt.root, opt.pattern, opt.strict_skips)
        if opt.command == "syntax":
            return syntax(opt.language, opt.files)
        tools = ("git", "rg", "codegraph", "context-mode", "projectmem", "rtk", "tokless",
                 "mypy", "ruff", "shfmt", "bash", "php", "node", "tsc", "shellcheck",
                 "angie", "systemd-analyze", "wp", "mariadb", "valkey-cli")
        print(json.dumps({"check": "PATH", "python": sys.version.split()[0],
                          "tools": {name: shutil.which(name) is not None for name in tools}}))
    except (OSError, ValueError, SyntaxError, ImportError, subprocess.TimeoutExpired) as error:
        print(json.dumps({"check": opt.command, "ok": False, "error": str(error)}))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
