"""MariaDB durability policy shared by the installer, upgrade and tuner."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from uuid import uuid4


FLUSH = 'innodb_flush_log_at_trx_commit'
COMMIT_DEFAULT = 1
RELAXED_RISK = ('A host failure can lose acknowledged writes since the last redo flush. '
                'The usual interval is about one second and can be longer.')
PROFILE_NAME = '99-leanstack-highqps.cnf'
PROFILE_DIRS = ('conf.d', 'mariadb.conf.d')
PROFILE_SEAL = '# LeanStack managed MariaDB profile v1 sha256='
MIGRATION_SEAL = '# LeanStack migrated MariaDB policy v1 sha256='
OPT_IN = 'etc/leanstack/db-policy.json'
DAY = 86400
OPTION = re.compile(r'^([\w-]+)\s*(?:=\s*(.*))?$')
SERVER_GROUPS = {'client-server', 'server', 'mysqld', 'mariadb', 'mariadbd', 'galera'}
VERSION_GROUP = re.compile(r'^(mysqld|mariadb|mariadbd)-(\d+\.\d+)$')
POLICY_OPTIONS = {FLUSH, 'log_bin', 'skip_log_bin', 'disable_log_bin', 'server_id', 'sync_binlog',
                  'binlog_expire_logs_seconds', 'expire_logs_days', 'log_basename', 'datadir'}
LIVE_CHAIN = ('log_bin', 'log_bin_basename', 'server_id', 'sync_binlog', 'expire_logs_days',
              'binlog_expire_logs_seconds', 'gtid_domain_id', 'log_slave_updates', 'read_only',
              'log_bin_index', 'relay_log', 'relay_log_index', 'wsrep_on')
LEGACY_TUNING = re.compile(
    r'^(\s*(?:max_connections|innodb_buffer_pool_size|innodb_log_file_size|innodb_io_capacity(?:_max)?|'
    r'innodb_(?:read|write)_io_threads|innodb_flush_neighbors|(?:sort|join|read|read_rnd)_buffer_size|'
    r'aria_pagecache_buffer_size|table_open_cache_instances)\s*=\s*)\d+[KM]?$', re.M)
LEGACY_PROFILES = {
    # Complete historical installer, upgrader and tuner shapes with hardware values masked.
    'c32392eaebf4beefe205000309ef68e4bae98de95c16562d8d4fdf95474af9db',
    'ede0a61bb8acbd4380d613ab07822fc9da4b0fd059a2dd84a4ceb261faaed536',
    '9661945eadf04e159d77d38d4ca34d43689de8e540a2d905fac6d0f083d36798',
}


class PolicyError(ValueError):
    """An input or candidate needs an operator decision before publication."""


def _digest(text):
    return sha256(text.encode()).hexdigest()


def _profile_owner(path, content):
    metadata = path.lstat()
    if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o022:
        return 'operator'
    header, _, body = content.partition('\n')
    if header == PROFILE_SEAL + _digest(body):
        return 'managed'
    if header == MIGRATION_SEAL + _digest(body):
        return 'migrated'
    if _digest(LEGACY_TUNING.sub(r'\1{hardware}', content)) in LEGACY_PROFILES:
        return 'legacy'
    return 'operator'


def _option(line):
    match = OPTION.fullmatch(line)
    if not match:
        return None, None
    name = match[1].lower().replace('-', '_').removeprefix('loose_')
    return name, match[2]


def _values(raw, path, version):
    group = ''
    for number, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith(('#', ';')):
            continue
        group_match = re.fullmatch(r'\[([^]]+)\]\s*(?:[#;].*)?', line)
        if group_match:
            group = group_match[1]
            continue
        location = f'{path}:{number}'
        if line.startswith('!'):
            try:
                directive, target = shlex.split(line, comments=True)
            except ValueError as error:
                raise PolicyError(f'Invalid MariaDB include at {location}') from error
            if directive not in ('!include', '!includedir'):
                raise PolicyError(f'Unknown MariaDB directive at {location}')
            yield directive, target, location
            continue
        name, value = _option(line)
        if name not in POLICY_OPTIONS:
            continue
        version_group = VERSION_GROUP.fullmatch(group)
        if group in SERVER_GROUPS or (version_group and version and version_group[2] == version):
            yield name, _value(value, location), location
        elif version_group and not version:
            raise PolicyError(f'Determine the MariaDB version for {location} before applying policy')


def _value(value, location):
    if value is None:
        return None
    try:
        tokens = shlex.split(value, comments=True)
    except ValueError as error:
        raise PolicyError(f'Invalid MariaDB option at {location}') from error
    return ' '.join(tokens).split(' ;', 1)[0].strip()


def _under_root(root, path):
    path = Path(path)
    return path if path.is_relative_to(root) else root / path.relative_to('/')


def _option_files(root, mysql_dir, profiles, overlay, version):
    primary = mysql_dir / 'my.cnf'
    files = [primary]
    alternate = root / 'etc/my.cnf'
    if alternate != primary and alternate.is_file():
        files.insert(0, alternate)
    if not os.path.lexists(primary) and primary not in overlay:
        # Offline rendering before MariaDB's packaged my.cnf exists.
        directories = {mysql_dir / name for name in PROFILE_DIRS}
        files[-1:] = sorted(directories) + [path for path in profiles if path.parent not in directories]
    return [entry for path in files for entry in _read_options(path, root, overlay, version, ())]


def _read_options(path, root, overlay, version, chain):
    target = path.resolve()
    if root != Path('/') and not target.is_relative_to(root):
        if not path.is_symlink():
            raise PolicyError(f'MariaDB include escapes the target root at {path}')
        target = _under_root(root, target)
        if not target.resolve().is_relative_to(root):
            raise PolicyError(f'MariaDB symlink target escapes the target root at {path}')
    if target in chain or len(chain) >= 16:
        raise PolicyError(f'Circular or deeply nested MariaDB include at {path}')
    chain = (*chain, target)
    children = {file for file in overlay if file.parent in {path, target}}
    if target.is_dir() or children:
        for child in sorted(set(target.glob('*.cnf')) | children):
            yield from _read_options(child, root, overlay, version, chain)
        return
    staged = overlay.get(path, overlay.get(target))
    if target.exists() and (not target.is_file() or target.stat().st_mode & 0o002):
        return  # MariaDB ignores world-writable option files.
    if staged is None and not target.exists():
        return
    content = staged if staged is not None else target.read_text()
    for name, value, source in _values(content, path, version):
        if name.startswith('!'):
            if not Path(value).is_absolute():
                raise PolicyError(f'Use an absolute MariaDB include path at {source}')
            yield from _read_options(_under_root(root, value), root, overlay, version, chain)
        else:
            yield path, name, value, source


def _effective(options):
    values = {}
    for _, name, value, source in options:
        if name in ('skip_log_bin', 'disable_log_bin'):
            if str(value).lower() not in ('0', 'off', 'false'):
                values['log_bin'] = (False, source)
        elif name == 'log_bin':
            values[name] = (True, source)
            values['log_bin_path'] = (value, source)
        else:
            values[name] = (value, source)
    return values


def _int_option(value, source):
    try:
        return int(value)
    except (ValueError, TypeError) as error:
        raise PolicyError(f'Invalid integer MariaDB option at {source}') from error


def _read_opt_in(root):
    path = root / OPT_IN
    if not path.exists():
        return None
    try:
        settings = json.loads(path.read_text())
    except (ValueError, OSError) as error:
        raise PolicyError(f'Invalid JSON at {path}') from error
    keys = {'server_id', 'retention_seconds', 'recovery_window_seconds', 'expected_bytes_per_day'}
    if type(settings) is not dict or set(settings) != {'binlog'} or type(settings['binlog']) is not dict:
        raise PolicyError(f'Expected one binlog policy object at {path}')
    binlog = settings['binlog']
    if set(binlog) != keys or any(type(value) is not int or value <= 0 for value in binlog.values()):
        raise PolicyError(f'Expected positive integer binlog settings at {path}')
    if binlog['server_id'] > 2**32 - 1 or binlog['retention_seconds'] > 2**31 - 1:
        raise PolicyError(f'Binlog server ID or retention is outside MariaDB limits at {path}')
    if binlog['retention_seconds'] < binlog['recovery_window_seconds']:
        raise PolicyError(f'Binlog retention must cover the recovery window at {path}')
    return binlog


def _binlog_space(root, options, live, request, *, enabling):
    datadir = Path(live.get('datadir') or options.get('datadir', ('/var/lib/mysql',))[0])
    if not datadir.is_absolute():
        raise PolicyError('Binlog opt-in requires an absolute MariaDB datadir')
    log_path = live.get('log_bin_basename') or options.get('log_bin_path', (None,))[0]
    location = _under_root(root, (datadir / log_path).parent if log_path else datadir)
    while not location.exists() and location != root:
        location = location.parent
    space = os.statvfs(location)
    available = space.f_bavail * space.f_frsize
    projected = (request['expected_bytes_per_day'] * request['retention_seconds'] + DAY - 1) // DAY
    required = projected + max(256 * 1024**2, projected // 10)
    sufficient = available >= required and (space.f_favail < 0 or space.f_favail >= 16)
    if enabling and not sufficient:
        raise PolicyError(f'Binlog storage at {location} needs {required} free bytes and 16 free inodes '
                          f'({available} bytes and {space.f_favail} inodes available)')
    return {'path': str(location), 'required_bytes': required, 'available_bytes': available,
            'available_inodes': space.f_favail, 'sufficient': sufficient}


def _binlog_settings(root, options, live, origins, request):
    if request is None:
        return {}, None
    configured = options.get('log_bin', (None,))[0]
    wanted = {'server_id': request['server_id'], 'sync_binlog': 1,
              'binlog_expire_logs_seconds': request['retention_seconds']}
    for name, expected in wanted.items():
        if name in options and _int_option(*options[name]) != expected:
            raise PolicyError(f'Binlog opt-in conflicts with {name} at {options[name][1]}')
    if 'expire_logs_days' in options:
        days, path = options['expire_logs_days']
        try:
            matches = float(days) * DAY == request['retention_seconds']
        except (TypeError, ValueError):
            matches = False
        if not matches:
            raise PolicyError(f'Binlog opt-in conflicts with retention at {path}')
    if live.get('log_bin') == 'ON':
        if any(str(live.get(name)) != str(value) for name, value in wanted.items()):
            raise PolicyError('Binlog opt-in differs from the running recovery chain. Preserve it and review the policy file.')
        return {}, _binlog_space(root, options, live, request, enabling=False)
    if live.get('log_bin') == 'OFF' and origins.get('log_bin') == 'COMMAND-LINE':
        raise PolicyError('MariaDB startup arguments disable binary logging. Review them before opting in.')
    replica = live.get('replica_channels_configured') or live.get('wsrep_on') == 'ON'
    if 'server_id' in live and (replica or live.get('replica_channels_configured') is None
                                or live['server_id'] != '1' or origins.get('server_id') != 'COMPILE-TIME'):
        if str(live['server_id']) != str(request['server_id']):
            raise PolicyError('Binlog opt-in must keep the running MariaDB server_id')
    if configured is False and 'log_bin' in options:
        raise PolicyError(f'Binlog opt-in conflicts with disabled logging at {options["log_bin"][1]}')
    if not configured:
        wanted['log_bin'] = 'leanstack-bin'
    return ({name: value for name, value in wanted.items() if name not in options},
            _binlog_space(root, options, live, request, enabling=True))


def _backup_exposure(root):
    now = datetime.now(timezone.utc)
    stamp = None
    folder = root / 'var/backups/lsctl'
    for candidate in folder.glob('[!.]*/manifest.json'):
        try:
            record = json.loads(candidate.read_text())
            if (record['verification'] == 'structurally_verified' and record['mariadb_required'] is True
                    and 'selected_tenant' not in record):
                date = datetime.fromisoformat(record['started_at'].replace('Z', '+00:00'))
                if date.tzinfo is not None and date <= now and (stamp is None or date > stamp):
                    stamp = date
        except (OSError, KeyError, AttributeError, TypeError, ValueError):
            continue
    if stamp is None:
        return {'last_verified_backup': None, 'backup_age_seconds': None}
    return {'last_verified_backup': stamp.isoformat(),
            'backup_age_seconds': int((now - stamp).total_seconds())}


@dataclass
class DatabasePolicy:
    """Resolved startup policy, live policy and writer ownership for one host."""

    root: Path
    mysql_dir: Path
    profiles: dict
    configured: dict
    flush: int | None
    source: str
    live: dict
    origins: dict
    version: str | None
    notices: list = field(default_factory=list)
    emit_flush: bool = False
    apply_flush: bool = False
    binlog: dict = field(default_factory=dict)
    binlog_space: dict | None = None
    opt_in: bool = False

    @property
    def can_retune(self):
        """Require proven ownership of every existing profile before changing tuning values."""
        return all(owner in ('managed', 'missing') for owner, _ in self.profiles.values())

    def summary(self, current=None, configured=None):
        """Return actionable desired and observed values, including backup exposure."""
        current = self.live if current is None else current
        running_log = current.get('log_bin')
        configured_values = self.configured if configured is None else configured
        configured_log = configured_values.get('log_bin', (False,))[0]
        desired_log = configured_log or bool(self.binlog.get('log_bin'))
        disk_flush = configured_values.get(FLUSH, (str(COMMIT_DEFAULT),))[0]
        startup_override = self.origins.get('log_bin') == 'COMMAND-LINE'
        needs_restart = running_log == 'OFF' and configured_log is True and not startup_override
        return {'flush_target': self.flush, 'flush_source': self.source, 'flush_live': current.get(FLUSH),
                'flush_configured': int(disk_flush), 'binlog_sync_live': current.get('sync_binlog'),
                'flush_can_apply': self.apply_flush, 'relaxed_write_risk': RELAXED_RISK if
                2 in (self.flush, _reported_flush(current)) else None,
                'binlog_live': running_log, 'binlog_configured': configured_log, 'binlog_target': desired_log,
                'binlog_space': self.binlog_space, 'restart_required': needs_restart,
                'binlog_restart_required': needs_restart, 'binlog_startup_override': startup_override,
                'backup_exposure': _backup_exposure(self.root) if running_log == 'OFF' else None,
                'notices': self.notices}

    def render(self, path, body):
        """Preserve operator files and interpolate only resolved durability settings."""
        owner, original = self.profiles[path]
        if owner == 'operator' or (owner == 'missing' and not self.can_retune):
            return None
        lines = dict(self.binlog)
        if self.emit_flush:
            lines[FLUSH] = self.flush
        if owner in ('managed', 'migrated', 'legacy'):
            for name, value, _ in _values(original, path, self.version):
                if (owner != 'legacy' and name in POLICY_OPTIONS - {FLUSH}
                        or name == FLUSH and not self.apply_flush):
                    lines.setdefault(name, value)
        seal = PROFILE_SEAL
        if not self.can_retune:
            # A historical fingerprint establishes the policy lines. Keep variable tuning edits.
            prior = original if owner == 'legacy' else original.partition('\n')[2]
            body = ''.join(line for line in prior.splitlines(keepends=True)
                           if _option(line.strip())[0] not in POLICY_OPTIONS)
            if owner in ('legacy', 'migrated'):
                seal = MIGRATION_SEAL
        header, _, data = body.partition('\n')
        settings = ''.join(f'{name} = {value}\n' if value is not None else f'{name}\n'
                           for name, value in sorted(lines.items()))
        content = f'{header}\n{settings}{data}'
        return seal + _digest(content) + '\n' + content


def _reported_flush(live):
    value = live.get(FLUSH)
    return int(value) if str(value) in ('0', '1', '2', '3') else None


def _flush_target(options, profiles, live, origins):
    observed = _reported_flush(live)
    flush_options = [entry for entry in options if entry[1] == FLUSH]
    ownership = lambda entry: profiles.get(entry[0], ('operator',))[0]
    external = [entry for entry in flush_options if ownership(entry) == 'operator']
    latest = flush_options[-1] if flush_options else None
    owned_match = (latest and ownership(latest) in ('managed', 'migrated')
                   and latest[2] == str(observed) == str(COMMIT_DEFAULT))
    if (origins.get(FLUSH) in ('SQL', 'COMMAND-LINE') and observed is not None
            and (origins[FLUSH] == 'COMMAND-LINE' or not owned_match)
            and (not external or external[-1][2] != str(observed))):
        return observed, f'running MariaDB {origins[FLUSH]} override', False, False
    if external:
        _, _, value, source = external[-1]
        target = _int_option(value, source)
        return target, source, False, target in (1, 2)
    if observed not in (None, COMMIT_DEFAULT) and not (latest and ownership(latest) in ('legacy', 'managed', 'migrated')):
        return observed, 'unattributed running MariaDB policy', False, False
    return COMMIT_DEFAULT, 'LeanStack durable default', True, True


def _server_version():
    binary = shutil.which('mariadbd') or shutil.which('mysqld')
    if binary:
        result = subprocess.run([binary, '--no-defaults', '--version'], capture_output=True, text=True, timeout=10)
        match = re.search(r'\bVer (\d+\.\d+)', result.stdout)
        if result.returncode == 0 and match:
            return match[1]
    return None


def resolve_policy(root='/', *, mysql_dir=None, paths=None, live=None, origins=None, version=None):
    """Resolve policy for the target root and the files the caller can edit."""
    root = Path(root).resolve()
    mysql_dir = Path(mysql_dir or root / 'etc/mysql').absolute()
    if root != Path('/') and not mysql_dir.resolve().is_relative_to(root):
        raise PolicyError(f'MariaDB configuration directory escapes the target root at {mysql_dir}')
    paths = paths or [mysql_dir / folder / PROFILE_NAME for folder in PROFILE_DIRS]
    live, origins = live or {}, origins or {}
    reported_version = version or live.get('version') or (_server_version() if root == Path('/') else None)
    version_match = re.match(r'\d+\.\d+', reported_version or '')
    version = version_match[0] if version_match else None
    profiles = {}
    for path in sorted(set(map(Path, paths)) | {mysql_dir / folder / PROFILE_NAME for folder in PROFILE_DIRS}):
        if not path.parent.resolve().is_relative_to(mysql_dir.resolve()):
            profiles[path] = ('operator', '')
        elif not os.path.lexists(path):
            profiles[path] = ('missing', '')
        elif path.is_symlink() or not path.is_file():
            profiles[path] = ('operator', '')
        else:
            original = path.read_text()
            profiles[path] = (_profile_owner(path, original), original)
    options = _option_files(root, mysql_dir, paths, {}, version)
    configured = _effective(options)
    flush, source, emit, apply = _flush_target(options, profiles, live, origins)
    unmanaged = [str(path) for path, (owner, _) in profiles.items() if owner == 'operator']
    notices = [f'Preserved operator or unrecognized MariaDB configuration at {path}' for path in sorted(unmanaged)]
    if any(owner == 'legacy' for owner, _ in profiles.values()):
        notices.append('Preserved historical MariaDB tuning values during durability migration.')
    if len({value for _, name, value, _ in options if name == FLUSH}) > 1:
        notices.append(f'Conflicting commit flush settings. Resolved policy from {source}.')
    request = _read_opt_in(root)
    protected = _effective([entry for entry in options if profiles.get(entry[0], ('operator',))[0] != 'legacy'])
    settings, space = _binlog_settings(root, protected, live, origins, request)
    return DatabasePolicy(root=root, mysql_dir=mysql_dir, profiles=profiles, configured=configured, flush=flush,
                          source=source, live=live, origins=origins, version=version, notices=notices, emit_flush=emit,
                          apply_flush=apply, binlog=settings, binlog_space=space, opt_in=request is not None)


def default_query(sql):
    """Run a bounded local administrative MariaDB query without accepting a remote host."""
    client = shutil.which('mariadb') or shutil.which('mysql')
    if client is None:
        return None
    result = subprocess.run([client, '--protocol=socket', '--user=root', '--connect-timeout=5',
                             '--batch', '--skip-column-names', '-e', sql], capture_output=True,
                            text=True, timeout=10)
    if result.returncode:
        return None
    return [line.split('\t') for line in result.stdout.splitlines()]


def live_snapshot(query=default_query, *, required=False):
    """Read effective variables and MariaDB's reported value origins over SQL."""
    rows = query('SHOW GLOBAL VARIABLES;')
    if not rows:
        if required:
            raise PolicyError('MariaDB SQL readiness failed. Verify local administrative socket access.')
        return {}, {}
    values = {row[0].lower(): row[1] for row in rows if len(row) >= 2}
    if required and FLUSH not in values:
        raise PolicyError('MariaDB SQL readiness did not return the commit flush variable')
    origins = query('SELECT VARIABLE_NAME, GLOBAL_VALUE_ORIGIN FROM information_schema.SYSTEM_VARIABLES;')
    if 'MariaDB' in values.get('version', ''):
        replicas = query('SHOW ALL SLAVES STATUS;')
        if replicas is not None:
            values['replica_channels_configured'] = bool(replicas)
    return values, {row[0].lower(): row[1].upper() for row in (origins or []) if len(row) >= 2}


def _profile_changes(policy, bodies):
    changes = {}
    for path, body in bodies.items():
        path = Path(path)
        candidate = policy.render(path, body)
        if candidate is not None and candidate != policy.profiles[path][1]:
            changes[str(path)] = candidate
    return changes


def candidate_options(policy, changes):
    """Validate the resolved policy and active recovery chain against the full include view."""
    overlay = {Path(path): content for path, content in changes.items()}
    options = _effective(_option_files(policy.root, policy.mysql_dir, policy.profiles, overlay, policy.version))
    wanted = options.get(FLUSH, (str(COMMIT_DEFAULT), 'MariaDB default'))
    if policy.apply_flush and _int_option(*wanted) != policy.flush:
        raise PolicyError(f'MariaDB candidate commit policy is overridden at {wanted[1]}')
    configured_log = options.get('log_bin', (False, 'MariaDB default'))
    old_log = policy.configured.get('log_bin', (False,))[0]
    if changes:
        _check_live_chain(policy, options)
    if configured_log[0] and not old_log and not policy.opt_in:
        raise PolicyError(f'Migration would enable binary logging at {configured_log[1]}. Validate an explicit opt-in first.')
    if old_log and not configured_log[0]:
        raise PolicyError('MariaDB candidate would disable an existing binary log recovery chain')
    for setting in ('server_id', 'sync_binlog', 'binlog_expire_logs_seconds', 'expire_logs_days', 'log_basename', 'datadir'):
        previous = policy.configured.get(setting)
        if previous and options.get(setting, (None,))[0] != previous[0]:
            raise PolicyError(f'MariaDB candidate changes recovery configuration at {previous[1]}')
    if policy.binlog and not configured_log[0]:
        raise PolicyError(f'Binary log opt-in is not reachable from MariaDB my.cnf. Check includes at {policy.mysql_dir}.')
    return options


def _check_live_chain(policy, options):
    if policy.live.get('log_bin') != 'ON':
        return
    log = options.get('log_bin', (None,))
    if log[0] is False:
        raise PolicyError(f'Enabled live binary logging conflicts with startup configuration at {log[1]}')
    if log[0] is None and policy.origins.get('log_bin') != 'COMMAND-LINE':
        raise PolicyError('Find the running binary log startup source before editing MariaDB configuration')
    basename = options.get('log_bin_path', (None,))[0]
    live_basename = policy.live.get('log_bin_basename')
    if basename and live_basename and not options.get('log_basename'):
        configured = Path(policy.live.get('datadir') or '/var/lib/mysql') / basename
        if configured != Path(live_basename):
            raise PolicyError(f'Binary log path conflicts with the running recovery chain at {options["log_bin_path"][1]}')
    server_id = options.get('server_id')
    if server_id and str(_int_option(*server_id)) != policy.live.get('server_id', server_id[0]):
        raise PolicyError(f'MariaDB server ID conflicts with the running identity at {server_id[1]}')


def _verify_live(policy, options, query, start):
    ready, _ = live_snapshot(query, required=True)
    if policy.apply_flush and _reported_flush(ready) != policy.flush:
        if start or query(f'SET GLOBAL {FLUSH} = {policy.flush};') is None:
            raise PolicyError('MariaDB did not acknowledge the resolved commit policy')
        ready, _ = live_snapshot(query, required=True)
        if _reported_flush(ready) != policy.flush:
            raise PolicyError('MariaDB did not report the resolved commit policy after SET GLOBAL')
    if start:
        expected = 'ON' if options.get('log_bin', (False,))[0] else 'OFF'
        if ready.get('log_bin') != expected:
            raise PolicyError('MariaDB startup did not report the validated binary logging policy')
        for name in ('server_id', 'sync_binlog', 'binlog_expire_logs_seconds'):
            if name in options and ready.get(name) != options[name][0]:
                raise PolicyError(f'MariaDB startup did not report the validated {name} setting')
    elif any(ready.get(name) != policy.live.get(name) for name in LIVE_CHAIN if name in policy.live):
        raise PolicyError('MariaDB live recovery settings changed during configuration publication')
    return ready


def _recover_live(policy, query, stop):
    if stop is not None:
        return stop()
    if not policy.live:
        return True
    ready, _ = live_snapshot(query, required=True)
    previous = _reported_flush(policy.live)
    if policy.apply_flush and previous is not None and _reported_flush(ready) != previous:
        if query(f'SET GLOBAL {FLUSH} = {previous};') is None:
            return False
        ready, _ = live_snapshot(query, required=True)
    return (not policy.apply_flush or previous is None or _reported_flush(ready) == previous) and all(
        ready.get(name) == policy.live.get(name) for name in LIVE_CHAIN if name in policy.live)


def open_transaction(root, lock):
    """Open a private bounded SQL configuration transaction beneath existing recovery storage."""
    from recovery import ConfigTransaction

    parent = Path(root) / 'var/backups/lsctl/operations'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return ConfigTransaction(parent / ('mariadb-' + uuid4().hex), lock)


def apply_policy(policy, bodies, transaction_factory, *, native, query=None, start=None, stop=None):
    """Stage and validate before SQL activation. Restore disk and live state on failure."""
    from recovery import validate_mariadb_candidates

    changes = _profile_changes(policy, bodies)
    options = candidate_options(policy, changes)
    if not changes and start is None and (query is None or not policy.apply_flush
                                         or _reported_flush(policy.live) == policy.flush):
        return policy.summary(configured=options) | {'changed_files': []}
    transaction = transaction_factory()
    transaction.record.update(validation_scope='native-mariadb' if native else 'offline-structure-only',
                              runtime_scope='live' if query else 'offline')
    transaction.record['mariadb_policy'] = {'flush_before': _reported_flush(policy.live),
                                            'flush_target': policy.flush,
                                            'log_bin_before': policy.live.get('log_bin')}
    for path, content in changes.items():
        transaction.stage(path, content)

    def native_valid(candidates):
        if candidates:
            candidate_options(policy, changes)
        return not native or validate_mariadb_candidates(policy.mysql_dir, candidates, transaction.directory).returncode == 0

    transaction.validate(native_valid)
    ready = _publish_policy(transaction, policy, options, native_valid, query, start, stop)
    return policy.summary(ready, options) | {'changed_files': list(changes)}


def _publish_policy(transaction, policy, options, native_valid, query, start, stop):
    ready = policy.live
    activation_started = False

    def activate():
        nonlocal ready, activation_started
        if transaction.record['phase'] == 'restoring_configuration':
            return True  # Recovery validation has already restored live state.
        activation_started = True
        if start is not None:
            start()
        if query is not None:
            ready = _verify_live(policy, options, query, start is not None)
        return True

    def restore():
        if activation_started and not _recover_live(policy, query, stop):
            return False
        return native_valid({})

    try:
        transaction.publish_checked(restore, activate)
    except Exception as error:
        if activation_started and not transaction.publication_attempted() and not _recover_live(policy, query, stop):
            raise PolicyError(f'MariaDB live recovery requires attention at {transaction.directory}') from error
        raise PolicyError(f'MariaDB configuration transaction {transaction.record["phase"]} at {transaction.directory}') from error
    return ready


def status_lines(report):
    """Explain runtime and restart state in the existing human-readable operator output."""
    target, running = report['flush_target'], report['flush_live']
    lines = [f'MariaDB commit flush target {target} ({report["flush_source"]}); live {running or "unchecked"}.']
    if running is not None and str(report['flush_configured']) != str(running):
        lines.append(f'Commit flush {report["flush_configured"]} is configured on disk. The old live policy still applies.')
    if report['relaxed_write_risk']:
        lines.append(report['relaxed_write_risk'])
    lines.extend(report['notices'])
    if report['binlog_restart_required']:
        lines.append('Binary logging is pending a maintenance-window restart. The old live policy still applies.')
    elif report['binlog_startup_override'] and report['binlog_live'] == 'OFF' and report['binlog_configured']:
        lines.append('MariaDB startup arguments override the configured binary logging policy.')
    elif report['binlog_target'] and not report['binlog_configured'] and report['binlog_live'] != 'ON':
        lines.append('Binary logging opt-in is ready to apply to the startup configuration.')
    elif report['binlog_live'] == 'ON' and not report['binlog_configured']:
        lines.append('Running binary logging is enabled. Confirm service startup arguments before restarting.')
    if report['binlog_live'] is None:
        lines.append('MariaDB runtime unchecked. Files require activation before taking effect.')
    if report['binlog_live'] == 'ON' and report['binlog_sync_live'] not in ('1', None):
        lines.append(f'Running binary logs use sync_binlog={report["binlog_sync_live"]}. A host failure can lose binlog events.')
    if report.get('pending_startup_settings'):
        lines.append('Static tuning remains pending until a maintenance-window restart.')
    if report['binlog_space']:
        space = report['binlog_space']
        lines.append(f'Binlog disk headroom at {space["path"]}: {space["available_bytes"]} bytes and '
                     f'{space["available_inodes"]} inodes available. Require {space["required_bytes"]} bytes and 16 inodes.')
    if report['backup_exposure']:
        exposure = report['backup_exposure']
        backup = exposure['last_verified_backup']
        lines.append(f'Binary logging is off. Last recorded verified host database backup {backup} '
                     f'({exposure["backup_age_seconds"]} seconds old).' if backup else
                     'Binary logging is off. No recorded verified host database backup found.')
    return lines


if __name__ == '__main__':
    import sys

    root = Path(sys.argv[1]).resolve()
    try:
        values, sources = live_snapshot() if root == Path('/') else ({}, {})
        print('\n'.join(status_lines(resolve_policy(root, live=values, origins=sources).summary())))
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'MariaDB policy check: {error}', file=sys.stderr)
        sys.exit(1)
