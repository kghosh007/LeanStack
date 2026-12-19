# LeanStack engineering audit and release review

Reviewed `33c14b725a5c5c70490c9ea8eee8373f03b6f015` on 19 December 2026.
**Feature delivery is 53/53. Hold public release.** The Android outcome
passed for the selected platform. The full checkout has unresolved
source findings, and the installed Gate 7 evidence belongs to an older
candidate. Keep these repair phases separate from the 53 outcomes.

[Diagnostic ledger](findings.csv) · [UI-03 evidence](../../implementation/evidence/UI-03.md) ·
[Delivery tracker](../../implementation/DELIVERY-TRACKER.md) · [Root plan](../../../plan.md)

## Scope and method

The source inventory covered 466 tracked paths at the reviewed revision.
Existing local edits in plans, historical records, verification metadata
and ignore rules were left intact. The additional local native systemd
test helper received a syntax check. Generated archives, local dependencies,
credentials, deployment state and private test outputs are outside the
production source inventory.

LeanStack Engineering 1.1.0 ran with the checkout's pinned environment.
The host used Python 3.14.4 with a Python 3.10 type target, Ruff 0.14.10,
mypy 1.19.1, PHP 8.5.4, ShellCheck 0.11.0, Node 22.22.1, TypeScript
5.9.3 and JDK 17. Production counts include extensionless commands
and count symlink targets once. The two public shell links repeat the
root installers. Nine JavaScript declarations in the analytics page
were checked separately and mapped to their HTML line numbers.

The [ledger](findings.csv) records **1,036 diagnostic rows across 24 files**.
Rows overlap. A single untyped function can cause a contract finding and
many call-site diagnostics. These counts do not measure defects or risk.

| Production source | Syntax or build | Incomplete callable contracts | Other findings |
| --- | --- | --- | --- |
| 54 Python files | 54 parsed | 165 of 1,075 | 492 strict type diagnostics in seven files and 18 Ruff findings in five |
| 19 unique Bash files | 19 parsed | 44 of 117 | 22 ShellCheck findings at warning level or higher |
| 10 PHP sources including eight templates | 10 parsed after rendering | 75 of 114 | The catalog checks declarations. No whole-program PHP type claim. |
| Five JS files and one embedded script | All six parsed | 36 of 69 | 184 strict checkJs diagnostics |
| Three Java files and Android resources | AAPT2, javac, D8 and zipalign passed | 28 methods and constructors reviewed manually | No Java adapter in the plugin. No Android framework lint or physical-device claim. |

**1,055 of 1,375** cataloged callables have complete declarations. That
leaves 320 incomplete. The adoption-window gate passed all 1,052 selected
contracts against `45bf5e4`. It selects a different scope. In particular,
the older Python owners and unmodified web declarations are included
in the full scan regardless of when their last change landed.

### Reproduction and interpretation

- Activate `devtools/.venv` and use private disk-backed scratch with
  `umask 022`. Inventory source files in `core`, `installer`, `scripts`,
  `site`, `mobile`, the root entry points and Tailwind configuration.
  Identify extensionless commands by shebang. Run the
  [catalog and verification tools](../../../devtools/README.md)
  without a base filter for the full inventory.
- Run Ruff with the plugin's configuration. Set `MYPYPATH=$PWD/core/lib`.
  Run strict mypy once per Python entry point with the plugin's
  `mypy.ini`, `--no-incremental --follow-imports=silent`. A shared cache
  repeated Valkey's 244 diagnostics under the installer. The clean
  installer run passed. The totals exclude that duplication.
- Run Bash syntax checks and `shellcheck --severity=warning` on the shell
  paths. Both error-level findings merit review, but neither proves
  runtime failure. The watcher checks a single quoted lock path at
  `lsctl:1839`. The 19-digit ID comparison at `lsctl:2801` intentionally
  compares equal-length strings before SQLite conversion. Preserve
  overflow rejection. Do not blindly change it to signed arithmetic.
- The deployment reader returned four managed PHP payloads byte for
  byte. The remaining three plugin templates had no substitution markers.
  Use the real `create_publish_wp_config` helper with synthetic values
  before `php -l` and catalog checks. The raw salts placeholder is not
  PHP. The two telemetry entry points also passed PHP syntax checks.
- Run `node --check` and TypeScript with `--noEmit --allowJs --checkJs
  --strict --target es2022`. Use the DOM library for page code, WebWorker
  for the service worker and Node module resolution for Tailwind. The
  analytics script produced 65 diagnostics and its page block produced
  114. Five service-worker diagnostics concern event and global types.
  The browser recovery regression passed. Using Node resolution cleared
  the Tailwind import diagnostic.
- All 103 developer and test source paths passed syntax checks, including
  90 Python, seven Bash, four PHP and two JavaScript files. The developer
  plugin's four Python scripts separately passed Ruff, strict mypy and
  23 callable checks. The isolated gate regression and 11 plugin tests passed.
- Parsed four YAML, nine JSON or manifest, and five XML or SVG files,
  plus three embedded JSON-LD blocks. The initial SQL schema passed an
  in-memory SQLite integrity check. All five tracked symlinks resolved.
  The Tailwind rebuild matched the shipped stylesheet byte for byte.
  The Android build uses a separate compile step because the engineering
  catalog has no Java parser.
- All 16 top-level systemd service and timer paths passed
  `systemd-analyze verify` under a temporary root containing the command
  payload and target units. A direct laptop check lacks installed host
  executables. Staged parsing does not establish live unit activation,
  distribution-specific overrides or runtime behavior.

## Tests and native evidence

| Verification | Result |
| --- | --- |
| Full Python discovery | 1,207 selected, 1,188 passed, 19 skipped, zero errors or failures |
| Strict fleet and website release suites | 16/16 and 5/5, subsets of discovery |
| Ten configured pillars | 100/100 |
| Browser regression | Chromium 153 passed scope, offline recovery, replay, stale and revoked access |
| Android | Android 15 emulator passed five checks, including one claim after identical retry |
| Hosted checks | No hosted run for this local candidate. The workflow compile command passed locally. |

The 19 skips comprise 14 PHP tests requiring a WordPress core tree,
one requiring a native WordPress site and four requiring a native
MariaDB base directory. Preserve these distinctions when reporting CI.
The Android fixture uses the actual controller with synthetic host
delivery. [Two-guest PWA evidence](../../implementation/evidence/UI-02.md)
and [transport evidence](../../implementation/evidence/FL-02.md) cover
different layers. They do not establish physical Android or iOS support.

## Ordered repairs

Each ledger row maps to a phase below. The named source owner is the
component responsible for the fix. Each proposed commit must include a
regression check and a clean whole-file check of its touched sources.
Split by file if a phase is too large to review. Keep public CLI behavior,
locking, existing configuration and rollback formats stable.

| Phase and owner | Rows | Proposed commit and acceptance check |
| --- | ---: | --- |
| 1. Valkey in `core/lib/valkey.py` | 308 | `refactor(valkey): type ACL and service state`. Check all 62 declarations, 244 mypy diagnostics and two zip warnings. Run ACL lifecycle, upgrade, cache isolation and neighboring tenant tests. |
| 2. Log rotation in `core/lib/log_rotation.py` | 103 | `refactor(logs): type rule publication and recovery`. Test text and byte boundaries, validation failure, rollback, repeated rotation and concurrent writes. Confirm no missing or duplicate lines. |
| 3. Database policy and `ls-db-tune` | 221 | `refactor(database): type policy and live collection`. Cover absent collectors, dry runs, live durability, apply and recovery. Exercise native MariaDB fixtures before accepting changes. |
| 4. Nginx linter and two migrations | 43 | `refactor(cli): type linter and migration entry points`. Check invalid configuration, repeated and historical migrations, and no mutation on refusal. |
| 5. Shell lifecycle, watcher and installer | 66 | `fix(shell): document ownership and check failure paths`. Test identifier limits, lock contention, timer exits, interrupted install and deletion safeguards. Recheck both CLI aliases and both public symlinks. |
| 6. PHP templates and telemetry | 75 | `refactor(php): complete plugin and telemetry contracts`. Render and lint the deployed payload, exercise WordPress cron and nonce fixtures, cache isolation, SMTP validation and both telemetry stores. |
| 7. Analytics, main JS and service worker | 220 | `refactor(web): type browser events and analytics state`. Check loaded and absent DOM elements, analytics failure, responsive pages and disconnected PWA recovery. Repeat the browser check and stylesheet comparison. |

## Release decision

**Hold public release of `33c14b7`.** The
[Gate 7 review](../../implementation/evidence/Gate-7.md#review-and-benchmark-freeze)
and `benchmark/webyne-ced73a9` still identify `ced73a9`. The current
revision differs in 62 paths including 14 host runtime, installer and unit
paths. The updater, CLI, deployment, PHP maintenance and cron service
changed. Reusing the earlier integrated result for this revision would
skip those changes. No tag, benchmark, external service or public release
was changed during this review.

1. Resolve or explicitly disposition each repair finding, retain specific
   regression coverage and repeat the full inventory. Verify the native
   fixture skips in their supported environments.
2. Pin the intended release tree. Run hosted CI, the eight installed
   [Gate 7 stages](../../implementation/evidence/Gate-7.md#guest-run-order)
   and their read-only review for that pin. Reconcile differences with
   [QA-03](../../implementation/evidence/QA-03.md) before repeating any
   performance claim. Repeat affected workloads if changes invalidate
   their comparison.
3. Keep the host support statement at Ubuntu 24.04 amd64. Arm64 remains
   deferred. The Android APK is unsigned. Before distributing it, use
   the owner's release signer and verify the intended device and trusted
   gateway. iOS remains deferred by user selection.
4. Review the final release notes, rollback path, support limits and
   artifact hashes. Obtain the release owner's publication decision.
