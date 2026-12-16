"""Prepare one registered site's database at an inclusive MariaDB transaction. Never applies live SQL."""
import argparse
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass

import restore_tenant_dbs as restore
import backup
from capacity import CapacityShortfall, MIB, host_reserves, require_space
from maintenance import BUSY_EXIT, MaintenanceBusy, MaintenanceLock
from pitr_chain import ChainError, Position, commits, fingerprint, names
from recovery import read_private_file
from storage import private_directory


@dataclass(frozen=True)
class Writer:
    """Live local single-writer identity and absolute binary log basename."""
    server: int
    basename: Path

    def position(self, name: str, offset: int) -> Position:
        """Resolve one observed byte offset to a native MariaDB sequence.
        Why: Reading the current GTID after a dump can include later commits.
        Args: name is a source log filename and offset is the first byte after the checkpoint.
        How: Validate the filename and ask MariaDB for the historical GTID at that offset.
        Returns: The exact domain-zero position or a refusal for missing or foreign history.
        """
        Position(name, offset, self.server, 0)
        if name[:-7] != self.basename.name:
            raise ChainError("Log basename changed")
        value = query(f"SELECT BINLOG_GTID_POS('{name}',{offset})")
        match = re.fullmatch(fr"0-{self.server}-([0-9]+)", value)
        if not match:
            raise ChainError("Need an established single-writer GTID history")
        return Position(name, offset, self.server, int(match[1]))

    def head(self) -> Position:
        """Check the current unfiltered binlog endpoint.
        Why: A filtered server cannot prove full tenant coverage.
        Args: None.
        How: Require only the filename and offset in SHOW MASTER STATUS.
        Returns: A committed high-water mark or a refusal if filters are present.
        """
        fields = query("SHOW MASTER STATUS").split("\t")
        if len(fields) != 2:
            raise ChainError("Binary logging must be unfiltered")
        return self.position(fields[0], int(fields[1]))


def query(sql: str) -> str:
    """Read local MariaDB metadata.
    Why: Preflight and the snapshot must use the same server.
    Args: sql is a fixed or identifier-validated statement.
    How: Invoke the local socket client without option files or raw diagnostics.
    Returns: Tab-delimited rows or an exception on query failure.
    """
    return subprocess.run(["mariadb", "--no-defaults", "--protocol=socket", "-uroot", "-NBr", "-e", sql],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                          check=True, timeout=60).stdout.strip()


def writer() -> Writer:
    """Require explicit operator configuration before capture.
    Why: Logging, commit durability and a local single-writer topology are separate decisions.
    Args: None.
    How: Check live format, durability, domain, replication state and absolute basename.
    Returns: The selected writer or a fixed diagnostic without changing any settings.
    """
    if query("SELECT @@log_bin") != "1":
        raise ChainError("Binary logging disabled. Backup-only recovery")
    values = query("SELECT @@version,@@server_id,@@log_bin_basename,@@global.binlog_format,"
                   "@@global.binlog_row_image,@@global.binlog_checksum,@@global.sync_binlog,"
                   "@@global.innodb_flush_log_at_trx_commit,@@global.gtid_strict_mode,"
                   "@@global.gtid_domain_id,@@global.log_slave_updates,@@global.wsrep_on").split("\t")
    version, server, basename, *policy = values
    if (not version.startswith("10.11.") or "MariaDB" not in version or not Path(basename).is_absolute()
            or policy != ["ROW", "FULL", "CRC32", "1", "1", "1", "0", "0", "0"]
            or query("SHOW ALL SLAVES STATUS")):
        raise ChainError("Need a durable standalone MariaDB 10.11 writer with strict GTIDs and FULL ROW CRC32")
    return Writer(int(server), Path(basename))


def document(path: Path) -> dict[str, object]:
    """Load bounded operator metadata.
    Why: A manifest must be private and must describe one object.
    Args: path names an existing root-owned JSON file.
    How: Use the recovery reader and reject other JSON shapes.
    Returns: Raw fields for validation by the consumer.
    """
    data = json.loads(read_private_file(path, 16 * MIB))
    if not isinstance(data, dict):
        raise ChainError("Invalid recovery metadata")
    return data


def save(path: Path, data: dict[str, object]) -> None:
    """Write private staging metadata.
    Why: Only a fully verified directory can become visible at the requested destination.
    Args: path belongs to unpublished scratch and data is a manifest or receipt.
    How: Serialize deterministic JSON under the CLI's private umask.
    Returns: None. Write failures prevent publication.
    """
    path.write_text(json.dumps(data, sort_keys=True) + "\n")


def coordinate(dump: Path) -> tuple[str, int]:
    """Read the actual snapshot boundary.
    Why: Separate wall-clock observations cannot identify the start of a consistent view.
    Args: dump is the verified selected-site gzip.
    How: Require one commented master position in the MariaDB preamble before the first schema.
    Returns: The source basename with sequence suffix and byte offset.
    """
    with gzip.open(dump) as source:
        header = source.read(65536).split(b"\nCREATE DATABASE", 1)[0]
    matches = re.findall(rb"^-- CHANGE MASTER TO MASTER_LOG_FILE='([^'\n]+)', MASTER_LOG_POS=([0-9]+);$",
                         header, re.MULTILINE)
    if len(matches) != 1:
        raise ChainError("Missing or ambiguous dump coordinate")
    return matches[0][0].decode("ascii"), int(matches[0][1])


def capture(folder: Path, domain: str) -> dict[str, object]:
    """Publish a consistent InnoDB base with its exact log identity.
    Why: A filename alone can be reused after a reset.
    Args: folder is a new private staging path and domain selects a registered site.
    How: Check hazards, request master data from the transactional dump and bind its log prefix.
    Returns: The site and observed anchor GTID. No server settings change.
    """
    live = writer()
    live.head()
    registry = restore.control_file()
    site = restore.registered_site(registry, domain)
    if query(restore.target_hazards(site["db_name"])) != "0":
        raise ChainError("Need isolated InnoDB base tables without server-side objects")
    backup.create_backup(folder, {"sites.db": registry}, {}, restore.SOURCE, require_mariadb=True,
                         selected_tenant=domain, coordinates=True)
    _, artifact, _ = restore.selection(folder, site)
    if writer() != live or query(restore.target_hazards(site["db_name"])) != "0":
        raise ChainError("Source changed during capture")
    start = live.position(*coordinate(folder / artifact["path"]))
    with (live.basename.parent / start.name).open("rb") as stream:
        prefix = fingerprint(stream, start.offset)
    metadata = document(folder / "manifest.json")
    metadata["pitr_base"] = {"position": asdict(start), "prefix": prefix}
    save(folder / "manifest.json", metadata)
    return {"site": domain, "base": start.gtid}


@dataclass(frozen=True)
class Base:
    """Verified original artifacts, selected schema and exact start position."""
    site: restore.Site
    position: Position
    prefix: str
    sql: backup.ArtifactRecord


def read_base(folder: Path) -> Base:
    """Revalidate the dumper's position against the stored anchor.
    Why: A generic logical backup is insufficient for replay.
    Args: folder contains the original private selected-site snapshot.
    How: Verify v1 artifacts, registration, schema, engine, position and prefix digest shape.
    Returns: Validated base fields or a refusal before decoding row data.
    """
    private_directory(folder)
    manifest = document(folder / "manifest.json")
    domain, anchor = manifest["selected_tenant"], manifest["pitr_base"]
    if not isinstance(domain, str) or not isinstance(anchor, dict) or not isinstance(anchor["position"], dict):
        raise ChainError("Invalid PITR base")
    position = Position(**anchor["position"])
    prefix = anchor["prefix"]
    if not isinstance(prefix, str) or not re.fullmatch("[0-9a-f]{64}", prefix):
        raise ChainError("Invalid log fingerprint")
    restore.private(folder / "sites.db")
    site = restore.registered_site(folder / "sites.db", domain)
    _, artifact, _ = restore.selection(folder, site)
    if (artifact["path"] != "tenant-0000.sql.gz" or coordinate(folder / artifact["path"]) != (position.name, position.offset)
            or restore.version(manifest.get("database_version")) != ("10", "11")):
        raise ChainError("Incompatible base or coordinate")
    return Base(site, position, prefix, artifact)


def seal(source: Path, folder: Path) -> None:
    """Copy a base and all required source bytes into a standalone host set.
    Why: Independent log expiry must not strand an archived checkpoint.
    Args: source is an immutable base and folder is private unpublished scratch.
    How: Bound the live tail by one observation, copy complete earlier rotations and inventory all bytes.
    Returns: None. Missing files, space shortfalls and changed endpoints abort publication.
    """
    base = read_base(source)
    live = writer()
    start = base.position
    if live.position(start.name, start.offset) != start:
        raise ChainError("Source GTID at the dump changed")
    started = backup.utc_now()
    end = live.head()
    segments = names(start, end)
    folder.mkdir(mode=0o700)
    (folder / "base").mkdir(mode=0o700)
    reserves = host_reserves(Path("/"))
    files = ["manifest.json", "sites.db", base.sql["path"]]
    require_space(folder, sum((source / item).stat().st_size for item in files), len(segments) + 8, reserves)
    for item in files:
        shutil.copyfile(source / item, folder / "base" / item)
    for name in segments:
        path = live.basename.parent / name
        if path.is_symlink() or not path.is_file():
            raise ChainError("Missing required binary log")
        remaining = end.offset if name == end.name else path.stat().st_size
        require_space(folder, remaining, 1, reserves)
        with path.open("rb") as stream, (folder / name).open("xb") as output:
            while remaining:
                chunk = stream.read(min(MIB, remaining))
                if not chunk:
                    raise ChainError("Truncated source log")
                output.write(chunk)
                remaining -= len(chunk)
    if writer() != live or live.position(end.name, end.offset) != end:
        raise ChainError("Source changed during sealing")
    save(folder / "chain.json", {"end": asdict(end), "observed": started})
    members = ["base/" + name for name in files] + ["chain.json", *segments]
    save(folder / "manifest.json", {"schema_version": 1, "verification": "structurally_verified",
         "started_at": started, "finished_at": backup.utc_now(), "configuration": [], "tenants": [],
         "full_server_logical": False, "mariadb_required": False,
         "artifacts": [backup.artifact_record(folder, folder / item, "pitr") for item in members]})


def inspect(folder: Path, target: str | None) -> tuple[Base, Position, dict[str, object]]:
    """Check the complete archive even when requesting an earlier cutoff.
    Why: A matching early transaction does not establish continuity through the advertised endpoint.
    Args: folder is the host archive and target is an exact inclusive tenant GTID or None for latest.
    How: Verify manifests, require all members, scan through the last XID and compare the UTC checkpoint age.
    Returns: Base, selected position and a sanitized local coverage report.
    """
    private_directory(folder)
    manifest = backup.verify_backup(folder)
    chain = document(folder / "chain.json")
    if not isinstance(chain["end"], dict) or not isinstance(chain["observed"], str):
        raise ChainError("Invalid log endpoint")
    end = Position(**chain["end"])
    observed = datetime.fromisoformat(chain["observed"])
    base = read_base(folder / "base")
    started = document(folder / "base/manifest.json")["finished_at"]
    if not isinstance(started, str) or not datetime.fromisoformat(started) <= observed <= datetime.now(timezone.utc):
        raise ChainError("Inconsistent checkpoint clock")
    segments = names(base.position, end)
    expected = {"base/manifest.json", "base/sites.db", "base/" + base.sql["path"], "chain.json", *segments}
    if {record["path"] for record in manifest["artifacts"]} != expected:
        raise ChainError("Incomplete log inventory")
    selected = None
    count = 0
    for commit in commits(folder, base.position, end, base.prefix, base.site["db_name"]):
        count += 1
        if target is None or commit.gtid == target:
            selected = commit
    if selected is None:
        raise ChainError("No matching committed tenant GTID in this chain")
    age = int(time.time() - observed.timestamp())
    return base, selected, {"site": base.site["domain"], "base": base.position.gtid, "endpoint": end.gtid,
                            "inclusive": selected.gtid, "tenant_commits": count, "segments": len(segments),
                            "checkpoint_utc": observed.isoformat(), "age_seconds": age,
                            "target_seconds": 300, "local": "stale" if age > 300 else "verified",
                            "remote": "unknown", "restore_drill": "unknown"}


def prepare(source: Path, folder: Path, base: Base, stop: Position) -> None:
    """Materialize a new selected-site OP-02 input without access to the live server.
    Why: Privileged row events must never be applied on the host database.
    Args: source is the verified set, folder is unpublished scratch, base identifies the schema and stop ends at XID.
    How: Decode only the requested range, import into a private transient unit, then hash the resulting logical dump.
    Returns: None. Decoder, service or dump failure prevents publication.
    """
    folder.mkdir(mode=0o700)
    original = source / "base"
    database = base.site["db_name"]
    logs = [str(source / name) for name in names(base.position, stop)]
    reserves = host_reserves(Path("/"))
    budget = 4 * (base.sql["size"] + sum(Path(path).stat().st_size for path in logs))
    require_space(folder, budget + (original / "sites.db").stat().st_size, 10, reserves)
    require_space(Path("/var/tmp"), budget + 256 * MIB, 512, reserves)
    sql = folder / base.sql["path"]
    with tempfile.TemporaryFile(dir=folder) as batch, tempfile.TemporaryFile(dir=folder) as raw:
        restore.stage_import(original / sql.name, base.sql, batch, folder, reserves)
        batch.seek(0, os.SEEK_END)
        batch.write(b"\n")
        batch.flush()
        subprocess.run(["mariadb-binlog", "--no-defaults", "--verify-binlog-checksum", "--skip-annotate-row-events",
                        f"--database={database}", f"--start-position={base.position.offset}",
                        f"--stop-position={stop.offset}", *logs], stdout=batch, stderr=subprocess.DEVNULL,
                       check=True, timeout=600)
        batch.seek(0)
        subprocess.run(["systemd-run", "--quiet", "--pipe", "--wait", "--collect", "-p", "DynamicUser=yes",
                        "-p", "PrivateNetwork=yes", "-p", "PrivateTmp=yes", "-p", "RuntimeMaxSec=1500",
                        "-p", "MemoryMax=512M", "-p", "NoNewPrivileges=yes", "-p", "ProtectHome=yes",
                        "-p", "InaccessiblePaths=-/run/mysqld -/var/lib/mysql",
                        "/usr/bin/python3", "-I", "/etc/lsctl/lib/pitr_worker.py", database],
                       stdin=batch, stdout=raw, stderr=subprocess.DEVNULL, check=True, timeout=1530)
        raw.seek(0)
        with gzip.open(sql, "xb") as output:
            shutil.copyfileobj(raw, output, MIB)
    shutil.copyfile(original / "sites.db", folder / "sites.db")
    metadata = document(original / "manifest.json")
    del metadata["pitr_base"]
    metadata["pitr_inclusive"] = stop.gtid
    metadata["pitr_source_sha256"] = backup.artifact_record(source, source / "manifest.json", "chain")["sha256"]
    metadata["artifacts"] = [backup.artifact_record(folder, sql, "tenant_sql"),
                             backup.artifact_record(folder, folder / "sites.db", "control_sqlite")]
    save(folder / "manifest.json", metadata)
    restore.selection(folder, base.site)


def execute(args: argparse.Namespace) -> dict[str, object]:
    """Stage a single job under maintenance ownership.
    Why: Failure or cancellation must not expose a partial result as a usable point.
    Args: args contains one parsed command and absolute private paths.
    How: Verify inputs, run the selected workflow and sync a new destination without replacing existing state.
    Returns: A sanitized result. Failed inspection or staging leaves source and live databases intact.
    """
    if args.action == "status":
        return {"writer": "ready", "head": writer().head().gtid, "coverage": "unknown"}
    if args.action == "inspect":
        return inspect(args.source, args.gtid)[2]
    destination = Path(args.destination)
    private_directory(destination.parent)
    if os.path.lexists(destination):
        raise ChainError("Destination already exists")
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        stage = Path(scratch) / "capture"
        if args.action == "base":
            result = capture(stage, args.site)
        elif args.action == "seal":
            seal(args.source, stage)
            _, _, result = inspect(stage, None)
        else:
            base, stop, result = inspect(args.source, args.gtid)
            prepare(args.source, stage, base, stop)
        manifest = backup.verify_backup(stage)
        for name in ["manifest.json", *(record["path"] for record in manifest["artifacts"])]:
            with (stage / name).open("rb") as stream:
                os.fsync(stream.fileno())
        if args.action == "seal":
            backup.sync_directory(stage / "base")
        backup.sync_directory(stage)
        if os.path.lexists(destination):
            raise ChainError("Destination changed")
        stage.rename(destination)
        backup.sync_directory(destination.parent)
        return result


def main() -> int:
    """Expose the explicit recovery steps through both CLI names.
    Why: Operators need clear failure boundaries without SQL, credentials or native diagnostics.
    Args: None. Read command arguments and set private permissions.
    How: Validate one job, acquire the host lease and report elapsed time on success.
    Returns: Zero on success, busy on contention and nonzero for refusal or failure.
    """
    parser = argparse.ArgumentParser(prog="lsctl db:pitr", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status", help="check live writer prerequisites without changing settings")
    base = commands.add_parser("base", help="capture a consistent registered site and log anchor")
    base.add_argument("site")
    base.add_argument("destination", type=Path)
    seal_job = commands.add_parser("seal", help="archive a base and complete log range for host operators")
    seal_job.add_argument("source", type=Path)
    seal_job.add_argument("destination", type=Path)
    show = commands.add_parser("inspect", allow_abbrev=False, help="verify all logs and locate a tenant commit")
    show.add_argument("source", type=Path)
    show.add_argument("--gtid", help="exact inclusive GTID, default latest tenant commit")
    job = commands.add_parser("prepare", help="stage a new db:restore input without modifying live data")
    job.add_argument("source", type=Path)
    job.add_argument("gtid", help="inclusive tenant GTID, e.g. 0-1-123")
    job.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    started = time.monotonic()
    try:
        with MaintenanceLock():
            result = execute(args)
        print(json.dumps({**result, "elapsed_seconds": round(time.monotonic() - started, 3)}, sort_keys=True))
        return 0
    except MaintenanceBusy:
        print("Host maintenance busy", file=sys.stderr)
        return BUSY_EXIT
    except ChainError as error:
        print(f"PITR refused: {error}", file=sys.stderr)
    except CapacityShortfall:
        print("PITR refused: insufficient space after reserves", file=sys.stderr)
    except subprocess.SubprocessError:
        print("PITR stopped: check MariaDB client, log decoding or isolated replay", file=sys.stderr)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error, EOFError):
        print("PITR refused: check private inputs, base, complete log chain and destination", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
