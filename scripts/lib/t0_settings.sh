#!/usr/bin/env bash
# Prints the `--settings` JSON of a Claude T0. `vnx start` types a call to this script, so it runs in the
# pane: its account (CLAUDE_CONFIG_DIR, after ~/.zshrc), project and engine are those of the session itself.
# Always one line on stdout and exit 0: a failed budget call must not block a start. Messages go to stderr.
settings_re='^\{"autoCompactWindow":[0-9]+(,"idleCompaction":false)?\}$'
# The helper writes its messages first, so its answer is the last line of raw.
raw="$(python3 "$(dirname "${BASH_SOURCE[0]}")/t0_context_budget.py" --claude-settings --project-root "${PROJECT_ROOT:-}" 2>&1)" || raw=""
settings="${raw##*$'\n'}"
if ! [[ $settings =~ $settings_re ]]; then
  printf '%s\n' "compact-window: t0_context_budget.py --compact-window failed (got '${settings}'); launching with 700000" >&2
  settings='{"autoCompactWindow":700000,"idleCompaction":false}'
fi
case "$raw" in
  *"PreCompact entry unknown: "*) printf '%s\n' "compact-window: ${raw%$'\n'*}" >&2 ;;
  *"no PreCompact entry in "*)
    printf '%s\n' "This T0 does not compact by itself: ${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json has no PreCompact entry. To add it: vnx guard install" >&2 ;;
esac
printf '%s\n' "$settings"
exit 0
