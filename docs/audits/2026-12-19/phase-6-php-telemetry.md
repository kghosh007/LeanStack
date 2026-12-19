# Engineering repair phase 6 · PHP templates and telemetry

Commit `cb5b58e8558ee22870ca2116e42b542b42d8113e` closes **75 of 75** Phase 6 findings.
LeanStack Engineering 1.1.0 reproduced the [ledger](findings.csv) at
`8ba66bc` by path, line, tool, qualified name and missing fields. The six
files matched the original audit at `33c14b7`. All 99 original callable
names remain. The two new private SMTP helpers also passed.

| PHP source | Findings closed | Current contracts | Incomplete |
| --- | ---: | ---: | ---: |
| [Cron](../../../core/templates/leanstack-cron.php.tpl) | 30 | 50 | 0 |
| [APCu](../../../core/templates/leanstack-apcu.php.tpl) | 26 | 26 | 0 |
| [SSI and nonces](../../../core/templates/leanstack-holepunch.php.tpl) | 7 | 7 | 0 |
| [SMTP](../../../core/templates/leanstack-smtp.php.tpl) | 7 | 11 | 0 |
| [Shield](../../../core/templates/leanstack-shield.php.tpl) | 2 | 2 | 0 |
| [Telemetry](../../../site/api/telemetry/index.php) | 3 | 5 | 0 |
| Total | 75 | 101 | 0 |

## Publication and upgrades

The remapped [creation fixture](../../../tests/integration/phase5_rollout.py)
ran the public CLI in a private tree. Its seven MU plugins matched their
templates byte for byte. Four also matched `deployment.cron_sources`.
The CLI rendered `wp-config.php` with synthetic values. Those eight files
and both telemetry entry points passed PHP 8.3.6 and 8.5.4 syntax checks.
All 116 named contracts across the ten files passed.

The host updater accepted each of the five exact predecessor templates
from `8ba66bc` without a prior receipt. One extra byte in each case
stopped the entire host publication before any template or receipt changed.
A second successful pass left file metadata unchanged. The managed tenant
rollout upgraded cron and SSI, refused individual edits to either, and
preserved the other plugins. [Bridge inventory](../../../tests/test_bridge_retirement.py)
checks all seven current digests. In a separate probe it recognized all
32 combinations of old and new versions of the five changed plugins
and reported each edited sibling for review. These checks distinguish host template provenance from the separate
optional-plugin copy step during tenant reconciliation.

## WordPress and storage

- WordPress 7.2 used a temporary MariaDB 11.8.6 instance with networking
  disabled. The [14 cron cases](../../../tests/test_reliability_cron.py)
  and [nonce fixture](../../../tests/integration/wordpress-nonce.php)
  passed with both PHP versions. They cover original occurrence identity,
  a single recurring successor, lost acknowledgements, termination before
  and after callback entry, bounded retries and review, action-specific
  nonces and HTTP 410 for the retired generic nonce endpoint.
- Nine PHP 8.3 processes exercised WordPress cron against two disposable
  databases. A failed recurring callback required review while its peer
  completed. A normal run left the failure pending. An explicit retry
  succeeded and the same token then returned stale. Each site retained
  one successor at its original time and one successful execution of
  each fixture hook.
- Two disposable WordPress databases and separate PHP-FPM 8.3.6 pools
  shared one FPM master. Angie 1.12.7 and FPM passed configuration checks
  and served requests on private Unix sockets. Each site rejected a
  nonadministrator, the wrong nonce action and a nonce for another host
  with 403. A valid administrator nonce reached the policy check and the
  deliberately incomplete form returned 400. No settings were submitted
  to Gatekeeper. Session cookies received Secure, HttpOnly and SameSite=Lax.
  An explicit SameSite=Strict cookie retained its setting.
- Both sites stored different values under identical fragment, transient
  and network transient names. Flushing one site left all three entries
  readable on its neighbor. The [PHP fixture](../../../tests/integration/tenant-php.php)
  also checks disabled APCu, falsey hits, earlier filters and exclusion of
  cron from cached options. A global disablement takes precedence over
  the CLI enablement flag.
- Each PHP version passed 13 mail scenarios using the WordPress PHPMailer
  hook. Environment, constant, JSON and option settings retained their
  precedence. The absent and disabled cases selected native mail. Invalid
  ports, TLS modes, multiline credentials, malformed host or auth values,
  bad sender addresses and broken JSON stopped mail and preserved the
  previous relay. Empty environment fields retained TLS and port 587.
  The relay writer stages a complete mode 0600 file and refuses symlinks.
  A malformed selected source blocks sending until corrected. No external
  delivery was attempted.
- [HTTP telemetry tests](../../../tests/test_website_telemetry.py)
  passed with and without SQLite on both PHP versions. Four JSON workers
  retained 48 accepted events. SQLite retained 17 through two workers.
  Damaged JSON and an aborted SQL insert returned 503 and preserved prior
  data. Both stores rejected incorrect and malformed authorization on
  reads and deletes. Authenticated requests verified the masked loopback
  address, event readback and an empty store after deletion.

## Verification and limits

The changed-source check passed Ruff, strict mypy and 172 callable
contracts. KG WP Engine 5.0.0 passed strict indexing on the five deployed
plugins. Its AST check reported zero errors and 35 warnings about PHP
error suppression, including guarded file operations. The check establishes
declaration coverage and these fixture results. It does not establish
whole-program PHP type safety.

All **252 focused tests** passed. Full discovery in the project
checkout passed **1,237 of 1,237 tests**, with zero skips,
errors or failures. All ten engineering pillars passed **100/100**.
The twelve implementation and test files matched the verified checksums.
An earlier clone under `TMPDIR` made the lock test treat its source
directory as an allowed fixture. The rerun separated the checkout and
temporary storage without changing the test or the guard.

The native checks used private, extracted Ubuntu 24.04 amd64 PHP and
Angie binaries on the Ubuntu 26.04 workstation. No release host was
upgraded. The [original audit](REPORT.md) and frozen benchmark are unchanged.
Phases 1–6 close **816 of 1,036 findings (78.8%)**. The remaining 220
are 36 catalog and 184 strict JavaScript diagnostics in four files still
identical to `33c14b7`. Keep release on hold through Phase 7, the final
audit, hosted CI and installed release review.

## Repeat the repository checks

Use a disposable WordPress installation and private, short, disk-backed
scratch under a trusted parent. Set `LEANSTACK_WORDPRESS_CORE` to the
WordPress tree, `LEANSTACK_WP_TEST_SITE` to the disposable site,
`LEANSTACK_TEST_PHP` to its PHP CLI and `LEANSTACK_MARIADB_BASEDIR`
to the extracted server prefix containing `bin` and `sbin`. Enable
APCu and SQLite in the CLI installation for the native cases.

```bash
. ./devtools/.venv/bin/activate
umask 022
export TMPDIR="$(mktemp -d "$HOME/.ls.XXXXXX")"
export PYTHONPATH="$PWD" MYPYPATH="$PWD/core/lib"
plugin=devtools/plugins/leanstack-engineering
bash devtools/check-changes.sh 8ba66bc
python "$plugin/scripts/catalog.py" --cache-dir "$TMPDIR/catalog" --language php --check --summary \
    core/templates/leanstack-{apcu,cron,holepunch,shield,smtp}.php.tpl site/api/telemetry/index.php
for suite in reliability_cron reliability_config bridge_retirement reliability_template_publication \
    website_telemetry cache_invalidation cli_and_templates tuning
do
    PYTHONPATH="$PWD:$PWD/core/lib" setsid -w python "$plugin/scripts/verify.py" unittest tests \
        --pattern "test_${suite}.py" --strict-skips
done
setsid -w python "$plugin/scripts/verify.py" unittest tests --pattern 'test_*.py' --strict-skips
setsid -w bash tests/run_tests.sh
git diff --check 8ba66bc
```
