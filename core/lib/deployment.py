"""Checked local payload deployment shared by installation and upgrade."""
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile


HELPERS = ("db.py", "profiles.py", "maintenance.py", "maintenance.sh", "deployment.py", "backup.py", "recovery.py", "valkey.py")
COMMANDS = ("lsctl", "ls-upgrade", "ls-gatekeeper", "ls-nginx-linter", "ls-cron-queue",
            "ls-cf-sync", "ls-watcher", "ls-autoupdate", "ls-db-tune", "ls-valkey-sockets")
BACKGROUND_UNITS = ("cp-cron.timer", "cp-cf-sync.timer", "ls-gatekeeper.service",
                    "ls-watcher.timer", "ls-autoupdate.timer")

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


def install_units(source, destination, run):
    source, destination = Path(source), Path(destination)
    required = (*BACKGROUND_UNITS, "cp-cron.service", "cp-cf-sync.service",
                "ls-watcher.service", "ls-autoupdate.service")
    for name in required:
        if not stat.S_ISREG((source / name).lstat().st_mode):
            raise ValueError(f"Required unit is not a regular file: {name}")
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
    aliases = {"cp-gatekeeper.service": "ls-gatekeeper.service",
               "ls-cron.service": "cp-cron.service", "ls-cron.timer": "cp-cron.timer"}
    for entry in source.iterdir():
        if entry.name not in aliases and entry.suffix in (".service", ".timer") and entry.is_file() and not entry.is_symlink():
            install_file(entry, destination / entry.name)
    for name, target in aliases.items():
        path = destination / name
        if os.path.lexists(path):
            path.unlink()
        path.symlink_to(target)
    overrides = source / "overrides"
    if overrides.is_dir() and not overrides.is_symlink():
        for dropin in overrides.iterdir():
            if dropin.is_dir() and not dropin.is_symlink() and dropin.name.endswith(".service.d"):
                for entry in dropin.iterdir():
                    if entry.suffix == ".conf" and entry.is_file() and not entry.is_symlink():
                        install_file(entry, destination / dropin.name / entry.name)


def activate_units(run):
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--force", "--now", *BACKGROUND_UNITS])
    run(["systemctl", "restart", "ls-gatekeeper.service"])
