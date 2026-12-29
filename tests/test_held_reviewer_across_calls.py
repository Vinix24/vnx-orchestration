"""OI-3808: a reviewer that reads a seat on this head gets no second seat from a LATER call.

``vnx pr-carry`` asks one seat per call, so "one seat per reviewer" has to hold across calls. The real request code
runs on a store under ``tmp_path``; the head and the run (``execute_gate``) are replaced, no provider starts.
Chain in these tests unless one sets its own: codex, glm, claude, deepseek.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from review_stack_support import BRANCH, HEAD_SHA, PR, build_project_store, isolate_config_registry, pin_codex_glm_review_config

CHAIN = "VNX_OVERRIDE_REVIEW_GATE_TAKEOVER_CHAIN"


@pytest.fixture(autouse=True)
def _clean_config_registry(monkeypatch):
    yield from isolate_config_registry(monkeypatch)


@pytest.fixture
def env(tmp_path, monkeypatch):
    import gate_request_handler
    import review_gate_manager

    store = build_project_store(tmp_path, monkeypatch)
    pin_codex_glm_review_config(monkeypatch)
    monkeypatch.setenv("VNX_OVERRIDE_CI_GATE_REQUIRED", "0")
    monkeypatch.setattr(gate_request_handler.GateRequestHandlerMixin, "_codex_headless_available", lambda self: True)
    monkeypatch.setattr(review_gate_manager, "emit_governance_receipt", lambda event, **fields: None)
    _exhaust(store, "codex_gate")
    return store


def _exhaust(env, gate):
    record = {
        "gate": gate, "pr_id": str(PR), "pr_number": PR, "status": "unavailable", "reason": "exit_nonzero",
        "reason_detail": "Subprocess exited with code 1: You've hit your usage limit. Upgrade to Pro.",
        "contract_hash": "", "report_path": "", "blocking_findings": [], "commit_sha": HEAD_SHA,
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (env["results_dir"] / f"pr-{PR}-{gate}.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def _call(*stack, method="request_reviews"):
    from review_gate_manager import ReviewGateManager

    return getattr(ReviewGateManager(), method)(
        pr_number=PR, branch=BRANCH, review_stack=list(stack), risk_class="medium",
        changed_files=["scripts/lib/example.py"], mode="per_pr", dispatch_id="20261230-held-across-calls",
    )


def _ask(*stack):
    return [(payload["seat"], payload["gate"]) for payload in _call(*stack)["requested"]]


def _path(env, gate):
    return env["requests_dir"] / f"pr-{PR}-{gate}.json"


def _record(env, gate):
    return json.loads(_path(env, gate).read_text(encoding="utf-8"))


def _change(env, gate, **fields):
    _path(env, gate).write_text(json.dumps({**_record(env, gate), **fields}), encoding="utf-8")


def _hops(record):
    return [(hop["gate"], hop["reason"]) for hop in record["takeover_path"]]


def test_two_calls_for_two_seats_get_two_reviewers(env, monkeypatch):
    monkeypatch.setenv(CHAIN, "deepseek_gate,codex_gate,glm_gate,claude_gate")
    _exhaust(env, "deepseek_gate")

    assert _ask("codex_gate") == [("codex_gate", "glm_gate")]
    assert _ask("deepseek_gate") == [("deepseek_gate", "claude_gate")]

    assert _record(env, "glm_gate")["seat"] == "codex_gate"
    second = _record(env, "claude_gate")
    assert second["seat"] == "deepseek_gate"
    assert _hops(second)[-1] == ("glm_gate", "reads_another_seat")
    assert second["takeover_path"][-1]["detail"] == "glm_gate already reads seat codex_gate on this head"


def test_the_own_seat_of_the_stand_in_walks_on(env):
    _ask("codex_gate")

    assert _ask("glm_gate") == [("glm_gate", "claude_gate")]
    assert _record(env, "glm_gate")["seat"] == "codex_gate"
    assert _hops(_record(env, "claude_gate")) == [("glm_gate", "reads_another_seat")]


@pytest.mark.parametrize("chain,seat", [
    ("codex_gate,glm_gate", "glm_gate"),  # the end of the chain: nobody after glm
    ("codex_gate,glm_gate", "claude_gate"),  # a gate outside the chain, holding a seat itself
])
def test_no_distinct_reviewer_left_is_booked_and_leaves_the_first_record_alone(env, monkeypatch, chain, seat):
    monkeypatch.setenv(CHAIN, chain)
    _ask("codex_gate")
    if seat == "claude_gate":
        _path(env, seat).write_bytes(_path(env, "glm_gate").read_bytes())
        _change(env, seat, gate=seat)
    before = _path(env, seat).read_bytes()

    booked = _call(seat)["requested"][0]

    assert (booked["status"], booked["reason"]) == ("chain_exhausted", "no_distinct_reviewer")
    assert booked["reviewers_tried"] == [seat]
    assert _path(env, seat).read_bytes() == before


def test_a_stand_in_that_ended_without_a_verdict_holds_nothing(env):
    """Ended by the real writer. A timeout, because it does not itself pass glm over for its own seat."""
    import gate_recorder

    _ask("codex_gate")
    gate_recorder.record_failure_simple(
        gate="glm_gate", pr_number=PR, pr_id="", reason="timeout", reason_detail="no answer in time",
        request_payload=_record(env, "glm_gate"), requests_dir=env["requests_dir"], results_dir=env["results_dir"],
    )
    assert _record(env, "glm_gate")["status"] == "unavailable"

    assert _ask("glm_gate") == [("glm_gate", "glm_gate")]


@pytest.mark.parametrize("status", ["executing", "completed", None, "", ["unavailable"], "no-such-status"])
def test_only_a_known_end_without_a_verdict_frees_the_reviewer(env, status):
    _ask("codex_gate")
    _change(env, "glm_gate", status=status)

    assert _ask("glm_gate") == [("glm_gate", "claude_gate")]


@pytest.mark.parametrize("other", [{"commit_sha": "ab" * 20}, {"commit_sha": HEAD_SHA[:12]}, {"pr_number": PR * 10}])
def test_a_record_on_another_head_or_pr_holds_nothing(env, other):
    _ask("codex_gate")
    _change(env, "glm_gate", **other)

    assert _ask("glm_gate") == [("glm_gate", "glm_gate")]


def test_the_same_seat_asked_again_may_have_the_same_reviewer(env):
    assert _ask("codex_gate") == _ask("codex_gate") == [("codex_gate", "glm_gate")]


@pytest.mark.parametrize("content", [b'{"gate": "glm_ga', b"[]", b"\xff\xfe"])
def test_an_unreadable_record_holds_its_reviewer_and_is_named(env, caplog, content):
    _path(env, "glm_gate").write_bytes(content)

    assert _ask("codex_gate") == [("codex_gate", "claude_gate")]

    assert _path(env, "glm_gate").read_bytes() == content
    assert "the request record of glm_gate" in caplog.text and "cannot be read" in caplog.text


def test_an_unknown_head_changes_nothing(env, monkeypatch):
    import gate_request_handler

    monkeypatch.setattr(gate_request_handler, "get_pr_head_sha", lambda _pr: "")
    _path(env, "glm_gate").write_text("{", encoding="utf-8")

    assert _ask("codex_gate") == [("codex_gate", "glm_gate")]
    assert _ask("glm_gate") == [("glm_gate", "glm_gate")]


def test_both_seats_in_one_call_keep_their_outcome_also_when_asked_again(env):
    both = [("codex_gate", "glm_gate"), ("glm_gate", "claude_gate")]

    assert _ask("codex_gate", "glm_gate") == both
    assert _ask("codex_gate", "glm_gate") == both


def test_a_seat_that_dies_in_the_run_skips_the_reader_of_another_seat(env, monkeypatch):
    from review_gate_manager import ReviewGateManager

    _ask("claude_gate")
    before = _path(env, "claude_gate").read_bytes()
    monkeypatch.setattr(ReviewGateManager, "execute_gate", lambda self, *, gate, pr_number, pr_id="": _exhaust(env, gate))

    result = _call("glm_gate", method="request_and_execute")

    assert [entry["gate"] for entry in result["gates"]] == ["glm_gate", "deepseek_gate"]
    assert _path(env, "claude_gate").read_bytes() == before
    assert _hops(_record(env, "deepseek_gate")) == [("glm_gate", "exit_nonzero"), ("claude_gate", "reads_another_seat")]
