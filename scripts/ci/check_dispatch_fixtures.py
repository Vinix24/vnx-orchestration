#!/usr/bin/env python3
"""CI check: every dispatch fixture names its dispatch_id and task_class.

A dispatch fixture is a file named dispatch_bundle_*.json; other JSON files in
the fixtures folder are not judged.

Exit 0 when all fixtures are valid, 1 when one is not or when there is none.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PATTERN = "dispatch_bundle_*.json"
REQUIRED = ("dispatch_id", "task_class")
DEFAULT_FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"


def fixture_error(path: Path) -> str | None:
    """Return what is wrong with one fixture, or None when it is valid."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return f"cannot be read: {exc}"
    except ValueError as exc:
        return f"invalid JSON: {exc}"
    if not isinstance(data, dict):
        return f"not a JSON object but a {type(data).__name__}"
    bad = [
        key for key in REQUIRED
        if not isinstance(data.get(key), str) or not data[key].strip()
    ]
    if bad:
        return f"missing, empty or not a string: {', '.join(bad)}"
    return None


def main(argv: list[str]) -> int:
    folder = Path(argv[1]) if len(argv) > 1 else DEFAULT_FIXTURES
    fixtures = sorted(folder.glob(PATTERN))
    if not fixtures:
        print(f"nothing to check: no {PATTERN} in {folder}")
        return 1
    errors = [(path.name, error) for path in fixtures if (error := fixture_error(path))]
    for name, error in errors:
        print(f"{name}: {error}")
    if errors:
        return 1
    print(f"All {len(fixtures)} dispatch fixture(s) valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
