"""Publish one checked tenant file after the parent has dropped Unix privileges."""

import json
import os
from pathlib import Path
import secrets
import stat
import sys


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


if __name__ == "__main__":
    # Only the privileged planner supplies this bounded pair over stdin.
    pair = json.loads(sys.stdin.buffer.read(4 * 1024 * 1024 + 32))
    if not isinstance(pair, list) or len(pair) != 2 or any(
        value is not None and (not isinstance(value, str) or len(value) > 2 * 1024 * 1024) for value in pair
    ):
        raise ValueError("Invalid before-image or replacement")
    before, after = (None if value is None else bytes.fromhex(value) for value in pair)
    replace_tenant_file(Path(sys.argv[1]), before, after)
