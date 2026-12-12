#!/usr/bin/env bash
# Requires-Model header extraction tests — PR-2 quality gate
# Gate: gate_pr2_verified_model_switching
#
# Covers:
#   1. dispatch_metadata: Requires-Model value extraction (first token only, strength suffix stripped)
#   2. dispatch_metadata: Requires-Model strength extraction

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
    local model_line="$1"
    local tmp
    tmp="$(mktemp)"
    cat > "$tmp" <<EOF
[[TARGET:B]]
Dispatch-ID: test-dispatch-m01
${model_line}
Role: backend-developer
EOF
    echo "$tmp"
}

# ---------------------------------------------------------------------------
# Section 1: dispatch_metadata — Requires-Model value extraction
# ---------------------------------------------------------------------------
echo ""
echo "=== Section 1: Model value extraction ==="

f=$(make_dispatch "Requires-Model: sonnet")
assert_eq "sonnet" "$(vnx_dispatch_extract_requires_model "$f")" \
    "advisory model extracted correctly (no suffix)"
rm -f "$f"

f=$(make_dispatch "Requires-Model: sonnet required")
assert_eq "sonnet" "$(vnx_dispatch_extract_requires_model "$f")" \
    "required model: value is model id only (suffix stripped)"
rm -f "$f"

f=$(make_dispatch "Requires-Model: opus required")
assert_eq "opus" "$(vnx_dispatch_extract_requires_model "$f")" \
    "required opus: value is model id only"
rm -f "$f"

f=$(make_dispatch "Requires-Model: OPUS REQUIRED")
assert_eq "opus" "$(vnx_dispatch_extract_requires_model "$f")" \
    "model value normalized to lowercase"
rm -f "$f"

f=$(make_dispatch "Requires-Model: default required # use default alias")
assert_eq "default" "$(vnx_dispatch_extract_requires_model "$f")" \
    "required default: trailing comment stripped, first token returned"
rm -f "$f"

f=$(make_dispatch "")
assert_eq "" "$(vnx_dispatch_extract_requires_model "$f")" \
    "absent field returns empty string"
rm -f "$f"

# ---------------------------------------------------------------------------
# Section 2: dispatch_metadata — Requires-Model strength extraction
# ---------------------------------------------------------------------------
echo ""
echo "=== Section 2: Model strength extraction ==="

f=$(make_dispatch "Requires-Model: sonnet")
assert_eq "advisory" "$(vnx_dispatch_extract_requires_model_strength "$f")" \
    "no suffix → advisory (default)"
rm -f "$f"

f=$(make_dispatch "Requires-Model: opus required")
assert_eq "required" "$(vnx_dispatch_extract_requires_model_strength "$f")" \
    "lowercase 'required' suffix → required"
rm -f "$f"

f=$(make_dispatch "Requires-Model: opus REQUIRED")
assert_eq "required" "$(vnx_dispatch_extract_requires_model_strength "$f")" \
    "uppercase 'REQUIRED' suffix → required (case-insensitive)"
rm -f "$f"

f=$(make_dispatch "Requires-Model: sonnet required # comment")
assert_eq "required" "$(vnx_dispatch_extract_requires_model_strength "$f")" \
    "required with trailing comment → required"
rm -f "$f"

f=$(make_dispatch "")
assert_eq "advisory" "$(vnx_dispatch_extract_requires_model_strength "$f")" \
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
    echo "RESULT: PASS — all $PASS model routing verification tests passed"
    exit 0
fi
