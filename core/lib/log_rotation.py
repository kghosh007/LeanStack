"""Publish LeanStack logrotate rules and verify Angie has released rotated logs."""

import argparse
from collections.abc import Iterable, Iterator, Mapping
from contextlib import suppress
import grp
import hashlib
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from deployment import install_file

LOG_ROOT = Path('/var/log/lsctl')
CONFIG = Path('etc/logrotate.conf')
RULES = CONFIG.with_suffix('.d')
HOST_RULE = 'leanstack'
SITE_PREFIX = 'leanstack-site-'
HEADER = '# Managed by LeanStack log rotation.\n'
SEAL = '# Managed policy SHA256: '
ANGIE_FILES = ('access.log', 'error.log')
APP_FILES = ('wp-debug.log', 'mail.log', 'msmtp.log')
POLICY = """    weekly
    maxsize 16M
    rotate 4
    compress
    delaycompress
    missingok
    notifempty
    nodateext
    noolddir
    nocopytruncate
    nocopy
    nomail
"""


def block(paths: Iterable[Path], settings: str) -> str:
    """Render one native logrotate stanza.

    Why: Each writer needs the same retention and rename policy.
    Args: paths supplies managed log names and settings adds trusted directives.
    How: Join paths in input order and append the shared policy and writer settings.
    Returns: One unsealed stanza, including its final newline.
    """
    return ' '.join(map(str, paths)) + ' {\n' + POLICY + settings + '}\n'


def host_rule(root: Path, *, valkey: bool = False) -> str:
    """Cover host writers and root-owned daemon log paths.

    Why: Angie must release old descriptors before archives can be compressed.
    Args: root anchors host paths and valkey includes the unclaimed cache log when true.
    How: Group writers by identity and attach preflight and reopen hooks to Angie.
    Returns: The complete host rule body without its ownership seal.
    """
    log_dir = root / LOG_ROOT.relative_to('/')
    sites = log_dir / 'sites/*'
    helper = root / 'etc/lsctl/lib/log_rotation.py'
    controls = block((log_dir / name for name in ('watcher.log', 'autoupdate.log')), '    su root root\n    create 0640 root root\n')
    fpm = block([sites / 'php-slow.log'], '    su root root\n    create 0640\n')
    angie = block((sites / name for name in ANGIE_FILES), f"""    su root root
    create 0640
    sharedscripts
    firstaction
        /usr/bin/python3 {helper} angie-before "{log_dir / 'sites'}"
    endscript
    postrotate
        /usr/bin/python3 {helper} angie-reopen "{log_dir / 'sites'}"
    endscript
""")
    cache = block([root / 'var/log/valkey/valkey.log'], '    su valkey valkey\n    create 0640 valkey valkey\n') if valkey else ''
    return HEADER + controls + fpm + angie + cache


def account_identity(user: str) -> pwd.struct_passwd:
    """Resolve a registered site account and its private group.

    Why: A shared group could expose another site's logs.
    Args: user is the registered local login, at most 31 characters.
    How: Check login syntax, UID, home and membership of the matching primary group.
    Returns: The account record. Missing or unsuitable identities raise KeyError or ValueError.
    """
    if not re.fullmatch(r'[a-z_][a-z0-9_-]{0,30}', user):
        raise ValueError(f'Invalid site account: {user!r}')
    account = pwd.getpwnam(user)
    group = grp.getgrgid(account.pw_gid)
    if (account.pw_uid < 1000 or account.pw_dir != f'/home/{user}'
            or group.gr_name != user or set(group.gr_mem) - {user}):
        raise ValueError(f'Site {user} requires a private account and primary group')
    return account


def site_rule(root: Path, user: str) -> str:
    """Run rotation of application logs under the site's own identity.

    Why: Rotation in a tenant home must run under that tenant's identity.
    Args: root anchors host paths and user names the verified private account and group.
    How: List only managed filenames and set rotation and creation identities.
    Returns: The site rule body without its ownership seal.
    """
    home = root / 'home' / user / 'logs'
    return HEADER + block((home / name for name in APP_FILES), f'    su {user} {user}\n    create 0640 {user} {user}\n')


def _debug(config: Path) -> tuple[int, str]:
    """Parse a configuration with native logrotate.

    Why: Validation must not rotate logs or advance scheduler state.
    Args: config points to the complete live or staged configuration.
    How: Run in debug mode with a null state file and a 30 second timeout.
    Returns: The exit status and diagnostic text. Missing tools or launch failures propagate.
    """
    if not shutil.which('logrotate'):
        raise ValueError('Install the Ubuntu logrotate package and retry')
    run = subprocess.run(['logrotate', '--debug', '--state', '/dev/null', str(config)],
                         text=True, capture_output=True, timeout=30)
    return run.returncode, run.stderr


def _validate(root: Path, changes: Mapping[str, str | None], temporary: Path) -> None:
    """Validate the combined configuration before any rule changes.

    Why: Operator rules may overlap a managed log or exclude a managed file.
    Args: root anchors the host, changes maps names to sealed text or None for removal, and temporary is private staging.
    How: Substitute one shadow include and require the parser to acknowledge each staged rule.
    Returns: None. Invalid includes, rejected policies and skipped files raise ValueError.
    """
    config = root / CONFIG
    # Keep operator includes and ordering. Replace only the standard include in the parser view.
    canonical = root / RULES
    text = config.read_text()
    include = r'(?m)^([ \t]*include[ \t]+)' + re.escape(str(canonical)) + r'([ \t]*(?:#.*)?$)'
    shadow = temporary / 'rules'
    shadow.mkdir()
    altered, count = re.compile(include).subn(lambda match: f'{match[1]}{shadow}{match[2]}', text)
    if count != 1:
        raise ValueError(f'Expected one include for {canonical} in {config}')
    for path in canonical.iterdir():
        if path.name not in changes:
            (shadow / path.name).symlink_to(path)
    for name, content in changes.items():
        if content is not None:
            (shadow / name).write_text(content, encoding='utf-8')
    candidate = temporary / 'logrotate.conf'
    candidate.write_text(altered)
    code, detail = _debug(candidate)
    if code:
        errors = '\n'.join(line for line in detail.splitlines() if 'error:' in line.lower())
        raise ValueError(f'logrotate rejected the policy alongside {config}: {errors or detail[-500:]}')
    accepted = {line for line in detail.splitlines() if line.startswith('reading config file ')}
    for name, content in changes.items():
        if content is not None and f'reading config file {name}' not in accepted:
            raise ValueError(f'logrotate skipped {name}. Check include rules in {config}')


def _owned_rule(path: Path) -> str:
    """Read an unchanged managed rule.

    Why: Replacement and recovery must preserve operator edits, including line endings.
    Args: path identifies an existing rule in the host policy directory.
    How: Check type, ownership and permissions, then verify the seal without newline translation.
    Returns: Exact sealed UTF-8 text. Unsafe or changed rules raise ValueError.
    """
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o022):
        raise ValueError(f'Preserve operator rule {path}. Review the overlapping log policy')
    content = path.read_bytes().decode('utf-8')
    body, separator, _ = content.rpartition(SEAL)
    if not separator or not body.startswith(HEADER) or _seal(body) != content:
        raise ValueError(f'Preserve edited rule {path}. Review the overlapping log policy')
    return content


def _seal(body: str) -> str:
    """Append the managed policy checksum.

    Why: Later installations must distinguish managed bytes from operator changes.
    Args: body is the complete unsealed policy text including the header.
    How: Hash its UTF-8 bytes and append the existing SHA-256 comment.
    Returns: Sealed rule text with a trailing newline.
    """
    return body + SEAL + hashlib.sha256(body.encode()).hexdigest() + '\n'


def _replace_rules(directory: Path, pending: Mapping[str, str | None],
                   before: Mapping[str, str | None], temporary: Path) -> None:
    """Publish validated rules and reverse attempted changes on failure.

    Why: An install can fail verification after its rename.
    Args: directory holds rules, pending and before give new and old text or None for absence, and temporary holds staged files.
    How: Check each original, record attempts before mutation and undo in reverse unless another writer intervened.
    Returns: None. Publication errors propagate after rollback and conflicting recovery raises ValueError.
    """
    applied: list[str] = []
    try:
        for name, content in pending.items():
            path = directory / name
            current = _owned_rule(path) if os.path.lexists(path) else None
            if current != before[name]:
                raise ValueError(f'Logrotate policy changed during publication: {path}')
            applied.append(name)
            if content is None:
                path.unlink()
            else:
                install_file(temporary / 'rules' / name, path, mode=0o644)
    except Exception as error:
        for name in reversed(applied):
            path = directory / name
            current = _owned_rule(path) if os.path.lexists(path) else None
            if current == before[name]:
                continue
            if current != pending[name]:
                raise ValueError(f'Logrotate policy changed during recovery: {path}') from error
            previous = before[name]
            if previous is None:
                path.unlink()
            else:
                original = temporary / 'original'
                original.write_text(previous, encoding='utf-8')
                install_file(original, path, mode=0o644)
        raise


def publish(root: Path, changes: Mapping[str, str | None], *, check: bool = False) -> None:
    """Validate the effective parser view, then install only owned policy files.

    Why: Installation and upgrade must respect existing operator policies under the host lease.
    Args: root anchors the host, changes maps names to bodies or None for removal, and check selects validation only.
    How: Verify ownership, seal the proposed rules and stage the effective configuration before applying differences.
    Returns: None. Invalid policy, conflicting edits and filesystem errors propagate.
    """
    directory = root / RULES
    if directory.resolve() != directory:
        raise ValueError(f'Redirected logrotate policy directory: {directory}')
    changes = {name: _seal(content) if content is not None else None for name, content in changes.items()}
    pending: dict[str, str | None] = {}
    before: dict[str, str | None] = {}
    for name, content in changes.items():
        path = directory / name
        current = _owned_rule(path) if os.path.lexists(path) else None
        if current == content:
            continue
        pending[name] = content
        before[name] = current
    with tempfile.TemporaryDirectory(prefix='leanstack-logrotate-') as work:
        temporary = Path(work)
        _validate(root, pending or changes, temporary)
        if pending and not check:
            _replace_rules(directory, pending, before, temporary)


def _directory(path: Path, mode: int, group: int | None = None) -> None:
    """Prepare a trusted daemon log directory.

    Why: Writers need predictable access without allowing tenants to redirect daemon output.
    Args: path is the direct directory, mode sets permission bits and group optionally selects the site GID.
    How: Create if absent, check owner, group and write permissions, then set group and mode.
    Returns: None. Unsafe metadata raises ValueError and filesystem errors propagate.
    """
    path.mkdir(mode=mode, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o022 or (group is not None and info.st_gid not in (os.getegid(), group))):
        raise ValueError(f'Unexpected owner or permissions on {path}')
    if group is not None and info.st_gid != group:
        os.chown(path, -1, group)
    path.chmod(mode)


def _site_marker(path: Path, domain: str, uid: int, create: bool) -> None:
    """Bind a daemon log directory to one registration.

    Why: A reused login must not adopt an earlier tenant's logs.
    Args: path is the directory, domain and uid identify its owner and create permits initial registration.
    How: Create the private marker exclusively if requested, then check its metadata and contents.
    Returns: None. An owner mismatch raises ValueError and filesystem errors propagate.
    """
    marker = path / '.leanstack-owner'
    content = f'{uid} {domain}\n'
    if create and not os.path.lexists(marker):
        with marker.open('x') as stream:
            stream.write(content)
        marker.chmod(0o600)
    info = marker.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or marker.read_text() != content):
        raise ValueError(f'Unrecognized site log owner for {domain}: {path}')


def prepare_site(root: Path, domain: str, account: pwd.struct_passwd) -> Path:
    """Create a site-bound directory safe for root daemon reopen and private reads.

    Why: Angie and PHP need stable paths outside the tenant's writable home.
    Args: root anchors host paths, domain identifies the site and account is its verified login record.
    How: Check ownership, set group access and the web ACL, then create or verify individual files.
    Returns: The site log directory. Setup failures after creation remove the new site tree and propagate.
    """
    base = root / LOG_ROOT.relative_to('/')
    site = base / 'sites' / account.pw_name
    if base.parent.resolve() != base.parent:
        raise ValueError(f'Redirected log directory: {base.parent}')
    _directory(base, 0o755)
    _directory(site.parent, 0o711)
    created = not os.path.lexists(site)
    if not created:
        if site.resolve() != site or site.stat().st_uid != os.geteuid():
            raise ValueError(f'Unexpected site log directory: {site}')
        _site_marker(site, domain, account.pw_uid, False)
    _directory(site, 0o2750, account.pw_gid)
    try:
        _site_marker(site, domain, account.pw_uid, created)
        subprocess.run(['setfacl', '-m', 'u:www-data:--x', str(site)], check=True, timeout=10)
        for name in (*ANGIE_FILES, 'php-slow.log'):
            path = site / name
            if not os.path.lexists(path):
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640))
            _check_daemon_log(path, account.pw_gid)
    except Exception:
        if created:
            shutil.rmtree(site)
        raise
    return site


def migrate_site_logs(vhost: str, pool: str, user: str) -> tuple[str, str]:
    """Replace exact managed daemon directives and retain neighboring settings.

    Why: Upgrades must preserve custom logging and support repeated migration.
    Args: vhost and pool are configuration text and user is the registered login.
    How: Recognize old and current paths, rewrite managed directives and extend PHP access once.
    Returns: The updated vhost and pool text. Unrecognized settings raise ValueError for operator review.
    """
    old = f'/home/{user}/logs'
    new = str(LOG_ROOT / 'sites' / user)
    access = re.compile(r'(?m)^(\s*access_log\s+)(\S+)( combined buffer=32k flush=1m;)$')
    error = re.compile(r'(?m)^(\s*error_log\s+)(\S+)( warn;)$')
    slow = re.compile(r'(?m)^(slowlog[ \t]*=[ \t]*)(\S+)$')
    for pattern, name, source in ((access, 'access.log', vhost), (error, 'error.log', vhost),
                                  (slow, 'php-slow.log', pool)):
        matches = list(pattern.finditer(source))
        if len(matches) != 1 or matches[0][2] not in (f'{old}/{name}', f'{new}/{name}'):
            raise ValueError(f'Custom {name} directive requires operator review')
    vhost = access.sub(lambda match: f'{match[1]}{new}/access.log{match[3]}', vhost)
    vhost = error.sub(lambda match: f'{match[1]}{new}/error.log{match[3]}', vhost)
    pool = slow.sub(lambda match: f'{match[1]}{new}/php-slow.log', pool)
    basedir = re.compile(r'(?m)^(php_admin_value\[open_basedir\][ \t]*=[ \t]*)([^\n]+)$')
    match = basedir.search(pool)
    if match is None:
        raise ValueError('Missing managed PHP open_basedir')
    if new + '/' not in match[2].split(':'):
        pool = basedir.sub(lambda match: f'{match[0]}:{new}/', pool, count=1)
    env = f'env[LEANSTACK_DAEMON_LOG_DIR] = {new}'
    present = re.findall(r'(?m)^env\[LEANSTACK_DAEMON_LOG_DIR\].*$', pool)
    if present and present != [env]:
        raise ValueError('Custom daemon log environment requires operator review')
    if not present:
        pool = pool.rstrip('\n') + '\n' + env + '\n'
    return vhost, pool


def retire_site(root: Path, domain: str, account: pwd.struct_passwd, binding: str | None = None) -> None:
    """Remove the owned site's application rule and daemon logs after teardown.

    Why: Deletion must not discard another site's logs or remove files still held by Angie.
    Args: root anchors the host, domain identifies the site, account is its verified login and binding pins a failed creation.
    How: Check the owner, wait up to ten seconds for live writers, remove the rule and delete the site tree.
    Returns: None. Ownership conflicts, busy writers and publication failures stop deletion.
    """
    directory = root / LOG_ROOT.relative_to('/') / 'sites' / account.pw_name
    if binding is not None:
        _check_reservation(root, domain, account, binding)
    if os.path.lexists(directory):
        if directory.resolve() != directory or directory.stat().st_uid != os.geteuid():
            raise ValueError(f'Unexpected site log directory: {directory}')
        _site_marker(directory, domain, account.pw_uid, False)
        if root == Path('/'):
            deadline = time.monotonic() + 10
            while any(_writer_fds(_angie_master(), directory)):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'Angie still has logs open for {domain}. Check the reload and retry')
                time.sleep(0.1)
    name = SITE_PREFIX + account.pw_name
    if binding is None or os.path.lexists(root / RULES / name):
        publish(root, {name: None})
    if directory.exists():
        shutil.rmtree(directory)


def _check_daemon_log(path: Path, gid: int) -> None:
    """Check a daemon log before granting a writer access.

    Why: Pending logs may have been replaced after creation.
    Args: path names one expected log and gid identifies its tenant group.
    How: Inspect the direct entry without following links.
    Returns: None. Reject linked, non-regular or foreign logs.
    """
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_gid != gid:
        raise ValueError(f'Unexpected managed daemon log: {path}')


def _log_binding(site: Path) -> str:
    """Identify the reserved directory and its private registration marker.

    Why: A reused login and domain cannot prove continuity after interruption.
    Args: site is the verified daemon log directory.
    How: Bind both inodes and the marker change time, excluding mutable log contents.
    Returns: A single receipt field. Missing or linked markers fail verification.
    """
    directory = site.lstat()
    marker = (site / '.leanstack-owner').lstat()
    if marker.st_nlink != 1:
        raise ValueError(f'Linked log owner marker: {site}')
    return f'{directory.st_dev}:{directory.st_ino}:{marker.st_dev}:{marker.st_ino}:{marker.st_ctime_ns}'


def reserve_site(root: Path, domain: str, user: str) -> str:
    """Reserve fresh daemon logs before the home ownership handoff.

    Why: Provisioning must not claim stale logs when a login is reused.
    Args: root anchors the host, domain identifies the site and user names its local account.
    How: Require both names to be free and prepare only the root-controlled directory.
    Returns: The directory binding for the handoff receipt. Existing resources abort creation.
    """
    account = account_identity(user)
    site = root / LOG_ROOT.relative_to('/') / 'sites' / user
    if os.path.lexists(site) or os.path.lexists(root / RULES / (SITE_PREFIX + user)):
        raise ValueError(f'Unclaimed site log directory or policy already exists for {user}')
    return _log_binding(prepare_site(root, domain, account))


def _check_reservation(root: Path, domain: str, account: pwd.struct_passwd, binding: str) -> None:
    """Verify pending logs without repairing or adopting unrelated files.

    Why: Only older handoffs published their sealed rule before recording the home digest.
    Args: root anchors the host, domain and account identify the reservation, binding is its receipt or legacy.
    How: Verify directory metadata, owner marker, recorded identity and any already published rule.
    Returns: None. Missing proof, changed ownership or policy conflicts raise an error.
    """
    user = account.pw_name
    site = root / LOG_ROOT.relative_to('/') / 'sites' / user
    info = site.lstat()
    if (site.resolve() != site or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_gid != account.pw_gid or stat.S_IMODE(info.st_mode) != 0o2750):
        raise ValueError(f'Unexpected site log directory: {site}')
    _site_marker(site, domain, account.pw_uid, False)
    if _log_binding(site) != binding and binding != 'legacy':
        raise ValueError(f'Changed log reservation for {domain}')
    for name in (*ANGIE_FILES, 'php-slow.log'):
        _check_daemon_log(site / name, account.pw_gid)
    rule = root / RULES / (SITE_PREFIX + user)
    if binding == 'legacy' or os.path.lexists(rule):
        if _owned_rule(rule) != _seal(site_rule(root, user)):
            raise ValueError(f'Changed log policy for {domain}')


def publish_site(root: Path, domain: str, user: str, binding: str) -> None:
    """Validate application logs as the tenant after the verified home handoff.

    Why: A service without supplementary groups cannot traverse the staging home under su.
    Args: root anchors the host, domain and user select the site and binding pins the reserved logs.
    How: Check ownership before publishing the effective host and site rules under the host lease.
    Returns: None. Failures propagate to the creation command that owns rollback.
    """
    _check_reservation(root, domain, account_identity(user), binding)
    publish(root, {HOST_RULE: effective_host_rule(root), SITE_PREFIX + user: site_rule(root, user)})


def _systemctl(*args: str) -> str:
    """Read or signal a native service without prompting.

    Why: Rotation hooks cannot wait for interactive authorization.
    Args: args supplies systemctl arguments as separate strings.
    How: Capture text output with a ten second timeout and require successful completion.
    Returns: Trimmed output. Launch, exit and timeout errors propagate.
    """
    return subprocess.check_output(['systemctl', '--no-ask-password', *args], text=True, timeout=10).strip()


def _angie_master() -> int:
    """Identify the Angie master reported by systemd.

    Why: Only a confirmed inactive service may skip the descriptor check.
    Args: None.
    How: Read ActiveState and MainPID together and reject inconsistent service state.
    Returns: The active master PID above one or zero for inactivity. Uncertain state raises ValueError.
    """
    properties = dict(line.split('=', 1) for line in
                      _systemctl('show', '-p', 'ActiveState', '-p', 'MainPID', 'angie.service').splitlines())
    state, pid = properties.get('ActiveState'), int(properties.get('MainPID', -1))
    if state == 'inactive' and pid == 0:
        return 0
    if state != 'active' or pid <= 1:
        raise ValueError('Angie service state is uncertain. Check systemctl status angie')
    return pid


def _process_logs(pid: str, directory: Path) -> Iterator[Path]:
    """Inspect one process's open Angie logs.

    Why: An individual descriptor may close between enumeration and inspection.
    Args: pid names a process in procfs and directory limits matches to the managed log tree.
    How: Read descriptor links and ignore only those that disappear during the scan.
    Returns: An iterator of access and error log paths. A missing process directory raises FileNotFoundError.
    """
    for fd in Path(f'/proc/{pid}/fd').iterdir():
        with suppress(FileNotFoundError):
            target = Path(os.readlink(fd))
            if target.is_relative_to(directory) and target.name.startswith(('access.log', 'error.log')):
                yield target


def _writer_fds(master: int, directory: Path) -> Iterator[Path]:
    """Enumerate open Angie logs under a managed directory.

    Why: Workers can retain archives after the master reopens its own files.
    Args: master is the active PID or zero and directory limits the log tree.
    How: Walk the master's and children's descriptors, tolerating closed descriptors and exited workers.
    Returns: An iterator of matching paths, empty when inactive. A missing master propagates an error.
    """
    if not master:
        return
    children = Path(f'/proc/{master}/task/{master}/children').read_text().split()
    yield from _process_logs(str(master), directory)
    for pid in children:
        with suppress(FileNotFoundError):
            yield from _process_logs(pid, directory)


def _has_archive(master: int, directory: Path) -> bool:
    """Detect a writer still holding a retired log.

    Why: Compression or removal would strand later writes.
    Args: master is the active PID or zero and directory limits the log tree.
    How: Stop at the first rotated or deleted access or error log descriptor.
    Returns: True if any writer still holds an archive. Inspection errors propagate.
    """
    return any(path.name.startswith(('access.log.', 'error.log.')) or path.name.endswith(' (deleted)')
               for path in _writer_fds(master, directory))


def angie_reopen(directory: Path, *, only_if_needed: bool = False) -> None:
    """Reopen once and wait for the running master and workers to release archived logs.

    Why: A failed reopen must block another rotation of the writable archive.
    Args: directory limits the log tree and only_if_needed skips signaling when no archive is open.
    How: Send USR1 to the active master and poll its writers for up to ten seconds.
    Returns: None. Service errors propagate and persistent archive writers raise RuntimeError.
    """
    master = _angie_master()
    if not master or (only_if_needed and not _has_archive(master, directory)):
        return
    _systemctl('kill', '--kill-who=main', '--signal=USR1', 'angie.service')
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not _has_archive(master, directory):
            return
        time.sleep(0.1)
    raise RuntimeError(f'Angie still writes to a rotated log under {directory}. Check Angie and retry the reopen')


def effective_host_rule(root: Path) -> str:
    """Cover the exact Valkey path when LeanStack configured it and no other rule owns it.

    Why: Valkey packages may already supply their own rotation rule.
    Args: root anchors the host configuration and logs.
    How: Check the exact logfile directive, previous coverage and native parser inventory.
    Returns: Unsealed host policy with optional cache coverage. File and parser launch errors propagate.
    """
    path = root / 'var/log/valkey/valkey.log'
    config = root / 'etc/valkey/valkey.conf'
    if not path.is_file() or not config.is_file():
        return host_rule(root)
    directives = re.findall(r'(?m)^\s*(logfile|include)\s+([^#\n]+)', config.read_text())
    if [(key, value.strip().strip('"')) for key, value in directives] != [('logfile', '/var/log/valkey/valkey.log')]:
        return host_rule(root)
    previous = root / RULES / HOST_RULE
    if previous.is_file() and str(path) in previous.read_text():
        return host_rule(root, valkey=True)
    _, details = _debug(root / CONFIG)
    return host_rule(root, valkey=f'considering log {path}' not in details)


def install_host(root: Path) -> None:
    """Install the host rule and report a deliberately inactive native scheduler.

    Why: Installation must respect the operator's scheduler and existing rules.
    Args: root is the resolved host root under the caller's maintenance lease.
    How: Check the log directory, publish the effective rule and inspect scheduling on the live host.
    Returns: None. Unsafe paths and policy failures propagate.
    """
    log_dir = root / LOG_ROOT.relative_to('/')
    if log_dir.parent.resolve() != log_dir.parent:
        raise ValueError(f'Redirected log directory: {log_dir.parent}')
    _directory(log_dir, 0o755)
    publish(root, {HOST_RULE: effective_host_rule(root)})
    if root == Path('/'):
        report_schedule()


def report_schedule() -> None:
    """Report missing or disabled native scheduling without changing operator policy.

    Why: An installed policy alone does not ensure scheduled rotation.
    Args: None.
    How: Query the native timer and treat unavailable status as unknown.
    Returns: None. Inactive or unknown status writes a warning to standard error.
    """
    try:
        state = _systemctl('is-active', 'logrotate.timer')
    except subprocess.CalledProcessError as error:
        output = error.output
        if isinstance(output, bytes):
            output = output.decode(errors='replace')
        state = (output.strip() if isinstance(output, str) else '') or 'unknown'
    except (OSError, subprocess.SubprocessError):
        state = 'unknown'
    if state != 'active':
        print(f'WARNING: logrotate.timer is {state}. Check the effective rotation schedule.', file=sys.stderr)


def main() -> None:
    """Dispatch installer, tenant and native logrotate actions.

    Why: All entry points must use the same ownership and reopen checks.
    Args: None.
    How: Parse the process arguments, resolve the selected root and enforce action arity.
    Returns: None on success. Usage errors exit with status two and operational failures exit with status one.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('install', 'reserve', 'verify', 'create', 'retire', 'angie-before', 'angie-reopen'))
    parser.add_argument('values', nargs='*')
    args = parser.parse_args()
    root = Path(os.environ.get('LEANSTACK_ROOT') or '/').resolve()
    try:
        if args.action == 'install' and not args.values:
            install_host(root)
        elif args.action == 'reserve' and len(args.values) == 2:
            print(reserve_site(root, *args.values))
        elif args.action == 'verify' and len(args.values) == 4:
            domain, user, binding, phase = args.values
            _check_reservation(root, domain, account_identity(user), binding)
            if phase != 'handoff' and not (root / RULES / (SITE_PREFIX + user)).is_file():
                raise ValueError(f'Missing log policy for {domain}')
        elif args.action == 'create' and len(args.values) == 3:
            publish_site(root, *args.values)
        elif args.action == 'retire' and len(args.values) in (2, 3):
            domain, user, *receipt = args.values
            retire_site(root, domain, account_identity(user), *receipt)
        elif args.action.startswith('angie-') and len(args.values) == 1:
            angie_reopen(Path(args.values[0]), only_if_needed=args.action == 'angie-before')
        else:
            parser.error('Incorrect arguments for log rotation action')
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Log rotation: {error}\n')


if __name__ == '__main__':
    main()
