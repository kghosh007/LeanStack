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


ADMIN_CREDENTIAL = 'etc/leanstack/valkey-admin.json'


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
    return {'schema_version': 1, 'username': 'leanstack-admin', 'password': secrets.token_urlsafe(32)}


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
    matches = []
    for line in original.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) >= 2 and fields[0] == 'user' and fields[1].strip('\'"') == credentials['username']:
            matches.append(line)
    if matches:
        if existing and matches == [rule]:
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
