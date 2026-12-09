"""ADR-102: a seat that says fail with nothing blocking is asked back once, on both runner paths."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import gate_calibration
import gate_runner
import review_rounds
import stop_conditions
from gate_runner import GateRunner
from test_k2b_b_gate_cost_lines import CODEX_STREAM, _codex_result, store  # noqa: F401
from test_oi2066_harness_lane_timeout_booking import _payload, _recording_factory, gate_dirs, isolated_config  # noqa: F401

SECRET = "sk-" + "a1b2c3d4e5f6a7b8c9d0"
F1 = {"severity": "warning", "message": "promote lacks a permission check", "file_path": "p.py", "line": 3}
F2 = {"severity": "low", "message": "naming", "file_path": "q.py", "line": 9}
BOOM = RuntimeError("provider down")


def verdict(findings, v="fail"):
    return json.dumps({"verdict": v, "findings": findings, "residual_risk": "none"})


def raised(*fs):
    return verdict([{**fs[0], "severity": "error"}, *fs[1:]])


def _stream(text):
    out = []
    for line in CODEX_STREAM.splitlines():
        rec = json.loads(line)
        if rec.get("item", {}).get("id") == "item_2":
            rec["item"]["text"] = text
        out.append(json.dumps(rec))
    return "\n".join(out) + "\n"


class Seat:
    """Drives one seat run with the provider patched; ``calls`` holds every prompt sent."""

    def __init__(self, path, request):
        self.path, self.request, self.calls = path, request, []

    def run(self, replies):
        replies = list(replies)

        def provider(prompt):
            self.calls.append(prompt)
            reply = replies.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply
        return getattr(self, "_" + self.path)(provider)

    def _codex(self, provider):
        def fake(runner, **kw):
            text = provider(kw["prompt"])
            return _codex_result(stream=_stream(text)) if text != "exit1" else {**_codex_result(), "status": "failed", "reason": "exit_nonzero", "stdout": ""}
        self.request.monkeypatch.setattr(GateRunner, "_run_with_stall_detection", fake)
        s = self.request.store
        payload = {"gate": "codex_gate", "status": "requested", "provider": "codex", "branch": "dispatch/t", "pr_number": 7,
                   "pr_id": "PR-7", "commit_sha": "abc1234", "report_path": str(s.reports / "pr-7-codex_gate.md"),
                   "prompt": "Review", "codex_launch": {"model": "m", "reasoning_effort": "medium"}}
        return GateRunner(state_dir=s.state, reports_dir=s.reports)._run_subprocess_path(
            gate="codex_gate", binary="codex", prompt="Review", pr_number=7, pr_id="PR-7", request_payload=payload)

    def _glm(self, provider):
        def behaviour(call, _t):
            text = provider(call["instruction"])
            if text == "exit1":
                return "---\nexit_code: 1\n---\nAPI Error"
            return f"Reviewed.\n\n```json\n{text}\n```\n"
        factory, _calls = _recording_factory(behaviour)
        self.request.monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        self.request.monkeypatch.setattr(GateRunner, "_fetch_gh_pr_diff", staticmethod(lambda _pr: "diff --git a/x b/x\n+ok\n"))
        g = self.request.gate_dirs
        return GateRunner(state_dir=g["state"], reports_dir=g["reports"]).run(
            gate="glm_gate", request_payload=_payload("glm_gate", 7, g["reports"]), pr_number=7)


@pytest.fixture(params=["codex", "glm"])
def seat(request, monkeypatch, tmp_path):
    ns = type("R", (), {})()
    ns.monkeypatch = monkeypatch
    if request.param == "codex":
        ns.store = request.getfixturevalue("store")
        monkeypatch.setattr(gate_runner, "create_gate_worktree", lambda **kw: tmp_path)
        monkeypatch.setattr(gate_runner, "remove_gate_worktree", lambda *a, **kw: None)
    else:
        ns.gate_dirs = request.getfixturevalue("gate_dirs")
    return Seat(request.param, ns)


def _line(record):
    return review_rounds.line_from_payload(record, gate=record["gate"], project_id="vnx-dev")


def test_reask_raises_to_blocking_books_fail_with_the_findings(seat):
    rec = seat.run([verdict([F1, F2]), raised(F1, F2)])
    assert len(seat.calls) == 2 and rec["status"] == "completed"
    assert [f["severity"] for f in rec["findings"]] == ["error", "low"]
    assert not any("verdict_without_blocking_finding" in f["message"] for f in rec["findings"])
    assert rec["blocking_findings"] and _line(rec).verdict == "fail"
    assert _line(rec).calibration == {"original_verdict": "fail", "reask_attempted": True, "reask_result": "raised_to_blocking"}
    assert "booked outcome: `fail`" in Path(rec["report_path"]).read_text()


def test_reask_confirms_advisory_books_pass(seat):
    rec = seat.run([verdict([F1]), verdict([F1])])
    assert rec["status"] == "completed" and not rec["blocking_findings"] and rec["advisory_findings"]
    assert _line(rec).verdict == "pass" and _line(rec).calibration["reask_result"] == "confirmed_advisory"
    report = Path(rec["report_path"]).read_text()
    assert "booked outcome: `pass`" in report and report.rstrip().endswith("```")


@pytest.mark.parametrize("failure", [BOOM, "exit1"])
def test_reask_that_did_not_run_is_unavailable(seat, failure):
    rec = seat.run([verdict([F1]), failure])
    assert rec["status"] == "unavailable" and rec["reason"] == "calibration_not_run"
    assert rec["calibration"]["reask_result"] == "not_run"


@pytest.mark.parametrize("answer,reason", [
    (verdict([]), "empty_answer"), (verdict([F1]), "finding_dropped"),
    (verdict([F1, F2, {**F2, "message": "new"}]), "finding_added"), (verdict([{**F1, "severity": "wow"}, F2]), "unknown_severity"),
])
def test_refused_answer_is_unavailable(seat, answer, reason):
    rec = seat.run([verdict([F1, F2]), answer])
    assert rec["status"] == "unavailable" and rec["reason"] == "calibration_refused"
    assert rec["reason_detail"] == f"calibration_refused:{reason}"


def test_restart_with_an_attempt_and_no_result_never_asks_again(seat):
    with pytest.raises(KeyboardInterrupt):
        seat.run([verdict([F1]), KeyboardInterrupt()])
    seat.calls.clear()
    rec = seat.run([verdict([F1])])
    assert len(seat.calls) == 1 and rec["status"] == "unavailable"
    assert rec["reason_detail"] == "calibration_refused:unknown"


@pytest.mark.parametrize("first", [verdict([]), verdict([F1], "pass"), verdict([{**F1, "severity": "error"}]), verdict([F1], "bogus")])
def test_outside_the_case_nothing_is_asked(seat, first):
    rec = seat.run([first])
    assert len(seat.calls) == 1 and rec.get("calibration") is None


def test_zero_findings_with_fail_stays_verdict_without_findings(seat):
    assert seat.run([verdict([])])["reason"] == "verdict_without_findings"


def test_secret_in_a_finding_is_redacted_in_the_prompt_and_the_round_row(seat):
    rec = seat.run([verdict([{**F1, "message": f"leaks {SECRET}"}]), BOOM])
    assert SECRET not in seat.calls[1] and "leaks" in seat.calls[1]
    assert SECRET not in json.dumps(rec["calibration"])


def test_old_round_line_without_calibration_parses_and_history_is_recognised():
    base = {"project_id": "p", "pr_number": 1, "head_sha": "h", "seat": "s", "verdict": "pass", "blocking_count": 0}
    line = review_rounds.RoundLine.from_dict(base)
    assert line.calibration is None and "calibration" not in line.to_dict()
    rec = {"original_verdict": "fail", "reask_attempted": True, "reask_result": "confirmed_advisory"}
    assert review_rounds.RoundLine.from_dict({**base, "calibration": rec}).to_dict()["calibration"] == rec
    with pytest.raises(ValueError):
        review_rounds.RoundLine.from_dict({**base, "calibration": "x"})
    assert stop_conditions._is_synthetic_verdict_entry({"message": "verdict_without_blocking_finding: x"})
    assert gate_calibration.build_prompt([F1]).count("BEGIN") == 1
