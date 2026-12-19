"""Run native Angie, PHP-FPM and logrotate against two disposable HTTP sites."""

import contextlib
import gzip
import http.client
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'core/lib'))
import log_rotation as logs


class LocalHTTP(http.client.HTTPConnection):
    """HTTP transport restricted to the fixture's Unix socket."""

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(self.host)


def request(root, site, path):
    with contextlib.closing(LocalHTTP(str(root / 'web.sock'))) as connection:
        connection.request('GET', path, headers={'Host': f'{site}.test'})
        response = connection.getresponse()
        return response.status, response.read()


def stop(process):
    """Terminate only the disposable child started by this fixture."""
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=10)


def launch(stack, args, ready, output):
    with output.open('wb') as stream:
        process = subprocess.Popen(args, stdout=stream, stderr=stream)
    stack.callback(stop, process)
    until = time.monotonic() + 5
    while time.monotonic() < until:
        if process.poll() is not None:
            raise RuntimeError(output.read_text(errors='replace'))
        if ready.is_socket():
            return process
        time.sleep(0.02)
    raise RuntimeError(f'Listener did not start: {ready}')


def fixture_logs(root, site):
    if os.geteuid() == 0:
        account = logs.account_identity(site)
        folder = logs.prepare_site(root, f'{site}.test', account)
        app = root / 'home' / site / 'logs'
        app.mkdir(parents=True)
        for path in (app.parent, app):
            os.chown(path, account.pw_uid, account.pw_gid)
            path.chmod(0o750)
        mail = app / 'mail.log'
        mail.write_text(f'{site} mail event\n')
        os.chown(mail, account.pw_uid, account.pw_gid)
        mail.chmod(0o640)
    else:
        folder = root / 'var/log/lsctl/sites' / site
        folder.mkdir(parents=True)
        for name in (*logs.ANGIE_FILES, 'php-slow.log'):
            (folder / name).touch(mode=0o640)
    return folder


def render_files(root, sites):
    config = root / 'php.conf'
    fpm = f'[global]\nerror_log={root}/fpm.log\ndaemonize=no\n'
    servers = []
    for site in sites:
        folder = fixture_logs(root, site)
        script = root / f'{site}.php'
        script.write_text(f'<?php sleep(3); echo "{site} slow";')
        worker = site if os.geteuid() == 0 else pwd.getpwuid(os.getuid()).pw_name
        fpm += (f'[{site}]\nuser={worker}\ngroup={worker}\nlisten={root}/{site}.sock\n'
                'listen.mode=0666\npm=static\npm.max_children=1\nrequest_slowlog_timeout=1s\n'
                f'slowlog={folder}/php-slow.log\n')
        servers.append(f"""server {{
    listen unix:{root}/web.sock;
    server_name {site}.test;
    access_log {folder}/access.log combined buffer=32k flush=1s;
    error_log {folder}/error.log warn;
    root {root};
    location = /page {{ return 200 "{site}"; }}
    location = /slow {{
        fastcgi_param SCRIPT_FILENAME {script};
        fastcgi_param REQUEST_METHOD GET;
        fastcgi_pass unix:{root}/{site}.sock;
    }}
}}""")
    config.write_text(fpm)
    paths = '\n'.join(f'{name}_temp_path {root}/{name};' for name in
                      ('client_body', 'fastcgi', 'proxy', 'scgi', 'uwsgi'))
    (root / 'angie.conf').write_text(
        ('user www-data www-data;\n' if os.geteuid() == 0 else '')
        + f'daemon off; pid {root}/angie.pid; error_log {root}/global.log warn;\n'
        'worker_processes 1; events { worker_connections 128; }\n'
        f'http {{ {paths}\n' + '\n'.join(servers) + '\n}\n')


def local_manager(root, pid):
    """Bind logrotate's service calls to the exact disposable Angie process."""
    manager = root / 'systemctl'
    manager.write_text(f"""#!/bin/sh
case "$2" in
    show) printf 'MainPID=%s\\nActiveState=active\\n' {pid};;
    kill)
        [ -f {root}/withhold-signal ] || kill -USR1 {pid}
        ;;
    *) exit 1;;
esac
""")
    manager.chmod(0o700)
    return dict(os.environ, PATH=str(root) + os.pathsep + os.environ['PATH'])


def policy_command(root, sites):
    """Install the planned policy against a private scheduler state file."""
    config = root / logs.CONFIG
    (root / logs.RULES).mkdir(parents=True)
    config.write_text(f'include {root / logs.RULES}\n')
    helper = root / 'etc/lsctl/lib'
    helper.mkdir(parents=True)
    for filename in ('log_rotation.py', 'deployment.py'):
        shutil.copyfile(ROOT / 'core/lib' / filename, helper / filename)
    policy = logs.host_rule(root)
    if os.geteuid() != 0:
        policy = policy.replace('    su root root\n', '').replace('create 0640 root root', 'create 0640')
    rules = {logs.HOST_RULE: policy}
    if os.geteuid() == 0:
        rules.update({logs.SITE_PREFIX + site: logs.site_rule(root, site) for site in sites})
    logs.publish(root, rules)
    return ['logrotate', '--state', str(root / 'state'), str(config)]


def check_accounts(root, sites):
    """Check private modes and retire one fixture account's rotation state."""
    for site, other in (sites, sites[::-1]):
        logs_dir = root / 'var/log/lsctl/sites'
        commands = ['runuser', '-u', site, '--', 'cat']
        own = subprocess.run([*commands, str(logs_dir / site / 'access.log')], capture_output=True, timeout=5)
        foreign = subprocess.run([*commands, str(logs_dir / other / 'access.log')], capture_output=True, timeout=5)
        assert own.returncode == 0 and foreign.returncode != 0, (own.stderr, foreign.stderr)
        mail = root / 'home' / site / 'logs/mail.log.1'
        assert mail.stat().st_uid == pwd.getpwnam(site).pw_uid
        assert mail.read_text() == f'{site} mail event\n'
    chosen = sites[0]
    logs.retire_site(root, f'{chosen}.test', logs.account_identity(chosen))
    assert not (root / logs.RULES / (logs.SITE_PREFIX + chosen)).exists()
    assert (root / 'var/log/lsctl/sites' / sites[1] / 'access.log').exists()
    print('Distinct live account identities can read their own logs. Retiring A preserved B.')


def traffic(root, sites, command, env):
    def send_pages(index):
        for site in sites:
            assert request(root, site, f'/page?request={site}-{index}') == (200, site.encode())

    # Flush one marker on each side of the rename. Keep all four generations in retention.
    for start in range(0, 256, 64):
        send_pages(start)
        time.sleep(1.2)
        rotation = subprocess.Popen([*command, '--force'], env=env, stderr=subprocess.PIPE)
        try:
            for index in range(start + 1, start + 63):
                send_pages(index)
                if index == start + 1:
                    assert rotation.poll() is None, 'no HTTP requests overlapped logrotate'
                time.sleep(0.01)
            _, errors = rotation.communicate(timeout=25)
            assert rotation.returncode == 0, errors.decode(errors='replace')
        finally:
            stop(rotation)
        send_pages(start + 63)
        time.sleep(1.2)
        for site in sites:
            directory = root / 'var/log/lsctl/sites' / site
            assert f'request={site}-{start} HTTP' in (directory / 'access.log.1').read_text()
            assert f'request={site}-{start + 63} HTTP' in (directory / 'access.log').read_text()

    for site in sites:
        directory = root / 'var/log/lsctl/sites' / site
        seen = []
        for suffix in ('', '.1', '.2.gz', '.3.gz', '.4.gz'):
            path = directory / f'access.log{suffix}'
            reader = gzip.open if path.suffix == '.gz' else open
            with reader(path, 'rt') as stream:
                seen.extend(re.findall(r'GET /page\?request=(\S+) HTTP/', stream.read()))
        assert sorted(seen) == sorted(f'{site}-{index}' for index in range(256)), (site, seen)
        assert request(root, site, '/missing-after-rotation')[0] == 404
        assert 'missing-after-rotation' in (directory / 'error.log').read_text()
        assert request(root, site, '/slow') == (200, f'{site} slow'.encode())
        assert (directory / 'php-slow.log').stat().st_size


def check_failed_reopen(root, directory, command, env):
    archive = directory / 'access.log.1'
    (root / 'withhold-signal').touch()
    assert request(root, 'shop-a', '/page?before-failure') == (200, b'shop-a')
    first = subprocess.run([*command, '--force'], env=env, capture_output=True, timeout=25)
    assert first.returncode and b'Angie still writes' in first.stderr, first.stderr
    inode = archive.stat().st_ino
    assert request(root, 'shop-a', '/page?while-stale') == (200, b'shop-a')
    time.sleep(1.2)
    assert 'while-stale' in archive.read_text()
    idle = subprocess.run([*command, '--force'], env=env, capture_output=True, timeout=25)
    assert idle.returncode == 0 and archive.stat().st_ino == inode, idle.stderr
    # A second site may have a usable current file after a partial reopen.
    with (directory.parent / 'shop-b/access.log').open('a') as other:
        other.write('later write\n')
    second = subprocess.run([*command, '--force'], env=env, capture_output=True, timeout=25)
    assert second.returncode and archive.stat().st_ino == inode, second.stderr
    (root / 'withhold-signal').unlink()
    subprocess.run(['python3', str(root / 'etc/lsctl/lib/log_rotation.py'), 'angie-before',
                    str(directory.parent)], env=env, capture_output=True, check=True, timeout=15)
    assert request(root, 'shop-a', '/page?after-retry') == (200, b'shop-a')
    time.sleep(1.2)
    archived, live = archive.read_text(), (directory / 'access.log').read_text()
    for marker in ('before-failure', 'while-stale', 'after-retry'):
        assert (archived + live).count(f'/page?{marker} HTTP') == 1, marker
    assert 'after-retry' in live


def main():
    """Verify a live two-site rotation and a failed Angie reopen with no lost writes."""
    angie, fpm = sys.argv[1:]
    sites = ('shop-a', 'shop-b')
    with tempfile.TemporaryDirectory(prefix='ls-p72-') as work, contextlib.ExitStack() as stack:
        root = Path(work)
        root.chmod(0o755)
        (root / 'var/log').mkdir(parents=True)
        render_files(root, sites)
        php = launch(stack, [fpm, '-n', '-y', str(root / 'php.conf')], root / 'shop-b.sock', root / 'fpm.start')
        web = launch(stack, [angie, '-p', str(root), '-e', str(root / 'global.log'), '-c', str(root / 'angie.conf')],
                     root / 'web.sock', root / 'angie.start')
        (root / 'web.sock').chmod(0o666)
        env = local_manager(root, web.pid)
        command = policy_command(root, sites)
        for site in sites:
            assert request(root, site, '/missing-before-rotation')[0] == 404
            assert request(root, site, '/slow')[0] == 200
        traffic(root, sites, command, env)
        check_failed_reopen(root, root / 'var/log/lsctl/sites/shop-a', command, env)
        assert web.poll() is None and php.poll() is None
        if os.geteuid() == 0:
            stack.close()
            check_accounts(root, sites)
        print('Two live Angie/FPM sites retained all 512 numbered requests through four rotations.')
        print('New error and PHP slow logs appeared. Failed reopen kept the writable archive inode until retry.')


if __name__ == '__main__':
    main()
