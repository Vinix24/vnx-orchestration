#!/usr/bin/env python3
"""One-time intelligence backfill from historical governance data.

Reads t0_receipts.ndjson and receipts/processed/*.json to populate
the quality_intelligence.db tables (success_patterns, antipatterns,
dispatch_metadata) that were empty after the initial schema creation.

Safe to re-run — uses upsert logic from intelligence_persist.py.

Usage:
    python3 scripts/intelligence_backfill.py
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# Resolve paths
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR / "lib"))  # in front of scripts/, which holds daily_metrics.py

from governance_signal_extractor import collect_governance_signals
from identity_block import horizon_track
from ledger_dispatch_ends import (
    OUTCOME_EVENT_TYPES,
    dispatch_outcome_line,
    group_by_dispatch,
    line_outcome,
)
from intelligence_persist import persist_signals_to_db

STATE_DIR = PROJECT_ROOT / ".vnx-data" / "state"
DB_PATH = STATE_DIR / "quality_intelligence.db"
RECEIPTS_NDJSON = STATE_DIR / "t0_receipts.ndjson"
PROCESSED_DIR = PROJECT_ROOT / ".vnx-data" / "receipts" / "processed"


def _gate_record(receipt: dict, gate: str, status: str, reason_fields=("error", "reason")) -> dict:
    return {
        "gate_id": gate,
        "status": status,
        "feature_id": receipt.get("feature_id", ""),
        "pr_id": receipt.get("pr", receipt.get("pr_id", "")),
        "dispatch_id": receipt.get("dispatch_id", ""),
        "reason": next((receipt[k] for k in reason_fields if k in receipt), ""),
    }


def _gate_event_result(receipt: dict) -> dict | None:
    """A gate event's own verdict; these are not dispatch ends."""
    gate = receipt.get("gate") or receipt.get("gate_id", "")
    event_type = receipt.get("event_type", "")
    if event_type == "review_gate_result":
        status = {"pass": "pass", "passed": "pass", "success": "pass", "approve": "pass",
                  "fail": "fail", "failed": "fail"}.get(str(receipt.get("status", "")))
        reason_fields = ("error", "reason", "summary")
    else:
        status = {"task_success": "pass", "gate_pass": "pass",
                  "gate_fail": "fail", "gate_failure": "fail"}.get(event_type)
        reason_fields = ("error", "reason")
    return _gate_record(receipt, gate, status, reason_fields) if gate and status else None


def _dispatch_gate_results(records: list[dict]) -> list[dict]:
    """At most one result per dispatch, from the line that speaks for it.

    Only a success is ``pass`` and only a failure ``fail``. A ``dispatch_finished``
    names no gate, so the gate comes from another line of the same dispatch.
    """
    results: list[dict] = []
    for (project, did), lines in group_by_dispatch(records).items():
        end = dispatch_outcome_line(lines, project, did)
        status = {"success": "pass", "failure": "fail"}.get(line_outcome(end)) if end else None
        gates = [r.get("gate") or r.get("gate_id") for r in [*lines, end or {}]
                 if r.get("event_type") in OUTCOME_EVENT_TYPES | {"dispatch_governed"}]
        gate = next((g for g in reversed(gates) if g), "")
        if status and gate:
            results.append(_gate_record(end, gate, status))
    # A line without a dispatch id cannot be tied to a dispatch: it counts alone.
    for r in records:
        if str(r.get("dispatch_id") or "").strip() or r.get("event_type") not in OUTCOME_EVENT_TYPES:
            continue
        gate = r.get("gate") or r.get("gate_id", "")
        status = {"success": "pass", "failure": "fail"}.get(line_outcome(r))
        if gate and status:
            results.append(_gate_record(r, gate, status))
    return results


def load_gate_results() -> list[dict]:
    """Extract gate result records from t0_receipts.ndjson.

    A missing ledger is warned about, an unreadable one raises.
    """
    if not RECEIPTS_NDJSON.exists():
        print(f"WARNING: no receipt ledger at {RECEIPTS_NDJSON}", file=sys.stderr)
        return []

    records: list[dict] = []
    skipped = 0
    with open(RECEIPTS_NDJSON, encoding="utf-8") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            try:
                receipt = json.loads(raw)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if isinstance(receipt, dict):
                records.append(receipt)
            else:
                skipped += 1
    if skipped:
        print(f"WARNING: skipped {skipped} unparseable line(s) in {RECEIPTS_NDJSON}", file=sys.stderr)

    events = [result for result in map(_gate_event_result, records) if result]
    return events + _dispatch_gate_results(records)


def load_queue_anomalies() -> list[dict]:
    """Extract queue anomaly records from t0_receipts.ndjson."""
    anomalies: list[dict] = []
    if not RECEIPTS_NDJSON.exists():
        return anomalies

    anomaly_types = frozenset({
        "delivery_failure", "reconcile_error", "ack_timeout",
        "dead_letter", "queue_stall", "task_timeout",
    })

    with open(RECEIPTS_NDJSON, encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                receipt = json.loads(raw)
            except json.JSONDecodeError:
                continue
            et = receipt.get("event_type", "")
            if et in anomaly_types:
                # Remap task_timeout → ack_timeout so the extractor recognizes it
                if et == "task_timeout":
                    receipt = dict(receipt)
                    receipt["event_type"] = "ack_timeout"
                    receipt["reason"] = receipt.get("recommendation", receipt.get("reason", "heartbeat ack timeout"))
                anomalies.append(receipt)

    return anomalies


def backfill_dispatch_metadata() -> int:
    """Populate dispatch_metadata from receipts/processed/*.json."""
    if not PROCESSED_DIR.exists() or not DB_PATH.exists():
        return 0

    # Fail-closed tenant resolve (ADR-007 amendment clause 2: QI-write-tier
    # writers MUST use resolve_stamp_project_id, never a silent 'vnx-dev'
    # fallback). Refuse the whole backfill if the owning tenant is unresolvable
    # rather than stamp a contaminating default. Stamped on every INSERT (the
    # column is NOT NULL with no default) and used to project-scope the UPDATE.
    from project_scope import resolve_stamp_project_id, TenantUnresolved  # noqa: PLC0415
    try:
        project_id = resolve_stamp_project_id(db_path=DB_PATH)
    except TenantUnresolved as exc:
        print(
            f"ERROR: tenant_stamp_skip intelligence_backfill db_path={DB_PATH} "
            f"reason={exc} — refusing to backfill under a guessed default",
            file=sys.stderr,
        )
        return 0

    conn = sqlite3.connect(str(DB_PATH))
    now = datetime.now(timezone.utc).isoformat()
    inserted = 0

    try:
        for receipt_file in sorted(PROCESSED_DIR.glob("*.json")):
            try:
                receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue

            dispatch_id = receipt.get("dispatch_id", "")
            if not dispatch_id or dispatch_id == "unknown":
                continue

            terminal = receipt.get("terminal", "")
            track = horizon_track(receipt)
            gate = receipt.get("gate", "")
            status = receipt.get("status", "")
            timestamp = receipt.get("timestamp", now)
            title = receipt.get("title", "")

            outcome = None
            if status in ("success", "pass", "passed"):
                outcome = "success"
            elif status in ("fail", "failed", "failure"):
                outcome = "failure"

            existing = conn.execute(
                "SELECT id FROM dispatch_metadata WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()

            if existing:
                if outcome:
                    conn.execute(
                        "UPDATE dispatch_metadata SET outcome_status = COALESCE(outcome_status, ?), "
                        "completed_at = COALESCE(completed_at, ?) "
                        "WHERE dispatch_id = ? AND project_id = ?",
                        (outcome, timestamp, dispatch_id, project_id),
                    )
                continue

            conn.execute(
                "INSERT INTO dispatch_metadata "
                "(dispatch_id, terminal, track, gate, dispatched_at, completed_at, outcome_status, project_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (dispatch_id, terminal, track, gate, timestamp,
                 timestamp if outcome else None, outcome, project_id),
            )
            inserted += 1

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return inserted


def verify_counts() -> dict[str, int]:
    """Return row counts for the three target tables."""
    conn = sqlite3.connect(str(DB_PATH))
    counts = {}
    for table in ("success_patterns", "antipatterns", "dispatch_metadata"):
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        counts[table] = row[0] if row else 0
    conn.close()
    return counts


def main() -> None:
    print("=" * 60)
    print("VNX Intelligence Backfill")
    print("=" * 60)

    if not DB_PATH.exists():
        print(f"ERROR: DB not found at {DB_PATH}")
        sys.exit(1)

    # Step 1: Extract signals from t0_receipts.ndjson
    print("\n[1/4] Loading gate results and queue anomalies from t0_receipts.ndjson...")
    gate_results = load_gate_results()
    queue_anomalies = load_queue_anomalies()
    print(f"      Gate results: {len(gate_results)}")
    print(f"      Queue anomalies: {len(queue_anomalies)}")

    # Step 2: Collect governance signals and persist
    print("\n[2/4] Collecting governance signals and persisting to DB...")
    signals = collect_governance_signals(
        gate_results=gate_results or None,
        queue_anomalies=queue_anomalies or None,
        normalize_families=False,  # Keep raw signals so persist can classify them
        max_signals=500,  # Higher limit for backfill
    )
    print(f"      Signals extracted: {len(signals)}")

    if signals:
        result = persist_signals_to_db(signals, DB_PATH)
        print(f"      Patterns upserted: {result['patterns_upserted']}")
        print(f"      Antipatterns upserted: {result['antipatterns_upserted']}")
        print(f"      Metadata updated: {result['metadata_updated']}")
    else:
        print("      No signals extracted — check t0_receipts.ndjson content")

    # Step 3: Backfill dispatch_metadata from processed receipts
    print("\n[3/4] Backfilling dispatch_metadata from receipts/processed/...")
    dispatch_count = backfill_dispatch_metadata()
    print(f"      Dispatch records inserted: {dispatch_count}")

    # Step 4: Verify
    print("\n[4/4] Verification:")
    counts = verify_counts()
    all_ok = True
    for table, count in counts.items():
        status = "OK" if count > 0 else "EMPTY"
        if count == 0:
            all_ok = False
        print(f"      {table}: {count} rows [{status}]")

    print("\n" + "=" * 60)
    if all_ok:
        print("Backfill complete — all tables populated.")
    else:
        print("WARNING: Some tables are still empty. Check data sources.")
    print("=" * 60)


if __name__ == "__main__":
    main()
