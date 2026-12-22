#!/usr/bin/env bash
# Doorbell hook (ADR-115): $1 = start | end | changed. Never blocks a session: a failure is exit 1.
[ -z "${VNX_DISPATCH_ID:-}" ] || exit 0
fail() { printf '%s\n' "${2:-[vnx msg] doorbell hook could not run (exit $1)}" >&2; exit 1; }
LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")/../lib" 2>/dev/null && pwd)" || fail "$?"
command -v python3 >/dev/null || fail 127  # the message of the shell itself would hold a path
exec 3>&1
ERR="$(python3 "$LIB/agent_message_bell.py" "${1:-}" 2>&1 1>&3)"
RC=$?
LAST="${ERR##*$'\n'}"
case "$RC" in
    0) exit 0 ;;
    42) printf '%s\n' "$LAST" >&2; exit 2 ;;
    *) fail "$RC" "$LAST" ;;
esac
