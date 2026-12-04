# Engineering standards

## Declare and validate

Document the purpose of every named function and method. Declare each input and the result. Describe units, bounds, empty values, ownership, side effects and exceptions when they affect a caller. Comments explain non-obvious decisions. A checked type describes the internal interface. Parse untrusted JSON, CLI values, SQLite rows, subprocess output and WordPress requests at the boundary. Validate shape, range and cross-field constraints before constructing domain values. In Python reject booleans when a positive integer count is required.

Python uses strict mypy at the supported minimum Python target. Avoid implicit optional values, untyped containers and unchecked casts. A suppression needs a narrow error code, reason and regression check. Constructors declare None, generators declare the iterator/yield contract and async functions annotate the awaited result. The class supplies bound self/cls types. Review overridden methods and dynamic callers before narrowing a signature. Static checking cannot establish exception freedom.

PHP uses supported native declarations and PHPDoc for WordPress callbacks, array shapes and failure behavior. JavaScript uses JSDoc with @param {Type} and @returns {Type}, with checkJs on adopted scopes. Bash uses an adjacent purpose comment and separate Args:, Stdout: and Returns: lines describing positional formats, streamed data and exit codes. Write “none” for an empty interface. A structural record proves declarations exist; tests establish their meaning. Anonymous closures, generated code, and embedded languages require review of their containing entry point.

## Preserve state through failure

Classify invalid input, contention, transient failures and invariant violations. Catch failures where the function can recover or preserve actionable context. Keep causal exceptions or exit codes and redact sensitive values. Bound waits and retries, and retry only operations with a demonstrated replay contract. Preserve recovery evidence if rollback fails.

For host mutations establish the maintenance owner before reading decision state. Specify the commit point, ownership, cleanup, the state after interruption and retry behavior. Exercise partial writes, failed validation or reload and concurrent callers where relevant. Verify another tenant retains data and access. Use existing transaction and recovery helpers. A filesystem rename cannot commit a separate database transaction.

## Measure the actual constraint

Start with removing work, preventing duplicate reads and bounding memory. Preserve isolation and durability when comparing candidates. Specify runtime, data size, workload, warm/cold state and measurement boundaries. Measure equivalent outputs and relevant costs such as peak process RSS, worker PSS, disk headroom, writes, reloads, wall time and request latency. Report sample counts and noise. A synthetic result establishes its fixture only. Move a measured hot path into safe Rust when the end-to-end gain or required ownership guarantee justifies the build, packaging and compatibility cost.
