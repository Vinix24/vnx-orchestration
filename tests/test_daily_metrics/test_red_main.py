"""``red-main`` (FQ-6a), driven through ``run`` with a fake ``gh`` runner."""
from __future__ import annotations

import json
import multiprocessing
import sys
from argparse import Namespace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import config_global
import dispatch_bridge
from daily_metrics import collect, github_fetch
from daily_metrics import red_main as reader_mod
from daily_metrics.github_fetch import RunReader, RunReadFailure
from daily_metrics.commands import red_main

TODAY = date(2026, 12, 29)
NODE = "tests/test_a.py::test_b"


def log(*failed, count=None, message="assert 1 == 0"):
    body = ["=========================== short test summary info ============================",
            *[f"FAILED {node} - {message}" for node in failed],
            f"{count or len(failed)} failed, 14342 passed, 12 subtests passed in 728.61s (0:12:08)"]
    return "".join(f"2026-12-28T10:00:00.1234567Z {line}\n" for line in ["tests/test_a.py:7: Err", *body])


def commit(url, newer=None):
    """The commits answer: one commit for both sides, unless ``newer`` says otherwise."""
    answer = [{"sha": "c0ffee"}] if newer is None or "sha=trunk" not in url else newer
    answer = [] if newer == "none" else answer
    return 0, (answer if isinstance(answer, str) else json.dumps(answer)).encode(), b""


def gh(logs, *, last="success", first="failure", fail="", total=None, job="shard 1",
       newer=None, on=TODAY):
    """``logs``: run id -> job log of its first attempt. The listing shows the LAST conclusion."""
    def runner(args, cwd):
        if args[1] == "repo":
            return 0, json.dumps({"nameWithOwner": "o/r", "defaultBranchRef": {"name": "trunk"}}), ""
        if args[1] == "run":
            raise AssertionError("a rerun was asked of a fake that allows none")
        url = args[2]
        if fail and fail in url:
            return 1, "", "boom"
        if "/logs" in url:
            return 0, logs[int(url.split("/")[-2])].encode(), b""
        if "/commits?" in url:
            return commit(url, newer)
        if "/jobs?" in url:
            run_id = int(url.split("/runs/")[1].split("/")[0])
            data = {"total_count": 1, "jobs": [{"id": run_id, "name": job, "conclusion": "failure"}]}
        elif "/attempts/" in url:
            data = {"conclusion": first}
        else:
            assert "event=push&branch=trunk" in url
            rows = [{"id": i, "run_attempt": 2, "conclusion": last, "head_sha": "abc123" * 3}
                    for i in logs] if f"created={on}" in url else []
            data = {"total_count": total or len(rows), "workflow_runs": rows}
        return 0, json.dumps(data), ""
    return runner


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setattr(config_global, "config_file_path", lambda: tmp_path / "global.json")
    for key in (red_main.SINCE_KEY, red_main.WORKFLOWS_KEY):
        monkeypatch.delenv(key.replace("VNX_", "VNX_OVERRIDE_"), raising=False)
    state = tmp_path / "data" / "state"
    # The import of open_items_manager writes these; set here, monkeypatch takes them back.
    monkeypatch.setenv("VNX_HOME", str(red_main._SCRIPTS.parent))
    for name in ("PROJECT_ROOT", "VNX_CANONICAL_ROOT", "VNX_INTELLIGENCE_DIR", "VNX_SKILLS_DIR"):
        monkeypatch.setenv(name, str(tmp_path))
    if str(red_main._SCRIPTS) not in sys.path:
        sys.path.append(str(red_main._SCRIPTS))
    import open_items_manager
    for name, file in (("STATE_DIR", ""), ("OPEN_ITEMS_FILE", "open_items.json"),
                       ("DIGEST_FILE", "open_items_digest.json"), ("MARKDOWN_FILE", "open_items.md"),
                       ("AUDIT_LOG", "open_items_audit.jsonl")):
        monkeypatch.setattr(open_items_manager, name, state / file if file else state)
    return state


def call(state, runner, **extra):
    args = dict(project_id="vnx-test", since=str(TODAY), state_dir=str(state), dry_run=False, rerun=False,
                json=True, runner=runner, today=TODAY, workflow=["CI"], project_root=state.parent)
    return red_main.run(Namespace(**{**args, **extra}))


def items(state):
    path = state / "open_items.json"
    return json.loads(path.read_text())["items"] if path.exists() else []


def briefs(state):
    return sorted((state.parent / "dispatches" / "pending").glob("*/dispatch-spec.json"))


def ledger(state):
    return [json.loads(x)["status"] for x in (state / red_main.LEDGER_NAME).read_text().splitlines()]


def test_red_then_green_gives_one_item_and_one_brief_once(state, capsys):
    runner = gh({1: log(NODE)})
    assert call(state, runner) == 0
    assert call(state, runner) == 0
    assert [i["severity"] for i in items(state)] == ["warn"]
    spec = json.loads(briefs(state)[0].read_text())
    assert len(briefs(state)) == 1
    assert (spec["role"], spec["task_class"], spec["origin_oi"]) == (
        "quality-engineer", "05_debugging", items(state)[0]["id"])
    assert ledger(state) == ["claimed", "done"]
    brief = (briefs(state)[0].parent / "instruction.md").read_text()
    assert "Commit: abc123abc123\n" in brief and "tests/test_a.py:7" in brief


def test_the_nested_summary_gives_the_outer_test_only():
    text = "\n".join([
        "=========================== short test summary info ============================",
        "FAILED tests/test_env.py::test_x[set-at-the-start] - AssertionError: ..... [ 40%]",
        "  =========================== short test summary info ============================",
        r"  ERROR tests/test_plan.py::test_y[C:\\outside\\x.py] - Failed: left new entries",
        "  176 passed, 2 warnings, 1 error in 20.75s",
        "assert 1 == 0",
        "1 failed, 14342 passed, 10 skipped, 50 warnings, 12 subtests passed in 728.61s (0:12:08)"])
    names, problem = reader_mod.parse_log(text)
    assert list(names) == ["tests/test_env.py::test_x[set-at-the-start]"] and problem is None


def test_of_two_summaries_at_the_first_column_only_the_last_counts():
    names, problem = reader_mod.parse_log(log(NODE) + log("tests/test_c.py::test_d"))
    assert list(names) == ["tests/test_c.py::test_d"] and problem is None


@pytest.mark.parametrize("runner,word", [
    (gh({1: log(NODE, count=2)}), "unknown"),
    (gh({1: "Error: the runner lost its connection\n"}), "unknown"),
    (gh({1: log(NODE)}, last="failure"), "still_red"),
    (gh({1: log(NODE)}, first="cancelled"), "cancelled"),
])
def test_what_gives_no_finding_is_counted(state, capsys, runner, word):
    assert call(state, runner) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"] == {word: 1} and report["findings"] == [] and items(state) == []


def test_parameters_share_one_item_and_a_closed_item_does_not_count(state):
    assert call(state, gh({1: log(NODE + "[a]"), 2: log(NODE + "[b]")})) == 0
    assert len(items(state)) == 1 and len(briefs(state)) == 1
    assert [e["report_path"].split("/runs/")[1] for e in items(state)[0]["evidence"]] == ["2/attempts/1"]
    data = json.loads((state / "open_items.json").read_text())
    data["items"][0]["status"] = "done"
    (state / "open_items.json").write_text(json.dumps(data))
    assert call(state, gh({3: log(NODE)})) == 0
    assert len(items(state)) == 2 and len(briefs(state)) == 2


def test_death_between_item_and_brief_is_taken_up_again(state, monkeypatch):
    class Died(BaseException):
        pass

    def die(**kwargs):
        raise Died

    with monkeypatch.context() as patch:
        patch.setattr(dispatch_bridge, "stage_spec_bundle", die)
        with pytest.raises(Died):
            call(state, gh({1: log(NODE)}))
    assert len(items(state)) == 1 and not briefs(state) and ledger(state) == ["claimed"]
    assert call(state, gh({}, newer=[{"sha": "beef" * 3}])) == 0 and not briefs(state)  # changed since
    assert call(state, gh({})) == 0  # the run has left the window: the claim alone is enough
    assert len(items(state)) == 1 and len(briefs(state)) == 1 and ledger(state) == ["claimed", "done"]


def test_a_staged_brief_that_moved_on_is_not_staged_again(state, monkeypatch):
    real = dispatch_bridge.stage_spec_bundle

    def stage_then_die(**kwargs):
        real(**kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(dispatch_bridge, "stage_spec_bundle", stage_then_die)
        with pytest.raises(KeyboardInterrupt):
            call(state, gh({1: log(NODE)}))
    bundle = briefs(state)[0].parent
    completed = state.parent / "dispatches" / "completed"
    completed.mkdir()
    bundle.rename(completed / bundle.name)
    assert ledger(state) == ["claimed"]
    assert call(state, gh({})) == 0
    assert not briefs(state) and ledger(state) == ["claimed", "done"]


def test_two_processes_make_one_item_and_one_brief(state):
    fork = multiprocessing.get_context("fork")
    both = [fork.Process(target=lambda: call(state, gh({1: log(NODE)}))) for _ in range(2)]
    for process in both:
        process.start()
    for process in both:
        process.join(60)
    assert [p.exitcode for p in both] == [0, 0]
    assert len(items(state)) == 1 and len(briefs(state)) == 1 and ledger(state) == ["claimed", "done"]


@pytest.mark.parametrize("fail,budget,kept", [("runs/2/attempts", 200, 1), ("", 5, 0)])
def test_a_partial_read_is_incomplete_and_keeps_what_it_read(state, capsys, monkeypatch, fail, budget, kept):
    monkeypatch.setattr(reader_mod, "MAX_CALLS", budget)  # 5: repo, day, attempt, jobs, log
    assert call(state, gh({1: log(NODE), 2: log("tests/test_c.py::test_d")}, fail=fail)) == 1
    assert json.loads(capsys.readouterr().out)["incomplete"]
    assert len(items(state)) == kept and len(briefs(state)) == kept  # 5: none left to look at the file


def test_a_day_above_the_search_cap_is_incomplete_and_keeps_its_rows(state, capsys):
    assert call(state, gh({1: log(NODE)}, total=reader_mod.SEARCH_CAP + 1)) == 1
    assert "more than 1000 runs" in json.loads(capsys.readouterr().out)["incomplete"][0]
    assert len(items(state)) == 1 and len(briefs(state)) == 1


def test_a_spent_budget_names_the_days_it_did_not_read(state, capsys, monkeypatch):
    monkeypatch.setattr(reader_mod, "MAX_CALLS", 1)  # the repository call spends it
    assert call(state, gh({}), since=str(TODAY - timedelta(days=2))) == 1
    incomplete = json.loads(capsys.readouterr().out)["incomplete"]
    assert incomplete[-1] == "the later days: call_budget_exhausted"


@pytest.mark.parametrize("before", ["got ", "x " * 142], ids=["at-the-start", "across-the-cut"])
def test_a_secret_in_the_message_reaches_neither_text(state, capsys, before):
    planted = "ghp_" + "a1B2" * 9
    texts = every_text(state, capsys, gh({1: log(NODE, message=before + planted)}))
    assert not [i for i in range(len(planted) - 7) if planted[i:i + 8] in texts]
    brief = (briefs(state)[0].parent / "instruction.md").read_text()
    for text in (items(state)[0]["details"], brief):
        assert "message withheld" in text and "/runs/1/attempts/1" in text


def every_text(state, capsys, runner):
    """JSON output, plain output, ledger, items and briefs after two good calls."""
    assert call(state, runner) == 0
    out = capsys.readouterr().out
    assert call(state, runner, json=False) == 0
    out += capsys.readouterr().out + (state / red_main.LEDGER_NAME).read_text()
    return out + json.dumps(items(state)) + "".join(
        (b.parent / "instruction.md").read_text() for b in briefs(state))


def test_a_secret_in_a_parameter_keeps_one_key_per_case(state, capsys):
    planted = "ghp_" + "a1B2" * 9
    texts = every_text(state, capsys, gh({1: log(f"{NODE}[{planted}]")}))
    assert planted not in texts and f"{NODE}[withheld-" in texts and f"Test: {NODE}\n" in texts
    assert NODE in items(state)[0]["title"] and ledger(state) == ["claimed", "done"]
    assert len(items(state)) == 1 and len(briefs(state)) == 1
    assert call(state, gh({1: log(f"{NODE}[{planted}x]")})) == 0
    lines = (state / red_main.LEDGER_NAME).read_text().splitlines()
    assert len({json.loads(line)["node_id"] for line in lines}) == 2


def test_a_secret_in_the_job_name_or_a_place_is_withheld(state, capsys):
    planted = "ghp_" + "a1B2" * 9
    text = f"2026-12-28T10:00:00Z tests/{planted}.py:7: Err\n" + log(NODE)
    texts = every_text(state, capsys, gh({1: text}, job=f"shard {planted}"))
    assert planted not in texts and "Shard: withheld" in texts and "tests/test_a.py:7" in texts


def test_a_secret_in_the_test_name_makes_the_job_unknown(state, capsys):
    planted = "ghp_" + "a1B2" * 9
    texts = every_text(state, capsys, gh({1: log(f"tests/test_a.py::{planted}::test_b")}))
    assert planted not in texts and "job 1: a test name matched a secret pattern" in texts
    assert "unknown: 1" in texts and not items(state) and not briefs(state)


CUT_OFF = json.dumps({"status": "done", "project_id": "vnx-test", "node_id": NODE,
                      "item_id": "OI-1", "run_id": 9, "attempt": 1})  # valid, but no newline


@pytest.mark.parametrize("content", ["{broken\n", CUT_OFF])
def test_a_damaged_ledger_stops_the_writing(state, capsys, content):
    state.mkdir(parents=True)
    (state / red_main.LEDGER_NAME).write_text(content)
    assert call(state, gh({1: log(NODE)})) == 1
    assert "cannot be used" in json.loads(capsys.readouterr().out)["refused"][0]
    assert not items(state) and not briefs(state)


@pytest.mark.parametrize("extra,code", [({"dry_run": True}, 0), ({"state_dir": "other"}, 2),
                                        ({"since": "2026-01-01"}, 2)])
def test_dry_run_and_wrong_calls_write_nothing(state, tmp_path, extra, code):
    if "state_dir" in extra:
        extra = {"state_dir": str(tmp_path / "other")}
    assert call(state, gh({1: log(NODE)}), **extra) == code
    assert not state.parent.exists() and not (tmp_path / "other").exists()


def listed(run_id, conclusion="failure", *, day=None, workflow=7, attempt=1):
    """One run of the listing; a higher ``run_id`` is a newer one unless ``day`` says so."""
    return {"id": run_id, "run_attempt": attempt, "conclusion": conclusion, "workflow_id": workflow,
            "name": "CI" if workflow == 7 else "Deploy",
            "head_sha": "abc123" * 3, "created_at": f"2026-12-28T{day or run_id:02d}:00:00Z"}


class Died(BaseException):
    """The process ends here; no handler of the command catches it."""


class Listing:
    """``gh`` over a fixed listing; ``started`` holds every accepted rerun."""

    def __init__(self, *rows, refuse=None, logs=None, now=None, die=False):
        self.rows, self.refuse, self.started = rows, dict(refuse or {}), []
        self.now, self.asked, self.die = dict(now or {}), [], die  # now: run id -> attempt
        self.reads = gh(logs or {})

    def __call__(self, args, cwd):
        if args[1:3] == ["run", "rerun"]:
            if self.die:
                raise Died
            run_id = int(args[3])
            if run_id in self.refuse:
                return 1, "", self.refuse[run_id]
            self.started.append(run_id)
            return 0, "", ""
        tail = args[-1].partition("/actions/runs/")[2]
        if tail.isdigit():
            self.asked.append(int(tail))
            answer = self.now.get(int(tail), 1)
            if answer == "boom":
                return 1, "", "boom"
            return 0, json.dumps({} if answer == "absent" else {"run_attempt": answer}), ""
        if "event=push" in " ".join(args):
            rows = list(self.rows) if f"created={TODAY}" in args[2] else []
            return 0, json.dumps({"total_count": len(rows), "workflow_runs": rows}), ""
        return self.reads(args, cwd)


def rerun(state, capsys, runner, **extra):
    code = call(state, runner, rerun=True, **extra)
    return code, json.loads(capsys.readouterr().out)


def ids(entries):
    return [entry["run_id"] for entry in entries]


def test_an_old_red_run_is_started_once_and_then_read(state, capsys):
    runner = Listing(listed(1), listed(2, "success"))
    code, report = rerun(state, capsys, runner)
    assert (code, runner.started) == (0, [1])
    assert report["reruns"] == [{"run_id": 1, "sha": "abc123abc123",
                                 "url": "https://github.com/o/r/actions/runs/1"}]
    assert rerun(state, capsys, runner)[1]["reruns"] == [] and runner.started == [1]
    later = Listing(listed(1, "success", attempt=2), listed(2, "success"), logs={1: log(NODE)})
    assert rerun(state, capsys, later)[0] == 0 and later.started == []
    assert len(items(state)) == 1 and len(briefs(state)) == 1
    assert ledger(state) == ["rerun_claimed", "rerun", "claimed", "done"]


@pytest.mark.parametrize("rows", [
    [listed(1, "success"), listed(2)],
    [listed(1), listed(2, "success", workflow=8)],
    [listed(2), listed(1, "success")],
    [listed(1, "cancelled"), listed(2, "success")],
    [listed(1, attempt=2), listed(2, "success")],
], ids=["newest-red", "other-workflow", "older-green", "cancelled", "second-attempt"])
def test_what_is_not_started_again(state, capsys, rows):
    runner = Listing(*rows)
    code, report = rerun(state, capsys, runner)
    assert (code, runner.started, report["reruns"], report["reruns_left"]) == (0, [], [], [])


@pytest.mark.parametrize("field", ["workflow_id", "created_at"])
@pytest.mark.parametrize("value", ["absent", None, "nonsense"])
def test_a_run_without_workflow_or_time_is_not_started_and_is_named(state, capsys, field, value):
    rows = [listed(1), listed(2, "success")]
    for row in rows:
        row.pop(field) if value == "absent" else row.update({field: value})
    runner = Listing(*rows)
    code, report = rerun(state, capsys, runner)
    assert (code, runner.started) == (1, []) and "run 1: no workflow" in report["incomplete"][0]


def test_the_five_oldest_are_started_and_the_rest_is_left(state, capsys):
    runner = Listing(*[listed(i) for i in (7, 6, 5, 4, 3, 2, 1)], listed(8, "success"))
    report = rerun(state, capsys, runner)[1]
    assert runner.started == [1, 2, 3, 4, 5] and ids(report["reruns_left"]) == [6, 7]


def test_a_spent_budget_leaves_the_runs_over(state, capsys, monkeypatch):
    monkeypatch.setattr(reader_mod, "MAX_CALLS", 3)  # repository, day, one rerun
    for dry_run in (True, False):
        runner = Listing(listed(1), listed(2), listed(3, "success"))
        report = rerun(state, capsys, runner, dry_run=dry_run)[1]
        assert (ids(report["reruns"]), ids(report["reruns_left"])) == ([1], [2])


def test_a_refusal_leaves_an_open_claim_that_is_tried_again(state, capsys):
    rows = [listed(1), listed(2), listed(3), listed(4, "success")]
    runner = Listing(*rows, refuse={2: "run 2 is too old to be rerun"})
    code, report = rerun(state, capsys, runner)
    assert (code, runner.started, ids(report["reruns"])) == (1, [1, 3], [1, 3])
    assert report["refused"] == ["run 2: run 2 is too old to be rerun"]
    assert ledger(state) == ["rerun_claimed", "rerun", "rerun_claimed", "rerun_claimed", "rerun"]
    again = Listing(*rows)
    assert rerun(state, capsys, again)[0] == 0 and (again.asked, again.started) == ([2], [2])


@pytest.mark.parametrize("before", ["got ", "x " * 142], ids=["at-the-start", "across-the-cut"])
def test_a_secret_in_the_refusal_is_nowhere(state, capsys, before):
    planted = "ghp_" + "a1B2" * 9
    runner = Listing(listed(1), listed(2, "success"), refuse={1: before + planted})
    assert call(state, runner, rerun=True) == 1 and call(state, runner, rerun=True, json=False) == 1
    out = capsys.readouterr().out
    assert not [i for i in range(len(planted) - 7) if planted[i:i + 8] in out]
    assert "message withheld" in out


def test_a_dry_run_names_the_runs_and_writes_nothing(state, capsys):
    runner = Listing(listed(1), listed(2, "success"))
    code, report = rerun(state, capsys, runner, dry_run=True)
    assert (code, ids(report["reruns"]), runner.started) == (0, [1], [])
    assert not state.parent.exists()


def test_without_the_option_nothing_is_started_or_added(state, capsys):
    runner = Listing(listed(1), listed(2, "success"))
    assert call(state, runner) == 0 and runner.started == []
    assert not {"reruns", "reruns_left"} & set(json.loads(capsys.readouterr().out))


@pytest.mark.parametrize("status", ["rerun", "rerun_claimed"])
def test_a_rerun_line_without_a_run_id_stops_the_writing(state, capsys, status):
    state.mkdir(parents=True)
    line = json.dumps({"status": status, "project_id": "vnx-test", "sha": "a", "url": "u",
                       "ts": "t"}) + "\n"
    (state / red_main.LEDGER_NAME).write_text(line)
    runner = Listing(listed(1), listed(2, "success"))
    code, report = rerun(state, capsys, runner)
    assert (code, runner.started) == (1, []) and "cannot be used" in report["refused"][0]
    assert (state / red_main.LEDGER_NAME).read_text() == line


def test_two_processes_start_each_run_once(state, tmp_path):
    marks = tmp_path / "started"

    def one():
        runner = Listing(listed(1), listed(2), listed(3, "success"))

        def marking(args, cwd):
            if args[1:3] == ["run", "rerun"]:
                with marks.open("a") as handle:
                    handle.write(args[3] + "\n")
            return runner(args, cwd)
        sys.exit(call(state, marking, rerun=True))

    fork = multiprocessing.get_context("fork")
    both = [fork.Process(target=one) for _ in range(2)]
    for process in both:
        process.start()
    for process in both:
        process.join(60)
    assert [p.exitcode for p in both] == [0, 0]
    assert sorted(marks.read_text().split()) == ["1", "2"] and ledger(state) == ["rerun_claimed", "rerun"] * 2


def unwritable(monkeypatch, status):
    """Writing a ledger line of ``status`` fails, as on a full disk."""
    real = red_main._append

    def append(fd, record):
        if record["status"] == status:
            raise OSError("disk full")
        real(fd, record)
    monkeypatch.setattr(red_main, "_append", append)


THREE = (listed(1), listed(2), listed(3), listed(4, "success"))


def test_an_accepted_rerun_that_was_not_recorded_is_not_started_again(state, capsys, monkeypatch):
    first = Listing(*THREE)
    with monkeypatch.context() as patch:
        unwritable(patch, "rerun")
        code, report = rerun(state, capsys, first)
    assert (code, first.started, ids(report["reruns_left"])) == (1, [1], [2, 3])
    assert "started but not recorded" in report["refused"][0]
    assert ledger(state) == ["rerun_claimed"]
    again = Listing(*THREE, now={1: 2})  # the old list; the run itself shows attempt 2
    code, report = rerun(state, capsys, again)
    assert (code, again.asked, again.started, ids(report["reruns"])) == (0, [1], [2, 3], [2, 3])
    assert ledger(state)[:2] == ["rerun_claimed", "rerun"]


def test_a_process_that_died_before_the_call_is_started_once(state, capsys):
    rows = (listed(1), listed(2, "success"))
    with pytest.raises(Died):
        call(state, Listing(*rows, die=True), rerun=True)
    assert ledger(state) == ["rerun_claimed"]
    again = Listing(*rows)
    assert rerun(state, capsys, again)[0] == 0 and (again.asked, again.started) == ([1], [1])
    assert rerun(state, capsys, again)[0] == 0 and again.started == [1]
    assert ledger(state) == ["rerun_claimed", "rerun"]


def test_a_claim_that_cannot_be_written_starts_nothing(state, capsys, monkeypatch):
    unwritable(monkeypatch, "rerun_claimed")
    runner = Listing(*THREE)
    code, report = rerun(state, capsys, runner)
    assert (code, runner.started, report["reruns"], ids(report["reruns_left"])) == (1, [], [], [2, 3])
    assert "nothing started" in report["refused"][0]


@pytest.mark.parametrize("answer", ["boom", "absent", None, "2", 0, True])
def test_an_unreadable_attempt_of_a_claimed_run_starts_nothing(state, capsys, answer):
    rows = (listed(1), listed(2, "success"))
    with pytest.raises(Died):
        call(state, Listing(*rows, die=True), rerun=True)
    runner = Listing(*rows, now={1: answer})
    code, report = rerun(state, capsys, runner)
    assert (code, runner.asked, runner.started, report["reruns"]) == (1, [1], [], [])
    assert report["refused"][0].startswith("run 1: ") and ledger(state) == ["rerun_claimed"]


def test_a_rate_limit_during_a_rerun_leaves_the_others_over(state, capsys):
    runner = Listing(*THREE, refuse={1: "HTTP 429: rate limit"})
    report = rerun(state, capsys, runner)[1]
    assert (runner.started, ids(report["reruns_left"]), len(report["refused"])) == ([], [2, 3], 1)


def test_a_rerun_line_of_another_project_does_not_count(state, capsys):
    state.mkdir(parents=True)
    (state / red_main.LEDGER_NAME).write_text(json.dumps(
        {"status": "rerun", "project_id": "vnx-test-2", "run_id": 1, "sha": "a", "url": "u",
         "ts": "t"}) + "\n")
    runner = Listing(listed(1), listed(2, "success"))
    assert rerun(state, capsys, runner)[0] == 0 and runner.started == [1]


def daily(state, monkeypatch, runner, since=None, workflows=None):
    """The step as ``daily`` runs it; returns ``(failures, calls made)``."""
    cli = collect.load_module("daily_metrics_cli_red_main", red_main._SCRIPTS / "daily_metrics.py")
    calls = []

    def counting(args, cwd, **_):
        calls.append(args)
        return runner(args, cwd)

    monkeypatch.setattr(github_fetch, "_default_runner", counting)
    monkeypatch.setattr(github_fetch, "_binary_runner", counting)
    monkeypatch.setattr(collect.CollectContext, "project_root", lambda self: state.parent)
    for key, value in ((red_main.SINCE_KEY, since), (red_main.WORKFLOWS_KEY, workflows)):
        if value is not None:
            monkeypatch.setenv(key.replace("VNX_", "VNX_OVERRIDE_"), str(value))
    monkeypatch.setattr(cli, "discover_commands", lambda _: ([red_main], []))
    args = Namespace(state_dir=str(state))
    now = datetime(TODAY.year, TODAY.month, TODAY.day, 6, tzinfo=timezone.utc)
    return cli._run_daily_commands(args, "vnx-test", now, None), calls


YESTERDAY = TODAY - timedelta(days=1)


def test_daily_follows_from_the_set_day_and_adds_nothing_twice(state, capsys, monkeypatch):
    runner = gh({1: log(NODE)}, on=YESTERDAY)
    failures, calls = daily(state, monkeypatch, runner, since=YESTERDAY)
    assert failures == [] and len(items(state)) == 1 and len(briefs(state)) == 1
    assert not [c for c in calls if f"created={YESTERDAY - timedelta(days=1)}" in c[-1]]
    failures, calls = daily(state, monkeypatch, runner, since=YESTERDAY)
    assert failures == [] and len(items(state)) == 1 and len(briefs(state)) == 1
    assert not [c for c in calls if "/commits?" in c[-1]]  # a done finding asks nothing


def test_daily_without_the_setting_makes_no_call_and_says_nothing(state, capsys, monkeypatch):
    assert daily(state, monkeypatch, gh({1: log(NODE)}), workflows="CI") == ([], [])
    assert capsys.readouterr() == ("", "") and not items(state)


@pytest.mark.parametrize("since", ["tomorrow", "20261228", "2026-02-30", TODAY + timedelta(days=1)])
def test_daily_refuses_a_wrong_day_and_names_the_key(state, capsys, monkeypatch, since):
    assert daily(state, monkeypatch, gh({}), since=since) == (
        [{"command_failed": "red_main", "exit_code": 2}], [])
    assert red_main.SINCE_KEY in capsys.readouterr().err


def test_daily_refuses_a_setting_that_cannot_be_read(state, monkeypatch):
    monkeypatch.setattr(red_main, "resolve_with_source", lambda *a, **k: (None, "unreadable"))
    assert daily(state, monkeypatch, gh({}))[0] == [{"command_failed": "red_main", "exit_code": 2}]


@pytest.mark.parametrize("workflows,started", [("Deploy", [2]), (" CI , Nightly", [1]), (None, [])])
def test_daily_starts_only_the_named_workflows(state, capsys, monkeypatch, workflows, started):
    runner = Listing(listed(1), listed(2, workflow=8), listed(3, "success"),
                     listed(4, "success", workflow=8))
    assert daily(state, monkeypatch, runner, since=TODAY, workflows=workflows)[0] == []
    assert runner.started == started


def test_rerun_by_hand_without_a_name_is_refused_before_any_call(state, capsys):
    calls = []
    assert call(state, lambda *a, **k: calls.append(a), rerun=True, workflow=None) == 2
    assert calls == [] and "--workflow" in capsys.readouterr().err


def test_the_option_wins_over_the_setting(state, capsys, monkeypatch):
    monkeypatch.setenv("VNX_OVERRIDE_RED_MAIN_RERUN_WORKFLOWS", "Deploy")
    for option, started in ((None, [2]), (["CI"], [1])):
        runner = Listing(listed(1), listed(2, workflow=8), listed(3, "success"),
                         listed(4, "success", workflow=8))
        assert rerun(state, capsys, runner, workflow=option)[0] == 0 and runner.started == started


@pytest.mark.parametrize("name", [None, "", 7])
def test_a_run_without_a_name_is_not_started_and_is_named(state, capsys, name):
    runner = Listing({**listed(1), "name": name}, listed(2, "success"))
    code, report = rerun(state, capsys, runner)
    assert (code, runner.started) == (1, []) and "run 1: no workflow name" in report["incomplete"][0]


@pytest.mark.parametrize("newer,word", [([{"sha": "beef" * 3}], "beefbeefbeef"), ([], "gone")])
def test_a_test_file_that_changed_since_gives_no_item(state, capsys, newer, word):
    assert call(state, gh({1: log(NODE)}, newer=newer)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["changed_since"] == [{"node_id": NODE, "sha": "abc123abc123", "newer": word}]
    assert report["counts"] == {"changed_since": 1} and report["findings"] == []
    assert not items(state) and not briefs(state) and not ledger(state)


@pytest.mark.parametrize("newer", ["<html>", {"sha": "c0ffee"}, [{}], [{"sha": None}], [7], "none"])
def test_an_unreadable_commits_answer_is_incomplete_and_is_looked_at_again(state, capsys, newer):
    assert call(state, gh({1: log(NODE)}, newer=newer)) == 1
    report = json.loads(capsys.readouterr().out)
    assert "commits of tests/test_a.py" in report["incomplete"][0] and report["findings"] == []
    assert not items(state) and not briefs(state)
    assert call(state, gh({1: log(NODE)})) == 0 and len(briefs(state)) == 1


FLAG = "--allow-escape-sequences"
LOG_BYTES = b"\x1b[31mred\x1b[0m\n"


def log_runner(*, old=False, refusal=None):
    """A ``gh`` that records its command lines; ``old`` does not know the flag."""
    calls = []

    def runner(args, cwd):
        calls.append(args)
        if refusal is not None:
            return 1, b"", refusal
        if old and FLAG in args:
            return 1, b"", b"unknown flag: --allow-escape-sequences\n"
        return 0, LOG_BYTES, b""
    return runner, calls


def test_download_asks_a_new_gh_with_the_flag(tmp_path):
    runner, calls = log_runner()
    assert RunReader(tmp_path, 5, runner).download("repos/o/r/actions/jobs/1/logs") == LOG_BYTES
    assert calls == [["gh", "api", "repos/o/r/actions/jobs/1/logs", FLAG]]


@pytest.mark.parametrize("as_text", [False, True])
def test_download_on_an_old_gh_asks_in_vain_once(tmp_path, as_text):
    runner, calls = log_runner(old=True)
    if as_text:
        as_bytes = runner

        def runner(args, cwd):
            code, out, err = as_bytes(args, cwd)
            return code, out, err.decode()
    reader = RunReader(tmp_path, 5, runner)
    assert reader.download("first") == LOG_BYTES
    assert reader.calls == 2
    assert reader.download("second") == LOG_BYTES
    assert reader.calls == 3
    assert calls == [["gh", "api", "first", FLAG], ["gh", "api", "first"], ["gh", "api", "second"]]


def test_download_stops_when_the_budget_ends_between_the_two_calls(tmp_path):
    runner, calls = log_runner(old=True)
    with pytest.raises(RunReadFailure, match="call_budget_exhausted"):
        RunReader(tmp_path, 1, runner).download("first")
    assert calls == [["gh", "api", "first", FLAG]]


@pytest.mark.parametrize(("refusal", "reason"), [
    (b"gh: Not Found (HTTP 404)", "source_missing"),
    (b"gh: API rate limit exceeded (HTTP 403)", "rate_limited"),
    ("gh: HTTP 429", "rate_limited"),
    (b"refusing to print escape sequences; use --allow-escape-sequences", "source_missing"),
])
def test_download_gives_another_failure_no_second_try(tmp_path, refusal, reason):
    runner, calls = log_runner(refusal=refusal)
    with pytest.raises(RunReadFailure, match=reason):
        RunReader(tmp_path, 5, runner).download("first")
    assert len(calls) == 1
