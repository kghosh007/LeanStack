# Engineering standards

## Declare and validate

Document the purpose of every named function and method. Declare each input and the result. Describe units, bounds, empty values, ownership, side effects and exceptions when they affect a caller. Comments explain non-obvious decisions. A checked type describes the internal interface. Parse untrusted JSON, CLI values, SQLite rows, subprocess output and WordPress requests at the boundary. Validate shape, range and cross-field constraints before constructing domain values. In Python reject booleans when a positive integer count is required.

Python uses strict mypy at the supported minimum Python target. Avoid implicit optional values, untyped containers and unchecked casts. A suppression needs a narrow error code, reason and regression check. Constructors declare None, generators declare the iterator/yield contract and async functions annotate the awaited result. The class supplies bound self/cls types. Review overridden methods and dynamic callers before narrowing a signature. Static checking cannot establish exception freedom.

PHP uses supported native declarations and PHPDoc for WordPress callbacks, array shapes and failure behavior. JavaScript uses JSDoc with @param {Type} and @returns {Type}, with checkJs on adopted scopes. Bash uses an adjacent purpose comment and separate Args:, Stdout: and Returns: lines describing positional formats, streamed data and exit codes. Write “none” for an empty interface. A structural record proves declarations exist; tests establish their meaning. Anonymous closures, generated code, and embedded languages require review of their containing entry point.

### Production Python source contract

Place a purpose sentence and four nonempty single-line fields in the docstring or in consecutive `# ` comments immediately above the declaration or its decorators. The two forms can be combined. A source comment adds no function docstring object at runtime. Keep data types in the signature. Name each explicit parameter in `Args` and describe its meaning, units and bounds. Describe the return value, including units or `None`. Use `Args: None.` for a parameterless callable. State effects, ownership and recoverable errors where applicable.

```python
# Convert an admitted worker count to its byte reservation.
# Why: Admission compares all pool reservations in bytes.
# Args: workers is the validated count and bytes_per_worker is the validated per-worker limit.
# How: Multiply the count by one worker's byte limit.
# Returns: Total reserved bytes, including zero for an empty pool.
def reserved_bytes(workers: int, bytes_per_worker: int) -> int:
    return workers * bytes_per_worker
```

Use strict mypy at the supported minimum Python version and run the pinned Ruff configuration over every touched production Python file. A check passes with zero diagnostics. Validate untrusted inputs before assigning domain types. Treat a cast or a suppression as a review point requiring evidence. Read the docs against implementation and tests to verify their meaning. Test modules, fixtures under test directories and plugin tests are exempt from documentation, typing and lint requirements. They still parse and execute in the relevant suite.

## Preserve state through failure

Classify invalid input, contention, transient failures and invariant violations. Catch failures where the function can recover or preserve actionable context. Keep causal exceptions or exit codes and redact sensitive values. Bound waits and retries, and retry only operations with a demonstrated replay contract. Preserve recovery evidence if rollback fails.

For host mutations establish the maintenance owner before reading decision state. Specify the commit point, ownership, cleanup, the state after interruption and retry behavior. Exercise partial writes, failed validation or reload and concurrent callers where relevant. Verify another tenant retains data and access. Use existing transaction and recovery helpers. A filesystem rename cannot commit a separate database transaction.

## Measure the actual constraint

For each changed hot path, state the maximum supported input and the largest simultaneously live buffer or collection. Stream or batch growing input, bound queues and caches, and scope files, connections, locks and subprocesses to an owner with deterministic cleanup. Test cancellation or failure where resources can survive the operation. Prefer safe Rust for a component whose contract requires compiler-enforced ownership or whose Python path misses an agreed budget. Verify the integration and packaging cost before switching.

Measure using a fixed fixture, identical correctness checks, the same machine, and the same cold or warm state. Record baseline and candidate samples with both maxima and the source of each limit. To claim Rust-level performance, run an optimized Rust reference with equivalent input, output, error handling and durability. Compare both elapsed time and peak memory using an agreed tolerance. Without that comparison, report the observed budget result and leave parity open.

Keep developer tools in the development environment. For any change that adds a production dependency, process, cache, worker or timer, measure the idle cost, steady-state cost and growth under repeated work. Measure process groups or services with cgroup memory and worker PSS where appropriate. The bootstrap can retain a source checkout on disk. Count those bytes separately from installed tools and running memory.

Start with removing work, preventing duplicate reads and bounding memory. Preserve isolation and durability when comparing candidates. Specify runtime, data size, workload, warm/cold state and measurement boundaries. Measure equivalent outputs and relevant costs such as peak process RSS, worker PSS, disk headroom, writes, reloads, wall time and request latency. Report sample counts and noise. A synthetic result establishes its fixture only. Move a measured hot path into safe Rust when the end-to-end gain or required ownership guarantee justifies the build, packaging and compatibility cost.
