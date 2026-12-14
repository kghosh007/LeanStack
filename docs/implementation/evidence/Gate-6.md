# Gate 6 · Complete agency site provisioning

## Installed qualification on 14 December 2026

The baseline was `85715e9`. The final candidate was `41fb987`, tree
`a557a372333d105b8013e830301111bdfb801661`. The guest used a disposable
overlay of the installed Ubuntu 24.04.5 amd64 image. The integration guard
checked the marker, guest identity and exclusion of the development host.
The image had three vCPUs, 10,178,096 KiB RAM, Linux 6.8.0-147, PHP 8.3.37,
WP-CLI 3.0.1, Angie 1.12.6, Valkey 7.2.14 and MariaDB 10.11.14.

The installer deployed the isolated payload and units under maintenance.
After a preliminary run, `deployment.install_file` published the final
candidate with before-images under the lease. Payload verification passed.
The installed and source SHA-256 prefixes matched.

| File | SHA-256 prefix |
| --- | --- |
| `lsctl` and `cpctl` | `37a11c82fee57fc8` |
| `profiles.py` | `652beed86a91f3f5` |
| `db.py` | `869c8145f061a7cd` |

## Two agency profiles

The private version 1 YAML used the [documented fields](../../../README.md#agency-profiles-coreconfigprofilesyaml).
Both installed profile reads returned identical bytes with Python site
packages enabled and disabled. Both CLI names gave identical redacted
`site:info DOMAIN --json` output for each site. The guest used four shared
workers, a 720 MiB shared FPM allowance and a 640 MiB warm-master limit.

The following values came from the live PHP-FPM socket, WordPress, the
registration, WP-CLI and HTTPS requests to the local origin. The probe ran
outside the document root as each tenant. PHP lint, the package and both
tenant FPM tests, and `angie -t` passed. Each tenant independently ran
`wp core verify-checksums` with its own path, version and `en_US` locale.
Both returned zero after provisioning.

| Check | Studio on review.example.test | Bulletin on brief.example.test |
| --- | --- | --- |
| WordPress core | 7.1.5 from the local master | 7.2 through WP-CLI |
| Active required plugin | Redis Object Cache 3.1.1 | Classic Editor 1.7.0 |
| Active required theme | Twenty Twenty-Five 1.5 | Twenty Twenty-Four 1.7 |
| Placement and pool cap | Dedicated, one reserved | Shared, two allowed, zero reserved |
| FPM UID and SAPI | 1004, fpm-fcgi | 1005, fpm-fcgi |
| PHP / WP normal / WP maximum | 192M / 64M / 128M | 160M / 80M / 144M |
| Timezone | Asia/Kolkata | UTC |
| WP_CACHE / external object cache | Off / on | On / off |
| Angie and registry cache flag | MISS then HIT, 1 | BYPASS twice, 0 |
| Debug / private log / display | On / on / off | Off / off / off |
| Verified option | `blog_public=0` | `default_comment_status=closed` |
| Welcome page | One draft, ID 4 | One draft, ID 4 in the other database |

An object written by one WP-CLI process was readable in the next process
only for Studio. A PHP warning reached Studio's mode 0600 private log and
stayed out of the response. The public debug log URL returned 403. Bulletin
had no debug file. Both configurations disabled display in PHP and WordPress.

The site roots were 0750. Each tenant owned its mode 0600 `wp-config.php`.
Each mode 0660 socket belonged to `www-data` and the tenant's private group.
MariaDB showed only global USAGE and the tenant database grant for each
login. Both Valkey users authenticated with separate key prefixes. Neither
ACL had wildcard access to all keys or channels.

Both CLI names refused `admin`, `administrator`, `root` and `wordpress`,
including mixed case. The eight calls left registry, passwd and group
checksums unchanged. Unix accounts, administrator names, database names,
database users, table prefixes and cache prefixes differed. All 22 generated
values were distinct across the two sites, covering the three passwords
and eight WordPress keys and salts per site. The scan found zero matches in
38 captures covering CLI output, redacted registration reads, FPM responses,
tenant and daemon logs and the boot journal. No credential values are retained here.

## Failure and recovery

1. A modified `wp-settings.php` in the local master made
   `cpctl site:create --domain=review.example.test --profile=studio --site-config=/root/gate6/checked.yaml --acme-staging`
   exit 1 at checksum verification. Restoring the master and running
   `lsctl wp:create --domain=review.example.test` reused the original account.
   Earlier testing exposed a rollback that discarded the staging witness
   while the home still belonged to root. Commit `7052e5c` corrected it.
2. The other profile used `cpctl site:create --domain=brief.example.test --profile=bulletin --site-config=/root/gate6/checked.yaml --acme-staging`.
   A guest wrapper failed the required plugin readback with exit 43 and the
   required option write with exit 41 on separate attempts. Each left no
   registration or live vhost. The next invocation retained the account name.
3. After the actual tenant WP-CLI page insert succeeded, the wrapper sent
   SIGKILL to the creating CLI. Exit 137 left a private activation checkpoint
   marked `issued`, one draft in MariaDB, a staged vhost and no registration.
   The wrapper checked the tenant, memory ceiling and 60-second runtime limit.
4. Editing the profile changed core, memory and actions. A conflicting
   `--profile=studio` retry failed without changing the registry. Changing the
   draft title through tenant WP-CLI also blocked a domain-only retry. No
   second insert occurred. After the original title was restored,
   `lsctl wp:create --domain=brief.example.test` confirmed the same SQL row
   and registered the original plan. The receipt retained ID 4 with
   `verify_only`. The insert count stayed at one for this site and the
   pending account table was empty.
5. A separate `latest` request without a local master reserved 7.2. A guest
   wrapper kept the original systemd unit settings and substituted a 95-second
   sleep for the `close_comments` write. The unit ran under the tenant UID with
   a 301,989,888-byte ceiling. Systemd stopped it at 60 seconds with result
   `timeout`. No registration or route was published. The domain-only retry
   used 7.2 even after the 7.1.5 master returned. The action passed and the
   pending table was empty.
6. All 765 sampled requests to the neighboring HTTPS origin returned 200.
   The preliminary and final create and recovery windows accounted for 553
   samples and the timeout window for 212. All six sites served HTTP 200 on
   final inspection. The tests used staging ACME and local origin requests
   with certificate verification disabled.

## Source checks

An isolated checkout of `41fb987` used the pinned development environment.
The first full run placed the checkout beneath the temporary directory.
That invalidated a test that requires the source directory to be outside
the fixture root. With a separate protected sibling `TMPDIR`, all 48
locking tests passed and full discovery returned the following counts.

| Check | Result |
| --- | --- |
| LeanStack Engineering 1.1.0 discovery | 1,091 run, 1,072 passed, 19 skipped, zero failures or errors |
| `bash devtools/check-changes.sh 85715e9` | 52 production callable contracts complete, Ruff and strict mypy passed |
| Changed declarations against `85715e9` | 17 complete |
| `bash tests/run_tests.sh` | 100/100 across ten pillars |
| `git diff --check 85715e9 HEAD` | Passed |

The disposable overlays were stopped after verification. The second guest
waited on unattended upgrades during shutdown. The private QEMU monitor
closed that overlay after the final sync. The base images were untouched.

## Qualification limits

The core check uses the official en_US MD5 file manifest over HTTPS, including
bundled content. It requires WordPress.org metadata access even when the
master is local. This is a creation-time check. Installed plugin and theme
versions are observations. The profiles require activation by slug.
The one-shot action never repeats an uncertain insert. If the draft is
missing, duplicated or changed, the operator must reconcile it before
registration. The guest covered private PHP masters on Ubuntu 24.04 amd64.
The wider platform, upgrade and performance matrix remains in Gate 7.
