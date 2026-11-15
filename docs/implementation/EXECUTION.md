# Execution contract

This contract applies to every implementation step. It is written for a narrowly scoped executor, not a long autonomous rewrite.

## Scope and ground truth

- Implement the 18 operational findings. Do not expand into the security appendix.
- Preserve separate client names, databases, cache prefixes, users, and existing service aliases.
- Reuse `core/lib/db.py`, current tuning/profiles code, and existing tests before adding helpers.
- New helpers named in this plan must replace duplicated behavior in multiple callers. Do not introduce a framework, dependency injection system, or general workflow engine.
- Named new helper/test/evidence paths are planned additions, not files assumed to exist already. Reuse an equivalent existing implementation if one appears before that step starts.
- Read the named functions and their actual callers before editing. CodeGraph does not reliably index every extensionless script; read missing source directly.
- Do not replace whole files to obtain a small fix. Preserve file modes, output formats, dry-run behavior, `--quiet`, `--json`, `LEANSTACK_ROOT`, `LEANSTACK_DB`, and legacy `cp-*` behavior where supported.
- Existing dirty paths at planning time: `.gitignore`, `.codegraph/`, `.projectmem/`, `docs/audits/`. The first three predate this plan. Audit artifacts are reviewed explicitly in P0.1.
- Baseline evidence is historical: 202 Python tests and 10 shell pillars passed. It is not proof that a later working tree passes.
- The audit's `verify_reliability.py` asserts known broken behavior. Its green result reproduces defects. Convert relevant cases into correct-behavior regression tests; do not use the characterization script as a release gate after fixes.

## One step, one session-sized change

1. Read `plan.md`, this contract, the chosen step, and its dependencies' handoffs.
2. Run `git status --short` and `git log -5 --oneline`. Confirm the current branch and whether other work touches the allowlist.
3. Inspect only named source symbols and sibling callers. Use targeted CodeGraph queries. Search/index large logs with context-mode.
4. Write down the concrete expected behavior from the step. If an assumption differs from source, update that step before implementation.
5. Add the smallest behavioral regression that fails on the defect. Use existing unittest patterns and temporary directories. Avoid tests that merely search for the new source string.
6. Make the minimal implementation. Review every caller affected by a shared helper.
7. Run verification below. Repair failures within this step; do not weaken an assertion to conceal a defect.
8. Add a handoff entry to `plan.md`. Update the step's status and sanitized evidence.
9. Stage explicit paths, review the staged diff, then commit. Do not begin the next step before this succeeds.

If a step grows beyond one coherent behavior or requires reading several unrelated subsystems, split it into suffixed steps, each verified and committed. Record the changed dependency list. Keep a high-complexity step on high reasoning; a stronger setting does not replace verification.

Keep context bounded: start with the step's named functions, their direct callers and the relevant test class. Inspect large executables in targeted ranges, not entire files. Keep long outputs in context-mode and carry only the failure excerpt, exact command and result into the handoff. Never ask the next session to reconstruct a decision from a long chat transcript.

## Common verification V

Run from the repository root. These checks are mandatory after each code step:

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
bash tests/run_tests.sh
git diff --check
```

Also run `bash -n` on each changed Bash script. Parse changed Python sources, including extensionless Python executables, with `ast.parse` rather than importing a script with side effects. Example:

```bash
python3 - <<'PY'
import ast
from pathlib import Path
for name in ["core/lib/db.py"]:  # replace with this step's changed Python paths
    ast.parse(Path(name).read_text(), filename=name)
print("Python syntax OK")
PY
```

For changed PHP templates: render using the actual existing deployment/render path, then run `php -l` on the rendered file in the PHP-enabled lab. Do not claim a Python text assertion substitutes for PHP parsing. If PHP is unavailable locally, the code commit may state `LIVE PENDING`; PHP parsing becomes a blocking P8.1 gate. The same distinction applies to Angie/FPM/systemd/MariaDB runtime checks.

Documentation-only steps run `git diff --check`, validate every linked repository path, and manually check commands against current CLI help. They do not require rerunning unchanged application tests.

Capture test totals, skips, runtime versions, and exit codes. A missing test runtime is a skip or block, never a pass. At phase boundaries, review the full suite's changed skip count.

## Safe tests

- Local unit tests run without root, network, host services, or writes to `/etc`, `/var`, `/home`, or real service sockets.
- Use temporary SQLite DBs, temporary directories, and subprocess stubs that record calls and injected exits.
- Disposable Redis/Valkey uses a temporary socket and working directory, TCP port 0, persistence disabled, and guaranteed process cleanup.
- Use fake clocks and short injected deadlines for unit scheduling tests; reserve real timeout/kill tests for a disposable VM.
- Integration tests run only on explicitly marked disposable VMs. Snapshot/restore and disk-full tests never run against a client host.
- No production payloads, secrets, dumps, credentials, machine identifiers, or full environment output in committed evidence.

## Commit protocol C

After verification, stage only the allowlist paths actually changed plus `plan.md` and the step's sanitized evidence. Replace the example paths; do not copy placeholders literally.

```bash
git add -- path/to/changed-source path/to/changed-test plan.md
git diff --cached --check
git diff --cached --stat
git diff --cached
git commit -m "message from the chosen step"
git rev-parse HEAD
git status --short
```

Never use `git add .`, `git commit -a`, `git reset --hard`, `git clean`, automatic stashing, or unrelated reformatting. Do not stage `.codegraph/`, generated backups, test caches, or unrelated `.gitignore` changes. Follow the repository's policy for projectmem files; do not sweep its whole directory into a code commit.

No PRs. No pushes. No commit before its verification. If a pre-existing staged change belongs to someone else, leave it intact and commit only explicit intended paths after inspecting Git's behavior; do not quietly include it. If separation is ambiguous, stop before committing.

## Failure handling

- **Tests fail before edits:** record the baseline failure; reproduce with the smallest command. Do not attribute it to your change without evidence.
- **Unexpected source drift:** inspect current callers and update the plan's target symbol/path. Do not apply baseline line numbers mechanically.
- **Command returns nonzero:** preserve exit status, phase, and sanitized stderr. Identify whether mutation occurred before retrying.
- **Host operation is partial:** stop further mutation, hold the relevant lock while stabilizing state, preserve recovery artifacts, and report the failed stage. Do not print success.
- **Disk full / permission denied:** preserve the last verified backup and active configuration; remove only this operation's incomplete temporary artifact after recording the cause.
- **Lock contention:** use bounded wait or an explicit busy result. Never unlink a lock file to break a live lock.
- **Process killed:** inspect operation state and child processes before retrying. A PID file alone is not proof of active ownership.
- **Rollback fails:** stop, retain original and failed candidate artifacts, mark recovery required, and use the documented host recovery procedure. Never report restored service from a config copy alone.
- **Additional defect found:** log it with projectmem immediately. Add a bounded follow-up step if it blocks the current acceptance test; otherwise preserve scope and list it.
- **Tests pass but runtime evidence is absent:** commit source with the explicit live-pending state. Do not close the corresponding operational finding or mark release readiness.

Use projectmem `record_attempt` after actual attempts and `record_fix` only when evidence supports the claim. Do not log future plans as events; they belong in these files.

## Source rollback versus host recovery

A `git revert <step-commit>` creates a source rollback commit after its own tests. It does not restore package versions, database files, schema changes, tenant content, or configuration already deployed. Never suggest a database major-version downgrade by simply reinstalling older packages. Use the verified snapshot/restore or roll-forward procedure specified in P3 and exercised in P8.2.

## Evidence locations

Create `docs/implementation/evidence/<step-id>.md` only when implementing that step. Record: source commit, environment class, versions, test command, expected/actual outcome, skips, time taken, and unresolved checks. Summarize logs; store no customer data. P8 evidence must distinguish measured results from estimates.
