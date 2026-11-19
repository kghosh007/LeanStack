# Installer rollback and uninstall

Issue #0186, started 19 November 2026. See the operating instructions below for the implemented commands, covered resources and remaining qualification.

## What the operator needs

After a failed install or reinstall, return the host to the state immediately before **that attempt**. After a successful installation, let the operator preview and undo the changes LeanStack still owns. These are different baselines. An unsuccessful reinstall on a working shop must leave the previous installation and its orders usable.

The shell bootstrap can install Python and other prerequisites, create a checkout, and then hand off to the interactive installer. The operator can decline after those writes. The provisioner can publish several files before native validation fails. The TUI currently reports completed phases and exits. Phase 3 already has a maintenance lock, checked backups and recovery for selected configuration, links and runtime changes. Its coverage is narrower than the installer. [Bootstrap](../../install.sh) · [TUI](../../installer/tui.py) · [Provisioner](../../installer/provision.py) · [Phase 2 boundary](phase-2-installation.md) · [Existing recovery](../../core/lib/recovery.py)

**Limit of the guarantee.** Package maintainer scripts can change data outside LeanStack's inventory. A whole-host rewind can erase orders, uploads and operator edits made after its checkpoint. Offer exact pre-install host restoration only for an agreed set of disks and configuration, with a verified, consistent checkpoint, quiesced writers and a recovery path outside the guest. Check these prerequisites before the first install write when exact restoration is required. A missing prerequisite must stop that install. Never silently downgrade the guarantee. The out-of-guest recovery path must work even when Ubuntu cannot boot. Never automatically rewind a live shop with later writes.

## 1. Account for every installer change

Trace the public bootstrap, direct TUI, direct live provisioner and every mutating child, including the schema migration and log-rotation installer. Extend the existing writer inventory. For each change record its entry point, prior state, evidence of ownership, undo method, dependencies and observable verification. Classify package-script and shared-host effects that require a checkpoint. Eliminate unnecessary writes first. Two candidates already visible are recursive ownership changes under `/etc/valkey` and applying every host setting with `sysctl --system`. [Provisioner](../../installer/provision.py) · [Writer inventory](MANAGED_WRITER_INVENTORY.md)

| Surface to trace | Evidence needed to reverse it |
| --- | --- |
| Bootstrap and APT | Existing versus new checkout, partial clone, repository sources and keys, package versions and dpkg state, dependencies, manual/auto marks and holds. Include packages removed or upgraded by the resolver and services started by package scripts. |
| Files and identity | Configs, templates, TLS keys, ACL credentials, helpers, commands, legacy aliases, directories and permissions. Capture prior absence or type, bytes or link target, ownership, modes and relevant ACLs/xattrs. Check shared users, groups and service accounts before removal. |
| Running host | Unit files, aliases, drop-ins, timers, enabled/masked/active state, runtime kernel values, THP and GRUB effects. Verify both persistent configuration and effective state after reboot where applicable. |
| Persistent application state | Control SQLite schema/version, MariaDB and Valkey initialization, tenant registry, logs, backups, credentials and hosted data. Distinguish empty objects created during setup from objects that later acquired users or data. |

**Acceptance.** On a disposable Ubuntu guest, independently compare the host before and after installation. Every observed persistent or runtime change has an owner and disposition, including expected package, log and cache activity. An unclassified change blocks the corresponding rollback claim.

## 2. Roll back a failed install from its first write

- Move interactive consent ahead of prerequisite installation, or unwind bootstrap changes on cancellation. Keep dry-run read-only. An offline render must access only its target and never trigger live recovery.
- Under the existing maintenance lock, persist one operation ID and baseline before the first product or package change. The piped bootstrap must establish this using tools already present. Python, the checkout, and the installed CLI can all be absent. Stage a minimal recovery entry with the journal before APT or network access. Keep both root-owned, private, durable across reboot and outside paths uninstall removes. If the journal or required before-images cannot be saved, stop before the corresponding write.
- Pass that operation through the TUI, provisioner and children. Journal intent and the expected change before mutation, then record the observed result. Reuse existing file, link, service and backup primitives where their guarantees match. On interruption between write and receipt, inspect actual state. An exact prior state is already restored, a proven installer result can be undone, and an ambiguous state needs operator review.
- On a required error, failed postcheck, or cancellation after mutation, stop forward work. Quiesce LeanStack jobs, unwind owned changes in reverse dependency order, validate restored configs and check the health of services that were running beforehand. Optional failures may continue only when their partial effects are accounted for and required health checks pass. Preserve the first error even if rollback also fails.
- After SIGKILL, power loss or reboot, the next live entry point checks for unfinished work before any new mutation. Provide a standalone recovery entry that works with a partial or removed payload. Resume the same rollback under the lock. Keep enough recovery tooling to finish even if Python was a bootstrap prerequisite. Surface the original failure, rollback result, remaining actions, operation ID and exact recovery command without exposing secrets. A failed install exits nonzero even after successful rollback. Preserve the existing busy exit of 75.

**Acceptance.** Fail at bootstrap, package setup, config publication, validation, migration, payload deployment and timer activation. Verify baseline restoration or an explicit, actionable recovery-required result. A second recovery invocation is safe. A failed reinstall restores the working revision without undoing its original installation.

## 3. Uninstall a completed installation

The proposed `lsctl uninstall` command prints a read-only preview. `lsctl uninstall --apply <plan-id>` takes the lock, checks host identity and recomputes the preview before changing anything. Show each restore, removal, retained dependency, conflict and affected workload. A changed preview requires fresh review. The same recovery entry must finish an interrupted uninstall after the CLI has been removed.

- Keep the original pre-LeanStack baseline across successful reinstalls and upgrades. Link later verified changes to that baseline. Per-attempt rollback still uses the most recent pre-attempt state. An upgrade that lacks ownership evidence leaves a named conflict. An old host without an installation receipt gets an inventory and only individually provable actions. Report missing history explicitly.
- Check active tenants, shared services and processes, including legacy paths. If removal would break a running shop or its scheduler, block apply before taking it offline and identify the dependency to migrate or retire. Preserve sites, orders, uploads, databases, logs, backups and operator edits by default. Do not infer ownership from a pathname, an empty registry alone, or a matching package name.
- Stop LeanStack timers and writers before removing their targets. Restore replaced files or links only if their current state matches a recorded LeanStack state. Remove only verified additions. Remove created directories only when empty. Retain shared packages, use an APT simulation before any targeted removal, and reject collateral removals or service loss. No blanket purge, autoremove, package downgrade or whole-database rollback. Retain recovery records until independent verification finishes. Exit nonzero and name any outstanding action if the reviewed removal plan cannot be completed.
- Full decommission on an empty, dedicated host can use its verified pre-install image if the operator accepts loss of all later state. Destructive tenant retirement is a separate, explicit operation. Legacy hosts without an original checkpoint cannot acquire a historical baseline retrospectively.

**Acceptance.** A clean install followed by uninstall returns managed resources to baseline. A populated host with later edits, a new order or a shared dependency preserves them and explains any blocked action. Repeating a completed uninstall from the standalone entry is a verified no-op.

## 4. Prove the guarantees through shipped entry points

| Scenario | Required observation |
| --- | --- |
| Fresh host, failed install and cancelled bootstrap | Start without the checkout or Python where supported. Inject failed APT, partial clone, invalid config, service failure and insufficient journal space. Compare state to a baseline collected outside LeanStack. |
| Crash during install, rollback and uninstall | Interrupt before and after a mutation, including before its receipt is durable. Kill a parent with its child still running. Reboot during recovery. Ensure only one writer can proceed, repeated recovery converges and no timer targets missing code. |
| Working shop and legacy host | Exercise repeat install, upgrade, failed reinstall, uninstall preview and blocked apply. Check a second tenant, fresh orders and uploads, edited files, symlink substitution, and a shared service. Corrupt or remove a receipt and verify refusal before unsafe changes. |
| Package or storage recovery | Exercise partial dpkg state, unavailable prior package version, rollback failure and damaged journal. Verify the original diagnosis survives. On a dedicated guest, restore the independent checkpoint, boot it and compare package state, service state and data. |
| Successful removal | On an empty fresh host run install, uninstall, repeat uninstall and install again. Check native service state, CLI and legacy paths, scheduled jobs, effective tuning and preserved sentinels against the expected state. |

Extend the existing bootstrap, installer, lock and recovery tests. Use the guarded Phase 8 VM harness for native APT, systemd, reboot and workload evidence. Start on Ubuntu 24.04 amd64, then cover each advertised platform before claiming support there. Run full Python discovery, the shell suite and diff checks. Publish passed, blocked and unrun cases separately. [Bootstrap regressions](../../tests/test_bootstrap_reliability.py) · [Installer regressions](../../tests/test_reliability_install.py) · [Phase 8 validation](phase-8-validation.md)

## Operating instructions

### Failed or interrupted installation

1. Preserve the original error and operation ID. Check whether the command finished rollback or reports pending recovery.
2. Use a trusted copy of the same `install.sh --recover` when the bootstrap was involved. It checks both the Python receipt and bootstrap state. Bootstrap can run its own checks before Python exists. Its journal is at `/var/lib/leanstack/bootstrap-recovery`.
3. For direct provisioning, run `sudo python3 -I /var/lib/leanstack/install-recovery/recover.pyz recover [operation-id]`. Omit the ID to resume the pending operation. If APT still owns a package lock, let it finish and retry.
4. If package state differs, compare the before state with current dpkg status, dependency marks, package logs and service health. Restore an independent checkpoint for exact host recovery. If you decide to retain the package changes, resolve anything reported by `dpkg --audit` and repeat the recovery command with `--accept-package-changes`. That acknowledgement allows bounded recovery to finish while retaining reviewed package changes.

For exact restoration, first verify a quiesced external checkpoint by exercising its recovery path on a copy. Pass its identifier to the bootstrap as `--exact-checkpoint=<id>`. LeanStack records this operator attestation and keeps recovery pending on failure until the external checkpoint is restored. The installer has no hypervisor or storage-provider credentials. The checkpoint should cover the boot disk and any separate volumes the install can modify.

### Uninstall

Run `sudo lsctl uninstall` for a preview, then `sudo lsctl uninstall --apply <plan-id>`. Apply acquires the maintenance lease, checks the local machine identity and compares the current plan with the reviewed ID. If a receipt is missing, a workload is present or a managed path has drifted, investigate the named path before proceeding. Legacy hosts need an operator inventory for changes made before receipts existed.

After CLI removal, use `sudo python3 -I /var/lib/leanstack/install-recovery/recover.pyz recover` to finish an interrupted uninstall. Use the same standalone program with `uninstall` to confirm completed removal. Keep recovery storage private. Receipts can contain old configuration and credentials.

If retained stock Valkey starts after a reboot, a later install can stop at cache preflight because the running service has no LeanStack administration credentials. Review which applications use that instance. For a dedicated instance with no other consumers, schedule a stop before provisioning so LeanStack can initialize it under its normal cache startup policy. Track this case under #0190.

### Contributor handoff

- `install.sh` owns bootstrap prerequisite and checkout recovery. It records package state before APT, stages a clone beside its final path and retains its custom recovery receipt for a child or reboot. It never removes an operator checkout.
- `installer/install_scope.py` inventories live writer groups. Add any new installer path, symlink, enablement, runtime value or child effect to the appropriate scope before introducing the write. Derive names from the writer when possible. In particular, background deployment writes drop-ins and `disable-thp.service` as well as LeanStack timers.
- `core/lib/install_recovery.py` owns per-attempt receipts, readback, rollback, the standalone recovery bundle, uninstall plans and apply. `installer/tui.py` passes the validated lease and operation ID to the provisioner, reloads the child receipt and certifies deployment only after native checks. The provisioner uses only its generated sysctl file and named Valkey permissions during installation. Bootloader repair is outside fresh provisioning.
- The journal stores private before-images and records observed results by stage. A hard stop before the post-write receipt can leave an ambiguous state. Recovery preserves that state, lists the affected path and exits nonzero. Reconcile the path against its verified before-image or recover the checkpoint. Package-script effects, daemon-initialized data, package accounts and APT caches require independent host verification. A healthy package database alone does not prove exact host restoration.
- Uninstall retains package dependencies, site data, logs and recovery records. It removes an unchanged bootstrap-owned checkout using the recorded identity and fingerprint. A changed or operator-supplied checkout remains available. An upgrade that changes installer-owned files without a matching receipt appears as drift and requires review.

Run `python3 -m unittest discover -s tests -p test_install_recovery.py`, full Python discovery and `bash tests/run_tests.sh`. Exercise package and service effects in a disposable VM. Existing P8.1 storefront failures remain independently open. [Phase 8 validation](phase-8-validation.md)

### Verification

Two KVM guests used the published Ubuntu 24.04 amd64 cloud image. Both ran the shipped piped bootstrap with PHP 8.5 and native APT and systemd. The image archive matched Ubuntu's published SHA-256 `04e8f2461a16a44e78a370284471f29616cdd9baf1893df25807b71f985b6c94`.

| Case | Observed |
| --- | --- |
| Fresh install and reinstall after uninstall | Both completed. Angie passed native syntax and returned the exact readiness body. MariaDB, Valkey, PHP-FPM and the background scheduler were active. |
| Partial bootstrap clone | An injected exit 19 after writing an incomplete clone preserved exit 19 and removed its staging directory. The production checkout remained absent. |
| Failed reinstall | An injected final timer check exited 42. The installer exited 1, reported restored and kept byte-identical version, Angie configuration, SQLite registry and CLI files. Service checks and Angie readiness passed. |
| Uninstall after reboot | A registered fixture tenant blocked apply and left Angie ready. After fixture retirement, uninstall removed the checkout, CLI and background jobs. The registry and a log sentinel survived. The standalone tool confirmed removal on repeat. |
| Abrupt interruption | A process test sends SIGKILL between a write and its receipt. Recovery preserves the ambiguous resource and blocks new install. VM crash timing inside rollback and uninstall remains unqualified. |
| External checkpoint restore | A disposable child overlay failed native Angie validation after writing an out-of-scope sentinel. Recovery identified the checkpoint and kept the install pending. Booting from the quiesced pre-install disk removed the sentinel, checkout and pending state. The dpkg status, APT marks, Angie configuration, registry and log matched their baseline checksums. |

Python discovery passed 855 tests with 24 native-fixture skips. All ten shell checks passed. Ubuntu 22.04, Ubuntu 26.04 and arm64 qualification remain pending. The native registry fixture exercises a tenant guard. The independent WooCommerce lifecycle remains part of P8.1.
