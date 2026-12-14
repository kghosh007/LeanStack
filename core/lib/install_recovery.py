"""Durable, scoped receipts for installer changes and their reversal."""

import argparse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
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
from types import FrameType
from typing import Literal, NoReturn, TypedDict, TypeGuard
from uuid import uuid4
import zipfile

from maintenance import MaintenanceBusy, MaintenanceLock
from backup import artifact_record, sync_directory
from recovery import replace_file, require_lock, signature, write_operation


STATE = Path('var/lib/leanstack/install-recovery')
RUNNER = 'recover.pyz'
OPERATION = re.compile(r'\d{20}-[0-9a-f]{12}')
JOIN_ENV = 'LEANSTACK_INSTALL_OPERATION'
RECORD = 'operation.json'
BOOTSTRAP = Path('var/lib/leanstack/bootstrap-recovery')
CHECKOUT = 'opt/leanstack'
FLUSH_SETTING = 'innodb_flush_log_at_trx_commit'
Section = Literal['files', 'units', 'kernel', 'database']
RESOURCE_TYPES: tuple[Section, ...] = ('files', 'units', 'kernel', 'database')
REVISION_MARKER = 'etc/angie/http.d/00-leanstack-revision.conf'


class Node(TypedDict, total=False):
    """Fields retained for filesystem nodes, bootstrap trees and systemd observations."""
    kind: str
    uid: int
    gid: int
    mode: int
    device: int
    inode: int
    target: str
    sha256: str
    mtime_ns: int
    xattrs_sha256: str
    modified_index: bool
    tree: str
    ActiveState: str
    Id: str


Observation = Node | str | None
Key = tuple[str, str]


class Change(TypedDict, total=False):
    """An interrupted stage can lack an after-image."""
    before: Observation
    after: Observation
    artifact: str | None
    source: str | None


Changes = dict[Key, Change]
Conflicts = dict[Key, str]


class Step(TypedDict, total=False):
    """One stage of a version 1 receipt, including legacy stages without SQL observations."""
    label: str
    packages: bool
    files: dict[str, Change]
    units: dict[str, Change]
    kernel: dict[str, Change]
    database: dict[str, Change]


class InstallRecord(TypedDict, total=False):
    """Installer and uninstall fields persisted by the standalone recovery runner."""
    version: int
    kind: str
    host: str
    state: str
    steps: list[Step]
    package_step: bool
    packages_before: dict[str, str]
    packages_after: dict[str, str]
    packages_retained: bool
    fresh_mariadb: bool
    problems: list[str]
    bootstrap: str
    checkout: Node | None
    checkpoint: str | None
    sources: list[str]
    removal: list[object]


def digest(value: object) -> str:
    """Fingerprint a JSON value.
    Why: An uninstall approval covers the exact reviewed plan.
    Args: value is the serializable inventory or plan.
    How: Hash UTF-8 JSON with sorted object keys.
    Returns: The SHA-256 hex digest.
    """
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def private(path: Path) -> None:
    """Require a private recovery directory.
    Why: Receipts and artifacts may contain sensitive data.
    Args: path is the expected directory.
    How: Check its type, owner and access bits without following links.
    Returns: None or a validation error for unsafe metadata.
    """
    value = path.lstat()
    if not stat.S_ISDIR(value.st_mode) or value.st_uid != os.geteuid() or value.st_mode & 0o077:
        raise ValueError(f'Unsafe recovery directory: {path}')


def state_directory(root: Path) -> Path:
    """Prepare the installer journal directory.
    Why: New operations need durable, trusted parent directories.
    Args: root is the absolute host root.
    How: Create missing ancestors, sync their parents and verify ownership and modes.
    Returns: The private directory or an error on unsafe ancestry.
    """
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


def host_path(root: Path, relative: str | Path) -> Path:
    """Confine an installer resource to its host.
    Why: Replay must not follow redirected ancestors.
    Args: root is absolute and relative names the resource below it.
    How: Check containment, traversal components and the resolved parent.
    Returns: The path with its final component intact or a validation error.
    """
    path = root / relative
    if not path.is_relative_to(root) or path == root or '..' in path.parts or path.parent.resolve() != path.parent:
        raise ValueError(f'Redirected installer path: {path}')
    return path


def image(path: Path, *, sync: bool = False) -> Node | None:
    """Describe an owned node without reading through a link.
    Why: Replay compares recorded and current state before changing a node.
    Args: path selects the node and sync requests a file flush.
    How: Inspect link text or directory identity, or fingerprint a single-link regular file.
    Returns: The node description or None for absence. Unsupported or unstable inputs fail.
    """
    if not os.path.lexists(path):
        return None
    value = path.lstat()
    if stat.S_ISLNK(value.st_mode):
        return dict(uid=value.st_uid, gid=value.st_gid, kind='link', target=os.readlink(path))
    if stat.S_ISDIR(value.st_mode):
        return dict(uid=value.st_uid, gid=value.st_gid, kind='directory',
                    mode=stat.S_IMODE(value.st_mode), inode=value.st_ino, device=value.st_dev)
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ValueError(f'Unsupported installer path type: {path}')
    if sync:
        with path.open('rb') as stream:
            os.fsync(stream.fileno())
    details = signature(path)
    if details is None:
        raise RuntimeError(f'Installer input disappeared during capture: {path}')
    return dict(kind='file', uid=details['uid'], gid=details['gid'], mode=details['mode'],
                sha256=details['sha256'], mtime_ns=details['mtime_ns'], xattrs_sha256=details['xattrs_sha256'])


def durable_copy(source: Path, target: Path) -> None:
    """Save an installer before-image.
    Why: Crash recovery requires both the bytes and directory entry.
    Args: source is the original file and target is a private artifact path.
    How: Copy metadata and bytes, then sync the file and parent.
    Returns: None after both syncs. Copy and sync errors propagate.
    """
    shutil.copy2(source, target)
    with target.open('rb') as stream:
        os.fsync(stream.fileno())
    sync_directory(target.parent)


def native(*args: str) -> str:
    """Run a bounded recovery command.
    Why: Failed host commands cannot count as verified restoration.
    Args: args supplies the executable and arguments without a shell.
    How: Capture output with stdin closed and a 90-second timeout.
    Returns: Standard output on success. Report a failed status without child output.
    """
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f'{args[0]} {args[1]} failed during install recovery (exit {result.returncode})')
    return result.stdout


def unit_details(name: str, *properties: str) -> dict[str, str]:
    """Read selected systemd properties.
    Why: A missing unit is distinct from a failed manager query.
    Args: name is the unit and properties lists the requested fields.
    How: Parse systemctl show output within 15 seconds and check LoadState on error.
    Returns: Property strings or an error for an unexplained failure.
    """
    arguments = [argument for name in properties for argument in ('-p', name)]
    result = subprocess.run(['systemctl', 'show', *arguments, name],
                            capture_output=True, text=True, timeout=15)
    fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if result.returncode and fields.get('LoadState') != 'not-found':
        raise RuntimeError(f'Cannot inspect systemd state for {name}')
    return fields


def unit_state(name: str) -> Node:
    """Capture stable service activity.
    Why: Recovery cannot infer ownership from a transitional unit.
    Args: name is a systemd unit.
    How: Normalize missing units to inactive and reject transient states.
    Returns: An ActiveState observation or a runtime error.
    """
    details = unit_details(name, 'LoadState', 'ActiveState')
    if details.get('LoadState') == 'not-found':
        return {'ActiveState': 'inactive'}
    if details.get('ActiveState') not in ('active', 'inactive', 'failed'):
        raise RuntimeError(f'Cannot establish stable systemd state for {name}')
    return {'ActiveState': details['ActiveState']}


def kernel_state(path: Path) -> str:
    """Read one live kernel setting.
    Why: Huge page controls list choices alongside the selected value.
    Args: path is an inventoried procfs or sysfs file.
    How: Normalize whitespace and extract the bracketed huge page choice when required.
    Returns: The live setting. A missing selection fails the observation.
    """
    value = ' '.join(path.read_text().split())
    if '/transparent_hugepage/' not in str(path):
        return value
    selected = re.search(r'\[([^\]]+)\]', value)
    if not selected:
        raise ValueError(f'Cannot establish selected huge page setting: {path}')
    return selected[1]


def database_state() -> str:
    """Read global MariaDB commit durability.
    Why: Only a known live value can be restored safely.
    Args: None.
    How: Query the local socket and accept modes zero through three.
    Returns: The mode as a decimal string or an error on invalid output.
    """
    value = native('mariadb', '--protocol=socket', '--batch', '--skip-column-names',
                   '--execute', f'SELECT @@GLOBAL.{FLUSH_SETTING}').strip()
    if value not in ('0', '1', '2', '3'):
        raise RuntimeError('Cannot verify live MariaDB durability setting')
    return value


def package_state(root: Path) -> dict[str, str]:
    """Fingerprint available package inventories.
    Why: Package changes require separate review during recovery.
    Args: root locates the host package databases.
    How: Hash the existing dpkg status and APT extended state files.
    Returns: Relative paths mapped to SHA-256 hex digests.
    """
    result = {}
    for name in ('var/lib/dpkg/status', 'var/lib/apt/extended_states'):
        path = host_path(root, name)
        if path.is_file():
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def retained_display(name: str) -> str:
    """Format a retained uninstall item.
    Why: Operators need to distinguish paths from explanations.
    Args: name is a relative inventory path or a retention reason.
    How: Prefix recognized host paths with a slash.
    Returns: The printable item.
    """
    return '/' + name if name.startswith(('etc/', 'opt/', 'usr/', 'var/')) else name


@contextmanager
def package_idle(root: Path) -> Iterator[None]:
    """Exclude package writers during rollback.
    Why: Restoration must not race APT or dpkg.
    Args: root locates the host lock files.
    How: Lock existing regular files without waiting and release descriptors on exit.
    Returns: Yield None under the locks. Contention stops recovery.
    """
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


def machine_id(root: Path) -> str:
    """Identify the installation host.
    Why: A receipt cannot authorize changes on another machine.
    Args: root is the host or fixture root.
    How: Read machine-id and require 32 lowercase hex digits on the live host.
    Returns: The identity, possibly empty in a fixture. Invalid live identity fails.
    """
    path = root / 'etc/machine-id'
    identity = path.read_text().strip() if path.exists() else ''
    if root == Path('/') and not re.fullmatch(r'[0-9a-f]{32}', identity):
        raise ValueError('Cannot establish installer host identity')
    return identity


def install_runner(state: Path) -> None:
    """Install the standalone recovery archive.
    Why: Recovery must survive removal of the source checkout and CLI.
    Args: state is the private recovery directory.
    How: Bundle the recovery modules and entry point, sync and atomically replace the archive.
    Returns: None after publication. Failures propagate after temporary file cleanup.
    """
    with tempfile.NamedTemporaryFile(dir=state, prefix='.runner-', delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with zipfile.ZipFile(temporary, 'w') as archive:
            for name in ('install_recovery.py', 'maintenance.py', 'recovery.py', 'backup.py', 'db.py',
                         'valkey.py', 'tenant_config.py'):
                archive.write(Path(__file__).parent / name, name)
            archive.writestr('__main__.py', 'from install_recovery import main\nraise SystemExit(main())\n')
        with temporary.open('rb') as archive_file:
            os.fsync(archive_file.fileno())
        os.replace(temporary, state / RUNNER)
        sync_directory(state)
    finally:
        temporary.unlink(missing_ok=True)


def checkout_signature(path: Path) -> Node | None:
    """Fingerprint the bootstrap checkout.
    Why: Uninstall must preserve later edits and staged work.
    Args: path is the expected checkout directory.
    How: Check the index and hash sorted names, metadata, link targets and file content.
    Returns: A tree identity, a modified-index marker or None for absence. Unsafe nodes fail.
    """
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


def generated_checkout_file(base: Path, path: Path, folders: list[str]) -> bool:
    """Recognize generated checkout entries.
    Why: Regenerated bytecode and index metadata should not invalidate an unchanged tree.
    Args: base is the checkout, path is one child and folders is the mutable walk list.
    How: Check the index or verify every cached module against its source and prune that cache.
    Returns: True only for an excluded entry.
    """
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


def bootstrap_metadata(root: Path) -> dict[str, object]:
    """Bind the installer to its bootstrap handoff.
    Why: A replaced bootstrap directory or checkout cannot prove ownership.
    Args: root locates bootstrap state and the published checkout.
    How: Compare device and inode pairs with the handoff and hash a recorded checkout.
    Returns: Receipt metadata or an empty mapping without a handoff. Identity drift fails.
    """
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


def _lease(lock: MaintenanceLock | None) -> MaintenanceLock:
    """Require a live lease before using a mutable receipt.
    Why: A read-only uninstall preview may open receipts without a lock.
    Args: lock is the caller's lease or None for preview.
    How: Reject absent ownership and verify the maintenance descriptor.
    Returns: The held lock. Missing or expired ownership stops the operation.
    """
    if lock is None:
        raise RuntimeError('Installer recovery requires a maintenance lease')
    require_lock(lock)
    return lock


class InstallReceipt:
    """Record before/after state of named installer writes under a maintenance lease."""

    def __init__(self, root: Path, lock: MaintenanceLock | None, operation: str) -> None:
        """Bind a receipt to an operation directory.
        Why: Preview and recovery need the same confined location.
        Args: root locates the host, lock is the lease or None for preview and operation is the receipt ID.
        How: Validate the ID before constructing paths without writing files.
        Returns: None. Invalid operation names fail.
        """
        self.root = Path(root)
        self.lock = lock
        self.state = host_path(self.root, STATE)
        if not OPERATION.fullmatch(operation):
            raise ValueError('Invalid installation operation ID')
        self.directory = self.state / operation
        self.record: InstallRecord = {}

    @classmethod
    def create(cls, root: Path, lock: MaintenanceLock, kind: str = 'install', **metadata: object) -> 'InstallReceipt':
        """Publish a new running operation.
        Why: Concurrent or unfinished recovery must block another installation.
        Args: root selects the host, lock owns maintenance, kind selects install or uninstall and metadata carries handoff or removal details.
        How: Check pending work and save the host and package baseline in a private directory before renaming it.
        Returns: The durable receipt. Contention, pending work or publication errors stop creation.
        """
        require_lock(lock)
        receipt = cls(root, lock, f'{time.time_ns():020d}-{uuid4().hex[:12]}')
        state_directory(receipt.root)
        if pending(receipt.state):
            raise RuntimeError('Installation recovery is pending. Run the standalone recover command first.')
        record: object = {'version': 1, 'kind': kind, 'state': 'running', 'steps': [],
                          'host': machine_id(receipt.root),
                          'packages_before': package_state(receipt.root), 'package_step': False} | metadata
        if not _is_record(record):
            raise ValueError('Invalid installer receipt metadata')
        receipt.record = record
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
    def open(cls, root: Path, lock: MaintenanceLock | None, operation: str) -> 'InstallReceipt':
        """Reopen an installation journal.
        Why: A retry must use the original host and recorded actions.
        Args: root selects the host, lock is the lease or None for preview and operation is the receipt ID.
        How: Check the private directories, read the receipt and compare machine identity.
        Returns: The bound receipt. Invalid state or a host mismatch stops replay.
        """
        receipt = cls(root, lock, operation)
        private(receipt.state)
        private(receipt.directory)
        receipt.record = read_receipt(receipt.directory)
        if receipt.record.get('host') != machine_id(receipt.root):
            raise ValueError(f'Installer receipt belongs to another host: {operation}')
        return receipt

    def save(self) -> None:
        """Persist the current receipt.
        Why: Each stage needs a durable recovery boundary.
        Args: None.
        How: Use the leased atomic operation writer.
        Returns: None after publication. Preview cannot write.
        """
        write_operation(self.directory, RECORD, self.record, _lease(self.lock))

    def reload(self) -> None:
        """Refresh the receipt after child provisioning.
        Why: The parent must preserve changes recorded by the child.
        Args: None.
        How: Require the lease and reread the private journal.
        Returns: None after a successful read. Invalid state propagates.
        """
        _lease(self.lock)
        self.record = read_receipt(self.directory)

    def artifact(self, path: Path, value: Node | None, index: int) -> str | None:
        """Retain a regular file for restoration.
        Why: A changed source or damaged copy cannot support rollback.
        Args: path is the source, value is its observation and index is the zero-based capture position.
        How: Copy into the operation directory and verify both the source and saved bytes.
        Returns: The artifact basename or None for other nodes. A mismatch aborts capture.
        """
        if value is None or value['kind'] != 'file':
            return None
        name = f'{index}-{uuid4().hex}.before'
        target = self.directory / name
        durable_copy(path, target)
        if image(path) != value or not artifact_matches(target, value):
            raise RuntimeError(f'Installer input changed during capture: {path}')
        return name

    def capture(self, paths: Iterable[str], units: Iterable[str], tunables: Iterable[str], database: bool = False) -> Step:
        """Collect a stage baseline.
        Why: The installer must know the original state before writing.
        Args: paths lists relative files, units names services, tunables lists kernel paths and database selects SQL readback.
        How: Save distinct file images and inspect declared services, available controls and optional durability.
        Returns: A step inventory. Observation failures prevent the write.
        """
        files: dict[str, Change] = {}
        for name in sorted(set(paths)):
            path = host_path(self.root, name)
            before = image(path)
            files[name] = {'before': before, 'artifact': self.artifact(path, before, len(files))}
        return {'files': files, 'units': {name: {'before': unit_state(name)} for name in units},
                'kernel': {name: {'before': kernel_state(host_path(self.root, name))}
                           for name in tunables if host_path(self.root, name).is_file()},
                'database': {FLUSH_SETTING: {'before': database_state()}} if database else {}}

    def observe(self, step: Step) -> None:
        """Record the state after a stage.
        Why: Even a failed writer can leave changes requiring recovery.
        Args: step is the current baseline in the receipt.
        How: Read back each resource, sync file changes and save the updated journal.
        Returns: None on success. Incomplete observations raise an error.
        """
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
        _lease(self.lock)
        baseline = next((item['units']['mariadb.service']['before'] for item in self.record['steps']
                         if 'mariadb.service' in item['units']), None)
        record_sql = database and baseline == {'ActiveState': 'active'}
        step = self.capture(paths, units, tunables, database=record_sql)
        step['label'], step['packages'] = label, packages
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

    def finish(self) -> None:
        """Commit successful installation.
        Why: Uninstall uses only completed install receipts.
        Args: None.
        How: Capture package state and persist the installed status.
        Returns: None once the receipt is durable.
        """
        self.record['packages_after'] = package_state(self.root)
        self.record['state'] = 'installed'
        self.save()

    def recover(self, accept_packages: bool = False) -> bool:
        """Replay recorded changes or resume removal.
        Why: An interrupted operation must remain recoverable across retries.
        Args: accept_packages allows reviewed package drift after a clean dpkg audit.
        How: Check package ownership, restore eligible resources and retain unresolved problems.
        Returns: True for confirmed recovery. False leaves unfinished work visible.
        """
        _lease(self.lock)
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

    def outcome(self, success: str, problems: list[str]) -> bool:
        """Persist and report the replay result.
        Why: An incomplete recovery must block later installations.
        Args: success names the completed state and problems lists unresolved observations.
        How: Save success or recovery_required before printing diagnostic lines.
        Returns: True when no problems remain. Persistence errors propagate.
        """
        self.record['state'] = success if not problems else 'recovery_required'
        self.record['problems'] = problems
        self.save()
        for problem in problems:
            print(problem, file=sys.stderr)
        return not problems


def artifact_matches(path: Path, value: Mapping[str, object]) -> bool:
    """Check a saved regular file against its original.
    Why: The private copy has a different inode and may have different ownership.
    Args: path is the saved file and value is the recorded source image.
    How: Compare kind, digests, mode and nanosecond modification time.
    Returns: True only for a present, matching artifact.
    """
    saved = image(path)
    return saved is not None and all(saved.get(key) == value[key]
                                     for key in ('kind', 'sha256', 'mode', 'mtime_ns', 'xattrs_sha256'))


def _valid_observation(section: str, value: object) -> bool:
    """Recognize an observation for a specific resource.
    Why: Replay uses numeric ownership and service settings directly in host operations.
    Args: section identifies the resource type and value is one decoded observation.
    How: Check the shape used by the corresponding live reader and exclude boolean integers.
    Returns: True for a supported observation, including absent files.
    """
    if section in ('kernel', 'database'):
        return isinstance(value, str) and (section == 'kernel' or value in ('0', '1', '2', '3'))
    if value is None:
        return section in ('files', 'checkout')
    if not isinstance(value, dict):
        return False
    if section == 'units':
        return value.get('ActiveState') in ('active', 'inactive', 'failed') and isinstance(value.get('Id', ''), str)
    if section == 'checkout':
        return (type(value.get('device')) is int and type(value.get('inode')) is int
                and isinstance(value.get('tree'), str))
    if section != 'files' or any(type(value.get(field)) is not int for field in ('uid', 'gid')):
        return False
    if value.get('kind') == 'link':
        return isinstance(value.get('target'), str)
    if type(value.get('mode')) is not int:
        return False
    if value.get('kind') == 'directory':
        return type(value.get('device')) is int and type(value.get('inode')) is int
    return (value.get('kind') == 'file' and type(value.get('mtime_ns')) is int
            and all(isinstance(value.get(key), str) for key in ('sha256', 'xattrs_sha256')))


def _is_change(entry: object, section: str) -> TypeGuard[Change]:
    """Check one resource history before consuming its fields.
    Why: An absent after-image denotes interruption, while a missing baseline is invalid.
    Args: section names the inventory and entry contains decoded observations and artifact references.
    How: Require a baseline and check any recorded result and file references.
    Returns: True for a structurally valid change.
    """
    return (isinstance(entry, dict) and 'before' in entry
            and all(_valid_observation(section, entry[key]) for key in ('before', 'after') if key in entry)
            and all(entry.get(key) is None or isinstance(entry[key], str) for key in ('artifact', 'source')))


def _removal_changes(actions: list[object]) -> Changes:
    """Read the ordered resource triples in an uninstall receipt.
    Why: A malformed or duplicate action must not silently change the approved removal.
    Args: actions contains the reviewed section, name and change for each resource.
    How: Validate both observations and require a unique supported key.
    Returns: Changes keyed by resource or a validation error before replay.
    """
    changes: Changes = {}
    for action in actions:
        if not isinstance(action, list) or len(action) != 3:
            raise ValueError('Invalid uninstall action')
        section, name, entry = action
        if (not isinstance(name, str) or section not in (*RESOURCE_TYPES, 'checkout')
                or (section == 'checkout' and name != CHECKOUT) or (section == 'database' and name != FLUSH_SETTING)
                or not _is_change(entry, section) or 'after' not in entry or 'source' not in entry
                or (section, name) in changes):
            raise ValueError('Invalid uninstall resource')
        changes[section, name] = entry
    return changes


def _is_record(record: object) -> TypeGuard[InstallRecord]:
    """Check the version 1 installer receipt before selecting a recovery action.
    Why: Unknown or damaged records cannot authorize mutations or hide pending work.
    Args: record is the decoded journal or a new operation awaiting publication.
    How: Validate identity, state, package evidence, each stage and any removal actions.
    Returns: True for supported records. Malformed uninstall actions raise ValueError.
    """
    if (not isinstance(record, dict) or type(record.get('version')) is not int or record['version'] != 1
            or record.get('kind') not in ('install', 'uninstall') or not isinstance(record.get('host'), str)
            or not isinstance(record.get('steps'), list) or not isinstance(record.get('package_step'), bool)
            or not isinstance(record.get('packages_before'), dict)
            or not _valid_observation('checkout', record.get('checkout'))):
        return False
    finished = ('uninstalled',) if record['kind'] == 'uninstall' else ('installed', 'rolled_back')
    if record.get('state') not in ('running', 'recovery_required', *finished):
        return False
    for step in record['steps']:
        if (not isinstance(step, dict) or not isinstance(step.get('packages', False), bool)
                or not isinstance(step.get('files'), dict) or not isinstance(step.get('units'), dict)):
            return False
        for section in RESOURCE_TYPES:
            entries = step.get(section, {})
            if not isinstance(entries, dict) or any(
                    not isinstance(name, str) or not _is_change(entry, section)
                    or (section == 'database' and name != FLUSH_SETTING) for name, entry in entries.items()):
                return False
    if record['kind'] == 'uninstall':
        if (not isinstance(record.get('sources'), list) or not isinstance(record.get('removal'), list)
                or not all(isinstance(name, str) and OPERATION.fullmatch(name) for name in record['sources'])):
            return False
        _removal_changes(record['removal'])
    return True


def read_receipt(directory: Path) -> InstallRecord:
    """Read a private installer operation.
    Why: Only supported receipts can supply replay instructions.
    Args: directory is the expected operation directory.
    How: Check its privacy and file type, then validate the decoded version and inventory.
    Returns: The installation record. Missing or malformed receipts fail closed.
    """
    private(directory)
    path = directory / RECORD
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Missing safe installer receipt: {directory.name}')
    record: object = json.loads(path.read_text())
    if not _is_record(record):
        raise ValueError(f'Unknown installation receipt format: {directory.name}')
    return record


def receipts(state: Path) -> list[tuple[str, InstallRecord]]:
    """Enumerate installation history.
    Why: Uninstall must account for repeated installations in order.
    Args: state is the private recovery root.
    How: Read sorted operation directories and ignore unrelated entries.
    Returns: ID and receipt pairs, empty before initialization. Invalid records fail.
    """
    if not state.exists():
        return []
    private(state)
    return [(path.name, read_receipt(path)) for path in sorted(state.iterdir())
            if OPERATION.fullmatch(path.name)]


def pending(state: Path) -> list[str]:
    """Find unresolved installation operations.
    Why: New work must wait for recovery.
    Args: state locates the host recovery inventory.
    How: Filter ordered receipts to running and recovery-required states.
    Returns: Outstanding operation IDs in order.
    """
    return [name for name, record in receipts(state) if record['state'] in ('running', 'recovery_required')]


def changes_in(receipt: InstallReceipt, uninstalling: bool) -> Iterator[tuple[Key, Change]]:
    """Enumerate reversible changes in one receipt.
    Why: Package-owned PHP defaults and service state require special handling.
    Args: receipt supplies the stages and uninstalling selects permanent removal rules.
    How: Apply the legacy package rules and resolve private before-image basenames.
    Returns: Yield resource keys and changes. Ambiguous PHP state or unsafe artifacts stop replay.
    """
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


def collect(root: Path, history: Iterable[InstallReceipt], *, uninstalling: bool = False) -> tuple[Changes, Conflicts]:
    """Merge resource histories into reversible changes.
    Why: A gap between observations may represent an operator edit.
    Args: root selects the host, history is ordered and uninstalling selects removal policy.
    How: Preserve the first baseline and last result while checking incomplete writes and gaps.
    Returns: Changes and blocking reasons keyed by resource.
    """
    changes: Changes = {}
    conflicts: Conflicts = {}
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


def current_state(root: Path, key: Key) -> Observation:
    """Inspect one inventoried resource.
    Why: Recovery needs a fresh comparison against both recorded states.
    Args: root selects the host and key pairs a resource section with its name.
    How: Dispatch to the corresponding filesystem, service, kernel or database reader.
    Returns: The current observation or None for an absent node.
    """
    section, name = key
    if section == 'units':
        return unit_state(name)
    if section == 'database' and name == FLUSH_SETTING:
        return database_state()
    if section == 'checkout' and name == CHECKOUT:
        return checkout_signature(host_path(root, name))
    path = host_path(root, name)
    return image(path) if section == 'files' else kernel_state(path)


def _node(value: Observation) -> Node:
    """Require a structured observation for a resource operation.
    Why: A scalar kernel setting or an absent file has no node metadata.
    Args: value is a validated resource observation.
    How: Reject scalar and missing observations before reading fields.
    Returns: The recorded node or a validation error.
    """
    if not isinstance(value, dict):
        raise ValueError('Expected a recorded installer node')
    return value


def check_change(root: Path, key: Key, entry: Change) -> bool:
    """Check whether one recorded change can be reversed.
    Why: Replay must preserve intervening edits and reject damaged backups.
    Args: root selects the host, key names the resource and entry supplies both states and any artifact.
    How: Compare current state to both observations and verify the retained copy.
    Returns: True when restoration is needed. A conflict raises an error.
    """
    now = current_state(root, key)
    if now not in (entry['before'], entry['after']):
        raise RuntimeError(f'Current state differs from installer receipt: {key[1]}')
    if entry['source'] and not artifact_matches(Path(entry['source']), _node(entry['before'])):
        raise RuntimeError(f'Invalid before-image: {key[1]}')
    return now != entry['before']


def recover_package_policy(receipt: InstallReceipt) -> None:
    """Reconcile an interrupted package startup policy.
    Why: The temporary cache shim must not outlive its owning operation.
    Args: receipt identifies the package stage and maintenance lease.
    How: Delegate live package recovery to the bundled Valkey journal reader.
    Returns: None on success or when inapplicable. Unverified ownership stops recovery.
    """
    if receipt.root != Path('/') or not receipt.record.get('package_step'):
        return
    # Import here so the standalone runner can use the embedded package-policy reader.
    from valkey import recover_package_start_policy
    recover_policy: Callable[[str, str, MaintenanceLock], None] = recover_package_start_policy
    recover_policy('/usr/sbin/policy-rc.d', '/var/backups/lsctl/operations', _lease(receipt.lock))


def restore_node(path: Path, entry: Change) -> None:
    """Reverse a verified filesystem change.
    Why: The original file, link or directory must match its recorded state after rollback.
    Args: path is the confined target and entry holds its baseline and source.
    How: Restore or remove the node, sync its parent and compare the resulting image.
    Returns: None on a verified result. Missing originals and mismatches fail.
    """
    before = entry['before']
    current = image(path)
    if before is None:
        if current is None:
            return
        if current['kind'] == 'directory':
            path.rmdir()
        else:
            path.unlink()
    elif isinstance(before, str):
        raise ValueError(f'Invalid filesystem baseline: {path}')
    elif before['kind'] == 'file':
        source = entry['source']
        if not source:
            raise ValueError(f'Missing installer before-image: {path}')
        replace_file(source, path, (before['uid'], before['gid']))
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


def stop_new_units(root: Path, changes: Changes) -> None:
    """Stop services newly activated by the installer.
    Why: Timers can trigger jobs while unit files are being removed.
    Args: root selects the host and changes contains eligible resources.
    How: Recheck service activity and stop new timers before other new units.
    Returns: None after successful stops. Changed state blocks rollback.
    """
    units = {name: entry for (kind, name), entry in changes.items() if kind == 'units'}
    for name in sorted(units, key=lambda item: (not item.endswith('.timer'), item)):
        entry = units[name]
        if not check_change(root, ('units', name), entry):
            continue
        if _node(entry['before'])['ActiveState'] != 'active' and _node(entry['after'])['ActiveState'] == 'active':
            native('systemctl', 'stop', name)


def inactive_jobs(root: Path, changes: Changes) -> None:
    """Check for jobs still using managed unit definitions.
    Why: Removing a live background job can interrupt host maintenance.
    Args: root selects the host and changes identifies affected unit files.
    How: Query the managed jobs only on a live host.
    Returns: None if safe. An active affected job requires a later retry.
    """
    if root != Path('/'):
        return
    jobs = {'cp-cron.service', 'cp-cf-sync.service', 'ls-watcher.service', 'ls-autoupdate.service'}
    for name in sorted(jobs):
        if ('files', f'etc/systemd/system/{name}') in changes and unit_state(name)['ActiveState'] == 'active':
            raise RuntimeError(f'LeanStack job still running: {name}. Wait for it to finish and retry recovery.')


def restore_units(root: Path, changes: Changes) -> None:
    """Reinstate service activity after configuration restoration.
    Why: Previously active workloads must resume with valid configuration.
    Args: root selects the host and changes lists restored files and units.
    How: Refresh systemd as needed, validate changed Angie and PHP configuration and probe managed readiness.
    Returns: None on success. Failed commands or readiness checks stop recovery.
    """
    names = {before.get('Id') or name for (kind, name), entry in changes.items()
             if kind == 'units' and (before := _node(entry['before']))['ActiveState'] == 'active'}
    if any(name.startswith('etc/systemd/') or kind == 'units' for kind, name in changes):
        native('systemctl', 'daemon-reload')
    for name in sorted(names):
        php = re.fullmatch(r'php(\d+\.\d+)-fpm\.service', name)
        prefix = 'etc/angie/' if name == 'angie.service' else f'etc/php/{php[1]}/' if php else None
        configure = prefix and any(kind == 'files' and path.startswith(prefix) for kind, path in changes)
        if configure:
            command = f'php-fpm{php[1]}' if php else 'angie'
            native(command, '-t')
            native('systemctl', 'reload-or-restart', name)
        elif unit_state(name).get('ActiveState') != 'active':
            native('systemctl', 'start', name)
        if name == 'angie.service' and (root / 'etc/angie/http.d/00-leanstack-readiness.conf').is_file():
            ready = native('curl', '--fail', '--silent', '--noproxy', '*', '--max-time', '5',
                           'http://127.0.0.1:9089/__leanstack_ready')
            if ready != 'leanstack-angie-ready\n':
                raise RuntimeError('Restored Angie readiness failed verification')


def restore(root: Path, changes: Changes, conflicts: Conflicts) -> list[str]:
    """Restore a reconciled resource set.
    Why: Known conflicts must stop all writes and partial failures need a retry.
    Args: root selects the host, changes holds the inventory and conflicts records unsafe resources.
    How: Preflight every change, restore children first, restore settings and check service state.
    Returns: Unresolved problems, empty after successful restoration.
    """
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
                previous = eligible[key]['before']
                if not isinstance(previous, str):
                    raise ValueError(f'Invalid kernel baseline: {key[1]}')
                host_path(root, key[1]).write_text(previous + '\n')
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


def restore_database(root: Path, key: Key, entry: Change) -> None:
    """Restore the previous MariaDB durability mode.
    Why: Rollback must verify the live value after a global write.
    Args: root selects the host, key names the setting and entry supplies the original mode.
    How: Allow only the known setting and modes zero through three, then write and reread it.
    Returns: None after verification. Invalid or mismatched state fails.
    """
    value = entry['before']
    if key[1] != FLUSH_SETTING or value not in ('0', '1', '2', '3'):
        raise ValueError('Invalid recorded MariaDB setting')
    native('mariadb', '--protocol=socket', '--execute', f'SET GLOBAL {FLUSH_SETTING} = {value}')
    if current_state(root, key) != value:
        raise RuntimeError('Restored MariaDB setting failed verification')


def tenant_blockers(root: Path) -> list[str]:
    """Detect registered and orphaned tenants.
    Why: Removing host infrastructure would break remaining workloads.
    Args: root locates the registries and vhosts.
    How: Check WAL state, query immutable registries and scan for managed site markers.
    Returns: Blocking reasons, empty if none were found. Redirected registries fail.
    """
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


def dependent_configuration(root: Path, changes: Changes) -> list[str]:
    """Find unreviewed Angie dependencies.
    Why: Later workloads may rely on shared configuration slated for removal.
    Args: root locates Angie and changes lists proposed removals.
    How: Inspect additional server and include directives while allowing verified defaults and markers.
    Returns: One blocking reason per unreviewed configuration.
    """
    paths = {name for (kind, name) in changes if kind == 'files'}
    angie = paths & {'etc/angie/angie.conf', 'etc/angie/ssl/default.crt'}
    directories = ('etc/angie/http.d', 'etc/angie/site.d', 'etc/angie/sites-enabled') if angie else ()
    blockers = [str(path) for directory in directories for path in (root / directory).glob('*.conf')
                if path.relative_to(root).as_posix() not in paths and not angie_packaged_default(root, path)
                and not known_revision_marker(root, path)
                and re.search(r'(?m)^\s*(?:server|include)\s+', path.read_text(errors='replace'))]
    return [f'Unreviewed Angie workload may depend on this configuration: {path}' for path in blockers]


def angie_packaged_default(root: Path, path: Path) -> bool:
    """Identify an unchanged packaged Angie default.
    Why: The vendor example alone should not block uninstall.
    Args: root selects the live host and path identifies the candidate.
    How: Compare the exact default path and bytes with the dpkg conffile checksum.
    Returns: True only for a verified packaged file.
    """
    if root != Path('/') or path != root / 'etc/angie/http.d/default.conf' or path.is_symlink():
        return False
    output = native('dpkg-query', '-W', '-f=${Conffiles}', 'angie')
    checksum = hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()
    return any(line.split() == [str(path), checksum] for line in output.splitlines())


def known_revision_marker(root: Path, path: Path) -> bool:
    """Recognize the generated Angie revision marker.
    Why: Uninstall must distinguish the managed endpoint from another workload.
    Args: root selects the host and path identifies the candidate.
    How: Require the exact non-link path and parse it with the deployed marker reader.
    Returns: True for a recognized marker and False on invalid content.
    """
    if path != root / REVISION_MARKER or not path.is_file() or path.is_symlink():
        return False
    from tenant_config import GateError, read_angie_revision
    try:
        return read_angie_revision(root, path) is not None
    except (GateError, OSError, ValueError):
        return False


def add_generated_revision(root: Path, history: Iterable[InstallReceipt], changes: Changes) -> None:
    """Include a later managed revision in uninstall.
    Why: A marker created after installation is removable only with evidence of original absence.
    Args: root selects the host, history holds installation stages and changes is the mutable removal plan.
    How: Check the first baseline and add the current verified marker image.
    Returns: None. Pre-existing and unknown markers stay outside the added action.
    """
    baseline = next((step['files'][REVISION_MARKER] for receipt in history for step in receipt.record['steps']
                     if REVISION_MARKER in step['files']), None)
    path = root / REVISION_MARKER
    if baseline and baseline['before'] is None and known_revision_marker(root, path):
        changes['files', REVISION_MARKER] = {'before': None, 'after': image(path), 'source': None}


def retain_data(root: Path, changes: Changes, conflicts: Conflicts) -> list[str]:
    """Exclude persistent data and occupied directories from removal.
    Why: Uninstall must preserve state created after installation.
    Args: root selects the host and changes and conflicts are mutable plan inventories.
    How: Inspect descendants first and remove retained paths from both inventories.
    Returns: Sorted paths that the operator will retain.
    """
    retained = []
    for key in sorted(changes, key=lambda item: item[1].count('/'), reverse=True):
        section, name = key
        if section != 'files':
            continue
        entry = changes[key]
        path = host_path(root, name)
        keep = name.startswith(('var/lib/', 'var/log/', 'var/backups/'))
        if (entry['before'] is None and entry['after'] and _node(entry['after'])['kind'] == 'directory'
                and path.is_dir() and not path.is_symlink()):
            keep |= any(('files', child.relative_to(root).as_posix()) not in changes for child in path.iterdir())
        if keep:
            retained.append(name)
            changes.pop(key)
            conflicts.pop(key, None)
    return sorted(retained)


def uninstall_plan(root: Path, lock: MaintenanceLock | None) -> tuple[list[str], Changes, list[str], list[str]]:
    """Build a reviewable uninstall plan.
    Why: Applying removal requires agreement with the current host inventory.
    Args: root selects the host and lock is the lease or None for preview.
    How: Merge outstanding installs and check ownership, tenant blockers, packages and retained data.
    Returns: Source IDs, reversible changes, retained items and blocking problems.
    """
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


def apply_removal(receipt: InstallReceipt) -> bool:
    """Resume an approved uninstall operation.
    Why: Later workloads can invalidate an earlier review.
    Args: receipt carries the recorded removal actions.
    How: Recheck tenant dependencies, restore host resources and remove the checkout last.
    Returns: True on verified removal. False records problems for recovery.
    """
    _lease(receipt.lock)
    changes = _removal_changes(receipt.record['removal'])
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


def remove_checkout(receipt: InstallReceipt, entry: Change) -> None:
    """Withdraw and clean up an owned bootstrap checkout.
    Why: A retry must distinguish the staged tree from a replacement or mount.
    Args: receipt identifies the operation and entry holds the approved checkout identity.
    How: Rename the matching tree, verify its device and inode and refuse nested mounts before removal.
    Returns: None after cleanup or prior removal. Unexpected identities or mounts fail.
    """
    path = host_path(receipt.root, CHECKOUT)
    staged = path.with_name('.leanstack-remove-' + receipt.directory.name)
    if not os.path.lexists(staged) and check_change(receipt.root, ('checkout', CHECKOUT), entry):
        path.rename(staged)
        sync_directory(path.parent)
    if not os.path.lexists(staged):
        return
    value = staged.lstat()
    expected = _node(entry['after'])
    if not stat.S_ISDIR(value.st_mode) or (value.st_dev, value.st_ino) != (expected['device'], expected['inode']):
        raise RuntimeError(f'Uninstall checkout staging path changed: {staged}')
    # The directory identity survives an interrupted cleanup. Refuse any new mount below it.
    if any(str(staged) == item or item.startswith(str(staged) + '/') for item in mount_targets(receipt.root)):
        raise RuntimeError(f'Mounted filesystem under uninstall checkout: {staged}')
    shutil.rmtree(staged)
    sync_directory(path.parent)


def mount_targets(root: Path) -> list[str]:
    """Read mount targets for checkout removal.
    Why: Recursive cleanup must not cross a mount.
    Args: root locates the current process mount inventory.
    How: Read the mount point column from procfs.
    Returns: Mount paths, empty when the inventory is absent.
    """
    path = root / 'proc/self/mountinfo'
    if path.is_file():
        return [line.split()[4] for line in path.read_text().splitlines()]
    return []


def uninstall(root: Path, lock: MaintenanceLock | None, apply_id: str | None) -> int:
    """Preview or apply a reviewed uninstall.
    Why: A stale plan must not authorize removal.
    Args: root selects the host, lock is required for mutation and apply_id is the reviewed digest or None.
    How: Rebuild the plan, print a preview or persist matching actions before replay.
    Returns: Zero for preview or completion and one for incomplete removal. Blocked approval raises an error.
    """
    state = root / STATE
    if pending(state):
        raise RuntimeError('Installation recovery is pending. Complete it before uninstall.')
    sources, changes, retained, problems = uninstall_plan(root, lock)
    actions = [(section, name, change) for (section, name), change in sorted(changes.items())]
    plan_id = digest([machine_id(root), sources, actions, retained, problems])[:20]
    if apply_id is None:
        for section, name, entry in actions:
            if section == 'units':
                activity = _node(entry['before'])['ActiveState']
                print(f'Systemd {name} expected after uninstall: {activity}')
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
    receipt = InstallReceipt.create(root, _lease(lock), kind='uninstall', sources=sources,
                                    removal=[list(action) for action in actions])
    return 0 if apply_removal(receipt) else 1


@contextmanager
def installation(lock: MaintenanceLock | None) -> Iterator[InstallReceipt]:
    """Join a parent installation or own the full operation.
    Why: Only the owning process may commit or recover the combined stages.
    Args: lock is the acquired host lease, inherited for a joined operation.
    How: Validate a handoff or publish a runner and receipt, then finish or recover on failure.
    Returns: Yield the active receipt. Recovery preserves the original exception.
    """
    lock = _lease(lock)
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
    receipt = InstallReceipt.create(root, lock, kind='install', checkpoint=checkpoint, **bootstrap_metadata(root))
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


def _terminate(signum: int, frame: FrameType | None) -> NoReturn:
    """Interrupt the installer on termination.
    Why: The owning context must run its recovery path.
    Args: signum and frame are supplied by the signal dispatcher.
    How: Raise an interruption in the main thread.
    Returns: Never returns. Raises InterruptedError.
    """
    raise InterruptedError('Installation interrupted by SIGTERM')


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch the standalone recovery command.
    Why: Recovery must work without the installed CLI.
    Args: argv supplies command arguments or None for the process arguments.
    How: Check live root privileges, allow read-only preview and lease mutable operations.
    Returns: Zero for success, one for failure or an unmatched identity and 75 for contention.
    """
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
