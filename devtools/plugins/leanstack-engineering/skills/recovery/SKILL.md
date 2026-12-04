---
name: recovery
description: Handle LeanStack installer, upgrade, backup, restore, locking and rollback changes. Use when host state can change across processes or retries.
---

# Installer and recovery

Apply the [shared standards](../engineering/references/standards.md). Trace the operator command through bootstrap, installer or upgrade to the deployment manifest and installed handler. Check legacy aliases. Establish the maintenance lock before reading shared state that controls mutation. Read the current lock and managed-writer inventories in the [source map](../engineering/references/sources.md).

Identify the exact system, tenant, artifacts and ownership. Verify capacity and the current backup manifest before mutation. Preserve legacy gzip readers and existing supported database journal modes. Track phase, committed artifacts and recovery evidence. Confirm failure propagation, restart behavior and another tenant's state. Use temporary roots and injected command outcomes for focused tests. Use the real installer, systemd or restore only in the authorized guarded fixture. Record what persisted and whether a retry completed.
