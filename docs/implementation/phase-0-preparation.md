# Phase 0 — Establish evidence and a safe test boundary

Read [EXECUTION.md](EXECUTION.md). No production changes. These three steps prevent later agents from confusing a green test suite with a recovered service.

## P0.1 — Preserve the baseline and isolate existing tests

**Effort:** Medium. **Depends on:** none. **Addresses:** verification foundations for all findings.

**Read:** audit coverage and verification sections; `tests/test_redis_acl.py`; `tests/run_tests.sh`; current Git diff/status. Read audit characterization cases only for their fixture and expected failure behavior.

**Allowed changes:** `tests/test_redis_acl.py`, `tests/run_tests.sh`, existing test documentation, `docs/audits/2026-11-15/REPORT.md`, `verify_reliability.py`, `verification.json` in that audit directory, this planning pack, `plan.md`. Do not stage unrelated audit scratch files or security demonstrations.

**Implement:**
1. Verify baseline HEAD and list pre-existing dirty paths. Run the current suite once and save sanitized totals and skips.
2. Review the three named audit artifacts for secrets and generated machine paths. Preserve their historical date/baseline; do not rewrite them to claim fixes.
3. Make each Redis/Valkey test start with a temporary working directory, its own Unix socket, TCP disabled, RDB/AOF persistence disabled, bounded startup wait and guaranteed termination/wait in cleanup. Reuse the existing fixture style.
4. Change the shell suite's unconditional enterprise/readiness claim to an accurate statement that its configured checks passed. Preserve exit behavior and check coverage.
5. Commit the reviewed audit and plan with this test isolation change. Leave unrelated ignored/index/memory files alone.

**Verify:** run common V. Run `python3 -m unittest discover -s tests -p 'test_redis_acl.py' -v` twice, including a forced test exception in a temporary local experiment; confirm no child server, dump file or stale socket survives. Remove the injected exception before final V.

**If verification fails:** distinguish missing Redis binary (recorded skip) from startup error (failure). Inspect the recorded child stderr, socket length, temporary path and return code. Never reuse a real Redis socket to make the test pass.

**Finish:** write P0.1 evidence, then C with `test: establish reliability baseline and isolate cache fixtures`.

## P0.2 — Confirm operating targets and classify gates

**Effort:** Medium. **Depends on:** P0.1. **Addresses:** R03, R05, R07, R18 acceptance inputs.

**Read:** `DECISIONS.md`; `docs/OPERATIONS_MANUAL.md`; installer version/profile configuration; supported-platform claims in repository documentation.

**Allowed changes:** `DECISIONS.md`, operating requirements under `docs/implementation/`, `plan.md`. No runtime defaults yet.

**Implement:**
1. Fill facts available from source: supported OS/architecture claims, version selectors, PHP pool styles, timer schedules, backup locations and existing aliases.
2. Obtain missing operating choices only when needed: workload/SLOs, RPO/RTO, off-host destination, retention, binlog/PITR, deployment owner. Record unknowns explicitly; do not invent production facts.
3. Define separate acceptance for fresh install, existing-host reconciliation, patch upgrade and major database upgrade.
4. Record the policy for over-budget existing hosts: report and stop additional growth; changes to client capacity need an explicit operator action.
5. Mark which remaining steps are source-only and which need the missing inputs. Unanswered RPO/RTO does not block correcting SQL quoting, health probes or cron error propagation.

**Verify:** every decision has a source or an explicit unknown; every unknown maps to a dependent gate. Walk one example: a restore cannot be declared within RTO without a chosen RTO and measured duration. Confirm no security-remediation task was added.

**If verification fails:** correct contradictions between generated defaults and intentional operator overrides. Record exact uncertainty rather than assuming the manual reflects deployed state.

**Finish:** record the register's remaining gates, then C with `docs: define reliability targets and deployment gates`. This commit can preserve unknowns; it cannot mark dependent live gates complete.

## P0.3 — Define disposable runtime fixtures

**Effort:** Medium. **Depends on:** P0.2's supported test matrix. **Addresses:** all live verification prerequisites.

**Read:** existing unit-test path overrides; installer entry point; systemd units; lifecycle commands in current CLI help.

**Allowed changes:** `tests/integration/README.md`, a minimal reusable `tests/integration/guard.sh`, `tests/test_integration_guard.py` for persistent host-safe checks in normal test discovery, `docs/implementation/evidence/P0.3.md`, this step's instructions and `plan.md`. Do not build a general test orchestration framework.

**Implement:**
1. Document how to create clean disposable VMs for each declared OS/architecture combination and snapshot them before destructive tests. Use versioned source from the tested commit.
2. Add a guard used by later integration scripts. Require an explicit test-host sentinel and match an operator-supplied expected machine ID against the VM; refuse the workstation and unmarked hosts. Keep actual machine IDs out of commits.
3. Define fixture tenants A and B with distinct users, DB rows, uploads, cache sentinels and scheduled hooks. Add a third synthetic slow/failing cron fixture when needed. No client data.
4. Document fixture manifests: versions, initial data counts/checksums, expected service units, aliases, paths and timer cadence.
5. Record unavailable architectures/runtimes as pending. Documentation completion does not imply the VMs exist or tests ran.

**Verify:** syntax-check the guard; exercise rejection for missing sentinel, wrong machine ID, the development-host identity, containers and non-VM hosts using temporary inputs without invoking host mutation. Include one valid synthetic-VM case; check that a guarded payload never runs after rejection. Run common V with guard tests in normal discovery. Confirm the documented install invocation against current help. Confirm the test matrix contains real PHP/FPM, Angie, MariaDB and Valkey, not substitutes.

**If verification fails:** correct guard/path assumptions before any provisioning. Lack of a runtime blocks that live case; use mocks only for its separate unit checks.

**Finish:** write fixture readiness and pending runtime inventory, then C with `test: define guarded disposable integration fixtures`.
