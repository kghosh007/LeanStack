#!/usr/bin/env bash
# Source this file, then check the VM identity before any integration mutation.

leanstack_require_disposable_host() {
    if [[ "$#" -ne 2 ]]; then
        printf '%s\n' 'REFUSED: provide expected VM and development-host machine IDs.' >&2
        return 1
    fi

    local expected="$1" origin="$2" actual marker
    local machine_id_file="/etc/machine-id"
    local marker_file="/etc/leanstack-integration-host"
    if [[ ! "$expected" =~ ^[0-9a-f]{32}$ || ! "$origin" =~ ^[0-9a-f]{32}$ ||
          "$expected" == 00000000000000000000000000000000 ||
          "$origin" == 00000000000000000000000000000000 ]]; then
        printf '%s\n' 'REFUSED: machine IDs must be nonzero lowercase 32-digit hex values.' >&2
        return 1
    fi
    if [[ "$expected" == "$origin" ]]; then
        printf '%s\n' 'REFUSED: expected VM identity belongs to the development host.' >&2
        return 1
    fi
    if [[ ! -f "$machine_id_file" || ! -r "$machine_id_file" || -L "$machine_id_file" ]]; then
        printf '%s\n' 'REFUSED: local machine identity is unavailable or not a regular file.' >&2
        return 1
    fi
    actual=$(< "$machine_id_file") || return 1
    if [[ "$actual" != "$expected" ]]; then
        printf '%s\n' 'REFUSED: local machine identity does not match the selected VM.' >&2
        return 1
    fi
    if [[ ! -f "$marker_file" || ! -r "$marker_file" || -L "$marker_file" ]]; then
        printf '%s\n' 'REFUSED: disposable-host marker is missing or not a regular file.' >&2
        return 1
    fi
    marker=$(< "$marker_file") || return 1
    if [[ "$marker" != "leanstack-disposable-v1:$expected" ]]; then
        printf '%s\n' 'REFUSED: disposable-host marker does not match the selected VM.' >&2
        return 1
    fi
    if ! command -v systemd-detect-virt >/dev/null 2>&1; then
        printf '%s\n' 'REFUSED: systemd-detect-virt is required.' >&2
        return 1
    fi
    if systemd-detect-virt --container --quiet; then
        printf '%s\n' 'REFUSED: containers are not disposable VM fixtures.' >&2
        return 1
    elif [[ "$?" -ne 1 ]]; then
        printf '%s\n' 'REFUSED: container detection failed.' >&2
        return 1
    fi
    if ! systemd-detect-virt --vm --quiet; then
        printf '%s\n' 'REFUSED: a detectable virtual machine is required.' >&2
        return 1
    fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    leanstack_require_disposable_host "$@"
fi
