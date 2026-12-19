"""Bounded configuration publication. This never restores packages or databases."""
import errno
import hashlib
import json
import os
from pathlib import Path
from contextlib import closing
from collections.abc import Callable, Iterable, Mapping, Sequence
import re
import signal
import shutil
import sqlite3
import stat
import subprocess
import tempfile
from typing import BinaryIO, Literal, TypedDict, TypeGuard

from backup import artifact_record, sync_directory, verify_backup
from db import backup as sqlite_backup
from maintenance import MaintenanceLock


class FileSignature(TypedDict):
    """File content, extended attributes and inode identity at capture time."""

    sha256: str
    xattrs_sha256: str
    mode: int
    uid: int
    gid: int
    mtime_ns: int
    ctime_ns: int
    device: int
    inode: int


class LinkSignature(TypedDict):
    """Link text and identity without following its destination."""

    kind: Literal["symlink"]
    target: str
    device: int
    inode: int
    uid: int
    gid: int
    mtime_ns: int
    ctime_ns: int


class OtherEntry(TypedDict):
    """Existing entry that cannot be claimed as a managed link."""

    kind: Literal["other"]


class FileChange(TypedDict):
    """Recoverable file generation persisted after staging the candidate."""

    path: str
    index: int
    before: FileSignature | None
    candidate: FileSignature
    owner: list[int]
    publish_attempted: bool


class LinkChange(TypedDict):
    """Link identities before publication and after confirmed creation."""

    path: str
    target: str
    before: LinkSignature | None
    created: LinkSignature | None
    create_attempted: bool


class CreatedDirectory(TypedDict):
    """Identity of a newly created parent eligible for empty-directory cleanup."""

    path: str
    device: int
    inode: int


class ConfigurationInventory(TypedDict):
    """Shared configuration receipt after historical link migration."""

    schema_version: int
    kind: str
    phase: str
    files: list[FileChange]
    links: list[LinkChange]
    new_directories: list[CreatedDirectory]


class NativeNode(TypedDict, total=False):
    """Fingerprint of a file, symlink or mask in systemd's lookup path."""

    kind: str
    target: str
    link: LinkSignature | OtherEntry | None
    file: FileSignature | None


class NativeBase(TypedDict):
    """Located base unit on which a packaged drop-in depends."""

    path: str
    node: NativeNode


class NativeInputs(TypedDict):
    """External systemd inputs checked again before publication and recovery."""

    bases: dict[str, NativeBase | None]
    dropins: dict[str, NativeNode]


class ManagerObservation(TypedDict):
    """Checked systemctl properties for the named units during one boot."""

    schema_version: int
    scope: str
    boot_id: str
    units: dict[str, dict[str, str]]


class KernelAttempt(TypedDict):
    """One recorded kernel setting write and its readback status."""

    key: str
    value: str
    purpose: str
    verified: bool


class _CacheWrite(TypedDict):
    value: int
    purpose: str
    acknowledged: bool


class CacheAttempt(_CacheWrite, total=False):
    """A memory write gains the verified field only after successful readback."""

    verified: bool


class ConfigurationRecord(ConfigurationInventory, total=False):
    """Additional fields used by the shared reader and native validation owner."""

    services: list[str]
    profiles_action: str
    rendered_validation: str
    profile_semantics: str
    runtime_before: dict[str, str] | int
    runtime_target: dict[str, str] | int
    runtime_attempts: list[KernelAttempt] | list[CacheAttempt]
    allow_cache_eviction: bool
    maxmemory_probe: int
    live_users_before: Mapping[str, Mapping[str, object] | None]
    live_admin_before: Mapping[str, object] | None
    limits_effect: str
    role: str
    runtime_scope: str
    mariadb_policy: dict[str, str | int | None]
    validation_scope: str
    error_type: str
    native_validation: str
    source_hashes: dict[str, str]
    manager_activation: str
    unit_directory: str
    unit_provenance: str
    unit_source_names: list[str]
    unit_owned_names: list[str]
    validated_units: list[str]
    deferred_units: dict[str, str]
    native_inputs: NativeInputs
    native_search_paths: list[str]
    manager_before_publication: ManagerObservation
    manager_observations: list[ManagerObservation]
    source_publication: str
    unchanged_files: dict[str, FileSignature | None]


class UpgradeInventory(TypedDict):
    """Required binding of a host upgrade to its backup and recovery boundary."""

    schema_version: int
    kind: str
    phase: str
    backup: str
    context: dict[str, object]


class UpgradeRecord(UpgradeInventory, total=False):
    """Configuration transaction directories registered by this upgrade."""

    command_scope: str
    nightly_parent: int
    configurations: list[str]


def _is_upgrade_record(value: object) -> TypeGuard[UpgradeRecord]:
    """Check the upgrade envelope before dereferencing a backup or child transaction.
    Why: A malformed receipt cannot establish the recovery boundary.
    Args: value is the decoded private upgrade record.
    How: Check the exact version, required fields and absolute configuration paths.
    Returns: True for a supported envelope. The recovery classifier owns the inner context.
    """
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1 or value.get("kind") != "upgrade"
            or not isinstance(value.get("phase"), str) or not isinstance(value.get("context"), dict)
            or not isinstance(value.get("backup"), str) or not Path(value["backup"]).is_absolute()):
        return False
    children = value.get("configurations", [])
    return isinstance(children, list) and all(isinstance(path, str) and Path(path).is_absolute() for path in children)


def _is_file_signature(value: object) -> TypeGuard[FileSignature]:
    """Recognize the file identity stored by all supported journal versions.
    Why: Replay uses content, ownership and inode observations to detect intervening edits.
    Args: value is a decoded file signature.
    How: Require both SHA-256 digests and exact integer metadata, including nanosecond timestamps.
    Returns: True for a complete file signature.
    """
    return (isinstance(value, dict)
            and all(isinstance(value.get(key), str) and re.fullmatch(r'[0-9a-f]{64}', value[key])
                    for key in ('sha256', 'xattrs_sha256'))
            and all(type(value.get(key)) is int for key in ('mode', 'uid', 'gid', 'mtime_ns', 'ctime_ns', 'device', 'inode')))


def _is_link_signature(value: object) -> TypeGuard[LinkSignature]:
    """Check the captured identity of a symlink without resolving its target.
    Why: Rollback may withdraw only a link whose complete identity still matches.
    Args: value is a decoded link observation.
    How: Require link text and exact integer metadata for the recorded inode.
    Returns: True for an identified symlink.
    """
    return (isinstance(value, dict) and value.get('kind') == 'symlink' and isinstance(value.get('target'), str)
            and '\0' not in value['target']
            and all(type(value.get(key)) is int for key in ('device', 'inode', 'uid', 'gid', 'mtime_ns', 'ctime_ns')))


def _is_configuration_record(value: object) -> TypeGuard[ConfigurationRecord]:
    """Check the inventories used by shared file and link replay.
    Why: Malformed ownership and publication flags cannot authorize rollback.
    Args: value is the decoded receipt after normalization of historical link entries.
    How: Check required collections, file indexes, signatures, owner pairs and directory identities.
    Returns: True for a typed inventory. Path confinement and link ownership receive separate checks.
    """
    if (not isinstance(value, dict) or not isinstance(value.get('phase'), str)
            or not all(isinstance(value.get(key), list) for key in ('files', 'links', 'new_directories'))
            or any(not isinstance(value[key], str) for key in (
                'role', 'runtime_scope', 'validation_scope', 'error_type', 'native_validation') if key in value)):
        return False
    for index, entry in enumerate(value['files']):
        if (not isinstance(entry, dict) or type(entry.get('index')) is not int or entry['index'] != index
                or not isinstance(entry.get('path'), str) or type(entry.get('publish_attempted')) is not bool
                or not _is_file_signature(entry.get('candidate')) or 'before' not in entry
                or (entry['before'] is not None and not _is_file_signature(entry['before']))):
            return False
        owner = entry.get('owner')
        if not isinstance(owner, list) or len(owner) != 2 or not all(type(part) is int and part >= 0 for part in owner):
            return False
    for link in value['links']:
        if (not isinstance(link, dict) or not all(isinstance(link.get(key), str) for key in ('path', 'target'))
                or type(link.get('create_attempted')) is not bool
                or not all(key in link and (link[key] is None or _is_link_signature(link[key])) for key in ('before', 'created'))):
            return False
    for directory in value['new_directories']:
        if (not isinstance(directory, dict) or not isinstance(directory.get('path'), str)
                or not Path(directory['path']).is_absolute()
                or not all(type(directory.get(key)) is int for key in ('device', 'inode'))):
            return False
    unchanged = value.get('unchanged_files', {})
    return isinstance(unchanged, dict) and all(before is None or _is_file_signature(before) for before in unchanged.values())


def require_lock(lock: MaintenanceLock) -> None:
    """Assert exclusive maintenance ownership.
    Why: Every replay or mutation needs the live host lease.
    Args: lock is the caller's acquired lease.
    How: Use the same descriptor and flock validation as child handoff.
    Returns: None on success. Invalid ownership stops the operation.
    """
    lock.require_held()


def signature(path: Path | str) -> FileSignature | None:
    """Capture the current identity of a managed file.
    Why: Publication and rollback must detect operator edits.
    Args: path names the managed file or an absent target.
    How: Check the inode type and hash content and extended attributes alongside stat metadata.
    Returns: A file signature or None for absence. Unsupported entries and read errors propagate.
    """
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


def link_signature(path: Path | str) -> LinkSignature | OtherEntry | None:
    """Record a link without following its target.
    Why: Rollback must distinguish existing files from links created by this operation.
    Args: path names a possible link.
    How: Read the link text between two matching inode observations.
    Returns: A link signature, an other-entry marker or None for absence. Changed links raise an error.
    """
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


def content_metadata(value: Mapping[str, object] | None) -> dict[str, object]:
    """Select the metadata that must survive atomic replacement.
    Why: The replacement uses a new inode and timestamps.
    Args: value is the observed or expected file signature.
    How: Select content, extended attributes, mode and ownership.
    Returns: The comparable fields. Missing signatures or fields raise an error.
    """
    if value is None:
        raise RuntimeError('Missing managed configuration signature')
    return {name: value[name] for name in ('sha256', 'xattrs_sha256', 'mode', 'uid', 'gid')}


def replace_file(source: Path | str, target: Path | str, owner: Sequence[int]) -> None:
    """Atomically replace one file with its recorded metadata.
    Why: A failed copy must not expose partial configuration.
    Args: source holds verified bytes, target names the destination and owner is a UID and GID pair.
    How: Copy into destination-local scratch, reconcile metadata, sync the file, rename and sync the parent.
    Returns: None. Errors propagate and temporary files are removed.
    """
    target = Path(target)
    descriptor, temporary = tempfile.mkstemp(prefix='.ls-config-', dir=target.parent)
    os.close(descriptor)
    try:
        uid, gid = owner
        os.chown(temporary, uid, gid)
        shutil.copy2(source, temporary)
        for name in set(os.listxattr(temporary)) - set(os.listxattr(source)):
            os.removexattr(temporary, name)
        with open(temporary, 'rb') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        sync_directory(target.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_private_file(path: Path, limit: int) -> bytes:
    """Read a bounded operator-owned file through protected directory descriptors.
    Why: Recovery and site policy must reject path substitutions and oversized inputs.
    Args: path identifies a regular private file and limit is its maximum byte length.
    How: Pin each directory, verify ownership and modes, refuse links and read at most one byte beyond the limit.
    Returns: The checked bytes. Missing paths, unsafe metadata or excess data raise OSError or ValueError.
    """
    if limit <= 0:
        raise ValueError("Private file size limit must be positive")
    path = path.absolute()
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", directory_flags)
    try:
        for part in path.parts[1:-1]:
            if part == "..":
                raise ValueError("Private configuration path cannot traverse a parent directory")
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not sticky_root):
                raise ValueError("Private configuration has an untrusted parent directory")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > limit):
                raise ValueError("Expected a private operator-owned regular file within the configured size limit")
            raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Private configuration exceeds size limit")
    finally:
        os.close(directory)
    return raw


def write_operation(directory: Path | str, name: str, record: Mapping[str, object], lock: MaintenanceLock) -> None:
    """Durably publish one private recovery receipt.
    Why: A later process must see a complete phase before taking the next action.
    Args: directory is the private journal root, name is a basename, record holds JSON fields and lock is held.
    How: Validate ownership, sync a temporary JSON file, replace the named receipt and sync the directory.
    Returns: None after publication. Invalid paths, lease errors and write failures propagate.
    """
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
            json.dump(record if isinstance(record, dict) else dict(record), stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / name)
        sync_directory(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class RecoveryRequired(RuntimeError):
    pass


def capture_code_state(source_dir: Path | str, paths: Iterable[Path | str]) -> dict[str, object]:
    """Capture the source revision and registered control payload.
    Why: Automatic replay requires the original code and matching installed files.
    Args: source_dir identifies the Git checkout and paths enumerates its installed payload.
    How: Read revision and tracked status, then hash each existing regular file and record missing paths.
    Returns: The source and file identities. An unknown revision or empty inventory refuses recovery.
    """
    source_dir = str(Path(source_dir).resolve())
    revision = subprocess.run(['git', '-C', source_dir, 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, timeout=10)
    status = subprocess.run(['git', '-C', source_dir, 'status', '--porcelain', '--untracked-files=no'],
                            capture_output=True, text=True, timeout=10)
    if revision.returncode or status.returncode or not re.fullmatch(r'[0-9a-f]{40,64}', revision.stdout.strip()):
        raise RecoveryRequired('Source identity cannot be verified')
    files: dict[str, dict[str, object] | None] = {}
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
    return {'source_dir': str(source_dir), 'revision': revision.stdout.strip(),
            'tracked_source_clean': not status.stdout.strip(), 'files': files}


def prepare_recovery_context(source_dir: Path | str, paths: Iterable[Path | str]) -> dict[str, object]:
    """Start a versioned record of the recovery boundary.
    Why: Later code must distinguish file changes from package or database mutations.
    Args: source_dir names the checkout and paths enumerates the installed payload.
    How: Capture file and Git state before setting both irreversible-change flags to false.
    Returns: The initial recovery context. Identity and filesystem failures propagate.
    """
    return {'schema_version': 1, 'code_before': capture_code_state(source_dir, paths),
            'package_changes_started': False, 'database_format_changed': False}


def classify_recovery(context: object) -> str:
    """Determine the recovery scope supported by recorded and current state.
    Why: Code drift or irreversible changes can prevent a bounded control restore.
    Args: context is the decoded recovery boundary from a private receipt.
    How: Validate flags and source fields, recapture the payload and compare the original clean revision.
    Returns: The recovery classification. Unknown or unreadable state selects a conservative outcome.
    """
    if not isinstance(context, dict) or type(context.get('schema_version')) is not int or context['schema_version'] != 1 or not all(key in context for key in
            ('code_before', 'package_changes_started', 'database_format_changed')):
        return 'recovery_required'
    if (context['package_changes_started'] is not False or context['database_format_changed'] is not False
            or context.get('untracked_mutations_started', False) is not False):
        return 'external_recovery_required'
    before = context['code_before']
    if (not isinstance(before, dict) or not isinstance(before.get('source_dir'), str)
            or not isinstance(before.get('files'), dict) or not all(isinstance(name, str) for name in before['files'])):
        return 'code_recovery_required'
    try:
        current = capture_code_state(before['source_dir'], before['files'])
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        return 'code_recovery_required'
    if before.get('tracked_source_clean') is not True or current != before:
        return 'code_recovery_required'
    return 'bounded_control_recovery'


class UpgradeOperation:
    """Persist the backup identity and conservative recovery boundary before work."""
    directory: Path
    lock: MaintenanceLock
    record: UpgradeRecord

    @classmethod
    def create(cls, directory: Path | str, lock: MaintenanceLock, backup: Path | str, source: Path | str, paths: Iterable[Path | str]) -> "UpgradeOperation":
        """Bind a verified backup and source observation to a new upgrade.
        Why: The upgrade must record its recovery boundary before mutating the host.
        Args: directory is a new receipt root, lock is held, backup is the snapshot, source is its checkout and paths enumerates payload files.
        How: Verify the backup, capture the available code identity and sync the initial receipt and parent.
        Returns: The owned operation. Unverifiable code is recorded. Directory, backup and journal failures propagate.
        """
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
    def load(cls, directory: Path | str, lock: MaintenanceLock) -> "UpgradeOperation":
        """Reopen a recorded upgrade under maintenance ownership.
        Why: A retry must use its existing backup and recovery boundaries.
        Args: directory identifies the operation and lock is the current lease.
        How: Check private ownership, validate the versioned envelope and verify its backup.
        Returns: The recovered operation. Malformed, inaccessible or unverifiable inputs are refused.
        """
        require_lock(lock)
        operation = cls()
        operation.directory = Path(directory).resolve()
        operation.lock = lock
        for path in (operation.directory, operation.directory / 'upgrade.json'):
            metadata = path.lstat()
            expected = stat.S_ISDIR if path == operation.directory else stat.S_ISREG
            if not expected(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
                raise ValueError('Upgrade record must be private and owned by the recovery user')
        record: object = json.loads((operation.directory / 'upgrade.json').read_bytes())
        if not _is_upgrade_record(record):
            raise ValueError('Unsupported upgrade record')
        operation.record = record
        verify_backup(operation.record['backup'])
        return operation

    def mark(self, phase: str, **flags: bool) -> None:
        """Advance the upgrade phase and its irreversible-change flags.
        Why: A failed journal write must not advance in-memory state.
        Args: phase names the next step and flags contains only supported flags set to true.
        How: Copy the current record, merge monotonic flags and persist before replacing in-memory state.
        Returns: None. Invalid flags and persistence failures propagate.
        """
        for name, value in flags.items():
            if name not in ('package_changes_started', 'database_format_changed', 'untracked_mutations_started') or value is not True:
                raise ValueError('Recovery flags can only advance to true')
        record: UpgradeRecord = {**self.record, 'phase': phase, 'context': {**self.record['context'], **flags}}
        write_operation(self.directory, 'upgrade.json', record, self.lock)
        self.record = record

    def add_configuration(self, directory: Path | str) -> None:
        """Register a child configuration transaction.
        Why: Recovery must use transactions belonging to this upgrade.
        Args: directory names the proposed child operation.
        How: Resolve the directory, require its parent to match and persist the updated list.
        Returns: None. A foreign directory or failed write raises an error.
        """
        directory = Path(directory).resolve()
        if directory.parent != self.directory:
            raise ValueError('Configuration transaction must belong to its upgrade operation')
        record: UpgradeRecord = {**self.record, 'configurations': [*self.record.get('configurations', []), str(directory)]}
        write_operation(self.directory, 'upgrade.json', record, self.lock)
        self.record = record


def validate_angie_candidates(directory: Path | str, candidates: Mapping[str, str], operation: Path | str, timeout: float = 30, *, includes: Iterable[Path | str] = ()) -> subprocess.CompletedProcess[str]:
    """Validate Angie candidates and their required include paths.
    Why: A valid main file may omit a required tenant configuration.
    Args: directory is the Angie root, candidates maps targets to staged files, operation owns scratch, timeout is seconds and includes lists required paths.
    How: Use the native private view and inspect the include dump when paths are required.
    Returns: The validator status with bounded output. Missing tools, setup failures and timeouts propagate.
    """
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


def _angie_includes(stream: BinaryIO, expected: set[Path]) -> bool:
    """Check that Angie loaded each expected include.
    Why: A missing include can leave a tenant's proposed policy inactive.
    Args: stream contains the configuration dump and expected is a caller-owned set of resolved paths.
    How: Read bounded line fragments and discard each observed include from the set.
    Returns: True when every required path was found. Consumes the stream until success or EOF.
    """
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


def validate_mariadb_candidates(directory: Path | str, candidates: Mapping[str, str], operation: Path | str) -> subprocess.CompletedProcess[str]:
    """Validate the proposed MariaDB configuration.
    Why: MariaDB may report invalid options in diagnostics regardless of exit status.
    Args: directory names the MariaDB configuration root, candidates maps targets to staged files and operation owns scratch.
    How: Run the server help parser in the staged view and inspect its diagnostic tail.
    Returns: The native result. Missing tools or reported configuration errors raise an error.
    """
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


def validate_php_candidates(directory: Path | str, version: str, candidates: Mapping[str, str], operation: Path | str) -> subprocess.CompletedProcess[str]:
    """Check staged PHP settings with the selected CLI and FPM.
    Why: Syntax, startup diagnostics and the selected configuration must all be checked.
    Args: directory is the PHP root, version selects the runtime, candidates maps targets to files and operation owns scratch.
    How: Parse candidate INI files and run each installed SAPI in a private configuration view.
    Returns: The first nonzero result or the final successful result. Unexpected diagnostics raise an error.
    """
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


def validate_native_candidates(directory: Path | str, candidates: Mapping[str, str], operation: Path | str, command: Sequence[str], timeout: float = 30, *, confirm_stdout: Callable[[BinaryIO], bool] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a native parser in a private configuration view.
    Why: Validation must follow real include paths while preserving the active configuration.
    Args: directory is the active root, candidates maps targets to staged files, operation owns scratch, command is parser argv, timeout is seconds and confirm_stdout optionally checks captured output.
    How: Overlay a staged copy in a private mount namespace and terminate the process group on interruption.
    Returns: Parser status and at most 8192 bytes per output tail before decoding. Setup and timeout errors propagate.
    """
    directory = Path(directory).resolve()
    if Path(operation).resolve().is_relative_to(directory):
        raise ValueError('Candidate operation must be outside the active configuration tree')
    unshare, mount = shutil.which('unshare'), shutil.which('mount')
    if not unshare or not mount:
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
        command = [unshare, '--mount', '--propagation', 'private', '/bin/sh', '-c', script,
                   'leanstack-config-check', str(view), str(directory), mount, *command]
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
                return subprocess.CompletedProcess(command, process.returncode, streams[0], streams[1])


def sqlite_details(path: Path | str) -> str:
    """Verify a control database and identify its schema.
    Why: Recovery must preserve the registered control schema and foreign keys.
    Args: path names an existing SQLite snapshot or live control file.
    How: Open read-only, check integrity and required columns, then hash ordered schema rows.
    Returns: The schema SHA-256. Integrity, schema and SQLite failures propagate.
    """
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=0)) as connection:
        if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or connection.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('Control database integrity verification failed')
        schema = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
        columns = {row[1] for row in connection.execute('PRAGMA table_info(sites)')}
        if not {'domain', 'db_name'}.issubset(columns):
            raise RuntimeError('Snapshot lacks the registered control database schema')
        return hashlib.sha256(json.dumps(schema).encode()).hexdigest()


def restore_control_database(backup_directory: Path | str, artifact: str, destination: Path | str, operation_directory: Path | str, context: Mapping[str, object], lock: MaintenanceLock, timeout_seconds: float = 5.0) -> dict[str, object]:
    """Restore one verified compatible control database.
    Why: A failed replacement must retain the original snapshot and journal policy.
    Args: backup_directory contains artifact, destination is the registered database, operation_directory owns receipts, context binds the source, lock is held and timeout_seconds bounds SQLite waits.
    How: Verify mappings, snapshot both sides, quiesce SQLite, replace the file and check the restored schema and journal mode.
    Returns: The completed receipt. Failures record the replacement boundary and may require operator recovery.
    """
    require_lock(lock)
    classification = classify_recovery(context)
    if classification != 'bounded_control_recovery':
        raise RecoveryRequired('Automatic control restore refused: ' + classification)
    backup_directory, destination = Path(backup_directory).resolve(), Path(destination).resolve(strict=True)
    manifest = verify_backup(backup_directory)
    before_code = context.get('code_before')
    if not isinstance(before_code, dict) or manifest.get('source_revision') != before_code.get('revision'):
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
    record: dict[str, object] = {'schema_version': 1, 'kind': 'control_database_restore', 'phase': 'prepared',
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


def _valid_link_target(path: Path, target: object) -> bool:
    """Recognize supported sibling and systemd enablement link targets.
    Why: A managed alias must stay within its declared installation layout.
    Args: path is the link name and target is its proposed relative text.
    How: Check for a plain basename or the matching unit in its supported wants directory.
    Returns: True for an allowed link form.
    """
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
    def __init__(self, directory: Path | str, lock: MaintenanceLock) -> None:
        """Create a private configuration transaction.
        Why: Staged files and rollback evidence need a unique operation directory.
        Args: directory names a new child directory and lock is held.
        How: Create the private directory and durably publish its empty staging journal.
        Returns: None. Existing paths or journal failures abort creation.
        """
        require_lock(lock)
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, exist_ok=False)
        self.lock = lock
        self.record: ConfigurationRecord = {'schema_version': 1, 'kind': 'configuration', 'phase': 'staging',
                       'files': [], 'links': [], 'new_directories': []}
        self._write_record()
        sync_directory(self.directory.parent)

    @classmethod
    def load(cls, directory: Path | str, lock: MaintenanceLock) -> "ConfigTransaction":
        """Reopen a historical or current configuration journal.
        Why: Interrupted publication needs the original file and link identities.
        Args: directory names the operation and lock is the held maintenance lease.
        How: Check private paths, normalize historical links, validate inventory types and confine targets.
        Returns: The loaded transaction. Invalid inputs are rejected before replay.
        """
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
        decoded: object = json.loads(record_path.read_bytes())
        if (not isinstance(decoded, dict) or type(decoded.get('schema_version')) is not int
                or decoded['schema_version'] not in (1, 2, 3)
                or (decoded['schema_version'] == 3 and decoded.get('role') != 'systemd-files')
                or decoded.get('kind') != 'configuration'):
            raise ValueError('Unsupported configuration operation record')
        if not decoded.get('links') and (decoded.get('aliases') or decoded.get('known_links')):
            # Earlier payload callers kept an equivalent journal outside the shared API.
            aliases, known = decoded.get('aliases', []), decoded.get('known_links', {})
            if (not isinstance(aliases, list) or not all(isinstance(alias, dict) for alias in aliases)
                    or not isinstance(known, dict) or not all(_is_link_signature(sig) for sig in known.values())):
                raise ValueError('Invalid historical link inventory')
            decoded['links'] = [dict(entry, before=None) for entry in aliases]
            decoded['schema_version'] = 2
            decoded['links'] += [dict(path=path, target=Path(before['target']).name,
                before=before, create_attempted=False, created=None)
                for path,before in known.items()]
        if decoded['schema_version'] in (2, 3) and 'links' not in decoded:
            raise ValueError('Linked operation is missing its inventory')
        decoded.setdefault('links', [])
        if not _is_configuration_record(decoded):
            raise ValueError('Invalid managed configuration inventory or artifact index')
        transaction.record = decoded
        for entry in transaction.record['files']:
            path = Path(entry['path'])
            if not path.is_absolute() or path.resolve() != path or path.is_relative_to(transaction.directory):
                raise ValueError('Invalid managed configuration path or artifact index')
        transaction._validate_links()
        return transaction

    def _validate_links(self) -> None:
        """Verify managed link ownership and path relationships.
        Why: Rollback may remove only links created by this transaction.
        Args: None.
        How: Check target layout, ancestry, identity and creation flags across all staged paths.
        Returns: None for a valid inventory. Invalid or conflicting records raise ValueError.
        """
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
                for name, value in (('before', entry['before']), ('created', entry['created'])):
                    if value is None:
                        continue
                    if (not _is_link_signature(value)
                            or (name == 'created' and value['target'] != target)
                            or os.path.normpath(path.parent / value['target']) != os.path.normpath(path.parent / target)):
                        raise ValueError('Invalid recorded link identity')
                if entry['before'] is not None and entry['create_attempted']:
                    raise ValueError('Existing links cannot be claimed created')
                if entry['created'] is not None and (not entry['create_attempted'] or entry['created']['uid'] != os.geteuid()):
                    raise ValueError('Invalid recorded link ownership')
            except (KeyError, TypeError):
                raise ValueError('Invalid recorded link entry') from None

    def publication_attempted(self) -> bool:
        """Determine whether a file or link may have reached the host.
        Why: An interrupted publication can need rollback even without a success receipt.
        Args: None.
        How: Inspect recorded publication and link creation attempts.
        Returns: True when at least one attempt was recorded.
        """
        return (any(entry['publish_attempted'] for entry in self.record['files'])
                or any(entry['create_attempted'] for entry in self.record.get('links', [])))

    def stage_link(self, path: Path | str, target: str, *, before: LinkSignature | None) -> None:
        """Stage one managed alias or enablement link.
        Why: The journal must distinguish operator-owned and newly created links.
        Args: path names the link, target is the proposed text and before is its expected identity or absence.
        How: Check phase, path and ownership, then record intent under the lease.
        Returns: None. Invalid, conflicting or changed entries abort staging.
        """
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
        if current != before or (current is not None and (current['kind'] != 'symlink'
                or os.path.normpath(path.parent / current['target']) != os.path.normpath(path.parent / target))):
            raise ValueError('Unknown or changed link requires operator reconciliation')
        if self.record['schema_version'] != 3:
            self.record['schema_version'] = 2
        self.record['links'].append({'path': str(path), 'target': target, 'before': before,
                                     'create_attempted': False, 'created': None})
        self._validate_links()
        self.record['phase'] = 'staging'
        self._write_record()

    def _prepare_parent(self, target: Path) -> None:
        """Create and record missing parent directories for a target.
        Why: Rollback can remove an empty parent only when its identity matches.
        Args: target is the absolute file or link to publish.
        How: Create missing ancestors in order, journal each new inode and sync its parent.
        Returns: None. Creation and persistence failures stop publication.
        """
        missing = []
        parent = target.parent
        while not parent.exists():
            missing.append(str(parent))
            parent = parent.parent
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

    def _write_record(self) -> None:
        """Publish the current configuration journal.
        Why: Every external change needs a durable record of its phase.
        Args: None.
        How: Write the operation record using the common private writer under the lease.
        Returns: None. Write and ownership errors propagate.
        """
        write_operation(self.directory, 'operation.json', self.record, self.lock)

    def stage(self, path: str | Path, content: str | bytes, mode: int | None = None, owner: tuple[int, int] | None = None, read_uid: int | None = None) -> None:
        """Stage file bytes and capture their original metadata.
        Why: Rollback requires a checked original and a privately staged candidate.
        Args: path is the target, content supplies new bytes, mode and owner optionally override metadata and read_uid optionally requires a key-reader ACL.
        How: Capture the original once, write and sync the candidate, apply metadata and journal its signature.
        Returns: None. Invalid paths, changes during capture and metadata failures abort staging.
        """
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
            if before is not None:
                original = self.directory / f'{index}.before'
                shutil.copy2(path, original)
                captured = signature(original)
                if signature(path) != before or captured is None or captured['sha256'] != before['sha256']:
                    raise RuntimeError('Configuration changed while capturing its prior state')
                with open(original, 'rb') as stream:
                    os.fsync(stream.fileno())
        else:
            before, index = entry['before'], entry['index']
        candidate = self.directory / f'{index}.candidate'
        if before is not None:
            shutil.copy2(self.directory / f'{index}.before', candidate)
        with open(candidate, 'wb') as stream:
            stream.write(content.encode('utf-8') if isinstance(content, str) else content)
            stream.flush()
            os.fsync(stream.fileno())
        candidate.chmod(mode if mode is not None else (before['mode'] if before else 0o644))
        ownership = list(owner) if owner is not None else ([before['uid'], before['gid']] if before else [os.geteuid(), os.getegid()])
        if read_uid is not None:
            from angie_tls import worker_key_access
            if not worker_key_access(candidate, read_uid, apply=True):
                raise RuntimeError("Candidate fallback key ACL verification failed")
        with open(candidate, 'rb') as stream:
            os.fsync(stream.fileno())
        staged = signature(candidate)
        if staged is None:
            raise RuntimeError('Staged configuration disappeared')
        if entry is None:
            self.record['files'].append({'path': str(path), 'index': index, 'before': before, 'candidate': staged,
                                         'owner': ownership, 'publish_attempted': False})
        else:
            entry['candidate'], entry['owner'] = staged, ownership
        self.record['phase'] = 'staging'
        self._write_record()

    def validate(self, validator: Callable[[dict[str, str]], bool]) -> None:
        """Validate all staged configuration candidates.
        Why: Publication requires an affirmative result for this generation.
        Args: validator receives a map from target paths to staged files.
        How: Invoke the callback under the lease and persist success or failure.
        Returns: None on success. A negative result or exception prevents publication.
        """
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

    def publish(self) -> None:
        """Install the validated configuration generation.
        Why: Files and aliases must still match their recorded preimages.
        Args: None.
        How: Verify the inventories, persist each attempt and replace or create its target with identity checks.
        Returns: None after publication. Failures persist the failed phase and retain recovery artifacts.
        """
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
            for file_change in self.record['files']:
                target = Path(file_change['path'])
                candidate = self.directory / f'{file_change["index"]}.candidate'
                if signature(target) != file_change['before'] or signature(candidate) != file_change['candidate']:
                    raise RuntimeError('Configuration or candidate changed after validation')
                file_change['publish_attempted'] = True
                self.record['phase'] = 'publishing'
                self._write_record()
                self._prepare_parent(target)
                replace_file(candidate, target, file_change['owner'])
                expected = dict(file_change['candidate'], uid=file_change['owner'][0], gid=file_change['owner'][1])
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
                if (created is None or created['kind'] != 'symlink'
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

    def publish_checked(self, validate_restored: Callable[[], bool], check_services: Callable[[], bool], *, rollback_on_activation_failure: bool = True) -> None:
        """Publish a generation and confirm activation.
        Why: A failed activation can require rollback before the next retry.
        Args: validate_restored checks the restored configuration, check_services confirms activation and rollback_on_activation_failure selects whether to attempt reversal.
        How: Publish, verify services and use the recorded preimages on a recoverable failure.
        Returns: None on activation. Failures propagate and uncertain rollback raises RecoveryRequired.
        """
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

    def _verify_native_scope(self) -> None:
        """Check the recorded systemd scope when native validation applies.
        Why: File replay depends on the original unit search and ownership boundary.
        Args: None.
        How: Delegate unit-specific provenance and namespace checks to the deployment owner.
        Returns: None. Invalid native records raise an error.
        """
        if (self.record.get('schema_version') == 3 or self.record.get('native_validation') == 'selected-verified'
                or any(key in self.record for key in ('native_inputs', 'native_search_paths', 'unit_directory',
                                                      'unit_provenance', 'unit_source_names', 'unit_owned_names'))):
            from deployment import verify_unit_record
            # Deployment owns the v3 namespace and returns true only after checking its native inputs.
            if not verify_unit_record(self.record):
                raise RuntimeError('Native unit scope could not be verified')

    def _rollback_link_owned(self, entry: LinkChange) -> bool:
        """Establish whether rollback owns a currently present link.
        Why: A different link at the same name may belong to the operator.
        Args: entry is one validated link journal entry.
        How: Read its current identity and compare it with original or recorded creation metadata.
        Returns: True only for a present managed creation. Changed links raise an error.
        """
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

    def _rollback_original(self, entry: FileChange) -> str | None:
        """Identify the verified prior file for rollback.
        Why: Recovery must preserve operator changes and refuse corrupt backups.
        Args: entry describes one staged file and its original and candidate signatures.
        How: Check target confinement and content, then verify the retained preimage.
        Returns: The verified original path or None for original absence. Conflicts raise an error.
        """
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
        before = entry['before']
        if (captured is None or captured['sha256'] != before['sha256'] or captured['xattrs_sha256'] != before['xattrs_sha256']
                or captured['mode'] != before['mode'] or captured['mtime_ns'] != before['mtime_ns']):
            raise RuntimeError('Prior configuration artifact checksum mismatch')
        return str(original)

    def rollback_candidates(self) -> dict[str, str | None]:
        """Verify every affected preimage before rollback starts.
        Why: A late conflict must not leave earlier files partially restored.
        Args: None.
        How: Recheck the lease, native scope, links and every attempted file without writes.
        Returns: A target-to-original map with None for original absence. Any mismatch refuses replay.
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

    def rollback(self, validate_restored: Callable[[list[str]], bool], check_services: Callable[[list[str]], bool]) -> bool:
        """Restore the recorded configuration and check the affected services.
        Why: Rollback must preserve live edits and report any incomplete recovery.
        Args: validate_restored and check_services receive the affected target paths.
        How: Preflight every target, undo owned changes in reverse order and verify the result.
        Returns: True for confirmed recovery or false with a recovery-required receipt. Lease and journal failures may propagate.
        """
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
            for file_change in reversed(self.record['files']):
                if not file_change['publish_attempted']:
                    continue
                target = Path(file_change['path'])
                original = self._rollback_original(file_change)
                if original is None:
                    target.unlink(missing_ok=True)
                    if target.parent.exists():
                        sync_directory(target.parent)
                else:
                    before = file_change['before']
                    if before is None:
                        raise RuntimeError('Missing original configuration identity')
                    replace_file(original, target, [before['uid'], before['gid']])
                    if content_metadata(signature(target)) != content_metadata(before):
                        raise RuntimeError('Restored configuration bytes/metadata mismatch')
            for created_dir in reversed(self.record['new_directories']):
                directory = Path(created_dir['path'])
                try:
                    metadata = directory.lstat()
                    if (metadata.st_dev, metadata.st_ino) != (created_dir['device'], created_dir['inode']):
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
