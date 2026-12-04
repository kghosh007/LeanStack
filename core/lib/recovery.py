"""Bounded configuration publication. This never restores packages or databases."""
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
from contextlib import closing
import re
import signal
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from typing import TYPE_CHECKING

from backup import artifact_record, sync_directory, verify_backup
from db import backup as sqlite_backup
if TYPE_CHECKING:
    from maintenance import MaintenanceLock


def require_lock(lock):
    lock.child_options()
    fcntl.flock(lock.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def signature(path):
    path = Path(path)
    if not os.path.lexists(path):
        return None
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError('Managed configuration target must be a regular file')
    attributes = {name: os.getxattr(path, name).hex() for name in sorted(os.listxattr(path))}
    return {'sha256': artifact_record(path.parent, path, 'configuration')['sha256'],
            'xattrs_sha256': hashlib.sha256(json.dumps(attributes, sort_keys=True).encode()).hexdigest(),
            'mode': stat.S_IMODE(metadata.st_mode), 'uid': metadata.st_uid, 'gid': metadata.st_gid,
            'mtime_ns': metadata.st_mtime_ns, 'ctime_ns': metadata.st_ctime_ns,
            'device': metadata.st_dev, 'inode': metadata.st_ino}


def link_signature(path):
    """Capture a link without following its target; non-links remain unclaimed."""
    if not os.path.lexists(path):
        return None
    metadata = os.lstat(path)
    if not stat.S_ISLNK(metadata.st_mode):
        return {'kind':'other'}
    target = os.readlink(path)
    after = os.lstat(path)
    names = ('st_dev', 'st_ino', 'st_uid', 'st_gid', 'st_mtime_ns', 'st_ctime_ns')
    if any(getattr(metadata, name) != getattr(after, name) for name in names):
        raise RuntimeError('Link changed while capturing its identity')
    return {'kind':'symlink', 'target':target, 'device':metadata.st_dev, 'inode':metadata.st_ino,
            'uid':metadata.st_uid, 'gid':metadata.st_gid, 'mtime_ns':metadata.st_mtime_ns, 'ctime_ns':metadata.st_ctime_ns}


def content_metadata(value):
    return {name: value[name] for name in ('sha256', 'xattrs_sha256', 'mode', 'uid', 'gid')}


def replace_file(source, target, owner):
    target = Path(target)
    descriptor, temporary = tempfile.mkstemp(prefix='.ls-config-', dir=target.parent)
    os.close(descriptor)
    try:
        os.chown(temporary, *owner)
        shutil.copy2(source, temporary)
        for name in set(os.listxattr(temporary)) - set(os.listxattr(source)):
            os.removexattr(temporary, name)
        with open(temporary, 'rb') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        sync_directory(target.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_operation(directory: Path | str, name: str, record: dict[str, object], lock: "MaintenanceLock") -> None:
    """Atomically persist a JSON record under a private directory while the caller owns the lease."""
    require_lock(lock)
    directory = Path(directory)
    metadata = directory.stat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError('Operation directory must be private and owned by the recovery user')
    if Path(name).name != name:
        raise ValueError('Invalid operation record name')
    descriptor, temporary = tempfile.mkstemp(prefix='.operation-', dir=directory)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(record, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / name)
        sync_directory(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class RecoveryRequired(RuntimeError):
    pass


def capture_code_state(source_dir, paths):
    """Hash the complete registered control payload supplied by the caller."""
    source_dir = str(Path(source_dir).resolve())
    revision = subprocess.run(['git', '-C', source_dir, 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, timeout=10)
    status = subprocess.run(['git', '-C', source_dir, 'status', '--porcelain', '--untracked-files=no'],
                            capture_output=True, text=True, timeout=10)
    if revision.returncode or status.returncode or not re.fullmatch(r'[0-9a-f]{40,64}', revision.stdout.strip()):
        raise RecoveryRequired('Source identity cannot be verified')
    files = {}
    for item in paths:
        path = Path(item).absolute()
        if not os.path.lexists(path):
            files[str(path)] = None
        else:
            metadata = path.stat()
            if not stat.S_ISREG(metadata.st_mode):
                raise RecoveryRequired('Registered control payload must contain regular files')
            files[str(path)] = {'sha256': artifact_record(path.parent, path, 'code')['sha256'],
                                'mode': stat.S_IMODE(metadata.st_mode),
                                'link': os.readlink(path) if path.is_symlink() else None}
    if not files or not any(files.values()):
        raise RecoveryRequired('Registered control payload inventory is empty')
    return {'source_dir': source_dir, 'revision': revision.stdout.strip(),
            'tracked_source_clean': not status.stdout.strip(), 'files': files}


def prepare_recovery_context(source_dir, paths):
    return {'schema_version': 1, 'code_before': capture_code_state(source_dir, paths),
            'package_changes_started': False, 'database_format_changed': False}


def classify_recovery(context):
    if not isinstance(context, dict) or type(context.get('schema_version')) is not int or context['schema_version'] != 1 or not all(key in context for key in
            ('code_before', 'package_changes_started', 'database_format_changed')):
        return 'recovery_required'
    if (context['package_changes_started'] is not False or context['database_format_changed'] is not False
            or context.get('untracked_mutations_started', False) is not False):
        return 'external_recovery_required'
    before = context['code_before']
    if not isinstance(before, dict) or not isinstance(before.get('files'), dict):
        return 'code_recovery_required'
    try:
        current = capture_code_state(before['source_dir'], before['files'])
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        return 'code_recovery_required'
    if not before.get('tracked_source_clean') or current != before:
        return 'code_recovery_required'
    return 'bounded_control_recovery'


class UpgradeOperation:
    """Persist the backup identity and conservative recovery boundary before work."""
    @classmethod
    def create(cls, directory, lock, backup, source, paths):
        require_lock(lock)
        verify_backup(backup)
        operation = cls()
        operation.directory = Path(directory).resolve()
        operation.directory.mkdir(mode=0o700, exist_ok=False)
        operation.lock = lock
        try:
            context = prepare_recovery_context(source, paths)
        except (RecoveryRequired, OSError, ValueError, subprocess.SubprocessError):
            context = {'schema_version': 1, 'code_before': None,
                       'package_changes_started': False, 'database_format_changed': False}
        operation.record = {'schema_version': 1, 'kind': 'upgrade', 'phase': 'prepared',
                            'backup': str(Path(backup).resolve()), 'context': context}
        operation.mark('prepared')
        sync_directory(operation.directory.parent)
        return operation

    @classmethod
    def load(cls, directory, lock):
        require_lock(lock)
        operation = cls()
        operation.directory = Path(directory).resolve()
        operation.lock = lock
        for path in (operation.directory, operation.directory / 'upgrade.json'):
            metadata = path.lstat()
            expected = stat.S_ISDIR if path == operation.directory else stat.S_ISREG
            if not expected(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
                raise ValueError('Upgrade record must be private and owned by the recovery user')
        operation.record = json.loads((operation.directory / 'upgrade.json').read_text())
        if operation.record.get('schema_version') != 1 or operation.record.get('kind') != 'upgrade':
            raise ValueError('Unsupported upgrade record')
        if not isinstance(operation.record.get('context'), dict) or not Path(operation.record['backup']).is_absolute():
            raise ValueError('Invalid upgrade recovery context')
        verify_backup(operation.record['backup'])
        return operation

    def mark(self, phase, **flags):
        for name, value in flags.items():
            if name not in ('package_changes_started', 'database_format_changed', 'untracked_mutations_started') or value is not True:
                raise ValueError('Recovery flags can only advance to true')
        record = dict(self.record, phase=phase, context=dict(self.record['context'], **flags))
        write_operation(self.directory, 'upgrade.json', record, self.lock)
        self.record = record

    def add_configuration(self, directory):
        directory = Path(directory).resolve()
        if directory.parent != self.directory:
            raise ValueError('Configuration transaction must belong to its upgrade operation')
        record = dict(self.record, configurations=[*self.record.get('configurations', []), str(directory)])
        write_operation(self.directory, 'upgrade.json', record, self.lock)
        self.record = record


def validate_angie_candidates(directory, candidates, operation, timeout=30, *, includes=()):
    """Check native config and, when requested, confirm exact files reached by Angie."""
    binary = shutil.which('angie')
    if not binary:
        raise RuntimeError('Angie candidate validation requires angie')
    command = [binary, '-T' if includes else '-t', '-c', str(Path(directory).resolve() / 'angie.conf')]
    if includes:
        expected = {Path(path).resolve() for path in includes}
        return validate_native_candidates(directory, candidates, operation, command, timeout,
                                          confirm_stdout=lambda stream: _angie_includes(stream, expected))
    return validate_native_candidates(directory, candidates, operation,
                                      command, timeout)


def _angie_includes(stream, expected):
    prefix = b'# configuration file '
    while expected:
        line = stream.readline(8192)
        if not line:
            return False
        if line.startswith(prefix) and line.endswith(b':\n'):
            try:
                expected.discard(Path(os.fsdecode(line[len(prefix):-2])).resolve())
            except (OSError, RuntimeError, ValueError):
                pass
        else:
            while line and not line.endswith(b'\n'):
                line = stream.readline(8192)
    return True


def validate_mariadb_candidates(directory, candidates, operation):
    binary = shutil.which('mariadbd') or shutil.which('mysqld')
    if not binary:
        raise RuntimeError('MariaDB candidate validation requires mariadbd')
    root = Path(directory).resolve()
    defaults = [] if root == Path('/etc/mysql').resolve() else ['--defaults-file=' + str(root / 'my.cnf')]
    result = validate_native_candidates(directory, candidates, operation,
        [binary, *defaults, '--verbose', '--help'])
    if re.search(r'\[ERROR\]|unknown (?:variable|option)', result.stderr, re.I):
        raise RuntimeError('MariaDB reported a configuration error')
    return result


def validate_php_candidates(directory, version, candidates, operation):
    root = Path(directory).resolve()
    binary = shutil.which('php' + version)
    if not binary:
        raise RuntimeError('PHP candidate validation requires the selected CLI runtime')
    parse = ('foreach (array_slice($argv, 1) as $path) { '
             'if (parse_ini_file($path, false, INI_SCANNER_RAW) === false) { exit(1); } } '
             'echo "leanstack-php-ready\\n";')
    commands = [[binary, '-n', '-r', parse, *candidates]]
    for kind in ('cli', 'fpm'):
        config = root / version / kind
        if not config.is_dir():
            continue
        environment = ['/usr/bin/env', 'PHP_INI_SCAN_DIR=' + str(config / 'conf.d')]
        if kind == 'cli':
            commands.append([*environment, binary, '-c', str(config / 'php.ini'), '-r', 'echo "leanstack-php-ready\\n";'])
        else:
            fpm = shutil.which('php-fpm' + version)
            if not fpm:
                raise RuntimeError('PHP candidate validation requires the selected FPM runtime')
            commands.append([*environment, fpm, '-t', '-y', str(config / 'php-fpm.conf'), '-c', str(config / 'php.ini')])
    for command in commands:
        result = validate_native_candidates(directory, candidates, operation, command)
        if result.returncode:
            return result
        if re.search(r'\b(?:warning|fatal|parse error|syntax error|deprecated)\b|\bERROR\b', result.stderr, re.I):
            raise RuntimeError('PHP reported startup or configuration diagnostics')
        if '-r' in command and result.stdout != 'leanstack-php-ready\n':
            raise RuntimeError('PHP configuration readiness response is invalid')
    return result


def validate_native_candidates(directory, candidates, operation, command, timeout=30, *, confirm_stdout=None):
    """Test an unchanged include namespace in a private, read-only mount view."""
    directory = Path(directory).resolve()
    if Path(operation).resolve().is_relative_to(directory):
        raise ValueError('Candidate operation must be outside the active configuration tree')
    tools = [shutil.which(name) for name in ('unshare', 'mount')]
    if not all(tools):
        raise RuntimeError('Native candidate validation requires unshare and mount')
    with tempfile.TemporaryDirectory(prefix='angie-view-', dir=operation) as temporary:
        view = Path(temporary) / 'configuration'
        shutil.copytree(directory, view, symlinks=True)
        for target, candidate in candidates.items():
            relative = Path(target).resolve().relative_to(directory)
            destination = view / relative
            if not destination.parent.resolve().is_relative_to(view.resolve()):
                raise ValueError('Candidate parent escapes the private configuration view')
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.unlink(missing_ok=True)
            shutil.copy2(candidate, destination)
        # Absolute/relative includes and internal symlinks resolve exactly as on the host.
        script = ('"$3" --bind -- "$1" "$2" && '
                  '"$3" -o remount,bind,ro -- "$2" && shift 3 && exec "$@"')
        command = [tools[0], '--mount', '--propagation', 'private', '/bin/sh', '-c', script,
                   'leanstack-config-check', str(view), str(directory), tools[1], *command]
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=errors, start_new_session=True) as process:
                try:
                    process.wait(timeout=timeout)
                except BaseException:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    raise
                streams = []
                if not process.returncode and confirm_stdout is not None:
                    output.seek(0)
                    if confirm_stdout(output) is not True:
                        return subprocess.CompletedProcess(command, 1, '', 'Required configuration include unconfirmed')
                for stream in (output, errors):
                    stream.seek(0, os.SEEK_END)
                    stream.seek(max(0, stream.tell() - 8192))
                    streams.append(stream.read().decode('utf-8', errors='replace'))
                return subprocess.CompletedProcess(command, process.returncode, *streams)


def sqlite_details(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=0)) as connection:
        if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or connection.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('Control database integrity verification failed')
        schema = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
        columns = {row[1] for row in connection.execute('PRAGMA table_info(sites)')}
        if not {'domain', 'db_name'}.issubset(columns):
            raise RuntimeError('Snapshot lacks the registered control database schema')
        return hashlib.sha256(json.dumps(schema).encode()).hexdigest()


def restore_control_database(backup_directory, artifact, destination, operation_directory,
                             context, lock, timeout_seconds=5.0):
    """Restore only a compatible control DB; never import tenant/server SQL.

    All registered writers must obey maintenance ownership. Read-only status calls
    can finish on the prior DELETE-mode inode after replacement. Out-of-band root
    database writers are unsupported and must be quiesced by the operator.
    """
    require_lock(lock)
    classification = classify_recovery(context)
    if classification != 'bounded_control_recovery':
        raise RecoveryRequired('Automatic control restore refused: ' + classification)
    backup_directory, destination = Path(backup_directory).resolve(), Path(destination).resolve(strict=True)
    manifest = verify_backup(backup_directory)
    if manifest['source_revision'] != context['code_before']['revision']:
        raise RecoveryRequired('Backup and recorded code revision do not match')
    if not any(row['path'] == artifact and row['type'] == 'control_sqlite' for row in manifest['artifacts']):
        raise ValueError('Selected artifact is not a verified control database')
    if manifest.get('control_databases', {}).get(artifact) != str(destination):
        raise RecoveryRequired('Backup control artifact target mapping does not match destination')
    if destination.is_relative_to(backup_directory) or destination.stat().st_nlink != 1:
        raise RecoveryRequired('Control destination cannot be a backup artifact or hard link')
    directory = Path(operation_directory).resolve()
    if destination.is_relative_to(directory) or directory.is_relative_to(backup_directory):
        raise ValueError('Restore operation directory overlaps protected data')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = directory.stat()
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise ValueError('Restore operation directory must be private and owned by the recovery user')
    if any(os.path.lexists(directory / name) for name in ('control-restore.json', 'control-before.db')):
        raise FileExistsError('Control restore operation already exists; retain it and use a new operation directory')
    record = {'schema_version': 1, 'kind': 'control_database_restore', 'phase': 'prepared',
              'destination': str(destination), 'backup_id': manifest['backup_id'], 'artifact': artifact,
              'journal_before': None, 'database_replaced': False}
    write_operation(directory, 'control-restore.json', record, lock)
    detached = False
    replacement_started = False
    try:
        expected_schema = sqlite_details(backup_directory / artifact)
        sqlite_backup(str(destination), str(directory / 'control-before.db'), timeout_seconds)
        candidate_directory = Path(tempfile.mkdtemp(prefix='.ls-control-restore-', dir=destination.parent))
        candidate = candidate_directory / 'control.db'
        record['candidate'] = str(candidate)
        write_operation(directory, 'control-restore.json', record, lock)
        sqlite_backup(str(backup_directory / artifact), str(candidate), timeout_seconds)
        if sqlite_details(candidate) != expected_schema:
            raise RuntimeError('Control candidate schema mismatch')
        original = destination.stat()
        generated_time = candidate.stat()
        shutil.copystat(destination, candidate)
        os.utime(candidate, ns=(generated_time.st_atime_ns, generated_time.st_mtime_ns))
        record['phase'] = 'quiescing_control_database'
        write_operation(directory, 'control-restore.json', record, lock)
        with closing(sqlite3.connect(destination, timeout=timeout_seconds, isolation_level=None)) as connection:
            mode = connection.execute('PRAGMA journal_mode').fetchone()[0]
            if mode not in ('delete', 'wal'):
                raise RecoveryRequired('Unsupported live control journal policy')
            record['journal_before'] = mode
            write_operation(directory, 'control-restore.json', record, lock)
            if mode == 'wal':
                if connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] != 0:
                    raise RecoveryRequired('Live SQLite WAL is busy; no replacement performed')
                if connection.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                    raise RecoveryRequired('Could not detach live SQLite WAL')
                detached = True
            connection.execute('BEGIN EXCLUSIVE')
            connection.rollback()
        # Native SQLite closed/checkpointed its own sidecars; never unlink them.
        if any(Path(str(destination) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
            raise RecoveryRequired('Live SQLite sidecars remain; no replacement performed')
        record['phase'] = 'replacing_control_database'
        write_operation(directory, 'control-restore.json', record, lock)
        replacement_started = True
        replace_file(candidate, destination, [original.st_uid, original.st_gid])
        record['database_replaced'] = True
        if sqlite_details(destination) != expected_schema:
            raise RecoveryRequired('Restored control schema verification failed')
        with closing(sqlite3.connect(destination, timeout=timeout_seconds)) as connection:
            if connection.execute('PRAGMA journal_mode=' + mode).fetchone()[0] != mode:
                raise RecoveryRequired('Restored control journal policy verification failed')
        with open(destination, 'rb') as stream:
            os.fsync(stream.fileno())
        sync_directory(destination.parent)
        record['phase'] = 'control_database_restored'
        write_operation(directory, 'control-restore.json', record, lock)
        return record
    except Exception as error:
        if replacement_started:
            try:
                current = destination.stat()
                record['database_replaced'] = (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)
            except OSError:
                record['database_replaced'] = True
        if detached and not record['database_replaced']:
            try:
                with closing(sqlite3.connect(destination, timeout=timeout_seconds)) as connection:
                    if connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                        raise RecoveryRequired('Original journal policy could not be restored')
            except Exception:
                record['phase'] = 'recovery_required'
        record['phase'] = 'recovery_required' if record['database_replaced'] or record['phase'] == 'recovery_required' else 'failed_before_replacement'
        record['error_type'] = type(error).__name__
        try:
            write_operation(directory, 'control-restore.json', record, lock)
        except OSError as record_error:
            raise RecoveryRequired('Control recovery operation record could not be synced') from record_error
        if record['phase'] == 'recovery_required':
            raise RecoveryRequired('Control database recovery requires operator review') from error
        raise


def _valid_link_target(path, target):
    if not isinstance(target, str) or not target or '\0' in target:
        return False
    if Path(target).name == target and target not in ('.', '..'):
        return True
    if target != '../' + path.name:
        return False
    wanted = ((path.parent.name == 'timers.target.wants' and path.suffix == '.timer')
              or (path.parent.name == 'multi-user.target.wants' and path.suffix == '.service'))
    return bool(wanted and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.(service|timer)', path.name))


class ConfigTransaction:
    """Stage files and no-clobber links privately, then publish only validated candidates.

    Caller supplies native validation/service checks and retains actual maintenance
    ownership. Original and candidate artifacts survive recovery for diagnosis.
    """
    def __init__(self, directory, lock):
        require_lock(lock)
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, exist_ok=False)
        self.lock = lock
        self.record = {'schema_version': 1, 'kind': 'configuration', 'phase': 'staging',
                       'files': [], 'links': [], 'new_directories': []}
        self._write_record()
        sync_directory(self.directory.parent)

    @classmethod
    def load(cls, directory, lock):
        require_lock(lock)
        transaction = cls.__new__(cls)
        transaction.directory = Path(directory).resolve()
        transaction.lock = lock
        metadata = transaction.directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise ValueError('Operation directory must be private and owned by the recovery user')
        record_path = transaction.directory / 'operation.json'
        metadata = record_path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise ValueError('Operation record must be a private regular file owned by the recovery user')
        transaction.record = json.loads(record_path.read_text())
        if (type(transaction.record.get('schema_version')) is not int
                or transaction.record['schema_version'] not in (1, 2, 3)
                or (transaction.record['schema_version'] == 3 and transaction.record.get('role') != 'systemd-files')
                or transaction.record.get('kind') != 'configuration'):
            raise ValueError('Unsupported configuration operation record')
        for index, entry in enumerate(transaction.record['files']):
            path = Path(entry['path'])
            if entry['index'] != index or not path.is_absolute() or path.resolve() != path or path.is_relative_to(transaction.directory):
                raise ValueError('Invalid managed configuration path or artifact index')
        if not transaction.record.get('links') and (transaction.record.get('aliases') or transaction.record.get('known_links')):
            # Earlier payload callers kept an equivalent journal outside the shared API.
            transaction.record['links'] = [dict(entry, before=None) for entry in transaction.record.get('aliases', [])]
            transaction.record['schema_version'] = 2
            transaction.record['links'] += [dict(path=path, target=Path(before['target']).name,
                before=before, create_attempted=False, created=None)
                for path,before in transaction.record.get('known_links', {}).items()]
        if transaction.record['schema_version'] in (2, 3) and 'links' not in transaction.record:
            raise ValueError('Linked operation is missing its inventory')
        transaction.record.setdefault('links', [])
        transaction._validate_links()
        return transaction

    def _validate_links(self):
        links = self.record.get('links', [])
        if (not isinstance(links, list) or (links and self.record['schema_version'] not in (2, 3))
                or (self.record['schema_version'] == 3 and self.record.get('role') != 'systemd-files')):
            raise ValueError('Invalid recorded link inventory')
        paths = set(entry['path'] for entry in self.record['files'])
        for entry in links:
            try:
                path, target = Path(entry['path']), entry['target']
                if (not path.is_absolute() or path.parent.resolve() / path.name != path
                        or path.is_relative_to(self.directory) or str(path) in paths
                        or not _valid_link_target(path, target)
                        or type(entry['create_attempted']) is not bool):
                    raise ValueError('Invalid managed link path or target')
                paths.add(str(path))
                for name in ('before', 'created'):
                    value = entry[name]
                    if value is None:
                        continue
                    numbers = ('device', 'inode', 'uid', 'gid', 'mtime_ns', 'ctime_ns')
                    if (not isinstance(value, dict) or value.get('kind') != 'symlink'
                            or not isinstance(value.get('target'), str) or '\0' in value['target']
                            or any(type(value.get(key)) is not int for key in numbers)
                            or (name == 'created' and value['target'] != target)
                            or os.path.normpath(path.parent / value['target']) != os.path.normpath(path.parent / target)):
                        raise ValueError('Invalid recorded link identity')
                if entry['before'] is not None and entry['create_attempted']:
                    raise ValueError('Existing links cannot be claimed created')
                if entry['created'] is not None and (not entry['create_attempted'] or entry['created']['uid'] != os.geteuid()):
                    raise ValueError('Invalid recorded link ownership')
            except (KeyError, TypeError):
                raise ValueError('Invalid recorded link entry') from None

    def publication_attempted(self):
        return (any(entry['publish_attempted'] for entry in self.record['files'])
                or any(entry['create_attempted'] for entry in self.record.get('links', [])))

    def stage_link(self, path, target, *, before):
        require_lock(self.lock)
        if self.record['phase'] not in ('staging', 'validated', 'validation_failed'):
            raise RuntimeError('Cannot stage links after publication starts')
        logical = Path(path).absolute()
        path = logical.parent.resolve() / logical.name
        if (not _valid_link_target(path, target)
                or (isinstance(target, str) and target.startswith('../') and path != logical)
                or path.is_relative_to(self.directory)
                or any(entry['path'] == str(path) for entry in [*self.record['files'], *self.record.get('links', [])])):
            raise ValueError('Invalid or duplicate managed link')
        current = link_signature(path)
        if current != before or (current is not None and (current.get('kind') != 'symlink'
                or os.path.normpath(path.parent / current['target']) != os.path.normpath(path.parent / target))):
            raise ValueError('Unknown or changed link requires operator reconciliation')
        if self.record['schema_version'] != 3:
            self.record['schema_version'] = 2
        self.record.setdefault('links', []).append(dict(path=str(path), target=target, before=before,
                                                       create_attempted=False, created=None))
        self._validate_links()
        self.record['phase'] = 'staging'
        self._write_record()

    def _prepare_parent(self, target):
        missing = []
        parent = target.parent
        while not parent.exists():
            missing.append(str(parent)); parent = parent.parent
        for name in reversed(missing):
            directory = Path(name)
            try:
                directory.mkdir(mode=0o755)
            except FileExistsError:
                if not directory.is_dir():
                    raise
            else:
                metadata = directory.stat()
                self.record['new_directories'].append({'path':name, 'device':metadata.st_dev, 'inode':metadata.st_ino})
                self._write_record()
                sync_directory(directory.parent)

    def _write_record(self):
        write_operation(self.directory, 'operation.json', self.record, self.lock)

    def stage(self, path: str | Path, content: str | bytes, mode: int | None = None,
              owner: tuple[int, int] | None = None, read_uid: int | None = None) -> None:
        """Stage bytes and optional file metadata under the lease, retaining the original for rollback."""
        require_lock(self.lock)
        if self.record['phase'] not in ('staging', 'validated', 'validation_failed'):
            raise RuntimeError('Cannot stage files after publication starts')
        logical = Path(path).absolute()
        logical = logical.parent.resolve() / logical.name
        if any(entry['path'] == str(logical) for entry in self.record.get('links', [])):
            raise ValueError('Managed file overlaps a staged link')
        path = Path(path).resolve()
        if path.is_relative_to(self.directory):
            raise ValueError('Configuration target cannot be inside its operation directory')
        entry = next((item for item in self.record['files'] if item['path'] == str(path)), None)
        if entry is None:
            before = signature(path)
            if before is not None and path.stat().st_nlink != 1:
                raise ValueError('Hard-linked configuration requires explicit operator reconciliation')
            index = len(self.record['files'])
            entry = {'path': str(path), 'index': index, 'before': before, 'publish_attempted': False}
            if before is not None:
                original = self.directory / f'{index}.before'
                shutil.copy2(path, original)
                if signature(path) != before or signature(original)['sha256'] != before['sha256']:
                    raise RuntimeError('Configuration changed while capturing its prior state')
                with open(original, 'rb') as stream:
                    os.fsync(stream.fileno())
            self.record['files'].append(entry)
        candidate = self.directory / f'{entry["index"]}.candidate'
        if entry['before'] is not None:
            shutil.copy2(self.directory / f'{entry["index"]}.before', candidate)
        with open(candidate, 'wb') as stream:
            stream.write(content.encode('utf-8') if isinstance(content, str) else content)
            stream.flush()
            os.fsync(stream.fileno())
        candidate.chmod(mode if mode is not None else (entry['before']['mode'] if entry['before'] else 0o644))
        entry['owner'] = list(owner) if owner is not None else ([entry['before']['uid'], entry['before']['gid']]
                                                              if entry['before'] else [os.geteuid(), os.getegid()])
        if read_uid is not None:
            from angie_tls import worker_key_access
            if not worker_key_access(candidate, read_uid, apply=True):
                raise RuntimeError("Candidate fallback key ACL verification failed")
        with open(candidate, 'rb') as stream:
            os.fsync(stream.fileno())
        entry['candidate'] = signature(candidate)
        self.record['phase'] = 'staging'
        self._write_record()

    def validate(self, validator):
        require_lock(self.lock)
        if self.record['phase'] not in ('staging', 'validated', 'validation_failed'):
            raise RuntimeError('Cannot validate after publication starts')
        candidates = {item['path']: str(self.directory / f'{item["index"]}.candidate')
                      for item in self.record['files']}
        try:
            if validator(candidates) is not True:
                raise RuntimeError('Candidate configuration validation failed')
            self.record['phase'] = 'validated'
        except Exception:
            self.record['phase'] = 'validation_failed'
            self._write_record()
            raise
        self._write_record()

    def publish(self):
        require_lock(self.lock)
        if self.record['phase'] != 'validated':
            raise RuntimeError('Configuration candidates must validate before publication')
        try:
            self._validate_links()
            self._verify_native_scope()
            if any(signature(path) != before for path, before in self.record.get('unchanged_files', {}).items()):
                raise RuntimeError('Unchanged managed file changed before publication')
            for entry in self.record.get('links', []):
                if link_signature(entry['path']) != entry['before']:
                    raise RuntimeError('Managed link changed after validation')
            for entry in self.record['files']:
                target = Path(entry['path'])
                candidate = self.directory / f'{entry["index"]}.candidate'
                if signature(target) != entry['before'] or signature(candidate) != entry['candidate']:
                    raise RuntimeError('Configuration or candidate changed after validation')
                entry['publish_attempted'] = True
                self.record['phase'] = 'publishing'
                self._write_record()
                self._prepare_parent(target)
                replace_file(candidate, target, entry['owner'])
                expected = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
                if content_metadata(signature(target)) != content_metadata(expected):
                    raise RuntimeError('Published configuration bytes/metadata mismatch')
            for entry in self.record.get('links', []):
                require_lock(self.lock)
                if entry['before'] is not None:
                    if link_signature(entry['path']) != entry['before']:
                        raise RuntimeError('Existing managed link changed')
                    continue
                entry['create_attempted'] = True
                self._write_record()
                self._prepare_parent(Path(entry['path']))
                os.symlink(entry['target'], entry['path'])
                created = link_signature(entry['path'])
                if (created is None or created.get('kind') != 'symlink'
                        or created['target'] != entry['target'] or created['uid'] != os.geteuid()):
                    raise RuntimeError('Created link changed before identity capture')
                entry['created'] = created
                sync_directory(Path(entry['path']).parent)
                self._write_record()
            self.record['phase'] = 'published'
            self._write_record()
        except Exception:
            self.record['phase'] = 'publication_failed'
            self._write_record()
            raise

    def publish_checked(self, validate_restored, check_services, *, rollback_on_activation_failure=True):
        """Check activation and restore the preimage when it is safe to reactivate it."""
        try:
            self.publish()
            self.record['phase'] = 'activating'
            self._write_record()
            if check_services() is not True:
                raise RuntimeError('Configuration activation failed')
            self.record['phase'] = 'active'
            self._write_record()
        except Exception as error:
            if self.publication_attempted():
                if not rollback_on_activation_failure:
                    self.record['phase'] = 'recovery_required'
                    self._write_record()
                    raise RecoveryRequired('Configuration published without confirmed activation') from error
                try:
                    restored = self.rollback(lambda paths: validate_restored(), lambda paths: check_services())
                except Exception:
                    restored = False
                if not restored:
                    raise RecoveryRequired('Recorded configuration recovery failed') from error
            raise

    def _verify_native_scope(self):
        if (self.record.get('schema_version') == 3 or self.record.get('native_validation') == 'selected-verified'
                or any(key in self.record for key in ('native_inputs', 'native_search_paths', 'unit_directory',
                                                      'unit_provenance', 'unit_source_names', 'unit_owned_names'))):
            from deployment import verify_unit_record
            verify_unit_record(self.record)

    def _rollback_link_owned(self, entry):
        require_lock(self.lock)
        current = link_signature(entry['path'])
        if entry['before'] is not None:
            if current != entry['before']:
                raise RuntimeError('Operator managed link changed; recovery refused')
        elif entry['create_attempted'] and current is not None:
            if entry['created'] is None or current != entry['created']:
                raise RuntimeError('Unowned managed link; recovery refused')
            return True
        return False

    def _rollback_original(self, entry):
        require_lock(self.lock)
        target = Path(entry['path'])
        if target.resolve() != target:
            raise RuntimeError('Managed configuration path redirected; recovery refused')
        current = signature(target)
        if current is not None:
            expected = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
            known = [content_metadata(expected)]
            if entry['before'] is not None:
                known.append(content_metadata(entry['before']))
            if content_metadata(current) not in known:
                raise RuntimeError('Operator configuration changed; automatic recovery refused')
        elif entry['before'] is not None:
            raise RuntimeError('Managed configuration disappeared; automatic recovery refused')
        if entry['before'] is None:
            return None
        original = self.directory / f'{entry["index"]}.before'
        captured = signature(original)
        if captured is None or any(captured[key] != entry['before'][key]
                                   for key in ('sha256', 'xattrs_sha256', 'mode', 'mtime_ns')):
            raise RuntimeError('Prior configuration artifact checksum mismatch')
        return str(original)

    def rollback_candidates(self):
        """Check all inputs without writes; original absence maps to None.

        This is not native syntax validation or permission to recover services.
        Callers must retain the lease and recheck inputs before using this view.
        """
        require_lock(self.lock)
        self._validate_links()
        self._verify_native_scope()
        if any(signature(path) != before for path,before in self.record.get('unchanged_files', {}).items()):
            raise RuntimeError('Unchanged managed file changed; recovery refused')
        for entry in self.record.get('links', []):
            self._rollback_link_owned(entry)
        candidates = {entry['path']: self._rollback_original(entry)
                      for entry in self.record['files'] if entry['publish_attempted']}
        require_lock(self.lock)
        return candidates

    def rollback(self, validate_restored, check_services):
        require_lock(self.lock)
        paths = ([entry['path'] for entry in self.record['files'] if entry['publish_attempted']]
                 + [entry['path'] for entry in self.record.get('links', []) if entry['create_attempted']])
        try:
            self.rollback_candidates()
            require_lock(self.lock)
            self.record['phase'] = 'restoring_configuration'
            self._write_record()
            self._validate_links()
            self._verify_native_scope()
            if any(signature(path) != before for path,before in self.record.get('unchanged_files', {}).items()):
                raise RuntimeError('Unchanged managed file changed; recovery refused')
            for entry in reversed(self.record.get('links', [])):
                if self._rollback_link_owned(entry):
                    os.unlink(entry['path'])
                    sync_directory(Path(entry['path']).parent)
            for entry in reversed(self.record['files']):
                if not entry['publish_attempted']:
                    continue
                target = Path(entry['path'])
                original = self._rollback_original(entry)
                if original is None:
                    target.unlink(missing_ok=True)
                    if target.parent.exists():
                        sync_directory(target.parent)
                else:
                    replace_file(original, target, [entry['before']['uid'], entry['before']['gid']])
                    if content_metadata(signature(target)) != content_metadata(entry['before']):
                        raise RuntimeError('Restored configuration bytes/metadata mismatch')
            for entry in reversed(self.record['new_directories']):
                directory = Path(entry['path'])
                try:
                    metadata = directory.lstat()
                    if (metadata.st_dev, metadata.st_ino) != (entry['device'], entry['inode']):
                        continue
                    directory.rmdir()
                    sync_directory(directory.parent)
                except OSError as error:
                    if error.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        raise
            if validate_restored(paths) is not True or check_services(paths) is not True:
                raise RuntimeError('Restored configuration or affected services failed verification')
            self.record['phase'] = 'configuration_restored'
            self.record.pop('error_type', None)
            self._write_record()
            return True
        except Exception as error:
            self.record['phase'] = 'recovery_required'
            self.record['error_type'] = type(error).__name__
            self._write_record()
            return False
