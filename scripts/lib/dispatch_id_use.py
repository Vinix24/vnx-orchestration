"""Has a dispatch id already been used? One answer for ``cap-verdict`` and ``dispatch-agent --dispatch-id``.

Evidence is fail-closed: a receipt ledger or store that cannot be read raises
``OSError`` / ``sqlite3.Error``; the caller refuses instead of reading it as "free".
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Optional

from coordination_db import TERMINAL_DISPATCH_STATES

_RECEIPTS = "t0_receipts.ndjson"
_DB = "runtime_coordination.db"
_ROUND_TAIL = re.compile(r"-r[1-9][0-9]*$")


def has_receipt(state_dir: Path, dispatch_id: str) -> bool:
    """True when a receipt names exactly ``dispatch_id``; a corrupt line that mentions it counts as one."""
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
                return True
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


def use_of(state_dir: Path, project_id: str, dispatch_id: str, *, terminal_rows_only: bool = False) -> Optional[str]:
    """Why ``dispatch_id`` counts as used (``"receipt"`` or ``"row <state>"``); None when free."""
    if has_receipt(state_dir, dispatch_id):
        return "receipt"
    state = row_state(state_dir, project_id, dispatch_id)
    if state is None or (terminal_rows_only and state not in TERMINAL_DISPATCH_STATES):
        return None
    return f"row {state}"


def next_free_round_id(state_dir: Path, project_id: str, dispatch_id: str) -> str:
    """``<base>-rN`` with the lowest ``N >= 2`` that has no receipt and no dispatch row."""
    base = _ROUND_TAIL.sub("", dispatch_id)
    number = 2
    while use_of(state_dir, project_id, f"{base}-r{number}") is not None:
        number += 1
    return f"{base}-r{number}"
