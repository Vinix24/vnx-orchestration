#!/usr/bin/env bash
# PreToolUse Hook: Worker-scope enforcement (dispatch 20260724-worker-scope-enforce-hook)
#
# Purpose: fine-grained enforcement layer on top of the coarse ADR-012
#          --allowedTools/--disallowedTools launch-time posture. Blocks a
#          Bash call matching a role's bash_deny_patterns, or a Write/Edit/
#          MultiEdit call targeting a path outside the role's file_write_scope.
#          Delegates matching to the existing worker_permissions.py matchers
#          (match_bash_deny / match_file_write_scope) — no reimplementation.
#
# Claude Code hook contract (2.1+):
#   stdin  : JSON {tool_name, tool_input, session_id, cwd, transcript_path}
#   stdout : {"hookSpecificOutput":{"hookEventName":"PreToolUse",
#            "permissionDecision":"deny","permissionDecisionReason":"..."}}
#            to deny, empty to allow (the flat {"decision":"block"} form is
#            not the PreToolUse contract; OI-1644)
#   exit   : 0 always — deny/allow is communicated via JSON stdout, never
#            the exit code. A crashing core must never surface as a hook
#            error, so the python invocation is hardened with `|| true`.
#            Exception: under VNX_GUARD_FAIL_CLOSED=1 (set by the codex hook
#            adapter, scripts/hooks/codex_hook_adapter.py, which reads empty
#            stdout as allow) a missing or failing core exits non-zero, so the
#            adapter denies instead of reading the masked failure as allow.
#
# Registration: .claude/settings.json, PreToolUse, matcher
#       Write|Edit|MultiEdit|NotebookEdit|Bash, timeout 5 (seconds).
#
# Gate: VNX_ENFORCE_WORKER_PERMISSIONS (default OFF). Unset/0 → no-op, every
#       tool call is allowed exactly as if this hook were not registered, in
#       every session of this repo including a T0 session with no dispatch
#       environment. evaluate() returns allow before any file is read.
#
# Token budget: ~60 tokens/call — fast-path exits for non-matching tools
# happen inside the Python core (pretooluse_worker_scope_enforce.py).

set -uo pipefail

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CORE="${HOOK_DIR}/pretooluse_worker_scope_enforce.py"

# Guard: core script must exist — fail open to avoid blocking all tool calls.
if [[ ! -f "$CORE" ]]; then
  if [[ "${VNX_GUARD_FAIL_CLOSED:-}" == "1" ]]; then
    echo "worker-scope core missing: $CORE" >&2
    exit 3
  fi
  exit 0
fi

# Fail open on any core error: a broken hook must never block or error out a
# legitimate tool call. Block/allow is communicated via JSON stdout only.
# Interpreter: pinned (VNX_PYTHON > repo .venv > homebrew 3.12 > python3) so the
# policy's PyYAML import does not depend on what bare python3 points at (OI-2819).
PY="python3"
if [[ -f "${HOOK_DIR}/lib_hook_python.sh" ]]; then
  # shellcheck source=/dev/null
  source "${HOOK_DIR}/lib_hook_python.sh" && PY="$(vnx_hook_python "${HOOK_DIR}/../..")" || PY="python3"
fi
if [[ "${VNX_GUARD_FAIL_CLOSED:-}" == "1" ]]; then
  "$PY" "$CORE" || { rc=$?; echo "worker-scope core exited $rc" >&2; exit "$rc"; }
  exit 0
fi
"$PY" "$CORE" || true

exit 0
