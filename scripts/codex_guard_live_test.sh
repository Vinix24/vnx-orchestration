#!/usr/bin/env bash
# Live codex guard test (HB-5c): run by the T0 outside the sandbox, after
#   python3 scripts/lib/adapters/codex_hooks_install.py install
# and a review of the new hooks in codex (/hooks). Writes the codex T0 activation record.
set -euo pipefail
exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/adapters/codex_guard_live_test.py" "$@"
