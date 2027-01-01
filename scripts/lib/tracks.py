#!/usr/bin/env python3
"""tracks.py — pure data-access layer for the VNX track system.

CRUD + phase transitions + dependency helpers.
Uses coordination_db.get_connection_for_db for WAL-mode, FK-enforced connections.

Breaking change (FUT-2a): all mutator functions now require project_id as a
positional parameter. Silent 'vnx-dev' default removed per ADR-007.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:
    from qi_db_health import is_empty_schema as _db_is_empty_schema
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from qi_db_health import is_empty_schema as _db_is_empty_schema

DB_FILENAME = "runtime_coordination.db"
_TRACK_EVENTS_FILE = "track_events.ndjson"

VALID_PHASES = frozenset({"queued", "active", "parked", "done"})

VALID_HORIZONS = frozenset({"now", "next", "later"})

# A track's plan scope (plan_scope in metadata_json, P1 of plan-gate-alleen-voor-
# architectuur): an architecture track carries a plan-gate, a light track does not.
VALID_PLAN_SCOPES = frozenset({"architecture", "light"})

# A track's descriptive dispatch-routing hint (lane_hint in metadata_json).
VALID_LANE_HINTS = frozenset({"governed", "direct", "unset"})
VALID_OUTPUT_KINDS = ("pr", "post", "deal", "doc")  # of a deliverable: `vnx deliverable add` and the plan bundle (ADR-131)

# The keys the planning layer keeps in tracks.metadata_json. Only set_plan_scope
# and set_lane_hint write them; update_authored_fields, the writer for a source
# that rebuilds metadata_json wholesale (the ROADMAP seeder), keeps them as stored.
PLANNING_METADATA_KEYS = (
    "lane_hint", "plan_scope", "plan_scope_rule", "plan_question", "autonomous_promotion_eligible",
)

# The deliberate, recorded opt-in that lets the T0 promote deliverables of a track
# (ADR-056, "Wie mag promoveren"). Default false; only an explicit setter writes it.
AUTONOMOUS_PROMOTION_KEY = "autonomous_promotion_eligible"

# Deliverable kinds an agent never promotes, whatever the track opt-in says: learning
# and dreaming outcomes stay proposals the operator approves (ADR-056).
OPERATOR_ONLY_OUTPUT_KINDS = frozenset({"learning", "dreaming"})

# The plan_scope_rule a track carries when its scope was decided at creation
# (horizon add --plan-scope) rather than by hand or by a rule from before P10.
# create_track stores it next to the scope it writes at birth; plan_scope's
# reader renders it as "set at creation" instead of "set by hand".
CREATED_SCOPE_RULE = "set at creation"


class InvalidHorizonError(ValueError):
    pass


class HorizonColumnMissingError(RuntimeError):
    """Raised when a horizon is requested but tracks.horizon does not exist.

    Fail-closed (D5): a store predating migration 0027 lacks the horizon column.
    The old behaviour silently DROPPED the requested horizon on create (and the
    UPDATE path raised an opaque OperationalError), so `horizon add --horizon now`
    appeared to succeed while the schedule was ignored. We now refuse loudly and
    point the operator at `vnx migrate` instead of accepting a value we cannot store.
    """
    pass


class DecisionRefColumnMissingError(RuntimeError):
    """Raised when a decision_ref write is requested but tracks.decision_ref is absent.

    Fail-closed (D5): a store predating migration 0033 lacks the decision_ref column.
    We refuse loudly and point the operator at `vnx migrate` instead of silently
    dropping the plan-gate decision pointer.
    """
    pass


class EmptySchemaDecoyError(RuntimeError):
    """Raised when state_dir resolves to a 0-table runtime_coordination.db.

    Fail-closed (mirrors qi_db_health's D5/golf-3C classification for
    quality_intelligence.db, #1737/#1759, applied here to this module's own
    database): ``sqlite3.connect(path)`` lazily creates a 0-byte, 0-table file
    at ``path`` the moment it is called, even when nothing is ever written or
    committed. runtime_coordination.db is only ever bootstrapped in one shot
    by ``runtime_coordination_init.py``'s canonical schema
    (``schemas/runtime_coordination.sql``, 20+ tables at once) — never
    incrementally — so a 0-table file at this exact path is never a
    legitimate "still initializing" state.

    Without this check, a decoy connects fine and the first query against it
    raises a bare ``sqlite3.OperationalError: no such table`` — a message
    that reads identically whether the store is a decoy (wrong
    --project-id/--central-state) or a genuinely old store missing one
    column after a real migration. We refuse loudly here, before that opaque
    error has a chance to fire, and name the resolved path so the operator
    can tell the two apart instead of chasing the wrong remediation.
    """
    pass


def _tracks_has_horizon(conn: sqlite3.Connection) -> bool:
    """True when the tracks table carries the horizon column (migration 0027)."""
    return any(row[1] == "horizon" for row in conn.execute("PRAGMA table_info('tracks')"))


def _tracks_has_decision_ref(conn: sqlite3.Connection) -> bool:
    """True when the tracks table carries the decision_ref column (migration 0033)."""
    return any(row[1] == "decision_ref" for row in conn.execute("PRAGMA table_info('tracks')"))


def _ensure_horizon_column(
    conn: sqlite3.Connection, horizon: Optional[str], track_id: str
) -> bool:
    """Whether the tracks table carries the horizon column, refusing a requested one.

    Horizon (migration 0027) is optional: only reference the column when it
    exists, so the DAL stays compatible with pre-0027 (v24-era) databases.
    D5 fail-closed: if a horizon was REQUESTED but the column is absent, refuse
    loudly rather than silently drop it (the pre-fix silent no-op that hid the
    stuck-store gap). A pre-0027 store that requests NO horizon still works.
    """
    has_horizon = _tracks_has_horizon(conn)
    if horizon is not None and not has_horizon:
        raise HorizonColumnMissingError(
            f"Cannot set horizon={horizon!r} on track {track_id!r}: the tracks "
            "table has no 'horizon' column (store predates migration 0027). "
            "Run `vnx migrate` to add the Horizon schema, then retry."
        )
    return has_horizon


ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued":  frozenset({"active", "parked"}),
    "active":  frozenset({"done", "parked"}),
    "parked":  frozenset({"queued"}),
    "done":    frozenset({"active"}),
}


class TrackNotFoundError(ValueError):
    pass


class InvalidPhaseError(ValueError):
    pass


class InvalidTransitionError(ValueError):
    pass


class GoalTooThinError(ValueError):
    """A track goal below the plan-gate's minimum meaningful length was refused.

    Mirrors ``planning_cli.PlanRefusal``'s refusal form (measured length +
    threshold) so a set-goal refusal reads the same as the gate's own, but the
    remediation points at setting a longer goal rather than at ``--doc``. Carries
    the measured length and the threshold so callers can render the refusal
    without recomputing either.
    """

    def __init__(self, length: int, threshold: int) -> None:
        self.length = length
        self.threshold = threshold
        super().__init__(
            f"set-goal refused: goal too thin to be a plan "
            f"(measured {length} meaningful chars, threshold {threshold}). "
            f"Provide a goal of at least {threshold} meaningful characters."
        )


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _db_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / DB_FILENAME


def _emit_track_event(
    state_dir: str | Path,
    event_type: str,
    track_id: str,
    project_id: str,
    actor: str,
    details: Optional[dict] = None,
) -> None:
    """Write one NDJSON audit line to track_events.ndjson. Raises on write failure (ADR-005).

    record_id sha256 includes project_id — OI-004 fix to prevent collision
    between same track_id in different projects.
    """
    _lib = Path(__file__).resolve().parent
    if str(_lib) not in sys.path:
        sys.path.insert(0, str(_lib))
    import state_writer  # noqa: PLC0415
    import hashlib as _hashlib
    _ts = _now_utc()
    _rid = _hashlib.sha256(
        f'{event_type}:{track_id}:{project_id}:{_ts}'.encode()
    ).hexdigest()[:16]
    record: dict[str, Any] = {
        "event_type": event_type,
        "track_id": track_id,
        "project_id": project_id,
        "actor": actor,
        "timestamp": _ts,
        "record_id": _rid,
    }
    if details:
        record["details"] = details
    state_writer.append_locked(Path(state_dir).parent / "events" / _TRACK_EVENTS_FILE, record)


def _emit_or_defer(
    event_sink: Optional[list],
    state_dir: str | Path,
    event_type: str,
    track_id: str,
    project_id: str,
    actor: str,
    details: dict,
) -> None:
    """Emit a ledger event NOW, or DEFER it to a caller-owned sink (ADR-005 / D3).

    When ``event_sink`` is None the event is written immediately (standalone
    callers, backward-compatible). When a sink is provided, the
    (event_type, track_id, project_id, actor, details) spec is appended and the
    CALLER is responsible for emitting it AFTER committing the DB transaction.
    Deferring makes the DB authoritative: a rolled-back mutation can never orphan
    an already-written NDJSON event (the bridge's D3 deviation — see
    import_open_items_to_tracks).
    """
    if event_sink is None:
        _emit_track_event(state_dir, event_type, track_id, project_id, actor, details)
    else:
        event_sink.append((event_type, track_id, project_id, actor, details))


class _WriteThroughSink(list):
    """An ``event_sink`` that writes each event to the ledger as it is appended, which an insert
    does before its row: event before row (ADR-005), and a failed write stops the insert."""

    def __init__(self, state_dir: str | Path) -> None:
        self._state_dir = state_dir

    def append(self, spec: tuple) -> None:
        _emit_track_event(self._state_dir, *spec)
        super().append(spec)


def insert_row(conn: sqlite3.Connection, table: str, row: dict[str, Any], *, verb: str = "INSERT") -> None:
    """One row from ``{column: value}``; table and columns come from code, never from input."""
    conn.execute(f"{verb} INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def require_track(conn: sqlite3.Connection, track_id: str, project_id: str) -> None:
    key = (track_id, project_id)
    if not conn.execute("SELECT 1 FROM tracks WHERE track_id = ? AND project_id = ?", key).fetchone():
        raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")


def _get_conn(state_dir: str | Path) -> sqlite3.Connection:
    path = _db_path(state_dir)
    # A 0-table file at this exact path is a decoy, never a legitimate
    # "still initializing" state (see EmptySchemaDecoyError) — checked and
    # refused loudly BEFORE a connection is handed out, so callers never see
    # an opaque "no such table" instead (OI: absence-is-loud D5/golf 3C).
    if path.exists() and _db_is_empty_schema(path):
        raise EmptySchemaDecoyError(
            f"_get_conn: {path} exists but has zero tables — refusing to open "
            "it as a bootstrapped runtime_coordination.db (this is a decoy, "
            "not \"no tracks yet\"). Check --project-id / --central-state, or "
            "run `python scripts/runtime_coordination_init.py` against this "
            "state_dir if it is genuinely meant to be a fresh store."
        )
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _assert_conn_targets_db(
    conn: sqlite3.Connection, state_dir: str | Path, op: str
) -> None:
    """Raise unless ``conn``'s main schema file is the DB derived from state_dir.

    C3-N2: a primitive enrolled in a caller-owned transaction must never mutate
    an unrelated database. Compare the resolved ``runtime_coordination.db`` path
    against the connection's ``PRAGMA database_list`` 'main' file so a conn opened
    on a different (e.g. wrong-tenant) database fails LOUD instead of silently
    corrupting state.
    """
    expected = _db_path(state_dir).resolve()
    main_file = next(
        (row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"),
        None,
    )
    actual = Path(main_file).resolve() if main_file else None
    if actual != expected:
        raise ValueError(
            f"{op}: supplied conn targets {str(actual)!r}, expected "
            f"{str(expected)!r} (state_dir mismatch); refusing to mutate a database "
            "other than the one derived from state_dir (C3-N2)."
        )


def _validate_shared_conn(
    conn: Optional[sqlite3.Connection],
    state_dir: str | Path,
    event_sink: Optional[list],
    op: str,
) -> None:
    """Enforce the shared-connection (owns=False) contract for link/unlink (C3-N1).

    When a caller supplies its own ``conn`` the primitive joins a CALLER-owned
    transaction and must defer BOTH the commit AND the ADR-005 event to the caller:
    a non-None ``event_sink`` is therefore REQUIRED (the event is appended for
    post-commit emission; the primitive emits NOTHING before the run-level commit).
    The conn must also target the database derived from ``state_dir`` (C3-N2). No-op
    when ``conn`` is None — the standalone owns=True path is unchanged.
    """
    if conn is None:
        return
    if event_sink is None:
        raise ValueError(
            f"{op}: a caller-supplied conn (owns=False) must defer its ADR-005 event "
            "— pass event_sink so the event emits only AFTER the caller's run-level "
            "commit (post-commit DB-authoritative model; C3-N1)."
        )
    _assert_conn_targets_db(conn, state_dir, op)


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None


def _metadata_dict(metadata_json: Optional[str]) -> dict[str, Any]:
    """metadata_json as a dict; unparseable or non-object metadata reads as empty."""
    try:
        meta = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _initial_plan_scope(metadata_json: Optional[str]) -> Optional[str]:
    """The plan_scope a new track is born with, or None when it carries none.

    Raises ValueError on a value that is not a plan scope, so no track is born
    with a scope only the reader's closed-on-doubt rule can interpret.
    """
    meta = _metadata_dict(metadata_json)
    if "plan_scope" not in meta:
        return None
    if meta["plan_scope"] not in VALID_PLAN_SCOPES:
        raise ValueError(
            f"Invalid plan_scope: {meta['plan_scope']!r}. Must be one of {sorted(VALID_PLAN_SCOPES)}"
        )
    return meta["plan_scope"]


def _stored_metadata_at_creation(
    metadata_json: Optional[str], initial_scope: Optional[str]
) -> str:
    """The ``metadata_json`` a new track stores at birth.

    A scope set at birth records why it was set: the reader must be able to tell
    "set at creation" from "set by hand" and from a rule of before P10. The
    event carries ``scope_origin``; the stored row carries the marker the reader
    renders, so the decision survives without reading the event file.
    """
    stored_metadata = metadata_json or "{}"
    if initial_scope is not None:
        stored_metadata = metadata_json_with(
            stored_metadata, {"plan_scope_rule": CREATED_SCOPE_RULE}
        )
    return stored_metadata


def _keep_planning_keys(stored_metadata_json: Optional[str], metadata_json: str) -> str:
    """``metadata_json`` with every planning-owned key exactly as it is stored.

    A key the stored row has keeps its stored value; a key it lacks is not
    written. Raises ValueError when ``metadata_json`` is not a JSON object,
    because the merge would otherwise replace it with an empty one.
    """
    try:
        parsed = json.loads(metadata_json)
    except (TypeError, ValueError):
        parsed = None
    if not isinstance(parsed, dict):
        raise ValueError(f"metadata_json must be a JSON object, got {metadata_json!r}")
    stored = _metadata_dict(stored_metadata_json)
    return metadata_json_with(metadata_json, {key: stored.get(key) for key in PLANNING_METADATA_KEYS})


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def create_track(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    title: str,
    goal_state: str,
    *,
    phase: str = "queued",
    sort_order: int = 0,
    priority: Optional[str] = None,
    requires_operator_promotion: int = 1,
    instruction_template: Optional[str] = None,
    context_composer_rules: Optional[str] = None,
    pr_ref: Optional[str] = None,
    trigger_condition: Optional[str] = None,
    metadata_json: Optional[str] = None,
    horizon: Optional[str] = None,
    scope_origin: str = "create_track",
) -> dict[str, Any]:
    """Insert a new track.

    A ``plan_scope`` in ``metadata_json`` is a decision too: it is recorded as a
    ``track_plan_scope_set`` event (old ``none``, rule ``scope_origin``) next to
    ``track_created``, before the row is written (ADR-005). An unknown scope
    raises ValueError before anything is written.
    """
    fields = dict(locals())  # the arguments, and nothing else yet
    del fields["state_dir"]
    _check_new_track(phase, horizon, metadata_json)
    conn = _get_conn(state_dir)
    try:
        insert_track(conn, event_sink=_WriteThroughSink(state_dir), **fields)
        conn.commit()
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        result = dict(row)
    finally:
        conn.close()
    return result


def _check_new_track(phase: str, horizon: Optional[str], metadata_json: Optional[str]) -> Optional[str]:
    """Refuse a track no store may hold, without reading one; the plan scope it is born with."""
    if phase not in VALID_PHASES:
        raise InvalidPhaseError(f"Invalid phase: {phase!r}. Must be one of {sorted(VALID_PHASES)}")
    if horizon is not None and horizon not in VALID_HORIZONS:
        raise InvalidHorizonError(
            f"Invalid horizon: {horizon!r}. Must be one of {sorted(VALID_HORIZONS)} or None"
        )
    return _initial_plan_scope(metadata_json)


def insert_track(
    conn: sqlite3.Connection, *, event_sink: list, track_id: str, project_id: str, title: str,
    goal_state: str, phase: str = "queued", sort_order: int = 0, priority: Optional[str] = None,
    requires_operator_promotion: int = 1, instruction_template: Optional[str] = None,
    context_composer_rules: Optional[str] = None, pr_ref: Optional[str] = None,
    trigger_condition: Optional[str] = None, metadata_json: Optional[str] = None,
    horizon: Optional[str] = None, scope_origin: str = "create_track",
) -> None:
    """Insert one track on the caller's connection; the caller owns the transaction (``BEGIN IMMEDIATE``).

    Every check runs first, then the events go into ``event_sink`` (the specs of ``_emit_or_defer``), then
    the row. The store itself refuses an id that exists, after the events: drop the list on a rollback.
    """
    initial_scope = _check_new_track(phase, horizon, metadata_json)
    now = _now_utc()
    row = {
        "track_id": track_id, "project_id": project_id, "title": title, "goal_state": goal_state,
        "phase": phase, "next_up": 0, "sort_order": sort_order, "priority": priority,
        "requires_operator_promotion": requires_operator_promotion,
        "instruction_template": instruction_template, "context_composer_rules": context_composer_rules,
        "pr_ref": pr_ref, "trigger_condition": trigger_condition, "created_at": now,
        "phase_changed_at": now, "metadata_json": _stored_metadata_at_creation(metadata_json, initial_scope),
    }
    if _ensure_horizon_column(conn, horizon, track_id):
        row["horizon"] = horizon
    event_sink.append(("track_created", track_id, project_id, "system", {"title": title}))
    if initial_scope is not None:
        event_sink.append((
            "track_plan_scope_set", track_id, project_id, "system",
            {"old": "none", "new": initial_scope,
             "reason": f"set at creation by {scope_origin}", "rule": scope_origin},
        ))
    insert_row(conn, "tracks", row)


def update_authored_fields(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    *,
    title: Optional[str] = None,
    goal_state: Optional[str] = None,
    priority: Optional[str] = None,
    sort_order: Optional[int] = None,
    horizon: Optional[str] = None,
    pr_ref: Optional[str] = None,
    metadata_json: Optional[str] = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Update ONLY authored-derived fields on an existing track.

    Used by the ROADMAP seeder for idempotent re-runs. Deliberately NEVER
    touches `phase` (declared status is operator/T0/reconciler territory) or
    `next_up`. Only the fields passed (non-None) are written. Emits a
    `track_authored_synced` audit event listing the changed columns.

    ``metadata_json`` replaces the stored blob except for the planning-owned
    keys (``PLANNING_METADATA_KEYS``): those keep the value the row has at write
    time and are never written here, whatever the passed blob says. The read and
    the write run in one IMMEDIATE transaction, so a plan_scope or lane_hint
    written by another process while the caller built its blob is not lost.
    Write them with ``set_plan_scope`` or ``set_lane_hint``.

    Raises TrackNotFoundError if the track does not exist, and ValueError when
    ``metadata_json`` is not a JSON object.
    """
    if horizon is not None and horizon not in VALID_HORIZONS:
        raise InvalidHorizonError(
            f"Invalid horizon: {horizon!r}. Must be one of {sorted(VALID_HORIZONS)} or None"
        )

    updates: dict[str, Any] = {}
    if title is not None:
        updates["title"] = title
    if goal_state is not None:
        updates["goal_state"] = goal_state
    if priority is not None:
        updates["priority"] = priority
    if sort_order is not None:
        updates["sort_order"] = sort_order
    if horizon is not None:
        updates["horizon"] = horizon
    if pr_ref is not None:
        updates["pr_ref"] = pr_ref
    if metadata_json is not None:
        updates["metadata_json"] = metadata_json

    conn = _get_conn(state_dir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")
        if "metadata_json" in updates:
            updates["metadata_json"] = _keep_planning_keys(row["metadata_json"], updates["metadata_json"])

        # D5 fail-closed: refuse a horizon write when the column is absent (pre-0027
        # store) rather than crashing with an opaque "no such column: horizon". The
        # unconditional `updates["horizon"] = horizon` above would otherwise reach the
        # UPDATE and raise sqlite3.OperationalError. Checked before the audit event.
        if "horizon" in updates and not _tracks_has_horizon(conn):
            raise HorizonColumnMissingError(
                f"Cannot set horizon={updates['horizon']!r} on track {track_id!r}: the "
                "tracks table has no 'horizon' column (store predates migration 0027). "
                "Run `vnx migrate` to add the Horizon schema, then retry."
            )

        if updates:
            _emit_track_event(
                state_dir, "track_authored_synced", track_id, project_id, actor,
                {"fields": sorted(updates.keys())},
            )
            set_clause = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(
                f"UPDATE tracks SET {set_clause} WHERE track_id = ? AND project_id = ?",
                (*updates.values(), track_id, project_id),
            )
        conn.commit()

        updated = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return dict(updated)
    finally:
        # Closing without a commit discards the IMMEDIATE transaction on any raise.
        conn.close()


def set_goal(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    goal: str,
    *,
    min_goal_chars: int,
    actor: str = "operator",
) -> dict[str, Any]:
    """Set a track's ``goal_state``, validated against the plan-gate threshold.

    The only operator-facing way to repair a too-thin goal after creation:
    ``objective add`` / ``track new --goal`` set the goal once, and no other verb
    updates it. The threshold is supplied by the caller from the plan-gate's own
    source (``plan_gate_panel.load_goal_min_chars``) so the two can never drift
    apart; the length is measured the same way the gate measures it (after
    whitespace-stripping).

    Refuses (``GoalTooThinError``) when the new goal is below ``min_goal_chars``
    meaningful characters. Never touches ``phase``, ``derived_status``,
    ``phase_changed_at``, or ``completed_at`` — filling in a goal is not
    progress. Emits a ``track_goal_set`` audit event carrying the old and new
    goal values so a silent overwrite of the queue is impossible to hide.

    Raises ``TrackNotFoundError`` when the track does not exist.
    """
    if actor not in ("operator", "T0", "system"):
        raise ValueError(f"Invalid actor: {actor!r}. Must be 'operator', 'T0', or 'system'")
    if not isinstance(goal, str):
        raise GoalTooThinError(length=0, threshold=min_goal_chars)

    measured = len(goal.strip())
    if measured < min_goal_chars:
        raise GoalTooThinError(length=measured, threshold=min_goal_chars)

    conn = _get_conn(state_dir)
    try:
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")

        old_goal = row["goal_state"]

        _emit_track_event(
            state_dir, "track_goal_set", track_id, project_id, actor,
            {"old_goal": old_goal, "new_goal": goal},
        )
        conn.execute(
            "UPDATE tracks SET goal_state = ? WHERE track_id = ? AND project_id = ?",
            (goal, track_id, project_id),
        )
        conn.commit()

        updated = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return dict(updated)
    finally:
        conn.close()


def metadata_json_with(existing_metadata_json: Optional[str], updates: dict[str, Any]) -> str:
    """Return ``metadata_json`` with ``updates`` merged in, every other key kept.

    The one merge rule for the keys the planning layer keeps in
    ``tracks.metadata_json`` (``lane_hint``, ``plan_scope``, ``plan_scope_rule``):
    writing one key never drops another. A value of None removes its key.
    Unparseable or non-object metadata reads as empty, as the lane_hint reader
    always did.
    """
    meta = _metadata_dict(existing_metadata_json)
    for key, value in updates.items():
        if value is None:
            meta.pop(key, None)
        else:
            meta[key] = value
    return json.dumps(meta, sort_keys=True)


def set_plan_scope(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    scope: str,
    *,
    old_scope: str,
    reason: str,
    question: Optional[str] = None,
    actor: str = "operator",
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, Any]:
    """Write a track's ``plan_scope`` and emit one ``track_plan_scope_set`` event.

    A person sets it, so any earlier ``plan_scope_rule`` is cleared and the
    event's rule is None. ``question`` replaces the stored ``plan_question``;
    None leaves it as it is. ``old_scope`` is the scope the caller read before the change: an old
    track carries no stored value and is read by the transition rule, which
    needs the open-items table this module does not consult here. The event
    carries old, new, reason and rule (ADR-005).

    The read-merge-write runs inside one IMMEDIATE transaction, so a
    ``lane_hint`` written at the same time cannot be lost. Pass ``conn`` to
    write inside a transaction the CALLER holds (``plan_scope`` seeds
    ``OI-PLAN`` in the same one): then nothing is committed here, and the
    caller read ``old_scope`` under that same lock. The conn must target the
    state_dir DB (C3-N2).

    The ledger line is written after the UPDATE and before the commit: no scope
    commits without its line, and a write that fails before it leaves no line behind.

    Raises ValueError on an unknown scope or an empty reason, and
    TrackNotFoundError when the track does not exist.
    """
    if scope not in VALID_PLAN_SCOPES:
        raise ValueError(
            f"Invalid plan_scope: {scope!r}. Must be one of {sorted(VALID_PLAN_SCOPES)}"
        )
    if not (reason or "").strip():
        raise ValueError(f"set_plan_scope on {track_id!r} requires a non-empty reason")

    owns = conn is None
    if not owns:
        _assert_conn_targets_db(conn, state_dir, "set_plan_scope")
    _conn = _get_conn(state_dir) if owns else conn
    try:
        if owns:
            _conn.execute("BEGIN IMMEDIATE")
        row = _conn.execute(
            "SELECT metadata_json FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")

        updates = {"plan_scope": scope, "plan_scope_rule": None}
        if question is not None:
            updates["plan_question"] = question
        new_metadata_json = metadata_json_with(row["metadata_json"], updates)
        _conn.execute(
            "UPDATE tracks SET metadata_json = ? WHERE track_id = ? AND project_id = ?",
            (new_metadata_json, track_id, project_id),
        )
        _emit_track_event(
            state_dir, "track_plan_scope_set", track_id, project_id, actor,
            {"old": old_scope, "new": scope, "reason": reason.strip(), "rule": None},
        )
        if owns:
            _conn.commit()

        updated = _conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return dict(updated)
    except Exception:
        if owns:
            _conn.rollback()
        raise
    finally:
        if owns:
            _conn.close()


def set_lane_hint(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    lane_hint: str,
    *,
    actor: str = "operator",
) -> dict[str, Any]:
    """Write a track's ``lane_hint``; every other metadata key stays as stored.

    Descriptive only: the door still decides the lane. The read-merge-write runs
    inside one IMMEDIATE transaction with the same merge rule as
    ``set_plan_scope``, so a plan_scope written while the caller decided on the
    hint is never put back to an older value. Emits the ``track_authored_synced``
    event set-lane-hint always wrote, now with the old and the new hint.

    Raises ValueError on an unknown hint and TrackNotFoundError when the track
    does not exist.
    """
    if lane_hint not in VALID_LANE_HINTS:
        raise ValueError(f"Invalid lane_hint: {lane_hint!r}. Must be one of {sorted(VALID_LANE_HINTS)}")

    conn = _get_conn(state_dir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT metadata_json FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")

        conn.execute(
            "UPDATE tracks SET metadata_json = ? WHERE track_id = ? AND project_id = ?",
            (metadata_json_with(row["metadata_json"], {"lane_hint": lane_hint}), track_id, project_id),
        )
        _emit_track_event(
            state_dir, "track_authored_synced", track_id, project_id, actor,
            {"fields": ["metadata_json"],
             "old_lane_hint": _metadata_dict(row["metadata_json"]).get("lane_hint"),
             "new_lane_hint": lane_hint},
        )
        conn.commit()

        updated = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return dict(updated)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_horizon(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    horizon: str,
    *,
    actor: str = "operator",
) -> dict[str, Any]:
    """Move a track to another horizon (now|next|later); audited with old and new.

    OI-2272: before this only ``objective add --horizon`` could set one, so an
    existing track could only be moved by editing the DB. Read, write and the
    one ``track_horizon_set`` event run in one ``BEGIN IMMEDIATE`` transaction;
    a track already at the requested horizon writes and emits nothing, and a
    pre-0027 store refuses (HorizonColumnMissingError) before that event.

    Raises InvalidHorizonError (a ValueError) on an unknown horizon and
    TrackNotFoundError when the track does not exist in ``project_id``.
    """
    if horizon not in VALID_HORIZONS:
        raise InvalidHorizonError(
            f"Invalid horizon: {horizon!r}. Must be one of {sorted(VALID_HORIZONS)}"
        )

    conn = _get_conn(state_dir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")
        # Fail-closed before the horizon is read or an event is emitted (pre-0027).
        _ensure_horizon_column(conn, horizon, track_id)

        old_horizon = row["horizon"]
        if old_horizon == horizon:
            conn.commit()
            return dict(row)

        conn.execute(
            "UPDATE tracks SET horizon = ? WHERE track_id = ? AND project_id = ?",
            (horizon, track_id, project_id),
        )
        _emit_track_event(
            state_dir, "track_horizon_set", track_id, project_id, actor,
            {"old_horizon": old_horizon, "new_horizon": horizon},
        )
        conn.commit()

        updated = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return dict(updated)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_decision_ref(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    decision_ref: str,
    *,
    actor: str = "system",
) -> dict[str, Any]:
    """Write the plan-gate decision pointer onto a track (OI-1190).

    ``decision_ref`` is a JSON string (built by plan_gate_panel.build_decision_ref)
    pointing at the plan-gate report(s) plus the rejected alternatives with their
    reasons. It is machine-derived evidence, not authored ROADMAP content, so it has
    its own writer rather than riding update_authored_fields. Emits a
    ``track_decision_ref_set`` audit event (ADR-005).

    Raises TrackNotFoundError if the track does not exist, and
    DecisionRefColumnMissingError on a store predating migration 0033.
    """
    conn = _get_conn(state_dir)
    try:
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")

        if not _tracks_has_decision_ref(conn):
            raise DecisionRefColumnMissingError(
                f"Cannot set decision_ref on track {track_id!r}: the tracks table "
                "has no 'decision_ref' column (store predates migration 0033). "
                "Run `vnx migrate` to add it, then retry."
            )

        _emit_track_event(
            state_dir, "track_decision_ref_set", track_id, project_id, actor, {}
        )
        conn.execute(
            "UPDATE tracks SET decision_ref = ? WHERE track_id = ? AND project_id = ?",
            (decision_ref, track_id, project_id),
        )
        conn.commit()

        updated = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return dict(updated)
    finally:
        conn.close()


def autonomous_promotion_eligible(metadata_json: Optional[str]) -> bool:
    """True only when the metadata holds the JSON boolean ``true`` for the opt-in.

    Fail-closed: a missing key, ``None``, a string such as ``"true"``, any other
    non-bool and an unreadable blob all read as False.
    """
    return _metadata_dict(metadata_json).get(AUTONOMOUS_PROMOTION_KEY) is True


def track_autonomous_promotion_eligible(
    state_dir: str | Path, track_id: str, project_id: str,
) -> bool:
    """The opt-in of one track; a missing track or an unreadable store reads as False."""
    try:
        track = get_track(state_dir, track_id, project_id)
    except (sqlite3.Error, OSError):
        return False
    if not isinstance(track, dict):
        return False
    return autonomous_promotion_eligible(track.get("metadata_json"))


def set_autonomous_promotion_eligible(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    eligible: bool,
    *,
    actor: str,
    actor_class: str,
) -> dict[str, Any]:
    """Write the opt-in (a real bool) and emit one audit event carrying the actor class.

    Raises ValueError when ``eligible`` is not a bool and TrackNotFoundError when
    the track does not exist. Every other metadata key stays as stored.
    """
    if not isinstance(eligible, bool):
        raise ValueError(f"eligible must be a bool, got {eligible!r}")
    conn = _get_conn(state_dir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT metadata_json FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")
        conn.execute(
            "UPDATE tracks SET metadata_json = ? WHERE track_id = ? AND project_id = ?",
            (metadata_json_with(row["metadata_json"], {AUTONOMOUS_PROMOTION_KEY: eligible}),
             track_id, project_id),
        )
        _emit_track_event(
            state_dir, "track_autonomous_promotion_set", track_id, project_id, actor,
            {"old": autonomous_promotion_eligible(row["metadata_json"]),
             "new": eligible, "actor_class": actor_class},
        )
        conn.commit()
    finally:
        conn.close()
    return get_track(state_dir, track_id, project_id) or {}


def get_track(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
) -> dict[str, Any] | None:
    conn = _get_conn(state_dir)
    try:
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return _row_to_dict(row)
    finally:
        conn.close()


def list_tracks(
    state_dir: str | Path,
    project_id: str,
    *,
    phase: Optional[str] = None,
    all_projects: bool = False,
) -> list[dict[str, Any]]:
    conn = _get_conn(state_dir)
    try:
        if all_projects:
            if phase is not None:
                if phase not in VALID_PHASES:
                    raise InvalidPhaseError(f"Invalid phase: {phase!r}")
                rows = conn.execute(
                    """
                    SELECT * FROM tracks
                    WHERE phase = ?
                    ORDER BY project_id ASC, next_up DESC, sort_order ASC, track_id ASC
                    """,
                    (phase,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM tracks
                    ORDER BY project_id ASC, next_up DESC, sort_order ASC, track_id ASC
                    """
                ).fetchall()
        elif phase is not None:
            if phase not in VALID_PHASES:
                raise InvalidPhaseError(f"Invalid phase: {phase!r}")
            rows = conn.execute(
                """
                SELECT * FROM tracks
                WHERE project_id = ? AND phase = ?
                ORDER BY next_up DESC, sort_order ASC, track_id ASC
                """,
                (project_id, phase),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM tracks
                WHERE project_id = ?
                ORDER BY next_up DESC, sort_order ASC, track_id ASC
                """,
                (project_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Phase transitions
# ---------------------------------------------------------------------------

def transition_phase(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    to_phase: str,
    *,
    actor: str,
    reason: Optional[str] = None,
    approval_id: Optional[str] = None,
) -> dict[str, Any]:
    if actor not in ("operator", "T0", "system"):
        raise ValueError(f"Invalid actor: {actor!r}. Must be 'operator', 'T0', or 'system'")
    if to_phase not in VALID_PHASES:
        raise InvalidPhaseError(f"Invalid to_phase: {to_phase!r}")

    conn = _get_conn(state_dir)
    try:
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")

        track = dict(row)
        from_phase = track["phase"]

        if from_phase == to_phase:
            return track

        allowed = ALLOWED_TRANSITIONS.get(from_phase, frozenset())
        if to_phase not in allowed:
            raise InvalidTransitionError(
                f"Transition {from_phase!r} → {to_phase!r} not allowed. "
                f"Allowed from {from_phase!r}: {sorted(allowed) or 'none'}"
            )

        now = _now_utc()
        completed_at = now if to_phase == "done" else None

        _emit_track_event(
            state_dir, "track_phase_transition", track_id, project_id, actor,
            {"from": from_phase, "to": to_phase},
        )

        conn.execute(
            """
            UPDATE tracks
            SET phase = ?, phase_changed_at = ?, completed_at = COALESCE(?, completed_at)
            WHERE track_id = ? AND project_id = ?
            """,
            (to_phase, now, completed_at, track_id, project_id),
        )

        conn.execute(
            """
            INSERT INTO track_phase_history
                (track_id, project_id, from_phase, to_phase, actor, reason, approval_id, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (track_id, project_id, from_phase, to_phase, actor, reason, approval_id, now),
        )
        conn.commit()

        updated = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        result = dict(updated)
    finally:
        conn.close()
    return result


# ---------------------------------------------------------------------------
# Next-up management
# ---------------------------------------------------------------------------

def set_next_up(state_dir: str | Path, track_id: str, project_id: str) -> None:
    """Mark track_id as next_up=1, clearing any previous next_up in the same project."""
    conn = _get_conn(state_dir)
    try:
        row = conn.execute(
            "SELECT * FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        if not row:
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")

        _emit_track_event(state_dir, "track_next_up_set", track_id, project_id, "system")
        conn.execute(
            "UPDATE tracks SET next_up = 0 WHERE project_id = ? AND next_up = 1",
            (project_id,),
        )
        conn.execute(
            "UPDATE tracks SET next_up = 1 WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Open item linking
# ---------------------------------------------------------------------------

def link_open_item(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    oi_id: str,
    link_type: str,
    link_source: str,
    *,
    conn: Optional[sqlite3.Connection] = None,
    event_sink: Optional[list] = None,
    details: Optional[dict] = None,
) -> None:
    """Upsert an active track↔open-item link (INSERT OR REPLACE; reopen-safe).

    Pass ``conn`` to enrol in a CALLER-owned transaction (owns=False): the
    primitive defers BOTH the commit AND the ADR-005 event entirely to the caller
    — it emits NOTHING itself. ``event_sink`` is then REQUIRED; the
    ``track_oi_linked`` spec is appended for the caller to emit AFTER its single
    run-level commit (D3 — DB authoritative; no event before the commit, no orphan
    event on rollback; C3-N1). The conn must target the state_dir DB (C3-N2).

    Without ``conn`` (owns=True, standalone) the function self-manages its
    connection, emits the event in-line, and commits — unchanged behaviour.

    ``details`` merges extra keys (e.g. a gate finding's summary/pr_ref) into the
    ``track_oi_linked`` ledger event on top of the always-present ``oi_id``/
    ``link_type``. ``track_open_items`` itself carries no free-text column (by
    design — ``oi_id`` is a pointer), so richer context lives in the Past-layer
    event, not the Current-layer row.
    """
    valid_link_types = frozenset({"blocks", "warns", "related"})
    valid_link_sources = frozenset({"file_path", "mention", "manual"})

    if link_type not in valid_link_types:
        raise ValueError(f"Invalid link_type: {link_type!r}. Must be one of {sorted(valid_link_types)}")
    if link_source not in valid_link_sources:
        raise ValueError(f"Invalid link_source: {link_source!r}. Must be one of {sorted(valid_link_sources)}")

    owns = conn is None
    _validate_shared_conn(conn, state_dir, event_sink, "link_open_item")
    _conn = _get_conn(state_dir) if owns else conn
    try:
        if not _conn.execute(
            "SELECT 1 FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone():
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")

        _conn.execute(
            """
            INSERT OR REPLACE INTO track_open_items
                (track_id, project_id, oi_id, link_type, link_source, linked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (track_id, project_id, oi_id, link_type, link_source, _now_utc()),
        )
        event_details = {"oi_id": oi_id, "link_type": link_type}
        if details:
            event_details.update(details)
        _emit_or_defer(
            event_sink, state_dir, "track_oi_linked", track_id, project_id,
            "system", event_details,
        )
        if owns:
            _conn.commit()
    except Exception:
        if owns:
            _conn.rollback()
        raise
    finally:
        if owns:
            _conn.close()


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

def add_dependency(
    state_dir: str | Path,
    from_track_id: str,
    from_project_id: str,
    to_track_id: str,
    to_project_id: str,
    kind: str,
    derivation_source: str,
    *,
    confidence: float = 1.0,
    evidence_json: Optional[str] = None,
) -> None:
    fields = dict(locals())  # the arguments, and nothing else yet
    del fields["state_dir"]
    _check_dependency(kind, derivation_source)
    conn = _get_conn(state_dir)
    try:
        insert_dependency(conn, event_sink=_WriteThroughSink(state_dir), **fields)
        conn.commit()
    finally:
        conn.close()


def _check_dependency(kind: str, derivation_source: str) -> None:
    valid_kinds = frozenset({"hard", "soft", "overlap"})
    valid_sources = frozenset({"manual", "git_ancestry", "path_overlap", "oi_ref", "pr_ref"})

    if kind not in valid_kinds:
        raise ValueError(f"Invalid kind: {kind!r}. Must be one of {sorted(valid_kinds)}")
    if derivation_source not in valid_sources:
        raise ValueError(f"Invalid derivation_source: {derivation_source!r}. Must be one of {sorted(valid_sources)}")


def insert_dependency(
    conn: sqlite3.Connection, *, event_sink: list, from_track_id: str, from_project_id: str,
    to_track_id: str, to_project_id: str, kind: str, derivation_source: str,
    confidence: float = 1.0, evidence_json: Optional[str] = None,
) -> None:
    """Insert or replace one edge on the caller's connection, by the rules of ``insert_track``."""
    _check_dependency(kind, derivation_source)
    require_track(conn, from_track_id, from_project_id)
    require_track(conn, to_track_id, to_project_id)
    event_sink.append((
        "track_dep_added", from_track_id, from_project_id, "system",
        {"to_track": to_track_id, "to_project": to_project_id, "kind": kind},
    ))
    insert_row(conn, "track_dependencies", {
        "from_track_id": from_track_id, "from_project_id": from_project_id,
        "to_track_id": to_track_id, "to_project_id": to_project_id, "kind": kind,
        "derivation_source": derivation_source, "confidence": confidence,
        "evidence_json": evidence_json, "derived_at": _now_utc(),
    }, verb="INSERT OR REPLACE")


def remove_dependency(
    state_dir: str | Path,
    from_track_id: str,
    from_project_id: str,
    to_track_id: str,
    to_project_id: str,
    *,
    reason: str,
    actor: str = "operator",
) -> Optional[dict[str, Any]]:
    """Delete ONE dependency edge, identified by its full composite key.

    The key is ``(from_track_id, from_project_id, to_track_id, to_project_id)``
    — the table's PRIMARY KEY — so the delete can never touch an edge of
    another project, nor a cross-project edge that shares the track ids
    (ADR-007). A non-empty ``reason`` is required and lands in the
    ``track_dep_removed`` event together with the removed edge's kind.

    ADR-005 emit-first: the event is appended BEFORE the delete; a failing
    append raises and leaves the edge in place. The read, the event and the
    delete run inside one ``BEGIN IMMEDIATE`` so the kind in the event is the
    kind of the row that is deleted.

    Returns the removed edge as a dict (the four key columns plus ``kind``),
    or None when no such edge exists (no event, no write). Raises ValueError
    on an empty reason.
    """
    if not reason or not reason.strip():
        raise ValueError("reason is required and must not be empty")
    key = (from_track_id, from_project_id, to_track_id, to_project_id)
    conn = _get_conn(state_dir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT kind FROM track_dependencies
            WHERE from_track_id = ? AND from_project_id = ?
              AND to_track_id = ? AND to_project_id = ?
            """,
            key,
        ).fetchone()
        if row is None:
            conn.rollback()
            return None
        kind = row["kind"]
        _emit_track_event(
            state_dir, "track_dep_removed", from_track_id, from_project_id, actor,
            {
                "to_track": to_track_id, "to_project": to_project_id,
                "kind": kind, "reason": reason.strip(),
            },
        )
        conn.execute(
            """
            DELETE FROM track_dependencies
            WHERE from_track_id = ? AND from_project_id = ?
              AND to_track_id = ? AND to_project_id = ?
            """,
            key,
        )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "from_track_id": from_track_id,
        "from_project_id": from_project_id,
        "to_track_id": to_track_id,
        "to_project_id": to_project_id,
        "kind": kind,
    }


def list_dependencies(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
) -> list[dict[str, Any]]:
    """Return this track's outgoing dependency edges, with the target's phase.

    Read-only. Scoped on the full ``(from_track_id, from_project_id)`` key and
    joined on ``(to_track_id, to_project_id)`` per ADR-007, so an edge of a
    second project that reuses the same track ids never leaks in.

    Each row carries ``to_track_id``, ``to_project_id``, ``kind`` and the
    target's declared ``phase``; callers decide which kinds block.
    """
    conn = _get_conn(state_dir)
    try:
        rows = conn.execute(
            """
            SELECT td.to_track_id, td.to_project_id, td.kind, t.phase
            FROM track_dependencies td
            JOIN tracks t
              ON t.track_id = td.to_track_id AND t.project_id = td.to_project_id
            WHERE td.from_track_id = ? AND td.from_project_id = ?
            ORDER BY td.to_project_id ASC, td.to_track_id ASC
            """,
            (track_id, project_id),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Dispatch link queries (used by `vnx track show`)
# ---------------------------------------------------------------------------

def get_linked_dispatches(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
) -> list[dict[str, Any]]:
    conn = _get_conn(state_dir)
    try:
        rows = conn.execute(
            "SELECT * FROM dispatches WHERE track = ? AND project_id = ? ORDER BY created_at DESC",
            (track_id, project_id),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def unlink_open_item(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    oi_id: str,
    link_type: str,
    *,
    reason: str,
    actor: str = "operator",
    conn: Optional[sqlite3.Connection] = None,
    event_sink: Optional[list] = None,
    backfill: bool = False,
) -> None:
    """Close a track↔OI link non-destructively (resolved_at + reason; row kept).

    Requires migration 0030. A caller ``conn`` (owns=False) defers BOTH commit AND
    the event — ``event_sink`` REQUIRED, conn must target the state_dir DB
    (D3; C3-N1/C3-N2). Raises TrackNotFoundError/ValueError/RuntimeError.

    ``backfill=True`` turns this into the retroactive-fill form (plan-gate
    backfill-reason): the row must ALREADY be resolved and only
    ``resolution_reason`` is written (``resolved_at`` is left untouched), emitting
    ``track_oi_reason_backfilled`` instead of ``track_oi_closed``. The caller
    decides whether overwriting an existing reason is legitimate (the
    ``plan-gate backfill-reason`` verb refuses a non-empty one; a reblock composes
    the prior reason into the new value). This stays the single write path to
    ``resolution_reason`` — a second path is what drifted before."""
    valid_link_types = frozenset({"blocks", "warns", "related"})
    if link_type not in valid_link_types:
        raise ValueError(f"Invalid link_type: {link_type!r}. Must be one of {sorted(valid_link_types)}")
    if not reason or not reason.strip():
        raise ValueError("reason is required and must not be empty")
    owns = conn is None
    _validate_shared_conn(conn, state_dir, event_sink, "unlink_open_item")
    _conn = _get_conn(state_dir) if owns else conn
    try:
        has_resolved_at = any(
            row[1] == "resolved_at"
            for row in _conn.execute("PRAGMA table_info('track_open_items')")
        )
        if not has_resolved_at:
            raise RuntimeError("track_open_items.resolved_at column absent; apply migration 0030 first.")
        if not _conn.execute(
            "SELECT 1 FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone():
            raise TrackNotFoundError(f"Track not found: ({track_id!r}, {project_id!r})")
        row = _conn.execute(
            "SELECT resolved_at FROM track_open_items "
            "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = ?",
            (track_id, project_id, oi_id, link_type),
        ).fetchone()
        if not row:
            raise ValueError(
                f"Open item not found: track={track_id!r} project={project_id!r} "
                f"oi_id={oi_id!r} link_type={link_type!r}"
            )
        if backfill:
            if row["resolved_at"] is None:
                raise ValueError(
                    f"Open item not yet resolved: track={track_id!r} oi_id={oi_id!r} "
                    f"link_type={link_type!r} (resolved_at is NULL); backfill only "
                    "fills a reason on an already-resolved row"
                )
            _conn.execute(
                "UPDATE track_open_items SET resolution_reason = ? "
                "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = ?",
                (reason.strip(), track_id, project_id, oi_id, link_type),
            )
            _emit_or_defer(
                event_sink, state_dir, "track_oi_reason_backfilled", track_id,
                project_id, actor,
                {"oi_id": oi_id, "link_type": link_type, "reason": reason},
            )
        else:
            if row["resolved_at"] is not None:
                raise ValueError(
                    f"Open item already resolved: track={track_id!r} oi_id={oi_id!r} "
                    f"link_type={link_type!r} (resolved_at={row['resolved_at']!r})"
                )
            _conn.execute(
                "UPDATE track_open_items SET resolved_at = ?, resolution_reason = ? "
                "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = ?",
                (_now_utc(), reason.strip(), track_id, project_id, oi_id, link_type),
            )
            _emit_or_defer(
                event_sink, state_dir, "track_oi_closed", track_id, project_id, actor,
                {"oi_id": oi_id, "link_type": link_type, "reason": reason},
            )
        if owns:
            _conn.commit()
    except Exception:
        if owns:
            _conn.rollback()
        raise
    finally:
        if owns:
            _conn.close()


def get_linked_open_items(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    *,
    include_resolved: bool = False,
) -> list[dict[str, Any]]:
    conn = _get_conn(state_dir)
    try:
        has_resolved_at = any(
            row[1] == "resolved_at"
            for row in conn.execute("PRAGMA table_info('track_open_items')")
        )
        if has_resolved_at and not include_resolved:
            rows = conn.execute(
                """
                SELECT * FROM track_open_items
                WHERE track_id = ? AND project_id = ? AND resolved_at IS NULL
                ORDER BY linked_at DESC
                """,
                (track_id, project_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM track_open_items WHERE track_id = ? AND project_id = ? ORDER BY linked_at DESC",
                (track_id, project_id),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_recent_receipts(
    state_dir: str | Path,
    track_id: str,
    project_id: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return recent coordination events for dispatches linked to (track_id, project_id)."""
    conn = _get_conn(state_dir)
    try:
        dispatch_ids = [
            row[0]
            for row in conn.execute(
                "SELECT dispatch_id FROM dispatches WHERE track = ? AND project_id = ?",
                (track_id, project_id),
            ).fetchall()
        ]
        if not dispatch_ids:
            return []

        placeholders = ", ".join("?" * len(dispatch_ids))
        rows = conn.execute(
            f"""
            SELECT * FROM coordination_events
            WHERE entity_id IN ({placeholders})
            ORDER BY occurred_at DESC
            LIMIT ?
            """,
            (*dispatch_ids, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
