#!/usr/bin/env bash
# VNX Command: start
# Extracted from bin/vnx — launches the VNX T0 tmux session.
#
# This file is sourced by bin/vnx's command loader. All functions and variables
# from the main script (log, err, vnx_kill_all_orchestration, _interactive_startup_menu,
# _update_last_used, _detect_worktree_context, cmd_intelligence_export, etc.)
# are available when this runs.

# shellcheck source=../lib/launchd_receipt_processor_guard.sh
if [ -n "${VNX_HOME:-}" ] && [ -f "$VNX_HOME/scripts/lib/launchd_receipt_processor_guard.sh" ]; then
  source "$VNX_HOME/scripts/lib/launchd_receipt_processor_guard.sh"
fi

# Detect whether a tmux pane has an active CLI (claude/codex/gemini/node) in
# its process tree. Checked via `ps`, not tmux's `#{pane_current_command}`:
# a running claude process can report its own version string (e.g. "2.1.201")
# there instead of the literal binary name, which makes pane_current_command
# an unreliable liveness signal and causes a genuinely-running T0 to be
# misdetected as a stale/idle session.
_vnx_pane_active_cli() {
  local pane_pid="$1" pid comm
  [ -z "$pane_pid" ] && return 1
  for pid in "$pane_pid" $(pgrep -P "$pane_pid" 2>/dev/null); do
    comm="$(ps -o comm= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
    comm="${comm##*/}"
    case "$comm" in
      claude|codex|gemini|node) return 0 ;;
    esac
  done
  return 1
}

# Start receipt_processor.sh directly, unless launchd already manages a
# per-project instance for THIS project (golf C, C3; OI-1509/OI-1510) — see
# scripts/lib/launchd_receipt_processor_guard.sh for why a manual (re)start
# racing a launchd-managed instance is unsafe, not merely redundant.
# $1: scripts_dir  $2: log_dir  $3: verb for the log line ("started" or
# "re-started" — mirrors this call site's own wording).
_vnx_maybe_start_receipt_processor() {
  local scripts_dir="$1" log_dir="$2" verb="${3:-started}"
  [ -f "$scripts_dir/receipt_processor.sh" ] || return 0

  if command -v _vnx_receipt_processor_launchd_loaded >/dev/null 2>&1 && _vnx_receipt_processor_launchd_loaded; then
    log "Receipt processor managed by launchd ($VNX_LAUNCHD_GUARD_LABEL) — skipping direct $verb"
    return 0
  fi

  cd "$scripts_dir"
  VNX_MODE=monitor nohup bash ./receipt_processor.sh > "$log_dir/receipt_processor.log" 2>&1 &
  log "Receipt processor V4 $verb (PID: $!)"
  cd "$PROJECT_ROOT"
}

# A codex T0 starts only on a current guard proof (HB-5a); nothing skips it. $1: state_dir.
_vnx_codex_t0_gate() {
  local out rc=0
  out="$(python3 "$VNX_HOME/scripts/lib/adapters/codex_t0_activation.py" check --state-dir "$1" 2>&1)" || rc=$?
  [ "$rc" -eq 0 ] && return 0
  err "codex T0 refused: no current guard proof (${out:-check exited $rc without output}); it stays refused until harness-bewijs HB-5b (dlv-b18e1f859a8d) writes that proof"
  return 1
}

# One value as one single-quoted word, for bash and zsh: a quote, `$` or backtick in it stays text.
_vnx_sh_quote() {
  local quoted
  quoted="$(printf '%s' "$1" | LC_ALL=C sed "s/'/'\\\\''/g")" || return 1
  printf "'%s'" "$quoted"
}

# Write the launch of the T0 to a file (0600, one per tmux session) and print the short line to type.
# The line is typed while the shell of the pane still starts, and macOS cuts a typed line at 1024
# bytes until that shell reads by itself: the whole launch ended in an open quote there, without a T0
# and without an error. The file name is a checksum, so a long project name does not make it longer.
# The pane reads the file in zsh or bash. No `exec` or `exit` in it: the shell outlives the T0.
# $1: session name  $2: T0 folder  $3: T0 command. Fails with one sentence, and then stops nothing.
_vnx_write_t0_launch() {
  local LC_ALL=C  # ${#line} counts bytes, as the terminal does
  local node_path root home data skills prefix t0_dir id file quoted_file line tmp=""
  node_path="$(_resolve_node_path 2>/dev/null)" || node_path=""
  if ! { root="$(_vnx_sh_quote "$PROJECT_ROOT")" && home="$(_vnx_sh_quote "$VNX_HOME")" \
      && data="$(_vnx_sh_quote "$VNX_DATA_DIR")" && skills="$(_vnx_sh_quote "${VNX_SKILLS_DIR:-}")" \
      && prefix="$(_vnx_sh_quote "$VNX_HOME/bin${node_path:+:$node_path}")" \
      && t0_dir="$(_vnx_sh_quote "$2")" && id="$(printf '%s' "$1" | cksum)" \
      && file="$VNX_DATA_DIR/t0-launch-${id%% *}.sh" && quoted_file="$(_vnx_sh_quote "$file")"; }; then
    err "vnx start refused: the launch of the T0 could not be put together; nothing was stopped"
    return 1
  fi
  line="source ~/.zshrc 2>/dev/null && source $quoted_file"
  case "$line" in *[[:cntrl:]]*)
    err "vnx start refused: the runtime folder has a control character in its path; nothing was stopped"
    return 1 ;;
  esac
  if [ "${#line}" -gt 1000 ]; then
    err "vnx start refused: the path of the runtime folder is too long to type (${#line} bytes); nothing was stopped"
    return 1
  fi
  # mktemp gives 0600. A folder at $file would take the mv as a move into it.
  if ! { [ ! -d "$file" ] && mkdir -p "$VNX_DATA_DIR" && tmp="$(mktemp "$VNX_DATA_DIR/.t0-launch.XXXXXX")" \
      && printf '%s &&\n' \
        "unset PROJECT_ROOT VNX_HOME VNX_DATA_DIR VNX_STATE_DIR VNX_DISPATCH_DIR VNX_LOGS_DIR VNX_SKILLS_DIR VNX_PIDS_DIR VNX_LOCKS_DIR VNX_REPORTS_DIR VNX_DB_DIR" \
        "export PROJECT_ROOT=$root VNX_HOME=$home VNX_DATA_DIR=$data VNX_SKILLS_DIR=$skills" \
        "export PATH=$prefix:\"\$PATH\"" "export CLAUDE_ROLE=orchestrator" "export CLAUDE_PROJECT_DIR=$root" \
        "cd $t0_dir" > "$tmp" \
      && printf '%s\n' "$3" >> "$tmp" && mv -f "$tmp" "$file"; } 2>/dev/null; then
    [ -z "$tmp" ] || rm -f "$tmp"
    err "vnx start refused: cannot write the launch file of the T0 ($file); nothing was stopped"
    return 1
  fi
  printf '%s\n' "$line"
}

# Type the line literally, then Enter as its own keystroke (a combined send-keys misses).
_vnx_type_t0_line() {
  if ! tmux send-keys -t "$1" -l -- "$2"; then
    err "the start line could not be typed in pane $1; no Enter sent and no T0 started"
    return 1
  fi
  sleep 1
  if ! tmux send-keys -t "$1" Enter; then
    err "Enter could not be sent to pane $1; the start line stands there and no T0 started"
    return 1
  fi
}

cmd_start() {
  local session_name="vnx-$(basename "$PROJECT_ROOT")"
  local terms_dir="$PROJECT_ROOT/.claude/terminals"
  local scripts_dir="$VNX_HOME/scripts"
  local runtime_dir="$VNX_DATA_DIR"
  local state_dir="${VNX_STATE_DIR:-$runtime_dir/state}"
  local dispatch_dir="${VNX_DISPATCH_DIR:-$runtime_dir/dispatches}"
  local log_dir="$runtime_dir/logs"

  # ── Cleanup: kill existing VNX session for THIS project/worktree ────
  _vnx_start_cleanup() {
  # Session name is unique per project/worktree, so this only affects us.
  if tmux has-session -t "$session_name" 2>/dev/null; then
    log "Killing existing VNX session: $session_name"
    tmux kill-session -t "$session_name" 2>/dev/null || true
    sleep 1
  fi

  # Kill orphan orchestration processes scoped to THIS project's data dir.
  # Processes are matched by VNX_DATA_DIR in their command line (log redirects).
  local _kill_scope="$runtime_dir"
  local stale_count
  stale_count=$(pgrep -f "$_kill_scope" 2>/dev/null | wc -l | tr -d ' ' || true)
  if [ "$stale_count" -gt 0 ]; then
    log "Cleaning up $stale_count orphan VNX process(es)..."
    pkill -f "vnx_supervisor.*$_kill_scope" 2>/dev/null || true
    pkill -f "$_kill_scope" 2>/dev/null || true
    sleep 1
    # Force kill anything that didn't exit cleanly
    pkill -9 -f "$_kill_scope" 2>/dev/null || true
    log "Cleanup complete."
  fi
  }

  # ── Intelligence: export current state, then import if needed ────────
  local _intel_meta="$VNX_INTELLIGENCE_DIR/db_export/_export_meta.json"
  local _db_file="$state_dir/quality_intelligence.db"
  # Export first: capture intelligence from previous session (since vnx stop may never run)
  if [ -f "$_db_file" ]; then
    log "[start] Exporting intelligence to $VNX_INTELLIGENCE_DIR"
    cmd_intelligence_export || log "[start] WARN: intelligence export failed (non-fatal)"
  fi
  # Then import if export is newer than DB (e.g. from git merge)
  if [ -f "$_intel_meta" ]; then
    local _need_import=false
    if [ ! -f "$_db_file" ]; then
      _need_import=true
    elif [ "$_intel_meta" -nt "$_db_file" ]; then
      _need_import=true
    fi
    if [ "$_need_import" = true ]; then
      log "[start] Intelligence export at $VNX_INTELLIGENCE_DIR is newer than DB — importing..."
      cmd_intelligence_import || log "[start] WARN: intelligence import failed (non-fatal)"
    fi
  fi

  # ── Profile/preset support ──────────────────────────────────────────
  local profile_name=""
  local preset_name=""
  local use_last=false
  while [ $# -gt 0 ]; do
    case "$1" in
      --profile|-p) profile_name="$2"; shift 2 ;;
      --profile=*) profile_name="${1#*=}"; shift ;;
      --preset) preset_name="$2"; shift 2 ;;
      --preset=*) preset_name="${1#*=}"; shift ;;
      --last) use_last=true; shift ;;
      *) shift ;;
    esac
  done

  local presets_dir="$runtime_dir/startup_presets"
  if ! mkdir -p "$presets_dir" 2>/dev/null; then
    err "vnx start refused: cannot write in the runtime folder $runtime_dir; nothing was stopped"
    exit 1
  fi

  # Load configuration: --preset > --last > --profile > interactive menu > config.env
  if [ -n "$preset_name" ]; then
    # --preset <name>: load a saved startup preset directly
    local preset_file="$presets_dir/${preset_name}.env"
    if [ -f "$preset_file" ]; then
      # shellcheck source=/dev/null
      source "$preset_file"
      _update_last_used "$presets_dir" "$preset_file"
      log "Loaded preset: $preset_name ($preset_file)"
    else
      err "Preset not found: $preset_file"
      echo "Available presets:"
      ls "$presets_dir/"*.env 2>/dev/null | while read -r f; do
        local bname; bname="$(basename "${f%.env}")"
        [ "$bname" = "last-used" ] && continue
        echo "  $bname"
      done
      exit 1
    fi
  elif [ "$use_last" = true ]; then
    # --last: load last-used preset
    if [ -f "$presets_dir/last-used.env" ]; then
      # shellcheck source=/dev/null
      source "$presets_dir/last-used.env"
      local last_target
      last_target="$(readlink "$presets_dir/last-used.env" 2>/dev/null || echo "unknown")"
      log "Loaded last-used preset: $(basename "${last_target%.env}")"
    else
      err "No last-used preset found. Run 'vnx start' interactively first."
      exit 1
    fi
  elif [ -n "$profile_name" ]; then
    # --profile <name>: legacy profile support (backwards compatible)
    local profile_file="$runtime_dir/profiles/${profile_name}.env"
    if [ -f "$profile_file" ]; then
      # shellcheck source=/dev/null
      source "$profile_file"
      log "Loaded profile: $profile_name ($profile_file)"
    else
      err "Profile not found: $profile_file"
      echo "Available profiles:"
      ls "$runtime_dir/profiles/"*.env 2>/dev/null | while read -r f; do
        echo "  $(basename "${f%.env}")"
      done
      exit 1
    fi
  elif [ -t 0 ]; then
    # Interactive mode: show startup menu when stdin is a terminal
    if ! _interactive_startup_menu "$presets_dir"; then
      # Menu aborted or invalid choice — fall back to config.env or defaults
      if [ -f "$runtime_dir/config.env" ]; then
        source "$runtime_dir/config.env"
        log "Loaded project config: $runtime_dir/config.env"
      fi
    fi
  elif [ -f "$runtime_dir/config.env" ]; then
    # shellcheck source=/dev/null
    source "$runtime_dir/config.env"
    log "Loaded project config: $runtime_dir/config.env"
  fi
  # Resolve the T0 provider once. Workers are spawned on demand outside startup.
  local t0_provider="${VNX_T0_PROVIDER:-claude_code}"
  local gemini_model="gemini-2.5-pro"
  local codex_model="${VNX_CODEX_MODEL:-gpt-5.1-codex-mini}"
  local t0_flags=""

  # Skip-permissions flags (from preset/custom config)
  local t0_skip="${VNX_T0_SKIP_PERMISSIONS:-0}"

  local t0_model="default"
  local t0_cmd=""
  local t0_provider_for_state="claude_code"
  local t0_provider_label="Claude"
  local t0_skip_flag=""
  case "$t0_provider" in
    codex_cli|codex)
      _vnx_codex_t0_gate "$state_dir" || exit 1
      [ "$t0_skip" = "1" ] && t0_skip_flag=" --full-auto"
      t0_cmd="codex -m $(_vnx_sh_quote "$codex_model")$t0_skip_flag"
      t0_provider_for_state="codex"
      t0_provider_label="Codex CLI" ;;
    gemini_cli|gemini)
      t0_cmd="gemini --yolo -m $gemini_model --include-directories \"\$PROJECT_ROOT\""
      t0_provider_for_state="gemini"
      t0_provider_label="Gemini CLI" ;;
    *)
      [ "$t0_skip" = "1" ] && t0_skip_flag=" --dangerously-skip-permissions"
      # The pane asks for its own settings (flag: this session only, not inherited by the `claude -p`
      # workers the T0 starts).
      t0_cmd="claude --model $t0_model --settings \"\$(bash \"\$VNX_HOME/scripts/lib/t0_settings.sh\")\" $t0_flags$t0_skip_flag" ;;
  esac
  local t0_line
  t0_line="$(_vnx_write_t0_launch "$session_name" "$terms_dir/T0" "$t0_cmd")" || exit 1
  _vnx_start_cleanup  # only now, after the provider gate and the launch file: a refused start kills nothing

  if ! command -v tmux >/dev/null 2>&1; then
    err "tmux is required for 'vnx start'. Install: brew install tmux"
    exit 1
  fi

  # Ensure runtime directories are available for both fresh starts and
  # stale-session auto-heal paths.
  mkdir -p "$state_dir" \
           "$dispatch_dir"/{pending,active,completed,rejected} \
           "$log_dir" \
           "$terms_dir/T0"

  # If session already exists, attach to it. Auto-heal stale sessions that only
  # contain idle shells (no active Claude/Codex/Gemini process).
  if tmux has-session -t "$session_name" 2>/dev/null; then
    local active_cli_count=0
    local _acc_pane_pid
    while IFS= read -r _acc_pane_pid; do
      [ -z "$_acc_pane_pid" ] && continue
      _vnx_pane_active_cli "$_acc_pane_pid" && active_cli_count=$((active_cli_count + 1))
    done < <(tmux list-panes -t "$session_name" -F '#{pane_pid}' 2>/dev/null)

    # If a profile was explicitly selected, kill the existing session and restart
    # fresh so the chosen T0 provider is actually applied.
    if [ -n "$profile_name" ] && [ "${active_cli_count:-0}" -gt 0 ]; then
      log "Profile '$profile_name' selected — restarting session to apply T0 provider ($t0_provider)..."
      vnx_kill_all_orchestration "$scripts_dir" "$log_dir" "profile_restart"
      tmux kill-session -t "$session_name" 2>/dev/null || true
      sleep 1
      # Fall through to fresh session creation below.

    elif [ "${active_cli_count:-0}" -eq 0 ]; then
      log "Detected stale $session_name session (shells only). Re-launching T0 CLI..."

      # Kill ALL stale orchestration processes before re-launching CLIs.
      # Without this, re-heal creates duplicate supervisors/receipt_processors.
      vnx_kill_all_orchestration "$scripts_dir" "$log_dir" "session_reheal"

      # T0-only layout guarantees exactly one persistent pane per session.
      # Do NOT filter by cwd here: if the pane's cwd has already drifted away
      # from $terms_dir/T0 (the exact condition this re-heal path exists to
      # fix), a cwd-based filter matches nothing, the cd+relaunch below is
      # silently skipped, and the drift becomes permanent — every future
      # `vnx start` reports "re-heal complete" without ever sending a single
      # keystroke. Exclude only a "VNX-Queue" window: the retired queue popup
      # opened it, and a session started before its removal can still hold one.
      local T0
      T0="$(tmux list-panes -t "$session_name" -F '#{window_name} #{pane_id}' 2>/dev/null \
        | awk '$1!="VNX-Queue" {print $2; exit}' || true)"

      if [ -n "$T0" ]; then
        _vnx_type_t0_line "$T0" "$t0_line" || exit 1
        cat > "$state_dir/panes.json" <<PJSON
{
  "session": "$session_name",
  "t0": { "pane_id": "$T0", "role": "orchestrator", "do_not_target": true, "model": "$t0_model", "provider": "$t0_provider_for_state" },
  "T0": { "pane_id": "$T0", "role": "orchestrator", "do_not_target": true, "model": "$t0_model", "provider": "$t0_provider_for_state" },
  "tracks": {}
}
PJSON
        # Startup creates T0 only; workers populate runtime state on demand.
        cat > "$state_dir/terminal_state.json" <<TSJSON
{
  "schema_version": 1,
  "terminals": {}
}
TSJSON
        tmux pipe-pane -o -t "$T0" "cat >> '$state_dir/t0_conversation.log'"

        # Save declarative session profile (PR-3: A-R4, A-R5)
        python3 "$VNX_HOME/scripts/lib/tmux_session_profile.py" save \
          --state-dir "$state_dir" \
          --session "$session_name" \
          --project-root "$PROJECT_ROOT" \
          2>/dev/null || log "[start] WARN: session profile save failed (non-fatal)"
      fi

      # Re-start the receipt processor (killed by vnx_kill_all_orchestration above); the
      # supervisor launch is retired (P19).
      _vnx_maybe_start_receipt_processor "$scripts_dir" "$log_dir" "re-started"

      # Re-heal is complete — do NOT fall through to fresh-start path.
      log "Session re-heal complete. Attaching..."
      if [ -z "${TMUX:-}" ]; then
        exec tmux attach-session -t "$session_name"
      else
        tmux switch-client -t "$session_name"
      fi
      return 0
    else
      log "VNX session already running. Attaching..."
      if [ -z "${TMUX:-}" ]; then
        exec tmux attach-session -t "$session_name"
      else
        tmux switch-client -t "$session_name"
      fi
      return 0
    fi

    # Profile restart: session was killed above — fall through to fresh start below.
    # (no return here — let execution continue to the fresh session creation code)
  fi

  # ── Terminal .claude + .vnx-data symlinks ────────────────────────────
  # Symlink T0's .claude → project root .claude so Claude Code discovers
  # skills when CWD is the terminal subdirectory.
  # Symlink .vnx-data so report writes from terminal CWD land in the
  # project's runtime directory (not a relative path that escapes).
  for d in T0; do
    if [ ! -L "$terms_dir/$d/.claude" ]; then
      rm -rf "$terms_dir/$d/.claude"
      ln -s "$PROJECT_ROOT/.claude" "$terms_dir/$d/.claude"
    fi
    if [ ! -L "$terms_dir/$d/.vnx-data" ]; then
      rm -rf "$terms_dir/$d/.vnx-data"
      ln -s "$runtime_dir" "$terms_dir/$d/.vnx-data"
    fi
  done

  # ── Kill ALL stale orchestration processes ──────────────────────────────
  vnx_kill_all_orchestration "$scripts_dir" "$log_dir" "session_restart"

  log "Launching VNX tmux session with T0 only..."

  # ── T0-only layout (single window, one pane) ─────────────────────────
  local T0
  T0=$(tmux new-session -d -s "$session_name" -n main -c "$terms_dir/T0" -P -F '#{pane_id}')
  tmux set-option -t "$session_name" -g allow-rename off
  tmux set-window-option -t "$session_name:main" automatic-rename off
  tmux set-window-option -t "$session_name:main" allow-rename off

  # Pane title and UI.
  tmux select-pane -t "$T0" -T "T0"
  tmux set -t "$session_name" -g pane-border-status top
  tmux set -t "$session_name" -g pane-border-format "#{pane_title}"
  tmux set -t "$session_name" -g mouse on

  # ── State files (panes.json + terminal_state.json) ─────────────────────
  # Startup maps only T0. Workers create their own runtime lanes on demand.
  cat > "$state_dir/panes.json" <<PJSON
{
  "session": "$session_name",
  "t0": { "pane_id": "$T0", "role": "orchestrator", "do_not_target": true, "model": "$t0_model", "provider": "$t0_provider_for_state" },
  "T0": { "pane_id": "$T0", "role": "orchestrator", "do_not_target": true, "model": "$t0_model", "provider": "$t0_provider_for_state" },
  "tracks": {}
}
PJSON
  cat > "$state_dir/terminal_state.json" <<TSJSON
{
  "schema_version": 1,
  "terminals": {}
}
TSJSON
  log "State files written (panes.json + terminal_state.json)"

  # ── Declarative session profile (PR-3: A-R4, A-R5) ──────────────────────
  python3 "$VNX_HOME/scripts/lib/tmux_session_profile.py" save \
    --state-dir "$state_dir" \
    --session "$session_name" \
    --project-root "$PROJECT_ROOT" \
    2>/dev/null || log "[start] WARN: session profile save failed (non-fatal)"

  # T0-only startup does not create per-terminal worker worktrees. Use
  # 'vnx new-worktree <name>' for feature worktrees.

  # ── Conversation capture (pipe-pane) ───────────────────────────────────
  tmux pipe-pane -o -t "$T0" "cat >> '$state_dir/t0_conversation.log'"
  log "Conversation capture enabled for T0"

  # ── Receipt processor (launchd-guarded; the supervisor launch is retired, P19) ──
  _vnx_maybe_start_receipt_processor "$scripts_dir" "$log_dir" "started"

  # ── Clean tmux environment (prevent cross-project contamination) ──────
  # PR-3: VNX_VARS list is canonical in vnx_start_runtime.py. Shell reads it
  # via Python to stay in sync. Falls back to hardcoded list if Python unavailable.
  local _vnx_vars_list
  _vnx_vars_list="$(PYTHONSAFEPATH=1 PYTHONPATH="$VNX_HOME/scripts/lib${PYTHONPATH:+:$PYTHONPATH}" python3 -c "from vnx_start_runtime import VNX_VARS; print(' '.join(VNX_VARS))" 2>/dev/null)" \
    || _vnx_vars_list="PROJECT_ROOT VNX_HOME VNX_DATA_DIR VNX_STATE_DIR VNX_DISPATCH_DIR VNX_LOGS_DIR VNX_SKILLS_DIR VNX_PIDS_DIR VNX_LOCKS_DIR VNX_SOCKETS_DIR VNX_REPORTS_DIR VNX_DB_DIR"
  for _vnx_var in $_vnx_vars_list; do
    tmux set-environment -g -u "$_vnx_var" 2>/dev/null || true
  done
  tmux set-environment -t "$session_name" PROJECT_ROOT "$PROJECT_ROOT"
  tmux set-environment -t "$session_name" VNX_HOME "$VNX_HOME"
  tmux set-environment -t "$session_name" VNX_DATA_DIR "$VNX_DATA_DIR"
  tmux set-environment -t "$session_name" VNX_STATE_DIR "$state_dir"
  tmux set-environment -t "$session_name" VNX_DISPATCH_DIR "$dispatch_dir"
  tmux set-environment -t "$session_name" VNX_SKILLS_DIR "${VNX_SKILLS_DIR:-}"

  # ── Launch CLI in the T0 pane ─────────────────────────────────────────
  # MCP FIX: Source shell profile to ensure MCP servers inherit proper
  # environment (node, nvm, PATH). Without this, MCP servers fail in tmux.
  # SKILL FIX: Explicit cd to terminal dir so Claude Code discovers
  # .claude/skills/ via the symlink (tmux -c flag alone is insufficient).
  # ENV FIX: Unset stale VNX vars from tmux global env, then re-export
  # correct values for current project. This prevents cross-project
  # contamination (e.g. project-a paths leaking into project-b).
  _vnx_type_t0_line "$T0" "$t0_line" || exit 1

  # Focus T0.
  tmux select-pane -t "$T0"

  # ── Status ─────────────────────────────────────────────────────────────
  echo ""
  echo "VNX SESSION LAUNCHED"
  echo ""
  [ -n "$profile_name" ] && echo "Profile: $profile_name"
  [ -n "$preset_name" ] && echo "Preset: $preset_name"
  echo "Started T0 in tmux session $session_name. Workers spawn on-demand (subprocess lane)."
  echo "Layout: T0 only  |  T0: $t0_provider_label ($t0_model)"

  # Show skip-permissions status
  local skip_summary=""
  [ "$t0_skip" = "1" ] && skip_summary="${skip_summary}T0 "
  if [ -n "$skip_summary" ]; then
    echo "Skip-permissions: ${skip_summary}"
  fi

  echo ""
  echo "Controls:"
  echo "  Ctrl+B D ....... Detach (keep running)"
  echo ""
  echo "Logs: $log_dir/"
  echo ""

  # Attach.
  if [ -z "${TMUX:-}" ]; then
    exec tmux attach-session -t "$session_name"
  else
    tmux switch-client -t "$session_name"
  fi
}
