"""DS-1: end a ``dispatches`` row that no start line names; no ledger line is written."""

from __future__ import annotations

import gzip
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import dispatch_lifecycle as lifecycle
from append_receipt_internals.common import EXIT_IO_ERROR, AppendReceiptError
from coordination_db import STORE_ABSENT, STORE_UNREADABLE, db_path_from_state_dir, get_connection, store_state
from dispatch_worktree_isolation import claims_dir_for_state_dir, probe_occupancy
from identity_block import UNKNOWN
from ndjson_io import TORN_TAIL_CLOSED, scan_ndjson_stream
from runtime_state_machine import transition_dispatch

REASON_LEGACY = "legacy_no_start_line"
READ_BUSY_TIMEOUT_SECONDS = 0.25  # every sweep reads: never wait out a writer
_SELECT = "SELECT project_id, dispatch_id, state, updated_at FROM dispatches WHERE state IN ('delivering', 'accepted', 'running')"


def _old_enough(value: Any, now: datetime) -> bool:
    """Raises ``ValueError`` on a timestamp that does not parse: unknown is never old."""
    stamp = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    return now - stamp > timedelta(seconds=lifecycle.FALLBACK_DEADLINE_SECONDS + lifecycle.ABANDON_GRACE_SECONDS)


def _held(state_dir: Path, dispatch_id: str) -> bool:
    try:
        return probe_occupancy(claims_dir_for_state_dir(state_dir), dispatch_id) not in ("released", "absent")
    except Exception:  # vnx-silent-except: unmeasurable counts as held, so the row stays in flight
        return True


def _ledger_lines(state_dir: Path) -> Iterator[Dict[str, Any]]:
    """The rotated archives, then the live ledger. A read failure or interior damage raises."""
    for path in sorted((state_dir / "archive").glob("t0_receipts*.ndjson.gz")) + [state_dir / lifecycle.LEDGER_FILENAME]:
        with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as handle:
            for number, raw, line, error, torn in scan_ndjson_stream(handle):
                if error is not None and not torn and not raw.endswith(TORN_TAIL_CLOSED):
                    raise ValueError(f"ledger_corrupt {path.name} line {number}")
                if error is None and isinstance(line, dict):
                    yield line


def _without_start_line(state_dir: Path, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The rows no start line names, each with the reason that would end it."""
    wanted = {row["dispatch_id"] for row in rows}
    started: set = set()
    receipts: Dict[Tuple[str, Optional[str]], str] = {}
    for line in _ledger_lines(state_dir):
        dispatch_id = line.get("dispatch_id")
        if not isinstance(dispatch_id, str) or dispatch_id not in wanted:
            continue
        event = str(line.get("event_type") or line.get("event") or "").strip()
        if event == lifecycle.DISPATCH_STARTED_EVENT_TYPE:
            started.add(dispatch_id)
        elif event and line.get("status"):
            project = line.get("project_id")
            receipts[(dispatch_id, None if project == UNKNOWN else project or None)] = f"{event}/{line['status']}"
    found = []
    for row in (row for row in rows if row["dispatch_id"] not in started):
        # A receipt that names another project is never this row's; old ones name none.
        last = receipts.get((row["dispatch_id"], row["project_id"])) or receipts.get((row["dispatch_id"], None))
        found.append(dict(row, reason=f"{REASON_LEGACY}; last_receipt={last}" if last else REASON_LEGACY))
    return found


def _state_rows(db_path: Path) -> List[Dict[str, Any]]:
    """One read-only attempt. A lock raises as it is; a broken store in the sweep's own words."""
    try:
        if store_state(db_path) == STORE_UNREADABLE:
            raise sqlite3.DatabaseError("exists but is not a regular file")
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True,
                                     timeout=READ_BUSY_TIMEOUT_SECONDS)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(_SELECT)]
    except sqlite3.Error as exc:
        if "locked" in str(exc):
            raise
        raise AppendReceiptError("store_unreadable", EXIT_IO_ERROR, f"cannot read {db_path}: {exc}") from exc


def legacy_candidates(state_dir: Path, project_id: Optional[str], now: datetime) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Read-only: the rows a sweep would end now, plus what could not be judged."""
    db_path = db_path_from_state_dir(state_dir)
    if store_state(db_path) == STORE_ABSENT: return [], []
    errors, old = [], []
    try:
        for row in _state_rows(db_path):
            if project_id not in (None, row["project_id"]):
                continue
            try:
                stale = _old_enough(row["updated_at"], now)
            except ValueError:
                errors.append(f"legacy {row['dispatch_id']}: unreadable updated_at {row['updated_at']!r}")
                continue
            if stale and not _held(state_dir, row["dispatch_id"]):
                old.append(row)
        # A missing ledger raises here: its absence is no proof of a missing start line.
        return (_without_start_line(state_dir, old) if old else []), errors
    except AppendReceiptError as exc: return [], [str(exc)]
    except Exception as exc:  # vnx-silent-except: returned as an error the sweep and the count command report
        return [], errors + [f"legacy rows not judged: {type(exc).__name__}: {exc}"]


def end_legacy_row(state_dir: Path, row: Dict[str, Any]) -> bool:
    """Move one row to ``timed_out``; False when it changed or its lock was taken meanwhile."""
    with get_connection(state_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT state, updated_at FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
                               (row["dispatch_id"], row["project_id"])).fetchone()
        if (current is None or (current["state"], current["updated_at"]) != (row["state"], row["updated_at"])
                or _held(Path(state_dir), row["dispatch_id"])):
            conn.rollback()
            return False
        transition_dispatch(conn, dispatch_id=row["dispatch_id"], to_state="timed_out", actor="sweep",
                            reason=row["reason"], project_id=row["project_id"])
        conn.commit()
    return True
