#!/usr/bin/env bash
# Doorbell hook (ADR-115): $1 = start | end | changed. Never blocks a session.
[ -z "${VNX_DISPATCH_ID:-}" ] || exit 0
LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")/../lib" 2>/dev/null && pwd)" || exit 0
exec 3>&1
ERR="$(python3 "$LIB/agent_message_bell.py" "${1:-}" 2>&1 1>&3)"
if [ "$?" -eq 42 ]; then
    printf '%s\n' "$ERR" | tail -n 1 >&2
    exit 2
fi
exit 0
