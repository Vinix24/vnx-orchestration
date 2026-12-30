"""OI-3840: prose about a project id in a report is not the dispatch's project."""

from __future__ import annotations

import time

import pytest

import test_report_to_receipt_converter as converter_tests
from test_kact_rejection_alarm_time import _pin_clock, _seed_history, _stamp_at
from test_k8b_report_writers import (  # noqa: F401 — fixtures are used by name
    DISPATCH, PROJECT, ROLE, _begin, _lines, _branch, _deadletter_index, _door_start_time,
    _first_refusal_entry, _hermetic_append, _insert_row, _ledger, _of_type,
    _report_text, _seed_aged_history, _tenant, clock, rtc, spec_file, state_dir, v3,
)

_DAY = 24 * 3600
_PROSE = "the id is read from the marker, not from the folder"


def _report(tmp_path, *, body_value=None, frontmatter=None):
    text = _report_text(DISPATCH, project_id=frontmatter)
    if body_value is not None:
        text = text.replace("## Summary\n\n", f"## Summary\n\n- **Project id**: {body_value}\n\n")
    path = tmp_path / "reports" / f"{DISPATCH}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _scan(tmp_path, state_dir):
    return rtc.scan_and_convert([tmp_path / "reports"], state_dir=state_dir)


def _health(state_dir):
    path = state_dir.parent / "health" / "report_to_receipt_converter.json"
    beacon = rtc.json.loads(path.read_text(encoding="utf-8"))
    return beacon["status"], beacon["details"]["recent_rejected_count"]


def _ingested_projects(state_dir):
    return [line["project_id"] for line in _of_type(state_dir, "report_ingested")]


@pytest.mark.parametrize("value", [
    _PROSE, f"`{_PROSE}`", "proj-beta.", "proj beta", "",
    f"`{PROJECT}`", f"'{PROJECT}'", f"**{PROJECT}**",
])
def test_the_report_is_booked_once_under_its_own_project(
    state_dir, spec_file, v3, clock, tmp_path, value
):
    _begin(state_dir, spec_file)
    _report(tmp_path, body_value=value)
    stats = _scan(tmp_path, state_dir)
    assert (stats.new_count, stats.error_count) == (1, 0)
    assert _ingested_projects(state_dir) == [PROJECT]


@pytest.mark.parametrize("where", ["body_value", "frontmatter"])
def test_a_valid_own_id_is_read_as_before(where):
    text = _report_text(DISPATCH, project_id=PROJECT if where == "frontmatter" else None)
    if where == "body_value":
        text = f"**Project id**: {PROJECT}\n" + text.split("---\n", 2)[2]
    assert rtc.report_hint_fields(text, {})["project_id"] == PROJECT


@pytest.mark.parametrize("observed, outcome", [
    (_DAY - 60 - 3600, "error"),  # plus the hour since the last sighting: a minute short
    (_DAY, "rejected"),
])
def test_a_foreign_id_in_the_report_ends_after_a_day(
    state_dir, spec_file, v3, clock, tmp_path, observed, outcome
):
    _begin(state_dir, spec_file)
    report = _report(tmp_path, body_value="proj-beta")
    entry = _first_refusal_entry(state_dir, report)
    assert "project_mismatch" in entry["reason"]
    _seed_aged_history(state_dir, entry, hours_ago=observed / 3600)
    assert rtc._convert_one_detailed(report, receipts_file=str(_ledger(state_dir)))[1] == outcome
    assert report.is_file() is (outcome == "error")
    assert [line.split(" ")[2] for line in _deadletter_index(state_dir)] == (
        [] if outcome == "error" else ["lifecycle_project_mismatch"])
    assert _ingested_projects(state_dir) == []


@pytest.mark.parametrize("code, env, named, ledger", [
    ("project_mismatch", "proj-beta", None, ""),  # the environment's tenant, not the report's
    ("ledger_unreadable", PROJECT, PROJECT, f'{{"dispatch_id": "{DISPATCH}"\n{{}}\n'),
])
def test_a_refusal_that_can_still_change_is_never_dead_lettered(
    state_dir, v3, tmp_path, monkeypatch, code, env, named, ledger
):
    _insert_row(state_dir, metadata='{"lifecycle_mode": "v3"}')  # no start line names a tenant
    monkeypatch.setenv("VNX_PROJECT_ID", env)
    _ledger(state_dir).write_text(ledger, encoding="utf-8")
    report = _report(tmp_path, frontmatter=named)
    entry = _first_refusal_entry(state_dir, report)
    assert code in entry["reason"]
    _seed_aged_history(state_dir, entry, hours_ago=7 * 24)
    stats = _scan(tmp_path, state_dir)
    assert (stats.error_count, stats.rejected_count) == (1, 0)
    assert report.is_file()
    assert _deadletter_index(state_dir) == []


def test_a_report_refused_before_because_of_prose_is_taken_in_by_the_next_scan(
    state_dir, spec_file, v3, clock, tmp_path
):
    """A refused report gets no watermark: the next scan reads it again, history or not."""
    _begin(state_dir, spec_file)
    _report(tmp_path, body_value=_PROSE)
    _seed_aged_history(state_dir, {
        "dispatch_id": DISPATCH, "file": f"{DISPATCH}.md", "kind": "lifecycle_refusal",
        "reason": "ledger lifecycle project_mismatch: seeded"})
    assert _scan(tmp_path, state_dir).new_count == 1
    assert _ingested_projects(state_dir) == [PROJECT]


def test_health_is_ok_on_the_scan_after_the_last_refusal_is_gone(
    state_dir, spec_file, v3, clock, tmp_path
):
    _begin(state_dir, spec_file)
    _report(tmp_path, body_value="proj-beta")
    for _ in range(2):
        assert _scan(tmp_path, state_dir).error_count == 1
        assert _health(state_dir) == ("fail", 1)
    _report(tmp_path)  # the line that was refused is gone
    assert _scan(tmp_path, state_dir).new_count == 1
    assert _health(state_dir) == ("ok", 0)


def test_a_dead_lettered_refusal_keeps_health_at_fail_on_the_next_scan(
    state_dir, spec_file, v3, clock, tmp_path
):
    _begin(state_dir, spec_file)
    _report(tmp_path, body_value="proj-beta")
    _scan(tmp_path, state_dir)
    entries = rtc._load_prior_rejected_history(state_dir)
    _seed_aged_history(state_dir, entries[0], hours_ago=_DAY / 3600)
    assert _scan(tmp_path, state_dir).rejected_count == 1
    _scan(tmp_path, state_dir)
    assert _health(state_dir) == ("fail", 1)


@pytest.mark.parametrize("value", ["`proj-beta`", "**proj-beta**", "'proj-beta'", '"proj-beta"'])
def test_a_marked_up_foreign_id_is_not_taken_for_prose(
    state_dir, spec_file, v3, clock, tmp_path, value
):
    _begin(state_dir, spec_file)
    _report(tmp_path, body_value=value)
    stats = _scan(tmp_path, state_dir)
    assert (stats.new_count, stats.error_count) == (0, 1)


def test_prose_behind_project_id_keeps_the_role_of_the_dispatch(state_dir, tmp_path):
    converter_tests.TestIdentityPropagation()._make_metadata_db(
        state_dir, [(DISPATCH, PROJECT, "debugger")])
    report = _report(tmp_path, body_value=_PROSE)
    report.write_text(report.read_text(encoding="utf-8").replace(f"role: {ROLE}\n", ""),
                      encoding="utf-8")
    assert _scan(tmp_path, state_dir).new_count == 1
    assert [line["role"] for line in _lines(state_dir)] == ["debugger"]


def test_a_quarantine_in_the_same_second_as_a_retry_keeps_the_alarm(
    state_dir, v3, tmp_path, monkeypatch
):
    clock, now = _pin_clock(monkeypatch), float(int(time.time()))
    clock["epoch"] = now  # every scan below is in this one second, inside the real alarm window
    _insert_row(state_dir, metadata='{"lifecycle_mode": "v3"}')
    monkeypatch.setenv("VNX_PROJECT_ID", "proj-beta")
    _report(tmp_path)
    _scan(tmp_path, state_dir)
    [entry] = rtc._load_prior_rejected_history(state_dir)
    _seed_history(state_dir, [{**entry, "alarm_seconds": 25 * 3600,
                               "rejected_at": _stamp_at(now - 3600)}])
    assert _scan(tmp_path, state_dir).error_count == 1  # the environment's tenant: retried
    _report(tmp_path, frontmatter="proj-beta")  # now the report names it: final
    assert _scan(tmp_path, state_dir).rejected_count == 1
    _scan(tmp_path, state_dir)
    assert _health(state_dir) == ("fail", 1)
