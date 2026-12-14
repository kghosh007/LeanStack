"""Manage the fallback TLS pair and proven site-owned Angie ACME state."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import ssl
import stat
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from maintenance import MaintenanceLock


MANAGED_WORKER = "www-data"


class CertificateStatus(TypedDict):
    """The named loopback origin's leaf certificate and system trust result."""

    domain: str
    expires_at: str
    sha256: str
    protocol: str
    negotiated_group: str | None
    trusted_for_domain: bool


def origin_certificate(domain: str) -> CertificateStatus:
    """Observe the certificate served for one origin name, including an untrusted fallback.
    Why: A certificate on disk can differ from the leaf served after a failed reload or renewal.
    Args: domain is a validated registered DNS name supplied by the local CLI.
    How: Make one bounded TLS handshake with SNI and hostname verification. Read the leaf and final verification code from that connection.
    Returns: UTC expiry, leaf fingerprint, protocol, observed group when reported, and trust result. Missing or incomplete observations raise an error.
    """
    result = subprocess.run(
        ["openssl", "s_client", "-connect", "127.0.0.1:443", "-servername", domain,
         "-verify_hostname", domain, "-verify", "10", "-no_ticket", "-showcerts"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)
    leaf = re.search(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", result.stdout, re.S)
    verification = re.findall(rb"(?m)^\s*Verify return code: (\d+) \(", result.stdout)
    protocol = re.search(rb"(?m)^(?:New, |Protocol\s*:\s*)(TLSv[0-9.]+)", result.stdout)
    group = re.search(rb"(?m)^Negotiated TLS1\.3 group: ([A-Za-z0-9_-]+)", result.stdout)
    if group is None:
        # Older OpenSSL prints the curve after ECDH. Plain DH reports only the key size.
        group = re.search(rb"(?m)^(?:Peer|Server) Temp Key: (?:ECDH, )?(?!ECDH,|DH,)([A-Za-z0-9_-]+),", result.stdout)
    if leaf is None or protocol is None or not verification or len(set(verification)) != 1:
        raise ValueError("Incomplete certificate observation from the named TLS origin")
    pem = leaf.group().decode("ascii")
    validity = subprocess.run(["openssl", "x509", "-noout", "-enddate"], input=leaf.group(),
                              capture_output=True, timeout=3, check=True).stdout.decode("ascii").strip()
    if not validity.startswith("notAfter="):
        raise ValueError("Missing certificate expiry from the named TLS origin")
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(validity.removeprefix("notAfter=")), timezone.utc)
    return {"domain": domain, "expires_at": expires.isoformat(),
            "sha256": hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest(),
            "protocol": protocol[1].decode("ascii"), "negotiated_group": group[1].decode("ascii") if group else None,
            "trusted_for_domain": verification[0] == b"0"}


def worker_uid(directory: Path) -> int:
    """Resolve the unprivileged worker before changing key access.
    Why: A variable-backed certificate is opened by the configured worker.
    Args: directory is the absolute Angie configuration directory.
    How: Parse one main-context user directive and resolve the account through NSS.
    Returns: The worker UID. Missing native configuration or an ambiguous directive raises ValueError.
    """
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
    """Check the fallback key ACL and optionally install it.
    Why: Only the key owner and the selected worker need access.
    Args: key is the private key path, uid is the positive worker UID, and apply enables mutation.
    How: Optionally apply the exact POSIX ACL and compare all entries returned by getfacl.
    Returns: True on an exact match. Invalid UIDs and native tool errors propagate.
    """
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

    Why: Angie needs a usable fallback while ACME issuance is pending.
    Args: directory is the Angie configuration root, uid is the worker UID, and defer_existing_acl leaves ACL publication to upgrade.
    How: Under the caller's lease, publish missing assets without replacement and verify the matching public keys.
    Returns: None on success. Conflicts, ACL failures and OpenSSL errors propagate.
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


def publish_fallback(root: Path, uid: int, lock: "MaintenanceLock") -> None:
    """Prepare a live fallback pair in private storage and publish only missing or unsafe assets.
    Why: A failed certificate generation or reload must preserve the surviving key, ACL and certificate.
    Args: root anchors the live host, uid identifies the unprivileged Angie worker and lock is the maintenance lease.
    How: Validate the existing files and build a matching pair privately. Stage only required changes with the generation marker.
    Returns: None for an unchanged or activated pair. Invalid assets and failed recovery prevent further publication.
    """
    from recovery import signature
    from tenant_config import _operation, _trusted, publish_angie

    directory = root / "etc/angie"
    ssl_dir = _trusted(root, directory / "ssl", missing=True)
    cert, key = ssl_dir / "default.crt", ssl_dir / "default.key"
    for path in (cert, key):
        if os.path.lexists(path):
            info = _trusted(root, path).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 1024 * 1024:
                raise ValueError(f"Unsafe Angie fallback file at {path}")
    if cert.exists() and key.exists():
        prepare_fallback(directory, uid, defer_existing_acl=True)
        if worker_key_access(key, uid):
            return
    if cert.exists() and not key.exists():
        raise ValueError("The fallback certificate has no private key; restore the matching key")
    if not ssl_dir.exists():
        ssl_dir.mkdir(mode=0o755)
        ssl_dir.chmod(0o755)
    before = {str(path): signature(path) for path in (key, cert)}
    with _operation(root, lock, "angie-tls") as transaction:
        scratch = transaction.directory / "pair"
        for path in (key, cert):
            if path.exists():
                (scratch / "ssl").mkdir(parents=True, exist_ok=True)
                (scratch / "ssl" / path.name).write_bytes(path.read_bytes())
        prepare_fallback(scratch, uid)
        if not key.exists() or not worker_key_access(key, uid):
            transaction.stage(key, (scratch / "ssl/default.key").read_bytes(), mode=0o640, read_uid=uid)
        if not cert.exists():
            transaction.stage(cert, (scratch / "ssl/default.crt").read_bytes(), mode=0o644)
        for entry in transaction.record["files"]:
            if before.pop(entry["path"]) != entry["before"]:
                raise RuntimeError("Angie fallback changed during preparation")
        transaction.record["unchanged_files"] = before
        publish_angie(root, directory, transaction, ())


def private_directory(directory: Path) -> bool:
    """Check a private ACME directory before inspecting its children.
    Why: Aliases and other writers invalidate ownership evidence.
    Args: directory is the absolute state root or client directory.
    How: Compare the canonical path, file type, effective owner and mode with the native private layout.
    Returns: True for a real administrator-owned 0700 directory. Filesystem inspection errors propagate.
    """
    info = directory.lstat()
    return (directory.resolve() == directory and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)


def acme_marker(directory: Path, domain: str, user: str, token: str) -> Path:
    """Name the ownership marker for one native client directory.
    Why: A client name can survive retirement and Unix names can be reused.
    Args: directory is the private client directory, domain and user identify the site, and token is its 32-digit operation nonce.
    How: Hash the site identity, nonce and directory device and inode into a bounded filename.
    Returns: The expected path of the empty marker. Invalid nonces or inaccessible directories raise an error.
    """
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid ACME ownership token")
    info = directory.lstat()
    identity = f"{domain}\n{user}\n{token}\n{info.st_dev}:{info.st_ino}\n".encode("ascii")
    return directory / (".leanstack-owner-" + hashlib.sha256(identity).hexdigest())


def owns_acme_state(marker: Path) -> bool:
    """Verify the root-issued marker without opening its target.
    Why: Historical directories and copied or edited markers must survive retirement.
    Args: marker is the expected operation-bound path below a verified private directory.
    How: Inspect the entry itself and require a single-link, empty, private regular file.
    Returns: True only for an exact private regular file. A missing or substituted marker returns False.
    """
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == 0)


def publish_acme_directory(directory: Path, domain: str, user: str, token: str) -> None:
    """Publish a marked client directory without replacing an existing filesystem entry.
    Why: A process may die between mkdir and issuing proof. The public directory must already carry proof when it appears.
    Args: directory is the unused client path under the private root, domain and user select the site, and token binds its creation.
    How: Complete the deterministic private stage, then rename without clobbering and verify the published marker.
    Returns: None on verified publication. Conflicts and filesystem errors preserve the stage for inspection.
    """
    stage = directory.parent / (".leanstack-stage-" + token)
    stage.mkdir(mode=0o700, exist_ok=True)
    if not private_directory(stage):
        raise ValueError(f"Unverified ACME stage: {stage}")
    marker = acme_marker(stage, domain, user, token)
    if any(entry != marker for entry in stage.iterdir()):
        raise ValueError(f"Unexpected files in ACME stage: {stage}")
    if not os.path.lexists(marker):
        marker.touch(mode=0o600, exist_ok=False)
    if not owns_acme_state(marker):
        raise ValueError(f"Invalid ACME ownership marker in {stage}")
    subprocess.run(["mv", "-nT", "--", stage, directory], check=True, timeout=10)
    if os.path.lexists(stage) or not owns_acme_state(acme_marker(directory, domain, user, token)):
        raise ValueError(f"ACME client publication conflict: {directory}")


def acme_client_referenced(directory: Path) -> bool:
    """Inspect the effective configuration after the selected vhost has been withdrawn.
    Why: Another server block may still select this client or its files.
    Args: directory is the validated, canonical native ACME client directory.
    How: Stream validated configuration, checking client names and absolute path aliases. Oversized or ambiguous path lines retain the state.
    Returns: True on a reference. Native validation and timeout errors propagate before any key is removed.
    """
    needle = directory.name.encode("ascii").lower()
    found = False
    with subprocess.Popen(["timeout", "15", "angie", "-T"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as check:
        assert check.stdout is not None  # stdout is the pipe requested above.
        while line := check.stdout.readline(65537):
            if len(line) > 65536 or needle in line.lower():
                found = True
            if found or b"/" not in line:
                continue
            try:
                fields = shlex.split(os.fsdecode(line), comments=True)
            except ValueError:
                found = True
                continue
            for field in fields:
                path = Path(field.rstrip(";"))
                if path.is_absolute():
                    resolved = path.resolve()
                    if (resolved.is_relative_to(directory) or resolved == directory.parent
                            or ("$" in field and resolved.is_relative_to(directory.parent))):
                        found = True
                        break
        if check.wait() != 0:
            raise RuntimeError("Cannot verify remaining Angie references; ACME state retained")
    return found


def manage_acme_state(action: str, root: Path, domain: str, user: str, token: str) -> None:
    """Claim or retire native state for one registered ACME client under the caller's lease.
    Why: Domain-shaped paths and live certificate files alone do not establish exclusive ownership.
    Args: action is claim or retire, root is Angie's state root, domain and user select the site, and token binds its operation.
    How: Claim exclusively, then require matching proof, known files and no remaining config reference before retirement.
    Returns: None on success or reported preservation. Conflicting claims, inspection errors and failed removals propagate.
    """
    if (action not in {"claim", "retire"} or not root.is_absolute()
            or len(domain) > 253 or not all(re.fullmatch(r"[A-Za-z0-9-]{1,63}", label) for label in domain.split("."))
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", user)):
        raise ValueError("Invalid ACME site identity")
    if action == "claim" and (not re.fullmatch(r"[0-9a-f]{32}", token) or root.resolve() != root):
        raise ValueError("Invalid ACME creation token or aliased state root")
    if action == "retire" and not os.path.lexists(root):
        return
    parent = root.parent.stat()
    protected_parent = root.parent.resolve() == root.parent and parent.st_uid == os.geteuid() and not parent.st_mode & 0o022
    if action == "claim" and protected_parent and not os.path.lexists(root):
        root.mkdir(mode=0o700)
    if not protected_parent or not private_directory(root):
        if action == "claim":
            raise ValueError(f"Unsafe ACME state root: {root}")
        print(f"Preserved ACME storage at {root}: state root ownership is unverified.", file=sys.stderr)
        return
    client = "ls_" + user
    directory = root / client
    if action == "retire":
        for legacy in (root / domain, root / ("acme_" + re.sub("[^a-z0-9]", "_", domain.lower()))):
            if os.path.lexists(legacy):
                print(f"Preserved historical ACME state at {legacy}: exclusive ownership is unverified.", file=sys.stderr)
        if not os.path.lexists(directory):
            return
    elif not os.path.lexists(directory):
        publish_acme_directory(directory, domain, user, token)
        return
    marker = acme_marker(directory, domain, user, token) if token and private_directory(directory) else None
    if marker is None or not owns_acme_state(marker):
        if action == "claim":
            raise ValueError(f"ACME client already exists without matching ownership: {directory}")
        print(f"Preserved ACME state at {directory}: ownership proof is missing or changed.", file=sys.stderr)
        return
    filenames = ("certificate.pem", "private.key", "account.key")
    for entry in directory.iterdir():
        info = entry.lstat()
        if (entry.name not in (*filenames, marker.name) or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or info.st_uid != os.geteuid()):
            if action == "claim":
                raise ValueError(f"Unexpected directory entry in ACME client {directory}")
            print(f"Preserved ACME state at {directory}: unexpected directory entry.", file=sys.stderr)
            return
    if action == "claim":
        return
    if acme_client_referenced(directory):
        print(f"Preserved ACME state at {directory}: another configuration still references the client.", file=sys.stderr)
        return
    for name in filenames:
        (directory / name).unlink(missing_ok=True)
    marker.unlink()
    directory.rmdir()


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "status":
            print(json.dumps(origin_certificate(sys.argv[2])))
        elif len(sys.argv) == 6:
            manage_acme_state(sys.argv[1], Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5])
        elif len(sys.argv) == 2:
            root = Path(sys.argv[1])
            if root == Path("/etc/angie"):
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                from maintenance import MaintenanceLock
                with MaintenanceLock() as lease:
                    publish_fallback(Path("/"), worker_uid(root), lease)
            else:
                prepare_fallback(root, worker_uid(root))
        else:
            raise ValueError("Expected the fallback directory or a site ACME operation")
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Angie TLS operation failed: {error}")
