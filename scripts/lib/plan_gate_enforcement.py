"""Plan-first-gate enforcement (defense-in-depth, advisory-first).

The plan-first gate seeds a synthetic ``OI-PLAN-<track>`` blocker on a track so it
is "born plan-gated" (``planning_cli._seed_plan_blocker``). Until now that blocker
only gated CLOSURE bookkeeping — ``track_reconciler.close_track_if_done`` revalidates
it at close-time — but never the WORK: neither the dispatch door nor the merge gate
consulted it, so a track could be dispatched and its PR merged without the plan gate
ever passing (build-before-plan). Both enforcement points call the read-only check
here so the rule lives in exactly one place.

Flag ``VNX_PLAN_GATE_ENFORCE`` (off | advisory | required), default ``advisory``:
  - ``off``      : no evidence check; unknown or unreadable modes refuse.
  - ``advisory`` : check + surface a WARN, never block (default; mirrors the
                   evidence-bound-gate D3 rollout in ``evidence_bound_gate.py``).
  - ``required`` : block when the plan gate is unresolved.

Operator override ``VNX_OVERRIDE_PLAN_GATE=1`` forces a pass in ``required`` mode only
together with a non-empty ``VNX_OVERRIDE_PLAN_GATE_REASON`` (P3); the caller records
``override_applied`` and the reason so the deviation stays in the audit trail (never
silent) — the same discipline as the ADR-027 signed gate-override.
P3 (plan-gate-alleen-voor-architectuur, plan section 3): ``track_plan_facts`` + ``track_rule_code``.

Evidence reads use stdlib + sqlite; mode resolution shares optional_features.
The door constructs a ``ConstraintVerdict`` from the state.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

PLAN_OI_PREFIX = "OI-PLAN-"

# plan-gate state discriminators
PASSED = "passed"            # no unresolved OI-PLAN blocker (gate passed, or never seeded)
UNRESOLVED = "unresolved"    # an OI-PLAN-<track> 'blocks' row with resolved_at IS NULL
UNSUPPORTED = "unsupported"  # schema predates the resolvable-blocker columns; cannot enforce

_TRUTHY = {"1", "true", "yes", "on"}

OVERRIDE_REASON_ENV = "VNX_OVERRIDE_PLAN_GATE_REASON"

# P3 reason codes: one per rule, the same code in advisory (warn) and required (blocking).
UNRESOLVED_CODE = "plan-gate-unresolved"                  # architecture track, OI-PLAN open
SCOPE_UNKNOWN = "plan_gate_scope_unknown"                 # rule 1: scope unreadable, read as architecture
BLOCKER_MISSING = "plan_gate_blocker_missing"             # rule 2: architecture, no OI-PLAN row at all
EVIDENCE_UNREADABLE = "plan_gate_evidence_unreadable"     # rule 3: the tracks DB read failed
EVIDENCE_UNSUPPORTED = "plan_gate_evidence_unsupported"   # rule 3: a table or column is missing
ENFORCE_UNKNOWN = "plan_gate_enforce_unknown"             # rule 4: unknown/unreadable mode, read as required
TRACK_UNLINKED = "plan_gate_track_unlinked"               # rule 5: heavy build dispatch without a track
OVERRIDE_NO_REASON = "plan_gate_override_no_reason"       # rule 6: override set without a reason

# The OI-PLAN state of one track, as the P3 rules read it.
BLOCKER_OPEN = "open"          # an OI-PLAN 'blocks' row with resolved_at IS NULL
BLOCKER_RESOLVED = "resolved"  # only resolved OI-PLAN rows: PASS, tiebreaker START or attest
BLOCKER_NONE = "none"          # no OI-PLAN row of any status
BLOCKER_UNKNOWN = "unknown"    # the schema cannot say (missing table/column) or an unknown state

_ENFORCE_REFUSALS = ("plan_gate_mode_unknown", "plan_gate_mode_unreadable")


def plan_blocker_oi(track_id: str) -> str:
    """The synthetic open-item id for a track's plan-first gate."""
    return f"{PLAN_OI_PREFIX}{track_id}"


def enforce_mode() -> str:
    """Resolve ``VNX_PLAN_GATE_ENFORCE`` to off/advisory/required (default advisory).

    Read through ``config_runtime``'s strict resolver (ADR-087): ``VNX_OVERRIDE_PLAN_GATE_ENFORCE`` >
    the stored ``project_config`` row > the exported env value > the ``advisory`` default.
    A stored row beats an exported env value; use the override for a per-session change.
    Unknown or unreadable values raise OptionalFeatureRefused (ADR-092).
    """
    import config_runtime
    import optional_features

    config_runtime.autowire()
    return optional_features._plan_gate_state(None, None).value


def override_active() -> bool:
    """True when the operator set ``VNX_OVERRIDE_PLAN_GATE`` to an affirmative value."""
    return (os.environ.get("VNX_OVERRIDE_PLAN_GATE") or "").strip().lower() in _TRUTHY


def override_reason() -> str:
    """The stripped ``VNX_OVERRIDE_PLAN_GATE_REASON``; empty when absent. Without it the override does not count."""
    return (os.environ.get(OVERRIDE_REASON_ENV) or "").strip()


def enforce_mode_closed() -> "tuple[str, str | None]":
    """``enforce_mode`` closed on doubt (P3 rule 4): ``(mode, None)``, or ``("required", why)``
    when the configured value is unknown or the config is unreadable. Logs the warning."""
    import optional_features

    try:
        return enforce_mode(), None
    except optional_features.OptionalFeatureRefused as exc:
        if exc.code not in _ENFORCE_REFUSALS:
            raise
        return "required", refused_mode_as_required(exc)


def refused_mode_as_required(exc: Exception) -> str:
    """The logged warning for a plan-gate mode refusal that is read as ``required``."""
    why = f"{exc}; read as required"
    logging.getLogger(__name__).warning("plan_gate_enforcement: %s: %s", ENFORCE_UNKNOWN, why)
    return why


@dataclass(frozen=True)
class TrackPlanFacts:
    """What the P3 rules read for one track: its plan scope and its OI-PLAN state."""
    scope: str               # plan_scope.ARCHITECTURE or plan_scope.LIGHT
    scope_unreadable: bool   # rule 1: the stored value or metadata_json did not parse
    blocker: str             # BLOCKER_*


def _plan_row_exists(conn: sqlite3.Connection, track_id: str, project_id: str) -> bool:
    """Any OI-PLAN-<track> 'blocks' row, resolved or not."""
    oi = plan_blocker_oi(track_id)
    if _has_col(conn, "track_open_items", "project_id"):
        sql, args = "AND project_id=? ", (track_id, oi, project_id)
    else:  # pre-0024 DB: no tenant column
        sql, args = "", (track_id, oi)
    return conn.execute(
        "SELECT 1 FROM track_open_items WHERE track_id=? AND oi_id=? AND link_type='blocks' "
        + sql + "LIMIT 1", args,
    ).fetchone() is not None


def _track_metadata(conn: sqlite3.Connection, track_id: str, project_id: str) -> "str | None":
    """The track's metadata_json; None on a store without the column or without the row."""
    if not _has_col(conn, "tracks", "metadata_json"):
        return None
    row = conn.execute(
        "SELECT metadata_json FROM tracks WHERE track_id=? AND project_id=?", (track_id, project_id),
    ).fetchone()
    return row[0] if row else None


def track_plan_facts(db_path: "str | Path", track_id: str, project_id: str) -> TrackPlanFacts:
    """A track's scope and OI-PLAN state. Read-only; raises when the DB cannot be read. A
    ``plan_gate_state`` other than PASSED/UNRESOLVED is BLOCKER_UNKNOWN; an old track without
    ``plan_scope`` reads architecture when its OI-PLAN is open or unknown (``plan_scope.read_scope``)."""
    import plan_scope

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    try:
        conn.execute("BEGIN")  # one read transaction: the state, the row and the metadata see one snapshot (OI-3200)
        state = plan_gate_state(db_path, track_id, project_id, conn)
        if state == UNRESOLVED:
            blocker = BLOCKER_OPEN
        elif state == PASSED:
            blocker = BLOCKER_RESOLVED if _plan_row_exists(conn, track_id, project_id) else BLOCKER_NONE
        else:
            blocker = BLOCKER_UNKNOWN
        metadata = _track_metadata(conn, track_id, project_id)
    finally:
        conn.close()
    reading = plan_scope.read_scope(metadata, open_plan_blocker=blocker in (BLOCKER_OPEN, BLOCKER_UNKNOWN))
    return TrackPlanFacts(reading.scope, reading.source == plan_scope.SOURCE_UNREADABLE, blocker)


def track_rule_code(facts: TrackPlanFacts) -> "str | None":
    """The P3 code ``required`` refuses this track on, or None. A light track only gets
    EVIDENCE_UNSUPPORTED (the caller warns); a resolved OI-PLAN (PASS, tiebreaker START, attest) passes."""
    if facts.blocker == BLOCKER_UNKNOWN:
        return EVIDENCE_UNSUPPORTED
    if facts.scope != "architecture" or facts.blocker == BLOCKER_RESOLVED:
        return None
    if facts.scope_unreadable:
        return SCOPE_UNKNOWN
    return UNRESOLVED_CODE if facts.blocker == BLOCKER_OPEN else BLOCKER_MISSING


def unlinked_dispatch_rule(dispatch_paths, *, task_class=None, irreversible=False) -> "str | None":
    """P3 rule 5: the ``plan_scope.dispatch_rule`` an unlinked build triggers, or None; a raise is architecture."""
    import plan_scope

    try:
        return plan_scope.dispatch_rule(dispatch_paths, task_class=task_class, irreversible=irreversible)
    except Exception as exc:  # broad on purpose: a failed classification refuses, it never passes; named in the rule
        return f"classification failed ({type(exc).__name__}: {exc}; closed on doubt)"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (name,),
        ).fetchone()
        is not None
    )


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})"))


def plan_gate_state(db_path: "str | Path", track_id: str, project_id: str,
                    conn: "sqlite3.Connection | None" = None) -> str:
    """Return ``PASSED`` / ``UNRESOLVED`` / ``UNSUPPORTED`` for a track's plan-first gate.

    Records every evaluation to the observe-only guard-fired counter
    (guard_stats; fired == UNRESOLVED) so a plan gate that never blocks for
    weeks is visible as a statistic instead of vanishing into logs. The
    counter wraps the return value and can never alter it.

    Read-only URI connection: a missing DB file raises immediately rather than
    silently creating an empty one (callers degrade any exception to a WARN — never
    crash the door). ``UNSUPPORTED`` when the schema lacks ``track_open_items`` or its
    ``resolved_at`` column — the same predicate ``plan_scope.plan_gate_supported``
    guards SEED with, so a DB that could never CLEAR a blocker is never enforced against.

    Only the ``OI-PLAN-<track>`` blocker counts here; other unresolved ``blocks``
    open-items are the closure gate's concern, not the plan-first gate's.

    ``conn``: an open read connection of the caller; the decision then reads on it, so the
    caller's other reads share one snapshot (``track_plan_facts``, OI-3200). ``db_path`` is
    not opened in that case.
    """
    state = (_plan_gate_state_decision(db_path, track_id, project_id) if conn is None
             else _plan_state_on(conn, track_id, project_id))
    _record_state(state, track_id)
    return state


def _record_state(state: str, track_id: str) -> None:
    """Observe-only guard-fired counter; it can never alter the state."""
    try:
        import logging  # noqa: PLC0415

        import guard_stats  # noqa: PLC0415

        guard_stats.record_guard_evaluation(
            "plan_gate_state",
            state == UNRESOLVED,
            detail={"track_id": track_id, "state": state},
        )
    except Exception as exc:  # noqa: BLE001 — observe-only: never break the gate on the counter
        logging.getLogger(__name__).warning(
            "plan_gate_enforcement: guard-fired counter failed (state unchanged): %s", exc
        )


def _plan_gate_state_decision(db_path: "str | Path", track_id: str, project_id: str) -> str:
    """The read-only plan-gate decision (see ``plan_gate_state`` for the contract)."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    try:
        return _plan_state_on(conn, track_id, project_id)
    finally:
        conn.close()


def _plan_state_on(conn: sqlite3.Connection, track_id: str, project_id: str) -> str:
    """The decision on an open connection, so a caller can read the state and the row in one transaction."""
    if not (_has_table(conn, "track_open_items") and _has_col(conn, "track_open_items", "resolved_at")):
        return UNSUPPORTED
    oi = plan_blocker_oi(track_id)
    if _has_col(conn, "track_open_items", "project_id"):
        row = conn.execute(
            "SELECT 1 FROM track_open_items "
            "WHERE track_id=? AND project_id=? AND oi_id=? "
            "AND link_type='blocks' AND resolved_at IS NULL LIMIT 1",
            (track_id, project_id, oi),
        ).fetchone()
    else:  # pre-0024 DB: no tenant column
        row = conn.execute(
            "SELECT 1 FROM track_open_items "
            "WHERE track_id=? AND oi_id=? AND link_type='blocks' "
            "AND resolved_at IS NULL LIMIT 1",
            (track_id, oi),
        ).fetchone()
    return UNRESOLVED if row is not None else PASSED


# ---------------------------------------------------------------------------
# Plan-gate review disposition — the "blocked" refinement
# ---------------------------------------------------------------------------
#
# A single ``blocked`` state hides two facts under one name: a track the
# plan-first gate has NEVER reviewed (queue depth) and a track the gate reviewed
# and REFUSED (a finding with a reason). Both have an open ``OI-PLAN-<track>``
# blocker; the difference is whether a plan-gate decision is on record. That
# difference is DERIVED from the durable decision record — ``tracks.decision_ref``
# (OI-1190), written by ``plan_gate_panel.build_decision_ref`` for every panel
# outcome — never stored as a second flag, so the disposition can never drift
# out of sync with the gate records.

UNREAD = "unread"        # OI-PLAN blocker open; no refusal on record (never reviewed)
REFUSED = "refused"      # OI-PLAN blocker open; the recorded decision was REVISE/BLOCK
CLEARED = "cleared"      # no open OI-PLAN blocker (passed/attested/derived, or never seeded)

# Panel decisions that are a refusal WITH a reason on record. INFRA_FAIL is
# deliberately NOT a refusal: no lane produced a readable verdict, so the plan
# was never actually reviewed and still reads UNREAD. Pre-panel refusals
# (too-thin goal, zero deliverables) write no decision_ref at all and therefore
# also read UNREAD — correct, because no panel looked at the plan.
_REFUSAL_DECISIONS = frozenset({"revise", "block"})


def _decision_ref_is_refusal(decision_ref: "str | None") -> bool:
    """True when a track's ``decision_ref`` records a refused (REVISE/BLOCK) decision.

    ``decision_ref`` is the JSON payload ``plan_gate_panel.build_decision_ref``
    writes onto the track for every panel outcome. An empty or unparseable value
    is not a refusal — fail-safe to "not refused" so a corrupt record can never
    mint a finding the panel did not record.
    """
    if not decision_ref:
        return False
    try:
        payload = json.loads(decision_ref)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    return str(payload.get("decision", "")).strip().lower() in _REFUSAL_DECISIONS


def classify_review_state(
    *,
    open_plan_blocker: bool,
    decision_ref: "str | None",
) -> str:
    """Map the two plan-gate facts to a review disposition (pure, no DB).

    ``open_plan_blocker`` is whether the track has an OPEN OI-PLAN blocker;
    ``decision_ref`` is the track's durable plan-gate decision record (``None``
    on a store predating migration 0033, or when the gate never ran). This
    mapping is the whole derivation — nothing is stored, so the disposition can
    never diverge from the records it reads.
    """
    if not open_plan_blocker:
        return CLEARED
    if _decision_ref_is_refusal(decision_ref):
        return REFUSED
    return UNREAD


def plan_gate_review_state(db_path: "str | Path", track_id: str, project_id: str) -> str:
    """Return ``UNREAD`` / ``REFUSED`` / ``CLEARED`` / ``UNSUPPORTED`` for a track.

    Read-only (``mode=ro``) over the same DB ``plan_gate_state`` reads: the open
    OI-PLAN blocker comes from ``track_open_items`` and the recorded decision
    from ``tracks.decision_ref`` (the OI-1190 durable pointer). ``UNSUPPORTED``
    when the schema cannot determine whether the blocker is open — the same
    predicate ``_plan_gate_state_decision`` uses. A store with the blocker
    columns but no ``decision_ref`` column (pre-0033) reads every open blocker
    as ``UNREAD``: that store has no decision record to derive a refusal from.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    try:
        if not (_has_table(conn, "track_open_items") and _has_col(conn, "track_open_items", "resolved_at")):
            return UNSUPPORTED
        oi = plan_blocker_oi(track_id)
        if _has_col(conn, "track_open_items", "project_id"):
            open_blocker = conn.execute(
                "SELECT 1 FROM track_open_items "
                "WHERE track_id=? AND project_id=? AND oi_id=? "
                "AND link_type='blocks' AND resolved_at IS NULL LIMIT 1",
                (track_id, project_id, oi),
            ).fetchone() is not None
        else:  # pre-0024 DB: no tenant column
            open_blocker = conn.execute(
                "SELECT 1 FROM track_open_items "
                "WHERE track_id=? AND oi_id=? AND link_type='blocks' "
                "AND resolved_at IS NULL LIMIT 1",
                (track_id, oi),
            ).fetchone() is not None
        decision_ref = None
        if _has_col(conn, "tracks", "decision_ref"):
            row = conn.execute(
                "SELECT decision_ref FROM tracks WHERE track_id=? AND project_id=?",
                (track_id, project_id),
            ).fetchone()
            decision_ref = row[0] if row else None
        return classify_review_state(
            open_plan_blocker=open_blocker, decision_ref=decision_ref,
        )
    finally:
        conn.close()


class PromotionGrant(str, Enum):
    """Strict outcome of ``verify_promotion_grant`` (ADR-056 D6).

    Only ``VERIFIED`` is enough for delegated autonomy. The other three are all
    refusals, kept apart so the audit trail can say why.
    """

    VERIFIED = "verified"                    # valid signature AND exact project_id
    PRESENT_UNSIGNED = "present_unsigned"    # record exists, carries no verifiable signature
    SIGNATURE_INVALID = "signature_invalid"  # record is signed but the signature fails
    ABSENT = "absent"                        # nothing for this (track, project)


def _classify_grant(state: str, record: "dict | None", project_id: str, signers_given: bool) -> PromotionGrant:
    """Translate ``verify_plan_gate_pass`` output into the strict enum.

    Fail-closed: only the exact string ``verified`` with an exact ``project_id``
    match yields VERIFIED. A record with no project (``None``), another project,
    or an unknown state is ABSENT for this project.
    """
    import plan_gate_evidence as pge

    if not isinstance(record, dict) or state not in (pge.VERIFIED, pge.PRESENT_UNSIGNED):
        return PromotionGrant.ABSENT
    if record.get("project_id") != project_id:
        return PromotionGrant.ABSENT
    if state == pge.VERIFIED:
        return PromotionGrant.VERIFIED
    if signers_given and record.get("signature"):
        return PromotionGrant.SIGNATURE_INVALID
    return PromotionGrant.PRESENT_UNSIGNED


def verify_promotion_grant(
    track_id: str,
    project_id: str,
    repo_root: "str | Path",
    allowed_signers: "str | Path | None" = None,
) -> PromotionGrant:
    """Read the plan-gate pass of a track as a promotion grant. Read-only; never raises.

    Calls ``plan_gate_evidence.verify_plan_gate_pass`` and tightens it: a failed
    signature is ``SIGNATURE_INVALID`` (not folded into ``PRESENT_UNSIGNED``), and the
    record's ``project_id`` must equal ``project_id`` exactly. An empty or non-string
    ``track_id``/``project_id``, an unreadable ledger or any exception is ``ABSENT``,
    never ``VERIFIED``.
    """
    if not (isinstance(track_id, str) and track_id and isinstance(project_id, str) and project_id):
        return PromotionGrant.ABSENT
    try:
        import plan_gate_evidence as pge

        state, record = pge.verify_plan_gate_pass(repo_root, track_id, project_id, allowed_signers)
        return _classify_grant(state, record, project_id, allowed_signers is not None)
    except Exception as exc:  # broad on purpose: a read-only verifier whose every failure reads as ABSENT, never VERIFIED; logged below
        logging.getLogger(__name__).warning(
            "promotion grant verification failed for track=%s project=%s: %s: %s",
            track_id, project_id, type(exc).__name__, exc,
        )
        return PromotionGrant.ABSENT
