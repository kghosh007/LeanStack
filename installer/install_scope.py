"""Paths and runtime state written by each live installer stage."""

import os
from pathlib import Path
from contextlib import nullcontext

from deployment import COMMANDS, HELPERS, UNIT_ALIASES, unit_payload


REPOSITORIES = {
    'etc/apt/keyrings/sury-php.gpg', 'etc/apt/sources.list.d/sury-php.list',
    'etc/apt/trusted.gpg.d/angie-signing.gpg', 'etc/apt/sources.list.d/angie.list',
}
LEGACY_COMMANDS = ('cpctl', 'cp-upgrade', 'cp-gatekeeper', 'cp-nginx-linter', 'cp-cron-queue',
                   'cp-cf-sync', 'cp-watcher', 'cp-autoupdate', 'cp-db-tune')
TLS_ASSETS = ('etc/angie/tls_session_ticket.key', 'etc/angie/ssl/default.key', 'etc/angie/ssl/default.crt')
REGISTRY = ('var/lib/lsctl/sites.db', 'var/lib/cpctl/sites.db')
NATIVE_UNITS = ('angie.service', 'mariadb.service', 'valkey.service', 'valkey-server.service', 'disable-thp.service')
THP = ('sys/kernel/mm/transparent_hugepage/enabled', 'sys/kernel/mm/transparent_hugepage/defrag')


def unit_links(units, root=Path('/')):
    """Enumerate the named systemd entries in standard persistent enablement directories."""
    unit_directory = root / 'etc/systemd/system'
    targets = {unit_directory}
    targets.update(unit_directory / name for name in ('basic.target.wants', 'multi-user.target.wants',
                                                       'timers.target.wants'))
    for suffix in ('*.wants', '*.requires', '*.upholds'):
        targets.update(path for path in unit_directory.glob(suffix) if path.is_dir() and not path.is_symlink())
    names = set(units) | {'mysql.service', 'mysqld.service', 'redis.service', 'redis-server.service'}
    return {(directory / name).relative_to(root).as_posix() for directory in targets for name in names}


def paths_with_parents(paths, root):
    result = set(paths)
    for name in paths:
        for parent in Path(name).parents:
            if parent == Path('.') or os.path.lexists(root / parent):
                break
            result.add(parent.as_posix())
    return result


def record(receipt, label, paths=(), **kwargs):
    """Track only live host mutations. Offline render keeps its existing path."""
    if receipt is None:
        return nullcontext()
    return receipt.step(label, paths_with_parents(paths, receipt.root), **kwargs)


def native_units(php_versions):
    return (*NATIVE_UNITS, *(f'php{version}-fpm.service' for version in php_versions))


def repository_paths(root):
    base = root / 'etc/apt/sources.list.d'
    return REPOSITORIES | {path.relative_to(root).as_posix()
                           for suffix in ('list', 'sources') for path in base.glob(f'*ondrej-ubuntu-php*.{suffix}')}


def php_enablement(versions):
    return {f'etc/php/{version}/{sapi}/conf.d/{priority}-{module}.ini'
            for version in versions for sapi in ('cli', 'fpm') for priority, module in
            (('20', 'igbinary'), ('20', 'redis'), ('25', 'redis'), ('20', 'apcu'))}


def host_paths(repo):
    snippets = {f'etc/angie/snippets/{path.name}' for path in (repo / 'core/snippets').glob('*.conf')}
    return snippets | set(TLS_ASSETS) | {
        'etc/valkey', 'var/lib/valkey', 'etc/angie/http.d', 'etc/angie/cache-zones',
        'etc/angie/tenant-custom', 'var/log/angie',
    }


def control_paths(repo):
    sources = repo / 'core'
    binaries = {path.name for path in (sources / 'bin').iterdir()
                if path.is_file() and not path.is_symlink() and not path.name.startswith(('.', 'cp-'))}
    templates = {f'etc/lsctl/templates/{path.name}' for path in (sources / 'templates').iterdir()}
    return templates | {f'usr/local/bin/{name}' for name in binaries | set(COMMANDS) | set(LEGACY_COMMANDS)} | {
        *(f'etc/lsctl/lib/{name}' for name in HELPERS),
        'etc/lsctl/profiles.yaml', 'etc/leanstack/version.json', 'etc/logrotate.d/leanstack',
        'var/log/lsctl', 'var/lib/lsctl', 'etc/cpctl', 'var/lib/cpctl', 'var/log/cpctl',
    }


def registry_paths(root):
    """Record a registry and SQLite sidecars at the actual canonical location."""
    result = set()
    for name in REGISTRY:
        path = root / name
        parent = path.parent.resolve()
        if parent not in {root / Path(value).parent for value in REGISTRY}:
            raise ValueError(f'Redirected installer registry: {path}')
        result.update(str((parent / (path.name + suffix)).relative_to(root)) for suffix in ('', '-wal', '-shm', '-journal'))
    return result


def background_paths(repo, root):
    """Use the same systemd payload inventory as the installer writer."""
    files = unit_payload(repo / 'systemd')
    units = {name for name in files if '/' not in name} | set(UNIT_ALIASES)
    from install_recovery import REVISION_MARKER
    return unit_links(units, root) | {f'etc/systemd/system/{name}' for name in files} | {REVISION_MARKER}
