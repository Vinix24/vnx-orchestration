"""ADR-097 section 4 / M4a: attempt metrics from ci_runs.ndjson with a 7-day baseline."""

from __future__ import annotations

import importlib
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

PROJECT = "proj"
DAY = date(2026, 11, 23)
NOW = datetime(2026, 11, 25, 4, tzinfo=timezone.utc)
SEATS = frozenset({"codex_gate", "deepseek_gate"})
P50, P90 = "ci_attempt_wall_seconds_p50", "ci_attempt_wall_seconds_p90"
CRIT, RED, RETRY = "ci_critical_path_job_share", "ci_red_share", "ci_retry_pass_share"
REPAIR = "ci_red_repair_rounds_per_merged_pr"
ATTEMPT_IDS = (P50, P90, CRIT, RED, RETRY)


@pytest.fixture()
def attempts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    module = importlib.import_module("daily_metrics.sources.ci_attempts")
    monkeypatch.setattr(module, "ledger_seat_gates", lambda: SEATS)
    return module


@pytest.fixture()
def central(tmp_path):
    path = tmp_path / ".vnx-data" / PROJECT
    (path / "state").mkdir(parents=True)
    return path


def wrap(value=None, reason=None):
    return {"value": value, "source": "fixture", "unknown_reason": reason}


def make(run_id, *, attempt=1, conclusion="success", wall=100, job="build", pr=7, head="a",
         retry=(), start="2026-11-23T10:00:00Z", **changes):
    """A real ci_run/1 record: it passes ``ci_runs.validate_record`` before it is returned."""
    from daily_metrics.sources import ci_runs

    record = dict(
        schema="ci_run/1", project_id=PROJECT, repository="org/repo", pr_id=pr,
        pr_id_unknown_reason=None, head_sha=head * 40, run_id=run_id, run_attempt=attempt,
        event="pull_request", status="completed", run_started_at=start, day=start[:10],
        collected_at="2026-11-25T04:00:00+00:00",
        wall_seconds=wrap(wall), queue_seconds=wrap(5),
        critical_path_job=wrap({"id": 1, "name": job}) if job else wrap(reason="source_missing"),
        conclusion=wrap(conclusion) if conclusion else wrap(reason="source_missing"),
        failed_tests=wrap([]), retry_pass_tests=wrap(sorted(retry)))
    record.update(changes)
    ci_runs.validate_record(record)
    return record


def write(central, records):
    (central / "state" / "ci_runs.ndjson").write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def metrics(attempts, central, records):
    write(central, records)
    return attempts.attempt_metrics(PROJECT, DAY)


def test_wall_quantiles_use_only_green_first_attempts(attempts, central):
    got = metrics(attempts, central, [
        make(1, wall=100), make(2, wall=200), make(3, wall=300),
        make(4, wall=9000, attempt=2),           # a green rerun stays out
        make(5, wall=8000, conclusion="failure"),  # a red first attempt stays out
    ])
    assert got[P50].value == 200 and got[P90].value == pytest.approx(280)
    assert got[P50].sample_size == 3 and got[P50].details["samples"] == [100.0, 200.0, 300.0]
    assert got[P50].details["population_rule"] == "conclusion == success and run_attempt == 1"


def test_wall_is_unknown_when_a_first_attempt_conclusion_is_unknown(attempts, central):
    got = metrics(attempts, central, [make(1), make(2, conclusion=None)])
    assert got[P50].value is None and got[P50].unknown_reason == "wall_unknown_for_1_attempts"
    assert got[P50].details["samples"] == [100.0]


def test_wall_without_green_first_attempt_is_unknown_not_zero(attempts, central):
    got = metrics(attempts, central, [make(1, conclusion="failure")])
    assert got[P50].value is None and got[P50].unknown_reason == "no_green_first_attempts"


def test_critical_path_share_with_a_tie_takes_the_first_name(attempts, central):
    got = metrics(attempts, central, [
        make(1, job="lint"), make(2, job="build"), make(3, job="build"), make(4, job="lint")])
    assert got[CRIT].value == 0.5
    assert got[CRIT].details["job"] == "build" and got[CRIT].details["tie_rule"]
    assert got[CRIT].details["counts"] == {"build": 2, "lint": 2}


def test_critical_path_with_an_unknown_job_is_unknown(attempts, central):
    got = metrics(attempts, central, [make(1), make(2, job=None)])
    assert got[CRIT].value is None
    assert got[CRIT].unknown_reason == "critical_path_unknown_for_1_attempts"


def test_red_share_shows_cancelled_and_counts_it_in_the_denominator(attempts, central):
    got = metrics(attempts, central, [
        make(1, conclusion="failure"), make(2, conclusion="timed_out"),
        make(3), make(4, conclusion="cancelled")])
    assert got[RED].value == 0.5 and got[RED].sample_size == 4
    assert got[RED].details["other_conclusions"] == {"cancelled": 1}


def test_red_share_with_an_unknown_conclusion_is_none_with_bounds(attempts, central):
    got = metrics(attempts, central, [make(1, conclusion="failure"), make(2), make(3, conclusion=None)])
    assert got[RED].value is None and got[RED].unknown_reason == "conclusion_unknown_for_1_attempts"
    assert got[RED].details["bounds"] == [pytest.approx(1 / 3), pytest.approx(2 / 3)]


def test_retry_pass_share_known(attempts, central):
    got = metrics(attempts, central, [make(1, retry=["t::a"]), make(2), make(3), make(4)])
    assert got[RETRY].value == 0.25 and got[RETRY].sample_size == 4


def test_retry_pass_share_is_none_when_one_attempt_is_not_configured(attempts, central):
    unread = make(2, retry_pass_tests=wrap(reason="junit_not_configured"))
    got = metrics(attempts, central, [make(1, retry=["t::a"]), unread])
    assert got[RETRY].value is None
    assert got[RETRY].unknown_reason == "retry_pass_unknown_for_1_attempts"
    assert got[RETRY].details["unknown_reasons"] == {"junit_not_configured": 1}


def test_a_missing_file_is_unknown_on_all_five_not_zero(attempts, central):
    got = attempts.attempt_metrics(PROJECT, DAY)
    assert all(got[i].value is None and got[i].unknown_reason == "ci_runs_missing" for i in ATTEMPT_IDS)


def test_an_unreadable_file_is_unknown_on_all_five(attempts, central):
    (central / "state" / "ci_runs.ndjson").write_text("{not json\n", encoding="utf-8")
    got = attempts.attempt_metrics(PROJECT, DAY)
    assert all(got[i].value is None and got[i].unknown_reason == "ci_runs_unreadable" for i in ATTEMPT_IDS)


def test_a_day_without_attempts_is_unknown(attempts, central):
    got = metrics(attempts, central, [make(1, start="2026-11-22T10:00:00Z")])
    assert all(got[i].unknown_reason == "no_ci_attempts_on_day" for i in ATTEMPT_IDS)


def beacon(central, text):
    (central / "health").mkdir(exist_ok=True)
    (central / "health" / "ci_runs.json").write_text(text, encoding="utf-8")


def test_an_incomplete_beacon_covering_the_day_blocks_every_metric(attempts, central):
    beacon(central, json.dumps({"details": {
        "coverage": "incomplete", "reason": "rate_limited", "range": ["2026-11-20", "2026-11-24"]}}))
    got = metrics(attempts, central, [make(1)])
    assert all(got[i].value is None and got[i].unknown_reason == "ci_runs_incomplete" for i in ATTEMPT_IDS)
    assert got[RED].details["ci_runs_writer_reason"] == "rate_limited"


def test_an_incomplete_beacon_for_other_days_and_a_corrupt_beacon(attempts, central):
    beacon(central, json.dumps({"details": {
        "coverage": "incomplete", "range": ["2026-11-01", "2026-11-05"]}}))
    assert metrics(attempts, central, [make(1)])[RED].value == 0.0
    beacon(central, "{broken")
    got = attempts.attempt_metrics(PROJECT, DAY)
    assert got[RED].value is None and got[RED].unknown_reason == "ci_runs_unreadable"


# --- red-CI repair rounds ------------------------------------------------------------------


def dispatches(central, rows, receipts=()):
    db = sqlite3.connect(central / "state" / "runtime_coordination.db")
    db.execute("CREATE TABLE dispatches (dispatch_id TEXT, project_id TEXT, created_at TEXT, pr_ref TEXT)")
    db.executemany("INSERT INTO dispatches VALUES (?, ?, ?, ?)", rows)
    db.commit()
    db.close()
    (central / "state" / "t0_receipts.ndjson").write_text(
        "".join(json.dumps(item) + "\n" for item in receipts), encoding="utf-8")


def ledger(central, lines):
    path = central / "state" / "review_gates"
    path.mkdir(parents=True, exist_ok=True)
    (path / "rounds.ndjson").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def verdict(pr, head, seat, result="pass"):
    return {"project_id": PROJECT, "pr_number": pr, "head_sha": head * 40, "seat": seat,
            "reviewer": seat, "takeover_from": "", "verdict": result, "blocking_count": 0 if result == "pass" else 1,
            "report_path": f"/r/{pr}-{seat}.md", "dispatch_id": f"d-{pr}", "recorded_at": "2026-11-23T11:00:00Z",
            "branch": "b", "source": "gate"}


def both_pass(pr, head):
    return [verdict(pr, head, seat) for seat in sorted(SEATS)]


FIRED = "2026-11-23T12:00:00.000000Z"


def rounds(attempts, central, merged):
    return attempts.repair_rounds(PROJECT, DAY, merged)


def red_head_records():
    return [make(1, conclusion="failure", head="a", wall=600)]  # completed 10:10, before the fire


def test_a_repair_round_after_a_red_head_with_clean_seats_counts(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, both_pass(7, "a"))
    got = rounds(attempts, central, [7, 8])
    assert got.value == 0.5 and got.details["repair_rounds"] == ["dlv-x-r1"]
    assert got.sample_size == 2


def test_a_round_after_a_seat_fail_is_a_review_round_and_does_not_count(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, [verdict(7, "a", "codex_gate", "fail"), verdict(7, "a", "deepseek_gate")])
    got = rounds(attempts, central, [7])
    assert got.value == 0.0 and got.details["review_rounds"] == ["dlv-x-r1"]


def test_a_round_with_incomplete_seat_evidence_is_unknown(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, [verdict(7, "a", "codex_gate")])
    got = rounds(attempts, central, [7])
    assert got.value is None and got.unknown_reason == "repair_round_unattributed_1"
    assert got.details["unknown_rounds"] == {"dlv-x-r1": "seat_evidence_incomplete"}


def test_a_round_without_a_linkable_head_is_unknown(attempts, central):
    write(central, [make(1, conclusion="failure", pr=99)])  # no attempt of PR 7 at all
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, both_pass(7, "a"))
    got = rounds(attempts, central, [7])
    assert got.value is None and got.details["unknown_rounds"] == {"dlv-x-r1": "no_head_before_fire"}


def test_a_head_with_an_unknown_attempt_time_is_unknown(attempts, central):
    write(central, [make(1, conclusion="failure", wall=None, wall_seconds=wrap(reason="source_missing"))])
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    got = rounds(attempts, central, [7])
    assert got.value is None and got.details["unknown_rounds"] == {"dlv-x-r1": "attempt_time_unknown"}


def test_a_green_latest_head_is_not_a_ci_repair(attempts, central):
    write(central, [make(1, head="a", conclusion="failure", wall=60),
                    make(2, head="b", start="2026-11-23T10:30:00Z")])
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, both_pass(7, "a"))
    got = rounds(attempts, central, [7])
    assert got.value == 0.0 and got.details["unknown_rounds"] == {}


def test_a_failure_completing_after_the_fire_does_not_count(attempts, central):
    write(central, [make(1, conclusion="failure", wall=7200)])  # completes 12:00:00 + after the fire
    dispatches(central, [("dlv-x-r1", PROJECT, "2026-11-23T10:30:00Z", "7")])
    got = rounds(attempts, central, [7])
    assert got.value is None and got.details["unknown_rounds"] == {"dlv-x-r1": "no_head_before_fire"}


def test_the_pr_comes_from_the_receipt_or_the_parent_and_the_fire_from_the_receipt(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x", PROJECT, "2026-11-23T08:00:00Z", None),
                         ("dlv-x-r1", PROJECT, "2026-11-23T08:00:00Z", None)],
               receipts=[{"dispatch_id": "dlv-x-r1", "project_id": PROJECT, "event_type": "dispatch_started",
                          "timestamp": "2026-11-23T12:00:00Z"},
                         {"dispatch_id": "dlv-x", "pr_id": "7"}])
    ledger(central, both_pass(7, "a"))
    got = rounds(attempts, central, [7])
    assert got.value == 1.0  # DB created_at 08:00 would be before the red head finished


def test_other_projects_and_other_prs_are_not_counted(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", "other", FIRED, "7"), ("dlv-y-r1", PROJECT, FIRED, "8"),
                         ("dlv-z-r1", PROJECT, FIRED, None)])
    got = rounds(attempts, central, [7])
    assert got.value == 0.0 and got.details["rounds_without_pr"] == ["dlv-z-r1"]


def test_a_missing_dispatch_database_is_unknown_not_zero(attempts, central):
    write(central, red_head_records())
    got = rounds(attempts, central, [7])
    assert got.value is None and got.unknown_reason == "dispatch_records_missing"


def test_an_unreadable_round_ledger_makes_the_round_unknown(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, [])
    (central / "state" / "review_gates" / "rounds.ndjson").write_text("{broken\n", encoding="utf-8")
    got = rounds(attempts, central, [7])
    assert got.value is None and got.details["unknown_rounds"]["dlv-x-r1"] in (
        "round_ledger_unreadable", "seat_evidence_incomplete")


@pytest.mark.parametrize("stamp, value", [("2026-11-23T13:00:00Z", None), ("2026-11-23T11:30:00Z", 1.0),
                                          ("not-a-time", None)])
def test_seat_evidence_recorded_after_the_fire_or_unparseable_is_not_clear(attempts, central, stamp, value):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, [{**line, "recorded_at": stamp} for line in both_pass(7, "a")])
    got = rounds(attempts, central, [7])
    assert got.value == value
    if value is None:
        assert got.unknown_reason == "repair_round_unattributed_1"
        assert got.details["unknown_rounds"] == {"dlv-x-r1": "seat_evidence_incomplete"}


def test_a_seat_fail_recorded_before_the_fire_stays_a_review_round(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, [verdict(7, "a", "codex_gate", "fail"), verdict(7, "a", "deepseek_gate")])
    assert rounds(attempts, central, [7]).details["review_rounds"] == ["dlv-x-r1"]


def test_an_incomplete_beacon_makes_the_repair_metric_unknown(attempts, central):
    write(central, red_head_records())
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    ledger(central, both_pass(7, "a"))
    beacon(central, json.dumps({"details": {"coverage": "incomplete", "range": ["2026-11-20", "2026-11-24"]}}))
    got = rounds(attempts, central, [7])
    assert got.value is None and got.unknown_reason == "ci_runs_incomplete"


def test_a_missing_ci_runs_file_makes_the_repair_metric_unknown(attempts, central):
    dispatches(central, [("dlv-x-r1", PROJECT, FIRED, "7")])
    got = rounds(attempts, central, [7])
    assert got.value is None and got.unknown_reason == "ci_runs_missing"


# --- the source: ci.collect -----------------------------------------------------------------


@pytest.fixture()
def source(attempts):
    return importlib.import_module("daily_metrics.sources.ci")


def population(*numbers, error=None):
    from daily_metrics.github_fetch import MergedPopulation

    rows = tuple({"number": number, "headRefOid": "a" * 40} for number in numbers)
    return MergedPopulation(rows=rows, range_from=datetime(2026, 11, 23, tzinfo=timezone.utc),
                            range_to=datetime(2026, 11, 23, 23, 59, 59, tzinfo=timezone.utc),
                            fetched_at=NOW, truncated=False, error=error, calls=1)


@pytest.fixture()
def ctx(tmp_path):
    from daily_metrics.collect import CollectContext

    context = CollectContext(PROJECT, DAY, NOW)
    context._project_root = tmp_path
    return context


def test_collect_publishes_six_ids_and_keeps_the_merged_pr_duration(source, ctx, monkeypatch):
    monkeypatch.setattr(source, "fetch_merged", lambda *a, **k: population(7))
    monkeypatch.setattr(source, "_measure", lambda row, root, runner: (source.OK, 120.0, 1))
    got = source.collect(ctx)
    assert set(got) == {"ci_duration_seconds_median", P50, P90, CRIT, RED, RETRY, REPAIR}
    assert got["ci_duration_seconds_median"].value == 120.0
    assert got["ci_duration_seconds_median"].source == "daily_metrics.sources.ci"
    assert all(got[i].unknown_reason == "ci_runs_missing" for i in ATTEMPT_IDS)
    assert got[REPAIR].unknown_reason == "ci_runs_missing"


def test_a_failed_merged_pr_fetch_leaves_the_attempt_metrics_alone(source, ctx, central, monkeypatch):
    write(central, [make(1, conclusion="failure"), make(2)])
    monkeypatch.setattr(source, "fetch_merged", lambda *a, **k: population(error="gh_failed"))
    got = source.collect(ctx)
    assert got[RED].value == 0.5
    assert got["ci_duration_seconds_median"].unknown_reason == "gh_failed"
    assert got[REPAIR].unknown_reason == "gh_failed"


def test_an_unnumbered_merged_row_makes_the_repair_metric_unknown(source, ctx, central, monkeypatch):
    write(central, [make(1)])
    pop = population(7)
    object.__setattr__(pop, "rows", ({"headRefOid": "a" * 40},))
    monkeypatch.setattr(source, "fetch_merged", lambda *a, **k: pop)
    monkeypatch.setattr(source, "_measure", lambda row, root, runner: (source.OK, 1.0, 1))
    assert source.collect(ctx)[REPAIR].unknown_reason == "repair_round_unnumbered_prs_1"


def test_the_day_document_carries_the_ids_with_a_source(source, ctx, central, monkeypatch):
    from daily_metrics import collect as collect_mod

    write(central, [make(1, wall=100), make(2, wall=300, conclusion="failure")])
    monkeypatch.setattr(source, "fetch_merged", lambda *a, **k: population(7))
    monkeypatch.setattr(source, "_measure", lambda row, root, runner: (source.OK, 120.0, 1))
    document = collect_mod.collect_day(ctx)["metrics"]
    for metric_id in (P50, P90, CRIT, RED, RETRY, REPAIR):
        assert metric_id in document and document[metric_id]["source"]
    assert document[RED]["value"] == 0.5 and document[P50]["value"] == 100.0


# --- baseline --------------------------------------------------------------------------------


def day_doc(value, samples=None, status="final"):
    record = {"kind": "scalar", "value": value, "source": "x", "sample_size": 1,
              "details": {} if samples is None else {"samples": samples}}
    return {"status": status, "metrics": {RED: record, P90: record}}


def test_baseline_fills_after_four_final_days_and_not_before():
    from daily_metrics import baseline

    day = date(2026, 11, 30)
    three = {day - timedelta(days=n): day_doc(0.2) for n in (1, 2, 3)}
    short = baseline.baseline(RED, day, three)
    assert short.value is None and short.unknown_reason == "insufficient_baseline_days"
    four = {**three, day - timedelta(days=4): day_doc(0.6)}
    assert baseline.baseline(RED, day, four).value == pytest.approx(0.3)
    assert baseline.baseline(RED, day, {**four, day - timedelta(days=5): day_doc(0.9, status="incomplete")}).sample_size == 4


def test_wall_baseline_pools_samples_at_the_p90():
    from daily_metrics import baseline

    day = date(2026, 11, 30)
    days = {day - timedelta(days=n): day_doc(10.0, samples=[10.0, 20.0, 30.0, 40.0, 50.0]) for n in (1, 2, 3, 4)}
    got = baseline.baseline(P90, day, days)
    assert got.value == 50.0 and got.sample_size == 20


def test_every_new_id_has_a_baseline_kind():
    from daily_metrics import baseline

    assert baseline.KIND[P50] == baseline.KIND[P90] == "quantile"
    assert all(baseline.KIND[i] == "mean" for i in (CRIT, RED, RETRY, REPAIR))
    assert baseline.WINDOW_DAYS == 7 and baseline.MIN_FINAL_DAYS == 4
