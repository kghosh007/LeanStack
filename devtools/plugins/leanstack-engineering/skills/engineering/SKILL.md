---
name: engineering
description: Develop or review LeanStack changes with source-level types, callable documentation, failure contracts and measured resource costs. Use for shared engineering rules and evidence lookup.
---

# LeanStack engineering

1. Name the caller, required outcome and smallest check that would fail today. For performance work, name the constrained resource and comparison workload.
2. Determine whether the work can be removed. Check installed commands, cp compatibility aliases, package manifests, systemd units, hooks, migrations and backup readers. Prefer an existing LeanStack implementation, then the standard library or native service. Introduce a dependency only for a demonstrated gap.
3. Query CodeGraph for the symbol and callers once. Index the returned excerpt in context-mode and retrieve it for follow-up questions. Use rg or git grep for extensionless scripts, templates, hooks and exact strings. Record the worktree and source generation. ProjectMem supplies historical decisions and attempts. RTK can shorten logs; retain raw exit codes, counts and the first relevant failure. Tokless doctor describes wiring; a direct probe establishes current availability.
4. Keep types in signatures and purpose in docstrings or adjacent comments. Write units, valid input, output meaning, effects, ownership and actionable failures once at their source. Document private and nested named functions as well as public ones. Use the [standards](references/standards.md) for language conventions and operational guarantees.
5. Read matches from the contract catalog before reopening source. On an edit refresh the relevant records. For a missing branch, get only the missing source range. Keep credentials, dumps and tenant data out of indexes and receipts.
6. Verify the installed entry point, expected failure state and resource cost. Record the change once using the [work record](references/work-record.json). Link test evidence and ProjectMem events. Record unresolved cases explicitly.

Use the [verification skill](../verification/SKILL.md) for tooling, the [recovery skill](../recovery/SKILL.md) for host mutations, the [tenant skill](../tenants/SKILL.md) for WordPress and the [website skill](../website/SKILL.md) for site assets. The [source map](references/sources.md) names the project-owned contracts.
