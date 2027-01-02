"""The step ledger of ``vnx setup`` and its lock (ADR-131, O5a), with invented content in ``tmp_path``."""
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import pytest

S = importlib.import_module("setup_steps") if importlib.util.find_spec("setup_steps") else None
NOW, SECRET, WAIT = datetime(2026, 1, 1, tzinfo=timezone.utc), "sk-" + "invented" * 3, "needs_person"
NO_INPUT = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"  # the sha256 of {}
HOLDER = """import os, subprocess, sys, time, setup_steps as S
now = lambda: S.datetime.fromisoformat("2026-01-01T00:00:00+00:00")
def act(ctx):
    print(subprocess.Popen(["sleep", "60"]).pid, os.fork() or time.sleep(60), flush=True) or time.sleep(60)
with S.held(sys.argv[1], "proj", face="skill", clock=now) as run:
    run.do(S.Step("gate", act, act), S.StepContext(".", "proj", sys.argv[1], "skill", {}, now))"""


def put(folder, lines, end="\n", **other):
    """The ledger with these lines, each a letter for the state and the attempt."""
    assert S, "scripts/lib/setup_steps.py is not there"
    rows = [{"schema": "setup_step/1", "seq": seq, "ts": NOW.isoformat(), "project_id": "proj", "run_id": "r1",
             "step": "gate", "state": {"s": "stored", "d": "done", "f": "failed", "u": "unknown"}[one[0]],
             "attempt": int(one[1]), "face": "skill", "reason": None, "result_ref": None, **other,
             "input_sha256": NO_INPUT} for seq, one in enumerate(lines.split(), 1)]
    (folder / "setup_steps.ndjson").write_text("\n".join(map(json.dumps, rows)) + end if rows else "")


def go(state, act="done", measure="done", retry=False, **answers):
    def say(name, answer):
        calls.append(name)
        assert name == "measure" or S.read_rows(state, "proj")[-1].state == "stored"
        return S.StepResult(*(part or None for part in answer.split("|"))) if answer else exec("raise RuntimeError(SECRET)")
    calls, step = [], S.Step("gate", lambda ctx: say("act", act), lambda ctx: say("measure", measure))
    with S.held(state, "proj", face="skill", clock=lambda: NOW) as run:
        try:
            run.retry("gate") if retry else None
            end = run.do(step, S.StepContext(state, "proj", state, "skill", answers, lambda: NOW)).state
        except S.SetupRefused as exc:
            end = exc.code
    with pytest.raises(S.SetupRefused, match="run_ended"):
        run.do(step, None)
    return " ".join(calls), end


@pytest.mark.parametrize("before, act, measure, retry, calls, end, after", [
    ("", "done", "", 0, "act", "done", "s1 d1"), ("", "failed", "", 0, "act", "failed", "s1 f1"),
    ("", "unknown", "", 0, "act", "unknown", "s1 u1"), ("", None, "", 0, "act", "unknown", "s1 u1"),
    ("", "fine", "", 0, "act", "unknown", "s1 u1"), ("d1", "", "", 0, "", "done", "d1"),
    ("f1", "done", "", 0, "act", "done", "f1 s2 d2"), ("f1", "failed", "", 0, "act", "failed", "f1 s2 f2"),
    ("f2", "", "", 0, "", WAIT, "f2"), ("u1", "", "done", 0, "measure", "done", "u1 d1"),
    ("u1", "done", "failed", 0, "measure act", "done", "u1 s2 d2"), ("u1", "", "unknown", 0, "measure", WAIT, "u1 u1"),
    ("u1", "", None, 0, "measure", WAIT, "u1 u1"), ("u2", "", "failed", 0, "measure", WAIT, "u2 f2"),
    ("u1 u1", "", "", 0, "", WAIT, "u1 u1"), ("s1", "", "done", 0, "measure", "done", "s1 u1 d1"),
    ("s1", "done", "failed", 0, "measure act", "done", "s1 u1 s2 d2"), ("s2", "", "failed", 0, "measure", WAIT, "s2 u2 f2"),
    ("f2", "done", "", 1, "act", "done", "f2 s1 d1"), ("d2", "done", "", 1, "act", "done", "d2 s1 d1"),
    ("d1", "failed", "", 1, "act", "failed", "d1 s1 f1"), ("u2 u2", "", "", 1, "measure", WAIT, "u2 u2 u1"),
    ("", "", "", 1, "", "step_unknown", ""), ("", "done|Free text", "", 0, "act", "write_failed", "s1")])
def test_what_runs_and_what_is_written(tmp_path, caplog, before, act, measure, retry, calls, end, after):
    put(tmp_path, before)
    assert go(tmp_path, act, measure, retry) == (calls, end)
    assert " ".join(f"{row.state[0]}{row.attempt}" for row in S.read_rows(tmp_path, "proj")) == after
    assert go(tmp_path, "done||" + SECRET, "failed", other="input")[1] in (WAIT, "write_failed")
    assert SECRET not in (tmp_path / "setup_steps.ndjson").read_text() + caplog.text


def test_one_run_at_a_time_and_a_kill_between_stored_and_the_end(tmp_path):
    put(tmp_path, "")
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(tmp_path)], stdout=subprocess.PIPE, text=True,
                              env={**os.environ, "PYTHONPATH": os.path.dirname(S.__file__)})
    left = [int(pid) for pid in holder.stdout.readline().split()]
    for field in "skill since 2026-01-01T00:00:00[+]00:00", "unknown since unknown":
        with pytest.raises(S.SetupRefused, match="run_active: " + field):
            go(tmp_path)
        (tmp_path / "setup.lock").write_text("{")
    during = S.open_steps(tmp_path, "proj", now=NOW)
    holder.kill() or holder.wait()
    after = S.open_steps(tmp_path, "proj", now=NOW), go(tmp_path)
    [os.kill(pid, 9) for pid in left]  # a child and a fork, alive until here
    assert len(left) == 2 and during[0].state == "stored" and after[0][0].reason == "run_ended"
    assert after[1] == ("measure", "done")


@pytest.mark.parametrize("mode, other", [
    (0o600, {"end": ""}), (0o600, {"end": "\n{"}), (0o600, {"schema": "setup_step/2"}), (0o600, {"project_id": "proj-2"}),
    (0o600, {"seq": 2}), (0o600, {"state": None}), (0o600, {"state": "fine"}), (0, {}), (0o400, {}),
    (0o600, {"ts": "2026-02-31T00:00:00+00:00"})])
def test_a_ledger_that_cannot_be_read_or_written_stops_before_the_step(tmp_path, mode, other):
    code = "write_failed" if mode == 0o400 else "ledger_newer" if "schema" in other else "ledger_unreadable"
    put(tmp_path, "f1", **other)
    (tmp_path / "setup_steps.ndjson").chmod(mode)
    assert go(tmp_path) == ("", code)
    if mode != 0o400:
        with pytest.raises(S.SetupRefused, match=code):
            S.open_steps(tmp_path, "proj", now=NOW)


@pytest.mark.parametrize("lines, shown", [
    ("", ""), ("f1 s2 d2", ""), ("f1", "failed None vnx setup"), ("s1", "unknown run_ended vnx setup"),
    ("f1 f2", "failed needs_person vnx setup --retry gate"), ("u1 u1", "unknown needs_person vnx setup --retry gate")])
def test_the_open_steps(tmp_path, lines, shown):
    assert S.open_steps(tmp_path, "proj", now=NOW) == ()  # no ledger
    put(tmp_path, lines)
    found = S.open_steps(tmp_path, "proj", now=NOW)
    assert [f"{one.state} {one.reason} {one.command}" for one in found] == ([shown] if shown else [])
    assert {(one.step, one.since) for one in found} <= {("gate", NOW.isoformat())} and S.LOCK not in os.listdir(tmp_path)


@pytest.mark.parametrize("folder, project", [("", "proj-2"), ("other", "proj")])
def test_a_context_of_another_project_or_folder_writes_nothing(tmp_path, folder, project):
    put(tmp_path, "")
    with S.held(tmp_path, "proj", face="skill", clock=lambda: NOW) as run:
        with pytest.raises(S.SetupRefused, match="write_failed: project_id"):
            run.do(S.Step("gate", None, None), S.StepContext(".", project, tmp_path / folder, "skill", {}, lambda: NOW))
    assert (tmp_path / "setup_steps.ndjson").read_text() == ""


def test_since_is_never_later_than_now(tmp_path):
    put(tmp_path, "f1")
    earlier = datetime(2025, 1, 1, tzinfo=timezone.utc)  # the clock was set back after the line
    assert S.open_steps(tmp_path, "proj", now=earlier)[0].since == earlier.isoformat()
