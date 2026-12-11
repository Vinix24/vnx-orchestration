# shellcheck shell=bash
# retired_dispatch_keys.sh - the bash side of the ADR-106 refusal (retired_dispatch_keys.py).
#
# Sourced by the bash entry points (scripts/commands/dispatch.sh, dispatch-agent.sh).
# vnx_refuse_retired_dispatch_keys [python] hands both retired keys to the Python refusal,
# also when a key is a shell variable that was set but not exported (a sourced env file,
# a caller that wrote KEY=1 on its own line): the prefix below passes it as the child's env.
# Returns the refusal's exit code: 0 when no key is set, 1 (with a retired_key line on
# stderr) when one is.

_VNX_RETIRED_KEYS_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/retired_dispatch_keys.py"

vnx_refuse_retired_dispatch_keys() {
  local python="${1:-python3}"
  VNX_DISPATCH_LEGACY="${VNX_DISPATCH_LEGACY-}" VNX_SINGLE_ENTRY_DISPATCH="${VNX_SINGLE_ENTRY_DISPATCH-}" \
    "$python" "$_VNX_RETIRED_KEYS_PY"
}
