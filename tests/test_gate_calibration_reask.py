"""ADR-102: the seat's half of a calibration re-ask: detection, booking, refusals, round row."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import calibration_answer as ca
import gate_calibration as gc
import gate_recorder
from gate_artifacts import materialize_artifacts
from test_gate_artifacts_verdict_block import env  # noqa: F401

SECRET = "sk-" + "a1b2c3d4e5f6a7b8c9d0"
F1 = {"severity": "warning", "message": "promote lacks a permission check", "file_path": "p.py", "line": 3}
F2 = {"severity": "low", "message": "naming", "file_path": "q.py", "line": 9}
RAISED = {**F1, "severity": "error"}


def _calibrate(tmp_path, answer, findings=(F1, F2), name="a.json"):
    calls = []

    def ask(prompt):
        calls.append(prompt)
        if isinstance(answer, BaseException):
            raise answer
        return answer
    booking = gc.calibrate(
        path=tmp_path / name, execution_id="e1", original_verdict="fail", findings=list(findings),
        ask=ask, read_findings=lambda text: json.loads(text),
    )
    return booking, calls


def _book(env, booking):  # noqa: F811
    report = env["reports_dir"] / "pr-7-glm_gate.md"
    stdout = "Reviewed.\n\n```json\n" + json.dumps({"verdict": "fail", "findings": [F1, F2]}) + "\n```\n"
    payload = {"gate": "glm_gate", "status": "requested", "provider": "glm-harness", "branch": "dispatch/t",
               "pr_number": 7, "review_mode": "per_pr", "risk_class": "medium", "changed_files": ["p.py"],
               "requested_at": "20260917T085500Z", "prompt": "Review", "dispatch_id": "glm-gate-pr7-1789636345",
               "model": "glm-5.2", "report_path": str(report)}
    result = materialize_artifacts(
        gate="glm_gate", pr_number=7, pr_id="", stdout=stdout, request_payload=payload, duration_seconds=1.0,
        requests_dir=env["requests_dir"], results_dir=env["results_dir"], reports_dir=env["reports_dir"],
        calibration=booking,
    )
    return result, report


def test_raised_to_blocking_books_fail_with_the_findings(tmp_path, env):  # noqa: F811
    booking, calls = _calibrate(tmp_path, json.dumps([RAISED, F2]))
    assert len(calls) == 1 and booking.outcome == "fail"
    result, _ = _book(env, booking)
    assert result["status"] == "completed" and result["findings"][0]["severity"] == "error"
    assert result["blocking_findings"]
    assert result["calibration"] == {"original_verdict": "fail", "reask_attempted": True, "reask_result": "raised_to_blocking"}


def test_confirmed_advisory_books_pass(tmp_path, env):  # noqa: F811
    booking, _ = _calibrate(tmp_path, json.dumps([F1, F2]))
    result, _ = _book(env, booking)
    assert result["status"] == "completed" and not result["blocking_findings"] and result["advisory_findings"]


@pytest.mark.parametrize("answer,reason", [
    ("[]", "empty_answer"), (json.dumps([F1]), "finding_dropped"),
    (json.dumps([F1, F2, {**F2, "message": "new"}]), "finding_added"),
    (json.dumps([{**F1, "severity": "wow"}, F2]), "unknown_severity"),
])
def test_refused_answer_is_unavailable(tmp_path, answer, reason):
    booking, _ = _calibrate(tmp_path, answer)
    assert booking.outcome == "unavailable" and booking.reason == f"calibration_refused:{reason}"
    assert booking.record["reask_result"] == f"refused:{reason}"


@pytest.mark.parametrize("answer", [RuntimeError("provider down"), "not json"])
def test_reask_that_did_not_run_is_unavailable(tmp_path, answer):
    booking, _ = _calibrate(tmp_path, answer)
    assert booking.outcome == "unavailable" and booking.reason == "calibration_not_run"
    assert booking.record["reask_result"] == "not_run"
    assert {"calibration_not_run", "calibration_refused"} <= gate_recorder.EXECUTION_FAILURE_REASONS


def test_restart_with_an_attempt_and_no_result_never_asks_again(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        _calibrate(tmp_path, KeyboardInterrupt())
    booking, calls = _calibrate(tmp_path, json.dumps([F1, F2]))
    assert calls == [] and booking.reason == "calibration_refused:unknown" and booking.outcome == "unavailable"


def test_second_restart_of_the_same_execution_never_asks_and_never_passes(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        _calibrate(tmp_path, KeyboardInterrupt())
    good = json.dumps([F1, F2])
    for _ in range(2):
        booking, calls = _calibrate(tmp_path, good)
        assert calls == [] and booking.outcome == "unavailable"
        assert booking.reason == "calibration_refused:unknown"


def test_corrupt_attempt_file_counts_as_an_open_attempt(tmp_path):
    (tmp_path / "a.json").write_text("{not json")
    booking, calls = _calibrate(tmp_path, json.dumps([F1, F2]))
    assert calls == [] and booking.outcome == "unavailable"


@pytest.mark.parametrize("canonical,findings,parsed,blocking,expected", [
    ("fail", [F1], True, [], True), ("blocked", [F1], True, [], True),
    ("fail", [], True, [], False), ("pass", [F1], True, [], False), ("fail", [RAISED], True, [RAISED], False),
    ("bogus", [F1], True, [], False), ("fail", [F1], False, [], False),
])
def test_case_detection(canonical, findings, parsed, blocking, expected):
    assert gc.is_calibration_case(canonical, findings, parsed, blocking) is expected


def test_secret_in_a_finding_is_redacted_in_the_prompt_and_the_record(tmp_path):
    booking, calls = _calibrate(tmp_path, RuntimeError("down"), findings=[{**F1, "message": f"leaks {SECRET}"}])
    assert SECRET not in calls[0] and "leaks" in calls[0]
    assert SECRET not in json.dumps(booking.record)


def test_materialize_without_calibration_is_unchanged(env):  # noqa: F811
    result, _ = _book(env, None)
    unavailable, _ = _calibrate(Path(env["state_dir"]), RuntimeError("down"))
    assert gc.apply_booking(unavailable, [F1], "fail") == gc.apply_booking(None, [F1], "fail") == ([F1], "fail")
    assert "calibration" not in result


def test_completed_attempt_of_the_same_execution_is_not_asked_again(tmp_path):
    first, calls = _calibrate(tmp_path, json.dumps([RAISED, F2]))
    second, again = _calibrate(tmp_path, RuntimeError("must not be called"))
    assert len(calls) == 1 and again == [] and second == first and second.outcome == "fail"
    other = gc.calibrate(path=tmp_path / "a.json", execution_id="e2", original_verdict="fail", findings=[F1, F2],
                         ask=lambda p: json.dumps([F1, F2]), read_findings=json.loads)
    assert other.outcome == "pass"


@pytest.mark.parametrize("answer,reason,detail", [
    (RuntimeError("down"), "calibration_not_run", "calibration_not_run"),
    ("[]", "calibration_refused", "calibration_refused:empty_answer"),
])
def test_unavailable_booking_books_unavailable_with_the_record(tmp_path, env, answer, reason, detail):  # noqa: F811
    booking, _ = _calibrate(tmp_path, answer)
    result, _ = _book(env, booking)
    assert result["status"] == "unavailable" and result["reason"] == reason and result["reason_detail"] == detail
    assert result["calibration"] == booking.record
    assert not result.get("blocking_findings") and not result.get("findings")
    assert "verdict_without_blocking_finding" not in json.dumps(result)
