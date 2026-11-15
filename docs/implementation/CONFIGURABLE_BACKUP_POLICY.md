# Configurable recovery policy for the open-source edition

Confirmed by the project owner: 15 November 2026.
This policy supersedes the earlier unaccepted retention/destination suggestions in the decision guide. It defines product defaults and options, not a claim that the current implementation meets them.

## Recovery targets

- Standard WordPress profile: recommended DB and mutable-file RPO of one hour.
- Optional low-change/daily profile: recommend a 24-hour backup-based RPO, with its larger loss window displayed explicitly. Choosing daily backups cannot retain a one-hour achieved-RPO claim.
- Optional commerce profile: recommended DB RPO of 5–15 minutes. Use five minutes as the conservative test target when that profile is selected, with PITR/log shipping; related files need their own compatible checkpoint policy.
- Control SQLite and managed configuration: capture before/after managed changes, with a daily backstop.
- Recommended RTO: one hour for a selected tenant; four hours for full-host restoration. These are configurable goals; full-host timing includes provisioning, transfer, restore, verification and routing dependencies.
- Do not promise zero data loss or guaranteed recovery duration. Report selected targets alongside the actual age of verified recovery points, restore evidence and any missed target.

Operators may configure targets and choose profiles. Validate combinations: a shorter requested RPO cannot be claimed achievable from a longer backup interval plus delivery lag. Keep the recommended targets distinct from measured performance and contractual promises.

PITR is optional. Recommend it for tighter commerce DB targets; compare it with consistent hourly backups for normal hosting. Durable commit settings, logs and off-host shipping have separate costs. Do not enable binlogs globally merely because a provider was configured. Allow explicit operator policy, and display backup-only limitations when PITR is disabled.

## Retention

The project owner's core policy is:

| Backup mode | Default | Allowed policy and meaning |
|---|---|---|
| Daily | Seven days | Minimum three days; seven days is the recommended default. A daily maximum was not specified, so do not invent a seven-day hard maximum. Longer client-managed histories can be supplied by backup plugins. |
| Hourly | Three days | Minimum three days and maximum three days for this core mode: a 72-hour window. Do not silently add older weekly/monthly tiers. |
| PITR logs | Derived from selected recoverable window | Retain a compatible base backup and every required segment for the advertised window. Do not independently delete a seven-day/three-day log file by age without checking dependencies. |

Three days means a time window, not merely three successful files. An hourly mode typically needs about 72 checkpoints, plus any older anchor required to restore the boundary; failed or skipped captures reduce coverage. Report actual coverage during startup and after gaps.

Retention pruning is scoped by policy owner, tenant, provider and recovery chain. It must not delete unrelated client plugin backups, another tenant's objects or another provider's prefix. A provider's own deletion/version history does not count unless recovery through it is supported and tested.

Protect the last verified recovery point, an active restore and unresolved incidents even if that temporarily exceeds the configured window. Report the exception and storage pressure; do not mark retention as satisfied by deleting the only usable backup. Conversely, do not keep optional weekly/monthly history silently.

Changing hourly/daily policy must preview the effective window and deletion set. Preserve the last good set until the new mode has a usable point; never prune immediately merely because a timer or retention value changed.

The minimum-three-day and hourly-maximum constraints are explicit current product requirements. Other values remain configurable; recommendations must not become hidden hard-coded limits.

## Storage providers

Initial required provider options:

1. S3-compatible storage with configurable endpoint, region, bucket and prefix. Include Cloudflare R2 and Backblaze B2's S3-compatible endpoint, plus other compatible providers.
2. Dropbox.
3. Google Drive.
4. OneDrive.

Future cost-efficient API/OAuth providers must fit the same focused transfer contract without rewriting backup capture, scheduling, retention or restore. Multiple requested providers now justify a small shared contract. Do not build an arbitrary provider framework or bespoke SDK for each when a maintained transfer client already covers the required behavior.

During P7.1b, evaluate an established tool/library such as rclone against the actual requirements: headless OAuth, refresh/revocation, resumable uploads, stream/file size limits, checksum semantics, noninteractive errors, supported endpoints, packaging and memory use. Reuse it if suitable. If unsuitable, document the specific gap and add the smallest adapter needed. Tool choice is not settled by this document.

Provider support is a product capability; an actual remote account/destination is chosen separately for each installation. Do not require this project owner to choose one production provider before source development.

Completion contract for every provider:

- Upload under a unique incomplete set identity. Publish the manifest/completion marker last. A cloud drive need not have atomic rename; consumers must ignore incomplete sets.
- Preserve artifact hashes. Use a documented remote checksum contract where equivalent; otherwise download and verify bytes before claiming verified round-trip integrity. Do not assume S3 ETag is always MD5 or that every drive exposes SHA-256.
- Support listing, explicit selection, download, verification and owner-scoped retention deletion as well as upload.
- Handle quotas, throttling, timeouts, partial/multipart upload, expired/revoked authorization, refresh failure, interruption and retry without false success or duplicate complete sets.
- A failed/unknown listing must never be interpreted as an empty remote and trigger deletion.
- Keep credentials/tokens out of Git, manifests, public status and logs. Resolve interactive consent through a supported headless flow when necessary; never ask for account passwords.
- Test each advertised backend independently. Passing an S3 emulator is not live evidence for R2/B2; one drive backend passing is not evidence for the others.

## Variable deployments and future controls

Do not assume one site count, host count or CPU/RAM/disk configuration. Offer configurable resource/concurrency/bandwidth controls with bounded defaults, calibrate on the actual host and expose capacity refusal reasons. Use deterministic small/large/mixed fixtures and publish the conditions of benchmarks.

Core host configuration and CLI come first. A later MU-plugin interface can expose tenant-scoped backup mode, retention and destination references within operator permissions and quota. It must call the same validated policy and job/status API, not duplicate capture or cron logic. Do not ship that UI as an incidental reliability fix.

Client backup plugins remain independent. Their data, destinations and retention are outside core pruning unless explicitly adopted. Avoid duplicate schedules by showing which mechanism owns each job; never disable a plugin backup silently.

An actual installation still supplies its account access, selected destination, storage constraints and recovery operator. Those are deployment/test inputs, not blockers for implementing a configurable open-source system.
