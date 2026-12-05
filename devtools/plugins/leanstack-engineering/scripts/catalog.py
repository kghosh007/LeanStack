"""Inspect cached callable contracts and check changed definitions in a Git worktree."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Sequence, cast

from contracts import Contract, python_contracts
from languages import bash_contracts, language_contracts


CACHE_FORMAT = 2
LANGUAGES = ("python", "bash", "php", "js")


class Options(argparse.Namespace):
    """Hold CLI values with types corresponding to the registered arguments."""

    files: list[Path]
    cache_dir: Path | None
    symbol: str | None
    base: str | None
    language: str | None
    check: bool
    summary: bool


# Why: The parser must work for installed commands without an extension.
# Args: path names the file and raw supplies its bytes for shebang detection.
# How: Match supported suffixes first, then inspect the bounded first line.
# Returns: The parser name, or ValueError for an unknown format.
def language_for(path: Path, raw: bytes) -> str:
    """Identify supported files by their name or extensionless interpreter declaration."""
    if path.name.endswith((".php", ".php.tpl")):
        return "php"
    suffixes = {".py": "python", ".sh": "bash", ".js": "js", ".mjs": "js", ".cjs": "js"}
    if path.suffix in suffixes:
        return suffixes[path.suffix]
    header = raw[:160].split(b"\n", 1)[0]
    if header.startswith(b"#!"):
        if b"python" in header:
            return "python"
        if b"bash" in header:
            return "bash"
    raise ValueError(f"{path}: unknown language; select an explicit --language")


# Why: Repeated lookups should avoid reading unchanged source.
# Args: path identifies a local source file.
# How: Read file identity, size and nanosecond timestamps in one stat call.
# Returns: The generation fields used to compare snapshots.
def identity(path: Path) -> list[int]:
    """Identify a local file generation without reading its source bytes."""
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


# Why: An incomplete cache entry must trigger a fresh parse.
# Args: row is one decoded JSON cache value.
# How: Check record members, span types and the list of missing declarations.
# Returns: True when the record has the catalog schema.
def valid_row(row: object) -> bool:
    """Validate cached field types before trusting them as callable records."""
    if not isinstance(row, dict):
        return False
    return (all(isinstance(row.get(k), str) for k in ("file", "symbol", "signature", "doc"))
            and all(type(row.get(k)) is int for k in ("line", "start", "end"))
            and isinstance(row.get("missing"), list)
            and all(isinstance(item, str) for item in row["missing"]))


# Why: Repeated symbol queries should reuse validated work.
# Args: path identifies the source, cache selects private storage and force overrides detection.
# How: Compare generations, parse on miss, then atomically publish the stable result.
# Returns: Callable records and a flag indicating a cache hit.
def records(path: Path, cache: Path | None, force: str | None) -> tuple[list[Contract], bool]:
    """Reuse current records or parse once; publish a cache entry only after a stable read."""
    generation = identity(path)
    key = [CACHE_FORMAT, str(path.resolve()), force, list(sys.version_info[:2]), *generation]
    entry = None
    if cache is not None:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = hashlib.sha256(json.dumps(key[:3]).encode()).hexdigest()
        entry = cache / (digest + ".json")
        try:
            stored = json.loads(entry.read_bytes())
            if isinstance(stored, dict) and stored.get("key") == key:
                cached_rows = stored.get("rows")
                if isinstance(cached_rows, list) and all(valid_row(row) for row in cached_rows):
                    return cast(list[Contract], cached_rows), True
        except (FileNotFoundError, UnicodeError, json.JSONDecodeError):
            pass
    source = path.read_bytes()
    language = force or language_for(path, source)
    if language == "python":
        rows = list(python_contracts(path, source))
    elif language == "bash":
        rows = bash_contracts(path, source)
    else:
        rows = language_contracts(path, source, language)
    if identity(path) != generation:
        raise ValueError(f"{path}: source changed during collection; retry")
    if entry is not None:
        with tempfile.NamedTemporaryFile(dir=entry.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                temp.write(json.dumps({"key": key, "rows": rows}, separators=(",", ":")).encode())
                temp.close()
                os.replace(temp_path, entry)
            finally:
                temp_path.unlink(missing_ok=True)
    return rows, False


# Why: A failed comparison must never look like an empty change.
# Args: args supplies Git arguments as separate values.
# How: Run Git with literal pathspecs and a bounded wait. Raise on failure.
# Returns: Raw stdout bytes for the caller to decode.
def git(*args: str) -> bytes:
    """Read Git output, preserving command failures as diagnostic errors."""
    run = subprocess.run(["git", "--literal-pathspecs", *args], capture_output=True, check=False, timeout=30)
    if run.returncode:
        raise ValueError(run.stderr.decode(errors="replace").strip() or "Git query failed")
    return run.stdout


# Why: Historical gaps outside the reviewed change need a distinguishable scope.
# Args: path names the source, base identifies the commit and root is the checkout.
# How: Check tree membership and extract new-side ranges from zero-context hunks.
# Returns: Inclusive line ranges, or None for a newly added file.
def change_ranges(path: Path, base: str, root: Path) -> list[tuple[int, int]] | None:
    """Return new-side hunk ranges; None selects every definition in a newly added file."""
    rel = str(path.resolve().relative_to(root))
    if not git("-C", str(root), "ls-tree", "-z", base, "--", rel):
        return None
    diff = git("-C", str(root), "diff", "--no-ext-diff", "--no-textconv", "--no-color",
               "--unified=0", base, "--", rel)
    hunks = re.findall(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff, re.M)
    return [(int(start), int(start) + max(1, int(count or b"1")) - 1) for start, count in hunks]


# Why: Callers need compact coverage counts and reliable exit status.
# Args: argv supplies file, scope and output options.
# How: Resolve the revision, select intersecting records and emit JSON.
# Returns: Zero on success, one for failed coverage, two for tool errors.
def main(argv: Sequence[str]) -> int:
    """Emit selected records or counts. Return 1 for missing evidence, 2 for tool errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", choices=LANGUAGES)
    parser.add_argument("--cache-dir", type=Path, help="private, local, development cache")
    parser.add_argument("--symbol", help="exact qualified symbol name")
    parser.add_argument("--base", help="compare selected working-tree files with this Git commit")
    parser.add_argument("--check", action="store_true", help="require selected and documented contracts")
    parser.add_argument("--summary", action="store_true", help="print only coverage counts")
    parser.add_argument("files", nargs="+", type=Path)
    opt = parser.parse_args(argv, namespace=Options())
    seen = gaps = hits = 0
    try:
        root = Path(git("rev-parse", "--show-toplevel").decode().strip()) if opt.base else None
        base = git("rev-parse", "--verify", "--end-of-options", opt.base + "^{commit}").decode().strip() if opt.base else ""
        for path in dict.fromkeys(opt.files):
            before = identity(path) if root else None
            ranges = change_ranges(path, base, root) if root else None
            if before is not None and identity(path) != before:
                raise ValueError(f"{path}: source changed during Git comparison; retry")
            if ranges == []:
                continue
            rows, cached = records(path, opt.cache_dir, opt.language)
            if before is not None and identity(path) != before:
                raise ValueError(f"{path}: source changed during Git comparison; retry")
            hits += int(cached)
            for row in rows:
                if opt.symbol is not None and row["symbol"] != opt.symbol:
                    continue
                if ranges is not None and not any(a <= row["end"] and b >= row["start"] for a, b in ranges):
                    continue
                seen += 1
                gaps += bool(row["missing"])
                if not opt.summary:
                    print(json.dumps({**row, "file": str(path)}, separators=(",", ":")))
    except (ImportError, OSError, SyntaxError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"catalog: {error}", file=sys.stderr)
        return 2
    if opt.summary:
        print(json.dumps({"selected": seen, "incomplete": gaps, "cache_hits": hits}))
    if not seen and (opt.check or opt.symbol is not None):
        print("No named callables matched the selection", file=sys.stderr)
        return 1
    return int(opt.check and gaps > 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
