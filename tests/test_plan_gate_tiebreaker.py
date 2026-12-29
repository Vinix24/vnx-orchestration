"""What ``plan_gate_tiebreaker`` still holds after P9: the plan gate's round records
and the helpers the review-cap tiebreaker shares (registry model, no-answer states).

The round state is read back from disk, never taken from a return value.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
_MIGRATIONS = Path(__file__).resolve().parent.parent / "schemas" / "migrations"
for p in (str(_LIB), str(_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import schema_migration  # noqa: E402
import tracks  # noqa: E402
import track_reconciler  # noqa: E402
import planning_cli  # noqa: E402
import plan_gate_panel as pgp  # noqa: E402
import plan_gate_tiebreaker as pgt  # noqa: E402
import review_cap_tiebreaker as cap  # noqa: E402
from ndjson_hash_chain import walk_chain  # noqa: E402


# --------------------------------------------------------------------------
# test helpers (mirror the proven _bootstrap in test_plan_gate_panel.py)
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _stub_reconciler(monkeypatch):
    """Stub ``track_reconciler.reconcile_track`` for the cmd-level tests.

    The minimal ``_bootstrap`` fixture (mirrored from test_plan_gate_panel.py)
    does not run the structural-doctor preflight that adds ``output_ref`` /
    ``output_kind`` to the dispatches table, so the reconciler's deliverable
    rollup raises ``no such column: output_ref``. The reconciler is out of
    scope for the stop-rule tests; ``_resolve_plan_blocker`` writes the
    ``resolution_reason`` via ``unlink_open_item`` BEFORE it calls
    ``reconcile_track``, so stubbing the reconcile call keeps the reason-write
    real while avoiding the schema gap. (This is the same gap the existing
    test_plan_gate_panel.py tests hit on this checkout.)
    """
    monkeypatch.setattr(track_reconciler, "reconcile_track", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_real_lane(monkeypatch):
    """No test in this file may reach a real lane; a test that stubs the lane patches over this."""
    reached: list = []

    def _refuse(*args, **kwargs):
        reached.append(args)
        raise AssertionError("a test reached the real plan-gate lane")

    monkeypatch.setattr(pgp, "_make_default_dispatcher", _refuse)
    yield
    assert not reached, "a test reached the real plan-gate lane: stub run_panel or the lane"


def _bootstrap(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dispatches (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "dispatch_id TEXT NOT NULL, project_id TEXT NOT NULL DEFAULT 'vnx-dev', "
        "state TEXT NOT NULL DEFAULT 'queued', terminal_id TEXT, track TEXT, "
        "priority TEXT DEFAULT 'P2', pr_ref TEXT, gate TEXT, "
        "attempt_count INTEGER NOT NULL DEFAULT 0, bundle_path TEXT, "
        "created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
        "updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
        "expires_after TEXT, metadata_json TEXT DEFAULT '{}', "
        "operator_approved_at TEXT, output_kind TEXT, output_ref TEXT, "
        "UNIQUE(dispatch_id, project_id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS coordination_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "event_id TEXT, event_type TEXT, entity_type TEXT, entity_id TEXT, from_state TEXT, "
        "to_state TEXT, actor TEXT, reason TEXT, metadata_json TEXT, occurred_at TEXT, project_id TEXT)"
    )
    conn.commit()
    for version, filename in [
        (22, "0022_track_layer.sql"),
        (24, "0024_tracks_tenant_scoping.sql"),
        (27, "0027_planning_horizon_and_deliverable_view.sql"),
        (28, "0028_tracks_derived_status.sql"),
        (29, "0029_track_type_discriminator.sql"),
        (30, "0030_track_oi_resolved_at.sql"),
        (33, "0033_track_decision_ref.sql"),
    ]:
        sql = (_MIGRATIONS / filename).read_text(encoding="utf-8")
        schema_migration.apply_script_if_below(conn, version, sql)
        conn.commit()
    conn.close()
    return state_dir


# --------------------------------------------------------------------------
# Punt 7 — round counter persists across restart
# --------------------------------------------------------------------------

def test_round_counter_increments_and_persists_across_restart(tmp_path):
    """The counter increments per round and survives a "restart": write, discard
    the writer object, read the ledger back, believe the file — not the return
    value of the write call."""
    ledger = tmp_path / "plan-gate-seats.ndjson"

    # Round 0: nothing recorded yet.
    assert pgt.read_round_count(ledger, "trk", "p1") == 0

    # A fresh writer records round 1 (simulating a process), then "exits".
    assert pgt.record_round(
        ledger, track_id="trk", project_id="p1", round_number=1, outcome="panel",
    ) is True
    # The writer is gone (no object held); a NEW reader reads the state back.
    assert pgt.read_round_count(ledger, "trk", "p1") == 1

    # A second process records round 2.
    assert pgt.record_round(
        ledger, track_id="trk", project_id="p1", round_number=2, outcome="panel",
    ) is True
    # Third reader, fresh: the counter is 2, read from disk.
    assert pgt.read_round_count(ledger, "trk", "p1") == 2

    # The records are real hash-chained entries in the ledger (not a side file).
    rounds = [
        rec for _ln, rec, _h in walk_chain(ledger)
        if rec.get("type") == pgt.ROUND_RECORD_TYPE
    ]
    assert len(rounds) == 2
    assert {r["round"] for r in rounds} == {1, 2}


def test_round_counter_is_per_track(tmp_path):
    """The counter is per (track, project): a different track reads 0 even with
    another track's rounds recorded."""
    ledger = tmp_path / "plan-gate-seats.ndjson"
    pgt.record_round(ledger, track_id="trk-a", project_id="p1", round_number=1, outcome="panel")
    pgt.record_round(ledger, track_id="trk-a", project_id="p1", round_number=2, outcome="panel")
    assert pgt.read_round_count(ledger, "trk-a", "p1") == 2
    assert pgt.read_round_count(ledger, "trk-b", "p1") == 0


def test_record_round_always_writes_governance_fields_even_when_empty(tmp_path):
    """A round record always carries ``governance_variant`` + ``gov_trace``.

    The write path must not silently drop the pair when the writer derived
    none: an empty string (same-schema "no derivation") is distinct from a
    MISSING field (an older-schema record). A later sweep diffs the two, so the
    fields must be present on every new record. Fails as soon as the fields fall
    out of ``record_round``'s record dict.
    """
    ledger = tmp_path / "plan-gate-seats.ndjson"
    assert pgt.record_round(
        ledger, track_id="trk", project_id="p1", round_number=1, outcome="panel",
    ) is True

    rounds = [
        rec for _ln, rec, _h in walk_chain(ledger)
        if rec.get("type") == pgt.ROUND_RECORD_TYPE
    ]
    assert len(rounds) == 1
    rec = rounds[0]
    assert "governance_variant" in rec, "governance_variant must always be written"
    assert "gov_trace" in rec, "gov_trace must always be written"
    assert rec["governance_variant"] == ""
    assert rec["gov_trace"] == ""


# --------------------------------------------------------------------------
# Punt 8 — model identity from the registry (ADR-036)
# --------------------------------------------------------------------------

def test_tiebreaker_model_resolved_from_registry():
    """The model comes from the registry, not a Python literal on the dispatch
    path. resolve_model returns the DISPATCH enum (what the lane
    consumes, e.g. deepseek-harness) + the registry model key + its
    cli_model_arg."""
    provider, model_key, cli_arg = cap.resolve_model()
    assert provider == "deepseek-harness"
    assert model_key == "deepseek-v4-pro"
    # The deepseek_harness registry models carry a cli_model_arg -> it is the
    # arg the provider lane takes.
    assert cli_arg == "deepseek-v4-pro"


def test_tiebreaker_unknown_model_fails_loud():
    """An unknown provider/model in the config fails LOUD (RegistryLookupError),
    naming what was missing — the ADR-036 fail-loud contract, never a silent
    None."""
    from providers.provider_registry import RegistryLookupError

    bad_cfg = {"provider": "anthropic", "model": "nonexistent-model-xyz"}
    with pytest.raises(RegistryLookupError, match="nonexistent-model-xyz"):
        pgt.resolve_tiebreaker_model(bad_cfg)

    bad_cfg2 = {"provider": "no-such-provider", "model": "fable-5"}
    with pytest.raises(RegistryLookupError, match="no-such-provider"):
        pgt.resolve_tiebreaker_model(bad_cfg2)

    # The shipped provider (deepseek_harness) with an unknown model also fails loud.
    bad_cfg3 = {"provider": "deepseek_harness", "model": "nonexistent-model-xyz"}
    with pytest.raises(RegistryLookupError, match="nonexistent-model-xyz"):
        pgt.resolve_tiebreaker_model(bad_cfg3)


def test_no_model_literal_on_dispatch_path():
    """ADR-036: zero model names as Python literals on the dispatch path.

    The tiebreaker's model identity is resolved from the registry at call time
    (``resolve_tiebreaker_model``). The ONLY string literals allowed in the
    module are docstrings and comments.

    This test parses the module AST and fails if a model name appears as a
    string literal that is ASSIGNED to a dispatch-path variable (``model``,
    ``model_arg``, ``provider``, ``resolved_model``). That is the precise shape of the
    violation ADR-036 forbids: a hard-coded model string the dispatch path
    reads instead of the registry. Behavioral coverage (the model is resolved
    from the registry and an unknown model fails loud) is in the tests above;
    this test guards the source against a literal sneaking back in.
    """
    import ast

    src = Path(pgt.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    model_names = {"fable-5", "claude-fable-5", "opus-5", "sonnet-5", "kimi-k3",
                   "deepseek-v4-pro", "deepseek-v4-flash"}

    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for sub in ast.walk(node):
            # An assignment whose VALUE is a model-name string literal, to a
            # dispatch-path variable name.
            if isinstance(sub, ast.Assign):
                for target in sub.targets:
                    if not isinstance(target, ast.Name):
                        continue
                    if target.id not in {"model", "model_arg", "provider", "resolved_model"}:
                        continue
                    val = sub.value
                    if isinstance(val, ast.Constant) and isinstance(val.value, str) \
                            and val.value in model_names:
                        violations.append(
                            f"{node.name}: {target.id} = {val.value!r} (line {sub.lineno})"
                        )
            # A keyword-argument default that is a model-name string literal on
            # a dispatch-path parameter.
            if isinstance(sub, ast.FunctionDef):
                for arg in sub.args.defaults:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                            and arg.value in model_names:
                        violations.append(
                            f"{node.name}: default arg {arg.value!r} (line {sub.lineno})"
                        )
    assert not violations, (
        "model literal(s) on the dispatch path (ADR-036 violation): "
        + "; ".join(violations)
    )


# --------------------------------------------------------------------------
# A lane without an answer is a state, never a decision (review cap)
# --------------------------------------------------------------------------

def _raise(exc):
    raise exc


@pytest.mark.parametrize("lane, status", [
    (lambda: "", "empty"),
    (lambda: "  \n", "empty"),
    (lambda: _raise(RuntimeError("no report for x")), "no-output"),
    (lambda: _raise(subprocess.TimeoutExpired("lane", 5)), "timeout"),
    (lambda: f"- Status: timeout\n- {pgp.SYNTHESIZED_REPORT_MARKER}\n", "timeout"),
    (lambda: f"- Status: error\n- {pgp.SYNTHESIZED_REPORT_MARKER}\n", "error"),
    (lambda: f"- {pgp.SYNTHESIZED_REPORT_MARKER}\n", "unknown"),
])
def test_a_lane_without_an_answer_names_its_state_and_is_no_parse_failure(lane, status):
    with pytest.raises(cap.TiebreakerNoAnswerError) as excinfo:
        cap.ask("q", ["terug-naar-plan"], dispatcher=lambda *_a: lane())
    assert excinfo.value.status == status


def _isolate_seat_ledger(monkeypatch, tmp_path):
    """Force the seat ledger (and round counter) to a fresh per-test path.

    ``plan_gate_panel._resolve_seat_ledger_path`` walks to the repo-root
    ``.git`` marker, so in a worktree the ledger lands in the shared
    ``<worktree>/.vnx-attest/plan-gate-seats.ndjson`` — cross-test pollution
    that flips the round threshold. Patching the resolver to a tmp_path keeps
    each test's round counter isolated (the "meet de state" discipline: the
    disk must be the test's own, not a shared one).
    """
    ledger = tmp_path / ".vnx-attest" / "plan-gate-seats.ndjson"
    monkeypatch.setattr(pgp, "_resolve_seat_ledger_path", lambda data_dir: ledger)
    return ledger


def _gate_args(state_dir, doc, track_id="feat-tb", panel_seats=None):
    return argparse.Namespace(
        track_id=track_id, project_id="p1", state_dir=str(state_dir),
        doc=str(doc), json=False, panel_seats=panel_seats,
        dispatch_paths="scripts/lib/some_utility.py", task_class=None,
        irreversible=False, seat_timeout=None, repo_root=None,
    )


def _versions(ledger, track_id="trk"):
    return pgt.plan_versions(ledger, track_id, "p1")


def test_a_version_no_seat_scored_on_is_not_read(tmp_path):
    ledger = tmp_path / "plan-gate-seats.ndjson"
    for rnd in (1, 2):
        pgt.record_round(
            ledger, track_id="trk", project_id="p1", round_number=rnd,
            outcome="panel", scored_seats=0, plan_sha256="v1",
        )
    # Two rounds RAN...
    assert pgt.read_round_count(ledger, "trk", "p1") == 2
    # ...and nobody read the plan in either of them.
    assert [v.read for v in _versions(ledger)] == [False, False]


def test_a_version_counts_as_read_once_a_seat_scored_on_it(tmp_path):
    ledger = tmp_path / "plan-gate-seats.ndjson"
    pgt.record_round(
        ledger, track_id="trk", project_id="p1", round_number=1,
        outcome="panel", scored_seats=0, plan_sha256="v1",
    )
    pgt.record_round(
        ledger, track_id="trk", project_id="p1", round_number=2,
        outcome="panel", scored_seats=3, plan_sha256="v1",
    )
    assert [v.read for v in _versions(ledger)] == [False, True]


def test_plan_versions_are_per_track(tmp_path):
    ledger = tmp_path / "plan-gate-seats.ndjson"
    pgt.record_round(
        ledger, track_id="trk-a", project_id="p1", round_number=1,
        outcome="panel", scored_seats=2, plan_sha256="v1",
    )
    assert len(_versions(ledger, "trk-a")) == 1
    assert _versions(ledger, "trk-b") == []


def test_a_record_missing_scored_seats_is_unknown_not_read(tmp_path):
    """A record written before 2026-09-06 has no ``scored_seats``. That absence
    is UNKNOWN, not a recorded zero — and unknown is not read.

    The consequence is deliberate and self-healing: a track whose only rounds
    predate the field gets one more seat round, which writes the field. The
    reverse default (grandfathering old records as read) would let exactly the
    unreviewed plans this guard exists for slip through on a missing key.
    """
    ledger = tmp_path / "plan-gate-seats.ndjson"
    legacy = {
        "type": pgt.ROUND_RECORD_TYPE, "track_id": "trk", "project_id": "p1",
        "round": 1, "outcome": "panel", "model": "",
        "governance_variant": "", "gov_trace": "",
        "recorded_at": "2026-08-22T10:35:00+00:00",
    }
    ledger.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    assert pgt.SCORED_SEATS_KEY not in legacy
    assert pgt.read_round_count(ledger, "trk", "p1") == 1
    assert [v.read for v in _versions(ledger)] == [False]


def test_record_round_always_writes_scored_seats(tmp_path):
    """Same always-present contract as the governance fields: a same-schema 0 is
    a recorded fact ("this round was run and nobody read the plan"), distinct
    from a MISSING field (an older-schema record). The plan hash and the seat
    verdicts (P2) follow the same contract."""
    ledger = tmp_path / "plan-gate-seats.ndjson"
    assert pgt.record_round(
        ledger, track_id="trk", project_id="p1", round_number=1, outcome="panel",
    ) is True
    rounds = [
        rec for _ln, rec, _h in walk_chain(ledger)
        if rec.get("type") == pgt.ROUND_RECORD_TYPE
    ]
    assert len(rounds) == 1
    assert pgt.SCORED_SEATS_KEY in rounds[0], "scored_seats must always be written"
    assert rounds[0][pgt.SCORED_SEATS_KEY] == 0
    assert rounds[0]["plan_sha256"] == ""
    assert rounds[0]["seat_verdicts"] == []


def test_cmd_plan_gate_run_records_the_scoring_seat_count_of_the_round(tmp_path, monkeypatch):
    """The count written to the ledger is the count of seats that actually
    scored — including the ones rescued by the second extraction (OI-1434)."""
    monkeypatch.setattr(pgp, "_default_panel_config_path", lambda: tmp_path / "absent.yaml")
    state_dir = _bootstrap(tmp_path)
    tracks.create_track(state_dir, "feat-count", "p1", "t", "shipped", phase="queued")
    planning_cli._seed_plan_blocker(state_dir, "feat-count", "p1")
    doc = tmp_path / "plan.md"
    doc.write_text("## Problem\n## Approach\n", encoding="utf-8")
    ledger = _isolate_seat_ledger(monkeypatch, tmp_path)

    def _revise_panel(doc_path, *, track_id, project_id, panel, data_dir, **kw):
        return {
            "decision": "REVISE",
            "summary": {"decision": "REVISE", "pass_count": 0, "revise_count": 2,
                        "block_count": 0, "rationale": "gaps"},
            "panelists": [
                {"label": "opus", "seat_status": pgp.SEAT_SCORED,
                 "dispatched": True, "verdict": "revise", "report_path": "did-opus"},
                {"label": "kimi", "seat_status": pgp.SEAT_SCORED_VIA_REEXTRACTION,
                 "dispatched": True, "verdict": "revise", "report_path": "did-kimi"},
                {"label": "glm", "seat_status": pgp.SEAT_PROSE_NO_FENCE,
                 "dispatched": True, "parse_error": True, "verdict": "revise",
                 "report_path": "did-glm"},
            ],
            "doc_truncation": {"truncated": False},
        }

    monkeypatch.setattr(pgp, "run_panel", _revise_panel)
    args = _gate_args(state_dir, doc, track_id="feat-count")
    args.repo_root = str(tmp_path)  # the pass record lands under tmp_path
    assert planning_cli.cmd_plan_gate_run(args) == 0
    rounds = [
        rec for _ln, rec, _h in walk_chain(ledger)
        if rec.get("type") == pgt.ROUND_RECORD_TYPE
    ]
    assert len(rounds) == 1
    assert rounds[0][pgt.SCORED_SEATS_KEY] == 2
    # And that plan version now counts as READ.
    assert [v.read for v in pgt.plan_versions(ledger, "feat-count", "p1")] == [True]
