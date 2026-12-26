"""Checked local payload deployment shared by installation and upgrade."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import re
import tempfile
from dataclasses import dataclass
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from maintenance import MaintenanceLock
    from recovery import ConfigurationRecord, ConfigTransaction, FileSignature, LinkSignature, OtherEntry, ManagerObservation, NativeBase, NativeInputs, NativeNode


HELPERS = ("db.py", "profiles.py", "maintenance.py", "maintenance.sh", "needrestart.sh", "needrestart.conf", "deployment.py", "backup.py", "storage.py", "pitr_worker.py", "pitr_chain.py",
           "recovery.py", "valkey.py", "capacity.py", "db_policy.py", "mariadb_runtime.py", "cron.py", "tenant_config.py", "log_rotation.py", "crowdsec.py", "health.py",
           "management.py", "fleet.py", "fleet_transport.py", "bridge_retirement.py", "tenant_file.py", "angie_tls.py", "tenant_grants.py", "php_extensions.py", "php_pool.py",
           "tenant_permissions.py", "shared_php.py", "tenant_fpm.py", "tenant_retirement.py", "tenant_resize.py", "tenant_switch.py", "tenant_promotion.py", "php_switch.py", "package_drain.py", "placement_migration.py")
COMMANDS = ("lsctl", "ls-upgrade", "ls-gatekeeper", "ls-nginx-linter", "ls-cron-queue",
            "ls-cf-sync", "ls-watcher", "ls-autoupdate", "ls-db-tune", "ls-valkey-sockets")
BACKGROUND_UNITS = ("cp-cron.timer", "cp-cf-sync.timer", "ls-gatekeeper.service",
                    "ls-watcher.timer", "ls-autoupdate.timer")
REQUIRED_UNITS = (*BACKGROUND_UNITS, "cp-cron.service", "cp-cf-sync.service",
                  "ls-watcher.service", "ls-autoupdate.service")
SHARED_MASTER_UNIT = "ls-shared-fpm@.service"
# Shipped units on hosts without a provenance receipt (efca226 and bb4e9b4).
LEGACY_UNIT_DIGESTS = {
    "cp-cron.service": "d93d7d2b3fb85b813c0a439cda361696dcca4bcf7d46e3b4d4be55da8882bd58",
    "cp-cron.timer": "a2e271725eed489e56a92b712de3b3222117db870afd6387949f5eadf8c163bb",
    "ls-watcher.timer": "92d93884f23a282a9a465e1978043386b4d0cbfd651b5d14604593532772882d",
    "ls-watcher.service": "ac9c54839070b171d651aa9c26dc6c5bc7566bd7cea22226211e37701fb043c2",
    "ls-autoupdate.service": "e8f858a33c1bd898129398d36a04562b236f53ca8baf3e30d5a8cc1730901302",
    "cp-cf-sync.service": "554eb8022161fdffbed367d74166b027c3b87122d7d367537ec7259146214d95",
}
UNIT_ALIASES = {"cp-gatekeeper.service": "ls-gatekeeper.service",
                "ls-cron.service": "cp-cron.service", "ls-cron.timer": "cp-cron.timer"}

# Static Angie readiness only; PHP, database and tenant health need separate checks.
ANGIE_READINESS_CONF = '''# Reserve loopback TCP port 9089 for LeanStack readiness.
server {
    listen 127.0.0.1:9089;
    server_name _;
    access_log off;
    default_type text/plain;
    location = /__leanstack_ready {
        add_header Cache-Control "no-store" always;
        return 200 "leanstack-angie-ready\\n";
    }
    location / { return 444; }
}
'''

_CRON_BLOCK = '    location = /wp-cron.php { return 403; }\n'
_CRON_ROUTE = re.compile(r'wp(?:-|\\-|\[-\])cron\b', re.I)
_CRON_TRIGGER = re.compile(r'\bwp-cron\.php\b|\bwp\b[^\n;|]*\bcron\s+event\s+run\b', re.I)
LEGACY_BRIDGE = 'leanstack-bridge.php'
MANAGED_SITE_PLUGINS = ('leanstack-cron.php', 'leanstack-holepunch.php', 'leanstack-page-cache.php', 'leanstack-settings.php')
# Reviewed host templates accepted by the cron and site-settings rollout.
CRON_LEGACY_TEMPLATES = {
    'leanstack-page-cache.php.tpl': '135b89d6cc62acf7d9dfd4536e0858b53dc59e04e2cc1dde46ebd97ff4105dfc',
    'leanstack-bridge.php.tpl': '0a14ac5045636fdb17c3e9f4c1c319059c64478af6d4d61c32f5175d6533a5e1',
    'vhost.conf.tpl': '93faf6e0663096a553c664b2890917f111b6b32a76c8fbdd72025a245294fc16',
}
SETTINGS_LEGACY_TEMPLATES = {
    'leanstack-settings.php.tpl': '2cf66b1ce8c2605d4edfb6107c3865ea413ade54e6f54dc02e1852cfe201f813',
    'leanstack-bridge.php.tpl': '1ca48c47658d953e0bee19b5beaa0543a2f9545e43a30bdec05fde8b22537846',
    'leanstack-holepunch.php.tpl': '548d881be2f317ecc9be9d7d4a360f1299b97b453f43242c80b92d027b76842e',
    'leanstack-page-cache.php.tpl': 'a2e760bffb1386760a19e489b238c577f9dd49dafa1a79a1c53c9fcdd782d8f0',
    'vhost.conf.tpl': 'b97b2d55f33405068bfd2afb8d829221e8752585c7bed8e61e92a0f54981671e',
    'pool.conf.tpl': 'fc6b7b85279e67690614bfb41710212033a9d0d14a6cf59fcef3337a734bcdcd',
}
# Exact MU templates at 8ba66bc, before the PHP contract repairs.
PHP_LEGACY_TEMPLATES = {
    'leanstack-apcu.php.tpl': '7559c070fcd9b60ec170092ffbc7936409eb49cfe92946c875e8a5f9252b8c2c',
    'leanstack-cron.php.tpl': 'f0a394e85b6670c81d68e5c9b7bce1ad37a82c8f365ef04c09df4ac0dcb0cf2e',
    'leanstack-holepunch.php.tpl': '978ba0ddd21679f78f80132d4f584d9acffb4bee3ca49a26b8259d0af6680c78',
    'leanstack-shield.php.tpl': '39a64f3ea22abbdd171ffe9ca1588d5a26a8aee1a67b3604cb9d20b1aecceb97',
    'leanstack-smtp.php.tpl': '7a7f9c1562173801f918d7635663ace3d0bad1d5534788be36c74994a251b5a1',
}
# The privacy-aware page-cache generation predates the receipt-group identity fallback.
PRIVATE_ORDER_CACHE_TEMPLATE = '7aadc42d167ba5cd9536506b15ec16225f48bbdbf0c1b13a0d92ccf9d70f10e3'
# These shipped generations may be recognized even when the prior host has no receipt.
LEGACY_BRIDGE_DIGESTS = frozenset((
    CRON_LEGACY_TEMPLATES[LEGACY_BRIDGE + '.tpl'],
    SETTINGS_LEGACY_TEMPLATES[LEGACY_BRIDGE + '.tpl'],
    'c08fc0cc036db24e7455b0c8f8997e1ae1d8718d824cda369dbb011b6da2923c',
    'f898ce02cf87c471841ac029a3c8be593bb38fa6b829360adbe5a6afae1e1fad',
))


def prior_template_digests(name: str) -> set[str]:
    """Collect the reviewed predecessor hashes for a host template.
    Why: Host template publication and tenant rollout must recognize the same shipped bytes.
    Args: name is the installed template basename, including its .tpl suffix.
    How: Collect only the known release hashes for this basename.
    Returns: A new set of SHA-256 strings, empty for templates without a reviewed predecessor.
    """
    generations = (CRON_LEGACY_TEMPLATES, SETTINGS_LEGACY_TEMPLATES, PHP_LEGACY_TEMPLATES)
    digests = {generation[name] for generation in generations if name in generation}
    if name == 'leanstack-page-cache.php.tpl':
        digests.add(PRIVATE_ORDER_CACHE_TEMPLATE)
    if name == 'pool.conf.tpl':
        # bb4e9b4 shipped this pool before the log directory placeholders.
        digests.add('ab1d5d21c45b0357bce491f1d7210e2a7e6b68e83dbd6f7dc53f1ba07c44f522')
    return digests


def managed_cron_vhost(content: str, domain: str, site_path: Path | str) -> str:
    """Add the exact HTTP blocker only to recognized LeanStack server blocks.
    Why: Web requests must not start a second cron runner.
    Args: content is the installed vhost, domain the registration and site_path its document root.
    How: Match recognized server blocks and insert the blocker once per matching root.
    Returns: Updated vhost text. Ambiguous routes or identities raise ValueError.
    """
    if not re.search(r'^# LeanStack Virtual Host Configuration for: ' + re.escape(domain) + r'(?:[ \t]|$)', content, re.M | re.I):
        raise ValueError('Unrecognized tenant vhost')
    if _CRON_ROUTE.search('\n'.join(line.split('#', 1)[0] for line in content.replace(_CRON_BLOCK, '').splitlines())):
        raise ValueError('Custom wp-cron route requires operator review')
    servers = list(re.finditer(r'(?ms)^server[ \t]*\{\n.*?^\}[ \t]*(?=\n|$)', content))
    if not 1 <= len(servers) <= 2 or len(servers) != len(re.findall(r'(?m)^server[ \t]*\{', content)):
        raise ValueError('Unrecognized tenant vhost structure')
    for server in reversed(servers):
        block = server[0]
        names = re.findall(r'(?m)^[ \t]+server_name[ \t]+([^;\n]+);', block)
        roots = list(re.finditer(r'(?m)^[ \t]+root[ \t]+([^;\n]+);\n', block))
        if (len(names) != 1 or domain.casefold() not in names[0].lower().split()
                or len(roots) != 1 or roots[0][1] != str(site_path) or block.count(_CRON_BLOCK) > 1):
            raise ValueError('Tenant vhost identity or custom cron route requires operator review')
        if _CRON_BLOCK not in block:
            offset = server.start() + roots[0].end()
            content = content[:offset] + _CRON_BLOCK + content[offset:]
    return content


def managed_cron_wp_config(content: str) -> str:
    """Keep literal DISABLE_WP_CRON enabled and support the standard WordPress bootstrap.
    Why: Existing cron declarations can be custom PHP expressions.
    Args: content is the current wp-config.php text.
    How: Enable a single literal declaration or insert one before the recognized bootstrap.
    Returns: Updated text. Ambiguous PHP raises ValueError before any write.
    """
    declaration = re.compile(r'''(?im)^([ \t]*define[ \t]*\([ \t]*['"]DISABLE_WP_CRON['"][ \t]*,[ \t]*)(true|false|1|0)([ \t]*\)[ \t]*;)''')
    uncommented = '\n'.join(line for line in content.splitlines() if not line.lstrip().startswith(('//', '#', '*')))
    if re.search(r'\bDISABLE_WP_CRON\b', uncommented):
        if len(list(declaration.finditer(content))) != 1 or len(re.findall(r'\bDISABLE_WP_CRON\b', uncommented)) != 1:
            raise ValueError('Custom DISABLE_WP_CRON declaration requires operator review')
        return declaration.sub(r'\g<1>true\g<3>', content, count=1)
    anchor = re.compile(r'''(?m)^[ \t]*require_once[ \t]+ABSPATH[ \t]*\.[ \t]*['"]wp-settings\.php['"][ \t]*;''')
    matches = list(anchor.finditer(content))
    if len(matches) != 1:
        raise ValueError('Unrecognized WordPress bootstrap in wp-config.php')
    offset = matches[0].start()
    return content[:offset] + "define( 'DISABLE_WP_CRON', true );\n" + content[offset:]


def cron_route_conflict(paths: Iterable[Path]) -> Path | None:
    """Return a custom include with an explicit wp-cron route, if present.
    Why: A custom route can bypass the managed cron endpoint.
    Args: paths enumerates tenant configuration files.
    How: Inspect bounded regular files and discard comments before matching directives.
    Returns: First conflicting path or None. Excess files or unsafe input raise ValueError.
    """
    for index, path in enumerate(paths):
        if index >= 128:
            raise ValueError('Too many tenant includes for checked cron rollout')
        try:
            content = _cron_read(path).decode('utf-8')
        except (OSError, UnicodeError):
            raise ValueError(f'Cannot safely inspect custom cron configuration file: {path}') from None
        if any(_CRON_ROUTE.search(line.split('#', 1)[0]) for line in content.splitlines()):
            return path
    return None


def alternate_cron_trigger(root: Path, domain: str, user: str, site_path: Path) -> Path | None:
    """Return the local scheduler file that already dispatches this site's WP cron.
    Why: Two schedulers can run tenant events twice.
    Args: root is the host root, domain and user identify the registration, and site_path is its document root.
    How: Inspect tenant crontabs and site-bound entries in system cron and service files.
    Returns: First scheduler path requiring review, or None.
    """
    spool = root / 'var/spool/cron'
    tenant_jobs = {spool / 'crontabs' / user, spool / user}
    system_jobs = {root / 'etc/crontab', spool / 'crontabs/root', spool / 'root'}
    for suffix in ('d', 'hourly', 'daily', 'weekly', 'monthly'):
        system_jobs.update((root / ('etc/cron.' + suffix)).glob('*'))
    system_jobs.update((root / 'etc/systemd/system').glob('*.service'))
    site = re.compile(r'(?<![\w.-])(?:' + '|'.join(map(re.escape, (domain, str(site_path), user))) + r')(?![\w.-])', re.I)
    for path in sorted(tenant_jobs | system_jobs):
        if path.is_file():
            target = path if path in tenant_jobs else path.resolve()
            # A package unit may be a symlink to a regular unit within this host.
            if not target.is_relative_to(root):
                raise ValueError(f'Unsupported cron inventory file: {path}')
            for line in _cron_read(target).decode('utf-8', errors='replace').splitlines():
                command = line.split('#', 1)[0]
                if _CRON_TRIGGER.search(command) and (path in tenant_jobs or site.search(command)):
                    return path
    return None


def _cron_read(path: Path, limit: int = 1024 * 1024) -> bytes:
    """Read up to limit bytes from one regular file. Refuse links and oversized payloads.
    Why: Special files or unbounded reads can block rollout.
    Args: path is the rollout input and limit is its maximum size in bytes.
    How: Open without following the final symlink and check file type and size before and after reading.
    Returns: Bounded bytes. An unsafe input raises ValueError or OSError.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError(f'Unsafe or oversized cron rollout file: {path}')
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f'Oversized cron rollout file: {path}')
    return content


def cron_sources(templates: Path, root: Path | None = None
                 ) -> tuple[dict[str, bytes], dict[str, set[str]]]:
    """Read the independent MU payload and accepted digests for safe upgrade of installed copies.
    Why: An upgrade needs a reviewed predecessor before replacing tenant PHP.
    Args: templates is the candidate directory and root selects optional private host provenance.
    How: Read managed sources, verify required entries and combine their hashes with known generations and recorded hashes.
    Returns: Payload bytes and accepted SHA-256 sets by basename. Invalid sources or provenance fail preflight.
    """
    content = {name: _cron_read(templates / (name + '.tpl')) for name in MANAGED_SITE_PLUGINS}
    if any(not value.startswith(b'<?php') for value in content.values()):
        raise ValueError('Incomplete cron MU-plugin templates')
    if any(b'function ' + name + b'(' not in content['leanstack-cron.php'] for name in (
            b'leanstack_run_due_cron', b'leanstack_cron_status', b'leanstack_cron_retry', b'leanstack_cron_acknowledge')):
        raise ValueError('Shared cron helper is incomplete')
    if b'LEANSTACK_FPM_REVISION_PROBE' not in content['leanstack-holepunch.php']:
        raise ValueError('Managed SSI revision helper is incomplete')
    if b'admin_post_leanstack_settings' not in content['leanstack-settings.php']:
        raise ValueError('Managed settings handler is incomplete')
    accepted = {name: {hashlib.sha256(data).hexdigest()} for name, data in content.items()}
    for name in content:
        accepted[name].update(prior_template_digests(name + '.tpl'))
    record = root / 'etc/lsctl/template-state.json' if root is not None else None
    if record is not None and os.path.lexists(record):
        info = record.lstat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Cron template provenance is not private and owned')
        receipt = json.loads(_cron_read(record))
        if (not isinstance(receipt, dict) or type(receipt.get('schema_version')) is not int
                or receipt['schema_version'] != 1 or not isinstance(receipt.get('templates'), dict)):
            raise ValueError('Unsupported cron template provenance')
        previous = receipt['templates']
        for name in content:
            digest = previous.get(name + '.tpl')
            if isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest):
                accepted[name].add(digest)
    return content, accepted


def require_site_settings_templates(templates: Path) -> None:
    """Refuse a partial template payload before installing tenant callers.
    Why: The vhost, pool and SSI probe share a deployment contract.
    Args: templates is the candidate template directory.
    How: Check cron sources and the expected cache key, includes, environment and receipt directory.
    Returns: None. An incomplete payload raises ValueError.
    """
    from tenant_config import CACHE_NAMESPACE, RECEIPT_DIR
    cron_sources(templates)
    vhost = _cron_read(templates / 'vhost.conf.tpl').decode()
    pool = _cron_read(templates / 'pool.conf.tpl').decode()
    if (f'fastcgi_cache_key "{CACHE_NAMESPACE}$scheme$request_method$host$request_uri";' not in vhost
            or 'include /etc/angie/tenant-custom/{{PRIMARY_DOMAIN}}/cache-ttl.conf;' not in vhost
            or 'env[LEANSTACK_PRIMARY_DOMAIN] = {{DOMAIN}}' not in pool
            or ':/etc/angie/tenant-custom/{{DOMAIN}}/' + RECEIPT_DIR + '/' not in pool):
        raise ValueError('Managed tenant vhost or PHP pool template is incomplete')


def resolve_managed_vhost(angie: Path, domain: str) -> Path:
    """Resolve one registered site's installed Angie file without following an outside target.
    Why: An alias or symlink can resolve to another configuration tree.
    Args: angie is the host configuration directory and domain is the registered name.
    How: Resolve all supported filenames and require one destination within angie.
    Returns: The installed vhost path. Missing or conflicting candidates raise ValueError.
    """
    if not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', domain):
        raise ValueError('Invalid registered site identity')
    paths = {entry.resolve(strict=True) for directory in ('http.d', 'sites-available', 'sites-enabled')
             for name in (domain, domain + '.conf') if os.path.lexists(entry := angie / directory / name)}
    if len(paths) != 1:
        raise ValueError('Missing or ambiguous tenant Angie vhost')
    path = paths.pop()
    if not path.is_relative_to(angie):
        raise ValueError('Tenant vhost points outside Angie configuration')
    return path


def _cron_site_vhost(angie: Path, domain: str, site_path: Path) -> tuple[Path, tuple[str, str]]:
    """Read and plan the registered vhost's cron blocker.
    Why: Rollout needs the exact old bytes as well as the proposed configuration.
    Args: angie is the host configuration tree, domain the registration and site_path the document root.
    How: Resolve one vhost, decode its bounded contents and plan the managed route.
    Returns: Vhost path and its before/after text. Unsafe inputs raise before mutation.
    """
    path = resolve_managed_vhost(angie, domain)
    before = _cron_read(path).decode('utf-8')
    return path, (before, managed_cron_vhost(before, domain, site_path))


def cron_site_plan(root: Path, domain: str, user: str, site_path: Path | str, sources: dict[str, bytes],
                   accepted: dict[str, set[str]]) -> tuple[dict[Path, tuple[bytes | None, bytes]], Path, tuple[str, str]]:
    """Plan MU, configuration and vhost updates for a registered site. Refuse ambiguous ownership.
    Why: Tenant-owned changes need explicit ownership evidence.
    Args: root is the host root, domain, user and site_path identify the tenant, sources supplies replacement bytes and accepted lists permitted hashes.
    How: Validate layout and scheduler, classify installed files and calculate configuration edits in memory.
    Returns: Planned tenant writes, vhost path and before/after text. Conflicts raise ValueError.
    """
    if (not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', domain)
            or not re.fullmatch(r'[a-z_][a-z0-9_-]{0,30}', user)):
        raise ValueError('Invalid registered site identity')
    site_path = Path(site_path)
    content = site_path / 'wp-content'
    mu = content / 'mu-plugins'
    if (not site_path.is_absolute() or not site_path.is_relative_to(root) or site_path.resolve() != site_path
            or content.resolve() != content or mu.resolve() != mu or not content.is_dir()
            or not (site_path / 'wp-load.php').is_file()):
        raise ValueError('Registered WordPress layout is missing or uses an unsupported custom path')
    if conflict := alternate_cron_trigger(root, domain, user, site_path):
        raise ValueError(f'Alternate cron trigger in {conflict}; replace it with lsctl cron:run --domain={domain}')
    angie = root / 'etc/angie'
    custom = (angie / 'tenant-custom' / domain, site_path.parent / 'nginx', content / 'nginx-custom')
    for directory in custom:
        if os.path.lexists(directory) and (directory.resolve() != directory or not directory.is_dir()):
            raise ValueError(f'Unsupported custom cron configuration directory: {directory}')
    if conflict := cron_route_conflict(path for directory in custom for path in directory.glob('*.conf')):
        raise ValueError(f'Custom wp-cron route in {conflict}; reconcile it before rollout')
    vhost, vhost_content = _cron_site_vhost(angie, domain, site_path)
    wp_config = site_path / 'wp-config.php'
    if not os.path.lexists(wp_config):
        wp_config = site_path.parent / 'wp-config.php'
    before = _cron_read(wp_config)
    files: dict[Path, tuple[bytes | None, bytes]] = {
        wp_config: (before, managed_cron_wp_config(before.decode('utf-8')).encode())}
    # A site can still load an edited or CDN-enabled bridge. Its separate
    # retirement command needs these helpers deployed before the cutover.
    for name in MANAGED_SITE_PLUGINS:
        target = mu / name
        previous = _cron_read(target) if os.path.lexists(target) else None
        if previous is not None and hashlib.sha256(previous).hexdigest() not in accepted[name]:
            raise ValueError(f'Unknown customized MU-plugin {target}; preserve and reconcile it before rollout')
        files[target] = (previous, sources[name])
    return files, vhost, vhost_content


def managed_cache_vhost(content: str, domain: str, zone: str, socket: Path) -> str:
    """Switch only the recognized tenant's cached PHP location and native purge key.
    Why: Only the registered PHP location should receive the cache namespace.
    Args: content is the vhost, domain and zone identify the cache and socket is the tenant FPM socket.
    How: Validate the location, includes, upstream, TTL and purge key before replacing known directives.
    Returns: Rewritten vhost text. Custom directives raise ValueError.
    """
    from tenant_config import CACHE_NAMESPACE
    block = re.compile(r'(?ms)^([ \t]+)location[ \t]+~[ \t]+\\\.php\$[ \t]*\{\n.*?^\1\}')
    selected = [item for item in block.finditer(content)
                if re.search(r'(?m)^[ \t]*fastcgi_cache[ \t]+' + re.escape(zone) + r';[ \t]*$', item[0])]
    flags = f'include /etc/angie/tenant-custom/{domain}/cache-config.conf;'
    uses = re.findall(r'(?m)^[ \t]*fastcgi_cache[ \t]+' + re.escape(zone) + r';[ \t]*$', content)
    if len(selected) != 1 or len(uses) != 1 or content.count(flags) != 1:
        raise ValueError('Cache location or server flags are not the recognized managed configuration')
    location = selected[0]
    old = location[0]
    ttl_line = f'include /etc/angie/tenant-custom/{domain}/cache-ttl.conf;'
    key_line = f'fastcgi_cache_key "{CACHE_NAMESPACE}$scheme$request_method$host$request_uri";'
    legacy_key = 'fastcgi_cache_key "$scheme$request_method$host$request_uri";'
    actual_socket = re.findall(r'(?m)^[ \t]*fastcgi_pass[ \t]+([^;\n]+);', old)
    if len(actual_socket) != 1 or actual_socket[0] not in (f'unix:{socket}', f'unix:/run/php/{socket.name}'):
        raise ValueError('Managed cache location references another PHP-FPM socket')
    allowed_includes = {'/etc/angie/fastcgi_params', f'/etc/angie/tenant-custom/{domain}/security-headers.conf',
                        f'/etc/angie/tenant-custom/{domain}/cache-ttl.conf'}
    if any(path not in allowed_includes for path in re.findall(r'(?m)^[ \t]*include[ \t]+([^;\n]+);', old)):
        raise ValueError('Custom cached PHP include requires operator review')
    ttl = re.compile(r'(?m)^([ \t]*)fastcgi_cache_valid[ \t]+200(?:[ \t]+301[ \t]+302)?[ \t]+60m;[ \t]*$')
    if old.count(ttl_line) == 1 and 'fastcgi_cache_valid' not in old:
        updated = old
    elif old.count('fastcgi_cache_valid') == 1 and ttl.search(old) and ttl_line not in old:
        updated = ttl.sub(lambda match: match[1] + ttl_line, old)
    else:
        raise ValueError('Custom cache validity or TTL include requires operator review')
    keys = [line.strip() for line in updated.splitlines() if line.lstrip().startswith('fastcgi_cache_key')]
    if keys == [legacy_key]:
        updated = updated.replace(legacy_key, key_line)
    elif not keys:
        anchor = f'fastcgi_cache {zone};'
        updated = updated.replace(anchor, anchor + '\n' + location[1] * 2 + key_line, 1)
    elif keys != [key_line]:
        raise ValueError('Custom cache key requires operator review')
    after = content[:location.start()] + updated + content[location.end():]
    old_purge = f'fastcgi_cache_purge {zone} "httpsGET$host$1";'
    new_purge = f'fastcgi_cache_purge {zone} "{CACHE_NAMESPACE}httpsGET$host$1";'
    if any(line.strip() not in (old_purge, new_purge) for line in after.splitlines()
           if line.lstrip().startswith('fastcgi_cache_purge')):
        raise ValueError('Custom cache purge directive requires operator review')
    return after.replace(old_purge, new_purge)


def tenant_receipt_pool(content: str, user: str, domain: str, status_dir: Path, socket: Path) -> str:
    """Add only the site receipt directory and pinned primary domain to a managed pool.
    Why: PHP needs access to its own configuration receipt directory.
    Args: content is the pool text, user and domain identify the site, status_dir is its receipt directory and socket its FPM endpoint.
    How: Verify the pool name, user and listener, then extend its allowed paths and environment.
    Returns: New pool text. Conflicting identity or broader receipt access raises ValueError.
    """
    values = {name: list(re.finditer(r'(?m)^[ \t]*' + re.escape(name) + r'[ \t]*=[ \t]*([^\n;]+)[ \t]*$', content))
              for name in ('user', 'listen', 'php_admin_value[open_basedir]',
                                               'env[LEANSTACK_PRIMARY_DOMAIN]')}
    if (re.findall(r'(?m)^[ \t]*\[([^]\n]+)\]', content) != [user]
            or any(len(values[key]) != 1 for key in ('user', 'listen', 'php_admin_value[open_basedir]'))
            or values['user'][0][1].strip() != user or values['listen'][0][1].strip() not in
            (str(socket), f'/run/php/{socket.name}')):
        raise ValueError('Unrecognized tenant PHP-FPM pool identity')
    basedir = values['php_admin_value[open_basedir]'][0]
    paths = [value.strip() for value in basedir[1].split(':')]
    if any(not Path(path).is_absolute() or not path or Path(path).name == '..' for path in paths):
        raise ValueError('Custom PHP-FPM open_basedir requires operator review')
    for permitted in paths:
        if status_dir.is_relative_to(Path(permitted)) and Path(permitted) != status_dir:
            raise ValueError('PHP-FPM open_basedir already includes a broader revision directory')
    prefix = ''
    configured = values['env[LEANSTACK_PRIMARY_DOMAIN]']
    if not configured:
        prefix = f'env[LEANSTACK_PRIMARY_DOMAIN] = {domain}\n'
    elif len(configured) != 1 or configured[0][1].strip() != domain:
        raise ValueError('Custom primary domain environment requires operator review')
    if status_dir not in [Path(path) for path in paths]:
        paths.append(str(status_dir) + '/')
    return content[:basedir.start()] + prefix + 'php_admin_value[open_basedir] = ' + ':'.join(paths) + content[basedir.end():]


@dataclass(frozen=True)
class SiteSettings:
    """Read-only plan for one registered site's cache and PHP receipt wiring."""
    domain: str
    version: str
    owner: tuple[int, int]
    plugin: Path
    socket: Path
    status: Path
    pool: Path
    pool_text: tuple[str, str]
    ttl: Path
    ttl_text: tuple[str | None, str]
    switches_key: bool


def site_settings_plan(root: Path, domain: str, user: str, site_path: Path | str, version: str, owner: tuple[int, int],
                       vhost: Path, content: str) -> tuple[str, SiteSettings]:
    """Compile the applied flags and plan a registry-bound cache namespace migration.
    Why: A cache migration must agree with the active configuration on disk.
    Args: root is the host root, domain and user identify site_path, version is its PHP version, owner is its UID/GID, and vhost and content describe its installed configuration.
    How: Check the applied flags, zone, pool and vhost and compute the proposed files.
    Returns: Vhost text plus a SiteSettings plan. Inconsistent inputs raise ValueError.
    """
    from capacity import site_cache
    from tenant_config import CACHE_NAMESPACE, RECEIPT_DIR, GateError, parse_cache_config, registered_pool, render_cache_ttl
    if not re.fullmatch(r'8\.[1-5]', version):
        raise ValueError('Unrecognized registered PHP version')
    angie = root / 'etc/angie'
    tenant = angie / 'tenant-custom' / domain
    status = tenant / RECEIPT_DIR
    flags = parse_cache_config(_cron_read(tenant / 'cache-config.conf'))
    ttl = tenant / 'cache-ttl.conf'
    ttl_before = _cron_read(ttl).decode() if os.path.lexists(ttl) else None
    ttl_after = render_cache_ttl(flags)
    if ttl_before is not None and ttl_before != ttl_after:
        raise ValueError('Generated cache TTL conflicts with the applied cache settings')
    zone_file = angie / 'cache-zones' / (domain + '.conf')
    cache_path = root / 'var/cache/angie/sites' / domain
    zone = site_cache(domain, cache_path, zone_file).name
    zone_content = _cron_read(zone_file).decode()
    expected_paths = (str(cache_path), f'/var/cache/angie/sites/{domain}')
    zone_lines = [line.split() for line in zone_content.splitlines()
                  if line.strip() and not line.lstrip().startswith('#')]
    if (len(zone_lines) != 1 or len(zone_lines[0]) < 4 or zone_lines[0][:1] != ['fastcgi_cache_path']
            or zone_lines[0][1] not in expected_paths or 'levels=1:2' not in zone_lines[0]
            or not any(value.startswith('keys_zone=' + zone + ':') for value in zone_lines[0])):
        raise ValueError('Unrecognized tenant FastCGI cache zone')
    if tenant.resolve() != tenant or not vhost.is_relative_to(angie):
        raise ValueError('Tenant cache configuration path was redirected')
    socket = root / f'run/php/php{version}-{user}.sock'
    fpm = root / f'etc/php/{version}/fpm'
    try:
        pool = registered_pool(root, fpm, user)
    except GateError:
        raise ValueError('Review missing, ambiguous or unsafe registered PHP pool') from None
    pool_before = _cron_read(pool).decode()
    pool_after = tenant_receipt_pool(pool_before, user, domain, status, socket)
    if pool.parent.parent != fpm and pool_before != pool_after:
        raise ValueError('Review managed master settings before changing the registered PHP pool')
    desired = managed_cache_vhost(content, domain, zone, socket)
    return desired, SiteSettings(domain, version, owner, Path(site_path) / 'wp-content/mu-plugins/leanstack-holepunch.php',
                                 socket, status, pool, (pool_before, pool_after), ttl, (ttl_before, ttl_after),
                                 f'fastcgi_cache_key "{CACHE_NAMESPACE}' not in content)


def prepare_receipt_access(settings: SiteSettings) -> None:
    """Expose receipts to the registered PHP group without exposing sibling sites.
    Why: The selected FPM group must be able to read its receipts.
    Args: settings is the verified site plan including status path and owner.
    How: Open each directory without following links, check ownership and apply the required group and permissions.
    Returns: None. Untrusted metadata or filesystem errors stop publication.
    """
    import grp
    allowed = {settings.owner[1], os.getegid()}
    try:
        allowed.add(grp.getgrnam('www-data').gr_gid)
    except KeyError:
        pass
    for path in (settings.status.parent, settings.status):
        if path == settings.status:
            path.mkdir(mode=0o750, exist_ok=True)
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if info.st_uid != os.geteuid() or info.st_gid not in allowed or info.st_mode & 0o022:
                raise ValueError(f'{settings.domain}: unsupported host receipt directory ownership')
            if info.st_gid != settings.owner[1]:
                os.fchown(descriptor, -1, settings.owner[1])
            if stat.S_IMODE(info.st_mode) != 0o750:
                os.fchmod(descriptor, 0o750)
        finally:
            os.close(descriptor)


def verify_fpm_revision(address: Path, plugin: Path, domain: str, status_dir: Path, *, timeout: float = 12) -> bool:
    """Verify the fixed managed SSI revision on the site's private FPM socket.
    Why: A valid pool file alone cannot confirm that running workers can read the revision.
    Args: address is the private socket, plugin the SSI script, domain the tenant, status_dir its receipt directory and timeout the deadline in seconds.
    How: Send the fixed CGI parameters and compare response bytes with the expected revision until the deadline.
    Returns: True after confirmation. A timeout raises RuntimeError.
    """
    import time
    from tenant_config import CACHE_NAMESPACE, read_fpm_response
    params = {'LEANSTACK_ESI_INTERNAL': '1', 'LEANSTACK_FPM_REVISION_PROBE': '1',
              'LEANSTACK_EXPECTED_DOMAIN': domain, 'LEANSTACK_EXPECTED_STATUS_DIR': str(status_dir)}
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if address.is_socket() and not address.is_symlink():
            response = read_fpm_response(address, plugin, parameters=params,
                                         timeout=min(2, until - time.monotonic()))
            if response == CACHE_NAMESPACE.encode():
                return True
        time.sleep(0.1)
    raise RuntimeError(f'{domain}: PHP-FPM did not serve the managed SSI revision and receipt sandbox')


def preflight_install_templates(core: Path, root: Path) -> None:
    """Keep existing host templates out of the installer's replacement path.
    Why: Only the upgrade transaction can reconcile earlier releases and operator edits.
    Args: core contains the selected payload and root anchors the target host.
    How: Compare existing destinations with bounded reads under the maintenance lease.
    Returns: None for absent or identical files. Redirects and differences stop installation.
    """
    target = root / "etc/lsctl/templates"
    if target.resolve() != target:
        raise RuntimeError("Review redirected template directory before installation")
    for source in (core / "templates").iterdir():
        live = target / source.name
        if os.path.lexists(live) and (live.is_symlink() or _cron_read(live) != _cron_read(source)):
            raise RuntimeError(f"Preserved {source.name}. Review local changes and use ls-upgrade before reinstalling.")


def preflight_cron_install(core: Path, root: Path) -> bool:
    """Require ordered upgrade before the installer changes an unreconciled live queue.
    Why: Installation cannot safely replace a live unreconciled scheduler.
    Args: core is the candidate payload and root the target host root.
    How: Read registered sites, check the queue binary and compare planned tenant changes with installed state.
    Returns: False for an empty registry, True for a reconciled host. Other states require upgrade.
    """
    import sqlite3
    from contextlib import closing
    databases = {path.resolve() for name in ('lsctl', 'cpctl')
                 if (path := root / 'var/lib' / name / 'sites.db').is_file()}
    sites: list[tuple[str, str, str, str]] = []
    try:
        for database in sorted(databases):
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as connection:
                if connection.execute("SELECT 1 FROM sqlite_master WHERE name='sites' AND type='table'").fetchone():
                    for row in connection.execute('SELECT domain,user,site_path,php_version FROM sites'):
                        if not all(isinstance(value, str) for value in row):
                            raise ValueError('Invalid registered cron site')
                        sites.append((row[0], row[1], row[2], row[3]))
        if not sites:
            return False
        sources, accepted = cron_sources(core / 'templates')
        queue = root / 'usr/local/bin/ls-cron-queue'
        alias = queue.with_name('cp-cron-queue')
        if (_cron_read(queue) != _cron_read(core / 'bin/ls-cron-queue') or not alias.is_symlink()
                or alias.resolve() != queue):
            raise ValueError('Registered host needs its cron queue migrated')
        for domain, user, site_path, version in sites:
            files, path, vhost = cron_site_plan(root, domain, user, site_path, sources, accepted)
            after, settings = site_settings_plan(root, domain, user, site_path, version, (0, 0), path, vhost[1])
            if (any(before != candidate for before, candidate in files.values()) or vhost[0] != after
                    or settings.ttl_text[0] != settings.ttl_text[1] or settings.pool_text[0] != settings.pool_text[1]):
                raise ValueError(f'{domain} still needs its managed cron rollout')
    except (OSError, sqlite3.Error, ValueError) as error:
        raise RuntimeError('Use ls-upgrade to safely reconcile cron on this registered host: ' + str(error)) from None
    return True


def publish_cron_tenant_file(path: Path, before: bytes | None, after: bytes | None, owner: tuple[int, int]) -> None:
    """Publish a tenant file without giving its writable ancestors control of root I/O.
    Why: A tenant controls the directories above its WordPress files.
    Args: path is the target, before and after are optional file bytes, and owner is the tenant UID/GID.
    How: Pass expected and desired bytes on stdin to the isolated worker running as the selected tenant.
    Returns: None on success. Refuse root ownership, an unavailable identity or failed publication.
    """
    import subprocess
    import sys
    uid, gid = owner
    if uid == 0:
        raise ValueError('Registered WordPress site cannot run as root')
    privileged = os.geteuid() == 0
    if not privileged and (uid, gid) != (os.geteuid(), os.getegid()):
        raise ValueError('Cannot establish tenant identity')
    payload = json.dumps([None if value is None else value.hex() for value in (before, after)])
    # Load the trusted worker before dropping privileges. A tenant needs access
    # only to its own destination. The file contents travel on stdin.
    code = _cron_read(Path(__file__).with_name('tenant_file.py')).decode()
    result = subprocess.run([sys.executable, '-I', '-c', code, str(path)], input=payload, text=True, cwd='/',
                            capture_output=True, timeout=15, user=uid if privileged else None,
                            group=gid if privileged else None, extra_groups=[] if privileged else None)
    if result.returncode:
        raise RuntimeError('Tenant cron file ownership or publication failed')


def install_file(source: Path | str, destination: Path | str, mode: int | None = None) -> None:
    """Install one verified payload file.
    Why: Partial copies must never become the installed command or helper.
    Args: source is the packaged regular file, destination its target and mode an optional permission override.
    How: Copy to an adjacent temporary file, verify SHA-256, rename and recheck the installed and source bytes.
    Returns: None. Invalid input and filesystem or integrity failures propagate.
    """
    source, destination = Path(source), Path(destination)
    metadata = source.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"Required payload is not a regular file: {source.name}")
    expected = hashlib.sha256(source.read_bytes()).digest()
    if source.absolute() != destination.absolute():
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".leanstack-deploy-", dir=destination.parent)
        os.close(fd)
        try:
            shutil.copyfile(source, temporary)
            os.chmod(temporary, mode if mode is not None else stat.S_IMODE(metadata.st_mode))
            if hashlib.sha256(Path(temporary).read_bytes()).digest() != expected:
                raise OSError(f"Payload verification failed: {source.name}")
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    if (hashlib.sha256(destination.read_bytes()).digest() != expected
            or hashlib.sha256(source.read_bytes()).digest() != expected):
        raise OSError(f"Payload changed during deployment: {source.name}")


def install_angie_snippets(source: Path, destination: Path) -> None:
    """Deploy packaged snippets under the host lease. Seed the mutable proxy policy once.
    Why: Operators can change the seeded proxy trust policy.
    Args: source is the packaged snippet directory and destination the host snippet directory.
    How: Install regular configuration snippets and preserve an existing regular Cloudflare policy.
    Returns: None. Unexpected policy types or deployment errors stop installation.
    """
    for snippet in sorted(source.glob("*.conf")):
        target = destination / snippet.name
        if snippet.name == "cloudflare-realip.conf" and os.path.lexists(target):
            if not stat.S_ISREG(target.lstat().st_mode):
                raise ValueError(f"Expected regular Angie proxy policy at {target}")
            continue
        install_file(snippet, target, 0o644)


def php_restart_units() -> tuple[str, ...]:
    """List the PHP services with a supported graceful drain.
    Why: Ubuntu needrestart invokes hooks only by exact service name.
    Args: None.
    How: Expand both supported master layouts for each packaged PHP series.
    Returns: A bounded tuple of systemd service names.
    """
    from php_extensions import PHP_SERIES
    return tuple(unit for version in PHP_SERIES for unit in
                 (f"ls-shared-fpm@{version}.service", f"php{version}-fpm.service"))


def restart_files() -> dict[str, tuple[str, int]]:
    """Inventory Ubuntu restart policies for installation, upgrade and recovery.
    Why: Only PHP can drain and re-exec in place on a single host.
    Args: None.
    How: Map exact PHP service names and the stateful service policy to packaged files and modes.
    Returns: Relative needrestart paths with source basenames and permissions.
    """
    return {"conf.d/leanstack.conf": ("needrestart.conf", 0o644),
            **{f"restart.d/{unit}": ("needrestart.sh", 0o755) for unit in php_restart_units()}}


def restart_payload(directory: Path, library: Path) -> list[tuple[Path, Path, int]]:
    """Check ownership before publishing any root-executed restart policies.
    Why: An operator's restart policy must never be overwritten or made executable.
    Args: directory is the needrestart root and library contains the packaged policies.
    How: Reject linked or writable directories and require exact, single-link installed copies.
    Returns: Source, destination and mode tuples. Conflicts raise ValueError.
    """
    files = [(library / name, directory / relative, mode) for relative, (name, mode) in restart_files().items()]
    for parent in {directory, *(target.parent for _, target, _ in files)}:
        if (parent.resolve() != parent or (parent.exists() and
                (not parent.is_dir() or parent.stat().st_uid != os.geteuid() or parent.stat().st_mode & 0o022))):
            raise ValueError("Unsafe needrestart directory")
    for source, path, mode in files:
        if os.path.lexists(path):
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != mode or info.st_size != source.stat().st_size
                    or path.read_bytes() != source.read_bytes()):
                raise ValueError(f"Review existing needrestart policy for {path.name}")
    return files


def install_helpers(source: Path | str, destination: Path | str) -> None:
    """Deploy the complete host helper set.
    Why: Missing dependencies must be discovered before overwriting helpers.
    Args: source is the packaged helper directory and destination its installed counterpart.
    How: Check all required regular files before publishing each verified copy.
    Returns: None. Missing or invalid required files fail deployment.
    """
    source = Path(source)
    # Validate the complete required set before replacing any helper.
    for name in HELPERS:
        if not stat.S_ISREG((source / name).lstat().st_mode):
            raise ValueError(f"Required helper is not a regular file: {name}")
    for name in HELPERS:
        install_file(source / name, Path(destination) / name)


def source_revision(source: Path | str) -> str:
    """Identify the checkout used by the installer or upgrader.
    Why: A symbolic HEAD or a parent repository cannot identify the deployed release.
    Args: source is the selected payload root.
    How: Require local Git metadata and resolve HEAD with a bounded read-only command.
    Returns: The commit hash, or unknown for archives and unavailable checkouts.
    """
    import subprocess
    if (Path(source) / ".git").exists():
        try:
            result = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=source,
                                    capture_output=True, text=True, timeout=10)
            if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", result.stdout.strip()):
                return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return "unknown"


def validate_source(core: Path | str) -> None:
    """Check required host commands and libraries.
    Why: Installation and upgrade both depend on the packaged control payload.
    Args: core is the candidate core directory.
    How: Check the file type of every required command and helper without following its final link.
    Returns: None. Missing or nonregular files raise an error.
    """
    core = Path(core)
    required = [*(core / "lib" / name for name in HELPERS),
                *(core / "bin" / name for name in COMMANDS)]
    for path in required:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Required payload is not a regular file: {path.name}")


def managed_php_state(root: Path, registry: Path, *, expected: object = None) -> dict[str, str]:
    """Verify unchanged managed pools on each side of a host upgrade.
    Why: Package FPM reloads do not validate the separate masters serving managed sites.
    Args: root anchors the leased host, registry selects its sites and expected supplies the pre-upgrade hashes on activation.
    How: Match every managed pool to capacity policy, hash its configuration and check the registered socket.
    Returns: SHA-256 by path. Pending transitions, unmatched files or failed runtime checks stop the upgrade.
    """
    php = root / "etc/php"
    found = {path for pattern in ("*/fpm/leanstack-shared/pool.d/*.conf*", "*/fpm/leanstack-tenants/*/pool.d/*.conf*")
             for path in php.glob(pattern)}
    if not found:
        if expected:
            raise ValueError("Managed PHP pools disappeared during upgrade")
        return {}
    from capacity import _registered_sites, guard_tuning
    from tenant_config import registered_pool
    from php_pool import reload_shared_master, verify_shared_pool
    sites = _registered_sites(registry)
    pools = {registered_pool(root, php / site.version / "fpm", site.owner): domain
             for domain, site in sites.items() if site.managed_shared or site.tenant_master}
    if found != set(pools) or not guard_tuning(root, registry):
        raise ValueError("Review unregistered or pending managed PHP pools before upgrading")
    masters = {pool.parent.parent for pool in pools}
    files = found | {master / "php-fpm.conf" for master in masters}
    state = {str(path): hashlib.sha256(_cron_read(path)).hexdigest() for path in files}
    if expected is not None and state != expected:
        raise ValueError("Managed PHP configuration changed during upgrade")
    if root == Path("/"):
        if expected is not None:
            for master in sorted(masters):
                if master.parent.name == "fpm":
                    reload_shared_master(master)
        for pool, domain in pools.items():
            site = sites[domain]
            if site.managed_shared:
                verify_shared_pool(pool, domain)
            else:
                verify_fpm_revision(root / f"run/php/php{site.version}-{site.owner}.sock",
                                    root / "home" / site.owner / "htdocs/wp-content/mu-plugins/leanstack-holepunch.php",
                                    domain, root / "etc/angie/tenant-custom" / domain / ".leanstack-status")
    return state


def control_payload_paths(source: Path | str, root: Path | str = "/") -> list[Path]:
    """Inventory source and every registered installed command/helper location.
    Why: Backups must cover both canonical and historical install locations.
    Args: source is the checkout and root is the host filesystem root.
    How: Enumerate source files, packaged commands and the two installed helper directories.
    Returns: Sorted distinct paths, including prospective missing destinations.
    """
    source, root = Path(source).resolve(), Path(root).resolve()
    paths: set[Path] = set()
    for directory in ("core", "installer", "systemd"):
        paths.update(path for path in (source / directory).rglob("*")
                     if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc")
    commands = set(COMMANDS)
    commands.update(path.name for path in (source / "core/bin").iterdir() if path.is_file())
    paths.update(root / "usr/local/bin" / name for name in commands)
    paths.update(root / "etc/needrestart" / name for name in restart_files())
    for directory in ("etc/lsctl/lib", "opt/leanstack/core/lib"):
        paths.update(root / directory / name for name in HELPERS)
    return sorted(paths)


def verify_payload(core: Path | str, binary_target: Path | str, helper_target: Path | str, *,
                   template_target: Path | str | None = None) -> None:
    """Check installed helpers and commands, plus cron templates when installing them.
    Why: A partially deployed toolchain can mix incompatible generations.
    Args: core is the package, binary_target and helper_target are installed directories and template_target optionally selects installed templates.
    How: Compare SHA-256 for tools and compare managed template bytes when requested.
    Returns: None. Mismatched files raise OSError and invalid sources fail validation.
    """
    core = Path(core)
    validate_source(core)
    pairs = [(core / "lib" / name, Path(helper_target) / name) for name in HELPERS]
    pairs.extend((entry, Path(binary_target) / entry.name) for entry in (core / "bin").iterdir()
                 if entry.is_file() and not entry.is_symlink() and not entry.name.startswith((".", "cp-")) and entry.name != "cpctl")
    for source, destination in pairs:
        if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(destination.read_bytes()).digest():
            raise OSError(f"Installed payload does not match source: {source.name}")
    if template_target is not None:
        require_site_settings_templates(core / 'templates')
        for name in (*(plugin + '.tpl' for plugin in MANAGED_SITE_PLUGINS), 'wp-config.php.tpl', 'vhost.conf.tpl', 'pool.conf.tpl'):
            if _cron_read(core / 'templates' / name) != _cron_read(Path(template_target) / name):
                raise OSError(f'Installed managed cron template does not match source: {name}')


def unit_payload(source: Path | str) -> dict[str, Path]:
    """Inventory canonical units and drop-ins before any publication.
    Why: The manager needs canonical units and matching service overrides.
    Args: source is the package unit directory.
    How: Check all required units and enumerate regular units and drop-ins without following links.
    Returns: Map of relative installation names to packaged paths.
    """
    source = Path(source)
    for name in REQUIRED_UNITS:
        if not stat.S_ISREG((source / name).lstat().st_mode):
            raise ValueError(f"Required unit is not a regular file: {name}")
    files = {entry.name: entry for entry in sorted(source.iterdir())
             if entry.name not in UNIT_ALIASES and entry.suffix in ('.service', '.timer')
             and entry.is_file() and not entry.is_symlink()}
    overrides = source / 'overrides'
    if overrides.is_dir() and not overrides.is_symlink():
        for dropin in sorted(overrides.iterdir()):
            if dropin.is_dir() and not dropin.is_symlink() and dropin.name.endswith('.service.d'):
                files.update({dropin.name + '/' + entry.name: entry for entry in sorted(dropin.iterdir())
                              if entry.suffix == '.conf' and entry.is_file() and not entry.is_symlink()})
    return files


def unit_dropin_names(names: Collection[str]) -> set[str]:
    """Enumerate systemd drop-in families.
    Why: A unit can inherit type-wide and dashed-prefix configuration.
    Args: names contains service or timer basenames.
    How: Expand each basename using the type and successive dash prefixes.
    Returns: Set of matching drop-in directory names.
    """
    result = {name + '.d' for name in names}
    for name in names:
        stem, kind = name.rsplit('.', 1)
        result.add(kind + '.d')
        result.update('-'.join(stem.split('-')[:index]) + '-.' + kind + '.d'
                      for index in range(1, len(stem.split('-'))))
    return result


def unit_search_paths() -> list[Path]:
    """Ask the installed system loader for its ordered system-unit paths.
    Why: Unit precedence depends on the installed systemd loader.
    Args: None.
    How: Run systemd-analyze unit-paths with a deadline and validate ordered absolute paths.
    Returns: Distinct search paths in lookup order. An unavailable or invalid response raises RuntimeError.
    """
    import subprocess
    binary = shutil.which('systemd-analyze')
    if not binary:
        raise RuntimeError('Native unit lookup requires systemd-analyze')
    result = subprocess.run([binary, '--system', 'unit-paths'], capture_output=True, text=True, timeout=5,
                            env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C', 'SYSTEMD_LOG_LEVEL':'warning'})
    values = result.stdout.splitlines()
    if (result.returncode or result.stderr or not values or len(result.stdout) > 16384
            or any(not value or '\0' in value or not Path(value).is_absolute() for value in values)):
        raise RuntimeError('Native unit lookup failed; check systemd-analyze unit-paths')
    return list(dict.fromkeys(Path(value) for value in values))


class UnitPlan(TypedDict):
    """Selected package files, canonical units and external inputs for one loader."""

    files: dict[str, Path]
    units: list[str]
    deferred: dict[str, str]
    inputs: "NativeInputs"
    search_paths: list[str]


def native_unit_plan(files: Mapping[str, Path], destination: Path) -> UnitPlan:
    """Select available drop-ins and fingerprint unowned inputs without changing them.
    Why: Installation must preserve masks, shadowing and external configuration.
    Args: files maps packaged names to sources and destination is the managed systemd directory.
    How: Check native search order, fingerprint outside inputs and defer drop-ins for absent or masked units.
    Returns: Selected files, unit names, deferrals and fingerprints. Conflicts require operator review.
    """
    from recovery import link_signature, signature
    paths = unit_search_paths()
    if destination not in paths:
        raise RuntimeError('Systemd destination is outside native lookup; operator review required')
    rank = paths.index(destination)
    canonical = {name for name in files if '/' not in name}
    provided = canonical | {name for name,target in UNIT_ALIASES.items() if target in canonical}
    selected = dict(files)
    units = set(canonical)
    deferred: dict[str, str] = {}
    bases: "dict[str, NativeBase | None]" = {}
    def node(path: Path) -> "NativeNode":
        """Fingerprint one external lookup entry.
        Why: A mask, symlink and regular fragment have different ownership semantics.
        Args: path is the observed loader entry.
        How: Read link metadata and resolve its fragment or identify the null-device mask.
        Returns: Recorded entry kind and applicable identities. Unresolvable entries raise RuntimeError.
        """
        try:
            if path.is_symlink():
                identity = link_signature(path)
                target = path.resolve(strict=True)
                if target == Path('/dev/null'):
                    return {'kind':'masked', 'link':identity}
                return {'kind':'link', 'link':identity, 'target':str(target), 'file':signature(target)}
            return {'kind':'file', 'target':str(path.resolve()), 'file':signature(path)}
        except (OSError, RuntimeError, ValueError):
            raise RuntimeError('Systemd input requires operator review: ' + str(path)) from None
    for name in canonical:
        if (not os.path.lexists(destination / name)
                and any(os.path.lexists(path / name) for path in paths[rank + 1:])):
            raise RuntimeError('External systemd unit requires operator review: ' + name)
    for name in files:
        if '/' not in name:
            continue
        base = name.split('/')[0][:-2]
        if base not in provided:
            if base not in bases:
                entry = next((path / base for path in paths if os.path.lexists(path / base)), None)
                bases[base] = {'path':str(entry), 'node':node(entry)} if entry is not None else None
            current = bases[base]
            reason = 'absent' if current is None else 'masked' if current['node']['kind'] == 'masked' else None
            if reason:
                deferred[base] = reason
                del selected[name]
                continue
        units.add(base)
    for name in (*selected, *units, *UNIT_ALIASES):
        if any(os.path.lexists(path / name) for path in paths[:rank]):
            raise RuntimeError('Shadowed systemd path requires operator review: ' + name)
    families = units | {name for name,target in UNIT_ALIASES.items() if target in units}
    families.update(Path(value['node']['target']).name for value in bases.values()
                    if value is not None and value['node']['kind'] != 'masked')
    owned = {destination / name for name in selected}
    dropins = {}
    for path in paths:
        for family in sorted(unit_dropin_names(families)):
            for entry in sorted((path / family).glob('*.conf')):
                if entry not in owned:
                    dropins[str(entry)] = node(entry)
    return {'files':selected, 'units':sorted(units), 'deferred':deferred,
            'inputs':{'bases':bases, 'dropins':dropins}, 'search_paths':[str(path) for path in paths]}


def verify_unit_record(record: "ConfigurationRecord") -> bool:
    """Bind native recovery to the recorded namespace and unchanged external inputs.
    Why: Recovery cannot rely on stale loader inputs or unbound files.
    Args: record is the shared configuration journal for native unit publication.
    How: Validate paths, aliases and ownership inventory and compare current loader inputs with the recorded selection.
    Returns: True when the same scope is verified. Invalid or changed inputs raise.
    """
    if (record.get('role') != 'systemd-files' or record.get('kind') != 'configuration'
            or type(record.get('schema_version')) is not int or record['schema_version'] != 3
            or record.get('native_validation') != 'selected-verified'
            or record.get('runtime_scope') != 'files-only'):
        raise ValueError('Native unit record is not a verified file transaction')
    def bound_path(value: object) -> Path:
        """Resolve a canonical path from the unit journal.
        Why: Replay must reject redirected or relative destinations.
        Args: value is a recorded pathname.
        How: Require a nonempty absolute string matching its canonical resolution.
        Returns: Validated path. Malformed or redirected paths raise ValueError.
        """
        if not isinstance(value, str) or not value or '\0' in value:
            raise ValueError('Invalid recorded native path')
        path = Path(value)
        if not path.is_absolute() or str(path) != value or path.resolve() != path:
            raise ValueError('Recorded native path is not canonical')
        return path
    directory = bound_path(record['unit_directory'])
    provenance = bound_path(record['unit_provenance'])
    anchor = directory.parent.parent
    if (directory.parts[-3:] != ('etc', 'systemd', 'system')
            or provenance != anchor / 'lsctl/systemd-state.json'):
        raise ValueError('Native unit record has an unexpected root or provenance path')
    def source_name(name: object) -> bool:
        """Recognize a selectable unit or drop-in name.
        Why: Journal entries must not escape the unit directory.
        Args: name is a decoded source basename or relative drop-in path.
        How: Check canonical spelling, suffix and the permitted service drop-in layout.
        Returns: True only for a supported source name.
        """
        if not isinstance(name, str) or not name or '\0' in name or str(Path(name)) != name:
            return False
        parts = name.split('/')
        if len(parts) == 1:
            return name == SHARED_MASTER_UNIT or bool(re.fullmatch(r'[A-Za-z0-9_.-]+\.(service|timer)', name) and name not in UNIT_ALIASES)
        return (len(parts) == 2 and parts[0].endswith('.service.d')
                and re.fullmatch(r'[A-Za-z0-9_.-]+\.service', parts[0][:-2]) is not None
                and parts[1] not in ('.', '..') and parts[1].endswith('.conf'))
    def names(values: object) -> set[str]:
        """Validate a native source inventory.
        Why: Duplicate or unsupported entries would make a recovery scope ambiguous.
        Args: values is the recorded name list.
        How: Check membership syntax and uniqueness and reject an empty list.
        Returns: Set of validated names. Invalid inventory raises ValueError.
        """
        if (not isinstance(values, list) or not values or any(not source_name(name) for name in values)
                or len(values) != len(set(values))):
            raise ValueError('Invalid recorded native source inventory')
        return set(values)
    payload, owned = names(record['unit_source_names']), names(record['unit_owned_names'])
    if not set(REQUIRED_UNITS).issubset(owned) or not owned.issubset(payload):
        raise ValueError('Native unit inventory is incomplete')
    allowed = {str(directory / name) for name in owned} | {str(provenance)}
    changed = [str(bound_path(entry['path'])) for entry in record['files']]
    unchanged = {str(bound_path(path)) for path in record.get('unchanged_files', {})}
    if (len(changed) != len(set(changed)) or set(changed) & unchanged
            or set(changed) | unchanged != allowed):
        raise ValueError('Native record contains unbound file paths')
    aliases = {str(directory / name):target for name,target in UNIT_ALIASES.items()}
    links = record.get('links', [])
    if len(links) != len(aliases) or {entry['path']:entry['target'] for entry in links} != aliases:
        raise ValueError('Native record contains unbound compatibility links')
    parents = {parent for path in allowed | set(aliases) for parent in Path(path).parents
               if parent == anchor or parent.is_relative_to(anchor)}
    created = record.get('new_directories', [])
    directories = [bound_path(entry['path']) for entry in created]
    if (len(directories) != len(set(directories)) or not set(directories).issubset(parents)
            or any(type(entry.get(key)) is not int for entry in created for key in ('device', 'inode'))):
        raise ValueError('Native record contains unbound created directories')
    current = native_unit_plan({name: directory / name for name in payload}, directory)
    observed = dict(names=sorted(current['files']), units=current['units'], deferred=current['deferred'],
                    inputs=current['inputs'], search_paths=current['search_paths'])
    expected = dict(names=sorted(owned), units=record['validated_units'], deferred=record['deferred_units'],
                    inputs=record['native_inputs'], search_paths=record['native_search_paths'])
    # JSON comparison preserves bool/int distinctions in captured signatures.
    if json.dumps(observed, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise RuntimeError('Recorded native unit inputs changed; recovery review required')
    return True


def validate_unit_candidates(directory: Path | str, candidates: Mapping[str, str | None], operation: Path | str,
                             units: Sequence[str], lock: "MaintenanceLock", timeout: float = 30, *, restore: bool = False) -> bool:
    """Parse a private unit search view; never invoke generators, man or services.
    Why: A configuration transaction needs native syntax validation before activation.
    Args: directory is the installed unit tree, candidates maps targets to staged paths or absence, operation holds private artifacts, units selects names, lock is held, timeout is seconds and restore selects original lookup order.
    How: Construct a private lookup view and run bounded systemd-analyze verification with generators disabled.
    Returns: True after native validation. Unsafe inputs, relevant diagnostics or a deadline failure raise.

    Restoration accepts None for absence and replaces the exact native lookup rank.
    """
    import ctypes
    import math
    import resource
    import signal
    import subprocess
    from recovery import require_lock
    require_lock(lock)
    if type(restore) is not bool:
        raise ValueError('Systemd restoration mode must be boolean')
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Systemd validation timeout must be positive and finite')
    directory, operation = Path(directory).absolute(), Path(operation).absolute()
    metadata = operation.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077):
        raise ValueError('Systemd validation requires a private owned operation directory')
    if directory.is_symlink() or operation.resolve().is_relative_to(directory.resolve()):
        raise ValueError('Systemd validation operation overlaps or redirects the unit directory')
    lookup = unit_search_paths() if restore else []
    if restore and (directory.resolve() != directory or directory not in lookup):
        raise ValueError('Systemd restoration requires the original native lookup directory')
    units = list(units)
    if not units or any(not isinstance(name, str) or (name != SHARED_MASTER_UNIT and not re.fullmatch(r'[A-Za-z0-9_.-]+\.(service|timer)', name))
                        for name in units):
        raise ValueError('Systemd validation requires canonical service/timer basenames')
    units = sorted(set(units))
    selected = set(units) | {UNIT_ALIASES.get(name, name) for name in units}
    selected.update(name for name,target in UNIT_ALIASES.items() if target in selected)
    scope_complete = False
    def unrelated_diagnostic(line: str) -> bool:
        """Identify a diagnostic outside the complete selected unit scope.
        Why: Some systemd versions print unrelated system unit diagnostics during verification.
        Args: line is a single diagnostic without its newline.
        How: Accept only recognized file and line diagnostics for units outside every selected drop-in family.
        Returns: True when the caller may discard the diagnostic.
        """
        if not scope_complete:
            return False
        match = re.fullmatch(r'(/[^:\n]+):[0-9]+: .+', line)
        if not match:
            return False
        path = Path(match[1])
        if path.name in selected or any(part in selected_dropins for part in path.parts):
            return False
        # Only a file/line diagnostic for another unit is demonstrably unrelated.
        return path.suffix in ('.service', '.timer', '.socket', '.target', '.path', '.device',
                               '.mount', '.automount', '.swap', '.slice', '.scope')
    binary = shutil.which('systemd-analyze')
    if not binary:
        raise RuntimeError('Native unit validation requires systemd-analyze')
    parent_pid = os.getpid()
    libc = ctypes.CDLL(None, use_errno=True)
    def limits() -> None:
        """Limit the isolated validator child before exec.
        Why: Parsing native configuration needs bounded resources and parent-death cleanup.
        Args: None.
        How: Bind child lifetime to the launching PID and set memory, CPU, file, descriptor and core limits.
        Returns: None. Failure aborts the validator launch.
        """
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError('Cannot establish systemd validator parent-death cleanup')
        if os.getppid() != parent_pid:
            os.kill(os.getpid(), signal.SIGKILL)
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (math.ceil(timeout) + 1, math.ceil(timeout) + 1))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024**2, 1024**2))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    with tempfile.TemporaryDirectory(prefix='systemd-view-', dir=operation) as temporary:
        view = Path(temporary) / 'units'
        if directory.exists():
            shutil.copytree(directory, view, symlinks=True)
        else:
            view.mkdir()
        for target,candidate in candidates.items():
            relative = Path(target).absolute().relative_to(directory)
            unit_file = len(relative.parts) == 1 and relative.name in selected
            dropin_file = (len(relative.parts) == 2 and relative.parent.name in unit_dropin_names(selected)
                           and relative.suffix == '.conf')
            if '..' in relative.parts or not (unit_file or dropin_file):
                raise ValueError('Systemd candidate target is outside the selected unit files')
            destination = view / relative
            if any(parent.is_symlink() for parent in destination.parents if parent.is_relative_to(view)):
                raise ValueError('Systemd candidate parent is a symlink')
            if candidate is None:
                if not restore:
                    raise ValueError('Systemd removal requires restoration mode')
                destination.unlink(missing_ok=True)
                continue
            if restore and relative.name in UNIT_ALIASES:
                raise ValueError('Compatibility aliases require recorded links, not file candidates')
            staged = Path(candidate)
            info = staged.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024**2:
                raise ValueError('Systemd candidate must be a bounded regular file')
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.unlink(missing_ok=True)
            shutil.copy2(staged, destination)
        for name,target in UNIT_ALIASES.items():
            path = view / name
            if os.path.lexists(path):
                original = directory / name
                if (not path.is_symlink()
                        or os.path.normpath(original.parent / os.readlink(path)) != os.path.normpath(directory / target)):
                    raise ValueError('Systemd candidate contains an unknown compatibility alias')
                path.unlink()
                path.symlink_to(target)
            elif target in selected and not restore:
                path.symlink_to(target)
        paths = [view if path == directory else path for path in lookup]
        if restore:
            present = []
            restored_units = set(units) | {name for name in UNIT_ALIASES
                                          if name in selected and os.path.lexists(view / name)}
            for name in sorted(restored_units):
                fragment = next((path / name for path in paths if os.path.lexists(path / name)), None)
                if fragment is None:
                    continue
                try:
                    resolved = fragment.resolve(strict=True)
                    if resolved == Path('/dev/null') or not resolved.is_file():
                        raise ValueError('Selected restored unit is masked or not a regular file')
                except (OSError, RuntimeError):
                    raise ValueError('Selected restored unit has an unresolved identity') from None
                present.append(name)
            units = present
            require_lock(lock)
            if not units:
                return True
        scope_complete = True
        try:
            for name in units:
                fragment = (view / name).resolve(strict=True)
                if not fragment.is_file():
                    scope_complete = False
                else:
                    selected.add(fragment.name)
        except (OSError, RuntimeError):
            # An unresolved fragment makes diagnostic filtering unsafe for the entire view.
            scope_complete = False
        selected_dropins = unit_dropin_names(selected)
        # Publication retains defaults; restoration replaces the original lookup rank exactly.
        environment = {'PATH':'/usr/bin:/bin', 'LC_ALL':'C',
                       'SYSTEMD_UNIT_PATH':':'.join(map(str, paths)) if restore else str(view) + ':',
                       'SYSTEMD_LOG_LEVEL':'warning', 'SYSTEMD_LOG_COLOR':'0', 'SYSTEMD_PAGER':'cat'}
        command = [binary, '--system', '--generators=no', '--man=no', 'verify', *units]
        require_lock(lock)
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            diagnostics = []
            truncated = False
            try:
                with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                      env=environment, start_new_session=True, preexec_fn=limits) as process:
                    try:
                        process.wait(timeout=timeout)
                    except BaseException:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                        raise
            finally:
                for stream in (output, errors):
                    stream.seek(0, os.SEEK_END)
                    truncated = truncated or stream.tell() > 8192
                    stream.seek(max(0, stream.tell() - 8192))
                    diagnostics.append(stream.read(8192))
                with tempfile.NamedTemporaryFile(prefix='systemd-validation-', suffix='.log',
                                                 dir=operation, delete=False) as log:
                    log.write(b''.join(diagnostics))
            require_lock(lock)
            # Older systemd returns zero for unknown settings. Do not trust that exit alone.
            relevant = any(not unrelated_diagnostic(line) for data in diagnostics
                           for line in data.decode('utf-8', errors='replace').splitlines() if line.strip())
            if process.returncode or truncated or relevant:
                raise RuntimeError('Systemd candidate validation failed; inspect private diagnostics')
    return True


def validate_unit_restoration(transaction: "ConfigTransaction", timeout: float = 30) -> bool:
    """Validate original unit files in private; does not authorize runtime recovery.
    Why: Safe file rollback requires parser confirmation in the original native lookup order.
    Args: transaction is the leased configuration operation and timeout is the validation deadline in seconds.
    How: Verify native inputs, validate original files in a private view and recheck rollback candidates and fallback units.
    Returns: True if file restoration is supported. Changed inputs raise before rollback.
    """
    from recovery import require_lock
    require_lock(transaction.lock)
    verify_unit_record(transaction.record)
    originals = transaction.rollback_candidates()
    provenance = transaction.record['unit_provenance']
    candidates = {path:original for path,original in originals.items() if path != provenance}
    candidates.update({entry['path']:None for entry in transaction.record['links']
                       if entry['before'] is None and entry['create_attempted']})
    directory = Path(transaction.record['unit_directory'])
    absent = {Path(path).name for path,original in candidates.items()
              if original is None and Path(path).parent == directory}
    def check_fallbacks() -> None:
        """Check for unrecorded fallback units.
        Why: Removing a managed file could expose a lower-priority unit.
        Args: None.
        How: Recheck the lease and search recorded lookup directories for absent unit names.
        Returns: None. Any newly exposed unit requires operator review.
        """
        require_lock(transaction.lock)
        # Older records did not fingerprint lower units hidden by the managed file.
        if any(os.path.lexists(Path(root) / name) for root in transaction.record['native_search_paths']
               if Path(root) != directory for name in absent):
            raise RuntimeError('Unrecorded restored unit fallback requires operator review')
    check_fallbacks()
    if validate_unit_candidates(transaction.record['unit_directory'], candidates, transaction.directory,
                                transaction.record['validated_units'], transaction.lock,
                                timeout=timeout, restore=True) is not True:
        raise RuntimeError('Original systemd configuration validation failed')
    if transaction.rollback_candidates() != originals:
        raise RuntimeError('Original systemd configuration inputs changed during validation')
    check_fallbacks()
    require_lock(transaction.lock)
    return True


def publish_unit_files(source: Path | str, destination: Path | str, state: Path | str, lock: "MaintenanceLock",
                       transaction_factory: "Callable[[str, str, list[str], bool], ConfigTransaction]", *, native: bool = False,
                       observe_before_publish: "Callable[[ConfigTransaction], bool] | None" = None) -> bool:
    """Record selected file/link changes; manager activation is a separate boundary.
    Why: Installation must preserve operator changes and retain evidence for interrupted updates.
    Args: source is the package, destination the unit directory, state the provenance file, lock the host lease, transaction_factory creates the journal, native enables parser checks and observe_before_publish can record manager state.
    How: Plan exact file and alias changes, stage, validate, publish, verify and attempt bounded rollback on failure.
    Returns: True on verified publication. Failures distinguish prepublication, restored files and required recovery.
    """
    from recovery import link_signature, require_lock, signature
    require_lock(lock)
    if observe_before_publish is not None and not native:
        raise ValueError('Manager observation requires native publication')
    destination, state = Path(destination).absolute(), Path(state).absolute()
    payload = unit_payload(source)
    files = payload
    def check_parents() -> None:
        """Reject redirected publication directories.
        Why: A systemd parent link can change the destination namespace.
        Args: None.
        How: Check every ancestor of the selected payload files and provenance path.
        Returns: None. A symlink raises RuntimeError.
        """
        for path in (destination / '_unit', state, *(destination / name for name in payload)):
            if any(parent.is_symlink() for parent in path.parents):
                raise RuntimeError('Systemd parent symlink requires operator review')
    check_parents()
    if os.path.lexists(state):
        metadata = state.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1 or metadata.st_size > 1024**2):
            raise RuntimeError('Systemd provenance requires operator review: expected private owned bounded regular file')
    state_before = signature(state)
    previous: dict[str, str] = {}
    if state_before is not None:
        if (state_before['uid'] != os.geteuid() or state_before['mode'] != 0o600
                or state_before['ctime_ns'] != metadata.st_ctime_ns):
            raise RuntimeError('Systemd provenance metadata changed; operator review required')
        try:
            record = json.loads(state.read_text())
            previous = record['files']
            if (type(record.get('schema_version')) is not int or record['schema_version'] != 1
                    or not isinstance(previous, dict)
                    or any(not isinstance(name, str) or not name or '\0' in name
                           or Path(name).is_absolute() or any(part in ('', '.', '..') for part in name.split('/'))
                           or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
                           for name,digest in previous.items())
                    or signature(state) != state_before):
                raise ValueError('Invalid provenance')
        except (ValueError, KeyError, TypeError):
            raise RuntimeError('Systemd provenance requires operator review') from None
    native_plan = native_unit_plan(payload, destination) if native else None
    if native_plan is not None:
        files = native_plan['files']
    def verify_native_inputs() -> None:
        """Recheck the systemd lookup plan.
        Why: External input changes invalidate native validation.
        Args: None.
        How: Recompute the native plan when enabled and compare it with the original.
        Returns: None. Drift raises RuntimeError.
        """
        if native and native_unit_plan(payload, destination) != native_plan:
            raise RuntimeError('Systemd native inputs changed during publication')
    # Old enable links may represent a second active timer. Do not disable by name.
    if os.path.lexists(destination / 'timers.target.wants/ls-cron.timer'):
        raise RuntimeError('Legacy timer enablement requires operator review before unit publication')
    links = {}
    for name,target in UNIT_ALIASES.items():
        path = destination / name
        link_before = link_signature(path)
        if link_before is not None and (link_before['kind'] != 'symlink'
                or os.path.normpath(path.parent / link_before['target']) != os.path.normpath(destination / target)):
            raise RuntimeError('Unknown systemd alias requires operator review')
        links[path] = link_before
    before_files, modes, sources, planned = {}, {}, {}, {}
    next_state = dict(previous)
    for name,source_path in files.items():
        path = destination / name
        if path.is_symlink():
            raise RuntimeError('Systemd mask or file symlink requires operator review')
        before = signature(path)
        content = source_path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        if before is not None and before['sha256'] not in (digest, previous.get(name, LEGACY_UNIT_DIGESTS.get(name))):
            raise RuntimeError('Unknown or modified systemd file requires operator review')
        before_files[path] = before
        modes[path] = before['mode'] if before is not None else stat.S_IMODE(source_path.stat().st_mode)
        sources[str(source_path)] = digest
        next_state[name] = digest
        if before is None or before['sha256'] != digest:
            planned[path] = content
    content = (json.dumps({'schema_version':1, 'files':next_state}, sort_keys=True, indent=2) + '\n').encode()
    if len(content) > 1024**2:
        raise RuntimeError('Systemd provenance exceeds the supported size bound')
    before_files[state] = state_before
    modes[state] = 0o600
    if state_before is None or state.read_bytes() != content:
        planned[state] = content
    unchanged = {path:value for path,value in before_files.items() if path not in planned}
    def verify_inputs() -> None:
        """Recheck ownership and immutable inputs around publication.
        Why: Concurrent file changes can invalidate a staged unit configuration.
        Args: None.
        How: Check the lease, paths, source digests, native inventory and unchanged destinations.
        Returns: None. Any mismatch stops publication.
        """
        require_lock(lock)
        check_parents()
        verify_native_inputs()
        if unit_payload(source) != payload or any(hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest
                                               for path,digest in sources.items()):
            raise RuntimeError('Systemd source changed during publication')
        if any(signature(path) != value for path,value in unchanged.items()):
            raise RuntimeError('Unchanged systemd file/provenance changed externally')
        if any(link_signature(path) != value for path,value in links.items() if value is not None):
            raise RuntimeError('Existing systemd alias changed externally')
    if not native and not planned and all(value is not None for value in links.values()):
        verify_inputs()
        return True
    transaction = None
    try:
        scope = 'native-selected-unit-configuration-and-provenance' if native else 'source-byte-integrity-and-unit-provenance'
        active = transaction = transaction_factory('systemd', scope, [], False)
        transaction.record.update({'role': 'systemd-files', 'runtime_scope': 'files-only', 'source_hashes': sources,
                                   'native_validation': 'pending', 'manager_activation': 'pending',
                                   'unchanged_files': {str(path): value for path, value in unchanged.items()}})
        if native_plan is not None:
            transaction.record.update({'validated_units': native_plan['units'], 'deferred_units': native_plan['deferred'],
                                       'native_inputs': native_plan['inputs'], 'native_search_paths': native_plan['search_paths'],
                                       'unit_directory': str(destination), 'unit_provenance': str(state),
                                       'unit_source_names': sorted(payload), 'unit_owned_names': sorted(files)})
        transaction._write_record()
        for path,content in planned.items():
            transaction.stage(path, content, mode=modes[path])
            entry = transaction.record['files'][-1]
            if entry['path'] != str(path) or entry['before'] != before_files[path]:
                raise RuntimeError('Systemd destination changed before staging')
        for path,link_before in links.items():
            transaction.stage_link(path, UNIT_ALIASES[path.name], before=link_before)
        if native:
            transaction.record['schema_version'] = 3
            transaction._write_record()
        def validate(candidates: dict[str, str]) -> bool:
            """Verify staged unit candidates before publication.
            Why: The transaction may publish only the bytes and unit set selected during planning.
            Args: candidates maps destination strings to staged files.
            How: Compare bytes and, for native publication, verify the private view and persist the successful validation scope.
            Returns: True for verified candidates, False for a mismatch. Invalid native inputs raise.
            """
            verify_inputs()
            if not all(Path(candidate).read_bytes() == planned[Path(path)] for path,candidate in candidates.items()):
                return False
            if native_plan is not None:
                unit_candidates = {path:candidate for path,candidate in candidates.items() if Path(path) != state}
                if validate_unit_candidates(destination, unit_candidates, active.directory,
                                            native_plan['units'], lock) is not True:
                    return False
                verify_inputs()
                active.record['native_validation'] = 'selected-verified'
                verify_unit_record(active.record)
                active._write_record()
            return True
        transaction.validate(validate)
        if observe_before_publish is not None:
            if observe_before_publish(transaction) is not True:
                raise RuntimeError('Prior manager observation failed')
            verify_inputs()
            if any(signature(path) != value for path,value in before_files.items()):
                raise RuntimeError('Systemd files changed during prior manager observation')
        transaction.publish()
        verify_inputs()
        if any(path.read_bytes() != content for path,content in planned.items()):
            raise RuntimeError('Published systemd bytes do not match')
        for link in transaction.record['links']:
            if link_signature(link['path']) != (link['before'] if link['before'] is not None else link['created']):
                raise RuntimeError('Published systemd alias changed externally')
        transaction.record['phase'] = 'unit_files_active'
        transaction._write_record()
        return True
    except Exception:
        if transaction is None or not transaction.publication_attempted():
            raise RuntimeError('Systemd files failed before publication; retain operation artifacts') from None
        try:
            verify_native_inputs()
            restored = transaction.rollback(lambda paths: True, lambda paths: True)
        except Exception:
            restored = False
        if not restored:
            try:
                transaction.record['phase'] = 'recovery_required'
                transaction._write_record()
            except Exception:
                pass
            raise RuntimeError('Systemd file recovery required; retain operation artifacts') from None
        raise RuntimeError('Systemd publication failed; prior selected files and owned aliases restored') from None


MANAGER_PROPERTIES = ('Id', 'Names', 'LoadState', 'ActiveState', 'SubState', 'FragmentPath', 'DropInPaths',
                      'UnitFileState', 'Job', 'NeedDaemonReload', 'InvocationID')


def manager_boot_id() -> str:
    """Read the running kernel boot identity.
    Why: Observations of systemd state cannot be replayed across boots.
    Args: None.
    How: Read and validate the Linux boot UUID.
    Returns: Canonical UUID string. Invalid data raises RuntimeError.
    """
    value = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
        raise RuntimeError('Manager boot identity is unavailable')
    return value


def _validate_manager_unit(record: "ConfigurationRecord", name: str, fields: dict[str, str], *,
                           allow_cron_start: bool = False) -> bool:
    """Validate systemd's observation against the verified file journal.
    Why: Only stable properties bound to the expected fragment can establish ownership.
    Args: record contains the verified unit scope, name selects one unit, fields contains manager properties and allow_cron_start permits polling a live cron job.
    How: Validate exact property keys, identities, paths, enablement and the relationship between process and active state.
    Returns: True only for a verified start that must be discarded and polled, False for stable state. Inconsistent properties raise.
    """
    required = set(MANAGER_PROPERTIES) | ({'MainPID'} if name.endswith('.service') else set())
    if (not isinstance(fields, dict) or set(fields) != required
            or any(not isinstance(value, str) or any(char in value for char in ('\0','\r','\n')) for value in fields.values())):
        raise ValueError('Invalid typed manager properties')
    target = UNIT_ALIASES.get(name, name)
    aliases = {alias for alias,value in UNIT_ALIASES.items() if value == target}
    names = fields['Names'].split()
    absent = fields['LoadState'] == 'not-found'
    valid_names = {name} if absent else {target, *aliases}
    pid = fields.get('MainPID', '0')
    starting = (allow_cron_start and target == 'cp-cron.service' and not absent
                and fields['ActiveState'] == 'activating' and fields['SubState'] == 'start'
                and bool(re.fullmatch('[1-9][0-9]{0,9}', fields['Job'])) and int(fields['Job']) < 2**32
                and pid != '0' and bool(fields['InvocationID']))
    if (fields['LoadState'] not in ('loaded', 'not-found')
            or fields['Id'] != (name if absent else target) or name not in names
            or (not absent and target not in names)
            or not set(names).issubset(valid_names) or len(names) != len(set(names))
            or (not starting and (fields['Job'] or fields['ActiveState'] not in ('active', 'inactive')))
            or fields['NeedDaemonReload'] not in ('yes', 'no')
            or not re.fullmatch(r'0|[1-9][0-9]{0,9}', pid) or int(pid) > 2**31 - 1
            or (fields['InvocationID'] and not re.fullmatch('[0-9a-f]{32}', fields['InvocationID']))):
        raise RuntimeError(f'Background manager identity or state requires operator review: {name}')
    if fields['ActiveState'] == 'inactive':
        stable = fields['SubState'] == 'dead' and pid == '0'
    else:
        stable = (fields['SubState'] in (('waiting', 'running', 'elapsed') if name.endswith('.timer')
                                         else ('running', 'exited')) and bool(fields['InvocationID'])
                  and (name.endswith('.timer') or pid != '0' or fields['SubState'] == 'exited'))
    families = unit_dropin_names({target, *aliases})
    allowed_dropins = {path for path in record['native_inputs']['dropins'] if Path(path).parent.name in families}
    allowed_dropins.update(str(Path(record['unit_directory']) / value) for value in record['unit_owned_names']
                           if '/' in value and Path(value).parent.name in families)
    dropins = fields['DropInPaths'].split()
    # systemd reports an installed alias of a disabled canonical service as indirect.
    enablement = fields['UnitFileState']
    recognized_state = enablement in ('enabled', 'disabled', 'static') or (
        enablement == 'indirect' and not aliases.isdisjoint(names))
    if ((not stable and not starting) or len(dropins) != len(set(dropins)) or not set(dropins).issubset(allowed_dropins)
            or (absent and (fields['ActiveState'] != 'inactive' or fields['FragmentPath']
                            or fields['UnitFileState'] or dropins or fields['InvocationID']))
            or (not absent and (fields['FragmentPath'] != str(Path(record['unit_directory']) / target)
                                or not recognized_state))):
        raise RuntimeError(f'Background manager fragment, drop-ins or state requires operator review: {name}')
    return starting


def _validate_manager_observation(record: "ConfigurationRecord", observation: object, names: Collection[str], boot: str) -> "ManagerObservation":
    """Validate a boot-bound manager snapshot.
    Why: Activation evidence needs observations of every selected unit on the same boot.
    Args: record identifies the native file scope, observation is the decoded snapshot, names selects units and boot is the expected UUID.
    How: Check the envelope and validate each unit's properties against the journal.
    Returns: Checked observation or an exception for an invalid envelope or properties.
    """
    if (not isinstance(observation, dict) or set(observation) != {'schema_version','scope','boot_id','units'}
            or type(observation.get('schema_version')) is not int
            or observation['schema_version'] != 1 or observation.get('scope') != 'background-manager-observation-only'
            or observation.get('boot_id') != boot or not isinstance(observation.get('units'), dict)
            or set(observation['units']) != set(names)):
        raise ValueError('Invalid bound manager observation')
    checked: dict[str, dict[str, str]] = {}
    for name, fields in observation['units'].items():
        _validate_manager_unit(record, name, fields)
        checked[name] = fields
    return {'schema_version': 1, 'scope': 'background-manager-observation-only', 'boot_id': boot, 'units': checked}


def background_activation_units(cron: dict[str, str]) -> tuple[str, ...]:
    """Select units to enable and start. Reject an unstable or unknown timer before replacing its files.
    Why: A previously configured cron timer has operator-owned enablement and runtime state.
    Args: cron contains the observed properties of the cron timer.
    How: Include all units for a new timer and preserve a recognized existing timer's policy.
    Returns: Tuple of units eligible for activation. Unstable state raises RuntimeError.
    """
    if cron.get('LoadState') == 'not-found':
        return BACKGROUND_UNITS
    if (cron.get('LoadState') != 'loaded' or cron.get('ActiveState') not in ('active', 'inactive')
            or cron.get('UnitFileState') not in ('enabled', 'disabled', 'indirect', 'static')):
        raise RuntimeError('Cannot establish stable cron timer settings for deployment')
    # daemon-reload applies updated timer files. Existing units already have a boot and run policy.
    return tuple(unit for unit in BACKGROUND_UNITS if unit != 'cp-cron.timer')


def background_wants(directory: Path, units: tuple[str, ...]) -> dict[Path, str]:
    """Map each selected canonical unit to its single managed boot link and relative target.
    Why: Native enablement must produce exactly the authorized boot links.
    Args: directory is the installed system unit directory and units selects canonical names.
    How: Derive timer and service target-wants paths and relative targets.
    Returns: Map of permitted link paths to target text.
    """
    return {directory / ('timers.target.wants' if name.endswith('.timer') else 'multi-user.target.wants') / name:
            '../' + name for name in units}


def verify_selected_background_state(before: "ManagerObservation", after: "ManagerObservation",
                                     preserved_cron: dict[str, str] | None = None) -> bool:
    """Require the observed run and boot policy after reload. Raise on an unconfirmed change.
    Why: A successful systemctl exit does not establish the selected manager state.
    Args: before and after are manager observations and preserved_cron optionally supplies the existing cron timer's policy.
    How: Check the observed service invocation, timer schedules and selected enablement against recorded expectations.
    Returns: True after independent confirmation. Mismatched state raises RuntimeError.
    """
    if set(after['units']) != set(BACKGROUND_UNITS):
        raise RuntimeError('Background selected unit inventory is incomplete')
    for name,fields in after['units'].items():
        if name.endswith('.timer') and fields['ActiveState'] == 'active' and fields['SubState'] not in ('waiting', 'running'):
            raise RuntimeError('Active timer has no confirmed schedule: ' + name)
        if name == 'cp-cron.timer' and preserved_cron is not None:
            if (fields['LoadState'] != 'loaded' or fields['NeedDaemonReload'] != 'no'
                    or any(fields[key] != preserved_cron[key] for key in ('ActiveState', 'UnitFileState'))):
                raise RuntimeError('Cron timer operator policy changed during activation')
            continue
        if (fields['ActiveState'] != 'active' or fields['UnitFileState'] != 'enabled'
                or fields['NeedDaemonReload'] != 'no'
                or (name == 'ls-gatekeeper.service' and (fields['SubState'] != 'running' or int(fields['MainPID']) <= 0))):
            raise RuntimeError('Background selected active state verification failed: ' + name)
    prior = before.get('units', {}).get('ls-gatekeeper.service', {}).get('InvocationID')
    if prior and after['units']['ls-gatekeeper.service']['InvocationID'] == prior:
        raise RuntimeError('Gatekeeper invocation did not change after restart')
    return True


class RuntimeReceipt(TypedDict, total=False):
    """Validated runtime history. After and error_type are present only in their recorded phases."""

    schema_version: int
    kind: str
    scope: str
    phase: str
    parent: str
    source_publication: str
    enablement: str
    boot_id: str
    units: list[str]
    before: "ManagerObservation"
    after: "ManagerObservation"
    attempts: list[dict[str, object]]
    error_type: str


def read_background_runtime(directory: str | Path, lock: "MaintenanceLock") -> RuntimeReceipt:
    """Validate bound history without dispatching or authorizing recovery commands.
    Why: Historical manager attempts require validation before recovery inspection.
    Args: directory identifies the operation and lock is the acquired maintenance lease.
    How: Validate bounded private JSON, parent operation, boot, unit publication, enablement, command sequence and observed states.
    Returns: Verified runtime receipt, preserving optional fields. Invalid or changed history raises.
    """
    from recovery import ConfigTransaction, require_lock
    require_lock(lock)
    def bound(value: object) -> Path:
        """Bind a path read from runtime context.
        Why: An operation may refer only to canonical local journal paths.
        Args: value is the decoded path field.
        How: Reject empty, relative, redirected or noncanonical names.
        Returns: Absolute path. Invalid input raises ValueError.
        """
        if not isinstance(value, str) or not value or '\0' in value:
            raise ValueError('Invalid runtime context path')
        path = Path(value)
        if not path.is_absolute() or str(path) != value or path.resolve() != path:
            raise ValueError('Runtime context path is not canonical')
        return path
    directory = bound(str(directory))
    def private_json(path: Path) -> object:
        """Read a stable private runtime document.
        Why: Recovery must detect redirected, oversized or concurrently replaced journals.
        Args: path names a file under its private journal directory.
        How: Check ownership, bounds and file identity, then decode JSON with duplicate-key rejection.
        Returns: Decoded JSON value. Unsafe files or invalid JSON raise.
        """
        metadata = path.parent.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
            raise ValueError('Runtime context directory must be private and owned')
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_mode & 0o077
                    or before.st_nlink != 1 or before.st_size > 2 * 1024**2):
                raise ValueError('Runtime context must be a bounded private owned regular file')
            data = stream.read(2 * 1024**2 + 1)
            after = path.lstat()
            keys = ('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns')
            if len(data) > 2 * 1024**2 or any(getattr(before,key) != getattr(after,key) for key in keys):
                raise RuntimeError('Runtime context changed while reading')
        def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
            """Decode a JSON object with unique keys.
            Why: A later duplicate could change the interpretation of stored history.
            Args: pairs contains the decoded members in source order.
            How: Build a dictionary and reject any previously seen key.
            Returns: Dictionary of unique fields. Duplicate keys raise ValueError.
            """
            result = {}
            for key,value in pairs:
                if key in result:
                    raise ValueError('Duplicate runtime context key')
                result[key] = value
            return result
        return json.loads(data, object_pairs_hook=unique)
    record = private_json(directory / 'background-runtime.json')
    required = {'schema_version','kind','scope','phase','parent','source_publication','enablement',
                'boot_id','units','before','attempts'}
    if (not isinstance(record, dict) or not required.issubset(record)
            or set(record) - required - {'after','error_type'}
            or type(record['schema_version']) is not int or record['schema_version'] not in (2, 3)
            or record['kind'] != 'background-runtime' or record['scope'] != 'attempts-and-selected-state-only'
            or record['units'] != list(BACKGROUND_UNITS)):
        raise ValueError('Unsupported or incomplete background runtime record')
    if record['boot_id'] != manager_boot_id():
        raise RuntimeError('Background runtime boot changed; external recovery review required')
    parent = bound(record['parent'])
    source = bound(record['source_publication'])
    if bound(record['enablement']) != directory or directory.parent != parent or source.parent != parent or source == directory:
        raise ValueError('Runtime context is outside its parent operation')
    operation = private_json(parent / 'upgrade.json')
    if not isinstance(operation, dict):
        raise ValueError('Invalid runtime parent record')
    configurations = operation.get('configurations', [])
    if (type(operation.get('schema_version')) is not int or operation['schema_version'] != 1
            or operation.get('kind') != 'upgrade' or not isinstance(configurations, list)
            or not isinstance(operation.get('context'), dict)
            or operation['context'].get('untracked_mutations_started') is not True
            or any(not isinstance(value, str) for value in configurations)
            or len(configurations) != len(set(configurations))
            or not {str(source),str(directory)}.issubset(configurations)):
        raise ValueError('Runtime context is not registered with its parent')
    unit = ConfigTransaction.load(source, lock)
    verify_unit_record(unit.record)
    if unit.record.get('phase') != 'unit_files_active' or 'manager_before_publication' not in unit.record:
        raise ValueError('Runtime context lacks prior validated publication facts')
    prior = unit.record['manager_before_publication']
    _validate_manager_observation(unit.record, prior, (*REQUIRED_UNITS, *UNIT_ALIASES), record['boot_id'])
    if any(value['NeedDaemonReload'] != 'no' for value in prior['units'].values()):
        raise ValueError('Runtime prior manager configuration was stale')
    linked = ConfigTransaction.load(directory, lock)
    # Version 2 always enabled and started every managed unit.
    cron = prior['units']['cp-cron.timer']
    selected = background_activation_units(cron) if record['schema_version'] == 3 else BACKGROUND_UNITS
    expected = {str(path): target for path, target in background_wants(Path(unit.record['unit_directory']), selected).items()}
    if (linked.record.get('role') != 'systemd-enablement-links' or linked.record.get('phase') != 'enablement_links_published'
            or linked.record.get('runtime_scope') != 'files-only' or linked.record['files']
            or linked.record.get('source_publication') != str(source)
            or len(linked.record['links']) != len(expected)
            or {entry['path']:entry['target'] for entry in linked.record['links']} != expected):
        raise ValueError('Runtime enablement scope is invalid')
    before = _validate_manager_observation(unit.record, record['before'], (*REQUIRED_UNITS, *UNIT_ALIASES), record['boot_id'])
    commands = [['systemctl','--system','--no-ask-password','daemon-reload'],
                ['systemctl','--system','--no-ask-password','start', *[name for name in selected if name.endswith('.timer')]],
                ['systemctl','--system','--no-ask-password','restart','ls-gatekeeper.service']]
    attempts = record['attempts']
    if not isinstance(attempts, list) or len(attempts) > 3:
        raise ValueError('Invalid runtime attempt inventory')
    for index,attempt in enumerate(attempts):
        base = {'command','deadline_seconds','outcome'}
        if (not isinstance(attempt, dict) or not base.issubset(attempt) or attempt['command'] != commands[index]
                or type(attempt['deadline_seconds']) is not int or attempt['deadline_seconds'] != 30):
            raise ValueError('Invalid runtime command or deadline')
        outcome = attempt['outcome']
        if outcome == 'attempting':
            valid = set(attempt) == base
        elif outcome == 'acknowledged':
            valid = set(attempt) == base | {'exit_code'} and type(attempt['exit_code']) is int and attempt['exit_code'] == 0
        elif outcome == 'uncertain':
            valid = (base | {'error_type'}).issubset(attempt) and not set(attempt) - base - {'error_type','exit_code'}
            valid = valid and isinstance(attempt['error_type'], str) and bool(attempt['error_type'])
            if 'exit_code' in attempt:
                valid = valid and type(attempt['exit_code']) is int and attempt['exit_code'] != 0
        else:
            valid = False
        if not valid or (index < len(attempts) - 1 and outcome != 'acknowledged'):
            raise ValueError('Invalid runtime attempt outcome')
    outcomes = [entry['outcome'] for entry in attempts]
    phase = record['phase']
    if (phase not in ('prepared','attempting','acknowledged','manager_uncertain','selected_active_verified')
            or (phase == 'prepared' and attempts)
            or (phase == 'attempting' and (not outcomes or outcomes[-1] != 'attempting'))
            or (phase == 'acknowledged' and (not outcomes or any(value != 'acknowledged' for value in outcomes)))
            or (phase == 'manager_uncertain' and (not isinstance(record.get('error_type'), str)
                or not record['error_type'] or (outcomes and outcomes[-1] == 'attempting')))
            or (phase != 'manager_uncertain' and 'error_type' in record)
            or (phase == 'selected_active_verified' and (outcomes != ['acknowledged'] * 3 or 'after' not in record))
            or ('after' in record and phase not in ('selected_active_verified','manager_uncertain'))):
        raise ValueError('Runtime phase contradicts its durable attempts')
    result: RuntimeReceipt = {
        'schema_version': record['schema_version'], 'kind': record['kind'], 'scope': record['scope'],
        'phase': phase, 'parent': str(parent), 'source_publication': str(source), 'enablement': str(directory),
        'boot_id': record['boot_id'], 'units': list(BACKGROUND_UNITS), 'before': before, 'attempts': attempts,
    }
    if 'error_type' in record:
        result['error_type'] = record['error_type']
    if 'after' in record:
        after = _validate_manager_observation(unit.record, record['after'], BACKGROUND_UNITS, record['boot_id'])
        verify_selected_background_state(before, after, cron if 'cp-cron.timer' not in selected else None)
        result['after'] = after
    require_lock(lock)
    return result


def _read_background_units(transaction: "ConfigTransaction", *, background_only: bool = False,
                           retry_cron: bool = False) -> "ManagerObservation":
    """Read bounded current manager facts without writing an operation journal.
    Why: Manager observations must correspond to the validated files and boot.
    Args: transaction supplies scope and lease, background_only selects activation units and retry_cron allows a bounded wait during deployment.
    How: Poll only a verified cron start, then read the entire inventory again within the same batch deadline.
    Returns: Verified manager observation. A query error or changed scope raises.
    """
    import subprocess
    import time
    from recovery import require_lock
    require_lock(transaction.lock)
    record = transaction.record
    verify_unit_record(record)
    properties = MANAGER_PROPERTIES
    boot = manager_boot_id()
    deadline: float | None = None

    def fingerprints() -> dict[str, object]:
        """Bind the files and aliases across a cron wait.
        Why: A new scan must not silently accept an operator edit during the wait.
        Args: None.
        How: Fingerprint the verified transaction's destinations in either publication phase.
        Returns: Current signatures by path, including absent destinations. Inspection errors propagate.
        """
        from recovery import link_signature, signature
        paths = [entry['path'] for entry in record['files']]
        paths.extend(record.get('unchanged_files', {}))
        return {**{path: signature(path) for path in paths},
                **{link['path']: link_signature(link['path']) for link in record['links']}}

    def remaining() -> float:
        """Bound each query and sleep during a cron overlap.
        Why: Restarts of the inventory scan must not renew the wait budget.
        Args: None.
        How: Limit the normal ten-second query timeout by the monotonic deadline.
        Returns: Positive seconds available or RuntimeError when the budget is exhausted.
        """
        seconds = 10.0 if deadline is None else min(10.0, deadline - time.monotonic())
        if seconds <= 0:
            raise RuntimeError('cp-cron.service overlap exceeded the manager observation deadline')
        return seconds

    def read(name: str) -> dict[str, str]:
        """Read one systemd unit under the transaction lease.
        Why: Polls and full scans need identical property and output bounds.
        Args: name is the selected canonical unit or alias.
        How: Query systemctl with the remaining timeout and parse each expected field once.
        Returns: The unit properties. Invalid output or a failed query raises RuntimeError.
        """
        require_lock(transaction.lock)
        selected = (*properties, 'MainPID') if name.endswith('.service') else properties
        command = ['systemctl', '--system', '--no-pager', 'show', name, '--property=' + ','.join(selected)]
        try:
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output, stderr=errors, timeout=remaining(),
                                        env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C', 'SYSTEMD_PAGER':'cat'})
                if result.returncode or output.tell() > 65536 or errors.tell():
                    raise ValueError('Manager query failed or output exceeded its bound')
                output.seek(0)
                fields = {}
                for line in output.read(65536).decode('utf-8').splitlines():
                    key, separator, value = line.partition('=')
                    if not separator or key in fields or key not in selected:
                        raise ValueError('Invalid manager property output')
                    fields[key] = value
                if set(fields) != set(selected):
                    raise ValueError('Incomplete manager properties')
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError(f'Background manager query failed for {name}; activation refused') from None
        return fields

    names = BACKGROUND_UNITS if background_only else (*REQUIRED_UNITS, *UNIT_ALIASES)
    original = None
    pending = None
    observed: dict[str, dict[str, str]] = {}
    while len(observed) < len(names):
        name = pending or names[len(observed)]
        fields = read(name)
        if _validate_manager_unit(record, name, fields, allow_cron_start=retry_cron):
            if deadline is None:
                from cron import BATCH_SECONDS
                deadline = time.monotonic() + BATCH_SECONDS
                original = fingerprints()
            pending = name
            observed.clear()
            time.sleep(min(1.0, remaining()))
            if manager_boot_id() != boot:
                raise RuntimeError('Manager boot changed during observation')
        elif pending:
            if fields['LoadState'] != 'loaded' or fields['ActiveState'] != 'inactive':
                raise RuntimeError(f'Expected idle cron service after activation: {name}')
            # The poll only establishes idleness. Start the full scan from the first unit.
            pending = None
            verify_unit_record(record)
        else:
            observed[name] = fields
    require_lock(transaction.lock)
    verify_unit_record(record)
    if manager_boot_id() != boot:
        raise RuntimeError('Manager boot changed during observation')
    if original is not None and original != fingerprints():
        raise RuntimeError('Systemd files changed during cron wait')
    remaining()
    return {'schema_version':1, 'scope':'background-manager-observation-only', 'boot_id':boot, 'units':observed}


def snapshot_background_units(transaction: "ConfigTransaction", *, background_only: bool = False,
                              before_publication: bool = False) -> "ManagerObservation":
    """Record read-only manager identities; this does not provide runtime recovery.
    Why: A stored observation must identify the publication phase that supplied its inputs.
    Args: transaction is the leased configuration operation, background_only limits unit selection and before_publication selects the validated staging phase.
    How: Require the expected phase and append the verified manager snapshot to the journal.
    Returns: Stored observation. Phase, query or write errors propagate.
    """
    from recovery import require_lock
    require_lock(transaction.lock)
    record = transaction.record
    if before_publication and background_only:
        raise ValueError('Prior publication observation requires the full canonical/alias inventory')
    if record.get('phase') != ('validated' if before_publication else 'unit_files_active'):
        raise RuntimeError('Manager observation requires the expected validated publication phase')
    if not isinstance(record.get('manager_observations', []), list):
        raise RuntimeError('Invalid prior manager observations')
    observation = _read_background_units(transaction, background_only=background_only, retry_cron=True)
    record.setdefault('manager_observations', []).append(observation)
    transaction._write_record()
    return observation


def inspect_background_recovery(directory: Path | str, lock: "MaintenanceLock") -> "ManagerObservation":
    """Check current ownership prerequisites only; never authorize or dispatch replay.
    Why: Changing manager state requires stable ownership evidence.
    Args: directory identifies the activation history and lock is the host maintenance lease.
    How: Check publication and link evidence, validate original files and compare two independent manager observations.
    Returns: Final observation. Uncertain ownership or changed inputs raise.
    """
    from recovery import ConfigTransaction, content_metadata, link_signature, require_lock, signature
    runtime = read_background_runtime(directory, lock)
    if runtime['phase'] != 'selected_active_verified':
        raise RuntimeError('Incomplete or uncertain activation cannot establish current recovery ownership')
    unit = ConfigTransaction.load(runtime['source_publication'], lock)
    linked = ConfigTransaction.load(runtime['enablement'], lock)
    expected = [json.dumps(transaction.record, sort_keys=True) for transaction in (unit,linked)]
    def check_inputs() -> dict[str, object]:
        """Fingerprint the recorded files and links.
        Why: Recovery inspection must detect changes across independent manager reads.
        Args: None.
        How: Reload both journals and compare physical entries with the published generations.
        Returns: Map of paths to current fingerprints. Drift raises RuntimeError.
        """
        require_lock(lock)
        physical: dict[str, object] = {}
        for transaction,saved in zip((unit, linked), expected, strict=True):
            loaded = ConfigTransaction.load(transaction.directory, lock)
            if json.dumps(loaded.record, sort_keys=True) != saved:
                raise RuntimeError('Background recovery configuration journal changed')
            loaded.rollback_candidates()
            for entry in loaded.record['files']:
                current = signature(entry['path'])
                candidate = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
                if (not entry['publish_attempted'] or current is None
                        or content_metadata(current) != content_metadata(candidate)):
                    raise RuntimeError('Background recovery candidate changed; ownership unknown')
                physical[entry['path']] = current
            for link in loaded.record['links']:
                owned = link['before'] if link['before'] is not None else link['created']
                current_link = link_signature(link['path'])
                if owned is None or current_link != owned:
                    raise RuntimeError('Background recovery link ownership changed')
                physical[link['path']] = current_link
        return physical
    def check_current(observation: "ManagerObservation") -> None:
        """Check the observed manager state for recovery eligibility.
        Why: A busy child or replaced service invalidates the recorded ownership.
        Args: observation contains current properties for canonical units and aliases.
        How: Compare the selected units with the verified final receipt and require idle children and consistent aliases.
        Returns: None. Stale or busy state raises RuntimeError.
        """
        _validate_manager_observation(unit.record, observation, (*REQUIRED_UNITS,*UNIT_ALIASES), runtime['boot_id'])
        values = observation['units']
        if any(fields['LoadState'] != 'loaded' or fields['NeedDaemonReload'] != 'no' for fields in values.values()):
            raise RuntimeError('Background recovery requires current loaded manager configuration')
        for name in BACKGROUND_UNITS:
            if values[name] != runtime['after']['units'][name]:
                raise RuntimeError('Background recovery selected ownership changed: ' + name)
        for name in set(REQUIRED_UNITS) - set(BACKGROUND_UNITS):
            if values[name]['ActiveState'] != 'inactive' or values[name]['MainPID'] != '0':
                raise RuntimeError('Background child service is busy; recovery refused: ' + name)
        for alias,target in UNIT_ALIASES.items():
            if any(values[alias][key] != value for key,value in values[target].items() if key != 'Names'):
                raise RuntimeError('Background recovery alias ownership changed: ' + alias)
    physical = check_inputs()
    if validate_unit_restoration(unit) is not True:
        raise RuntimeError('Original background configuration is not verified')
    before = _read_background_units(unit)
    check_current(before)
    after = _read_background_units(unit)
    check_current(after)
    if before != after:
        raise RuntimeError('Background recovery manager state changed during observation')
    if check_inputs() != physical:
        raise RuntimeError('Background recovery physical inputs changed during observation')
    if read_background_runtime(directory, lock) != runtime:
        raise RuntimeError('Background recovery runtime history changed')
    require_lock(lock)
    return after


def plan_background_enablement(transaction: 'ConfigTransaction') -> dict[Path, str]:
    """Check actual install rules in a private root before bounded live link creation.
    Why: Unexpected install rules must never create arbitrary links on the host.
    Args: transaction is the native unit publication under the current lease.
    How: Project fragments into a private root, run systemctl enable there and compare changes with the allowed boot links.
    Returns: Validated map of live link paths to relative targets. Conflicts or native failures raise.
    """
    import subprocess
    from recovery import _is_link_signature, link_signature, require_lock, signature
    require_lock(transaction.lock)
    record = transaction.record
    if record.get('phase') != 'unit_files_active':
        raise RuntimeError('Background enablement requires successful native file publication')
    verify_unit_record(record)
    directory = Path(record['unit_directory'])
    anchor = directory.parents[2]
    selected = background_activation_units(record['manager_before_publication']['units']['cp-cron.timer'])
    expected = background_wants(directory, selected)
    with tempfile.TemporaryDirectory(prefix='enablement-view-', dir=transaction.directory) as temporary:
        view = Path(temporary)
        for path in [*(directory / name for name in record['unit_owned_names']),
                     *(Path(name) for name in record['native_inputs']['dropins'])]:
            if not path.is_relative_to(anchor):
                raise RuntimeError('Background enablement cannot project external unit lookup paths')
            target = view / path.relative_to(anchor)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        private_units = view / directory.relative_to(anchor)
        for entry in record['links']:
            (private_units / Path(entry['path']).name).symlink_to(entry['target'])
        for name in ('timers.target', 'multi-user.target'):
            (private_units / name).write_text('[Unit]\nDescription=Private install-rule target\n')
        def inventory() -> "dict[str, FileSignature | LinkSignature | OtherEntry | None]":
            """Fingerprint the private enablement view.
            Why: The comparison must distinguish added links from modified existing entries.
            Args: None.
            How: Walk files and links under the private root and collect their separate signatures.
            Returns: Map of relative names to filesystem signatures.
            """
            return {str(path.relative_to(view)):link_signature(path) if path.is_symlink() else signature(path)
                    for path in view.rglob('*') if path.is_symlink() or not path.is_dir()}
        before = inventory()
        try:
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                result = subprocess.run(['systemctl', '--root=' + str(view), '--no-reload', 'enable', *selected],
                    stdin=subprocess.DEVNULL, stdout=output, stderr=errors, timeout=30,
                    env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C', 'SYSTEMD_PAGER':'cat'})
                diagnostics = []
                oversized = False
                for stream in (output, errors):
                    oversized = oversized or stream.tell() > 8192
                    stream.seek(0)
                    diagnostics.append(stream.read(8192))
                with tempfile.NamedTemporaryFile(prefix='enablement-', suffix='.log',
                                                 dir=transaction.directory, delete=False) as log:
                    log.write(b''.join(diagnostics))
                if result.returncode or oversized:
                    raise RuntimeError('Native background enablement failed; inspect private diagnostics')
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError('Native background enablement unavailable or timed out') from None
        after = inventory()
        wanted = {str(path.relative_to(anchor)):path for path in expected}
        if any(after.get(path) != value for path,value in before.items()) or set(after) - set(before) != set(wanted):
            raise RuntimeError('Native background enablement differs from the bounded link plan; operator review required')
        for relative,path in wanted.items():
            node = after[relative]
            if (not _is_link_signature(node)
                    or os.path.normpath(Path('/') / Path(relative).parent / node['target'])
                    != str(Path('/') / directory.relative_to(anchor) / path.name)):
                raise RuntimeError('Native background enablement produced an unexpected target')
        require_lock(transaction.lock)
        verify_unit_record(record)
    return expected


def install_units(source: Path | str, destination: Path | str, run: Callable[[list[str]], object]) -> None:
    """Install canonical units and their supported aliases.
    Why: Legacy unit names can otherwise leave a second cron timer enabled.
    Args: source is the package unit directory, destination the installation directory and run executes manager commands.
    How: Stop a conflicting legacy timer, remove its old enable link, publish units and recreate the defined aliases.
    Returns: None. Failed commands or filesystem operations propagate.
    """
    source, destination = Path(source), Path(destination)
    files = unit_payload(source)
    # Stop the old identity before replacing it; never disable a different timer by alias afterward.
    legacy_timer = destination / "ls-cron.timer"
    correct_alias = (legacy_timer.is_symlink()
                     and os.path.normpath(os.path.join(destination, os.readlink(legacy_timer)))
                     == os.path.normpath(destination / "cp-cron.timer"))
    if os.path.lexists(legacy_timer) and not correct_alias:
        run(["systemctl", "disable", "--now", "ls-cron.timer"])
    # Remove only this legacy enable link; both public names resolve to one timer.
    legacy_enable = destination / "timers.target.wants/ls-cron.timer"
    if legacy_enable.is_symlink():
        legacy_enable.unlink()
    for name, entry in files.items():
        install_file(entry, destination / name)
    for name, target in UNIT_ALIASES.items():
        path = destination / name
        if os.path.lexists(path):
            path.unlink()
        path.symlink_to(target)


def activate_units(run: Callable[[list[str]], object], units: tuple[str, ...] = BACKGROUND_UNITS) -> None:
    """Reload installed files and activate selected units. The caller verifies preserved cron settings.
    Why: File publication is separate from starting manager units.
    Args: run executes systemctl commands and units selects activation targets.
    How: Reload the manager, enable and start the selected units and restart the gatekeeper.
    Returns: None. Command failures propagate through run.
    """
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--force", "--now", *units])
    run(["systemctl", "restart", "ls-gatekeeper.service"])
