"""The review finding reader: ledger rows in, findings and exclusion counts out."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import review_finding_source as rfs  # noqa: E402
import review_rounds  # noqa: E402
from gate_artifacts import _format_findings_section  # noqa: E402

PROJECT = "vnx-dev"
HEAD = "a" * 40
MESSAGE = "missing_risk_class: T1 — unlocked read-check-write sequence"
FINDING = {"severity": "error", "message": MESSAGE, "file_path": "scripts/lib/x.py", "line": 71}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("VNX_STATE_DIR", raising=False)
    (tmp_path / "state" / "review_gates" / "results").mkdir(parents=True)
    return tmp_path


def _report(store, name, findings):
    path = store / f"{name}.md"
    path.write_text(
        "# gate\n\n" + _format_findings_section(findings, []) + "\n\n## Gate Output\n\nraw\n", encoding="utf-8")
    return str(path)


def _row(store, **over):
    head = over.get("head_sha", HEAD)
    row = {
        "project_id": PROJECT, "pr_number": 7, "head_sha": head, "seat": "deepseek_gate",
        "reviewer": "claude_gate", "takeover_from": "deepseek_gate", "verdict": "fail",
        "blocking_count": 1, "report_path": str(store / f"{head[:4]}.md"),
        "dispatch_id": "claude-gate-pr7-1", "recorded_at": "2026-11-26T13:11:28Z",
        "branch": "dispatch/build-1", "source": "gate", **over,
    }
    ledger = store / "state" / "review_gates" / review_rounds.LEDGER_NAME
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    return row


def _result(store, row, findings, **over):
    record = {"commit_sha": row["head_sha"], "report_path": row["report_path"],
              "blocking_findings": findings, **over}
    path = store / "state" / "review_gates" / "results" / f"pr-{row['pr_number']}-{row['reviewer']}.json"
    path.write_text(json.dumps(record), encoding="utf-8")


def _spec(store, role="backend-developer", bucket="completed", dispatch_id="build-1"):
    folder = store / "dispatches" / bucket / dispatch_id
    folder.mkdir(parents=True)
    (folder / "dispatch-spec.json").write_text(json.dumps({"role": role}), encoding="utf-8")


def _read(store):
    return rfs.read_review_findings(PROJECT, data_dir=store)


def _good(store, findings=None, **over):
    row = _row(store, **over)
    _result(store, row, findings if findings is not None else [FINDING])
    return row


def test_finding_carries_every_field_and_role_from_builder_spec(store):
    _spec(store)
    _spec(store, role="reviewer", dispatch_id="claude-gate-pr7-1")
    _good(store)
    result = _read(store)
    (finding,) = result.findings
    assert (finding.project_id, finding.pr_number, finding.head_sha) == (PROJECT, 7, HEAD)
    assert (finding.seat, finding.reviewer, finding.role) == ("deepseek_gate", "claude_gate", "backend-developer")
    assert (finding.rubric_tag, finding.file_path, finding.line) == ("missing_risk_class: T1", "scripts/lib/x.py", 71)
    assert finding.text == MESSAGE and len(finding.finding_id) == 12
    assert not any(result.counts.values())


def test_fail_with_blocking_count_zero_is_empty_outcome(store):
    _good(store, blocking_count=0)
    result = _read(store)
    assert result.findings == () and result.counts["empty_outcome"] == 1


def test_only_verdict_entry_is_empty_outcome(store):
    _good(store, [{"severity": "error", "message": "verdict_without_blocking_finding: x", "file_path": ""}])
    result = _read(store)
    assert result.findings == () and result.counts["empty_outcome"] == 1


@pytest.mark.parametrize("calibration,counter", [
    ({"reask_result": "confirmed_advisory"}, "calibration_excluded"),
    ({"reask_result": "unavailable"}, "calibration_excluded"),
    ({"reask_result": "not_run"}, "calibration_excluded"),
    ({"reask_result": "refused:x"}, "calibration_excluded"),
    ({"original_verdict": "fail", "reask_attempted": True}, "calibration_unknown"),
    ({}, "calibration_unknown"),
    ({"reask_result": None}, "calibration_unknown"),
    ({"reask_result": ["raised_to_blocking"]}, "calibration_unknown"),
    ({"reask_result": "something_new"}, "calibration_unknown"),
    ("raised_to_blocking", "ledger_bad_line"),
])
def test_calibration_excluded_and_counted(store, calibration, counter):
    _good(store, calibration=calibration)
    result = _read(store)
    assert result.findings == () and result.counts[counter] == 1


def test_calibration_raised_to_blocking_is_kept(store):
    _good(store, calibration={"original_verdict": "fail", "reask_attempted": True,
                              "reask_result": "raised_to_blocking"})
    assert len(_read(store).findings) == 1


@pytest.mark.parametrize("over", [
    {"commit_sha": "b" * 40}, {"report_path": "/elsewhere/other.md"}, {"blocking_findings": "x"},
    {"blocking_findings": []},
])
def test_result_file_of_another_run_is_not_used(store, over):
    row = _row(store)
    _report(store, HEAD[:4], [{"severity": "error", "message": "from the report"}])
    _result(store, row, [FINDING], **over)
    (finding,) = _read(store).findings
    assert (finding.text, finding.file_path, finding.line) == ("from the report", "", 0)


def test_takeover_row_reads_the_record_of_the_reviewer_that_ran(store):
    _good(store)
    assert (store / "state" / "review_gates" / "results" / "pr-7-claude_gate.json").is_file()
    result = _read(store)
    (finding,) = result.findings
    assert (finding.seat, finding.reviewer) == ("deepseek_gate", "claude_gate")
    assert (finding.file_path, finding.line) == ("scripts/lib/x.py", 71)
    assert result.counts["findings_unreadable"] == 0


def test_stale_record_under_the_seat_name_is_not_used(store):
    row = _row(store)
    _result(store, {**row, "reviewer": row["seat"], "head_sha": "b" * 40}, [FINDING])
    result = _read(store)
    assert result.findings == () and result.counts["findings_unreadable"] == 1


def test_record_under_the_seat_name_is_not_used_on_a_takeover_row(store):
    row = _row(store)
    _result(store, {**row, "reviewer": row["seat"]}, [FINDING])
    result = _read(store)
    assert result.findings == () and result.counts["findings_unreadable"] == 1


def test_codex_row_reads_its_own_record(store):
    _good(store, seat="codex_gate", reviewer="codex_gate", takeover_from="")
    (finding,) = _read(store).findings
    assert (finding.seat, finding.file_path, finding.line) == ("codex_gate", "scripts/lib/x.py", 71)


@pytest.mark.parametrize("reviewer", ["x/../../escape", "/abs/escape"])
def test_reviewer_that_is_not_a_plain_name_reaches_no_record(store, reviewer):
    row = _row(store, reviewer=reviewer)
    results = store / "state" / "review_gates" / "results"
    (results / "pr-7-x").mkdir()
    record = {"commit_sha": HEAD, "report_path": row["report_path"], "blocking_findings": [FINDING]}
    (results.parent / "escape.json").write_text(json.dumps(record), encoding="utf-8")
    result = _read(store)
    assert result.findings == () and result.counts["findings_unreadable"] == 1


def test_record_symlinked_outside_the_results_dir_is_refused(store):
    row = _row(store)
    record = {"commit_sha": HEAD, "report_path": row["report_path"], "blocking_findings": [FINDING]}
    (store / "outside.json").write_text(json.dumps(record), encoding="utf-8")
    (store / "state" / "review_gates" / "results" / "pr-7-claude_gate.json").symlink_to(store / "outside.json")
    result = _read(store)
    assert result.findings == () and result.counts["findings_unreadable"] == 1


@pytest.mark.parametrize("report", [
    None, "no findings section", "## Findings\n\nBlocking count: 2\n\n### Blocking\n\n- [BLOCKING] one\n",
    "## Gate Output\n\n## Findings\n\nBlocking count: 1\n\n### Blocking\n\n- [BLOCKING] quoted\n",
])
def test_nothing_readable_is_counted_never_guessed(store, report):
    row = _row(store, blocking_count=3)
    if report is not None:
        Path(row["report_path"]).write_text(report, encoding="utf-8")
    (store / "state" / "review_gates" / "results" / "pr-7-claude_gate.json").write_text("{torn", encoding="utf-8")
    result = _read(store)
    assert result.findings == () and result.counts["findings_unreadable"] == 1


@pytest.mark.parametrize("branch,role", [
    ("dispatch/build-1", None), ("main", "backend-developer"), ("dispatch/../build-1", "backend-developer"),
    ("dispatch//etc", "backend-developer"), ("dispatch/build-1", ""), ("dispatch/build-1", "identity_unresolved"),
])
def test_unknown_role_is_kept_and_counted(store, branch, role):
    if role is not None:
        _spec(store, role=role)
    _good(store, branch=branch)
    result = _read(store)
    assert result.findings[0].role is None and result.counts["role_unknown"] == 1


def test_symlinked_dispatch_dir_outside_the_store_is_refused(store, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "dispatch-spec.json").write_text('{"role": "backend-developer"}', encoding="utf-8")
    (store / "dispatches" / "completed").mkdir(parents=True)
    (store / "dispatches" / "completed" / "build-1").symlink_to(outside)
    assert rfs.builder_dispatch_dir(store, "build-1") is None


@pytest.mark.parametrize("later_from_report", [False, True])
def test_same_finding_on_two_heads_counts_once(store, later_from_report):
    first = _row(store)
    _report(store, HEAD[:4], [{**FINDING, "message": "unlocked  Read-check-write sequence"}])
    if not later_from_report:
        _result(store, first, [FINDING])
        assert _read(store).findings[0].head_sha == HEAD
    second = _row(store, head_sha="b" * 40, recorded_at="2026-11-27T00:00:00Z")
    _result(store, second, [FINDING])
    (finding,) = _read(store).findings
    assert finding.file_path == "scripts/lib/x.py"
    assert finding.finding_id == rfs.finding_id(PROJECT, 7, "deepseek_gate", "scripts/lib/x.py", MESSAGE)


@pytest.mark.parametrize("severity", ["warning", "blocking", "ERROR", None])
def test_only_exact_error_severity_is_kept(store, severity):
    _good(store, [{**FINDING, "severity": severity}])
    result = _read(store)
    assert result.findings == () and result.counts["not_error"] == 1


def test_other_project_source_seat_and_verdict_are_not_read(store):
    _good(store, project_id="vnx-dev-other")
    for over in ({"source": "operator"}, {"seat": "kimi_gate"}, {"verdict": "pass"}):
        _good(store, **over)
    result = _read(store)
    assert result.findings == () and not any(result.counts.values())


def test_absent_ledger_is_named(store):
    assert _read(store).counts["ledger_absent"] == 1


def test_unreadable_ledger_raises(store):
    (store / "state" / "review_gates" / review_rounds.LEDGER_NAME).mkdir()
    with pytest.raises(review_rounds.RoundLedgerError):
        _read(store)


def test_empty_project_id_is_refused(store):
    with pytest.raises(ValueError):
        rfs.read_review_findings("", data_dir=store)
