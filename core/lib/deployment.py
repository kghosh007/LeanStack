"""Checked local payload deployment shared by installation and upgrade."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import re
import tempfile


HELPERS = ("db.py", "profiles.py", "maintenance.py", "maintenance.sh", "deployment.py", "backup.py",
           "recovery.py", "valkey.py", "capacity.py", "db_policy.py")
COMMANDS = ("lsctl", "ls-upgrade", "ls-gatekeeper", "ls-nginx-linter", "ls-cron-queue",
            "ls-cf-sync", "ls-watcher", "ls-autoupdate", "ls-db-tune", "ls-valkey-sockets")
BACKGROUND_UNITS = ("cp-cron.timer", "cp-cf-sync.timer", "ls-gatekeeper.service",
                    "ls-watcher.timer", "ls-autoupdate.timer")
REQUIRED_UNITS = (*BACKGROUND_UNITS, "cp-cron.service", "cp-cf-sync.service",
                  "ls-watcher.service", "ls-autoupdate.service")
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
    for name in REQUIRED_UNITS:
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


def unit_dropin_names(names):
    result = {name + '.d' for name in names}
    for name in names:
        stem, kind = name.rsplit('.', 1)
        result.add(kind + '.d')
        result.update('-'.join(stem.split('-')[:index]) + '-.' + kind + '.d'
                      for index in range(1, len(stem.split('-'))))
    return result


def unit_search_paths():
    """Ask the installed system loader for its ordered system-unit paths."""
    import subprocess
    binary = shutil.which('systemd-analyze')
    if not binary:
        raise RuntimeError('Native unit lookup requires systemd-analyze')
    result = subprocess.run([binary, '--system', 'unit-paths'], capture_output=True, text=True, timeout=5,
                            env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C', 'SYSTEMD_LOG_LEVEL':'warning'})
    values = result.stdout.splitlines()
    if (result.returncode or result.stderr or not values or len(result.stdout) > 16384
            or any(not value or '\0' in value or not Path(value).is_absolute() for value in values)):
        raise RuntimeError('Native unit lookup failed; check systemd-analyze unit-paths')
    return list(dict.fromkeys(Path(value) for value in values))


def native_unit_plan(files, destination):
    """Select available drop-ins and fingerprint unowned inputs without changing them."""
    from recovery import link_signature, signature
    paths = unit_search_paths()
    if destination not in paths:
        raise RuntimeError('Systemd destination is outside native lookup; operator review required')
    rank = paths.index(destination)
    canonical = {name for name in files if '/' not in name}
    provided = canonical | {name for name,target in UNIT_ALIASES.items() if target in canonical}
    selected, units, deferred, bases = dict(files), set(canonical), {}, {}
    def node(path):
        try:
            if path.is_symlink():
                identity = link_signature(path)
                target = path.resolve(strict=True)
                if target == Path('/dev/null'):
                    return {'kind':'masked', 'link':identity}
                return {'kind':'link', 'link':identity, 'target':str(target), 'file':signature(target)}
            return {'kind':'file', 'target':str(path.resolve()), 'file':signature(path)}
        except (OSError, RuntimeError, ValueError):
            raise RuntimeError('Systemd input requires operator review: ' + str(path)) from None
    for name in canonical:
        if (not os.path.lexists(destination / name)
                and any(os.path.lexists(path / name) for path in paths[rank + 1:])):
            raise RuntimeError('External systemd unit requires operator review: ' + name)
    for name in files:
        if '/' not in name:
            continue
        base = name.split('/')[0][:-2]
        if base not in provided:
            if base not in bases:
                entry = next((path / base for path in paths if os.path.lexists(path / base)), None)
                bases[base] = {'path':str(entry), 'node':node(entry)} if entry is not None else None
            current = bases[base]
            reason = 'absent' if current is None else 'masked' if current['node']['kind'] == 'masked' else None
            if reason:
                deferred[base] = reason
                del selected[name]
                continue
        units.add(base)
    for name in (*selected, *units, *UNIT_ALIASES):
        if any(os.path.lexists(path / name) for path in paths[:rank]):
            raise RuntimeError('Shadowed systemd path requires operator review: ' + name)
    families = units | {name for name,target in UNIT_ALIASES.items() if target in units}
    families.update(Path(value['node']['target']).name for value in bases.values()
                    if value is not None and value['node']['kind'] != 'masked')
    owned = {destination / name for name in selected}
    dropins = {}
    for path in paths:
        for family in sorted(unit_dropin_names(families)):
            for entry in sorted((path / family).glob('*.conf')):
                if entry not in owned:
                    dropins[str(entry)] = node(entry)
    return {'files':selected, 'units':sorted(units), 'deferred':deferred,
            'inputs':{'bases':bases, 'dropins':dropins}, 'search_paths':[str(path) for path in paths]}


def verify_unit_record(record):
    """Bind native recovery to the recorded namespace and unchanged external inputs."""
    if (record.get('role') != 'systemd-files' or record.get('kind') != 'configuration'
            or type(record.get('schema_version')) is not int or record['schema_version'] != 3
            or record.get('native_validation') != 'selected-verified'
            or record.get('runtime_scope') != 'files-only'):
        raise ValueError('Native unit record is not a verified file transaction')
    def bound_path(value):
        if not isinstance(value, str) or not value or '\0' in value:
            raise ValueError('Invalid recorded native path')
        path = Path(value)
        if not path.is_absolute() or str(path) != value or path.resolve() != path:
            raise ValueError('Recorded native path is not canonical')
        return path
    directory = bound_path(record['unit_directory'])
    provenance = bound_path(record['unit_provenance'])
    anchor = directory.parent.parent
    if (directory.parts[-3:] != ('etc', 'systemd', 'system')
            or provenance != anchor / 'lsctl/systemd-state.json'):
        raise ValueError('Native unit record has an unexpected root or provenance path')
    def source_name(name):
        if not isinstance(name, str) or not name or '\0' in name or str(Path(name)) != name:
            return False
        parts = name.split('/')
        if len(parts) == 1:
            return bool(re.fullmatch(r'[A-Za-z0-9_.-]+\.(service|timer)', name) and name not in UNIT_ALIASES)
        return (len(parts) == 2 and parts[0].endswith('.service.d')
                and re.fullmatch(r'[A-Za-z0-9_.-]+\.service', parts[0][:-2]) is not None
                and parts[1] not in ('.', '..') and parts[1].endswith('.conf'))
    def names(field):
        values = record[field]
        if (not isinstance(values, list) or not values or any(not source_name(name) for name in values)
                or len(values) != len(set(values))):
            raise ValueError('Invalid recorded native source inventory')
        return set(values)
    payload, owned = names('unit_source_names'), names('unit_owned_names')
    if not set(REQUIRED_UNITS).issubset(owned) or not owned.issubset(payload):
        raise ValueError('Native unit inventory is incomplete')
    allowed = {str(directory / name) for name in owned} | {str(provenance)}
    changed = [str(bound_path(entry['path'])) for entry in record['files']]
    unchanged = {str(bound_path(path)) for path in record.get('unchanged_files', {})}
    if (len(changed) != len(set(changed)) or set(changed) & unchanged
            or set(changed) | unchanged != allowed):
        raise ValueError('Native record contains unbound file paths')
    aliases = {str(directory / name):target for name,target in UNIT_ALIASES.items()}
    links = record.get('links', [])
    if len(links) != len(aliases) or {entry['path']:entry['target'] for entry in links} != aliases:
        raise ValueError('Native record contains unbound compatibility links')
    parents = {parent for path in allowed | set(aliases) for parent in Path(path).parents
               if parent == anchor or parent.is_relative_to(anchor)}
    created = record.get('new_directories', [])
    directories = [bound_path(entry['path']) for entry in created]
    if (len(directories) != len(set(directories)) or not set(directories).issubset(parents)
            or any(type(entry.get(key)) is not int for entry in created for key in ('device', 'inode'))):
        raise ValueError('Native record contains unbound created directories')
    current = native_unit_plan(dict.fromkeys(payload), directory)
    observed = dict(names=sorted(current['files']), units=current['units'], deferred=current['deferred'],
                    inputs=current['inputs'], search_paths=current['search_paths'])
    expected = dict(names=sorted(owned), units=record['validated_units'], deferred=record['deferred_units'],
                    inputs=record['native_inputs'], search_paths=record['native_search_paths'])
    # JSON comparison preserves bool/int distinctions in captured signatures.
    if json.dumps(observed, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise RuntimeError('Recorded native unit inputs changed; recovery review required')
    return True


def validate_unit_candidates(directory, candidates, operation, units, lock, timeout=30, *, restore=False):
    """Parse a private unit search view; never invoke generators, man or services.

    Restoration accepts None for absence and replaces the exact native lookup rank.
    """
    import ctypes
    import math
    import resource
    import signal
    import subprocess
    from recovery import require_lock
    require_lock(lock)
    if type(restore) is not bool:
        raise ValueError('Systemd restoration mode must be boolean')
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Systemd validation timeout must be positive and finite')
    directory, operation = Path(directory).absolute(), Path(operation).absolute()
    metadata = operation.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077):
        raise ValueError('Systemd validation requires a private owned operation directory')
    if directory.is_symlink() or operation.resolve().is_relative_to(directory.resolve()):
        raise ValueError('Systemd validation operation overlaps or redirects the unit directory')
    lookup = unit_search_paths() if restore else None
    if restore and (directory.resolve() != directory or directory not in lookup):
        raise ValueError('Systemd restoration requires the original native lookup directory')
    units = list(units)
    if not units or any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+\.(service|timer)', name)
                        for name in units):
        raise ValueError('Systemd validation requires canonical service/timer basenames')
    units = sorted(set(units))
    selected = set(units) | {UNIT_ALIASES.get(name, name) for name in units}
    selected.update(name for name,target in UNIT_ALIASES.items() if target in selected)
    scope_complete = False
    def unrelated_diagnostic(line):
        if not scope_complete:
            return False
        match = re.fullmatch(r'(/[^:\n]+):[0-9]+: .+', line)
        if not match:
            return False
        path = Path(match[1])
        if path.name in selected or any(part in selected_dropins for part in path.parts):
            return False
        # Only a file/line diagnostic for another unit is demonstrably unrelated.
        return path.suffix in ('.service', '.timer', '.socket', '.target', '.path', '.device',
                               '.mount', '.automount', '.swap', '.slice', '.scope')
    binary = shutil.which('systemd-analyze')
    if not binary:
        raise RuntimeError('Native unit validation requires systemd-analyze')
    parent_pid = os.getpid()
    libc = ctypes.CDLL(None, use_errno=True)
    def limits():
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError('Cannot establish systemd validator parent-death cleanup')
        if os.getppid() != parent_pid:
            os.kill(os.getpid(), signal.SIGKILL)
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (math.ceil(timeout) + 1, math.ceil(timeout) + 1))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024**2, 1024**2))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    with tempfile.TemporaryDirectory(prefix='systemd-view-', dir=operation) as temporary:
        view = Path(temporary) / 'units'
        if directory.exists():
            shutil.copytree(directory, view, symlinks=True)
        else:
            view.mkdir()
        for target,candidate in candidates.items():
            relative = Path(target).absolute().relative_to(directory)
            unit_file = len(relative.parts) == 1 and relative.name in selected
            dropin_file = (len(relative.parts) == 2 and relative.parent.name in unit_dropin_names(selected)
                           and relative.suffix == '.conf')
            if '..' in relative.parts or not (unit_file or dropin_file):
                raise ValueError('Systemd candidate target is outside the selected unit files')
            destination = view / relative
            if any(parent.is_symlink() for parent in destination.parents if parent.is_relative_to(view)):
                raise ValueError('Systemd candidate parent is a symlink')
            if candidate is None:
                if not restore:
                    raise ValueError('Systemd removal requires restoration mode')
                destination.unlink(missing_ok=True)
                continue
            if restore and relative.name in UNIT_ALIASES:
                raise ValueError('Compatibility aliases require recorded links, not file candidates')
            candidate = Path(candidate)
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024**2:
                raise ValueError('Systemd candidate must be a bounded regular file')
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.unlink(missing_ok=True)
            shutil.copy2(candidate, destination)
        for name,target in UNIT_ALIASES.items():
            path = view / name
            if os.path.lexists(path):
                original = directory / name
                if (not path.is_symlink()
                        or os.path.normpath(original.parent / os.readlink(path)) != os.path.normpath(directory / target)):
                    raise ValueError('Systemd candidate contains an unknown compatibility alias')
                path.unlink()
                path.symlink_to(target)
            elif target in selected and not restore:
                path.symlink_to(target)
        paths = [view if path == directory else path for path in lookup] if restore else None
        if restore:
            present = []
            restored_units = set(units) | {name for name in UNIT_ALIASES
                                          if name in selected and os.path.lexists(view / name)}
            for name in sorted(restored_units):
                fragment = next((path / name for path in paths if os.path.lexists(path / name)), None)
                if fragment is None:
                    continue
                try:
                    resolved = fragment.resolve(strict=True)
                    if resolved == Path('/dev/null') or not resolved.is_file():
                        raise ValueError('Selected restored unit is masked or not a regular file')
                except (OSError, RuntimeError):
                    raise ValueError('Selected restored unit has an unresolved identity') from None
                present.append(name)
            units = present
            require_lock(lock)
            if not units:
                return True
        scope_complete = True
        for name in units:
            try:
                fragment = (view / name).resolve(strict=True)
                if not fragment.is_file():
                    scope_complete = False
                else:
                    selected.add(fragment.name)
            except (OSError, RuntimeError):
                # Vendor/default-path fragments are not captured in this view.
                scope_complete = False
        selected_dropins = unit_dropin_names(selected)
        # Publication retains defaults; restoration replaces the original lookup rank exactly.
        environment = {'PATH':'/usr/bin:/bin', 'LC_ALL':'C',
                       'SYSTEMD_UNIT_PATH':':'.join(map(str, paths)) if restore else str(view) + ':',
                       'SYSTEMD_LOG_LEVEL':'warning', 'SYSTEMD_LOG_COLOR':'0', 'SYSTEMD_PAGER':'cat'}
        command = [binary, '--system', '--generators=no', '--man=no', 'verify', *units]
        require_lock(lock)
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            diagnostics = []
            truncated = False
            try:
                with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                      env=environment, start_new_session=True, preexec_fn=limits) as process:
                    try:
                        process.wait(timeout=timeout)
                    except BaseException:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                        raise
            finally:
                for stream in (output, errors):
                    stream.seek(0, os.SEEK_END)
                    truncated = truncated or stream.tell() > 8192
                    stream.seek(max(0, stream.tell() - 8192))
                    diagnostics.append(stream.read(8192))
                with tempfile.NamedTemporaryFile(prefix='systemd-validation-', suffix='.log',
                                                 dir=operation, delete=False) as log:
                    log.write(b''.join(diagnostics))
            require_lock(lock)
            # Older systemd returns zero for unknown settings. Do not trust that exit alone.
            relevant = any(not unrelated_diagnostic(line) for data in diagnostics
                           for line in data.decode('utf-8', errors='replace').splitlines() if line.strip())
            if process.returncode or truncated or relevant:
                raise RuntimeError('Systemd candidate validation failed; inspect private diagnostics')
    return True


def validate_unit_restoration(transaction, timeout=30):
    """Validate original unit files in private; does not authorize runtime recovery."""
    from recovery import require_lock
    require_lock(transaction.lock)
    verify_unit_record(transaction.record)
    originals = transaction.rollback_candidates()
    provenance = transaction.record['unit_provenance']
    candidates = {path:original for path,original in originals.items() if path != provenance}
    candidates.update({entry['path']:None for entry in transaction.record['links']
                       if entry['before'] is None and entry['create_attempted']})
    directory = Path(transaction.record['unit_directory'])
    absent = {Path(path).name for path,original in candidates.items()
              if original is None and Path(path).parent == directory}
    def check_fallbacks():
        require_lock(transaction.lock)
        # Older records did not fingerprint lower units hidden by the managed file.
        if any(os.path.lexists(Path(root) / name) for root in transaction.record['native_search_paths']
               if Path(root) != directory for name in absent):
            raise RuntimeError('Unrecorded restored unit fallback requires operator review')
    check_fallbacks()
    if validate_unit_candidates(transaction.record['unit_directory'], candidates, transaction.directory,
                                transaction.record['validated_units'], transaction.lock,
                                timeout=timeout, restore=True) is not True:
        raise RuntimeError('Original systemd configuration validation failed')
    if transaction.rollback_candidates() != originals:
        raise RuntimeError('Original systemd configuration inputs changed during validation')
    check_fallbacks()
    require_lock(transaction.lock)
    return True


def publish_unit_files(source, destination, state, lock, transaction_factory, *, native=False, observe_before_publish=None):
    """Record selected file/link changes; manager activation is a separate boundary."""
    from recovery import link_signature, require_lock, signature
    require_lock(lock)
    if observe_before_publish is not None and not native:
        raise ValueError('Manager observation requires native publication')
    destination, state = Path(destination).absolute(), Path(state).absolute()
    payload = unit_payload(source)
    files = payload
    def check_parents():
        for path in (destination / '_unit', state, *(destination / name for name in payload)):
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
    native_plan = native_unit_plan(payload, destination) if native else None
    if native:
        files = native_plan['files']
    def verify_native_inputs():
        if native and native_unit_plan(payload, destination) != native_plan:
            raise RuntimeError('Systemd native inputs changed during publication')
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
        verify_native_inputs()
        if unit_payload(source) != payload or any(hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest
                                               for path,digest in sources.items()):
            raise RuntimeError('Systemd source changed during publication')
        if any(signature(path) != value for path,value in unchanged.items()):
            raise RuntimeError('Unchanged systemd file/provenance changed externally')
        if any(link_signature(path) != value for path,value in links.items() if value is not None):
            raise RuntimeError('Existing systemd alias changed externally')
    if not native and not planned and all(value is not None for value in links.values()):
        verify_inputs()
        return True
    transaction = None
    try:
        scope = 'native-selected-unit-configuration-and-provenance' if native else 'source-byte-integrity-and-unit-provenance'
        transaction = transaction_factory('systemd', scope, [], False)
        transaction.record.update(role='systemd-files', runtime_scope='files-only', source_hashes=sources,
                                  native_validation='pending', manager_activation='pending',
                                  unchanged_files={str(path):value for path,value in unchanged.items()})
        if native:
            transaction.record.update(validated_units=native_plan['units'], deferred_units=native_plan['deferred'],
                                      native_inputs=native_plan['inputs'], native_search_paths=native_plan['search_paths'],
                                      unit_directory=str(destination), unit_provenance=str(state),
                                      unit_source_names=sorted(payload), unit_owned_names=sorted(files))
        transaction._write_record()
        for path,content in planned.items():
            transaction.stage(path, content, mode=modes[path])
            entry = transaction.record['files'][-1]
            if entry['path'] != str(path) or entry['before'] != before_files[path]:
                raise RuntimeError('Systemd destination changed before staging')
        for path,before in links.items():
            transaction.stage_link(path, UNIT_ALIASES[path.name], before=before)
        if native:
            transaction.record['schema_version'] = 3
            transaction._write_record()
        def validate(candidates):
            verify_inputs()
            if not all(Path(candidate).read_bytes() == planned[Path(path)] for path,candidate in candidates.items()):
                return False
            if native:
                unit_candidates = {path:candidate for path,candidate in candidates.items() if Path(path) != state}
                if validate_unit_candidates(destination, unit_candidates, transaction.directory,
                                            native_plan['units'], lock) is not True:
                    return False
                verify_inputs()
                transaction.record['native_validation'] = 'selected-verified'
                verify_unit_record(transaction.record)
                transaction._write_record()
            return True
        transaction.validate(validate)
        if observe_before_publish is not None:
            if observe_before_publish(transaction) is not True:
                raise RuntimeError('Prior manager observation failed')
            verify_inputs()
            if any(signature(path) != value for path,value in before_files.items()):
                raise RuntimeError('Systemd files changed during prior manager observation')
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
            verify_native_inputs()
            restored = transaction.rollback(lambda paths: True, lambda paths: True)
        except Exception:
            restored = False
        if not restored:
            try:
                transaction.record['phase'] = 'recovery_required'
                transaction._write_record()
            except Exception:
                pass
            raise RuntimeError('Systemd file recovery required; retain operation artifacts') from None
        raise RuntimeError('Systemd publication failed; prior selected files and owned aliases restored') from None


MANAGER_PROPERTIES = ('Id', 'Names', 'LoadState', 'ActiveState', 'SubState', 'FragmentPath', 'DropInPaths',
                      'UnitFileState', 'Job', 'NeedDaemonReload', 'InvocationID')


def manager_boot_id():
    value = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
        raise RuntimeError('Manager boot identity is unavailable')
    return value


def _validate_manager_unit(record, name, fields):
    required = set(MANAGER_PROPERTIES) | ({'MainPID'} if name.endswith('.service') else set())
    if (not isinstance(fields, dict) or set(fields) != required
            or any(not isinstance(value, str) or any(char in value for char in ('\0','\r','\n')) for value in fields.values())):
        raise ValueError('Invalid typed manager properties')
    target = UNIT_ALIASES.get(name, name)
    aliases = {alias for alias,value in UNIT_ALIASES.items() if value == target}
    names = fields['Names'].split()
    absent = fields['LoadState'] == 'not-found'
    valid_names = {name} if absent else {target, *aliases}
    pid = fields.get('MainPID', '0')
    if (fields['LoadState'] not in ('loaded', 'not-found')
            or fields['Id'] != (name if absent else target) or name not in names
            or (not absent and target not in names)
            or not set(names).issubset(valid_names) or len(names) != len(set(names))
            or fields['Job'] or fields['NeedDaemonReload'] not in ('yes', 'no')
            or fields['ActiveState'] not in ('active', 'inactive')
            or not re.fullmatch(r'0|[1-9][0-9]{0,9}', pid) or int(pid) > 2**31 - 1
            or (fields['InvocationID'] and not re.fullmatch('[0-9a-f]{32}', fields['InvocationID']))):
        raise RuntimeError(f'Background manager identity or state requires operator review: {name}')
    if fields['ActiveState'] == 'inactive':
        stable = fields['SubState'] == 'dead' and pid == '0'
    else:
        stable = (fields['SubState'] in (('waiting', 'running', 'elapsed') if name.endswith('.timer')
                                         else ('running', 'exited')) and bool(fields['InvocationID'])
                  and (name.endswith('.timer') or pid != '0' or fields['SubState'] == 'exited'))
    families = unit_dropin_names({target, *aliases})
    allowed_dropins = {path for path in record['native_inputs']['dropins'] if Path(path).parent.name in families}
    allowed_dropins.update(str(Path(record['unit_directory']) / value) for value in record['unit_owned_names']
                           if '/' in value and Path(value).parent.name in families)
    dropins = fields['DropInPaths'].split()
    if (not stable or len(dropins) != len(set(dropins)) or not set(dropins).issubset(allowed_dropins)
            or (absent and (fields['ActiveState'] != 'inactive' or fields['FragmentPath']
                            or fields['UnitFileState'] or dropins or fields['InvocationID']))
            or (not absent and (fields['FragmentPath'] != str(Path(record['unit_directory']) / target)
                                or fields['UnitFileState'] not in ('enabled', 'disabled', 'static')))):
        raise RuntimeError(f'Background manager fragment, drop-ins or state requires operator review: {name}')


def _validate_manager_observation(record, observation, names, boot):
    if (not isinstance(observation, dict) or set(observation) != {'schema_version','scope','boot_id','units'}
            or type(observation.get('schema_version')) is not int
            or observation['schema_version'] != 1 or observation.get('scope') != 'background-manager-observation-only'
            or observation.get('boot_id') != boot or not isinstance(observation.get('units'), dict)
            or set(observation['units']) != set(names)):
        raise ValueError('Invalid bound manager observation')
    for name,fields in observation['units'].items():
        _validate_manager_unit(record, name, fields)


def verify_selected_background_state(before, after):
    if set(after['units']) != set(BACKGROUND_UNITS):
        raise RuntimeError('Background selected unit inventory is incomplete')
    for name,fields in after['units'].items():
        if (fields['ActiveState'] != 'active' or fields['UnitFileState'] != 'enabled'
                or fields['NeedDaemonReload'] != 'no'
                or (name.endswith('.timer') and fields['SubState'] not in ('waiting', 'running'))
                or (name == 'ls-gatekeeper.service' and (fields['SubState'] != 'running' or int(fields['MainPID']) <= 0))):
            raise RuntimeError('Background selected active state verification failed: ' + name)
    prior = before.get('units', {}).get('ls-gatekeeper.service', {}).get('InvocationID')
    if prior and after['units']['ls-gatekeeper.service']['InvocationID'] == prior:
        raise RuntimeError('Gatekeeper invocation did not change after restart')
    return True


def read_background_runtime(directory, lock):
    """Validate bound history without dispatching or authorizing recovery commands."""
    from recovery import ConfigTransaction, require_lock
    require_lock(lock)
    def bound(value):
        if not isinstance(value, str) or not value or '\0' in value:
            raise ValueError('Invalid runtime context path')
        path = Path(value)
        if not path.is_absolute() or str(path) != value or path.resolve() != path:
            raise ValueError('Runtime context path is not canonical')
        return path
    directory = bound(str(directory))
    def private_json(path):
        metadata = path.parent.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
            raise ValueError('Runtime context directory must be private and owned')
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_mode & 0o077
                    or before.st_nlink != 1 or before.st_size > 2 * 1024**2):
                raise ValueError('Runtime context must be a bounded private owned regular file')
            data = stream.read(2 * 1024**2 + 1)
            after = path.lstat()
            keys = ('st_dev','st_ino','st_size','st_mtime_ns','st_ctime_ns')
            if len(data) > 2 * 1024**2 or any(getattr(before,key) != getattr(after,key) for key in keys):
                raise RuntimeError('Runtime context changed while reading')
        def unique(pairs):
            result = {}
            for key,value in pairs:
                if key in result: raise ValueError('Duplicate runtime context key')
                result[key] = value
            return result
        return json.loads(data, object_pairs_hook=unique)
    record = private_json(directory / 'background-runtime.json')
    required = {'schema_version','kind','scope','phase','parent','source_publication','enablement',
                'boot_id','units','before','attempts'}
    if (not isinstance(record, dict) or not required.issubset(record)
            or set(record) - required - {'after','error_type'}
            or type(record['schema_version']) is not int or record['schema_version'] != 2
            or record['kind'] != 'background-runtime' or record['scope'] != 'attempts-and-selected-state-only'
            or record['units'] != list(BACKGROUND_UNITS)):
        raise ValueError('Unsupported or incomplete background runtime record')
    if record['boot_id'] != manager_boot_id():
        raise RuntimeError('Background runtime boot changed; external recovery review required')
    parent = bound(record['parent'])
    source = bound(record['source_publication'])
    if bound(record['enablement']) != directory or directory.parent != parent or source.parent != parent or source == directory:
        raise ValueError('Runtime context is outside its parent operation')
    operation = private_json(parent / 'upgrade.json')
    if not isinstance(operation, dict):
        raise ValueError('Invalid runtime parent record')
    configurations = operation.get('configurations', [])
    if (type(operation.get('schema_version')) is not int or operation['schema_version'] != 1
            or operation.get('kind') != 'upgrade' or not isinstance(configurations, list)
            or not isinstance(operation.get('context'), dict)
            or operation['context'].get('untracked_mutations_started') is not True
            or any(not isinstance(value, str) for value in configurations)
            or len(configurations) != len(set(configurations))
            or not {str(source),str(directory)}.issubset(configurations)):
        raise ValueError('Runtime context is not registered with its parent')
    unit = ConfigTransaction.load(source, lock)
    verify_unit_record(unit.record)
    if unit.record.get('phase') != 'unit_files_active' or 'manager_before_publication' not in unit.record:
        raise ValueError('Runtime context lacks prior validated publication facts')
    prior = unit.record['manager_before_publication']
    _validate_manager_observation(unit.record, prior, (*REQUIRED_UNITS, *UNIT_ALIASES), record['boot_id'])
    if any(value['NeedDaemonReload'] != 'no' for value in prior['units'].values()):
        raise ValueError('Runtime prior manager configuration was stale')
    linked = ConfigTransaction.load(directory, lock)
    expected = {str(Path(unit.record['unit_directory']) / ('timers.target.wants' if name.endswith('.timer') else 'multi-user.target.wants') / name):
                '../' + name for name in BACKGROUND_UNITS}
    if (linked.record.get('role') != 'systemd-enablement-links' or linked.record.get('phase') != 'enablement_links_published'
            or linked.record.get('runtime_scope') != 'files-only' or linked.record['files']
            or linked.record.get('source_publication') != str(source)
            or len(linked.record['links']) != len(expected)
            or {entry['path']:entry['target'] for entry in linked.record['links']} != expected):
        raise ValueError('Runtime enablement scope is invalid')
    _validate_manager_observation(unit.record, record['before'], (*REQUIRED_UNITS, *UNIT_ALIASES), record['boot_id'])
    commands = [['systemctl','--system','--no-ask-password','daemon-reload'],
                ['systemctl','--system','--no-ask-password','start', *[name for name in BACKGROUND_UNITS if name.endswith('.timer')]],
                ['systemctl','--system','--no-ask-password','restart','ls-gatekeeper.service']]
    attempts = record['attempts']
    if not isinstance(attempts, list) or len(attempts) > 3:
        raise ValueError('Invalid runtime attempt inventory')
    for index,attempt in enumerate(attempts):
        base = {'command','deadline_seconds','outcome'}
        if (not isinstance(attempt, dict) or not base.issubset(attempt) or attempt['command'] != commands[index]
                or type(attempt['deadline_seconds']) is not int or attempt['deadline_seconds'] != 30):
            raise ValueError('Invalid runtime command or deadline')
        outcome = attempt['outcome']
        if outcome == 'attempting':
            valid = set(attempt) == base
        elif outcome == 'acknowledged':
            valid = set(attempt) == base | {'exit_code'} and type(attempt['exit_code']) is int and attempt['exit_code'] == 0
        elif outcome == 'uncertain':
            valid = (base | {'error_type'}).issubset(attempt) and not set(attempt) - base - {'error_type','exit_code'}
            valid = valid and isinstance(attempt['error_type'], str) and bool(attempt['error_type'])
            if 'exit_code' in attempt:
                valid = valid and type(attempt['exit_code']) is int and attempt['exit_code'] != 0
        else:
            valid = False
        if not valid or (index < len(attempts) - 1 and outcome != 'acknowledged'):
            raise ValueError('Invalid runtime attempt outcome')
    outcomes = [entry['outcome'] for entry in attempts]
    phase = record['phase']
    if (phase not in ('prepared','attempting','acknowledged','manager_uncertain','selected_active_verified')
            or (phase == 'prepared' and attempts)
            or (phase == 'attempting' and (not outcomes or outcomes[-1] != 'attempting'))
            or (phase == 'acknowledged' and (not outcomes or any(value != 'acknowledged' for value in outcomes)))
            or (phase == 'manager_uncertain' and (not isinstance(record.get('error_type'), str)
                or not record['error_type'] or (outcomes and outcomes[-1] == 'attempting')))
            or (phase != 'manager_uncertain' and 'error_type' in record)
            or (phase == 'selected_active_verified' and (outcomes != ['acknowledged'] * 3 or 'after' not in record))
            or ('after' in record and phase not in ('selected_active_verified','manager_uncertain'))):
        raise ValueError('Runtime phase contradicts its durable attempts')
    if 'after' in record:
        _validate_manager_observation(unit.record, record['after'], BACKGROUND_UNITS, record['boot_id'])
        verify_selected_background_state(record['before'], record['after'])
    require_lock(lock)
    return record


def _read_background_units(transaction, *, background_only=False):
    """Read bounded current manager facts without writing an operation journal."""
    import subprocess
    from recovery import require_lock
    require_lock(transaction.lock)
    record = transaction.record
    verify_unit_record(record)
    properties = MANAGER_PROPERTIES
    boot = manager_boot_id()
    observed = {}
    for name in (BACKGROUND_UNITS if background_only else (*REQUIRED_UNITS, *UNIT_ALIASES)):
        require_lock(transaction.lock)
        selected = (*properties, 'MainPID') if name.endswith('.service') else properties
        command = ['systemctl', '--system', '--no-pager', 'show', name, '--property=' + ','.join(selected)]
        try:
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output, stderr=errors, timeout=10,
                                        env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C', 'SYSTEMD_PAGER':'cat'})
                if result.returncode or output.tell() > 65536 or errors.tell():
                    raise ValueError('Manager query failed or output exceeded its bound')
                output.seek(0)
                fields = {}
                for line in output.read(65536).decode('utf-8').splitlines():
                    key, separator, value = line.partition('=')
                    if not separator or key in fields or key not in selected:
                        raise ValueError('Invalid manager property output')
                    fields[key] = value
                if set(fields) != set(selected):
                    raise ValueError('Incomplete manager properties')
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError(f'Background manager query failed for {name}; activation refused') from None
        _validate_manager_unit(record, name, fields)
        observed[name] = fields
    require_lock(transaction.lock)
    verify_unit_record(record)
    if manager_boot_id() != boot:
        raise RuntimeError('Manager boot changed during observation')
    return {'schema_version':1, 'scope':'background-manager-observation-only', 'boot_id':boot, 'units':observed}


def snapshot_background_units(transaction, *, background_only=False, before_publication=False):
    """Record read-only manager identities; this does not provide runtime recovery."""
    from recovery import require_lock
    require_lock(transaction.lock)
    record = transaction.record
    if before_publication and background_only:
        raise ValueError('Prior publication observation requires the full canonical/alias inventory')
    if record.get('phase') != ('validated' if before_publication else 'unit_files_active'):
        raise RuntimeError('Manager observation requires the expected validated publication phase')
    if not isinstance(record.get('manager_observations', []), list):
        raise RuntimeError('Invalid prior manager observations')
    observation = _read_background_units(transaction, background_only=background_only)
    record.setdefault('manager_observations', []).append(observation)
    transaction._write_record()
    return observation


def inspect_background_recovery(directory, lock):
    """Check current ownership prerequisites only; never authorize or dispatch replay."""
    from recovery import ConfigTransaction, content_metadata, link_signature, require_lock, signature
    runtime = read_background_runtime(directory, lock)
    if runtime['phase'] != 'selected_active_verified':
        raise RuntimeError('Incomplete or uncertain activation cannot establish current recovery ownership')
    unit = ConfigTransaction.load(runtime['source_publication'], lock)
    linked = ConfigTransaction.load(runtime['enablement'], lock)
    expected = [json.dumps(transaction.record, sort_keys=True) for transaction in (unit,linked)]
    def check_inputs():
        require_lock(lock)
        physical = {}
        for transaction,saved in zip((unit,linked), expected):
            loaded = ConfigTransaction.load(transaction.directory, lock)
            if json.dumps(loaded.record, sort_keys=True) != saved:
                raise RuntimeError('Background recovery configuration journal changed')
            loaded.rollback_candidates()
            for entry in loaded.record['files']:
                current = signature(entry['path'])
                candidate = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
                if (not entry['publish_attempted'] or current is None
                        or content_metadata(current) != content_metadata(candidate)):
                    raise RuntimeError('Background recovery candidate changed; ownership unknown')
                physical[entry['path']] = current
            for entry in loaded.record['links']:
                owned = entry['before'] if entry['before'] is not None else entry['created']
                current = link_signature(entry['path'])
                if owned is None or current != owned:
                    raise RuntimeError('Background recovery link ownership changed')
                physical[entry['path']] = current
        return physical
    def check_current(observation):
        _validate_manager_observation(unit.record, observation, (*REQUIRED_UNITS,*UNIT_ALIASES), runtime['boot_id'])
        values = observation['units']
        if any(fields['LoadState'] != 'loaded' or fields['NeedDaemonReload'] != 'no' for fields in values.values()):
            raise RuntimeError('Background recovery requires current loaded manager configuration')
        for name in BACKGROUND_UNITS:
            if values[name] != runtime['after']['units'][name]:
                raise RuntimeError('Background recovery selected ownership changed: ' + name)
        for name in set(REQUIRED_UNITS) - set(BACKGROUND_UNITS):
            if values[name]['ActiveState'] != 'inactive' or values[name]['MainPID'] != '0':
                raise RuntimeError('Background child service is busy; recovery refused: ' + name)
        for alias,target in UNIT_ALIASES.items():
            if any(values[alias][key] != value for key,value in values[target].items() if key != 'Names'):
                raise RuntimeError('Background recovery alias ownership changed: ' + alias)
    physical = check_inputs()
    if validate_unit_restoration(unit) is not True:
        raise RuntimeError('Original background configuration is not verified')
    before = _read_background_units(unit)
    check_current(before)
    after = _read_background_units(unit)
    check_current(after)
    if before != after:
        raise RuntimeError('Background recovery manager state changed during observation')
    if check_inputs() != physical:
        raise RuntimeError('Background recovery physical inputs changed during observation')
    if read_background_runtime(directory, lock) != runtime:
        raise RuntimeError('Background recovery runtime history changed')
    require_lock(lock)
    return after


def plan_background_enablement(transaction):
    """Check actual install rules in a private root before bounded live link creation."""
    import subprocess
    from recovery import link_signature, require_lock, signature
    require_lock(transaction.lock)
    record = transaction.record
    if record.get('phase') != 'unit_files_active':
        raise RuntimeError('Background enablement requires successful native file publication')
    verify_unit_record(record)
    directory = Path(record['unit_directory'])
    anchor = directory.parents[2]
    expected = {directory / ('timers.target.wants' if name.endswith('.timer') else 'multi-user.target.wants') / name:
                '../' + name for name in BACKGROUND_UNITS}
    with tempfile.TemporaryDirectory(prefix='enablement-view-', dir=transaction.directory) as temporary:
        view = Path(temporary)
        for path in [*(directory / name for name in record['unit_owned_names']),
                     *(Path(name) for name in record['native_inputs']['dropins'])]:
            if not path.is_relative_to(anchor):
                raise RuntimeError('Background enablement cannot project external unit lookup paths')
            target = view / path.relative_to(anchor)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        private_units = view / directory.relative_to(anchor)
        for entry in record['links']:
            (private_units / Path(entry['path']).name).symlink_to(entry['target'])
        for name in ('timers.target', 'multi-user.target'):
            (private_units / name).write_text('[Unit]\nDescription=Private install-rule target\n')
        def inventory():
            return {str(path.relative_to(view)):link_signature(path) if path.is_symlink() else signature(path)
                    for path in view.rglob('*') if path.is_symlink() or not path.is_dir()}
        before = inventory()
        try:
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                result = subprocess.run(['systemctl', '--root=' + str(view), '--no-reload', 'enable', *BACKGROUND_UNITS],
                    stdin=subprocess.DEVNULL, stdout=output, stderr=errors, timeout=30,
                    env={'PATH':'/usr/bin:/bin', 'LC_ALL':'C', 'SYSTEMD_PAGER':'cat'})
                diagnostics = []
                oversized = False
                for stream in (output, errors):
                    oversized = oversized or stream.tell() > 8192
                    stream.seek(0); diagnostics.append(stream.read(8192))
                with tempfile.NamedTemporaryFile(prefix='enablement-', suffix='.log',
                                                 dir=transaction.directory, delete=False) as log:
                    log.write(b''.join(diagnostics))
                if result.returncode or oversized:
                    raise RuntimeError('Native background enablement failed; inspect private diagnostics')
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError('Native background enablement unavailable or timed out') from None
        after = inventory()
        wanted = {str(path.relative_to(anchor)):path for path in expected}
        if any(after.get(path) != value for path,value in before.items()) or set(after) - set(before) != set(wanted):
            raise RuntimeError('Native background enablement differs from the bounded link plan; operator review required')
        for relative,path in wanted.items():
            node = after[relative]
            if (node is None or node.get('kind') != 'symlink'
                    or os.path.normpath(Path('/') / Path(relative).parent / node['target'])
                    != str(Path('/') / directory.relative_to(anchor) / path.name)):
                raise RuntimeError('Native background enablement produced an unexpected target')
        require_lock(transaction.lock)
        verify_unit_record(record)
    return expected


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
