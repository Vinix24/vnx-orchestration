#!/bin/bash
# Shared path resolver for VNX scripts.
# Allows environment overrides while defaulting to repo-relative paths.

# Snapshot the caller's strict-mode options so they can be restored at the end.
# Do NOT capture this with `$(set +o)`: bash clears errexit inside a command
# substitution, so that snapshot always reads "errexit off" and the restore
# silently turned `set -e` off in the caller (nounset/pipefail survived — only
# -e was lost). `[[ -o ... ]]` tests the option in the *current* shell, so it
# reports the truth on bash 3.2 as well as newer bash.
__VNX_PATHS_ERREXIT=0
if [[ -o errexit ]]; then __VNX_PATHS_ERREXIT=1; fi
__VNX_PATHS_NOUNSET=0
if [[ -o nounset ]]; then __VNX_PATHS_NOUNSET=1; fi
__VNX_PATHS_PIPEFAIL=0
if [[ -o pipefail ]]; then __VNX_PATHS_PIPEFAIL=1; fi

# Restore the caller's strict mode exactly (a no-op for options it never had on).
# Also called from the central-install write guard before its unconditional exit.
_vnx_paths_restore_strict_mode() {
  if [ "$__VNX_PATHS_ERREXIT" = "1" ]; then set -e; else set +e; fi
  if [ "$__VNX_PATHS_NOUNSET" = "1" ]; then set -u; else set +u; fi
  if [ "$__VNX_PATHS_PIPEFAIL" = "1" ]; then set -o pipefail; else set +o pipefail; fi
}

set -euo pipefail

# Resolve this file's directory without clobbering the caller's SCRIPT_DIR.
_VNX_PATHS_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

_vnx_canon_dir() {
  if [ -d "$1" ]; then
    (cd -P "$1" && pwd -P)
  else
    printf '%s\n' "$1"
  fi
}

_vnx_is_embedded_layout() {
  [ "$(basename "$1")" = "vnx-system" ] && [ "$(basename "$(dirname "$1")")" = ".claude" ]
}

# Mirror of vnx_paths.py is_packaged_engine: pip installed the engine.
_vnx_is_packaged_engine() {
  case "$1/" in
    */site-packages/*|*/dist-packages/*) [ -d "$1/scripts" ] && [ ! -e "$1/.git" ] ;;
    *) return 1 ;;
  esac
}

_vnx_git_toplevel() {
  local git_root=""
  git_root="$(git -C "$1" rev-parse --show-toplevel 2>/dev/null)" || true
  if [ -n "$git_root" ]; then
    _vnx_canon_dir "$git_root"
  fi
}

_vnx_git_common_root() {
  local common_dir=""
  common_dir="$(git -C "$1" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || true
  if [ -z "$common_dir" ]; then
    return 0
  fi
  if [ "$(basename "$common_dir")" = ".git" ]; then
    _vnx_canon_dir "$(dirname "$common_dir")"
  else
    _vnx_canon_dir "$common_dir"
  fi
}

# ── State-root resolver (PR-PIP-2) ─────────────────────────────────────────
# Lockstep mirror of scripts/lib/vnx_paths.py _resolve_state_root /
# _resolve_state_project_id. Keep the ordering identical across py + sh + bin.

# Validate a project_id against ^[a-z][a-z0-9-]{1,31}$ (mirror of PROJECT_ID_RE).
_vnx_valid_project_id() {
  printf '%s' "$1" | grep -Eq '^[a-z][a-z0-9-]{1,31}$'
}

# Best-effort project_id: VNX_PROJECT_ID env, else nearest .vnx-project-id
# marker walking up from $1. Needs no operator_id (parity with the lenient
# Python marker lookup). Prints the validated id (or nothing). Always returns 0.
_vnx_state_project_id() {
  local proot="$1" dir first
  if [ -n "${VNX_PROJECT_ID:-}" ] && _vnx_valid_project_id "$VNX_PROJECT_ID"; then
    printf '%s' "$VNX_PROJECT_ID"
    return 0
  fi
  dir="$proot"
  while [ -n "$dir" ]; do
    if [ -f "$dir/.vnx-project-id" ]; then
      first="$(head -1 "$dir/.vnx-project-id" 2>/dev/null | tr -d '[:space:]')"
      if [ -n "$first" ] && _vnx_valid_project_id "$first"; then
        printf '%s' "$first"
      fi
      return 0
    fi
    [ "$dir" = "/" ] && break
    dir="$(dirname "$dir")"
  done
  return 0
}

# Ordered state-root resolution (first applicable wins). Args: <project_id> <project_root>.
# Step 1 (explicit VNX_DATA_DIR_EXPLICIT) is handled by the caller before this
# runs. Prints the resolved data root. Always returns 0.
_vnx_resolve_state_root() {
  local pid="$1" proot="$2"
  # 2. VNX_DATA_HOME — operator-chosen data home, per-project subdir.
  if [ -n "${VNX_DATA_HOME:-}" ] && [ -n "$pid" ]; then
    printf '%s/%s' "${VNX_DATA_HOME%/}" "$pid"
    return 0
  fi
  # 3. Existing central install — keep resolving to ~/.vnx-data/<id>.
  if [ -n "$pid" ] && [ -d "$HOME/.vnx-data/$pid" ]; then
    printf '%s/.vnx-data/%s' "$HOME" "$pid"
    return 0
  fi
  # 4. Existing dev checkout / pre-migration install — keep project-local dir.
  if [ -d "$proot/.vnx-data" ]; then
    printf '%s/.vnx-data' "$proot"
    return 0
  fi
  # 5. Fresh install: central per-project data directory.
  if [ -n "$pid" ]; then
    printf '%s/.vnx-data/%s' "$HOME" "$pid"
    return 0
  fi
  # Collision-safety: no resolvable project_id → stay project-local, never guess.
  printf '%s/.vnx-data' "$proot"
  return 0
}

# Always compute VNX_HOME from this script's location first (ground truth).
if [ "$(basename "$_VNX_PATHS_DIR")" = "lib" ]; then
  _VNX_HOME_FROM_SCRIPT="$(cd -P "$_VNX_PATHS_DIR/../.." && pwd -P)"
else
  _VNX_HOME_FROM_SCRIPT="$(cd -P "$_VNX_PATHS_DIR/.." && pwd -P)"
fi

# Default VNX_HOME to the dist root (parent of bin/ or scripts/).
# Only trust VNX_BIN/VNX_EXECUTABLE if they resolve to the same project tree
# as this script — prevents cross-project contamination from inherited env vars.
if [ -n "${VNX_BIN:-}" ]; then
  _VNX_HOME_FROM_BIN="$(cd -P "$(dirname "$VNX_BIN")/.." 2>/dev/null && pwd -P)" || _VNX_HOME_FROM_BIN=""
  if [ "$_VNX_HOME_FROM_BIN" = "$_VNX_HOME_FROM_SCRIPT" ]; then
    VNX_HOME_DEFAULT="$_VNX_HOME_FROM_BIN"
  else
    VNX_HOME_DEFAULT="$_VNX_HOME_FROM_SCRIPT"
  fi
  unset _VNX_HOME_FROM_BIN
elif [ -n "${VNX_EXECUTABLE:-}" ]; then
  _VNX_HOME_FROM_EXEC="$(cd -P "$(dirname "$VNX_EXECUTABLE")/.." 2>/dev/null && pwd -P)" || _VNX_HOME_FROM_EXEC=""
  if [ "$_VNX_HOME_FROM_EXEC" = "$_VNX_HOME_FROM_SCRIPT" ]; then
    VNX_HOME_DEFAULT="$_VNX_HOME_FROM_EXEC"
  else
    VNX_HOME_DEFAULT="$_VNX_HOME_FROM_SCRIPT"
  fi
  unset _VNX_HOME_FROM_EXEC
else
  VNX_HOME_DEFAULT="$_VNX_HOME_FROM_SCRIPT"
fi
unset _VNX_HOME_FROM_SCRIPT
VNX_HOME_DEFAULT="$(_vnx_canon_dir "$VNX_HOME_DEFAULT")"

# Default runtime/bootstrap root.
#
# Three layouts must be distinguished, because VNX_HOME (immutable code) and
# PROJECT_ROOT (per-project runtime state) only coincide for a self-dev checkout:
#
#   1. Embedded     — VNX_HOME nested under the project's .claude tree (see
#                     _vnx_is_embedded_layout)                  → PROJECT_ROOT = <project>
#   2. Central      — VNX_HOME = a shared versioned install     → PROJECT_ROOT = CWD git root
#   3. Standalone   — VNX_HOME = a vnx-orchestration checkout   → PROJECT_ROOT = VNX_HOME
#   4. Packaged     — VNX_HOME pip-installed, no .git of its own → as Central
#
# Layouts 2 and 3 both have "VNX_HOME is its own git repo root"; the central
# install is distinguished *only* by a .vnx-install-mode marker written by the
# installer. The earlier CWD-git-root-mismatch fallback was removed: a worktree
# of vnx-orchestration itself yields a differing CWD git root and mis-fired the
# heuristic, collapsing PROJECT_ROOT onto the parent repo (issue #225 /
# PR-WAVE4-1 CI regression). See the Wave 4 install-central synthesis.
_VNX_HOME_GIT_ROOT="$(_vnx_git_toplevel "$VNX_HOME_DEFAULT")"
_vnx_packaged=false
if _vnx_is_packaged_engine "$VNX_HOME_DEFAULT"; then _vnx_packaged=true; fi

# Canonical repo root owns git-tracked intelligence/provenance. Default to
# VNX_HOME; the branches below repoint it to the project in central mode so
# intelligence exports land in the project, not the immutable code tree.
VNX_CANONICAL_ROOT_DEFAULT="$VNX_HOME_DEFAULT"

if _vnx_is_embedded_layout "$VNX_HOME_DEFAULT"; then
  PROJECT_ROOT_DEFAULT="$(cd -P "$VNX_HOME_DEFAULT/../.." && pwd -P)"
elif [ -n "${VNX_PROJECT_ROOT:-}" ] && [ -d "$VNX_PROJECT_ROOT" ] \
  && [ "$(_vnx_canon_dir "$VNX_PROJECT_ROOT")" != "$VNX_HOME_DEFAULT" ]; then
  # Explicit override exported by the central-install shim (belt-and-suspenders).
  # Ignored when it points at VNX_HOME itself (shim mis-detection) — parity with
  # the Python resolver's _vnx_project_root_override guard; falls through to the
  # git-root branch below.
  PROJECT_ROOT_DEFAULT="$(_vnx_canon_dir "$VNX_PROJECT_ROOT")"
  _VNX_CANONICAL_FROM_PROJECT="$(_vnx_git_toplevel "$PROJECT_ROOT_DEFAULT")"
  if [ -n "$_VNX_CANONICAL_FROM_PROJECT" ]; then
    VNX_CANONICAL_ROOT_DEFAULT="$_VNX_CANONICAL_FROM_PROJECT"
  else
    VNX_CANONICAL_ROOT_DEFAULT="$PROJECT_ROOT_DEFAULT"
  fi
  unset _VNX_CANONICAL_FROM_PROJECT
elif [ "$_vnx_packaged" = "true" ] || [ "$_VNX_HOME_GIT_ROOT" = "$VNX_HOME_DEFAULT" ]; then
  # A package, or VNX_HOME is its own git repo root: central install OR dev checkout.
  _vnx_is_central=false
  # Signals: a pip install, or the marker written by install-central.sh.
  if [ "$_vnx_packaged" = "true" ] || { [ -f "${VNX_HOME_DEFAULT}/.vnx-install-mode" ] \
    && [ "$(cat "${VNX_HOME_DEFAULT}/.vnx-install-mode" 2>/dev/null)" = "central" ]; }; then
    _vnx_is_central=true
  fi

  _CWD_GIT_ROOT=""
  if [ "$_vnx_is_central" = "true" ]; then
    _CWD_GIT_ROOT="$(_vnx_git_toplevel "$(pwd)")"
    if [ -z "$_CWD_GIT_ROOT" ]; then
      _CWD_GIT_ROOT="$(pwd)"
    fi
    # Safety: never let PROJECT_ROOT collapse to filesystem root or empty.
    if [ "$_CWD_GIT_ROOT" = "/" ] || [ -z "$_CWD_GIT_ROOT" ]; then
      _CWD_GIT_ROOT="$VNX_HOME_DEFAULT"
    fi
    PROJECT_ROOT_DEFAULT="$(_vnx_canon_dir "$_CWD_GIT_ROOT")"
    # Intelligence exports follow the project, not the immutable code tree.
    VNX_CANONICAL_ROOT_DEFAULT="$(_vnx_git_toplevel "$PROJECT_ROOT_DEFAULT")"
    if [ -z "${VNX_CANONICAL_ROOT_DEFAULT:-}" ]; then
      VNX_CANONICAL_ROOT_DEFAULT="$PROJECT_ROOT_DEFAULT"
    fi
  else
    # Standalone dev checkout: runtime/bootstrap stay local to the checkout.
    PROJECT_ROOT_DEFAULT="$VNX_HOME_DEFAULT"
    _VNX_HOME_COMMON_ROOT="$(_vnx_git_common_root "$VNX_HOME_DEFAULT")"
    if [ -n "$_VNX_HOME_COMMON_ROOT" ]; then
      VNX_CANONICAL_ROOT_DEFAULT="$_VNX_HOME_COMMON_ROOT"
    fi
    unset _VNX_HOME_COMMON_ROOT
  fi
  unset _vnx_is_central _CWD_GIT_ROOT
else
  PROJECT_ROOT_DEFAULT="$(cd -P "$VNX_HOME_DEFAULT/.." && pwd -P)"
fi
unset _VNX_HOME_GIT_ROOT

# Guard against cross-project env contamination:
# If inherited VNX_HOME points to a different project tree than VNX_HOME_DEFAULT
# (computed from this script's location), reset it and all derived paths.
if [ -n "${VNX_HOME:-}" ] && [ "$VNX_HOME" != "$VNX_HOME_DEFAULT" ]; then
  # Preserve explicit VNX_DATA_DIR + VNX_STATE_DIR overrides (worktree isolation).
  # The guard's job is to derive an unset state dir from VNX_HOME, not to overrule
  # an explicitly pinned one: an explicit VNX_STATE_DIR must win (OI-1160: the old
  # unset-only path silently clobbered it back to $VNX_DATA_DIR/state, which breaks
  # the receipt-processor shell lane under a mismatched inherited VNX_HOME).
  _vnx_saved_data_dir="${VNX_DATA_DIR:-}"
  _vnx_saved_state_dir="${VNX_STATE_DIR:-}"
  unset VNX_HOME PROJECT_ROOT VNX_CANONICAL_ROOT VNX_INTELLIGENCE_DIR VNX_STATE_DIR VNX_DISPATCH_DIR VNX_LOGS_DIR VNX_PIDS_DIR VNX_LOCKS_DIR VNX_REPORTS_DIR VNX_HEADLESS_REPORTS_DIR VNX_DB_DIR
  if [ -n "$_vnx_saved_data_dir" ]; then
    VNX_DATA_DIR="$_vnx_saved_data_dir"
  else
    unset VNX_DATA_DIR
  fi
  if [ -n "$_vnx_saved_state_dir" ]; then
    VNX_STATE_DIR="$_vnx_saved_state_dir"
  fi
  unset _vnx_saved_data_dir _vnx_saved_state_dir
fi
export VNX_HOME="${VNX_HOME:-$VNX_HOME_DEFAULT}"

# Reject inherited PROJECT_ROOT/VNX_CANONICAL_ROOT values unless they match the
# resolver's current layout model exactly.
if [ -n "${PROJECT_ROOT:-}" ]; then
  _vnx_current_project_root="$(cd "$PROJECT_ROOT" 2>/dev/null && pwd)" || _vnx_current_project_root="$PROJECT_ROOT"
  if [ "$_vnx_current_project_root" != "$PROJECT_ROOT_DEFAULT" ]; then
    unset PROJECT_ROOT
  fi
fi
if [ -n "${VNX_CANONICAL_ROOT:-}" ]; then
  _vnx_current_canonical_root="$(cd "$VNX_CANONICAL_ROOT" 2>/dev/null && pwd)" || _vnx_current_canonical_root="$VNX_CANONICAL_ROOT"
  if [ "$_vnx_current_canonical_root" != "$VNX_CANONICAL_ROOT_DEFAULT" ]; then
    unset VNX_CANONICAL_ROOT
  fi
fi
unset _vnx_current_project_root _vnx_current_canonical_root

export PROJECT_ROOT="${PROJECT_ROOT:-$PROJECT_ROOT_DEFAULT}"
export VNX_CANONICAL_ROOT="${VNX_CANONICAL_ROOT:-$VNX_CANONICAL_ROOT_DEFAULT}"

# Data directory (runtime root). PR-PIP-2: when not explicitly set, resolve via
# the ordered state-root resolver (explicit > VNX_DATA_HOME > ~/.vnx-data/<id>
# if exists > project-local if exists > fresh default). Lockstep with vnx_paths.py.
if [ -z "${VNX_DATA_DIR:-}" ]; then
  _vnx_state_pid="$(_vnx_state_project_id "$PROJECT_ROOT")"
  VNX_DATA_DIR="$(_vnx_resolve_state_root "$_vnx_state_pid" "$PROJECT_ROOT")"
  unset _vnx_state_pid
fi
export VNX_DATA_DIR
export VNX_STATE_DIR="${VNX_STATE_DIR:-$VNX_DATA_DIR/state}"
export VNX_DISPATCH_DIR="${VNX_DISPATCH_DIR:-$VNX_DATA_DIR/dispatches}"
export VNX_LOGS_DIR="${VNX_LOGS_DIR:-$VNX_DATA_DIR/logs}"
export VNX_PIDS_DIR="${VNX_PIDS_DIR:-$VNX_DATA_DIR/pids}"
export VNX_LOCKS_DIR="${VNX_LOCKS_DIR:-$VNX_DATA_DIR/locks}"
export VNX_SOCKETS_DIR="${VNX_SOCKETS_DIR:-$VNX_DATA_DIR/sockets}"
export VNX_REPORTS_DIR="${VNX_REPORTS_DIR:-$VNX_DATA_DIR/unified_reports}"
export VNX_HEADLESS_REPORTS_DIR="${VNX_HEADLESS_REPORTS_DIR:-$VNX_REPORTS_DIR/headless}"
export VNX_DB_DIR="${VNX_DB_DIR:-$VNX_DATA_DIR/database}"
export LEGACY_REPORTS_DIR="${LEGACY_REPORTS_DIR:-$VNX_HOME/unified_reports}"

# Git-tracked intelligence directory (portable across worktrees).
export VNX_INTELLIGENCE_DIR="${VNX_INTELLIGENCE_DIR:-$VNX_CANONICAL_ROOT/.vnx-intelligence}"

# F37: Haiku semantic classifier — enriches auto-reports with LLM classification
export VNX_HAIKU_CLASSIFY="${VNX_HAIKU_CLASSIFY:-1}"

# ── Worktree PROJECT_ROOT override ──────────────────────────────
# When CWD is a git worktree of the same project, override PROJECT_ROOT
# and re-derive all data paths so each worktree gets its own session.
_vnx_cwd="$(pwd)"
if [ "$_vnx_cwd" != "$PROJECT_ROOT" ]; then
  _vnx_cwd_git_root="$(_vnx_git_toplevel "$_vnx_cwd")"
  _vnx_cwd_common_root="$(_vnx_git_common_root "$_vnx_cwd")"
  _vnx_project_common_root="$(_vnx_git_common_root "$PROJECT_ROOT")"
  if [ -n "${_vnx_cwd_git_root:-}" ] && [ -n "${_vnx_cwd_common_root:-}" ] && [ "$_vnx_cwd_common_root" = "$_vnx_project_common_root" ] && [ "$_vnx_cwd_git_root" != "$PROJECT_ROOT" ]; then
    export PROJECT_ROOT="$_vnx_cwd_git_root"
    # Re-derive data paths for this worktree (unless explicitly overridden)
    if [ -z "${_vnx_saved_data_dir:-}" ] && { [ -z "${VNX_DATA_DIR:-}" ] || [ "$VNX_DATA_DIR" = "$_vnx_project_common_root/.vnx-data" ]; }; then
      export VNX_DATA_DIR="$PROJECT_ROOT/.vnx-data"
      export VNX_STATE_DIR="$VNX_DATA_DIR/state"
      export VNX_DISPATCH_DIR="$VNX_DATA_DIR/dispatches"
      export VNX_LOGS_DIR="$VNX_DATA_DIR/logs"
      export VNX_PIDS_DIR="$VNX_DATA_DIR/pids"
      export VNX_LOCKS_DIR="$VNX_DATA_DIR/locks"
      export VNX_SOCKETS_DIR="$VNX_DATA_DIR/sockets"
      export VNX_REPORTS_DIR="$VNX_DATA_DIR/unified_reports"
      export VNX_HEADLESS_REPORTS_DIR="$VNX_REPORTS_DIR/headless"
      export VNX_DB_DIR="$VNX_DATA_DIR/database"
    fi
    # Re-derive skills dir
    if [ -d "$PROJECT_ROOT/.claude/skills" ]; then
      export VNX_SKILLS_DIR="$PROJECT_ROOT/.claude/skills"
    fi
  fi
fi
unset _vnx_cwd _vnx_cwd_git_root _vnx_cwd_common_root _vnx_project_common_root

# Skills live outside dist; prefer a configured value, then fallback to known locations.
if [ -z "${VNX_SKILLS_DIR:-}" ]; then
  if [ -d "$PROJECT_ROOT/.claude/skills" ]; then
    export VNX_SKILLS_DIR="$PROJECT_ROOT/.claude/skills"
  else
    export VNX_SKILLS_DIR="$VNX_HOME/skills"
  fi
fi

# ── Central-install write guard ────────────────────────────────────────────
# In a central install (.vnx-install-mode=central marker in VNX_HOME) or a
# package, project state must never resolve under VNX_HOME — that tree is immutable shared code.
# If detection mis-fired and collapsed PROJECT_ROOT onto VNX_HOME (the Wave 4
# install-central bug), fail loud rather than silently writing receipts,
# dispatches and intelligence into the code tree. Standalone-dev / embedded
# layouts carry no marker, so this is a no-op there (state under the checkout is
# legitimate). The check runs after the worktree override so it sees final paths.
_vnx_guard_kind=""
if _vnx_is_packaged_engine "$VNX_HOME"; then
  _vnx_guard_kind="package"
elif [ -f "${VNX_HOME}/.vnx-install-mode" ] \
  && [ "$(cat "${VNX_HOME}/.vnx-install-mode" 2>/dev/null)" = "central" ]; then
  _vnx_guard_kind="central install"
fi
if [ -n "$_vnx_guard_kind" ]; then
  _vnx_guard_home="$(_vnx_canon_dir "$VNX_HOME")"
  for _vnx_guard_var in VNX_DATA_DIR VNX_STATE_DIR VNX_DISPATCH_DIR VNX_INTELLIGENCE_DIR; do
    _vnx_guard_val="${!_vnx_guard_var:-}"
    [ -n "$_vnx_guard_val" ] || continue
    case "$_vnx_guard_val" in
      "$_vnx_guard_home"|"$_vnx_guard_home"/*)
        printf 'ERROR: [vnx_paths] cannot write project state under immutable %s\n' "$_vnx_guard_kind" >&2
        printf 'ERROR: [vnx_paths]   %s=%s\n' "$_vnx_guard_var" "$_vnx_guard_val" >&2
        printf 'ERROR: [vnx_paths]   VNX_HOME=%s (immutable shared code)\n' "$_vnx_guard_home" >&2
        printf 'ERROR: [vnx_paths]   PROJECT_ROOT mis-detected; run from your project directory\n' >&2
        # Data-integrity guard: halt unconditionally so the misconfiguration
        # cannot proceed to write into the code tree, regardless of whether the
        # caller enabled `set -e`. Restore the caller's shell options first.
        _vnx_paths_restore_strict_mode
        exit 1
        ;;
    esac
  done
  unset _vnx_guard_home _vnx_guard_var _vnx_guard_val
fi
unset _vnx_guard_kind _vnx_packaged

# ── Resolver functions ────────────────────────────────────────
# These are callable from any script that sources vnx_paths.sh.
# They resolve runtime dependencies dynamically instead of
# relying on hardcoded version-pinned paths.

# Resolve the directory containing the node binary.
# Search order: nvm current > nvm installed versions > system PATH.
# Prints the directory path to stdout. Returns 1 if node is not found.
_resolve_node_path() {
  # nvm: current default
  local nvm_dir="${NVM_DIR:-$HOME/.nvm}"
  if [ -d "$nvm_dir/versions/node" ]; then
    # Use nvm alias default if available
    local nvm_default=""
    if [ -f "$nvm_dir/alias/default" ]; then
      nvm_default="$(cat "$nvm_dir/alias/default" 2>/dev/null | tr -d '[:space:]')"
    fi
    # Try to match exact alias, then find latest installed version
    local candidate=""
    if [ -n "$nvm_default" ]; then
      # Match nvm default alias (could be "20", "v20.18.2", "lts/iron", etc.)
      local version_prefix="${nvm_default#v}"
      version_prefix="${version_prefix#lts/}"
      candidate="$(find "$nvm_dir/versions/node" -maxdepth 1 -name "v${version_prefix}*" -type d 2>/dev/null | sort -V | tail -1)"
    fi
    # Fallback: pick the latest installed version
    if [ -z "$candidate" ]; then
      candidate="$(find "$nvm_dir/versions/node" -maxdepth 1 -name 'v*' -type d 2>/dev/null | sort -V | tail -1)"
    fi
    if [ -n "$candidate" ] && [ -x "$candidate/bin/node" ]; then
      echo "$candidate/bin"
      return 0
    fi
  fi

  # System PATH fallback
  local sys_node
  sys_node="$(command -v node 2>/dev/null)" || true
  if [ -n "$sys_node" ]; then
    dirname "$sys_node"
    return 0
  fi

  return 1
}

# Resolve the path to the Python venv activation script.
# Search order: PROJECT_ROOT/.venv > main worktree .venv.
# Prints the activate script path to stdout. Returns 1 if not found.
_resolve_venv_path() {
  # Current project root (handles worktrees with symlinked .venv)
  if [ -f "${PROJECT_ROOT}/.venv/bin/activate" ]; then
    echo "${PROJECT_ROOT}/.venv/bin/activate"
    return 0
  fi

  # Main worktree fallback (when .venv wasn't symlinked into worktree)
  local main_root=""
  main_root="$(git -C "${PROJECT_ROOT}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null | sed 's|/\.git$||')" || true
  if [ -n "$main_root" ] && [ "$main_root" != "${PROJECT_ROOT}" ] && [ -f "$main_root/.venv/bin/activate" ]; then
    echo "$main_root/.venv/bin/activate"
    return 0
  fi

  return 1
}

# Resolve the project root for a given directory.
# Primarily useful for doctor validation and external callers.
# Uses git to find the repository root, falling back to the already-computed PROJECT_ROOT.
_resolve_project_root() {
  local target_dir="${1:-$(pwd)}"
  local git_root=""
  git_root="$(git -C "$target_dir" rev-parse --show-toplevel 2>/dev/null)" || true
  if [ -n "$git_root" ]; then
    echo "$git_root"
    return 0
  fi
  # Fallback: use the already-resolved PROJECT_ROOT
  echo "${PROJECT_ROOT:-}"
  return 0
}

# Activate the project venv if available. No-op if not found.
_activate_venv() {
  local venv_activate=""
  venv_activate="$(_resolve_venv_path 2>/dev/null)" || true
  if [ -n "$venv_activate" ]; then
    # shellcheck source=/dev/null
    source "$venv_activate"
    return 0
  fi
  return 1
}

unset _VNX_PATHS_DIR
unset -f _vnx_canon_dir _vnx_is_embedded_layout _vnx_is_packaged_engine _vnx_git_toplevel _vnx_git_common_root
unset -f _vnx_valid_project_id _vnx_state_project_id _vnx_resolve_state_root
_vnx_paths_restore_strict_mode
unset __VNX_PATHS_ERREXIT __VNX_PATHS_NOUNSET __VNX_PATHS_PIPEFAIL
unset -f _vnx_paths_restore_strict_mode
