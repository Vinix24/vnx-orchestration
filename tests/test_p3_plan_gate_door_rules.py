"""P3 (plan-gate-alleen-voor-architectuur): each door rule blocks in required and warns in advisory
with the same code, on a migrated store (``_bootstrap``). Codes are literals so the old code fails on behaviour."""
from __future__ import annotations

import logging
import sqlite3
import sys
from pathlib import Path, PurePosixPath

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_plan_scope import PID, _bootstrap, _make_track, _plan_rows, _resolve_plan_blocker  # noqa: E402

import dispatch_cli as door  # noqa: E402
from dispatch_spec import DispatchPath, DispatchSpec  # noqa: E402

SEVERITY = {"required": "blocking", "advisory": "warn"}
SCHEMA_PATH = "schemas/migrations/0099_x.sql"
LIGHT_PATH = "docs/core/HORIZON_LIFECYCLE.md"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key in ("VNX_OVERRIDE_PLAN_GATE", "VNX_OVERRIDE_PLAN_GATE_REASON", "VNX_STATE_DIR",
                "VNX_OVERRIDE_PLAN_GATE_ENFORCE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("VNX_REQUIRE_DISPATCH_TRACK", "0")


@pytest.fixture
def sd(tmp_path):
    return _bootstrap(tmp_path / "data" / "state")


def _spec(track_id, paths=(SCHEMA_PATH,)):
    return DispatchSpec(
        schema_version=1, project_id=PID, dispatch_id="d-p3", staging_id="s1",
        instruction_file=Path("/fake"), role="backend-developer", target_slot="T1", gate="codex_gate",
        dispatch_paths=tuple(DispatchPath(PurePosixPath(p)) for p in paths), track_id=track_id,
    )


def _check(sd, track_id, mode, *, waived=None, paths=(SCHEMA_PATH,), monkeypatch):
    monkeypatch.setenv("VNX_PLAN_GATE_ENFORCE", mode)
    return door._check_track_link_verdict(_spec(track_id, paths), state_dir=sd, waived_guarantees=waived)


def _assert(verdict, code, severity):
    assert verdict is not None, f"expected {code}/{severity}, got no verdict"
    assert (verdict.code, verdict.severity) == (code, severity), verdict.message


@pytest.mark.parametrize("mode", ["required", "advisory"])
@pytest.mark.parametrize("stored", ["""'{"plan_scope": "heavy-ish"}'""", "'{not json'"])
def test_rule1_unknown_scope_counts_as_architecture(sd, monkeypatch, mode, stored):
    _make_track(sd, "t", None, seed=True)
    with sqlite3.connect(sd / "runtime_coordination.db") as conn:  # the DAL refuses these at birth
        conn.execute(f"UPDATE tracks SET metadata_json = {stored} WHERE track_id = 't'")
    _assert(_check(sd, "t", mode, monkeypatch=monkeypatch), "plan_gate_scope_unknown", SEVERITY[mode])


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_rule2_missing_blocker_is_seeded_and_refused(sd, monkeypatch, mode):
    _make_track(sd, "t", {"plan_scope": "architecture"})
    assert _plan_rows(sd, "t") == []
    verdict = _check(sd, "t", mode, monkeypatch=monkeypatch)
    _assert(verdict, "plan_gate_blocker_missing", SEVERITY[mode])
    if mode == "required":
        assert _plan_rows(sd, "t") == [("OI-PLAN-t", None)], "the door seeds the blocker"
        assert "seeded" in verdict.message
    else:
        assert _plan_rows(sd, "t") == [], "advisory only reports what required would do"


def test_resolved_gate_record_passes_in_required(sd, monkeypatch):
    _make_track(sd, "t", {"plan_scope": "architecture"}, seed=True)
    _resolve_plan_blocker(sd, "t")
    assert _check(sd, "t", "required", monkeypatch=monkeypatch) is None


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_rule3_unreadable_tracks_db_refuses(tmp_path, monkeypatch, mode):
    verdict = _check(tmp_path / "no-state", "t", mode, monkeypatch=monkeypatch)
    _assert(verdict, "plan_gate_evidence_unreadable", SEVERITY[mode])


@pytest.mark.parametrize("mode", ["required", "advisory"])
@pytest.mark.parametrize("scope", ["architecture", "light"])
def test_rule3_missing_table_refuses_architecture_and_warns_light(sd, monkeypatch, mode, scope):
    _make_track(sd, "t", {"plan_scope": scope})
    with sqlite3.connect(sd / "runtime_coordination.db") as conn:
        conn.execute("DROP TABLE track_open_items")
    severity = SEVERITY[mode] if scope == "architecture" else "warn"
    _assert(_check(sd, "t", mode, paths=(LIGHT_PATH,), monkeypatch=monkeypatch), "plan_gate_evidence_unsupported", severity)


@pytest.mark.parametrize("scope, severity", [("architecture", "blocking"), ("light", "warn")])
def test_rule4_unknown_enforce_value_reads_as_required(sd, monkeypatch, scope, severity):
    _make_track(sd, "t", {"plan_scope": scope})
    verdict = _check(sd, "t", "sometimes", paths=(LIGHT_PATH,), monkeypatch=monkeypatch)
    _assert(verdict, "plan_gate_enforce_unknown", severity)
    assert "sometimes" in verdict.message
    if scope == "architecture":
        assert "plan_gate_blocker_missing" in verdict.message


@pytest.mark.parametrize("scope, severity", [("architecture", "blocking"), ("light", "warn")])
def test_rule4_unreadable_config_reads_as_required_with_a_logged_warning(sd, monkeypatch, caplog, scope, severity):
    import config_runtime

    def unreadable(*_args):
        raise OSError("config store unreadable")

    monkeypatch.setattr(config_runtime, "strict_resolver", lambda: (unreadable, PID))
    _make_track(sd, "t", {"plan_scope": scope})
    with caplog.at_level(logging.WARNING):
        verdict = door._check_track_link_verdict(_spec("t", (LIGHT_PATH,)), state_dir=sd)
    _assert(verdict, "plan_gate_enforce_unknown", severity)
    assert any("plan_gate_enforce_unknown" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_rule5_unlinked_heavy_dispatch_is_refused(sd, monkeypatch, mode):
    verdict = _check(sd, None, mode, monkeypatch=monkeypatch)
    _assert(verdict, "plan_gate_track_unlinked", SEVERITY[mode])
    assert "link it to a track" in verdict.message and SCHEMA_PATH in verdict.message


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_rule5_unlinked_light_dispatch_passes_as_today(sd, monkeypatch, mode):
    _assert(_check(sd, None, mode, paths=(LIGHT_PATH,), monkeypatch=monkeypatch), "track_unlinked", "warn")


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_rule6_override_without_reason_does_not_count(sd, monkeypatch, mode):
    _make_track(sd, "t", {"plan_scope": "architecture"}, seed=True)
    monkeypatch.setenv("VNX_OVERRIDE_PLAN_GATE", "1")
    waived = []
    verdict = _check(sd, "t", mode, waived=waived, monkeypatch=monkeypatch)
    _assert(verdict, "plan_gate_override_no_reason", SEVERITY[mode])
    assert not verdict.override_applied
    assert not any(r["key"] == "VNX_OVERRIDE_PLAN_GATE" for r in waived)


def test_rule6_override_with_reason_passes_and_the_reason_is_waived(sd, monkeypatch):
    _make_track(sd, "t", {"plan_scope": "architecture"}, seed=True)
    monkeypatch.setenv("VNX_OVERRIDE_PLAN_GATE", "1")
    monkeypatch.setenv("VNX_OVERRIDE_PLAN_GATE_REASON", "hotfix for an outage, plan follows")
    waived = []
    verdict = _check(sd, "t", "required", waived=waived, monkeypatch=monkeypatch)
    _assert(verdict, "plan-gate-unresolved", "warn")
    assert verdict.override_applied
    assert dict(feature="plan_gate", key="VNX_OVERRIDE_PLAN_GATE", value="1", source="override",
                reason="plan-gate-unresolved", override_reason="hotfix for an outage, plan follows") in waived


@pytest.mark.parametrize("seed", [True, False])
def test_light_track_is_never_refused(sd, monkeypatch, seed):
    _make_track(sd, "t", {"plan_scope": "light"}, seed=seed)
    assert _check(sd, "t", "required", paths=(LIGHT_PATH,), monkeypatch=monkeypatch) is None


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_light_track_with_open_blocker_and_architecture_dispatch_meets_the_gate(sd, monkeypatch, mode):
    """The dispatch's own paths promote the track (``_door_track_bookkeeping``), so the gate judges architecture."""
    _make_track(sd, "t", {"plan_scope": "light"}, seed=True)
    _assert(_check(sd, "t", mode, monkeypatch=monkeypatch), "plan-gate-unresolved", SEVERITY[mode])


def test_light_track_with_open_blocker_and_light_dispatch_still_passes(sd, monkeypatch):
    _make_track(sd, "t", {"plan_scope": "light"}, seed=True)
    assert _check(sd, "t", "required", paths=(LIGHT_PATH,), monkeypatch=monkeypatch) is None


def test_failed_classification_counts_as_architecture(sd, monkeypatch):
    import plan_scope

    def boom(*a, **k):
        raise RuntimeError("classifier down")

    monkeypatch.setattr(plan_scope, "dispatch_rule", boom)
    _make_track(sd, "t", {"plan_scope": "light"}, seed=True)
    _assert(_check(sd, "t", "required", paths=(LIGHT_PATH,), monkeypatch=monkeypatch),
            "plan-gate-unresolved", "blocking")


def _status(sd, track_id):
    with sqlite3.connect(sd / "runtime_coordination.db") as conn:
        return conn.execute("SELECT * FROM tracks WHERE track_id = ?", (track_id,)).fetchall()


def _project_verdicts(sd, dry_run, monkeypatch):
    monkeypatch.setenv("VNX_PLAN_GATE_ENFORCE", "required")
    return door._project_state_verdicts(_spec("t"), state_dir=sd, dry_run=dry_run, waived_guarantees=[])


def test_dry_run_refuses_but_seeds_and_reconciles_nothing(sd, monkeypatch):
    _make_track(sd, "t", {"plan_scope": "architecture"})
    before = _status(sd, "t")
    verdicts = _project_verdicts(sd, True, monkeypatch)
    plan = [v for v in verdicts if v.code == "plan_gate_blocker_missing"]
    assert plan and plan[0].severity == "blocking"
    assert "preview: OI-PLAN-t would be seeded" in plan[0].message
    assert _plan_rows(sd, "t") == [], "a preview writes no OI-PLAN row"
    assert _status(sd, "t") == before, "a preview does not reconcile the track"


def test_real_fire_still_seeds_the_blocker(sd, monkeypatch):
    _make_track(sd, "t", {"plan_scope": "architecture"})
    verdicts = _project_verdicts(sd, False, monkeypatch)
    assert any(v.code == "plan_gate_blocker_missing" and v.severity == "blocking" for v in verdicts)
    assert _plan_rows(sd, "t") == [("OI-PLAN-t", None)]
