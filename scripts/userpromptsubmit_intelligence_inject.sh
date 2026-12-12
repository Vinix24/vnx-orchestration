#!/bin/bash

# userpromptsubmit_intelligence_inject.sh - V5 Compatible with Claude Code 2.1+
# Purpose: Inject VNX intelligence updates into T0 terminal as hook
# Compatible with the Claude Code 2.1+ UserPromptSubmit hook contract
#
# Changes in V5:
# - Capture all output to inject into JSON additionalContext
# - Fix unbound variable errors
#
# V5.1 (PR-2):
# - Removed terminal status injection (redundant with t0_brief.json, already visible)
# - T0 injection now focuses on the tags digest and quality hotspots only
#
# Hook contract (UserPromptSubmit), OI-1816:
#   no-op   : exit 0 with EMPTY stdout. Stdout of this hook lands in the model's
#             context, so a no-op must not print anything.
#   context : {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
#             "additionalContext": "message"}}
#   The deprecated top-level {"decision": "allow"} shape is gone.

set -euo pipefail

# Paths
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE_DIR="${VNX_STATE_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)/.vnx-data/state}"
TAGS_DIGEST="$CACHE_DIR/t0_tags_digest.json"
QUALITY_DIGEST="$CACHE_DIR/t0_quality_digest.json"
QUALITY="$CACHE_DIR/t0_quality_gates.json"

# Cache files for change detection
LAST_TAGS_HASH="$CACHE_DIR/.last_tags_hash"
LAST_QUALITY_HASH="$CACHE_DIR/.last_quality_hash"

# Capture all output messages
OUTPUT_MESSAGES=""

# Initialize change flags (brief removed — terminal status is in t0_brief.json)
tags_changed=false
quality_changed=false

# Helper function to add message to output
add_message() {
  if [[ -n "$OUTPUT_MESSAGES" ]]; then
    OUTPUT_MESSAGES="${OUTPUT_MESSAGES}\n$1"
  else
    OUTPUT_MESSAGES="$1"
  fi
}

# ═══════════════════════════════════════════════════════════════
# Part 1: Check tags digest changes
# ═══════════════════════════════════════════════════════════════

if [[ -f "$TAGS_DIGEST" ]]; then
  current_tags_hash=$(sha256sum "$TAGS_DIGEST" | cut -d' ' -f1)

  if [[ -f "$LAST_TAGS_HASH" ]]; then
    last_tags_hash=$(cat "$LAST_TAGS_HASH")
    if [[ "$current_tags_hash" != "$last_tags_hash" ]]; then
      tags_changed=true
    fi
  else
    tags_changed=true
  fi
fi

# ═══════════════════════════════════════════════════════════════
# Part 3: Check quality digest changes
# ═══════════════════════════════════════════════════════════════

if [[ -f "$QUALITY" ]]; then
  current_quality_hash=$(sha256sum "$QUALITY" | cut -d' ' -f1)

  if [[ -f "$LAST_QUALITY_HASH" ]]; then
    last_quality_hash=$(cat "$LAST_QUALITY_HASH")
    if [[ "$current_quality_hash" != "$last_quality_hash" ]]; then
      quality_changed=true
    fi
  else
    quality_changed=true
  fi
fi

# ═══════════════════════════════════════════════════════════════
# Part 5: Build output messages based on changes
# ═══════════════════════════════════════════════════════════════

# Nothing changed - silent no-op (stdout lands in the model's context)
if [[ "$tags_changed" == false ]] && [[ "$quality_changed" == false ]]; then
  exit 0
fi

# --- Tags Digest Changed ---
if [[ "$tags_changed" == true ]] && [[ -f "$TAGS_DIGEST" ]]; then
  REPORTS_7D=$(jq -r '.reports_7d // 0' "$TAGS_DIGEST")
  TOP_TAG=$(jq -r '.top_tags[0].tag // "none"' "$TAGS_DIGEST" 2>/dev/null)
  TOP_COUNT=$(jq -r '.top_tags[0].count // 0' "$TAGS_DIGEST" 2>/dev/null)

  MSG="📑 Intelligence Digest Updated: ${REPORTS_7D} new reports (7d), top tag: ${TOP_TAG} (${TOP_COUNT})\n   See: t0_tags_digest.json for historical context by tag"
  add_message "$MSG"

  # Cache current tags hash
  echo "$current_tags_hash" > "$LAST_TAGS_HASH"
fi

# --- Quality Digest Changed ---
if [[ "$quality_changed" == true ]] && [[ -f "$QUALITY_DIGEST" ]]; then
  HOTSPOTS=$(jq -r '.total_hotspots // 0' "$QUALITY_DIGEST")
  CRITICAL=$(jq -r '.risk_flags.critical_count // 0' "$QUALITY_DIGEST")

  MSG="⚠️ Quality Hotspots: ${HOTSPOTS} areas need attention"
  if [[ "$CRITICAL" -gt 0 ]]; then
    MSG="${MSG} (${CRITICAL} CRITICAL)"
  fi
  MSG="${MSG}\n   See: t0_quality_digest.json for detailed analysis"

  add_message "$MSG"

  # Cache current quality hash
  echo "$current_quality_hash" > "$LAST_QUALITY_HASH"
fi

# ═══════════════════════════════════════════════════════════════
# Part 6: Output hookSpecificOutput for Claude Code 2.1+
# ═══════════════════════════════════════════════════════════════

# Escape the output messages for JSON (replace newlines and quotes)
ESCAPED_MESSAGES=$(echo -e "$OUTPUT_MESSAGES" | sed 's/"/\\"/g' | awk '{printf "%s\\n", $0}' | sed 's/\\n$//')

# Context goes out as hookSpecificOutput; nothing to say means no stdout at all
if [[ -n "$ESCAPED_MESSAGES" ]]; then
  echo "{\"hookSpecificOutput\": {\"hookEventName\": \"UserPromptSubmit\", \"additionalContext\": \"${ESCAPED_MESSAGES}\"}}"
fi