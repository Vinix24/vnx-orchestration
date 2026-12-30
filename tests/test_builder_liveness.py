"""builder_liveness: the state table of ADR-112 and the fold of the stream into waits."""

from __future__ import annotations

import ast
import itertools
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import builder_liveness as bl  # noqa: E402
from subprocess_adapter import SubprocessAdapter  # noqa: E402

EMPTY = bl.Snapshot((), True)
OPEN = bl.Snapshot((bl.Wait("tool", "t1", "Bash", "pytest"),), True)
MCP = bl.Snapshot((bl.Wait("tool", "t1", "mcp__a__b"),), True)
STALL = dict(silence_seconds=1801, stall_window=1800, waits=EMPTY,
             live_commands=(), worktree_changed=False, now=5000.0)
MISSING = object()


def judge(**changes):
    inputs = {**STALL, **changes}
    return bl.state(**{k: v for k, v in inputs.items() if v is not MISSING})


@pytest.mark.parametrize("changes, expected, reason", [
    ({}, bl.STALLED, "no_open_waits"),
    ({"silence_seconds": 1800}, bl.WORKING, "event_within_window"),
    ({"silence_seconds": 0, "waits": None}, bl.WORKING, "event_within_window"),
    ({"live_commands": (1,), "waits": None, "worktree_changed": None}, bl.WAITING, "live_command"),
    ({"worktree_changed": True, "live_commands": None}, bl.WAITING, "worktree_changed"),
    ({"waits": bl.Snapshot((), False, 5001.0), "live_commands": None}, bl.WAITING, "wakeup_pending"),
    ({"waits": bl.Snapshot((), True, 4999.0)}, bl.STALLED, "no_open_waits"),
    ({"waits": OPEN}, bl.UNMEASURED, "open_wait"),
    ({"waits": MCP}, bl.UNMEASURED, "open_mcp_call"),
    ({"waits": bl.Snapshot((), False)}, bl.UNMEASURED, "waits_untrusted"),
    ({"waits": bl.Snapshot((), 1)}, bl.UNMEASURED, "waits_untrusted"),
    ({"waits": bl.Snapshot([], True)}, bl.UNMEASURED, "waits_unreadable"),
    ({"waits": bl.Snapshot((), True, "soon")}, bl.UNMEASURED, "wakeup_unreadable"),
])
def test_state_table(changes, expected, reason):
    verdict = judge(**changes)
    assert verdict.state == expected
    assert reason in verdict.reasons


BAD = {
    "silence_seconds": ("2000", True, float("nan"), float("inf"), -1),
    "stall_window": ("1800", False, float("nan"), float("inf"), -1),
    "waits": ((), {}),
    "live_commands": ([], 0),
    "worktree_changed": (0, "False"),
    "now": ("5000", True, float("nan")),
}


@pytest.mark.parametrize("part, value", [
    (part, value) for part, values in BAD.items() for value in (MISSING, None, *values)
])
def test_a_part_that_is_not_positive_evidence_never_stalls(part, value):
    assert judge(**{part: value}).state == bl.UNMEASURED


def test_stalled_comes_back_for_exactly_one_combination():
    choices = [(STALL[part], None, *BAD[part][:2]) for part in BAD]
    hits = [combo for combo in itertools.product(*choices)
            if bl.state(**dict(zip(BAD, combo))).state == bl.STALLED]
    assert hits == [tuple(STALL[part] for part in BAD)]


def use(call, name="Bash", **given):
    return {"type": "tool_use", "data": {"id": call, "name": name, "input": given}}


def result(call):
    return {"type": "tool_result", "data": {"tool_use_id": call, "content": "ok"}}


def system(subtype, **fields):
    return {"type": "system", "data": {"type": "system", "subtype": subtype, **fields}}


def started(task="a"):
    return system("task_started", task_id=task)


def updated(task="a", **patch):
    return system("task_updated", task_id=task, patch=patch)


def notified(task="a", status="completed"):
    return system("task_notification", task_id=task, status=status)


def changed(*tasks):
    return system("background_tasks_changed", tasks=[{"task_id": t} for t in tasks])


def fold(*events):
    waits = bl.Waits()
    for event in events:
        waits.feed(event, at=100.0)
    return waits.snapshot()


def ids(snapshot):
    return [w.id for w in snapshot.open]


def test_a_set_that_names_a_task_before_its_start_keeps_the_list_trusted():
    named = system("background_tasks_changed",
                   tasks=[{"task_id": "a", "task_type": "local_bash", "description": "run"}])
    start = system("task_started", task_id="a", tool_use_id="t",
                   task_type="local_bash", description="run")
    waits = bl.Waits()
    for event in (named, start):
        waits.feed(event)
    assert waits.snapshot() == bl.Snapshot((bl.Wait("task", "a"),), True)
    waits.feed(updated(status="completed", end_time=1))
    waits.feed(system("task_notification", task_id="a", status="completed",
                      output_file="", summary="run"))
    assert waits.snapshot() == bl.Snapshot((), True)


def test_a_set_after_the_start_keeps_the_list_trusted():
    assert fold(started(), changed("a")) == bl.Snapshot((bl.Wait("task", "a"),), True)


@pytest.mark.parametrize("events", [
    (use("t"), started(), updated(status="completed", end_time=1), notified(), result("t")),
    (started(), changed("a"), changed()),
    (started(), changed("a"), updated(status="killed"), changed(), notified(status="stopped")),
    (started(), changed("a"), changed(), updated(status="failed"), notified(status="failed")),
    (started(), changed("a"), notified()),
    (changed("a"), updated(status="completed")),
])
def test_every_way_to_end_closes_the_wait_and_keeps_trust(events):
    assert fold(*events) == bl.Snapshot((), True)


def test_background_patch_closes_nothing_and_a_set_is_replaced():
    assert ids(fold(started(), updated(is_backgrounded=True))) == ["a"]
    snapshot = fold(started("fg"), changed("a", "b"), changed("b", "c"))
    assert ids(snapshot) == ["b", "c", "fg"] and snapshot.trusted


def test_two_tools_close_in_the_other_order():
    assert ids(fold(use("1", command="/usr/bin/pytest -x"), use("2", "Read"))) == ["1", "2"]
    snapshot = fold(use("1", command="A='x y' /usr/bin/pytest -x"), use("2", "Read"), result("2"))
    assert snapshot.open == (bl.Wait("tool", "1", "Bash", "pytest"),)
    assert fold(use("1"), use("2"), result("2"), result("1")) == bl.Snapshot((), True)


def test_wakeup_takes_the_time_of_the_event():
    assert fold(use("w", "ScheduleWakeup", delaySeconds=60)).wakeup == 160.0


@pytest.mark.parametrize("events", [
    (result("never"),),
    (use("t"), result("t"), result("t")),
    (use("t"), use("t")),
    (started(), started()),
    (started(), changed("a"), started()),
    (changed("a"), started(), started()),
    (started(), changed("a"), changed(), started()),
    (notified(),),
    (updated(status="completed"),),
    (started(), updated(status="paused")),
    (started(), notified(status=None)),
    (started(), system("task_updated", task_id="a", patch=None)),
    (use(""),),
    (use(7),),
    (use("t", name=None),),
    ({"type": "tool_use", "data": {"id": "t", "name": "Bash", "input": "ls"}},),
    ({"type": "tool_result", "data": {}},),
    (started(""),),
    (system("background_tasks_changed", tasks=None),),
    (system("background_tasks_changed", tasks=["a"]),),
    (system(None),),
    ({"type": "tool_use", "data": None},),
    ({"data": {}},),
    (None,),
    (use("w", "ScheduleWakeup", delaySeconds="60"),),
    (use("w", "ScheduleWakeup"),),
])
def test_each_cause_of_distrust_stays(events):
    assert fold(*events, use("later"), result("later")).trusted is False


def test_unparsed_line_and_wakeup_without_time_are_distrusted():
    waits = bl.Waits()
    waits.unparsed_line()
    assert waits.snapshot().trusted is False
    untimed = bl.Waits()
    untimed.feed(use("w", "ScheduleWakeup", delaySeconds=60))
    assert untimed.snapshot().trusted is False


def test_the_shape_of_the_adapter_is_the_shape_folded_here():
    block = {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls"}}
    normalise = SubprocessAdapter._normalize_cli_event
    opened = normalise({"type": "assistant", "message": {"content": [block]}})
    closed = normalise({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}})
    task = normalise({"type": "system", "subtype": "task_started", "task_id": "a"})
    assert opened == [use("t", command="ls")] and closed == [result("t")]
    assert task == [started()]
    assert ids(fold(*opened, *task)) == ["t", "a"]
    assert ids(fold(*opened, *closed)) == []


@pytest.mark.parametrize("lead", [0, 185, 195, 199])
def test_a_secret_is_masked_before_the_cut(lead):
    invented = "sk-" + "invented0" * 4
    command = "curl " + "a" * lead + " " + invented
    program, shown = bl.shown_command(command)
    assert program == "curl" and len(shown) <= 200
    assert "sk-" not in shown and "invented" not in shown
    assert "invented" not in repr(fold(use("t", command=command)))


def test_a_command_that_cannot_be_masked_is_withheld(monkeypatch):
    assert bl.shown_command(None) == (bl.WITHHELD, bl.WITHHELD)

    def broken(_text):
        raise RuntimeError("no mask")

    monkeypatch.setattr(bl.secret_patterns, "mask", broken)
    assert bl.shown_command("ls -l") == (bl.WITHHELD, bl.WITHHELD)


def test_imports_start_no_process_and_open_no_file():
    tree = ast.parse((LIB / "builder_liveness.py").read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names <= {"__future__", "math", "re", "dataclasses", "typing", "shlex", "secret_patterns"}
    called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not called & {"open", "__import__", "exec", "eval"}


@pytest.mark.parametrize("command, program, shown", [
    ("/x/bin/one_test_run.sh /opt/homebrew/bin/python3.12 -m pytest tests/test_a.py -q", "one_test_run.sh",
     "one_test_run.sh python3.12 … pytest …"),
    ("sleep 600", "sleep", "sleep …"),
    ("cd /x/y && gh run watch 123 --exit-status", "cd", "cd … && gh …"),
    ('bash -c "pytest tests/x.py"', "bash", "bash …"),
    ("/usr/bin/bash /x/run.sh a.py", "bash", "bash run.sh …"),
    ("python3 -u a.py", "python3", "python3 …"),
    ("tool a.sh", "tool", "tool …"),
    ("FOO=1 npm run build", "npm", "… npm …"),
    ("a | b || /x/make c ; docker d && npx", "a", "a | … || make … ; docker … && npx"),
    ("ruff check \\\n  setup.py --out:x", "ruff", "ruff …"),
    ("'my tool' x", bl.UNKNOWN_PROGRAM, "…"),
    ("", bl.UNKNOWN_PROGRAM, ""),
])
def test_the_exact_text_of_a_command(command, program, shown):
    assert bl.shown_command(command) == (program, shown)
    assert bl.shown_command(shown)[1] == shown  # a reader may filter the text once more


# An invented value in seven forms; none may leave when it stands where an argument stands.
VALUES = ("hunter2", "hunter2.txt", "a/hunter2", "a/hunter2.md", "--hunter2", "-hunter2", "hunter2=x")
PLACES = (
    "tool -p V", "tool --body V", "tool --password V", "tool --password~V", "tool -pV", "tool V",
    "echo V | tool", "x && tool V", "python3 -m pytest V", 'bash -c "tool V"', "cat <<EOF\nV\nEOF",
    "A=V tool", 'tool "a V"', """tool ''";" V""",
)


@pytest.mark.parametrize("value", VALUES)
def test_no_word_of_an_argument_is_shown(value):
    for place in PLACES:
        command = place.replace("~", "=").replace("V", value)  # ~: no secret-like text in this file
        assert "hunter2" not in repr(bl.shown_command(command)), command


def test_the_script_of_an_interpreter_is_shown():
    # the file that bash runs is what T0 looks for, so it shows whatever its name is
    assert bl.shown_command("bash hunter2.txt") == ("bash", "bash hunter2.txt")


def test_a_command_a_shell_cannot_read_is_withheld():
    assert bl.shown_command("cli --password 'hunter2") == (bl.WITHHELD, bl.WITHHELD)
    assert bl.shown_command("sk-" + "invented0" * 4)[0] == bl.UNKNOWN_PROGRAM
