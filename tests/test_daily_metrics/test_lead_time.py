"""``lead-time``: the partition of the window, the inbox questions and what was not measured."""
from __future__ import annotations
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import operator_queue

from .cli_boot import CLI, cli_command

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _at(hours: float = 0, seconds: int = 0) -> str:
    return (T0 + timedelta(hours=hours, seconds=seconds)).isoformat()


def _event(event: str, stamp: str, **fields) -> dict:
    return {"event_type": event, "timestamp": stamp, "project_id": "demo", **fields}


def _round(dispatch: str, begin: float, end: float, seconds: int = 0) -> list[dict]:
    return [_event("dispatch_started", _at(begin, seconds), dispatch_id=dispatch, attempt=1),
            _event("dispatch_finished", _at(end), dispatch_id=dispatch, attempt=1)]


def _gate(kind: str, hours: float, pr: int = 7, gate: str = "codex_gate") -> dict:
    return _event(f"review_gate_{kind}", _at(hours), pr_number=pr, gate=gate)


def _write(state: Path, lines: list, extra: str = "") -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / "t0_receipts.ndjson").write_text("".join(json.dumps(x) + "\n" for x in lines) + extra)


def _run(state: Path, *args: str) -> tuple[int, str]:
    command = cli_command(CLI.parent / "lib" / "daily_metrics" / "sources",
                          ["lead-time", "--project-id", "demo", "--state-dir", str(state), *args])
    done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


def _json(state: Path, *args: str, code: int = 0) -> dict:
    returncode, out = _run(state, "--json", *args)
    assert returncode == code, out
    return json.loads(out)


def test_partition_counts_each_moment_once_and_adds_up(tmp_path):
    _write(tmp_path, [
        *_round("a", 0, 2), *_round("b", 1, 3),            # overlap counts once
        _gate("request", 2), _gate("result", 2.5),         # inside a builder
        _gate("request", 3), _gate("result", 3.5),         # review only
        *_round("c", 4.5, 5),                              # gap of exactly one hour
        *_round("d", 6, 7, seconds=1),                     # one second more
    ])
    report = _json(tmp_path)
    assert report["seconds"] == {"builder": 16199.0, "review": 1800.0,
                                 "silent_over_1h": 3601.0, "short_gaps": 3600.0}
    assert sum(report["seconds"].values()) == report["window_seconds"] == 7 * 3600
    assert report["silent_gaps"]["count"] == 1
    assert report["silent_gaps"]["longest"][0]["from"] == _at(5)
    assert report["window"] == {"from": _at(0), "to": _at(7)}


def test_unanswered_request_and_foreign_results_close_nothing(tmp_path):
    _write(tmp_path, [
        *_round("a", 0, 1), *_round("z", 9, 10),
        _gate("request", 1), _gate("request", 2),
        _gate("result", 2.5, gate="kimi_gate"), _gate("result", 2.5, pr=8),
        _gate("result", 3),
    ])
    report = _json(tmp_path)
    assert report["seconds"]["review"] == 3600.0
    entry = next(e for e in report["not_measured"] if e["reason"] == "requests_without_result")
    assert entry["count"] == 1 and entry["items"] == [f"PR 7 codex_gate at {_at(1)}"]


def test_window_cuts_a_round_and_every_gap_in_measurement_is_named(tmp_path):
    foreign = {**_round("x", 0, 9)[0], "project_id": "other"}
    _write(tmp_path, [
        *_round("a", 1, 3), foreign,
        _event("dispatch_started", _at(2), dispatch_id="open", attempt=1),
        _event("dispatch_started", _at(2), dispatch_id="back", attempt=1),
        _event("dispatch_finished", _at(1.5), dispatch_id="back", attempt=1),
    ], extra="{dispatch_started broken\n")
    report = _json(tmp_path, "--since", _at(0), "--until", _at(2.5))
    assert report["seconds"]["builder"] == 1.5 * 3600
    assert report["window_seconds"] == 2.5 * 3600
    assert {entry["reason"]: entry["count"] for entry in report["not_measured"]} == {
        "starts_without_finish": 1, "finish_before_start": 1,
        "unreadable_lines": 1, "hours_before_first_ledger_line": 1.0}


@pytest.mark.parametrize("lines", [None, [], [_round("a", 0, 1)[0]]])
def test_no_ledger_or_no_paired_round_is_a_reason(tmp_path, lines):
    None if lines is None else _write(tmp_path, lines)
    report = _json(tmp_path, code=1)
    assert report["reason"] and "seconds" not in report


def _queue(state: Path, point: str, hours: float, *ends: tuple) -> None:
    point_id = operator_queue.point_id("demo", 2, point, 1)

    def add(kind: str, when: float, **fields):
        operator_queue.append_line("demo", kind, {"point_id": point_id, **fields}, now=_at(when), state_dir=state)

    add("opened", hours, bron=2, ref=point, revisie=1, vraag="go?", sluit_bij="x",
        asked_at=_at(hours), opened_by="t0")
    for kind, when, outcome in ends:
        if kind == "answer":
            add(kind, when, citaat="yes", vastgelegd_door="t0")
        else:
            add(kind, when, uitkomst=outcome, bewijs="seen", beantwoord_door="t0")


def test_questions_stand_beside_the_hours(tmp_path):
    _write(tmp_path, [*_round("a", 0, 1), *_round("b", 9, 10)])
    before = _json(tmp_path)
    assert before["inbox"] == {"reason": "no inbox ledger"}
    _queue(tmp_path, "answered", 1, ("answer", 2, None))
    _queue(tmp_path, "closed_answered", 2, ("closed", 5, "beantwoord"))
    _queue(tmp_path, "dropped", 3, ("closed", 4, "vervallen"))
    _queue(tmp_path, "open", 4)
    report = _json(tmp_path)
    inbox = report["inbox"]  # four points asked, two answered, one still open
    assert (inbox["asked"], inbox["answered"], inbox["still_open"]) == (4, 2, 1)
    assert (inbox["median_seconds_to_answer"], inbox["max_seconds_to_answer"]) == (7200.0, 10800.0)
    assert report["seconds"] == before["seconds"]
    assert "does not measure whether the work waited" in _run(tmp_path)[1]
    with open(tmp_path / "operator_queue.ndjson", "a") as handle:
        handle.write("{broken\n")
    damaged = _json(tmp_path)
    assert "cannot be read" in damaged["inbox"]["reason"] and damaged["seconds"] == before["seconds"]


def test_command_writes_nothing(tmp_path):
    _write(tmp_path, _round("a", 0, 1))
    _queue(tmp_path, "open", 0.5)

    def snapshot():
        return sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.iterdir())
    before = snapshot()
    code, out = _run(tmp_path)
    assert code == 0 and "builder: 1.0 h" in out
    assert _json(tmp_path)["project_id"] == "demo"
    assert [_run(tmp_path, *bad)[0] for bad in (("--since", "soon"), ("--since", _at(2), "--until", _at(1)))] == [2, 2]
    assert snapshot() == before
