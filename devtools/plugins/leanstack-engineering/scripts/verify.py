"""Print JSON evidence for development tools, native syntax checks or unittest discovery."""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Sequence


class Result(unittest.TestResult):
    """Count successful test methods separately from skipped tests and subtests."""

    successes: int = 0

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
    subs.add_parser("doctor", help="report CLI presence on PATH; service and MCP connectivity need direct probes")
    opt = parser.parse_args(argv, namespace=Options())
    try:
        if opt.command == "unittest":
            return tests(opt.root, opt.pattern, opt.strict_skips)
        if opt.command == "syntax":
            return syntax(opt.language, opt.files)
        tools = ("git", "rg", "codegraph", "context-mode", "projectmem", "rtk", "tokless",
                 "mypy", "shfmt", "bash", "php", "node", "tsc", "shellcheck",
                 "angie", "systemd-analyze", "wp", "mariadb", "valkey-cli")
        print(json.dumps({"check": "PATH", "python": sys.version.split()[0],
                          "tools": {name: shutil.which(name) is not None for name in tools}}))
    except (OSError, ValueError, SyntaxError, ImportError, subprocess.TimeoutExpired) as error:
        print(json.dumps({"check": opt.command, "ok": False, "error": str(error)}))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
