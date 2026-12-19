#!/usr/bin/env bash
# ==============================================================================
# LeanStack Single-Command Bootstrap Installer
# Ultra-Lightweight, High-Density WordPress Control Plane
# Host Target: https://leanstack.kuntalghosh.dev/install.sh
# Repository:  https://github.com/kghosh007/LeanStack
# Qualified platform: Ubuntu 24.04 LTS (amd64)
# ==============================================================================
set -euo pipefail

LEANSTACK_VERSION="1.3.2"
DEFAULT_REPO_URL="${LEANSTACK_REPO_URL:-https://github.com/kghosh007/LeanStack.git}"
BOOTSTRAP_STATE="/var/lib/leanstack/bootstrap-recovery"
PENDING_SETTINGS="/var/lib/leanstack/install-settings.pending"
RECOVERY_RUNNER="/var/lib/leanstack/install-recovery/recover.pyz"
TUNING_RECORD="${RECOVERY_RUNNER%/*}/bootstrap-tuning.json"
PRODUCTION_CHECKOUT="/opt/leanstack"
export PYTHONDONTWRITEBYTECODE=1

# Drop this process's inherited lease before a preview or ordinary external command.
# Args: none. LEANSTACK_MAINTENANCE_FD optionally identifies an open descriptor above two.
# Stdout: none.
# Returns: zero after clearing the descriptor variable.
bootstrap_close_descriptor() {
    if [[ "${LEANSTACK_MAINTENANCE_FD:-}" =~ ^[0-9]+$ ]] && [ "$LEANSTACK_MAINTENANCE_FD" -ge 3 ]; then
        exec {LEANSTACK_MAINTENANCE_FD}>&-
    fi
    unset LEANSTACK_MAINTENANCE_FD
}

# Run a tool in a subshell that cannot pass the bootstrap lease to descendants.
# Args: the executable name or path followed by its arguments.
# Stdout: the tool's output.
# Returns: the tool's exit status or an execution error.
bootstrap_external() (
    bootstrap_close_descriptor
    exec "$@"
)

# Auto-detect local development clone vs default production target (pipe-safe)
INSTALL_DIR="$PRODUCTION_CHECKOUT"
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

DRY_RUN=0
NON_INTERACTIVE=0
RECOVER=0
ACCEPT_PACKAGES=0
CHECKPOINT=""
HAS_CHECKPOINT=0
CONFIG_PATH=""
CLI_PHP=""
PRIMARY_PHP=""
CLI_DATABASE=""
DATABASE=""
DATABASE_PATTERN='^mariadb:10\.(6|11)$'
PRINT_CONFIG=0
DEFAULT_PHP="8.5"
PHP_SERIES_PATTERN='^8\.[1-5](,8\.[1-5]){0,4}$'

# ANSI Color Codes
CYAN='\033[0;36m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
NC='\033[0m'

# Reject malformed input before acquiring a lease or preparing packages.
# Args: $1 is a public diagnostic without operator-supplied values.
# Stdout: none. Writes the diagnostic to stderr.
# Returns: exits the bootstrap with status 2.
bootstrap_input_error() {
    echo "ERROR: $1" >&2
    exit 2
}

# Check who can replace entries on the path to a settings file.
# Args: $1 is the absolute, normalized parent directory, possibly awaiting creation.
# Stdout: none.
# Returns: zero for protected ancestors. Unsafe ownership or traversal exits with status 2.
bootstrap_check_settings_directory() {
    local parent=$1 owner mode
    while [[ -n "$parent" ]]; do
        if [[ -e "$parent" || -L "$parent" ]]; then
            [[ -d "$parent" && ! -L "$parent" ]] || bootstrap_input_error "Invalid settings directory."
            read -r owner mode < <(stat -c '%u %a' -- "$parent") || bootstrap_input_error "Cannot inspect settings directory."
            [[ "$owner" == 0 || "$owner" == "$EUID" ]] && (( (8#$mode & 022) == 0 || (8#$mode & 01000) != 0 )) ||
                bootstrap_input_error "Settings directory permits untrusted replacement."
        fi
        parent=${parent%/*}
    done
}

# Read the private host policy once, including on base systems without Python.
# Args: $1 is a path to a private, operator-owned settings file of at most 4096 bytes.
# Stdout: none. Sets FILE_PHP, FILE_DATABASE and FILE_CHECKPOINT on success.
# Returns: zero for a valid version 1 file. Invalid input exits before host mutation.
bootstrap_read_settings() {
    local file line body version="" seen_checkpoint=0
    local LC_ALL=C
    FILE_PHP="" FILE_DATABASE="" FILE_CHECKPOINT=""
    file=$1
    [[ "$file" == /* ]] || file="$PWD/$file"
    [[ -f "$file" && ! -L "$file" ]] ||
        bootstrap_input_error "Settings must be a regular file without symlinks."
    # Check replacement rights before opening. A sticky shared ancestor such as /tmp
    # protects the next entry when that entry belongs to root or the caller.
    bootstrap_check_settings_directory "${file%/*}"
    [[ $(stat -c '%u:%a:%h' -- "$file") =~ ^${EUID}:(400|600):1$ ]] ||
        bootstrap_input_error "Settings must be owned by the installer user, private (0400 or 0600) and singly linked."
    # read succeeds on a NUL or when the byte bound is reached. Only EOF is valid.
    if IFS= read -r -d '' -n 4097 body < "$file" || [[ ${#body} != "$(stat -c '%s' -- "$file")" ]]; then
        bootstrap_input_error "Settings must be plain text of at most 4096 bytes."
    fi
    while IFS= read -r line; do
        case "$line" in
            ''|'#'*) ;;
            version=1) [[ -z "$version" ]] || bootstrap_input_error "Duplicate settings version."; version=1 ;;
            php=*) [[ -z "$FILE_PHP" && ${line#php=} =~ $PHP_SERIES_PATTERN ]] ||
                       bootstrap_input_error "Invalid or repeated PHP series in settings."
                   FILE_PHP=${line#php=} ;;
            database=*) [[ -z "$FILE_DATABASE" && ${line#*=} =~ $DATABASE_PATTERN ]] ||
                bootstrap_input_error "Invalid or repeated database selection."
                FILE_DATABASE=${line#*=} ;;
            exact-checkpoint=*) [[ "$seen_checkpoint" == 0 && ${line#*=} =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$ ]] ||
                                    bootstrap_input_error "Invalid or repeated checkpoint in settings."
                                FILE_CHECKPOINT=${line#*=}; seen_checkpoint=1 ;;
            *) bootstrap_input_error "Unknown settings field or unsupported version." ;;
        esac
    done <<< "$body"
    [[ -n "$version" && -n "$FILE_PHP" ]] || bootstrap_input_error "Settings require version=1 and a PHP series."
}

# Serialize the effective settings for preview and retry using the same format.
# Args: none. PRIMARY_PHP is a validated series and CHECKPOINT is empty or validated.
# Stdout: versioned host settings, one field per line.
# Returns: zero on success or a write failure from printf.
bootstrap_print_settings() {
    printf 'version=1\nphp=%s\n' "$PRIMARY_PHP" || return 1
    if [[ -n "$DATABASE" ]]; then printf 'database=%s\n' "$DATABASE" || return 1; fi
    if [[ -n "$CHECKPOINT" ]]; then printf 'exact-checkpoint=%s\n' "$CHECKPOINT"; fi
}

# Bind a retry to the last unfinished public installation.
# Args: none. Reads the protected pending file if present.
# Stdout: none. Restores saved settings after checking explicit input for conflicts.
# Returns: zero for a new or compatible request. Conflicts exit before deployment.
bootstrap_resume_settings() {
    [[ -e "$PENDING_SETTINGS" || -L "$PENDING_SETTINGS" ]] || return 0
    bootstrap_read_settings "$PENDING_SETTINGS"
    [[ -z "$PRIMARY_PHP" || "$PRIMARY_PHP" == "$FILE_PHP" ]] ||
        bootstrap_input_error "PHP selection conflicts with the unfinished installation."
    [[ -z "$DATABASE" || "$DATABASE" == "$FILE_DATABASE" ]] ||
        bootstrap_input_error "Database selection conflicts with the unfinished installation."
    [[ "$HAS_CHECKPOINT" == 0 || "$CHECKPOINT" == "$FILE_CHECKPOINT" ]] ||
        bootstrap_input_error "Checkpoint conflicts with the unfinished installation."
    PRIMARY_PHP=$FILE_PHP
    DATABASE=$FILE_DATABASE
    CHECKPOINT=$FILE_CHECKPOINT
    if [[ -n "$CHECKPOINT" ]]; then HAS_CHECKPOINT=1; fi
}

while (( $# )); do
    arg=$1
    shift
    case "$arg" in
        --config|--php|--database)
            [[ $# -gt 0 && -n "$1" && "$1" != --* ]] || bootstrap_input_error "Missing installer option value."
            arg="$arg=$1"; shift ;;
    esac
    case "$arg" in
        --config=*) [[ -z "$CONFIG_PATH" && -n ${arg#*=} ]] || bootstrap_input_error "Empty or repeated config path."
                    CONFIG_PATH=${arg#*=} ;;
        --php=*) [[ -z "$CLI_PHP" && ${arg#*=} =~ $PHP_SERIES_PATTERN ]] ||
                     bootstrap_input_error "Expected PHP 8.1–8.5, primary first (for example 8.4,8.3)."
                 CLI_PHP=${arg#*=} ;;
        --database=*) [[ -z "$CLI_DATABASE" && ${arg#*=} =~ $DATABASE_PATTERN ]] ||
            bootstrap_input_error "Select one database (mariadb:10.6 or mariadb:10.11)."
            CLI_DATABASE=${arg#*=} ;;
        --dry-run) DRY_RUN=1 ;;
        --print-config) PRINT_CONFIG=1 ;;
        --non-interactive) NON_INTERACTIVE=1 ;;
        --recover) RECOVER=1 ;;
        --accept-package-changes) ACCEPT_PACKAGES=1 ;;
        --exact-checkpoint=*) [[ "$HAS_CHECKPOINT" == 0 ]] || bootstrap_input_error "Repeated recovery checkpoint."
                              CHECKPOINT=${arg#*=}; HAS_CHECKPOINT=1 ;;
        --exact-checkpoint) bootstrap_input_error "Use --exact-checkpoint=<verified-checkpoint-id>." ;;
        -h|--help)
            echo 'Usage: install.sh [--config FILE] [--php SERIES[,SERIES...]] [--database mariadb:SERIES] [--non-interactive] [--print-config | --dry-run] [--exact-checkpoint=ID]'
            echo '       install.sh --recover [--accept-package-changes]'
            exit 0 ;;
        *) bootstrap_input_error "Unknown installer argument. See install.sh --help." ;;
    esac
done
if (( RECOVER )) && [[ -n "$CONFIG_PATH$CLI_PHP$CLI_DATABASE" || "$PRINT_CONFIG" == 1 ]]; then
    bootstrap_input_error "Standalone recovery uses its original settings."
fi
if [[ -n "$CONFIG_PATH" ]]; then
    bootstrap_read_settings "$CONFIG_PATH"
    PRIMARY_PHP=$FILE_PHP
    DATABASE=$FILE_DATABASE
    if [[ "$HAS_CHECKPOINT" == 0 && -n "$FILE_CHECKPOINT" ]]; then CHECKPOINT=$FILE_CHECKPOINT; HAS_CHECKPOINT=1; fi
fi
if [[ -n "$CLI_PHP" ]]; then PRIMARY_PHP=$CLI_PHP; fi
if [[ -n "$CLI_DATABASE" ]]; then DATABASE=$CLI_DATABASE; fi
if { [ "$ACCEPT_PACKAGES" -eq 1 ] && [ "$RECOVER" -eq 0 ]; } ||
   { [ "$RECOVER" -eq 1 ] && [ "$DRY_RUN" -eq 1 ]; }; then
    echo "ERROR: Package-state acceptance requires standalone recovery without --dry-run." >&2
    exit 2
fi
if [ "$HAS_CHECKPOINT" -eq 1 ] && ! [[ "$CHECKPOINT" =~ ^[[:alnum:]][[:alnum:]._-]{0,127}$ ]]; then
    echo "ERROR: Exact recovery requires an operator-verified checkpoint identifier." >&2
    exit 2
fi
if [ "$HAS_CHECKPOINT" -eq 1 ] && [ "$RECOVER" -eq 1 ]; then
    echo "ERROR: The checkpoint for recovery is read from the original installer receipt." >&2
    exit 2
fi
# Resolve the complete public selection once before preview, persistence or deployment.
# Args: none. Reads pending choices under the live lease and missing answers from the terminal.
# Stdout: none. Sets PRIMARY_PHP to the ordered series list and DATABASE to the selected pin.
# Returns: zero on success. Missing input returns 130 and invalid settings exit 2.
bootstrap_plan() {
    local version seen=,
    local -a versions
    bootstrap_resume_settings
    if (( !NON_INTERACTIVE && !PRINT_CONFIG )) && [[ ! -e "$PENDING_SETTINGS" ]]; then
        if [[ -z "$PRIMARY_PHP" ]]; then
            IFS= read -r -p "PHP series, primary first (comma-separated) [$DEFAULT_PHP]: " PRIMARY_PHP ||
                { echo "ERROR: No interactive input. Use --non-interactive for unattended deployment." >&2; return 130; }
        fi
        if [[ -z "$DATABASE" ]]; then
            IFS= read -r -p "Database (mariadb:10.11 or mariadb:10.6) [system default]: " DATABASE || return 130
        fi
    fi
    PRIMARY_PHP=${PRIMARY_PHP:-$DEFAULT_PHP}
    [[ "$PRIMARY_PHP" =~ $PHP_SERIES_PATTERN ]] || bootstrap_input_error "Invalid PHP series."
    IFS=, read -ra versions <<< "$PRIMARY_PHP"
    for version in "${versions[@]}"; do
        [[ "$seen" != *",$version,"* ]] || bootstrap_input_error "Repeated PHP series."
        seen+="$version,"
    done
    [[ -z "$DATABASE" || "$DATABASE" =~ $DATABASE_PATTERN ]] || bootstrap_input_error "Invalid database selection."
}

if (( PRINT_CONFIG )); then
    (( DRY_RUN == 0 )) || bootstrap_input_error "Choose either --print-config or --dry-run."
    bootstrap_plan
    bootstrap_print_settings
    exit 0
fi
if [ "$DRY_RUN" -eq 1 ]; then
    bootstrap_close_descriptor
    export PYTHONDONTWRITEBYTECODE=1
fi

if [ -f "${INSTALL_DIR}/core/version.json" ] && command -v python3 >/dev/null 2>&1; then
    LEANSTACK_VERSION="$(bootstrap_external python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("version", "1.3.0"))' "${INSTALL_DIR}/core/version.json" 2>/dev/null || echo "1.3.0")"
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
echo -e "${CYAN}    Qualified platform: Ubuntu 24.04 LTS (amd64)${NC}"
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
    if [ "$VERSION_ID" = "26.04" ]; then
        echo -e "${YELLOW}Ubuntu 26.04 is a candidate for separate qualification.${NC}" >&2
    elif [ "$VERSION_ID" != "24.04" ]; then
        echo -e "${YELLOW}⚠️ Warning: LeanStack targets Ubuntu 24.04 LTS. Detected: $VERSION_ID${NC}" >&2
        if [[ "$VERSION_ID" == 22.04 && "$RECOVER" == 0 && "$DRY_RUN" == 0 &&
              ! -d /var/lib/lsctl && ! -d /var/lib/cpctl && ! -e "$PENDING_SETTINGS" && ! -e "$BOOTSTRAP_STATE" ]]; then
            echo "ERROR: New Ubuntu 22.04 installations lack the required Valkey packages. Use Ubuntu 24.04 LTS." >&2
            exit 1
        fi
    else
        echo -e "${GREEN}✔ Selected qualification target: Ubuntu ${VERSION_ID} LTS${NC}"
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

# Acquire host maintenance before bootstrap writes, including on hosts without Python.
# Args: none. A nested installer may supply the inherited LEANSTACK_MAINTENANCE_FD.
# Stdout: none. Contention and descriptor validation failures are reported on stderr.
# Returns: zero with an owned descriptor, 75 for a busy owner or provisioning job, otherwise nonzero.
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
        local job
        for job in /sys/fs/cgroup/{system.slice,lstenant.slice/lstenant-*.slice}/ls-wp-provision.service; do
            if [[ -d "$job" ]]; then
                echo "BUSY: A provisioning WP-CLI job is still running." >&2
                return 75
            fi
        done
        export LEANSTACK_MAINTENANCE_FD
    else
        result=$?
        echo "BUSY: Installer maintenance ownership unavailable (exit $result)." >&2
        return "$result"
    fi
}

# Verify the journal is a private directory at the canonical recovery path.
# Args: none. BOOTSTRAP_STATE names the directory.
# Stdout: none.
# Returns: zero for an effective-user-owned directory with mode 0700, nonzero otherwise.
bootstrap_safe_state() {
    [ "$(readlink -m "$BOOTSTRAP_STATE")" = "$BOOTSTRAP_STATE" ] &&
        [ -d "$BOOTSTRAP_STATE" ] && [ "$(stat -c '%u:%a' "$BOOTSTRAP_STATE")" = "${EUID}:700" ]
}

# Create or verify the private bootstrap journal under the maintenance lease.
# Args: none. BOOTSTRAP_STATE is the fixed journal location.
# Stdout: none.
# Returns: zero for a verified journal, nonzero on unsafe ownership or I/O failure.
bootstrap_begin() {
    if [ ! -d "$BOOTSTRAP_STATE" ]; then
        [ "$(readlink -m "$BOOTSTRAP_STATE")" = "$BOOTSTRAP_STATE" ] || return 1
        (umask 077; mkdir -p "$(dirname "$BOOTSTRAP_STATE")") || return 1
        mkdir -m 700 "$BOOTSTRAP_STATE" || return 1
        sync -f "$BOOTSTRAP_STATE" || return 1
    fi
    bootstrap_safe_state
}

# Persist package baselines and the attempt marker before invoking APT.
# Args: none. The bootstrap shell owns host maintenance.
# Stdout: none.
# Returns: zero after syncing the journal, nonzero if capture fails.
bootstrap_packages_before() {
    bootstrap_begin || return 1
    local name
    for name in /var/lib/dpkg/status /var/lib/apt/extended_states; do
        if [ -f "$name" ]; then cp -- "$name" "$BOOTSTRAP_STATE/${name##*/}.before" || return 1; fi
    done
    : > "$BOOTSTRAP_STATE/packages-attempted" || return 1
    sync -f "$BOOTSTRAP_STATE"
}

# Record the operator's external checkpoint before changes requiring exact recovery.
# Args: none. HAS_CHECKPOINT selects the validated CHECKPOINT identifier.
# Stdout: none. Export the identifier for the installer only after syncing it.
# Returns: zero when omitted or persisted, one for a journal failure.
bootstrap_checkpoint() {
    [ "$HAS_CHECKPOINT" -eq 1 ] || return 0
    bootstrap_begin || return 1
    printf '%s\n' "$CHECKPOINT" > "$BOOTSTRAP_STATE/checkpoint" || return 1
    sync -f "$BOOTSTRAP_STATE" || return 1
    export LEANSTACK_INSTALL_CHECKPOINT="$CHECKPOINT"
}

# Compare package state with the baseline or verify an explicit acceptance with dpkg.
# Args: none. ACCEPT_PACKAGES permits reviewed changes after a clean audit.
# Stdout: none. Report retained changes or required review on stderr.
# Returns: zero when unchanged, unattempted or accepted, one if review remains.
bootstrap_packages_restored() {
    [ -f "$BOOTSTRAP_STATE/packages-attempted" ] || return 0
    local name before audit
    for name in /var/lib/dpkg/status /var/lib/apt/extended_states; do
        before="$BOOTSTRAP_STATE/${name##*/}.before"
        if [ -f "$before" ] && cmp -s "$before" "$name"; then continue; fi
        if [ ! -e "$before" ] && [ ! -e "$name" ]; then continue; fi
        if [ "$ACCEPT_PACKAGES" -eq 1 ] && audit="$(bootstrap_external dpkg --audit)" && [ -z "$audit" ]; then
            echo "Retained reviewed bootstrap package changes." >&2
            return 0
        fi
        echo "ERROR: Bootstrap APT state differs from baseline. Review dpkg or restore the host checkpoint." >&2
        return 1
    done
}

# Withdraw only the recorded staging tree or its unchanged published checkout.
# Args: none. The journal binds the private staging path, inode and published revision.
# Stdout: none. Report conflicts on stderr.
# Returns: zero after removal or when absent, one if verification or cleanup fails.
bootstrap_checkout_restore() {
    [ -f "$BOOTSTRAP_STATE/checkout" ] || return 0
    local staging identity path git_state head recorded
    { IFS= read -r staging && IFS= read -r identity; } < "$BOOTSTRAP_STATE/checkout" || return 1
    [[ "${staging%/*}" == "${PRODUCTION_CHECKOUT%/*}" &&
       "${staging##*/}" =~ ^\.leanstack-install\.[a-zA-Z0-9]{8}$ ]] || return 1
    for path in "$staging" "$PRODUCTION_CHECKOUT"; do
        if [ ! -e "$path" ] && [ ! -L "$path" ]; then continue; fi
        if [ -L "$path" ] || [ "$(stat -c '%d:%i' "$path")" != "$identity" ]; then
            if [ "$path" = "$PRODUCTION_CHECKOUT" ]; then continue; fi
            echo "ERROR: Bootstrap staging path changed: $path" >&2
            return 1
        fi
        if [ "$path" = "$PRODUCTION_CHECKOUT" ]; then
            git_state="$(bootstrap_external git -C "$path" status --porcelain --untracked-files=all --ignored)" || return 1
            head="$(bootstrap_external git -C "$path" rev-parse HEAD)" || return 1
            recorded=$(cat "$BOOTSTRAP_STATE/head") || return 1
            if [[ -n "$git_state" || -z "$head" || "$head" != "$recorded" ]]; then
                echo "ERROR: Bootstrap checkout has changes: $path" >&2
                return 1
            fi
            # Withdraw the proven checkout before removing anything underneath it.
            mv --no-clobber -T "$path" "$staging" || return 1
            [ ! -e "$path" ] || return 1
            path="$staging"
        fi
        rm -rf --one-file-system -- "$path" || return 1
        sync -f "$(dirname "$path")" || return 1
    done
}

# Move the verified bootstrap journal into private history after reconciliation.
# Args: none. The caller holds host maintenance.
# Stdout: none.
# Returns: zero once the archive is synced, nonzero on verification or I/O failure.
bootstrap_archive() {
    local archive
    bootstrap_safe_state || return 1
    archive="$(mktemp -d "${BOOTSTRAP_STATE}.history.XXXXXXXX")" || return 1
    mv -T "$BOOTSTRAP_STATE" "$archive" || return 1
    sync -f "$archive"
}

# Retire the saved settings only after observing a committed installation.
# Args: none. The caller holds the host maintenance lease.
# Stdout: none.
# Returns: zero after durable removal or when no settings exist, nonzero on I/O failure.
bootstrap_finish_settings() {
    local mode
    if [[ -e "$PENDING_SETTINGS" || -L "$PENDING_SETTINGS" ]]; then
        bootstrap_read_settings "$PENDING_SETTINGS"
        if [[ -e "$TUNING_RECORD" || -L "$TUNING_RECORD" ]]; then
            bootstrap_check_settings_directory "${TUNING_RECORD%/*}"
            mode=$(stat -c '%a' -- "$TUNING_RECORD") || return 1
            [[ -f "$TUNING_RECORD" && ! -L "$TUNING_RECORD" && -O "$TUNING_RECORD" &&
               $(stat -c '%h' -- "$TUNING_RECORD") == 1 ]] && (( (8#$mode & 077) == 0 )) ||
                bootstrap_input_error "Retained tuning has unexpected ownership or permissions."
            rm -- "$TUNING_RECORD" && sync -f "${TUNING_RECORD%/*}" || return 1
        fi
        rm -- "$PENDING_SETTINGS" || return 1
        sync -f "${PENDING_SETTINGS%/*}" || return 1
    fi
}

# Reconcile an interrupted bootstrap under the host maintenance lease.
# Args: none. The saved receipt identifies the checkout, packages and external checkpoint.
# Stdout: the recovery runner's operator report. Diagnostics also go to stderr.
# Returns: zero for verified recovery or an observed commit. Unresolved state remains pending.
bootstrap_recover() {
    if [ -f "$RECOVERY_RUNNER" ]; then
        local args=(recover)
        if [ "$ACCEPT_PACKAGES" -eq 1 ]; then args+=(--accept-package-changes); fi
        command python3 -I "$RECOVERY_RUNNER" "${args[@]}" || return $?
    fi
    if [ -e "$BOOTSTRAP_STATE" ]; then
        bootstrap_safe_state || return 1
        if [ -f "$BOOTSTRAP_STATE/completed" ] || {
            [ -f "$RECOVERY_RUNNER" ] &&
            command python3 -I "$RECOVERY_RUNNER" bootstrap-committed "$(stat -c '%d:%i' "$BOOTSTRAP_STATE")";
        }; then
            bootstrap_finish_settings && bootstrap_archive
            return $?
        fi
        bootstrap_checkout_restore || return 1
        if [ -f "$BOOTSTRAP_STATE/checkpoint" ]; then
            echo "Exact host recovery requires external checkpoint $(cat "$BOOTSTRAP_STATE/checkpoint")." >&2
            return 1
        fi
        bootstrap_packages_restored || return 1
        bootstrap_archive || return 1
    fi
}

# Recover failed bootstrap work while preserving the original status for the operator.
# Args: none. Read the incoming EXIT trap status before running cleanup.
# Stdout: the recovery report, if attempted. Pending recovery goes to stderr.
# Returns: exits with the original status even when recovery needs another attempt.
bootstrap_exit() {
    local result=$?
    trap - EXIT
    if [ "$result" -ne 0 ] && [ -d "$BOOTSTRAP_STATE" ]; then
        if ! bootstrap_recover; then
            echo "ERROR: Bootstrap recovery is pending at $BOOTSTRAP_STATE. Run install.sh --recover." >&2
        fi
    fi
    exit "$result"
}

# Keep the lease in the waiting shell, beyond the lifetime of the outer bootstrap.
# Args: a package or checkout command followed by its arguments.
# Stdout: command output unchanged.
# Returns: the command's exit status after the waiting subshell releases its lease copy.
bootstrap_child() (
    local result=0
    bootstrap_external "$@" || result=$?
    exit "$result"
)

# Collect missing input and review it before bootstrap or provisioning changes the host.
# Args: none. PRIMARY_PHP may already be selected by a file, flag or saved settings.
# Stdout: the selected public PHP series. Prompts use the controlling terminal.
# Returns: zero for a confirmed selection, 130 for cancellation, 2 for invalid input.
bootstrap_confirm() {
    local answer
    printf 'Selected PHP (primary first): %s\n' "$PRIMARY_PHP"
    if [[ -n "$DATABASE" ]]; then
        local installed
        if command -v mariadbd >/dev/null; then
            installed=$(bootstrap_external mariadbd --no-defaults --version) ||
                bootstrap_input_error "Cannot verify installed MariaDB."
            [[ "$installed" == *"Ver ${DATABASE#*:}."*MariaDB* ]] ||
                bootstrap_input_error "Selected series conflicts with installed database."
        elif command -v mysqld >/dev/null || [[ -d /var/lib/mysql/mysql ]] ||
            [[ "${VERSION_ID:-}:$DATABASE" != 24.04:mariadb:10.11 && "${VERSION_ID:-}:$DATABASE" != 22.04:mariadb:10.6 ]]; then
            bootstrap_input_error "Cannot verify a compatible database on this host."
        fi
        printf 'Selected database: %s\n' "$DATABASE"
    fi
    if [[ -n "$CHECKPOINT" ]]; then printf 'Checkpoint: %s\n' "$CHECKPOINT"; fi
    if [[ "$NON_INTERACTIVE" == 0 && "$DRY_RUN" == 0 ]]; then
        IFS= read -r -p 'Prepare packages, deploy LeanStack and apply host tuning? [y/N] ' answer </dev/tty &&
            [[ "$answer" == [yY] || "$answer" == [yY][eE][sS] ]] || return 130
    fi
}

if [ "$DRY_RUN" -eq 0 ]; then
    if [ -n "${LEANSTACK_ROOT:-}" ] && [ "$LEANSTACK_ROOT" != "/" ]; then
        echo "ERROR: Offline roots require installer.provision --root; bootstrap targets the live host." >&2
        exit 1
    fi
    bootstrap_maintenance_acquire || exit $?
    bootstrap_check_settings_directory "${PENDING_SETTINGS%/*}"
    if [[ -d "${PENDING_SETTINGS%/*}" ]]; then
        parent_mode=$(stat -c '%a' -- "${PENDING_SETTINGS%/*}")
        (( (8#$parent_mode & 022) == 0 )) || bootstrap_input_error "Installer state directory permits other writers."
    fi
    if [ "$RECOVER" -eq 1 ]; then
        bootstrap_recover
        exit $?
    fi
    if [[ ! -e "$PENDING_SETTINGS" && ( -e "$TUNING_RECORD" || -L "$TUNING_RECORD" ) ]]; then
        bootstrap_input_error "Retained tuning has no matching bootstrap settings. Review the installer state."
    fi
    if [ -e "$BOOTSTRAP_STATE" ] || [ -L "$BOOTSTRAP_STATE" ]; then
        echo "ERROR: Bootstrap recovery is pending. Run install.sh --recover." >&2
        exit 1
    fi
    if [ -f "$RECOVERY_RUNNER" ]; then
        command python3 -I "$RECOVERY_RUNNER" check || exit $?
    fi
    unset LEANSTACK_INSTALL_OPERATION
    trap bootstrap_exit EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    unset LEANSTACK_INSTALL_CHECKPOINT
    shopt -s expand_aliases
    for bootstrap_command in apt-get dpkg dpkg-query curl git rm find mkdir chmod; do
        binding="$bootstrap_command=bootstrap_external $bootstrap_command"
        alias "$binding"
    done
    unset binding bootstrap_command
fi

if (( NON_INTERACTIVE )); then
    bootstrap_plan || exit $?
else
    bootstrap_plan </dev/tty || exit $?
fi
bootstrap_confirm || exit $?
if [[ "$DRY_RUN" == 0 ]]; then
    bootstrap_begin || exit 1
    if [[ ! -e "$PENDING_SETTINGS" ]]; then
        # Publish a complete policy before recording or changing package state.
        pending=$(mktemp -- "${PENDING_SETTINGS}.XXXXXXXX")
        bootstrap_print_settings > "$pending" && sync -f "$pending" &&
            mv -T -- "$pending" "$PENDING_SETTINGS" && sync -f "${PENDING_SETTINGS%/*}" || exit 1
    fi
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
        bootstrap_checkpoint || exit 1
        bootstrap_packages_before || exit 1
        echo "Installing missing bootstrap prerequisites: ${MISSING_PKGS[*]}"
        if bootstrap_child apt-get update -qq -o Acquire::Retries=3 -o APT::Update::Error-Mode=any; then
            :
        else
            result=$?
            echo "ERROR: Bootstrap APT metadata refresh failed (exit $result). Existing repositories were preserved." >&2
            exit "$result"
        fi
        if bootstrap_child apt-get install -y -qq "${MISSING_PKGS[@]}"; then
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
PAYLOAD="$INSTALL_DIR"
if [ -f "${INSTALL_DIR}/installer/tui.py" ]; then
    echo "Using selected payload at ${INSTALL_DIR}; existing checkout is unchanged."
elif [ "$DRY_RUN" -eq 1 ]; then
    echo "ERROR: Dry-run requires an existing local payload; no source was fetched." >&2
    exit 1
else
    if [ -e "$INSTALL_DIR" ] || [ -L "$INSTALL_DIR" ]; then
        echo "ERROR: Install target contains an incomplete or unrelated payload. Existing files were preserved: $INSTALL_DIR" >&2
        exit 1
    fi
    bootstrap_checkpoint || exit 1
    mkdir -p "$(dirname "$INSTALL_DIR")"
    bootstrap_begin || exit 1
    PAYLOAD="$(mktemp -d "$(dirname "$INSTALL_DIR")/.leanstack-install.XXXXXXXX")"
    printf '%s\n' "$PAYLOAD" "$(stat -c '%d:%i' "$PAYLOAD")" > "$BOOTSTRAP_STATE/checkout"
    sync -f "$BOOTSTRAP_STATE"
    if bootstrap_child git clone --depth 1 "$DEFAULT_REPO_URL" "$PAYLOAD" 2>/dev/null; then
        :
    else
        result=$?
        echo "ERROR: Bootstrap payload clone failed (exit $result)." >&2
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
    if not stat.S_ISREG((root / "core/lib/install_recovery.py").lstat().st_mode):
        raise ValueError("installer recovery helper is not a regular file")
    names = ("tui.py", "provision.py", "probe.py", "telemetry.py", "install_scope.py")
    # Older installer payloads used a namespace package. Check the entry file whenever supplied.
    marker = root / "installer/__init__.py"
    if marker.exists() or marker.is_symlink():
        names += ("__init__.py",)
    for name in names:
        relative = Path("installer") / name
        if not stat.S_ISREG((root / relative).lstat().st_mode):
            raise ValueError("installer source is not a regular file")
except Exception as error:
    print("ERROR: Required bootstrap payload validation failed (" + type(error).__name__ + ").", file=sys.stderr)
    raise SystemExit(1)
' "$PAYLOAD"; then
    exit 1
fi
if [ "$PAYLOAD" != "$INSTALL_DIR" ]; then
    head=$(git -C "$PAYLOAD" rev-parse HEAD)
    [[ -n "$head" ]] || exit 1
    printf '%s\n' "$head" > "$BOOTSTRAP_STATE/head"
    sync -f "$BOOTSTRAP_STATE"
    mv --no-clobber -T "$PAYLOAD" "$INSTALL_DIR"
    [ ! -e "$PAYLOAD" ] || exit 1
    sync -f "$(dirname "$INSTALL_DIR")"
fi
if [ "$DRY_RUN" -eq 0 ]; then
    echo "Bootstrap prerequisites and selected source payload verified."
fi

# 5. Launch Interactive Antigravity-Style TUI Engine
if [ -f "${INSTALL_DIR}/installer/tui.py" ]; then
    if [ "$DRY_RUN" -eq 0 ]; then bootstrap_checkpoint || exit 1; fi
    if [ "$DRY_RUN" -eq 0 ] && [ -d "$BOOTSTRAP_STATE" ]; then
        LEANSTACK_BOOTSTRAP_ID="$(stat -c '%d:%i' "$BOOTSTRAP_STATE")"
        export LEANSTACK_BOOTSTRAP_ID
    else
        unset LEANSTACK_BOOTSTRAP_ID
    fi
    echo -e "${GREEN}🚀 Initializing LeanStack Hardware Prober & Installer TUI...${NC}\n"
    TUI_ARGS=()
    if [[ -n "$DATABASE" ]]; then TUI_ARGS+=("--database=$DATABASE"); fi
    if [[ -f "$PENDING_SETTINGS" ]]; then TUI_ARGS+=(--retain-tuning); fi
    TUI_ARGS+=(--php "$PRIMARY_PHP" --non-interactive)
    if (( DRY_RUN )); then TUI_ARGS+=(--dry-run); fi
    command python3 -B "${INSTALL_DIR}/installer/tui.py" "${TUI_ARGS[@]}"
    if [ "$DRY_RUN" -eq 0 ] && [ -d "$BOOTSTRAP_STATE" ]; then
        : > "$BOOTSTRAP_STATE/completed"
        sync -f "$BOOTSTRAP_STATE"
        bootstrap_finish_settings
        bootstrap_archive
    fi
else
    echo -e "${RED}❌ Fatal: Installer entrypoint (${INSTALL_DIR}/installer/tui.py) not found.${NC}" >&2
    exit 1
fi
