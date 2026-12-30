#!/usr/bin/env bash
# check_installer_no_template_leak.sh
#
# CI/CD gate: verifies that install.sh produces no developer-machine-specific
# paths in the installed .vnx directory.
#
# Usage:
#   bash scripts/check_installer_no_template_leak.sh [INSTALLED_VNX_DIR]
#
# If INSTALLED_VNX_DIR is not given, the script runs install.sh itself to a
# temp directory and checks the output.
#
# Exit code 0: clean (no leaks). Exit code 1: violations found.
#
# Dispatch-ID: 20260525-083038-wave2a-6-installer-template-leak

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# ── Patterns that must NEVER appear in installed output ──────────────────────

# Hardcoded developer machine paths
FORBIDDEN_PATTERNS=(
    "vincent-vd"
)

# Any absolute home path (/Users/<name> or /home/<name>, with or without a trailing slash) is a
# leak, except the generic placeholder names that documentation uses on purpose.
HOME_PATH_REGEX='/(Users|home)/[A-Za-z0-9._-]+'
PLACEHOLDER_HOME_REGEX='^/(Users|home)/(x|you|me|alice|operator|user|example|Shared|\.\.\.)$'

# Install-time placeholders that must be substituted
PLACEHOLDER_PATTERNS=(
    "{{USER_HOME}}"
    "{{VNX_PROJECT_ROOT}}"
    "{{VNX_HOME}}"
)

# File extensions to scan — stored as an array so no eval is needed and
# special characters in directory paths cannot be interpreted as shell code.
SCAN_EXT_ARGS=(
    -name '*.yml'   -o -name '*.yaml' -o -name '*.json'
    -o -name '*.sh'    -o -name '*.py'   -o -name '*.md'
    -o -name '*.conf'  -o -name '*.toml' -o -name '*.example'
)

# ── Prepare install dir ──────────────────────────────────────────────────────

CLEANUP_TMPDIR=false
if [ $# -ge 1 ] && [ -d "$1" ]; then
    INSTALLED_VNX_DIR="$1"
else
    # Run install.sh to a fresh temp dir
    TMP_PROJ="$(mktemp -d /tmp/vnx-leak-check-XXXXXX)"
    CLEANUP_TMPDIR=true
    FAKE_HOME="$(mktemp -d /tmp/vnx-leak-check-home-XXXXXX)"

    echo "[check] Installing to $TMP_PROJ (HOME=$FAKE_HOME)..."
    HOME="$FAKE_HOME" bash "$REPO_ROOT/install.sh" "$TMP_PROJ" 2>/dev/null \
        || { echo "[check] ERROR: install.sh failed"; exit 1; }

    INSTALLED_VNX_DIR="$TMP_PROJ/.vnx"
fi

# ── Scan for violations ──────────────────────────────────────────────────────

VIOLATIONS=0

# NUL-separated names of the scanned files that grep matches. This script itself is
# left out by name: it holds the patterns as string constants.
files_matching() {
    local dir="$1"
    shift
    find "$dir" -type f ! -name 'check_installer_no_template_leak.sh' \( "${SCAN_EXT_ARGS[@]}" \) \
        -exec grep -l --null "$@" {} + 2>/dev/null
}

scan_for_pattern() {
    local dir="$1"
    local pattern="$2"
    local label="$3"

    while IFS= read -r -d '' file; do
        rel="${file#"$dir"/}"
        echo "  VIOLATION [$label]: .vnx/$rel contains '$pattern'"
        VIOLATIONS=$((VIOLATIONS + 1))
    done < <(files_matching "$dir" -F -e "$pattern")
}

echo ""
echo "VNX Installer Template-Leak Check"
echo "────────────────────────────────────"
echo "[check] Scanning: $INSTALLED_VNX_DIR"
echo ""

# Check forbidden developer paths
echo "── Checking forbidden developer paths ──"
for pattern in "${FORBIDDEN_PATTERNS[@]}"; do
    scan_for_pattern "$INSTALLED_VNX_DIR" "$pattern" "developer-path"
done

echo "── Checking absolute home paths ──"
while IFS= read -r -d '' file; do
    leak="$(grep -oE "$HOME_PATH_REGEX" "$file" 2>/dev/null | grep -vE "$PLACEHOLDER_HOME_REGEX" | head -1 || true)"
    if [ -n "$leak" ]; then
        echo "  VIOLATION [home-path]: .vnx/${file#"$INSTALLED_VNX_DIR"/} contains '$leak'"
        VIOLATIONS=$((VIOLATIONS + 1))
    fi
done < <(files_matching "$INSTALLED_VNX_DIR" -E -e "$HOME_PATH_REGEX")

# Check unsubstituted placeholders
echo "── Checking unsubstituted placeholders ──"
for ph in "${PLACEHOLDER_PATTERNS[@]}"; do
    scan_for_pattern "$INSTALLED_VNX_DIR" "$ph" "unsubstituted-placeholder"
done

# ── Cleanup ──────────────────────────────────────────────────────────────────
if [ "$CLEANUP_TMPDIR" = true ]; then
    rm -rf "${TMP_PROJ:-}" "${FAKE_HOME:-}" 2>/dev/null || true
fi

# ── Result ───────────────────────────────────────────────────────────────────
echo ""
if [ "$VIOLATIONS" -gt 0 ]; then
    echo "FAILED — $VIOLATIONS violation(s) found in installed output."
    echo "Fix: replace hardcoded paths with {{USER_HOME}}, {{VNX_PROJECT_ROOT}}, or {{VNX_HOME}} placeholders."
    exit 1
fi

echo "PASSED — installer output is clean (no developer paths, no unsubstituted placeholders)."
exit 0
