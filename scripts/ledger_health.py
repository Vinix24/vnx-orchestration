#!/usr/bin/env python3
"""ledger_health.py — reconciles what the fabric DID against what it RECORDED.

VNX has integrity tooling for the receipts ledger itself (``audit_chain.py``,
``state_integrity.py``, three reconcilers) but nothing that asks the one
question none of them ask: did every dispatch the register says was fired
actually land a receipt? This is a read-only reconciliation over central
state — it never mutates ``dispatch_register.ndjson``, ``t0_receipts.ndjson``
or ``t0_decision_log.jsonl`` — that answers these questions:

  receipt_coverage — every ``dispatch_id`` in ``dispatch_register.ndjson``
      must have a receipt carrying that SAME ``dispatch_id`` (or, for legacy
      receipts, ``cmd_id`` — the same fallback ``receipt_provenance.
      find_receipts_by_dispatch`` already applies) in ``t0_receipts.ndjson``.
      Matched on the FIELD, never a substring of the raw ledger text: a
      receipt's ``branch`` field routinely contains another dispatch's slug
      (e.g. a ``review_gate_request`` receipt for gate dispatch
      ``20260811c-gate-pr1454`` carries
      ``branch: dispatch/20260811c-a-freshinstall-hookpins``) — a substring
      search over raw lines would call that a hit for the branch's dispatch,
      when no receipt anywhere carries that ``dispatch_id``.

  open_outcomes — (fabric-state-herstel D4b, replaces the pull-cursor age)
      the dispatches of this project without an outcome a T0 decided on
      (reject/investigate/unknown in the ledger, and since D4b2 an active
      dispatch the drain leaves standing; ``open_outcomes.build_open_outcomes``,
      the same reader the t0_index uses), and which of them have waited longer than
      ``--open-outcome-stale-hours`` since their latest receipt. One that
      waits past the threshold is a finding: a dispatch without an outcome
      is a point the T0 has to look at, not a state to leave standing. The
      old cursor answered "has any T0 read the ledger lately", which said
      nothing about whether the receipts it read away were decided.

  chain_status — the ``ndjson_hash_chain.verify_ledger`` outcome, archives included,
      with ``unchained`` reported as its own explicit class rather than
      folded into "ok". ``audit_chain.py verify`` already reports
      ``verified: true`` / ``status: "unchained"`` for a ledger with no
      ``prev_hash`` entries at all — correct in isolation (chaining is
      default-off fleet-wide), but a consumer that reads only ``verified``
      sees a green checkmark for a ledger integrity CANNOT be verified on.
      Absence of evidence is not evidence of absence.

  migration_staleness — (OI-1169) compares ``runtime_coordination.db``'s
      ``PRAGMA user_version`` against the highest migration number under
      ``schemas/migrations/`` that ``migrations.auto_apply`` can actually
      apply (i.e. it has a paired ``apply_NNNN.py`` runner — a date-named
      migration targeting a different database, such as
      ``quality_intelligence.db``, has no runner and is correctly excluded;
      see ``migrations/auto_apply.py``). Before this dispatch a store that
      never opened a T0 SessionStart (the only wiring `auto_apply` had) could
      fall behind the numbered walk `vnx migrate` actually drives and stay
      behind silently forever. A store with no ``runtime_coordination.db`` yet
      has no schema state to be stale against — that is a legitimate nothing-
      to-check case (as a ledger without receipts is for ``open_outcomes``),
      not a read failure, so it reports ``STATUS_OK`` rather than
      ``SKIPPED_UNVERIFIED``.

A gap that has been investigated and explained is recorded, not deleted:
``python3 scripts/ledger_health.py acknowledge --dispatch-id ID --reason "..."``
appends one line to ``<state_dir>/ledger_coverage_acknowledged.ndjson``.
``receipt_coverage`` subtracts acknowledged ids from ``missing`` and reports
them (``acknowledged_gaps``, with their reason) next to it, so the erkenning
stays visible and a NEW gap still turns the check red. The register itself is
append-only, so a testfixture that leaked into it can never be removed: this is
the only way to make the check green again without losing the alarm.

Exit codes: 0 all healthy, 1 findings, 2 cannot measure (a required file is
missing or unreadable) — mirrors ``pre_merge_gate.py``'s ``SKIPPED_UNVERIFIED``
(#1468): an unmeasurable state is never conflated with a pass, and outranks a
finding in the overall rollup. An uncaught exception is exit 70 (EX_SOFTWARE), never 1, so a
crash cannot read as a finding. A text run (not ``--json``, not ``acknowledge``) ends on one
closing line ``ledger_health: <ok|finding|unmeasurable|crash> (exit N)``
(``scripts/lib/job_exit.py``).

  lifecycle_count — (ADR-045 K-9) the five lifecycle defects over this project's
      ``v3`` lines (``scripts/lib/lifecycle_count.py``), reported BESIDE the four
      checks and never folded into ``overall_status``/``exit_code``.

Out of scope (by dispatch instruction, not an oversight): does not enable
``VNX_HASH_CHAIN_REQUIRED``, does not decide open outcomes, does not
write receipts. Read-only on state; the only writes this module performs are
its own atomic health beacons under ``<data_dir>/health/ledger_health.json``
and ``<data_dir>/health/lifecycle_count.json``, and, for the ``acknowledge``
subcommand alone, one appended line in ``ledger_coverage_acknowledged.ndjson``.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
LIB_DIR = SCRIPT_DIR / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from ndjson_hash_chain import verify_ledger  # noqa: E402
from ndjson_hash_chain import append_chains, ledger_segments, read_ledger_tail
from open_outcomes import build_open_outcomes
from lifecycle_count import briefing_line, compute_lifecycle_count
from receipt_outcome import noise_reason
from vnx_paths import project_id_from_state_dir
from vnx_ids import PROJECT_ID_RE
from migrations.auto_apply import _RUNNERS_DIR as _AUTO_APPLY_RUNNERS_DIR, highest_auto_applicable_migration  # noqa: E402
from migrations.auto_apply import _DEFAULT_MIGRATIONS_DIR as _AUTO_APPLY_MIGRATIONS_DIR  # noqa: E402

REGISTER_NAME = "dispatch_register.ndjson"
LEDGER_NAME = "t0_receipts.ndjson"
ACKNOWLEDGED_NAME = "ledger_coverage_acknowledged.ndjson"
RUNTIME_DB_NAME = "runtime_coordination.db"
COMPONENT_NAME = "ledger_health"
LIFECYCLE_COUNT_COMPONENT = "lifecycle_count"

# An open outcome is a point a T0 has to decide on; an active project runs
# several T0 cycles a day. One that waits a full day/night cycle since its
# latest receipt is no longer "not looked at yet" but left standing.
DEFAULT_OPEN_OUTCOME_STALE_HOURS = 24.0

# Beacon refresh cadence (health_beacon.py convention — e.g. plan-gate-panel.json
# also uses 86400 for a manually/periodically-triggered component). Wiring an
# automatic run cadence is explicitly out of scope for this dispatch; the
# interval only lets any FUTURE periodic caller's beacon read as "stale" if
# nobody reruns this tool, rather than trusting an arbitrarily old snapshot
# forever (health_beacon.all_beacons semantics).
BEACON_EXPECTED_INTERVAL_SECONDS = 86400

# Of the 13 event types in the real registers (23-09), only these two put a non-dispatch in
# dispatch_id by design (a lane label, or a dispatch the door refused to fire): neither can land a receipt.
NON_DISPATCH_REGISTER_EVENTS = frozenset({"provider_lane_exhausted", "provider_lane_reopened"})

DEFAULT_ACKNOWLEDGE_ACTOR = "operator"

STATUS_OK = "ok"
STATUS_FINDING = "finding"
# Mirrors pre_merge_gate.py's SKIPPED_UNVERIFIED (#1468, OI-1140): a check
# that could not read what it needed to is never a pass.
SKIPPED_UNVERIFIED = "SKIPPED_UNVERIFIED"

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_UNMEASURABLE = 2
# ``acknowledge`` exit codes: a refused input is 2 (the code argparse gives a usage error), a
# write that failed is 1. Neither can be mistaken for the health run's 0.
EXIT_ACK_FAILED = 1
EXIT_ACK_REFUSED = 2


def _chain_receipts_configured(ledger_path: Path) -> Tuple[bool, str]:
    """The append path's own decision (ADR-083, ``ndjson_hash_chain.append_chains``):
    a ``chaining`` tail chains, otherwise ``VNX_HASH_CHAIN_REQUIRED`` decides. Returns
    ``(configured, tail_state)`` so a sealed ledger reads as configured without the
    variable in this job's environment."""
    tail_state, _hash = read_ledger_tail(ledger_path)
    return append_chains(tail_state, state_dir=ledger_path.parent), tail_state


def _read_unique_dispatch_ids(
    path: Path,
    *,
    include_cmd_id: bool = False,
    exclude_events: frozenset = frozenset(),
    project_id: Optional[str] = None,
    data: Optional[bytes] = None,
) -> Tuple[Set[str], int, int]:
    """Collect the set of distinct ``dispatch_id`` values from an NDJSON file.

    Field match only — never a substring/text search. When ``include_cmd_id``
    is set, a line missing ``dispatch_id`` but carrying ``cmd_id`` counts under
    ``cmd_id`` too (the same fallback ``receipt_provenance.
    find_receipts_by_dispatch`` applies to legacy receipts).

    A line whose ``event`` field is in ``exclude_events`` is skipped (still
    counted in ``total_lines``). The match is on that field alone — never on
    the shape of the id — and a line with no ``event``, or one nobody
    classified, is NOT skipped: an unknown line stays visible.

    When ``project_id`` is given, a line that ``receipt_outcome.noise_reason``
    names as noise is skipped: a pytest row, a line stamped with another project
    (the one project test of every ledger reader, ADR-007), a temp report path, a
    MagicMock row or a stale contract-invalid line. A real line without a stamp
    stays visible. Without ``project_id`` nothing is filtered (the registry side).

    Returns ``(ids, total_lines, parse_errors)``. Raises ``OSError`` if the
    file cannot be opened/read (caller maps that to ``SKIPPED_UNVERIFIED`` —
    a read failure is "cannot measure", not "zero matches").
    """
    ids: Set[str] = set()
    total = 0
    errors = 0
    raw = path.open("rb") if data is None else io.BytesIO(data)
    with io.TextIOWrapper(raw, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            total += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                errors += 1
                continue
            if not isinstance(rec, dict):
                errors += 1
                continue
            event = rec.get("event")
            if isinstance(event, str) and event in exclude_events:
                continue
            if project_id is not None and noise_reason(rec, project_id) is not None:
                continue
            did = rec.get("dispatch_id")
            if not did and include_cmd_id:
                did = rec.get("cmd_id")
            if did:
                ids.add(str(did))
    return ids, total, errors


def _read_acknowledgements(path: Path) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Read ``ledger_coverage_acknowledged.ndjson`` into ``{dispatch_id: record}``.

    A missing file is "nothing acknowledged yet", not an error. A record only
    counts as an acknowledgement when it carries a non-blank ``dispatch_id`` AND
    a non-blank ``reason``: the file may be edited by hand, and a line without a
    reason must never silence a gap, so it is counted as unreadable instead.
    When one id is acknowledged more than once the latest line wins (the file
    stays append-only, the reason is the current one).

    Returns ``(by_id, unreadable_lines)``. Raises ``OSError`` when the file
    exists but cannot be read (caller maps that to ``SKIPPED_UNVERIFIED``).
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    errors = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    errors += 1
                    continue
                if not isinstance(rec, dict):
                    errors += 1
                    continue
                dispatch_id = rec.get("dispatch_id")
                reason = rec.get("reason")
                if not (
                    isinstance(dispatch_id, str) and dispatch_id.strip()
                    and isinstance(reason, str) and reason.strip()
                ):
                    errors += 1
                    continue
                by_id[dispatch_id.strip()] = {
                    "dispatch_id": dispatch_id.strip(),
                    "reason": reason.strip(),
                    "acknowledged_at": rec.get("acknowledged_at"),
                    "actor": rec.get("actor"),
                }
    except FileNotFoundError:
        return {}, 0
    return by_id, errors


def check_receipt_coverage(state_dir: Path) -> Dict[str, Any]:
    """Every dispatch_id the register knows about must have a matching receipt.

    Ids in ``ledger_coverage_acknowledged.ndjson`` are subtracted from
    ``missing``: the status is ``finding`` only when an UNacknowledged gap
    remains. Acknowledged gaps are reported with their reason, and an
    acknowledgement that no longer covers a gap is counted apart.
    """
    register_path = state_dir / REGISTER_NAME
    ledger_path = state_dir / LEDGER_NAME
    acknowledged_path = state_dir / ACKNOWLEDGED_NAME

    if not register_path.exists():
        return {"status": SKIPPED_UNVERIFIED, "reason": f"register not found: {register_path}"}
    if not ledger_path.exists():
        return {"status": SKIPPED_UNVERIFIED, "reason": f"receipts ledger not found: {ledger_path}"}

    project_id = project_id_from_state_dir(state_dir) or os.environ.get("VNX_PROJECT_ID", "").strip()
    if not project_id:
        return {"status": SKIPPED_UNVERIFIED,
                "reason": f"no project id for {state_dir}: receipt coverage is read per project"}

    try:
        register_ids, register_lines, register_errors = _read_unique_dispatch_ids(
            register_path, exclude_events=NON_DISPATCH_REGISTER_EVENTS
        )
        receipt_ids, receipt_lines, receipt_errors = _read_unique_dispatch_ids(
            ledger_path, include_cmd_id=True, project_id=project_id,
            data=b"\n".join(segment.read() for segment in ledger_segments(ledger_path)))
    except OSError as exc:
        return {"status": SKIPPED_UNVERIFIED, "reason": f"could not read ledger/register: {exc}"}

    try:
        acknowledged, acknowledged_errors = _read_acknowledgements(acknowledged_path)
    except OSError as exc:
        return {
            "status": SKIPPED_UNVERIFIED,
            "reason": f"could not read acknowledgements {acknowledged_path}: {exc}",
        }

    raw_missing = register_ids - receipt_ids
    missing = sorted(raw_missing - acknowledged.keys())
    acknowledged_gaps = [acknowledged[did] for did in sorted(raw_missing & acknowledged.keys())]
    acknowledged_not_missing = sorted(acknowledged.keys() - raw_missing)
    parse_errors = register_errors + receipt_errors + acknowledged_errors

    result: Dict[str, Any] = {
        "status": STATUS_FINDING if missing else STATUS_OK,
        "register_dispatch_count": len(register_ids),
        "receipted_dispatch_count": len(receipt_ids),
        "missing_receipt_count": len(missing),
        "missing_receipt_dispatch_ids": missing,
        "acknowledged_count": len(acknowledged_gaps),
        "acknowledged_gaps": acknowledged_gaps,
        "acknowledged_not_missing_count": len(acknowledged_not_missing),
        "acknowledged_not_missing_dispatch_ids": acknowledged_not_missing,
        "acknowledged_parse_errors": acknowledged_errors,
        "register_lines": register_lines,
        "register_parse_errors": register_errors,
        "receipt_lines": receipt_lines,
        "receipt_parse_errors": receipt_errors,
    }

    if parse_errors:
        # A parse error on EITHER file makes `missing` untrustworthy in both
        # directions: a malformed register line can hide a dispatch_id that
        # in fact has no receipt (coverage looks better than it is), and a
        # malformed receipt line can hide the very receipt that would clear
        # an entry off `missing` (a false "missing"). Either way this check
        # cannot certify coverage, so it is SKIPPED_UNVERIFIED — chosen over
        # STATUS_FINDING-with-a-flag because a corrupt line's blast radius is
        # unbounded (we don't know what dispatch_id it would have carried),
        # unlike a clean-parse `missing` list, which is exact. This mirrors
        # the OSError branch above: a read that didn't fully succeed is
        # "cannot measure", never "measured and fine" — status is
        # overridden even when `missing` is empty. The acknowledgement file
        # follows the same rule: an unreadable line is a verdict we could not
        # read, and a record without a reason is not a verdict at all (it is
        # never subtracted from `missing`), so neither certifies coverage.
        problems = []
        if register_errors or receipt_errors:
            problems.append(f"{register_errors} register + {receipt_errors} receipt parse error(s)")
        if acknowledged_errors:
            problems.append(
                f"{acknowledged_errors} unreadable line(s) in {ACKNOWLEDGED_NAME} "
                "(invalid JSON, or no dispatch_id/reason)"
            )
        result["status"] = SKIPPED_UNVERIFIED
        result["reason"] = (
            "; ".join(problems)
            + " — coverage cannot be certified from a partially-unreadable ledger/register/acknowledgements"
        )

    return result


_STALE_IDS_MAX = 10


def check_open_outcomes(
    state_dir: Path,
    *,
    stale_hours: float = DEFAULT_OPEN_OUTCOME_STALE_HOURS,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Open outcomes (no outcome a T0 decided on) and the ones
    waiting past ``stale_hours``. Read-only: reads the ledger and the decision
    log, writes neither. A project id that cannot be derived is unmeasurable,
    never a pass (ADR-007: open outcomes are one project's)."""
    ledger_path = state_dir / LEDGER_NAME
    if not ledger_path.exists():
        return {"status": SKIPPED_UNVERIFIED, "reason": f"receipts ledger not found: {ledger_path}"}
    project_id = project_id_from_state_dir(state_dir) or os.environ.get("VNX_PROJECT_ID", "").strip()
    if not project_id:
        return {"status": SKIPPED_UNVERIFIED,
                "reason": f"no project id for {state_dir}: open outcomes are read per project"}

    section = build_open_outcomes(state_dir, project_id=project_id, limit=None)
    if not section["available"]:
        return {"status": SKIPPED_UNVERIFIED, "reason": section["reason"]}

    now = now or datetime.now(timezone.utc)
    threshold = stale_hours * 3600.0
    stale: List[str] = []
    for item in section["items"]:
        seen = item.get("last_seen")
        if seen and (now - datetime.fromisoformat(seen)).total_seconds() > threshold:
            stale.append(item["dispatch_id"])

    return {
        "status": STATUS_FINDING if stale else STATUS_OK,
        "project_id": project_id,
        "open_count": section["total"],
        "by_outcome": section["by_outcome"],
        "stale_count": len(stale),
        "stale_dispatch_ids": stale[:_STALE_IDS_MAX],
        "stale_threshold_hours": stale_hours,
        "reason": (f"{len(stale)} open outcome(s) waited more than {stale_hours}h for a T0 decision "
                   "(receipt_query.py open-outcomes / decide)") if stale else None,
    }


def check_chain_status(state_dir: Path) -> Dict[str, Any]:
    """Wraps ndjson_hash_chain.verify_ledger; ``unchained`` is its own class.

    A ledger with no ``prev_hash`` entries is the current, accepted, fleet-wide
    default (``VNX_HASH_CHAIN_REQUIRED`` off) — that alone is not a finding, or
    every project would fail this check by default. It becomes a finding only
    when ``VNX_HASH_CHAIN_REQUIRED`` is configured on for this ledger's project yet the
    ledger still carries no chain: the config and the ledger disagree.
    """
    ledger_path = state_dir / LEDGER_NAME
    if not ledger_path.exists():
        return {"status": SKIPPED_UNVERIFIED, "reason": f"receipts ledger not found: {ledger_path}"}

    try:
        ok, violations, chain_state = verify_ledger(ledger_path)
        configured, tail_state = _chain_receipts_configured(ledger_path)
    except OSError as exc:
        return {"status": SKIPPED_UNVERIFIED, "reason": f"could not read receipts ledger: {exc}"}

    if chain_state == "broken":
        return {
            "status": STATUS_FINDING,
            "chain_state": chain_state,
            "chain_receipts_configured": configured,
            "chain_tail": tail_state,
            "violation_count": len(violations),
            "violations_sample": violations[:5],
        }

    if chain_state == "unchained":
        return {
            "status": STATUS_FINDING if configured else STATUS_OK,
            "chain_state": chain_state,
            "chain_receipts_configured": configured,
            "reason": (
                "VNX_HASH_CHAIN_REQUIRED is configured on but the ledger carries no prev_hash "
                "entries — chaining is not actually active on this ledger"
                if configured else
                "no entry carries prev_hash; integrity cannot be verified from this ledger "
                "alone. Not a defect while VNX_HASH_CHAIN_REQUIRED stays fleet-default off — "
                "absence of evidence is not evidence of absence, so this is its own class, "
                "never folded into 'ok'"
            ),
        }

    # "verified" / "verified-segmented"
    return {
        "status": STATUS_OK,
        "chain_state": chain_state,
        "chain_receipts_configured": configured,
    }


def check_migration_staleness(
    state_dir: Path,
    *,
    migrations_dir: Optional[Path] = None,
    runners_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Compare runtime_coordination.db's PRAGMA user_version against the highest
    auto-applicable migration under schemas/migrations/ (OI-1169): one with a
    paired runner or in auto_apply.PURE_SQL_MIGRATIONS.

    A store with no runtime_coordination.db yet has no schema state to be stale
    against — reported STATUS_OK (nothing to check), not SKIPPED_UNVERIFIED
    (as check_open_outcomes is for a ledger without receipts). A DB that
    exists but cannot be opened/read, or a migrations directory that yields no
    auto-applicable migration at all, IS unmeasurable.
    """
    db_path = state_dir / RUNTIME_DB_NAME
    mig_dir = migrations_dir or _AUTO_APPLY_MIGRATIONS_DIR
    run_dir = runners_dir or _AUTO_APPLY_RUNNERS_DIR

    if not db_path.exists():
        return {
            "status": STATUS_OK,
            "db_path": str(db_path),
            "db_exists": False,
            "reason": "no runtime_coordination.db yet — nothing to be stale against",
        }

    try:
        highest_available = highest_auto_applicable_migration(mig_dir, run_dir)
    except OSError as exc:
        return {"status": SKIPPED_UNVERIFIED, "reason": f"could not read migrations dir {mig_dir}: {exc}"}

    if highest_available is None:
        return {
            "status": SKIPPED_UNVERIFIED,
            "reason": f"no auto-applicable migration found under {mig_dir} — cannot determine staleness",
        }

    try:
        conn = sqlite3.connect(str(db_path))
        try:
            current_version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"status": SKIPPED_UNVERIFIED, "reason": f"could not read {db_path}: {exc}"}

    behind = highest_available - current_version
    result: Dict[str, Any] = {
        "status": STATUS_FINDING if behind > 0 else STATUS_OK,
        "db_path": str(db_path),
        "db_exists": True,
        "current_user_version": current_version,
        "highest_available_migration": highest_available,
        "versions_behind": max(behind, 0),
    }
    if behind > 0:
        result["reason"] = (
            f"store is at user_version={current_version}, highest available "
            f"auto-applicable migration is {highest_available:04d} — {behind} "
            "migration(s) behind. Run `vnx migrate` to catch it up."
        )
    return result


def compute_health(
    data_dir: Path,
    state_dir: Path,
    *,
    open_outcome_stale_hours: float = DEFAULT_OPEN_OUTCOME_STALE_HOURS,
    activation_commit: Optional[str] = None,
    repo: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Run the four checks read-only, plus the lifecycle count beside them.

    The count is NOT folded into ``overall_status``/``exit_code`` (K-9, plan
    revisie 2 gap 7): ``activation_commit`` narrows its cohort, ``repo`` is the
    checkout its provenance is read against. Pure function: no writes.
    """
    checks = {
        "receipt_coverage": check_receipt_coverage(state_dir),
        "open_outcomes": check_open_outcomes(state_dir, stale_hours=open_outcome_stale_hours),
        "chain_status": check_chain_status(state_dir),
        "migration_staleness": check_migration_staleness(state_dir),
    }

    statuses = {c["status"] for c in checks.values()}
    if SKIPPED_UNVERIFIED in statuses:
        overall = SKIPPED_UNVERIFIED
    elif STATUS_FINDING in statuses:
        overall = STATUS_FINDING
    else:
        overall = STATUS_OK

    exit_code = {STATUS_OK: EXIT_OK, STATUS_FINDING: EXIT_FINDINGS, SKIPPED_UNVERIFIED: EXIT_UNMEASURABLE}[overall]

    return {
        "component": COMPONENT_NAME,
        "data_dir": str(data_dir),
        "state_dir": str(state_dir),
        "overall_status": overall,
        "exit_code": exit_code,
        "open_outcome_stale_hours_threshold": open_outcome_stale_hours,
        "checks": checks,
        # Deliberately outside the fold above: this count never moves the exit code.
        "lifecycle_count": compute_lifecycle_count(
            state_dir, activation_commit=activation_commit, repo=repo),
    }


def write_health_surface(data_dir: Path, result: Dict[str, Any]) -> Path:
    """Atomically persist ``result`` as the ledger_health beacon.

    Reuses ``health_beacon.HealthBeacon`` — the same fcntl-locked
    tmp-write-then-``os.replace`` primitive every other component beacon
    under ``<data_dir>/health/`` already uses (t0_state_builder.json,
    plan-gate-panel.json, ...), so a reader gets the same all-or-nothing
    guarantee for this beacon it gets for any other.
    """
    from health_beacon import HealthBeacon

    beacon = HealthBeacon(
        data_dir, COMPONENT_NAME, expected_interval_seconds=BEACON_EXPECTED_INTERVAL_SECONDS
    )
    status = "ok" if result["overall_status"] == STATUS_OK else "fail"
    beacon.heartbeat_strict(status=status, details=result)
    return beacon.path


def write_count_beacon(data_dir: Path, result: Dict[str, Any]) -> Path:
    """Persist the count as its own beacon: ``health/lifecycle_count.json`` (K-9 rule 5).

    Same ``HealthBeacon`` primitive as the health surface, counts plus timestamp,
    so the SessionStart briefing never recounts. Green only for a measured, clean
    count; a defect or a gap is a fail, never a silent pass.
    """
    from health_beacon import HealthBeacon

    count = result.get("lifecycle_count") or {}
    clean = count.get("status") == "measured" and not (count.get("counts") or {}).get("total")
    beacon = HealthBeacon(
        data_dir, LIFECYCLE_COUNT_COMPONENT, expected_interval_seconds=BEACON_EXPECTED_INTERVAL_SECONDS
    )
    beacon.heartbeat_strict(status="ok" if clean else "fail", details={
        **count, "counted_at": count.get("evaluated_at"),
        "health_status": result.get("overall_status"),
        "health_exit_code": result.get("exit_code")})
    return beacon.path


def read_health_surface(data_dir: Path) -> Optional[Dict[str, Any]]:
    """Read a previously-written ledger_health beacon. None if absent/unreadable.

    Consumed by ``vnx doctor`` (delegation seam — see ``vnx_cli/commands/
    doctor.py``'s ``_check_ledger_health``) so the doctor check never
    duplicates this module's threshold logic.
    """
    path = Path(data_dir) / "health" / f"{COMPONENT_NAME}.json"
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _resolve_default_dirs() -> Tuple[Path, Path]:
    """Ambient resolution via the canonical resolver — never a hardcoded
    ``.vnx-data/`` path (project CLAUDE.md)."""
    lib_dir = str(SCRIPT_DIR / "lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    from vnx_paths import resolve_paths

    paths = resolve_paths()
    return Path(paths["VNX_DATA_DIR"]), Path(paths["VNX_STATE_DIR"])


def _format_human(result: Dict[str, Any]) -> str:
    lines = [f"ledger_health: {result['overall_status']} (exit {result['exit_code']})"]
    if result.get("lifecycle_count"): lines.append(f"  {briefing_line(result['lifecycle_count'])}")
    for name, check in result["checks"].items():
        status = check["status"]
        reason = check.get("reason") or ""
        lines.append(f"  {name}: {status}" + (f" — {reason}" if reason else ""))
        if name == "receipt_coverage" and check.get("missing_receipt_count"):
            for did in check["missing_receipt_dispatch_ids"]:
                lines.append(f"    - {did}")
        if name == "receipt_coverage":
            for gap in check.get("acknowledged_gaps") or []:
                lines.append(
                    f"    ~ {gap['dispatch_id']} (acknowledged by {gap.get('actor')}): {gap['reason']}"
                )
            for did in check.get("acknowledged_not_missing_dispatch_ids") or []:
                lines.append(f"    ? {did} (acknowledged, but no longer a gap)")
    return "\n".join(lines)


def acknowledge_gap(state_dir: Path, dispatch_id: str, reason: str, actor: str) -> Dict[str, Any]:
    """Append one acknowledgement to ``<state_dir>/ledger_coverage_acknowledged.ndjson``.

    Uses ``state_writer.append_locked`` — the repo's flock + fsync NDJSON
    append, the same one the register and receipt writers go through — so two
    concurrent acknowledgements never interleave and a returned record is on
    disk. Refuses (``ValueError``) a blank id or a blank/whitespace-only
    reason: an acknowledgement without a reason is a silenced alarm.
    """
    dispatch_id = (dispatch_id or "").strip()
    reason = (reason or "").strip()
    if not dispatch_id:
        raise ValueError("--dispatch-id must not be empty")
    if not reason:
        raise ValueError(
            "--reason must not be empty or whitespace: an acknowledgement without a reason "
            "is a silenced alarm"
        )
    from state_writer import append_locked

    record = {
        "dispatch_id": dispatch_id,
        "reason": reason,
        "acknowledged_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "actor": actor,
    }
    append_locked(state_dir / ACKNOWLEDGED_NAME, record)
    return record


def _run_acknowledge(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir) if args.state_dir else _resolve_default_dirs()[1]
    if not state_dir.is_dir():
        # A mistyped --state-dir must not silently create a directory nobody reads:
        # the acknowledgement would cover nothing and stay invisible.
        print(f"ledger_health acknowledge: state dir not found: {state_dir}", file=sys.stderr)
        return EXIT_ACK_REFUSED

    actor = args.actor or DEFAULT_ACKNOWLEDGE_ACTOR
    try:
        record = acknowledge_gap(state_dir, args.dispatch_id, args.reason, actor)
    except ValueError as exc:
        print(f"ledger_health acknowledge: {exc}", file=sys.stderr)
        return EXIT_ACK_REFUSED
    except OSError as exc:
        print(f"ledger_health acknowledge: could not write {state_dir / ACKNOWLEDGED_NAME}: {exc}", file=sys.stderr)
        return EXIT_ACK_FAILED

    print(f"acknowledged {record['dispatch_id']} ({record['actor']}): {record['reason']}")
    return EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reconcile dispatch_register.ndjson against t0_receipts.ndjson "
                     "(coverage, open outcomes without a T0 decision, chain status, migration staleness). "
                     "Read-only on state. The `acknowledge` subcommand records a gap that has "
                     "been investigated and explained.",
    )
    parser.add_argument("--data-dir", default=None, help="override VNX_DATA_DIR (default: ambient resolution)")
    parser.add_argument("--state-dir", default=None, help="override VNX_STATE_DIR (default: ambient resolution)")
    parser.add_argument(
        "--open-outcome-stale-hours", type=float, default=DEFAULT_OPEN_OUTCOME_STALE_HOURS,
        help="an open outcome older than this (since its latest receipt) is a finding "
             f"(default: {DEFAULT_OPEN_OUTCOME_STALE_HOURS})",
    )
    parser.add_argument(
        "--activation-commit", default=None,
        help="cohort boundary: count only v3 lines whose writer_sha descends from this commit",
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument(
        "--no-write", action="store_true",
        help="do not write the health/ledger_health.json beacon (measure + print only)",
    )
    subparsers = parser.add_subparsers(dest="command")
    ack = subparsers.add_parser(
        "acknowledge",
        help="record an investigated, explained receipt-coverage gap (append-only, with a reason)",
        description=f"Append {{dispatch_id, reason, acknowledged_at, actor}} to <state_dir>/{ACKNOWLEDGED_NAME}. "
                     "receipt_coverage then stops counting that id as a finding but keeps reporting it, "
                     "with its reason. Writes nothing to the register or the receipts ledger.",
    )
    ack.add_argument("--dispatch-id", required=True, help="the dispatch_id whose missing receipt is explained")
    ack.add_argument("--reason", required=True, help="why the gap is understood (must not be blank)")
    ack.add_argument(
        "--actor", default=None,
        help=f"who acknowledges (default: '{DEFAULT_ACKNOWLEDGE_ACTOR}')",
    )
    # SUPPRESS: a --state-dir given BEFORE the subcommand must survive the subparser's own default.
    ack.add_argument(
        "--state-dir", default=argparse.SUPPRESS,
        help="override VNX_STATE_DIR (default: ambient resolution)",
    )
    args = parser.parse_args(argv)

    if args.command == "acknowledge":
        return _run_acknowledge(args)

    # OI-1942: a VNX_PROJECT_ID that is set but not a project id (the measured
    # literal `${VNX_PROJECT_ID}` from an unsubstituted plist) must never fall
    # through to the ambient resolver, which would measure whichever store the cwd
    # marker names and write that store's beacon on behalf of a broken job.
    raw_project_id = os.environ.get("VNX_PROJECT_ID")
    if raw_project_id is not None and raw_project_id.strip() and not PROJECT_ID_RE.match(raw_project_id.strip()):
        print(
            f"ledger_health: VNX_PROJECT_ID={raw_project_id!r} is not a project id "
            f"(expected {PROJECT_ID_RE.pattern}); the launchd plist was installed with an "
            "unsubstituted placeholder. Reinstall: bash scripts/launchd/reload_plist.sh "
            "com.vnx.ledger-health <project-id>. No beacon written.",
            file=sys.stderr,
        )
        return EXIT_UNMEASURABLE

    default_data_dir, default_state_dir = (None, None)
    if args.data_dir is None or args.state_dir is None:
        default_data_dir, default_state_dir = _resolve_default_dirs()

    data_dir = Path(args.data_dir) if args.data_dir else default_data_dir
    state_dir = Path(args.state_dir) if args.state_dir else default_state_dir

    result = compute_health(
        data_dir, state_dir, open_outcome_stale_hours=args.open_outcome_stale_hours,
        activation_commit=args.activation_commit)

    if not args.no_write:
        write_health_surface(data_dir, result)
        write_count_beacon(data_dir, result)

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_human(result))

    return result["exit_code"]


if __name__ == "__main__":
    from job_exit import argv_has_flag, run_job

    # `acknowledge` has its own meanings for exits 1 and 2, and `--json` keeps stdout parseable.
    _args = sys.argv[1:]
    raise SystemExit(run_job(
        "ledger_health", main, {0: "ok", 1: "finding", 2: "unmeasurable"},
        closing_line=not (argv_has_flag(_args, "--json") or "acknowledge" in _args),
    ))
