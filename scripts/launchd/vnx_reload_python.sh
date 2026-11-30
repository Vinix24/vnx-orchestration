#!/usr/bin/env bash
# Print the first reload interpreter that can import yaml. No environment override.
# Selection is separate from vnx_python.sh's launch-time requires-python contract.
set -euo pipefail

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
    echo "ERROR: usage: vnx_reload_python.sh <engine-root>" >&2
    exit 1
fi

ROOT="$1"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REFUSED=""
for SOURCE in venv resolver path; do
    case "$SOURCE" in
        venv) CANDIDATE="$ROOT/.venv/bin/python"; DESCRIPTION="$CANDIDATE" ;;
        resolver)
            DESCRIPTION="vnx_python.sh $ROOT"
            if CANDIDATE="$(bash "$SCRIPT_DIR/vnx_python.sh" "$ROOT" 2>&1)"; then
                DESCRIPTION="$DESCRIPTION -> $CANDIDATE"
            else
                REFUSED="$REFUSED$DESCRIPTION (missing: resolver refused: ${CANDIDATE//$'\n'/ }); "
                continue
            fi
            ;;
        path) CANDIDATE=python3; DESCRIPTION="$CANDIDATE" ;;
    esac
    if ! EXECUTABLE="$(command -v "$CANDIDATE")" || [ ! -f "$EXECUTABLE" ] || [ ! -x "$EXECUTABLE" ]; then
        REFUSED="$REFUSED$DESCRIPTION (missing); "
    elif "$EXECUTABLE" -c 'import yaml' >/dev/null 2>&1; then
        printf '%s\n' "$EXECUTABLE"
        exit 0
    else
        REFUSED="$REFUSED$DESCRIPTION (no yaml); "
    fi
done

printf 'ERROR: no reload interpreter can import yaml; tried: %s\n' "${REFUSED%; }" >&2
exit 1
