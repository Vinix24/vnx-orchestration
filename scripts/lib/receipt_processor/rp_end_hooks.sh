# shellcheck shell=bash
# rp_end_hooks.sh - the completion hooks of a report_ingested line (V-5), for receipt_processor.sh

_rp_end_hooks() { "$RP_PYTHON" "$RP_LIB/../receipt_end_hooks.py" "$STATE_DIR" "$@" 2>&1; }

# Remember a report_ingested BEFORE it is appended: after a crash behind the append the
# next scan sees a duplicate, or skips the report by its hash, and the hooks would be lost.
_psr_note_end_hooks() {
    local receipt_json="$1" terminal="$2" report_path="$3" error
    [ "$(jq -r '.event_type // .event // ""' <<< "$receipt_json")" = "report_ingested" ] || return 0
    error=$(_rp_end_hooks note "$terminal" "$report_path" <<< "$receipt_json") \
        || log "WARN" "Completion hooks will not run for report $report_path: ${error##*$'\n'}"
}

# Run what is due. The mark follows the hook, so a crash in between repeats that hook and
# never skips it. Harmless: verify_claims.py --store writes one more result file, which
# nothing counts, and record-adoption skips a pattern it already logged for the attempt.
_psr_run_end_hooks() {
    local output kind key hook dispatch_id attempt terminal report_path
    output=$(_rp_end_hooks due) || { log "WARN" "Completion hooks not checked this scan: ${output##*$'\n'}"; return 0; }
    while IFS=$'\x1f' read -r kind key hook dispatch_id attempt terminal report_path <&3; do
        case "$kind:$hook" in
            :) continue ;;
            LOG:*) log "$key" "$hook"; continue ;;
            RUN:contract) _psr_verify_contract "$dispatch_id" dispatch_finished success ;;
            RUN:adoption) _psr_record_adoption "$dispatch_id" "$terminal" "$report_path" dispatch_finished success "$attempt" ;;
            *) log "WARN" "receipt_end_hooks: $kind"; continue ;;
        esac
        output=$(_rp_end_hooks mark "$key" "$hook") \
            || log "WARN" "Hook $hook ran for dispatch=$dispatch_id but was not marked: ${output##*$'\n'}"
    done 3<<< "$output"
}
