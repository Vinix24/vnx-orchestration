"""A gate whose every reader was passed over says so and waits, without an attempt or an end, through ``run()``."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from itertools import count

import pytest

from test_gate_obligation_after_gate import FAIL, KEY, NAMED, _evaluate, _verdict
from test_gate_obligation_quiet_time import HEAD, KEY as QUIET, NEW_HEAD, PR, _project, gh  # noqa: F401
from test_gate_obligation_runner_gh_budget import _FakeReviewGateManager, _patch_runner
from test_gate_obligation_skip_drafts import draft  # noqa: F401

import gate_obligation_runner as runner
import open_outcomes
import pr_readiness
import review_seat_evaluation as rse

REASON = "no_reader_left"
SAME_MODEL = {"gate": NAMED, "reason": "model_matches_builder", "status": "model_match", "detail": "same model"}
SWITCHED_OFF = {"gate": "deepseek_gate", "reason": "provider_switched_off", "status": "disabled", "detail": "off"}


@pytest.fixture(autouse=True)
def no_after_gate(monkeypatch):
    for name in (KEY, "VNX_OVERRIDE_" + KEY[4:]):
        monkeypatch.delenv(name, raising=False)


class _NoReader(_FakeReviewGateManager):
    """Answers as the real manager does when the chain runs out: its own file, no result of the gate."""

    def __init__(self, state, hops, head):
        super().__init__(state)
        self.hops, self.head = hops, head

    def request_and_execute(self, *, pr_number, review_stack, **kwargs):
        self.calls.append(review_stack)
        (gate,) = review_stack
        record = {"gate": gate, "pr_number": pr_number, "status": "chain_exhausted", "takeover": True,
                  "reason": "takeover_chain_exhausted", "takeover_path": self.hops,
                  **({} if self.head is None else {"commit_sha": self.head})}
        path = self._result_path(gate, pr_number)
        path.with_name(f"{path.stem}-chain-exhausted.json").write_text(json.dumps(record), encoding="utf-8")
        return {"gates": [{"gate": gate, "request_status": "chain_exhausted", "detail": record}]}


def _waiting(root, monkeypatch, gates=(NAMED,), hops=(SAME_MODEL,), head=HEAD):
    state, paths, _ = _project(root, monkeypatch, gates=gates)
    manager = _NoReader(state, list(hops) if isinstance(hops, tuple) else hops, head)
    _patch_runner(monkeypatch, manager)
    return state, paths, manager


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _points(state):
    return open_outcomes.build_open_outcomes(state, project_id="vnx-dev", limit=None)["items"]


@pytest.mark.parametrize("hops, named", (
    ((SAME_MODEL,), f"{NAMED} (model_matches_builder)"),
    ((SWITCHED_OFF,), "deepseek_gate (provider_switched_off)"),
    ((SWITCHED_OFF, SAME_MODEL), f"deepseek_gate (provider_switched_off), {NAMED} (model_matches_builder)"),
    ((SAME_MODEL, "x", {"gate": None}), f"{NAMED} (model_matches_builder), unknown reader (no reason recorded)"),
    (None, "unknown readers"), ((), "unknown readers"),
))
def test_the_obligation_and_one_open_point_name_every_reader(hops, named, tmp_path, monkeypatch):
    state, (path,), _ = _waiting(tmp_path, monkeypatch, hops=hops)
    outcome = runner.run(state)["outcomes"][0]
    record = _read(path)
    assert (record["status"], record["reason"], record.get("attempts") or 0) == ("pending", REASON, 0)
    assert outcome["action"] == "pending" and outcome["detail"] == record["reason_detail"]
    for part in (f"PR #{PR}", named, f"on head {HEAD[:8]}", "another model", "a provider that comes back"):
        assert part in record["reason_detail"]
    path.with_name("20261226-r.json").write_text(json.dumps({**record, "dispatch_id": "20261226-r"}), encoding="utf-8")
    (point,) = _points(state)  # two dispatches on one pull request are one point
    assert (point["kind"], point["outcome"]) == ("gate_without_reader", REASON)
    assert (point["pr_number"], point["gate"], point["head_sha"]) == (PR, NAMED, HEAD)
    assert point["reason"] == record["reason_detail"] and NAMED in point["reason"][:60]


def test_a_hundred_ticks_ask_again_and_count_nothing(tmp_path, monkeypatch):
    state, (path,), manager = _waiting(tmp_path, monkeypatch)
    ticks = count()  # a clock that moves: a write on every tick would change last_attempt_at
    monkeypatch.setattr(runner, "utc_now_iso", lambda: f"{datetime(2027, 1, 1) + timedelta(minutes=next(ticks)):%Y-%m-%dT%H:%M:%SZ}")
    _verdict(state, tmp_path, commit_sha=NEW_HEAD)  # the gate's own pass of another head is not judged
    runner.run(state)
    first = path.read_bytes()
    for _ in range(100):  # more than the 96 attempts after which a counted refusal ends
        runner.run(state)
    assert len(manager.calls) == 101 and path.read_bytes() == first and len(_points(state)) == 1
    # a provider that is back is an ordinary refusal again, with its first attempt
    _patch_runner(monkeypatch, _FakeReviewGateManager(state))
    runner.run(state)
    assert (_read(path)["reason"], _read(path)["attempts"], _points(state)) == ("gate_parked", 1, [])


@pytest.mark.parametrize("reader, fields, status", (
    ("deepseek_gate", {}, "fulfilled"), ("codex_gate", {}, "fulfilled"),
    ("deepseek_gate", {"commit_sha": NEW_HEAD}, "pending"), ("deepseek_gate", {"status": None}, "pending"),
))
def test_only_a_verdict_on_the_head_ends_the_wait(reader, fields, status, tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_REVIEW_GATE_TAKEOVER_CHAIN", "codex_gate,deepseek_gate")
    state, (path,), _ = _waiting(tmp_path, monkeypatch, gates=("codex_gate",))
    runner.run(state)
    _verdict(state, tmp_path, gate=reader, **fields)
    runner.run(state)
    assert _read(path)["status"] == status and len(_points(state)) == (status == "pending")


def test_a_new_head_takes_the_point_away_also_while_the_runner_waits(tmp_path, monkeypatch, gh):  # noqa: F811
    state, (path,), manager = _waiting(tmp_path, monkeypatch)
    runner.run(state)
    monkeypatch.setenv(QUIET, "120")
    runner.run(state)
    assert len(_points(state)) == 1  # a wait on the same head changes nothing
    gh.head, gh.dates[NEW_HEAD] = NEW_HEAD, gh.dates[HEAD]
    assert runner.run(state)["outcomes"][0]["deferred"] is True
    assert len(manager.calls) == 1 and _points(state) == [] and _read(path)["status"] == "pending"
    monkeypatch.setenv(QUIET, "0")
    runner.run(state)
    assert len(_points(state)) == 1
    monkeypatch.setattr(runner, "_pr_state_from_github", lambda *args, **kwargs: "CLOSED")
    runner.run(state)
    assert _points(state) == [] and _read(path)["status"] == "retired"


def test_a_wait_leaves_a_reason_about_an_unknown_head(tmp_path, monkeypatch, gh):  # noqa: F811
    state, (path,), _ = _waiting(tmp_path, monkeypatch, head=None)
    runner.run(state)
    points = _points(state)
    monkeypatch.setenv(QUIET, "120")
    assert runner.run(state)["outcomes"][0]["deferred"] is True
    assert _read(path)["reason"] == REASON and len(points) == 1 and _points(state) == points


@pytest.mark.parametrize("gate, pr", (("kimi_gate", PR), (NAMED, PR + 1)))
def test_the_exhausted_record_of_another_seat_keeps_the_command(gate, pr, tmp_path, monkeypatch):
    state, _, _ = _project(tmp_path, monkeypatch)
    monkeypatch.setenv(KEY, NAMED)
    monkeypatch.setenv("VNX_DEFAULT_REVIEW_STACK", f"codex_gate,{NAMED}")
    _NoReader(state, [SAME_MODEL], HEAD).request_and_execute(pr_number=pr, review_stack=[gate])
    detail = runner.run(state)["outcomes"][0]["detail"]
    assert "Ask for that reading with" in detail and REASON not in detail


def test_a_gate_at_its_cap_keeps_the_cap_reason_and_counts_no_attempt(tmp_path, monkeypatch):
    """The walk reads the cap from this reason; another one would start a third run."""
    cap = "verdict_without_findings_retry_cap"
    state, (path,), _ = _waiting(tmp_path, monkeypatch, hops=({"gate": NAMED, "reason": cap},))
    runs = {"head_sha": HEAD, "reviewer_runs": 2, "last_reason": "verdict_without_findings"}
    runner.update_obligation(path, head_runs=runs, reason=cap)
    runner.run(state)
    assert (_read(path)["reason"], _read(path).get("attempts") or 0) == (cap, 0)
    assert [point["kind"] for point in _points(state)] == ["gate_retry_cap"] and REASON in _read(path)["reason_detail"]


@pytest.mark.parametrize("head, left", ((HEAD, True), (NEW_HEAD, False), (None, False), ("", False), (5, False)))
def test_the_waiting_gate_says_it_about_this_head_only(head, left, tmp_path, monkeypatch):
    state, (path, _), _ = _waiting(tmp_path, monkeypatch, gates=(NAMED, "codex_gate"), head=head)
    monkeypatch.setenv(KEY, NAMED)
    monkeypatch.setenv("VNX_DEFAULT_REVIEW_STACK", f"codex_gate,{NAMED}")
    runner.run(state)
    waiting = next(o for o in runner.run(state)["outcomes"] if o["gate"] == "codex_gate")["detail"]
    assert (REASON in waiting and "model_matches_builder" in waiting) is left
    assert ("Ask for that reading with" in waiting) is not left
    assert ("unknown head" in _read(path)["reason_detail"]) is (head not in (HEAD, NEW_HEAD))


def _door(state):
    """What the seats decide and, apart from that, what is written."""
    found, _, hint = _evaluate(state)
    with pytest.MonkeyPatch.context() as patch:  # readiness asks for its own seats; give it this evaluation
        patch.setattr(rse, "evaluate_review_seats", lambda *args, **kwargs: found)
        lines = pr_readiness.collect_gate_evidence(PR, [], state, branch="dispatch/q", head_sha=HEAD)
    decided = ([(f.seat, f.filled) for f in found.fills], found.go, [(line.gate, line.verdict) for line in lines])
    return decided, hint, str(found.message), {line.gate: line for line in lines}[NAMED]


@pytest.mark.parametrize("head", (HEAD, NEW_HEAD, None, "", 5))
def test_the_door_names_the_passed_over_readers_and_decides_the_same(head, tmp_path, monkeypatch):
    state, _, _ = _project(tmp_path, monkeypatch)
    without = _door(state)[0]
    _NoReader(state, [SAME_MODEL], head).request_and_execute(pr_number=PR, review_stack=[NAMED])
    decided, hint, message, line = _door(state)
    assert decided == without
    assert (REASON in hint and f"{NAMED} (model_matches_builder)" in hint) is (head != NEW_HEAD)
    assert (f"on head {HEAD[:8]}" in hint) is (head == HEAD)
    assert line.verdict == "NO-GO" and hint in line.message and hint in message


@pytest.mark.parametrize("fields", ({}, FAIL))
def test_a_seat_with_a_verdict_gets_no_such_hint(fields, tmp_path, monkeypatch):
    state, _, _ = _project(tmp_path, monkeypatch)
    _verdict(state, tmp_path, **fields)
    _NoReader(state, [SAME_MODEL], HEAD).request_and_execute(pr_number=PR, review_stack=[NAMED])
    assert REASON not in _evaluate(state)[2]
