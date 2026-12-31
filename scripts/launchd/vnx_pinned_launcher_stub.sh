#!/bin/bash
# Frozen launchd stub (ADR-111 decision 2). Changed bytes mean a new file name and a migration.
# Usage: vnx_pinned_launcher.sh <project_id> <relative-script> [args...]
set -u
refuse() { echo "vnx launcher stub: $1" >&2; exit 78; }

# check_tree <name>: sets TREE to the release, or returns 1 with the reason in WHY.
check_tree() {
    WHY="is not a release name"
    case "$1" in ""|.|*..*|*/*|*[[:cntrl:]]*) return 1 ;; esac
    WHY="is not a release directly under $STORE/versions"
    ROOT="$(cd -P "$STORE/versions" 2>/dev/null && pwd -P)" || return 1
    TREE="$(cd -P "$STORE/versions/$1" 2>/dev/null && pwd -P)" || return 1
    [ "${TREE%/*}" = "$ROOT" ] || return 1
    WHY="holds no scripts/launchd/vnx_pinned_launcher.sh"
    [ -f "$TREE/scripts/launchd/vnx_pinned_launcher.sh" ]
}

# read_canary <file>: the six keys, each once; anything else returns 1.
read_canary() {
    [ -f "$1" ] && [ -r "$1" ] || return 1
    local line name value seen=" " count=0
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in *[[:cntrl:]]*) return 1 ;; *=*) ;; *) return 1 ;; esac
        name="${line%%=*}" value="${line#*=}"
        case "$value" in ""|[[:space:]]*) return 1 ;; esac
        case "$seen" in *" $name "*) return 1 ;; esac
        case "$name" in
            staging_id) STAGING="$value" ;;
            tree) CANDIDATE="$value" ;;
            project_id) PAIR_PROJECT="$value" ;;
            script) PAIR_SCRIPT="$value" ;;
            kind) case "$value" in release|migration) ;; *) return 1 ;; esac ;;
            staged_at) ;;
            *) return 1 ;;
        esac
        seen="$seen$name " count=$((count + 1))
    done < "$1" && [ "$count" -eq 6 ]
}

case "${HOME:-}" in /*) ;; *) refuse "HOME is not an absolute path" ;; esac
STORE="$HOME/.vnx-system" FILE="$HOME/.vnx-system/bin/launcher-tree"
[ -f "$FILE" ] && [ -r "$FILE" ] || refuse "$FILE is missing or cannot be read"
NAME="" LINES_READ=0
while IFS= read -r line || [ -n "$line" ]; do NAME="$line" LINES_READ=$((LINES_READ + 1)); done < "$FILE"
[ "$LINES_READ" -eq 1 ] && [ -n "$NAME" ] || refuse "$FILE must hold exactly one line with a release name"
check_tree "$NAME" || refuse "$FILE: $(printf '%q' "$NAME") $WHY"
unset VNX_CANARY_STAGING_ID VNX_CANARY_TREE
export VNX_STORE="$STORE" VNX_VIA_STUB=1
CANARY="$STORE/bin/launcher-canary"
if [ -e "$CANARY" ] || [ -L "$CANARY" ]; then
    if ! read_canary "$CANARY"; then
        echo "vnx launcher stub: canary ignored, $CANARY is malformed or unreadable" >&2
    elif [ "${1-}" = "$PAIR_PROJECT" ] && [ "${2-}" = "$PAIR_SCRIPT" ]; then
        check_tree "$CANDIDATE" || refuse "canary tree $(printf '%q' "$CANDIDATE") $WHY"
        export VNX_CANARY_STAGING_ID="$STAGING" VNX_CANARY_TREE="$CANDIDATE"
    fi
fi
# The evidence line of a canary run is a later part: a canary pair is started with exec too.
exec /bin/bash "$TREE/scripts/launchd/vnx_pinned_launcher.sh" "$@"
