"""change_store: the local form of a pull request and its number (ADR-124 decisions 2, 22, 23, 24).

One table in ``runtime_coordination.db`` of the project, next to ``project_config``: the claim on a number has to
hold for every process that shares this file. It is made here and not by a numbered schema file, which a database
with a higher ``user_version`` skips without a message (the docstring of ``config_store_db`` gives the reason).

The table is an index on the ledger (ADR-005). Every write is one BEGIN IMMEDIATE transaction: read, one receipt
in ``t0_receipts.ndjson`` that holds the whole new row, then the row, which names that receipt in ``ledger_id``.
After a crash between the two ``list_changes`` and ``read_change`` are behind: reading repairs nothing, the next write
in the project does that first. ``ledger_differences`` reads both sides and names the difference until then.
"""
from __future__ import annotations

import re
import sqlite3
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import secret_patterns
from coordination_db import db_path_from_state_dir, get_connection
from gate_obligations import LOCAL_BASE, LOCAL_MAX, change_label
from ndjson_hash_chain import ledger_segments
from ndjson_io import NdjsonCorruptionError, read_ndjson_strict_naming
from vnx_ids import PROJECT_ID_RE

LEDGER, SOURCE, LOCK_WAIT_S = "t0_receipts.ndjson", "vnx_change_store", 10.0
STATES = ("open", "unresolved", "merged", "closed")
_SCHEMA = (
    f"""CREATE TABLE IF NOT EXISTS local_changes (
    project_id TEXT NOT NULL, change_number INTEGER NOT NULL, branch TEXT NOT NULL, base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN {STATES}),
    updated_at TEXT NOT NULL, ledger_id TEXT NOT NULL, PRIMARY KEY (project_id, change_number))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_local_changes_open_branch
    ON local_changes (project_id, branch) WHERE state = 'open'""")
_COLUMNS = ("project_id", "change_number", "branch", "base_sha", "head_sha", "title", "state", "updated_at", "ledger_id")
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_FORMS = {"base_sha": _SHA, "head_sha": _SHA, "title": re.compile(r".*\S.*"),
          "branch": re.compile(r"(?![-/])(?!.*(?:\.\.|/$))[^\s~^:?*\[\\]+")}


class ChangeError(RuntimeError):
    """``code`` says why; the message never holds a title or a branch."""
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def _check_project(state_dir: Path, project_id: str) -> Path:
    if not isinstance(project_id, str) or not PROJECT_ID_RE.fullmatch(project_id):
        raise ChangeError("invalid_project", "the project id is not valid")
    if not Path(state_dir).is_dir():
        raise ChangeError("no_state_dir", "the state directory does not exist")
    return Path(state_dir)


def _check(**values: Any) -> None:
    """Refuse a value without the form of its name, or one that the secret patterns know; never with its text."""
    for name, value in values.items():
        if not isinstance(value, str) or not value.isprintable() or not _FORMS[name].fullmatch(value):
            raise ChangeError(f"invalid_{name}", f"the {name} does not have the form of one")
        if found := secret_patterns.find(value):
            raise ChangeError("secret_in_text", f"the {name} looks like it holds a secret ({', '.join(found)})")


def _connect(stack: ExitStack, state_dir: Path) -> sqlite3.Connection:
    """The switch to WAL answers "locked" at once while another process makes the same new database, so wait here."""
    end = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            conn = stack.enter_context(get_connection(state_dir, timeout=max(0.0, end - time.monotonic())))
            conn.execute(f"PRAGMA busy_timeout = {int(LOCK_WAIT_S * 1000)}")
            return conn
        except sqlite3.OperationalError as exc:
            if str(exc) != "database is locked" or time.monotonic() >= end:
                raise
        time.sleep(0.02)


@contextmanager
def _transaction(state_dir: Path, project_id: str) -> Iterator[sqlite3.Connection]:
    """The write lock, from before the first read until the commit. A refusal keeps the catch-up, an error nothing."""
    try:
        with ExitStack() as stack:
            conn = _connect(stack, _check_project(state_dir, project_id))
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                conn.execute(statement)
            _catch_up(conn, project_id, _ledger_rows(state_dir, project_id))
            try:
                yield conn
            except ChangeError:
                conn.commit()
                raise
            conn.commit()  # not reached on another error: closing the connection rolls back
    except (sqlite3.Error, OSError) as exc:
        raise ChangeError("store_failed", f"the change was not stored, its ledger line may stand ({exc})") from exc


def _put(conn: sqlite3.Connection, row: Dict[str, Any]) -> None:
    conn.execute(f"INSERT INTO local_changes ({','.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))})"
                 " ON CONFLICT (project_id, change_number) DO UPDATE SET "
                 + ",".join(f"{name}=excluded.{name}" for name in _COLUMNS[2:]), [row[name] for name in _COLUMNS])


def _catch_up(conn: sqlite3.Connection, project_id: str, lines: List[Dict[str, Any]]) -> None:
    """Give each change the row of its last line. That is no change of state, so it writes no receipt."""
    last, booked = {line["change_number"]: line for line in lines}, {line["ledger_id"] for line in lines}
    rows = {row["change_number"]: dict(row) for row in conn.execute(
        "SELECT * FROM local_changes WHERE project_id=?", (project_id,))}
    if lost := [number for number, row in rows.items() if number not in last or row["ledger_id"] not in booked]:
        raise ChangeError("row_without_line", f"the ledger has no line for the row of {change_label(min(lost))}")
    behind = [line for number, line in last.items() if rows.get(number) != line]
    for line in sorted(behind, key=lambda line: line["state"] == "open"):  # open last: it may need a freed branch
        _put(conn, line)


def _book(conn: sqlite3.Connection, state_dir: Path, trigger: str, values: Dict[str, Any]) -> Dict[str, Any]:
    """One receipt with the whole new row, then the row. A receipt that is not ``appended`` changes nothing."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    row = {**values, "updated_at": now, "ledger_id": uuid.uuid4().hex}
    receipt = {"timestamp": now, "event_type": "state_mutation", "receipt_kind": "state_mutation", "terminal": "T0",
               "source": SOURCE, "trigger": trigger, "status": f"{trigger}:{row['ledger_id']}",
               "project_id": row["project_id"], "change": row}
    try:
        from governance_receipts import append_receipt_payload  # deferred: it loads the whole receipt writer
        result = append_receipt_payload(receipt, receipts_file=str(Path(state_dir) / LEDGER), skip_enrichment=True,
                                        lock_timeout=LOCK_WAIT_S)  # bounded: this caller holds the database
    except (Exception, SystemExit) as exc:  # SystemExit: the import bootstrap of the writer failing
        raise ChangeError("ledger_refused", f"no {trigger} receipt, so nothing changed ({exc})") from exc
    if getattr(result, "status", None) != "appended":
        raise ChangeError("ledger_refused", f"the {trigger} receipt was not appended, so nothing changed")
    _put(conn, row)
    return row


def _ledger_rows(state_dir: Path, project_id: str) -> List[Dict[str, Any]]:
    """The row in every line of this store for one project, oldest first; an unreadable part refuses."""
    try:
        lines = [line for segment in ledger_segments(Path(state_dir) / LEDGER)
                 for line in read_ndjson_strict_naming(segment.read(), f'"{SOURCE}"', source=segment.path)]
        rows = [line["change"] for line in lines if line.get("source") == SOURCE and line.get("project_id") == project_id]
        if any(set(row) != set(_COLUMNS) or row["project_id"] != project_id or row["state"] not in STATES
               or any(type(row[name]) is not (int if name == "change_number" else str) for name in _COLUMNS) for row in rows):
            raise ValueError("a line of the change store is damaged")
    except (NdjsonCorruptionError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ChangeError("ledger_unreadable", f"{type(exc).__name__}: {exc}") from exc
    return rows


def change_lines(state_dir: Path, project_id: str) -> List[Dict[str, Any]]:
    """Read-only: the row in every ledger line of this project, oldest first; an unreadable part raises."""
    return _ledger_rows(_check_project(state_dir, project_id), project_id)


def open_local_change(state_dir: Path, project_id: str, *, branch: str, base_sha: str, head_sha: str,
                      title: str) -> Dict[str, Any]:
    """Open a change under the next number; the table is up to the ledger here, so a crash never gives a number twice."""
    _check(branch=branch, title=title, base_sha=base_sha, head_sha=head_sha)
    with _transaction(state_dir, project_id) as conn:
        if taken := conn.execute("SELECT change_number FROM local_changes WHERE project_id=? AND branch=?"
                                 " AND state='open'", (project_id, branch)).fetchone():
            raise ChangeError("branch_has_open_change", f"{change_label(taken[0])} is open on this branch")
        highest = conn.execute("SELECT MAX(change_number) FROM local_changes WHERE project_id=?", (project_id,)).fetchone()[0]
        number = (LOCAL_BASE if highest is None else highest) + 1
        if number > LOCAL_MAX:
            raise ChangeError("numbers_used_up", "the row of local numbers is full")
        return _book(conn, state_dir, "change_opened", {
            "project_id": project_id, "change_number": number, "branch": branch, "base_sha": base_sha,
            "head_sha": head_sha, "title": title, "state": "open"})


def _update(state_dir: Path, project_id: str, number: int, trigger: str, **new: str) -> Dict[str, Any]:
    with _transaction(state_dir, project_id) as conn:
        row = conn.execute("SELECT * FROM local_changes WHERE project_id=? AND change_number=?",
                           (project_id, number)).fetchone()
        if row is None or row["state"] != "open":
            raise ChangeError("change_not_open", "there is no open change with this number in this project")
        return _book(conn, state_dir, trigger, {**dict(row), **new})


def move_head(state_dir: Path, project_id: str, number: int, head_sha: str) -> Dict[str, Any]:
    _check(head_sha=head_sha)
    return _update(state_dir, project_id, number, "change_head_moved", head_sha=head_sha)


def close_local_change(state_dir: Path, project_id: str, number: int) -> Dict[str, Any]:
    """Close without a merge; ``merged`` needs the proof of ADR-124 decision 9 and is not written here."""
    return _update(state_dir, project_id, number, "change_closed", state="closed")


def _look(db: Path) -> Tuple[int, int, int]:
    """Size and modification time of the database, and the size of its ``-wal`` file (0 without one)."""
    found = db.stat()
    try:
        return found.st_size, found.st_mtime_ns, db.with_name(db.name + "-wal").stat().st_size
    except FileNotFoundError:
        return found.st_size, found.st_mtime_ns, 0


def _query(db: Path, mode: str, project_id: str) -> List[Dict[str, Any]]:
    with closing(sqlite3.connect(db.as_uri() + mode, uri=True, timeout=LOCK_WAIT_S)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_changes'").fetchone():
            return []
        return [dict(row) for row in conn.execute(
            "SELECT * FROM local_changes WHERE project_id=? ORDER BY change_number", (project_id,))]


def _stored_rows(db: Path, project_id: str) -> List[Dict[str, Any]]:
    """The rows of this project, read without making a file beside the database."""
    for _ in range(2):
        before = _look(db)
        if before[2] and not db.with_name(db.name + "-shm").exists():
            raise ChangeError("store_unreadable", "a -wal file without its -shm file; the next writer repairs it")
        with db.open("rb") as file:
            wal_mode = file.read(20)[18:] == b"\x02\x02"
        # A plain read-only open of a WAL database makes -wal and -shm, so without a log it is read immutable: no lock,
        # no journal, and a write meanwhile shows only in _look. Any other database keeps its locks and its journal.
        if before[2] or not wal_mode:
            return _query(db, "?mode=ro", project_id)
        try:
            rows = _query(db, "?mode=ro&immutable=1", project_id)
        except sqlite3.Error:
            if _look(db) == before:
                raise
            continue  # the write underway can be the cause
        if _look(db) == before:
            return rows
    raise ChangeError("store_unreadable", "the store changed while it was read, two times")


def list_changes(state_dir: Path, project_id: str, state: Optional[str] = None) -> List[Dict[str, Any]]:
    """Read-only, by number. No database or no table yet is no changes; one that cannot be read raises."""
    if state is not None and state not in STATES:
        raise ChangeError("unknown_state", f"a change is one of {', '.join(STATES)}")
    db = db_path_from_state_dir(_check_project(state_dir, project_id))
    try:
        if not db.exists():
            return []
        rows = _stored_rows(db.resolve(), project_id)
    except (sqlite3.Error, OSError) as exc:
        raise ChangeError("store_unreadable", f"{type(exc).__name__}: {exc}") from exc
    return [row for row in rows if state in (None, row["state"])]


def read_change(state_dir: Path, project_id: str, number: int) -> Optional[Dict[str, Any]]:
    """The change with this number, or None when this project has none."""
    return next((row for row in list_changes(state_dir, project_id) if row["change_number"] == number), None)


def ledger_differences(state_dir: Path, project_id: str) -> List[Dict[str, Any]]:
    """Every change whose row and last ledger line differ; repairs nothing. A write underway can show as one."""
    rows = {row["change_number"]: row for row in list_changes(state_dir, project_id)}
    lines = _ledger_rows(state_dir, project_id)
    last, booked = {line["change_number"]: line for line in lines}, {line["ledger_id"] for line in lines}
    found = []
    for number in sorted(n for n in {*rows, *last} if rows.get(n) != last.get(n)):
        row, line = rows.get(number, {}), last.get(number, {})
        problem = ("row_without_line" if row and row["ledger_id"] not in booked else
                   "line_without_row" if row.get("ledger_id") != line.get("ledger_id") else "row_differs_from_line")
        fields = sorted(name for name in {**row, **line} if row.get(name) != line.get(name))
        found.append({"problem": problem, "change_number": number, "fields": fields})
    return found
