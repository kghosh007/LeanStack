"""Opt in to Ubuntu's local CrowdSec engine and web-only nftables bouncer."""
import argparse
from contextlib import suppress
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup import sync_directory
from maintenance import MaintenanceLock
from recovery import read_private_file

CONF = Path('/etc/crowdsec')
UNITS = Path('/etc/systemd/system')
LOGS = Path('/var/log/lsctl/sites')
HUB = Path('/var/lib/crowdsec/hub')
ENGINE = 'crowdsec'
BOUNCER = 'crowdsec-firewall-bouncer'
WEB = 'ls-crowdsec-web.service'
PACKAGES = (ENGINE, BOUNCER)
MANAGED = CONF / 'leanstack-managed'
ENABLED = CONF / 'leanstack-enabled'
OWNER = 'leanstack-crowdsec-v1\n'
LEGACY = CONF / 'parsers/s02-enrich/whitelists.yaml'
LEGACY_DIGEST = '2a951e95dc87700e43efb021d03cdec7c3f807213f4883982b9a1947513d9973'
LOCAL = CONF / 'bouncers/crowdsec-firewall-bouncer.yaml.local'
SCENARIOS = ('http-bf-wordpress_bf', 'http-wordpress_wpconfig', 'http-wordpress_user-enum')
TABLES = {'ip': 'ls_web', 'ip6': 'ls_web6'}
CONDITION = f'[Unit]\nConditionPathExists={ENABLED}\n'
OVERRIDE = """nftables:
  ipv4:
    enabled: true
    set-only: true
    table: ls_web
    chain: web
  ipv6:
    enabled: true
    set-only: true
    table: ls_web6
    chain: web
"""


def table(family: str) -> str:
    """Describe one private input chain and timed set.
    Why: Decisions must never interrupt SSH or replace an operator chain.
    Args: family is ip or ip6.
    How: Match only HTTP, HTTPS and QUIC in separate address-family tables.
    Returns: The expected stateless nftables policy without address data.
    """
    suffix = '6' if family == 'ip6' else ''
    name = f'crowdsec{suffix}-blacklists'
    return f"""table {family} {TABLES[family]} {{
    set {name} {{
        type ipv{suffix or '4'}_addr
        flags timeout
    }}
    chain web {{
        type filter hook input priority filter - 10; policy accept;
        tcp dport {{ 80, 443 }} {family} saddr @{name} counter drop
        udp dport 443 {family} saddr @{name} counter drop
    }}
}}
"""


POLICY = {
    CONF / 'online_api_credentials.yaml': '# LeanStack local decisions only\n',
    CONF / 'config.yaml.local': 'crowdsec_service:\n  acquisition_path: /etc/crowdsec/leanstack.yaml\n',
    CONF / 'leanstack.yaml': f'filenames:\n  - {LOGS}/*/access.log\nlabels:\n  type: nginx\n',
    CONF / 'leanstack.nft': ''.join(f'create table {family} {name}\n' + table(family)
                                    for family, name in TABLES.items()),
    UNITS / 'crowdsec.service.d/leanstack.conf': CONDITION,
    UNITS / 'crowdsec-firewall-bouncer.service.d/leanstack.conf': CONDITION + f'Requires={WEB}\nAfter={WEB}\n',
    UNITS / WEB: f"""[Unit]
PartOf={BOUNCER}.service
ConditionPathExists={ENABLED}
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/crowdsec/leanstack.nft
ExecStop=/usr/sbin/nft "delete table ip ls_web; delete table ip6 ls_web6"
""",
}


def run(*args: str, probe: bool = False) -> str:
    """Run a bounded native command without forwarding private diagnostics.
    Why: Package hooks and local API output may contain credentials.
    Args: args is a fixed command with individual arguments. probe allows a negative result.
    How: Discard diagnostics and keep only requested status data. Allow more time for APT.
    Returns: Stripped output or empty for a failed probe. Other failures raise.
    """
    apt = args[0] == 'apt-get'
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL if apt else subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, timeout=300 if apt else 30,
                            env={**os.environ, 'LC_ALL': 'C', 'DEBIAN_FRONTEND': 'noninteractive'})
    if result.returncode:
        if probe:
            return ''
        raise ValueError(f'{args[0]} {args[1]} failed (exit {result.returncode})')
    return (result.stdout or '').strip()


def installed(name: str) -> bool:
    """Check one installed Debian package.
    Why: Configuration remnants do not establish package readiness.
    Args: name identifies an engine or bouncer package.
    How: Require the configured dpkg state.
    Returns: True only for an installed package.
    """
    return run('dpkg-query', '-W', '-f=${db:Status-Status}', name, probe=True) == 'installed'


def publish(path: Path, body: str, *, before: str | None = None) -> None:
    """Publish a private control file without adopting unknown content.
    Why: Interrupted provisioning must retry without replacing operator edits.
    Args: path is the fixed destination, body the desired text and before the optional package original.
    How: Check private bytes, sync an adjacent temporary file and commit the reviewed generation.
    Returns: None. Refuse redirection, unsafe metadata and changed bytes.
    """
    if path.parent.resolve() != path.parent:
        raise ValueError(f'Redirected directory for {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(path):
        current = read_private_file(path, 8192).decode()
        if current == body:
            return
        if current != before:
            raise ValueError(f'Preserve edited {path}')
    descriptor, name = tempfile.mkstemp(dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(body.encode())
            stream.flush()
            os.fsync(stream.fileno())
        if before is None:
            os.link(temp, path)
        else:
            if read_private_file(path, 8192).decode() != before:
                raise ValueError(f'Preserve changed {path}')
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    sync_directory(path.parent)


def logs() -> set[Path]:
    """Find protected Angie inputs for the same glob used by the engine.
    Why: Tenant-writable log streams must never create host-wide decisions.
    Args: None.
    How: Keep directories host-owned. Accept root or the Angie worker after logrotate reopens a file.
    Returns: Expected file paths. Unsafe inputs raise before activation.
    """
    paths = set(LOGS.glob('*/access.log'))
    worker = pwd.getpwnam('www-data').pw_uid
    for path in (LOGS.parent, LOGS, *paths, *(p.parent for p in paths)):
        info = path.lstat()
        regular = path in paths
        if (path.resolve() != path or info.st_mode & 0o022
                or (info.st_uid != os.geteuid() and not (regular and info.st_uid == worker))
                or (regular and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
                or (not regular and not stat.S_ISDIR(info.st_mode))):
            raise ValueError(f'Unsafe site log path {path}')
    return paths


def claim() -> None:
    """Reserve a new installation or resume a previously claimed one.
    Why: Package setup must not take over existing credentials, rules or service overrides.
    Args: None.
    How: Check the platform and reserved names, then preserve the exact historical installer whitelist.
    Returns: None. Refuse unrelated state before package mutation.
    """
    if not {'ID=ubuntu', 'VERSION_CODENAME=noble'} <= set(Path('/etc/os-release').read_text().splitlines()):
        raise ValueError('This CrowdSec package integration requires Ubuntu 24.04')
    if not os.path.lexists(MANAGED):
        reserved = [Path('/var/lib/crowdsec'), UNITS / WEB]
        for name in PACKAGES:
            reserved.extend((UNITS / f'{name}.service', UNITS / f'{name}.service.d'))
        if (any(installed(name) for name in PACKAGES) or any(os.path.lexists(p) for p in reserved)
                or any(p not in (LEGACY, LEGACY.parent, LEGACY.parent.parent) for p in CONF.rglob('*'))
                or any(p.is_symlink() for p in (CONF, LEGACY.parent.parent, LEGACY.parent, LEGACY))):
            raise ValueError('Preserve existing CrowdSec installation or policy')
        if LEGACY.exists() and (not LEGACY.is_file() or LEGACY.stat().st_size > 4096
                                or hashlib.sha256(LEGACY.read_bytes()).hexdigest() != LEGACY_DIGEST):
            raise ValueError('Preserve edited legacy whitelist')
    publish(MANAGED, OWNER)
    if LEGACY.exists() and not LEGACY.is_symlink():
        saved = LEGACY.with_suffix('.yaml.leanstack-original')
        if os.path.lexists(saved) or hashlib.sha256(LEGACY.read_bytes()).hexdigest() != LEGACY_DIGEST:
            raise ValueError('Preserve conflicting whitelist')
        LEGACY.rename(saved)
        sync_directory(LEGACY.parent)


def configure() -> None:
    """Install package defaults behind the disabled service condition.
    Why: The engine must register locally before the package creates its private bouncer key.
    Args: None.
    How: Preseed local-only settings, install in order, link bundled scenarios and validate both daemons.
    Returns: None. A failed stage retains the disabled inputs for review and retry.
    """
    for path, body in POLICY.items():
        publish(path, body)
    for name in PACKAGES:
        if not installed(name):
            run('apt-get', 'install', '-y', '--no-remove', '--no-install-recommends', '--no-upgrade', name)
    for kind, item in [('collections', 'wordpress'), *(('scenarios', name) for name in SCENARIOS)]:
        source = HUB / kind / 'crowdsecurity' / f'{item}.yaml'
        link = CONF / kind / source.name
        if not os.path.lexists(link):
            link.symlink_to(source)
        if not link.is_symlink() or link.readlink() != source or not source.is_file():
            raise ValueError(f'Review CrowdSec item {item}')
    local = read_private_file(LOCAL, 8192).decode()
    original = local.removesuffix(OVERRIDE)
    if not re.fullmatch(r'mode: nftables\napi_key: [a-zA-Z0-9]+\n', original):
        raise ValueError('Review package bouncer registration and nftables backend')
    publish(LOCAL, original + OVERRIDE, before=original)
    run('systemctl', 'daemon-reload')
    run('crowdsec', '-t')
    run(BOUNCER, '-c', str(LOCAL.with_suffix('')), '-t')


def pulling() -> bool:
    """Confirm that the local bouncer is receiving decisions.
    Why: A running service can have invalid API credentials.
    Args: None.
    How: Match the package identity and at most three ten-second pull intervals in redacted CSV.
    Returns: True only for a recent validated loopback pull.
    """
    name = LOCAL.with_suffix('.id').read_text().strip()
    data = run('cscli', 'bouncers', 'list', '-o', 'raw', probe=True)
    for row in csv.DictReader(data.splitlines()):
        if (row.get('name') == name and row.get('revoked') == 'validated'
                and row.get('ip') == '127.0.0.1' and row.get('type') == BOUNCER):
            try:
                last = datetime.strptime(row['last_pull'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
            except (ValueError, TypeError, KeyError):
                return False
            return 0 <= time.time() - last.timestamp() <= 30
    return False


def status() -> dict[str, bool]:
    """Observe the local protection layers independently.
    Why: Neither package presence nor an enabled service proves enforcement.
    Args: None.
    How: Compare current log descriptors, bouncer pulls and stateless kernel tables with managed policy.
    Returns: Public readiness flags without log data or keys.
    """
    state = dict.fromkeys(('managed', 'installed', 'enabled', 'active', 'observing', 'enforcing'), False)
    if os.environ.get('LEANSTACK_ROOT'):
        return state
    state['installed'] = all(installed(name) for name in PACKAGES)
    state['managed'] = MANAGED.is_file() and read_private_file(MANAGED, 128) == OWNER.encode()
    if not state['installed']:
        return state
    state['enabled'] = (state['managed'] and ENABLED.is_file()
                        and all(run('systemctl', 'is-enabled', name, probe=True) == 'enabled' for name in PACKAGES))
    state['active'] = all(run('systemctl', 'is-active', name, probe=True) == 'active' for name in PACKAGES)
    if not state['managed']:
        return state
    pid = run('systemctl', 'show', '--value', '-p', 'MainPID', ENGINE)
    observed = set()
    if pid.isdecimal() and int(pid):
        for fd in Path(f'/proc/{pid}/fd').iterdir():
            with suppress(FileNotFoundError):
                observed.add(fd.readlink())
        expected = logs()
        state['observing'] = bool(expected) and expected <= observed
    state['enforcing'] = (state['enabled'] and state['active'] and state['observing'] and pulling()
                          and all(run('nft', '-st', 'list', 'table', family, name, probe=True).split()
                                  == table(family).split() for family, name in TABLES.items()))
    return state


def disable() -> None:
    """Withdraw only the managed security services.
    Why: A failed first activation must leave no web filter active after reboot.
    Args: None.
    How: Close the start condition before stopping the bouncer, its dependent tables and engine.
    Returns: None after confirmed withdrawal. Failed service or table checks raise.
    """
    ENABLED.unlink(missing_ok=True)
    sync_directory(CONF)
    for name in reversed(PACKAGES):
        if installed(name):
            run('systemctl', 'disable', '--now', name)
            if run('systemctl', 'is-active', name, probe=True):
                raise ValueError(f'Check remaining {name} service')
    tables = run('nft', 'list', 'tables').splitlines()
    if any(f'table {f} {n}' in tables for f, n in TABLES.items()):
        raise ValueError('Inspect remaining web tables')


def change(action: str) -> dict[str, bool]:
    """Apply a serialized operator choice on the real host.
    Why: Default installs must not start a firewall or take over existing rules.
    Args: action selects enable or disable under the caller's maintenance lease.
    How: Check ownership before changes, validate offline, then activate and verify or withdraw.
    Returns: Observed status. Failed activation propagates after cleanup.
    """
    managed = MANAGED.is_file() and read_private_file(MANAGED, 128) == OWNER.encode()
    if action == 'disable' and not managed:
        raise ValueError('No managed CrowdSec installation')
    if managed and os.path.lexists(ENABLED) and read_private_file(ENABLED, 128) != b'enabled\n':
        raise ValueError('Preserve changed CrowdSec activation marker')
    if action == 'enable' and not logs():
        raise ValueError('Provision a site with protected Angie logs first')
    tables = run('nft', 'list', 'tables').splitlines()
    for family, name in TABLES.items():
        if f'table {family} {name}' in tables and (not managed or
                run('systemctl', 'is-active', WEB, probe=True) != 'active' or
                run('nft', '-st', 'list', 'table', family, name).split() != table(family).split()):
            raise ValueError(f'Preserve existing firewall table {name}')
    if action == 'disable':
        disable()
        return status()
    claim()
    configure()
    state = status()
    if state['enforcing']:
        return state
    publish(ENABLED, 'enabled\n')
    try:
        run('systemctl', 'enable', *PACKAGES)
        run('systemctl', 'restart', ENGINE)
        run('systemctl', 'restart', BOUNCER)
        for _ in range(10):
            result = status()
            if result['enforcing']:
                return result
            time.sleep(1)
        raise ValueError('Could not verify site logs and web enforcement')
    except (OSError, ValueError, subprocess.SubprocessError):
        disable()
        raise


def main() -> None:
    """Dispatch the installed optional security command.
    Why: CLI aliases must use the same host lock and emit only public observations.
    Args: None. Read a single action from the command line.
    How: Keep status read-only and require root on the installed host for changes.
    Returns: None on success. Invalid arguments or failed checks exit nonzero.
    """
    parser = argparse.ArgumentParser(prog='lsctl crowdsec')
    parser.add_argument('action', nargs='?', choices=('enable', 'disable', 'status'), default='status')
    action = parser.parse_args().action
    if os.geteuid() and not os.environ.get('LEANSTACK_ROOT'):
        parser.error('Run as root to inspect private service state')
    try:
        if action == 'status':
            result = status()
        else:
            if os.environ.get('LEANSTACK_ROOT') or os.geteuid():
                parser.error('Changes require root on the installed host')
            with MaintenanceLock() as lease:
                lease.require_held()
                result = change(action)
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'CrowdSec {action} failed. {error}\n')


if __name__ == '__main__':
    main()
