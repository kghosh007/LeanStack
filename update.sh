#!/usr/bin/env bash
# ==============================================================================
# LeanStack Single-Command Upgrade & Fleet Migration Tool
# Host Target: https://leanstack.kuntalghosh.dev/update.sh
# Repository:  https://github.com/kghosh007/LeanStack
# ==============================================================================
set -euo pipefail

INSTALL_DIR="/opt/leanstack"
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
fi

# Detect installation root whether run from root, site/, or piped
if [ -n "${SCRIPT_DIR}" ] && ([ -f "${SCRIPT_DIR}/core/bin/lsctl" ] || [ -f "${SCRIPT_DIR}/core/bin/cpctl" ]); then
    INSTALL_DIR="$SCRIPT_DIR"
elif [ -n "${SCRIPT_DIR}" ] && ([ -f "${SCRIPT_DIR}/../core/bin/lsctl" ] || [ -f "${SCRIPT_DIR}/../core/bin/cpctl" ]); then
    INSTALL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
elif [ -d "/opt/leanstack/core" ]; then
    INSTALL_DIR="/opt/leanstack"
fi

DRY_RUN=0

CYAN='\033[0;36m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
NC='\033[0m'

TUNE_ONLY=0
for arg in "$@"; do
    if [ "$arg" == "--dry-run" ]; then
        DRY_RUN=1
    elif [ "$arg" == "--tune" ] || [ "$arg" == "--auto-tune" ] || [ "$arg" == "--reconcile-tuning" ]; then
        TUNE_ONLY=1
    fi
done

echo -e "${CYAN}${BOLD}"
echo "  ██╗     ███████╗ █████╗ ███╗   ██╗███████╗████████╗ █████╗  ██████╗██╗  ██╗"
echo "  ██║     ██╔════╝██╔══██╗████╗  ██║██╔════╝╚══██╔══╝██╔══██╗██╔════╝██║ ██╔╝"
echo "  ██║     █████╗  ███████║██╔██╗ ██║███████╗   ██║   ███████║██║     █████╔╝ "
echo "  ██║     ██╔══╝  ██╔══██║██║╚██╗██║╚════██║   ██║   ██╔══██║██║     ██╔═██╗ "
echo "  ███████╗███████╗██║  ██║██║ ╚████║███████║   ██║   ██║  ██║╚██████╗██║  ██╗"
echo "  ╚══════╝╚══════╝╚═╝  ╚═╝╚═╝  ╚═══╝╚══════╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝"
echo -e "${NC}"
echo -e "${GREEN}>>> LeanStack Autonomous Upgrade Engine${NC}"
echo "------------------------------------------------------------------------------"

# Probed Host Hardware Resources
RAM_TOTAL_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 2048)
[ -z "$RAM_TOTAL_MB" ] || [ "$RAM_TOTAL_MB" -le 0 ] && RAM_TOTAL_MB=2048
CPU_CORES=$(nproc 2>/dev/null || echo 1)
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
echo -e "${GREEN}✔ Probed Resources:${NC} ${CPU_CORES} vCPUs, ${RAM_TOTAL_MB} MB RAM, Storage: ${DISK_TYPE}"
echo "------------------------------------------------------------------------------"

# Root validation
if [ "$EUID" -ne 0 ] && [ "$DRY_RUN" -eq 0 ]; then
    echo -e "${RED}❌ Error: LeanStack upgrade requires root privileges.${NC}" >&2
    echo -e "   Please execute: ${BOLD}curl -fsSL https://leanstack.kuntalghosh.dev/update.sh | sudo bash${NC}" >&2
    exit 1
fi

# The upgrade engine takes the host lease and captures the prior installation
# before fetching a revision or publishing helpers, commands, aliases and units.
if [ -f "${INSTALL_DIR}/core/bin/ls-upgrade" ]; then
    if [ "$TUNE_ONLY" -eq 1 ]; then
        echo -e "${GREEN}✔ Executing hardware auto-tuning via ${INSTALL_DIR}/core/bin/ls-upgrade...${NC}"
        exec python3 "${INSTALL_DIR}/core/bin/ls-upgrade" --reconcile-tuning "$@"
    else
        echo -e "${GREEN}✔ Executing upgrade via ${INSTALL_DIR}/core/bin/ls-upgrade...${NC}"
        exec python3 "${INSTALL_DIR}/core/bin/ls-upgrade" "$@"
    fi
elif command -v lsctl >/dev/null 2>&1; then
    if [ "$TUNE_ONLY" -eq 1 ]; then
        echo -e "${GREEN}✔ Executing hardware auto-tuning via lsctl sys:tune...${NC}"
        exec lsctl sys:tune "$@"
    else
        echo -e "${GREEN}✔ Executing upgrade via lsctl...${NC}"
        exec lsctl update "$@"
    fi
elif command -v cpctl >/dev/null 2>&1; then
    if [ "$TUNE_ONLY" -eq 1 ]; then
        echo -e "${GREEN}✔ Executing hardware auto-tuning via cpctl sys:tune...${NC}"
        exec cpctl sys:tune "$@"
    else
        echo -e "${GREEN}✔ Executing upgrade via cpctl alias...${NC}"
        exec cpctl update "$@"
    fi
else
    echo -e "${RED}❌ Error: LeanStack does not appear to be installed on this host.${NC}" >&2
    echo -e "To install LeanStack, run:" >&2
    echo -e "  ${BOLD}curl -fsSL https://leanstack.kuntalghosh.dev/install.sh | sudo bash${NC}" >&2
    exit 1
fi
