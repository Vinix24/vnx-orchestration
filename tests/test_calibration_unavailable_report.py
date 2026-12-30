"""ADR-102: a re-ask that booked unavailable reaches the weekly report, written by the real runner."""
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)

import gate_calibration
import gate_runner
import review_calibration_report as report_mod
import review_rounds
import state_writer
from test_gate_runner_calibration_reask import BOOM, F1, F2, Seat, raised, seat, verdict  # noqa: F401
from test_k2b_b_gate_cost_lines import store  # noqa: F401
from test_oi2066_harness_lane_timeout_booking import gate_dirs, isolated_config  # noqa: F401

NAME = "calibration_unavailable.ndjson"


def _gates(seat):
    state = seat.request.store.state if seat.path == "codex" else seat.request.gate_dirs["state"]
    return Path(state) / "review_gates"


def _report(runner, project_id="", **kw):
    return report_mod.build_report(_gates(runner) / "rounds.ndjson", project_id=project_id,
                                   now=datetime.now(timezone.utc), **kw)


def _ledger_and_cap(seat):
    path = _gates(seat) / "rounds.ndjson"
    ledger = review_rounds.read_ledger(path)
    project = review_rounds.store_project_id(path.parent)
    return (path.read_bytes() if path.exists() else b""), review_rounds.cap_state(
        ledger.for_pr(project, 7), 7, project_id=project, state_dir=path.parent.parent)


@pytest.mark.parametrize("failure", [BOOM, verdict([])])
def test_a_lost_reask_shows_in_the_report_and_counts_no_round(seat, failure):
    before = _ledger_and_cap(seat)
    rec = seat.run([verdict([F1]), failure])
    assert rec["status"] == "unavailable" and "calibration_line" not in rec
    assert _ledger_and_cap(seat) == before
    [row] = _report(seat)["rows"]
    assert (row["rounds"], row["contradictions"], row["refused_or_not_run"]) == (0, 1, 1)
    line = json.loads((_gates(seat) / NAME).read_text())
    assert line["calibration"] == rec["calibration"] and line["head_sha"]
    # run() mints the id; the codex driver enters below it
    assert line["execution_id"] == rec.get("execution_id", "") and (seat.path == "codex" or line["execution_id"])
    assert F1["message"] not in json.dumps(line)


def test_a_line_that_cannot_be_appended_leaves_the_outcome(seat, monkeypatch, caplog):
    def refuse(*_a, **_kw):
        raise PermissionError("denied")

    monkeypatch.setattr(state_writer, "append_locked", refuse)
    rec = seat.run([verdict([F1]), BOOM])
    assert (rec["status"], rec["reason"], rec["calibration_line"]) == ("unavailable", "calibration_not_run", "failed")
    assert "calibration line not written" in caplog.text


@pytest.mark.parametrize("seat", ["glm"], indirect=True)
def test_four_outcomes_in_one_store(seat):
    for head, second in enumerate((raised(F1, F2), verdict([F1, F2]), BOOM, verdict([]))):
        _run_on_head(seat, f"head{head}", [verdict([F1, F2]), second])
    [row] = _report(seat)["rows"]
    assert [row[c] for c in report_mod.COLUMNS] == [2, 4, 1, 1, 2, 0]


def _run_on_head(seat, head, replies):
    import test_gate_runner_calibration_reask as reask

    real = reask._payload
    seat.request.monkeypatch.setattr(reask, "_payload", lambda *a: {**real(*a), "commit_sha": head})
    rec = seat.run(replies)
    seat.request.monkeypatch.setattr(reask, "_payload", real)
    return rec


@pytest.mark.parametrize("seat", ["glm"], indirect=True)
def test_double_booking_other_project_and_unreadable_lines(seat):
    seat.run([verdict([F1]), BOOM])
    path = _gates(seat) / NAME
    line = json.loads(path.read_text())
    state_writer.append_locked(path, line)  # the same execution booked twice
    state_writer.append_locked(path, {**line, "project_id": "other", "execution_id": "else"})
    with path.open("a") as handle:
        handle.write("{torn\n")
    state_writer.append_locked(path, {**line, "calibration": None})
    report = _report(seat, project_id=line["project_id"] or "other")
    assert [r["contradictions"] for r in report["rows"]] == [1]
    assert [(b["file"], b["line"]) for b in report["unreadable_lines"]] == [(NAME, 4), (NAME, 5)]
    assert f"{NAME}:4" in report_mod.render_table(report)
    assert _report(seat, seat="kimi_gate")["rows"] == []


def test_an_unreadable_file_is_named_and_a_store_without_it_is_unchanged(tmp_path):
    gates = tmp_path / "review_gates"
    gates.mkdir()
    (gates / "rounds.ndjson").write_text("")
    clean = report_mod.build_report(gates / "rounds.ndjson")
    assert clean["rows"] == [] and clean["unreadable_lines"] == []
    (gates / NAME).mkdir()
    report = report_mod.build_report(gates / "rounds.ndjson")
    assert [(b["file"], b["line"]) for b in report["unreadable_lines"]] == [(NAME, None)]
    assert f"UNREADABLE lines (not counted): {NAME} (" in report_mod.render_table(report)


@pytest.mark.parametrize("seat", ["glm"], indirect=True)
def test_the_daily_command_shows_the_same_numbers(seat):
    seat.run([verdict([F1]), BOOM])
    state = _gates(seat).parent

    def daily():
        root = Path(__file__).resolve().parents[1] / "scripts"
        code = ("import sys; sys.path.insert(0, sys.argv.pop(1)); import argparse\n"
                "from daily_metrics.commands import calibration_report as c\n"
                "sys.exit(c.run(argparse.Namespace(project_id='vnx-dev', now=None, store=None, state_dir=sys.argv[1])))")
        return subprocess.run([sys.executable, "-c", code, str(root / "lib"), str(state)], capture_output=True, text=True)

    line = _gates(seat) / NAME
    line.write_text(line.read_text().replace('"project_id":""', '"project_id":"vnx-dev"'))
    done = daily()
    assert done.returncode == 0, done.stdout + done.stderr
    written = json.loads(Path(json.loads(done.stdout)["calibration_report"]["running"]).with_suffix(".json").read_text())
    assert [r["contradictions"] for r in written["rows"]] == [1]
    line.unlink()
    line.mkdir()
    assert daily().returncode == 1


def _cut_diff(seat):
    """The next run's payload says the prompt carried only part of the diff."""
    import gate_artifacts

    real = gate_artifacts.materialize_artifacts
    cut = {"diff_truncated": True, "diff_chars": 9, "diff_limit": 4, "truncated_files": [f"b{n}.py" for n in range(99)]}
    seat.request.monkeypatch.setattr(gate_artifacts, "materialize_artifacts", lambda **kw: real(
        **{**kw, "request_payload": {**kw["request_payload"], "diff_coverage": cut}}))


def _degenerate(seat):
    import gate_depth

    seat.request.monkeypatch.setattr(gate_depth, "is_degenerate", lambda _depth: True)


@pytest.mark.parametrize("refuse,status,reason", [
    (_cut_diff, "partial_review", "diff_truncated"), (_degenerate, "unavailable", "gate_execution_degenerate"),
])
def test_an_answered_reask_of_a_refused_run_is_counted_once(seat, refuse, status, reason):
    refuse(seat)
    rec = seat.run([verdict([F1]), verdict([F1])])
    assert (rec["status"], rec["calibration"]["reask_result"]) == (status, "confirmed_advisory")
    [row] = _report(seat)["rows"]
    assert (row["rounds"], row["contradictions"], row["confirmed_advisory"]) == (0, 1, 1)
    line = json.loads((_gates(seat) / NAME).read_text())
    assert (line["no_verdict_reason"], line["calibration"]) == (reason, rec["calibration"])


@pytest.mark.parametrize("seat", ["glm"], indirect=True)
def test_the_same_execution_is_written_once(seat):
    seat.run([verdict([F1]), BOOM])
    gates = _gates(seat)
    line = json.loads((gates / NAME).read_text())
    payload = {"commit_sha": line["head_sha"], "execution_id": line["execution_id"]}
    assert gate_calibration.book_unavailable_line(
        gates, gate=line["gate"], pr=7, request_payload=payload, record=line["calibration"])
    assert len((gates / NAME).read_text().splitlines()) == 1


@pytest.mark.parametrize("seat", ["glm"], indirect=True)
def test_a_line_that_did_not_land_is_named_as_missing(seat):
    def refuse(*_a, **_kw):
        raise PermissionError("denied")

    _degenerate(seat)
    seat.request.monkeypatch.setattr(state_writer, "append_locked", refuse)
    rec = seat.run([verdict([F1]), verdict([F1])])
    assert rec["calibration_line"] == "failed"
    (_gates(seat) / "rounds.ndjson").write_text("")
    report = _report(seat)
    assert [(m["seat"], m["count"]) for m in report["missing_reasks"]] == [("glm_gate", 1)] and report["rows"] == []
    assert "MISSING from the count (calibration line not written): glm_gate " in report_mod.render_table(report)
    (_gates(seat) / "results" / "torn.json").write_text('{"calibration_line"')
    assert [b["file"] for b in _report(seat)["unreadable_results"]] == ["torn.json"]
