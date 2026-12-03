#!/usr/bin/env bash
set -euo pipefail

PATH="/usr/local/bin:/usr/bin:/bin:/opt/conda/bin${PATH:+:$PATH}"
export PATH
login_path="$(bash -lc 'printf "%s" "$PATH"' 2>/dev/null || true)"
PATH="${PATH}${login_path:+:$login_path}"

KEEPALIVE_SRC="${KEEPALIVE_SRC:-/mnt/shared/_dsw_watchdog/dsw_cpu_keepalive.py}"
KEEPALIVE_DST="${KEEPALIVE_DST:-/root/dsw_cpu_keepalive.py}"
KEEPALIVE_LOG="${KEEPALIVE_LOG:-/root/dsw_cpu_keepalive.log}"
KEEPALIVE_BOOT_LOG="${KEEPALIVE_BOOT_LOG:-/root/ensure_keepalive.log}"
KEEPALIVE_SESSION="${KEEPALIVE_SESSION:-cpu_keepalive}"
KEEPALIVE_HEARTBEAT="${KEEPALIVE_HEARTBEAT:-60}"
KEEPALIVE_WAIT_SECONDS="${KEEPALIVE_WAIT_SECONDS:-30}"
KEEPALIVE_VERIFY_SECONDS="${KEEPALIVE_VERIFY_SECONDS:-5}"
KEEPALIVE_PYTHON="${KEEPALIVE_PYTHON:-}"
KEEPALIVE_DISABLE_TMUX="${KEEPALIVE_DISABLE_TMUX:-0}"

boot_log() {
    printf '%s [ensure_keepalive] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" \
        >>"$KEEPALIVE_BOOT_LOG"
}

fail() {
    printf '[ensure_keepalive] %s\n' "$1" >&2
    boot_log "$1" || true
    exit 1
}

for seconds in "$KEEPALIVE_WAIT_SECONDS" "$KEEPALIVE_VERIFY_SECONDS"; do
    [[ "$seconds" =~ ^[0-9]+$ ]] || fail "wait and verification seconds must be nonnegative integers"
done

deadline=$((SECONDS + 10#$KEEPALIVE_WAIT_SECONDS))
while [[ ! -f "$KEEPALIVE_SRC" ]] && (( SECONDS < deadline )); do
    sleep 1
done
if [[ ! -f "$KEEPALIVE_SRC" && ! -f "$KEEPALIVE_DST" ]]; then
    fail "keepalive source and local copy are missing"
fi

PYTHON_BIN="$KEEPALIVE_PYTHON"
if [[ -z "$PYTHON_BIN" ]]; then
    if [[ -x /usr/local/bin/python3 ]]; then
        PYTHON_BIN=/usr/local/bin/python3
    else
        PYTHON_BIN="$(command -v python3)" || fail "python3 is unavailable"
    fi
fi

# Hold a lock on the inherited descriptor across copy, liveness check, and launch.
exec 9>>"${KEEPALIVE_DST}.ensure-keepalive.lock" || fail "could not open the launcher lock"
"$PYTHON_BIN" -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)' || fail "could not lock the launcher"

copy_temp=""
trap 'if [[ -n "$copy_temp" ]]; then rm -f -- "$copy_temp"; fi' EXIT
if [[ -f "$KEEPALIVE_SRC" ]] && ! cmp -s -- "$KEEPALIVE_SRC" "$KEEPALIVE_DST"; then
    copy_temp="$(mktemp "${KEEPALIVE_DST}.XXXXXX")" || fail "could not stage the keepalive script"
    if ! cp -- "$KEEPALIVE_SRC" "$copy_temp" || ! chmod 0755 "$copy_temp" ||
            ! mv -f -- "$copy_temp" "$KEEPALIVE_DST"; then
        fail "could not update the local keepalive script"
    fi
    copy_temp=""
fi
[[ -f "$KEEPALIVE_DST" ]] || fail "keepalive source and local copy are missing"

alive() {
    "$PYTHON_BIN" "$KEEPALIVE_DST" status --json 9>&- 2>/dev/null |
        "$PYTHON_BIN" -c 'import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
sys.exit(0 if isinstance(data, dict) and data.get("daemon_alive") is True else 1)' 9>&-
}

if alive; then
    boot_log "already alive"
    exit 0
fi

serve=("$PYTHON_BIN" -u "$KEEPALIVE_DST" serve --heartbeat-seconds "$KEEPALIVE_HEARTBEAT")

start_tmux() {
    local target="=$KEEPALIVE_SESSION" gate="ensure_keepalive_$$" log_path
    # pipe-pane passes its command to a shell. Escape single quotes in the log path.
    log_path="'${KEEPALIVE_LOG//\'/\'\\\'\'}'"
    if tmux has-session -t "$target" 2>/dev/null; then
        if alive; then
            return 0
        fi
        tmux kill-session -t "$target" || return 1
    fi
    # Gate the pane command so that logging is ready before the daemon can start.
    tmux new-session -d -s "$KEEPALIVE_SESSION" \
        bash -c 'tmux wait-for "$1" && shift && exec "$@"' bash "$gate" "${serve[@]}" ||
        return 1
    if tmux pipe-pane -t "$target" "cat >> $log_path" && tmux wait-for -S "$gate"; then
        return 0
    fi
    if alive; then
        return 0
    fi
    tmux kill-session -t "$target" 2>/dev/null || true
    return 1
}

if [[ "$KEEPALIVE_DISABLE_TMUX" == 1 ]] || ! command -v tmux >/dev/null 2>&1 ||
        ! start_tmux 9>&-; then
    if ! alive; then
        detach=(nohup)
        if command -v setsid >/dev/null 2>&1; then
            detach=(setsid nohup)
        fi
        "${detach[@]}" "${serve[@]}" >>"$KEEPALIVE_LOG" 2>&1 </dev/null 9>&- &
    fi
fi

deadline=$((SECONDS + 10#$KEEPALIVE_VERIFY_SECONDS))
until alive; do
    if (( SECONDS >= deadline )); then
        fail "keepalive did not become healthy"
    fi
    sleep 0.5
done
boot_log "keepalive is alive"
