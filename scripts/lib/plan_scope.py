"""plan_scope.py — the one plan-scope classification of a track (P1).

Track plan-gate-alleen-voor-architectuur, operator decision 2026-10-17. A track
is ``architecture`` (it carries a plan-gate, ``OI-PLAN-<track>``) or ``light``
(it does not). The value lives in ``tracks.metadata_json`` as ``plan_scope``,
next to ``lane_hint``; ``plan_scope_rule`` is ``tracks.CREATED_SCOPE_RULE`` when
the scope was decided at creation, or an automatic rule from before P10. No
migration and no new column.

A track is ``architecture`` when it brings new functionality or a large change
and the "how" is still open; that open design question is stored next to the
scope as ``plan_question`` (operator decision 2026-12-12, P10). How the value moves:

- ``vnx horizon add --plan-scope architecture|light`` sets it at birth;
  architecture requires ``--plan-question``.
- ``vnx horizon set-plan-scope <track> architecture|light --reason "..."``
  changes it by hand, up with a question, and never closes or attests ``OI-PLAN``.
- Nothing else moves it: no path, no task_class, no deliverable count.
- A stored architecture track with no OI-PLAN row of any status gets one on the
  next door pass or ``set-plan-scope ... architecture``.

Every change writes one ``track_plan_scope_set`` line to track_events.ndjson
(``tracks.set_plan_scope``; a scope set at birth by ``tracks.create_track``).

Old tracks carry no ``plan_scope``. Reading one gives ``architecture`` when it
has an open ``OI-PLAN`` and ``light`` when it has none; reading writes nothing.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

import track_reconciler
import tracks as tracks_lib

ARCHITECTURE = "architecture"
LIGHT = "light"
PLAN_SCOPES = (ARCHITECTURE, LIGHT)
# The one text for "make your first track": `vnx init`, its CLAUDE.md and `vnx horizon list` print it, and it runs as it stands.
FIRST_TRACK_COMMAND = "vnx horizon add first-track 'First track' 'What is true when it is done' --plan-scope light"
SCOPE_KEY = "plan_scope"
RULE_KEY = "plan_scope_rule"
QUESTION_KEY = "plan_question"

PLAN_OI_PREFIX = "OI-PLAN-"

# Where a reading came from.
SOURCE_STORED = "stored"            # plan_scope is in metadata_json
SOURCE_TRANSITION = "transition"    # an old track, read from its open OI-PLAN (or none)
SOURCE_UNREADABLE = "unreadable"    # a value or metadata_json that does not parse: architecture

# The state of OI-PLAN-<track> after a move to architecture.
SEEDED = "seeded"
ALREADY_OPEN = "already-open"
ALREADY_RESOLVED = "already-resolved"
UNSUPPORTED = "unsupported"


def plan_blocker_oi(track_id: str) -> str:
    return f"{PLAN_OI_PREFIX}{track_id}"


def clean_question(question: Any) -> Optional[str]:
    """The design question on one line, or None when there is none (missing, blank or not text)."""
    return " ".join(question.split()) or None if isinstance(question, str) else None


def question_refusal(scope: str, question: Optional[str]) -> Optional[str]:
    """Why this scope and ``--plan-question`` do not go together, or None when they do."""
    if scope == LIGHT and question is not None:
        return "--plan-question belongs to architecture; a light track has no open design question."
    if scope == ARCHITECTURE and clean_question(question) is None:
        return (
            "architecture requires --plan-question \"<one sentence>\". A track is architecture when it brings "
            "new functionality or a large change AND how to do it is still open.\nA repair, docs, a removal "
            "already decided or a small addition on an existing pattern is light: use --plan-scope light."
        )
    return None


def with_question(plan_text: str, metadata_json: Optional[str]) -> str:
    """``plan_text`` with the track's design question above it; unchanged when none is stored."""
    question = read_scope(metadata_json, open_plan_blocker=False).question
    return f"Design question: {question}\n\n{plan_text}" if question else plan_text


@dataclass(frozen=True)
class ScopeReading:
    """A track's plan scope as read, and where the value came from."""
    scope: str
    source: str
    rule: Optional[str] = None
    raw: Any = None
    question: Optional[str] = None

    def question_line(self) -> str:
        """The ``objective show`` line; empty for a light track without a question."""
        if not self.question and self.scope != ARCHITECTURE:
            return ""
        return f"\n  question : {self.question or 'no design question recorded'}"

    def describe(self) -> str:
        """One line for ``objective show``."""
        if self.source == SOURCE_TRANSITION:
            basis = "an open" if self.scope == ARCHITECTURE else "no open"
            return f"{self.scope} (not stored; read from {basis} OI-PLAN)"
        if self.source == SOURCE_UNREADABLE:
            return f"{self.scope} (stored value {self.raw!r} unreadable; read as architecture)"
        if self.rule == tracks_lib.CREATED_SCOPE_RULE:
            return f"{self.scope} (set at creation)"
        if self.rule:
            return f"{self.scope} (rule: {self.rule})"
        return f"{self.scope} (set by hand)"

    def tag(self) -> str:
        """The short tag for ``objective list``."""
        return "arch" if self.scope == ARCHITECTURE else "light"


def read_scope(metadata_json: Optional[str], *, open_plan_blocker: bool) -> ScopeReading:
    """Read ``plan_scope`` from a track's metadata_json. Pure: writes nothing.

    No key: the transition rule, architecture with an open OI-PLAN, light
    without. A value that is not architecture or light, or metadata_json that
    does not parse, reads as architecture (closed on doubt).
    """
    try:
        meta = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return ScopeReading(ARCHITECTURE, SOURCE_UNREADABLE, raw=metadata_json)
    if not isinstance(meta, dict):
        return ScopeReading(ARCHITECTURE, SOURCE_UNREADABLE, raw=metadata_json)
    question = clean_question(meta.get(QUESTION_KEY))
    if SCOPE_KEY not in meta:
        return ScopeReading(ARCHITECTURE if open_plan_blocker else LIGHT, SOURCE_TRANSITION, question=question)
    value = meta[SCOPE_KEY]
    if value not in PLAN_SCOPES:
        return ScopeReading(ARCHITECTURE, SOURCE_UNREADABLE, raw=value, question=question)
    rule = meta.get(RULE_KEY)
    return ScopeReading(value, SOURCE_STORED, rule=rule if isinstance(rule, str) and rule else None, question=question)


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone())


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(row[1] == col for row in conn.execute(f"PRAGMA table_info('{table}')"))


def plan_gate_supported(conn: sqlite3.Connection) -> bool:
    """True when the DB can both BLOCK and later CLEAR a plan-gate: track_open_items
    with resolved_at (clearable) + tracks.derived_status (the promote-lock's signal).

    resolved_at (migration 0030) is required at SEED time too — without it the
    reconciler counts any 'blocks' row forever, so seeding would create a blocker
    this same gate could never resolve (a permanently stuck track)."""
    return (
        _has_table(conn, "track_open_items")
        and _has_col(conn, "track_open_items", "resolved_at")
        and _has_col(conn, "tracks", "derived_status")
    )


def _connect(state_dir: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(Path(state_dir) / tracks_lib.DB_FILENAME), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def seed_plan_blocker(
    state_dir: Path, track_id: str, project_id: str, reason: Optional[str] = None
) -> bool:
    """Seed the synthetic OI-PLAN-<track> blocker so the track is born plan-gated.

    The one write path to the OI-PLAN row: ``objective add``, ``plan-gate seed``,
    ``plan-gate reblock`` and an upward plan-scope move all come through here.

    Idempotent (INSERT OR IGNORE on the track_open_items PK). Returns True once the
    blocker exists and the track reconciles to blocked; False on a DB that predates
    the plan-gate schema (graceful no-op).

    ``reason`` turns this into the RE-BLOCK form (plan-gate reblock): the existing
    resolved row's ``resolved_at`` is cleared in the SAME UPDATE that records the
    reversal ``resolution_reason``, so the history that the gate was once lifted
    is preserved on the row instead of being silently wiped.
    """
    conn = _connect(state_dir)
    try:
        if not insert_plan_blocker(conn, track_id=track_id, project_id=project_id, reason=reason):
            return False
        conn.commit()
    finally:
        conn.close()
    track_reconciler.reconcile_track(state_dir, track_id, project_id)
    return True


def insert_plan_blocker(
    conn: sqlite3.Connection, *, track_id: str, project_id: str, reason: Optional[str] = None,
) -> bool:
    """The rows of ``seed_plan_blocker`` on the caller's connection, who commits and then reconciles the track.
    False, and nothing written, on a store without the plan-gate schema."""
    if plan_gate_supported(conn):
        # plan_gate_supported requires resolved_at (0030), which implies project_id
        # (0024) — both are present here by migration ordering.
        oi = plan_blocker_oi(track_id)
        conn.execute(
            "INSERT OR IGNORE INTO track_open_items "
            "(track_id, project_id, oi_id, link_type, link_source) "
            "VALUES (?, ?, ?, 'blocks', 'manual')",
            (track_id, project_id, oi),
        )
        # Re-seed must RE-block: clear resolved_at so a track whose plan gate
        # previously passed is gated again (e.g. a mid-flight plan change). Without
        # this, INSERT OR IGNORE silently no-ops on the resolved row.
        if reason is None:
            conn.execute(
                "UPDATE track_open_items SET resolved_at = NULL "
                "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = 'blocks'",
                (track_id, project_id, oi),
            )
        else:
            conn.execute(
                "UPDATE track_open_items SET resolved_at = NULL, resolution_reason = ? "
                "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = 'blocks'",
                (reason, track_id, project_id, oi),
            )
        return True
    return False


def _plan_rows_in(conn: sqlite3.Connection, track_id: str, project_id: str) -> list[dict]:
    """Every OI-PLAN-<track> 'blocks' row, resolved or not. A store without the
    open-items table has none; one without resolved_at reads every row as open."""
    if not _has_table(conn, "track_open_items"):
        return []
    resolved = "resolved_at" if _has_col(conn, "track_open_items", "resolved_at") else "NULL"
    rows = conn.execute(
        f"SELECT oi_id, {resolved} AS resolved_at FROM track_open_items "
        "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = 'blocks'",
        (track_id, project_id, plan_blocker_oi(track_id)),
    ).fetchall()
    return [dict(row) for row in rows]


def _any_open(rows: list[dict]) -> bool:
    return any(row.get("resolved_at") is None for row in rows)


@contextmanager
def _write_transaction(state_dir: Path) -> Iterator[sqlite3.Connection]:
    """One IMMEDIATE transaction on the track store: everything in it commits, or nothing."""
    conn = _connect(state_dir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _locked_reading(
    conn: sqlite3.Connection, track_id: str, project_id: str,
) -> tuple[Optional[ScopeReading], list[dict]]:
    """The scope and the OI-PLAN rows as they are under the caller's write lock.
    (None, []) when the track does not exist."""
    row = conn.execute(
        "SELECT metadata_json FROM tracks WHERE track_id = ? AND project_id = ?",
        (track_id, project_id),
    ).fetchone()
    if row is None:
        return None, []
    rows = _plan_rows_in(conn, track_id, project_id)
    return read_scope(row["metadata_json"], open_plan_blocker=_any_open(rows)), rows


def _seed_in(conn: sqlite3.Connection, track_id: str, project_id: str, rows: list[dict]) -> str:
    """Seed OI-PLAN-<track> inside the caller's transaction, unless a row exists.

    A track that already has an OI-PLAN row keeps it as it is: an open row is
    the gate still to run, a resolved row is a gate already passed or attested.
    Seeding over a resolved row would reopen a passed gate, which no upward
    move may do. ``rows`` were read under the same lock, so none can appear
    between that read and this insert.
    """
    if _any_open(rows):
        return ALREADY_OPEN
    if rows:
        return ALREADY_RESOLVED
    if not plan_gate_supported(conn):
        return UNSUPPORTED
    conn.execute(
        "INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
        "VALUES (?, ?, ?, 'blocks', 'manual')",
        (track_id, project_id, plan_blocker_oi(track_id)),
    )
    return SEEDED


_GATE_NOTES = {
    SEEDED: "{oi} seeded; the plan-gate runs before this track is built",
    ALREADY_OPEN: "{oi} was already open",
    ALREADY_RESOLVED: "{oi} is already resolved, so it is not reopened",
    UNSUPPORTED: "this store has no plan-gate schema, so {oi} is not seeded",
}


@dataclass(frozen=True)
class ScopeChange:
    """What one write did: the old and new scope and the OI-PLAN state after it."""
    track_id: str
    old: str
    new: str
    why: str
    gate: Optional[str] = None

    def line(self) -> str:
        note = ""
        if self.gate:
            note = "; " + _GATE_NOTES[self.gate].format(oi=plan_blocker_oi(self.track_id))
        move = f"stays {self.new}" if self.old == self.new else f"{self.old} -> {self.new}"
        return f"plan-scope: {self.track_id} {move} ({self.why}){note}"


def _has_open_plan_blocker(state_dir: Path, project_id: str, track_id: str) -> bool:
    """Whether OI-PLAN-<track> is open in the store as it stands after the commit."""
    conn = _connect(state_dir)
    try:
        return _any_open(_plan_rows_in(conn, track_id, project_id))
    finally:
        conn.close()


def _reconciled(
    state_dir: Path, project_id: str, track_id: str, change: Optional[ScopeChange],
) -> Optional[ScopeChange]:
    """Re-derive the track's status after the commit when OI-PLAN is open.

    derived_status is a projection of the committed rows (the promote-lock reads
    it), so it is computed once they are durable, as ``seed_plan_blocker`` does.
    It must re-derive whenever the store has an open OI-PLAN — newly seeded,
    already open, or a retry that changed nothing — because a failed reconcile
    (the rows committed, the projection did not) is repaired by no other path,
    and until it is, ``deliverable promote`` would read a stale status and could
    promote while the blocker is open. A reconcile that raises is not swallowed:
    it propagates so the command reports it and exits non-zero, and a later
    repeat repairs the projection.
    """
    if _has_open_plan_blocker(state_dir, project_id, track_id):
        track_reconciler.reconcile_track(state_dir, track_id, project_id)
    return change


def _recover_in(
    conn: sqlite3.Connection, track_id: str, project_id: str,
    reading: ScopeReading, rows: list[dict],
) -> Optional[ScopeChange]:
    """Seed OI-PLAN for a stored architecture track that has no OI-PLAN row at all.

    ``horizon add --plan-scope architecture`` writes the track and seeds its
    blocker in two steps, and a store can gain the plan-gate schema after a
    track was set architecture: both can leave a stored architecture track
    without a blocker. A row of any status means the gate was seeded once and
    is left as it is. Only a stored value counts: a track read as architecture
    from an open OI-PLAN has one, and an unreadable value is architecture by
    doubt, not by a decision anyone made.
    """
    if reading.source != SOURCE_STORED or reading.scope != ARCHITECTURE or rows:
        return None
    if _seed_in(conn, track_id, project_id, rows) != SEEDED:
        return None
    return ScopeChange(track_id, ARCHITECTURE, ARCHITECTURE, "stored, without an OI-PLAN row", SEEDED)


def ensure_plan_blocker(state_dir: Path, track_id: str, project_id: str) -> Optional[ScopeChange]:
    """The door's pass on a build dispatch.

    The scope stays as it is; only a stored architecture track without any
    OI-PLAN row gets one seeded (``_recover_in``). None when nothing was written.
    """
    with _write_transaction(state_dir) as conn:
        reading, rows = _locked_reading(conn, track_id, project_id)
        change = None if reading is None else _recover_in(conn, track_id, project_id, reading, rows)
    return _reconciled(state_dir, project_id, track_id, change)


def set_by_hand(
    state_dir: Path, track_id: str, project_id: str, scope: str, *, reason: str,
    question: Optional[str] = None,
) -> ScopeChange:
    """The operator's ``set-plan-scope``: either direction, always with a reason.

    Down to light writes the value and leaves OI-PLAN as it is: closing or
    attesting it stays with the plan-gate or the operator; a stored question
    stays too. Up to architecture, or architecture again, stores ``question``
    and seeds OI-PLAN when the track has no OI-PLAN row of any status, in the
    same transaction as the scope.

    Raises ValueError on an empty reason, an unknown scope or a scope and
    question that do not go together (``question_refusal``), and
    tracks.TrackNotFoundError when the track does not exist.
    """
    if not (reason or "").strip():
        raise ValueError("set-plan-scope requires --reason: say why the scope changes")
    if scope not in PLAN_SCOPES:
        raise ValueError(f"unknown plan scope {scope!r}; use {' or '.join(PLAN_SCOPES)}")
    refusal = question_refusal(scope, question)
    if refusal:
        raise ValueError(refusal)
    with _write_transaction(state_dir) as conn:
        reading, rows = _locked_reading(conn, track_id, project_id)
        if reading is None:
            raise tracks_lib.TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")
        gate = _seed_in(conn, track_id, project_id, rows) if scope == ARCHITECTURE else None
        tracks_lib.set_plan_scope(
            state_dir, track_id, project_id, scope,
            old_scope=reading.scope, reason=reason, question=clean_question(question),
            actor="operator", conn=conn,
        )
        change = ScopeChange(track_id, reading.scope, scope, f"by hand: {reason.strip()}", gate)
    return _reconciled(state_dir, project_id, track_id, change)
