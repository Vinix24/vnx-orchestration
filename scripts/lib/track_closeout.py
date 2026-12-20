"""track_closeout.py — read-only check whether a track is complete (CG-1a).

``vnx objective closeout <track>`` runs four checks, each ``pass``, ``fail`` or ``unmeasured``,
and writes nothing. This part builds 1 deliverables and 4 open items; 2 pull requests and 3 CI
on main are ``unmeasured`` ("not built yet (CG-1b)"), so the best exit is 2. ``unmeasured`` is
also an unreadable source or a track with nothing recorded; it is never a pass. Every read is
scoped by ``project_id`` (ADR-007).

Exit codes: 0 all pass, 1 at least one fail, 2 no fail but something unmeasured, 3 unknown track.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import schema_manifest
import tracks as tracks_lib
from coordination_db import TERMINAL_DISPATCH_STATES

PASS, FAIL, UNMEASURED = "pass", "fail", "unmeasured"
EXIT_PASS, EXIT_FAIL, EXIT_UNMEASURED, EXIT_UNKNOWN_TRACK = 0, 1, 2, 3

_NOTHING_RECORDED = "nothing was recorded"
_NOT_BUILT = "not built yet (CG-1b)"

# The terminal dispatch states come from coordination_db. A failed delivery is a
# terminal-ish state that is not in that set; a round can still settle it.
_COMPLETED = "completed"
_WITHDRAWN = "withdrawn"
_FAILED_STATES = (TERMINAL_DISPATCH_STATES - {_COMPLETED, _WITHDRAWN}) | {"failed", "failed_delivery", "timed_out"}

_LETTER_ROUND = re.compile(r"^[a-z]$")
_OI_DONE = frozenset({"done", "wontfix"})
_OI_DEFERRED = "deferred"
_OI_OPEN = "open"
_OPEN_TRACK_PHASE_CLOSED = "done"

Finding = Dict[str, str]
Check = Dict[str, Any]


class CloseoutError(Exception):
    """A source of the closeout could not be opened at all."""


def _finding(status: str, ref: str, detail: str) -> Finding:
    return {"status": status, "id": ref, "detail": detail}


def _check(name: str, findings: List[Finding], empty_detail: str = _NOTHING_RECORDED) -> Check:
    """Roll findings up: fail beats unmeasured beats pass; no finding is unmeasured."""
    if not findings:
        findings = [_finding(UNMEASURED, "-", empty_detail)]
    statuses = {f["status"] for f in findings}
    status = FAIL if FAIL in statuses else UNMEASURED if UNMEASURED in statuses else PASS
    return {"name": name, "status": status, "findings": findings}


def _connect_readonly(state_dir: Path) -> sqlite3.Connection:
    db = Path(state_dir) / tracks_lib.DB_FILENAME
    try:
        present = db.is_file()
    except OSError as exc:
        raise CloseoutError(f"store {db} cannot be read: {exc}") from exc
    if not present:
        raise CloseoutError(f"no store at {db}")
    # A read-only open of a WAL store with no -wal/-shm beside it would create both. With
    # neither file there is no un-checkpointed WAL to read, so an immutable open sees all of it
    # and writes nothing; with them present, mode=ro leaves them as they are.
    wal_files = (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
    mode = "mode=ro" if any(f.exists() for f in wal_files) else "immutable=1"
    try:
        conn = sqlite3.connect(f"file:{db}?{mode}", uri=True, timeout=10.0)
    except sqlite3.Error as exc:
        raise CloseoutError(f"store {db} cannot be opened: {exc}") from exc
    conn.row_factory = sqlite3.Row
    return conn


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info('{table}')"))


# 1. deliverables
def _is_round_member(root_id: str, other_id: str) -> bool:
    if schema_manifest.is_round_of(root_id, other_id):
        return True
    prefix = root_id + "-"
    return other_id.startswith(prefix) and bool(_LETTER_ROUND.match(other_id[len(prefix):]))


def _withdraw_reason(conn: sqlite3.Connection, project_id: str, dispatch_id: str) -> Optional[str]:
    """The non-empty reason of the withdraw event, or None when there is none."""
    sql = ("SELECT reason FROM coordination_events WHERE entity_id = ? "
           "AND event_type = 'deliverable_withdrawn'")
    params: Tuple[Any, ...] = (dispatch_id,)
    if _has_col(conn, "coordination_events", "project_id"):
        sql += " AND project_id = ?"
        params += (project_id,)
    for row in conn.execute(sql + " ORDER BY id DESC", params):
        reason = (row["reason"] or "").strip()
        if reason:
            return reason
    return None


def _judge_deliverable(
    conn: sqlite3.Connection, project_id: str, root: sqlite3.Row, rounds: List[sqlite3.Row],
) -> Finding:
    ref, state = root["dispatch_id"], root["state"]
    if state == _COMPLETED:
        return _finding(PASS, ref, "completed")
    if state == _WITHDRAWN:
        reason = _withdraw_reason(conn, project_id, ref)
        if reason:
            return _finding(PASS, ref, f"withdrawn: {reason}")
        return _finding(FAIL, ref, "withdrawn without a reason")
    if state in _FAILED_STATES:
        later = [r for r in rounds if r["id"] > root["id"] and r["state"] == _COMPLETED]
        if later:
            return _finding(PASS, ref, f"{state}, settled by completed round {later[0]['dispatch_id']}")
        return _finding(FAIL, ref, f"{state}, no later round completed")
    return _finding(FAIL, ref, f"not completed (state {state!r})")


def check_deliverables(conn: sqlite3.Connection, project_id: str, track_id: str) -> Check:
    roots = conn.execute(
        "SELECT id, dispatch_id, state FROM dispatches WHERE project_id = ? AND track = ? "
        "AND output_ref IS NOT NULL AND output_ref != '' ORDER BY id",
        (project_id, track_id),
    ).fetchall()
    candidates = conn.execute(
        "SELECT id, dispatch_id, state FROM dispatches WHERE project_id = ? AND track = ? "
        "AND (output_ref IS NULL OR output_ref = '') ORDER BY id",
        (project_id, track_id),
    ).fetchall()
    findings = [
        _judge_deliverable(
            conn, project_id, root,
            [c for c in candidates if _is_round_member(root["dispatch_id"], c["dispatch_id"])],
        )
        for root in roots
    ]
    return _check("deliverables", findings)


# 2. open items
def _track_oi_ids(conn: sqlite3.Connection, project_id: str, track_id: str) -> List[str]:
    rows = conn.execute(
        "SELECT DISTINCT oi_id FROM track_open_items WHERE track_id = ? AND project_id = ? "
        "ORDER BY oi_id", (track_id, project_id)).fetchall()
    return [r["oi_id"] for r in rows]


def _other_open_track(conn: sqlite3.Connection, project_id: str, track_id: str, oi_id: str) -> Optional[str]:
    row = conn.execute(
        "SELECT t.track_id FROM track_open_items l JOIN tracks t "
        "ON t.track_id = l.track_id AND t.project_id = l.project_id "
        "WHERE l.oi_id = ? AND l.project_id = ? AND l.track_id != ? AND t.phase != ? "
        "ORDER BY t.track_id LIMIT 1",
        (oi_id, project_id, track_id, _OPEN_TRACK_PHASE_CLOSED),
    ).fetchone()
    return row["track_id"] if row else None


def _judge_item(conn: sqlite3.Connection, project_id: str, track_id: str, item: Dict[str, Any]) -> Finding:
    oi_id, status = str(item.get("id")), item.get("status")
    if status in _OI_DONE:
        return _finding(PASS, oi_id, str(status))
    if status == _OI_DEFERRED:
        reason = (item.get("closed_reason") or "").strip() if isinstance(item.get("closed_reason"), str) else ""
        if reason:
            return _finding(PASS, oi_id, f"deferred: {reason}")
        return _finding(FAIL, oi_id, "deferred without a reason")
    if status == _OI_OPEN:
        other = _other_open_track(conn, project_id, track_id, oi_id)
        if other:
            return _finding(PASS, oi_id, f"open, linked to open track {other}")
        return _finding(FAIL, oi_id, "open")
    return _finding(FAIL, oi_id, f"unknown status {status!r}")


def _read_items(state_dir: Path, project_id: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """This project's items by id; None when the store is absent or unreadable."""
    from open_items_manager import read_items

    if not (Path(state_dir) / "open_items.json").is_file():
        return None
    try:
        raw = read_items(Path(state_dir)).get("items")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(raw, list) or not all(isinstance(i, dict) for i in raw):
        return None
    return {str(i.get("id")): i for i in raw if i.get("project_id") in (None, "", project_id)}


def check_open_items(conn: sqlite3.Connection, state_dir: Path, project_id: str, track_id: str) -> Check:
    items = _read_items(state_dir, project_id)
    if items is None:
        return _check("open_items", [_finding(UNMEASURED, "-", "open_items.json is absent or unreadable")])
    dispatch_ids = {r["dispatch_id"] for r in conn.execute(
        "SELECT dispatch_id FROM dispatches WHERE project_id = ? AND track = ?", (project_id, track_id))}
    wanted = set(_track_oi_ids(conn, project_id, track_id))
    wanted |= {i for i, item in items.items() if item.get("origin_dispatch_id") in dispatch_ids}
    findings = [
        _judge_item(conn, project_id, track_id, items[i]) if i in items
        else _finding(UNMEASURED, i, "linked to the track but not in open_items.json")
        for i in sorted(wanted)
    ]
    if not findings:
        return _check("open_items", [_finding(PASS, "-", "no open item linked or created")])
    return _check("open_items", findings)


# entry point
def exit_code(checks: List[Check]) -> int:
    statuses = {c["status"] for c in checks}
    return EXIT_FAIL if FAIL in statuses else EXIT_UNMEASURED if UNMEASURED in statuses else EXIT_PASS


def _not_built(name: str) -> Check:
    return _check(name, [_finding(UNMEASURED, "-", _NOT_BUILT)])


def run_closeout(state_dir: Path, project_id: str, track_id: str) -> Dict[str, Any]:
    """Run the checks. Returns ``{track, project_id, exit_code, checks}``.

    Checks 2 and 3 (pull requests, CI on main) are reported ``unmeasured`` until CG-1b, so a
    track exits 2 at best. ``exit_code`` is 3 with no checks when the track is not in this
    project. Raises ``CloseoutError`` when the store cannot be opened (the CLI maps it to exit 2).
    """
    conn = _connect_readonly(state_dir)
    try:
        track = conn.execute(
            "SELECT track_id FROM tracks WHERE track_id = ? AND project_id = ?", (track_id, project_id),
        ).fetchone()
        if track is None:
            return {"track": track_id, "project_id": project_id, "exit_code": EXIT_UNKNOWN_TRACK, "checks": []}
        checks = [
            check_deliverables(conn, project_id, track_id),
            _not_built("pull_requests"),
            _not_built("ci_on_main"),
            check_open_items(conn, Path(state_dir), project_id, track_id),
        ]
    finally:
        conn.close()
    return {"track": track_id, "project_id": project_id, "exit_code": exit_code(checks), "checks": checks}


def render_text(result: Dict[str, Any]) -> str:
    lines = [f"vnx objective closeout — {result['track']} (project '{result['project_id']}')"]
    for check in result["checks"]:
        for f in check["findings"]:
            lines.append(f"  {check['name']:<14} {f['status']:<10} {f['id']}  {f['detail']}")
    lines.append(f"  exit {result['exit_code']}")
    return "\n".join(lines)
