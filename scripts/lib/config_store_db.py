"""config_store_db — persistence for the operator config control-plane (P0, PR 2).

The two tables that back the UI-set, per-project, audited config:
  - ``project_config``       : the live values (one row per (project_id, config_key)).
  - ``project_config_audit`` : append-only history of every change (who/when/old→new + event link).

SCHEMA HOME — these tables are created via an idempotent ``ensure_config_tables`` (CREATE TABLE
IF NOT EXISTS), NOT via the numbered track-layer migration walk. Reasoning (and a deliberate
deviation from the "put it in 0032" review suggestion):

  * The track-layer migration system (migrate_future_system.py + schema_manifest.py) governs the
    track-layer schema (tracks/dispatches/…): its reconciler validates the FULL expected shape for
    a claimed ``user_version`` and DOWNGRADES on mismatch. Bolting orthogonal config tables onto
    that machinery means extending the full-shape manifest for an unrelated feature (high blast
    radius on every project's runtime_coordination.db).
  * The original review flagged a real bug — a ``runtime_coordination_v11.sql`` migration would be
    SKIPPED on a DB already at user_version 31. An idempotent ``CREATE TABLE IF NOT EXISTS`` is not
    user_version-gated at all, so it addresses that concern MORE robustly (it can never be skipped),
    while staying out of the manifest's full-shape contract.

ADR-007 (tenant stamping): both tables carry ``project_id`` and a composite key over it —
``project_config`` PK ``(project_id, config_key)``; ``project_config_audit`` UNIQUE
``(project_id, event_id)``.

ADR-087 decision 8: ``ensure_config_tables`` also adds the audit columns ``operation`` and ``reason``
with ``ALTER TABLE ... ADD COLUMN`` when missing, so a new and an existing database end with one shape.
"""
from __future__ import annotations

import contextlib
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import config_registry
import project_harnesses
import review_scope

_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_config (
    project_id   TEXT NOT NULL,
    config_key   TEXT NOT NULL,
    config_value TEXT NOT NULL,
    config_type  TEXT NOT NULL DEFAULT 'string',
    updated_by   TEXT NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    approval_id  TEXT,
    PRIMARY KEY (project_id, config_key)
);

CREATE TABLE IF NOT EXISTS project_config_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  TEXT NOT NULL,
    config_key  TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT NOT NULL,
    changed_by  TEXT NOT NULL,
    changed_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    approval_id TEXT,
    event_id    TEXT NOT NULL,
    UNIQUE (project_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_pca_project_key ON project_config_audit(project_id, config_key);
"""


# ADR-087 decision 8: additive only. No table rebuilt, no column changed, the ADR-007 keys untouched.
_AUDIT_ADDED_COLUMNS = (
    ("operation", "ALTER TABLE project_config_audit ADD COLUMN operation TEXT NOT NULL DEFAULT 'set'"),
    ("reason", "ALTER TABLE project_config_audit ADD COLUMN reason TEXT"),
)


def _audit_columns(conn: sqlite3.Connection) -> set:
    return {row[1] for row in conn.execute("PRAGMA table_info(project_config_audit)")}


def ensure_config_tables(conn: sqlite3.Connection) -> None:
    """Create the config-store tables if absent and add the missing audit columns. Idempotent."""
    conn.executescript(_SCHEMA)
    for column, ddl in _AUDIT_ADDED_COLUMNS:
        if column in _audit_columns(conn):
            continue
        try:
            conn.execute(ddl)
            conn.commit()
        except sqlite3.OperationalError as exc:
            # A concurrent opener added it first: only that case is not an error, and only when
            # the column is really there now.
            if "duplicate column name" not in str(exc) or column not in _audit_columns(conn):
                raise


def has_config_tables(conn: sqlite3.Connection) -> bool:
    """True when project_config exists (so callers can fail-open before ensure)."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='project_config'"
    ).fetchone()
    return row is not None


def read_config(
    conn: sqlite3.Connection, project_id: str, key: str, *, raise_on_error: bool = False,
) -> Optional[str]:
    """Return the stored config_value for (project_id, key), or None when unset / table absent.

    This is the DB layer (step 2) of config_registry's precedence chain. Default is fail-open:
    any sqlite error (including a missing table) yields None so the runtime falls through to the
    env/default. With ``raise_on_error=True`` a sqlite3.Error propagates (an unreadable store);
    a missing project_config table and a missing row stay None, since that is "no value".
    """
    try:
        if not has_config_tables(conn):
            return None
        row = conn.execute(
            "SELECT config_value FROM project_config WHERE project_id = ? AND config_key = ?",
            (project_id, key),
        ).fetchone()
    except sqlite3.Error:
        if raise_on_error:
            raise
        return None
    return row[0] if row else None


class ApprovalMissing(Exception):
    """The row exists, but no approval id stands behind it."""


def read_approved(state_dir: Path, project_id: str, key: str) -> Optional[str]:
    """The value of ``key`` from the ``project_config`` row alone, no other layer. No database, table or row: None.
    A row with an absent or blank approval id raises ApprovalMissing; a database error raises."""
    db = Path(state_dir) / "runtime_coordination.db"
    if not db.exists():
        return None
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        row = conn.execute(
            "SELECT config_value, approval_id FROM project_config WHERE project_id = ? AND config_key = ?",
            (project_id, key)).fetchone() if has_config_tables(conn) else None
    if row and not (isinstance(row[1], str) and row[1].strip()):
        raise ApprovalMissing(f"{key}: the stored row has no approval id")
    return row[0] if row else None


def _coerce(type_: str, value: Any, key: str = "", allowed_values: Optional[tuple] = None) -> str:
    """Validate + normalise a value; with ``allowed_values`` it must match one exactly (no case folding)."""
    coerced = _coerce_type(type_, value)
    if allowed_values is not None and coerced not in allowed_values:
        raise ValueError(f"{key}: value {coerced!r} is not one of {list(allowed_values)}")
    if key == project_harnesses.KEY:
        project_harnesses.parse(coerced)
    if key == "VNX_PROVIDER_ACCESS":
        import provider_access  # deferred: it imports this module
        provider_access.parse(coerced)  # refused before the row and its audit line hold a secret
    return coerced


def _coerce_type(type_: str, value: Any) -> str:
    """Normalise a value to its stored string form by type. Raises ValueError on a bad value."""
    if type_ == "bool":
        if isinstance(value, bool):
            return "1" if value else "0"
        s = str(value).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return "1"
        if s in ("0", "false", "no", "off", ""):
            return "0"
        raise ValueError(f"invalid bool value: {value!r}")
    return str(value)


def _emit_config_event_best_effort(
    conn: sqlite3.Connection, project_id: str, key: str, old: Optional[str], new: str,
    actor: str, event_id: str,
) -> None:
    """Append a `config_changed` coordination event with the audit's event_id. Best-effort: the
    project_config_audit row (written atomically by set_config) is the hard governance record; the
    broader event stream must never block or roll back a config write."""
    try:
        import coordination_db
        coordination_db._append_event(  # noqa: SLF001 — canonical event helper
            conn, event_type="config_changed", entity_type="project_config", entity_id=key,
            from_state=old, to_state=new, actor=actor,
            reason="operator config change", metadata={"event_id": event_id},
            project_id=project_id,
        )
        conn.commit()
    except Exception:
        # A partial _append_event may leave an open implicit txn — roll it back so the connection
        # is handed back clean to the caller. The audited write already committed above.
        try:
            conn.rollback()
        except Exception:  # vnx-silent-except: rollback of a failed best-effort emit; audited write already committed
            pass


def _state_dir_of(conn: sqlite3.Connection) -> Path:
    path = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not path:
        raise PermissionError("the connection is not on a database file: the shadow measurement cannot be read")
    return Path(path).parent


def set_config(
    conn: sqlite3.Connection, project_id: str, key: str, value: Any, *,
    actor: str, approval_id: Optional[str] = None, planted_manifest: Optional[Path] = None,
    reason: Optional[str] = None,
) -> dict:
    """Persist an operator config change, atomically writing the value + a mandatory audit row.

    Validates against the registry (unknown / not-writable / approval-required all raise), coerces
    the value, then writes `project_config` (upsert) + `project_config_audit` in ONE transaction —
    there is no write without an audit row. A `config_changed` coordination event is emitted
    best-effort afterwards. Returns {key, old_value, new_value, event_id}.
    """
    entry = config_registry.CONFIG_REGISTRY.get(key)
    if entry is None:
        raise ValueError(f"unknown config key: {key}")
    if not entry.writable_from_ui:
        raise PermissionError(f"{key} is not writable from the UI")
    if entry.scope == "global":
        raise PermissionError(
            f"{key} is a global key: it has no project value; set it with `vnx config set --global`")
    if entry.requires_approval and not approval_id:
        raise PermissionError(f"{key} requires an approval_id")

    coerced = _coerce(entry.type, value, key, entry.allowed_values)
    if key == review_scope.SCOPE_KEY and coerced == review_scope.DELTA:
        from project_root import resolve_project_root

        try:
            repo = resolve_project_root()  # CWD-first (OI-1145): the project being configured, not the installed fabric
        except RuntimeError as exc:
            raise PermissionError(f"review scope delta refused: the project root could not be resolved: {exc}") from exc
        review_scope.require_activation(_state_dir_of(conn), planted_manifest, repo)
    ensure_config_tables(conn)  # DDL, idempotent — commits any pending txn, so BEGIN below is clean
    event_id = str(uuid.uuid4())

    # BEGIN IMMEDIATE takes the write lock up front so the old-value read and the value+audit write
    # share ONE snapshot: no concurrent writer can slip between them and stale the audit's old_value.
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Audit C2: read old_value DIRECTLY (not via the fail-open read_config). read_config swallows
        # sqlite errors -> None, which would write a FALSIFIED audit old_value=NULL on a real read
        # failure. Here a read error must propagate and roll the txn back (the write fails loudly).
        _old_row = conn.execute(
            "SELECT config_value FROM project_config WHERE project_id = ? AND config_key = ?",
            (project_id, key),
        ).fetchone()
        old = _old_row[0] if _old_row else None
        conn.execute(
            """
            INSERT INTO project_config (project_id, config_key, config_value, config_type, updated_by, approval_id)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, config_key) DO UPDATE SET
                config_value = excluded.config_value,
                config_type  = excluded.config_type,
                updated_by   = excluded.updated_by,
                updated_at   = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                approval_id  = excluded.approval_id
            """,
            (project_id, key, coerced, entry.type, actor, approval_id),
        )
        conn.execute(
            """
            INSERT INTO project_config_audit
                (project_id, config_key, old_value, new_value, changed_by, approval_id, event_id,
                 operation, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'set', ?)
            """,
            (project_id, key, old, coerced, actor, approval_id, event_id, reason),
        )
        conn.commit()  # the value + its audit row commit together, or neither does
    except BaseException:
        conn.rollback()
        raise

    _emit_config_event_best_effort(conn, project_id, key, old, coerced, actor, event_id)
    return {"key": key, "old_value": old, "new_value": coerced, "event_id": event_id}


def unset_config(
    conn: sqlite3.Connection, project_id: str, key: str, *,
    actor: str, approval_id: Optional[str] = None, reason: Optional[str] = None,
) -> dict:
    """Remove the project row for (project_id, key) plus ONE audit row (``operation='unset'``), atomically.

    Refuses like set_config, except a global key: removing its stale project row is the cleanup the
    resolver's WARNING points at. No row: nothing written, ``removed: False``."""
    entry = config_registry.CONFIG_REGISTRY.get(key)
    if entry is None:
        raise ValueError(f"unknown config key: {key}")
    if not entry.writable_from_ui:
        raise PermissionError(f"{key} is not writable from the UI")
    if entry.requires_approval and not approval_id:
        raise PermissionError(f"{key} requires an approval_id")

    ensure_config_tables(conn)
    event_id = str(uuid.uuid4())
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Read the old value directly, not via the fail-open read_config: a read error must roll back.
        old_row = conn.execute(
            "SELECT config_value FROM project_config WHERE project_id = ? AND config_key = ?",
            (project_id, key),
        ).fetchone()
        if old_row is None:
            conn.rollback()  # nothing changed, so no audit row
            return {"key": key, "old_value": None, "new_value": "", "event_id": None, "operation": "unset",
                    "removed": False}
        old = old_row[0]
        conn.execute(
            "DELETE FROM project_config WHERE project_id = ? AND config_key = ?", (project_id, key))
        conn.execute(
            """
            INSERT INTO project_config_audit
                (project_id, config_key, old_value, new_value, changed_by, approval_id, event_id,
                 operation, reason)
            VALUES (?, ?, ?, '', ?, ?, ?, 'unset', ?)
            """,
            (project_id, key, old, actor, approval_id, event_id, reason),
        )
        conn.commit()  # the removal + its audit row commit together, or neither does
    except BaseException:
        conn.rollback()
        raise

    _emit_config_event_best_effort(conn, project_id, key, old, "", actor, event_id)
    return {"key": key, "old_value": old, "new_value": "", "event_id": event_id,
            "operation": "unset", "removed": True}


def make_db_resolver(
    state_dir_for_project: Callable[[str], "Optional[Path | str]"],
    *, raise_on_error: bool = False, wait_s: float = 5.0,  # on a locked store; the default is that of sqlite3
) -> config_registry.DbResolver:
    """Build a config_registry DB-resolver (step 2 of the precedence chain) backed by read_config.

    ``state_dir_for_project(project_id)`` returns the project's state dir (or None). The resolver
    opens the per-project runtime_coordination.db READ-ONLY; any miss / error → None (fail-open).

    ``raise_on_error=True`` (opt-in) lets a database failure propagate: an error from
    sqlite3.connect or from read_config. No project id, no state dir and a missing
    runtime_coordination.db stay None in both modes: there is no store to read, so the key is
    unset. The default stays fail-open for the existing callers."""
    def _resolver(project_id: Optional[str], key: str) -> Optional[str]:
        if not project_id:
            return None
        sdir = state_dir_for_project(project_id)
        if not sdir:
            return None
        db = Path(sdir) / "runtime_coordination.db"
        if not db.exists():
            return None
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=wait_s)
        except sqlite3.Error:
            if raise_on_error:
                raise
            return None
        try:
            return read_config(conn, project_id, key, raise_on_error=raise_on_error)
        finally:
            conn.close()
    return _resolver
