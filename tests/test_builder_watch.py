"""builder_watch: go on, warn or stop, without a process and without a clock (ADR-112)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import builder_liveness as bl  # noqa: E402
import builder_sampler as bs  # noqa: E402
import builder_watch as bw  # noqa: E402

WINDOW = 1800
START = "Sun Dec 27 10:00:00 2026"
QUIET = dict(commands=(), changed=False)


class Fake:  # a script of answers: `commands` and `changed` are what the next sample gives
    interval = 60

    def __init__(self, **answers):
        self.commands, self.changed = (), False
        self.__dict__.update(answers)
        self.live_commands, self.sampled_at, self.samples, self.records = None, None, [], 0

    def record_helpers(self):
        self.records += 1

    def spoke(self, now):
        pass

    def sample(self, now):
        if self.sampled_at is None or not 0 <= now - self.sampled_at < self.interval:
            self.sampled_at, self.live_commands = now, self.commands
            self.samples.append(now)
        return self.live_commands

    def worktree_changed(self, now, window):
        return self.changed


def watch(sampler, deadline=10**9, wait_limit=3600):
    return bw.BuilderWatch(sampler, started_at=0, deadline_seconds=deadline,
                           stall_window=WINDOW, wait_limit=wait_limit)


def looks(seen, first, last, step=10):
    return [seen.look(now) for now in range(first, last + 1, step)]


def drain(seen, first, last):  # a lane that hands every warning over at once
    got = []
    for now in range(first, last + 1, 60):
        look = seen.look(now)
        assert not look.stop
        for warning in look.warnings:
            got.append(warning)
            seen.delivered(warning)
    return got


def kinds(look):
    return [(w.kind, w.number) for w in look.warnings]


def command(shown="sleep 900", start=START, pid=5):
    return bs.LiveCommand(pid, start, "sleep", shown)


def test_busy_builder_is_not_sampled_and_gets_one_deadline_warning():
    sampler = Fake()
    seen = watch(sampler, deadline=1000)
    got = []
    for now in range(0, 3601, 30):
        seen.heard("text", {}, now)
        look = seen.look(now + 10)
        got.extend(look.warnings)
        for warning in look.warnings:
            seen.delivered(warning)
    got.extend(w for look in looks(seen, 3611, 3655, 4) for w in look.warnings)
    assert sampler.samples == [] and [w.kind for w in got] == ["deadline"]
    assert got[0].age > 1000 and got[0].state == bl.WORKING


def test_silent_builder_stops_once_the_window_is_covered():
    sampler = Fake(changed=None)  # the samples do not cover the window yet
    seen = watch(sampler)
    early = looks(seen, 10, WINDOW)
    assert not any(look.stop or look.warnings for look in early)
    between = seen.look(WINDOW + 10)
    assert between.verdict.state == bl.UNMEASURED and not between.stop and not between.warnings
    sampler.changed = False
    last = seen.look(WINDOW + 70)
    assert last.stop and last.silence == WINDOW + 70 == seen.longest_silence
    assert last.verdict.reasons == ("no_open_waits", "no_live_command", "worktree_unchanged")


def test_stalled_on_an_old_sample_does_not_stop():
    seen = watch(Fake())
    seen.look(WINDOW - 10)  # sample
    old = seen.look(WINDOW + 10)
    assert old.verdict.state == bl.STALLED and not old.stop
    assert seen.look(WINDOW + 50).stop


def test_waiting_on_a_live_command_never_stops_and_numbers_its_warnings():
    seen = watch(Fake(commands=(command("newer", "Sun Dec 27 11:00:00 2026", 4), command("older"))))
    got = drain(seen, 60, 36000)
    assert [w.number for w in got[:3]] == [1, 2, 3]
    assert [w.silence for w in got[:3]] == [3600, 7200, 10800]
    assert got[0].waits_on == "older" and got[0].state == bl.WAITING
    seen.heard("text", {}, 36001)
    assert not looks(seen, 36061, 39541, 60)[-1].warnings
    assert kinds(seen.look(39601)) == [("wait", got[-1].number + 1)]


@pytest.mark.parametrize("intervals, warned", [(4, 0), (5, 1), (1440, 1)])
def test_unmeasured_warns_after_five_intervals_and_once(intervals, warned):
    seen = watch(Fake(commands=None))
    got = drain(seen, WINDOW + 10, WINDOW + 10 + intervals * 60)
    assert [w.kind for w in got] == ["unmeasured"] * warned


def test_a_warning_stands_until_delivered_and_wait_2_replaces_wait_1():
    seen = watch(Fake(commands=(command(),)), deadline=100)
    first = seen.look(3600)
    assert kinds(first) == [("deadline", 1), ("wait", 1)] == kinds(seen.look(3610))
    second = seen.look(7200)
    assert kinds(second) == [("deadline", 1), ("wait", 2)]
    seen.delivered(first.warnings[1])  # the replaced one names nothing
    seen.delivered(second.warnings[0])
    assert kinds(seen.look(7210)) == [("wait", 2)]


def test_helpers_are_recorded_at_the_first_init_only():
    sampler = Fake()
    seen = watch(sampler)
    seen.heard("text", {}, 1)
    assert sampler.records == 0
    seen.heard("init", {}, 2)
    seen.heard("init", {}, 3)
    assert sampler.records == 1


@pytest.mark.parametrize("break_it", [
    lambda seen: seen.unparsed_line(100),
    lambda seen: seen.heard(None, None, 100),
    lambda seen: seen.heard("tool_use", None, 100),
])
def test_an_untrusted_stream_is_unmeasured_and_never_stalled(break_it):
    seen = watch(Fake())
    break_it(seen)
    got = looks(seen, 110, 20000, 60)
    assert {look.verdict.state for look in got} == {bl.WORKING, bl.UNMEASURED}
    assert not any(look.stop for look in got)


@pytest.mark.parametrize("now", [None, "5000", True, float("nan"), float("inf"), 50])
def test_unreadable_or_earlier_time_never_stops(now):
    seen = watch(Fake())
    seen.heard("text", {}, 100)
    look = seen.look(now)
    assert (look.verdict.state, look.silence, look.stop) == (bl.UNMEASURED, None, False)
    seen.heard("text", {}, now)  # when it spoke is unknown: the silence cannot be trusted
    later = seen.look(9000)
    assert later.verdict.state == bl.UNMEASURED and not later.stop
    seen.heard("text", {}, 9001)
    assert seen.look(9002).verdict.state == bl.WORKING


@pytest.mark.parametrize("limits", [
    dict(deadline_seconds=None), dict(wait_limit=0), dict(started_at=None),
    dict(stall_window="1800"),
])
def test_unreadable_limits_never_stop(limits):
    given = dict(started_at=0, deadline_seconds=100, stall_window=WINDOW, wait_limit=3600)
    seen = bw.BuilderWatch(Fake(), **{**given, **limits})
    got = looks(seen, 60, 9000, 60)
    assert not any(look.stop or look.verdict.state == bl.STALLED for look in got)


@pytest.mark.parametrize("method", ["record_helpers", "spoke", "sample", "worktree_changed"])
def test_a_sampler_that_raises_is_unmeasured_without_its_text(method, monkeypatch):
    def boom(*arguments):
        raise RuntimeError("do not repeat me")

    sampler = Fake()
    monkeypatch.setattr(sampler, method, boom)
    seen = watch(sampler)
    seen.heard("init", {}, 1)
    got = looks(seen, 70, 9000, 60)
    assert not any(look.stop for look in got)
    assert got[-1].verdict == bl.Verdict(bl.UNMEASURED, ("sampler_error:RuntimeError",))


def test_waits_on_names_an_open_wait_and_shows_no_secret():
    value = "invented" + "-value-123"
    assigned = "DEPLOY_PASS" + "WORD" + f"={value}"
    seen = watch(Fake(), deadline=1)
    seen.heard("tool_use", {"id": "t1", "name": "Bash",
                            "input": {"command": f"{assigned} deploy-tool"}}, 2)
    assert seen.look(3).warnings[0].waits_on == "deploy-tool"
    table = {100: bs.Process(1, 100, "S", START, "claude")}
    real = bs.Sampler(100, "unused", read_processes=lambda: table, read_worktree=lambda path: "a")
    seen = watch(real, deadline=1)
    seen.heard("init", {}, 1)
    table[200] = bs.Process(100, 200, "S", START, f"env {assigned} deploy-tool")
    shown = seen.look(100).warnings[0].waits_on
    assert "deploy-tool" in shown and value not in shown


def test_the_real_sampler_gives_all_three_verdicts():
    world = {"table": {100: bs.Process(1, 100, "S", START, "claude")}, "mark": "a"}
    real = bs.Sampler(100, "unused", read_processes=lambda: world["table"],
                      read_worktree=lambda path: world["mark"])
    seen = watch(real)
    seen.heard("init", {}, 0)
    got = looks(seen, 60, WINDOW + 60, 60)
    assert got[-2].verdict.state == bl.WORKING and got[-1].stop
    assert got[-1].verdict.state == bl.STALLED
    world["mark"] = "b"
    assert seen.look(WINDOW + 120).verdict.state == bl.WAITING
    world["table"] = None
    assert looks(seen, WINDOW + 180, 2 * WINDOW + 300, 60)[-1].verdict.state == bl.UNMEASURED
