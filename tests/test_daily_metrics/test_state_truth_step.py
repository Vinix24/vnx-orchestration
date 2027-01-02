"""ADR-134: the nightly line of the start fields and the row of clean days. Only the build is a stand-in; ids are invented."""
import fcntl
import importlib
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from daily_metrics import collect

try:
    step = importlib.import_module("daily_metrics.commands.state_truth")
except ImportError:  # the code from before this step: every test fails on the assertion of ``state``
    step = None

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PID, NEAR, SECRET = "proj-a", "proj-ab", "zz-planted-credential-zz"
ONE, TWO, THREE = "t0_index.queue.pending", "t0_index.timestamp", "t0_state.open_items.open_count"
GOOD = [[ONE, "true", "equal"], [TWO, "true", "equal"]]
BUILD = f"""import json, os, pathlib, sys, time
from datetime import datetime, timezone
sys.path.insert(0, {str(SCRIPTS / "lib")!r})
import state_truth
data = pathlib.Path(os.environ["VNX_DATA_DIR"])
plan = json.loads((data / "plan.json").read_text())
(data / "seen.json").write_text(json.dumps([os.environ["VNX_PROJECT_ID"], os.environ["VNX_STATE_DIR"], os.getcwd()]))
time.sleep(plan.get("sleep", 0))
built = plan.get("built") or datetime.now(timezone.utc).isoformat()
rows = [dict(zip(("field", "result", "code"), row)) for row in plan.get("rows", [])]
index = {{"timestamp": built, "state_truth": {{**state_truth.summary(rows, built), **plan.get("broken", {{}})}}}}
if plan.get("request"):
    (data / "state" / ".state_rebuild_request").touch()
if not plan.get("no_index"):
    (data / "state" / "t0_index.json").write_text(json.dumps(index))
sys.exit(plan.get("exit", 0))
"""


@pytest.fixture
def state(tmp_path, monkeypatch):
    assert step, "the command module state_truth is not there"
    engine = tmp_path / "engine" / "scripts"
    engine.mkdir(parents=True)
    (engine / "build_t0_state.py").write_text(BUILD)
    (tmp_path / "data" / "state").mkdir(parents=True)
    monkeypatch.setattr(step.state_rebuild_trigger, "_REPO_ROOT", engine.parent)
    monkeypatch.setattr(collect.CollectContext, "project_root", lambda self: tmp_path)
    monkeypatch.setenv("VNX_PYTHON", sys.executable)
    monkeypatch.setenv("VNX_STATE_REBUILD_TIMEOUT_S", "60")
    monkeypatch.setenv("VNX_DISPATCH_DIR", "/nowhere")  # of another session: the build must not follow it
    return tmp_path / "data" / "state"


def load_cli():
    return collect.load_module("daily_metrics_cli_state_truth", SCRIPTS / "daily_metrics.py")


def night(state, others=(), failures=(), **plan):
    """The steps of ``daily`` with the real runner; returns the last line of the file."""
    (state.parent / "plan.json").write_text(json.dumps(plan))
    cli = load_cli()
    cli.discover_commands = lambda _: ([step, *others], [])
    found = cli._run_daily_commands(SimpleNamespace(state_dir=str(state)), PID, datetime.now(timezone.utc), None)
    assert found == list(failures)
    return None if failures else json.loads((state / step.LEDGER_NAME).read_text().splitlines()[-1])


def line(day, *fields, project=PID, code=None, true=2):
    counts = {one: sum(row[1] == one for row in fields) for one in step.state_truth.RESULTS}
    return json.dumps({
        "schema": step.SCHEMA, "project_id": project, "day": day, "checked_at": f"{day}T03:10:00+00:00",
        "status": "not_measured" if code else "measured", "code": code, "counts": None if code else {**counts, "true": true},
        "fields": [dict(zip(("name", "result", "code"), row)) for row in fields]}) + "\n"


def read(state, capsys, *args, today=date(2026, 12, 4), code=0, project=PID):
    parsed = load_cli().build_parser().parse_args(["state-truth", "--project-id", project, "--state-dir", str(state), "--json", *args])
    parsed.today = today
    capsys.readouterr()
    assert parsed.func(parsed) == code
    report = json.loads(capsys.readouterr().out)
    parsed.json = False
    assert parsed.func(parsed) == code
    report["text"] = capsys.readouterr().out.splitlines()
    return report


def seed(state, *lines):
    (state / step.LEDGER_NAME).write_text("".join(lines))


@pytest.mark.parametrize("rows, status, codes", [
    (GOOD, "clean", []), ([*GOOD, [THREE, "untrue", "mismatch"]], "untrue", []),
    ([*GOOD, [THREE, "moved", "source_changed_after_build"]], "clean", []),
    ([[THREE, "moved", "source_changed_after_build"]], "not measured", ["no_field_true"]),  # nothing was compared
    ([*GOOD, [THREE, "not_measured", "source_absent"]], "clean", []),
    ([*GOOD, [THREE, "not_measured", "source_corrupt"]], "not measured", ["source_corrupt"])])
def test_a_night_writes_one_line_and_the_reader_judges_it(state, capsys, rows, status, codes):
    found = night(state, rows=rows, exit=int(status == "clean"))  # 1: built, with a degraded health
    assert found["project_id"] == PID and found["day"] == found["checked_at"][:10] and sum(found["counts"].values()) == len(rows)
    assert [[one["name"], one["result"], one["code"]] for one in found["fields"]] == [row for row in rows if row[1] != "true"]
    assert json.loads((state.parent / "seen.json").read_text()) == [PID, str(state), os.path.realpath(state.parents[1])]
    report = read(state, capsys, "--days", "1", today=date.fromisoformat(found["day"]) + timedelta(days=1))
    assert (report["days"][0]["status"], report["days"][0]["codes"]) == (status, codes)
    assert report["clean_in_a_row"] == (status == "clean") and len(report["days"]) == 1
    assert (THREE in report["text"][0]) == (status == "untrue")


@pytest.mark.parametrize("plan, code", [
    ({"exit": 2}, "build_failed"), ({"sleep": 60}, "build_time_limit"), ({"no_index": True}, "index_unreadable"),
    ({"built": "2026-01-01T00:00:00+00:00"}, "index_not_new"),  # yesterday's result is never tonight's
    ({"broken": {"status": "not_measured", "code": "time_limit"}}, "time_limit"),
    ({"broken": {"names": {"untrue": {f"t0_index.{SECRET}": "mismatch"}, "moved": {}, "not_measured": {}}}}, "result_corrupt"),
    ({"broken": {"names": {"untrue": {ONE: f"/home/{SECRET}"}, "moved": {}, "not_measured": {}}}}, "result_corrupt"),
    ({"broken": {"names": None}}, "result_corrupt"), ({"rows": []}, "result_corrupt")])
def test_a_night_without_a_result_says_why_and_repeats_nothing(state, capsys, monkeypatch, plan, code):
    if "sleep" in plan:
        monkeypatch.setenv("VNX_STATE_REBUILD_TIMEOUT_S", "1")
    found = night(state, **{"rows": [*GOOD, [THREE, "untrue", "mismatch"]], **plan})
    assert (found["status"], found["code"], found["counts"], found["fields"]) == ("not_measured", code, None, [])
    assert SECRET not in (state / step.LEDGER_NAME).read_text()
    report = read(state, capsys, today=date.fromisoformat(found["day"]) + timedelta(days=1))
    assert report["days"][0]["codes"] == [code] and report["clean_in_a_row"] == 0


def test_a_locked_build_is_not_measured_and_a_request_is_never_lost(state, monkeypatch):
    started = []
    monkeypatch.setattr(step.state_rebuild_trigger, "_start_runner", lambda folder, **where: started.append(folder))
    (state / ".state_rebuild_request").touch()
    assert night(state, rows=GOOD)["status"] == "measured" and started == []  # this build answers the earlier request
    night(state, rows=GOOD, request=True)
    assert started == [state]  # made during the build, so it gets a build of its own
    monkeypatch.setenv("VNX_STATE_REBUILD_TIMEOUT_S", "1")
    with (state / ".state_rebuild_run.lock").open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert night(state, rows=GOOD)["code"] == "build_locked"


def test_a_fault_in_this_step_never_costs_the_other_steps(state, monkeypatch):
    ran = []
    other = SimpleNamespace(DAILY_STEP=60, __name__="other", run=lambda args: ran.append(args.project_id))
    monkeypatch.setattr(step.state_truth, "kept", lambda index: 1 / 0)
    assert night(state, [other], rows=GOOD)["code"] == "step_failed" and ran == [PID]
    (state / step.LEDGER_NAME).unlink()
    (state / step.LEDGER_NAME).mkdir()
    night(state, [other], [{"command_failed": "state_truth", "exit_code": 1}], rows=GOOD)
    assert ran == [PID, PID]


def test_the_row_of_days_crosses_a_month_and_stops_at_a_night_without_a_run(state, capsys):
    assert [one["status"] for one in read(state, capsys)["days"]] == ["no run"] * 14 and not list(state.iterdir())
    days = ["2026-11-27", "2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"]
    seed(state, *map(line, days), line("2026-12-04", [ONE, "untrue", "mismatch"]))
    report = read(state, capsys, "--days", "2")
    assert [one["day"] for one in report["days"]] == ["2026-12-03", "2026-12-02"]  # the newest first, from the last full day
    assert report["clean_in_a_row"] == 5 and report["today"]["status"] == "untrue"  # longer than the rows that are shown
    assert report["text"][-1] == "clean days in a row, up to 2026-12-03: 5"
    assert [one["status"] for one in read(state, capsys)["days"]][4:7] == ["clean", "no run", "clean"]


@pytest.mark.parametrize("first, second, status", [
    ({}, {"bad": 1}, "untrue"), ({"bad": 1}, {}, "untrue"), ({"bad": 1}, {"code": "build_failed"}, "untrue"),
    ({}, {"code": "build_failed"}, "not measured"), ({"code": "build_failed"}, {}, "clean")])
def test_the_later_line_counts_and_an_untrue_stays(state, capsys, first, second, status):
    seed(state, *(line("2026-12-03", *[[ONE, "untrue", "mismatch"]] * one.pop("bad", 0), **one)
                  for one in (dict(first), dict(second))))
    report = read(state, capsys)
    assert report["days"][0]["status"] == status and report["clean_in_a_row"] == (status == "clean")


@pytest.mark.parametrize("torn, hit", [
    (lambda good: good[:len(good) // 2] + "\n", [1]), (lambda good: good[:20] + "\n", [0, 1, 2]),  # its day is lost
    (lambda good: good.replace('"true": 2', '"true": NaN'), [1]), (lambda good: good.replace(step.SCHEMA, "other/9"), [1])])
def test_a_torn_line_is_never_a_clean_day(state, capsys, torn, hit):
    seed(state, line("2026-12-01"), torn(line("2026-12-02")), line("2026-12-03"))
    report = read(state, capsys, code=1)
    assert [n for n, one in enumerate(report["days"]) if one["codes"] == ["line_unreadable"]] == hit
    assert report["clean_in_a_row"] == hit[0]


def test_a_new_line_stays_apart_from_a_torn_one_also_with_short_writes(state, monkeypatch):
    seed(state, line("2026-12-01")[:60])
    write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: write(fd, data[:7]))
    assert night(state, rows=GOOD)["status"] == "measured"
    assert (state / step.LEDGER_NAME).read_text().count("\n") == 2


def test_a_file_that_cannot_be_read_is_no_clean_day(state, capsys):
    (state / "elsewhere").write_text(line("2026-12-03"))
    (state / step.LEDGER_NAME).symlink_to(state / "elsewhere")
    report = read(state, capsys, code=1)
    assert {(one["status"], *one["codes"]) for one in report["days"]} == {("not measured", "file_unreadable")}


def test_two_projects_in_one_file_stay_apart(state, capsys):
    seed(state, line("2026-12-03"), line("2026-12-03", [ONE, "untrue", "mismatch"], project=NEAR), line("2026-12-02", project=NEAR))
    assert [one["status"] for one in read(state, capsys)["days"]][:2] == ["clean", "no run"]
    assert [one["status"] for one in read(state, capsys, project=NEAR)["days"]][:2] == ["untrue", "clean"]


@pytest.mark.parametrize("args", [["--days", "0"], ["--days", "x"], ["--days", "367"], ["--project-id", "../x"]])
def test_a_wrong_call_is_refused(state, args):
    with pytest.raises(SystemExit) as stopped:
        raise SystemExit(load_cli().main(["state-truth", "--project-id", PID, "--state-dir", str(state), *args]))
    assert stopped.value.code == 2
