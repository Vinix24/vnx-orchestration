"""OI-3200 / OI-3180: one read for the track facts, and the P3 rule at the effective scope."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path, PurePosixPath

import pytest

_LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import plan_gate_enforcement as pge  # noqa: E402
import dispatch_cli  # noqa: E402
from dispatch_spec import DispatchPath, DispatchSpec  # noqa: E402

PROJECT = "vnx-dev"


def _db(tmp_path: Path, *, scope: "str | None", open_plan: bool = False) -> Path:
    db = tmp_path / "runtime_coordination.db"
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE tracks (track_id TEXT, project_id TEXT, phase TEXT, metadata_json TEXT)")
    conn.execute(
        "CREATE TABLE track_open_items (track_id TEXT, project_id TEXT, oi_id TEXT, "
        "link_type TEXT, resolved_at TEXT)"
    )
    meta = json.dumps({"plan_scope": scope} if scope else {})
    conn.execute("INSERT INTO tracks VALUES ('t1', ?, 'build', ?)", (PROJECT, meta))
    if open_plan:
        conn.execute("INSERT INTO track_open_items VALUES ('t1', ?, ?, 'blocks', NULL)",
                     (PROJECT, pge.plan_blocker_oi("t1")))
    conn.commit()
    conn.close()
    return db


def _spec(path: str) -> DispatchSpec:
    return DispatchSpec(
        schema_version=1, project_id=PROJECT, dispatch_id="d1", staging_id="s1",
        instruction_file=Path("/fake"), role="backend-developer", target_slot="T1",
        gate="codex_gate", dispatch_paths=(DispatchPath(path=PurePosixPath(path)),), track_id="t1",
    )


def test_state_and_row_come_from_one_snapshot(tmp_path, monkeypatch):
    """A resolved OI-PLAN row written after the state read must not turn PASSED into RESOLVED."""
    db = _db(tmp_path, scope="architecture")
    real_has_table = pge._has_table
    fired = []

    def has_table_then_row_appears(conn, name):
        found = real_has_table(conn, name)
        if not fired:
            fired.append(True)
            w = sqlite3.connect(str(db))
            w.execute("INSERT INTO track_open_items VALUES ('t1', ?, ?, 'blocks', '2026-12-01T00:00:00Z')",
                      (PROJECT, pge.plan_blocker_oi("t1")))
            w.commit()
            w.close()
        return found

    monkeypatch.setattr(pge, "_has_table", has_table_then_row_appears)
    facts = pge.track_plan_facts(db, "t1", PROJECT)
    assert facts.blocker == pge.BLOCKER_NONE
    assert pge.track_rule_code(facts) == pge.BLOCKER_MISSING


def test_plan_gate_state_still_public_and_counted(tmp_path):
    db = _db(tmp_path, scope="architecture", open_plan=True)
    assert pge.plan_gate_state(db, "t1", PROJECT) == pge.UNRESOLVED


def test_missing_db_raises(tmp_path):
    with pytest.raises(sqlite3.Error):
        pge.track_plan_facts(tmp_path / "nope.db", "t1", PROJECT)


def test_light_track_open_plan_architecture_spec_is_unresolved(tmp_path):
    db = _db(tmp_path, scope="light", open_plan=True)
    verdict = dispatch_cli._linked_plan_gate_verdict(
        _spec("scripts/lib/plan_gate_enforcement.py"), "t1", db, "required", [])
    assert verdict is not None and verdict.code == "plan-gate-unresolved"


def test_light_track_without_plan_and_light_spec_has_no_code(tmp_path):
    db = _db(tmp_path, scope="light")
    verdict = dispatch_cli._linked_plan_gate_verdict(
        _spec("docs/readme-note.md"), "t1", db, "required", [])
    assert verdict is None
