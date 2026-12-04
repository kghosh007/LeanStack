---
name: tenants
description: Change or verify LeanStack WordPress tenants, PHP-FPM pools, Valkey ACLs, MariaDB ownership, cache purge and must-use plugins.
---

# Tenant and WordPress work

Apply the [shared standards](../engineering/references/standards.md). Follow the selected profile through lsctl, template rendering, deployment and WordPress hooks. Inspect installed permissions, pool UID and socket ownership, tenant DB grants and Valkey key/channel ACLs. Preserve the registry, public hook signatures and capability/nonce checks. Check the legacy cpctl path when behavior changes there.

Run WP-CLI in the correct tenant context. Reuse available WordPress plugin-development and WP-CLI guidance on the relevant step. Render changed PHP, validate it with the target PHP CLI and check the FPM and Angie configuration in the scoped lab. Exercise the intended operation, its failure path and an unaffected tenant. Record actual versions and runtime evidence. For performance questions compare worker PSS and host headroom against the active admission policy.
