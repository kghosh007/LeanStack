"""Read PHP extension state without changing Debian's module enablement records."""

import shutil
import subprocess
import sys


PHP_SERIES = ("8.5", "8.4", "8.3", "8.2", "8.1")
PHP_MODULES = ("mysql", "curl", "mbstring", "xml", "zip", "redis", "igbinary", "apcu",
               "imagick", "gd", "intl", "bcmath", "soap")
REQUIRED_EXTENSIONS = ("igbinary", "redis", "apcu")


class ExtensionUnavailable(RuntimeError):
    """A PHP prerequisite failure safe to display during install or upgrade."""


def php_packages(version: str, *, modules: bool = True) -> list[str]:
    """Resolve one supported PHP series to its Ubuntu package names.
    Why: Provisioning and extension repair need identical packages while patching targets the base runtime.
    Args: version is a major.minor series and modules selects the additional WordPress packages.
    How: Require a known series before expanding the ordered package suffixes.
    Returns: Exact versioned package names. Unsupported releases raise ValueError.
    """
    if version not in PHP_SERIES:
        raise ValueError("Unsupported PHP version")
    suffixes = ("fpm", "cli", "common") + (PHP_MODULES if modules else ())
    return [f"php{version}-{name}" for name in suffixes]


def missing_extensions(version: str) -> list[str]:
    """Inspect the PHP modules required by WordPress and the host CLI.
    Why: An installer or upgrade must preserve administrative disables and detect a module that fails to load.
    Args: version is the numeric major.minor release of an installed PHP runtime.
    How: Query each SAPI's package state, then check the loaded module list from each configured binary.
    Returns: Missing SAPI/module names. A disabled or modified module or a failed probe raises before activation.
    """
    if version not in PHP_SERIES:
        raise ValueError("Invalid PHP version")
    missing = []
    for sapi, binary in (("cli", f"php{version}"), ("fpm", f"php-fpm{version}")):
        configured = []
        for module in REQUIRED_EXTENSIONS:
            label = f"{sapi}/{module}"
            state = subprocess.run(["phpquery", "-q", "-v", version, "-s", sapi, "-m", module],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=10).returncode
            if state == 0:
                configured.append(module)
            elif state == 1:
                missing.append(label)
            else:
                reason = {32: "disabled by administrator", 33: "disabled by maintainer",
                          34: "modified configuration link"}.get(state, f"phpquery exited {state}")
                raise ExtensionUnavailable(f"PHP {version} requires {label}: {reason}")
        if configured and shutil.which(binary) is None:
            missing.extend(f"{sapi}/{module}" for module in configured)
        elif configured:
            result = subprocess.run([binary, "-m"], stdin=subprocess.DEVNULL, capture_output=True,
                                    text=True, timeout=15)
            if result.returncode:
                raise ExtensionUnavailable(f"PHP {version} {sapi} module discovery failed (exit {result.returncode})")
            loaded = set(result.stdout.lower().splitlines())
            missing.extend(f"{sapi}/{module}" for module in configured if module not in loaded)
    return missing


def require_extensions(version: str) -> None:
    """Require all managed PHP extensions before publishing site or host configuration.
    Why: Package installation alone cannot prove that FPM and CLI load the site's prerequisites.
    Args: version selects the target PHP major.minor release.
    How: Run the read-only module checks and report any missing SAPI/module pairs.
    Returns: None on success. Raise ExtensionUnavailable for missing or disabled modules.
    """
    missing = missing_extensions(version)
    if missing:
        raise ExtensionUnavailable(f"PHP {version} missing prerequisite: {', '.join(missing)}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: php_extensions.py MAJOR.MINOR")
    try:
        require_extensions(sys.argv[1])
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        sys.exit(f"ERROR: {error}")
