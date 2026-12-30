"""The pr-carry chain as a process of its own: it outlives ``start``, dies, resumes and is one per PR."""
from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from test_pr_carry import DISPATCH, HEAD, OTHER_HEAD, PROJECT, REPO, until, world  # noqa: F401


def held(world):
    """Keep the chain inside its CI step until ``release`` is called."""
    world.set(hold=str(world.tmp / "release"))
    return lambda: (world.tmp / "release").write_text("")


def test_a_killed_chain_reads_as_died_and_a_new_start_goes_on(world):
    release = held(world)
    assert world.start().stdout.strip() == "started pr=5"  # the starting process has ended here
    first = json.loads(world.file().read_text())
    assert os.getsid(first["pid"]) == first["pid"] != os.getsid(0)
    until(lambda: json.loads(world.file().read_text())["step"] == 1)  # start returns while it still says 0
    os.kill(first["pid"], signal.SIGKILL)
    died = world.wait()
    assert (died.returncode, json.loads(died.stdout)["result"], json.loads(died.stdout)["step"]) == (8, "died", 1)
    release()
    world.verdict()
    assert world.start().stdout.strip() == "started pr=5"
    done = world.wait()
    assert (done.returncode, json.loads(done.stdout)["head"]) == (0, HEAD)
    assert [e["code"] for e in world.events() if e["step"] == "ci"] == ["passed"]


def test_a_step_done_for_this_head_is_not_done_again_and_another_head_starts_over(world):
    world.verdict()
    for _ in range(2):
        assert world.start().returncode == 0 and world.wait().returncode == 0
    assert [e["step"] for e in world.events()].count("ci") == 1
    world.set(head=OTHER_HEAD, list_head=OTHER_HEAD, run_head=OTHER_HEAD)
    for cached in (world.home / ".vnx-data").rglob("*.json"):
        cached.unlink()
    world.verdict()
    assert world.start().returncode == 0 and world.wait().returncode == 0
    assert [e["commit_sha"] for e in world.events() if e["step"] == "ci"] == [HEAD, OTHER_HEAD]


def test_two_starts_at_the_same_moment_give_one_chain(world):
    release = held(world)
    command = world.command("start", "5", "--dispatch-id", DISPATCH, "--head", HEAD)
    both = [subprocess.Popen(command, env=world.env, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    said = sorted(p.communicate(timeout=60)[0].strip() for p in both)
    assert said == ["already_running pr=5", "started pr=5"] and [p.returncode for p in both] == [0, 0]
    world.verdict()
    release()
    assert world.wait().returncode == 0
    assert [e["step"] for e in world.events()].count("ci") == 1


def test_the_head_moves_while_the_chain_is_in_the_ci_step(world):
    release = held(world)
    assert world.start().returncode == 0
    world.set(list_head=OTHER_HEAD)
    release()
    done = world.wait()
    assert (done.returncode, json.loads(done.stdout)["result"]) == (3, "head_moved")


def test_wait_ends_on_its_own_limit_while_the_chain_runs(world):
    release = held(world)
    assert world.start().returncode == 0
    waited = world.wait("0.01")
    assert (waited.returncode, json.loads(waited.stdout)["result"]) == (7, "wait_timeout")
    release()


def test_the_chain_waits_and_reports_it_never_merges_and_writes_nothing_to_github(world):
    world.verdict()
    assert world.start().returncode == 0 and json.loads(world.wait().stdout)["result"] == "ready"
    calls = [json.loads(line) for line in (world.tmp / "calls").read_text().splitlines()]
    calls = [c[2:] if c[0] == "--repo" else c for c in calls]
    assert calls and all(c[:2] in (["pr", "view"], ["pr", "list"], ["config", "get"]) or c[0] == "api" for c in calls), calls
    assert not [a for c in calls for a in c if "merge" in a or a.startswith(("-X", "--method", "-f", "-F", "--input"))]


def state_of(world, **changes):
    state = {"schema": "pr_carry/1", "project_id": PROJECT, "pr": 5, "dispatch_id": DISPATCH, "head": HEAD,
             "step": 1, "done": 0, "pid": os.getpid(), "started_at": "Mon Jan  1 00:00:00 2001",
             "progress_at": 1.0, "end": None, **changes}
    world.file().parent.mkdir(exist_ok=True)
    world.file().write_text(json.dumps(state))


def test_a_process_id_used_by_another_process_means_died(world):
    state_of(world)
    waited = world.wait()
    assert (waited.returncode, json.loads(waited.stdout)["result"]) == (8, "died")


def test_a_start_time_that_cannot_be_measured_is_unknown_and_never_dead(world, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "lib"))
    import dispatch_start
    import pr_carry

    state_of(world)
    monkeypatch.setattr(dispatch_start, "process_started_at", lambda pid: None)
    monkeypatch.setattr(dispatch_start, "probe_process_started_at", lambda pid: (dispatch_start.PROBE_UNKNOWN, None))
    assert pr_carry.view(world.state, PROJECT, 5)[0] == "unknown"
