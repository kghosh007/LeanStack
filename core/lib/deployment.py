"""Checked local payload deployment shared by installation and upgrade."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import re
import tempfile


HELPERS = ("db.py", "profiles.py", "maintenance.py", "maintenance.sh", "deployment.py", "backup.py", "recovery.py", "valkey.py")
COMMANDS = ("lsctl", "ls-upgrade", "ls-gatekeeper", "ls-nginx-linter", "ls-cron-queue",
            "ls-cf-sync", "ls-watcher", "ls-autoupdate", "ls-db-tune", "ls-valkey-sockets")
BACKGROUND_UNITS = ("cp-cron.timer", "cp-cf-sync.timer", "ls-gatekeeper.service",
                    "ls-watcher.timer", "ls-autoupdate.timer")
UNIT_ALIASES = {"cp-gatekeeper.service": "ls-gatekeeper.service",
                "ls-cron.service": "cp-cron.service", "ls-cron.timer": "cp-cron.timer"}

# Static Angie readiness only; PHP, database and tenant health need separate checks.
ANGIE_READINESS_CONF = '''# Reserve loopback TCP port 9089 for LeanStack readiness.
server {
    listen 127.0.0.1:9089;
    server_name _;
    access_log off;
    default_type text/plain;
    location = /__leanstack_ready {
        add_header Cache-Control "no-store" always;
        return 200 "leanstack-angie-ready\\n";
    }
    location / { return 444; }
}
'''


def install_file(source, destination, mode=None):
    source, destination = Path(source), Path(destination)
    metadata = source.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"Required payload is not a regular file: {source.name}")
    expected = hashlib.sha256(source.read_bytes()).digest()
    if source.absolute() != destination.absolute():
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".leanstack-deploy-", dir=destination.parent)
        os.close(fd)
        try:
            shutil.copyfile(source, temporary)
            os.chmod(temporary, mode if mode is not None else stat.S_IMODE(metadata.st_mode))
            if hashlib.sha256(Path(temporary).read_bytes()).digest() != expected:
                raise OSError(f"Payload verification failed: {source.name}")
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    if (hashlib.sha256(destination.read_bytes()).digest() != expected
            or hashlib.sha256(source.read_bytes()).digest() != expected):
        raise OSError(f"Payload changed during deployment: {source.name}")


def install_helpers(source, destination):
    source = Path(source)
    # Validate the complete required set before replacing any helper.
    for name in HELPERS:
        if not stat.S_ISREG((source / name).lstat().st_mode):
            raise ValueError(f"Required helper is not a regular file: {name}")
    for name in HELPERS:
        install_file(source / name, Path(destination) / name)


def validate_source(core):
    core = Path(core)
    required = [*(core / "lib" / name for name in HELPERS),
                *(core / "bin" / name for name in COMMANDS)]
    for path in required:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Required payload is not a regular file: {path.name}")


def control_payload_paths(source, root="/"):
    """Inventory source and every registered installed command/helper location."""
    source, root = Path(source).resolve(), Path(root).resolve()
    paths = set()
    for directory in ("core", "installer", "systemd"):
        paths.update(path for path in (source / directory).rglob("*")
                     if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc")
    commands = set(COMMANDS)
    commands.update(path.name for path in (source / "core/bin").iterdir() if path.is_file())
    paths.update(root / "usr/local/bin" / name for name in commands)
    for directory in ("etc/lsctl/lib", "opt/leanstack/core/lib"):
        paths.update(root / directory / name for name in HELPERS)
    return sorted(paths)


def verify_payload(core, binary_target, helper_target):
    """Check the finished command/helper set against the same source payload."""
    core = Path(core)
    validate_source(core)
    pairs = [(core / "lib" / name, Path(helper_target) / name) for name in HELPERS]
    for entry in (core / "bin").iterdir():
        if entry.is_file() and not entry.is_symlink() and not entry.name.startswith((".", "cp-")) and entry.name != "cpctl":
            pairs.append((entry, Path(binary_target) / entry.name))
    for source, destination in pairs:
        if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(destination.read_bytes()).digest():
            raise OSError(f"Installed payload does not match source: {source.name}")


def unit_payload(source):
    """Inventory canonical units and drop-ins before any publication."""
    source = Path(source)
    required = (*BACKGROUND_UNITS, "cp-cron.service", "cp-cf-sync.service",
                "ls-watcher.service", "ls-autoupdate.service")
    for name in required:
        if not stat.S_ISREG((source / name).lstat().st_mode):
            raise ValueError(f"Required unit is not a regular file: {name}")
    files = {entry.name: entry for entry in sorted(source.iterdir())
             if entry.name not in UNIT_ALIASES and entry.suffix in ('.service', '.timer')
             and entry.is_file() and not entry.is_symlink()}
    overrides = source / 'overrides'
    if overrides.is_dir() and not overrides.is_symlink():
        for dropin in sorted(overrides.iterdir()):
            if dropin.is_dir() and not dropin.is_symlink() and dropin.name.endswith('.service.d'):
                files.update({dropin.name + '/' + entry.name: entry for entry in sorted(dropin.iterdir())
                              if entry.suffix == '.conf' and entry.is_file() and not entry.is_symlink()})
    return files


def publish_unit_files(source, destination, state, lock, transaction_factory):
    """Record selected file/link changes; manager activation is a separate boundary."""
    from recovery import link_signature, require_lock, signature
    require_lock(lock)
    destination, state = Path(destination).absolute(), Path(state).absolute()
    files = unit_payload(source)
    def check_parents():
        for path in (destination / '_unit', state, *(destination / name for name in files)):
            if any(parent.is_symlink() for parent in path.parents):
                raise RuntimeError('Systemd parent symlink requires operator review')
    check_parents()
    if os.path.lexists(state):
        metadata = state.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1 or metadata.st_size > 1024**2):
            raise RuntimeError('Systemd provenance requires operator review: expected private owned bounded regular file')
    state_before = signature(state)
    previous = {}
    if state_before is not None:
        if (state_before['uid'] != os.geteuid() or state_before['mode'] != 0o600
                or state_before['ctime_ns'] != metadata.st_ctime_ns):
            raise RuntimeError('Systemd provenance metadata changed; operator review required')
        try:
            record = json.loads(state.read_text())
            previous = record['files']
            if (type(record.get('schema_version')) is not int or record['schema_version'] != 1
                    or not isinstance(previous, dict)
                    or any(not isinstance(name, str) or not name or '\0' in name
                           or Path(name).is_absolute() or any(part in ('', '.', '..') for part in name.split('/'))
                           or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
                           for name,digest in previous.items())
                    or signature(state) != state_before):
                raise ValueError('Invalid provenance')
        except (ValueError, KeyError, TypeError):
            raise RuntimeError('Systemd provenance requires operator review') from None
    # Old enable links may represent a second active timer. Do not disable by name.
    if os.path.lexists(destination / 'timers.target.wants/ls-cron.timer'):
        raise RuntimeError('Legacy timer enablement requires operator review before unit publication')
    links = {}
    for name,target in UNIT_ALIASES.items():
        path = destination / name
        before = link_signature(path)
        if before is not None and (before['kind'] != 'symlink'
                or os.path.normpath(path.parent / before['target']) != os.path.normpath(destination / target)):
            raise RuntimeError('Unknown systemd alias requires operator review')
        links[path] = before
    before_files, modes, sources, planned = {}, {}, {}, {}
    next_state = dict(previous)
    for name,source_path in files.items():
        path = destination / name
        if path.is_symlink():
            raise RuntimeError('Systemd mask or file symlink requires operator review')
        before = signature(path)
        content = source_path.read_bytes(); digest = hashlib.sha256(content).hexdigest()
        if before is not None and before['sha256'] not in (digest, previous.get(name)):
            raise RuntimeError('Unknown or modified systemd file requires operator review')
        before_files[path] = before
        modes[path] = before['mode'] if before is not None else stat.S_IMODE(source_path.stat().st_mode)
        sources[str(source_path)] = digest; next_state[name] = digest
        if before is None or before['sha256'] != digest:
            planned[path] = content
    content = (json.dumps({'schema_version':1, 'files':next_state}, sort_keys=True, indent=2) + '\n').encode()
    if len(content) > 1024**2:
        raise RuntimeError('Systemd provenance exceeds the supported size bound')
    before_files[state] = state_before; modes[state] = 0o600
    if state_before is None or state.read_bytes() != content:
        planned[state] = content
    unchanged = {path:value for path,value in before_files.items() if path not in planned}
    def verify_inputs():
        require_lock(lock)
        check_parents()
        if unit_payload(source) != files or any(hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest
                                               for path,digest in sources.items()):
            raise RuntimeError('Systemd source changed during publication')
        if any(signature(path) != value for path,value in unchanged.items()):
            raise RuntimeError('Unchanged systemd file/provenance changed externally')
        if any(link_signature(path) != value for path,value in links.items() if value is not None):
            raise RuntimeError('Existing systemd alias changed externally')
    if not planned and all(value is not None for value in links.values()):
        verify_inputs()
        return True
    transaction = None
    try:
        transaction = transaction_factory('systemd', 'source-byte-integrity-and-unit-provenance', [], False)
        transaction.record.update(role='systemd-files', runtime_scope='files-only', source_hashes=sources,
                                  native_validation='pending', manager_activation='pending',
                                  unchanged_files={str(path):value for path,value in unchanged.items()})
        transaction._write_record()
        for path,content in planned.items():
            transaction.stage(path, content, mode=modes[path])
            entry = transaction.record['files'][-1]
            if entry['path'] != str(path) or entry['before'] != before_files[path]:
                raise RuntimeError('Systemd destination changed before staging')
        for path,before in links.items():
            transaction.stage_link(path, UNIT_ALIASES[path.name], before=before)
        def validate(candidates):
            verify_inputs()
            return all(Path(candidate).read_bytes() == planned[Path(path)] for path,candidate in candidates.items())
        transaction.validate(validate)
        transaction.publish()
        verify_inputs()
        if any(path.read_bytes() != content for path,content in planned.items()):
            raise RuntimeError('Published systemd bytes do not match')
        for entry in transaction.record['links']:
            if link_signature(entry['path']) != (entry['before'] if entry['before'] is not None else entry['created']):
                raise RuntimeError('Published systemd alias changed externally')
        transaction.record['phase'] = 'unit_files_active'
        transaction._write_record()
        return True
    except Exception:
        if transaction is None or not transaction.publication_attempted():
            raise RuntimeError('Systemd files failed before publication; retain operation artifacts') from None
        try:
            restored = transaction.rollback(lambda paths: True, lambda paths: True)
        except Exception:
            restored = False
        if not restored:
            raise RuntimeError('Systemd file recovery required; retain operation artifacts') from None
        raise RuntimeError('Systemd publication failed; prior selected files and owned aliases restored') from None


def install_units(source, destination, run):
    source, destination = Path(source), Path(destination)
    files = unit_payload(source)
    # Stop the old identity before replacing it; never disable a different timer by alias afterward.
    legacy_timer = destination / "ls-cron.timer"
    correct_alias = (legacy_timer.is_symlink()
                     and os.path.normpath(os.path.join(destination, os.readlink(legacy_timer)))
                     == os.path.normpath(destination / "cp-cron.timer"))
    if os.path.lexists(legacy_timer) and not correct_alias:
        run(["systemctl", "disable", "--now", "ls-cron.timer"])
    # Remove only this legacy enable link; both public names resolve to one timer.
    legacy_enable = destination / "timers.target.wants/ls-cron.timer"
    if legacy_enable.is_symlink():
        legacy_enable.unlink()
    for name, entry in files.items():
        install_file(entry, destination / name)
    for name, target in UNIT_ALIASES.items():
        path = destination / name
        if os.path.lexists(path):
            path.unlink()
        path.symlink_to(target)


def activate_units(run):
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--force", "--now", *BACKGROUND_UNITS])
    run(["systemctl", "restart", "ls-gatekeeper.service"])
