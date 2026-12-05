"""Durable, scoped receipts for installer changes and their reversal."""

import argparse
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager, ExitStack, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
import zipfile

from maintenance import MaintenanceBusy, MaintenanceLock
from backup import artifact_record
from recovery import replace_file, require_lock, signature, sync_directory, write_operation


STATE = Path('var/lib/leanstack/install-recovery')
RUNNER = 'recover.pyz'
OPERATION = re.compile(r'\d{20}-[0-9a-f]{12}')
JOIN_ENV = 'LEANSTACK_INSTALL_OPERATION'
RECORD = 'operation.json'
BOOTSTRAP = Path('var/lib/leanstack/bootstrap-recovery')
CHECKOUT = 'opt/leanstack'
FLUSH_SETTING = 'innodb_flush_log_at_trx_commit'
RESOURCE_TYPES = ('files', 'units', 'kernel', 'database')
REVISION_MARKER = 'etc/angie/http.d/00-leanstack-revision.conf'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def private(path):
    value = path.lstat()
    if not stat.S_ISDIR(value.st_mode) or value.st_uid != os.geteuid() or value.st_mode & 0o077:
        raise ValueError(f'Unsafe recovery directory: {path}')


def state_directory(root):
    path = host_path(root, STATE)
    for parent in (*reversed(path.parents), path):
        if parent == root or not parent.is_relative_to(root):
            continue
        try:
            parent.mkdir(mode=0o700 if parent == path else 0o755)
        except FileExistsError:
            pass
        else:
            sync_directory(parent.parent)
        metadata = parent.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o022:
            raise ValueError(f'Unsafe recovery ancestor: {parent}')
    private(path)
    return path


def host_path(root, relative):
    path = root / relative
    if not path.is_relative_to(root) or path == root or '..' in path.parts or path.parent.resolve() != path.parent:
        raise ValueError(f'Redirected installer path: {path}')
    return path


def image(path, *, sync=False):
    """Describe an owned node without reading through a link."""
    if not os.path.lexists(path):
        return None
    value = path.lstat()
    identity = {key: getattr(value, 'st_' + key) for key in ('uid', 'gid')}
    if stat.S_ISLNK(value.st_mode):
        return dict(identity, kind='link', target=os.readlink(path))
    if stat.S_ISDIR(value.st_mode):
        return dict(identity, kind='directory', mode=stat.S_IMODE(value.st_mode), inode=value.st_ino, device=value.st_dev)
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ValueError(f'Unsupported installer path type: {path}')
    if sync:
        with path.open('rb') as stream:
            os.fsync(stream.fileno())
    details = signature(path)
    return {key: item for key, item in details.items()
            if key not in ('device', 'inode', 'ctime_ns')} | {'kind': 'file'}


def durable_copy(source, target):
    shutil.copy2(source, target)
    with target.open('rb') as stream:
        os.fsync(stream.fileno())
    sync_directory(target.parent)


def native(*args):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f'{args[0]} {args[1]} failed during install recovery (exit {result.returncode})')
    return result.stdout


def unit_details(name, *properties):
    arguments = [argument for name in properties for argument in ('-p', name)]
    result = subprocess.run(['systemctl', 'show', *arguments, name],
                            capture_output=True, text=True, timeout=15)
    fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if result.returncode and fields.get('LoadState') != 'not-found':
        raise RuntimeError(f'Cannot inspect systemd state for {name}')
    return fields


def unit_state(name):
    details = unit_details(name, 'LoadState', 'ActiveState')
    if details.get('LoadState') == 'not-found':
        return {'ActiveState': 'inactive'}
    if details.get('ActiveState') not in ('active', 'inactive', 'failed'):
        raise RuntimeError(f'Cannot establish stable systemd state for {name}')
    return {'ActiveState': details['ActiveState']}


def kernel_state(path):
    value = ' '.join(path.read_text().split())
    return re.search(r'\[([^\]]+)\]', value)[1] if '/transparent_hugepage/' in str(path) else value


def database_state():
    value = native('mariadb', '--protocol=socket', '--batch', '--skip-column-names',
                   '--execute', f'SELECT @@GLOBAL.{FLUSH_SETTING}').strip()
    if value not in ('0', '1', '2', '3'):
        raise RuntimeError('Cannot verify live MariaDB durability setting')
    return value


def package_state(root):
    result = {}
    for name in ('var/lib/dpkg/status', 'var/lib/apt/extended_states'):
        path = host_path(root, name)
        if path.is_file():
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def retained_display(name):
    return '/' + name if name.startswith(('etc/', 'opt/', 'usr/', 'var/')) else name


@contextmanager
def package_idle(root):
    """Keep dpkg from writing while package-sensitive rollback runs."""
    with ExitStack() as stack:
        for name in ('var/lib/dpkg/lock-frontend', 'var/lib/dpkg/lock', 'var/lib/apt/lists/lock'):
            path = host_path(root, name)
            try:
                descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            stack.callback(os.close, descriptor)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError(f'Unsafe package lock: {path}')
            try:
                fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('APT/dpkg is still working. Retry recovery when package commands exit.') from None
        yield


def machine_id(root):
    path = root / 'etc/machine-id'
    identity = path.read_text().strip() if path.exists() else ''
    if root == Path('/') and not re.fullmatch(r'[0-9a-f]{32}', identity):
        raise ValueError('Cannot establish installer host identity')
    return identity


def install_runner(state):
    """Keep recovery executable even if the source checkout and CLI disappear."""
    with tempfile.NamedTemporaryFile(dir=state, prefix='.runner-', delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with zipfile.ZipFile(temporary, 'w') as archive:
            for name in ('install_recovery.py', 'maintenance.py', 'recovery.py', 'backup.py', 'db.py',
                         'valkey.py', 'tenant_config.py'):
                archive.write(Path(__file__).parent / name, name)
            archive.writestr('__main__.py', 'from install_recovery import main\nraise SystemExit(main())\n')
        with temporary.open('rb') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, state / RUNNER)
        sync_directory(state)
    finally:
        temporary.unlink(missing_ok=True)


def checkout_signature(path):
    """Hash the actual bootstrap checkout, including refs and untracked files."""
    if not os.path.lexists(path):
        return None
    if not path.is_dir() or path.is_symlink():
        raise ValueError(f'Unsafe bootstrap checkout: {path}')
    if (path / '.git/index').is_file():
        index = subprocess.run(['git', '--no-optional-locks', '-C', str(path), 'diff', '--cached', '--quiet'],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        if index.returncode:
            return {'modified_index': True}
    base = path.lstat()
    files = []
    for directory, folders, names in os.walk(path, followlinks=False):
        for name in sorted(folders + names):
            child = Path(directory) / name
            if generated_checkout_file(path, child, folders):
                continue
            value = child.lstat()
            if value.st_dev != base.st_dev:
                raise ValueError(f'Mounted filesystem in bootstrap checkout: {child}')
            mode = stat.S_IMODE(value.st_mode)
            if child.is_symlink():
                content = ['link', os.readlink(child)]
            elif stat.S_ISREG(value.st_mode):
                content = ['file', artifact_record(path, child, 'checkout')['sha256']]
            elif child.is_dir() and not os.path.ismount(child):
                content = ['directory']
            else:
                raise ValueError(f'Unexpected node in bootstrap checkout: {child}')
            files.append((child.relative_to(path).as_posix(), value.st_uid, value.st_gid, mode, content))
    return {'device': base.st_dev, 'inode': base.st_ino, 'tree': digest(sorted(files))}


def generated_checkout_file(base, path, folders):
    relative = path.relative_to(base).as_posix()
    if relative == '.git/index' and path.is_file() and not path.is_symlink():
        return True
    if path.name != '__pycache__' or path.is_symlink() or not path.is_dir() or os.path.ismount(path):
        return False
    for entry in path.iterdir():
        match = re.fullmatch(r'(.+)\.cpython-\d+(?:\.opt-\d+)?\.pyc', entry.name)
        if not match or entry.is_symlink() or not entry.is_file() or not (path.parent / (match[1] + '.py')).is_file():
            return False
    folders.remove(path.name)
    return True


def bootstrap_metadata(root):
    supplied = os.environ.get('LEANSTACK_BOOTSTRAP_ID')
    if supplied is None:
        return {}
    path = host_path(root, BOOTSTRAP)
    private(path)
    value = path.lstat()
    if supplied != f'{value.st_dev}:{value.st_ino}':
        raise ValueError('Bootstrap receipt identity changed')
    checkout = None
    if (path / 'checkout').is_file():
        checkout = checkout_signature(host_path(root, CHECKOUT))
        _, identity = (path / 'checkout').read_text().splitlines()
        if checkout is None or identity != f"{checkout['device']}:{checkout['inode']}":
            raise ValueError('Published bootstrap checkout identity changed')
    return {'bootstrap': supplied, 'checkout': checkout}


class InstallReceipt:
    """Record before/after state of named installer writes under a maintenance lease."""

    def __init__(self, root, lock, operation):
        self.root = Path(root)
        self.lock = lock
        self.state = host_path(self.root, STATE)
        if not OPERATION.fullmatch(operation):
            raise ValueError('Invalid installation operation ID')
        self.directory = self.state / operation
        self.record = {}

    @classmethod
    def create(cls, root, lock, kind='install', **metadata):
        require_lock(lock)
        receipt = cls(root, lock, f'{time.time_ns():020d}-{uuid4().hex[:12]}')
        state_directory(receipt.root)
        if pending(receipt.state):
            raise RuntimeError('Installation recovery is pending. Run the standalone recover command first.')
        receipt.record = {'version': 1, 'kind': kind, 'state': 'running', 'steps': [],
                          'host': machine_id(receipt.root),
                          'packages_before': package_state(receipt.root), 'package_step': False} | metadata
        prepared = Path(tempfile.mkdtemp(prefix='.prepare-', dir=receipt.state))
        try:
            write_operation(prepared, RECORD, receipt.record, lock)
            prepared.rename(receipt.directory)
        finally:
            if prepared.exists():
                shutil.rmtree(prepared)
        sync_directory(receipt.state)
        return receipt

    @classmethod
    def open(cls, root, lock, operation):
        receipt = cls(root, lock, operation)
        private(receipt.state)
        private(receipt.directory)
        receipt.record = read_receipt(receipt.directory)
        if receipt.record.get('host') != machine_id(receipt.root):
            raise ValueError(f'Installer receipt belongs to another host: {operation}')
        return receipt

    def save(self):
        write_operation(self.directory, RECORD, self.record, self.lock)

    def reload(self):
        require_lock(self.lock)
        self.record = read_receipt(self.directory)

    def artifact(self, path, value, index):
        if value is None or value['kind'] != 'file':
            return None
        name = f'{index}-{uuid4().hex}.before'
        target = self.directory / name
        durable_copy(path, target)
        if image(path) != value or not artifact_matches(target, value):
            raise RuntimeError(f'Installer input changed during capture: {path}')
        return name

    def capture(self, paths, units, tunables, database=False):
        files = {}
        for name in sorted(set(paths)):
            path = host_path(self.root, name)
            before = image(path)
            files[name] = {'before': before, 'artifact': self.artifact(path, before, len(files))}
        return {'files': files, 'units': {name: {'before': unit_state(name)} for name in units},
                'kernel': {name: {'before': kernel_state(host_path(self.root, name))}
                           for name in tunables if host_path(self.root, name).is_file()},
                'database': {FLUSH_SETTING: {'before': database_state()}} if database else {}}

    def observe(self, step):
        for section in RESOURCE_TYPES:
            for name, entry in step.get(section, {}).items():
                if section == 'files':
                    path = host_path(self.root, name)
                    entry['after'] = image(path, sync=True)
                    if path.parent.is_dir():
                        sync_directory(path.parent)
                else:
                    entry['after'] = current_state(self.root, (section, name))
        self.save()

    @contextmanager
    def step(self, label: str, paths: Iterable[str] = (), *, units: Iterable[str] = (), tunables: Iterable[str] = (),
             packages: bool = False, database: bool = False) -> Iterator[None]:
        """Persist the before-image for one bounded installer stage and observe its outcome.
        Why: A failed stage can still have changed files, units or database settings.
        Args: label names the stage, paths, units and tunables select resources, packages marks APT changes and database requests SQL observation.
        How: Require the lease, capture the inventory before yielding and attempt readback even on failure.
        Returns: Yield None for the writer. Re-raise the original failure if readback also fails.
        """
        require_lock(self.lock)
        baseline = next((item['units']['mariadb.service']['before'] for item in self.record['steps']
                         if 'mariadb.service' in item['units']), None)
        record_sql = database and baseline == {'ActiveState': 'active'}
        step = self.capture(paths, units, tunables, database=record_sql) | {'label': label, 'packages': packages}
        self.record['steps'].append(step)
        if packages:
            self.record['package_step'] = True
        self.save()
        try:
            yield
        except BaseException:
            try:
                self.observe(step)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                print(f'Incomplete recovery receipt for {label}.', file=sys.stderr)
            raise
        else:
            self.observe(step)

    def finish(self):
        self.record['packages_after'] = package_state(self.root)
        self.record['state'] = 'installed'
        self.save()

    def recover(self, accept_packages=False):
        """Replay owned changes and keep unresolved recovery durable."""
        if self.record['kind'] == 'uninstall':
            return apply_removal(self)
        if self.record['state'] not in ('running', 'recovery_required'):
            return self.record['state'] == 'rolled_back'
        try:
            boundary = package_idle(self.root) if self.record['package_step'] else nullcontext()
            with boundary:
                recover_package_policy(self)
                changes, conflicts = collect(self.root, [self])
                problems = restore(self.root, changes, conflicts)
                if self.record['package_step'] and package_state(self.root) != self.record['packages_before']:
                    if accept_packages and not native('dpkg', '--audit').strip():
                        self.record['packages_retained'] = True
                    else:
                        problems.append('APT/dpkg state differs from baseline. Review packages or restore the host checkpoint.')
                if self.record.get('checkpoint'):
                    problems.append(f"Exact host recovery requires checkpoint {self.record['checkpoint']}.")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            problems = [str(error)]
        return self.outcome('rolled_back', problems)

    def outcome(self, success, problems):
        self.record['state'] = success if not problems else 'recovery_required'
        self.record['problems'] = problems
        self.save()
        for problem in problems:
            print(problem, file=sys.stderr)
        return not problems


def artifact_matches(path, value):
    saved = image(path)
    return saved is not None and all(saved.get(key) == value[key]
                                     for key in ('kind', 'sha256', 'mode', 'mtime_ns', 'xattrs_sha256'))


def read_receipt(directory):
    private(directory)
    path = directory / RECORD
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Missing safe installer receipt: {directory.name}')
    record = json.loads(path.read_text())
    if record.get('version') != 1 or record.get('kind') not in ('install', 'uninstall'):
        raise ValueError(f'Unknown installation receipt format: {directory.name}')
    if record.get('state') not in ('running', 'installed', 'rolled_back', 'recovery_required', 'uninstalled'):
        raise ValueError(f'Unknown installation receipt state: {directory.name}')
    return record


def receipts(state):
    if not state.exists():
        return []
    private(state)
    return [(path.name, read_receipt(path)) for path in sorted(state.iterdir())
            if OPERATION.fullmatch(path.name)]


def pending(state):
    return [name for name, record in receipts(state) if record['state'] in ('running', 'recovery_required')]


def changes_in(receipt, uninstalling):
    for step in receipt.record['steps']:
        for section in RESOURCE_TYPES:
            for name, entry in step.get(section, {}).items():
                if step.get('packages'):
                    if uninstalling and section == 'units':
                        continue
                    if section == 'files' and (name == 'etc/php' or name.startswith('etc/php/')):
                        # Older package receipts included module links and their missing parents.
                        # Neither APT's defaults nor PHP's enablement markers belong to this replay.
                        if not uninstalling and name.endswith('.ini') and (
                                'after' not in entry or entry['before'] != entry['after']):
                            before = entry['before']
                            current = image(host_path(receipt.root, name))
                            fresh = step['files'].get(str(Path(name).parent), {}).get('before', False) is None
                            if current != before or (fresh and entry.get('after') is not None):
                                if not fresh or 'after' not in entry or current != entry['after']:
                                    raise RuntimeError(f'Review historical PHP module state before recovery: {name}')
                        continue
                original = entry.get('artifact')
                if original and Path(original).name != original:
                    raise ValueError('Invalid recovery artifact name')
                yield (section, name), entry | {'source': str(receipt.directory / original) if original else None}


def collect(root, history, *, uninstalling=False):
    """Merge before/after chains, preserving edited or interrupted resources."""
    changes, conflicts = {}, {}
    for key, entry in (item for receipt in history for item in changes_in(receipt, uninstalling)):
        previous = changes.get(key)
        if 'after' not in entry:
            if current_state(root, key) != entry['before']:
                conflicts[key] = f'Incomplete write receipt: {key[1]}'
            continue
        if entry['before'] == entry['after'] and key[0] != 'units':
            continue
        if previous and previous['after'] != entry['before']:
            conflicts[key] = f'Unrecorded change between installer stages: {key[1]}'
        changes[key] = (previous or entry) | {'after': entry['after']}
    return changes, conflicts


def current_state(root, key):
    section, name = key
    if section == 'units':
        return unit_state(name)
    if section == 'database' and name == FLUSH_SETTING:
        return database_state()
    if section == 'checkout' and name == CHECKOUT:
        return checkout_signature(host_path(root, name))
    path = host_path(root, name)
    return image(path) if section == 'files' else kernel_state(path)


def check_change(root, key, entry):
    now = current_state(root, key)
    if now not in (entry['before'], entry['after']):
        raise RuntimeError(f'Current state differs from installer receipt: {key[1]}')
    if entry['source'] and not artifact_matches(Path(entry['source']), entry['before']):
        raise RuntimeError(f'Invalid before-image: {key[1]}')
    return now != entry['before']


def recover_package_policy(receipt):
    """Resolve an interrupted LeanStack package-start shim using its own proven receipt."""
    if receipt.root != Path('/') or not receipt.record.get('package_step'):
        return
    # Import here so the standalone runner can use the embedded package-policy reader.
    from valkey import recover_package_start_policy
    recover_package_start_policy('/usr/sbin/policy-rc.d', '/var/backups/lsctl/operations', receipt.lock)


def restore_node(path, entry):
    before = entry['before']
    current = image(path)
    if before is None:
        if current['kind'] == 'directory':
            path.rmdir()
        else:
            path.unlink()
    elif before['kind'] == 'file':
        replace_file(entry['source'], path, (before['uid'], before['gid']))
    elif before['kind'] == 'directory':
        if current is None or current['kind'] != 'directory':
            raise RuntimeError(f'Original directory identity missing: {path}')
        os.chown(path, before['uid'], before['gid'])
        path.chmod(before['mode'])
    else:
        with tempfile.TemporaryDirectory(dir=path.parent, prefix='.restore-') as stage:
            link = Path(stage) / 'link'
            link.symlink_to(before['target'])
            os.lchown(link, before['uid'], before['gid'])
            os.replace(link, path)
    sync_directory(path.parent)
    if image(path) != before:
        raise RuntimeError(f'Restored state failed verification: {path}')


def stop_new_units(root, changes):
    units = {name: entry for (kind, name), entry in changes.items() if kind == 'units'}
    for name in sorted(units, key=lambda item: (not item.endswith('.timer'), item)):
        entry = units[name]
        if not check_change(root, ('units', name), entry):
            continue
        if entry['before'].get('ActiveState') != 'active' and entry['after'].get('ActiveState') == 'active':
            native('systemctl', 'stop', name)


def inactive_jobs(root, changes):
    if root != Path('/'):
        return
    jobs = {'cp-cron.service', 'cp-cf-sync.service', 'ls-watcher.service', 'ls-autoupdate.service'}
    for name in sorted(jobs):
        if ('files', f'etc/systemd/system/{name}') in changes and unit_state(name)['ActiveState'] == 'active':
            raise RuntimeError(f'LeanStack job still running: {name}. Wait for it to finish and retry recovery.')


def restore_units(root, changes):
    names = {entry['before'].get('Id') or name for (kind, name), entry in changes.items()
             if kind == 'units' and entry['before'].get('ActiveState') == 'active'}
    if any(name.startswith('etc/systemd/') or kind == 'units' for kind, name in changes):
        native('systemctl', 'daemon-reload')
    for name in sorted(names):
        php = re.fullmatch(r'php(\d+\.\d+)-fpm\.service', name)
        prefix = 'etc/angie/' if name == 'angie.service' else f'etc/php/{php[1]}/' if php else None
        configure = prefix and any(kind == 'files' and path.startswith(prefix) for kind, path in changes)
        if configure:
            command = 'angie' if name == 'angie.service' else f'php-fpm{php[1]}'
            native(command, '-t')
            native('systemctl', 'reload-or-restart', name)
        elif unit_state(name).get('ActiveState') != 'active':
            native('systemctl', 'start', name)
        if name == 'angie.service' and (root / 'etc/angie/http.d/00-leanstack-readiness.conf').is_file():
            ready = native('curl', '--fail', '--silent', '--noproxy', '*', '--max-time', '5',
                           'http://127.0.0.1:9089/__leanstack_ready')
            if ready != 'leanstack-angie-ready\n':
                raise RuntimeError('Restored Angie readiness failed verification')


def restore(root, changes, conflicts):
    problems = list(conflicts.values())
    try:
        eligible = {key: entry for key, entry in changes.items() if key not in conflicts}
        if conflicts:
            return problems
        pending_changes = {key for key, entry in eligible.items() if check_change(root, key, entry)}
        stop_new_units(root, eligible)
        inactive_jobs(root, eligible)
        files = sorted((key for key in pending_changes if key[0] == 'files'),
                       key=lambda key: key[1].count('/'), reverse=True)
        for key in files:
            if check_change(root, key, eligible[key]):
                restore_node(host_path(root, key[1]), eligible[key])
        for key in pending_changes:
            if key[0] == 'kernel':
                host_path(root, key[1]).write_text(eligible[key]['before'] + '\n')
                if current_state(root, key) != eligible[key]['before']:
                    raise RuntimeError(f'Kernel state failed verification: {key[1]}')
            elif key[0] == 'database':
                restore_database(root, key, eligible[key])
        restore_units(root, eligible)
        for key, entry in eligible.items():
            if key[0] == 'units' and current_state(root, key) != entry['before']:
                raise RuntimeError(f'Unit state failed verification: {key[1]}')
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        problems.append(str(error))
    return problems


def restore_database(root, key, entry):
    value = entry['before']
    if key[1] != FLUSH_SETTING or value not in ('0', '1', '2', '3'):
        raise ValueError('Invalid recorded MariaDB setting')
    native('mariadb', '--protocol=socket', '--execute', f'SET GLOBAL {FLUSH_SETTING} = {value}')
    if current_state(root, key) != value:
        raise RuntimeError('Restored MariaDB setting failed verification')


def tenant_blockers(root):
    """Detect registered and orphaned workloads before removing host infrastructure."""
    problems = []
    for name in ('var/lib/lsctl/sites.db', 'var/lib/cpctl/sites.db'):
        path = root / name
        if not path.exists():
            continue
        if not path.resolve().is_relative_to(root):
            raise ValueError(f'Redirected site registry: {name}')
        wal = path.with_name(path.name + '-wal')
        if wal.exists() and wal.stat().st_size:
            problems.append(f'Pending SQLite WAL in {name}. Quiesce and checkpoint the registry first.')
            continue
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)) as database:
            table = database.execute("SELECT 1 FROM sqlite_master WHERE name='sites' AND type='table'").fetchone()
            if table and database.execute('SELECT 1 FROM sites LIMIT 1').fetchone():
                problems.append(f'Tenant records in {name}. Migrate or retire sites before uninstall.')
    for directory in ('etc/angie/http.d', 'etc/angie/site.d', 'etc/angie/sites-enabled'):
        problems.extend(f'Tenant configuration: {path}' for path in (root / directory).glob('*.conf')
                        if path.is_file() and 'LeanStack Virtual Host Configuration for:' in path.read_text(errors='replace'))
    return problems


def dependent_configuration(root, changes):
    """Find later service configuration that could depend on an owned removal."""
    paths = {name for (kind, name) in changes if kind == 'files'}
    angie = paths & {'etc/angie/angie.conf', 'etc/angie/ssl/default.crt'}
    directories = ('etc/angie/http.d', 'etc/angie/site.d', 'etc/angie/sites-enabled') if angie else ()
    blockers = [str(path) for directory in directories for path in (root / directory).glob('*.conf')
                if path.relative_to(root).as_posix() not in paths and not angie_packaged_default(root, path)
                and not known_revision_marker(root, path)
                and re.search(r'(?m)^\s*(?:server|include)\s+', path.read_text(errors='replace'))]
    return [f'Unreviewed Angie workload may depend on this configuration: {path}' for path in blockers]


def angie_packaged_default(root, path):
    if root != Path('/') or path != root / 'etc/angie/http.d/default.conf' or path.is_symlink():
        return False
    output = native('dpkg-query', '-W', '-f=${Conffiles}', 'angie')
    checksum = hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()
    return any(line.split() == [str(path), checksum] for line in output.splitlines())


def known_revision_marker(root, path):
    if path != root / REVISION_MARKER or not path.is_file() or path.is_symlink():
        return False
    from tenant_config import GateError, read_angie_revision
    try:
        return read_angie_revision(root, path) is not None
    except (GateError, OSError, ValueError):
        return False


def add_generated_revision(root, history, changes):
    baseline = next((step['files'][REVISION_MARKER] for receipt in history for step in receipt.record['steps']
                     if REVISION_MARKER in step['files']), None)
    path = root / REVISION_MARKER
    if baseline and baseline['before'] is None and known_revision_marker(root, path):
        changes['files', REVISION_MARKER] = {'before': None, 'after': image(path), 'source': None}


def retain_data(root, changes, conflicts):
    retained = []
    for key in sorted(changes, key=lambda item: item[1].count('/'), reverse=True):
        section, name = key
        if section != 'files':
            continue
        entry = changes[key]
        path = host_path(root, name)
        keep = name.startswith(('var/lib/', 'var/log/', 'var/backups/'))
        if entry['before'] is None and entry['after'] and entry['after']['kind'] == 'directory' and path.is_dir() and not path.is_symlink():
            keep |= any(('files', child.relative_to(root).as_posix()) not in changes for child in path.iterdir())
        if keep:
            retained.append(name)
            changes.pop(key)
            conflicts.pop(key, None)
    return sorted(retained)


def uninstall_plan(root, lock):
    state = root / STATE
    history = receipts(state)
    retired = {name for _, record in history if record['state'] == 'uninstalled' for name in record['sources']}
    sources = [name for name, record in history if record['state'] == 'installed' and name not in retired]
    installation_history = [InstallReceipt.open(root, lock, name) for name in sources]
    changes, conflicts = collect(root, installation_history, uninstalling=True)
    add_generated_revision(root, installation_history, changes)
    retained = retain_data(root, changes, conflicts)
    checkout = next((record['checkout'] for name, record in history if name in sources and record.get('checkout')), None)
    if checkout:
        now = current_state(root, ('checkout', CHECKOUT))
        if now == checkout:
            changes['checkout', CHECKOUT] = {'before': None, 'after': checkout, 'source': None}
        elif now is not None:
            retained.append(CHECKOUT + ' (checkout has changed)')
    package_images = [record.get('packages_before') for name, record in history if name in sources]
    if package_images and package_images[0] != package_state(root):
        retained.append('APT/dpkg package, dependency and package-script changes')
    problems = list(conflicts.values()) + tenant_blockers(root) + dependent_configuration(root, changes)
    for key, entry in changes.items():
        try:
            check_change(root, key, entry)
        except (OSError, RuntimeError, ValueError) as error:  # noqa: PERF203 -- preview must list every conflicted resource.
            problems.append(str(error))
    return sources, changes, retained, problems


def apply_removal(receipt):
    changes = {(section, name): entry for section, name, entry in receipt.record['removal']}
    checkout = changes.pop(('checkout', CHECKOUT), None)
    problems = tenant_blockers(receipt.root) + dependent_configuration(receipt.root, changes)
    if not problems:
        problems = restore(receipt.root, changes, {})
    if checkout and not problems:
        try:
            remove_checkout(receipt, checkout)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            problems.append(str(error))
    return receipt.outcome('uninstalled', problems)


def remove_checkout(receipt, entry):
    """Atomically withdraw the known checkout, then finish cleanup on retry."""
    path = host_path(receipt.root, CHECKOUT)
    staged = path.with_name('.leanstack-remove-' + receipt.directory.name)
    if not os.path.lexists(staged) and check_change(receipt.root, ('checkout', CHECKOUT), entry):
        path.rename(staged)
        sync_directory(path.parent)
    if not os.path.lexists(staged):
        return
    value = staged.lstat()
    expected = entry['after']
    if not stat.S_ISDIR(value.st_mode) or (value.st_dev, value.st_ino) != (expected['device'], expected['inode']):
        raise RuntimeError(f'Uninstall checkout staging path changed: {staged}')
    # The directory identity survives an interrupted cleanup. Refuse any new mount below it.
    if any(str(staged) == item or item.startswith(str(staged) + '/') for item in mount_targets(receipt.root)):
        raise RuntimeError(f'Mounted filesystem under uninstall checkout: {staged}')
    shutil.rmtree(staged)
    sync_directory(path.parent)


def mount_targets(root):
    path = root / 'proc/self/mountinfo'
    if path.is_file():
        return [line.split()[4] for line in path.read_text().splitlines()]
    return []


def uninstall(root, lock, apply_id):
    state = root / STATE
    if pending(state):
        raise RuntimeError('Installation recovery is pending. Complete it before uninstall.')
    sources, changes, retained, problems = uninstall_plan(root, lock)
    actions = [[*key, entry] for key, entry in sorted(changes.items())]
    plan_id = digest([machine_id(root), sources, actions, retained, problems])[:20]
    if apply_id is None:
        for section, name, entry in actions:
            if section == 'units':
                state = entry['before']['ActiveState']
                print(f'Systemd {name} expected after uninstall: {state}')
            elif section in ('kernel', 'database'):
                print(f'Restore {name}: {entry["before"]}')
            else:
                verb = 'Restore' if entry['before'] is not None else 'Remove'
                print(f'{verb} /{name}')
        for name in retained:
            print(f'Retain data: {retained_display(name)}')
        for problem in problems:
            print(f'Blocked: {problem}')
        print('Retain package-managed software and any shared dependencies.')
        if not sources and any(record['state'] == 'uninstalled' for _, record in receipts(state)):
            print('Recorded installation already removed.')
        elif not sources:
            print('No usable installation receipt. Historical changes require manual inventory.')
        elif not problems:
            print(f'Plan ID {plan_id}')
        return 0
    if not sources and not problems and any(record['state'] == 'uninstalled' for _, record in receipts(state)):
        print('Recorded installation already removed.')
        return 0
    if problems or not sources or apply_id != plan_id:
        raise RuntimeError('Uninstall plan changed or is blocked. Run uninstall preview again.')
    receipt = InstallReceipt.create(root, lock, kind='uninstall', sources=sources, removal=actions)
    return 0 if apply_removal(receipt) else 1


@contextmanager
def installation(lock):
    """Join the parent receipt or own a complete installer operation."""
    joined = os.environ.get(JOIN_ENV)
    if joined:
        if not lock.inherited:
            raise ValueError('Installer receipt handoff requires an inherited maintenance lease')
        receipt = InstallReceipt.open(Path('/'), lock, joined)
        if receipt.record['kind'] != 'install' or receipt.record['state'] != 'running':
            raise ValueError('Installer receipt is no longer active')
        yield receipt
        return
    root = Path('/')
    state = state_directory(root)
    if pending(state):
        raise RuntimeError(f'Installation recovery is pending. Run python3 -I /{STATE}/{RUNNER} recover.')
    install_runner(state)
    checkpoint = os.environ.get('LEANSTACK_INSTALL_CHECKPOINT')
    receipt = InstallReceipt.create(root, lock, checkpoint=checkpoint, **bootstrap_metadata(root))
    original_term = signal.signal(signal.SIGTERM, _terminate)
    try:
        yield receipt
        receipt.finish()
    except BaseException:
        try:
            receipt.reload()
            status = 'restored' if receipt.recover() else 'requires recovery'
            print(f'Installation {receipt.directory.name} {status}.', file=sys.stderr)
            if status != 'restored':
                print(f'Recovery: sudo python3 -I /{STATE}/{RUNNER} recover {receipt.directory.name}', file=sys.stderr)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f'Installation {receipt.directory.name} requires recovery: {error}', file=sys.stderr)
        raise
    finally:
        signal.signal(signal.SIGTERM, original_term)


def _terminate(signum, frame):
    raise InterruptedError('Installation interrupted by SIGTERM')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Recover or uninstall a recorded LeanStack installation')
    subcommands = parser.add_subparsers(dest='command', required=True)
    removal = subcommands.add_parser('uninstall')
    removal.add_argument('--apply', metavar='PLAN_ID')
    recovery = subcommands.add_parser('recover')
    recovery.add_argument('operation', nargs='?')
    recovery.add_argument('--accept-package-changes', action='store_true')
    subcommands.add_parser('check')
    bootstrap = subcommands.add_parser('bootstrap-committed')
    bootstrap.add_argument('identity')
    args = parser.parse_args(argv)
    root = Path('/')
    if os.geteuid() != 0 or os.environ.get('LEANSTACK_ROOT', '/') != '/':
        parser.error('Recovery requires root on the installed host')
    os.environ.pop('LEANSTACK_ROOT', None)
    try:
        if args.command == 'uninstall' and args.apply is None:
            return uninstall(root, None, None)
        with MaintenanceLock() as lock:
            if args.command == 'uninstall':
                return uninstall(root, lock, args.apply)
            if args.command == 'check':
                if pending(root / STATE):
                    raise RuntimeError(f'Installation recovery is pending. Run python3 -I /{STATE}/{RUNNER} recover.')
                return 0
            if args.command == 'bootstrap-committed':
                return 0 if any(record.get('bootstrap') == args.identity and record['state'] == 'installed'
                                for _, record in receipts(root / STATE)) else 1
            identifiers = [args.operation] if args.operation else pending(root / STATE)
            return 0 if all(InstallReceipt.open(root, lock, name).recover(args.accept_package_changes)
                            for name in identifiers) else 1
    except MaintenanceBusy as error:
        print(f'BUSY: {error}', file=sys.stderr)
        return 75
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, KeyError) as error:
        print(f'ERROR: Install recovery: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
