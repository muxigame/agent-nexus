#!/usr/bin/env bash
# Release smoke fixtures use separate Unix sessions to own the complete process group.
smoke_start_group() {
    set +m  # do not let bash create a process group before setsid
    setsid "$@" &
    SMOKE_PROCESS_GROUP=$!
    local tries
    # The parent must not report success until the child's own group exists.
    # In particular, early fixture errors must not race with setsid at cleanup.
    for tries in {1..100}; do
        kill -0 -- "-$SMOKE_PROCESS_GROUP" 2>/dev/null && return 0
        kill -0 "$SMOKE_PROCESS_GROUP" 2>/dev/null || return 1
        sleep 0.02
    done
    return 1
}

smoke_stop_group() {
    local group="${SMOKE_PROCESS_GROUP:-}" tries
    [[ "$group" =~ ^[1-9][0-9]*$ ]] || return 0
    # Signal our fresh session, not an executable name, service port or unrelated PID.
    if kill -0 -- "-$group" 2>/dev/null; then
        kill -TERM -- "-$group" 2>/dev/null || true
        for tries in {1..30}; do
            kill -0 -- "-$group" 2>/dev/null || break
            sleep 0.1
        done
        kill -KILL -- "-$group" 2>/dev/null || true
    elif [[ "$(ps -o ppid= -p "$group" | tr -d ' ')" == "$BASHPID" ]]; then
        # A startup interrupted before setsid: this is still our direct child.
        kill -KILL "$group" 2>/dev/null || true
    fi
    wait "$group" 2>/dev/null || true
    SMOKE_PROCESS_GROUP=
}
