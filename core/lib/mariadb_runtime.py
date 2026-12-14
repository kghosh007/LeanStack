"""MariaDB package and server identity checks for installation and patch upgrades."""
import re

DATABASES = ("mariadb:10.6", "mariadb:10.11")
PACKAGES = ("mariadb-server", "mariadb-client")


def server_version(output: str) -> str:
    """Identify a running MariaDB server from a single SQL VERSION() result.
    Why: A mysql-compatible client can connect to an incompatible engine.
    Args: output is the unadorned result from a local administrative session.
    How: Match a MariaDB release prefix and reject unknown series and extra rows.
    Returns: The patch version. Invalid server output raises ValueError.
    """
    match = re.fullmatch(r"((\d+\.\d+)\.\d+)-MariaDB(?:[-+~.][^\r\n]*)?", output.strip())
    if not match or "mariadb:" + match[2] not in DATABASES:
        raise ValueError("Unsupported database engine or series")
    return match[1]


def package_candidate(output: str, database: str) -> str:
    """Bind a package to the selected server series before passing it to APT.
    Why: A newer configured repository must not silently trigger a major upgrade.
    Args: output is C-locale apt-cache policy for one package and database is mariadb:major.minor.
    How: Match a unique candidate with an optional epoch and compare both series components.
    Returns: The exact Debian version including its epoch. A mismatch raises ValueError.
    """
    candidates: list[tuple[str, str]] = re.findall(r"^[ \t]*Candidate: ((?:\d+:)?(\d+\.\d+)\.\d+[\w.+~-]*)[ \t]*$", output, re.M)
    if len(candidates) != 1 or database not in DATABASES or "mariadb:" + candidates[0][1] != database:
        raise ValueError(f"APT cannot provide {database}")
    return candidates[0][0]
