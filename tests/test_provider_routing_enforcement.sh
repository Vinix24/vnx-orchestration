#!/usr/bin/env bash
# Requires-Provider header extraction tests — PR-1 quality gate
# Gate: gate_pr1_provider_enforcement
#
# Covers:
#   1. dispatch_metadata: provider value extraction (with and without 'required' suffix)
#   2. dispatch_metadata: provider strength extraction

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/../scripts/lib/dispatch_metadata.sh"

PASS=0
FAIL=0

assert_eq() {
    local expected="$1"
    local actual="$2"
    local msg="$3"
    if [[ "$expected" != "$actual" ]]; then
        echo "FAIL: $msg"
        echo "      expected='$expected'"
        echo "      actual  ='$actual'"
        FAIL=$(( FAIL + 1 ))
    else
        echo "PASS: $msg"
        PASS=$(( PASS + 1 ))
    fi
}

# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

make_dispatch() {
    local provider_line="$1"
    local tmp
    tmp="$(mktemp)"
    cat > "$tmp" <<EOF
[[TARGET:B]]
Dispatch-ID: test-dispatch-001
${provider_line}
Role: backend-developer
EOF
    echo "$tmp"
}

# ---------------------------------------------------------------------------
# Section 1: dispatch_metadata — provider value extraction
# ---------------------------------------------------------------------------
echo ""
echo "=== Section 1: Provider value extraction ==="

f=$(make_dispatch "Requires-Provider: claude_code")
assert_eq "claude_code" "$(vnx_dispatch_extract_requires_provider "$f")" \
    "advisory provider extracted correctly (no suffix)"
rm -f "$f"

f=$(make_dispatch "Requires-Provider: claude_code required")
assert_eq "claude_code" "$(vnx_dispatch_extract_requires_provider "$f")" \
    "required provider: value is provider id only (suffix stripped)"
rm -f "$f"

f=$(make_dispatch "Requires-Provider: codex_cli required")
assert_eq "codex_cli" "$(vnx_dispatch_extract_requires_provider "$f")" \
    "required codex_cli: value is provider id only"
rm -f "$f"

f=$(make_dispatch "Requires-Provider: GEMINI_CLI required")
assert_eq "gemini_cli" "$(vnx_dispatch_extract_requires_provider "$f")" \
    "provider value normalized to lowercase"
rm -f "$f"

f=$(make_dispatch "")
assert_eq "" "$(vnx_dispatch_extract_requires_provider "$f")" \
    "absent field returns empty string"
rm -f "$f"

# ---------------------------------------------------------------------------
# Section 2: dispatch_metadata — strength extraction
# ---------------------------------------------------------------------------
echo ""
echo "=== Section 2: Provider strength extraction ==="

f=$(make_dispatch "Requires-Provider: claude_code")
assert_eq "advisory" "$(vnx_dispatch_extract_requires_provider_strength "$f")" \
    "no suffix → advisory (default)"
rm -f "$f"

f=$(make_dispatch "Requires-Provider: claude_code required")
assert_eq "required" "$(vnx_dispatch_extract_requires_provider_strength "$f")" \
    "lowercase 'required' suffix → required"
rm -f "$f"

f=$(make_dispatch "Requires-Provider: claude_code REQUIRED")
assert_eq "required" "$(vnx_dispatch_extract_requires_provider_strength "$f")" \
    "uppercase 'REQUIRED' suffix → required (case-insensitive)"
rm -f "$f"

f=$(make_dispatch "Requires-Provider: codex_cli required # comment")
assert_eq "required" "$(vnx_dispatch_extract_requires_provider_strength "$f")" \
    "required with trailing comment → required"
rm -f "$f"

f=$(make_dispatch "")
assert_eq "advisory" "$(vnx_dispatch_extract_requires_provider_strength "$f")" \
    "absent field → advisory"
rm -f "$f"

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo ""
echo "=== Results ==="
echo "PASS: $PASS"
echo "FAIL: $FAIL"
echo ""

if [[ $FAIL -gt 0 ]]; then
    echo "RESULT: FAIL ($FAIL test(s) failed)"
    exit 1
else
    echo "RESULT: PASS — all $PASS provider extraction tests passed"
    exit 0
fi
