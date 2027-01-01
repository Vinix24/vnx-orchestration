"""The inserts of a plan on the caller's connection; the old functions write what they wrote (ADR-131 O7)."""
from __future__ import annotations

import argparse
import importlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(_ROOT / "scripts" / "lib"), str(_ROOT / "scripts")]

import actor_class
import plan_scope
import planning_cli
import tracks
from fixtures.live_store_fixture import build_live_store

NOW, PID, ARCH = "2027-01-01T00:00:00.000000Z", "p1", '{"plan_scope": "architecture"}'
TRACK_B = dict(track_id="b", project_id=PID, title="B", goal_state="goal b")
TRACK_A = dict(TRACK_B, track_id="a", title="A", goal_state="goal a", horizon="now", metadata_json=ARCH)
EDGE = dict(from_track_id="b", from_project_id=PID, to_track_id="a", to_project_id=PID, kind="hard",
            derivation_source="manual")
DELIVERABLE = dict(dispatch_id="dlv-1", project_id=PID, track_id="a", now=NOW,
                   metadata={"title": "t", "deliverable": True, "output_kind": "pr"})


@pytest.fixture()
def store(tmp_path, monkeypatch):
    build_live_store(tmp_path / "state")
    for module in (tracks, planning_cli):
        monkeypatch.setattr(module, "_now_utc", lambda: NOW)
    monkeypatch.setattr(actor_class, "derive", lambda: "operator")
    return tmp_path / "state"


def _dump(store):
    """Every column with a value, but for the random event id and the store's own ``linked_at``."""
    with tracks._get_conn(store) as conn:
        return {t: [{k: v for k, v in dict(r).items() if v is not None and k not in ("event_id", "linked_at")}
                    for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in ROWS}


def _ledger(store):
    path = store.parent / "events" / "track_events.ndjson"
    lines = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [(e["event_type"], e["track_id"], e["project_id"], e["actor"], e["details"]) for e in lines]


def _insert(name):
    """The insert by name; on the old code an assertion fails here, not an import."""
    home = {"insert_plan_blocker": "plan_scope", "insert_proposed": "deliverable_rows"}.get(name, "tracks")
    assert f"def {name}(" in "".join(p.read_text() for p in (_ROOT / "scripts/lib").glob(f"{home}.py")), name
    return getattr(importlib.import_module(home), name)


def _old_add(store):
    return planning_cli.cmd_deliverable_add(argparse.Namespace(
        state_dir=str(store), project_id=PID, objective="a", output_kind="pr", title="t", dispatch_id="dlv-1"))


_TRACK = {"phase": "queued", "next_up": 0, "sort_order": 0, "requires_operator_promotion": 1,
          "track_type": "coding", "created_at": NOW, "phase_changed_at": NOW}
ROWS = {
    "tracks": [{**_TRACK, **TRACK_A, "metadata_json": ARCH[:-1] + ', "plan_scope_rule": "set at creation"}'},
               {**_TRACK, **TRACK_B, "metadata_json": "{}"}],
    "track_dependencies": [{**EDGE, "confidence": 1.0, "derived_at": NOW}],
    "track_open_items": [
        dict(track_id="a", project_id=PID, oi_id="OI-PLAN-a", link_type="blocks", link_source="manual")],
    "dispatches": [dict(
        id=1, dispatch_id="dlv-1", project_id=PID, state="proposed", track="a", priority="P2", attempt_count=0,
        created_at=NOW, updated_at=NOW, metadata_json='{"title": "t", "deliverable": true}', output_kind="pr",
        output_ref="pr:dlv-1")],
    "coordination_events": [dict(
        id=1, event_type="deliverable_created", entity_type="dispatch", entity_id="dlv-1", to_state="proposed",
        actor="operator", reason="deliverable add: 't'", occurred_at=NOW, project_id=PID,
        metadata_json='{"project_id": "p1", "delivery_id": "dlv-1", "actor_class": "operator"}')],
}
EVENTS = [
    ("track_created", "a", PID, "system", {"title": "A"}),
    ("track_plan_scope_set", "a", PID, "system", {
        "old": "none", "new": "architecture", "rule": "create_track", "reason": "set at creation by create_track"}),
    ("track_created", "b", PID, "system", {"title": "B"}),
    ("track_dep_added", "b", PID, "system", {"to_track": "a", "to_project": PID, "kind": "hard"})]


def test_the_old_functions_write_the_same_rows_events_and_answers(store):
    for fields, row in zip((TRACK_A, TRACK_B), ROWS["tracks"]):
        assert {k: v for k, v in tracks.create_track(store, **fields).items() if v is not None} == row
    assert tracks.add_dependency(store, **EDGE) is None
    assert _old_add(store) == 0 and plan_scope.seed_plan_blocker(store, "a", PID) is True
    written = _dump(store)
    assert written["tracks"][0].pop("derived_status") == "blocked"  # the reconcile after the commit
    assert written == ROWS and _ledger(store) == EVENTS


@pytest.mark.parametrize("commit", [True, False])
def test_all_four_stand_or_fall_with_the_caller_also_after_a_refusal(store, commit):
    empty, sink, conn = _dump(store), [], tracks._get_conn(store)
    conn.execute("BEGIN IMMEDIATE")
    for fields in (TRACK_A, TRACK_B):
        assert _insert("insert_track")(conn, event_sink=sink, **fields) is None
    with pytest.raises(tracks.TrackNotFoundError):
        _insert("insert_dependency")(conn, event_sink=sink, **{**EDGE, "to_track_id": "gone"})
    assert conn.in_transaction and sink == EVENTS[:3]  # the first two stand, and are still the caller's
    _insert("insert_dependency")(conn, event_sink=sink, **EDGE)
    assert _insert("insert_plan_blocker")(conn, track_id="a", project_id=PID) is True
    _insert("insert_proposed")(conn, **DELIVERABLE)
    assert conn.in_transaction and _dump(store) == empty  # another connection sees nothing yet
    conn.commit() if commit else conn.rollback()
    assert _dump(store) == (ROWS if commit else empty)
    assert sink == EVENTS and _ledger(store) == []


@pytest.mark.parametrize("old, new, fields, error", [
    *(("create_track", "insert_track", {**TRACK_B, **bad}, error) for bad, error in (
        ({"phase": "x"}, tracks.InvalidPhaseError), ({"horizon": "x"}, tracks.InvalidHorizonError),
        ({"metadata_json": '{"plan_scope": "x"}'}, ValueError))),
    *(("add_dependency", "insert_dependency", {**EDGE, **bad}, error) for bad, error in (
        ({"kind": "x"}, ValueError), ({"derivation_source": "x"}, ValueError), ({}, tracks.TrackNotFoundError)))])
def test_both_roads_refuse_with_one_error_and_no_event(store, old, new, fields, error):
    sink, conn = [], tracks._get_conn(store)
    with pytest.raises(error) as by_old:
        getattr(tracks, old)(store, **fields)
    with pytest.raises(error) as by_new:
        _insert(new)(conn, event_sink=sink, **fields)
    assert repr(by_old.value) == repr(by_new.value)
    assert sink == _ledger(store) == [] and not conn.in_transaction


def test_an_id_that_exists_is_refused_and_the_track_event_came_first(store, capsys):
    conn = tracks._get_conn(store)
    with pytest.raises(tracks.TrackNotFoundError):
        _insert("insert_proposed")(conn, **DELIVERABLE)
    assert _old_add(store) == 1 and "Objective not found" in capsys.readouterr().err
    tracks.create_track(store, **TRACK_A)
    assert _old_add(store) == 0
    before = _dump(store)
    for again in (lambda: _old_add(store), lambda: _insert("insert_proposed")(conn, **DELIVERABLE),
                  lambda: tracks.create_track(store, **TRACK_A)):
        with pytest.raises(sqlite3.IntegrityError):
            again()
        conn.rollback()
    assert _dump(store) == before and _ledger(store) == EVENTS[:2] * 2  # the event is on disk before the row


def test_a_store_from_before_the_columns(store):
    with tracks._get_conn(store) as conn:
        conn.executescript("DROP VIEW deliverables; DROP INDEX idx_tracks_horizon;"
                           "DROP INDEX idx_track_oi_active_blockers;")
        for column in ("tracks DROP COLUMN horizon", "dispatches DROP COLUMN output_kind",
                       "dispatches DROP COLUMN operator_approved_at", "track_open_items DROP COLUMN resolved_at"):
            conn.execute(f"ALTER TABLE {column}")
    for refused in (lambda: tracks.create_track(store, **TRACK_A),
                    lambda: _insert("insert_track")(tracks._get_conn(store), event_sink=[], **TRACK_A)):
        with pytest.raises(tracks.HorizonColumnMissingError):
            refused()
    assert _ledger(store) == []
    tracks.create_track(store, **{**TRACK_A, "horizon": None})
    assert _old_add(store) == 0 and plan_scope.seed_plan_blocker(store, "a", PID) is False
    written = _dump(store)
    assert not written["track_open_items"]
    for table in ("tracks", "dispatches"):
        assert written[table] == [{k: v for k, v in ROWS[table][0].items() if k not in ("horizon", "output_kind")}]
