"""The obligation runner waits for a pass of another gate before it starts a review, through ``run()``."""

from __future__ import annotations

import json
import logging
import sqlite3

import pytest

from test_gate_obligation_quiet_time import HEAD, NEW_HEAD, PR, _project, gh  # noqa: F401
from test_gate_obligation_skip_drafts import _pass_result, draft  # noqa: F401

import config_registry
import config_store_db
import gate_obligation_runner as runner
import pr_readiness
import review_seat_evaluation as rse

KEY = "VNX_GATE_OBLIGATION_AFTER_GATE"
NAMED = "claude_gate"
FAIL = {"status": "fail", "blocking_findings": [{"severity": "blocking", "message": "x"}]}


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.delenv("VNX_OVERRIDE_" + KEY[4:], raising=False)
    monkeypatch.setenv(KEY, NAMED)
    monkeypatch.setenv("VNX_DEFAULT_REVIEW_STACK", f"codex_gate,{NAMED}")


def _verdict(state, tmp_path, gate=NAMED, **fields):
    """The sister test's pass record, booked by ``gate``."""
    _pass_result(state, tmp_path)
    own = state / "review_gates" / "results" / f"pr-{PR}-codex_gate.json"
    record = {**json.loads(own.read_text(encoding="utf-8")), "gate": gate, "pr_id": str(PR), **fields}
    own.unlink()
    own.with_name(f"pr-{PR}-{gate}.json").write_text(json.dumps(record), encoding="utf-8")


def _started(manager):
    return [call["review_stack"] for call in manager.calls]


@pytest.mark.parametrize("fields, parts", (
    (None, ("no verdict", f"review_gate_manager.py execute --gate {NAMED} --pr {PR}", "request --review-stack")),
    ({"commit_sha": NEW_HEAD}, ("no verdict",)),
    (FAIL, ("was rejected by", "new head")),
    ({"commit_sha": None}, ("not settled", "sha binding unknown")),
    ({"status": "surprise"}, ("no verdict",)), ({"status": None}, ("no verdict",)),
    ({"contract_hash": ""}, ("no verdict",)),
))
def test_without_a_pass_on_this_head_the_review_waits(fields, parts, tmp_path, monkeypatch):
    state, (path,), manager = _project(tmp_path, monkeypatch)
    if fields is not None:
        _verdict(state, tmp_path, **fields)
    before = path.read_bytes()
    dry = runner.run(state, write=False)["outcomes"][0]
    # more ticks than the attempt cap, so a counted attempt would have escalated
    for _ in range(runner._UNRESOLVABLE_ESCALATION_ATTEMPTS + 3 if fields is None else 1):
        real = runner.run(state)["outcomes"][0]
    assert manager.calls == [] and path.read_bytes() == before
    assert dry["action"] == "would_defer" and dry["detail"] == real["detail"] and real["deferred"] is True
    for part in (f"PR #{PR}", HEAD[:8], NAMED, KEY, *parts):
        assert part in real["detail"]


def test_only_a_pass_on_the_live_head_starts_one_run_of_the_own_gate(tmp_path, monkeypatch):
    state, _, manager = _project(tmp_path, monkeypatch)
    _verdict(state, tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_get_pr_head_sha_for_gate", lambda pr: NEW_HEAD)
        outcome = runner.run(state)["outcomes"][0]
    assert manager.calls == [] and outcome["deferred"] is True and "not settled" in outcome["detail"]
    runner.run(state)
    assert _started(manager) == [["codex_gate"]]


@pytest.mark.parametrize("fields, status", (({}, "fulfilled"), (FAIL, "failed"), (None, "retired")))
def test_an_own_verdict_or_a_closed_pr_is_booked_without_a_wait(fields, status, tmp_path, monkeypatch):
    """Guards old behaviour: the key holds back only the start of a review."""
    for value in (NAMED, ""):
        monkeypatch.setenv(KEY, value)
        state, (path,), manager = _project(tmp_path / f"key-{value}", monkeypatch)
        if fields is None:
            monkeypatch.setattr(runner, "_pr_state_from_github", lambda *args, **kwargs: "CLOSED")
        else:
            _verdict(state, tmp_path, gate="codex_gate", **fields)
            assert KEY not in _evaluate(state)[1]
        runner.run(state)
        assert manager.calls == [] and json.loads(path.read_text(encoding="utf-8"))["status"] == status


def test_the_named_gate_and_a_gate_without_a_model_do_not_wait(tmp_path, monkeypatch):
    state, _, manager = _project(tmp_path, monkeypatch, gates=(NAMED, "ci_gate", "codex_gate"))
    runner.run(state)
    assert sorted(_started(manager)) == [["ci_gate"], [NAMED]]


@pytest.mark.parametrize("value", (None, "claude", "ci_gate", ValueError("project_config_error")))
def test_no_value_is_off_and_an_unusable_one_too_with_one_warning(value, tmp_path, monkeypatch, caplog):
    read = runner._read_project_setting

    def setting(state_dir, name):
        if name == KEY and isinstance(value, ValueError):
            raise value
        return read(state_dir, name)
    monkeypatch.setattr(runner, "_read_project_setting", setting)
    monkeypatch.delenv(KEY) if value is None else monkeypatch.setenv(KEY, str(value))
    state, _, manager = _project(tmp_path, monkeypatch, gates=("codex_gate", "kimi_gate"))
    runner.run(state)
    assert sorted(_started(manager)) == [["codex_gate"], ["kimi_gate"]]
    assert sum(KEY in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING) == (value is not None)
    entry = config_registry.CONFIG_REGISTRY[KEY]
    assert (entry.type, entry.default, entry.scope, entry.requires_approval) == ("string", "", "project", False)


def test_a_forced_run_starts_and_names_what_it_went_over(tmp_path, monkeypatch):
    state, _, manager = _project(tmp_path, monkeypatch)
    outcome = runner.run(state, force_rerun="operator asks now", dispatch_prefix="20261226-q")["outcomes"][0]
    assert _started(manager) == [["codex_gate"]]
    assert outcome["forced_over"] == "after_gate_wait"


@pytest.mark.parametrize("stack, starts", (
    ("codex_gate,kimi_gate", True), (f"codex_gate,{NAMED}", False), ("codex_gate,no_such_gate", True),
    (None, True),
))
def test_only_a_seat_of_the_project_is_waited_for(stack, starts, tmp_path, monkeypatch, caplog):
    """``None``: the store row of the stack cannot be read, while the row of the key can."""
    state, _, manager = _project(tmp_path, monkeypatch)
    if stack is None:
        read = config_store_db.read_config

        def broken(conn, project_id, key, **kwargs):
            if key == "VNX_DEFAULT_REVIEW_STACK":
                raise sqlite3.OperationalError("disk I/O error")
            return read(conn, project_id, key, **kwargs)
        monkeypatch.setattr(config_store_db, "read_config", broken)
        monkeypatch.setenv("VNX_PROJECT_ID", "project-a")
        sqlite3.connect(state / "runtime_coordination.db").close()
    else:
        monkeypatch.setenv("VNX_DEFAULT_REVIEW_STACK", stack)
    runner.run(state)
    assert _started(manager) == ([["codex_gate"]] if starts else [])
    said = [r.getMessage() for r in caplog.records if r.name == "obligation_after_gate" and KEY in r.getMessage()]
    assert len(said) == starts and all(NAMED in line for line in said)
    if stack == "codex_gate,kimi_gate":
        assert "codex_gate, kimi_gate" in said[0]


def _evaluate(state):
    found = rse.evaluate_review_seats(
        str(PR), state / "review_gates" / "results", head_sha=HEAD, seats=("codex_gate", NAMED), round_ledger=False)
    return found, found.hints.get("codex_gate", ""), found.hints.get(NAMED, "")


def test_the_empty_seat_names_the_wait_and_the_verdict_stays(tmp_path, monkeypatch):
    state, _, _ = _project(tmp_path, monkeypatch)
    waiting, hint, own_hint = _evaluate(state)
    assert f"only after a pass of {NAMED}" in hint and hint in str(waiting.message)
    assert KEY not in own_hint
    with monkeypatch.context() as patch:
        patch.setattr(rse, "evaluate_review_seats", lambda *args, **kwargs: waiting)
        lines = pr_readiness.collect_gate_evidence(PR, [], state, branch="dispatch/q", head_sha=HEAD)
    assert [line.gate for line in lines if hint in line.message] == ["codex_gate"]
    for value in ("", "claude"):
        monkeypatch.setenv(KEY, value)
        plain, hint, _ = _evaluate(state)
        assert KEY not in hint
        assert (plain.to_record(), plain.fills) == (waiting.to_record(), waiting.fills)
    monkeypatch.setenv(KEY, NAMED)
    for gap in ({"report_path": ""}, {"contract_hash": ""}, {}):
        _verdict(state, tmp_path, **gap)
        assert (KEY in _evaluate(state)[1]) is bool(gap)
    (state / "review_gates" / "results" / f"pr-{PR}-{NAMED}.json").unlink()
    monkeypatch.delenv(KEY)
    monkeypatch.setenv("VNX_PROJECT_ID", "project-a")
    (state / "runtime_coordination.db").write_bytes(b"no database" * 100)
    assert KEY not in _evaluate(state)[1]
