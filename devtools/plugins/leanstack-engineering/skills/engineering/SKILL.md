---
name: engineering
description: Develop or review LeanStack changes with source-level types, callable documentation, failure contracts and measured resource costs. Use for shared engineering rules and evidence lookup.
---

# LeanStack engineering

1. Name the caller, required outcome and smallest check that would fail today. For performance work, name the constrained resource and comparison workload.
2. Determine whether the work can be removed. Check installed commands, cp compatibility aliases, package manifests, systemd units, hooks, migrations and backup readers. Prefer an existing LeanStack implementation, then the standard library or native service. Introduce a dependency only for a demonstrated gap.
3. Query CodeGraph for the symbol and callers once. Index the returned excerpt in context-mode and retrieve it for follow-up questions. Use rg or git grep for extensionless scripts, templates, hooks and exact strings. Record the worktree and source generation. ProjectMem supplies historical decisions and attempts. RTK can shorten logs; retain raw exit codes, counts and the first relevant failure. Tokless doctor describes wiring; a direct probe establishes current availability.
4. For production Python, type every input and return value, including private and nested functions. Document what the callable does, why it exists, its inputs, process and output using the [source contract](references/standards.md). Run whole-file strict mypy and Ruff. In tests, write the fixture and assertions directly. Add explanations only where they help the reader understand the case.
5. Read matches from the contract catalog before reopening source. On an edit refresh the relevant records. For a missing branch, get only the missing source range. Keep credentials, dumps and tenant data out of indexes and receipts.
6. For performance or memory changes, verify the real entry point against explicit elapsed-time and peak-memory limits. Compare equivalent outputs on the same workload. A Rust-parity claim requires a measured optimized Rust reference. Record the evidence and any remaining gaps in the [work record](references/work-record.json).

Use the [verification skill](../verification/SKILL.md) for tooling, the [recovery skill](../recovery/SKILL.md) for host mutations, the [tenant skill](../tenants/SKILL.md) for WordPress and the [website skill](../website/SKILL.md) for site assets. The [source map](references/sources.md) names the project-owned contracts.
