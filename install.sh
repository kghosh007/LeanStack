#!/usr/bin/env bash
# ==============================================================================
# LeanStack Single-Command Bootstrap Installer
# Ultra-Lightweight, High-Density WordPress Control Plane
# Host Target: https://leanstack.kuntalghosh.dev/install.sh
# Repository:  https://github.com/kghosh007/LeanStack
# Supported OS: Ubuntu 22.04 LTS, 24.04 LTS & 26.04 LTS (x86_64)
# ==============================================================================
set -euo pipefail

LEANSTACK_VERSION="1.3.2"
DEFAULT_REPO_URL="${LEANSTACK_REPO_URL:-https://github.com/kghosh007/LeanStack.git}"

bootstrap_close_descriptor() {
    if [[ "${LEANSTACK_MAINTENANCE_FD:-}" =~ ^[0-9]+$ ]] && [ "$LEANSTACK_MAINTENANCE_FD" -ge 3 ]; then
        exec {LEANSTACK_MAINTENANCE_FD}>&-
    fi
    unset LEANSTACK_MAINTENANCE_FD
}

bootstrap_external() (
    bootstrap_close_descriptor
    exec "$@"
)

# Auto-detect local development clone vs default production target (pipe-safe)
INSTALL_DIR="/opt/leanstack"
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
fi

if [ -n "${SCRIPT_DIR}" ] && [ -f "${SCRIPT_DIR}/installer/tui.py" ]; then
    INSTALL_DIR="$SCRIPT_DIR"
elif [ -n "${SCRIPT_DIR}" ] && [ -f "${SCRIPT_DIR}/../installer/tui.py" ]; then
    INSTALL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
elif [ -d "/opt/leanstack/installer" ]; then
    INSTALL_DIR="/opt/leanstack"
fi

# Load centralized version if repository clone exists
if [ -f "${INSTALL_DIR}/core/version.json" ] && command -v python3 >/dev/null 2>&1; then
    LEANSTACK_VERSION="$(bootstrap_external python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("version", "1.3.0"))' "${INSTALL_DIR}/core/version.json" 2>/dev/null || echo "1.3.0")"
fi

DRY_RUN=0
NON_INTERACTIVE=0

# ANSI Color Codes
CYAN='\033[0;36m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
NC='\033[0m'

for arg in "$@"; do
    if [ "$arg" == "--dry-run" ]; then
        DRY_RUN=1
    elif [ "$arg" == "--non-interactive" ]; then
        NON_INTERACTIVE=1
    fi
done
if [ "$DRY_RUN" -eq 1 ]; then
    bootstrap_close_descriptor
    export PYTHONDONTWRITEBYTECODE=1
fi

echo -e "${CYAN}${BOLD}"
echo "  ██╗     ███████╗ █████╗ ███╗   ██╗███████╗████████╗ █████╗  ██████╗██╗  ██╗"
echo "  ██║     ██╔════╝██╔══██╗████╗  ██║██╔════╝╚══██╔══╝██╔══██╗██╔════╝██║ ██╔╝"
echo "  ██║     █████╗  ███████║██╔██╗ ██║███████╗   ██║   ███████║██║     █████╔╝ "
echo "  ██║     ██╔══╝  ██╔══██║██║╚██╗██║╚════██║   ██║   ██╔══██║██║     ██╔═██╗ "
echo "  ███████╗███████╗██║  ██║██║ ╚████║███████║   ██║   ██║  ██║╚██████╗██║  ██╗"
echo "  ╚══════╝╚══════╝╚═╝  ╚═╝╚═╝  ╚═══╝╚══════╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝"
echo -e "${NC}"
echo -e "${GREEN}>>> LeanStack Bootstrapper v${LEANSTACK_VERSION}${NC}"
echo -e "${CYAN}    Engineered for Ubuntu 22.04, 24.04 & 26.04 LTS (<15MB RAM Idle Footprint)${NC}"
echo "------------------------------------------------------------------------------"

# 1. Root Privileges Check
if [ "$EUID" -ne 0 ] && [ "$DRY_RUN" -eq 0 ]; then
    echo -e "${RED}❌ Error: LeanStack must be installed with root privileges.${NC}" >&2
    echo -e "   Please re-run as root: ${BOLD}curl -fsSL https://leanstack.kuntalghosh.dev/install.sh | sudo bash${NC}" >&2
    exit 1
fi

# 2. Operating System Validation
if [ -f /etc/os-release ]; then
    . /etc/os-release
    if [ "$ID" != "ubuntu" ]; then
        echo -e "${YELLOW}⚠️ Warning: LeanStack is optimized strictly for Ubuntu. Detected: $NAME ($ID)${NC}" >&2
        if [ "$DRY_RUN" -eq 0 ]; then
            echo -e "${RED}❌ Error: Unsupported Linux distribution.${NC}" >&2
            exit 1
        fi
    fi
    if [ "$VERSION_ID" != "22.04" ] && [ "$VERSION_ID" != "24.04" ] && [ "$VERSION_ID" != "26.04" ]; then
        echo -e "${YELLOW}⚠️ Warning: LeanStack is validated on Ubuntu 22.04, 24.04, and 26.04 LTS. Detected: $VERSION_ID${NC}" >&2
    else
        echo -e "${GREEN}✔ Validated Operating System: Ubuntu ${VERSION_ID} LTS${NC}"
    fi
fi

# 2b. Hardware Resource Probing & Telemetry Calculation
TOTAL_RAM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 2048)
[ -z "$TOTAL_RAM_MB" ] || [ "$TOTAL_RAM_MB" -le 0 ] && TOTAL_RAM_MB=2048
TOTAL_CORES=$(nproc 2>/dev/null || echo 1)
DISK_TYPE="SATA SSD"
ROOT_DEV=""
if [ -f /proc/mounts ]; then
    ROOT_DEV=$(awk '$2 == "/" {print $1}' /proc/mounts 2>/dev/null | xargs basename 2>/dev/null || true)
fi
if [[ "$ROOT_DEV" == *"nvme"* ]] || ls /dev/nvme* &>/dev/null; then
    DISK_TYPE="NVMe SSD"
elif [ -n "$ROOT_DEV" ] && [ -f "/sys/block/$(echo "$ROOT_DEV" | sed -E 's/p?[0-9]+$//')/queue/rotational" ]; then
    if [ "$(cat "/sys/block/$(echo "$ROOT_DEV" | sed -E 's/p?[0-9]+$//')/queue/rotational" 2>/dev/null)" == "1" ]; then
        DISK_TYPE="HDD (Rotational)"
    fi
elif ls /sys/block/*/queue/rotational &>/dev/null; then
    for bp in /sys/block/*/queue/rotational; do
        bdev=$(basename "$(dirname "$(dirname "$bp")")")
        case "$bdev" in loop*|ram*) continue ;; esac
        if [[ "$bdev" == *"nvme"* ]]; then
            DISK_TYPE="NVMe SSD"
            break
        elif [ "$(cat "$bp" 2>/dev/null)" == "1" ]; then
            DISK_TYPE="HDD (Rotational)"
        fi
    done
fi

echo -e "${GREEN}✔ Probed Resources:${NC} ${TOTAL_CORES} vCPUs, ${TOTAL_RAM_MB} MB RAM (~$(( (TOTAL_RAM_MB + 512) / 1024 )) GB), Storage: ${DISK_TYPE}"
if [ -f "${INSTALL_DIR}/installer/probe.py" ] && command -v python3 >/dev/null 2>&1; then
    (cd "$INSTALL_DIR" && bootstrap_external python3 -m installer.probe --simulate-ram="$TOTAL_RAM_MB" --simulate-cores="$TOTAL_CORES") || true
else
    if [ "$TOTAL_RAM_MB" -le 2048 ]; then
        CALC_BP="512M"
        CALC_VALKEY="128MB"
    elif [ "$TOTAL_RAM_MB" -le 4096 ]; then
        CALC_BP="$(( TOTAL_RAM_MB * 35 / 100 ))M"
        CALC_VALKEY="$(( TOTAL_RAM_MB * 10 / 100 ))MB"
    elif [ "$TOTAL_RAM_MB" -le 8192 ]; then
        CALC_BP="2800M"
        CALC_VALKEY="$(( TOTAL_RAM_MB * 10 / 100 ))MB"
    else
        CALC_BP="$(( TOTAL_RAM_MB * 55 / 100 ))M"
        CALC_VALKEY="2048MB"
    fi
    echo -e "${CYAN}  Auto-calculated Baseline:${NC} MariaDB Buffer Pool: ${CALC_BP} | Valkey Cache: ${CALC_VALKEY}"
fi

# Python may not exist yet. Acquire the same native flock before bootstrap writes;
# the Python installer subsequently validates and adopts this actual descriptor.
bootstrap_maintenance_acquire() {
    local lock="/run/ls-maintenance.lock" identity opened result probe inherited=0
    if ! command -v flock >/dev/null || ! command -v stat >/dev/null; then
        echo "ERROR: flock and stat are required before installer mutation." >&2
        return 1
    fi
    if [ -L "$lock" ] || { [ -e "$lock" ] && [ ! -f "$lock" ]; }; then
        echo "ERROR: Invalid maintenance lock file." >&2
        return 1
    fi
    if [ -n "${LEANSTACK_MAINTENANCE_FD:-}" ]; then
        inherited=1
        if [[ ! "$LEANSTACK_MAINTENANCE_FD" =~ ^[0-9]+$ ]] || [ "$LEANSTACK_MAINTENANCE_FD" -lt 3 ]; then
            echo "ERROR: Invalid inherited maintenance descriptor." >&2
            return 1
        fi
    else
        local previous_umask
        previous_umask=$(umask)
        umask 077
        exec {LEANSTACK_MAINTENANCE_FD}<> "$lock"
        umask "$previous_umask"
    fi
    identity=$(stat -c '%d:%i' "$lock") || return 1
    opened=$(stat -Lc '%d:%i' "/proc/$$/fd/$LEANSTACK_MAINTENANCE_FD") || return 1
    if [ -L "$lock" ] || [ ! -f "$lock" ] || [ "$identity" != "$opened" ]; then
        echo "ERROR: Maintenance descriptor does not match the canonical inode." >&2
        return 1
    fi
    if [ "$inherited" -eq 1 ]; then
        exec {probe}< "$lock"
        if flock -s -n -E 75 "$probe"; then
            exec {probe}<&-
            echo "ERROR: Inherited maintenance descriptor is not exclusively owned." >&2
            return 1
        else
            result=$?
            exec {probe}<&-
            [ "$result" -eq 75 ] || return "$result"
        fi
    fi
    if flock -x -n -E 75 "$LEANSTACK_MAINTENANCE_FD"; then
        export LEANSTACK_MAINTENANCE_FD
    else
        result=$?
        echo "BUSY: Installer maintenance ownership unavailable (exit $result)." >&2
        return "$result"
    fi
}

if [ "$DRY_RUN" -eq 0 ]; then
    if [ -n "${LEANSTACK_ROOT:-}" ] && [ "$LEANSTACK_ROOT" != "/" ]; then
        echo "ERROR: Offline roots require installer.provision --root; bootstrap targets the live host." >&2
        exit 1
    fi
    bootstrap_maintenance_acquire || exit $?
    shopt -s expand_aliases
    for bootstrap_command in apt-get dpkg dpkg-query curl git rm find mkdir chmod; do
        alias "$bootstrap_command=bootstrap_external $bootstrap_command"
    done
    unset bootstrap_command
fi

# 3. Bootstrap Prerequisites (preserve existing repositories and package state)
if [ "$DRY_RUN" -eq 0 ]; then
    export DEBIAN_FRONTEND=noninteractive
    for tool in dpkg-query apt-get; do
        if ! type -P "$tool" >/dev/null; then
            echo "ERROR: Required bootstrap package tool unavailable: $tool" >&2
            exit 1
        fi
    done
    MISSING_PKGS=()
    for pkg in python3 python3-minimal curl ca-certificates git sqlite3; do
        if bootstrap_package_state=$(dpkg-query -W -f='${db:Status-Status}' "$pkg" 2>/dev/null); then
            case "$bootstrap_package_state" in
                installed) ;;
                not-installed|config-files) MISSING_PKGS+=("$pkg") ;;
                *) echo "ERROR: Bootstrap package $pkg is not fully configured ($bootstrap_package_state). Inspect dpkg before retrying." >&2; exit 1 ;;
            esac
        else
            result=$?
            if [ "$result" -ne 1 ]; then
                echo "ERROR: Bootstrap package database check failed (exit $result). No automatic package repair performed." >&2
                exit "$result"
            fi
            MISSING_PKGS+=("$pkg")
        fi
    done
    if [ ${#MISSING_PKGS[@]} -gt 0 ]; then
        echo "Installing missing bootstrap prerequisites: ${MISSING_PKGS[*]}"
        if apt-get update -qq -o Acquire::Retries=3 -o APT::Update::Error-Mode=any; then
            :
        else
            result=$?
            echo "ERROR: Bootstrap APT metadata refresh failed (exit $result). Existing repositories were preserved." >&2
            exit "$result"
        fi
        if apt-get install -y -qq "${MISSING_PKGS[@]}"; then
            :
        else
            result=$?
            echo "ERROR: Bootstrap prerequisite installation failed (exit $result). Inspect partial package state before retrying." >&2
            exit "$result"
        fi
    fi
fi
BOOTSTRAP_TOOLS=(python3)
if [ "$DRY_RUN" -eq 0 ]; then BOOTSTRAP_TOOLS+=(curl git sqlite3); fi
for tool in "${BOOTSTRAP_TOOLS[@]}"; do
    if ! type -P "$tool" >/dev/null; then
        echo "ERROR: Bootstrap prerequisite executable unavailable: $tool" >&2
        exit 1
    fi
done

# 4. Select an existing payload unchanged, or require a complete fresh clone.
if [ -f "${INSTALL_DIR}/installer/tui.py" ]; then
    echo "Using selected payload at ${INSTALL_DIR}; existing checkout is unchanged."
elif [ "$DRY_RUN" -eq 1 ]; then
    echo "ERROR: Dry-run requires an existing local payload; no source was fetched." >&2
    exit 1
else
    if [ -e "$INSTALL_DIR" ] && { [ ! -d "$INSTALL_DIR" ] || [ -n "$(find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]; }; then
        echo "ERROR: Install target contains an incomplete or unrelated payload. Existing files were preserved: $INSTALL_DIR" >&2
        exit 1
    fi
    mkdir -p "$(dirname "$INSTALL_DIR")"
    if git clone --depth 1 "$DEFAULT_REPO_URL" "$INSTALL_DIR" 2>/dev/null; then
        :
    else
        result=$?
        echo "ERROR: Bootstrap payload clone failed (exit $result). Preserve partial files at $INSTALL_DIR and inspect before retrying." >&2
        exit "$result"
    fi
fi
if ! bootstrap_external python3 -B -c '
import importlib.util, stat, sys
from pathlib import Path
root = Path(sys.argv[1])
try:
    relative = Path("core/lib/deployment.py")
    if not stat.S_ISREG((root / relative).lstat().st_mode):
        raise ValueError("deployment helper is not a regular file")
    spec = importlib.util.spec_from_file_location("bootstrap_deployment", root / relative)
    deployment = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deployment)
    deployment.validate_source(root / "core")
    for name in ("tui.py", "provision.py", "probe.py", "telemetry.py"):
        relative = Path("installer") / name
        if not stat.S_ISREG((root / relative).lstat().st_mode):
            raise ValueError("installer source is not a regular file")
except Exception as error:
    print("ERROR: Required bootstrap payload validation failed (" + type(error).__name__ + ").", file=sys.stderr)
    raise SystemExit(1)
' "$INSTALL_DIR"; then
    exit 1
fi
if [ "$DRY_RUN" -eq 0 ]; then
    echo "Bootstrap prerequisites and selected source payload verified."
fi

# 5. Launch Interactive Antigravity-Style TUI Engine
if [ -f "${INSTALL_DIR}/installer/tui.py" ]; then
    echo -e "${GREEN}🚀 Initializing LeanStack Hardware Prober & Installer TUI...${NC}\n"
    if [ "$NON_INTERACTIVE" -eq 0 ] && [ ! -t 0 ] && [ -t 1 ] && [ -c /dev/tty ]; then
        exec python3 "${INSTALL_DIR}/installer/tui.py" "$@" </dev/tty
    else
        exec python3 "${INSTALL_DIR}/installer/tui.py" "$@"
    fi
else
    echo -e "${RED}❌ Fatal: Installer entrypoint (${INSTALL_DIR}/installer/tui.py) not found.${NC}" >&2
    exit 1
fi
