#!/usr/bin/env python3
"""gate_findings_bridge.py — blocking gate verdicts -> first-class fabric open-items.

The gap this closes (proof-case: ppb #1039): a BLOCKING gate verdict (pre_merge_gate
HOLD, phantom_guard reject, quality_advisory severity="blocking") used to live only in
a gate-result file or a worker report. Nobody scanning `vnx horizon show <track>` or the
kickoff/human-gate surface would see it without reading the PR. This module makes a
blocking verdict a `track_open_items` row (link_type="blocks") the moment the gate fires,
and closes it the moment a later clean run on the SAME dispatch supersedes it.

Single writer (D1, STATE_FABRIC.md): every ``track_open_items`` mutation goes THROUGH
``tracks.link_open_item`` / ``tracks.unlink_open_item`` — this module owns no SQL of its
own against that table. It only reads ``dispatches`` (read-only) to resolve the track a
gate's dispatch_id points to, mirroring ``scripts/import_open_items_to_tracks.py``.

ADR-005 (D3 semantics, mirrored from the OI bridge): the DB mutation and its commit are
the authoritative act. The ``track_oi_linked``/``track_oi_closed`` ledger event is
deferred and emitted ONLY AFTER that commit succeeds — at-most-once, non-fatal on
failure (logged, never rolled back; the reconciler can re-derive from the committed row).

ADR-007 (tenant scoping): project_id is resolved FROM the dispatch's own row in
``dispatches`` — never defaulted to ``vnx-dev``. A dispatch with no row, no track, or
no project_id is, from this module's perspective, UNLINKED: it degrades quietly (a single
log line) and creates nothing. An unlinked gate finding is not a fabric open-item, and
that is an accepted, intentional no-op (per the dispatch contract), not an error.

Both entry points are best-effort and NEVER raise: a gate's own PASS/HOLD decision must
never be affected by a finding-emit failure (this module is observability bolted onto an
already-made decision, not part of the decision itself).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

import actor_class
import tracks
from report_only import is_report_only, report_problem

_LOG = logging.getLogger(__name__)

DB_FILENAME = "runtime_coordination.db"

# The gate finding is idempotent by construction: the SAME (gate_name, dispatch_id) pair
# always derives the SAME oi_id, and tracks.link_open_item upserts on the
# (track_id, oi_id, link_type) primary key — a re-run never duplicates the row.
_LINK_TYPE = "blocks"
_LINK_SOURCE = "manual"


def _oi_id(gate_name: str, dispatch_id: str) -> str:
    return f"gate:{gate_name}:{dispatch_id}"


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(row[1] == col for row in conn.execute(f"PRAGMA table_info({table})"))


def _resolve_dispatch_track(
    state_dir: str | Path, dispatch_id: str
) -> Optional[tuple[str, str]]:
    """Resolve (track_id, project_id) for ``dispatch_id``, or None to degrade quietly.

    Fail-closed on tenancy (ADR-007): a dispatch row missing ``project_id`` (or
    ``track``) is treated as unresolvable, NEVER defaulted to 'vnx-dev'. Any DB
    error (locked/absent/malformed) also resolves to None — a gate must never crash
    because the fabric-linking read failed.

    OI-1632: reads the SAME ``dispatches.track`` column registration writes
    (``dispatch_cli._persist_dispatch_row`` / ``_persist_track_id``), not a
    separate ``track_id`` column — the two never agreed before this fix, so a
    dispatch with a real, registered track was still read here as unlinked.
    """
    if not dispatch_id or not dispatch_id.strip():
        return None
    db_path = Path(state_dir) / DB_FILENAME
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    except sqlite3.Error:
        return None
    try:
        if not _has_col(conn, "dispatches", "track") or not _has_col(
            conn, "dispatches", "project_id"
        ):
            return None
        row = conn.execute(
            "SELECT track, project_id FROM dispatches WHERE dispatch_id = ?",
            (dispatch_id,),
        ).fetchone()
        if not row or not row[0] or not row[1]:
            return None
        return (row[0], row[1])
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def record_gate_finding(
    state_dir: str | Path,
    *,
    dispatch_id: str,
    gate_name: str,
    summary: str,
    pr_ref: Optional[str] = None,
) -> bool:
    """Best-effort: upsert a ``blocks`` open-item for a BLOCKING gate verdict.

    No-op (returns False, logged) when the dispatch has no linked track — an
    unlinked gate finding is intentionally not a fabric open-item. Never raises.
    """
    resolved = _resolve_dispatch_track(state_dir, dispatch_id)
    if resolved is None:
        _LOG.info(
            "gate_findings_bridge: dispatch=%s gate=%s has no linked track — "
            "degrading quietly (no fabric open-item created)",
            dispatch_id, gate_name,
        )
        return False
    track_id, project_id = resolved
    oi_id = _oi_id(gate_name, dispatch_id)
    db_path = Path(state_dir) / DB_FILENAME
    events: list = []
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        tracks.link_open_item(
            state_dir, track_id, project_id, oi_id, _LINK_TYPE, _LINK_SOURCE,
            conn=conn, event_sink=events,
            details={"gate_name": gate_name, "dispatch_id": dispatch_id,
                     "summary": summary, "pr_ref": pr_ref},
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 — never break the caller's gate decision
        if conn is not None:
            conn.rollback()
        _LOG.warning(
            "gate_findings_bridge: record failed dispatch=%s track=%s gate=%s: %s",
            dispatch_id, track_id, gate_name, exc,
        )
        return False
    finally:
        if conn is not None:
            conn.close()
    _emit_deferred(state_dir, events)
    _LOG.warning(
        "gate_findings_bridge: RECORDED blocking finding track=%s project=%s gate=%s "
        "dispatch=%s pr_ref=%s: %s",
        track_id, project_id, gate_name, dispatch_id, pr_ref, summary,
    )
    return True


def resolve_gate_finding(
    state_dir: str | Path,
    *,
    dispatch_id: str,
    gate_name: str,
    reason: str = "gate clean run",
) -> bool:
    """Best-effort: close a previously-recorded ``blocks`` finding on a clean gate run.

    No-op (returns False) when the dispatch is unlinked, migration 0030 is absent, or
    no ACTIVE finding is on record for (gate_name, dispatch_id) — closing nothing is
    the expected common case (most clean runs never had a finding to begin with).
    Never raises.
    """
    resolved = _resolve_dispatch_track(state_dir, dispatch_id)
    if resolved is None:
        return False
    track_id, project_id = resolved
    oi_id = _oi_id(gate_name, dispatch_id)
    db_path = Path(state_dir) / DB_FILENAME
    events: list = []
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        if not _has_col(conn, "track_open_items", "resolved_at"):
            return False  # pre-0030 store: nothing this module can resolve
        active = conn.execute(
            "SELECT 1 FROM track_open_items WHERE track_id = ? AND project_id = ? "
            "AND oi_id = ? AND link_type = ? AND resolved_at IS NULL",
            (track_id, project_id, oi_id, _LINK_TYPE),
        ).fetchone()
        if not active:
            return False
        conn.execute("BEGIN IMMEDIATE")
        tracks.unlink_open_item(
            state_dir, track_id, project_id, oi_id, _LINK_TYPE,
            reason=reason, actor="system", conn=conn, event_sink=events,
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 — never break the caller's gate decision
        if conn is not None:
            conn.rollback()
        _LOG.warning(
            "gate_findings_bridge: resolve failed dispatch=%s track=%s gate=%s: %s",
            dispatch_id, track_id, gate_name, exc,
        )
        return False
    finally:
        if conn is not None:
            conn.close()
    _emit_deferred(state_dir, events)
    _LOG.info(
        "gate_findings_bridge: RESOLVED finding track=%s gate=%s dispatch=%s: %s",
        track_id, gate_name, dispatch_id, reason,
    )
    return True


PHANTOM_FINDING_RE = re.compile(r"gate:phantom_guard:[A-Za-z0-9][A-Za-z0-9._-]*")


class FindingRefused(ValueError):
    """A condition for clearing a phantom_guard finding does not hold; the message names it."""


class FindingUncommitted(Exception):
    """The closure's audit event is written but the closure did not commit."""


def _audit_then_commit(conn: sqlite3.Connection, state_dir: str | Path, events: list) -> None:
    if not events:
        raise FindingRefused("the closure produced no audit event")
    for spec in events:
        try:
            tracks._emit_track_event(state_dir, *spec)
        except Exception as exc:
            raise FindingRefused(f"audit event not written ({type(exc).__name__}: {exc})") from exc
    try:
        conn.commit()
    except sqlite3.Error as exc:
        raise FindingUncommitted(f"audit event track_oi_closed was written, but the closure did not commit ({type(exc).__name__}: {exc}); the finding is still open. Run the command again to complete it") from exc


def _parse_time(value: object) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None  # a naive time cannot be ordered against UTC


def _ledger_lines(receipts: Path, marker: bytes) -> list:
    """The parsed ledger records of the complete lines holding ``marker``; an unreadable one refuses."""
    try:
        with open(receipts, "rb") as fh:  # a line without newline is a writer mid-append
            found = [json.loads(raw) for raw in fh if marker in raw and raw.endswith(b"\n")]
    except (OSError, ValueError) as exc:  # a broken candidate line may be the one we look for
        raise FindingRefused(f"receipt ledger unreadable ({type(exc).__name__}: {exc})") from exc
    return [r for r in found if isinstance(r, dict)]


def _merged_receipts(receipts: Path, project_id: str, pr_number: int) -> list:
    """This project's merged receipts of the PR, under the reading rules of ``deliverable_predecessor_gate.read_merged``."""
    return [r for r in _ledger_lines(receipts, b"pr_merged")
            if type(r.get("pr_number")) is int and (
                r.get("event_type"), r.get("conclusion"), r.get("project_id"), r["pr_number"]
            ) == ("pr_merged", "merged", project_id, pr_number)]


def _report_only_evidence(state_dir: Path, track_id: str, project_id: str, dispatch_id: str) -> None:
    """FindingRefused unless spec, report and ledger all prove a delivered report-only dispatch."""
    data_dir = state_dir.resolve().parent
    bundles = sorted(data_dir.glob(f"dispatches/*/{dispatch_id}/dispatch-spec.json"))
    if not bundles:
        raise FindingRefused(f"no stored dispatch-spec.json for dispatch {dispatch_id!r}")
    for bundle in bundles:  # every stored copy must agree: none is picked over another
        try:
            spec = json.loads(bundle.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise FindingRefused(f"dispatch spec unreadable ({type(exc).__name__}: {exc})") from exc
        if not isinstance(spec, dict) or (
                spec.get("dispatch_id"), spec.get("track_id"), spec.get("project_id")
        ) != (dispatch_id, track_id, project_id):
            raise FindingRefused(f"the dispatch spec does not name dispatch {dispatch_id!r} on track {track_id!r} of project {project_id!r}")
        if not is_report_only(dispatch_id, spec.get("dispatch_paths")):
            raise FindingRefused(f"dispatch {dispatch_id!r} is not report-only by its spec")
    problem = report_problem(data_dir / "unified_reports" / f"{dispatch_id}.md")
    if problem:
        raise FindingRefused(problem)
    _delivered_in_ledger(state_dir / "t0_receipts.ndjson", project_id, dispatch_id)


def _delivered_in_ledger(receipts: Path, project_id: str, dispatch_id: str) -> None:
    """FindingRefused unless a successful dispatch_governed line and this project's start line agree."""
    # The governed writer sets no project_id; the door's start line names the project.
    if not any((r.get("event_type"), r.get("status"), r.get("dispatch_id")) == ("dispatch_governed", "success", dispatch_id)
               and ("project_id" not in r or r["project_id"] == project_id)
               for r in _ledger_lines(receipts, b"dispatch_governed")):
        raise FindingRefused(f"no dispatch_governed receipt with status success for {dispatch_id!r} in project {project_id!r}")
    projects = [r.get("project_id") for r in _ledger_lines(receipts, b"dispatch_started")
                if (r.get("event_type"), r.get("dispatch_id")) == ("dispatch_started", dispatch_id)]
    if not projects:
        raise FindingRefused(f"no dispatch_started line for {dispatch_id!r}, so no project is proven; an older dispatch without one stays refused")
    if any(p != project_id for p in projects):
        raise FindingRefused(f"a dispatch_started line of another project than {project_id!r} exists for {dispatch_id!r}")


def _merge_evidence(conn: sqlite3.Connection, state_dir: Path, track_id: str, project_id: str,
                    pr_number: int, linked_at: object) -> str:
    """The merge_sha of a pr_merged receipt that proves this finding delivered, else FindingRefused."""
    merged = _merged_receipts(state_dir / "t0_receipts.ndjson", project_id, pr_number)
    if not merged:
        raise FindingRefused(f"no pr_merged receipt with conclusion merged for PR #{pr_number} in project {project_id!r}")
    own = [r for r in merged if isinstance(r.get("dispatch_id"), str) and conn.execute(
        "SELECT 1 FROM dispatches WHERE dispatch_id = ? AND project_id = ? AND track = ?",
        (r["dispatch_id"], project_id, track_id)).fetchone()]
    if not own:
        raise FindingRefused(f"the dispatch on the merge receipt of PR #{pr_number} is not a dispatch of track {track_id!r}")
    linked = _parse_time(linked_at)
    for rec in own:
        merged_at = _parse_time(rec.get("merged_at", rec.get("timestamp")))
        sha = rec.get("merge_sha")
        if linked and merged_at and merged_at > linked:
            if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{9,64}", sha):
                return sha
            raise FindingRefused(f"the pr_merged receipt of PR #{pr_number} has no valid merge_sha")
    raise FindingRefused(f"PR #{pr_number} has no merge readably later than the finding's linked_at {linked_at!r}")


def resolve_phantom_finding(state_dir: str | Path, *, track_id: str, project_id: str,
                            finding: str, reason: str, pr_number: Optional[int] = None,
                            report_only: bool = False) -> dict:
    """Close one open phantom_guard ``blocks`` row on merge or report-only evidence; raises FindingRefused and changes nothing otherwise.

    Order: the audit event is written inside the transaction, before the commit. If the commit then fails
    (FindingUncommitted), the ledger holds an event for a closure that did not happen; a rerun writes a second event.
    """
    if (pr_number is None) != bool(report_only):
        raise FindingRefused("exactly one of --pr and --report-only is required")
    if not (reason or "").strip():
        raise FindingRefused("--reason is required and must not be empty")
    if not PHANTOM_FINDING_RE.fullmatch(finding):
        raise FindingRefused(f"finding {finding!r} is not of the form gate:phantom_guard:<dispatch-id>")
    actor = actor_class.derive()
    if actor not in (actor_class.T0, actor_class.OPERATOR):
        raise FindingRefused(f"actor class {actor!r} may not resolve a finding; only t0 or operator")
    db_path = (Path(state_dir) / DB_FILENAME).resolve()
    events: list = []
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=rw", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")  # the checks and the write they guard share this lock
        row = conn.execute(
            "SELECT linked_at, resolved_at FROM track_open_items "
            "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = ?",
            (track_id, project_id, finding, _LINK_TYPE)).fetchone()
        if row is None:
            raise FindingRefused(f"no blocks row {finding!r} on track {track_id!r} (project {project_id!r})")
        if row["resolved_at"] is not None:
            raise FindingRefused(f"finding {finding!r} is already resolved (at {row['resolved_at']})")
        if report_only:
            _report_only_evidence(Path(state_dir), track_id, project_id, finding.split(":", 2)[2])
            stored = f"report-only: {reason.strip()}"
        else:
            sha = _merge_evidence(conn, Path(state_dir), track_id, project_id, pr_number, row["linked_at"])
            stored = f"PR #{pr_number} merged {sha[:9]}: {reason.strip()}"
        tracks.unlink_open_item(state_dir, track_id, project_id, finding, _LINK_TYPE,
                                reason=stored, actor=actor, conn=conn, event_sink=events)
        _audit_then_commit(conn, state_dir, events)
    except (sqlite3.Error, RuntimeError, tracks.TrackNotFoundError) as exc:
        raise FindingRefused(f"store error ({type(exc).__name__}: {exc})") from exc
    finally:
        if conn is not None:
            conn.close()  # rolls back whatever was not committed
    return {"track_id": track_id, "project_id": project_id, "finding": finding,
            "actor": actor, "reason": stored, "warning": _refresh_status(state_dir, track_id, project_id)}


def _refresh_status(state_dir: str | Path, track_id: str, project_id: str) -> Optional[str]:
    """Re-derive derived_status, which the promote check reads; a failure comes back as a warning."""
    try:
        import track_reconciler
        track_reconciler.reconcile_track(state_dir, track_id, project_id)
    except Exception as exc:  # noqa: BLE001 — the close is committed; the caller prints this
        return f"row closed, but the track status was not refreshed ({type(exc).__name__}: {exc})"
    return None


def _emit_deferred(state_dir: str | Path, events: list) -> None:
    """Emit deferred ADR-005 events AFTER the commit (D3) — logged, non-fatal on failure."""
    for spec in events:
        try:
            tracks._emit_track_event(state_dir, *spec)
        except Exception as exc:  # noqa: BLE001 — post-commit best-effort, never fatal
            _LOG.warning("gate_findings_bridge: post-commit ledger emit failed: %s", exc)
