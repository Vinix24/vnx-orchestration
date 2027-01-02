#!/usr/bin/env bash
# VNX SessionStart Hook: the start text of a T0
#
# Deployed by 'vnx init' to .claude/hooks/sessionstart.sh
#
# This hook runs every time Claude Code starts a new session or
# after /clear. Only a T0 folder ($PWD) gets a text; every other
# folder gets '{}'.

set -euo pipefail

# ── Detect terminal from working directory ───────────────────────────
TERMINAL=""

case "$PWD" in
  */terminals/T0|*/T0)
    TERMINAL="T0"
    ;;
  *)
    # Not a T0 directory — exit silently
    echo '{}'
    exit 0
    ;;
esac

# ── Resolve project root from directory structure ────────────────────
# Walk up from terminal dir to find project root
PROJECT_NAME=""
PROJECT_ROOT=""
CURRENT_DIR="$PWD"
for _ in 1 2 3 4 5; do
  PARENT="$(dirname "$CURRENT_DIR")"
  if [ -f "$PARENT/.vnx/config.yml" ] || [ -d "$PARENT/.vnx" ]; then
    PROJECT_NAME="$(basename "$PARENT")"
    PROJECT_ROOT="$PARENT"
    break
  fi
  CURRENT_DIR="$PARENT"
done

# ── Build terminal-specific context ──────────────────────────────────
ADDITIONAL_CONTEXT=""

case "$TERMINAL" in
  T0)
    T0_OPEN_ITEMS=""
    # Set by the probe below; stays "unchecked" when the probe cannot run (never silent).
    T0_ROLE_LINE="T0 ROLE UNCHECKED: the actor class of this session could not be determined (the role probe did not run); promote, grant and the worker skip may refuse it."

    # ── Resolve the CENTRAL state dir (ADR-026), same resolver as the runtime ──
    # The old resolver only checked ".vnx-data/state" / ".claude/vnx-data/state"
    # up to 5 levels above $PWD — both repo-local candidates. ADR-026 makes the
    # per-project CENTRAL store (~/.vnx-data/<project_id>/state) canonical, so
    # a checkout with no repo-local .vnx-data (the normal case since the
    # central-store cutover) silently found nothing, and this hook injected a
    # plausible-looking "No open items data" briefing while recent_receipts,
    # tracks, pr_queue and strategic_state were actually just unreachable
    # (fail-open). path_parity_check.sh (OI-852) and build_t0_state_hook.sh
    # (OI-859) hit the identical repo-local-vs-central split-brain and both
    # fixed it the same way: shell out to the canonical Python resolver
    # (vnx_paths.resolve_paths), which stays worktree/CWD-agnostic and in
    # lockstep with the runtime — never a second hand-rolled resolver.
    # Anchored on this hook's OWN file location (not $PWD), so resolution
    # doesn't depend on which terminal directory happened to be current.
    #
    # The scripts root is found ONCE, below, and every script call in this hook
    # uses it. It used to be "$_HOOK_DIR/../scripts" everywhere, which only holds
    # in the fabric repo (hook in hooks/, ../scripts = the repo's scripts/). A
    # consumer's deployed hook sits in <project>/.claude/hooks/, so ../scripts is
    # <project>/.claude/scripts, which does not exist: v1.6.2 reported "STATE
    # STORE NOT FOUND" and every section below it as UNMEASURED in every consumer
    # (measured in sales-copilot, mission-control and SEOcrawler_v2). The
    # resolver is still vnx_paths.resolve_paths() and nothing else; this only
    # decides which copy of it to run.
    _VNX_STATE_DIR=""
    _VNX_DATA_DIR=""
    _VNX_PY=""
    _VNX_SCRIPTS_ROOT=""
    _VNX_SCRIPTS_TRIED=""
    _HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd -P)" || _HOOK_DIR=""
    # $1 = label for the "tried" list, $2 = candidate root ('' when its source
    # is unset). The first candidate that carries lib/vnx_paths.py wins.
    _vnx_try_scripts_root() {
      _VNX_SCRIPTS_TRIED="${_VNX_SCRIPTS_TRIED:+$_VNX_SCRIPTS_TRIED; }$1 ${2:-not set}"
      if [ -z "$_VNX_SCRIPTS_ROOT" ] && [ -n "$2" ] && [ -f "$2/lib/vnx_paths.py" ]; then
        _VNX_SCRIPTS_ROOT="$2"
      fi
      return 0
    }
    _vnx_try_scripts_root "(a) hook-relative:" "${_HOOK_DIR:+$_HOOK_DIR/../scripts}"
    _vnx_try_scripts_root "(b) \$VNX_HOME/scripts:" "${VNX_HOME:+$VNX_HOME/scripts}"
    _vnx_try_scripts_root "(c) installed fabric:" "${HOME:+$HOME/.vnx-system/current/scripts}"
    if [ -z "$_VNX_SCRIPTS_ROOT" ]; then
      _VNX_RESOLVE_WHY="no scripts root with lib/vnx_paths.py found. Tried ${_VNX_SCRIPTS_TRIED}"
    else
      _VNX_RESOLVE_WHY="vnx_paths.resolve_paths() ran from ${_VNX_SCRIPTS_ROOT} and returned no state dir"
    fi
    if [ -n "$_VNX_SCRIPTS_ROOT" ]; then
      _VNX_PY="$_VNX_SCRIPTS_ROOT/../.venv/bin/python"
      [ -x "$_VNX_PY" ] || _VNX_PY="/opt/homebrew/opt/python@3.12/bin/python3.12"
      [ -x "$_VNX_PY" ] || _VNX_PY="python3"
      _VNX_PATHS_OUT="$("$_VNX_PY" -c "
import sys
sys.path.insert(0, '$_VNX_SCRIPTS_ROOT/lib')
from vnx_paths import resolve_paths
p = resolve_paths()
print(p['VNX_STATE_DIR'])
print(p['VNX_DATA_DIR'])
try:
    from beacon_register import expected_component_names, parked_component_names
    print(','.join(expected_component_names()))
    print(','.join(parked_component_names()))
except Exception:
    print('')
    print('')
" 2>/dev/null || true)"
      _VNX_STATE_DIR="$(printf '%s\n' "$_VNX_PATHS_OUT" | sed -n 1p)"
      _VNX_DATA_DIR="$(printf '%s\n' "$_VNX_PATHS_OUT" | sed -n 2p)"
      # C2a: expected/parked component names (beacon_register.py), resolved
      # once in the same subprocess as the paths above rather than a second
      # python call — --expected makes a component that never wrote a
      # beacon at all (fleet_role_drift, receipt_conversion_rejections)
      # surface as absent instead of being silently omitted from this
      # digest; --parked keeps learning_loop/intelligence_daemon (parked by
      # operator decision, PARKED_COMPONENTS) out of the "NOT ok" list below.
      _VNX_EXPECTED_BEACONS="$(printf '%s\n' "$_VNX_PATHS_OUT" | sed -n 3p)"
      _VNX_PARKED_BEACONS="$(printf '%s\n' "$_VNX_PATHS_OUT" | sed -n 4p)"
    fi

    # Role check and inbox summary, one interpreter start (scripts/lib/sessionstart_t0_probe.py).
    # Both must run in THIS process: the actor class is this session's, not a detached builder's.
    T0_INBOX=""
    _PROBE_OUT=""
    if [ -n "$_VNX_PY" ] && [ -f "$_VNX_SCRIPTS_ROOT/lib/sessionstart_t0_probe.py" ]; then
      _PROBE_OUT="$("$_VNX_PY" "$_VNX_SCRIPTS_ROOT/lib/sessionstart_t0_probe.py" "$_VNX_STATE_DIR" 2>/dev/null || true)"
    fi
    if [ -n "$_PROBE_OUT" ] && echo "$_PROBE_OUT" | jq -e 'type == "object"' >/dev/null 2>&1; then
      T0_ROLE_LINE=$(echo "$_PROBE_OUT" | jq -r '.role_line // "T0 ROLE UNCHECKED: the probe returned no role_line"')
      T0_INBOX=$(echo "$_PROBE_OUT" | jq -r '.inbox_text // "operator inbox: could not be read (the probe returned no inbox_text); NOT the same as no open questions"')
    else
      T0_INBOX="operator inbox: could not be read (the session probe did not run or returned no JSON); NOT the same as no open questions"
    fi
    # Why a state file gave no number, in at most six words. $1 = file, $2 = the reason when the file itself is sound.
    _vnx_why_unmeasured() {
      if [ ! -f "$1" ]; then echo "${1##*/} is absent"
      elif ! command -v jq &>/dev/null; then echo "jq is missing"
      elif ! jq -n 1 &>/dev/null; then echo "jq failed"
      elif ! jq -e 'type == "object"' "$1" &>/dev/null; then echo "${1##*/} cannot be parsed"
      else echo "$2"; fi
    }
    if [ -n "$_VNX_STATE_DIR" ] && [ -d "$_VNX_STATE_DIR" ]; then
      # Open items digest (compact). Never a 0 that was not counted.
      _oi_file="$_VNX_STATE_DIR/open_items.json"
      _oi_counts=$(jq -er 'select((.items | type == "array") and all(.items[]; type == "object" and (.status | type == "string"))) | [.items[] | select(.status == "open") | .severity] |
        "\(length) (\(map(select(. == "blocker")) | length) blocker, \(map(select(. == "warn")) | length) warn)"' "$_oi_file" 2>/dev/null) || _oi_counts=""
      if [ -z "$_oi_counts" ]; then
        T0_OPEN_ITEMS="Open items: UNMEASURED ($(_vnx_why_unmeasured "$_oi_file" "items list missing or damaged"))"
      else
        T0_OPEN_ITEMS="Open items: ${_oi_counts}"
        _top_items=$(jq -r '[.items[] | select(.status == "open")] | sort_by(if .severity == "blocker" then 0 elif .severity == "warn" then 1 else 2 end)[:3][] | "  - [\(.severity)] \(.id): \(.title[0:100])"' "$_oi_file" 2>/dev/null || true)
        if [ -n "$_top_items" ]; then
          # Context diet: the count above is taken before the cut; the top 3 are blockers first.
          T0_OPEN_ITEMS="${T0_OPEN_ITEMS}
${_top_items}"
        fi
      fi

      # Contract-invalid counter (OI-1638): receipts that never satisfied the
      # report-body contract (§9/§14 DISPATCH_RULES.md). Read from t0_index.json.
      # Only the last day: the count over the whole ledger only grows.
      _ci_file="$_VNX_STATE_DIR/t0_index.json"
      _ci_24h=$(jq -er '.contract_invalid.last_24h | select(type == "number")' "$_ci_file" 2>/dev/null) ||
        _ci_24h="UNMEASURED ($(_vnx_why_unmeasured "$_ci_file" "field missing or damaged"))"
      T0_CONTRACT_INVALID="contract_invalid, last 24 h: ${_ci_24h}"

      # ADR-045 K-9: the count module's own line, built from the beacon ledger_health
      # writes — absent, not zeroed, when that beacon was never written.
      T0_LIFECYCLE=$(jq -r '.lifecycle.line // empty' "$_ci_file" 2>/dev/null || true)

      # OI-3660: builds without a review verdict. Nothing on `ok` or in an index without the field.
      T0_REVIEW_SILENCE=$(jq -r 'select((.review_silence.status // "ok") != "ok") | .review_silence.line // empty' "$_ci_file" 2>/dev/null || true)

      # OI-3664: a claude login that ends within days or has ended. Nothing on `good`, `unseen` or without the field.
      T0_LOGINS=$(jq -r 'select(.logins.status == "ending" or .logins.status == "ended") | .logins.line // empty' "$_ci_file" 2>/dev/null || true)

      # ADR-131 decision 5: empty without an open step or a ledger; an unreadable ledger has its own line.
      T0_SETUP=$(jq -r '.setup_steps.line // empty' "$_ci_file" 2>/dev/null || true)

      T0_STATE_SECTION="${T0_OPEN_ITEMS}
${T0_CONTRACT_INVALID}"
      if [ -n "$T0_LIFECYCLE" ]; then
        T0_STATE_SECTION="${T0_STATE_SECTION}
${T0_LIFECYCLE}"
      fi
      if [ -n "$T0_REVIEW_SILENCE" ]; then
        T0_STATE_SECTION="${T0_STATE_SECTION}
${T0_REVIEW_SILENCE}"
      fi
      if [ -n "$T0_SETUP" ]; then
        T0_STATE_SECTION="${T0_STATE_SECTION}
${T0_SETUP}"
      fi
      if [ -n "$T0_LOGINS" ]; then
        T0_STATE_SECTION="${T0_STATE_SECTION}
${T0_LOGINS}"
      fi

      # operator-vragen-tot-antwoord Q5 (ADR-076 besluit 10): the open points come from the
      # operator_inbox_summary.json the ledger writer keeps (current after every write; the
      # t0_index.json block can be hours old since SS-2). This hook only READS: it writes no
      # `presented` line and runs no `vnx inbox` command.
      if [ -n "$T0_INBOX" ]; then
        T0_STATE_SECTION="${T0_STATE_SECTION}
${T0_INBOX}"
      fi
    else
      # Not-found is a DIFFERENT state than found-but-empty (a genuinely
      # measured zero). Say so explicitly instead of falling through to a
      # "No open items data" default that would read as an ordinary quiet
      # project instead of an unresolved store — the exact fail-open this
      # fix closes.
      T0_STATE_SECTION="VNX STATE STORE NOT FOUND — open items, receipts and PR queue are UNAVAILABLE this session (UNMEASURED, not zero). Resolved path: ${_VNX_STATE_DIR:-<resolution failed: ${_VNX_RESOLVE_WHY}>}. Expected under ADR-026 at ~/.vnx-data/<project_id>/state — verify the receipt processor has run for this project."
    fi

    # ── Receipt processor: one line when it does not run or was not measured ──
    # Read live, not from t0_state.json. The alarm bounds a hang (the hook has 3 s in all).
    # A module without the command line would exit 0 in silence, hence the grep.
    _PL_PY="$_VNX_SCRIPTS_ROOT/lib/processor_liveness.py"
    _PL_UNKNOWN="Receipt processor: NOT MEASURED (code processor_liveness_unknown); whether finished reports get a receipt is unknown."
    PROCESSOR_LINE="$_PL_UNKNOWN"
    if [ -n "$_VNX_STATE_DIR" ] && [ -n "$_VNX_PY" ] && grep -qs -- '--state-dir' "$_PL_PY"; then
      PROCESSOR_LINE="$(perl -e 'alarm 1; exec @ARGV' "$_VNX_PY" "$_PL_PY" --state-dir "$_VNX_STATE_DIR" 2>/dev/null)" ||
        PROCESSOR_LINE="$_PL_UNKNOWN"
    fi

    # ── Beacon health digest (component heartbeats, D3b absence-is-loud) ──
    # Measured 30-08: 9 component beacons, 7 not "ok" (2 fail, 5 stale), and
    # none of the 5 existing readers of health_beacon.all_beacons()/
    # beacon_summary() sit in a human's path without them opening something
    # first — 2 live behind a dashboard, 2 behind a CLI, and the 5th
    # (t0_state.json, via scripts/build_t0_state.py) sat frozen for 23 days.
    # SessionStart is the one moment every session hits unprompted.
    #
    # Reuses the EXISTING scripts/health_check.py CLI (an existing
    # all_beacons() caller) via subprocess instead of importing
    # health_beacon here directly — the count of distinct call sites into
    # all_beacons()/beacon_summary() must not grow for this PR (D3b
    # dispatch). Reads live rather than through t0_state.json: that
    # projection only refreshes via build_t0_state_hook.sh, which is gated
    # on VNX_HOME (D1 poort B, unmerged as of this PR) — a live read here
    # cannot inherit that staleness.
    BEACON_SECTION=""
    _HEALTH_CHECK_PY="$_VNX_SCRIPTS_ROOT/health_check.py"
    if [ -n "$_VNX_DATA_DIR" ] && [ -n "$_VNX_PY" ] && [ -f "$_HEALTH_CHECK_PY" ]; then
      _HEALTH_CHECK_ARGS=(--state-dir "$_VNX_DATA_DIR" --json)
      [ -n "${_VNX_EXPECTED_BEACONS:-}" ] && _HEALTH_CHECK_ARGS+=(--expected "$_VNX_EXPECTED_BEACONS")
      [ -n "${_VNX_PARKED_BEACONS:-}" ] && _HEALTH_CHECK_ARGS+=(--parked "$_VNX_PARKED_BEACONS")
      _BEACON_JSON="$("$_VNX_PY" "$_HEALTH_CHECK_PY" "${_HEALTH_CHECK_ARGS[@]}" 2>/dev/null || true)"
      if [ -n "$_BEACON_JSON" ] && command -v jq &>/dev/null; then
        _BEACON_PARSE_OK=$(echo "$_BEACON_JSON" | jq -e '.beacons | type == "object"' >/dev/null 2>&1 && echo yes || echo no)
        if [ "$_BEACON_PARSE_OK" = "yes" ]; then
          _BEACON_TOTAL=$(echo "$_BEACON_JSON" | jq '.beacons | length' 2>/dev/null || echo "0")
          # "parked" (C2a) is an operator decision to stop expecting
          # freshness, not a defect — excluded from the NOT-ok list the same
          # way "ok" itself is.
          _BEACON_BAD=$(echo "$_BEACON_JSON" | jq -r '
            [.beacons | to_entries[] | select(.value.health != "ok" and .value.health != "parked")]
            | sort_by(if .value.health == "fail" then 0 elif .value.health == "corrupt" then 1 elif .value.health == "absent" then 2 else 3 end)
            | .[] | "  - [\(.value.health)] \(.key): age \(.value.age_seconds // "unknown")s"
          ' 2>/dev/null || true)
          # Context diet: the count is taken before the cut; worst first (fail, corrupt, absent, then the rest).
          _BEACON_BAD_COUNT=$(echo "$_BEACON_BAD" | grep -c . || true)
          if [ "$_BEACON_BAD_COUNT" -gt 5 ] 2>/dev/null; then
            _BEACON_BAD="$(echo "$_BEACON_BAD" | sed -n 1,5p)
  - (+$((_BEACON_BAD_COUNT - 5)) more: health_check.py --json)"
          fi
          if [ "$_BEACON_TOTAL" -eq 0 ] 2>/dev/null; then
            BEACON_SECTION="Beacon health: 0 component beacons found (UNMEASURED: never ran = nothing to report)."
          elif [ "$_BEACON_BAD_COUNT" -gt 0 ] 2>/dev/null; then
            BEACON_SECTION="Beacon health: ${_BEACON_TOTAL} components, ${_BEACON_BAD_COUNT} NOT ok
$_BEACON_BAD"
          else
            BEACON_SECTION="Beacon health: ${_BEACON_TOTAL} components, all ok"
          fi
        else
          BEACON_SECTION="BEACON HEALTH UNAVAILABLE this session (UNMEASURED, not zero) — health_check.py did not return a beacons object."
        fi
      else
        BEACON_SECTION="BEACON HEALTH UNAVAILABLE this session (UNMEASURED, not zero) — health_check.py produced no output, or jq is missing."
      fi
    else
      BEACON_SECTION="BEACON HEALTH UNAVAILABLE this session (UNMEASURED, not zero) — data dir unresolved or scripts/health_check.py missing."
    fi

    # ── Producer freshness findings (OI-1460: a melder existed, no consumer read it) ──
    # scripts/lib/producer_freshness.py already detects the exact failure
    # OI-1460 names: "Geen enkele controle gaat af wanneer een poort STOPT met
    # produceren" — it groups activity per producer KEY (per gate name, per
    # metric, per dispatch-id prefix) and flags a key whose newest record is
    # older than its own cadence. It runs on a schedule and writes every
    # finding to producer_freshness.ndjson, plus a heartbeat on every run. But
    # nothing previously read that back: hooks/monitor_tripwire.sh only checks
    # the HEARTBEAT FILE'S AGE (is the monitor itself alive), and the Beacon
    # health block above only shows producer_freshness_monitor's own derived
    # health (ok/stale) as one beacon among many — never WHAT the sweep found.
    # Measured live 2026-09-04 in this repo's own store: the beacon read
    # [stale] with details.findings_count=10, and inside
    # producer_freshness.ndjson for that same run one of the ten was
    # review_gate_obligations/codex_gate silent for 24.88 days — a real gate
    # that stopped producing, invisible without opening the NDJSON by hand.
    # Reuses the existing CLI (scripts/producer_freshness_monitor.py) via
    # subprocess, same convention as health_check.py/session_state_freshness.py
    # above: --latest-findings runs NO new sweep and writes nothing, it only
    # reads back whatever the last scheduled sweep already persisted — cheap
    # enough for this hot path, unlike a full sweep (directory globs, sqlite
    # queries, a launchd harvest) which stays a scheduled batch job.
    PRODUCER_FINDINGS_SECTION=""
    _PF_MONITOR_PY="$_VNX_SCRIPTS_ROOT/producer_freshness_monitor.py"
    if [ -n "$_VNX_STATE_DIR" ] && [ -n "$_VNX_PY" ] && [ -f "$_PF_MONITOR_PY" ]; then
      _PF_JSON="$("$_VNX_PY" "$_PF_MONITOR_PY" --state-dir "$_VNX_STATE_DIR" --latest-findings 2>/dev/null || true)"
      if [ -n "$_PF_JSON" ] && command -v jq &>/dev/null; then
        _PF_PARSE_OK=$(echo "$_PF_JSON" | jq -e '.swept | type == "boolean"' >/dev/null 2>&1 && echo yes || echo no)
        if [ "$_PF_PARSE_OK" = "yes" ]; then
          _PF_SWEPT=$(echo "$_PF_JSON" | jq -r '.swept')
          if [ "$_PF_SWEPT" = "true" ]; then
            _PF_COUNT=$(echo "$_PF_JSON" | jq -r '.findings_count // 0')
            _PF_RUN_ID=$(echo "$_PF_JSON" | jq -r '.run_id // "unknown"')
            if [ "$_PF_COUNT" -gt 0 ] 2>/dev/null; then
              # Context diet: the count is taken before the cut; longest silence (or never written) first.
              _PF_LINES=$(echo "$_PF_JSON" | jq -r '
                (.findings | sort_by(-(.silence_days // 1e9))) as $f
                | ($f[:3][] | "  - [\(.kind)] \(.producer)/\(.key): " +
                (if .silence_days then "\(.silence_days)d silent (cadence \(.cadence_seconds // "unknown")s)" else "never written" end)),
                (if ($f | length) > 3 then "  - (+\(($f | length) - 3) more: producer_freshness_monitor.py --latest-findings)" else empty end)
              ' 2>/dev/null || true)
              PRODUCER_FINDINGS_SECTION="Producer freshness: ${_PF_COUNT} silent producer key(s) at last sweep (run ${_PF_RUN_ID})
$_PF_LINES"
            else
              PRODUCER_FINDINGS_SECTION="Producer freshness: last sweep (run ${_PF_RUN_ID}) found 0 silent producer keys"
            fi
          else
            PRODUCER_FINDINGS_SECTION="PRODUCER FRESHNESS UNAVAILABLE this session (UNMEASURED, not zero) — no sweep ever persisted."
          fi
        else
          PRODUCER_FINDINGS_SECTION="PRODUCER FRESHNESS UNAVAILABLE this session (UNMEASURED, not zero) — producer_freshness_monitor.py did not return a swept field."
        fi
      else
        PRODUCER_FINDINGS_SECTION="PRODUCER FRESHNESS UNAVAILABLE this session (UNMEASURED, not zero) — producer_freshness_monitor.py produced no output, or jq is missing."
      fi
    else
      PRODUCER_FINDINGS_SECTION="PRODUCER FRESHNESS UNAVAILABLE this session (UNMEASURED, not zero) — state dir unresolved or scripts/producer_freshness_monitor.py missing."
    fi

    # ── State artifact freshness (golf 3A, absence-is-loud #1, OI-1512 fix-forward) ──
    # T0 reads a handful of point-in-time snapshots at SessionStart (t0_state.json,
    # open_items.json, dashboard_status.json) with nothing surfacing how old they
    # are. Measured 2026-08-29: a session orchestrated a merge against a 22-day-old t0_state.json
    # (dashboard_status.json 63 days) and nobody
    # noticed until the merge itself. scripts/lib/session_state_freshness.py reads
    # each file's own declared timestamp (falling back to mtime), same precedent as
    # t0_state_health.py, and classifies missing/stale/fresh/unknown — three real
    # branches, never conflating "never populated" with "went stale". Reused here via
    # subprocess exactly like health_check.py above, not reimplemented inline.
    FRESHNESS_SECTION=""
    _FRESHNESS_PY="$_VNX_SCRIPTS_ROOT/lib/session_state_freshness.py"
    if [ -n "$_VNX_STATE_DIR" ] && [ -n "$_VNX_PY" ] && [ -f "$_FRESHNESS_PY" ]; then
      _EXCL_ROOT="${PROJECT_ROOT:-${PWD%/.claude/terminals/T0}}"
      _FRESHNESS_JSON="$("$_VNX_PY" "$_FRESHNESS_PY" --state-dir "$_VNX_STATE_DIR" --project-root "$_EXCL_ROOT" --json 2>/dev/null || true)"
      # An older fabric than this copied hook does not know --project-root.
      [ -n "$_FRESHNESS_JSON" ] || _FRESHNESS_JSON="$("$_VNX_PY" "$_FRESHNESS_PY" --state-dir "$_VNX_STATE_DIR" --json 2>/dev/null || true)"
      if [ -n "$_FRESHNESS_JSON" ] && command -v jq &>/dev/null; then
        _FRESHNESS_PARSE_OK=$(echo "$_FRESHNESS_JSON" | jq -e '.artifacts | type == "object"' >/dev/null 2>&1 && echo yes || echo no)
        if [ "$_FRESHNESS_PARSE_OK" = "yes" ]; then
          _FRESHNESS_ANY_STALE=$(echo "$_FRESHNESS_JSON" | jq -r '.any_stale')
          _FRESHNESS_ANY_PARKED=$(echo "$_FRESHNESS_JSON" | jq -r '.any_parked // false')
          _FRESHNESS_ALL_AGED=$(echo "$_FRESHNESS_JSON" | jq -r '[.artifacts[].status] | length > 0 and all(. == "fresh" or . == "parked")' 2>/dev/null || echo false)
          # "parked" = the artifact's producer is parked by operator decision
          # (beacon_register.PARKED_ARTIFACTS). It is not hidden: the age (or
          # "not found") and the reason stay on the line, so the reader sees how
          # old it is and why that is allowed. It does not count toward BLOCKED.
          _FRESHNESS_LINES=$(echo "$_FRESHNESS_JSON" | jq -r '
            .artifacts | to_entries | sort_by(.key)[] |
            if .value.status == "missing" then "  - [missing] \(.key): not found"
            elif .value.status == "unknown" then "  - [unknown] \(.key): timestamp unreadable"
            elif .value.status == "parked" then "  - [PARKED] \(.key): \(if .value.age_human then "age \(.value.age_human)" else "not found" end) — \((.value.reason // "no reason given")[0:100])"
            elif .value.status == "stale" then "  - [STALE] \(.key): age \(.value.age_human), limit \(.value.threshold_hours | tostring | sub("\\.0$"; ""))h (source: \(.value.source))"
            else "  - [fresh] \(.key): age \(.value.age_human), limit \(.value.threshold_hours | tostring | sub("\\.0$"; ""))h"
            end
          ')
          # Expired test exclusions: shown, never BLOCKED; silent without a list.
          _EXCL_LIST=no; [ -e "$_EXCL_ROOT/scripts/ci/test_exclusions.txt" ] && _EXCL_LIST=yes
          _EXCL_UNKNOWN="  - [unknown] test exclusions: the list could not be read"
          _EXCL_LINES=$(echo "$_FRESHNESS_JSON" | jq -r --arg list "$_EXCL_LIST" --arg unknown "$_EXCL_UNKNOWN" '
            .expired_exclusions as $e |
            if ($e | type) == "array" then
              ($e[:5][] | "  - [EXPIRED EXCLUSION] \(.row): ended \(.until), \(.days) days ago (\(.oi)): repair it, remove the test in a PR, or ask the operator"),
              (if ($e | length) > 5 then "  - (+\(($e | length) - 5) more expired exclusions)" else empty end)
            elif has("expired_exclusions") or $list == "yes" then $unknown
            else empty end
          ' 2>/dev/null || echo "$_EXCL_UNKNOWN")
          [ -z "$_EXCL_LINES" ] || _FRESHNESS_LINES="$_FRESHNESS_LINES
$_EXCL_LINES"
          if [ "$_FRESHNESS_ANY_STALE" = "true" ]; then
            FRESHNESS_SECTION="STATE FRESHNESS: BLOCKED — one or more session-start artifacts are older than their own limit (listed per artifact below; see scripts/lib/session_state_freshness.py for the measurements the limits are based on). DO NOT dispatch, merge, or close deliverables on the strength of this state — refresh it, or independently re-verify the specific facts it claims, before acting on it.
$_FRESHNESS_LINES"
          elif [ "$_FRESHNESS_ALL_AGED" != "true" ]; then
            FRESHNESS_SECTION="STATE FRESHNESS: young where measured - a [missing] or [unknown] file below has no age; this says nothing about whether the values are true
$_FRESHNESS_LINES"
          elif [ "$_FRESHNESS_ANY_PARKED" = "true" ]; then
            FRESHNESS_SECTION="STATE FRESHNESS: young (PARKED ones are an operator decision) - this says nothing about whether the values are true
$_FRESHNESS_LINES"
          else
            FRESHNESS_SECTION="STATE FRESHNESS: young - every session-start file is within its own age limit; this says nothing about whether the values are true
$_FRESHNESS_LINES"
          fi
        else
          FRESHNESS_SECTION="STATE FRESHNESS UNAVAILABLE this session (UNMEASURED, not zero) — session_state_freshness.py did not return an artifacts object."
        fi
      else
        FRESHNESS_SECTION="STATE FRESHNESS UNAVAILABLE this session (UNMEASURED, not zero) — session_state_freshness.py produced no output, or jq is missing."
      fi
    else
      FRESHNESS_SECTION="STATE FRESHNESS UNAVAILABLE this session (UNMEASURED, not zero) — state dir unresolved or scripts/lib/session_state_freshness.py missing."
    fi

    # ── Role-loaded alarm (a T0 without its role must say so at the top) ──
    # The canonical T0 role (role-orchestrator.md) reaches a Claude session only
    # through an `@role-orchestrator.md` import in this directory's CLAUDE.md.
    # Found 24-09 (operator): SEOcrawler_v2 ran T0 sessions without that import
    # from 16-07 (an uncommitted edit had dropped the line) and every rule the
    # role carries, "no subagents" included, was simply absent. Nothing said so
    # until the six-hourly scripts/fleet_role_drift.py sweep, and that only as a
    # beacon.
    #
    # The measurement is fleet_role_drift's own reach axis (--reach), not a second
    # copy of it. The engine is looked up under $_VNX_SCRIPTS_ROOT, the one scripts
    # root this hook resolves above (hook-relative, then $VNX_HOME, then the
    # installed fabric). This file is COPIED into <project>/.claude/hooks/ by
    # bootstrap_hooks, so a lookup anchored on the hook alone would be dead in
    # exactly the projects that need the alarm; the shared root is not, and it
    # keeps this hook on a single locator.
    #
    # A warning, never a block: the session runs on. A check that cannot be run
    # says so instead of passing (UNMEASURED, not zero), like every block above.
    ROLE_ALARM=""
    _ROLE_DRIFT_PY="$_VNX_SCRIPTS_ROOT/fleet_role_drift.py"
    _ROLE_REACH_JSON=""
    if [ -n "$_VNX_PY" ] && [ -f "$_ROLE_DRIFT_PY" ]; then
      _ROLE_REACH_JSON="$("$_VNX_PY" "$_ROLE_DRIFT_PY" --reach "$PWD" 2>/dev/null || true)"
    fi
    case "$_ROLE_REACH_JSON" in
      *'"ok": true'*)
        ;;
      *'"ok": false'*)
        _ROLE_REASON=""
        if command -v jq &>/dev/null; then
          _ROLE_REASON="$(echo "$_ROLE_REACH_JSON" | jq -r '.reason // empty' 2>/dev/null || true)"
        fi
        ROLE_ALARM="ROLE NOT LOADED: deze T0 draait zonder de canonieke rol.
${_ROLE_REASON:+$_ROLE_REASON
}De rol staat in role-orchestrator.md en komt alleen in je context via de regel @role-orchestrator.md in ${PWD}/CLAUDE.md. Zonder die regel geldt geen enkele regel uit de rol. Zet de regel terug bovenaan CLAUDE.md (vnx role sync doet dat niet: het ververst alleen het bestand). Meld dit in je eerste antwoord aan de operator. Dit is een waarschuwing, de sessie loopt door."
        ;;
      *)
        ROLE_ALARM="ROLE CHECK UNAVAILABLE this session (UNMEASURED, not zero). fleet_role_drift.py was not reachable from this hook or returned no verdict. Whether this T0 loads the canonical role is unknown: check that ${PWD}/CLAUDE.md contains the line @role-orchestrator.md."
        ;;
    esac

    # ── T0 Orchestrator playbook body (in-context injection) ────────────
    # t0-orchestrator is intentionally not model-invocable
    # (disable-model-invocation: true, A-4 hardening), so its content has to
    # reach T0 some other way. A CLAUDE.md `@`-import of the skill body
    # works for a git-tracked project file but trips Claude Code's
    # external-CLAUDE.md-import trust prompt on a fresh autonomous spawn (F1,
    # 2026-07-16 live smoke test) — nobody is there to answer that prompt, so
    # the session just hangs. Reading the body here instead and returning it
    # as hook additionalContext reaches the same content without any import
    # or Skill-tool call, and without ever triggering that prompt. Fail-soft:
    # an absent SKILL.md just means an unchanged (shorter) context, not a
    # hook error — and each hook run recomputes this fresh from disk, so
    # nothing accumulates across repeated SessionStart fires (/clear, etc).
    # The playbook path comes from t0_playbook.resolve() (ADR-058) and from
    # nowhere else: the hook keeps no source list of its own. The resolver runs
    # from the scripts root picked above, so its fabric step is this hook's own
    # fabric. Missing is loud but not fatal: no body, one MISSING line that names
    # every probed step, exit 0 (a failing SessionStart hook blocks the session).
    T0_SKILL_BODY=""
    T0_PLAYBOOK_LINE=""
    if [ -n "$PROJECT_ROOT" ]; then
      _T0_PB_OUT=""
      if [ -n "$_VNX_SCRIPTS_ROOT" ] && [ -n "$_VNX_PY" ]; then
        _T0_PB_OUT="$("$_VNX_PY" -c "
import sys
sys.path.insert(0, sys.argv[1])
import t0_playbook as tp
r = tp.resolve(sys.argv[2])
print(r.state)
print(r.path or '')
print(r.source_id or '')
print('true' if r.degraded else 'false')
print('; '.join(r.probed))
" "$_VNX_SCRIPTS_ROOT/lib" "$PROJECT_ROOT" 2>/dev/null)" || _T0_PB_OUT=""
      fi
      _T0_PB_STATE="$(printf '%s\n' "$_T0_PB_OUT" | sed -n 1p)"
      _T0_PB_PATH="$(printf '%s\n' "$_T0_PB_OUT" | sed -n 2p)"
      _T0_PB_SOURCE="$(printf '%s\n' "$_T0_PB_OUT" | sed -n 3p)"
      _T0_PB_DEGRADED="$(printf '%s\n' "$_T0_PB_OUT" | sed -n 4p)"
      _T0_PB_PROBED="$(printf '%s\n' "$_T0_PB_OUT" | sed -n 5p)"
      if [ "$_T0_PB_STATE" = "ok" ] && [ -n "$_T0_PB_PATH" ] && [ -f "$_T0_PB_PATH" ]; then
        T0_SKILL_BODY="$(cat "$_T0_PB_PATH" 2>/dev/null || true)"
        T0_PLAYBOOK_LINE="Playbook file (Read it if '# T0 Orchestrator' is not in context): $_T0_PB_PATH (source: $_T0_PB_SOURCE)"
        if [ "$_T0_PB_DEGRADED" = "true" ]; then
          T0_PLAYBOOK_LINE="$T0_PLAYBOOK_LINE DEGRADED: a project copy, not the fabric source"
        fi
      else
        if [ -z "$_T0_PB_OUT" ]; then
          _T0_PB_PROBED="resolver not run (${_VNX_RESOLVE_WHY:-no scripts root})"
        fi
        T0_PLAYBOOK_LINE="T0 PLAYBOOK SOURCE MISSING: no playbook resolved. Probed: $_T0_PB_PROBED. Do not orchestrate from memory."
      fi
    fi

    ADDITIONAL_CONTEXT="${ROLE_ALARM:+$ROLE_ALARM

}T0 Master Orchestrator Active${PROJECT_NAME:+ — $PROJECT_NAME}${T0_PLAYBOOK_LINE:+
$T0_PLAYBOOK_LINE}${T0_ROLE_LINE:+
$T0_ROLE_LINE}
Model-invocable skills: @horizon @planner @panel @fabric-reference
Operator-only skills: @t0-orchestrator @architect. Registry: skills/skills.yaml or \$VNX_SKILLS_DIR/skills.yaml

$FRESHNESS_SECTION

$T0_STATE_SECTION

${PROCESSOR_LINE:+$PROCESSOR_LINE
}$BEACON_SECTION

$PRODUCER_FINDINGS_SECTION${T0_SKILL_BODY:+

---
$T0_SKILL_BODY}"
    ;;
esac

# ── Output JSON for Claude Code ──────────────────────────────────────
# A jq that is missing or fails must not cost the session its text: then sed and awk build the JSON.
if ! _HOOK_JSON="$(echo "$ADDITIONAL_CONTEXT" | jq -Rs '{
    hookSpecificOutput: {
      hookEventName: "SessionStart",
      additionalContext: .
    }
  }' 2>/dev/null)" || [ -z "$_HOOK_JSON" ]; then
  ESCAPED_CONTEXT=$(echo "$ADDITIONAL_CONTEXT" | LC_ALL=C tr -d '\000-\010\013-\037' | \
    LC_ALL=C sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e $'s/\t/\\\\t/g' | LC_ALL=C awk '{printf "%s\\n", $0}')
  _HOOK_JSON="{\"hookSpecificOutput\":{\"hookEventName\":\"SessionStart\",\"additionalContext\":\"$ESCAPED_CONTEXT\"}}"
fi
printf '%s\n' "$_HOOK_JSON"
