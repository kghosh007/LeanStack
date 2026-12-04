"""Private, structurally verified upgrade backups. Restore drills remain mandatory."""
import argparse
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

from db import backup as sqlite_backup
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sync_directory(path: Path | str) -> None:
    """Persist directory entry changes or propagate the filesystem error to the writer."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def artifact_record(folder, path, kind):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return {'path': Path(path).relative_to(folder).as_posix(), 'type': kind,
            'size': Path(path).stat().st_size, 'sha256': digest.hexdigest()}


def verify_sql(path, databases):
    """Check gzip CRC/EOF and standard dump framing, never split arbitrary SQL."""
    head, tail, size = b'', b'', 0
    with gzip.open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            head = (head + chunk)[:65536]
            tail = (tail + chunk)[-65536:]
            size += len(chunk)
    if not size or not any(header in head for header in (b'-- MariaDB dump', b'-- MySQL dump')):
        raise RuntimeError('SQL dump header is missing')
    if not tail.rstrip().splitlines()[-1].startswith(b'-- Dump completed on '):
        raise RuntimeError('SQL dump completion footer is missing')
    # Per-database dumps always carry USE from --databases. Full dumps are labelled
    # separately and are never candidates for direct selected-tenant restore.
    if len(databases) == 1:
        expected = ('USE `' + databases[0].replace('`', '``') + '`;').encode()
        if expected not in head.splitlines():
            raise RuntimeError('SQL dump database identity is missing')


def verify_backup(folder):
    folder = Path(folder)
    manifest = json.loads((folder / 'manifest.json').read_text())
    if manifest.get('schema_version') != 1 or manifest.get('verification') != 'structurally_verified':
        raise RuntimeError('Unsupported or incomplete backup manifest')
    artifacts = {}
    for record in manifest['artifacts']:
        relative = Path(record['path'])
        if relative.is_absolute() or '..' in relative.parts or record['path'] in artifacts:
            raise RuntimeError('Invalid backup artifact path')
        path = folder / relative
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(folder.resolve()):
            raise RuntimeError('Missing or invalid backup artifact')
        if artifact_record(folder, path, record['type']) != record:
            raise RuntimeError('Backup artifact size/checksum mismatch')
        artifacts[record['path']] = record
    seen = set()
    for tenant in manifest['tenants']:
        if tenant['database'] in seen:
            raise RuntimeError('Duplicate tenant database')
        seen.add(tenant['database'])
        record = artifacts.get(tenant['artifact'])
        if not record or record['type'] != 'tenant_sql':
            raise RuntimeError('Missing tenant SQL artifact')
        verify_sql(folder / record['path'], [tenant['database']])
    if manifest['mariadb_required'] and not seen:
        raise RuntimeError('Required tenant database inventory is empty')
    if manifest['mariadb_required']:
        expected = set()
        for record in artifacts.values():
            if record['type'] == 'control_sqlite':
                with closing(sqlite3.connect((folder / record['path']).resolve().as_uri() + '?mode=ro', uri=True)) as connection:
                    expected.update(connection.execute('SELECT domain, db_name FROM sites').fetchall())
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
            verify_sql(folder / record['path'], [])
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
        path = folder / relative
        if item['type'] == 'symlink':
            if not path.is_symlink() or os.readlink(path) != item['target']:
                raise RuntimeError('Configuration symlink mismatch')
        elif item['type'] == 'directory':
            if path.is_symlink() or not path.is_dir():
                raise RuntimeError('Configuration directory mismatch')
        elif item['type'] != 'file' or item['path'] not in artifacts:
            raise RuntimeError('Missing configuration artifact')
    return manifest


def run_query(client, sql, *, local=False):
    """Return root query output using the local socket when requested."""
    options = ['--protocol=socket'] if local else []
    result = subprocess.run([client, *options, '--user=root', '--batch', '--skip-column-names', '--raw',
                             '--execute', sql], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError('MariaDB backup inventory query failed')
    return result.stdout.strip()


def dump_sql(dump_tool, path, databases, global_lock=False, *, local=False):
    """Write and verify a complete SQL artifact for the requested databases."""
    options = ['--user=root', '--opt', '--skip-force', '--quick', '--routines', '--events', '--triggers', '--hex-blob',
               '--comments', '--dump-date', '--lock-all-tables' if global_lock else '--single-transaction']
    options += ['--databases', *databases] if databases else ['--all-databases']
    if local:
        options.insert(0, '--protocol=socket')
    raw_path = path.with_suffix('.raw')
    try:
        # Disk-backed stderr avoids pipe deadlocks and never exposes SQL/credentials.
        with open(raw_path, 'xb') as raw, tempfile.TemporaryFile() as errors:
            os.chmod(raw_path, 0o600)
            result = subprocess.run([dump_tool, *options], stdout=raw, stderr=errors, timeout=600)
            if result.returncode:
                raise RuntimeError('MariaDB dump failed')
        with open(raw_path, 'rb') as raw, gzip.open(path, 'xb') as compressed:
            os.chmod(path, 0o600)
            shutil.copyfileobj(raw, compressed, length=1024 * 1024)
        verify_sql(path, databases)
    finally:
        raw_path.unlink(missing_ok=True)


def create_backup(destination, control_databases, config_roots, source_dir,
                  require_mariadb=False, full_server=False, consistency='transactional', *, selected_tenant=None):
    """Publish a new backup directory only after every required artifact verifies.

    Caller holds maintenance ownership. Incomplete directories survive failures for
    diagnosis. Filesystem sync requests do not establish power-loss recoverability.
    """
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
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=f'.{destination.name}.incomplete-', dir=destination.parent))
    manifest = {'schema_version': 1, 'backup_id': destination.name, 'started_at': utc_now(),
                'finished_at': None, 'source_revision': 'unknown', 'package_versions': {},
                'database_version': None, 'artifacts': [], 'tenants': [], 'configuration': [],
                'control_databases': {},
                'mariadb_required': require_mariadb, 'consistency': consistency,
                'verification': 'incomplete'}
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
        for name, root in config_roots.items():
            root = Path(root)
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
            sqlite_backup(str(source_path), str(folder / name))
            manifest['control_databases'][name] = str(source_path)
            estimated += (folder / name).stat().st_size
            manifest['artifacts'].append(artifact_record(folder, folder / name, 'control_sqlite'))
        if require_mariadb:
            dump_tool = shutil.which('mariadb-dump') or shutil.which('mysqldump')
            client = shutil.which('mariadb') or shutil.which('mysql')
            if not dump_tool or not client:
                raise RuntimeError('Required MariaDB backup tool unavailable')
            local = selected_tenant is not None
            def query(sql):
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
                with closing(sqlite3.connect((folder / name).as_uri() + '?mode=ro', uri=True)) as connection:
                    rows = connection.execute('SELECT domain, db_name FROM sites').fetchall()
                for domain, database in rows:
                    if not domain or not database or database.startswith('-') or domain in seen_domains or database in seen_databases:
                        raise RuntimeError('Empty or duplicate tenant database inventory')
                    seen_domains.add(domain)
                    seen_databases.add(database)
                    if local and domain != selected_tenant:
                        continue
                    expression = 'CONVERT(0x' + database.encode().hex() + ' USING utf8mb4)'
                    tables = [json.loads(line) for line in query(
                        "SELECT JSON_OBJECT('name', TABLE_NAME, 'engine', ENGINE, 'type', TABLE_TYPE) "
                        'FROM information_schema.TABLES WHERE TABLE_SCHEMA=' + expression + ' ORDER BY TABLE_NAME').splitlines()]
                    if consistency == 'transactional' and any(table['engine'] not in (None, 'InnoDB') for table in tables):
                        raise RuntimeError('Nontransactional tables require explicit global-lock backup mode')
                    manifest['tenants'].append({'domain': domain, 'database': database, 'tables': tables,
                                                'artifact': f'tenant-{len(manifest["tenants"]):04d}.sql.gz'})
                    if local:
                        selected_bytes = int(query('SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) '
                                                   'FROM information_schema.TABLES WHERE TABLE_SCHEMA=' + expression))
            if not manifest['tenants']:
                raise RuntimeError('Required tenant database inventory is empty')
            size = selected_bytes if local else query('SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) FROM information_schema.TABLES')
            estimated += 4 * int(size)
            inode_count += len(manifest['tenants']) + 3

        space = os.statvfs(folder)
        if space.f_bavail * space.f_frsize < estimated or (space.f_favail >= 0 and space.f_favail < inode_count):
            raise OSError('Insufficient backup capacity (estimated bytes/inodes)')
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
                manifest['artifacts'].append(artifact_record(folder, target, 'configuration'))
                kind = 'file'
            else:
                raise RuntimeError('Unsupported configuration file type')
            item = {'path': relative.as_posix(), 'type': kind, 'mode': metadata.st_mode & 0o7777,
                    'uid': metadata.st_uid, 'gid': metadata.st_gid}
            if kind == 'symlink':
                item['target'] = os.readlink(entry)
            manifest['configuration'].append(item)
        for tenant in manifest['tenants']:
            options = {'local': True} if selected_tenant is not None else {}
            dump_sql(dump_tool, folder / tenant['artifact'], [tenant['database']], consistency == 'global-lock', **options)
            manifest['artifacts'].append(artifact_record(folder, folder / tenant['artifact'], 'tenant_sql'))
        if require_mariadb and full_server:
            path = folder / 'full-server.sql.gz'
            dump_sql(dump_tool, path, [], global_lock=True)
            manifest['artifacts'].append(artifact_record(folder, path, 'full_server_sql'))
        manifest['full_server_logical'] = bool(require_mariadb and full_server)
        manifest['finished_at'] = utc_now()
        manifest['verification'] = 'structurally_verified'
        # Sync closed artifact bytes before publishing the manifest or directory.
        for record in manifest['artifacts']:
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
    """Read a bounded private recovery receipt. Unreadable dependencies stop collection."""
    metadata = path.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077 or metadata.st_size > 1024 * 1024):
        raise ValueError(f"Review recovery record permissions or size at {path}")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not isinstance(data.get("phase"), str):
        raise ValueError(f"Review unrecognized recovery record at {path}")
    return data


def expire_nightly_set(folder: Path, sidecar: Path, lock: MaintenanceLock) -> None:
    """Retire one verified set, retaining its original manifest to identify and resume cleanup."""
    from recovery import require_lock
    require_lock(lock)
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
    manifest = verify_backup(source) if source == folder else json.loads(archive.read_bytes())
    if manifest["backup_id"] != folder.name:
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
    """Under pressure remove at most one expired completed nightly set while holding the host lease.

    Retain the newest verified set, open upgrade/restore inputs and all operation sidecars.
    Rename the selected set into its private sidecar before deletion. An interrupted removal
    resumes there. Legacy or unrecognized backup directories are outside this policy.
    """
    from recovery import require_lock
    require_lock(lock)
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
                or last_manifest.st_mode & 0o077 or verify_backup(latest)["backup_id"] != latest.name):
            raise ValueError("Newest verified backup does not match its directory")
        expire_nightly_set(folder, receipt.parent, lock)
        return folder
    return None


def main() -> int:
    """Capture a verified upgrade backup or collect an eligible expired nightly set under lease."""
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination')
    parser.add_argument('--root', default='')
    parser.add_argument('--source', default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument('--consistency', choices=('transactional', 'global-lock'), default='transactional')
    args = parser.parse_args()
    root = Path(args.root or '/')
    controls = {target: root / source for target, source in
                [('sites.db', 'var/lib/lsctl/sites.db'), ('sites_cpctl.db', 'var/lib/cpctl/sites.db')]
                if (root / source).is_file()}
    if os.environ.get('LEANSTACK_DB'):
        controls['sites.db'] = Path(os.environ['LEANSTACK_DB'])
    configs = {name: root / 'etc' / name for name in ('angie', 'php', 'mysql', 'valkey', 'leanstack')
               if (root / 'etc' / name).exists()}
    try:
        print(create_backup(args.destination, controls, configs, args.source,
                            require_mariadb='mysql' in configs, full_server=True, consistency=args.consistency))
    except Exception as error:
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f'ERROR: Required backup failed: {detail}; incomplete set retained.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
