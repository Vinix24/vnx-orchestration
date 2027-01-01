#!/usr/bin/env bash
# Create or remove a git worktree for a feature plan.
# All agents work in the same worktree; dependencies prevent conflicts.
#
# Usage:
#   vnx_worktree_setup.sh create <name> [base_ref]
#   vnx_worktree_setup.sh remove <name>
#   vnx_worktree_setup.sh list
#   vnx_worktree_setup.sh path <name>
#
# Examples:
#   vnx_worktree_setup.sh create fp04       # worktree from HEAD
#   vnx_worktree_setup.sh create fp04 main  # worktree from main
#   vnx_worktree_setup.sh remove fp04
#   vnx_worktree_setup.sh list

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/vnx_paths.sh
source "$SCRIPT_DIR/lib/vnx_paths.sh"

# Ask worktree_location.py once; no bash logic of our own. Empty output = key unset, so the
# legacy sibling layout (<repo>-wt-<name>) stays; a refusal (parent missing/unreadable) aborts.
_configured_root() {
    local out
    out=$(python3 "$SCRIPT_DIR/lib/worktree_location.py" configured-create-root "$PROJECT_ROOT") || {
        echo "ERROR: worktree location refused (see reason above)" >&2
        return 1
    }
    echo "$out"
}

_worktree_path() {
    local name="$1" root
    root=$(_configured_root) || return 1
    if [ -n "$root" ]; then
        echo "${root}/wt-${name}"
    else
        echo "${PROJECT_ROOT}-wt-${name}"
    fi
}

# "<head>\t<branch>\t<path>" for every linked worktree git has registered (first record = main checkout).
_linked_worktrees() {
    local out
    out=$(git -C "$PROJECT_ROOT" worktree list --porcelain) || {
        echo "ERROR: git worktree list failed for $PROJECT_ROOT" >&2
        return 1
    }
    awk 'function row() { if (n > 1) print h "\t" b "\t" p }
         /^worktree / { row(); n++; p = substr($0, 10); h = "-"; b = "(detached HEAD)" }
         /^HEAD / { h = substr($2, 1, 7) }
         /^branch / { b = "[" substr($0, 19) "]" }
         END { row() }' <<< "$out"
}

# The directory a reader acts on for <name>: the registered wt-<name> (or legacy sibling) tree,
# wherever it stands; none registered: the create location. Two places are refused.
_existing_worktree_path() {
    local name="$1" rows sibling head branch path hits=""
    rows=$(_linked_worktrees) || return 1
    sibling="$(cd "$PROJECT_ROOT" && pwd -P)-wt-${name}" || return 1
    while IFS=$'\t' read -r head branch path; do
        [ -d "$path" ] || continue
        if [ "${path##*/}" = "wt-${name}" ] || [ "$path" = "$sibling" ]; then
            hits="${hits}${hits:+$'\n'}${path}"
        fi
    done <<< "$rows"
    case "$hits" in
        "") _worktree_path "$name" ;;
        *$'\n'*)
            echo "ERROR: worktree '$name' stands in more than one place:" >&2
            echo "$hits" >&2
            return 1 ;;
        *) echo "$hits" ;;
    esac
}

cmd_create() {
    local name="${1:?Usage: vnx_worktree_setup.sh create <name> [base_ref]}"
    local base_ref="${2:-HEAD}"
    local wt_dir
    wt_dir=$(_worktree_path "$name") || return 1
    local branch="vnx/${name}"

    if [ -d "$wt_dir" ]; then
        echo "Worktree already exists: $wt_dir"
        echo "Branch: $(git -C "$wt_dir" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        return 0
    fi

    echo "Creating worktree: $wt_dir (branch: $branch, base: $base_ref)"
    git -C "$PROJECT_ROOT" worktree add -b "$branch" "$wt_dir" "$base_ref"
    echo "Done. All agents can work in: $wt_dir"
}

cmd_remove() {
    local name="${1:?Usage: vnx_worktree_setup.sh remove <name>}"
    local wt_dir
    wt_dir=$(_existing_worktree_path "$name") || return 1

    if [ ! -d "$wt_dir" ]; then
        echo "Worktree does not exist: $wt_dir"
        return 0
    fi

    # Safety: warn if there are uncommitted changes
    local dirty_count
    dirty_count=$(git -C "$wt_dir" status --porcelain --ignore-submodules=dirty 2>/dev/null | wc -l | tr -d ' ' || true)
    if [ "$dirty_count" -gt 0 ]; then
        echo "WARNING: $dirty_count uncommitted files in $wt_dir"
        echo "Aborting. Commit or discard changes first, or use: git worktree remove --force $wt_dir"
        return 1
    fi

    # Check for unmerged .vnx-data (isolated model)
    local wt_data="$wt_dir/.vnx-data"
    if [ -d "$wt_data" ] && [ ! -L "$wt_data" ] && [ -f "$wt_data/.snapshot_meta" ]; then
        local report_count
        # `|| true`: unified_reports/ may be absent; find then exits non-zero and
        # pipefail would abort the removal before the unmerged-reports warning.
        report_count=$(find "$wt_data/unified_reports" -name "*.md" 2>/dev/null | wc -l | tr -d ' ' || true)
        if [ "$report_count" -gt 0 ]; then
            echo "WARNING: $report_count unmerged reports in $wt_data/unified_reports/"
            echo "Run 'vnx worktree-stop --merge-only' first to preserve intelligence,"
            echo "or use: vnx_worktree_setup.sh remove $name --force"
            if [ "${2:-}" != "--force" ]; then
                return 1
            fi
            echo "Force removal requested — data will be lost."
        fi
    fi

    echo "Removing worktree: $wt_dir"
    git -C "$PROJECT_ROOT" worktree remove "$wt_dir"

    # Clean up branch if it was merged
    local branch="vnx/${name}"
    if git -C "$PROJECT_ROOT" branch --merged | grep -q "$branch"; then
        echo "Branch $branch is merged, deleting..."
        git -C "$PROJECT_ROOT" branch -d "$branch" 2>/dev/null || true
    else
        echo "Branch $branch is NOT merged, keeping it."
    fi
}

cmd_init_terminals() {
    local base_ref="${1:-main}"
    for t in T1 T2 T3; do
        local track
        case "$t" in T1) track="A";; T2) track="B";; T3) track="C";; esac
        local wt_dir
        wt_dir=$(_existing_worktree_path "$t") || return 1
        local branch="track/${track}"

        if [ -d "$wt_dir" ]; then
            echo "[$t] Worktree exists: $wt_dir ($(git -C "$wt_dir" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown))"
        else
            git -C "$PROJECT_ROOT" worktree add -b "$branch" "$wt_dir" "$base_ref" 2>/dev/null || \
            git -C "$PROJECT_ROOT" worktree add "$wt_dir" "$branch" 2>/dev/null || {
                echo "[$t] ERROR: Failed to create worktree (branch $branch may already exist)"
                continue
            }
            # Symlink .venv (shared across all worktrees)
            ln -sf "${PROJECT_ROOT}/.venv" "$wt_dir/.venv"
            # Symlink .claude/vnx-system (orchestration is shared, read-only for workers)
            mkdir -p "$wt_dir/.claude" 2>/dev/null || true
            ln -sf "${PROJECT_ROOT}/.claude/vnx-system" "$wt_dir/.claude/vnx-system" 2>/dev/null || true
            # Isolated .vnx-data with intelligence snapshot (Option 1C)
            # Use VNX_*_DIR basename conventions to derive subdirectory names
            local _state_sub; _state_sub="$(basename "$VNX_STATE_DIR")"
            local _db_sub; _db_sub="$(basename "$VNX_DB_DIR")"
            local _reports_sub; _reports_sub="$(basename "$VNX_REPORTS_DIR")"
            local _dispatch_sub; _dispatch_sub="$(basename "$VNX_DISPATCH_DIR")"
            local _logs_sub; _logs_sub="$(basename "$VNX_LOGS_DIR")"
            local _pids_sub; _pids_sub="$(basename "$VNX_PIDS_DIR")"
            local _locks_sub; _locks_sub="$(basename "$VNX_LOCKS_DIR")"
            local main_data="$VNX_DATA_DIR"
            local wt_data="$wt_dir/.vnx-data"
            mkdir -p "$wt_data/$_state_sub" \
                     "$wt_data/$_dispatch_sub"/{pending,active,completed,rejected,failed} \
                     "$wt_data/$_reports_sub" \
                     "$wt_data/$_db_sub" \
                     "$wt_data/$_logs_sub" \
                     "$wt_data/$_pids_sub" \
                     "$wt_data/$_locks_sub" \
                     "$wt_data/receipts" \
                     "$wt_data/profiles" \
                     "$wt_data/startup_presets"
            # Snapshot intelligence from main
            for db_name in intelligence.db quality_intelligence.db vnx_intelligence.db; do
                [ -f "$main_data/$_db_sub/$db_name" ] && cp "$main_data/$_db_sub/$db_name" "$wt_data/$_db_sub/$db_name" 2>/dev/null || true
            done
            [ -f "$VNX_STATE_DIR/t0_receipts.ndjson" ] && cp "$VNX_STATE_DIR/t0_receipts.ndjson" "$wt_data/$_state_sub/t0_receipts.ndjson" 2>/dev/null || true
            [ -d "$main_data/startup_presets" ] && cp -R "$main_data/startup_presets/." "$wt_data/startup_presets/" 2>/dev/null || true
            # Write snapshot metadata
            echo "snapshot_date=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$wt_data/.snapshot_meta"
            echo "source_dir=$main_data" >> "$wt_data/.snapshot_meta"
            # Write .env_override for VNX_DATA_DIR isolation (Option 3B)
            cat > "$wt_data/.env_override" <<OVERRIDE
# Auto-generated by vnx_worktree_setup.sh init-terminals ($(date -u +%Y-%m-%dT%H:%M:%SZ))
export VNX_DATA_DIR='$wt_data'
export VNX_DATA_DIR_EXPLICIT=1
OVERRIDE
            echo "[$t] Created: $wt_dir (branch: $branch, isolated .vnx-data)"
        fi
    done
}

cmd_sync() {
    local sync_errors=0
    for t in T1 T2 T3; do
        local wt_dir
        wt_dir=$(_existing_worktree_path "$t") || return 1
        [ -d "$wt_dir" ] || continue
        local branch
        branch="$(git -C "$wt_dir" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        echo "[$t] Syncing $branch with main..."
        if git -C "$wt_dir" fetch origin main 2>/dev/null && \
           git -C "$wt_dir" rebase origin/main 2>/dev/null; then
            echo "[$t] OK — rebased on origin/main"
        else
            echo "[$t] CONFLICT — manual resolve needed in $wt_dir"
            git -C "$wt_dir" rebase --abort 2>/dev/null || true
            sync_errors=$((sync_errors + 1))
        fi
    done
    [ "$sync_errors" -eq 0 ] || echo "WARNING: $sync_errors worktree(s) had conflicts"
}

cmd_list() {
    local rows head branch path note found=0
    rows=$(_linked_worktrees) || return 1
    echo "VNX-managed worktrees:"
    while IFS=$'\t' read -r head branch path; do
        case "${path##*/}" in wt-*|*-wt-*) ;; *) continue ;; esac
        note=""
        [ -d "$path" ] || note="  (folder is gone)"
        echo "$path  $head $branch$note"
        found=1
    done <<< "$rows"
    [ "$found" -eq 1 ] || echo "  (none)"
}

cmd_path() {
    _existing_worktree_path "${1:?Usage: vnx_worktree_setup.sh path <name>}"
}

case "${1:-help}" in
    create) shift; cmd_create "$@" ;;
    remove) shift; cmd_remove "$@" ;;
    init-terminals) shift; cmd_init_terminals "$@" ;;
    sync)   cmd_sync ;;
    list)   cmd_list ;;
    path)   shift; cmd_path "$@" ;;
    *)
        echo "Usage: vnx_worktree_setup.sh {create|remove|init-terminals|sync|list|path} [args...]"
        echo ""
        echo "  create <name> [base_ref]     Create worktree at <VNX_WORKTREE_ROOT>/wt-<name> (unset: <project>-wt-<name>)"
        echo "  remove <name>                Remove worktree (fails if dirty)"
        echo "  init-terminals [base_ref]    Create T1/T2/T3 worktrees with track branches"
        echo "  sync                         Rebase all terminal worktrees on origin/main"
        echo "  list                         Show VNX-managed worktrees"
        echo "  path <name>                  Print the directory of worktree <name>, wherever it stands"
        exit 1
        ;;
esac
