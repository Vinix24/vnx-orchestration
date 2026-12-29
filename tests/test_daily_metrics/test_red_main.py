"""``red-main`` (FQ-6a), driven through ``run`` with a fake ``gh`` runner."""
from __future__ import annotations

import json
import multiprocessing
import sys
from argparse import Namespace
from datetime import date, timedelta
from pathlib import Path

import pytest

import dispatch_bridge
from daily_metrics import red_main as reader_mod
from daily_metrics.commands import red_main

TODAY = date(2026, 12, 29)
NODE = "tests/test_a.py::test_b"


def log(*failed, count=None, message="assert 1 == 0"):
    body = ["=========================== short test summary info ============================",
            *[f"FAILED {node} - {message}" for node in failed],
            f"{count or len(failed)} failed, 14342 passed, 12 subtests passed in 728.61s (0:12:08)"]
    return "".join(f"2026-12-28T10:00:00.1234567Z {line}\n" for line in ["tests/test_a.py:7: Err", *body])


def gh(logs, *, last="success", first="failure", fail="", total=None, job="shard 1"):
    """``logs``: run id -> job log of its first attempt. The listing shows the LAST conclusion."""
    def runner(args, cwd):
        if args[1] == "repo":
            return 0, json.dumps({"nameWithOwner": "o/r", "defaultBranchRef": {"name": "trunk"}}), ""
        url = args[2]
        if fail and fail in url:
            return 1, "", "boom"
        if "/logs" in url:
            return 0, logs[int(url.split("/")[-2])].encode(), b""
        if "/jobs?" in url:
            run_id = int(url.split("/runs/")[1].split("/")[0])
            data = {"total_count": 1, "jobs": [{"id": run_id, "name": job, "conclusion": "failure"}]}
        elif "/attempts/" in url:
            data = {"conclusion": first}
        else:
            assert "event=push&branch=trunk" in url
            rows = [{"id": i, "run_attempt": 2, "conclusion": last, "head_sha": "abc123" * 3}
                    for i in logs] if f"created={TODAY}" in url else []
            data = {"total_count": total or len(rows), "workflow_runs": rows}
        return 0, json.dumps(data), ""
    return runner


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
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
    args = dict(project_id="vnx-test", since=str(TODAY), state_dir=str(state), dry_run=False,
                json=True, runner=runner, today=TODAY, project_root=state.parent)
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


@pytest.mark.parametrize("fail,budget", [("runs/2/attempts", 200), ("", 5)])
def test_a_partial_read_is_incomplete_and_keeps_what_it_read(state, capsys, monkeypatch, fail, budget):
    monkeypatch.setattr(reader_mod, "MAX_CALLS", budget)  # 5: repo, day, attempt, jobs, log
    assert call(state, gh({1: log(NODE), 2: log("tests/test_c.py::test_d")}, fail=fail)) == 1
    assert json.loads(capsys.readouterr().out)["incomplete"]
    assert len(items(state)) == 1 and len(briefs(state)) == 1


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
