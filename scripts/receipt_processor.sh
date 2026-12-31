#!/bin/bash
# receipt_processor.sh - Time-aware receipt processing with flood protection
# Prevents reprocessing of historical reports; a flood goes to the log and the heartbeat

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/vnx_paths.sh
source "$SCRIPT_DIR/lib/vnx_paths.sh"

# Respect PAUSED marker: refuse to start while VNX is paused.
# _RP_LIB_MODE=1 bypasses for library-sourcing helpers (rp_time.sh, etc.).
# VNX_RESUME_IN_PROGRESS=1 bypass is set by cmd_resume in scripts/commands/resume.sh
# so that the resume flow can verify daemon readiness BEFORE removing the PAUSED
# marker (audit-integrity ordering; see PR #611).
if [ "${_RP_LIB_MODE:-0}" != "1" ] && [ "${VNX_RESUME_IN_PROGRESS:-0}" != "1" ] && [ -f "${VNX_STATE_DIR}/PAUSED" ]; then
  echo "[receipt_processor] PAUSED marker present at ${VNX_STATE_DIR}/PAUSED — refusing to start. Run 'vnx resume' to clear." >&2
  exit 0
fi

# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_terminal_detection.sh
source "$SCRIPT_DIR/lib/receipt_terminal_detection.sh"

# Base directories
VNX_BASE="$VNX_HOME"
UNIFIED_REPORTS="$VNX_REPORTS_DIR"
HEADLESS_REPORTS="${VNX_HEADLESS_REPORTS_DIR:-$VNX_REPORTS_DIR/headless}"
STATE_DIR="$VNX_STATE_DIR"
SCRIPTS_DIR="$VNX_BASE/scripts"
APPEND_RECEIPT_SCRIPT="$SCRIPTS_DIR/append_receipt.py"

# Interpreter for the converter scan (OI-2975): the bare python3 can lack PyYAML.
# Resolved once, rooted at the engine root, by the shared fabric helper.
# shellcheck source-path=SCRIPTDIR
# shellcheck source=hooks/lib_hook_python.sh
source "$SCRIPT_DIR/hooks/lib_hook_python.sh"
RP_PYTHON="$(vnx_hook_python "$VNX_BASE")"
export VNX_PYTHON="$RP_PYTHON"

# PHASE 1C: Singleton enforcement - prevent duplicate processes
# shellcheck source-path=SCRIPTDIR
# shellcheck source=singleton_enforcer.sh
source "$SCRIPTS_DIR/singleton_enforcer.sh"
if [ "${_RP_LIB_MODE:-0}" != "1" ]; then
    enforce_singleton "receipt_processor.sh"
    # A signal ends the process (OI-3424); the singleton's trap would resume it.
    trap 'exit 143' TERM
    trap 'exit 130' INT
fi

# Configuration (can be overridden by environment variables)
MAX_AGE_HOURS="${VNX_MAX_AGE_HOURS:-24}"        # Only process reports from last N hours
RATE_LIMIT="${VNX_RATE_LIMIT:-10}"              # Max receipts per minute
FLOOD_THRESHOLD="${VNX_FLOOD_THRESHOLD:-50}"    # Circuit breaker threshold
MODE="${VNX_MODE:-monitor}"                     # monitor|catchup|manual
POLL_INTERVAL="${VNX_POLL_INTERVAL:-5}"          # seconds between report directory scans
# FSWATCH_RETRIES="${VNX_FSWATCH_RETRIES:-3}"   # (disabled) fswatch restart attempts before polling fallback
# FSWATCH_BACKOFF="${VNX_FSWATCH_BACKOFF:-5}"   # (disabled) seconds between fswatch restarts
CONFIRMATION_GRACE_SECONDS="${VNX_CONFIRMATION_GRACE_SECONDS:-300}"  # Lease window for no-confirmation blocks
FLOOD_LOCK_MAX_AGE="${VNX_FLOOD_LOCK_MAX_AGE:-300}"  # Auto-clear flood lock after N seconds (default 5 min)
BOOTSTRAP_MAX_AGE="${VNX_RECEIPT_PROCESSOR_BOOTSTRAP_MAX_AGE:-86400}"  # Skip historical replay if watermark older than N seconds (default 24h; 0=disabled)

# State files
LAST_PROCESSED="$STATE_DIR/receipt_last_processed"
PROCESSED_HASHES="$STATE_DIR/processed_receipts.txt"
PROCESSING_LOG="$STATE_DIR/receipt_processing.log"
FLOOD_LOCKFILE="$STATE_DIR/receipt_flood.lock"
RECEIPT_FILE="$STATE_DIR/t0_receipts.ndjson"
WATERMARK_FILE="$STATE_DIR/receipt_processor_watermark"
PID_FILE="$VNX_PIDS_DIR/receipt_processor.pid"

# Outbox directories for guaranteed receipt delivery (outbox pattern)
RECEIPTS_PENDING_DIR="${VNX_DATA_DIR}/receipts/pending"
RECEIPTS_PROCESSED_DIR="${VNX_DATA_DIR}/receipts/processed"
RECEIPT_RETRY_INTERVAL="${VNX_RECEIPT_RETRY_INTERVAL:-10}"  # seconds between pending retry sweeps

# Cross-platform SHA-256 helper (Linux: sha256sum, macOS: shasum -a 256)
_SHA256_FALLBACK_WARN=""
if command -v sha256sum >/dev/null 2>&1; then
    _sha256() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then
    _sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }
else
    _sha256() { cksum "$1" | awk '{print $1}'; }
    _SHA256_FALLBACK_WARN="No sha256sum or shasum found; falling back to cksum (weaker)"
fi

# Create state files if they don't exist (skipped in lib mode)
if [ "${_RP_LIB_MODE:-0}" != "1" ]; then
    touch "$PROCESSED_HASHES" "$RECEIPT_FILE" "$PROCESSING_LOG"
    echo $$ > "$PID_FILE"
fi

# ── Helper libraries ──────────────────────────────────────────────────────────
RP_LIB="$SCRIPT_DIR/lib/receipt_processor"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_logging.sh
source "$RP_LIB/rp_logging.sh"

# Emit deferred SHA fallback warning now that log() is defined
[ -n "$_SHA256_FALLBACK_WARN" ] && log "WARN" "$_SHA256_FALLBACK_WARN"

# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_time.sh
source "$RP_LIB/rp_time.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_dedup.sh
source "$RP_LIB/rp_dedup.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_deadletter.sh
source "$RP_LIB/rp_deadletter.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_lock.sh
source "$RP_LIB/rp_lock.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_end_line.sh
source "$RP_LIB/rp_end_line.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_extract.sh
source "$RP_LIB/rp_extract.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_state.sh
source "$RP_LIB/rp_state.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_pattern.sh
source "$RP_LIB/rp_pattern.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_append.sh
source "$RP_LIB/rp_append.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_dispatch.sh
source "$RP_LIB/rp_dispatch.sh"
# shellcheck source-path=SCRIPTDIR
# shellcheck source=lib/receipt_processor/rp_delivery.sh
source "$RP_LIB/rp_delivery.sh"

# ─── Main orchestrator ───────────────────────────────────────────────────────

# Extract terminal from report name with metadata fallback.
_psr_extract_terminal() {
    local report_name="$1" report_path="$2"
    local terminal
    terminal="$(vnx_receipt_terminal_from_report_name "$report_name")"
    if [ -z "$terminal" ]; then
        local parsed_terminal
        parsed_terminal=$("$VNX_PYTHON" "$SCRIPTS_DIR/report_parser.py" "$report_path" 2>/dev/null | jq -r '.terminal // empty')
        if [ -n "$parsed_terminal" ]; then
            log "DEBUG" "Extracted terminal from metadata: $parsed_terminal"
            echo "$parsed_terminal"
        else
            log "WARN" "Could not determine terminal for: $report_name (skipping)"
            return 1
        fi
    else
        echo "$terminal"
    fi
}

# Parse report file into receipt JSON via report_parser.py.
_psr_parse_receipt_json() {
    local report_path="$1" report_name="$2"
    local receipt_json
    if ! receipt_json=$("$VNX_PYTHON" "$SCRIPTS_DIR/report_parser.py" "$report_path" 2>/dev/null) || [ -z "$receipt_json" ]; then
        log_structured_failure "receipt_parse_failed" "report_parser.py failed to generate receipt JSON" "report=$report_name"
        log "ERROR" "Failed to parse report: $report_name"
        return 1
    fi
    echo "$receipt_json"
}

# Release canonical lease when event type warrants it (non-fatal).
# Skips no_confirmation timeouts: the terminal stays blocked to prevent immediate re-dispatch.
_psr_release_lease_on_event() {
    local event_type="$1" status="$2" terminal="$3" dispatch_id="$4"
    # ADR-045 §2: a dispatch_finished is the end of an attempt, so it releases
    # the lease like the legacy end types (rp_end_line.sh owns that set; it
    # excludes dispatch_started and report_ingested).
    rp_is_end_event "$event_type" || return 0
    if [ "$event_type" = "task_timeout" ] && [ "$status" = "no_confirmation" ]; then
        return 0
    fi
    _auto_release_lease_on_receipt "$terminal" "$dispatch_id"
}

# Update dispatch outcome in quality_intelligence.db and recompute CQS (non-fatal).
_psr_update_dispatch_outcome() {
    local dispatch_id="$1" event_type="$2" status="$3" report_path="$4" timestamp="$5"
    [ -n "$dispatch_id" ] || return 0
    case "$event_type" in task_complete|task_failed|task_timeout|dispatch_finished) ;; *) return 0 ;; esac
    # ADR-045 §2: a dispatch_finished has no status of its own — it is projected
    # from end_state (rp_end_status, via extract_receipt_fields). Two different
    # things reach here with no status and both mean "record nothing" rather
    # than persist an invented one: an end_state that does not resolve, and an
    # end-line helper that could not run (rp_end_line.sh already logged
    # end_line_helper_failed for the second, so this is the second witness, not
    # the only one). Fail-closed either way.
    if [ -z "$status" ]; then
        log "WARN" "OUTCOME: dispatch=$dispatch_id event=$event_type has no resolvable status (no end_state or end-line helper failure) — outcome not recorded"
        return 0
    fi
    # Report-derived values (dispatch_id/status/report_path/timestamp) are passed as argv, NOT
    # interpolated into the Python source (a crafted report status must not be able to inject Python
    # at the shell→heredoc boundary — codex G2-boundary). The quoted <<'PY' delimiter disables all
    # shell expansion inside the body.
    "$VNX_PYTHON" - "$SCRIPTS_DIR" "$dispatch_id" "$status" "${report_path:-}" "$timestamp" <<'PY' 2>/dev/null || log "WARN" "Failed to update dispatch_metadata outcome (non-fatal)"
import json, sqlite3, sys
from pathlib import Path
scripts_dir, dispatch_id, status, report_path, timestamp = sys.argv[1:6]
sys.path.insert(0, str(Path(scripts_dir) / 'lib'))
from vnx_paths import ensure_env
p = ensure_env()
# G2: if a phantom-guard corrective receipt already rejected this dispatch,
# downgrade the persisted outcome_status to failed. OI-626: mirrors
# dispatch_govern.dedup_completion_receipts' Tier-0 override, which honors an
# autopr_rejected receipt (pr_enforcement.py: branch pushed but no PR found/
# created) the same way it honors phantom_rejected — without this mirror the
# shell-processed intelligence-DB outcome_status disagreed with the python-lane
# receipt resolution for a rejected auto-PR. Fail-open: any read error leaves
# the original status untouched.
ledger = Path(p['VNX_STATE_DIR']) / 't0_receipts.ndjson'
try:
    if ledger.exists():
        with ledger.open('r', encoding='utf-8', errors='replace') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if not isinstance(r, dict):
                    continue
                if r.get('dispatch_id') == dispatch_id and (
                    r.get('phantom_rejected') is True or r.get('autopr_rejected') is True
                ):
                    status = 'failed'
                    break
except Exception:
    pass
db = Path(p['VNX_STATE_DIR']) / 'quality_intelligence.db'
if not db.exists(): sys.exit(0)
conn = sqlite3.connect(str(db))
conn.execute(
    'UPDATE dispatch_metadata SET outcome_status=?, outcome_report_path=?, completed_at=? WHERE dispatch_id=? AND outcome_status IS NULL',
    (status, report_path, timestamp, dispatch_id)
)
conn.commit()
conn.close()
PY
    "$VNX_PYTHON" "$SCRIPTS_DIR/update_dispatch_cqs.py" --dispatch-id "$dispatch_id" 2>/dev/null \
        || log "WARN" "Failed to update dispatch CQS (non-fatal)"
}

# Verify dispatch contract claims on completion (non-fatal, Phase 2a).
_psr_verify_contract() {
    local dispatch_id="$1" event_type="$2" status="${3:-}"
    # ADR-045 §2: the hook runs for a legacy task_complete exactly as before,
    # and for a dispatch_finished only when its end_state resolves to success
    # (a failed/unknown end line makes no contract claim worth verifying).
    [ -n "$dispatch_id" ] && rp_is_completion_hook "$event_type" "$status" || return 0
    local verify_result verify_rc verdict
    verify_result=$("$VNX_PYTHON" "$SCRIPTS_DIR/verify_claims.py" --dispatch-id "$dispatch_id" --store 2>/dev/null)
    verify_rc=$?
    if [ $verify_rc -eq 0 ]; then
        verdict=$(echo "$verify_result" | "$VNX_PYTHON" -c "import sys,json; print(json.load(sys.stdin).get('verdict','unknown'))" 2>/dev/null)
        case "$verdict" in
            pass)        log "INFO"  "CONTRACT VERIFIED: dispatch=$dispatch_id verdict=pass" ;;
            no_contract) log "DEBUG" "No contract block in dispatch=$dispatch_id (Phase 2a: skip)" ;;
            *)           log "INFO"  "CONTRACT RESULT: dispatch=$dispatch_id verdict=$verdict" ;;
        esac
    elif [ $verify_rc -eq 1 ]; then
        log "WARN" "CONTRACT FAILED: dispatch=$dispatch_id — one or more claims failed"
    else
        log "WARN" "Contract verification error for dispatch=$dispatch_id (rc=$verify_rc, non-fatal)"
    fi
}

# Record pattern adoption signals for completed dispatches (non-fatal, A-5).
# Non-fatal by contract, but NOT silent (OI-894): a failing adoption recording
# zeroes the injection-effectiveness measurement, so failures log at WARN with
# the captured stderr instead of vanishing behind 2>/dev/null.
_psr_record_adoption() {
    local dispatch_id="$1" terminal="$2" report_path="$3" event_type="$4" status="${5:-}"
    # Same predicate as the contract hook: legacy task_complete unchanged, a
    # dispatch_finished only on a success (ADR-045 §2).
    [ -n "$dispatch_id" ] && rp_is_completion_hook "$event_type" "$status" || return 0
    local adoption_output adoption_rc
    adoption_output=$("$VNX_PYTHON" "$SCRIPTS_DIR/gather_intelligence.py" record-adoption \
        "$dispatch_id" "${terminal:-unknown}" "$report_path" 2>&1)
    adoption_rc=$?
    if [ $adoption_rc -ne 0 ]; then
        log "WARN" "Pattern adoption recording failed for dispatch=$dispatch_id (rc=$adoption_rc): $(echo "$adoption_output" | tail -1 | head -c 200)"
    fi
}

# Process a single report — orchestrates extracted sub-functions.
process_single_report() {
    local report_path="$1"
    local report_name
    report_name=$(basename "$report_path")

    log "INFO" "Processing: $report_name"

    local terminal
    terminal="$(_psr_extract_terminal "$report_name" "$report_path")" || return 1

    local receipt_json
    receipt_json="$(_psr_parse_receipt_json "$report_path" "$report_name")" || return 1
    receipt_json=$(_hydrate_receipt_identity "$receipt_json" "$terminal")

    append_and_track_receipt "$report_path" "$report_name" "$receipt_json"
    local append_rc=$?
    [ $append_rc -eq 1 ] && return 1

    extract_receipt_fields "$receipt_json"

    if [ $append_rc -eq 2 ]; then
        log "INFO" "Skipping downstream processing for duplicate: $report_name"
        return 0
    fi

    update_receipt_shadow_state "$terminal"
    _move_dispatch_to_completed
    _psr_release_lease_on_event "$_rf_event_type" "$_rf_status" "$terminal" "$_rf_dispatch_id"
    _psr_update_dispatch_outcome "$_rf_dispatch_id" "$_rf_event_type" "$_rf_status" "$report_path" "$_rf_timestamp"
    attach_pr_evidence "$receipt_json" "$report_path"
    _psr_verify_contract "$_rf_dispatch_id" "$_rf_event_type" "$_rf_status"
    update_track_progress "$receipt_json" "$terminal"
    send_receipt_to_t0 "$receipt_json" "$terminal"

    "$VNX_PYTHON" "$SCRIPTS_DIR/cost_tracker.py" 2>/dev/null \
        || log "WARN" "Failed to update cost metrics (non-fatal)"

    _psr_record_adoption "$_rf_dispatch_id" "$terminal" "$report_path" "$_rf_event_type" "$_rf_status"

    return 0
}

# Collect pending reports into _PPR_PENDING_REPORTS[] and _PPR_QUEUE_COUNT globals.
# Scans unified_reports/ only — headless/ gate reports are recorded separately via
# review_gates/results/ and produce ghost pings if scanned here.
_ppr_collect_pending() {
    _PPR_PENDING_REPORTS=()
    _PPR_QUEUE_COUNT=0
    for report in "$UNIFIED_REPORTS"/*.md; do
        [ -f "$report" ] || continue
        if should_process_report "$report"; then
            _PPR_PENDING_REPORTS+=("$report")
            ((_PPR_QUEUE_COUNT++))
        fi
    done
    log_too_old_cycle_summary
}

# Run the Python report_to_receipt_converter.py scan once, capturing stderr
# so a fail-closed REJECTED warning (or any other converter log line) is
# never silently discarded — every line is routed through log() instead of
# being piped to /dev/null. Shared by both call sites that invoke the
# converter (_ppr_process_rate_limited's catchup/manual sweep and
# _poll_new_reports_cycle's periodic monitor-mode sweep) so a stderr-capture
# fix here can never be applied to one call site and missed on the other —
# exactly what happened before: OI-1753 (Cluster D) fixed the catchup call's
# `2>/dev/null` but the monitor-loop's OWN separate `2>/dev/null` a few lines
# below survived untouched, so the actual 24/7 polling path (the one that
# runs in production) kept discarding the reason (golf3b / F1-2).
#
# D3: the converter fail-closed-refuses a report with no valid Model field
# (scripts/lib/append_receipt_internals/validation.py::
# _validate_model_present) and logs that refusal as a WARNING on its own
# logger — which writes to stderr. main() always returns 0 even when it
# rejected reports this scan (a rejection is not a crash), so an
# exit-code-only fallback never fires for a REJECTED. Capture stderr
# explicitly (independent of exit code, since exit code is not a reliable
# signal here) and route every line through log() so a REJECTED is visible;
# the non-fatal design itself is unchanged.
#
# golf3b: a raw count in report_to_receipt_converter's OWN beacon
# (rejected_count) is not actionable on its own — it says HOW MANY, not
# WHICH report or WHY. The captured stderr is additionally piped into
# receipt_conversion_rejection_beacon.py, which parses each REJECTED line
# into a {dispatch_id, file, reason} record and writes it as its own
# heartbeat under health/ — the same already-wired reading paths
# (hooks/sessionstart.sh's beacon digest, scripts/health_check.py, vnx
# doctor, the dashboard) surface it without a new consumer needing to be
# built. Best-effort: a beacon-write failure never aborts the scan.
_run_receipt_converter_scan() {
    local _converter_stderr _converter_rc
    _converter_stderr="$("$RP_PYTHON" "$SCRIPTS_DIR/lib/report_to_receipt_converter.py" \
        --state-dir "$STATE_DIR" \
        "$UNIFIED_REPORTS" "$HEADLESS_REPORTS" 2>&1 >/dev/null)"
    _converter_rc=$?
    if [ -n "$_converter_stderr" ]; then
        while IFS= read -r _converter_line; do
            [ -n "$_converter_line" ] && log "WARNING" "report_to_receipt_converter: $_converter_line"
        done <<< "$_converter_stderr"
    fi
    if [ "$_converter_rc" -ne 0 ]; then
        log "ERROR" "report_to_receipt_converter scan FAILED non-fatal, processor continues (exit $_converter_rc)"
    fi
    printf '%s' "$_converter_stderr" | "$RP_PYTHON" "$SCRIPTS_DIR/lib/receipt_conversion_rejection_beacon.py" \
        --state-dir "$STATE_DIR" 2>>"$PROCESSING_LOG" \
        || log "WARN" "Failed to record receipt-conversion-rejection beacon (non-fatal)"
    return 0
}

# Contract checks of report_ingested lines (V-5). A first run starts where the ledger ended before this process booked.
_RP_END_START=$(wc -c 2>/dev/null < "$RECEIPT_FILE") || _RP_END_START=""
_RP_END_WARNED=""  # the reasons logged since the last good scan
_psr_run_end_hooks() {
    local output level text
    if ! output=$("$RP_PYTHON" "$SCRIPT_DIR/lib/receipt_end_hooks.py" "$STATE_DIR/receipt_end_hooks.json" "$SCRIPTS_DIR/verify_claims.py" "$_RP_END_START" 2>&1); then
        output="${output##*$'\n'}"
        [[ "$_RP_END_WARNED" == *"|$output|"* ]] || { _RP_END_WARNED+="|$output|"; log "WARN" "Contract checks held: $output"; }
        return 0
    fi
    _RP_END_START="" _RP_END_WARNED=""
    while IFS=$'\x1f' read -r level text <&3; do
        [ -z "$level" ] || log "$level" "$text"
    done 3<<< "$output"
}

# Process reports (passed as "$@") with rate limiting and watermark update.
_ppr_process_rate_limited() {
    local processed_count=0
    local MAX_PROCESSED_MTIME=0
    for report in "$@"; do
        if [ "$processed_count" -ge "$RATE_LIMIT" ]; then
            log "INFO" "Rate limit reached ($RATE_LIMIT/min), pausing..."
            sleep 60 & wait $!   # a signal ends the wait at once
            processed_count=0
        fi
        if process_single_report "$report"; then
            ((processed_count++))
            local _mtime
            _mtime=$(stat -c %Y "$report" 2>/dev/null || stat -f %m "$report" 2>/dev/null)
            [ -n "$_mtime" ] && [ "$_mtime" -gt "$MAX_PROCESSED_MTIME" ] && MAX_PROCESSED_MTIME=$_mtime
        fi
        sleep 0.5
    done
    # Update watermark once with the highest mtime seen so non-chronological processing
    # order cannot cause older files to be skipped on the next sweep.
    [ "$MAX_PROCESSED_MTIME" -gt 0 ] && echo "$MAX_PROCESSED_MTIME" > "$WATERMARK_FILE"
    log "INFO" "Processed $processed_count reports successfully"
    # Run Python converter after the Bash scan so YAML-frontmatter reports
    # not handled by report_parser.py also get receipts.  Non-fatal: a
    # crash here must never abort the processor loop (kept, unchanged).
    # See _run_receipt_converter_scan for why stderr is captured instead of
    # discarded.
    _run_receipt_converter_scan
}

# Process all pending reports with flood protection and rate limiting.
process_pending_reports() {
    local cutoff
    cutoff=$(get_cutoff_time)
    log "INFO" "Scanning for reports newer than: $cutoff"
    _ppr_collect_pending
    if ! check_flood_protection "$_PPR_QUEUE_COUNT"; then
        log "ERROR" "Aborting due to flood protection"
        return 1
    fi
    if [ "$_PPR_QUEUE_COUNT" -eq 0 ]; then
        log "INFO" "No pending reports to process"
        return 0
    fi
    log "INFO" "Processing $_PPR_QUEUE_COUNT pending reports..."
    _ppr_process_rate_limited "${_PPR_PENDING_REPORTS[@]}"
}

# --- Processor liveness heartbeat (track ledger-is-falsifiable, PR 2) ---------
# $STATE_DIR/receipt_processor_heartbeat.json, schema 1. Written twice per poll
# cycle: at the top of _poll_new_reports_cycle and right after the converter
# scan block. updated_at moves on every write; last_progress_at moves only when
# a report was ingested; last_cycle_seconds is the duration of the previous full
# cycle (0.0 until one has finished); flood_lock is true while $FLOOD_LOCKFILE
# exists (the flood alert, read as "blocked"). A write failure is logged and the cycle
# continues: a missing or stale heartbeat is what the reader reports.
_RP_HB_STARTED_AT=""
_RP_HB_LAST_PROGRESS=""
_RP_HB_CYCLE_START=""
_RP_HB_PREV_SECONDS="0.0"

_rp_hb_now() {
    if [ -n "${EPOCHREALTIME:-}" ]; then
        printf '%s' "${EPOCHREALTIME/,/.}"
    else
        "$VNX_PYTHON" -c 'import time; print(repr(time.time()))'
    fi
}

_rp_hb_iso() {
    "$VNX_PYTHON" -c 'import sys, datetime; print(datetime.datetime.fromtimestamp(float(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))' "$1"
}

_write_processor_heartbeat() {
    local _cycle="${1:-0}"
    local _now
    _now="$(_rp_hb_now)"
    if [ -z "$_RP_HB_STARTED_AT" ]; then
        _RP_HB_STARTED_AT="$(_rp_hb_iso "$_now")"
        _RP_HB_LAST_PROGRESS="$_RP_HB_STARTED_AT"
    fi
    "$VNX_PYTHON" - "$STATE_DIR" "$$" "$_cycle" "$_RP_HB_STARTED_AT" "$_now" \
        "$_RP_HB_LAST_PROGRESS" "$_RP_HB_PREV_SECONDS" "$WATERMARK_FILE" "$FLOOD_LOCKFILE" <<'PYEOF' \
        || log "WARN" "Failed to write receipt processor heartbeat (non-fatal)"
import datetime, hashlib, json, os, sys, tempfile

state_dir, pid, cycle, started, now, progress, prev, watermark, flood_lock = sys.argv[1:10]


def iso(ts):
    return datetime.datetime.fromtimestamp(float(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def count(details, key):
    # Display only: an absent or unreadable converter beacon reports 0 here;
    # liveness is decided by updated_at and pid, never by these counters.
    value = details.get(key) if isinstance(details, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


try:
    # The converter beacon lives under <state_dir parent>/health (HealthBeacon(state_dir.parent, ...)).
    beacon = os.path.join(os.path.dirname(os.path.normpath(state_dir)), "health", "report_to_receipt_converter.json")
    with open(beacon, encoding="utf-8") as fh:
        details = json.load(fh).get("details")
except (OSError, ValueError, AttributeError):
    details = None
try:
    with open(watermark, "rb") as fh:
        wm_hash = hashlib.sha256(fh.read()).hexdigest()
except OSError:
    wm_hash = ""
doc = {
    "schema": 1, "pid": int(pid), "cycle": int(cycle), "started_at": started,
    "updated_at": iso(now), "last_progress_at": progress,
    "last_cycle_seconds": float(prev), "watermark_hash": wm_hash,
    "flood_lock": os.path.exists(flood_lock),
    "converter": {
        "rejected": count(details, "rejected_count"),
        "malformed": count(details, "malformed_count"),
        "errors": count(details, "error_count"),
    },
}
target = os.path.join(state_dir, "receipt_processor_heartbeat.json")
fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".receipt_processor_heartbeat.", suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    os.replace(tmp, target)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PYEOF
}

# Mark that a report was ingested this cycle (moves last_progress_at only).
_rp_hb_mark_progress() {
    _RP_HB_LAST_PROGRESS="$(_rp_hb_iso "$(_rp_hb_now)")"
}

# Close the cycle: its duration becomes last_cycle_seconds of the next write.
_rp_hb_end_cycle() {
    [ -n "$_RP_HB_CYCLE_START" ] || return 0
    _RP_HB_PREV_SECONDS="$("$VNX_PYTHON" -c 'import sys; print(round(max(0.0, float(sys.argv[1]) - float(sys.argv[2])), 3))' "$(_rp_hb_now)" "$_RP_HB_CYCLE_START")" \
        || _RP_HB_PREV_SECONDS="0.0"
}

# Monitor mode - watch for new reports only
# Polls the unified_reports directory at POLL_INTERVAL (default 5s).
# Previously used fswatch for sub-second detection, but the external process
# caused orphan fswatches, duplicate watchers, and fseventsd memory bloat
# (5+ GB observed). Polling at 5s is effectively free (<1ms per cycle) and
# eliminates the entire class of process-lifecycle bugs.
# Run one polling cycle's body — extracted from _poll_new_reports (which is
# an unconditional `while true` loop) so it is directly callable from tests
# without needing to break out of an infinite loop. $1 is the 1-based cycle
# number, $2 is the retry-cycles interval computed by the caller.
_poll_new_reports_cycle() {
    local _cycle="$1"
    local _retry_cycles="$2"
    local _poll_max_mtime=0
    _RP_HB_CYCLE_START="$(_rp_hb_now)"
    _write_processor_heartbeat "$_cycle"
    if ! _spr_collect_poll_candidates; then
        _rp_hb_end_cycle
        return 1
    fi
    for report in ${_SPR_POLL_CANDIDATES[@]+"${_SPR_POLL_CANDIDATES[@]}"}; do
        [ -f "$report" ] || continue
        if should_process_report "$report" "$_SPR_POLL_CUTOFF" && process_single_report "$report"; then
            _rp_hb_mark_progress
            local _mtime
            _mtime=$(stat -c %Y "$report" 2>/dev/null || stat -f %m "$report" 2>/dev/null)
            if [ -n "$_mtime" ] && [ "$_mtime" -gt "$_poll_max_mtime" ]; then
                _poll_max_mtime=$_mtime
            fi
        fi
    done
    _psr_run_end_hooks || log "WARN" "Contract check scan failed (non-fatal)"
    log_too_old_cycle_summary
    # Update watermark once after the full sweep with the maximum mtime seen.
    if [ "$_SPR_POLL_UNSCANNABLE" -eq 0 ] && [ "$_poll_max_mtime" -gt 0 ]; then
        echo "$_poll_max_mtime" > "$WATERMARK_FILE.tmp" && mv "$WATERMARK_FILE.tmp" "$WATERMARK_FILE"
    fi
    # Generic YAML-frontmatter converter: runs every ~30 s (every 6 cycles).
    # Handles reports written with --- YAML frontmatter that report_parser.py
    # does not parse.  Owns its own dedup store
    # (report_to_receipt_processed.txt) — does NOT read the Bash watermark
    # to avoid format-conflation risk.  Non-fatal. See _run_receipt_converter_scan
    # for why stderr is captured instead of discarded (golf3b / F1-2: this was
    # the one call site OI-1753/Cluster D did NOT fix).
    if [ $(( _cycle % 6 )) -eq 0 ]; then
        _run_receipt_converter_scan
    fi
    _write_processor_heartbeat "$_cycle"
    if [ $(( _cycle % _retry_cycles )) -eq 0 ]; then
        _retry_pending_receipts
    fi
    _rp_hb_end_cycle
}

_poll_new_reports() {
    log "INFO" "Using polling mode (${POLL_INTERVAL}s intervals, receipt retry every ${RECEIPT_RETRY_INTERVAL}s)"
    local _retry_cycles=$(( RECEIPT_RETRY_INTERVAL / POLL_INTERVAL ))
    [ "$_retry_cycles" -lt 1 ] && _retry_cycles=1
    local _cycle=0
    while true; do
        _cycle=$(( _cycle + 1 ))
        _poll_new_reports_cycle "$_cycle" "$_retry_cycles"
        sleep "$POLL_INTERVAL"
    done
}

# One find per directory selects the recently modified reports into
# _MNR_RECENT[], so old reports cost no process each. -mmin -11 is a coarse
# superset on BSD and GNU find; the caller applies the exact 600 s limit.
_mnr_find_recent_reports() {
    local dir record rc
    _MNR_RECENT=()
    for dir in "$UNIFIED_REPORTS" "$HEADLESS_REPORTS"; do
        # Absent only when the parent can be searched; else find reports why.
        [ ! -e "$dir" ] && [ -x "$(dirname "$dir")" ] && continue
        rc=""
        while IFS= read -r -d '' record; do
            case "$record" in
                rc=*) rc="${record#rc=}" ;;
                *) _MNR_RECENT+=("$record") ;;
            esac
        done < <(find -H "$dir" -mindepth 1 -maxdepth 1 -name '*.md' ! -name '.*' -mmin -11 -print0 2>>"$PROCESSING_LOG"
                 printf 'rc=%s\0' "$?")
        [ "$rc" = "0" ] || log "ERROR" "Startup catchup: find failed for $dir (rc=${rc:-unknown}); recent reports there may be missed"
    done
}

# Process any reports from the last 10 minutes created while the processor was down.
_mnr_startup_catchup() {
    local catchup_count=0
    local now report mtime
    now=$(date +%s)
    _mnr_find_recent_reports
    for report in ${_MNR_RECENT[@]+"${_MNR_RECENT[@]}"}; do
        [ -f "$report" ] || continue
        if ! mtime=$(stat -c %Y "$report" 2>/dev/null || stat -f %m "$report" 2>/dev/null); then
            log "ERROR" "Startup catchup: cannot get modification time for $(basename "$report")"
            continue
        fi
        local age_secs=$(( now - mtime ))
        if [ "$age_secs" -le 600 ] && should_process_report "$report"; then
            log "INFO" "Startup catchup: processing $( basename "$report" ) (age: ${age_secs}s)"
            process_single_report "$report" && ((catchup_count++))
        fi
    done
    log_too_old_cycle_summary
    [ "$catchup_count" -gt 0 ] && log "INFO" "Startup catchup complete: $catchup_count reports processed"
}

# ── fswatch (disabled) ────────────────────────────────────────────────────────
# Previously used fswatch for sub-second file detection. Disabled because:
#   - Orphan fswatch processes surviving parent death (PPID → 1)
#   - Duplicate watchers from singleton race under memory pressure
#   - fseventsd memory bloat (5+ GB observed with multiple watchers)
#   - macOS FSEvents silently dropping rapid create+close events
# Polling at 5s is effectively free and eliminates all of the above.
# To re-enable: set VNX_USE_FSWATCH=1; see git history for the original code block.
# ─────────────────────────────────────────────────────────────────────────────

# Bootstrap protection: if the watermark is older than BOOTSTRAP_MAX_AGE seconds,
# advance it to the newest existing report mtime so a long downtime does not replay
# weeks of stale receipts into T0 on next startup.
# Set VNX_RECEIPT_PROCESSOR_BOOTSTRAP_MAX_AGE=0 to disable and force normal catchup.
_rp_apply_bootstrap_protection() {
    if [ ! -f "$WATERMARK_FILE" ]; then
        log "INFO" "No watermark file; skipping bootstrap check"
        return 0
    fi

    local watermark_ts
    watermark_ts=$(cat "$WATERMARK_FILE" 2>/dev/null || echo "")
    if ! [[ "$watermark_ts" =~ ^[0-9]+$ ]]; then
        log "WARN" "Watermark unreadable (not an integer); skipping bootstrap check"
        return 0
    fi

    local now
    now=$(date +%s)
    local watermark_age=$(( now - watermark_ts ))

    if [ "$BOOTSTRAP_MAX_AGE" -gt 0 ] && [ "$watermark_age" -gt "$BOOTSTRAP_MAX_AGE" ]; then
        log "WARN" "Watermark is ${watermark_age}s old (>${BOOTSTRAP_MAX_AGE}s). Entering BOOTSTRAP mode."
        log "WARN" "Marking current report state as baseline. Historical reports skipped."

        # Find newest report mtime via Python for cross-platform compatibility.
        # Logic lives in scripts/lib/rp_find_newest_report_mtime.py (OI-1525/1524).
        local new_watermark
        new_watermark=$("$VNX_PYTHON" "$SCRIPT_DIR/lib/rp_find_newest_report_mtime.py" "$UNIFIED_REPORTS" "$HEADLESS_REPORTS" "$now")
        [ -z "$new_watermark" ] && new_watermark="$now"

        local _old_watermark
        _old_watermark=$(cat "$WATERMARK_FILE" 2>/dev/null || echo "0")

        # Preflight: ensure events file is writable before mutating watermark.
        # If audit cannot land, do not advance state — return 1 and keep current watermark.
        local _bootstrap_event_file="${VNX_DATA_DIR}/events/receipt_processor.ndjson"
        local _events_dir
        _events_dir=$(dirname "$_bootstrap_event_file")
        if ! mkdir -p "$_events_dir" 2>/dev/null; then
            log "ERROR" "Bootstrap: cannot create events dir $_events_dir — aborting bootstrap, keeping current watermark"
            return 1
        fi
        if ! touch "$_bootstrap_event_file" 2>/dev/null; then
            log "ERROR" "Bootstrap: events file $_bootstrap_event_file not writable — aborting bootstrap, keeping current watermark"
            return 1
        fi

        # Preflight passed — emit audit FIRST so state mutation is always paired with ledger entry.
        # ADR-005 invariant: if audit write fails, abort — do NOT advance state.
        local _now_iso
        _now_iso=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        if ! printf '{"timestamp":"%s","event_type":"bootstrap_skip","source":"receipt_processor","file":"receipt_processor_watermark","trigger":"stale_watermark_bootstrap","watermark_age_seconds":%s,"max_age_seconds":%s,"old_watermark":"%s","new_watermark":"%s"}\n' \
            "$_now_iso" "$watermark_age" "$BOOTSTRAP_MAX_AGE" "$_old_watermark" "$new_watermark" \
            >> "$_bootstrap_event_file"; then
            log "ERROR" "Bootstrap: audit emission failed — aborting bootstrap, keeping current watermark"
            return 1
        fi
        log "INFO" "Bootstrap skip audited to $_bootstrap_event_file"

        # Audit landed — now safe to mutate state.
        echo "$new_watermark" > "${WATERMARK_FILE}.tmp" \
            && mv "${WATERMARK_FILE}.tmp" "$WATERMARK_FILE"
        log "INFO" "Bootstrap watermark set to $new_watermark"
        log "INFO" "If you need historical reports replayed, manually rewind watermark and restart."
    else
        log "INFO" "Watermark age ${watermark_age}s (<= ${BOOTSTRAP_MAX_AGE}s). Running normal catchup."
    fi
}

# Watch for new reports via polling. On startup, performs a catchup scan and
# delivers any receipts pending since the last shutdown.
monitor_new_reports() {
    log "INFO" "Starting MONITOR mode - only new reports will be processed"
    date '+%Y%m%d-%H%M%S' > "$LAST_PROCESSED"
    _rp_apply_bootstrap_protection
    # Before the scan: the dead predecessor's heartbeat still reads as valid.
    _write_processor_heartbeat 0
    _mnr_startup_catchup
    _retry_pending_receipts
    _poll_new_reports
}

# Cleanup on exit - gracefully stop child processes (fswatch, subshells) to prevent orphans.
# pkill -P sends SIGTERM (graceful), not SIGKILL — children get a chance to clean up.
_rp_remove_own_pid_file() {
    local file="$1" owner=""
    # An unreadable or empty file is not proof of ownership: it stays.
    if ! { read -r owner < "$file"; } 2>/dev/null; then
        log "WARN" "Pid file $file is missing, empty or unreadable; left in place"
        return 0
    fi
    [ "$owner" = "$$" ] || return 0
    rm -f "$file" "$file.fingerprint" || log "WARN" "Could not remove pid file $file"
}

# Singleton lock files are never removed: the flock lives on the inode, and the
# kernel releases it when the process ends.
cleanup() {
    # Under errexit a failing step would skip the rest and replace the exit status (OI-3454).
    set +e
    trap '' INT TERM   # a second signal must not cut the cleanup short
    log "INFO" "Shutting down receipt processor (PID: $$)..."
    pkill -TERM -P $$ 2>/dev/null || true
    sleep 0.5
    release_receipt_lock  # Ensure lock is released
    _rp_remove_own_pid_file "$PID_FILE"
    local leftover
    # Flood lock, append-stderr capture (rp_append.sh), legacy fswatch FIFO
    for leftover in "$FLOOD_LOCKFILE" "$STATE_DIR/.append_stderr.$$" "$STATE_DIR/.fswatch_fifo.$$"; do
        rm -f "$leftover" || log "WARN" "Could not remove $leftover"
    done
    _rp_remove_own_pid_file "$VNX_PIDS_DIR/receipt_processor.sh.pid"
}

# _RP_LIB_MODE=1 allows sourcing this script to load function definitions only,
# without launching the polling loop. Used by test fixtures.
# Must happen BEFORE trap installation, otherwise sourcing replaces caller's EXIT trap.
if [ "${_RP_LIB_MODE:-0}" = "1" ]; then
    return 0 2>/dev/null || exit 0
fi

# bash 5 loses a signal that arrives while it parses a "$(...)": it prints "trap: line N: unexpected EOF while
# looking for matching \`)'" and runs on (OI-3608). Whoever stops the processor sends it again or follows with SIGKILL.
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# Main execution
log "INFO" "Receipt Processor v4 starting (PID: $$)"
log "INFO" "Mode: $MODE | Max age: ${MAX_AGE_HOURS}h | Rate limit: ${RATE_LIMIT}/min"

case "$MODE" in
    monitor)
        monitor_new_reports
        ;;
    catchup)
        log "INFO" "CATCHUP mode - processing reports from last ${MAX_AGE_HOURS} hours"
        process_pending_reports
        log "INFO" "Catchup complete, switching to monitor mode"
        MODE="monitor"
        monitor_new_reports
        ;;
    manual)
        log "INFO" "MANUAL mode - processing pending reports once"
        process_pending_reports
        _psr_run_end_hooks || log "WARN" "Contract check scan failed (non-fatal)"
        log "INFO" "Manual processing complete"
        ;;
    *)
        log "ERROR" "Invalid mode: $MODE (use: monitor|catchup|manual)"
        exit 1
        ;;
esac
