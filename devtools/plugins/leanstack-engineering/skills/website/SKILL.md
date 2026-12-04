---
name: website
description: Develop LeanStack's public HTML, JavaScript, Tailwind stylesheet and PHP telemetry endpoint.
---

# Public website

Apply the [shared standards](../engineering/references/standards.md). Trace the changed entry point through the shipped HTML, vanilla JavaScript or PHP endpoint. Use the npm lockfile and the package's build:css script for CSS changes. Check the generated stylesheet diff and exercise the affected browser path. Use browser evidence for interactions and responsive layout.

Document named JavaScript functions with JSDoc and PHP functions with native types or PHPDoc. Use the catalog on standalone JS/PHP sources and native syntax checks on the files actually served. For telemetry changes use synthetic events and temporary storage. Exercise SQLite and the JSON fallback when the changed code affects both. Capture the result without real visitor data.
