#!/bin/bash
# Source this file. Known nested control commands inherit the acquired FD.
# Use leanstack_maintenance_external for every unrelated/long-lived command.

_LEANSTACK_MAINTENANCE_HELPER="${BASH_SOURCE[0]%/*}/maintenance.py"

leanstack_maintenance_acquire() {
    local wait_seconds="${1:-0}" path fd incoming="${LEANSTACK_MAINTENANCE_FD-}" result
    if [[ -n "${_LEANSTACK_MAINTENANCE_OWNED_FD-}" ]]; then
        LEANSTACK_MAINTENANCE_RESULT='{"status":"error","error":"Maintenance scope already acquired"}'
        return 1
    fi
    if ! path=$(python3 "$_LEANSTACK_MAINTENANCE_HELPER" prepare); then
        LEANSTACK_MAINTENANCE_RESULT="$path"
        return 1
    fi
    if [[ -v LEANSTACK_MAINTENANCE_FD ]]; then
        if [[ ! "$incoming" =~ ^[0-9]{1,9}$ ]] || (( 10#$incoming < 3 )); then
            LEANSTACK_MAINTENANCE_RESULT='{"status":"error","error":"Invalid maintenance descriptor"}'
            return 1
        fi
        if ! exec {fd}>&"$incoming"; then
            LEANSTACK_MAINTENANCE_RESULT='{"status":"error","error":"Closed maintenance descriptor"}'
            return 1
        fi
    else
        if ! exec {fd}>>"$path"; then
            LEANSTACK_MAINTENANCE_RESULT='{"status":"error","error":"Cannot open maintenance lock"}'
            return 1
        fi
    fi
    if LEANSTACK_MAINTENANCE_RESULT=$(python3 "$_LEANSTACK_MAINTENANCE_HELPER" acquire-fd "$fd" "$wait_seconds"); then
        if [[ -v LEANSTACK_MAINTENANCE_FD ]]; then
            exec {incoming}>&-
        fi
        _LEANSTACK_MAINTENANCE_OWNED_FD="$fd"
        export LEANSTACK_MAINTENANCE_FD="$fd"
        return 0
    else
        result=$?
        exec {fd}>&-
        return "$result"
    fi
}

leanstack_maintenance_release() {
    if [[ -n "${_LEANSTACK_MAINTENANCE_OWNED_FD-}" ]]; then
        exec {_LEANSTACK_MAINTENANCE_OWNED_FD}>&-
        unset _LEANSTACK_MAINTENANCE_OWNED_FD LEANSTACK_MAINTENANCE_FD
        LEANSTACK_MAINTENANCE_RESULT='{"status":"released"}'
    fi
}

_leanstack_maintenance_exec() {
    # Called only inside the wrapper's one subshell, including background jobs.
    local fd="${_LEANSTACK_MAINTENANCE_OWNED_FD-}"
    if [[ -n "$fd" ]]; then
        exec {fd}>&-
    elif [[ -v LEANSTACK_MAINTENANCE_FD ]]; then
        printf '%s\n' 'Acquire maintenance scope before launching external commands' >&2
        return 1
    fi
    unset LEANSTACK_MAINTENANCE_FD _LEANSTACK_MAINTENANCE_OWNED_FD
    exec "$@"
}

leanstack_maintenance_external() {
    if [[ "${1-}" == --background ]]; then
        shift
        (_leanstack_maintenance_exec "$@") &
    else
        (_leanstack_maintenance_exec "$@")
    fi
}
