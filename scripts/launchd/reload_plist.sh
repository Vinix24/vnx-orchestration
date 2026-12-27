#!/usr/bin/env bash
# Generic launchd plist reload helper.
#
# Usage: bash scripts/launchd/reload_plist.sh <name> [project_id]
#   <name>        — plist filename without .plist extension
#                   e.g. com.vnx.conversation-analyzer
#   [project_id]  — optional; only consulted when <name>'s template Label
#                    contains the ${VNX_PROJECT_ID} placeholder (e.g.
#                    com.vnx.gate-obligation-runner, com.vnx.receipt-processor,
#                    com.vnx.ledger-health: since OI-1942 ledger-health runs one
#                    job per project, so its project id is required and lands in
#                    the Label and in the log paths).
#                    Falls back to $VNX_PROJECT_ID, then the nearest
#                    .vnx-project-id marker walking up from $VNX_HOME.
#
# Requires $VNX_HOME to be set, or derives from script location (scripts/launchd/ → repo root).
# Substitutes ${VNX_HOME} (and, for per-project templates, ${VNX_PROJECT_ID}) in the
# plist template, then writes the resolved plist to
# ~/Library/LaunchAgents/<resolved Label>.plist and reloads it with
# `launchctl bootout` + `launchctl bootstrap` in gui/<uid>. A disabled label, or a
# disabled state that cannot be read, stops the script before anything is written.
#
# OI-1509/OI-1510: the destination filename (and the Label launchd registers)
# is derived from the TEMPLATE'S OWN resolved Label, never from the CLI <name>
# argument. Before this, every caller of this script landed at
# ~/Library/LaunchAgents/<name>.plist regardless of what the template's Label
# actually said — for a per-project template that meant two projects installing
# the SAME template collided on the SAME destination file and the SAME launchd
# Label: the second install's `launchctl unload` (the verb used then) silently tore down the first
# project's job before overwriting its file. A per-project template's Label
# now carries ${VNX_PROJECT_ID}, so two projects resolve to two different
# Labels and therefore two different destination files, and never touch each
# other's job.
#
# OI-1942: before anything is written, the engine root that becomes VNX_HOME is
# judged by scripts/lib/launchd_install_guard.py, the same rule `vnx init` applies.
# A linked worktree, a root under .vnx-data/worktrees/ and an unregistered clone are
# refused (exit non-zero, nothing written, launchctl never called).
#
# OI-1629 B: a template that declares ${VNX_PROJECT_ROOT} (the per-project worktree
# sweeper) gets the project's checkout from the registry for the resolved project id
# (scripts/lib/launchd_project_root.py). An explicit VNX_PROJECT_ROOT counts only when
# its .vnx-project-id equals that id. An unregistered project exits non-zero naming the
# project and the registry file, and nothing is written. VNX_HOME is never the fallback.
#
# A job with a KeepAlive key counts as loaded only when `launchctl print` shows it running
# with the same pid on two reads in a row. A job that does not stay up exits 1.
#
# Returns 0 on success, non-zero on failure (a refused bootstrap: its own exit code).

set -euo pipefail

if [ $# -lt 1 ] || [ $# -gt 2 ]; then
    echo "Usage: $0 <name> [project_id]" >&2
    echo "  <name>       — plist name without .plist (e.g. com.vnx.conversation-analyzer)" >&2
    echo "  [project_id] — only used for per-project templates (Label contains \${VNX_PROJECT_ID})" >&2
    exit 1
fi

TEMPLATE_NAME="$1"
PROJECT_ID_ARG="${2:-}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST_SRC="$SCRIPT_DIR/${TEMPLATE_NAME}.plist"

if [ -z "${VNX_HOME:-}" ]; then
    VNX_HOME="$(cd "$SCRIPT_DIR/../.." && pwd)"
    echo "VNX_HOME not set — using derived path: $VNX_HOME"
fi

if [ ! -f "$PLIST_SRC" ]; then
    echo "ERROR: plist template not found: $PLIST_SRC" >&2
    exit 1
fi

RELOAD_PYTHON="$(bash "$SCRIPT_DIR/vnx_reload_python.sh" "$VNX_HOME")" || exit 1

GUARD_PY="$SCRIPT_DIR/../lib/launchd_install_guard.py"
if [ ! -f "$GUARD_PY" ]; then
    echo "ERROR: install guard not found: $GUARD_PY" >&2
    exit 1
fi
"$RELOAD_PYTHON" "$GUARD_PY" "$VNX_HOME" || {
    echo "ERROR: $TEMPLATE_NAME not installed: VNX_HOME ($VNX_HOME) is not a stable engine root." >&2
    exit 1
}

# Best-effort project_id resolution: explicit arg > $VNX_PROJECT_ID env >
# nearest .vnx-project-id marker walking up from $VNX_HOME. Mirrors
# _vnx_state_project_id in scripts/lib/vnx_paths.sh (kept as a small,
# deliberate duplicate here rather than sourcing the full path resolver,
# which would re-derive VNX_HOME/VNX_DATA_DIR under this script's own
# already-resolved VNX_HOME and risk disagreeing with it).
_resolve_project_id() {
    local start_dir="$1" dir first
    if [ -n "${PROJECT_ID_ARG:-}" ]; then
        printf '%s' "$PROJECT_ID_ARG"
        return 0
    fi
    if [ -n "${VNX_PROJECT_ID:-}" ]; then
        printf '%s' "$VNX_PROJECT_ID"
        return 0
    fi
    dir="$start_dir"
    while [ -n "$dir" ]; do
        if [ -f "$dir/.vnx-project-id" ]; then
            first="$(head -1 "$dir/.vnx-project-id" 2>/dev/null | tr -d '[:space:]')"
            if [ -n "$first" ]; then
                printf '%s' "$first"
            fi
            return 0
        fi
        [ "$dir" = "/" ] && break
        dir="$(dirname "$dir")"
    done
    return 0
}

# The placeholder checks below match in the shell, never through `printf | grep -q`:
# under pipefail that pipeline ends on 141 when grep exits at the first match while
# printf is still writing (a template is just over one 4096-byte stdio chunk), and the
# check then reads as "no placeholder" on a loaded runner.
# Substitute ${VNX_HOME} first; only touch ${VNX_PROJECT_ID} for templates
# that actually declare it, so unrelated templates behave exactly as before.
RESOLVED="$(sed "s|\${VNX_HOME}|$VNX_HOME|g" "$PLIST_SRC")"

if [[ "$RESOLVED" == *'${VNX_PROJECT_ID}'* ]]; then
    PROJECT_ID="$(_resolve_project_id "$VNX_HOME")"
    if [ -z "$PROJECT_ID" ]; then
        echo "ERROR: $TEMPLATE_NAME is a per-project template (its Label contains" >&2
        echo "  \${VNX_PROJECT_ID}) but no project id could be resolved. Pass it as the" >&2
        echo "  second argument, export VNX_PROJECT_ID, or ensure a .vnx-project-id" >&2
        echo "  marker exists at or above \$VNX_HOME ($VNX_HOME)." >&2
        exit 1
    fi
    if ! printf '%s' "$PROJECT_ID" | grep -Eq '^[a-z][a-z0-9-]{1,31}$'; then
        echo "ERROR: resolved project id '$PROJECT_ID' does not match ^[a-z][a-z0-9-]{1,31}\$" \
             "— refusing to install a plist with an invalid project id." >&2
        exit 1
    fi
    RESOLVED="$(printf '%s' "$RESOLVED" | sed "s|\${VNX_PROJECT_ID}|$PROJECT_ID|g")"
    echo "Resolved project id: $PROJECT_ID"
fi

# OI-1629 deel c / B: point per-project worktree sweepers at the PROJECT checkout,
# never at the engine root. The root comes from the registry (~/.vnx/projects.json)
# for the resolved PROJECT_ID, through the same lookup the install guard uses. An
# explicit VNX_PROJECT_ROOT is accepted only when its .vnx-project-id equals
# PROJECT_ID. There is no fallback to VNX_HOME.
if [[ "$RESOLVED" == *'${VNX_PROJECT_ROOT}'* ]]; then
    if [ -z "${PROJECT_ID:-}" ]; then
        echo "ERROR: $TEMPLATE_NAME needs a project checkout (\${VNX_PROJECT_ROOT}) but no project id" >&2
        echo "  was resolved; the checkout is looked up per project id. Nothing written." >&2
        exit 1
    fi
    ROOT_PY="$SCRIPT_DIR/../lib/launchd_project_root.py"
    if [ ! -f "$ROOT_PY" ]; then
        echo "ERROR: project root resolver not found: $ROOT_PY" >&2
        exit 1
    fi
    PROJECT_ROOT="$("$RELOAD_PYTHON" "$ROOT_PY" "$PROJECT_ID" "${VNX_PROJECT_ROOT:-}")" || exit 1
    RESOLVED="$(printf '%s' "$RESOLVED" | sed "s|\${VNX_PROJECT_ROOT}|$PROJECT_ROOT|g")"
    echo "Resolved project root: $PROJECT_ROOT"
fi

# Fail loud on any remaining unresolved ${...} placeholder rather than
# install a plist that will confuse the daemon it starts.
if [[ "$RESOLVED" =~ \$\{[A-Za-z_][A-Za-z0-9_]*\} ]]; then
    echo "ERROR: unresolved placeholder(s) remain in $TEMPLATE_NAME after substitution:" >&2
    printf '%s' "$RESOLVED" | grep -oE '\$\{[A-Za-z_][A-Za-z0-9_]*\}' | sort -u >&2
    exit 1
fi

RESOLVED_LABEL="$(printf '%s' "$RESOLVED" | "$RELOAD_PYTHON" -c '
import plistlib
import sys

data = plistlib.loads(sys.stdin.buffer.read())
label = data.get("Label")
if not isinstance(label, str) or not label:
    sys.exit(1)
sys.stdout.write(label)
')" || {
    echo "ERROR: could not read a Label out of the resolved $TEMPLATE_NAME plist." >&2
    exit 1
}

JOB_META="$(printf '%s' "$RESOLVED" | "$RELOAD_PYTHON" -c '
import plistlib
import sys

data = plistlib.loads(sys.stdin.buffer.read())
supervised = any("receipt_processor_supervisor.sh" in str(a) for a in data.get("ProgramArguments", []))
print(int("KeepAlive" in data))
print(int(supervised))
print(data.get("StandardOutPath") or "(none set)")
print(data.get("StandardErrorPath") or "(none set)")
')" || {
    echo "ERROR: could not read the job settings out of the resolved $TEMPLATE_NAME plist." >&2
    exit 1
}
{ read -r KEEPALIVE; read -r SUPERVISED; read -r OUT_LOG; read -r ERR_LOG; } <<<"$JOB_META"

PLIST_DEST="$HOME/Library/LaunchAgents/${RESOLVED_LABEL}.plist"

# Advisory (read-only, never touched): a per-project template resolves its
# destination from the RESOLVED Label now, not from $TEMPLATE_NAME -- before
# this fix, every project's install landed at the same legacy path below,
# derived from the bare template name. If this script (or vnx init, which
# has the matching gap in its own destination-path construction — see
# com.vnx.gate-obligation-runner.plist's own comment) was ever run for this
# project BEFORE this fix, that legacy file may still be sitting there,
# still loaded, and this script does not know about it or touch it: it only
# ever boots out/replaces whatever sits at the NEWLY resolved destination
# above. Left alone, a stale legacy job keeps running under its old, bare
# Label indefinitely.
LEGACY_PLIST_DEST="$HOME/Library/LaunchAgents/${TEMPLATE_NAME}.plist"
if [ "$LEGACY_PLIST_DEST" != "$PLIST_DEST" ] && [ -f "$LEGACY_PLIST_DEST" ]; then
    echo "WARNING: a legacy install exists at $LEGACY_PLIST_DEST (this project's" >&2
    echo "  install now resolves to $PLIST_DEST instead). This script does NOT" >&2
    echo "  unload or remove the legacy file -- check its Label with" >&2
    echo "  'plutil -p $LEGACY_PLIST_DEST', and if it belongs to this project," >&2
    echo "  clean it up by hand:" >&2
    echo "    launchctl bootout gui/$(id -u) \"$LEGACY_PLIST_DEST\"" >&2
    echo "    rm \"$LEGACY_PLIST_DEST\"" >&2
fi

DOMAIN="gui/$(id -u)"
SERVICE="$DOMAIN/$RESOLVED_LABEL"

# Only a complete print-disabled block with a known value for this exact label (or no
# entry for it) reads as enabled; macOS prints "=> true" or "=> disabled".
_require_enabled() {
    local out rc=0 line state="" opened=0 closed=0
    out="$(launchctl print-disabled "$DOMAIN" 2>&1)" || rc=$?
    while IFS= read -r line; do
        if [[ "$line" == *"disabled services = {"* ]]; then
            opened=1
        elif [ "$opened" -eq 1 ] && [ "$closed" -eq 0 ]; then
            if [[ "$line" =~ ^[[:space:]]*\}[[:space:]]*$ ]]; then
                closed=1
            elif [[ "$line" == *"\"$RESOLVED_LABEL\" => "* ]]; then
                state="${line##*=> }"
            fi
        fi
    done <<<"$out"
    case "$rc:$closed:$state" in
        0:1:|0:1:false|0:1:enabled) return 0 ;;
        0:1:true|0:1:disabled)
            echo "ERROR: $RESOLVED_LABEL is disabled; nothing written or loaded." >&2
            echo "  Operator step: launchctl enable $SERVICE  (then run this script again)" >&2
            ;;
        *)
            echo "ERROR: cannot read whether $RESOLVED_LABEL is disabled (launchctl print-disabled $DOMAIN, exit $rc); nothing written or loaded." >&2
            printf '%s\n' "$out" >&2
            ;;
    esac
    exit 1
}

# Exit 3 / 113: no such job, so there is nothing to boot out. 36: still in progress,
# which the wait below settles. The job counts as gone only when print says 3 / 113.
_bootout_and_wait() {
    local out rc=0 attempt
    out="$(launchctl bootout "$SERVICE" 2>&1)" || rc=$?
    case "$rc" in
        0|36) ;;
        3|113) return 0 ;;
        *)
            echo "ERROR: launchctl bootout $SERVICE failed (exit $rc), nothing written: $out" >&2
            exit "$rc"
            ;;
    esac
    for ((attempt = 0; attempt < 150; attempt++)); do
        rc=0
        out="$(launchctl print "$SERVICE" 2>&1)" || rc=$?
        case "$rc" in
            0) sleep 0.2 ;;
            3|113) return 0 ;;
            *)
                echo "ERROR: cannot tell whether $SERVICE is gone (launchctl print exit $rc), nothing written: $out" >&2
                exit 1
                ;;
        esac
    done
    echo "ERROR: $SERVICE is still loaded after bootout (waited 150 attempts), nothing written." >&2
    exit 1
}

_load_failed() {
    local rc="$1" step="$2" out="$3"
    echo "ERROR: $step failed (exit $rc): $out" >&2
    if [ "$REPLACED" -eq 1 ]; then
        echo "ERROR: the old plist was replaced and the job did not load; not restored: $PLIST_DEST" >&2
    fi
    exit "$rc"
}

# A KeepAlive job is up when two reads in a row show it running with one pid. The reads are
# RUN_GAP seconds apart and the whole wait is at most RUN_WAIT seconds.
RUN_GAP=3
RUN_WAIT=30
RUNNING_PID=""
LAST_EXIT=""
_wait_until_running() {
    local out="$1" previous="" pid read_no
    for ((read_no = 0; read_no <= RUN_WAIT / RUN_GAP; read_no++)); do
        if [ "$read_no" -gt 0 ]; then
            sleep "$RUN_GAP"
            out="$(launchctl print "$SERVICE" 2>&1)" || out=""
        fi
        # One leading tab: the job's own fields, not those of a nested block.
        pid=""
        if [[ "$out" =~ (^|$'\n')$'\t'"state = running"($'\n'|$) ]] \
            && [[ "$out" =~ (^|$'\n')$'\t'"pid = "([0-9]+)($'\n'|$) ]]; then
            pid="${BASH_REMATCH[2]}"
        fi
        if [[ "$out" =~ (^|$'\n')$'\t'"last exit code = "([^$'\n']+) ]]; then
            LAST_EXIT="${BASH_REMATCH[2]}"
        fi
        if [ -n "$pid" ] && [ "$pid" = "$previous" ]; then
            RUNNING_PID="$pid"
            return 0
        fi
        previous="$pid"
    done
    return 1
}

# Read only: names the processes that may hold a singleton lock. Never stops anything.
_report_processor_holder() {
    local pids_dir pid_file
    # The environment the plist gives the supervisor, so the same folder comes out.
    pids_dir="$(cd "$VNX_HOME" && env -i HOME="$HOME" PATH="$PATH" VNX_HOME="$VNX_HOME" \
        VNX_PROJECT_ID="$PROJECT_ID" bash -c 'source "$1" >/dev/null && printf "%s" "$VNX_PIDS_DIR"' \
        _ "$SCRIPT_DIR/../lib/vnx_paths.sh")" || pids_dir=""
    if [ -z "$pids_dir" ]; then
        echo "  Cannot resolve the pids folder, so no earlier processor could be looked up." >&2
        return 0
    fi
    pid_file="$pids_dir/receipt_processor.sh.pid"
    if [ ! -f "$pid_file" ]; then
        echo "  Pid file is missing: $pid_file" >&2
    else
        _report_pid_file processor "$pid_file"
    fi
    pid_file="$pids_dir/receipt_processor_supervisor.pid"
    [ ! -f "$pid_file" ] || _report_pid_file supervisor "$pid_file"
}

_report_pid_file() {
    local role="$1" pid_file="$2" pid="" command_name
    if ! pid="$(cat "$pid_file")"; then
        echo "  Pid file cannot be read: $pid_file" >&2
    elif [ -z "$pid" ]; then
        echo "  Pid file is empty: $pid_file" >&2
    elif [[ ! "$pid" =~ ^[1-9][0-9]*$ ]]; then
        echo "  Pid file does not hold a number: $pid_file" >&2
    elif ! kill -0 "$pid" 2>/dev/null; then
        echo "  Pid file names pid $pid, which cannot be signalled (not running): $pid_file" >&2
    else
        command_name="$(ps -p "$pid" -o comm= 2>/dev/null)" || command_name="unknown"
        echo "  An earlier $role may hold the lock: pid $pid ($command_name), from $pid_file" >&2
        echo "  Operator step 1: kill $pid   (check the process first; kill -9 $pid if it stays)" >&2
        echo "  Operator step 2: launchctl kickstart $SERVICE" >&2
    fi
}

_not_running() {
    echo "ERROR: $RESOLVED_LABEL is registered but does not stay up (waited $RUN_WAIT seconds)." >&2
    echo "  last exit code: ${LAST_EXIT:-launchctl shows none}" >&2
    echo "  logs: $OUT_LOG and $ERR_LOG" >&2
    [ "$SUPERVISED" != "1" ] || _report_processor_holder
    exit 1
}

_require_enabled
_bootout_and_wait

REPLACED=0
[ ! -f "$PLIST_DEST" ] || REPLACED=1
echo "Writing resolved plist to: $PLIST_DEST"
printf '%s\n' "$RESOLVED" > "$PLIST_DEST"

LOAD_RC=0
LOAD_OUT="$(launchctl bootstrap "$DOMAIN" "$PLIST_DEST" 2>&1)" || LOAD_RC=$?
[ "$LOAD_RC" -eq 0 ] || _load_failed "$LOAD_RC" "launchctl bootstrap $DOMAIN $PLIST_DEST" "$LOAD_OUT"
LOAD_OUT="$(launchctl print "$SERVICE" 2>&1)" || LOAD_RC=$?
[ "$LOAD_RC" -eq 0 ] || _load_failed "$LOAD_RC" "launchctl print $SERVICE" "$LOAD_OUT"
if [ "$KEEPALIVE" != "1" ]; then
    echo "Loaded: $RESOLVED_LABEL"
    exit 0
fi
_wait_until_running "$LOAD_OUT" || _not_running
echo "Loaded: $RESOLVED_LABEL, running as pid $RUNNING_PID"
