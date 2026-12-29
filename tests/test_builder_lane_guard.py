"""BS-1 part 3d (ADR-112): the claude build lane runs under the guard; every other seat keeps both clocks.

The real lane, reader, worktree and store, with a small program named ``claude`` on the PATH. The
process table is invented, because a sandboxed test may not run ``ps``.
"""
import functools
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import test_k5b_governed_end_state as k5b  # puts scripts/lib on the path
from test_k5b_governed_end_state import _hermetic_append, _isolated_store  # noqa: F401
import builder_sampler as bs
import builder_thresholds as bt
import builder_warnings as bw
import claude_gate_lane
import dispatch_cancel as dc
import dispatch_exit
import dispatch_lifecycle
import dispatch_outcome_classifier as outcomes
import dispatch_worktree_isolation as isolation
import failure_classification
import plan_gate_panel
import subprocess_adapter as sa
from provider_spawns import claude_spawn
from providers.smart_router import tier_routing

ID, START = "bs3d", "Sun Dec 27 10:00:00 2026"
CLOCKS = {"VNX_CHUNK_TIMEOUT": "0.3", "VNX_TOTAL_DEADLINE": "0.5"}
HEAD = """#!{python}
import json, os, time
def say(kind, *blocks, **more): print(json.dumps(dict(more, type=kind, message=dict(content=blocks))), flush=True)
with open({starts!r}, "a") as f: f.write("%d %d\\n" % (os.getpid(), os.getpgid(0)))
say("system", subtype="init", session_id="s", model="claude-sonnet-5-5")
"""
WAITS = """
say("assistant", dict(type="tool_use", id="t1", name="Bash", input=dict(command="sleep 9")))
time.sleep(1.5)
say("user", dict(type="tool_result", tool_use_id="t1", content="ok"))
say("result", subtype="success", result="done")
"""
HANGS = """
say("assistant", dict(type="text", text="auth timeout"))
time.sleep(20)
"""


class Lane:
    """One dispatch in tmp_path; ``read`` stands in for the process table and is called at each sample."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.patch, self.starts, self.pids, self.reads = tmp_path, monkeypatch, tmp_path / "starts", [], 0
        self.data, self.state = k5b._stores(tmp_path)
        self.key = (self.state, k5b.PROJECT, ID, 1)
        self.repo, self.head = k5b._git_repo(tmp_path)
        self.read = lambda: {}
        real = bs.Sampler
        monkeypatch.setattr(bs, "Sampler", lambda pid, worktree: self.pids.append(pid) or real(
            pid, worktree, interval=0.1, read_processes=self._table, read_worktree=lambda _path: "same"))
        monkeypatch.setattr(bt, "thresholds", lambda _deadline: bt.Thresholds(0.4, 0.5, 0.3))
        monkeypatch.setattr(sa, "CANCEL_POLL_SECONDS", 0.05)
        monkeypatch.setattr(sa, "_sandbox_step", lambda _cwd, _id, args, *_a, **_kw: ([], args, ""))
        monkeypatch.setenv("VNX_BENCH_WORKTREE_ROOT", str(tmp_path / "trees"))
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")

    def _table(self):
        self.reads += 1
        extra = self.read()
        return None if extra is None else {self.pids[-1]: bs.Process(1, self.pids[-1], "S", START, "claude"), **extra}

    def program(self, body):
        path = self.tmp / "bin" / "claude"
        path.parent.mkdir()
        path.write_text(HEAD.format(python=sys.executable, starts=str(self.starts)) + body, encoding="utf-8")
        path.chmod(0o755)

    def run(self, body, clocks=CLOCKS, **handover):
        from dispatch_envelope import run_envelope_headless_plan
        self.program(body)
        for name, value in clocks.items(): self.patch.setenv(name, value)
        begun = k5b.dispatch_start.replace(k5b._begin(self.tmp, self.data, self.state, ID), **handover)
        k5b._write_report(self.data, ID, valid=True)
        plan, create = k5b._make_plan(self.tmp, ID, lane="headless"), isolation.create_dispatch_worktree
        with k5b._lane_plumbing(self.tmp, worktree=self.repo, phantom_diff=k5b._REAL_DIFF), \
                patch.object(isolation, "create_dispatch_worktree", create), \
                patch.object(isolation, "resolve_consumer_project_root", return_value=self.repo):
            result = run_envelope_headless_plan(plan, k5b.issue_permit(plan), state_dir=self.state, data_dir=self.data,
                                                role="backend-developer", handover=begun, base_sha=self.head)
        lines = k5b._ledger_lines(self.state)
        receipt = next(line for line in lines if line["event_type"] in ("dispatch_governed", "task_complete"))
        return result, receipt, next(iter(k5b._finished(self.state, ID)), None)


@pytest.fixture
def lane(tmp_path, monkeypatch):
    for name in CLOCKS: monkeypatch.delenv(name, raising=False)
    return Lane(tmp_path, monkeypatch)


def test_a_builder_outlives_both_clocks_while_its_command_runs_and_the_sweep_leaves_it(lane):
    swept = []

    def read():
        if lane.reads == 1: return {}  # the helpers, before the command starts
        if not swept:  # the lane is alive and its deadline was ten days ago
            swept.append(dispatch_lifecycle.sweep(state_dir=lane.state, now=datetime.now(timezone.utc) + timedelta(days=10)))
        return {4_000_000: bs.Process(lane.pids[-1], 4_000_000, "S", START, "sleep 9")}

    lane.read = read
    result, receipt, end = lane.run(WAITS)
    assert (result.status, end and end["end_state"], receipt["status"]) == ("success", "completed", "success")
    assert result.report_path.is_file() and receipt["longest_silence_seconds"] > 0.5  # longer than both clocks
    counts = receipt["builder_warnings"]
    assert (counts["deadline"], counts["wait"] >= 1, counts["unmeasured"]) == (1, True, 0)
    assert [w["kind"] for w in bw.read_warnings(*lane.key[:3])] == ["deadline", "wait"]
    assert (swept[0].live, swept[0].abandoned) == (1, 0)
    # The pid the guard watches is the builder itself, and the builder leads its own group.
    assert lane.starts.read_text().split() == [str(lane.pids[0])] * 2


def test_a_builder_that_hangs_ends_as_stalled_and_nothing_starts_it_again(lane):
    result, receipt, end = lane.run('with open("half.txt", "w") as f: f.write("half done")' + HANGS)
    assert (result.status, end["end_state"], end.get("reason")) == ("failure", "failed", "stalled")
    assert end["failure_reason"] == receipt["failure_reason"] == result.error
    assert result.error.endswith("(no_open_waits, no_live_command, worktree_unchanged)")
    assert receipt["failure_class"] == "stalled" and receipt["longest_silence_seconds"] > 0.4
    assert (lane.tmp / "trees" / f"dispatch-{ID}" / "half.txt").read_text() == "half done"
    assert len(lane.starts.read_text().splitlines()) == 1
    assert [p.name for p in (lane.data / "dispatches" / "pending").iterdir()] == [f"staging-{ID}"]  # no follow-up


def test_a_builder_that_cannot_be_measured_runs_until_a_cancel(lane):
    seen = []

    def read():  # no process table once the helpers are recorded; the T0 cancels a few looks after the warning
        if lane.reads == 1: return {}
        seen.extend(w for w in bw.read_warnings(*lane.key[:3]) if w["kind"] == "unmeasured")
        if len(seen) == 3: dc.write_request(*lane.key, reason="it hangs", actor="t0")

    lane.read = read
    result, receipt, end = lane.run(HANGS)
    assert (result.status, end["end_state"], end.get("reason"), receipt["failure_class"]) == ("failure", "failed", "cancelled", "cancelled")
    assert receipt["builder_warnings"]["unmeasured"] == 1 and {w["number"] for w in seen} == {1}


def test_an_attempt_that_cannot_be_cancelled_keeps_its_clocks(lane):
    result, receipt, _ = lane.run(HANGS, lifecycle_mode="legacy")
    assert (result.status, receipt["failure_class"], lane.pids) == ("timeout", "timeout", [])
    assert not {"longest_silence_seconds", "builder_warnings"} & set(receipt)


def test_a_plan_gate_seat_and_a_review_gate_end_on_their_deadline(lane, monkeypatch):
    lane.program(HANGS)
    real, ended = claude_spawn.spawn_claude, []
    monkeypatch.setattr(claude_spawn, "spawn_claude", lambda **kw: ended.append(real(**kw)) or ended[-1])
    monkeypatch.setattr(claude_gate_lane, "_govern", lambda _run: "review")
    seat = functools.partial(plan_gate_panel._run_claude_headless_seat, model="opus", instruction="x", role="plan-reviewer")
    seat(dispatch_id="seat", scratch=lane.tmp, base=lane.tmp / "seat", timeout_seconds=1)
    claude_gate_lane.run_claude_seat(dispatch_id="gate", model="opus", prompt="x", data_dir=lane.data, base_ref=lane.head,
                                     deadline_seconds=1, project_root=lane.repo)
    assert [(r.timed_out, r.deadline_exceeded_seconds, r.stalled) for r in ended] == [(True, 1.0, None)] * 2
    assert lane.pids == []


@pytest.mark.parametrize("detail", ["silent for 1900 s (no_open_waits)", "timeout, deadline exceeded", "auth 401 forbidden",
                                    "cancelled_by_request: x", "login expired", "empty completion in the worktree"])
def test_a_stall_keeps_its_own_name_in_every_table(detail):
    text = f"stalled_builder: {detail}"
    assert failure_classification.classify_failure(status="failure", error=text, provider="claude") == {
        "failure_class": "stalled", "failure_reason": text}
    assert outcomes._map_captured_reason(text) == "stalled"
    assert "failed⟨stalled⟩" in outcomes.CLOSED_OUTCOMES and "stalled" in failure_classification.FAILURE_CLASSES
    assert dispatch_exit.end_state_for("failure") == ("failed", "lane_failed")  # the lane names the reason, no new state


def test_a_stall_says_nothing_about_the_tier():
    assert tier_routing._ESCALATION_TABLE.get("stalled") == "retry_same_tier" == tier_routing._ESCALATION_TABLE["timeout"]


def test_only_the_stall_itself_is_classed_as_one():
    found = failure_classification.classify_failure(status="failure", completion_text="stalled_builder: I quote", provider="claude")
    assert found["failure_class"] != "stalled"
