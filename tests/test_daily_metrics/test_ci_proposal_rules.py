"""M4b: proposal rules for the CI attempt metrics (ADR-097 section 4)."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from daily_metrics import proposal_ledger as ledger
from daily_metrics import proposal_rules as rules
from daily_metrics.sources import ci_attempts as ca

DAY = date(2026, 11, 20)
JOB = "pytest-shard-3"


def _scalar(value, n, samples=None, details=None):
    body = dict(details or {})
    if samples is not None:
        body["samples"] = samples
    return {"kind": "scalar", "value": value, "source": "fixture",
            "sample_size": n, "details": body}


def _metrics(value, n, job=JOB):
    quant = lambda v: _scalar(v, n, [v] * n)  # noqa-free helper
    return {
        ca.WALL_P50: quant(value["p50"]), ca.WALL_P90: quant(value["p90"]),
        ca.RED_SHARE: _scalar(value["red"], n), ca.RETRY_SHARE: _scalar(value["retry"], n),
        ca.REPAIR_ROUNDS: _scalar(value["repair"], n),
        ca.CRITICAL_SHARE: _scalar(0.5, n, details={"job": job}),
    }


BASE = {"p50": 300.0, "p90": 600.0, "red": 0.10, "retry": 0.05, "repair": 1.0}
BAD = {"p50": 421.0, "p90": 901.0, "red": 0.26, "retry": 0.16, "repair": 1.5}


def _days(full=7, day_value=BAD, n=8, drop=None):
    days = {}
    for offset in range(1, 8):
        if offset > full:
            continue
        metrics = _metrics(BASE, n)
        if drop == offset:
            del metrics[ca.WALL_P90]
        days[DAY - timedelta(days=offset)] = {"status": "final", "metrics": metrics}
    days[DAY] = {"status": "final", "metrics": _metrics(day_value, n)}
    return days


def _keys(evaluation):
    return {c.key for c in evaluation.candidates}


def test_six_full_days_skip_and_seven_trigger():
    six = rules.evaluate(DAY, _days(full=6))
    assert _keys(six) == set()
    assert six.skipped[ca.WALL_P50] == rules.BASELINE_NOT_FULL == "baseline_not_full"
    assert _keys(rules.evaluate(DAY, _days(full=7))) == {
        ca.WALL_P50, ca.WALL_P90, ca.RED_SHARE, ca.RETRY_SHARE, ca.REPAIR_ROUNDS}


def test_missing_metric_inside_window_is_not_full():
    evaluation = rules.evaluate(DAY, _days(drop=3))
    assert evaluation.skipped[ca.WALL_P90] == rules.BASELINE_NOT_FULL
    assert ca.WALL_P90 not in _keys(evaluation)
    assert ca.WALL_P50 in _keys(evaluation)


def test_non_final_or_non_numeric_window_day_is_not_full():
    days = _days()
    days[DAY - timedelta(days=2)]["status"] = "provisional"
    days[DAY - timedelta(days=4)]["metrics"][ca.RED_SHARE]["value"] = None
    days[DAY - timedelta(days=5)]["metrics"][ca.RETRY_SHARE]["value"] = "x"
    ev = rules.evaluate(DAY, days)
    assert ev.skipped[ca.WALL_P50] == rules.BASELINE_NOT_FULL
    assert ev.skipped[ca.RED_SHARE] == rules.BASELINE_NOT_FULL
    assert ev.skipped[ca.RETRY_SHARE] == rules.BASELINE_NOT_FULL


@pytest.mark.parametrize("metric_id, field, at, below", [
    (ca.WALL_P50, "p50", 420.0, 419.0),
    (ca.WALL_P90, "p90", 900.0, 899.0),
    (ca.RED_SHARE, "red", 0.25, 0.24),
    (ca.RETRY_SHARE, "retry", 0.16, 0.14),
    (ca.REPAIR_ROUNDS, "repair", 1.5, 1.4),
])
def test_each_row_triggers_past_threshold_not_below(metric_id, field, at, below):
    quiet = {**BASE}
    assert metric_id in _keys(rules.evaluate(DAY, _days(day_value={**quiet, field: at})))
    just_below = rules.evaluate(DAY, _days(day_value={**quiet, field: below}))
    assert just_below.skipped[metric_id] == rules.BELOW_TRIGGER


def test_day_minimum_and_critical_share_has_no_row():
    ev = rules.evaluate(DAY, _days(n=7))
    assert ev.skipped[ca.WALL_P50] == rules.SAMPLE_TOO_SMALL
    assert ca.REPAIR_ROUNDS in _keys(ev)  # its minimum is 5 merged PRs
    assert rules.evaluate(DAY, _days(n=4)).skipped[ca.REPAIR_ROUNDS] == rules.SAMPLE_TOO_SMALL
    assert ev.skipped[ca.CRITICAL_SHARE] == rules.NO_RULE


def test_deliverable_validates_and_names_the_critical_job():
    ev = rules.evaluate(DAY, _days())
    assert ev.candidates
    for c in ev.candidates:
        event = {"event": "proposed", "proposal_id": "x", "deliverable": c.deliverable}
        ledger._validate_deliverable(event)
        assert c.deliverable["track"] == "ci-cost-and-merge-cadence"
        assert c.metric_id in c.deliverable["title"]
        assert c.expected_effect
        assert (JOB in c.deliverable["title"]) == (c.metric_id in (ca.WALL_P50, ca.WALL_P90))


def test_wall_title_says_unknown_when_job_is_missing():
    days = _days()
    days[DAY]["metrics"][ca.CRITICAL_SHARE] = _scalar(None, 8, details={})
    cand = next(c for c in rules.evaluate(DAY, days).candidates if c.key == ca.WALL_P90)
    assert "critical-path job unknown" in cand.deliverable["title"]


def test_cap_of_three_with_five_ci_and_two_older_candidates(tmp_path):
    older = [rules.Candidate(key=f"merges:{n}", metric_id="merges", seat=None, value=1.0,
                             baseline=9.0, baseline_n=7, day_n=9, exceedance=0.5) for n in "ab"]
    candidates = list(rules.evaluate(DAY, _days()).candidates) + older
    assert len(candidates) == 7
    path = tmp_path / "proposals.ndjson"
    written = ledger.append_proposals(path, project_id="p", metric_day=DAY, candidates=candidates,
                                      rule_version=rules.RULE_VERSION, recorded_at="2026-11-21T04:00:00Z")
    assert len(written) == 3
    events = [e for e in ledger.read_events(path) if e["event"] == "proposed"]
    assert len(events) == 3
    ci = [e for e in events if e["metric_id"] in ca.IDS]
    assert ci and all(e["expected_effect"] and e["deliverable"]["track"] for e in ci)


def test_older_rule_event_has_no_deliverable_or_effect(tmp_path):
    older = rules.Candidate(key="merges", metric_id="merges", seat=None, value=1.0,
                            baseline=9.0, baseline_n=7, day_n=9, exceedance=0.5)
    path = tmp_path / "proposals.ndjson"
    ledger.append_proposals(path, project_id="p", metric_day=DAY, candidates=[older],
                            rule_version=rules.RULE_VERSION, recorded_at="2026-11-21T04:00:00Z")
    event = json.loads(path.read_text().splitlines()[0])
    assert "deliverable" not in event and "expected_effect" not in event
    assert all(r.min_full_days is None for k, r in rules.RULES.items() if k not in ca.IDS)
