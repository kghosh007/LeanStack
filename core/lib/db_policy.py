"""MariaDB durability policy shared by the installer, upgrade and tuner."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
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
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

if TYPE_CHECKING:
    from maintenance import MaintenanceLock
    from recovery import ConfigTransaction

Query = Callable[[str], list[list[str]] | None]
Live = Mapping[str, str | bool]  # Only replica_channels_configured is a flag.
Profiles = dict[Path, tuple[str, str]]
Option = tuple[Path, str, str | None, str]
Settings = dict[str, tuple[str | bool | None, str]]


class BinlogSpace(TypedDict):
    path: str
    required_bytes: int
    available_bytes: int
    available_inodes: int
    sufficient: bool


class BackupExposure(TypedDict):
    last_verified_backup: str | None
    backup_age_seconds: int | None


class PolicySummary(TypedDict):
    flush_target: int
    flush_source: str
    flush_live: str | None
    flush_configured: int
    flush_can_apply: bool
    relaxed_write_risk: str | None
    binlog_sync_live: str | None
    binlog_live: str | None
    binlog_configured: bool
    binlog_target: bool
    binlog_space: BinlogSpace | None
    restart_required: bool
    binlog_restart_required: bool
    binlog_startup_override: bool
    backup_exposure: BackupExposure | None
    notices: list[str]


class PolicyReport(PolicySummary, total=False):
    changed_files: list[str]
    tuning_applied_live: dict[str, str]
    tuning_failed_live: list[str]
    pending_startup_settings: list[str]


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


def buffer_pool_mib(ram_mib: int) -> int:
    """Size the managed InnoDB pool on a mixed PHP and database host.
    Why: Switching directly to 55 percent above 8 GiB can consume the first site's worker budget.
    Args: ram_mib is the host's measured or simulated physical RAM in whole MiB.
    How: Keep the small tiers. Above 8 GiB allow three quarters of additional RAM, retaining the prior tier until that exceeds it and capping the pool at 55 percent.
    Returns: The target in whole MiB. Admission still checks actual and pending settings.
    """
    if ram_mib <= 2048:
        return 512
    if ram_mib <= 4096:
        return int(ram_mib * 0.35)
    if ram_mib < 6000:
        return int(ram_mib * 0.40)
    return max(2800, min(ram_mib * 55 // 100, (ram_mib - 8192) * 3 // 4))


class PolicyError(ValueError):
    """An input or candidate needs an operator decision before publication."""


def _digest(text: str) -> str:
    """Fingerprint managed configuration.
    Why: Ownership depends on exact content.
    Args: text is the unmodified profile or body.
    How: Hash its UTF-8 bytes with SHA-256.
    Returns: Lowercase hexadecimal digest.
    """
    return sha256(text.encode()).hexdigest()


def _profile_owner(path: Path, content: str) -> str:
    """Classify a configuration file before rewriting it.
    Why: Unknown or edited profiles must survive upgrades.
    Args: path is a regular file and content is its exact UTF-8 text.
    How: Check owner and mode, then compare seals and historical templates.
    Returns: Managed, migrated, legacy or operator ownership.
    """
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


def _option(line: str) -> tuple[str | None, str | None]:
    """Parse one option assignment.
    Why: MariaDB accepts multiple spellings for a setting.
    Args: line is stripped option text.
    How: Normalize hyphens, case and the loose prefix.
    Returns: Name and optional raw value, or two missing values for a non-option.
    """
    match = OPTION.fullmatch(line)
    if not match:
        return None, None
    name = match[1].lower().replace('-', '_').removeprefix('loose_')
    return name, match[2]


def _values(raw: str, path: Path, version: str | None) -> Iterator[tuple[str, str | None, str]]:
    """Select server options and include directives.
    Why: Client settings must not change the server policy.
    Args: raw is configuration text, path identifies the source and version selects a server series.
    How: Track the current group and parse relevant assignments in file order.
    Returns: An iterator of name, value and location. Ambiguous version groups or invalid includes raise PolicyError.
    """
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
        if name is None or name not in POLICY_OPTIONS:
            continue
        version_group = VERSION_GROUP.fullmatch(group)
        if group in SERVER_GROUPS or (version_group and version and version_group[2] == version):
            yield name, _value(value, location), location
        elif version_group and not version:
            raise PolicyError(f'Determine the MariaDB version for {location} before applying policy')


def _value(value: str | None, location: str) -> str | None:
    """Decode a MariaDB option value.
    Why: Comments and quotes do not belong in the effective value.
    Args: value is the optional raw assignment and location identifies its source.
    How: Tokenize quoted words and remove trailing comments.
    Returns: Decoded text or None for a bare flag. Invalid quotes raise PolicyError.
    """
    if value is None:
        return None
    try:
        tokens = shlex.split(value, comments=True)
    except ValueError as error:
        raise PolicyError(f'Invalid MariaDB option at {location}') from error
    return ' '.join(tokens).split(' ;', 1)[0].strip()


def _under_root(root: Path, path: str | Path) -> Path:
    """Map an absolute host path into the target filesystem.
    Why: Offline checks must examine the selected installation.
    Args: root is the resolved filesystem root and path is an absolute host or mapped path.
    How: Retain mapped paths and rebase the others once.
    Returns: Path under the selected root.
    """
    path = Path(path)
    return path if path.is_relative_to(root) else root / path.relative_to('/')


def _option_files(root: Path, mysql_dir: Path, profiles: Iterable[Path], overlay: Mapping[Path, str],
                  version: str | None) -> list[Option]:
    """Read server policy in startup order.
    Why: Validation needs the effective combination of existing and staged files.
    Args: root identifies the host, mysql_dir holds my.cnf, profiles are fallback paths, overlay holds candidates and version selects groups.
    How: Visit both primary locations or use profile directories before package setup.
    Returns: Ordered option records including their sources.
    """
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


def _read_options(path: Path, root: Path, overlay: Mapping[Path, str], version: str | None,
                  chain: tuple[Path, ...]) -> Iterator[Option]:
    """Expand configuration includes.
    Why: An included file may override the selected policy.
    Args: path is the next input, root confines reads, overlay maps staged files, version selects groups and chain tracks ancestors.
    How: Resolve paths, reject cycles at depth 16 and read sorted directory entries with candidate precedence.
    Returns: An iterator of file, name, value and location. Unsafe includes raise PolicyError.
    """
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
            if not value or not Path(value).is_absolute():
                raise PolicyError(f'Use an absolute MariaDB include path at {source}')
            yield from _read_options(_under_root(root, value), root, overlay, version, chain)
        else:
            yield path, name, value, source


def _effective(options: Iterable[Option]) -> Settings:
    """Resolve the last assignment for each setting.
    Why: Logging flags and their path need separate comparisons.
    Args: options are in MariaDB read order.
    How: Normalize positive and negative binlog switches while retaining the source.
    Returns: Effective settings paired with locations.
    """
    values: Settings = {}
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


def _int_option(value: str | bool | None, source: str) -> int:
    """Require an integer option.
    Why: Missing or ambiguous settings cannot authorize a change.
    Args: value is the parsed option and source is its location.
    How: Reject flags and convert numeric text.
    Returns: Integer value or PolicyError naming the source.
    """
    if not isinstance(value, str):
        raise PolicyError(f'Invalid integer MariaDB option at {source}')
    try:
        return int(value)
    except (ValueError, TypeError) as error:
        raise PolicyError(f'Invalid integer MariaDB option at {source}') from error


def _read_opt_in(root: Path) -> dict[str, int] | None:
    """Validate explicit binary log enrollment.
    Why: Enabling logs requires identity, retention and storage bounds.
    Args: root identifies the installation containing db-policy.json.
    How: Check the exact JSON keys, positive integers, server limits and recovery window.
    Returns: Validated settings or None for absence. Invalid input raises PolicyError.
    """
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
    return {key: binlog[key] for key in keys}


def _binlog_space(root: Path, options: Settings, live: Live, request: Mapping[str, int], *,
                  enabling: bool) -> BinlogSpace:
    """Check space for the requested retention period.
    Why: New binary logs must leave disk and inode headroom.
    Args: root selects the filesystem, options and live locate logs, request supplies bytes per day and seconds, enabling selects enforcement.
    How: Compare projected bytes plus reserve and 16 inodes with the nearest existing filesystem.
    Returns: Storage report in bytes and inodes. Insufficient space blocks enrollment.
    """
    directory = live.get('datadir') or options.get('datadir', ('/var/lib/mysql', 'default'))[0]
    if not isinstance(directory, str):
        raise PolicyError('Binlog opt-in requires an absolute MariaDB datadir')
    datadir = Path(directory)
    if not datadir.is_absolute():
        raise PolicyError('Binlog opt-in requires an absolute MariaDB datadir')
    log_path = live.get('log_bin_basename') or options.get('log_bin_path', (None,))[0]
    location = _under_root(root, (datadir / log_path).parent if isinstance(log_path, str) and log_path else datadir)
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


def _binlog_settings(root: Path, options: Settings, live: Live, origins: Mapping[str, str],
                     request: Mapping[str, int] | None) -> tuple[dict[str, str | int], BinlogSpace | None]:
    """Reconcile opt-in with existing logging.
    Why: Retuning must preserve replication identity and recovery history.
    Args: root selects the host, options are protected settings, live and origins describe SQL state and request is validated opt-in.
    How: Compare retention, server identity, startup flags and free space before filling gaps.
    Returns: Missing assignments and optional space report. Conflicts raise PolicyError.
    """
    if request is None:
        return {}, None
    configured = options.get('log_bin', (None,))[0]
    wanted: dict[str, int | str] = {'server_id': request['server_id'], 'sync_binlog': 1,
              'binlog_expire_logs_seconds': request['retention_seconds']}
    for name, expected in wanted.items():
        if name in options and _int_option(*options[name]) != expected:
            raise PolicyError(f'Binlog opt-in conflicts with {name} at {options[name][1]}')
    if 'expire_logs_days' in options:
        days, path = options['expire_logs_days']
        try:
            matches = isinstance(days, str) and float(days) * DAY == request['retention_seconds']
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


def _backup_time(candidate: Path) -> datetime | None:
    """Read one host backup timestamp.
    Why: Partial and unreadable manifests cannot establish coverage.
    Args: candidate is a manifest path.
    How: Check verification scope, database inclusion and timezone.
    Returns: Aware start time or None when unsuitable.
    """
    try:
        record = json.loads(candidate.read_text())
        if (record['verification'] == 'structurally_verified' and record['mariadb_required'] is True
                and 'selected_tenant' not in record):
            date = datetime.fromisoformat(record['started_at'].replace('Z', '+00:00'))
            if date.tzinfo is not None:
                return date
    except (OSError, KeyError, AttributeError, TypeError, ValueError):
        return None
    return None


def _backup_exposure(root: Path) -> BackupExposure:
    """Estimate backup age without binary logging.
    Why: Operators need the latest verified host recovery point.
    Args: root selects the backup directory.
    How: Select the newest eligible start time no later than now.
    Returns: ISO timestamp and age in seconds, both absent if unknown.
    """
    now = datetime.now(timezone.utc)
    folder = root / 'var/backups/lsctl'
    dates = (_backup_time(path) for path in folder.glob('[!.]*/manifest.json'))
    stamp = max((date for date in dates if date is not None and date <= now), default=None)
    if stamp is None:
        return {'last_verified_backup': None, 'backup_age_seconds': None}
    return {'last_verified_backup': stamp.isoformat(),
            'backup_age_seconds': int((now - stamp).total_seconds())}


@dataclass
class DatabasePolicy:
    """Resolved startup policy, live policy and writer ownership for one host."""

    root: Path
    mysql_dir: Path
    profiles: Profiles
    configured: Settings
    flush: int
    source: str
    live: Live
    origins: Mapping[str, str]
    version: str | None
    notices: list[str] = field(default_factory=list)
    emit_flush: bool = False
    apply_flush: bool = False
    binlog: dict[str, int | str] = field(default_factory=dict)
    binlog_space: BinlogSpace | None = None
    opt_in: bool = False

    @property
    def can_retune(self) -> bool:
        """Check ownership across all profiles.
        Why: Tuning changes affect the whole server.
        Args: None.
        How: Allow only managed files and unused paths.
        Returns: True if every profile permits retuning.
        """
        return all(owner in ('managed', 'missing') for owner, _ in self.profiles.values())

    def summary(self, current: Live | None = None, configured: Settings | None = None) -> PolicyReport:
        """Describe desired and observed durability.
        Why: Pending startup settings must remain distinct from live SQL state.
        Args: current and configured optionally replace the original live and disk observations.
        How: Compare flush and logging policy, then report restart needs and backup exposure.
        Returns: Operator report with unchecked live values represented by None.
        """
        current = self.live if current is None else current
        running_log = _variable(current, 'log_bin')
        configured_values = self.configured if configured is None else configured
        configured_log = configured_values.get('log_bin', (False,))[0] is True
        desired_log = configured_log or bool(self.binlog.get('log_bin'))
        disk_flush = configured_values.get(FLUSH, (str(COMMIT_DEFAULT), 'MariaDB default'))
        startup_override = self.origins.get('log_bin') == 'COMMAND-LINE'
        needs_restart = running_log == 'OFF' and configured_log is True and not startup_override
        return {'flush_target': self.flush, 'flush_source': self.source, 'flush_live': _variable(current, FLUSH),
                'flush_configured': _int_option(*disk_flush), 'binlog_sync_live': _variable(current, 'sync_binlog'),
                'flush_can_apply': self.apply_flush, 'relaxed_write_risk': RELAXED_RISK if
                2 in (self.flush, _reported_flush(current)) else None,
                'binlog_live': running_log, 'binlog_configured': configured_log, 'binlog_target': desired_log,
                'binlog_space': self.binlog_space, 'restart_required': needs_restart,
                'binlog_restart_required': needs_restart, 'binlog_startup_override': startup_override,
                'backup_exposure': _backup_exposure(self.root) if running_log == 'OFF' else None,
                'notices': self.notices}

    def render(self, path: Path, body: str) -> str | None:
        """Render a sealed MariaDB candidate.
        Why: Historical tuning and operator settings must survive migration.
        Args: path identifies a resolved profile and body supplies proposed tuning text.
        How: Keep protected content, insert sorted policy settings and seal the exact result.
        Returns: Candidate text or None when the file must be left alone.
        """
        owner, original = self.profiles[path]
        if owner == 'operator' or (owner == 'missing' and not self.can_retune):
            return None
        lines: dict[str, str | int | None] = dict(self.binlog)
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


def _variable(live: Live, name: str) -> str | None:
    """Read a textual server variable.
    Why: The synthetic replica flag is not a SQL value.
    Args: live is the snapshot and name identifies a server variable.
    How: Reject a boolean in a text field.
    Returns: Variable text or None if absent.
    """
    value = live.get(name)
    if isinstance(value, bool):
        raise PolicyError(f'Invalid MariaDB variable {name}')
    return value


def _reported_flush(live: Live) -> int | None:
    """Read the observed redo flush mode.
    Why: Only known values can guide activation or rollback.
    Args: live contains server observations.
    How: Match supported integer spellings zero through three.
    Returns: Numeric mode or None for an unknown observation.
    """
    value = _variable(live, FLUSH)
    return int(value) if value is not None and value in ('0', '1', '2', '3') else None


def _flush_target(options: Sequence[Option], profiles: Profiles, live: Live,
                  origins: Mapping[str, str]) -> tuple[int, str, bool, bool]:
    """Select the effective commit policy.
    Why: Explicit operator choices outrank generated defaults.
    Args: options follow startup order, profiles track ownership, live holds variables and origins identifies overrides.
    How: Compare the last external setting, runtime overrides and historical ownership.
    Returns: Target mode, provenance and flags permitting file emission and SQL activation.
    """
    observed = _reported_flush(live)
    flush_options = [entry for entry in options if entry[1] == FLUSH]

    def ownership(entry: Option) -> str:
        """Find the owner of a flush assignment.
        Why: Untracked sources belong to the operator.
        Args: entry is one parsed assignment.
        How: Look up its file in the resolved profiles.
        Returns: Ownership class with operator as the fallback.
        """
        return profiles.get(entry[0], ('operator', ''))[0]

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
    if observed is not None and observed != COMMIT_DEFAULT and not (latest and ownership(latest) in ('legacy', 'managed', 'migrated')):
        return observed, 'unattributed running MariaDB policy', False, False
    return COMMIT_DEFAULT, 'LeanStack durable default', True, True


def _server_version() -> str | None:
    """Probe the installed server series.
    Why: Versioned groups require a matching major and minor version.
    Args: None.
    How: Run the local server version command without reading defaults for at most ten seconds.
    Returns: Series text or None if unavailable.
    """
    binary = shutil.which('mariadbd') or shutil.which('mysqld')
    if binary:
        result = subprocess.run([binary, '--no-defaults', '--version'], capture_output=True, text=True, timeout=10)
        match = re.search(r'\bVer (\d+\.\d+)', result.stdout)
        if result.returncode == 0 and match:
            return match[1]
    return None


def resolve_policy(root: str | os.PathLike[str] = '/', *, mysql_dir: str | Path | None = None,
                   paths: Sequence[Path] | None = None, live: Live | None = None,
                   origins: Mapping[str, str] | None = None, version: str | None = None) -> DatabasePolicy:
    """Resolve durability for one installation without writing.
    Why: Every configuration writer must honor the same operator policy.
    Args: root selects the host, mysql_dir and paths override locations, live and origins supply SQL observations and version selects the series.
    How: Classify profiles, expand includes and reconcile flush policy with optional binlog enrollment.
    Returns: Resolved policy or PolicyError for unsafe or conflicting inputs.
    """
    root = Path(root).resolve()
    mysql_dir = Path(mysql_dir or root / 'etc/mysql').absolute()
    if root != Path('/') and not mysql_dir.resolve().is_relative_to(root):
        raise PolicyError(f'MariaDB configuration directory escapes the target root at {mysql_dir}')
    paths = paths or [mysql_dir / folder / PROFILE_NAME for folder in PROFILE_DIRS]
    live, origins = live or {}, origins or {}
    reported_version = version or _variable(live, 'version') or (_server_version() if root == Path('/') else None)
    version_match = re.match(r'\d+\.\d+', reported_version or '')
    version = version_match[0] if version_match else None
    profiles: Profiles = {}
    for path in sorted(set(map(Path, paths)) | {mysql_dir / folder / PROFILE_NAME for folder in PROFILE_DIRS}):
        if not path.parent.resolve().is_relative_to(mysql_dir.resolve()):
            profiles[path] = ('operator', '')
        elif not os.path.lexists(path):
            profiles[path] = ('missing', '')
        elif path.is_symlink() or not path.is_file():
            profiles[path] = ('operator', '')
        else:
            original = path.read_bytes().decode('utf-8')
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


def default_query(sql: str) -> list[list[str]] | None:
    """Run a local administrative statement.
    Why: Policy activation requires a bounded socket client.
    Args: sql is a trusted policy query or assignment.
    How: Run the installed client over a Unix socket with a ten second timeout.
    Returns: Tabular rows, an empty list for acknowledgement or None on absence or rejection. Timeouts propagate.
    """
    client = shutil.which('mariadb') or shutil.which('mysql')
    if client is None:
        return None
    result = subprocess.run([client, '--protocol=socket', '--user=root', '--connect-timeout=5',
                             '--batch', '--skip-column-names', '-e', sql], capture_output=True,
                            text=True, timeout=10)
    if result.returncode:
        return None
    return [line.split('\t') for line in result.stdout.splitlines()]


def live_snapshot(query: Query = default_query, *, required: bool = False) -> tuple[Live, dict[str, str]]:
    """Read live SQL variables and their provenance.
    Why: Overrides and configured replica channels constrain policy changes.
    Args: query executes local SQL and required enforces readiness.
    How: Read global variables, origins and MariaDB replica presence.
    Returns: Live values and origins, empty when optional and unavailable. Missing or invalid required flush data raises PolicyError.
    """
    rows = query('SHOW GLOBAL VARIABLES;')
    if not rows:
        if required:
            raise PolicyError('MariaDB SQL readiness failed. Verify local administrative socket access.')
        return {}, {}
    values: dict[str, str | bool] = {row[0].lower(): row[1] for row in rows if len(row) >= 2}
    if required and _reported_flush(values) is None:
        raise PolicyError('MariaDB SQL readiness did not return a valid commit flush variable')
    origins = query('SELECT VARIABLE_NAME, GLOBAL_VALUE_ORIGIN FROM information_schema.SYSTEM_VARIABLES;')
    if 'MariaDB' in (_variable(values, 'version') or ''):
        replicas = query('SHOW ALL SLAVES STATUS;')
        if replicas is not None:
            values['replica_channels_configured'] = bool(replicas)
    return values, {row[0].lower(): row[1].upper() for row in (origins or []) if len(row) >= 2}


def profile_changes(policy: DatabasePolicy, bodies: Mapping[Path, str]) -> dict[str, str]:
    """Select changed managed profiles.
    Why: A converged run should avoid publication.
    Args: policy holds ownership and bodies maps target paths to proposed text.
    How: Render each eligible file and compare against the original.
    Returns: Changed text indexed by path string.
    """
    changes = {}
    for path, body in bodies.items():
        path = Path(path)
        candidate = policy.render(path, body)
        if candidate is not None and candidate != policy.profiles[path][1]:
            changes[str(path)] = candidate
    return changes


def candidate_options(policy: DatabasePolicy, changes: Mapping[str, str]) -> Settings:
    """Validate the complete candidate policy.
    Why: A later include can override an otherwise valid file.
    Args: policy describes the host and changes maps file names to candidate text.
    How: Overlay the candidates and compare flush, identity, retention and chain settings.
    Returns: Effective options or PolicyError before publication.
    """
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


def _check_live_chain(policy: DatabasePolicy, options: Settings) -> None:
    """Protect the running binary log chain.
    Why: An incompatible configuration can break recovery at next startup.
    Args: policy holds the running identity and options are effective candidates.
    How: Compare logging source, basename and server ID when logging is active.
    Returns: None on agreement. Conflicts raise PolicyError.
    """
    if policy.live.get('log_bin') != 'ON':
        return
    log = options.get('log_bin', (None, 'MariaDB default'))
    if log[0] is False:
        raise PolicyError(f'Enabled live binary logging conflicts with startup configuration at {log[1]}')
    if log[0] is None and policy.origins.get('log_bin') != 'COMMAND-LINE':
        raise PolicyError('Find the running binary log startup source before editing MariaDB configuration')
    basename = options.get('log_bin_path', (None,))[0]
    live_basename = _variable(policy.live, 'log_bin_basename')
    if isinstance(basename, str) and basename and live_basename and not options.get('log_basename'):
        configured = Path(_variable(policy.live, 'datadir') or '/var/lib/mysql') / basename
        if configured != Path(live_basename):
            raise PolicyError(f'Binary log path conflicts with the running recovery chain at {options["log_bin_path"][1]}')
    server_id = options.get('server_id')
    if server_id and str(_int_option(*server_id)) != policy.live.get('server_id', server_id[0]):
        raise PolicyError(f'MariaDB server ID conflicts with the running identity at {server_id[1]}')


def _verify_live(policy: DatabasePolicy, options: Settings, query: Query, start: bool) -> Live:
    """Confirm activation against SQL.
    Why: A successful write alone cannot prove durability.
    Args: policy holds the target, options describe disk, query executes SQL and start indicates fresh activation.
    How: Read back startup values or apply a permitted flush change and compare recovery variables.
    Returns: Verified live variables. Missing acknowledgement or drift raises PolicyError.
    """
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


def _recover_live(policy: DatabasePolicy, query: Query | None, stop: Callable[[], bool] | None) -> bool:
    """Restore the prior runtime after failed activation.
    Why: Disk rollback alone leaves dynamic changes active.
    Args: policy stores the previous state, query accesses live SQL and stop undoes an installer start.
    How: Stop a new process or restore the prior flush value and compare recovery variables.
    Returns: True for verified restoration or no SQL work. Readiness errors propagate.
    """
    if stop is not None:
        return stop()
    if not policy.live or query is None:
        return True
    ready, _ = live_snapshot(query, required=True)
    previous = _reported_flush(policy.live)
    if policy.apply_flush and previous is not None and _reported_flush(ready) != previous:
        if query(f'SET GLOBAL {FLUSH} = {previous};') is None:
            return False
        ready, _ = live_snapshot(query, required=True)
    return (not policy.apply_flush or previous is None or _reported_flush(ready) == previous) and all(
        ready.get(name) == policy.live.get(name) for name in LIVE_CHAIN if name in policy.live)


def open_transaction(root: str | Path, lock: MaintenanceLock) -> ConfigTransaction:
    """Open a private database configuration transaction.
    Why: Each attempt needs distinct recovery evidence.
    Args: root selects backup storage and lock holds maintenance ownership.
    How: Create the operation under the existing backup area with a unique ID.
    Returns: Transaction owned by the caller.
    """
    from recovery import ConfigTransaction

    parent = Path(root) / 'var/backups/lsctl/operations'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return ConfigTransaction(parent / ('mariadb-' + uuid4().hex), lock)


def apply_policy(policy: DatabasePolicy, bodies: Mapping[Path, str],
                 transaction_factory: Callable[[], ConfigTransaction], *, native: bool, query: Query | None = None,
                 start: Callable[[], None] | None = None, stop: Callable[[], bool] | None = None) -> PolicyReport:
    """Publish and verify the resolved policy under maintenance ownership.
    Why: Configuration and SQL changes must recover together.
    Args: policy holds the snapshot, bodies proposes profiles, transaction_factory opens the journal, native selects server validation, query runs SQL and start and stop control installation.
    How: Validate the overlay, stage differences, record prior state and verify activation with rollback on failure.
    Returns: Policy report and changed paths. Failed activation raises PolicyError with the operation location.
    """
    from recovery import validate_mariadb_candidates

    changes = profile_changes(policy, bodies)
    options = candidate_options(policy, changes)
    if not changes and start is None and (query is None or not policy.apply_flush
                                         or _reported_flush(policy.live) == policy.flush):
        report = policy.summary(configured=options)
        report['changed_files'] = []
        return report
    transaction = transaction_factory()
    transaction.record['validation_scope'] = 'native-mariadb' if native else 'offline-structure-only'
    transaction.record['runtime_scope'] = 'live' if query else 'offline'
    transaction.record['mariadb_policy'] = {'flush_before': _reported_flush(policy.live),
                                            'flush_target': policy.flush,
                                            'log_bin_before': _variable(policy.live, 'log_bin')}
    for path, content in changes.items():
        transaction.stage(path, content)

    def native_valid(candidates: dict[str, str]) -> bool:
        """Check a candidate or restored configuration.
        Why: Both generations must satisfy the selected parser.
        Args: candidates maps active paths to staged files and is empty for restoration.
        How: Recheck proposed settings and invoke native validation when enabled.
        Returns: True on acceptance. Policy errors abort publication.
        """
        if candidates:
            candidate_options(policy, changes)
        return not native or validate_mariadb_candidates(policy.mysql_dir, candidates, transaction.directory).returncode == 0

    transaction.validate(native_valid)
    ready = _publish_policy(transaction, policy, options, native_valid, query, start, stop)
    report = policy.summary(ready, options)
    report['changed_files'] = list(changes)
    return report


def _publish_policy(transaction: ConfigTransaction, policy: DatabasePolicy, options: Settings,
                    native_valid: Callable[[dict[str, str]], bool], query: Query | None,
                    start: Callable[[], None] | None, stop: Callable[[], bool] | None) -> Live:
    """Coordinate publication and runtime recovery.
    Why: Live changes can fail even when no file changed.
    Args: transaction owns publication, policy and options define expected state, native_valid checks restored files, query runs SQL and start and stop control installation.
    How: Use checked publication and handle SQL-only rollback when no file was attempted.
    Returns: Observed variables or PolicyError chained to the failed operation.
    """
    ready = policy.live
    activation_started = False

    def activate() -> bool:
        """Activate a published generation once.
        Why: Rollback also calls this callback after restoring runtime state.
        Args: None.
        How: Skip restoration, otherwise start the service if requested and verify available SQL.
        Returns: True after activation. Service and SQL errors propagate.
        """
        nonlocal ready, activation_started
        if transaction.record['phase'] == 'restoring_configuration':
            return True  # Recovery validation has already restored live state.
        activation_started = True
        if start is not None:
            start()
        if query is not None:
            ready = _verify_live(policy, options, query, start is not None)
        return True

    def restore() -> bool:
        """Verify recovery after reversing file changes.
        Why: The previous service and configuration must agree.
        Args: None.
        How: Undo attempted activation and revalidate the restored files.
        Returns: True when both checks succeed.
        """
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


def status_lines(report: PolicyReport) -> list[str]:
    """Explain durability and restart state.
    Why: Operators need to distinguish pending settings from active protection.
    Args: report contains resolved policy and optional tuning results.
    How: Format observations, risks, failed settings and backup coverage.
    Returns: Human-readable lines without executing SQL.
    """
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
    if report.get('tuning_failed_live'):
        lines.append('MariaDB did not acknowledge live tuning for ' + ', '.join(report['tuning_failed_live']) + '.')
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
