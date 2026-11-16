"""Private administration credentials and checked local Valkey commands."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
from contextlib import contextmanager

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


def validate_admin(value):
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int
            or value['schema_version'] != 1 or not isinstance(value.get('username'), str)
            or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}', value['username'])
            or value['username'] == 'default' or not isinstance(value.get('password'), str)
            or not value['password'] or '\0' in value['password']):
        raise AdminUnavailable('Invalid Valkey administration credential format')
    return {name: value[name] for name in ('schema_version', 'username', 'password')}


def new_admin():
    return {'schema_version': 1, 'username': ADMIN_USERNAME, 'password': secrets.token_urlsafe(32)}


def load_admin(path):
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


def admin_acl_line(credentials):
    credentials = validate_admin(credentials)
    digest = hashlib.sha256(credentials['password'].encode('utf-8')).hexdigest()
    return (f"user {credentials['username']} reset on #{digest} resetkeys resetchannels -@all "
            '+ping +acl|load +acl|getuser')


def tuning_admin_acl_line(credentials):
    return admin_acl_line(credentials) + ' +config|get +config|set'


def command(credentials, socket, *arguments):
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


def get_user(credentials, socket, username):
    value = command(credentials, socket, 'ACL', 'GETUSER', username)
    if value is None:
        return None
    if isinstance(value, list) and len(value) % 2 == 0:
        value = dict(zip(value[::2], value[1::2]))
    if not isinstance(value, dict) or not isinstance(value.get('flags'), list):
        raise AdminUnavailable('Valkey returned an invalid user verification response')
    return value


def _admin_matches(content, username):
    matches = []
    for line in content.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) >= 2 and fields[0] == 'user' and fields[1].strip('\'"') == username:
            matches.append(line)
    return matches


def _known_admin_rule(content, credentials):
    matches = _admin_matches(content, credentials['username'])
    if len(matches) != 1 or matches[0] not in (admin_acl_line(credentials), tuning_admin_acl_line(credentials)):
        raise AdminUnavailable('Administration ACL requires controlled initialization or recovery')
    return matches[0]


def prepare_admin(acl_path, credential_path, operation, lock):
    """Prepare files only; the caller owns the stopped-service/startup boundary."""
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
    transaction.record.update(role='valkey-administration-bootstrap', runtime_scope='bootstrap-pending', services=[])
    try:
        if not existing:
            transaction.stage(credential_path, json.dumps(credentials, indent=2) + '\n', mode=0o600)
        transaction.stage(acl_path, content)
        def validate(candidates):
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


def verify_admin(credential_path, socket):
    credentials = load_admin(credential_path)
    user = get_user(credentials, socket, credentials['username'])
    digest = hashlib.sha256(credentials['password'].encode('utf-8')).hexdigest()
    if (command(credentials, socket, 'PING') != 'PONG' or not user
            or 'on' not in user['flags'] or digest not in user.get('passwords', [])):
        raise AdminUnavailable('Valkey administration identity could not be verified')
    return True


def _systemctl(*arguments):
    try:
        return subprocess.run(['systemctl', *arguments], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise AdminUnavailable('Cache service operation failed') from None


def _cache_processes():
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


def cache_inventory():
    units = {}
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
    state = next(iter(units.values()), {'service': None, 'active': False, 'pid': 0})
    processes = _cache_processes()
    if state['active'] and state['pid'] not in processes:
        raise AdminUnavailable('Cache process identity changed during inventory')
    if processes - ({state['pid']} if state['active'] else set()):
        raise AdminUnavailable('An unmanaged cache process or background operation is running')
    return state


def cache_preflight(acl_path, credential_path, config_path, desired, socket, lock):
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


@contextmanager
def package_start_policy(policy_path, operation, lock):
    from recovery import ConfigTransaction, require_lock
    require_lock(lock)
    if os.path.lexists(policy_path):
        raise AdminUnavailable('Existing operator package-start policy is preserved; install cache packages under that policy before retrying')
    policy = ('#!/bin/sh\ncase "$1" in\n'
              'valkey|valkey.service|valkey-server|valkey-server.service|redis-server|redis-server.service) exit 101 ;;\n'
              'esac\nexit 0\n')
    transaction = ConfigTransaction(operation, lock)
    transaction.record.update(role='temporary-cache-package-start-policy', runtime_scope='package-policy')
    transaction.stage(policy_path, policy, mode=0o755)
    transaction.validate(lambda candidates: True)
    try:
        transaction.publish()
        yield
    finally:
        try:
            restored = transaction.rollback(lambda paths: True, lambda paths: True)
        except Exception:
            restored = False
        if not restored:
            raise AdminUnavailable('Temporary package-start policy recovery required; retain operation artifacts')


def activate_cache(before, credential_path, socket, lock):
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


def reload_acl(acl_path, credential_path, socket, content, expected_users, operation, lock, *, on_prepared=None):
    """Publish an ACL and verify affected users, or recover disk and live state."""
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

    def matches(actual, expected):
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
                    valid = all(token in user.get('commands', '').split() for token in value)
                else:
                    valid = user.get(key) == value
                if not valid:
                    return False
        return True

    def live_matches(expected):
        return matches({name: get_user(credentials, socket, name) for name in expected}, expected)

    if content == original and matches(before, expected_users):
        return {'status': 'unchanged'}
    transaction = ConfigTransaction(operation, lock)
    transaction.record.update(role='valkey-acl-reload', runtime_scope='acl-only', live_users_before=before)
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


def tenant_acl_line(user, password, prefix):
    if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}', user) or user in ('default', ADMIN_USERNAME)
            or not re.fullmatch(r'[A-Za-z0-9]+', password) or not re.fullmatch(r'[A-Za-z0-9_.:-]{3,64}', prefix)):
        raise AdminUnavailable('Invalid tenant ACL parameters')
    return f'user {user} on >{password} resetkeys ~{prefix}* {TENANT_ACL_COMMANDS}'


def default_off_acl(content):
    if re.search(r'^user\s+default\s+', content, re.MULTILINE):
        return re.sub(r'^user\s+default\s+.*$', 'user default off', content, flags=re.MULTILINE)
    return 'user default off\n' + content


def tenant_acl_update(original, user, *, password=None, prefix=None):
    if user in ('default', ADMIN_USERNAME):
        raise AdminUnavailable('Reserved tenant ACL username')
    removed = set(_admin_matches(original, user))
    content = ''.join(line for line in original.splitlines(keepends=True) if line.rstrip('\r\n') not in removed)
    expected = {user: None}
    if password is not None:
        rule = tenant_acl_line(user, password, prefix)
        content = default_off_acl(content)
        content += ('\n' if content and not content.endswith('\n') else '') + rule + '\n'
        expected[user] = {'enabled': True, 'passwords': [hashlib.sha256(password.encode()).hexdigest()], 'keys': f'~{prefix}*'}
        expected['default'] = {'enabled': False}
    return content, expected


def update_tenant_acl(acl_path, credential_path, socket, user, operation, lock, *, password=None, prefix=None):
    from recovery import require_lock
    require_lock(lock)
    content, expected = tenant_acl_update(Path(acl_path).read_bytes().decode('utf-8'), user, password=password, prefix=prefix)
    return reload_acl(acl_path, credential_path, socket, content, expected, operation, lock)


def check_acl(acl_path, credential_path, socket, lock):
    from recovery import require_lock
    require_lock(lock)
    credentials = load_admin(credential_path)
    rule = _known_admin_rule(Path(acl_path).read_text(), credentials)
    verify_admin(credential_path, socket)
    if not _admin_profile_matches(get_user(credentials, socket, credentials['username']), credentials, rule):
        raise AdminUnavailable('Administration capability state requires controlled reconciliation')
    return credentials


def get_maxmemory(credentials, socket):
    values = command(credentials, socket, 'CONFIG', 'GET', 'maxmemory')
    if isinstance(values, list) and len(values) % 2 == 0:
        values = dict(zip(values[::2], values[1::2]))
    value = values.get('maxmemory') if isinstance(values, dict) else None
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+', value):
        raise AdminUnavailable('Valkey maxmemory readback is invalid')
    return int(value)


def _admin_profile_matches(user, credentials, rule):
    expected = set(rule.split(' resetchannels ', 1)[1].split())
    return (user is not None and 'on' in user['flags'] and 'nopass' not in user['flags']
            and user.get('passwords') == [hashlib.sha256(credentials['password'].encode()).hexdigest()]
            and isinstance(user.get('commands'), str) and set(user['commands'].split()) == expected and user.get('keys') == ''
            and user.get('channels') == '' and not user.get('selectors', []))


def ensure_tuning_admin(acl_path, credential_path, socket, operation, lock, *, on_prepared=None):
    """Upgrade only the known management profile; preserve identity and cache data."""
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
    transaction.record.update(role='valkey-tuning-capability', runtime_scope='acl-only', live_admin_before=before)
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


def validate_maxmemory_candidate(candidate, operation, lock, *, startup_seconds=5):
    """Parse a standalone candidate with private I/O; never start its live paths."""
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

    def limits():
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


def maxmemory_candidate(content, megabytes):
    """Change only the managed memory directive, preserving equivalent values."""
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


def apply_maxmemory(config_path, acl_path, credential_path, socket, megabytes, operation, lock, *,
                    allow_eviction=False, on_prepared=None):
    """Publish and verify memory settings; settings recovery cannot restore evicted data."""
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

    def lowers(new, old):
        return new != 0 and (old == 0 or new < old)

    if lowers(target, before) and not allow_eviction:
        raise AdminUnavailable('Valkey memory reduction requires explicit cache eviction opt-in')
    if candidate == content and before == target:
        if signature(config_path) != config_before:
            raise AdminUnavailable('Valkey configuration changed during verification')
        return {'status': 'ready'}

    transaction = ConfigTransaction(operation, lock)
    transaction.record.update(role='valkey-maxmemory', runtime_scope='maxmemory-only',
                              validation_scope='isolated-maxmemory-remapped-io',
                              runtime_before=before, runtime_target=target,
                              allow_cache_eviction=allow_eviction, runtime_attempts=[])

    def channel():
        require_lock(lock)
        if signature(credential_path) != identity_before or signature(acl_path) != acl_before:
            raise AdminUnavailable('Valkey administration files changed; automatic tuning refused')
        if check_acl(acl_path, credential_path, socket, lock) != credentials:
            raise AdminUnavailable('Valkey administration identity changed')

    def set_memory(value, expected, purpose):
        channel()
        if get_maxmemory(credentials, socket) != expected:
            raise AdminUnavailable('Valkey runtime memory changed; automatic tuning refused')
        if lowers(value, expected) and not allow_eviction:
            raise AdminUnavailable('Valkey runtime recovery requires explicit cache eviction opt-in')
        attempt = {'value':value, 'purpose':purpose, 'acknowledged':False}
        transaction.record['runtime_attempts'].append(attempt)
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
            def verify_runtime(paths):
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


def main(argv=None):
    import argparse
    import sys
    import uuid
    from maintenance import MaintenanceLock, MaintenanceBusy
    parser = argparse.ArgumentParser(description='Checked tenant ACL updates; tenant values arrive on stdin')
    parser.add_argument('action', choices=('check', 'set', 'delete'))
    parser.add_argument('--acl', default='/etc/valkey/users.acl')
    parser.add_argument('--credentials', default='/' + ADMIN_CREDENTIAL)
    parser.add_argument('--socket', default='/run/valkey/valkey.sock')
    parser.add_argument('--operations', default='/var/backups/lsctl/operations')
    args = parser.parse_args(argv)
    operation = None
    try:
        with MaintenanceLock() as lock:
            if args.action == 'check':
                check_acl(args.acl, args.credentials, args.socket, lock)
            else:
                raw = sys.stdin.read(4097)
                fields = raw.splitlines()
                if len(raw) > 4096 or len(fields) != (3 if args.action == 'set' else 1):
                    raise AdminUnavailable('Invalid tenant ACL input')
                parent = Path(args.operations)
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                operation = parent / ('valkey-acl-' + uuid.uuid4().hex)
                options = {'password': fields[1], 'prefix': fields[2]} if args.action == 'set' else {}
                update_tenant_acl(args.acl, args.credentials, args.socket, fields[0], operation, lock, **options)
        return 0
    except MaintenanceBusy:
        print('BUSY: maintenance ownership unavailable', file=sys.stderr)
        return 75
    except (AdminUnavailable, OSError, ValueError) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        if operation is not None and operation.is_dir():
            print('Recovery artifacts: ' + str(operation), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
