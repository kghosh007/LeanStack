# LeanStack Engineering 1.1.0

This directory is a local Codex marketplace. The package is under `plugins/leanstack-engineering/`. Read the [verification receipt](verification.json) before deciding whether to activate it.

## Inventory

| Skill | Use |
|---|---|
| [Engineering](plugins/leanstack-engineering/skills/engineering/SKILL.md) | Select the smallest justified change. Define typed contracts, failure behavior and workload-specific measurements. Reuse evidence on repeated lookups. |
| [Verification](plugins/leanstack-engineering/skills/verification/SKILL.md) | Inspect changed symbols, run strict types, native syntax and tests, and record counts and limits. |
| [Recovery](plugins/leanstack-engineering/skills/recovery/SKILL.md) | Trace installer and upgrade payloads, locks, backup formats, rollback, retries and partial state. |
| [Tenants](plugins/leanstack-engineering/skills/tenants/SKILL.md) | Verify WordPress hooks, PHP-FPM identity, database ownership, cache ACLs and the unaffected tenant. |
| [Website](plugins/leanstack-engineering/skills/website/SKILL.md) | Verify shipped HTML, JavaScript, Tailwind CSS, PHP telemetry and browser behavior. |

| Bundled tool or standard | Behavior |
|---|---|
| [catalog.py](plugins/leanstack-engineering/scripts/catalog.py) | Emit JSON Lines for named Python, Bash, PHP and JS callables. Look up a symbol, summarize coverage, check contracts and filter to changes since a Git revision. `--cache-dir` enables incremental reuse. |
| [contracts.py](plugins/leanstack-engineering/scripts/contracts.py) | Standard-library Python AST collector. Handles async functions, nested methods, variadic and keyword-only arguments and implicit bound receivers. Works independently with only Python. |
| [languages.py](plugins/leanstack-engineering/scripts/languages.py) | Catalog adapters for Bash (shfmt syntax tree) and PHP/JavaScript (Tree-sitter). Read purpose and declared types or shell interface tags from source. |
| [verify.py](plugins/leanstack-engineering/scripts/verify.py) | `doctor` inventories CLI presence. `syntax` checks Python, Bash, PHP or JS without executing the input. `unittest` emits counts and returns nonzero on failures, empty discovery or an entirely skipped selection. `--strict-skips` also rejects mixed skips. |
| [mypy.ini](plugins/leanstack-engineering/mypy.ini) and [development requirements](plugins/leanstack-engineering/requirements-dev.txt) | Strict Python 3.10 target, with explicit Any, unresolved-import Any, unchecked ignores and unreachable code checked. Ruff checks Python errors, Pyflakes, Bugbear, selected performance rules and unused lint suppressions. Six pinned direct development dependencies. |
| [Standards](plugins/leanstack-engineering/skills/engineering/references/standards.md), [source map](plugins/leanstack-engineering/skills/engineering/references/sources.md), [work record](plugins/leanstack-engineering/skills/engineering/references/work-record.json) | One source for the rules, project-owned knowledge references, and a compact JSON template for intent, symbol changes, decisions, checks, costs and open evidence. |
| [Regression suite](plugins/leanstack-engineering/tests/) | Disposable fixtures for contracts, partial coverage, cache freshness, Git scopes, native syntax, failing tests and skips. |

The plugin reuses available CodeGraph, context-mode, ProjectMem, RTK, Tokless, Git and ripgrep. These remain host-managed integrations. Headroom can remain part of an existing Tokless route. Inspect MCP availability directly. Local PATH inspection alone cannot verify an MCP connection. Native validation also uses the developer environment's Bash, PHP and Node. Release workflows use the existing LeanStack integration lab. The plugin registers five skills and ships command-line tools; it has no MCP server, account connection, hook, timer or deployment action.

## Reproduce verification

From the checkout root, install the pinned developer packages into the ignored project environment. The host installer and upgrade payload do not install these packages.

```sh
PLUGIN_DIR="$PWD/devtools/plugins/leanstack-engineering"
REVIEW_DIR="$(mktemp -d)"
python3 -m venv devtools/.venv
. ./devtools/.venv/bin/activate
python -m pip install -r "$PLUGIN_DIR/requirements-dev.txt" -r devtools/requirements-test.txt
python -B "$PLUGIN_DIR/scripts/verify.py" unittest "$PLUGIN_DIR/tests" --strict-skips
python -m mypy --config-file "$PLUGIN_DIR/mypy.ini" --cache-dir "$REVIEW_DIR/types" "$PLUGIN_DIR/scripts"
python -m ruff check --config "$PLUGIN_DIR/ruff.toml" "$PLUGIN_DIR/scripts"
python -B "$PLUGIN_DIR/scripts/catalog.py" --cache-dir "$REVIEW_DIR/contracts" --symbol parse_memory_limit core/lib/capacity.py
```

Run `bash devtools/check-changes.sh HEAD` for working-tree changes, or replace HEAD with the reviewed base commit. The gate includes untracked source in project paths. For every touched production Python file it checks the whole file with strict mypy, pinned Ruff and the callable catalog. Every named callable needs explicit input and return types plus purpose, rationale, named inputs, process and result. [Source contract and example](plugins/leanstack-engineering/skills/engineering/references/standards.md)

Test files receive native syntax and behavioral checks. The production type, lint and documentation rules exclude them. Other supported production languages retain changed-symbol contracts and their language-specific checks. Validate rendered PHP templates through the deployment renderer.

For a bounded Linux command, `verify.py budget --runs 5 --max-ms MS --max-rss-kib KIB -- COMMAND ARG...` records each sample and fails when any sample breaches either limit or the command fails. Choose limits from the target host or a measured reference. Include a correctness assertion in the fixture. A Rust comparison requires the same workload and semantics on an optimized Rust build. [Measurement procedure](plugins/leanstack-engineering/skills/verification/SKILL.md)

Catalog records contain source path, line, covered span, symbol, signature, purpose and explicit gaps. Use a private cache on a local filesystem. Entries are keyed by resolved path, language override and collector format. Device, inode, size, mtime and ctime detect changes, including same-size edits and replacements. Incomplete writes never publish. If a parser version changes independently of this release, use a fresh cache directory. Use one checked-out copy of the plugin per cache format.

`--base REV` compares selected working-tree files with a resolved commit. New files select every named callable. A change inside a nested definition may also touch its enclosing callable. Deletion-only hunks use the new-side anchor. `--check` rejects missing declarations or zero matches. Inventory mode can return an empty scope successfully and exposes its count with `--summary`. Missing inputs, dependencies and unsupported parses are tool errors. Run the native language checker separately. Source comments and cache records can contain operator text; keep caches private.

These checks cover named declarations in explicit source files. Dynamic callbacks, inline scripts inside HTML/PHP, Bash sourced at runtime and generated code require the owning entry point or rendered output. Simple JSDoc and PHPDoc types are recognized; a complex or unresolved declaration remains a manual check. Bash format and exit descriptions are documentation contracts. Static types, semantic correctness, exact resource costs and tenant isolation each need their own evidence.

For a Rust comparison, first run the optimized reference against the host ceilings. Save its successful samples. The following commands use the largest observed reference values as candidate limits, rounded up to a whole millisecond. Use the same machine, cache state, fixture and correctness check for both commands. For noisy workloads, agree on a tolerance before collecting samples.

```sh
python "$PLUGIN_DIR/scripts/verify.py" budget --max-ms "$HOST_MS" --max-rss-kib "$HOST_KIB" -- "$RUST_REFERENCE" "$FIXTURE" > "$REVIEW_DIR/rust.jsonl" &&
python "$PLUGIN_DIR/scripts/verify.py" budget \
  --max-ms "$(jq -s 'map(.wall_ms) | max | ceil' "$REVIEW_DIR/rust.jsonl")" \
  --max-rss-kib "$(jq -s 'map(.peak_rss_kib) | max' "$REVIEW_DIR/rust.jsonl")" \
  -- "$CANDIDATE" "$FIXTURE"
```

## Activation after review

From the LeanStack repository root, the operator can register and activate this marketplace using:

```sh
codex plugin marketplace add "$PWD/devtools"
codex plugin add leanstack-engineering@leanstack-dev
```

When using the ZIP, extract it first and select its `devtools` directory. The source checkout supplies project knowledge and test fixtures. The CI engineering job uses the same review gate as the checkout.
