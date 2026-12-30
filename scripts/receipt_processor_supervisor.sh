#!/bin/bash
# receipt_processor_supervisor.sh — Auto-restart supervisor for receipt_processor.sh
#
# Monitors receipt_processor.sh and restarts it after crashes.
# Uses exponential backoff (BACKOFF_INIT→BACKOFF_MAX) to avoid tight loops on
# persistent failures. Resets backoff after the receipt processor runs longer
# than BACKOFF_STABLE seconds. Enforces singleton so only one supervisor runs
# per VNX session.
#
# Usage:
#   bash scripts/receipt_processor_supervisor.sh          # continuous loop
#   bash scripts/receipt_processor_supervisor.sh --once   # start once, no restart (testing)
#   bash scripts/receipt_processor_supervisor.sh status   # check if supervisor is running

set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/lib/vnx_paths.sh"
source "$SCRIPT_DIR/lib/process_lifecycle.sh"

# Respect PAUSED marker: refuse to start while VNX is paused.
# VNX_RESUME_IN_PROGRESS=1 bypass is set by cmd_resume in scripts/commands/resume.sh
# so that the resume flow can verify daemon readiness BEFORE removing the PAUSED
# marker (audit-integrity ordering; see PR #611).
if [ "${VNX_RESUME_IN_PROGRESS:-0}" != "1" ] && [ -f "${VNX_STATE_DIR}/PAUSED" ]; then
  echo "[receipt_processor_supervisor] PAUSED marker present at ${VNX_STATE_DIR}/PAUSED — refusing to start. Run 'vnx resume' to clear." >&2
  exit 0
fi

VNX_DIR="$VNX_HOME"
RECEIPT_PROCESSOR_SCRIPT="$SCRIPT_DIR/receipt_processor.sh"
SUPERVISOR_NAME="receipt_processor_supervisor"
# Singleton name passed to enforce_singleton in receipt_processor.sh.
# Must match the argument: enforce_singleton "receipt_processor.sh"
RECEIPT_PROCESSOR_SINGLETON_NAME="receipt_processor.sh"

LOG_FILE="$VNX_LOGS_DIR/receipt_processor_supervisor.log"
PID_FILE="$VNX_PIDS_DIR/${SUPERVISOR_NAME}.pid"
# Singleton-managed PID/lock artifacts (named after the singleton key).
RECEIPT_PROCESSOR_PID_FILE="$VNX_PIDS_DIR/${RECEIPT_PROCESSOR_SINGLETON_NAME}.pid"
RECEIPT_PROCESSOR_LOCK_DIR="$VNX_LOCKS_DIR/${RECEIPT_PROCESSOR_SINGLETON_NAME}.lock"
# Script-internal PID file written directly by receipt_processor.sh.
RECEIPT_PROCESSOR_APP_PID_FILE="$VNX_PIDS_DIR/receipt_processor.pid"

# Backoff configuration (seconds)
BACKOFF_INIT="${VNX_SUPERVISOR_BACKOFF_INIT:-2}"
BACKOFF_MAX="${VNX_SUPERVISOR_BACKOFF_MAX:-60}"
BACKOFF_STABLE="${VNX_SUPERVISOR_BACKOFF_STABLE:-60}"
# Helpers of a hard-killed processor keep its lock a few seconds; a supervisor without launchd must outlast that.
HELD_STARTS_LIMIT=5

# Parse arguments
ONCE_MODE=0
for arg in "$@"; do
    case "$arg" in
        --once) ONCE_MODE=1 ;;
        status)
            if [ -f "$PID_FILE" ]; then
                pid=$(cat "$PID_FILE" 2>/dev/null || echo "")
                if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
                    echo "receipt_processor_supervisor: running (PID: $pid)"
                    exit 0
                fi
            fi
            echo "receipt_processor_supervisor: not running"
            exit 1
            ;;
    esac
done

# ---

mkdir -p "$(dirname "$LOG_FILE")" "$VNX_PIDS_DIR" "$VNX_LOCKS_DIR"

# OI-2903: keep at most one old copy. A log above VNX_SUPERVISOR_LOG_MAX_MB
# (default 50) is renamed to <log>.1, replacing an older .1.
_rotate_supervisor_log() {
    local file="$1" max_mb="${VNX_SUPERVISOR_LOG_MAX_MB:-50}" size
    case "$max_mb" in ''|*[!0-9]*) max_mb=50 ;; esac
    [ -f "$file" ] || return 0
    size=$(wc -c < "$file" 2>/dev/null | tr -d '[:space:]')
    case "$size" in ''|*[!0-9]*) size=0 ;; esac
    if [ "$size" -gt $(( max_mb * 1024 * 1024 )) ]; then
        mv -f "$file" "$file.1"
    fi
}
_rotate_supervisor_log "$LOG_FILE"
exec >> "$LOG_FILE" 2>&1

_log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

# Singleton enforcement — save/restore SCRIPT_DIR since singleton_enforcer
# sources lib/process_lifecycle.sh which clobbers SCRIPT_DIR.
_SUP_SCRIPT_DIR="$SCRIPT_DIR"
source "$VNX_DIR/scripts/singleton_enforcer.sh"
SCRIPT_DIR="$_SUP_SCRIPT_DIR"
unset _SUP_SCRIPT_DIR
enforce_singleton "$SUPERVISOR_NAME" "$LOG_FILE" "$SCRIPT_DIR/receipt_processor_supervisor.sh"
# singleton_enforcer sets EXIT+INT+TERM traps — override INT/TERM for child cleanup.

_RECEIPT_PROCESSOR_PID=""
_STOP=0

_cleanup() {
    _STOP=1
    if [ -n "$_RECEIPT_PROCESSOR_PID" ] && kill -0 "$_RECEIPT_PROCESSOR_PID" 2>/dev/null; then
        _log "Stopping receipt_processor child (PID: $_RECEIPT_PROCESSOR_PID)..."
        kill -TERM "$_RECEIPT_PROCESSOR_PID" 2>/dev/null || true
        local waited=0
        while kill -0 "$_RECEIPT_PROCESSOR_PID" 2>/dev/null && [ "$waited" -lt 10 ]; do
            sleep 1
            waited=$((waited + 1))
        done
        if kill -0 "$_RECEIPT_PROCESSOR_PID" 2>/dev/null; then
            _log "Receipt processor did not stop in 10s — sending SIGKILL"
            kill -KILL "$_RECEIPT_PROCESSOR_PID" 2>/dev/null || true
        fi
        _log "Receipt processor child stopped"
    fi
    rm -f "$PID_FILE"
    # EXIT trap from singleton_enforcer runs on exit and removes lock files.
    # 128+signal, never 0: launchd (KeepAlive.SuccessfulExit=false) must start the job again (OI-3811).
    exit "$1"
}
trap '_cleanup 130' INT
trap '_cleanup 143' TERM

# Write supervisor PID file.
echo $$ > "$PID_FILE"

_clear_stale_receipt_processor_lock() {
    local stale_pid=""

    if [ -f "$RECEIPT_PROCESSOR_LOCK_DIR/pid" ]; then
        stale_pid=$(cat "$RECEIPT_PROCESSOR_LOCK_DIR/pid" 2>/dev/null || echo "")
        if [ -n "$stale_pid" ] && ! kill -0 "$stale_pid" 2>/dev/null; then
            _log "Clearing stale receipt_processor lock (dead PID: $stale_pid)"
            rm -rf "$RECEIPT_PROCESSOR_LOCK_DIR"
        fi
    fi

    if [ -f "$RECEIPT_PROCESSOR_PID_FILE" ]; then
        stale_pid=$(cat "$RECEIPT_PROCESSOR_PID_FILE" 2>/dev/null || echo "")
        if [ -n "$stale_pid" ] && ! kill -0 "$stale_pid" 2>/dev/null; then
            _log "Clearing stale receipt_processor singleton PID file (dead PID: $stale_pid)"
            rm -f "$RECEIPT_PROCESSOR_PID_FILE" "${RECEIPT_PROCESSOR_PID_FILE}.fingerprint"
        fi
    fi

    if [ -f "$RECEIPT_PROCESSOR_APP_PID_FILE" ]; then
        stale_pid=$(cat "$RECEIPT_PROCESSOR_APP_PID_FILE" 2>/dev/null || echo "")
        if [ -n "$stale_pid" ] && ! kill -0 "$stale_pid" 2>/dev/null; then
            _log "Clearing stale receipt_processor app PID file (dead PID: $stale_pid)"
            rm -f "$RECEIPT_PROCESSOR_APP_PID_FILE"
        fi
    fi
}

# flock -E 75 means held. Any other failure counts as free: the processor itself then fails loudly.
_processor_lock_held() {
    local rc=0
    flock -n -x -E 75 "$RECEIPT_PROCESSOR_LOCK_DIR" true || rc=$?
    [ "$rc" -ne 75 ] || return 0
    [ "$rc" -eq 0 ] || _log "flock on $RECEIPT_PROCESSOR_LOCK_DIR failed (rc=$rc) — counting it as free"
    return 1
}

_log_processor_held() {
    local pid
    pid="$(cat "$RECEIPT_PROCESSOR_PID_FILE" 2>/dev/null)" || pid=""
    _log "Another process holds the receipt_processor lock (PID: ${pid:-unknown}) — $1"
}

_backoff_sleep() {
    sleep "$backoff"

    # Exponential backoff, capped at max.
    backoff=$((backoff * 2))
    if [ "$backoff" -gt "$BACKOFF_MAX" ]; then
        backoff=$BACKOFF_MAX
    fi
}

_log "Receipt processor supervisor started (PID: $$)"
_log "Watching: $RECEIPT_PROCESSOR_SCRIPT"
_log "Backoff config: init=${BACKOFF_INIT}s max=${BACKOFF_MAX}s stable=${BACKOFF_STABLE}s"

if [ ! -f "$RECEIPT_PROCESSOR_SCRIPT" ]; then
    _log "FATAL: Receipt processor script not found: $RECEIPT_PROCESSOR_SCRIPT"
    exit 1
fi

# Non-zero exit: launchd starts the job again, so it takes over when the other processor ends.
if _processor_lock_held; then
    _log_processor_held "exiting"
    exit 75
fi

# Main restart loop
held_starts=0
backoff=$BACKOFF_INIT
restart_count=0

while [ "$_STOP" = "0" ]; do
    _clear_stale_receipt_processor_lock

    if _processor_lock_held; then
        held_starts=$((held_starts + 1))
        _log_processor_held "not starting (${held_starts}/${HELD_STARTS_LIMIT})"
        [ "$held_starts" -lt "$HELD_STARTS_LIMIT" ] || exit 75
        _backoff_sleep
        continue
    fi
    held_starts=0

    _log "Starting receipt_processor (attempt #$((restart_count + 1)), backoff=${backoff}s on next crash)"
    start_ts=$(date +%s)

    bash "$RECEIPT_PROCESSOR_SCRIPT" &
    _RECEIPT_PROCESSOR_PID=$!
    _log "Receipt processor running (PID: $_RECEIPT_PROCESSOR_PID)"

    set +e
    wait "$_RECEIPT_PROCESSOR_PID"
    exit_code=$?
    set -e
    _RECEIPT_PROCESSOR_PID=""

    # Trap may have set _STOP=1 and called exit; reaching here means natural exit.
    [ "$_STOP" = "1" ] && break

    end_ts=$(date +%s)
    runtime=$((end_ts - start_ts))
    _log "Receipt processor exited (rc=$exit_code, runtime=${runtime}s)"

    if [ "$ONCE_MODE" = "1" ]; then
        _log "Once mode — not restarting (rc=$exit_code)"
        rm -f "$PID_FILE"
        exit "$exit_code"
    fi

    # Reset backoff if the receipt processor ran long enough to be considered stable.
    if [ "$runtime" -ge "$BACKOFF_STABLE" ]; then
        _log "Receipt processor was stable (${runtime}s ≥ ${BACKOFF_STABLE}s) — resetting backoff"
        backoff=$BACKOFF_INIT
        restart_count=0
    fi

    restart_count=$((restart_count + 1))
    _log "Restarting receipt_processor in ${backoff}s (restart #${restart_count})..."
    _backoff_sleep
done

rm -f "$PID_FILE"
_log "Receipt processor supervisor exiting"
