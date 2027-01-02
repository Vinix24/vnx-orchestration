#!/usr/bin/env bash
# VNX Command: dispatch
# Sourced by bin/vnx — delivers a dispatch .md file to a VNX worker.
#
# The single-entry door (dispatch_cli.py) is the only lane (ADR-106). The raw-file form
# (`vnx dispatch <file.md>`) is REFUSED per ADR-025: stage it (vnx dispatch stage ...) and run
# vnx dispatch <pending-id> instead.
#
# All variables from bin/vnx (VNX_HOME, VNX_DATA_DIR, VNX_STATE_DIR,
# VNX_DISPATCH_DIR, VNX_PYTHON, log, err) are available when this runs.
# Fallback keeps this file safe if ever sourced outside bin/vnx directly.
VNX_PYTHON="${VNX_PYTHON:-python3}"

# ADR-106 refusal of the retired rollback keys. Resolved RELATIVE to this file (not VNX_HOME)
# so it resolves even under a test/stub VNX_HOME.
# shellcheck source=../lib/retired_dispatch_keys.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/../lib" && pwd)/retired_dispatch_keys.sh"

# ── Helpers ────────────────────────────────────────────────────────────────

# _d_valid_dispatch_id — the ONE id-safety predicate (P0-2 traversal guard).
# Returns 0 iff $1 is a safe dispatch/pending id: no '/', no '..', matches the id regex.
# Centralized so _d_is_staged_form and _d_single_entry_dispatch never drift on the guard
# (ADR-025 / door-flip D1).
_d_valid_dispatch_id() {
  local id="${1:-}"
  [[ "$id" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$ ]] || return 1
  # The regex already forbids '/'; reject any '..' segment explicitly (defense in depth).
  case "$id" in *..*) return 1 ;; esac
  return 0
}

# _d_is_staged_form — decide whether the args address the single-entry DOOR (staged forms)
# vs the raw-file form, which cmd_dispatch refuses (ADR-025). Door (return 0):
# --spec-file / --force-release-lock / -h/--help (door operations), no positional (door owns
# the "requires" error), OR a first positional that resolves to an existing pending bundle.
# Raw (return 1): a path (contains '/' or ends '.md' without a bundle), or a bare slug with
# no staged bundle. Bundle-existence is checked BEFORE the '.md' heuristic so a pending-id that
# legally ends in '.md' still routes to the door. set -u-safe: every $next peek is guarded.
_d_is_staged_form() {
  local a
  # 1. door-only flags anywhere → door.
  for a in "$@"; do
    case "$a" in
      --spec-file|--spec-file=*|--force-release-lock|--force-release-lock=*|-h|--help)
        return 0 ;;
    esac
  done
  # 2. first non-flag token, skipping value-taking flags (the COMPLETE raw-form set:
  #    --terminal/-t, --model/-m, --adapter). '--' ends options; the next token is positional.
  local first="" expect_val=0 seen_ddash=0
  for a in "$@"; do
    if [ "$seen_ddash" -eq 1 ]; then first="$a"; break; fi
    if [ "$expect_val" -eq 1 ]; then expect_val=0; continue; fi
    case "$a" in
      --) seen_ddash=1; continue ;;
      --terminal|-t|--model|-m|--adapter) expect_val=1; continue ;;
      --terminal=*|--model=*|--adapter=*|--dry-run|-n) continue ;;
      --*|-*) continue ;;
      *) first="$a"; break ;;
    esac
  done
  # 3. no positional (flags only / value-flag-without-value at end) → door owns the messaging.
  [ -n "$first" ] || return 0
  # 4. classify the token. A path is unambiguously the raw form (ids never contain '/').
  case "$first" in */*) return 1 ;; esac
  # Bundle wins over the .md heuristic (a pending-id may legally end in .md).
  if _d_valid_dispatch_id "$first" \
     && [ -f "${VNX_DISPATCH_DIR}/pending/${first}/dispatch-spec.json" ]; then
    return 0
  fi
  return 1
}

# ── Single-entry dispatch (the door; ADR-106) ─────────────────────────────

_d_single_entry_dispatch() {
  # Accepts --spec-file <abs> or <pending-id> (resolved to its bundle's dispatch-spec.json).
  # The retired rollback keys are refused by the caller (ADR-106) — not re-checked here.
  local spec_file=""
  local dry_run_flag=""
  local pending_id=""
  local force_release_class=""
  # OI-1639: door flags this wrapper does not itself enumerate (--refire,
  # --reopen-lane, --reopen-reason, --override-stop-conditions, --track, ...) are
  # collected here and passed through verbatim below — the door is the single
  # source of truth on which flags it accepts, this wrapper is not a second list.
  local -a extra_door_args=()

  while [ "$#" -gt 0 ]; do
    case "$1" in
      --spec-file)
        # P1 (PR-4c): guard $2 so a trailing `--spec-file` with no value emits a
        # clean gate error instead of aborting the shell under `set -u`.
        if [ -z "${2:-}" ]; then
          err "[dispatch] single-entry gate: --spec-file requires a path argument"
          return 1
        fi
        spec_file="$2"; shift 2 ;;
      --spec-file=*)
        spec_file="${1#*=}"; shift ;;
      --dry-run|-n)
        dry_run_flag="--dry-run"; shift ;;
      --force-release-lock)
        # Optional positional after the flag: next arg without leading -- is class name.
        if [ -n "${2:-}" ] && [[ "${2:-}" != --* ]]; then
          force_release_class="$2"; shift
        else
          force_release_class="claude-tmux"
        fi
        shift ;;
      --force-release-lock=*)
        force_release_class="${1#*=}"; shift ;;
      -h|--help)
        cat <<HELP
Usage: vnx dispatch [--spec-file <abs>] [--dry-run]
       vnx dispatch <pending-id> [--dry-run]
       vnx dispatch --force-release-lock [<class>]
       vnx dispatch cancel <dispatch-id> --reason "<text>" [--attempt N]

Single-entry gate (the default lane). Staged forms route through the door:
  --spec-file <abs>            Absolute path to dispatch-spec.json
  <pending-id>                 Dispatch ID resolved to dispatches/pending/<id>/dispatch-spec.json
  --dry-run                    Print plan + fingerprint; spawn nothing
  (The raw 'vnx dispatch <file.md>' form is REFUSED per ADR-025: the door is the only
   lane. Stage it to a pending-id first.)
  --force-release-lock [CLASS] Release stale serial lock for CLASS (default: claude-tmux).
                               Prints prior holder pid+dispatch_id; removes lock file.
                               Does NOT kill the holder — use the printed pid if needed.
  cancel <dispatch-id>         Stop a running builder; the literal id 'cancel' needs --spec-file.
  The retired rollback keys (ADR-106, scripts/lib/retired_dispatch_keys.py) refuse with
  retired_key when set to any value.

Any other --flag (with its value, if any) is passed through verbatim to the door
(dispatch_cli.py), which decides whether it recognizes it — e.g. --refire REASON,
--reopen-lane PROVIDER, --reopen-reason REASON, --override-stop-conditions REASON,
--track TRACK_ID, --max-live N.

Headless lane: set allow_headless=true + headless_reason in dispatch-spec.json.
  Billing is auth-derived, not lane-derived (dispatch_plan.claude_auth_is_api_metered):
  without an own ANTHROPIC_API_KEY/ANTHROPIC_BASE_URL a headless dispatch bills as
  "subscription", not "api_metered".
  The --terminal / --model / --adapter overrides belonged to the raw-file form (refused
  per ADR-025) and are refused with a staged form; VNX_ADAPTER and VNX_AUTO_ROUTE have no
  effect here.
HELP
        return 0 ;;
      --terminal|-t|--terminal=*|--model|-m|--model=*|--adapter|--adapter=*)
        # These are legacy raw-file overrides; a staged <pending-id>/--spec-file carries
        # terminal/model/adapter in its spec, so the combination is invalid. Give a clear,
        # actionable error instead of the generic unknown-flag reject.
        err "[dispatch] single-entry gate: '${1%%=*}' is a legacy raw-file override; it is not valid with a staged <pending-id> (the spec already defines terminal/model/adapter). Drop the flag."
        return 1 ;;
      --*=*)
        extra_door_args+=("$1"); shift ;;
      --*)
        # Unknown-to-THIS-WRAPPER door flag: pass it (and its value, if any) through
        # verbatim to dispatch_cli.py, which decides whether IT recognizes it. Every
        # such flag today (--refire, --reopen-lane, --reopen-reason,
        # --override-stop-conditions, --track) takes a value, so a following token
        # that doesn't itself look like a flag is consumed as that value.
        extra_door_args+=("$1")
        if [ -n "${2:-}" ] && [[ "${2:-}" != -* ]]; then
          extra_door_args+=("$2"); shift 2
        else
          shift
        fi
        ;;
      -*)
        err "[dispatch] single-entry gate: unknown flag: $1"
        return 1 ;;
      *)
        if [ -n "$pending_id" ]; then
          err "[dispatch] single-entry gate: unexpected positional argument: $1"
          return 1
        fi
        pending_id="$1"; shift ;;
    esac
  done

  # --force-release-lock: operator escape, independent of spec-file.
  if [ -n "$force_release_class" ]; then
    local dispatch_cli_script="${VNX_HOME}/scripts/lib/dispatch_cli.py"
    if [ ! -f "$dispatch_cli_script" ]; then
      err "[dispatch] single-entry gate: dispatch_cli.py not found: $dispatch_cli_script"
      return 1
    fi
    log "[dispatch] force-release-lock: class=$force_release_class"
    PYTHONPATH="${VNX_HOME}/scripts/lib${PYTHONPATH:+:${PYTHONPATH}}" \
      "$VNX_PYTHON" "$dispatch_cli_script" --force-release-lock "$force_release_class"
    return $?
  fi

  if [ -z "$spec_file" ]; then
    if [ -z "$pending_id" ]; then
      err "[dispatch] single-entry gate: requires --spec-file <abs> or <pending-id>"
      return 1
    fi
    # P0-2: validate pending-id format BEFORE interpolation into path (traversal guard).
    # Uses the centralized _d_valid_dispatch_id predicate (shared with _d_is_staged_form + the hint).
    if ! _d_valid_dispatch_id "$pending_id"; then
      err "[dispatch] single-entry gate: invalid pending-id format (must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$, no '..'): $pending_id"
      return 1
    fi
    local candidate="${VNX_DISPATCH_DIR}/pending/${pending_id}/dispatch-spec.json"
    if [ ! -f "$candidate" ]; then
      err "[dispatch] single-entry gate: dispatch-spec.json not found: $candidate"
      return 1
    fi
    spec_file="$candidate"
  fi

  if [ ! -f "$spec_file" ]; then
    err "[dispatch] single-entry gate: spec file not found: $spec_file"
    return 1
  fi

  local dispatch_cli_script="${VNX_HOME}/scripts/lib/dispatch_cli.py"
  if [ ! -f "$dispatch_cli_script" ]; then
    err "[dispatch] single-entry gate: dispatch_cli.py not found: $dispatch_cli_script"
    return 1
  fi

  log "[dispatch] single-entry gate: spec=$spec_file"

  # P1-#7: no trailing colon (avoids CWD on sys.path when PYTHONPATH is unset)
  PYTHONPATH="${VNX_HOME}/scripts/lib${PYTHONPATH:+:${PYTHONPATH}}" \
    "$VNX_PYTHON" "$dispatch_cli_script" --spec-file "$spec_file" ${dry_run_flag:+--dry-run} \
    ${extra_door_args[@]+"${extra_door_args[@]}"}
  return $?
}

# ── Main command ───────────────────────────────────────────────────────────

cmd_dispatch() {
  # OI-1639: `vnx dispatch stage ...` is a STAGE-ONLY entry (dispatch_bridge.py stage):
  # it never fires — it writes a dispatch-spec.json bundle and prints its path, for an
  # operator to promote through the door afterwards. Checked before the routing split
  # below (staging is always available).
  if [ "${1:-}" = "stage" ]; then
    shift
    local bridge_script="${VNX_HOME}/scripts/lib/dispatch_bridge.py"
    if [ ! -f "$bridge_script" ]; then
      err "[dispatch] stage: dispatch_bridge.py not found: $bridge_script"
      return 1
    fi
    PYTHONPATH="${VNX_HOME}/scripts/lib${PYTHONPATH:+:${PYTHONPATH}}" \
      "$VNX_PYTHON" "$bridge_script" stage "$@"
    return $?
  fi

  if [ "${1:-}" = "cancel" ]; then  # ADR-112: here, so a retired key in the environment can never block a cancel
    shift
    PYTHONPATH="${VNX_HOME}/scripts/lib${PYTHONPATH:+:${PYTHONPATH}}" \
      "$VNX_PYTHON" "${VNX_HOME}/scripts/lib/dispatch_cancel_cli.py" "$@"
    return $?
  fi

  # Routing (also documented in --help). The door owns STAGED forms only:
  #   staged form (--spec-file / <pending-id> with a bundle / --force-release-lock)
  #       -> DOOR (_d_single_entry_dispatch)
  #   raw form (a path, *.md, or a bare slug without a bundle)
  #       -> REFUSED (exit 1, stderr tells the caller to stage first; ADR-025)
  # ADR-106: a set retired key refuses here, before the door takes its claim.
  vnx_refuse_retired_dispatch_keys "$VNX_PYTHON" || return 1
  if _d_is_staged_form "$@"; then
    _d_single_entry_dispatch "$@"
    return $?
  fi
  # Past here = the raw-file form, refused per ADR-025: the door is the only lane. Fires before
  # file resolution, so a not-found file or --dry-run does not change the outcome.
  err "[dispatch] raw-file dispatch (vnx dispatch <file.md>) is refused: the single-entry door is the only lane (ADR-025). Stage it first — vnx dispatch stage --instruction <file.md> --dispatch-id <id> --role <role> --slot <TX> (or python3 scripts/lib/dispatch_bridge.py stage --instruction <file.md> --dispatch-id <id> --role <role> --slot <TX>) — then run vnx dispatch <pending-id>."
  return 1
}
