"""Own the fallback pair used by Angie's variable-based TLS certificate directives."""
import os
from pathlib import Path
import pwd
import shlex
import stat
import subprocess
import sys
import tempfile


MANAGED_WORKER = "www-data"


def worker_uid(directory: Path) -> int:
    """Resolve the named Angie worker from the host's main configuration before changing key access."""
    config = directory / "angie.conf"
    if config.is_file():
        # Only an explicit main-context directive can authorize access to a private key.
        tokens = shlex.shlex(config.read_text(), posix=True, punctuation_chars=";{}")
        tokens.whitespace_split = True
        names: list[str] = []
        statement: list[str] = []
        depth = 0
        for token in tokens:
            if token and set(token) <= set(";{}"):
                for mark in token:
                    if mark == ";" and depth == 0 and statement[:1] == ["user"] and len(statement) in (2, 3):
                        names.append(statement[1])
                    depth += int(mark == "{") - int(mark == "}")
                    statement.clear()
            elif depth == 0:
                statement.append(token)
        if len(names) != 1:
            raise ValueError(f"Expected one explicit worker user directive in {config}")
        return pwd.getpwnam(names[0]).pw_uid
    if directory == Path("/etc/angie"):
        raise ValueError(f"Missing Angie worker configuration at {config}")
    return pwd.getpwnam(MANAGED_WORKER).pw_uid


def worker_key_access(key: Path, uid: int, *, apply: bool = False) -> bool:
    """Check or set a POSIX ACL granting only the owner and one unprivileged worker access."""
    if uid <= 0:
        raise ValueError("Angie fallback keys require an unprivileged worker")
    rules = ["user::rw-", f"user:{uid}:r--", "group::---", "mask::r--", "other::---"]
    if apply:
        subprocess.run(["setfacl", "--set", ",".join(rules), "--", str(key)], check=True, timeout=10)
    result = subprocess.run(["getfacl", "-cpn", "--", str(key)], capture_output=True,
                            text=True, check=True, timeout=10)
    return result.stdout.strip().splitlines() == rules


def prepare_fallback(directory: Path, uid: int, *, defer_existing_acl: bool = False) -> None:
    """Keep the host-owned key, issue its missing certificate and verify least-privilege read access.

    The caller holds the host maintenance lease. Upgrade defers the existing ACL to
    its recorded configuration transaction. An orphan certificate needs operator review.
    """
    ssl = directory / "ssl"
    if ssl.is_symlink() or directory.is_symlink():
        raise ValueError("Expected a regular Angie configuration directory")
    if not ssl.exists():
        ssl.mkdir(mode=0o755, parents=True)
        ssl.chmod(0o755)  # The worker must traverse a freshly created directory under any installer umask.
    cert, key = ssl / "default.crt", ssl / "default.key"
    for asset in (cert, key):
        if os.path.lexists(asset):
            info = asset.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size == 0 or
                    info.st_uid != os.geteuid()):
                raise ValueError(f"Expected a nonempty host-owned regular file at {asset}")
    if not key.exists() and cert.exists():
        raise ValueError("The fallback certificate has no private key; restore the matching key")
    if not cert.exists():
        with tempfile.TemporaryDirectory(prefix=".leanstack-tls-", dir=ssl) as scratch:
            new_key, new_cert = Path(scratch) / key.name, Path(scratch) / cert.name
            args = ["-key", str(key)] if key.exists() else ["-newkey", "rsa:2048", "-keyout", str(new_key)]
            subprocess.run(["openssl", "req", "-x509", "-nodes", "-days", "3650", *args,
                            "-out", str(new_cert), "-subj", "/CN=localhost"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=60)
            if new_key.exists():
                if not worker_key_access(new_key, uid, apply=True):
                    raise RuntimeError("Fallback key ACL verification failed")
                os.link(new_key, key)
                new_key.unlink()
            new_cert.chmod(0o644)
            os.link(new_cert, cert)
    # Angie loads variable-backed certificates during a handshake. Its syntax check alone
    # accepts a mismatched pair, so compare public keys before changing the retained key ACL.
    certificate_public = subprocess.check_output(
        ["openssl", "x509", "-in", str(cert), "-noout", "-pubkey"], stderr=subprocess.PIPE, timeout=10)
    key_public = subprocess.check_output(
        ["openssl", "pkey", "-in", str(key), "-passin", "pass:", "-pubout"], stderr=subprocess.PIPE, timeout=10)
    if certificate_public != key_public:
        raise ValueError("Fallback certificate and private key do not match; restore the matching pair")
    if not defer_existing_acl and not worker_key_access(key, uid) and not worker_key_access(key, uid, apply=True):
        raise RuntimeError("Fallback key ACL verification failed")


if __name__ == "__main__":
    try:
        root = Path(sys.argv[1])
        prepare_fallback(root, worker_uid(root))
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Angie fallback TLS preparation failed: {error}")
