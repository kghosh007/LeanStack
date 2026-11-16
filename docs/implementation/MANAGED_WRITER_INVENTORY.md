# Remaining managed writer integration

Inventory baseline: `90e2ad2`, 16 November 2026. Method names are authoritative; line numbers move. This is a scoped source inventory and execution map, not completed recovery evidence. Read each named method and its current callers before implementing its step. Preserve the existing package, cache identity, maintenance-lock and configurable eviction boundaries.

## P3.3c4a — Required tenant follow-up failures

`sync_tenants` repeats `sync_binaries`, `sync_templates_and_profiles`, `reconcile_angie_tls`, `reconcile_mariadb_tuning` and `reconcile_php_opcache` after tenant/ACL reconciliation. Its catch-and-ignore block hides exceptions and ignores false results (#0093). Persist the required stage before calling each method. Propagate exceptions and explicit false results; preserve legacy methods that return `None` after success. Delay the tenant success count until follow-ups finish. Verify all five false/exception cases through actual remapped dispatch, legacy success, dry-run and other-tenant PID/sentinel preservation. This step does not transactionally convert the remaining writers.

## P3.3c4b — Specialized command recovery boundaries

Status: code/native component verified; remaining writer and full-host recovery gates remain open. See [evidence](evidence/P3.3c4b.md). Tenant/tuning operations intentionally classify external recovery while untracked writer groups remain.

Read `dispatch_upgrade`, `run_upgrade`, `begin_recovery`, `record_recovery_stage`, `create_upgrade_backup`, `run_migrations` and `UpgradeOperation`. Tenant-only, migration-only and tuning-only dispatch must establish the appropriate verified backup and durable operation before mutation. Reuse existing backup and operation primitives; do not create another workflow engine. Keep dry-run free of backup/host mutation. Inventory exactly which control/configuration/site artifacts each command can change; the current generic configuration backup alone must not be asserted to cover tenant WordPress files. Record explicit unsupported recovery scope until selected artifacts are covered. Verify backup/registration failure before work, nested reuse, exact failed stage, partial status and no success/version publication after failure. This is a prerequisite for the later writer groups.

## P3.3c4c — Control payload and compatibility aliases

Status: upgrader code/native component verified; installer/aggregate/full-host recovery remains pending. See [evidence](evidence/P3.3c4c.md).

Read `sync_binaries`, `deployment.install_file`, `install_helpers`, `verify_payload`, `capture_code_state` and existing code restoration. Writes include both helper destinations, installed executables, deletion/replacement of legacy paths and creation of compatibility symlinks. Reuse recorded payload restoration rather than treating executable/symlink trees as text configuration. Retain exact selected path bytes, metadata and symlink targets; refuse unknown operator changes. Preserve missing-path state and verify the complete required payload before success. Test a mid-install failure, helper failure, partial alias replacement, operator alias/file drift and unchanged repeat. Never recursively restore a broad system tree.

## P3.3c4d — Global templates, profiles and service configuration

Execution split: d1 selected templates/profiles and provenance; d2 systemd payload/aliases/runtime; d3 conflict-safe log migration (#0103); d4 staged fallback TLS pair (#0104); d5 PHP max_input_vars; d6 Angie snippets/module publication (#0105); d7 bounded optional GRUB state. Each gets verification and a commit. d1 is code/native component verified; d2–d7 remain pending. See [d1 evidence](evidence/P3.3c4d1.md).

Read all of `sync_templates_and_profiles`. It copies templates/profiles/snippets, migrates old logs, adjusts PHP INI, creates TLS assets, repairs GRUB state and adjusts Angie module/configuration files. Separate those effects before editing. Stage exact managed configuration paths and reuse existing Angie/PHP validators and activation checks. Preserve intentional operator profile choices; do not infer ownership from a filename. TLS private material, generated assets, GRUB state, logs and package effects need distinct recorded boundaries, not a configuration rollback claim. Split this group again if more than one coherent behavior is required. Verify invalid native candidates, partial copy/publication, operator modifications, private metadata and failed activation/recovery.

- d1: use private bounded version-1 template-state.json. Update only matching prior digests; matching legacy source bytes may be adopted without replacing that file. Unknown differences require operator review before publication. Preserve profiles, extra templates and metadata. Verify byte integrity, not unrendered PHP/Angie or strict YAML semantics.
- d2: inspect deployment.install_units and every caller. Inventory units, aliases/drop-ins, enable links and prior active/enabled state. Stage owned paths; record each runtime attempt first. Unknown operator units must not be disabled by name alone. Verify partial publication/enablement, failed recovery, no-op and unrelated-unit preservation. daemon-reload alone does not prove health.
- d3: classify duplicate log names and nonregular entries before mutation. Preserve distinct versions or refuse conflicts. Record selected copies/moves/links, verify checksums before source removal and never recursively delete an unverified tree. Test copy/sync failure, differing duplicate names, operator races and partial migration.
- d4: preserve a surviving half of an incomplete TLS pair. Generate privately, check command result and certificate/key correspondence, then stage the pair with required metadata and validate Angie before activation. Test failed/truncated generation, mismatch, partial publication and recovery. Keep keys out of records/logs/exports.
- d5: replace the catch-and-ignore max_input_vars writer with the existing PHP transaction and actual version-specific validation/activation. Preserve unrelated operator INI values. Test invalid candidates, missing runtime, reload/recovery failure, no-op and offline exclusion.
- d6: combine snippets, purge loader/include changes and owned deletion in an Angie candidate. Check module availability without restarting first. Require native validation and checked activation. Gate unsupported deletion/recovery; preserve operator files and other sites. Test invalid includes/loaders, partial publication and failed activation/recovery.
- d7: separate optional boot/service repair from ordinary publication. Record exact grubenv/vendor-unit state and recovery scope, validate private artifacts and check commands. Unknown boot state requires review; optional failure must report a recorded degraded outcome. Test with private paths/fake commands first. Live boot changes need explicit authorization and release evidence.

## P3.3c4e — Tenant text configuration and MU-plugins

Read each `sync_tenants` branch for MU-plugin copies, `wp-config.php`, mail configuration, custom/production Angie snippets, cache-zone files, PHP pools and the root APCu INI follow-up. Stage selected paths per tenant; validate PHP and service configuration with the existing native mechanisms before publication. Preserve tenant identifiers, cache prefixes, database credentials and unrelated content. Do not expose captured secrets in records or diagnostics. Remove required-error catch-and-ignore behavior, including APCu and required PHP reload outcomes. Verify one tenant's failure cannot mutate another tenant, failed staging/publication/activation, exact bytes/metadata restoration, no-op and honest partial count/status.

## P3.3c4f — Tenant drop-ins, deletions, ownership and logs

Inventory redis-cache/Query Monitor drop-in copies/deletions and recursive ownership/permission calls in `sync_tenants`; also inspect `sanitize_cron_logs` and `sanitize_cron_log_paths`. Text staging cannot represent deletion or ownership restoration. Add only the missing bounded primitive after inspecting existing file/payload recovery support, with its own regression and commit if necessary. Capture exact selected deletion and metadata state; refuse replacements from another owner or changed operator content. Distinguish site content from generated configuration. Never recursively restore a tenant home or replay ownership over an unverified tree. Test original absence, symlinks, operator replacement, partial permission/deletion failure and retained real log errors.

## P3.3c4g — Repositories and final metadata

Read `configure_sury_php_repo`, repository branches in `stack_upgrade`, `record_version` and their callers. Writes include key material, sources files, legacy repository deletion and version JSON. Use exact recorded file publication; preserve sticky package/data-format boundaries and never claim a sources-file rollback reverses an APT transaction. Version success metadata must follow all required verified work. Test failed download/source publication/APT, unexpected operator changes, failed version write and recovery classification without repeating package transactions automatically.

## P3.3c4h — Installer rendered-file publication

Read `_apply_document`, `_write_text`, `render_files`, `prepare_host`, `prepare_tls_assets`, `adjust_angie_modules`, checked package phases and cache bootstrap operation handling. Installer has atomic individual writes but still needs an explicitly scoped aggregate publication/recovery boundary. Retain the existing required package preflight and cache stopped-service/handoff contracts. Record only selected original/candidate managed paths; native validation and exact rollback must account for service startup, certificates, package changes and credentials separately. Test offline root exclusion, package failure before publication, invalid candidate, partial publication, operator edits and activation/recovery failure. Native full-host tests require an explicitly authorized disposable fixture; earlier cache-only tests do not certify this group.

## P3.3c4i — Installer scoped kernel activation

`installer.provision.host_services` still invokes optional global `sysctl --system` (#0099). Integrate its generated sysctl files with recorded current values, scoped checked writes/readback and recovery. Reuse the upgrader semantics; extracting a shared helper is appropriate only when both callers use it. Preserve whether optional tuning failure blocks installation or reports a degraded result explicitly; never print success for a failed required setting. Do not touch unrelated operator sysctl files. Keep session limits pending for future sessions. Test with fake sysctl and temporary files first. Live kernel mutation needs separate authorization and platform/recovery evidence.

## Completion rule

P3.3c4 remains open until every writer group has verified evidence or an explicit unresolved gate. P3.3d aggregate/autoupdate recovery must understand payload, configuration, ACL capability/runtime, maxmemory and kernel records; restoring file bytes alone cannot prove runtime restoration. Full-host, interruption and supported-platform proof remains Phase 8. This inventory does not authorize changes to client data or live kernel settings.
