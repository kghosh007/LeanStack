"""Private administration credentials and checked local Valkey commands."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket as unix_socket
import sqlite3
import stat
import subprocess
import time
import uuid
from contextlib import contextmanager
from typing import TYPE_CHECKING, BinaryIO, TypedDict, TypeGuard

if TYPE_CHECKING:
    from argparse import Namespace
    from maintenance import MaintenanceLock
    from recovery import CacheAttempt, ConfigurationRecord, ConfigTransaction, FileSignature

# Object-cache commands only. SELECT is allowed because the Redis Object Cache
# settings probe always sends it, even for database 0. FLUSHDB and FLUSHALL stay
# denied: they ignore the key pattern and would wipe every site on database 0.
# +select is after -@all, and -flushdb -flushall stay after +@write, because the
# last matching rule wins. The key pattern is applied by the caller.
TENANT_ACL_COMMANDS = (
    '-@all +@read +@write +@set +@sortedset +@list +@hash +@string '
    '+@bitmap +@hyperloglog +@geo +@stream +@pubsub +@transaction '
    '+ping +echo +auth +hello +quit +info +unlink +expire +ttl +pexpire +pttl '
    '+scan +type +exists +del +persist +touch +eval +evalsha +select -flushdb -flushall'
)


ADMIN_CREDENTIAL = 'etc/leanstack/valkey-admin.json'
ADMIN_USERNAME = 'leanstack-admin'


class AdminUnavailable(RuntimeError):
    pass


class AdminCredentials(TypedDict):
    schema_version: int
    username: str
    password: str


class CacheState(TypedDict):
    service: str | None
    active: bool
    pid: int


class _ACLFields(TypedDict, total=False):
    passwords: list[str]
    commands: str
    keys: str
    channels: str
    selectors: list[object]


class ACLUser(_ACLFields):
    flags: list[str]


ACLChecks = Mapping[str, Mapping[str, object] | None]


def validate_admin(value: object) -> AdminCredentials:
    """Validate a decoded administration credential.
    Why: Only the operator identity may own the management channel.
    Args: value is the untrusted JSON document.
    How: Check the integer schema, non-default username and nonempty NUL-free password.
    Returns: The three supported fields. Invalid credentials raise AdminUnavailable.
    """
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int
            or value['schema_version'] != 1 or not isinstance(value.get('username'), str)
            or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}', value['username'])
            or value['username'] == 'default' or not isinstance(value.get('password'), str)
            or not value['password'] or '\0' in value['password']):
        raise AdminUnavailable('Invalid Valkey administration credential format')
    return {'schema_version': 1, 'username': value['username'], 'password': value['password']}


def new_admin() -> AdminCredentials:
    """Create an administration identity for a fresh installation.
    Why: The management channel must be independent of tenant passwords.
    Args: None.
    How: Pair the reserved account with 32 random bytes encoded for transport.
    Returns: A version-one credential that has not been published.
    """
    return {'schema_version': 1, 'username': ADMIN_USERNAME, 'password': secrets.token_urlsafe(32)}


def load_admin(path: Path | str) -> AdminCredentials:
    """Read the operator's private cache credential.
    Why: A link, shared file or foreign owner cannot establish authority.
    Args: path names the credential file.
    How: Open without following links, check the descriptor for owner and mode 0600, then validate JSON.
    Returns: The credential. Unreadable or invalid input raises AdminUnavailable without secret details.
    """
    try:
        descriptor = os.open(Path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'r') as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600
                    or metadata.st_uid != os.geteuid()):
                raise ValueError('Credential must be a private regular file owned by the operator')
            return validate_admin(json.load(stream))
    except (OSError, ValueError, AdminUnavailable):
        raise AdminUnavailable('Private Valkey administration credentials unavailable; controlled initialization is required') from None


def admin_acl_line(credentials: AdminCredentials) -> str:
    """Render the baseline administration rule.
    Why: Reload and verification need no tenant key access.
    Args: credentials supplies the account and private password.
    How: Validate the identity and grant only the management commands after a full reset.
    Returns: One ACL line containing the password digest.
    """
    credentials = validate_admin(credentials)
    digest = hashlib.sha256(credentials['password'].encode('utf-8')).hexdigest()
    return (f"user {credentials['username']} reset on #{digest} resetkeys resetchannels -@all "
            '+ping +acl|load +acl|getuser')


def tuning_admin_acl_line(credentials: AdminCredentials) -> str:
    """Render the administration rule for memory tuning.
    Why: Existing installations must opt into the extra configuration commands through a checked transition.
    Args: credentials supplies the existing operator identity.
    How: Extend the baseline with CONFIG GET and CONFIG SET.
    Returns: One rule retaining the original identity and key restrictions.
    """
    return admin_acl_line(credentials) + ' +config|get +config|set'


def command(credentials: AdminCredentials, socket: Path | str, *arguments: str) -> object:
    """Run one authenticated command on the local cache.
    Why: Callers need checked replies without passwords in command arguments or errors.
    Args: credentials identifies the caller, socket names the Unix endpoint and arguments specifies the command.
    How: Use the client authentication environment and decode JSON within a ten-second timeout.
    Returns: The decoded reply, possibly null. Transport and server errors raise AdminUnavailable.
    """
    credentials = validate_admin(credentials)
    client = shutil.which('valkey-cli') or shutil.which('redis-cli')
    if not client:
        raise AdminUnavailable('Valkey administration client unavailable')
    environment = dict(os.environ, REDISCLI_AUTH=credentials['password'])
    try:
        result = subprocess.run([client, '-e', '--json', '-s', str(socket), '--user', credentials['username'], *arguments],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, env=environment, timeout=10)
        if result.returncode:
            raise ValueError('Client or server rejected the command')
        value = json.loads(result.stdout)
        if isinstance(value, dict) and 'error' in value:
            raise ValueError('Server rejected the command')
        return value
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AdminUnavailable('Valkey administration command failed; verify the authorized management channel') from None


def _reply_fields(value: object) -> dict[str, object]:
    """Normalize a cache reply without discarding duplicate fields.
    Why: Legacy clients report alternating names and values instead of a JSON map.
    Args: value is the decoded response from ACL GETUSER or CONFIG GET.
    How: Check names, pair counts and uniqueness before accepting the field map.
    Returns: The named fields. Malformed replies raise AdminUnavailable.
    """
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return value
    if isinstance(value, list) and len(value) % 2 == 0:
        names = value[::2]
        if all(isinstance(key, str) for key in names) and len(set(names)) == len(names):
            return dict(zip(names, value[1::2], strict=True))
    raise AdminUnavailable('Valkey returned invalid or duplicate response fields')


def _is_acl_user(fields: dict[str, object]) -> TypeGuard[ACLUser]:
    """Validate the fields consumed from a live user response.
    Why: Missing optional fields differ across servers, but invalid types cannot prove access.
    Args: fields contains a normalized ACL GETUSER reply.
    How: Require string flags and check the shape of every supported field when present.
    Returns: True if the original reply can be used for live ACL checks.
    """
    for key in ('flags', 'passwords'):
        items = fields.get(key, [] if key == 'passwords' else None)
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            return False
    return (all(isinstance(fields.get(key, ''), str) for key in ('commands', 'keys', 'channels'))
            and isinstance(fields.get('selectors', []), list))


def get_user(credentials: AdminCredentials, socket: Path | str, username: str) -> ACLUser | None:
    """Read one live ACL identity.
    Why: Absence must be distinguishable from invalid verification data.
    Args: credentials authorizes inspection, socket selects the local cache and username selects the account.
    How: Normalize the map or field pairs and validate the live fields before comparison.
    Returns: The reported user, None for absence or AdminUnavailable for malformed data.
    """
    value = command(credentials, socket, 'ACL', 'GETUSER', username)
    if value is None:
        return None
    fields = _reply_fields(value)
    if not _is_acl_user(fields):
        raise AdminUnavailable('Valkey returned an invalid user verification response')
    return fields


def _admin_matches(content: str, username: str) -> list[str]:
    """Collect every ACL line naming an account.
    Why: Duplicate and quoted names must remain visible to ownership checks.
    Args: content is the ACL text and username is the exact identity.
    How: Compare the second field of user declarations after stripping quotes.
    Returns: Matching lines in file order, without line endings.
    """
    matches = []
    for line in content.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) >= 2 and fields[0] == 'user' and fields[1].strip('\'"') == username:
            matches.append(line)
    return matches


def _known_admin_rule(content: str, credentials: AdminCredentials) -> str:
    """Identify the managed administration profile.
    Why: An operator edit must stop automatic replacement.
    Args: content is the current ACL and credentials identifies its owner.
    How: Require exactly one baseline or tuning rule with the expected digest.
    Returns: The exact rule. Ambiguity or drift raises AdminUnavailable.
    """
    matches = _admin_matches(content, credentials['username'])
    if len(matches) != 1 or matches[0] not in (admin_acl_line(credentials), tuning_admin_acl_line(credentials)):
        raise AdminUnavailable('Administration ACL requires controlled initialization or recovery')
    return matches[0]


def prepare_admin(acl_path: Path | str, credential_path: Path | str, operation: Path | str,
                  lock: MaintenanceLock) -> dict[str, str | bool]:
    """Prepare management files while the installer owns the service boundary.
    Why: Starting the cache with a mismatched credential would lose management access.
    Args: acl_path and credential_path name the files, operation stores recovery data and lock owns maintenance.
    How: Reuse a known identity or stage and verify a new rule, rolling back failed publication.
    Returns: Preparation status and activation requirement. Failure raises AdminUnavailable and retains evidence.
    """
    from recovery import ConfigTransaction, require_lock
    require_lock(lock)
    acl_path, credential_path = Path(acl_path), Path(credential_path)
    existing = os.path.lexists(credential_path)
    credentials = load_admin(credential_path) if existing else new_admin()
    try:
        original = acl_path.read_bytes().decode('utf-8')
    except (OSError, UnicodeError):
        raise AdminUnavailable('An owned, readable Valkey ACL file is required before administration preparation') from None
    rule = admin_acl_line(credentials)
    matches = _admin_matches(original, credentials['username'])
    if matches:
        if existing:
            _known_admin_rule(original, credentials)
            return {'status': 'already_prepared', 'requires_activation': True}
        raise AdminUnavailable('Existing administration identity does not match private credentials; controlled recovery is required')
    content = original + ('\n' if original and not original.endswith('\n') else '') + rule + '\n'
    transaction = ConfigTransaction(operation, lock)
    transaction.record.update({'role': 'valkey-administration-bootstrap', 'runtime_scope': 'bootstrap-pending', 'services': []})
    try:
        if not existing:
            transaction.stage(credential_path, json.dumps(credentials, indent=2) + '\n', mode=0o600)
        transaction.stage(acl_path, content)
        def validate(candidates: dict[str, str]) -> bool:
            """Verify the staged credential and rule together.
            Why: An existing password may be reused without staging its file.
            Args: candidates maps resolved destinations to temporary files.
            How: Load the staged or existing identity and compare the staged rule.
            Returns: True for a matching pair. Unreadable files abort validation.
            """
            identity = candidates.get(str(credential_path.resolve()), str(credential_path))
            acl = candidates[str(acl_path.resolve())]
            return load_admin(identity) == credentials and admin_acl_line(load_admin(identity)) in Path(acl).read_text().splitlines()
        transaction.validate(validate)
        transaction.publish()
        if load_admin(credential_path) != credentials or rule not in acl_path.read_text().splitlines():
            raise RuntimeError('Published administration files could not be verified')
        transaction.record['phase'] = 'bootstrap_prepared'
        transaction._write_record()
        return {'status': 'prepared', 'requires_activation': True, 'operation': str(transaction.directory)}
    except Exception:
        if any(entry['publish_attempted'] for entry in transaction.record['files']):
            try:
                restored = transaction.rollback(lambda paths: True, lambda paths: True)
            except Exception:
                restored = False
            if not restored:
                raise AdminUnavailable('Valkey bootstrap recovery required; retain operation artifacts') from None
        raise AdminUnavailable('Valkey administration preparation failed; retain operation artifacts') from None


def verify_admin(credential_path: Path | str, socket: Path | str) -> bool:
    """Confirm live administration access.
    Why: Published files alone cannot prove authentication works.
    Args: credential_path names the private identity and socket selects the local cache.
    How: Check PING, the enabled flag and the expected password digest.
    Returns: True on success. Failed verification raises AdminUnavailable.
    """
    credentials = load_admin(credential_path)
    user = get_user(credentials, socket, credentials['username'])
    digest = hashlib.sha256(credentials['password'].encode('utf-8')).hexdigest()
    if (command(credentials, socket, 'PING') != 'PONG' or not user
            or 'on' not in user['flags'] or digest not in user.get('passwords', [])):
        raise AdminUnavailable('Valkey administration identity could not be verified')
    return True


def _systemctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run a bounded service manager command.
    Why: Installer decisions require observable unit state and exit status.
    Args: arguments contains the systemctl action and unit options.
    How: Capture both streams without interactive input for at most 30 seconds.
    Returns: The completed command. Launch or timeout errors raise AdminUnavailable.
    """
    try:
        return subprocess.run(['systemctl', *arguments], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise AdminUnavailable('Cache service operation failed') from None


def _cache_processes() -> set[int]:
    """Inventory cache server processes.
    Why: Unmanaged instances and background work prevent safe adoption.
    Args: None.
    How: Match executable names and resolved package aliases under procfs, including deleted binaries.
    Returns: Live process IDs. Inaccessible process metadata raises AdminUnavailable.
    """
    executables = {'valkey-server', 'redis-server'}
    for name in tuple(executables):
        installed = shutil.which(name)
        if installed:
            executables.add(Path(installed).resolve().name)
    processes = set()
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        try:
            name = Path(os.readlink(path / 'exe')).name.removesuffix(' (deleted)')
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            raise AdminUnavailable('Cache process inventory is unavailable') from None
        if name in executables:
            processes.add(int(path.name))
    return processes


def cache_inventory() -> CacheState:
    """Identify the installed cache service and process.
    Why: The installer must avoid starting competing servers.
    Args: None.
    How: Reconcile recognized vendor units, aliases and main PID with the process inventory.
    Returns: The observed service, activity and PID, or an empty state. Ambiguity raises AdminUnavailable.
    """
    units: dict[str, CacheState] = {}
    for name in ('valkey.service', 'valkey-server.service', 'redis-server.service'):
        override = Path('/etc/systemd/system') / name
        if name.startswith('valkey') and (override.exists() or override.is_symlink()):
            if not override.is_symlink() or not str(override.resolve()).startswith(('/usr/lib/systemd/system/', '/lib/systemd/system/')):
                raise AdminUnavailable('A custom cache unit needs explicit stopped-service adoption')
        result = _systemctl('show', name, '--property=Id,LoadState,ActiveState,FragmentPath,MainPID')
        fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        if fields.get('LoadState') == 'not-found':
            continue
        if result.returncode or fields.get('LoadState') != 'loaded' or fields.get('ActiveState') not in ('active', 'inactive', 'failed'):
            raise AdminUnavailable('Cache service identity is unavailable or transitioning')
        if name == 'redis-server.service':
            if fields['ActiveState'] == 'active':
                raise AdminUnavailable('A running Redis service needs controlled adoption')
            continue
        fragment = fields.get('FragmentPath', '')
        if (not fragment.startswith(('/usr/lib/systemd/system/', '/lib/systemd/system/'))
                or fields.get('Id') not in ('valkey.service', 'valkey-server.service')):
            raise AdminUnavailable('Cache service is not a recognized vendor unit')
        try:
            pid = int(fields['MainPID'])
        except (ValueError, KeyError):
            raise AdminUnavailable('Cache process identity is invalid') from None
        active = fields['ActiveState'] == 'active'
        if active and pid <= 0:
            raise AdminUnavailable('Active cache process identity is missing')
        units[fields['Id']] = {'service': fields['Id'], 'active': active, 'pid': pid}
    if len(units) > 1:
        raise AdminUnavailable('Competing cache service identities need controlled adoption')
    state: CacheState = next(iter(units.values())) if units else {'service': None, 'active': False, 'pid': 0}
    processes = _cache_processes()
    if state['active'] and state['pid'] not in processes:
        raise AdminUnavailable('Cache process identity changed during inventory')
    if processes - ({state['pid']} if state['active'] else set()):
        raise AdminUnavailable('An unmanaged cache process or background operation is running')
    return state


def cache_preflight(acl_path: Path | str, credential_path: Path | str, config_path: Path | str,
                    desired: str, socket: Path | str, lock: MaintenanceLock) -> CacheState:
    """Check the cache before changing packages or configuration.
    Why: An active cache cannot silently adopt new startup settings.
    Args: acl_path, credential_path and config_path name current files, desired is proposed text, socket selects the cache and lock owns maintenance.
    How: Inspect service identity and require matching configuration and verified access when active.
    Returns: The observed state. Unsafe adoption raises AdminUnavailable before changes.
    """
    from recovery import require_lock
    require_lock(lock)
    state = cache_inventory()
    credentials = load_admin(credential_path) if state['active'] or os.path.lexists(credential_path) else None
    try:
        content = Path(acl_path).read_bytes().decode('utf-8') if Path(acl_path).exists() else ''
        username = credentials['username'] if credentials else ADMIN_USERNAME
        matches = _admin_matches(content, username)
        if matches:
            if not credentials:
                raise AdminUnavailable('Cache administration files require controlled recovery')
            _known_admin_rule(content, credentials)
        if state['active']:
            if not matches or Path(config_path).read_bytes() != desired.encode('utf-8'):
                raise AdminUnavailable('Running cache configuration changes require an explicit stopped-service procedure')
            check_acl(acl_path, credential_path, socket, lock)
    except (OSError, UnicodeError):
        raise AdminUnavailable('Cache preflight files are unavailable') from None
    return state


def _pending_package_policy(record: ConfigurationRecord, path: Path) -> bool:
    """Recognize an interrupted temporary startup policy.
    Why: Only a single newly published file is safe to remove automatically.
    Args: record is the installer journal and path is the absolute policy destination.
    How: Check the role, scope, phase, publication attempt and absence of other changes.
    Returns: True for an eligible operation. Missing required evidence rejects the journal.
    """
    files = record['files']
    return (record['role'] == 'temporary-cache-package-start-policy'
            and record['runtime_scope'] == 'package-policy'
            and record['phase'] in ('publishing', 'published', 'restoring_configuration')
            and not any(record.get(key) for key in ('links', 'new_directories', 'unchanged_files'))
            and len(files) == 1 and files[0]['path'] == str(path)
            and files[0]['before'] is None and files[0]['publish_attempted'] is True)


def _retained_package_policy(path: Path | str, operation: Path | str,
                             lock: MaintenanceLock) -> tuple[ConfigTransaction, FileSignature] | None:
    """Locate the installer operation that owns a retained policy.
    Why: Recovery must preserve operator policies and ambiguous changes.
    Args: path is the policy, operation locates the installer journals and lock owns maintenance.
    How: Check pending records against timestamp, link count and rollback candidates.
    Returns: The unique transaction and signature, or None if unrelated. Ambiguity raises AdminUnavailable.
    """
    from recovery import ConfigTransaction, signature
    operation = Path(operation).absolute()
    if operation.name != 'package-policy' or not operation.parent.name.startswith('valkey-install-'):
        return None
    path = Path(path).absolute()
    matches = []
    pending = False
    for directory in operation.parent.parent.glob('valkey-install-*/package-policy'):
        if directory.resolve() != directory:
            continue
        try:
            transaction = ConfigTransaction.load(directory, lock)
            if not _pending_package_policy(transaction.record, path):
                continue
            pending = True
            live = signature(path)
            candidate = transaction.record['files'][0]['candidate']
            # Publication preserves the candidate timestamp, including on older journals.
            if (live is not None and live['mtime_ns'] == candidate['mtime_ns']
                    and path.stat().st_nlink == 1
                    and transaction.rollback_candidates() == {str(path): None}):
                matches.append((transaction, live))
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            continue
    if len(matches) == 1:
        return matches[0]
    if pending:
        raise AdminUnavailable('Retained LeanStack package-start policy changed or ownership is ambiguous; review the installer operation before retrying')
    return None


def _audit_retry_packages() -> None:
    """Check package consistency before a retry.
    Why: Incomplete package operations must retain the protective policy.
    Args: None.
    How: Require a successful, silent dpkg audit within 30 seconds.
    Returns: None. Uncertain package state raises AdminUnavailable.
    """
    message = 'Cannot resume cache package installation; run sudo dpkg --audit and resolve the reported package state before retrying'
    try:
        result = subprocess.run(['dpkg', '--audit'], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise AdminUnavailable(message) from None
    if result.returncode or result.stdout.strip() or result.stderr.strip():
        raise AdminUnavailable(message)


def recover_package_start_policy(path: Path | str, operations: Path | str, lock: MaintenanceLock) -> None:
    """Recover an interrupted installer startup policy.
    Why: An abandoned shim can block subsequent cache starts.
    Args: path names the policy, operations contains installer journals and lock owns maintenance.
    How: Roll back only a verified retained transaction and leave unrelated policies alone.
    Returns: None. Failed restoration raises AdminUnavailable.
    """
    from recovery import require_lock
    require_lock(lock)
    if not os.path.lexists(path):
        return
    probe = Path(operations) / 'valkey-install-recovery' / 'package-policy'
    retained = _retained_package_policy(path, probe, lock)
    if retained is None:
        return
    transaction, _ = retained
    if not transaction.rollback(lambda paths: True, lambda paths: True):
        raise AdminUnavailable('Could not restore recorded cache package-start policy')


def _stage_package_policy(path: Path | str, operation: Path | str, lock: MaintenanceLock) -> ConfigTransaction:
    """Stage the temporary cache startup restriction.
    Why: Package installation must not start a cache before its identity is ready.
    Args: path is the policy destination, operation stores recovery data and lock owns maintenance.
    How: Stage an executable policy limited to cache services and require an absent predecessor.
    Returns: The validated unpublished transaction. An existing policy raises AdminUnavailable.
    """
    from recovery import ConfigTransaction
    policy = ('#!/bin/sh\ncase "$1" in\n'
              'valkey|valkey.service|valkey-server|valkey-server.service|redis-server|redis-server.service) exit 101 ;;\n'
              'esac\nexit 0\n')
    transaction = ConfigTransaction(operation, lock)
    transaction.record.update({'role': 'temporary-cache-package-start-policy', 'runtime_scope': 'package-policy'})
    transaction.stage(path, policy, mode=0o755)
    if transaction.record['files'][0]['before'] is not None:
        raise AdminUnavailable('Package-start policy appeared during staging; inspect it before retrying')
    transaction.validate(lambda candidates: True)
    return transaction


@contextmanager
def package_start_policy(policy_path: Path | str, operation: Path | str, lock: MaintenanceLock) -> Iterator[None]:
    """Block automatic cache startup during package installation.
    Why: Resuming an interrupted installation must preserve operator changes.
    Args: policy_path names the shim, operation identifies the installer attempt and lock owns maintenance.
    How: Publish a new policy or audit a retained one, then verify ownership and roll back on exit.
    Returns: Yield None with the policy in place. Unsafe cleanup raises AdminUnavailable.
    """
    from recovery import require_lock, signature
    require_lock(lock)
    retained = os.path.lexists(policy_path)
    if retained:
        previous = _retained_package_policy(policy_path, operation, lock)
        if previous is None:
            raise AdminUnavailable('Existing operator package-start policy is preserved; install cache packages under that policy before retrying')
        transaction, identity = previous
        _audit_retry_packages()
        if signature(policy_path) != identity:
            raise AdminUnavailable('Retained LeanStack package-start policy changed during package audit')
        transaction.rollback_candidates()
    else:
        transaction = _stage_package_policy(policy_path, operation, lock)
    try:
        if not retained:
            transaction.publish()
        yield
    finally:
        try:
            if retained and signature(policy_path) not in (None, identity):
                restored = False
            else:
                restored = transaction.rollback(lambda paths: True, lambda paths: True)
        except Exception:
            restored = False
        if not restored:
            raise AdminUnavailable('Temporary package-start policy recovery required; retain operation artifacts')


def activate_cache(before: CacheState, credential_path: Path | str, socket: Path | str,
                   lock: MaintenanceLock) -> CacheState:
    """Enable and verify the adopted cache.
    Why: An active cache must retain its process and tenant data.
    Args: before is the preflight state, credential_path and socket select the management channel and lock owns maintenance.
    How: Recheck ownership, start only an inactive service, then verify process and administration access.
    Returns: The active state. Identity drift or failed readiness raises AdminUnavailable.
    """
    from recovery import require_lock
    require_lock(lock)
    current = cache_inventory()
    if not current['service'] or (before['service'] and before['service'] != current['service']):
        raise AdminUnavailable('Cache service adoption changed unexpectedly')
    if ((before['active'] and (not current['active'] or before['pid'] != current['pid']))
            or (not before['active'] and current['active'])):
        raise AdminUnavailable('Cache startup boundary changed; controlled recovery is required')
    if _systemctl('enable', current['service']).returncode:
        raise AdminUnavailable('Cache service enable failed')
    if not before['active'] and _systemctl('start', current['service']).returncode:
        raise AdminUnavailable('Cache service start failed')
    after = cache_inventory()
    if (not after['active'] or after['service'] != current['service']
            or (before['active'] and after['pid'] != before['pid'])):
        raise AdminUnavailable('Cache process readiness failed')
    verify_admin(credential_path, socket)
    return after


def reload_acl(acl_path: Path | str, credential_path: Path | str, socket: Path | str, content: str,
               expected_users: ACLChecks, operation: Path | str, lock: MaintenanceLock, *,
               on_prepared: Callable[[Path], None] | None = None) -> dict[str, str]:
    """Publish an ACL and verify affected users.
    Why: A failed reload must restore both the file and live accounts.
    Args: acl_path and credential_path name managed files, socket selects the cache, content is proposed text, expected_users specifies checks or absence, operation stores recovery data, lock owns maintenance and on_prepared registers the journal.
    How: Preserve the exact admin rule, capture affected accounts, publish, reload and compare live state.
    Returns: Unchanged or active status. AdminUnavailable reports failed activation and any required recovery.
    """
    from recovery import ConfigTransaction, require_lock
    require_lock(lock)
    credentials = load_admin(credential_path)
    if (not isinstance(content, str) or not isinstance(expected_users, dict) or not expected_users
            or any(not isinstance(name, str) or name == credentials['username']
                   or (name == 'default' and state != {'enabled': False})
                   or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}', name)
                   or (state is not None and (not isinstance(state, dict) or not state
                       or set(state) - {'enabled', 'flags', 'passwords', 'keys', 'commands', 'command_tokens', 'channels', 'selectors'}
                       or ('enabled' in state and type(state['enabled']) is not bool)
                       or ('command_tokens' in state and (not isinstance(state['command_tokens'], list)
                           or not state['command_tokens'] or any(not isinstance(token, str)
                               or not re.fullmatch(r'[+-][a-z][a-z0-9_|-]*', token) for token in state['command_tokens'])))))
                   for name, state in expected_users.items())):
        raise AdminUnavailable('Invalid ACL update verification request')
    try:
        original = Path(acl_path).read_bytes().decode('utf-8')
    except (OSError, UnicodeError):
        raise AdminUnavailable('An owned readable ACL file is required for live updates') from None
    rule = _known_admin_rule(original, credentials)
    if _admin_matches(content, credentials['username']) != [rule]:
        raise AdminUnavailable('ACL update must preserve the exact administration identity')
    verify_admin(credential_path, socket)
    if not _admin_profile_matches(get_user(credentials, socket, credentials['username']), credentials, rule):
        raise AdminUnavailable('Administration capability state requires controlled reconciliation')
    before = {name: get_user(credentials, socket, name) for name in expected_users}

    def matches(actual: Mapping[str, ACLUser | None], expected: ACLChecks) -> bool:
        """Compare observed accounts with requested postconditions.
        Why: Tenant updates can require absence, exact fields or specific command grants.
        Args: actual holds live users and expected maps names to constraints or None for absence.
        How: Check each requested field, interpreting enabled flags and individual command tokens.
        Returns: True only if all account checks pass.
        """
        for name, state in expected.items():
            user = actual[name]
            if state is None:
                if user is not None:
                    return False
                continue
            if user is None:
                return False
            for key, value in state.items():
                if key == 'enabled':
                    valid = ('on' in user['flags']) == value
                elif key == 'command_tokens':
                    valid = isinstance(value, list) and all(token in user.get('commands', '').split() for token in value)
                else:
                    valid = user.get(key) == value
                if not valid:
                    return False
        return True

    def live_matches(expected: ACLChecks) -> bool:
        """Recheck affected accounts after a reload.
        Why: Activation and rollback both require fresh observations.
        Args: expected maps each account to constraints or None for absence.
        How: Fetch each identity over the authenticated socket and compare its fields.
        Returns: True on a match. Failed reads abort verification.
        """
        return matches({name: get_user(credentials, socket, name) for name in expected}, expected)

    if content == original and matches(before, expected_users):
        return {'status': 'unchanged'}
    transaction = ConfigTransaction(operation, lock)
    transaction.record.update({'role': 'valkey-acl-reload', 'runtime_scope': 'acl-only', 'live_users_before': before})
    try:
        transaction._write_record()
        if on_prepared is not None:
            on_prepared(transaction.directory)
        transaction.stage(acl_path, content)
        transaction.validate(lambda candidates: load_admin(credential_path) == credentials
                             and _admin_matches(Path(candidates[str(Path(acl_path).resolve())]).read_text(),
                                                credentials['username']) == [rule])
        transaction.publish()
        transaction.record['phase'] = 'activating_acl'
        transaction._write_record()
        if command(credentials, socket, 'ACL', 'LOAD') != 'OK':
            raise AdminUnavailable('ACL load was not acknowledged')
        verify_admin(credential_path, socket)
        if not live_matches(expected_users):
            raise AdminUnavailable('ACL user verification failed')
        transaction.record['phase'] = 'acl_active'
        transaction._write_record()
        return {'status': 'active', 'operation': str(transaction.directory)}
    except Exception:
        if any(entry['publish_attempted'] for entry in transaction.record['files']):
            try:
                restored = transaction.rollback(
                    lambda paths: Path(acl_path).read_bytes() == original.encode('utf-8')
                                  and load_admin(credential_path) == credentials,
                    lambda paths: command(credentials, socket, 'ACL', 'LOAD') == 'OK'
                                  and verify_admin(credential_path, socket) and live_matches(before))
            except Exception:
                restored = False
            if not restored:
                raise AdminUnavailable('ACL recovery required; retain operation artifacts and stop further mutation') from None
            raise AdminUnavailable('ACL update failed; prior file and live user state restored') from None
        raise AdminUnavailable('ACL update failed before publication; retain operation artifacts') from None


def tenant_acl_line(user: str, password: str, prefix: str) -> str:
    """Render a tenant object-cache rule.
    Why: A tenant must stay inside its own key namespace and cannot flush shared databases.
    Args: user names a non-reserved account, password is alphanumeric and prefix is a 3–64 character literal.
    How: Validate all fields and append the ordered command grants and denials to the key pattern.
    Returns: A sensitive ACL line. Invalid fields raise AdminUnavailable.
    """
    if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}', user) or user in ('default', ADMIN_USERNAME)
            or not re.fullmatch(r'[A-Za-z0-9]+', password) or not re.fullmatch(r'[A-Za-z0-9_.:-]{3,64}', prefix)):
        raise AdminUnavailable('Invalid tenant ACL parameters')
    return f'user {user} on >{password} resetkeys ~{prefix}* {TENANT_ACL_COMMANDS}'


def default_off_acl(content: str) -> str:
    """Disable the default account in candidate ACL text.
    Why: Unauthenticated access would bypass tenant isolation.
    Args: content is the original ACL text.
    How: Replace existing default rules or prepend a disabled rule when absent.
    Returns: The updated ACL text.
    """
    if re.search(r'^user\s+default\s+', content, re.MULTILINE):
        return re.sub(r'^user\s+default\s+.*$', 'user default off', content, flags=re.MULTILINE)
    return 'user default off\n' + content


def tenant_acl_update(original: str, user: str, *, password: str | None = None,
                      prefix: str | None = None) -> tuple[str, dict[str, dict[str, object] | None]]:
    """Build one tenant change and its verification requirements.
    Why: Upgrades must preserve unrelated ACL lines while reconciling selected accounts.
    Args: original is the ACL text, user names the tenant, password selects creation or replacement when supplied and prefix scopes its keys.
    How: Remove matching declarations and optionally append a validated rule with the default account disabled.
    Returns: Candidate text and expected live fields, using None for deletion. Invalid rules raise AdminUnavailable.
    """
    if user in ('default', ADMIN_USERNAME):
        raise AdminUnavailable('Reserved tenant ACL username')
    removed = set(_admin_matches(original, user))
    content = ''.join(line for line in original.splitlines(keepends=True) if line.rstrip('\r\n') not in removed)
    expected: dict[str, dict[str, object] | None] = {user: None}
    if password is not None:
        if prefix is None:
            raise AdminUnavailable('Invalid tenant ACL parameters')
        rule = tenant_acl_line(user, password, prefix)
        content = default_off_acl(content)
        content += ('\n' if content and not content.endswith('\n') else '') + rule + '\n'
        expected[user] = {'enabled': True, 'passwords': [hashlib.sha256(password.encode()).hexdigest()], 'keys': f'~{prefix}*'}
        expected['default'] = {'enabled': False}
    return content, expected


def update_tenant_acl(acl_path: Path | str, credential_path: Path | str, socket: Path | str, user: str,
                      operation: Path | str, lock: MaintenanceLock, *, password: str | None = None,
                      prefix: str | None = None) -> dict[str, str]:
    """Apply one tenant ACL change.
    Why: Creation and deletion need the same checked publication and recovery path.
    Args: acl_path and credential_path select the files, socket selects the cache, user names the tenant, operation stores evidence, lock owns maintenance and password and prefix supply optional replacement access.
    How: Build the candidate from disk under the lease and submit it for authenticated reload.
    Returns: The reload status and operation path when changed. Failed verification raises AdminUnavailable.
    """
    from recovery import require_lock
    require_lock(lock)
    content, expected = tenant_acl_update(Path(acl_path).read_bytes().decode('utf-8'), user, password=password, prefix=prefix)
    return reload_acl(acl_path, credential_path, socket, content, expected, operation, lock)


def check_acl(acl_path: Path | str, credential_path: Path | str, socket: Path | str,
              lock: MaintenanceLock) -> AdminCredentials:
    """Verify the management identity before mutation.
    Why: Unexpected grants or a changed password require operator reconciliation.
    Args: acl_path names the rules, credential_path supplies the identity, socket selects the cache and lock owns maintenance.
    How: Compare the unique disk rule with authenticated live capabilities.
    Returns: Verified credentials. Drift raises AdminUnavailable.
    """
    from recovery import require_lock
    require_lock(lock)
    credentials = load_admin(credential_path)
    rule = _known_admin_rule(Path(acl_path).read_text(), credentials)
    verify_admin(credential_path, socket)
    if not _admin_profile_matches(get_user(credentials, socket, credentials['username']), credentials, rule):
        raise AdminUnavailable('Administration capability state requires controlled reconciliation')
    return credentials


_CLEANUP_COMMANDS = '-@all +scan +unlink'
_LITERAL_PREFIX = r'[A-Za-z0-9_.:-]{3,64}'


def _overlapping_prefix(left: str, right: str) -> bool:
    """Compare literal key namespaces.
    Why: Either prefix can grant access to keys in the other.
    Args: left and right are literal prefixes without wildcards.
    How: Check both prefix directions, including equality.
    Returns: True for overlapping namespaces.
    """
    return left.startswith(right) or right.startswith(left)


def _exclusive_tenant_prefix(content: str, credentials: AdminCredentials, user: str, prefix: str) -> None:
    """Require unambiguous ownership of a tenant prefix.
    Why: Broad or overlapping key patterns could expose neighboring data.
    Args: content is the ACL, credentials identifies the administrator, user is the tenant and prefix is its literal namespace.
    How: Reject reserved identities and inspect other users for broad, complex or intersecting rules.
    Returns: None. Unsafe rules raise AdminUnavailable.
    """
    if user in ('default', credentials['username']) or not re.fullmatch(_LITERAL_PREFIX, prefix):
        raise AdminUnavailable('Tenant ACL identity or literal cache prefix is invalid')
    for line in content.splitlines():
        fields = line.split()
        if not fields or fields[0].startswith('#'):
            continue
        if len(fields) < 3 or fields[0] != 'user':
            raise AdminUnavailable('Cache ACL rules require reconciliation before a tenant change')
        name, rules = fields[1], fields[2:]
        if name in (user, credentials['username']) or (name == 'default' and rules == ['off']):
            continue
        if name == 'default' or any(rule == 'allkeys' or '(' in rule or ')' in rule for rule in rules):
            raise AdminUnavailable(f'Cache prefix ownership is uncertain for ACL user {name}')
        for rule in rules:
            if '~' not in rule or rule.startswith(('>', '<')):
                continue
            match = re.fullmatch(r'~([A-Za-z0-9_.:-]+)\*', rule)
            if not match or _overlapping_prefix(prefix, match[1]):
                raise AdminUnavailable(f'Cache prefix overlaps or is ambiguous for ACL user {name}')


def _require_absent_tenant(acl: str, credentials: AdminCredentials, socket: Path | str, user: str,
                           prefix: str) -> None:
    """Reserve creation for a previously absent tenant.
    Why: Provisioning cannot take over existing access.
    Args: acl contains disk rules, credentials and socket select live access, user names the tenant and prefix scopes its keys.
    How: Validate the proposed rule and prefix and check absence on disk and in memory.
    Returns: None. An existing identity or conflicting prefix raises AdminUnavailable.
    """
    tenant_acl_line(user, 'placeholder', prefix)
    _exclusive_tenant_prefix(acl, credentials, user, prefix)
    if _admin_matches(acl, user) or get_user(credentials, socket, user) is not None:
        raise AdminUnavailable(f'Cache ACL user {user} already exists')


def _read_tenant_config(path: Path | str) -> str:
    """Read a bounded tenant configuration without following links.
    Why: A tenant controls the configuration tree and cannot choose another file for the operator to read.
    Args: path is the absolute wp-config.php location without parent traversal.
    How: Walk directory descriptors and decode at most 256 KiB from a regular file.
    Returns: UTF-8 text. Unsafe or unreadable input raises AdminUnavailable.
    """
    file = Path(path)
    if not file.is_absolute() or '..' in file.parts:
        raise AdminUnavailable('Tenant wp-config.php path is invalid')
    directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in file.parts[1:-1]:
            next_directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = next_directory
        descriptor = os.open(file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Tenant config must be a regular file')
            content = stream.read(256 * 1024 + 1)
        if len(content) <= 256 * 1024:
            return content.decode('utf-8')
    except (OSError, ValueError):
        pass
    finally:
        os.close(directory)
    raise AdminUnavailable('Cannot read tenant wp-config.php safely; restore the tenant configuration and retry')


def _tenant_cache_settings(path: Path | str, user: str, registered_prefix: str) -> tuple[str, str]:
    """Resolve literal cache settings for a registered tenant.
    Why: Deletion cannot execute tenant PHP or trust conflicting aliases.
    Args: path names wp-config.php, user is the registered account and registered_prefix may be empty on older sites.
    How: Check literal names, password, matching prefixes and database zero, rejecting duplicates.
    Returns: The tenant password and prefix. Uncertain ownership raises AdminUnavailable.
    """
    content = _read_tenant_config(path)
    matches = re.findall(r'''(?m)^\s*define\s*\(\s*['"](WP_REDIS_\w+|WP_CACHE_KEY_SALT)['"]\s*,\s*([^;\r\n]+)\)\s*;''', content)
    names = {'WP_REDIS_USERNAME', 'WP_REDIS_USER', 'WP_REDIS_PASSWORD', 'WP_REDIS_DATABASE',
             'WP_REDIS_PREFIX', 'WP_CACHE_KEY_SALT'}
    values = {}
    for name, value in matches:
        if name in names:
            if name in values:
                raise AdminUnavailable('Duplicate tenant cache settings in wp-config.php')
            values[name] = value.strip()
    def literal(name: str, pattern: str) -> str | None:
        """Read one quoted configuration literal.
        Why: Expressions are unsafe to evaluate during cleanup.
        Args: name selects a definition and pattern bounds its allowed contents.
        How: Require matching quotes around a full pattern match.
        Returns: The unquoted value or None when missing or invalid.
        """
        match = re.fullmatch(r'''(['"])(%s)\1''' % pattern, values.get(name, ''))
        return match[2] if match else None
    users = [literal(name, r'[A-Za-z0-9_.-]+') for name in ('WP_REDIS_USERNAME', 'WP_REDIS_USER') if name in values]
    prefixes = [literal(name, _LITERAL_PREFIX) for name in ('WP_REDIS_PREFIX', 'WP_CACHE_KEY_SALT') if name in values]
    password = literal('WP_REDIS_PASSWORD', r'[A-Za-z0-9]{1,512}')
    if (not users or any(value != user for value in users) or not prefixes or not prefixes[0]
            or any(value != prefixes[0] for value in prefixes[1:]) or (registered_prefix and registered_prefix != prefixes[0])
            or values.get('WP_REDIS_DATABASE', '0') != '0' or not password):
        raise AdminUnavailable('Tenant cache settings do not match the registered identity; correct wp-config.php and retry')
    return password, prefixes[0]


def _resp_send(connection: unix_socket.socket, *parts: bytes) -> None:
    """Send one binary-safe cache command.
    Why: Key names can contain line breaks and arbitrary bytes.
    Args: connection is the open tenant socket and parts contains the command and arguments.
    How: Frame an array of length-prefixed byte strings and send all bytes.
    Returns: None. Socket failures interrupt cleanup.
    """
    frames = [f'*{len(parts)}\r\n'.encode()]
    for part in parts:
        frames.extend((f'${len(part)}\r\n'.encode(), part, b'\r\n'))
    connection.sendall(b''.join(frames))


def _resp_line(stream: BinaryIO, kind: bytes) -> bytes:
    """Read a bounded protocol header.
    Why: Truncated or rejected replies cannot count as acknowledgements.
    Args: stream supplies binary replies and kind is the required marker.
    How: Read at most 96 bytes and check both the marker and line ending.
    Returns: Header payload bytes. Invalid framing raises ValueError.
    """
    line = stream.readline(96)
    if not line.startswith(kind) or not line.endswith(b'\r\n'):
        raise ValueError('Cache command rejected or response incomplete')
    return line[len(kind):-2]


def _resp_bulk(stream: BinaryIO, limit: int) -> bytes:
    """Read one bounded binary response.
    Why: An oversized key must not exhaust the cleanup budget.
    Args: stream supplies protocol bytes and limit is the remaining byte allowance.
    How: Validate the declared size before reading the payload and its terminator.
    Returns: The payload bytes. Invalid sizes or short reads raise ValueError.
    """
    size = int(_resp_line(stream, b'$'))
    if not 0 <= size <= limit:
        raise ValueError('Cache data exceeds the cleanup response limit')
    value = stream.read(size + 2)
    if len(value) != size + 2 or not value.endswith(b'\r\n'):
        raise ValueError('Incomplete cache response')
    return value[:-2]


@contextmanager
def _tenant_connection(socket_path: Path | str, user: str,
                       password: str) -> Iterator[tuple[unix_socket.socket, BinaryIO]]:
    """Authenticate a temporary tenant connection.
    Why: Cleanup must run with the tenant's restricted access.
    Args: socket_path names the Unix endpoint and user and password supply the tenant identity.
    How: Require a successful AUTH with a three-second timeout and close both handles on exit.
    Returns: Yield the socket and binary reader. Authentication failure interrupts cleanup.
    """
    with unix_socket.socket(unix_socket.AF_UNIX, unix_socket.SOCK_STREAM) as connection:
        connection.settimeout(3)
        connection.connect(str(socket_path))
        with connection.makefile('rb') as stream:
            _resp_send(connection, b'AUTH', user.encode(), password.encode())
            if _resp_line(stream, b'+') != b'OK':
                raise ValueError('Cache authentication rejected')
            yield connection, stream


def _sweep_tenant(connection: unix_socket.socket, stream: BinaryIO, prefix: bytes, deadline: float, *,
                  remove: bool, options_only: bool = False) -> None:
    """Sweep or verify one fenced namespace.
    Why: Deletion must reject foreign keys and detect remaining writers.
    Args: connection and stream carry replies, prefix scopes keys, deadline bounds work, remove deletes and options_only selects settings.
    How: Bound each scan to 8192 keys and 4 MiB of key data, check every prefix and unlink in groups of 32.
    Returns: None after a complete cursor pass. Invalid replies, timeout or remaining keys abort cleanup.
    """
    cursor = b'0'
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('Cache cursor did not complete within the cleanup deadline')
        connection.settimeout(min(3, remaining))
        _resp_send(connection, b'SCAN', cursor, b'MATCH', prefix + b'*', b'COUNT', b'256')
        if _resp_line(stream, b'*') != b'2':
            raise ValueError('Invalid cache scan response')
        cursor = _resp_bulk(stream, 20)
        count = int(_resp_line(stream, b'*'))
        if not cursor.isdigit() or not 0 <= count <= 8192:
            raise ValueError('Invalid cache scan cursor or batch')
        budget = 4 * 1024 * 1024
        keys = []
        for _ in range(count):
            key = _resp_bulk(stream, min(budget, 1024 * 1024))
            if not key.startswith(prefix):
                raise ValueError('Cache scan returned a key outside the tenant prefix')
            budget -= len(key)
            if options_only:
                # Redis Object Cache uses salt + table prefix (or blog ID) + :group:key.
                parts = key[len(prefix):].split(b':', 2)
                if len(parts) != 3 or parts[1] not in (b'options', b'site-options'):
                    continue
                if not remove:
                    raise AdminUnavailable('WordPress options changed during cache activation. Stop writers and retry')
            if not remove:
                raise AdminUnavailable('Tenant keys remain after the sweep; stop external writers and retry site deletion')
            keys.append(key)
        for start in range(0, len(keys), 32):
            if time.monotonic() >= deadline:
                raise ValueError('Cache unlink did not complete within the cleanup deadline')
            batch = keys[start:start + 32]
            _resp_send(connection, b'UNLINK', *batch)
            if not 0 <= int(_resp_line(stream, b':')) <= len(batch):
                raise ValueError('Cache unlink did not acknowledge the batch')
        if cursor == b'0':
            return


def clear_cached_options(config: Path, user: str, prefix: str, socket: str) -> None:
    """Discard WordPress settings from a previous connection before restoring the drop-in.
    Why: Changes made while disconnected cannot invalidate cached values or cached misses.
    Args: config is wp-config.php, user and prefix identify the tenant and socket is the managed Unix endpoint.
    How: Authenticate as the tenant and verify a second scan under the same ten-second deadline.
    Returns: None on success. Configuration, authentication or sweep failures prevent activation.
    """
    password, scope = _tenant_cache_settings(config, user, prefix)
    deadline = time.monotonic() + 10
    with _tenant_connection(socket, user, password) as (connection, stream):
        for remove in (True, False):
            _sweep_tenant(connection, stream, scope.encode(), deadline, remove=remove, options_only=True)


def _registered_cache(registry: Path | str, domain: str, user: str, prefix: str) -> int:
    """Check the registered owner of a cache namespace.
    Why: A repeated username or overlapping prefix makes deletion unsafe.
    Args: registry names the SQLite database, domain selects the site and user and prefix identify its cache.
    How: Read the site and search for conflicting registrations through a read-only connection.
    Returns: The integer site ID. Missing or conflicting identity raises AdminUnavailable.
    """
    from contextlib import closing
    with closing(sqlite3.connect(f'{Path(registry).resolve().as_uri()}?mode=ro', uri=True)) as connection:
        row = connection.execute('SELECT id,user,cache_prefix FROM sites WHERE domain=?', (domain,)).fetchone()
        if not row or type(row[0]) is not int or row[1] != user or row[2] and row[2] != prefix:
            raise AdminUnavailable('Tenant cache cleanup does not match the registered identity')
        overlapping = connection.execute(
            "SELECT domain FROM sites WHERE domain<>? AND (user=? OR (cache_prefix<>'' AND "
            '(substr(?,1,length(cache_prefix))=cache_prefix OR substr(cache_prefix,1,length(?))=?)))',
            (domain, user, prefix, prefix, prefix)).fetchone()
    if overlapping:
        raise AdminUnavailable('Tenant cache prefix or identity overlaps another registered site')
    return row[0]


def _verify_cache_scope(acl: str, credentials: AdminCredentials, socket: Path | str, user: str, prefix: str) -> None:
    """Check isolation before tenant cleanup.
    Why: An enabled default account or a broader live rule would invalidate ownership.
    Args: acl lists disk users, credentials and socket authorize inspection, user names the tenant and prefix selects its keys.
    How: Inspect disk rules, the live default account and enabled neighbor patterns.
    Returns: None. Ambiguous access raises AdminUnavailable.
    """
    _exclusive_tenant_prefix(acl, credentials, user, prefix)
    names = {fields[1] for fields in map(str.split, acl.splitlines()) if fields and fields[0] == 'user'}
    default = get_user(credentials, socket, 'default')
    if not default or 'on' in default['flags']:
        raise AdminUnavailable('Default cache user must be disabled before tenant cleanup')
    for name in names - {user, credentials['username'], 'default'}:
        live = get_user(credentials, socket, name)
        if live and 'on' in live['flags']:
            if live.get('selectors') or not isinstance(live.get('keys'), str):
                raise AdminUnavailable(f'Live cache access is ambiguous for ACL user {name}')
            _exclusive_tenant_prefix(f'user {name} {live["keys"] or "resetkeys"}', credentials, user, prefix)


def _cleanup_receipt(parent: Path, registry: Path | str, domain: str, user: str) -> Path:
    """Locate the stable receipt for a tenant purge.
    Why: A retry needs to find evidence after the ACL has been revoked.
    Args: parent stores operations, registry identifies the database and domain and user identify the site.
    How: Hash the resolved registry path and tenant identifiers into a filename.
    Returns: A receipt path without creating a file.
    """
    identity = hashlib.sha256(f'{Path(registry).resolve()}\n{domain}\n{user}'.encode()).hexdigest()
    return parent / f'valkey-purge-{identity}.json'


def _retry_revoked(receipt: Path, registry: Path | str, domain: str, user: str, prefix: str,
                   socket_identity: list[int]) -> str:
    """Verify an already revoked cleanup attempt.
    Why: An absent ACL alone cannot prove the tenant keys were removed.
    Args: receipt names the evidence, registry, domain and user identify the site, prefix may be empty and socket_identity holds device and inode.
    How: Check the bounded receipt against the current registration, prefix and cache socket.
    Returns: The proven prefix. Missing or inconsistent evidence stops the retry.
    """
    if not receipt.is_file() or receipt.is_symlink() or receipt.stat().st_size > 1024:
        raise AdminUnavailable('Tenant ACL is absent without a verified cache cleanup; reconcile the tenant ACL and retry')
    record = json.loads(receipt.read_text())
    if (not isinstance(record, dict) or not isinstance(saved_prefix := record.get('prefix'), str)
            or not re.fullmatch(_LITERAL_PREFIX, saved_prefix) or (prefix and saved_prefix != prefix)
            or record.get('site_id') != _registered_cache(registry, domain, user, saved_prefix)
            or record.get('socket') != socket_identity):
        raise AdminUnavailable('Cache cleanup record does not match the registered site; controlled recovery required')
    return saved_prefix


def _fence_tenant(args: Namespace, lock: MaintenanceLock, acl: str, active: ACLUser | None, user: str,
                  password: str, prefix: str, operation: Path) -> tuple[bytes, dict[str, object]]:
    """Restrict a tenant to scanning and unlinking its own keys.
    Why: Writers must lose access before the first sweep.
    Args: args selects cache paths, lock owns maintenance, acl and active are disk and live observations, user, password and prefix describe the tenant and operation stores recovery data.
    How: Check one matching rule and live digest, authenticate and reload the restricted rule.
    Returns: The fenced file bytes and expected user fields. A mismatch aborts cleanup.
    """
    existing = _admin_matches(acl, user)
    digest = hashlib.sha256(password.encode()).hexdigest()
    if (len(existing) != 1 or not active or 'on' not in active['flags'] or 'nopass' in active['flags']
            or active.get('passwords') != [digest] or active.get('keys') != f'~{prefix}*' or active.get('selectors')):
        raise AdminUnavailable('Tenant credentials or ACL do not match the registered prefix; reconcile and retry')
    with _tenant_connection(args.socket, user, password):
        pass
    fenced = f'user {user} reset on #{digest} resetkeys ~{prefix}* resetchannels {_CLEANUP_COMMANDS}'
    candidate = ''.join(fenced + '\n' if line.rstrip('\r\n') == existing[0] else line
                        for line in acl.splitlines(keepends=True))
    expected: dict[str, dict[str, object]] = {
        user: {'enabled': True, 'passwords': [digest], 'keys': f'~{prefix}*',
               'commands': _CLEANUP_COMMANDS, 'channels': '', 'selectors': []},
        'default': {'enabled': False},
    }
    reload_acl(args.acl, args.credentials, args.socket, candidate, expected, operation, lock)
    return candidate.encode(), expected[user]


def _verify_fenced_tenant(args: Namespace, credentials: AdminCredentials, user: str, expected_acl: bytes,
                          expected_user: Mapping[str, object]) -> None:
    """Recheck the tenant fence after sweeping.
    Why: A changed rule must stop revocation and receipt publication.
    Args: args selects cache paths, credentials authorizes inspection, user names the tenant and expected_acl and expected_user describe the fence.
    How: Compare exact file bytes, authentication flags and requested live fields.
    Returns: None. Any drift raises AdminUnavailable.
    """
    actual = get_user(credentials, args.socket, user)
    if (Path(args.acl).read_bytes() != expected_acl or not actual or 'on' not in actual['flags']
            or 'nopass' in actual['flags'] or any(actual.get(field) != value
             for field, value in expected_user.items() if field != 'enabled')):
        raise AdminUnavailable('Tenant cache ACL changed during cleanup; stop external changes and retry site deletion')


def purge_tenant(args: Namespace, fields: Sequence[str], operation: Path, lock: MaintenanceLock) -> None:
    """Purge a registered tenant and revoke its cache account.
    Why: A retry must preserve other tenants and prove cleanup before accepting an absent account.
    Args: args selects the cache and registry, fields contains user, prefix, config and domain, operation stores evidence and lock owns maintenance.
    How: Verify ownership, fence writes, sweep and verify within a shared 20-second deadline, record a receipt and revoke.
    Returns: None on verified completion or replay. Failure retains recovery evidence.
    """
    from recovery import write_operation
    user, prefix, config, domain = fields
    credentials = check_acl(args.acl, args.credentials, args.socket, lock)
    acl = Path(args.acl).read_bytes().decode()
    active = get_user(credentials, args.socket, user)
    receipt = _cleanup_receipt(operation.parent, args.registry, domain, user)
    socket_metadata = Path(args.socket).stat()
    socket_identity = [socket_metadata.st_dev, socket_metadata.st_ino]
    if active is None and not _admin_matches(acl, user):
        prefix = _retry_revoked(receipt, args.registry, domain, user, prefix, socket_identity)
        _verify_cache_scope(acl, credentials, args.socket, user, prefix)
        return
    password, prefix = _tenant_cache_settings(config, user, prefix)
    site_id = _registered_cache(args.registry, domain, user, prefix)
    _verify_cache_scope(acl, credentials, args.socket, user, prefix)
    try:
        fenced_acl, fenced_user = _fence_tenant(args, lock, acl, active, user, password, prefix, operation)
        with _tenant_connection(args.socket, user, password) as (connection, stream):
            deadline = time.monotonic() + 20
            _sweep_tenant(connection, stream, prefix.encode(), deadline, remove=True)
            _sweep_tenant(connection, stream, prefix.encode(), deadline, remove=False)
        _verify_fenced_tenant(args, credentials, user, fenced_acl, fenced_user)
    except (OSError, ValueError):
        raise AdminUnavailable('Tenant cache authentication or sweep failed; restore cache access and retry site deletion') from None
    write_operation(receipt.parent, receipt.name, {'site_id': site_id, 'prefix': prefix, 'socket': socket_identity}, lock)
    update_tenant_acl(args.acl, args.credentials, args.socket, user, operation.with_name(operation.name + '-revoke'), lock)


def get_maxmemory(credentials: AdminCredentials, socket: Path | str) -> int:
    """Read the effective cache memory limit.
    Why: Tuning requires a verified baseline before deciding whether eviction is possible.
    Args: credentials authorizes CONFIG GET and socket selects the cache.
    How: Accept map or paired fields and require decimal digits for maxmemory.
    Returns: The limit in bytes, with zero meaning unlimited. Invalid replies raise AdminUnavailable.
    """
    values = command(credentials, socket, 'CONFIG', 'GET', 'maxmemory')
    value = _reply_fields(values).get('maxmemory')
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+', value):
        raise AdminUnavailable('Valkey maxmemory readback is invalid')
    return int(value)


def _admin_profile_matches(user: ACLUser | None, credentials: AdminCredentials, rule: str) -> bool:
    """Compare a live administrator with its exact managed profile.
    Why: Unexpected key, channel or command grants must block mutation.
    Args: user is the observed account or None, credentials supplies the digest source and rule is the managed line.
    How: Check authentication flags, the sole password hash, exact command set and absence of data access.
    Returns: True only for the expected restricted identity.
    """
    expected = set(rule.split(' resetchannels ', 1)[1].split())
    return (user is not None and 'on' in user['flags'] and 'nopass' not in user['flags']
            and user.get('passwords') == [hashlib.sha256(credentials['password'].encode()).hexdigest()]
            and isinstance(user.get('commands'), str) and set(user['commands'].split()) == expected and user.get('keys') == ''
            and user.get('channels') == '' and not user.get('selectors', []))


def ensure_tuning_admin(acl_path: Path | str, credential_path: Path | str, socket: Path | str,
                        operation: Path | str, lock: MaintenanceLock, *,
                        on_prepared: Callable[[Path], None] | None = None) -> dict[str, str]:
    """Upgrade a known management profile for memory tuning.
    Why: Existing sites must keep their identities and cached data.
    Args: acl_path and credential_path select managed files, socket selects the cache, operation stores evidence, lock owns maintenance and on_prepared registers the journal.
    How: Replace only the recognized rule, reload and probe the limit, restoring the original profile on failure.
    Returns: Ready or active status. Failed transitions raise AdminUnavailable with recovery guidance.
    """
    from recovery import ConfigTransaction, require_lock
    require_lock(lock)
    credentials = check_acl(acl_path, credential_path, socket, lock)
    original = Path(acl_path).read_bytes().decode('utf-8')
    prior_rule = _known_admin_rule(original, credentials)
    target_rule = tuning_admin_acl_line(credentials)
    before = get_user(credentials, socket, credentials['username'])
    if not _admin_profile_matches(before, credentials, prior_rule):
        raise AdminUnavailable('Administration capability state requires controlled reconciliation')
    if prior_rule == target_rule:
        get_maxmemory(credentials, socket)
        return {'status': 'ready'}
    content = ''.join(target_rule + line[len(prior_rule):] if line.rstrip('\r\n') == prior_rule else line
                      for line in original.splitlines(keepends=True))
    transaction = ConfigTransaction(operation, lock)
    transaction.record.update({'role': 'valkey-tuning-capability', 'runtime_scope': 'acl-only', 'live_admin_before': before})
    try:
        transaction._write_record()
        if on_prepared is not None:
            on_prepared(transaction.directory)
        transaction.stage(acl_path, content)
        transaction.validate(lambda candidates: load_admin(credential_path) == credentials
                             and _known_admin_rule(Path(candidates[str(Path(acl_path).resolve())]).read_text(), credentials) == target_rule)
        transaction.publish()
        transaction.record['phase'] = 'activating_tuning_capability'
        transaction._write_record()
        if command(credentials, socket, 'ACL', 'LOAD') != 'OK':
            raise AdminUnavailable('Administration capability load was not acknowledged')
        verify_admin(credential_path, socket)
        if not _admin_profile_matches(get_user(credentials, socket, credentials['username']), credentials, target_rule):
            raise AdminUnavailable('Administration tuning capability verification failed')
        transaction.record['maxmemory_probe'] = get_maxmemory(credentials, socket)
        transaction.record['phase'] = 'tuning_capability_active'
        transaction._write_record()
        return {'status': 'active', 'operation': str(transaction.directory)}
    except Exception:
        if any(entry['publish_attempted'] for entry in transaction.record['files']):
            try:
                restored = transaction.rollback(
                    lambda paths: Path(acl_path).read_bytes() == original.encode('utf-8') and load_admin(credential_path) == credentials,
                    lambda paths: command(credentials, socket, 'ACL', 'LOAD') == 'OK'
                                  and verify_admin(credential_path, socket)
                                  and get_user(credentials, socket, credentials['username']) == before)
            except Exception:
                restored = False
            if not restored:
                raise AdminUnavailable('Administration capability recovery required; retain operation artifacts') from None
            raise AdminUnavailable('Administration capability upgrade failed; prior file and live identity restored') from None
        raise AdminUnavailable('Administration capability upgrade failed before publication; retain operation artifacts') from None


def validate_maxmemory_candidate(candidate: Path | str, operation: Path | str, lock: MaintenanceLock, *,
                                 startup_seconds: float = 5) -> bool:
    """Validate a standalone configuration with a private cache process.
    Why: Parsing must never activate the live socket, storage or external services.
    Args: candidate names up to 1 MiB of configuration, operation stores private diagnostics, lock owns maintenance and startup_seconds is a positive finite timeout.
    How: Reject external modes, remap I/O, require authenticated readiness and reap the process on exit.
    Returns: True on readiness. Invalid input or failed startup raises AdminUnavailable.
    """
    import resource
    import ctypes
    import math
    import shlex
    import signal
    import tempfile
    import time
    from recovery import require_lock
    require_lock(lock)
    if not math.isfinite(startup_seconds) or startup_seconds <= 0:
        raise AdminUnavailable('Native validation startup budget must be positive and finite')
    operation = Path(operation)
    metadata = operation.stat()
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077 or not operation.is_dir():
        raise AdminUnavailable('Native validation requires a private owned operation directory')
    candidate = Path(candidate)
    if candidate.stat().st_size > 1024 * 1024:
        raise AdminUnavailable('Valkey candidate exceeds the supported validation size')
    content = candidate.read_text()
    binary = shutil.which('valkey-server') or shutil.which('redis-server')
    if not binary:
        raise AdminUnavailable('Native Valkey candidate validation requires a server binary')
    version = subprocess.run([binary, '--version'], capture_output=True, text=True, timeout=5)
    supported = (re.search(r'\bv=7\.\d+\.\d+\b', version.stdout)
                 or re.search(r'^Redis server v=8\.0\.\d+\b', version.stdout))
    if version.returncode or not supported:
        raise AdminUnavailable('Native Valkey validation requires 7.x or the Redis 8.0 compatibility runtime')

    parent_pid = os.getpid()
    libc = ctypes.CDLL(None, use_errno=True)

    def limits() -> None:
        """Constrain the private validator before execution.
        Why: A dead controller cannot leave a cache process running.
        Args: None.
        How: Bind child death to the parent, check its PID and cap memory, CPU, file size, descriptors and core dumps.
        Returns: None. A failed guard prevents startup.
        """
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError('Cannot establish native validator parent-death cleanup')
        if os.getppid() != parent_pid:
            os.kill(os.getpid(), signal.SIGKILL)
        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    with tempfile.TemporaryDirectory(prefix='ls-vk-') as temporary:
        root = Path(temporary)
        overrides = {'port':'0', 'tls-port':'0', 'bind':'127.0.0.1', 'unixsocket':json.dumps(str(root / 's')),
                     'unixsocketperm':'700', 'daemonize':'no', 'supervised':'no', 'pidfile':json.dumps(str(root / 'pid')),
                     'logfile':json.dumps(str(root / 'server.log')), 'syslog-enabled':'no', 'dir':json.dumps(str(root)),
                     'dbfilename':'"empty.rdb"', 'save':'""', 'appendonly':'no', 'appendfilename':'"empty.aof"',
                     'appenddirname':'"aof"', 'aclfile':json.dumps(str(root / 'users.acl')), 'cluster-enabled':'no',
                     'cluster-config-file':json.dumps(str(root / 'nodes.conf'))}
        lines = []
        memory_lines = 0
        for line in content.splitlines(keepends=True):
            text = line.lstrip()
            if not text.strip() or text.startswith('#'):
                lines.append(line)
                continue
            match = re.match(r'([A-Za-z][A-Za-z0-9_-]*)(?:[ \t]|$)', text.rstrip('\r\n'))
            if not match:
                raise AdminUnavailable('Unsupported Valkey directive spelling for isolated validation')
            try:
                fields = shlex.split(text, comments=False)
            except ValueError:
                raise AdminUnavailable('Invalid Valkey candidate quoting') from None
            name = match[1].lower()
            if (name in ('include', 'loadmodule', 'replicaof', 'slaveof', 'sentinel', 'masterauth', 'masteruser')
                    or (name.startswith('cluster-') and (name != 'cluster-enabled' or fields[1:] != ['no']))
                    or (name.startswith('tls-') and (name != 'tls-port' or fields[1:] != ['0']))
                    or (name in ('port', 'daemonize', 'syslog-enabled')
                        and fields[1:] != ['0' if name == 'port' else 'no'])):
                raise AdminUnavailable('Valkey candidate requires an unsupported external/runtime validation mode')
            if name == 'maxmemory':
                memory_lines += 1
                if len(fields) != 2:
                    raise AdminUnavailable('Valkey maxmemory candidate is ambiguous')
            if name not in overrides:
                lines.append(line)
        if memory_lines != 1:
            raise AdminUnavailable('Valkey candidate must contain exactly one maxmemory directive')
        credentials = new_admin()
        (root / 'users.acl').write_text('user default off\n' + admin_acl_line(credentials) + '\n')
        (root / 'candidate.conf').write_text(''.join(lines) + '\n' + ''.join(key + ' ' + value + '\n' for key, value in overrides.items()))
        environment = dict(os.environ)
        environment.pop('NOTIFY_SOCKET', None)
        process = None
        ready = False
        try:
            with (root / 'process.log').open('w') as output:
                process = subprocess.Popen([binary, str(root / 'candidate.conf')], cwd=root, env=environment,
                                           stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                           start_new_session=True, preexec_fn=limits)
                deadline = time.monotonic() + startup_seconds
                while process.poll() is None and time.monotonic() < deadline:
                    if (root / 's').exists():
                        try:
                            if command(credentials, root / 's', 'PING') == 'PONG':
                                ready = True
                                break
                        except AdminUnavailable:
                            pass
                    time.sleep(0.02)
        finally:
            if process is not None:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=2)
            require_lock(lock)
            with tempfile.NamedTemporaryFile(prefix='valkey-validation-', suffix='.log', dir=operation, delete=False) as diagnostic:
                for name in ('process.log', 'server.log'):
                    if (root / name).exists():
                        with (root / name).open('rb') as stream:
                            stream.seek(max(0, (root / name).stat().st_size - 8192))
                            diagnostic.write(stream.read(8192))
        if not ready:
            raise AdminUnavailable('Valkey candidate validation failed; inspect private validation diagnostics')
    require_lock(lock)
    return True


def maxmemory_candidate(content: str, megabytes: int) -> str:
    """Reconcile the managed memory directive.
    Why: Equivalent values and unrelated configuration must survive upgrades.
    Args: content is the configuration text and megabytes is a positive integer in MiB.
    How: Compare supported units in bytes and replace or append a single directive when needed.
    Returns: Candidate text. Invalid budgets and duplicate directives raise AdminUnavailable.
    """
    if type(megabytes) is not int or megabytes <= 0:
        raise AdminUnavailable('Valkey memory target must be a positive integer in MiB')
    matches = list(re.finditer(r'^[ \t]*maxmemory(?:[ \t]+[^\r\n]*)?(?=\r?$)', content, re.M | re.I))
    if len(matches) > 1:
        raise AdminUnavailable('Valkey maxmemory candidate is ambiguous')
    if not matches:
        return content + ('\n' if content and not content.endswith('\n') else '') + f'maxmemory {megabytes}mb\n'
    match = matches[0]
    value = re.fullmatch(r'maxmemory[ \t]+([0-9]+)(b|k|kb|m|mb|g|gb)?[ \t]*', match[0].strip(), re.I)
    factors = {'':1, 'b':1, 'k':1000, 'kb':1024, 'm':1000000, 'mb':1024**2, 'g':1000000000, 'gb':1024**3}
    if value and int(value[1]) * factors[(value[2] or '').lower()] == megabytes * 1024**2:
        return content
    return content[:match.start()] + f'maxmemory {megabytes}mb' + content[match.end():]


def apply_maxmemory(config_path: Path | str, acl_path: Path | str, credential_path: Path | str,
                    socket: Path | str, megabytes: int, operation: Path | str, lock: MaintenanceLock, *,
                    allow_eviction: bool = False, on_prepared: Callable[[Path], None] | None = None) -> dict[str, str]:
    """Publish and verify the persistent and live memory limit.
    Why: Restoring settings cannot recover evicted keys.
    Args: config_path, acl_path and credential_path select managed files, socket selects the cache, megabytes is a positive MiB target, operation stores evidence, lock owns maintenance, allow_eviction permits reductions and on_prepared registers the journal.
    How: Guard ownership and eviction consent, validate privately, publish, journal runtime writes and verify both states.
    Returns: Ready or active status. Failures report restoration or required operator recovery through AdminUnavailable.
    """
    from recovery import ConfigTransaction, content_metadata, require_lock, signature
    require_lock(lock)
    if type(allow_eviction) is not bool:
        raise AdminUnavailable('Cache eviction consent must be an explicit boolean')
    config_path = Path(config_path).resolve()
    config_before = signature(config_path)
    content = config_path.read_bytes().decode('utf-8')
    if signature(config_path) != config_before:
        raise AdminUnavailable('Valkey configuration changed while reading')
    candidate = maxmemory_candidate(content, megabytes)
    target = megabytes * 1024**2
    credentials = check_acl(acl_path, credential_path, socket, lock)
    if _known_admin_rule(Path(acl_path).read_text(), credentials) != tuning_admin_acl_line(credentials):
        raise AdminUnavailable('Valkey tuning capability transition is required')
    acl_path = Path(acl_path).resolve()
    identity_before, acl_before = signature(credential_path), signature(acl_path)
    before = get_maxmemory(credentials, socket)

    def lowers(new: int, old: int) -> bool:
        """Detect a reduction in effective cache capacity.
        Why: Introducing a finite limit can evict keys.
        Args: new and old are byte limits with zero meaning unlimited.
        How: Compare only finite targets against the previous capacity.
        Returns: True when the change requires eviction consent.
        """
        return new != 0 and (old == 0 or new < old)

    if lowers(target, before) and not allow_eviction:
        raise AdminUnavailable('Valkey memory reduction requires explicit cache eviction opt-in')
    if candidate == content and before == target:
        if signature(config_path) != config_before:
            raise AdminUnavailable('Valkey configuration changed during verification')
        return {'status': 'ready'}

    transaction = ConfigTransaction(operation, lock)
    attempts: list[CacheAttempt] = []
    transaction.record.update({
        'role': 'valkey-maxmemory', 'runtime_scope': 'maxmemory-only',
        'validation_scope': 'isolated-maxmemory-remapped-io',
        'runtime_before': before, 'runtime_target': target,
        'allow_cache_eviction': allow_eviction, 'runtime_attempts': attempts,
    })

    def channel() -> None:
        """Revalidate authority before a memory operation.
        Why: A changed administrator or expired lease invalidates automatic recovery.
        Args: None.
        How: Check the lock, file signatures and live administration identity against the baseline.
        Returns: None. Changed ownership stops the transaction.
        """
        require_lock(lock)
        if signature(credential_path) != identity_before or signature(acl_path) != acl_before:
            raise AdminUnavailable('Valkey administration files changed; automatic tuning refused')
        if check_acl(acl_path, credential_path, socket, lock) != credentials:
            raise AdminUnavailable('Valkey administration identity changed')

    def set_memory(value: int, expected: int, purpose: str) -> None:
        """Apply one recorded memory change.
        Why: Lost acknowledgement can leave an applied change requiring recovery.
        Args: value is the target in bytes, expected is the prior byte limit and purpose distinguishes application from recovery.
        How: Verify authority and eviction consent, record intent before CONFIG SET, then record acknowledgement and readback.
        Returns: None. Failed checks raise AdminUnavailable and retain the journal.
        """
        channel()
        if get_maxmemory(credentials, socket) != expected:
            raise AdminUnavailable('Valkey runtime memory changed; automatic tuning refused')
        if lowers(value, expected) and not allow_eviction:
            raise AdminUnavailable('Valkey runtime recovery requires explicit cache eviction opt-in')
        attempt: CacheAttempt = {'value': value, 'purpose': purpose, 'acknowledged': False}
        attempts.append(attempt)
        transaction._write_record()
        if command(credentials, socket, 'CONFIG', 'SET', 'maxmemory', str(value)) != 'OK':
            raise AdminUnavailable('Valkey memory update was not acknowledged')
        attempt['acknowledged'] = True
        transaction._write_record()
        if get_maxmemory(credentials, socket) != value:
            raise AdminUnavailable('Valkey memory update readback did not match')
        attempt['verified'] = True
        transaction._write_record()

    try:
        transaction._write_record()
        if on_prepared is not None:
            on_prepared(transaction.directory)
        transaction.stage(config_path, candidate)
        if transaction.record['files'][0]['before'] != config_before:
            raise AdminUnavailable('Valkey configuration changed before staging')
        transaction.validate(lambda paths: validate_maxmemory_candidate(
            paths[str(config_path.resolve())], transaction.directory, lock))
        channel()
        if get_maxmemory(credentials, socket) != before:
            raise AdminUnavailable('Valkey runtime memory changed before publication')
        transaction.publish()
        if before != target:
            set_memory(target, before, 'apply')
        channel()
        entry = transaction.record['files'][0]
        expected_file = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
        if (content_metadata(signature(config_path)) != content_metadata(expected_file)
                or get_maxmemory(credentials, socket) != target):
            raise AdminUnavailable('Valkey file/runtime postcondition failed')
        transaction.record['phase'] = 'maxmemory_active'
        transaction._write_record()
        return {'status':'active', 'operation':str(transaction.directory)}
    except Exception:
        published = any(entry['publish_attempted'] for entry in transaction.record['files'])
        if not published:
            raise AdminUnavailable('Valkey memory update failed before publication; retain operation artifacts') from None
        try:
            channel()
            entry = transaction.record['files'][0]
            current_file = signature(config_path)
            expected_file = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
            if current_file is None or content_metadata(current_file) not in (
                    content_metadata(entry['before']), content_metadata(expected_file)):
                raise AdminUnavailable('Operator configuration changed; automatic recovery refused')
            current = get_maxmemory(credentials, socket)
            if current not in (before, target):
                raise AdminUnavailable('Operator runtime changed; automatic recovery refused')
            if current != before:
                if not transaction.record['runtime_attempts']:
                    raise AdminUnavailable('Unowned runtime change; automatic recovery refused')
                set_memory(before, current, 'recovery')
            def verify_runtime(paths: list[str]) -> bool:
                """Verify live recovery after file rollback.
                Why: A restored file cannot establish the active memory limit.
                Args: paths contains restored files required by the rollback callback interface.
                How: Recheck authority and compare the observed limit with the original byte value.
                Returns: True for a matching limit. Failed access aborts recovery.
                """
                channel()
                return get_maxmemory(credentials, socket) == before
            if not transaction.rollback(lambda paths: True, verify_runtime):
                raise AdminUnavailable('Valkey memory recovery failed')
        except Exception:
            try:
                transaction.record['phase'] = 'recovery_required'
                transaction._write_record()
            except Exception:
                pass
            raise AdminUnavailable('Valkey memory recovery required; retain operation artifacts; settings cannot restore evicted data') from None
        raise AdminUnavailable('Valkey memory update failed; prior file and runtime restored; settings cannot restore evicted data') from None


def main(argv: Sequence[str] | None = None) -> int:
    """Run a checked ACL maintenance action.
    Why: The CLI must serialize mutations and keep tenant secrets out of arguments.
    Args: argv selects the action and paths or defaults to process arguments.
    How: Acquire maintenance ownership, read at most 4096 input characters plus an overflow probe and dispatch validated fields.
    Returns: Exit status 0 for success, 75 for contention or 1 for handled errors. Invalid arguments exit through argparse.
    """
    import argparse
    import sys
    from maintenance import MaintenanceLock, MaintenanceBusy
    parser = argparse.ArgumentParser(description='Checked tenant ACL updates; tenant values arrive on stdin')
    parser.add_argument('action', choices=('check', 'absent', 'set', 'delete', 'unset-owned', 'purge'))
    parser.add_argument('--acl', default='/etc/valkey/users.acl')
    parser.add_argument('--credentials', default='/' + ADMIN_CREDENTIAL)
    parser.add_argument('--socket', default='/run/valkey/valkey.sock')
    parser.add_argument('--operations', default='/var/backups/lsctl/operations')
    parser.add_argument('--registry')
    args = parser.parse_args(argv)
    operation = None
    try:
        with MaintenanceLock() as lock:
            if args.action == 'check':
                check_acl(args.acl, args.credentials, args.socket, lock)
            else:
                raw = sys.stdin.read(4097)
                fields = raw.splitlines()
                field_count = {'absent': 2, 'set': 3, 'delete': 1, 'unset-owned': 3, 'purge': 4}
                if len(raw) > 4096 or len(fields) != field_count[args.action]:
                    raise AdminUnavailable('Invalid tenant ACL input')
                parent = Path(args.operations)
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                operation = parent / ('valkey-acl-' + uuid.uuid4().hex)
                if args.action == 'purge':
                    if not args.registry:
                        raise AdminUnavailable('Registered site data required for cache cleanup')
                    purge_tenant(args, fields, operation, lock)
                else:
                    apply_tenant_action(args, fields, operation, lock)
        return 0
    except MaintenanceBusy:
        print('BUSY: maintenance ownership unavailable', file=sys.stderr)
        return 75
    except (AdminUnavailable, OSError, ValueError, sqlite3.Error) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        if operation is not None:
            for artifact in (operation, operation.with_name(operation.name + '-revoke')):
                if artifact.is_dir():
                    print('Recovery artifacts: ' + str(artifact), file=sys.stderr)
        return 1


def apply_tenant_action(args: Namespace, fields: Sequence[str], operation: Path, lock: MaintenanceLock) -> None:
    """Check tenant ownership before creating or removing access.
    Why: A retry cannot remove an account that has since changed owners.
    Args: args selects the action and paths, fields contains the required tenant values, operation stores evidence and lock owns maintenance.
    How: Check absence for creation or exact disk and live ownership for compensation before applying the requested update.
    Returns: None. Conflicts raise AdminUnavailable before publication.
    """
    options = {}
    if args.action in ('absent', 'set', 'unset-owned'):
        credentials = check_acl(args.acl, args.credentials, args.socket, lock)
        acl = Path(args.acl).read_text()
        if args.action == 'unset-owned':
            user, password, prefix = fields
            rule = tenant_acl_line(user, password, prefix)
            live = get_user(credentials, args.socket, user)
            if (_admin_matches(acl, user) != [rule] or not live or live.get('keys') != f'~{prefix}*'
                    or live.get('passwords') != [hashlib.sha256(password.encode()).hexdigest()]):
                raise AdminUnavailable(f'Cache ACL ownership changed for {user}; controlled recovery required')
        else:
            _require_absent_tenant(acl, credentials, args.socket, fields[0], fields[-1])
            if args.action == 'absent':
                return
            options = {'password': fields[1], 'prefix': fields[2]}
    update_tenant_acl(args.acl, args.credentials, args.socket, fields[0], operation, lock, **options)


if __name__ == '__main__':
    raise SystemExit(main())
