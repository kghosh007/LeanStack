---
name: verification
description: Verify LeanStack contracts, changed symbols, tests and native syntax. Use for a review, regression, CI change, evidence receipt or release claim.
---

# LeanStack verification

Use the [engineering standards](../engineering/references/standards.md). Resolve PLUGIN_DIR two levels above this skill directory. Run commands from the target worktree. Use a private cache directory outside the product checkout.

```sh
python3 "$PLUGIN_DIR/scripts/catalog.py" --cache-dir "$CACHE_DIR" --symbol parse_memory_limit core/lib/capacity.py
python3 "$PLUGIN_DIR/scripts/catalog.py" --cache-dir "$CACHE_DIR" --base HEAD --check --summary core/lib/capacity.py
python3 -m mypy --config-file "$PLUGIN_DIR/mypy.ini" path/to/adopted_module.py
python3 "$PLUGIN_DIR/scripts/verify.py" unittest tests --pattern 'test_*.py'
bash tests/run_tests.sh
git diff --check
```

Select the actual changed files, including extensionless scripts. For committed work replace HEAD with the reviewed merge base. Deleted lines use a conservative hunk boundary. A zero-match changed-symbol check requires a recorded reason, such as a constant-only change. Collecting declarations, checking static types and executing tests produce different evidence.

Use `verify.py syntax python|bash|php|js FILE...` with actual files. Render PHP templates through the existing deployment path first. Validate Angie, PHP-FPM, MariaDB and systemd configuration with their matching binaries and targeted fixtures. Unavailable services stay pending. Use `verify.py doctor` for CLI presence. Probe MCP separately.

Capture the structured result, including skips and unexpected successes. All-skipped or empty discovery fails the receipt. Use --strict-skips when the selected case requires every fixture. For verification of host mutations use the repository's marked disposable VM guard. Compare a targeted pass with full discovery and the ten pillars before making a product-wide claim.
