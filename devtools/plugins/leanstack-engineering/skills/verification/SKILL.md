---
name: verification
description: Verify LeanStack contracts, changed symbols, tests and native syntax. Use for a review, regression, CI change, evidence receipt or release claim.
---

# LeanStack verification

Use the [engineering standards](../engineering/references/standards.md). Resolve PLUGIN_DIR two levels above this skill directory. Run commands from the target worktree. Use a private cache directory outside the product checkout.

```sh
python3 "$PLUGIN_DIR/scripts/catalog.py" --cache-dir "$CACHE_DIR" --symbol parse_memory_limit core/lib/capacity.py
python3 "$PLUGIN_DIR/scripts/catalog.py" --cache-dir "$CACHE_DIR" --base HEAD --check --summary core/lib/capacity.py
bash devtools/check-changes.sh HEAD
python3 "$PLUGIN_DIR/scripts/verify.py" unittest tests --pattern 'test_*.py'
bash tests/run_tests.sh
git diff --check
```

Activate the project development environment first. For committed work, replace HEAD with the reviewed base. The review gate includes new files before staging. It checks all named declarations, strict mypy and Ruff in every touched production Python file, including extensionless host commands. Other supported languages use changed declarations. Test files receive syntax checks and run in their suites. Keep test code free of mandatory contract comments, typing and lint work.

For a repeatable Linux CLI workload, run the following with limits taken from the host budget. Supply a command that reads a fixed fixture and exits nonzero on incorrect output.

```sh
python "$PLUGIN_DIR/scripts/verify.py" budget --runs 5 --max-ms "$MAX_MS" --max-rss-kib "$MAX_RSS_KIB" -- "$WORKLOAD" "$FIXTURE"
```

Each JSON line records end-to-end wall time including the launchers and GNU time's peak RSS in KiB. The first failed command, missing measurement or exceeded limit fails the run. The probe discards workload stdout, closes stdin and bounds hangs with GNU timeout. Use it for a single foreground process. A service or pool needs whole-cgroup measurements and repeated requests. Apply identical correctness checks and limits to the baseline and candidate. Record versions, machine, input size and cache state.

Use `verify.py syntax python|bash|php|js FILE...` with actual files. Render PHP templates through the existing deployment path first. Validate Angie, PHP-FPM, MariaDB and systemd configuration with their matching binaries and targeted fixtures. Unavailable services stay pending. Use `verify.py doctor` for CLI presence. Probe MCP separately.

Capture the structured result, including skips and unexpected successes. All-skipped or empty discovery fails the receipt. Use --strict-skips when the selected case requires every fixture. For verification of host mutations use the repository's marked disposable VM guard. Compare a targeted pass with full discovery and the ten pillars before making a product-wide claim.
