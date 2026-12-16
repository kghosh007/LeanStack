"""Move verified v1 captures through an operator's encrypted rclone remote."""

import argparse
import configparser
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from backup import artifact_record, sync_directory, verify_backup
from capacity import CapacityShortfall, host_reserves, require_space
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock
from recovery import read_private_file

MIB = 1024 * 1024
IDENTITY = re.compile('[0-9a-f]{64}')
CONFIG_LIMIT = 256 * 1024


class TransferError(RuntimeError):
    """A fixed operator diagnostic containing no provider text."""


def digest(data: bytes) -> str:
    """Identify a receipt or namespace.
    Why: Object names must not disclose operator or site names.
    Args: data contains the canonical bytes.
    How: Compute SHA-256 locally.
    Returns: A lowercase hexadecimal identifier.
    """
    return hashlib.sha256(data).hexdigest()


def private_directory(path: Path) -> None:
    """Check a private staging directory.
    Why: Recovery must not traverse a tenant-controlled directory.
    Args: path is an existing absolute directory.
    How: Refuse links, untrusted parents and shared leaf permissions.
    Returns: None or raises before staging.
    """
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError
    for parent in path.parents:
        info = parent.stat()
        sticky = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not sticky):
            raise ValueError
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError


@dataclass(frozen=True)
class Point:
    """Content-bound completion record, independent of local paths and credentials."""

    scope: str
    captured: int
    size: int
    sha256: str

    def encode(self) -> bytes:
        """Serialize the completion marker.
        Why: Retrying the same capture must select the same pair of objects.
        Args: None.
        How: Sort the fields and encode them as JSON.
        Returns: Canonical marker bytes.
        """
        return json.dumps(asdict(self), sort_keys=True).encode()

    @property
    def key(self) -> str:
        """Derive an exact selection ID.
        Why: A changed manifest must not retain a trusted ID.
        Args: None.
        How: Hash every field of the canonical marker.
        Returns: The set ID.
        """
        return digest(self.encode())


def capture_time(source: Path, tenant: str) -> int:
    """Bind the published v1 manifest to the configured tenant chain.
    Why: Host and selected-site retention cannot share a namespace.
    Args: source contains a verified capture and tenant names a site or * for host captures.
    How: Read the original start time, require a zone and compare the selected tenant.
    Returns: UTC epoch seconds at the conservative start of capture or raises on mismatch.
    """
    manifest = json.loads(read_private_file(source / 'manifest.json', 16 * MIB))
    started = datetime.fromisoformat(manifest['started_at'])
    finished = datetime.fromisoformat(manifest['finished_at'])
    if (started.tzinfo is None or finished.tzinfo is None or not 0 < started.timestamp() <= finished.timestamp() <= time.time()
            or manifest.get('selected_tenant', '*') != tenant or not manifest['artifacts']):
        raise ValueError
    return int(started.timestamp())


def member_path(directory: Path, name: str) -> Path:
    """Confine an archive member to its working directory.
    Why: Neither upload nor retrieval may follow member links.
    Args: directory is the private root and name is a relative v1 inventory path.
    How: Require canonical spelling without parent references, absolute paths or linked parents.
    Returns: A contained path or raises before opening a member.
    """
    path = directory / name
    if (not name or name == '.' or Path(name).is_absolute() or '..' in Path(name).parts
            or Path(name).as_posix() != name or path.parent.resolve() != path.parent):
        raise ValueError
    return path


def pack(source: Path, archive: Path, tenant: str, scope: str) -> Point:
    """Snapshot only inventoried artifacts while holding host maintenance.
    Why: A local retention job may remove the original during a remote transfer.
    Args: source is a published capture, archive a new private tar, tenant and scope select its chain.
    How: Verify v1, reserve space and stream deterministic regular members, then directories and links.
    Returns: The proposed completion record. Any unsafe entry or capacity error stops publication.
    """
    private_directory(source)
    captured = capture_time(source, tenant)
    manifest = verify_backup(source)
    entries = [('manifest.json', 'file')] + [(item['path'], 'file') for item in manifest['artifacts']]
    for kind in ('directory', 'symlink'):
        entries.extend((item['path'], kind) for item in manifest['configuration'] if item['type'] == kind)
    size = sum(item['size'] for item in manifest['artifacts']) + (source / 'manifest.json').stat().st_size
    require_space(archive.parent, size + 16384 * (len(entries) + 1), 3, host_reserves(Path('/')))
    with tarfile.open(archive, 'x:') as output:
        for name, kind in entries:
            path = member_path(source, name)
            member = tarfile.TarInfo(name)
            if kind == 'file':
                if path.is_symlink() or not path.is_file():
                    raise ValueError
                member.size = path.stat().st_size
                with path.open('rb') as stream:
                    output.addfile(member, stream)
            else:
                member.type = tarfile.DIRTYPE if kind == 'directory' else tarfile.SYMTYPE
                if kind == 'symlink':
                    member.linkname = os.readlink(path)
                output.addfile(member)
    record = artifact_record(archive.parent, archive, 'tar')
    return Point(scope, captured, record['size'], record['sha256'])


def unpack(archive: Path, destination: Path, tenant: str, point: Point) -> None:
    """Publish an independently verified recovery directory.
    Why: A partial transfer must never become a selectable restore source.
    Args: archive is a checked tar, destination a new absolute path, tenant and point bind the capture.
    How: Stream only regular bytes, create links last, verify v1 and synchronize the staged tree before rename.
    Returns: None. A failed check leaves existing recovery points untouched.
    """
    private_directory(destination.parent)
    if os.path.lexists(destination):
        raise FileExistsError
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch, tarfile.open(archive, 'r:') as bundle:
        root = Path(scratch) / 'capture'
        root.mkdir(mode=0o700)
        members = bundle.getmembers()
        require_space(root, point.size, len(members) + 2, host_reserves(Path('/')))
        for item in members:
            path = member_path(root, item.name)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if item.isdir():
                path.mkdir(mode=0o700, exist_ok=True)
            elif item.isfile() and not item.issparse():
                stream = bundle.extractfile(item)
                if stream is None:
                    raise ValueError
                with stream, path.open('xb') as output:
                    shutil.copyfileobj(stream, output, MIB)
                    output.flush()
                    os.fsync(output.fileno())
            elif not item.issym():
                raise ValueError
        for item in members:
            if item.issym():
                member_path(root, item.name).symlink_to(item.linkname)
        verify_backup(root)
        if capture_time(root, tenant) != point.captured:
            raise ValueError
        for parent, _, _ in os.walk(root, topdown=False):
            sync_directory(parent)
        if os.path.lexists(destination):
            raise FileExistsError
        root.rename(destination)
        sync_directory(destination.parent)


def remote_identity(raw: bytes) -> list[str]:
    """Select an encrypted, explicitly rooted provider.
    Why: A credential rotation must preserve identity while a provider or root change isolates history.
    Args: raw is the private rclone configuration.
    How: Validate a dedicated crypt wrapper and provider-specific routing without hashing tokens.
    Returns: Stable non-secret routing fields. Missing authorization or unsafe routes fail closed.
    """
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(raw.decode())
    if set(config.sections()) != {'store', 'vault'} or config.defaults():
        raise ValueError
    vault, store = config['vault'], config['store']
    root = vault['remote']
    if (vault['type'] != 'crypt' or not vault.get('password') or vault.get('no_data_encryption', 'false') != 'false'
            or not re.fullmatch(r'store:[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', root)
            or any(part in ('.', '..') for part in root[6:].split('/'))):
        raise ValueError
    backend = store['type']
    if backend == 's3':
        endpoint = urlsplit(store['endpoint'])
        if (not endpoint.hostname or endpoint.username is not None or endpoint.query or endpoint.fragment
                or not (endpoint.scheme == 'https' or (endpoint.scheme == 'http' and endpoint.hostname == '127.0.0.1'))
                or not store.get('region') or '/' not in root or not store.get('access_key_id')
                or not store.get('secret_access_key')):
            raise ValueError
    elif backend in ('drive', 'onedrive', 'dropbox'):
        if not store.get('token'):
            raise TransferError('needs-consent')
        if backend == 'drive' and (not store.get('root_folder_id') or store.get('team_drive')):
            raise ValueError
        if backend == 'onedrive' and (not store.get('drive_id') or store.get('drive_type') not in ('personal', 'business')):
            raise ValueError
    else:
        raise ValueError
    return [root, backend, *(store.get(field, '') for field in (
        'provider', 'region', 'endpoint', 'root_folder_id', 'drive_id', 'drive_type', 'root_namespace_id'))]


class Remote:
    """One serialized, noninteractive transfer through a dedicated private profile."""

    def __init__(self, profile: Path, scratch: Path, descriptor: int) -> None:
        """Bind the operation to the operator's storage policy.
        Why: Destination identity and retention rules must not drift mid-transfer.
        Args: profile is the private configuration directory, scratch is temporary and descriptor holds its lock.
        How: Reject unknown keys and invalid bounds, then pin the route and authorization in private scratch.
        Returns: None. Malformed policy or credentials stop before network access.
        """
        self.profile, self.scratch, self.descriptor = profile, scratch, descriptor
        policy = json.loads(read_private_file(profile / 'policy.json', 65536))
        if not isinstance(policy, dict) or policy.keys() - {
                'owner', 'account', 'tenant', 'mode', 'days', 'holds', 'bandwidth_mib', 'timeout_seconds'}:
            raise ValueError
        owner, account, self.tenant = policy['owner'], policy['account'], policy['tenant']
        for label in (owner, account, self.tenant):
            if not isinstance(label, str) or not re.fullmatch(r'[a-z0-9_.-]{1,253}|\*', label):
                raise ValueError
        self.mode = policy['mode']
        self.days = policy.get('days', 3 if self.mode == 'hourly' else 7)
        self.holds = policy['holds']
        self.bandwidth = policy.get('bandwidth_mib', 8)
        self.timeout = policy.get('timeout_seconds', 1800)
        if ('*' in (account, owner) or self.mode not in ('daily', 'hourly')
                or type(self.days) is not int or self.days < 3 or (self.mode == 'hourly' and self.days != 3)
                or not isinstance(self.holds, list)
                or any(not isinstance(key, str) or not IDENTITY.fullmatch(key) for key in self.holds)
                or type(self.bandwidth) is not int or not 1 <= self.bandwidth <= 1024
                or type(self.timeout) is not int or not 10 <= self.timeout <= 86400):
            raise ValueError
        self.original = profile / 'rclone.conf'
        self.config = scratch / 'rclone.conf'
        self.raw = read_private_file(self.original, CONFIG_LIMIT)
        self.route = remote_identity(self.raw)
        self.scope = digest(json.dumps([owner, account, self.tenant, self.mode, *self.route]).encode())
        self.deadline = time.monotonic() + self.timeout
        self.config.write_bytes(self.raw)
        self.config.chmod(0o600)

    def run(self, *args: str, limit: int = 8 * MIB, target: Path | None = None) -> bytes:
        """Run one bounded provider operation without leaking its diagnostics.
        Why: Interactive prompts, unlimited retries and partial OAuth writes can break recovery.
        Args: args select the rclone operation, limit bounds stdout bytes and target receives large downloads.
        How: Cap file growth, wait with a deadline and promote only a successful same-route refresh.
        Returns: Small response bytes or empty bytes for target. Errors expose only a fixed class.
        """
        command = ['/usr/bin/prlimit', f'--fsize={max(limit, 8 * MIB)}', '--', 'rclone', *args,
                   '--config', str(self.config), '--ask-password=false', '--retries=1', '--low-level-retries=2',
                   '--contimeout=10s', '--timeout=60s', '--transfers=1', '--checkers=1', '--multi-thread-streams=0',
                   '--buffer-size=1M', '--s3-upload-concurrency=1', '--bwlimit', f'{self.bandwidth}M',
                   '--log-level=ERROR']
        output = target or self.scratch / 'response'
        with output.open('wb') as stream, tempfile.TemporaryFile(dir=self.scratch) as errors:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TransferError('transfer deadline reached')
            result = subprocess.run(command, env={'PATH': os.environ['PATH'], 'HOME': str(self.scratch)},
                                    stdin=subprocess.DEVNULL, stdout=stream, stderr=errors, timeout=remaining,
                                    pass_fds=(self.descriptor,))
            if result.returncode:
                errors.seek(0)
                detail = errors.read(16384).lower()
                for token, state in ((b'revoked', 'revoked'), (b'invalid_grant', 'needs-consent'),
                                     (b'expired', 'expired'), (b'401', 'needs-consent'), (b'403', 'access denied'),
                                     (b'429', 'throttled'), (b'quota', 'quota exceeded')):
                    if token in detail:
                        raise TransferError(state)
                raise TransferError('remote operation failed')
            if stream.tell() > limit:
                raise TransferError('response exceeds limit')
        updated = read_private_file(self.config, CONFIG_LIMIT)
        if updated != self.raw:
            if remote_identity(updated) != self.route or read_private_file(self.original, CONFIG_LIMIT) != self.raw:
                raise TransferError('configuration changed')
            with self.config.open('rb') as handle:
                os.fsync(handle.fileno())
            self.config.replace(self.original)
            sync_directory(self.profile)
            self.raw = updated
            self.config.write_bytes(updated)
            self.config.chmod(0o600)
        return b'' if target else output.read_bytes()

    def names(self) -> dict[str, int]:
        """List one flat namespace without accepting ambiguous object names.
        Why: Missing pages, duplicate drive names or an unknown result cannot authorize deletion.
        Args: None.
        How: Require a successful bounded JSON array and validate immediate children and sizes.
        Returns: Owned filenames and byte sizes. Foreign names are never deletion candidates.
        """
        rows = json.loads(self.run('lsjson', 'vault:', '--max-depth=1', '--no-mimetype', '--no-modtime'))
        if not isinstance(rows, list):
            raise ValueError
        result: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('Name'), str):
                raise ValueError
            name = row['Name']
            if not name.startswith(self.scope + '-'):
                continue
            short = name[len(self.scope) + 1:]
            if (not re.fullmatch(r'[0-9a-f]{64}\.(json|tar)', short) or short in result
                    or row['Path'] != name or row['IsDir'] is not False or type(row['Size']) is not int
                    or row['Size'] < 0):
                raise TransferError('ambiguous listing')
            result[short] = row['Size']
        return result

    def path(self, name: str) -> str:
        """Resolve a previously checked set member.
        Why: Every operation must use the same ownership boundary.
        Args: name is an internal digest and suffix.
        How: Prefix the explicit crypt remote and policy fingerprint.
        Returns: A single rclone object reference.
        """
        return f'vault:{self.scope}-{name}'

    def point(self, key: str, names: dict[str, int]) -> Point:
        """Validate a complete marker against its advertised payload.
        Why: A filename alone proves neither ownership nor completion.
        Args: key is the explicit set ID and names is a successful listing.
        How: Recompute the canonical ID and check namespace, timestamp, lengths and hash shape.
        Returns: A bound point. Unknown, corrupt or incomplete selections raise.
        """
        name = key + '.json'
        if not IDENTITY.fullmatch(key) or not 0 < names[name] <= 1024:
            raise ValueError
        raw = self.run('cat', self.path(name), '--count=1025', limit=1024)
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError
        point = Point(**value)
        if (point.scope != self.scope or point.key != key or point.encode() != raw or len(raw) != names[name]
                or type(point.captured) is not int or not 0 < point.captured <= time.time()
                or type(point.size) is not int or not 0 < point.size == names[key + '.tar']
                or not isinstance(point.sha256, str) or not IDENTITY.fullmatch(point.sha256)):
            raise TransferError('invalid completion record')
        return point

    def download(self, point: Point) -> Path:
        """Verify the entire decrypted payload against the completion record.
        Why: Multipart ETags and provider hashes are not interchangeable with SHA-256.
        Args: point specifies the selected archive and expected byte length.
        How: Reserve scratch, limit the download and stream the local file through the backup hasher.
        Returns: Private verified tar path or raises before publication or deletion.
        """
        target = self.scratch / 'retrieved.tar'
        require_space(self.scratch, point.size + 1, 1, host_reserves(Path('/')))
        self.run('cat', self.path(point.key + '.tar'), f'--count={point.size + 1}', limit=point.size, target=target)
        record = artifact_record(self.scratch, target, 'tar')
        if record['size'] != point.size or record['sha256'] != point.sha256:
            raise TransferError('payload integrity failure')
        return target

    def push(self, point: Point, archive: Path, names: dict[str, int]) -> None:
        """Commit one deterministic capture and reconcile lost acknowledgements.
        Why: A published set must contain only bytes that survived a full round trip.
        Args: point binds the verified archive, archive is the local tar and names is the initial listing.
        How: Reuse matching staged bytes, publish the marker last and read it back by exact ID.
        Returns: None on verified completion. A failed retry never replaces an existing object.
        """
        tar, marker = point.key + '.tar', point.key + '.json'
        if marker in names:
            self.point(point.key, names)
        if tar not in names:
            self.run('copyto', str(archive), self.path(tar), '--immutable')
        self.download(point)
        if marker not in names:
            receipt = self.scratch / 'complete.json'
            receipt.write_bytes(point.encode())
            self.run('copyto', str(receipt), self.path(marker), '--immutable')
        if self.point(point.key, self.names()) != point:
            raise TransferError('publication not confirmed')

    def retention(self, names: dict[str, int], apply: str | None) -> dict[str, object]:
        """Preview or retire one expired pair after a fresh review.
        Why: A policy change, missing listing or failed backup must never remove the last usable copy.
        Args: names is the current listing and apply is the prior preview digest or None.
        How: Preserve the time boundary and holds, verify surviving and expiring bytes and withdraw the marker first.
        Returns: Window, planned IDs and confirmation or one removed ID. Interrupted cleanup leaves unlisted data.
        """
        points = sorted((self.point(name[:-5], names) for name in names if name.endswith('.json')),
                        key=lambda item: (item.captured, item.key))
        if len(names) != 2 * len(points):
            raise TransferError('incomplete remote inventory')
        cutoff = int(time.time()) - self.days * 86400
        old = [item for item in points if item.captured <= cutoff]
        eligible = [item for item in old[:-1] if item.key not in self.holds] if len(old) < len(points) else []
        preview: dict[str, object] = {'mode': self.mode, 'days': self.days, 'holds': self.holds,
                                      'eligible': [item.key for item in eligible]}
        if not eligible:
            if apply is not None:
                raise TransferError('no matching retention preview')
            return preview
        selected = eligible[0]
        token = digest(json.dumps([preview, names], sort_keys=True).encode())
        if apply is None:
            return {**preview, 'next': selected.key, 'confirmation': token}
        if apply != token:
            raise TransferError('retention preview changed')
        for item in (points[-1], old[-1], selected):
            self.download(item).unlink()
        if self.names() != names:
            raise TransferError('listing changed')
        for suffix in ('.json', '.tar'):
            self.run('deletefile', self.path(selected.key + suffix))
        if self.names() != {name: size for name, size in names.items() if not name.startswith(selected.key)}:
            raise TransferError('retention not confirmed')
        return {'removed': selected.key}


def execute(args: argparse.Namespace) -> dict[str, object]:
    """Dispatch one job under a profile lock.
    Why: OAuth refresh, transfer and pruning must serialize without blocking unrelated host operations.
    Args: args contains the parsed command and private absolute paths.
    How: Acquire maintenance first, stage the local snapshot if requested and release before rclone.
    Returns: A sanitized receipt or raises without applying any SQL.
    """
    profile = Path(args.profile)
    with MaintenanceLock() as lease:
        private_directory(profile)
        descriptor = os.open(profile, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require_space(profile, 16 * MIB, 8, host_reserves(Path('/')))
            with tempfile.TemporaryDirectory(dir=profile) as temp:
                remote = Remote(profile, Path(temp), descriptor)
                archive = Path(temp) / 'capture.tar'
                if args.action == 'push':
                    point = pack(Path(args.source), archive, remote.tenant, remote.scope)
                lease.close()
                names = remote.names()
                if args.action == 'push':
                    remote.push(point, archive, names)
                    return {'verified': point.key}
                if args.action == 'fetch':
                    point = remote.point(args.id, names)
                    unpack(remote.download(point), Path(args.destination), remote.tenant, point)
                    return {'retrieved': point.key}
                if args.action == 'prune':
                    return remote.retention(names, args.apply)
                points = [remote.point(name[:-5], names) for name in sorted(names) if name.endswith('.json')]
                return {'status': 'connected', 'provider': remote.route[1],
                        'complete': [{'id': item.key, 'captured': item.captured, 'bytes': item.size} for item in points],
                        'incomplete': len(names) - 2 * len(points)}
        finally:
            os.close(descriptor)


def main() -> int:
    """Expose the operator's explicit transfer commands.
    Why: Invalid requests and provider errors must never disclose tokens or suggest success.
    Args: None. Reads process arguments and sets private creation permissions.
    How: Require one subcommand, print its receipt and map failures to bounded diagnostics.
    Returns: Zero on success, the maintenance busy code on contention or nonzero on failure.
    """
    parser = argparse.ArgumentParser(prog='lsctl backup:remote', description=__doc__, allow_abbrev=False)
    parser.add_argument('profile', help='absolute private directory containing policy.json and rclone.conf')
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('push', help='verify and upload a published capture').add_argument('source')
    commands.add_parser('list', help='list completed captures and count incomplete uploads')
    fetch = commands.add_parser('fetch', help='verify and publish a new local directory without importing SQL')
    fetch.add_argument('id')
    fetch.add_argument('destination')
    commands.add_parser('prune', help='preview expiry or remove one reviewed set', allow_abbrev=False).add_argument(
        '--apply', metavar='CONFIRMATION')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(json.dumps(execute(args), sort_keys=True))
        return 0
    except (MaintenanceBusy, BlockingIOError):
        print('Backup operation busy', file=sys.stderr)
        return BUSY_EXIT
    except TransferError as error:
        print(f'Backup transport stopped: {error}', file=sys.stderr)
    except CapacityShortfall:
        print('Insufficient bytes or inodes after host reserves', file=sys.stderr)
    except subprocess.TimeoutExpired:
        print('Backup transfer timed out. Reconcile by listing before retry.', file=sys.stderr)
    except (OSError, ValueError, TypeError, RuntimeError, KeyError, OverflowError, configparser.Error,
            tarfile.TarError, sqlite3.Error):
        print('Backup refused. Check private configuration, rclone, capture and remote inventory.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
