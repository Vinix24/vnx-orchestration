# shellcheck shell=bash
# rp_dedup.sh - Report dedup and flood protection
# Sourced by scripts/receipt_processor.sh
# Requires: log() from rp_logging.sh, _spr_get_cutoff_seconds() from rp_time.sh,
#           _sha256() from main, $PROCESSED_HASHES, $RECEIPT_FILE, $FLOOD_LOCKFILE,
#           $FLOOD_LOCK_MAX_AGE, $FLOOD_THRESHOLD

# OI-1085: log-volume damping for the historical-report rescan. Every poll
# cycle formerly re-scanned the whole reports directory; before this damping each
# too-old report emitted one DEBUG line PER CYCLE — measured at 93% of the
# 4.3 GB receipt_processing.log that filled the disk on 2026-08-07. The
# information is preserved, the repetition is not: the first skip per report
# per process is logged with its age, later skips only bump a counter, and
# log_too_old_cycle_summary() emits one aggregate line per scan cycle.
# (Space-delimited memo instead of an associative array: macOS /bin/bash is
# 3.2 and has no `declare -A`. Dispatch-generated report names never contain
# spaces.)
_SPR_TOO_OLD_LOGGED=" "
_SPR_TOO_OLD_CYCLE_COUNT=0
# OI-2903: same damping for "Already processed" — logged once per report name
# per process instead of once per report per poll cycle.
_SPR_ALREADY_LOGGED=" "
_SPR_SCAN_ERRORS_LOGGED=" "

# Aggregate prefilter exclusions plus damped skips from other callers.
log_too_old_cycle_summary() {
    [ "${_SPR_TOO_OLD_CYCLE_COUNT:-0}" -gt 0 ] || return 0
    log "DEBUG" "Skipped ${_SPR_TOO_OLD_CYCLE_COUNT} too-old report(s) this cycle (prefilter exclusions and suppressed per-report repeats)"
    _SPR_TOO_OLD_CYCLE_COUNT=0
}

# OI-3100: one cutoff and one scan with the processor's resolved interpreter.
_spr_collect_poll_candidates() {
    local record key skipped=""
    _SPR_POLL_CANDIDATES=()
    _SPR_POLL_SCAN_ERRORS=0 _SPR_POLL_UNSCANNABLE=0
    if ! _SPR_POLL_CUTOFF=$(_spr_get_cutoff_seconds); then
        log "ERROR" "Report prefilter failed: cannot compute cutoff"
        return 1
    fi
    # NUL records preserve arbitrary filenames. The final count is a completion
    # marker: process-substitution failures must never look like an empty scan.
    while IFS= read -r -d '' record; do
        case "$record" in
            F*) _SPR_POLL_CANDIDATES+=("${record#F}") ;;
            C*) skipped="${record#C}" ;;
            D*|E*)
                _SPR_POLL_SCAN_ERRORS=$(( _SPR_POLL_SCAN_ERRORS + 1 ))
                [[ "$record" = D* ]] && _SPR_POLL_UNSCANNABLE=1
                key="${record%% *}"
                case "$_SPR_SCAN_ERRORS_LOGGED" in
                    *" $key "*) ;;
                    *) _SPR_SCAN_ERRORS_LOGGED+="$key "; log "ERROR" "Report scan skipped ${record#* } (further repeats counted)" ;;
                esac ;;
        esac
    done < <("$RP_PYTHON" - "$_SPR_POLL_CUTOFF" "$UNIFIED_REPORTS" "$HEADLESS_REPORTS" <<'PY'
import os, stat, sys

cutoff = int(sys.argv[1])
skipped = 0
for directory in sys.argv[2:]:
    try:
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            continue  # An absent directory contributes no files, like the old glob.
        with entries:
            entries = sorted(entries, key=lambda e: e.name)
    except OSError as exc:
        print(f"D{type(exc).__name__}:{os.fsencode(directory).hex()} {directory!r}: {type(exc).__name__}", end="\0", flush=True)
        continue
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".md"):
            continue
        try:
            info = entry.stat()
        except OSError as exc:
            print(f"E{type(exc).__name__}:{os.fsencode(entry.path).hex()} {entry.path!r}: {type(exc).__name__}", end="\0", flush=True)
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_mtime_ns < cutoff * 1_000_000_000:
            skipped += 1
        else:
            sys.stdout.buffer.write(b"F" + os.fsencode(entry.path) + b"\0")
sys.stdout.buffer.write(b"C" + str(skipped).encode("ascii") + b"\0")
PY
    )
    if ! [[ "$skipped" =~ ^[0-9]+$ ]]; then
        log "ERROR" "Report prefilter failed: incomplete directory scan; cycle aborted"
        return 1
    fi
    _SPR_TOO_OLD_CYCLE_COUNT=$(( _SPR_TOO_OLD_CYCLE_COUNT + skipped ))
}

# Check if report should be processed
should_process_report() {
    local report_file="$1"
    local report_name
    report_name=$(basename "$report_file")
    # <id>.attempt-<n>.md is a rotated report of an earlier attempt, never a new one.
    [[ "$report_name" =~ \.attempt-[1-9][0-9]*\.md$ ]] && return 1

    # PERMANENT FIX: Use file modification time, NOT filename timestamp
    # This prevents reports with old dispatch timestamps from being rejected
    # when they are actually created NOW
    local file_mtime
    file_mtime=$(stat -c %Y "$report_file" 2>/dev/null || stat -f %m "$report_file" 2>/dev/null)
    if [ -z "$file_mtime" ]; then
        log "ERROR" "Cannot get modification time for: $report_name"
        return 1
    fi

    local cutoff_seconds="${2:-}"
    [ -n "$cutoff_seconds" ] || cutoff_seconds=$(_spr_get_cutoff_seconds)

    if [ "$file_mtime" -lt "$cutoff_seconds" ]; then
        local age_minutes=$(( ($(date +%s) - file_mtime) / 60 ))
        case "$_SPR_TOO_OLD_LOGGED" in
            *" $report_name "*)
                _SPR_TOO_OLD_CYCLE_COUNT=$(( _SPR_TOO_OLD_CYCLE_COUNT + 1 ))
                ;;
            *)
                _SPR_TOO_OLD_LOGGED="${_SPR_TOO_OLD_LOGGED}${report_name} "
                log "DEBUG" "Report too old: $report_name (age: ${age_minutes}m) — first skip, further per-cycle repeats suppressed"
                ;;
        esac
        return 1
    fi

    local report_hash
    report_hash=$(_sha256 "$report_file")
    if grep -q "^$report_hash$" "$PROCESSED_HASHES" 2>/dev/null; then
        case "$_SPR_ALREADY_LOGGED" in
            *" $report_name "*) ;;
            *)
                _SPR_ALREADY_LOGGED="${_SPR_ALREADY_LOGGED}${report_name} "
                log "DEBUG" "Already processed: $report_name — first skip, further per-cycle repeats suppressed"
                ;;
        esac
        return 1
    fi

    # Only a report that will really be processed is "accepted" (OI-2903).
    log "DEBUG" "Report accepted: $report_name (age: $(( ($(date +%s) - file_mtime) / 60 ))m)"

    return 0  # Should process
}

# Check if receipt content already exists (deduplication)
is_duplicate_receipt() {
    local receipt_json="$1"

    # Extract key identifying fields from receipt
    local dispatch_id=$(echo "$receipt_json" | jq -r '.dispatch_id // empty')
    local terminal=$(echo "$receipt_json" | jq -r '.terminal // empty')
    local timestamp=$(echo "$receipt_json" | jq -r '.timestamp // empty')
    local event_type=$(echo "$receipt_json" | jq -r '.event_type // .event // empty')

    if [ -z "$dispatch_id" ] || [ -z "$terminal" ]; then
        log "DEBUG" "Cannot deduplicate: missing dispatch_id or terminal"
        return 1  # Cannot determine, allow write
    fi

    # Check if identical receipt already exists in last 100 lines
    # (Same dispatch_id + terminal + event_type within 10 seconds)
    if [ -f "$RECEIPT_FILE" ]; then
        local existing=""
        existing=$(tail -100 "$RECEIPT_FILE" | grep -F "\"dispatch_id\":\"$dispatch_id\"" | grep -F "\"terminal\":\"$terminal\"" | grep -F "\"event_type\":\"$event_type\"" || :)

        if [ -n "$existing" ]; then
            # Check timestamp proximity (within 10 seconds = duplicate)
            local existing_ts=$(echo "$existing" | tail -1 | jq -r '.timestamp // empty')

            if [ -n "$existing_ts" ] && [ -n "$timestamp" ]; then
                # Simple timestamp comparison (ISO format lexicographic comparison works for proximity)
                # If timestamps are very close (same minute), it's likely a duplicate
                local ts_minute="${timestamp:0:16}"  # YYYY-MM-DDTHH:MM
                local existing_minute="${existing_ts:0:16}"

                if [ "$ts_minute" = "$existing_minute" ]; then
                    log "WARN" "Duplicate receipt detected: dispatch_id=$dispatch_id, terminal=$terminal, event=$event_type"
                    return 0  # Is duplicate
                fi
            fi
        fi
    fi

    return 1  # Not duplicate
}

# Flood protection with circuit breaker
check_flood_protection() {
    local queue_size="$1"

    # Check if flood protection is active — auto-clear if lock is stale
    if [ -f "$FLOOD_LOCKFILE" ]; then
        local lock_age=$(( $(date +%s) - $(stat -c %Y "$FLOOD_LOCKFILE" 2>/dev/null || stat -f %m "$FLOOD_LOCKFILE" 2>/dev/null || echo "0") ))
        if [ "$lock_age" -ge "$FLOOD_LOCK_MAX_AGE" ]; then
            log "INFO" "Flood lock expired after ${lock_age}s (max ${FLOOD_LOCK_MAX_AGE}s) — auto-clearing"
            rm -f "$FLOOD_LOCKFILE"
        else
            local remaining=$(( FLOOD_LOCK_MAX_AGE - lock_age ))
            log "WARN" "Flood protection active (${lock_age}s old, auto-clears in ${remaining}s). Manual: rm $FLOOD_LOCKFILE"
            return 1
        fi
    fi

    # Check queue size
    if [ "$queue_size" -gt "$FLOOD_THRESHOLD" ]; then
        log "ERROR" "FLOOD DETECTED! $queue_size reports in queue (threshold: $FLOOD_THRESHOLD)"
        # The flood alert is this log line plus the lock file: the heartbeat
        # records flood_lock and the liveness reader reports "blocked" (degraded).
        if ! touch "$FLOOD_LOCKFILE"; then
            log "ERROR" "Could not write flood lock $FLOOD_LOCKFILE: health cannot show the flood"
        fi

        return 1
    fi

    if [ "$queue_size" -gt "$((FLOOD_THRESHOLD / 2))" ]; then
        log "WARN" "Queue building up: $queue_size reports"
    fi

    return 0
}
