"""Private, structurally verified upgrade backups. Restore drills remain mandatory."""
import argparse
from collections.abc import Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time
import subprocess
import sys
import tempfile
from typing import TypeGuard, TypedDict

from db import backup as sqlite_backup
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock


class ArtifactRecord(TypedDict):
    """Relative name, role, byte length and SHA-256 of a closed backup artifact."""

    path: str
    type: str
    size: int
    sha256: str


class TableRecord(TypedDict):
    """MariaDB table identity, object kind and nullable storage engine."""

    name: str
    type: str
    engine: str | None


class TenantIdentity(TypedDict):
    """Registration and database represented by one tenant SQL artifact."""

    domain: str
    database: str
    artifact: str


class TenantRecord(TenantIdentity, total=False):
    """Older backups can omit the table inventory required for a tenant restore."""

    tables: list[TableRecord]


class ConfigurationRecord(TypedDict):
    """Relative name and file type recorded in the configuration inventory."""

    path: str
    type: str


class ConfigurationEntry(ConfigurationRecord, total=False):
    """Metadata written by current captures and the target of a saved symlink."""

    mode: int
    uid: int
    gid: int
    target: str


class ManifestInventory(TypedDict):
    """Fields shared by supported structurally verified v1 manifests."""

    schema_version: int
    verification: str
    mariadb_required: bool
    full_server_logical: bool
    artifacts: list[ArtifactRecord]
    tenants: list[TenantRecord]
    configuration: list[ConfigurationEntry]


class BackupManifest(ManifestInventory, total=False):
    """Optional source binding and restore targets added by later v1 writers."""

    backup_id: str
    control_databases: dict[str, str]
    selected_tenant: str
    source_revision: str


def _is_table_record(row: object) -> TypeGuard[TableRecord]:
    """Recognize a MariaDB table entry from either SQL output or persisted JSON.
    Why: Restore compares the captured table names with the imported schema.
    Args: row is one decoded inventory item.
    How: Check both nonempty identifiers and the explicit, nullable engine field.
    Returns: True when the row contains the fields used by capture and recovery.
    """
    return (isinstance(row, dict) and isinstance(row.get("name"), str) and bool(row["name"])
            and isinstance(row.get("type"), str) and bool(row["type"])
            and "engine" in row and (row["engine"] is None or isinstance(row["engine"], str)))


def _has_manifest_inventory(data: object) -> TypeGuard[BackupManifest]:
    """Check the JSON types consumed by verification, retention and restore.
    Why: Python compares booleans equal to integers and accepts nonempty strings as true.
    Args: data is a decoded JSON value from a v1 manifest or retention archive.
    How: Check required scalars and each inventory before interpreting paths or opening artifacts.
    Returns: True for supported field types. Additional metadata stays in the original document.
    """
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1 or data.get("verification") != "structurally_verified"
            or type(data.get("mariadb_required")) is not bool or type(data.get("full_server_logical")) is not bool):
        return False
    for field, names in (("artifacts", ("path", "type", "sha256")), ("tenants", ("domain", "database", "artifact")),
                         ("configuration", ("path", "type"))):
        rows = data.get(field)
        if not isinstance(rows, list):
            return False
        for row in rows:
            if not isinstance(row, dict) or any(not isinstance(row.get(name), str) or not row[name] for name in names):
                return False
            if field == "artifacts" and (type(row.get("size")) is not int or row["size"] < 0):
                return False
            if field == "tenants" and "tables" in row:
                if not isinstance(row["tables"], list) or not all(_is_table_record(table) for table in row["tables"]):
                    return False
            if field == "configuration":
                if any(type(row[key]) is not int or row[key] < 0 for key in ("mode", "uid", "gid") if key in row):
                    return False
                if ("target" in row or row["type"] == "symlink") and not isinstance(row.get("target"), str):
                    return False
    if any(not isinstance(data[key], str) for key in ("backup_id", "source_revision", "selected_tenant") if key in data):
        return False
    controls = data.get("control_databases", {})
    return isinstance(controls, dict) and all(isinstance(target, str) for target in controls.values())


def _read_manifest(path: Path) -> BackupManifest:
    """Read the inventory shared by full verification and interrupted retention.
    Why: Resuming retention can require the archived manifest after artifacts have been removed.
    Args: path names the selected manifest or its protected hard link.
    How: Decode JSON and validate the v1 inventory while retaining unknown metadata.
    Returns: The original typed document. Read, JSON and unsupported-format errors propagate.
    """
    value: object = json.loads(path.read_bytes())
    if not _has_manifest_inventory(value):
        raise RuntimeError("Unsupported or incomplete backup manifest")
    return value


def _table_inventory(output: str) -> list[TableRecord]:
    """Read the database table metadata used to choose a dump consistency policy.
    Why: A transactional dump must establish the storage engine for each listed table.
    Args: output contains one MariaDB JSON object per row, or an empty string for an empty schema.
    How: Decode each row and check its name, table type and nullable engine before storing it.
    Returns: Ordered table records. Malformed SQL tool output aborts capture.
    """
    tables: list[TableRecord] = []
    for line in output.splitlines():
        row: object = json.loads(line)
        if not _is_table_record(row):
            raise RuntimeError('Invalid MariaDB table inventory')
        tables.append({'name': row['name'], 'type': row['type'], 'engine': row['engine']})
    return tables


def utc_now() -> str:
    """Timestamp a backup event using UTC.
    Why: Manifests from different hosts need comparable event times.
    Args: None.
    How: Read the timezone-aware system clock and format ISO 8601.
    Returns: The current timestamp with its UTC offset.
    """
    return datetime.now(timezone.utc).isoformat()


def sync_directory(path: Path | str) -> None:
    """Persist directory entry changes.
    Why: A successful rename alone does not acknowledge durable directory metadata.
    Args: path names the directory whose entries changed.
    How: Open the directory, fsync its descriptor and close it even on failure.
    Returns: None. Filesystem errors propagate to the writer.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def artifact_record(folder: Path | str, path: Path | str, kind: str) -> ArtifactRecord:
    """Describe the exact bytes of one artifact.
    Why: Publication and later verification must agree on its identity.
    Args: folder is the backup root, path is its artifact and kind names its manifest role.
    How: Hash one MiB per read, record the byte size and express the path relative to the root.
    Returns: The v1 checksum record. An unreadable artifact or invalid relative path raises an error.
    """
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return {'path': Path(path).relative_to(folder).as_posix(), 'type': kind,
            'size': Path(path).stat().st_size, 'sha256': digest.hexdigest()}


def verify_sql(path: Path | str, databases: Sequence[str]) -> None:
    """Verify a compressed logical dump without executing SQL.
    Why: An empty, truncated or mislabelled dump cannot serve as a recovery point.
    Args: path names the gzip artifact and databases lists the selected databases, empty for all.
    How: Stream to EOF, check the dump framing and verify the USE statement for a single schema.
    Returns: None on valid framing. Compression, identity and filesystem errors abort verification.
    """
    head, tail, size = b'', b'', 0
    with gzip.open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            head = (head + chunk)[:65536]
            tail = (tail + chunk)[-65536:]
            size += len(chunk)
    if not size or not any(header in head for header in (b'-- MariaDB dump', b'-- MySQL dump')):
        raise RuntimeError('SQL dump header is missing')
    last_lines = tail.rstrip().splitlines()
    if not last_lines or not last_lines[-1].startswith(b'-- Dump completed on '):
        raise RuntimeError('SQL dump completion footer is missing')
    # Per-database dumps always carry USE from --databases. Full dumps are labelled
    # separately and are never candidates for direct selected-tenant restore.
    if len(databases) == 1:
        expected = ('USE `' + databases[0].replace('`', '``') + '`;').encode()
        if expected not in head.splitlines():
            raise RuntimeError('SQL dump database identity is missing')


def _registrations(snapshot: Path) -> list[tuple[object, object]]:
    """Read the site identities from a control snapshot.
    Why: Only a real sites table can establish that a registry is empty.
    Args: snapshot is the verified SQLite copy inside the backup directory.
    How: Open it read-only, verify the table and select the required columns.
    Returns: All registration pairs. Missing or invalid schemas abort the backup.
    """
    with closing(sqlite3.connect(snapshot.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sites' COLLATE NOCASE").fetchone():
            raise RuntimeError('Missing sites table in control snapshot')
        return connection.execute('SELECT domain, db_name FROM sites').fetchall()


def verify_backup(folder: Path | str) -> BackupManifest:
    """Verify one published or staged backup against its v1 manifest.
    Why: Recovery and retention depend on a complete, correctly mapped set of artifacts.
    Args: folder contains the selected manifest and its referenced files.
    How: Check confined artifact paths, stream hashes and SQL framing, and reconcile the control and tenant inventories.
    Returns: The original verified manifest including compatible optional fields. Invalid input raises an error.
    """
    directory = Path(folder)
    manifest = _read_manifest(directory / 'manifest.json')
    artifacts: dict[str, ArtifactRecord] = {}
    for record in manifest['artifacts']:
        relative = Path(record['path'])
        if relative.is_absolute() or '..' in relative.parts or record['path'] in artifacts:
            raise RuntimeError('Invalid backup artifact path')
        path = directory / relative
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory.resolve()):
            raise RuntimeError('Missing or invalid backup artifact')
        if artifact_record(directory, path, record['type']) != record:
            raise RuntimeError('Backup artifact size/checksum mismatch')
        artifacts[record['path']] = record
    seen = set()
    for tenant in manifest['tenants']:
        if tenant['database'] in seen:
            raise RuntimeError('Duplicate tenant database')
        seen.add(tenant['database'])
        sql_record = artifacts.get(tenant['artifact'])
        if not sql_record or sql_record['type'] != 'tenant_sql':
            raise RuntimeError('Missing tenant SQL artifact')
        verify_sql(directory / sql_record['path'], [tenant['database']])
    # Zero tenants is meaningful only for a full capture of known, empty registries.
    if manifest['mariadb_required'] and not seen and (
            not manifest['full_server_logical'] or not manifest.get('control_databases')):
        raise RuntimeError('Required tenant database inventory is empty')
    # The flag requires a capture. Every supplied tenant dump still needs its registry binding.
    if manifest['mariadb_required'] or seen or 'selected_tenant' in manifest:
        expected = set()
        for record in artifacts.values():
            if record['type'] == 'control_sqlite':
                expected.update(_registrations(directory / record['path']))
        if 'selected_tenant' in manifest:
            domain = manifest['selected_tenant']
            if not isinstance(domain, str) or not domain:
                raise RuntimeError('Invalid selected tenant')
            expected = {row for row in expected if row[0] == domain}
            if len(expected) != 1 or manifest['full_server_logical']:
                raise RuntimeError('Invalid selected tenant inventory')
        if expected != {(row['domain'], row['database']) for row in manifest['tenants']}:
            raise RuntimeError('Tenant inventory does not match control snapshots')
    if {row['path'] for row in artifacts.values() if row['type'] == 'tenant_sql'} != {row['artifact'] for row in manifest['tenants']}:
        raise RuntimeError('Unmapped tenant SQL artifact')
    if bool(manifest['full_server_logical']) != any(row['type'] == 'full_server_sql' for row in artifacts.values()):
        raise RuntimeError('Missing full-server SQL artifact')
    for record in artifacts.values():
        if record['type'] == 'full_server_sql':
            verify_sql(directory / record['path'], [])
    if 'control_databases' in manifest:
        controls = {row['path'] for row in artifacts.values() if row['type'] == 'control_sqlite'}
        if set(manifest['control_databases']) != controls or any(
                not isinstance(path, str) or not Path(path).is_absolute() or '..' in Path(path).parts
                for path in manifest['control_databases'].values()):
            raise RuntimeError('Invalid control database target mapping')
    for item in manifest['configuration']:
        relative = Path(item['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise RuntimeError('Invalid configuration inventory path')
        path = directory / relative
        if item['type'] == 'symlink':
            if not path.is_symlink() or os.readlink(path) != item['target']:
                raise RuntimeError('Configuration symlink mismatch')
        elif item['type'] == 'directory':
            if path.is_symlink() or not path.is_dir():
                raise RuntimeError('Configuration directory mismatch')
        elif item['type'] != 'file' or item['path'] not in artifacts:
            raise RuntimeError('Missing configuration artifact')
    return manifest


def run_query(client: str, sql: str, *, local: bool = False) -> str:
    """Read a MariaDB inventory result for the backup owner.
    Why: A selected tenant backup must query the local database that owns the tenant.
    Args: client is the selected executable, sql is the inventory query and local selects socket transport.
    How: Run the client in batch mode with a 60-second timeout and withhold diagnostics on failure.
    Returns: Trimmed query text. A failed command or timeout aborts capture.
    """
    options = ['--protocol=socket'] if local else []
    result = subprocess.run([client, *options, '--user=root', '--batch', '--skip-column-names', '--raw',
                             '--execute', sql], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError('MariaDB backup inventory query failed')
    return result.stdout.strip()


def dump_sql(dump_tool: str, path: Path, databases: Sequence[str], global_lock: bool = False, *,
             local: bool = False, coordinates: bool = False) -> None:
    """Write and verify a compressed logical database artifact.
    Why: Recovery needs a complete dump before a backup can be published.
    Args: dump_tool is the executable, path is the gzip target, databases selects schemas, global_lock selects consistency, local requires socket transport and coordinates records the binlog position as a comment.
    How: Dump to private scratch, stream gzip compression and verify the framing before returning.
    Returns: None after verification. A timeout, dump error or failed verification aborts the backup.
    """
    options = ['--user=root', '--opt', '--skip-force', '--quick', '--routines', '--events', '--triggers', '--hex-blob',
               '--comments', '--dump-date', '--lock-all-tables' if global_lock else '--single-transaction']
    options += ['--databases', *databases] if databases else ['--all-databases']
    if local:
        options.insert(0, '--protocol=socket')
    if coordinates:
        options[:0] = ['--no-defaults', '--master-data=2']
    # Keep the dump on the volume checked for capacity. The kernel owns scratch cleanup.
    with tempfile.TemporaryFile(dir=path.parent) as raw, tempfile.TemporaryFile(dir=path.parent) as errors:
        result = subprocess.run([dump_tool, *options], stdout=raw, stderr=errors, timeout=600)
        if result.returncode:
            raise RuntimeError('MariaDB dump failed')
        raw.seek(0)
        with gzip.open(path, 'xb') as compressed:
            os.chmod(path, 0o600)
            shutil.copyfileobj(raw, compressed, length=1024 * 1024)
    verify_sql(path, databases)


def create_backup(destination: Path | str, control_databases: Mapping[str, Path | str],
                  config_roots: Mapping[str, Path | str], source_dir: Path | str, require_mariadb: bool = False,
                  full_server: bool = False, consistency: str = 'transactional', *, selected_tenant: str | None = None,
                  coordinates: bool = False) -> str:
    """Publish a private backup directory under the caller's maintenance lease.
    Why: Upgrade and restore operations must retain the state required for rollback.
    Args: destination is new, control_databases and config_roots map artifact names to sources, source_dir identifies the checkout, require_mariadb and full_server select SQL coverage, consistency selects locking, selected_tenant restricts a local tenant dump and coordinates requests its binlog position.
    How: Check space before control snapshots and SQL staging, capture data, verify the manifest and sync the rename.
    Returns: The published directory path. Failures retain diagnostic input and withhold the completion marker.
    """
    if coordinates and (not selected_tenant or consistency != 'transactional'):
        raise ValueError('Coordinates require a transactional selected-site dump')
    if consistency not in ('transactional', 'global-lock'):
        raise ValueError('Unknown backup consistency mode')
    if selected_tenant is not None and (not selected_tenant or not require_mariadb or full_server):
        raise ValueError('Selected tenant backups require a tenant dump and exclude full-server SQL')
    reserved = {'manifest.json', 'manifest.pending', 'full-server.sql.gz'}
    for name in config_roots:
        if Path(name).name != name or name in ('.', '..') or name in control_databases or name in reserved:
            raise ValueError('Invalid configuration backup name')
    destination = Path(destination).absolute()
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    from capacity import check_volumes, host_reserves, require_space
    root_path = Path(os.environ.get("LEANSTACK_ROOT") or "/")
    reserves = host_reserves(root_path)
    parent = next(path for path in destination.parents if path.is_dir())
    if reserves.tenant_bytes:
        check_volumes(root_path)
        if parent.stat().st_dev != (root_path / "var/backups/lsctl").stat().st_dev:
            raise ValueError("Backup destination is outside the protected backup filesystem")
    require_space(parent, 16 * 1024 * 1024, 16, reserves)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=f'.{destination.name}.incomplete-', dir=destination.parent))
    artifacts: list[ArtifactRecord] = []
    tenants: list[TenantRecord] = []
    configuration: list[ConfigurationEntry] = []
    controls: dict[str, str] = {}
    manifest: dict[str, object] = {
        'schema_version': 1, 'backup_id': destination.name, 'started_at': utc_now(), 'finished_at': None,
        'source_revision': 'unknown', 'package_versions': {}, 'database_version': None,
        'artifacts': artifacts, 'tenants': tenants, 'configuration': configuration, 'control_databases': controls,
        'mariadb_required': require_mariadb, 'consistency': consistency, 'verification': 'incomplete',
    }
    if selected_tenant is not None:
        manifest['selected_tenant'] = selected_tenant
    published = False
    try:
        revision = subprocess.run(['git', '-C', str(source_dir), 'rev-parse', 'HEAD'],
                                  capture_output=True, text=True, timeout=10)
        if revision.returncode == 0 and re.fullmatch(r'[0-9a-f]{40,64}', revision.stdout.strip()):
            manifest['source_revision'] = revision.stdout.strip()
        if shutil.which('dpkg-query'):
            versions = subprocess.run(['dpkg-query', '-W', '-f=${binary:Package}\t${Version}\n',
                                       'angie*', 'php*-fpm', 'mariadb*', 'valkey*'],
                                      capture_output=True, text=True, timeout=30)
            manifest['package_versions'] = dict(line.split('\t', 1) for line in versions.stdout.splitlines() if '\t' in line)

        estimated, inode_count = 16 * 1024 * 1024, 16
        config_entries = []
        for name, config_root in config_roots.items():
            root = Path(config_root)
            if not root.is_dir() or root.is_symlink():
                raise RuntimeError('Required configuration directory unavailable')
            for entry in [root, *sorted(root.rglob('*'))]:
                metadata = entry.lstat()
                relative = Path(name) / entry.relative_to(root)
                config_entries.append((entry, relative, metadata))
                estimated += metadata.st_size if entry.is_file() and not entry.is_symlink() else 0
                inode_count += 1

        # Read inventory from verified immutable snapshots, not a second live query.
        for name, source in control_databases.items():
            if Path(name).name != name or name in ('.', '..') or name in reserved:
                raise ValueError('Invalid control database artifact name')
            source_path = Path(source).resolve(strict=True)
            require_space(folder, estimated + source_path.stat().st_size, inode_count, reserves)
            sqlite_backup(str(source_path), str(folder / name))
            controls[name] = str(source_path)
            estimated += (folder / name).stat().st_size
            artifacts.append(artifact_record(folder, folder / name, 'control_sqlite'))
        if require_mariadb:
            available_dump = shutil.which('mariadb-dump') or shutil.which('mysqldump')
            client = shutil.which('mariadb') or shutil.which('mysql')
            if not available_dump or not client:
                raise RuntimeError('Required MariaDB backup tool unavailable')
            dump_tool = available_dump
            local = selected_tenant is not None
            def query(sql: str) -> str:
                """Query the database chosen for this capture.
                Why: Metadata and dumps must use the same transport for a selected tenant.
                Args: sql is one inventory statement.
                How: Call the selected client with local socket transport when requested.
                Returns: Trimmed query output. Client failures propagate.
                """
                if local:
                    return run_query(client, sql, local=True)
                return run_query(client, sql)

            manifest['database_version'] = query('SELECT VERSION()')
            seen_domains, seen_databases = set(), set()
            seen_controls = set()
            selected_bytes = 0
            for name, source in control_databases.items():
                metadata = Path(source).stat()
                identity = (metadata.st_dev, metadata.st_ino)
                if identity in seen_controls:
                    continue
                seen_controls.add(identity)
                for domain, database in _registrations(folder / name):
                    if (not isinstance(domain, str) or not domain or not isinstance(database, str) or not database
                            or database.startswith('-') or domain in seen_domains or database in seen_databases):
                        raise RuntimeError('Empty or duplicate tenant database inventory')
                    seen_domains.add(domain)
                    seen_databases.add(database)
                    if local and domain != selected_tenant:
                        continue
                    expression = 'CONVERT(0x' + database.encode().hex() + ' USING utf8mb4)'
                    inventory = query(
                        "SELECT JSON_OBJECT('name', TABLE_NAME, 'engine', ENGINE, 'type', TABLE_TYPE) "
                        'FROM information_schema.TABLES WHERE TABLE_SCHEMA=' + expression + ' ORDER BY TABLE_NAME')
                    tables = _table_inventory(inventory)
                    if consistency == 'transactional' and any(table['engine'] not in (None, 'InnoDB') for table in tables):
                        raise RuntimeError('Nontransactional tables require explicit global-lock backup mode')
                    captured: TenantRecord = {
                        'domain': domain, 'database': database, 'tables': tables,
                        'artifact': f'tenant-{len(tenants):04d}.sql.gz',
                    }
                    tenants.append(captured)
                    if local:
                        selected_bytes = int(query('SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) '
                                                   'FROM information_schema.TABLES WHERE TABLE_SCHEMA=' + expression))
            if not tenants and not (full_server and controls):
                raise RuntimeError('Required tenant database inventory is empty')
            size = selected_bytes if local else query('SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) FROM information_schema.TABLES')
            estimated += 4 * int(size)
            inode_count += len(tenants) + 3

        require_space(folder, estimated, inode_count, reserves)
        manifest['capacity_estimate_bytes'] = estimated
        for entry, relative, metadata in config_entries:
            target = folder / relative
            if entry.is_symlink():
                target.symlink_to(os.readlink(entry))
                kind = 'symlink'
            elif entry.is_dir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                kind = 'directory'
            elif entry.is_file():
                shutil.copyfile(entry, target)
                target.chmod(0o600)
                artifacts.append(artifact_record(folder, target, 'configuration'))
                kind = 'file'
            else:
                raise RuntimeError('Unsupported configuration file type')
            item: ConfigurationEntry = {
                'path': relative.as_posix(), 'type': kind, 'mode': metadata.st_mode & 0o7777,
                'uid': metadata.st_uid, 'gid': metadata.st_gid,
            }
            if kind == 'symlink':
                item['target'] = os.readlink(entry)
            configuration.append(item)
        for tenant in tenants:
            options = {'local': True} if selected_tenant is not None else {}
            if coordinates:
                options['coordinates'] = True
            dump_sql(dump_tool, folder / tenant['artifact'], [tenant['database']], consistency == 'global-lock', **options)
            artifacts.append(artifact_record(folder, folder / tenant['artifact'], 'tenant_sql'))
        if require_mariadb and full_server:
            path = folder / 'full-server.sql.gz'
            dump_sql(dump_tool, path, [], global_lock=True)
            artifacts.append(artifact_record(folder, path, 'full_server_sql'))
        manifest['full_server_logical'] = bool(require_mariadb and full_server)
        manifest['finished_at'] = utc_now()
        manifest['verification'] = 'structurally_verified'
        # Sync closed artifact bytes before publishing the manifest or directory.
        for record in artifacts:
            with open(folder / record['path'], 'rb') as stream:
                os.fsync(stream.fileno())
        candidate = folder / 'manifest.pending'
        candidate.write_text(json.dumps(manifest, indent=2) + '\n')
        candidate.chmod(0o600)
        with open(candidate, 'rb') as stream:
            os.fsync(stream.fileno())
        candidate.rename(folder / 'manifest.json')
        verify_backup(folder)
        for directory in sorted((p for p in folder.rglob('*') if p.is_dir() and not p.is_symlink()), reverse=True):
            sync_directory(directory)
        sync_directory(folder)
        if os.path.lexists(destination):
            raise FileExistsError(destination)
        folder.rename(destination)
        published = True
        sync_directory(destination.parent)
        return str(destination)
    except BaseException:
        # A failed durability acknowledgement must not leave a complete marker.
        ((destination if published else folder) / 'manifest.json').unlink(missing_ok=True)
        raise


def retention_record(path: Path) -> dict[str, object]:
    """Read a private retention dependency receipt.
    Why: Collection must preserve sets referenced by incomplete operations.
    Args: path identifies the recovery record under review.
    How: Check file type, owner, permissions and a one MiB limit before decoding the phase.
    Returns: A record with a string phase. Unsafe metadata or invalid JSON stops collection.
    """
    metadata = path.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077 or metadata.st_size > 1024 * 1024):
        raise ValueError(f"Review recovery record permissions or size at {path}")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not isinstance(data.get("phase"), str):
        raise ValueError(f"Review unrecognized recovery record at {path}")
    return data


def expire_nightly_set(folder: Path, sidecar: Path, lock: MaintenanceLock) -> None:
    """Retire a verified set under its existing private operation sidecar.
    Why: An interrupted removal must resume using the original list of owned artifacts.
    Args: folder is the eligible set, sidecar holds its receipt and lock owns the host maintenance lease.
    How: Bind the manifest with a hard link, move the set, verify ownership and remove only listed entries.
    Returns: None after cleanup. Ambiguous state or I/O errors leave evidence for review or retry.
    """
    lock.require_held()
    trash = sidecar / "expired-backup"
    archive = sidecar / "expired-manifest.json"
    source = trash if os.path.lexists(trash) else folder
    if (source.is_symlink() or not source.is_dir() or source.stat().st_uid != os.geteuid()
            or source.stat().st_mode & 0o077 or trash == source and os.path.lexists(folder)):
        raise ValueError(f"Review ambiguous nightly backup at {source}")
    # Path.is_mount() misses same-device bind mounts on Linux. Never walk into a mounted tree.
    prefix = os.fsencode(source)
    for line in Path("/proc/self/mountinfo").read_bytes().splitlines():
        mount = re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), line.split()[4])
        if mount == prefix or mount.startswith(prefix + b"/"):
            raise ValueError(f"Review mounted nightly backup at {source}")
    manifest_path = source / "manifest.json"
    if os.path.lexists(archive):
        if not stat.S_ISREG(archive.lstat().st_mode) or archive.stat().st_uid != os.geteuid():
            raise ValueError(f"Review archived manifest at {archive}")
        if not os.path.lexists(manifest_path) and source == trash:
            trash.rmdir()  # Only the empty directory can remain after removing its manifest.
            sync_directory(sidecar)
            return
        if manifest_path.is_symlink() or not manifest_path.samefile(archive):
            raise ValueError(f"Review changed nightly manifest at {source}")
    elif source == trash:
        raise ValueError(f"Review unrecognized retention directory at {trash}")
    if manifest_path.is_symlink() or not stat.S_ISREG(manifest_path.lstat().st_mode):
        raise ValueError(f"Review nightly manifest at {source}")
    manifest = verify_backup(source) if source == folder else _read_manifest(archive)
    if manifest.get("backup_id") != folder.name:
        raise ValueError(f"Review backup identity at {source}")
    owned = {Path("manifest.json"), *(Path(row["path"]) for row in manifest["artifacts"]),
             *(Path(row["path"]) for row in manifest["configuration"])}
    owned.update(parent for entry in tuple(owned) for parent in entry.parents)
    entries = list(source.rglob("*"))
    if any(item.relative_to(source) not in owned for item in entries):
        raise ValueError(f"Review unlisted files in {source}")
    if source == folder:
        if not os.path.lexists(archive):
            os.link(manifest_path, archive)
            sync_directory(sidecar)
        folder.rename(trash)
        sync_directory(sidecar)
        sync_directory(folder.parent)
    for entry in sorted(entries, key=lambda item: len(item.parts), reverse=True):
        if entry != manifest_path:
            target = trash / entry.relative_to(source)
            if stat.S_ISDIR(target.lstat().st_mode):
                target.rmdir()
            else:
                target.unlink()
    (trash / "manifest.json").unlink()
    trash.rmdir()
    sync_directory(sidecar)


def prune_nightly(root: Path, lock: MaintenanceLock, now: float) -> Path | None:
    """Collect at most one eligible expired nightly set.
    Why: Retention must protect the newest verified set and every active recovery dependency.
    Args: root is the private backup directory, lock owns the host lease and now is Unix time in seconds.
    How: Inspect operation receipts, exclude pinned and recent sets and resume only verified owned removals.
    Returns: The collected path or None. Unknown or unsafe inputs stop collection.
    """
    lock.require_held()
    if not os.path.lexists(root):
        return None
    root_info = root.lstat()
    if (root.resolve() != root or not stat.S_ISDIR(root_info.st_mode)
            or root_info.st_uid != os.geteuid() or root_info.st_mode & 0o022):
        raise ValueError(f"Review backup directory ownership at {root}")

    candidates: list[tuple[Path, Path]] = []
    pins: set[Path] = set()
    records = [*(directory / "restore.json" for directory in root.glob("restore-*") if directory.is_dir() or directory.is_symlink()),
               *root.glob("operations/*/upgrade.json"),
               *(directory / "upgrade.json" for directory in root.glob("pre_upgrade_*.operation"))]
    for path in records:
        if (path.parent.resolve() != path.parent or path.parent.stat().st_uid != os.geteuid()
                or path.parent.stat().st_mode & 0o022):
            raise ValueError(f"Review linked recovery directory at {path.parent}")
        data = retention_record(path)
        if path.name == "upgrade.json" and (type(data.get("schema_version")) is not int
                or data["schema_version"] != 1 or data.get("kind") != "upgrade"):
            raise ValueError(f"Review unsupported upgrade record at {path}")
        if data["phase"] != "complete":
            fields = ("source", "checkpoint") if path.name == "restore.json" else ("backup",)
            if not data.get(fields[0]):
                raise ValueError(f"Review incomplete recovery reference at {path}")
            for field in fields:
                ref = data.get(field)
                if ref is None:
                    continue
                if not isinstance(ref, str) or not Path(ref).is_absolute():
                    raise ValueError(f"Review invalid recovery reference at {path}")
                pins.add(Path(ref).resolve())
            continue
        sidecar = path.parent
        if not re.fullmatch(r"pre_upgrade_[0-9]{8}_[0-9]{6}\.operation", sidecar.name):
            continue
        folder = sidecar.with_suffix("")
        parent_pid = data.get("nightly_parent")
        if (type(parent_pid) is int and parent_pid > 0 and data.get("backup") == str(folder)
                and sidecar.stat().st_uid == os.geteuid()
                and stat.S_IMODE(sidecar.stat().st_mode) == 0o700):
            candidates.append((folder, path))

    candidates.sort(reverse=True)
    # A completed receipt alone cannot establish the last usable recovery point.
    latest = next((folder for folder, _ in candidates if folder.is_dir() and not folder.is_symlink()), None)
    if latest is None or len(candidates) < 2:
        return None
    cutoff = now - 8 * 86400  # Same full-day boundary as the former find -mtime +7 policy.
    for folder, receipt in reversed(candidates):
        trash = receipt.parent / "expired-backup"
        if folder == latest or any(ref.is_relative_to(folder) or ref.is_relative_to(trash) for ref in pins):
            continue
        if receipt.stat().st_mtime > cutoff:
            continue
        if not os.path.lexists(trash) and not os.path.lexists(folder):
            continue  # A previously collected set retains its operation history.
        if trash.is_symlink() or folder.is_symlink() or (trash.exists() and folder.exists()):
            raise ValueError(f"Review ambiguous expired set at {folder}")
        if folder.exists() and max(folder.stat().st_mtime, (folder / "manifest.json").stat().st_mtime) > cutoff:
            continue
        last_manifest = (latest / "manifest.json").lstat()
        if (not stat.S_ISREG(last_manifest.st_mode) or last_manifest.st_uid != os.geteuid()
                or latest.stat().st_uid != os.geteuid() or latest.stat().st_mode & 0o077
                or last_manifest.st_mode & 0o077 or verify_backup(latest).get("backup_id") != latest.name):
            raise ValueError("Newest verified backup does not match its directory")
        expire_nightly_set(folder, receipt.parent, lock)
        return folder
    return None


def main() -> int:
    """Dispatch backup capture or nightly retention from the command line.
    Why: Upgrade jobs need a verified directory and the watcher needs bounded retention.
    Args: None. Read command arguments and scoping variables from the process.
    How: Acquire or adopt the host lease for capture and retention.
    Returns: Zero on success, the busy exit code on contention or one on operational failure.
    """
    if sys.argv[1:] == ["--prune-nightly"]:
        test_root = os.environ.get("LEANSTACK_ROOT") or None
        try:
            with MaintenanceLock(test_root=test_root) as lease:
                removed = prune_nightly(Path(test_root or "/") / "var/backups/lsctl", lease, time.time())
            if removed:
                print(f"Expired completed nightly backup {removed.name}")
            return 0
        except MaintenanceBusy as error:
            print(str(error), file=sys.stderr)
            return BUSY_EXIT
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, sqlite3.Error) as error:
            print(f"ERROR: Nightly retention stopped: {error}", file=sys.stderr)
            return 1
    from capacity import CapacityShortfall
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination')
    parser.add_argument('--root', default='')
    parser.add_argument('--source', default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument('--consistency', choices=('transactional', 'global-lock'), default='transactional')
    args = parser.parse_args()
    root = Path(args.root or '/')
    try:
        with MaintenanceLock(test_root=root if root != Path('/') else None):
            controls = {target: root / source for target, source in
                        [('sites.db', 'var/lib/lsctl/sites.db'), ('sites_cpctl.db', 'var/lib/cpctl/sites.db')]
                        if (root / source).is_file()}
            if os.environ.get('LEANSTACK_DB'):
                controls['sites.db'] = Path(os.environ['LEANSTACK_DB'])
            configs = {name: root / 'etc' / name for name in ('angie', 'php', 'mysql', 'valkey', 'leanstack')
                       if (root / 'etc' / name).exists()}
            print(create_backup(args.destination, controls, configs, args.source,
                                require_mariadb='mysql' in configs, full_server=True, consistency=args.consistency))
    except MaintenanceBusy as error:
        print(str(error), file=sys.stderr)
        return BUSY_EXIT
    except Exception as error:
        detail = str(error) if isinstance(error, (RuntimeError, CapacityShortfall)) else type(error).__name__
        print(f'ERROR: Required backup failed: {detail}; incomplete set retained.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
