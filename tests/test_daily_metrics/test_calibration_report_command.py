"""``calibration-report``: the weekly calibration report the daily job writes."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from daily_metrics.collect import load_module

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_COMMANDS = _SCRIPTS / "lib" / "daily_metrics" / "commands"

NOW = datetime(2026, 12, 10, 4, 10, tzinfo=timezone.utc)  # 2026-W50
FINAL, RUNNING = "2026-W49", "2026-W50"


@pytest.fixture()
def command():
    return load_module("calibration_report_under_test", _COMMANDS / "calibration_report.py")


def _ledger(state: Path, rows: list[dict]) -> Path:
    path = state / "review_gates" / "rounds.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _row(seat: str, recorded_at: str, pr: int = 1) -> dict:
    return {"project_id": "vnx-dev", "pr_number": pr, "gate": seat, "seat": seat,
            "head_sha": "a" * 40, "report_sha256": "b" * 64, "verdict": "pass",
            "blocking_count": 0, "advisory_count": 0, "recorded_at": recorded_at}


def _run(command, tmp_path: Path, now: datetime = NOW) -> int:
    return command.run(argparse.Namespace(
        project_id="vnx-dev", now=now, store=str(tmp_path / "store"),
        state_dir=tmp_path / "state"))


def _seed(tmp_path: Path) -> Path:
    return _ledger(tmp_path / "state", [
        _row("codex_gate", "2026-12-02T10:00:00Z"),
        _row("kimi_gate", "2026-12-09T10:00:00Z", pr=2),
    ])


def test_writes_final_and_running_week(command, tmp_path, capsys):
    _seed(tmp_path)
    assert _run(command, tmp_path) == 0
    out = tmp_path / "state" / "review_calibration"
    assert json.loads(capsys.readouterr().out) == {"calibration_report": {
        "final": str(out / f"{FINAL}.md"), "running": str(out / f"{RUNNING}.md")}}
    for week, status, seat in ((FINAL, "final", "codex_gate"), (RUNNING, "running", "kimi_gate")):
        document = json.loads((out / f"{week}.json").read_text())
        assert (document["iso_week"], document["status"]) == (week, status)
        assert document["generated_at"] == "2026-12-10T04:10:00Z"
        assert [row["seat"] for row in document["rows"]] == [seat]
        text = (out / f"{week}.md").read_text()
        assert f"- status: {status}" in text and "- project: vnx-dev" in text
        assert command._report_script.render_table(document) in text


def test_second_run_keeps_final_and_rewrites_running(command, tmp_path, capsys):
    ledger = _seed(tmp_path)
    _run(command, tmp_path)
    out = tmp_path / "state" / "review_calibration"
    frozen = {name: (out / name).read_bytes() for name in (f"{FINAL}.md", f"{FINAL}.json")}
    with ledger.open("a", encoding="utf-8") as handle:
        for seat, day in (("late_seat", "2026-12-03"), ("new_seat", "2026-12-10")):
            handle.write(json.dumps(_row(seat, f"{day}T01:00:00Z", pr=3)) + "\n")
    capsys.readouterr()
    assert _run(command, tmp_path, NOW.replace(hour=9)) == 0
    assert json.loads(capsys.readouterr().out)["calibration_report"]["final"] is None
    assert {name: (out / name).read_bytes() for name in frozen} == frozen
    assert "new_seat" in (out / f"{RUNNING}.md").read_text()


def test_running_week_becomes_final_once_it_is_over(command, tmp_path):
    _seed(tmp_path)
    _run(command, tmp_path)
    _run(command, tmp_path, NOW.replace(day=17))
    out = tmp_path / "state" / "review_calibration"
    assert json.loads((out / f"{RUNNING}.json").read_text())["status"] == "final"


@pytest.mark.parametrize("content", ["{not json", "[]", "{}", '{"status": "other"}'])
def test_unreadable_existing_final_is_not_overwritten(command, tmp_path, capsys, content):
    _seed(tmp_path)
    target = tmp_path / "state" / "review_calibration" / f"{FINAL}.json"
    target.parent.mkdir(parents=True)
    target.write_text(content)
    assert _run(command, tmp_path) == 1
    assert target.read_text() == content
    assert "not written" in capsys.readouterr().err


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in directory.iterdir() if p.name != ".lock"}


def test_earlier_now_keeps_a_final_week(command, tmp_path, capsys):
    _seed(tmp_path)
    _run(command, tmp_path, NOW.replace(day=17))
    out = tmp_path / "state" / "review_calibration"
    frozen = {name: (out / name).read_bytes() for name in (f"{RUNNING}.md", f"{RUNNING}.json")}
    capsys.readouterr()
    assert _run(command, tmp_path) == 0
    assert json.loads(capsys.readouterr().out) == {"calibration_report": {
        "final": str(out / f"{FINAL}.md"), "running": None}}
    assert {name: (out / name).read_bytes() for name in frozen} == frozen
    assert json.loads((out / f"{RUNNING}.json").read_text())["status"] == "final"


@pytest.mark.parametrize("content", [
    b"{not json", b'{"status": "draft"}', b"{}", b"[]", b'{"status": null}', b"\xff\xfe"])
def test_unknown_running_week_writes_neither_week(command, tmp_path, capsys, content):
    _seed(tmp_path)
    out = tmp_path / "state" / "review_calibration"
    out.mkdir(parents=True)
    (out / f"{RUNNING}.json").write_bytes(content)
    (out / f"{RUNNING}.md").write_text("earlier")
    before = _snapshot(out)
    assert _run(command, tmp_path) == 1
    assert _snapshot(out) == before
    assert str(out / f"{RUNNING}.json") in capsys.readouterr().err


@pytest.mark.parametrize("week", [FINAL, RUNNING])
def test_dangling_symlink_week_writes_neither_week(command, tmp_path, capsys, week):
    _seed(tmp_path)
    out = tmp_path / "state" / "review_calibration"
    out.mkdir(parents=True)
    target = out / f"{week}.json"
    target.symlink_to(tmp_path / "gone.json")
    assert _run(command, tmp_path) == 1
    assert target.is_symlink()
    assert sorted(p.name for p in out.iterdir()) == [".lock", target.name]
    assert str(target) in capsys.readouterr().err


def test_absent_ledger_is_not_a_failure_and_writes_nothing(command, tmp_path, capsys):
    assert _run(command, tmp_path) == 0
    ledger = tmp_path / "state" / "review_gates" / "rounds.ndjson"
    assert json.loads(capsys.readouterr().out) == {
        "calibration_report": "ledger_absent", "ledger": str(ledger)}
    assert not (tmp_path / "state" / "review_calibration").exists()


@pytest.mark.parametrize("kind", ["directory", "dangling_symlink", "undecodable"])
def test_unreadable_ledger_writes_nothing(command, tmp_path, capsys, kind):
    path = tmp_path / "state" / "review_gates" / "rounds.ndjson"
    if kind == "directory":
        path.mkdir(parents=True)
    elif kind == "dangling_symlink":
        path.parent.mkdir(parents=True)
        path.symlink_to(tmp_path / "gone.ndjson")
    elif kind == "undecodable":
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe\n")
    assert _run(command, tmp_path) == 1
    line = json.loads(capsys.readouterr().out)
    assert line["calibration_report"] == "ledger_unreadable" and line["reason"]
    assert not (tmp_path / "state" / "review_calibration").exists()


def test_malformed_line_is_named_in_the_report(command, tmp_path):
    with _seed(tmp_path).open("a", encoding="utf-8") as handle:
        handle.write("{not json\n")
    assert _run(command, tmp_path) == 0
    text = (tmp_path / "state" / "review_calibration" / f"{RUNNING}.md").read_text()
    assert "UNREADABLE lines (not counted): 3 " in text


def test_daily_runs_the_step_after_verdict(command):
    cli = load_module("daily_metrics_cli_under_test", _SCRIPTS / "daily_metrics.py")
    modules, failures = cli.discover_commands(cli.commands_dir())
    assert failures == []
    ordered = sorted((m for m in modules if cli._daily_step(m) is not None),
                     key=lambda m: (cli._daily_step(m), m.__name__))
    names = [m.__name__.rsplit(".", 1)[-1] for m in ordered]
    assert names.index("calibration_report") > names.index("verdict")
    args = cli.build_parser().parse_args(["calibration-report", "--project-id", "vnx-dev"])
    assert args.func.__module__.endswith("calibration_report")
