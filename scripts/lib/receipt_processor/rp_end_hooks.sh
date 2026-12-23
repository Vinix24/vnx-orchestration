# shellcheck shell=bash
# rp_end_hooks.sh - the completion hooks of a report_ingested line (V-5), for receipt_processor.sh
_rp_end_hooks() { "$RP_PYTHON" "$RP_LIB/../receipt_end_hooks.py" "$STATE_DIR/receipt_end_hooks.json" "$@" 2>&1; }

# Remember a report_ingested BEFORE it is appended: after a crash behind the append the
# next scan sees a duplicate, or skips the report by its hash, and the hooks would be lost.
_psr_note_end_hooks() {
    local receipt_json="$1" terminal="$2" report_path="$3" error
    [ "$(jq -r '.event_type // .event // ""' <<< "$receipt_json")" = "report_ingested" ] || return 0
    error=$(_rp_end_hooks note "$terminal" "$report_path" <<< "$receipt_json") \
        || log "WARN" "Completion hooks will not run for report $report_path: ${error##*$'\n'}"
}

# Print "done" for a verdict of verify_claims.py, else its error. Exit 1 needs the verdict: a traceback exits 1 too.
_rp_contract_hook() {
    local result rc verdict
    result=$(python3 "$SCRIPTS_DIR/verify_claims.py" --dispatch-id "$1" --store 2>/dev/null); rc=$?
    verdict=$(jq -r '.verdict // ""' <<< "$result" 2>/dev/null)
    case "$rc:$verdict" in
        0:pass|0:no_contract) log "INFO" "CONTRACT RESULT: dispatch=$1 verdict=$verdict"; echo "done" ;;
        1:fail) log "WARN" "CONTRACT FAILED: dispatch=$1 — one or more claims failed"; echo "done" ;;
        *) echo "verify_claims.py exit code $rc, verdict ${verdict:-none}" ;;
    esac
}

# Run what is due. A crash before the mark repeats the hook; that only stores one more result file, which nothing counts.
_psr_run_end_hooks() {
    local output kind key hook dispatch_id result
    [ -e "$STATE_DIR/receipt_end_hooks.json" ] || return 0  # nothing noted
    output=$(_rp_end_hooks due) || { log "WARN" "Completion hooks not checked this scan: ${output##*$'\n'}"; return 0; }
    while IFS=$'\x1f' read -r kind key hook dispatch_id _ <&3; do
        case "$kind:$hook" in
            :) continue ;;
            LOG:*) log "$key" "$hook"; continue ;;
            RUN:contract) result=$(_rp_contract_hook "$dispatch_id") ;;
            *) log "WARN" "receipt_end_hooks: $kind $hook"; continue ;;
        esac
        output=$(_rp_end_hooks mark "$key" "$hook" "$result") \
            || output="Completion hook $hook not marked for dispatch=$dispatch_id: ${output##*$'\n'}"
        [ -z "$output" ] || log "WARN" "$output"
    done 3<<< "$output"
}
