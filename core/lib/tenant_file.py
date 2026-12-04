"""Publish WordPress files with tenant privileges."""

import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import stat
import sys
import tempfile


def replace_tenant_file(path: Path, before: bytes | None, after: bytes | None) -> None:
    """Compare the tenant-owned file with its before-image. Atomically publish the replacement or remove it on rollback."""
    if path.resolve() != path:
        raise ValueError('Tenant cron file path changed')
    path.parent.mkdir(exist_ok=True)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = '.leanstack-cron-' + secrets.token_hex(12)
    try:
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            saved = None
            mode = 0o644
        else:
            with os.fdopen(descriptor, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                    raise ValueError('Unknown tenant cron file ownership')
                mode = stat.S_IMODE(info.st_mode)
                saved = stream.read(1024 * 1024 + 1)
        if saved != before:
            raise ValueError('Tenant cron file changed')
        if after is None:
            os.unlink(path.name, dir_fd=parent)
        else:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(after)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
            os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        os.close(parent)


def install_object_cache(webroot: Path, user: str) -> None:
    """Install the redis-cache drop-in only when absent. Leave every existing directory entry untouched.

    The short-lived helper drops root privileges before opening any tenant path.
    A concurrent installer or operator wins the final link without losing their file.
    """
    if os.geteuid() == 0:
        account = pwd.getpwnam(user)
        if account.pw_uid == 0 or account.pw_gid == 0:
            raise ValueError("WordPress object cache requires a tenant account")
        os.setgroups([])
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
    content = webroot / "wp-content"
    target = content / "object-cache.php"
    if os.path.lexists(target):
        return
    plugin = content / "plugins/redis-cache"
    for source in (plugin / "includes/object-cache.php", plugin / "object-cache.php"):
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as original:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Redis Object Cache source must be a regular file")
            with tempfile.NamedTemporaryFile(dir=content, prefix=".leanstack-object-cache-") as staged:
                shutil.copyfileobj(original, staged)
                staged.flush()
                os.fchmod(staged.fileno(), 0o644)
                os.fsync(staged.fileno())
                try:
                    os.link(staged.name, target)
                except FileExistsError:
                    pass
        return


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--object-cache":
        install_object_cache(Path(sys.argv[3]), sys.argv[2])
        sys.exit(0)
    # Only the privileged planner supplies this bounded pair over stdin.
    pair = json.loads(sys.stdin.buffer.read(4 * 1024 * 1024 + 32))
    if not isinstance(pair, list) or len(pair) != 2 or any(
        value is not None and (not isinstance(value, str) or len(value) > 2 * 1024 * 1024) for value in pair
    ):
        raise ValueError("Invalid before-image or replacement")
    before, after = (None if value is None else bytes.fromhex(value) for value in pair)
    replace_tenant_file(Path(sys.argv[1]), before, after)
