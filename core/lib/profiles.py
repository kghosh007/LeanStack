#!/usr/bin/env python3
"""
LeanStack Profiles Helper (core/lib/profiles.py)
Unified YAML profiles loader, validator, and formatter (LS-20).
Eliminates duplicated hand-rolled YAML parsers across the codebase.
Provides interactive TUI profile creation and deletion.
"""

from __future__ import annotations
import sys
import os
import re
import json
import hashlib
from urllib.request import urlopen
from collections.abc import Callable
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
import stat
import tempfile
from types import ModuleType
from typing import NoReturn, TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from capacity import parse_memory_limit

Profiles = dict[str, dict[str, object]]
ProfileScalar = str | int | float | bool | None
yaml: ModuleType | None
try:
    yaml = import_module("yaml")
except ModuleNotFoundError as error:
    if error.name != "yaml":
        raise
    yaml = None


def profile_string(value: str) -> str:
    """Decode a scalar in the dependency-free profile format.
    Why: The minimal host must retain literal quotes, escapes and empty profile strings.
    Args: value is a quoted string or a plain scalar in the supported flat format.
    How: Decode JSON strings and YAML single quotes, and reject unsupported plain syntax.
    Returns: The decoded text, or ValueError on unsupported input.
    """
    if value.startswith('"'):
        parsed = json.loads(value)
        if not isinstance(parsed, str):
            raise ValueError("Expected a quoted profile string")
        return parsed
    if value.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')*'", value):
            raise ValueError("Invalid single-quoted profile string")
        return value[1:-1].replace("''", "'")
    # Flow collections, tags and mapping separators need the full YAML parser.
    if (not re.fullmatch(r"(?:[A-Za-z_/][\w./@+,!()'?: -]*|[0-9]+[KMGkmg])", value)
            or ": " in value or value.endswith(":")):
        raise ValueError("Complex YAML scalars require PyYAML")
    return value


def profile_scalar(value: str) -> ProfileScalar:
    """Decode common plain YAML scalar types on a minimal host.
    Why: Rewriting an unquoted number, boolean or null as text changes operator settings.
    Args: value is one trimmed scalar from a setting or a list item.
    How: Recognize YAML boolean and null spellings and ordinary decimal numbers, then delegate strings.
    Returns: The decoded value. Unsupported YAML syntax raises ValueError.
    """
    if value in ("true", "True", "TRUE", "yes", "Yes", "YES", "on", "On", "ON"):
        return True
    if value in ("false", "False", "FALSE", "no", "No", "NO", "off", "Off", "OFF"):
        return False
    if value in ("null", "Null", "NULL", "~"):
        return None
    if re.fullmatch(r"[-+]?(?:0|[1-9][0-9]*)", value):
        return int(value)
    if re.fullmatch(r"[-+]?[0-9]+\.[0-9]*(?:[eE][-+][0-9]+)?", value):
        return float(value)
    return profile_string(value)


def _profile_mapping(value: object) -> TypeGuard[Profiles]:
    """Check the structure of a loaded profile document.
    Why: Custom settings belong to the operator, while profile and field names belong to the CLI.
    Args: value is the object returned by the optional YAML parser.
    How: Check both mapping levels and their keys without copying or coercing field values.
    Returns: True when the document contains named profiles with named fields.
    """
    return isinstance(value, dict) and all(
        isinstance(name, str) and isinstance(fields, dict)
        and all(isinstance(key, str) for key in fields)
        for name, fields in value.items()
    )


def load_yaml(text: str) -> Profiles:
    """Read a profile document for the CLI.
    Why: Both minimal hosts and hosts with PyYAML must be able to use stock profiles.
    Args: text is the complete YAML document from the selected profile file.
    How: Use the installed safe loader or read the supported flat scalar and list format.
    Returns: The named profiles, or ValueError for an unsupported document.
    """
    if yaml is not None:
        try:
            document: object = yaml.safe_load(text)
        except yaml.YAMLError as error:
            raise ValueError("Invalid profile YAML") from error
        if document is None and all(not line.split("#", 1)[0].strip() for line in text.splitlines()):
            return {}
        if not _profile_mapping(document):
            raise ValueError("Expected named profiles with named settings")
        return document

    return flat_profiles(text)


def flat_profiles(text: str) -> Profiles:
    """Read named profiles in LeanStack's portable YAML subset.
    Why: Agency configuration must have identical meaning with and without PyYAML.
    Args: text is a UTF-8 document of named flat mappings, scalar fields and scalar lists.
    How: Parse indentation and typed scalars and reject duplicate profiles or fields.
    Returns: Named mappings, or ValueError for ambiguous or unsupported syntax.
    """
    profiles: Profiles = {}
    current: dict[str, object] | None = None
    list_key: str | None = None
    items: list[ProfileScalar] | None = None
    list_indent = 0
    for number, line in enumerate(text.splitlines(), 1):
        line = line.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        entry = line.lstrip(" ")
        indent = len(line) - len(entry)
        key, separator, raw = entry.partition(":")
        if entry.startswith("- ") and indent in (2, 4) and current is not None and list_key is not None:
            if items is None:
                items = []
                current[list_key] = items
                list_indent = indent
            elif indent != list_indent:
                raise ValueError(f"Inconsistent list indentation at line {number}")
            items.append(profile_scalar(entry[2:].strip()))
            continue
        list_key = None
        items = None
        if not separator or (raw and not raw.startswith(" ")) or not re.fullmatch(r"[\w.-]+", key):
            raise ValueError(f"Unsupported profile YAML at line {number}")
        raw = raw.strip()
        if indent == 0 and not raw and key not in profiles:
            current = {}
            profiles[key] = current
        elif indent == 2 and current is not None and key not in current:
            if not raw:
                list_key = key
                current[key] = None
            elif raw == "[]":
                current[key] = []
            else:
                current[key] = profile_scalar(raw)
        else:
            raise ValueError(f"Unsupported profile YAML at line {number}")
    return profiles


def dump_yaml(profiles: Profiles) -> str:
    """Render the complete profile document.
    Why: A failed serialization must leave the original settings available.
    Args: profiles contains the current named settings, including custom fields.
    How: Use the safe YAML writer when available, otherwise check the flat representation by reading it back.
    Returns: YAML text, or an exception when the available writer cannot preserve the data.
    """
    if yaml is not None:
        rendered: object = yaml.safe_dump(profiles, default_flow_style=False, sort_keys=False)
        if not isinstance(rendered, str):
            raise ValueError("Expected serialized YAML text")
        return rendered

    lines = [
        "# ==============================================================================",
        "# LeanStack Agency WordPress Profiles",
        "# Selectable during provisioning via --profile=<name>",
        "# Manage via: lsctl profile:list, lsctl profile:show, lsctl profile:create",
        "# ==============================================================================",
        ""
    ]
    for name, p in profiles.items():
        lines.append(f"{name}:")
        for k, v in p.items():
            if isinstance(v, list):
                lines.append(f"  {k}:" if v else f"  {k}: []")
                lines.extend(f'    - {json.dumps(item, ensure_ascii=False, allow_nan=False)}' for item in v)
            else:
                lines.append(f'  {k}: {json.dumps(v, ensure_ascii=False, allow_nan=False)}')
        lines.append("")
    rendered = "\n".join(lines)
    if load_yaml(rendered) != profiles:
        raise ValueError("These custom profile settings require PyYAML")
    return rendered


def load_profiles(profiles_path: str) -> Profiles:
    """Read the selected profile file.
    Why: The CLI uses the same loader for provisioning, display and editing.
    Args: profiles_path is the path selected by the caller.
    How: Open the UTF-8 document and parse its profile mapping.
    Returns: The parsed profiles. Missing files, I/O and parsing errors propagate.
    """
    if not os.path.exists(profiles_path):
        raise FileNotFoundError(f"Profiles configuration file '{profiles_path}' not found.")
    with open(profiles_path, "r", encoding="utf-8") as f:
        return load_yaml(f.read())


def private_profiles(path: Path) -> Profiles:
    """Read an operator-owned versioned agency file from protected directories.
    Why: Site configuration controls privileged provisioning and must resist path substitution.
    Args: path identifies a private regular file, limited to 64 KiB.
    How: Pin each directory, refuse links and unsafe ownership, then bound the read on the checked descriptor.
    Returns: Portable YAML mappings. Unsafe files and invalid documents raise ValueError or OSError.
    """
    from recovery import read_private_file
    text = read_private_file(path, 65536).decode("utf-8")
    portable = flat_profiles(text)
    for name in portable:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}", name) or not isinstance(profile_scalar(name), str):
            raise ValueError("Invalid or ambiguous agency profile name")
    if yaml is not None and load_yaml(text) != portable:
        raise ValueError("Ambiguous agency YAML")
    return portable


RELEASE = re.compile(r"[1-9][0-9]?\.[0-9]{1,2}(?:\.[0-9]{1,3})?")


def wordpress_metadata(endpoint: str) -> dict[str, object]:
    """Read a bounded WordPress.org release document.
    Why: A version declaration in a local copy cannot establish file integrity.
    Args: endpoint is a fixed API path with an optional validated release number.
    How: Require HTTPS and bound the response to 2 MiB with a 15 second socket timeout.
    Returns: The decoded mapping. Network errors and unexpected responses abort provisioning.
    """
    with urlopen("https://api.wordpress.org/core/" + endpoint, timeout=15) as response:
        data = response.read(2**21 + 1)
        if not response.url.startswith("https://api.wordpress.org/") or len(data) > 2**21:
            raise ValueError("Invalid WordPress release response")
    document = json.loads(data)
    if not isinstance(document, dict):
        raise ValueError("Missing WordPress release metadata")
    return document


def verify_core(root: Path, checksums: object) -> None:
    """Verify a private staged WordPress release before the tenant can write it.
    Why: Both the local master and WP-CLI cache can contain stale or additional files.
    Args: root is the witnessed staging directory and checksums is the official en_US file map.
    How: Match every regular file except the staging witness using the upstream MD5 format.
    Returns: None on an exact match. Missing, extra, linked or modified files stop publication.
    """
    if not isinstance(checksums, dict) or not checksums:
        raise ValueError("WordPress release checksums unavailable")
    remaining = dict(checksums)
    directories = [root]
    while directories:
        for path in directories.pop().iterdir():
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                directories.append(path)
                continue
            relative = str(path.relative_to(root))
            if relative == ".leanstack-create":
                continue
            if not stat.S_ISREG(mode) or relative not in remaining:
                raise ValueError("Unexpected WordPress file")
            with path.open("rb") as stream:
                digest = hashlib.md5(usedforsecurity=False)
                while chunk := stream.read(65536):
                    digest.update(chunk)
                if digest.hexdigest() != remaining.pop(relative):
                    raise ValueError("WordPress core checksum mismatch")
    if remaining:
        raise ValueError("Incomplete WordPress release")


def wordpress_fields(profile: dict[str, object], php_limit: str) -> list[str]:
    """Resolve the portable WordPress settings before any site allocation.
    Why: The selected PHP ceiling bounds both WordPress memory settings, including on a CLI override.
    Args: profile is a versioned agency mapping and php_limit is the effective worker memory quantity.
    How: Check stable releases, ordered byte limits, private debug logging and the closed set of tenant actions.
    Returns: Six fields for the private creation pipe. Invalid or duplicate values raise ValueError.
    """
    version = profile.get("wp_version", "latest")
    if not isinstance(version, str) or (version != "latest" and not RELEASE.fullmatch(version)):
        raise ValueError("Expected a stable WordPress version or latest")
    ceiling = parse_memory_limit(php_limit, "PHP memory_limit")
    maximum = profile.get("wp_max_memory_limit", php_limit)
    if not isinstance(maximum, str):
        raise ValueError("Expected a WordPress maximum memory string")
    high = parse_memory_limit(maximum, "wp_max_memory_limit")
    memory = profile.get("wp_memory_limit", "40M" if high >= 40 * 1024**2 else maximum)
    if not isinstance(memory, str) or not parse_memory_limit(memory, "wp_memory_limit") <= high <= ceiling:
        raise ValueError("Require wp_memory_limit <= wp_max_memory_limit <= memory_limit")
    debug = profile.get("wp_debug", False)
    log = profile.get("wp_debug_log", debug)
    if not isinstance(debug, bool) or not isinstance(log, bool) or (debug and not log):
        raise ValueError("WordPress debug requires boolean settings and a private log")
    actions = profile.get("post_install", [])
    if (not isinstance(actions, list) or len(actions) > 3
            or any(item not in ("discourage_search", "close_comments", "create_welcome_draft") for item in actions)
            or "create_welcome_draft" in actions[:-1]
            or len(set(actions)) != len(actions)):
        raise ValueError("Invalid agency post-install action list. Put create_welcome_draft last.")
    return [version, memory, maximum, str(int(debug)), str(int(log)), "\n".join(actions)]


def creation_fields(profile: dict[str, object], *, versioned: bool, php_limit: str = "") -> list[str]:
    """Resolve a selected agency profile into the fields consumed by site creation.
    Why: Both create aliases need the same component requirements and placement defaults.
    Args: profile contains one named mapping, versioned selects the private-file contract and php_limit optionally overrides the worker ceiling.
    How: Validate the schema and component slugs, then serialize settings in the create command's field order.
    Returns: NUL-free strings suitable for a private pipe. Invalid settings raise ValueError.
    """
    if versioned:
        allowed = {"schema_version", "description", "php", "pool_mode", "placement", "max_children", "memory_limit",
                   "admin_user", "admin_email", "timezone", "cache", "cf", "plugins", "required_plugins",
                   "theme", "require_theme", "wp_version", "wp_memory_limit", "wp_max_memory_limit",
                   "wp_debug", "wp_debug_log", "post_install", "page_cache", "object_cache"}
        if type(profile.get("schema_version")) is not int or profile["schema_version"] != 1:
            raise ValueError("Expected agency schema_version: 1")
        if profile.keys() - allowed:
            raise ValueError("Unrecognized agency profile field")
        for key in ("description", "php", "pool_mode", "placement", "admin_user", "admin_email", "timezone", "theme"):
            if key in profile and not isinstance(profile[key], str):
                raise ValueError(f"Agency field {key} requires a string")
        if not re.fullmatch(r"8\.[1-5]", str(profile.get("php", "8.5"))):
            raise ValueError("Unsupported agency PHP version")
        if profile.get("pool_mode", "ondemand") not in ("ondemand", "static", "dynamic"):
            raise ValueError("Unknown agency pool mode")
        if profile.get("placement", "shared") not in ("shared", "dedicated"):
            raise ValueError("Unknown agency placement")
        if "max_children" in profile:
            count = profile["max_children"]
            if type(count) is not int or not 1 <= count <= 999999999:
                raise ValueError("Agency max_children requires a positive integer of at most nine digits")
        if "memory_limit" in profile:
            if not isinstance(profile["memory_limit"], str):
                raise ValueError("Agency memory_limit requires a string")
            parse_memory_limit(profile["memory_limit"], "agency memory_limit")
        if not isinstance(profile.get("cf", False), bool) or profile.get("cache", "on") not in ("on", "off"):
            raise ValueError('Agency cf requires a boolean and cache requires "on" or "off"')
        user = profile.get("admin_user", "")
        if user and (str(user).lower() in {"admin", "administrator", "wordpress", "root"}
                     or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,60}", str(user))):
            raise ValueError("Invalid or reserved agency administrator name")
        email = profile.get("admin_email", "")
        if email and not re.fullmatch(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", str(email)):
            raise ValueError("Invalid agency administrator email")
        try:
            ZoneInfo(str(profile.get("timezone", "UTC")))
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Unknown agency timezone") from error
    plugins = profile.get("plugins", [])
    required = profile.get("required_plugins", [])
    theme = profile.get("theme", "")
    require_theme = profile.get("require_theme", False)
    slug = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")
    if not versioned:
        plugins = plugins or []
        theme = theme or ""
    if not isinstance(plugins, list) or not isinstance(required, list) or any(
            not isinstance(item, str) or not slug.fullmatch(item) for item in [*plugins, *required]):
        raise ValueError("Profile plugins and required_plugins must be lists of WordPress slugs")
    if not set(required) <= set(plugins):
        raise ValueError("Every required plugin must also appear in plugins")
    if not isinstance(require_theme, bool) or not isinstance(theme, str) or (
            (theme or require_theme) and not slug.fullmatch(theme)):
        raise ValueError("Expected a theme slug and a boolean require_theme")
    page_cache = profile.get("page_cache", profile.get("cache", "on")) if versioned else "on"
    object_cache = profile.get("object_cache", "auto") if versioned else "auto"
    if page_cache not in ("on", "off") or object_cache not in ("on", "off", "auto"):
        raise ValueError("Expected page_cache on or off and object_cache on, off or auto")
    if object_cache == "on":
        if "redis-cache" not in plugins:
            raise ValueError("Object caching requires the redis-cache plugin")
        required = [*required, "redis-cache"]
    components = [f"plugin\t{item}\t{int(item in required)}" for item in dict.fromkeys(plugins)]
    if theme:
        components.append(f"theme\t{theme}\t{int(require_theme)}")
    fields = [str(profile.get(key, default)) for key, default in (
        ("admin_user", ""), ("admin_email", ""), ("admin_pass", ""), ("php", "8.5"),
        ("pool_mode", "ondemand"), ("memory_limit", "256M"), ("timezone", "UTC"), ("cache", "on"))]
    fields.extend([str(int(bool(profile.get("cf", False)))), "\n".join(components),
                   str(profile.get("placement", "shared")) if versioned else "shared",
                   str(profile.get("max_children", "")) if versioned else ""])
    if versioned:
        fields.extend(wordpress_fields(profile, php_limit or fields[5]))
    else:
        fields.extend(["latest", "", "", "0", "1", ""])
    fields.extend([str(page_cache), str(object_cache)])
    if any("\0" in field for field in fields):
        raise ValueError("NUL in site profile settings")
    return fields


def save_profiles(profiles_path: str, profiles: Profiles) -> None:
    """Publish a profile document under the caller's maintenance lease.
    Why: Readers need a complete document across writer failures and compatible alias paths.
    Args: profiles_path selects the file and profiles contains the updated settings.
    How: Stage UTF-8 bytes beside the resolved target, retain existing access metadata, sync and rename.
    Returns: None on durable publication. I/O errors propagate, including a directory sync failure after rename.
    """
    content = dump_yaml(profiles)
    # Installed compatibility aliases may point at the active profile file.
    target = Path(profiles_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = target.stat()
    except FileNotFoundError:
        previous = None
    if previous is not None and (not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1):
        raise ValueError("Cannot replace a nonregular or multiply linked profile file")
    fd, pending = tempfile.mkstemp(prefix=".profiles-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            if previous is not None:
                staged = os.fstat(fd)
                if (staged.st_uid, staged.st_gid) != (previous.st_uid, previous.st_gid):
                    os.fchown(fd, previous.st_uid, previous.st_gid)
                os.fchmod(fd, stat.S_IMODE(previous.st_mode))
                names = set(os.listxattr(target))
                staged_names = set(os.listxattr(fd))
                for name in staged_names - names:
                    os.removexattr(fd, name)
                for name in names:
                    value = os.getxattr(target, name)
                    if name not in staged_names or os.getxattr(fd, name) != value:
                        os.setxattr(fd, name, value)
            os.fsync(fd)
        os.replace(pending, target)
        directory = os.open(target.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(pending).unlink(missing_ok=True)


def public_profile(profile: dict[str, object]) -> dict[str, object]:
    """Prepare a profile for operator display.
    Why: Historical profiles can contain an inline WordPress password.
    Args: profile contains the stored fields for one agency profile.
    How: Replace the credential with the registry's redaction marker and retain other fields.
    Returns: A display mapping with the original field names. The stored values remain available to provisioning.
    """
    return {key: "[REDACTED]" if key == "admin_pass" else value for key, value in profile.items()}


def list_profiles(profiles_path: str, json_mode: bool = False) -> int:
    """List the configured operational profiles.
    Why: Operators and automation need a view of the same profile data.
    Args: profiles_path selects the document and json_mode chooses structured output.
    How: Load once and print either the redacted profile mappings or the summary table.
    Returns: Exit status 0 on success or 1 on a read failure.
    """
    try:
        profiles = load_profiles(profiles_path)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if json_mode:
        print(json.dumps({name: public_profile(profile) for name, profile in profiles.items()}, indent=2))
    else:
        print("==========================================================================================")
        print("LEANSTACK OPERATIONAL WORDPRESS PROFILES")
        print("==========================================================================================")
        print(f"{'PROFILE':<22} {'PHP':<6} {'MEM':<7} {'POOL':<9} {'CF':<6} {'THEME':<16} {'DESCRIPTION'}")
        print("-" * 95)
        for name, p in profiles.items():
            desc = p.get("description", "")
            php = p.get("php", "8.5")
            mem = p.get("memory_limit", "256M")
            pool = p.get("pool_mode", "ondemand")
            cf = "yes" if p.get("cf", False) else "no"
            theme = p.get("theme", "none") or "none"
            print(f"{name:<22} {php:<6} {mem:<7} {pool:<9} {cf:<6} {str(theme)[:15]:<16} {desc}")
        print("==========================================================================================")
    return 0


def show_profile(profiles_path: str, name: str, json_mode: bool = False) -> int:
    """Show one operational profile and its component requirements.
    Why: Operators need to see which settings and WordPress components provisioning will use.
    Args: profiles_path selects the document, name selects the profile and json_mode requests JSON.
    How: Look up the profile and print its redacted mapping or its human-readable fields.
    Returns: Exit status 0 on success or 1 on a read, lookup or display validation failure.
    """
    try:
        profiles = load_profiles(profiles_path)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if name not in profiles:
        print(f"ERROR: Profile '{name}' does not exist.", file=sys.stderr)
        return 1

    p = profiles[name]
    if json_mode:
        print(json.dumps(public_profile(p), indent=2))
    else:
        admin_u = p.get("admin_user") or "Dynamic (autogenerated admin_<6chars> per site)"
        admin_e = p.get("admin_email") or "Dynamic (prompted during site creation)"
        print("==========================================================")
        print(f"Profile Name:    {name}")
        print(f"Description:     {p.get('description', '')}")
        print(f"PHP Version:     {p.get('php', '8.5')}")
        print(f"Pool Mode:       {p.get('pool_mode', 'ondemand')}")
        print(f"Memory Limit:    {p.get('memory_limit', '256M')}")
        print(f"Admin User:      {admin_u}")
        print(f"Admin Email:     {admin_e}")
        print(f"Cache Enabled:   {p.get('cache', 'on')}")
        print(f"Cloudflare:      {'Enabled' if p.get('cf', False) else 'Disabled'}")
        print(f"Timezone:        {p.get('timezone', 'UTC')}")
        print(f"Theme:           {p.get('theme', 'none') or 'none'}")
        for key, label in (("plugins", "Plugins:         "), ("required_plugins", "Required plugins: ")):
            plugins = p.get(key, [])
            if not isinstance(plugins, list) or any(not isinstance(item, str) for item in plugins):
                print(f"ERROR: {key} must contain a list of plugin slugs.", file=sys.stderr)
                return 1
            if plugins or key == "plugins":
                print(label + (", ".join(plugins) or "none"))
        if p.get("require_theme"):
            print(f"Required theme: {p.get('theme', '')}")
        print("==========================================================")
    return 0


def get_profile(profiles_path: str, name: str, key: str | None = None, default: str | None = None) -> int:
    """Read one profile or setting for the provisioning CLI.
    Why: Shell callers need to distinguish an absent profile from an optional setting.
    Args: profiles_path selects the document, name selects the profile, key selects a field and default supplies its fallback.
    How: Print a full mapping or structured field as JSON, and scalar fields as text.
    Returns: Exit status 0 on success, 1 on a read failure or 2 for a missing profile.
    """
    try:
        profiles = load_profiles(profiles_path)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if name not in profiles:
        print(f"ERROR: Profile '{name}' not found in {profiles_path}", file=sys.stderr)
        return 2

    prof = profiles[name]
    if key:
        val = prof.get(key, default)
        if val is None:
            if default is not None:
                print(default)
            return 0
        if isinstance(val, (dict, list)):
            print(json.dumps(val))
        else:
            print(str(val))
    else:
        print(json.dumps(prof))
    return 0


# ==============================================================================
# Interactive TUI Wizard & Menu Selectors
# ==============================================================================

def _get_key_raw() -> str:
    """Read one terminal navigation key.
    Why: Interactive profile creation uses arrow keys without waiting for a line.
    Args: None.
    How: Enter raw mode, decode supported key sequences and restore the terminal settings in a finally block.
    Returns: The key token or ordinary character. Terminal errors propagate to the menu fallback.
    """
    import termios
    import tty
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == '\x1b':
            ch2 = sys.stdin.read(1)
            if ch2 == '[':
                ch3 = sys.stdin.read(1)
                if ch3 == 'A':
                    return 'UP'
                elif ch3 == 'B':
                    return 'DOWN'
            return 'ESC'
        elif ch in ('\r', '\n'):
            return 'ENTER'
        elif ch == '\x03':
            return 'CTRL_C'
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def interactive_select(title: str, options: list[tuple[str, str, str]], default_idx: int = 0) -> str:
    """Select an operational setting from a menu.
    Why: Interactive and batch callers share the same predefined setting values.
    Args: title labels the menu, options supplies nonempty value, label and description triples, and default_idx selects a valid initial index.
    How: Return the batch default or prompt with terminal navigation and a numbered fallback.
    Returns: The selected value. Aborted input exits with status 1.
    """
    if not sys.stdin.isatty():
        return options[default_idx][0]

    # Try raw mode navigation
    if find_spec("termios") is not None:
        try:
            selected = default_idx
            sys.stdout.write("\033[?25l")  # Hide cursor
            while True:
                out_lines = [
                    f"\033[1;36m? {title}:\033[0m \033[2m(Use ↑/↓ arrow keys, Enter to confirm)\033[0m"
                ]
                for idx, (_, label, desc) in enumerate(options):
                    if idx == selected:
                        pointer = "\033[1;32m❯\033[0m"
                        item = f"\033[1;32m{label:<20}\033[0m"
                        d = f"\033[1;37m{desc}\033[0m"
                    else:
                        pointer = " "
                        item = f"\033[2m{label:<20}\033[0m"
                        d = f"\033[2m{desc}\033[0m"
                    out_lines.append(f"  {pointer} {item} {d}")

                sys.stdout.write("\n".join(out_lines) + "\n")
                sys.stdout.flush()

                key = _get_key_raw()
                if key == 'UP':
                    selected = (selected - 1) % len(options)
                elif key == 'DOWN':
                    selected = (selected + 1) % len(options)
                elif key == 'ENTER':
                    # Clear menu lines and show selection
                    sys.stdout.write(f"\033[{len(options) + 1}A\033[J")
                    sys.stdout.write(f"\033[1;32m✔ {title}:\033[0m \033[1m{options[selected][1]}\033[0m\n")
                    sys.stdout.flush()
                    return options[selected][0]
                elif key == 'CTRL_C':
                    sys.stdout.write("\033[?25h\nAborted.\n")
                    sys.exit(1)

                sys.stdout.write(f"\033[{len(options) + 1}A")
                sys.stdout.flush()
        except Exception:
            pass
        finally:
            sys.stdout.write("\033[?25h")  # Show cursor
            sys.stdout.flush()

    # Numbered fallback prompt
    print(f"\n? {title}:")
    for idx, (_, label, desc) in enumerate(options, 1):
        def_tag = " [Default]" if (idx - 1) == default_idx else ""
        print(f"  [{idx}] {label:<16} - {desc}{def_tag}")
    while True:
        try:
            choice = input(f"Enter choice [1-{len(options)}] (default: {default_idx + 1}): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            sys.exit(1)
        if not choice:
            return options[default_idx][0]
        if choice.isdigit() and 1 <= int(choice) <= len(options):
            return options[int(choice) - 1][0]
        print(f"Invalid option. Please enter a number between 1 and {len(options)}.")


def interactive_text(prompt: str, default: str = "", validator: Callable[[str], bool] | None = None, err_msg: str = "") -> str:
    """Read and validate one text setting.
    Why: Profile creation supports defaults on both interactive and unattended terminals.
    Args: prompt labels the setting, default supplies the empty-input value, validator optionally checks it and err_msg explains rejection.
    How: Return the batch default or repeat the prompt until a value passes validation.
    Returns: The selected text. Aborted input exits with status 1.
    """
    if not sys.stdin.isatty():
        return default

    def_hint = f" [{default}]" if default else ""
    while True:
        try:
            val = input(f"\033[1;33m? {prompt}{def_hint}:\033[0m ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            sys.exit(1)
        if not val:
            val = default
        if validator and not validator(val):
            print(f"\033[31m  ✖ {err_msg or 'Invalid input. Please try again.'}\033[0m")
            continue
        return val


def _valid_memory_limit(value: str) -> bool:
    """Check a memory limit entered during profile creation.
    Why: The interactive editor must apply the same limits as capacity admission.
    Args: value is the entered memory setting, including any unit suffix.
    How: Call the shared parser and translate its validation error into a prompt result.
    Returns: True if the value is an accepted positive memory limit.
    """
    try:
        parse_memory_limit(value, "profile memory_limit")
    except ValueError:
        return False
    return True


def create_profile(profiles_path: str, args: list[str]) -> int:
    """Create one operational profile from flags and optional prompts.
    Why: Operators configure reusable site defaults and explicit plugin or theme requirements.
    Args: profiles_path selects the document and args contains the CLI operands and flags.
    How: Parse all arguments, load the profiles, validate the settings and publish the new entry.
    Returns: Exit status 0 on creation or 1 on invalid input, duplicate name or persistence failure.
    """
    p_name = ""
    desc = ""
    php = ""
    mem = ""
    pool = ""
    cf: bool | None = None
    cache = ""
    theme = ""
    admin_u = ""
    admin_e = ""
    non_interactive = False
    required_plugins: list[str] = []
    require_theme = False

    # Parse command line arguments
    for arg in args:
        if arg.startswith("--name="):
            name = arg.split("=", 1)[1]
            if p_name or not name:
                print("ERROR: Supply one nonempty profile name.", file=sys.stderr)
                return 1
            p_name = name
        elif arg.startswith("--description="):
            desc = arg.split("=", 1)[1]
        elif arg.startswith("--php="):
            php = arg.split("=", 1)[1]
        elif arg.startswith("--mem=") or arg.startswith("--memory-limit="):
            mem = arg.split("=", 1)[1]
            try:
                parse_memory_limit(mem, arg.split("=", 1)[0])
            except ValueError as error:
                print(f"ERROR: {error}", file=sys.stderr)
                return 1
        elif arg.startswith("--pool-mode="):
            pool = arg.split("=", 1)[1]
        elif arg == "--cf":
            cf = True
        elif arg.startswith("--cf="):
            cf = arg.split("=", 1)[1].lower() in ("true", "1", "yes", "on")
        elif arg.startswith("--cache="):
            cache = arg.split("=", 1)[1]
        elif arg.startswith("--require-plugin="):
            slug = arg.split("=", 1)[1]
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", slug):
                print("ERROR: --require-plugin needs a WordPress plugin slug.", file=sys.stderr)
                return 1
            if slug not in required_plugins:
                required_plugins.append(slug)
        elif arg == "--require-theme":
            require_theme = True
        elif arg.startswith("--theme="):
            theme = arg.split("=", 1)[1]
        elif arg.startswith("--admin-user="):
            admin_u = arg.split("=", 1)[1]
        elif arg.startswith("--admin-email="):
            admin_e = arg.split("=", 1)[1]
        elif arg in ("--non-interactive", "--batch"):
            non_interactive = True
        elif arg and not arg.startswith("-") and not p_name:
            p_name = arg
        else:
            print("ERROR: Unexpected argument for profile creation.", file=sys.stderr)
            return 1

    # Load existing profiles
    try:
        profiles = load_profiles(profiles_path)
    except FileNotFoundError:
        profiles = {}
    except Exception as e:
        print(f"ERROR loading {profiles_path}: {e}", file=sys.stderr)
        return 1

    is_interactive = sys.stdin.isatty() and not non_interactive

    if is_interactive:
        print("\n==============================================================================")
        print("          LEANSTACK INTERACTIVE OPERATIONAL PROFILE CREATOR                   ")
        print("==============================================================================")
        print("Configure high-density, hardware-isolated WordPress execution profiles.\n")

        # 1. Profile Name
        if not p_name:
            p_name = interactive_text(
                "Profile Name (slug)",
                validator=lambda s: bool(re.match(r"^[a-zA-Z0-9_-]+$", s)) and s not in profiles,
                err_msg="Name must be alphanumeric/underscores/hyphens and must not already exist."
            )
        elif p_name in profiles:
            print(f"ERROR: Profile '{p_name}' already exists in {profiles_path}.", file=sys.stderr)
            return 1

        # 2. Description
        if not desc:
            desc = interactive_text(
                "Profile Description",
                default=f"Custom agency operational profile for {p_name}"
            )

        # 3. PHP Runtime Version (Fixed Choices)
        if not php:
            php_choices = [
                ("8.5", "PHP 8.5 (Recommended)", "Latest high-performance runtime with JIT & micro-optimizations"),
                ("8.4", "PHP 8.4", "Modern PHP runtime supporting property hooks and asymmetric visibility"),
                ("8.3", "PHP 8.3", "Long-Term Stable enterprise runtime"),
                ("8.2", "PHP 8.2", "Standard production enterprise runtime"),
                ("8.1", "PHP 8.1", "Legacy compatibility runtime"),
            ]
            php = interactive_select("Primary PHP Runtime Version", php_choices, default_idx=0)

        # 4. PHP-FPM Pool Mode (Fixed Choices)
        if not pool:
            pool_choices = [
                ("ondemand", "ondemand (Recommended)", "Workers scale to 0 when idle; maximum multi-tenant density"),
                ("dynamic", "dynamic", "Pre-forked spare workers; optimal for predictable, steady traffic"),
                ("static", "static", "Fixed worker allocation; reserved for high-throughput dedicated nodes"),
            ]
            pool = interactive_select("PHP-FPM Process Management Mode", pool_choices, default_idx=0)

        # 5. Memory Limit (Fixed Choices)
        if not mem:
            mem_choices = [
                ("256M", "256M (Standard)", "Lightweight blogs, portfolios, and typical business sites"),
                ("384M", "384M (Medium)", "High-traffic content publishing and news portals"),
                ("512M", "512M (High-Performance)", "WooCommerce, LearnDash, and complex dynamic applications"),
                ("1024M", "1024M (Enterprise)", "Large-scale headless APIs and heavy imports"),
                ("custom", "Custom Memory Limit", "Specify custom limit (e.g. 768M)"),
            ]
            mem_sel = interactive_select("Per-Tenant PHP Memory Limit", mem_choices, default_idx=0)
            if mem_sel == "custom":
                mem = interactive_text(
                    "Enter custom memory limit (e.g. 768M)",
                    default="512M",
                    validator=_valid_memory_limit,
                    err_msg="Use positive bytes or K/M/G up to 1 TiB (e.g., 512M, 1g)."
                )
            else:
                mem = mem_sel

        # 6. Angie FastCGI & Valkey Cache (Fixed Choices)
        if not cache:
            cache_choices = [
                ("on", "Enabled (Recommended)", "Angie edge FastCGI microcaching + Valkey socket object cache"),
                ("off", "Disabled", "Direct PHP-FPM execution without edge microcaching"),
            ]
            cache = interactive_select("Edge & Object Cache", cache_choices, default_idx=0)

        # 7. Cloudflare Edge Integration (Fixed Choices)
        if cf is None:
            cf_choices = [
                ("false", "Disabled (Recommended)", "Direct Angie TLS termination with Let's Encrypt"),
                ("true", "Enabled", "Cloudflare APO proxy and enterprise edge zone integration"),
            ]
            cf_sel = interactive_select("Cloudflare Edge Integration", cf_choices, default_idx=0)
            cf = (cf_sel == "true")

        # 8. Default WordPress Theme (Fixed Choices)
        if not theme:
            theme_choices = [
                ("twentytwentyfour", "twentytwentyfour (Default)", "Clean, modern full-site editing block theme"),
                ("storefront", "storefront", "High-performance WooCommerce e-commerce theme"),
                ("astra", "astra", "Fast, lightweight multipurpose foundation theme"),
                ("generatepress", "generatepress", "Speed and accessibility optimized theme"),
                ("none", "none", "Do not auto-install an additional theme"),
                ("custom", "Custom Theme Slug", "Specify custom WordPress theme slug"),
            ]
            theme_sel = interactive_select("Default WordPress Theme", theme_choices, default_idx=0)
            if theme_sel == "custom":
                theme = interactive_text("Enter WordPress theme slug", default="twentytwentyfour")
            elif theme_sel == "none":
                theme = ""
            else:
                theme = theme_sel

        # 9. Admin Credentials Strategy (Fixed Choices)
        cred_strategy = interactive_select(
            "WordPress Admin Credentials Strategy",
            [
                ("dynamic", "Dynamic (Recommended)", "Leave blank in profile; autogenerate unique admin_<6chars> per site & prompt for email"),
                ("static", "Pre-configured Static Credentials", "Hardcode specific admin username and email for all sites created with this profile")
            ],
            default_idx=0
        )

        if cred_strategy == "static":
            admin_u = interactive_text(
                "Pre-configured Admin Username",
                default="agency_admin",
                validator=lambda s: bool(re.match(r"^[a-zA-Z0-9_.-]+$", s)),
                err_msg="Username can only contain alphanumeric characters, underscores, and hyphens."
            )
            admin_e = interactive_text(
                "Pre-configured Admin Email",
                default="admin@example.com",
                validator=lambda s: bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", s)),
                err_msg="Please enter a valid email address."
            )
        else:
            admin_u = ""
            admin_e = ""

    else:
        # Non-interactive / CLI mode
        if not p_name:
            print("ERROR: Profile name is required. Usage: lsctl profile:create <name> [options]", file=sys.stderr)
            return 1
        if p_name in profiles:
            print(f"ERROR: Profile '{p_name}' already exists in {profiles_path}.", file=sys.stderr)
            return 1

        if not desc:
            desc = f"Custom agency operational profile for {p_name}"
        if not php:
            php = "8.5"
        if not pool:
            pool = "ondemand"
        if not mem:
            mem = "256M"
        if not cache:
            cache = "on"
        if cf is None:
            cf = False
        if not theme:
            theme = "twentytwentyfour"

    if require_theme and (theme == "none" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", theme)):
        print("ERROR: --require-theme needs a selected theme slug.", file=sys.stderr)
        return 1

    # Assemble profile dictionary
    profiles[p_name] = {
        "description": desc,
        "admin_user": admin_u,
        "admin_email": admin_e,
        "php": php,
        "pool_mode": pool,
        "memory_limit": mem,
        "timezone": "UTC",
        "cache": cache,
        "cf": cf if isinstance(cf, bool) else (str(cf).lower() == "true"),
        "plugins": list(dict.fromkeys(["redis-cache", *required_plugins])),
        "theme": theme if theme != "none" else ""
    }

    if required_plugins:
        profiles[p_name]["required_plugins"] = required_plugins
    if require_theme:
        profiles[p_name]["require_theme"] = True
    try:
        save_profiles(profiles_path, profiles)
        print(f"\n✅ Created new operational profile: {p_name}")
        print(f"   PHP: {php} | Memory: {mem} | Pool: {pool} | Theme: {theme or 'none'} | Cloudflare: {'yes' if cf else 'no'}")
        if not admin_u:
            print("   Admin Credentials: Dynamic (unique admin_<6chars> autogenerated per site)")
        else:
            print(f"   Admin User: {admin_u} | Admin Email: {admin_e}")
        return 0
    except Exception as e:
        print(f"ERROR saving profile: {e}", file=sys.stderr)
        return 1


def delete_profile(profiles_path: str, name: str) -> int:
    """Delete a named custom profile.
    Why: Operators can retire unused profiles while retaining the core default.
    Args: profiles_path selects the document and name identifies the custom profile.
    How: Check the name, remove the entry from the loaded mapping and publish the remaining profiles.
    Returns: Exit status 0 on deletion or 1 on an invalid name, missing profile or storage error.
    """
    if not name:
        print("ERROR: Profile name is required. Usage: lsctl profile:delete <name>", file=sys.stderr)
        return 1

    if name == "default":
        print("ERROR: Cannot delete the default core profile.", file=sys.stderr)
        return 1

    try:
        profiles = load_profiles(profiles_path)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if name not in profiles:
        print(f"ERROR: Profile '{name}' does not exist.", file=sys.stderr)
        return 1

    del profiles[name]

    try:
        save_profiles(profiles_path, profiles)
        print(f"🗑️ Removed profile: {name}")
        return 0
    except Exception as e:
        print(f"ERROR removing profile: {e}", file=sys.stderr)
        return 1


def main() -> NoReturn:
    """Dispatch the profile helper command.
    Why: The installed CLI delegates profile operations to this entry point.
    Args: None. Read the operation, profile path and remaining operands from sys.argv.
    How: Dispatch list, show, get, create or delete and propagate the handler status.
    Returns: Does not return. Exit with the handler status or 1 on invalid usage.
    """
    if len(sys.argv) < 3:
        print("Usage: profiles.py <list|show|get|create|delete> <profiles_file> [args...]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]
    profiles_path = sys.argv[2]

    if cmd in ("latest-core", "verify-core"):
        try:
            if cmd == "latest-core":
                offers = wordpress_metadata("version-check/1.7/").get("offers")
                if not isinstance(offers, list) or not offers or not isinstance(offers[0], dict):
                    raise ValueError("Missing WordPress release")
                version = offers[0].get("current")
                if not isinstance(version, str) or not RELEASE.fullmatch(version):
                    raise ValueError("Invalid WordPress release")
                print(version)
            else:
                if len(sys.argv) != 4 or not RELEASE.fullmatch(sys.argv[3]):
                    raise ValueError("Expected a pinned WordPress release")
                manifest = wordpress_metadata(f"checksums/1.0/?version={sys.argv[3]}&locale=en_US")
                verify_core(Path(profiles_path), manifest.get("checksums"))
        except (OSError, ValueError) as error:
            sys.exit(f"ERROR: WordPress release verification failed: {error}")
        sys.exit(0)
    if cmd == "list":
        json_mode = len(sys.argv) > 3 and (sys.argv[3] == "1" or sys.argv[3] == "--json")
        sys.exit(list_profiles(profiles_path, json_mode))

    elif cmd == "show":
        name = sys.argv[3] if len(sys.argv) > 3 else ""
        json_mode = len(sys.argv) > 4 and (sys.argv[4] == "1" or sys.argv[4] == "--json")
        sys.exit(show_profile(profiles_path, name, json_mode))

    elif cmd in ("creation-settings", "agency-settings") and len(sys.argv) in (4, 5):
        try:
            versioned = cmd == "agency-settings"
            documents = private_profiles(Path(profiles_path)) if versioned else load_profiles(profiles_path)
            if sys.argv[3] not in documents:
                raise ValueError("Selected site profile not found")
            if versioned:
                for name, profile in documents.items():
                    if name != sys.argv[3]:
                        creation_fields(profile, versioned=True)
            elif documents[sys.argv[3]].get("admin_pass"):
                from recovery import read_private_file
                documents = load_yaml(read_private_file(Path(profiles_path), 65536).decode("utf-8"))
            fields = creation_fields(documents[sys.argv[3]], versioned=versioned,
                                     php_limit=sys.argv[4] if len(sys.argv) == 5 else "")
            sys.stdout.buffer.write(("\0".join(fields) + "\0").encode())
        except (OSError, ValueError) as error:
            sys.exit(f"ERROR: {error}")
        sys.exit(0)
    elif cmd == "get":
        name = sys.argv[3] if len(sys.argv) > 3 else ""
        key = sys.argv[4] if len(sys.argv) > 4 else None
        default = sys.argv[5] if len(sys.argv) > 5 else None
        sys.exit(get_profile(profiles_path, name, key, default))

    elif cmd == "create":
        args = sys.argv[3:]
        sys.exit(create_profile(profiles_path, args))

    elif cmd == "delete":
        if len(sys.argv) != 4:
            print("Usage: profiles.py delete <profiles_file> <name>", file=sys.stderr)
            sys.exit(1)
        sys.exit(delete_profile(profiles_path, sys.argv[3]))

    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
