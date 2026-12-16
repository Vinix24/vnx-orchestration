#!/usr/bin/env bash
# PreToolUse Hook: Block raw provider CLI spawns (claude / kimi / codex)
#
# Purpose: Enforce governance receipt trail by blocking direct prompt-executing
#          invocations of provider CLIs. All worker dispatch must go via
#          subprocess_dispatch.py or provider_dispatch.py, which spawn CLIs via
#          Popen and always emit a receipt.
#
# Claude Code hook contract (2.1+), PreToolUse:
#   stdin  : JSON {tool_name, tool_input, session_id, cwd, transcript_path}
#   stdout : {"hookSpecificOutput":{"hookEventName":"PreToolUse",
#             "permissionDecision":"deny","permissionDecisionReason":"..."}}
#            to deny, empty to allow
#   exit   : 0 always — decision is communicated via JSON output
#            Exception: under VNX_GUARD_FAIL_CLOSED=1 (set by the codex hook
#            adapter, scripts/hooks/codex_hook_adapter.py, which reads empty
#            stdout as allow) a host without jq reads tool_name through python3,
#            and a missing detector, a failing detector or a detector answer
#            other than allow/block exits non-zero with one stderr line, so the
#            adapter denies instead of reading the masked failure as allow.
#
# OI-1643: this hook used to emit the deprecated flat
# {"decision":"block","reason":"..."} form, which is the PostToolUse/Stop/
# UserPromptSubmit contract, not PreToolUse. Claude Code's PreToolUse event
# reads hookSpecificOutput.permissionDecision instead, so blocked commands
# were silently allowed through. Fixed to the hookSpecificOutput wrapper.
#
# Detection is delegated to pretooluse_spawn_detector.py (same directory)
# for reliable cross-platform regex without bash heredoc/quoting issues.
#
# Blocked patterns:
#   claude -p / claude --print               (non-interactive print mode)
#   claude --dangerously-skip-permissions    (headless/background spawn)
#   kimi --print / kimi -p                   (prompt-executing kimi CLI)
#   codex exec <args>                        (prompt-executing codex CLI)
#
# Always allowed:
#   python3 scripts/lib/subprocess_dispatch.py ...  (governed wrapper)
#   python3 scripts/lib/provider_dispatch.py ...    (governed wrapper)
#   claude --version / claude --help / claude       (benign / interactive)
#   kimi --version / kimi login / kimi              (benign / auth)
#   codex --version / codex --help                  (benign read-only)
#
# Token budget: ~80 tokens/call — fast-path exits for non-Bash tools

set -euo pipefail

# Resolve hook directory for sibling Python detector
HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DETECTOR="${HOOK_DIR}/pretooluse_spawn_detector.py"

# ── Read hook payload ─────────────────────────────────────────────────────────
INPUT="$(cat)"

# ── Fast path: only inspect Bash tool calls ───────────────────────────────────
# settings.json matcher="Bash" already filters, but defense-in-depth here.
TOOL_NAME=""
FAIL_CLOSED=0
[[ "${VNX_GUARD_FAIL_CLOSED:-}" == "1" ]] && FAIL_CLOSED=1
if command -v jq >/dev/null 2>&1; then
  TOOL_NAME="$(echo "$INPUT" | jq -r '.tool_name // ""' 2>/dev/null || echo "")"
elif [[ "$FAIL_CLOSED" == "1" ]]; then
  TOOL_NAME="$(echo "$INPUT" | python3 -c 'import json, sys
d = json.load(sys.stdin)
n = d.get("tool_name") if isinstance(d, dict) else None
print(n if isinstance(n, str) else "")')" || {
    echo "spawn guard: no jq and python3 could not read tool_name" >&2; exit 3; }
fi

if [[ "$TOOL_NAME" != "Bash" ]]; then
  exit 0
fi

# ── Guard: detector must exist ───────────────────────────────────────────────
if [[ ! -f "$DETECTOR" ]]; then
  if [[ "$FAIL_CLOSED" == "1" ]]; then
    echo "spawn guard: detector missing: $DETECTOR" >&2
    exit 3
  fi
  # Detector missing — fail open to avoid blocking all Bash tool calls
  exit 0
fi

# ── Delegate detection to Python helper ───────────────────────────────────────
# Pass full JSON payload via stdin; Python outputs "allow" or "block"
if [[ "$FAIL_CLOSED" == "1" ]]; then
  DECISION="$(echo "$INPUT" | python3 "$DETECTOR")" || {
    rc=$?; echo "spawn guard: detector exited $rc" >&2; exit "$rc"; }
  if [[ "$DECISION" != "allow" && "$DECISION" != "block" ]]; then
    echo "spawn guard: detector answered ${DECISION:0:80}" >&2
    exit 3
  fi
else
  DECISION="$(echo "$INPUT" | python3 "$DETECTOR")" || DECISION="allow"
fi

# ── Emit JSON decision ────────────────────────────────────────────────────────
if [[ "$DECISION" == "block" ]]; then
  printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Worker-dispatch moet via scripts/lib/subprocess_dispatch.py of provider_dispatch.py (governed, emit receipt). Rauwe claude -p/--dangerously-skip-permissions, kimi --print/-p, en codex exec bypassen de governance receipt-trail. Gebruik: python3 scripts/lib/provider_dispatch.py --provider <claude|kimi|codex> <dispatch_id>"}}\n'
fi

# Exit 0 — block/allow is communicated via JSON stdout, not exit code
exit 0
