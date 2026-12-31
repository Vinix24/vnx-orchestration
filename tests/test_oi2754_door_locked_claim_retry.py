"""OI-2754: a locked runtime DB at the door's claim is retried; a refused start does not block a refire.

Dispatch-ID: dlv-oi2754-door-locked-claim-retry

Every store is a real ``runtime_coordination.db`` in ``tmp_path`` (live shape); the door's own
functions are called directly.
"""
from __future__ import annotations

import ast
import contextlib
import json
import sqlite3
import subprocess
import types
from pathlib import Path

import pytest

import dispatch_cli
import dispatch_start
from harness_build_support import harness_builder_admitted  # noqa: F401
from test_create_attempt_project_id import _build_live_shape_db
from test_k4b_door_hand_over import (  # noqa: F401
    PROJECT, _attempt_rows, _consumer_root, _dispatch_row, _door_env, _hermetic_append,
    _init_repo, _make_bundle,
)
from test_k4c_start_refusal_receipt import _run_door, _seed_start_line

DID = "dlv-oi2754-test"


@pytest.fixture()
def state_dir(tmp_path: Path) -> Path:
    sd = tmp_path / "state"
    sd.mkdir()
    _build_live_shape_db(sd / "runtime_coordination.db")
    return sd


@pytest.fixture()
def sleeps(monkeypatch):
    calls: list = []
    monkeypatch.setattr(dispatch_cli, "_CLAIM_SLEEP", calls.append)
    return calls


def _spec():
    return types.SimpleNamespace(dispatch_id=DID, project_id="vnx-dev", track_id=None,
                                 gate=None, target_slot="T1")


def _lock(state_dir: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"), isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _facts(state_dir: Path) -> list:
    path = state_dir / "dispatch_register.ndjson"
    if not path.exists():
        return []
    recs = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in recs if "door_bookkeeping_failed" in json.dumps(r)]


def _fast_busy(monkeypatch):
    real = dispatch_cli._rc_get_connection

    @contextlib.contextmanager
    def short(sd):
        with real(sd) as conn:
            conn.execute("PRAGMA busy_timeout = 1")
            yield conn
    monkeypatch.setattr(dispatch_cli, "_rc_get_connection", short)


def test_locked_claim_is_retried_and_claims(state_dir, sleeps, monkeypatch):
    _fast_busy(monkeypatch)
    blocker = _lock(state_dir)

    def release(delay):
        sleeps.append(delay)
        blocker.execute("ROLLBACK")
    monkeypatch.setattr(dispatch_cli, "_CLAIM_SLEEP", release)
    attempt_id = dispatch_cli._persist_dispatch_row(_spec(), state_dir=state_dir)
    assert attempt_id
    assert sleeps == [0.25]
    with sqlite3.connect(str(state_dir / "runtime_coordination.db")) as c:
        assert c.execute("SELECT state FROM dispatches WHERE dispatch_id=?", (DID,)).fetchone()[0] == "claimed"
    assert _facts(state_dir) == []


def test_lock_that_never_releases_gives_one_fact_with_attempt_count(state_dir, sleeps, monkeypatch):
    _fast_busy(monkeypatch)
    blocker = _lock(state_dir)
    try:
        assert dispatch_cli._persist_dispatch_row(_spec(), state_dir=state_dir) is None
    finally:
        blocker.execute("ROLLBACK")
    assert sleeps == [0.25, 0.5, 1.0]
    facts = _facts(state_dir)
    assert len(facts) == 1
    assert "after 4 attempts" in json.dumps(facts[0])


def test_non_lock_error_is_not_retried(state_dir, sleeps, monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise sqlite3.OperationalError("no such table: dispatches")
    monkeypatch.setattr(dispatch_cli, "_rc_register_dispatch", boom)
    assert dispatch_cli._persist_dispatch_row(_spec(), state_dir=state_dir) is None
    assert len(calls) == 1 and sleeps == []
    assert len(_facts(state_dir)) == 1


def _route(state_dir: Path):
    (state_dir / "route_decisions.ndjson").write_text(json.dumps({"dispatch_id": DID}, separators=(",", ":")) + "\n")


def _receipt(state_dir: Path, rec: dict):
    (state_dir / "t0_receipts.ndjson").write_text(json.dumps({"dispatch_id": DID, **rec}, separators=(",", ":")) + "\n")


# The shape the door's receipt writer leaves: no project_id.
REFUSAL = {"status": "blocked", "failure_reason": "start-line-refused: start_attempt_unreadable"}


def _verdict(state_dir: Path):
    return dispatch_cli._refire_guard_verdict(DID, state_dir=state_dir, refire_reason=None,
                                              project_id="vnx-dev")


def test_refused_start_with_no_attempt_clears_plain_refire(state_dir):
    _route(state_dir)
    _receipt(state_dir, REFUSAL)
    assert _verdict(state_dir) is None


def test_route_decision_with_attempt_stays_blocked(state_dir):
    _route(state_dir)
    _receipt(state_dir, REFUSAL)
    assert dispatch_cli._persist_dispatch_row(_spec(), state_dir=state_dir)
    assert "route decision" in dispatch_cli._refire_guard_verdict(DID, state_dir=state_dir, refire_reason=None)


def test_route_decision_with_unreadable_attempts_table_stays_blocked(state_dir):
    _route(state_dir)
    _receipt(state_dir, REFUSAL)
    with sqlite3.connect(str(state_dir / "runtime_coordination.db")) as c:
        c.execute("DROP TABLE dispatch_attempts")
    assert "route decision" in dispatch_cli._refire_guard_verdict(DID, state_dir=state_dir, refire_reason=None)


@pytest.mark.parametrize("rec", [None, {"status": "blocked"}, {"status": "blocked", "failure_reason": None},
                                 {"status": "failed", "failure_reason": "x"}])
def test_route_decision_without_start_refusal_stays_blocked(state_dir, rec):
    _route(state_dir)
    if rec is not None:
        _receipt(state_dir, rec)
    assert dispatch_cli._refire_guard_verdict(DID, state_dir=state_dir, refire_reason=None)


def _refused_store(state_dir: Path, code: str = "base_ref_unresolved") -> None:
    """What one refused fire leaves: route decision, failed attempt, failed_delivery row, receipt."""
    attempt_id = dispatch_cli._persist_dispatch_row(_spec(), state_dir=state_dir)
    dispatch_cli._owner_transition(DID, "delivering", state_dir=state_dir, project_id="vnx-dev")
    dispatch_cli._owner_finish(DID, attempt_id, state_dir=state_dir, success=False,
                               failure_reason=code, project_id="vnx-dev")
    _route(state_dir)
    _receipt(state_dir, {**REFUSAL, "failure_reason": f"start-line-refused: {code}: detail"})


def _sql(state_dir: Path, statement: str) -> None:
    with sqlite3.connect(str(state_dir / "runtime_coordination.db")) as c:
        c.execute(statement)


def _append(state_dir: Path, rec: dict) -> None:
    with (state_dir / "t0_receipts.ndjson").open("a") as fh:
        fh.write(json.dumps({"dispatch_id": DID, **rec}, separators=(",", ":")) + "\n")


_START = {"event_type": "dispatch_started", "project_id": "vnx-dev", "attempt": 1}
_OUTSIDE = sorted(dispatch_start.REFUSALS_BLOCKING_REFIRE) + ["a_code_nobody_knows", ""]


@pytest.mark.parametrize("breaker", [
    lambda s: _append(s, _START),
    lambda s: (s / "t0_receipts.ndjson").write_text(""),
    *[lambda s, c=c: _append(s, {**REFUSAL, "failure_reason": f"start-line-refused: {c}: x"})
      for c in _OUTSIDE],
    lambda s: [_append(s, {**REFUSAL, "failure_reason": f"start-line-refused: {c}: x"})
               for c in ("refire_attempt_live", "base_ref_unresolved")],
    lambda s: _sql(s, "UPDATE dispatch_attempts SET state = 'pending', failure_reason = NULL"),
    lambda s: _sql(s, "UPDATE dispatch_attempts SET failure_reason = 'lane execution failed'"),
    lambda s: _sql(s, "UPDATE dispatches SET attempt_count = 2"),
    *[lambda s, st=st: _sql(s, f"UPDATE dispatches SET state = '{st}'")
      for st in ("completed", "timed_out", "expired", "dead_letter")],
    lambda s: _append(s, {"broken": True}) or (s / "t0_receipts.ndjson").write_text(f'{{"{DID}\n{{}}\n'),
    lambda s: (s / "t0_receipts.ndjson").unlink() or (s / "t0_receipts.ndjson").mkdir(),
    lambda s: _sql(s, "DROP TABLE dispatch_attempts"),
])
def test_one_broken_condition_blocks(state_dir, breaker):
    _refused_store(state_dir)
    assert _verdict(state_dir) is None
    breaker(state_dir)
    assert _verdict(state_dir) is not None


def test_without_start_lines_a_refused_start_proves_nothing(state_dir, monkeypatch):
    _refused_store(state_dir)
    monkeypatch.setenv("VNX_LEDGER_LIFECYCLE", "0")
    assert _verdict(state_dir) is not None


def test_another_projects_lines_do_not_count(state_dir):
    _refused_store(state_dir)
    _append(state_dir, {**_START, "project_id": "other"})
    _append(state_dir, {**REFUSAL, "project_id": "other",
                        "failure_reason": "start-line-refused: refire_attempt_live: x"})
    assert _verdict(state_dir) is None
    assert dispatch_cli._refused_before_start(DID, state_dir=state_dir, project_id="other") is None


def test_every_refusal_code_has_a_choice():
    lib = Path(dispatch_start.__file__).parent
    raised = set()
    for name in ("dispatch_start.py", "dispatch_cli.py"):
        for node in ast.walk(ast.parse((lib / name).read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None))
                    == "StartRefused" and isinstance(node.args[0], ast.Constant)):
                raised.add(node.args[0].value)
    before, blocking = dispatch_start.REFUSALS_BEFORE_START_LINE, dispatch_start.REFUSALS_BLOCKING_REFIRE
    assert raised == before | blocking
    assert not before & blocking
    assert blocking == {"start_line_unconfirmed", "start_line_duplicate",
                        "refire_attempt_live", "refire_liveness_unknown"}


@pytest.mark.usefixtures("harness_builder_admitted", "_hermetic_append")
@pytest.mark.parametrize("refusals", [1, 2])
def test_same_id_fires_again_after_refused_starts(tmp_path, monkeypatch, capsys, refusals):
    did = "20261230-refused-then-fired"
    data_dir, spec_file = _make_bundle(tmp_path, dispatch_id=did, base_ref="made-later")
    state_dir = _door_env(monkeypatch, data_dir, lifecycle=True)
    repo = tmp_path / "consumer"
    _init_repo(repo)
    with _consumer_root(repo):
        for _ in range(refusals):
            rc_value, headless = _run_door(spec_file, state_dir, {})
            assert rc_value == 1
            headless.assert_not_called()
        subprocess.run(["git", "branch", "made-later"], cwd=repo, check=True)
        capsys.readouterr()
        rc_value, headless = _run_door(spec_file, state_dir, {})
    assert rc_value == 0
    headless.assert_called_once()
    assert f"earlier start of {did} was refused (base_ref_unresolved)" in capsys.readouterr().err
    attempts = _attempt_rows(state_dir, did)
    assert list(attempts) == list(range(1, refusals + 2))
    assert attempts[refusals + 1]["state"] == "succeeded"
    assert _dispatch_row(state_dir, did)["state"] == "completed"


@pytest.mark.usefixtures("harness_builder_admitted", "_hermetic_append")
def test_live_first_attempt_beside_a_refused_second_fire_stays_blocked(tmp_path, monkeypatch, capsys):
    did = "20261230-live-first"
    data_dir, spec_file = _make_bundle(tmp_path, dispatch_id=did, base_ref="HEAD")
    state_dir = _door_env(monkeypatch, data_dir, lifecycle=True)
    _seed_start_line(state_dir, did, attempt=1)
    for reason in ("second fire", None):
        rc_value, headless = _run_door(spec_file, state_dir, {}, refire_reason=reason)
        assert rc_value == 1
        headless.assert_not_called()
    assert "refire-blocked" in capsys.readouterr().err
    assert dispatch_cli._refused_before_start(did, state_dir=state_dir, project_id=PROJECT) is None
