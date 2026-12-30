#!/usr/bin/env bash
# VNX Command: status
# Sourced by bin/vnx — shows terminal health, dispatch queue, and gate results.
#
# All variables from bin/vnx (VNX_HOME, VNX_DATA_DIR, VNX_STATE_DIR,
# VNX_DISPATCH_DIR, log, err) are available when this runs.

# ── Color helpers ──────────────────────────────────────────────────────────
_s_has_color() { [ -t 1 ] && command -v tput >/dev/null 2>&1; }

_s_bold()   { _s_has_color && tput bold 2>/dev/null || true; }
_s_reset()  { _s_has_color && tput sgr0 2>/dev/null || true; }
_s_green()  { _s_has_color && tput setaf 2 2>/dev/null || true; }
_s_yellow() { _s_has_color && tput setaf 3 2>/dev/null || true; }
_s_red()    { _s_has_color && tput setaf 1 2>/dev/null || true; }
_s_cyan()   { _s_has_color && tput setaf 6 2>/dev/null || true; }
_s_dim()    { _s_has_color && tput dim 2>/dev/null || true; }

_s_ok()   { printf '%s%s%s' "$(_s_green)" "●" "$(_s_reset)"; }
_s_warn() { printf '%s%s%s' "$(_s_yellow)" "●" "$(_s_reset)"; }
_s_fail() { printf '%s%s%s' "$(_s_red)" "●" "$(_s_reset)"; }

_s_header() {
  printf '%s%s%s\n' "$(_s_bold)$(_s_cyan)" "$1" "$(_s_reset)"
}

# ── Data helpers ───────────────────────────────────────────────────────────

_s_t0_state() {
  local f="${VNX_STATE_DIR}/t0_state.json"
  if [ -f "$f" ]; then
    PYTHONSAFEPATH=1 python3 -c "
import json, sys
try:
    d = json.load(open('$f'))
    sys.stdout.write(json.dumps(d))
except Exception as e:
    sys.stdout.write('{}')
"
  else
    printf '{}'
  fi
}

_s_count_dispatches() {
  local dir="$1"
  if [ -d "$dir" ]; then
    # Count both .md files and subdirectories
    local n
    n=$(find "$dir" -maxdepth 1 \( -name "*.md" -o -type d ! -path "$dir" \) 2>/dev/null | wc -l | tr -d ' ')
    printf '%s' "$n"
  else
    printf '0'
  fi
}

_s_gate_results() {
  local gate_dir="${VNX_STATE_DIR}/review_gates/results"
  if [ ! -d "$gate_dir" ]; then
    printf '[]'
    return
  fi
  PYTHONSAFEPATH=1 python3 -c "
import json, os, glob, sys

gate_dir = '$gate_dir'
results = []
for f in sorted(glob.glob(os.path.join(gate_dir, '*.json')))[-10:]:
    try:
        d = json.load(open(f))
        results.append({
            'file': os.path.basename(f),
            'gate': d.get('gate', '?'),
            'pr_number': d.get('pr_number', d.get('pr_id', '?')),
            'status': d.get('status', '?'),
            'blocking': len(d.get('blocking_findings', [])),
            'recorded_at': d.get('recorded_at', '?'),
        })
    except Exception:
        pass
print(json.dumps(results))
"
}

# ── Section printers ───────────────────────────────────────────────────────

# T-B2 (terminal-binding-afbouwen): the t0_state terminals block is gone. The
# legacy `--terminals` view reads live_work instead — what is running, measured
# from the dispatches rows plus the occupancy flock (D5), not per-terminal
# bookkeeping the headless lane never fills.
_s_print_terminals() {
  _s_header "Live Work"
  local state
  state=$(_s_t0_state)

  PYTHONSAFEPATH=1 python3 -c "
import json, sys
state = json.loads('''$state''')
live = state.get('live_work') or {}
if not live.get('available', False):
    print('  (live_work unavailable: %s)' % (live.get('reason') or 'no reason given'))
    sys.exit(0)

rows = []
for bucket in ('live', 'starting', 'unmeasured', 'stale'):
    for item in live.get(bucket) or []:
        rows.append((bucket, item))
if not rows:
    print('  (no dispatch in flight)')
    sys.exit(0)

fmt = '  {:<11} {:<22} {:<10} {:<8} {}'
print(fmt.format('Bucket', 'Dispatch', 'Track', 'Age (s)', 'Lock'))
print('  ' + '-'*70)
for bucket, item in rows:
    age = item.get('age_seconds')
    age = '?' if age is None else age
    print(fmt.format(
        bucket,
        (item.get('dispatch_id') or '')[:21],
        (item.get('track') or '?')[:9],
        age,
        item.get('lock') or '?',
    ))
"
  printf '\n'
}

_s_print_dispatches() {
  _s_header "Dispatch Queue"
  local pending active completed
  pending=$(_s_count_dispatches "${VNX_DISPATCH_DIR}/pending")
  active=$(_s_count_dispatches "${VNX_DISPATCH_DIR}/active")
  completed=$(_s_count_dispatches "${VNX_DISPATCH_DIR}/completed")

  printf '  Pending:   %s%s%s\n' "$(_s_yellow)" "$pending" "$(_s_reset)"
  printf '  Active:    %s%s%s\n' "$(_s_green)" "$active" "$(_s_reset)"
  printf '  Completed: %s%s%s\n' "$(_s_dim)" "$completed" "$(_s_reset)"

  # List pending items
  if [ "$pending" -gt 0 ] && [ -d "${VNX_DISPATCH_DIR}/pending" ]; then
    printf '\n  Pending dispatches:\n'
    for f in "${VNX_DISPATCH_DIR}/pending"/*.md "${VNX_DISPATCH_DIR}/pending"/*/dispatch.json; do
      [ -e "$f" ] || continue
      local name
      if [[ "$f" == *.md ]]; then
        name="$(basename "$f")"
        local target role
        target=$(head -3 "$f" 2>/dev/null | grep '^\[\[TARGET:' | sed 's/\[\[TARGET://;s/\]\]//' || true)
        role=$(head -5 "$f" 2>/dev/null | grep '^Role:' | sed 's/Role: *//' || true)
        printf '    %s%-40s%s  %s→%s %s [%s]\n' \
          "$(_s_dim)" "$name" "$(_s_reset)" \
          "$(_s_cyan)" "$(_s_reset)" \
          "${target:-?}" "${role:-?}"
      fi
    done
  fi

  # List active items
  if [ "$active" -gt 0 ] && [ -d "${VNX_DISPATCH_DIR}/active" ]; then
    printf '\n  Active dispatches:\n'
    for f in "${VNX_DISPATCH_DIR}/active"/*.md "${VNX_DISPATCH_DIR}/active"/*/dispatch.json; do
      [ -e "$f" ] || continue
      if [[ "$f" == *.md ]]; then
        local name
        name="$(basename "$f")"
        local target
        target=$(head -3 "$f" 2>/dev/null | grep '^\[\[TARGET:' | sed 's/\[\[TARGET://;s/\]\]//' || true)
        printf '    %s%-40s%s  %s→%s %s\n' \
          "$(_s_bold)" "$name" "$(_s_reset)" \
          "$(_s_green)" "$(_s_reset)" "${target:-?}"
      fi
    done
  fi
  printf '\n'
}

_s_print_gates() {
  _s_header "Gate Results (last 10)"
  local results
  results=$(_s_gate_results)

  PYTHONSAFEPATH=1 python3 -c "
import json, sys
results = json.loads('''$results''')
if not results:
    print('  (no gate results found)')
    sys.exit(0)

fmt = '  {:<25} {:<18} {:<10} {:<8} {}'
print(fmt.format('Gate', 'PR', 'Status', 'Blocking', 'Recorded'))
print('  ' + '-'*72)
for r in results:
    status = r['status']
    marker = '[PASS]' if status == 'completed' else '[FAIL]' if status == 'failed' else f'[{status[:6]}]'
    print(fmt.format(
        str(r['gate'])[:24],
        str(r['pr_number'])[:17],
        marker,
        str(r['blocking']),
        str(r['recorded_at'])[:19],
    ))
"
  printf '\n'
}

_s_print_workers() {
  _s_header "Worker Health"
  local health_file="${VNX_DATA_DIR}/events/worker_health.json"
  if [ ! -f "$health_file" ]; then
    printf '  (no worker health data — no active subprocess dispatches)\n\n'
    return
  fi

  PYTHONSAFEPATH=1 python3 -c "
import json, sys

health_file = '$health_file'
try:
    data = json.load(open(health_file))
except Exception as e:
    print(f'  (could not read worker_health.json: {e})')
    sys.exit(0)

if not data:
    print('  (all workers idle)')
    sys.exit(0)

# ANSI color codes (used directly since tput is not available inside python3 -c)
GREEN  = '\033[32m'
YELLOW = '\033[33m'
RED    = '\033[31m'
DIM    = '\033[2m'
RESET  = '\033[0m'
BOLD   = '\033[1m'

STATUS_COLOR = {
    'active':    GREEN,
    'slow':      YELLOW,
    'stuck':     RED,
    'completed': DIM,
    'idle':      DIM,
}

fmt = '  {:<4} {:<12} {:<10} {:<8} {:<20} {}'
print(fmt.format('ID', 'Status', 'Events', 'Elapsed', 'Last Tool', 'Progress'))
print('  ' + '-'*64)

for terminal_id in sorted(data.keys()):
    w = data[terminal_id]
    status = w.get('status', 'idle')
    color = STATUS_COLOR.get(status, DIM)
    status_str = f'{color}{status:<10}{RESET}'
    events = str(w.get('events', 0))
    elapsed = w.get('elapsed', '?')
    last_tool = str(w.get('last_tool', ''))[:19]
    progress = w.get('estimated_progress', 0.0)
    bar_filled = int(progress * 10)
    bar = '[' + '#' * bar_filled + '.' * (10 - bar_filled) + f'] {int(progress*100)}%'
    print(fmt.format(terminal_id, status_str, events, elapsed, last_tool, bar))
print()
"
}

_s_print_summary() {
  _s_header "VNX Status"
  local state
  state=$(_s_t0_state)
  PYTHONSAFEPATH=1 python3 -c "
import json, sys
state = json.loads('''$state''')
gen_at = state.get('generated_at', '?')[:19]
stale = state.get('staleness_seconds', '?')
queues = state.get('queues', {})
# D5: what runs comes from live_work (dispatches table + occupancy flock).
live_work = state.get('live_work') or {}
if live_work.get('available'):
    c = live_work.get('counts') or {}
    active = (f'{c.get(\"live\", 0) + c.get(\"starting\", 0)}'
              f' (stale: {c.get(\"stale\", 0)}, unmeasured: {c.get(\"unmeasured\", 0)})')
else:
    active = f'unavailable: {live_work.get(\"reason\") or \"no live_work\"}'
print(f'  State generated:  {gen_at}')
print(f'  Staleness:        {stale}s')
print(f'  Pending:          {queues.get(\"pending_count\", \"?\")}')
print(f'  Active:           {active}')
print(f'  Completed/hr:     {queues.get(\"completed_last_hour\", \"?\")}')
print(f'  Conflicts:        {queues.get(\"conflict_count\", \"?\")}')
"
  printf '\n'
}

# ── Main command ───────────────────────────────────────────────────────────

cmd_status() {
  local mode="all"
  local json_out=0
  local live=0

  while [ "$#" -gt 0 ]; do
    case "$1" in
      --terminals)  mode="terminals" ;;
      --dispatches) mode="dispatches" ;;
      --gates)      mode="gates" ;;
      --workers)    mode="workers" ;;
      --json)       json_out=1 ;;
      --live)       live=1 ;;
      -h|--help)
        cat <<HELP
Usage: vnx status [OPTIONS]

Show VNX operator status dashboard: strategic overview + live terminal health.

Options:
  --terminals   Show only in-flight work (live_work; the terminal block is gone)
  --dispatches  Show only dispatch queue (legacy view)
  --gates       Show only gate results (legacy view)
  --workers     Show live worker health (subprocess dispatches)
  --json        Machine-readable JSON (schema: vnx_status/1.0)
                Keys: schema, focus, active_waves, open_prs, live_work,
                      recent_decisions, queues, system_health,
                      state_freshness, live_measured_at, live_measurement,
                      strategy_available, t0_state_available
  --live        Measure live_work and queues now (dispatches table plus
                occupancy flock, dispatches/pending and conflicts) instead
                of reading t0_state.json; live_measured_at says when
  -h, --help    Show this help

Examples:
  vnx status
  vnx status --json | python3 -m json.tool
  vnx status --json --live
  vnx status --terminals
  vnx status --gates
  vnx status --workers
HELP
        return 0 ;;
      *)
        err "[status] Unknown option: $1"
        return 1 ;;
    esac
    shift
  done

  # W-UX-3: Route default view and --json through the Python dashboard.
  # Specialized filter flags (--terminals, --dispatches, --gates, --workers)
  # retain the legacy bash implementation below for backward compatibility.
  if [ "$mode" = "all" ] || [ "$json_out" -eq 1 ]; then
    local _status_py="${VNX_HOME}/scripts/cli/vnx_status.py"
    if command -v python3 >/dev/null 2>&1 && [ -f "$_status_py" ]; then
      local _py_args=()
      [ "$json_out" -eq 1 ] && _py_args+=("--json")
      [ "$live" -eq 1 ] && _py_args+=("--live")
      PYTHONPATH="${VNX_HOME}/scripts/lib${PYTHONPATH:+:$PYTHONPATH}" \
        python3 "$_status_py" "${_py_args[@]+"${_py_args[@]}"}"
      return $?
    fi
    # Fallback if vnx_status.py unavailable: continue to legacy bash path below.
  fi

  # Legacy bash paths for filter flags and fallback.
  if command -v python3 >/dev/null 2>&1 && [ -f "$VNX_HOME/scripts/build_t0_state.py" ]; then
    # D1 (poort E): this refresh used to discard BOTH streams and the exit
    # code (`>/dev/null 2>&1 || true`) — `vnx status` must never fail on a
    # background refresh, but a crash must still leave the same evidence a
    # hook-driven failure would. Keep stdout silent (status output owns the
    # terminal), append stderr on failure to the shared build_t0_state.err.
    _status_err_log="${VNX_LOGS_DIR:-$VNX_DATA_DIR/logs}/build_t0_state.err"
    mkdir -p "$(dirname "$_status_err_log")" 2>/dev/null || true
    _status_build_rc=0
    _status_build_err="$(PYTHONPATH="$VNX_HOME/scripts/lib${PYTHONPATH:+:$PYTHONPATH}" \
      python3 "$VNX_HOME/scripts/build_t0_state.py" 2>&1 >/dev/null)" || _status_build_rc=$?
    if [ "$_status_build_rc" -ne 0 ] && [ -n "$_status_build_err" ]; then
      printf '===== %s (rc=%s, via vnx status) =====\n%s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$_status_build_rc" "$_status_build_err" >> "$_status_err_log"
    fi
  fi

  printf '\n'
  case "$mode" in
    all)
      _s_print_summary
      _s_print_terminals
      _s_print_dispatches
      _s_print_gates
      ;;
    terminals)  _s_print_terminals ;;
    dispatches) _s_print_dispatches ;;
    gates)      _s_print_gates ;;
    workers)    _s_print_workers ;;
  esac
}
