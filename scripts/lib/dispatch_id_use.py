"""Has a dispatch id been used? Fail-closed: an unreadable ledger or store raises OSError / sqlite3.Error."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Optional

_RECEIPTS = "t0_receipts.ndjson"
_DB = "runtime_coordination.db"


def has_receipt(state_dir: Path, dispatch_id: str, *, corrupt_counts: bool = True) -> bool:
    """True when a receipt names exactly ``dispatch_id``. ``corrupt_counts`` says what a damaged line with the id is:

    - True answers "may this id have been used?": it counts as a receipt, so the door refuses the id.
    - False answers "is it proven that the door knows this dispatch?": it is skipped, only a whole line counts.
    """
    path = state_dir / _RECEIPTS
    if not path.exists():
        return False
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if dispatch_id not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                if corrupt_counts:
                    return True
                continue
            if isinstance(rec, dict) and rec.get("dispatch_id") == dispatch_id:
                return True
    return False


def row_state(state_dir: Path, project_id: str, dispatch_id: str) -> Optional[str]:
    """The state of the dispatch row of ``(project_id, dispatch_id)``; None when there is none."""
    path = state_dir / _DB
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatches'").fetchone() is None:
            return None
        row = conn.execute(
            "SELECT state FROM dispatches WHERE project_id = ? AND dispatch_id = ?", (project_id, dispatch_id),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def use_of(state_dir: Path, project_id: str, dispatch_id: str) -> Optional[str]:
    """Why ``dispatch_id`` counts as used (``"receipt"`` or ``"row <state>"``); None when free."""
    if has_receipt(state_dir, dispatch_id):
        return "receipt"
    state = row_state(state_dir, project_id, dispatch_id)
    return None if state is None else f"row {state}"

