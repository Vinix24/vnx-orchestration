"""Validator and booking rule for a calibration answer (ADR-102)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import pytest

import calibration_answer as ca
import gate_artifacts


def F(msg, sev="warning", path="a.py", line=1):
    return {"severity": sev, "message": msg, "file_path": path, "line": line}


ORIG = [F("one"), F("two", path="b.py", line=7)]


def test_one_severity_raised_is_valid():
    ans = [F("one", "error"), F("two", path="b.py", line=7)]
    v = ca.validate_calibration_answer(ORIG, ans)
    assert v.reason is None
    assert [f["severity"] for f in v.findings] == ["error", "warning"]


@pytest.mark.parametrize("answer,reason", [
    ([F("one")], ca.REFUSAL_DROPPED),
    ([*ORIG, F("three")], ca.REFUSAL_ADDED),
    ([], ca.REFUSAL_EMPTY),
    (None, ca.REFUSAL_EMPTY),
    ([F("one", "bogus"), ORIG[1]], ca.REFUSAL_UNKNOWN_SEVERITY),
    ([{"message": "one", "file_path": "a.py", "line": 1}, ORIG[1]], ca.REFUSAL_UNKNOWN_SEVERITY),
    (["x", "y"], ca.REFUSAL_MALFORMED),
    ([F("one"), F("one")], ca.REFUSAL_DROPPED),
])
def test_refusals(answer, reason):
    v = ca.validate_calibration_answer(ORIG, answer)
    assert v.findings is None and v.reason == reason


def test_empty_original_refused():
    assert ca.validate_calibration_answer([], [F("x")]).findings is None


def test_secret_compares_after_redaction():
    secret = "token=ghp_" + "a" * 36
    orig = [F(f"leaked {secret}")]
    redacted = ca.redact_findings(orig)
    assert secret not in redacted[0]["message"]
    # the answer echoes the redacted form: still the same finding
    v = ca.validate_calibration_answer(orig, [{**redacted[0], "severity": "error"}])
    assert v.reason is None and v.findings[0]["message"] == orig[0]["message"]
    # and the raw form matches too
    assert ca.validate_calibration_answer(orig, [F(f"leaked {secret}", "error")]).reason is None


def test_scale_matches_classify_findings():
    for sev in ca.KNOWN_SEVERITIES:
        blocking, _ = gate_artifacts._classify_findings([F("x", sev)])
        assert bool(blocking) == (sev in ca.BLOCKING_SEVERITIES)


def test_book_raised_fails():
    v = ca.validate_calibration_answer(ORIG, [F("one", "error"), ORIG[1]])
    b = ca.book_calibration("fail", ORIG, v)
    assert b.outcome == "fail"
    assert b.record == {"original_verdict": "fail", "reask_attempted": True, "reask_result": "raised_to_blocking"}


def test_book_confirmed_advisory_passes():
    b = ca.book_calibration("fail", ORIG, ca.validate_calibration_answer(ORIG, ORIG))
    assert b.outcome == "pass" and b.record["reask_result"] == "confirmed_advisory"


def test_book_refused_unavailable():
    v = ca.validate_calibration_answer(ORIG, [])
    b = ca.book_calibration("fail", ORIG, v)
    assert b.outcome == "unavailable" and b.record["reask_result"] == f"refused:{ca.REFUSAL_EMPTY}"
    assert b.findings == ORIG


@pytest.mark.parametrize("bad", [None, "pass", (None, None), ca.Validation(None, None)])
def test_book_not_run_or_unknown_never_pass(bad):
    b = ca.book_calibration("fail", ORIG, bad)
    assert b.outcome == "unavailable"


def test_permission_hole_3318_shape_books_fail():
    hole = [F("light track promotable without a plan: permission hole", path="promote.py", line=40)]
    v = ca.validate_calibration_answer(hole, [{**hole[0], "severity": "error"}])
    assert ca.book_calibration("fail", hole, v).outcome == "fail"


def test_synthetic_entry_still_recognised():
    import stop_conditions
    entry = gate_artifacts._with_verdict_entry([F("w")], "fail", "fail")[-1]
    assert stop_conditions._is_synthetic_verdict_entry(entry)
