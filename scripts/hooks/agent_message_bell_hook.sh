#!/usr/bin/env bash
# Doorbell hook (ADR-115): $1 = start | end | changed | moved. Never blocks a session: a failure is exit 1.
# $2 = user: runs in every session of an account, so only a line of the module (after its role check) may show.
[ -z "${VNX_DISPATCH_ID:-}${VNX_CURRENT_DISPATCH_ID:-}" ] || exit 0
SCOPE="${2:-}"
fail() { [[ "$SCOPE" != user || "${2:-}" == '[vnx msg]'* ]] || exit 0; printf '%s\n' "${2:-[vnx msg] doorbell hook could not run (exit $1)}" >&2; exit 1; }
LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")/../lib" 2>/dev/null && pwd)" || fail "$?"
command -v python3 >/dev/null || fail 127  # the message of the shell itself would hold a path
exec 3>&1
# -B: a user-level call leaves no __pycache__ either; the `vnx msg` it starts for a role may
ERR="$(python3 ${SCOPE:+-B} "$LIB/agent_message_bell.py" "${1:-}" "$SCOPE" 2>&1 1>&3)"
RC=$?
LAST="${ERR##*$'\n'}"
case "$RC" in
    0) exit 0 ;;
    42) printf '%s\n' "$LAST" >&2; exit 2 ;;
    *) fail "$RC" "$LAST" ;;
esac
