#!/usr/bin/env python3
"""Print the review patterns that recur across PRs and that no instruction or role file carries.

``--shadow`` is the only mode: one JSON line per gap, per pattern that recurs despite a
rule, per role without a role file and per unreadable project, then one line of counts.
Nothing is written. Exit 0 (also with zero gaps), 2 when no store can be read, 64 without
``--shadow``.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR / "lib"))

from dashboard_read_model import load_project_registry
from project_root import resolve_central_data_dir
from rule_gap_detector import RuleGaps, Store, detect_rule_gaps

EXIT_NO_STORE = 2
EXIT_USAGE = 64


def _store_dir(project_id: str) -> Optional[Path]:
    try:
        return resolve_central_data_dir(project_id)
    except ValueError:  # vnx-silent-except: None is reported as project_unreadable
        return None


def registered_stores(selected: List[str]) -> List[Store]:
    """``(project_id, data_dir)`` per active registered project, or per ``selected`` id.

    A selected id the registry does not name, and an entry without a usable id, get no
    data dir, so the detector reports them instead of leaving them out.
    """
    entries = load_project_registry().get("projects")
    registered = {}
    for entry in entries if isinstance(entries, list) else []:
        project_id = entry.get("project_id") if isinstance(entry, dict) else None
        if not isinstance(project_id, str) or not project_id:
            name = entry.get("name") if isinstance(entry, dict) else None
            registered[f"<no project_id: {name}>"] = None
        elif entry.get("active") is not False or project_id in selected:
            registered[project_id] = _store_dir(project_id)
    if selected:
        return [(project_id, registered.get(project_id)) for project_id in dict.fromkeys(selected)]
    return list(registered.items())


def _lines(result: RuleGaps) -> Iterator[dict]:
    for kind, patterns in (("gap", result.gaps), ("recurs_despite_rule", result.recurs_despite_rule)):
        for pattern in patterns:
            yield {"kind": kind, **asdict(pattern)}
    for role in result.role_file_missing:
        yield {"kind": "role_file_missing", "role": role}
    for project_id in result.project_unreadable:
        yield {"kind": "project_unreadable", "project_id": project_id}
    yield {"kind": "counts", "stores_read": result.stores_read, **result.counts}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shadow", action="store_true", help="read and print only (required)")
    parser.add_argument("--project", action="append", default=[], help="project id, repeatable")
    args = parser.parse_args(argv)
    if not args.shadow:
        print("review_rule_gaps: only --shadow is available; nothing was read", file=sys.stderr)
        return EXIT_USAGE
    result = detect_rule_gaps(
        registered_stores(args.project), repo_root=SCRIPT_DIR.parent, now=datetime.now(timezone.utc))
    for line in _lines(result):
        print(json.dumps(line, sort_keys=True))
    if not result.stores_read:
        print("review_rule_gaps: no project store could be read", file=sys.stderr)
        return EXIT_NO_STORE
    return 0


if __name__ == "__main__":
    sys.exit(main())
