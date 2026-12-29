"""BS-1 part 3d (ADR-112): the guard of one builder, with an invented clock, invented readers and a real store."""
import errno
import functools
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
import builder_guard as bg
import builder_sampler as bs
import builder_thresholds as bt
import builder_warnings as bw

WINDOW, LIMIT, DEADLINE, PID = 1800, 3600, 100_000, 100
START = "Sun Dec 27 10:00:00 2026"
CLAUDE = bs.Process(1, PID, "S", START, "claude")
WAITS_ON = bs.Process(PID, 200, "S", START, "sleep 9000")


class World:
    """One guarded builder: the time, the process table and the worktree are plain values."""

    def __init__(self, state_dir, monkeypatch):
        self.now, self.table, self.mark, self.state_dir = 1_800_000_000.0, {PID: CLAUDE}, "a", state_dir
        monkeypatch.setattr(bt, "thresholds", lambda deadline: bt.Thresholds(WINDOW, LIMIT, deadline))
        monkeypatch.setattr(bs, "Sampler", functools.partial(
            bs.Sampler, read_processes=lambda: self.table, read_worktree=lambda _path: self.mark))
        self.guard = bg.BuilderGuard((state_dir, "p", "d", 1), "unused", DEADLINE, clock=lambda: self.now)

    def begin(self):
        self.guard.started(PID)
        self.guard.heard("init", {})
        return self

    def silent_for(self, seconds, step=60):
        """Every answer of a silence, looked at once per *step* seconds."""
        answers = []
        for _ in range(seconds // step):
            self.now += step
            answers.append(self.guard.check())
        return answers

    def on_disk(self):
        return bw.read_warnings(self.state_dir, "p", "d")


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_a_wait_puts_one_warning_on_disk_and_the_next_one_replaces_it(world):
    world.begin().table[200] = WAITS_ON
    assert not any(world.silent_for(LIMIT - 60)) and world.on_disk() == []
    assert not any(world.silent_for(60))
    (first,) = world.on_disk()
    assert (first["kind"], first["number"], first["silence_seconds"], first["planned_seconds"]) == ("wait", 1, LIMIT, DEADLINE)
    assert first["waits_on"] == "sleep …"
    assert not any(world.silent_for(LIMIT))
    (second,) = world.on_disk()
    assert (second["number"], second["silence_seconds"]) == (2, 2 * LIMIT)
    assert world.guard.summary() == {
        "longest_silence_seconds": 2 * LIMIT, "builder_warnings": {"deadline": 0, "wait": 2, "unmeasured": 0}}


def test_a_store_that_raises_is_tried_at_every_look_logs_once_and_stops_nothing(world, monkeypatch, caplog):
    tries, real = [], bw.write_warning

    def full(*_key, **_warning):
        tries.append(world.now)
        raise OSError(errno.ENOSPC, "no space at /private/place")

    monkeypatch.setattr(bw, "write_warning", full)
    world.begin().table[200] = WAITS_ON
    assert not any(world.silent_for(LIMIT + 300))
    assert len(tries) == 6 and world.guard.summary()["builder_warnings"]["wait"] == 0
    assert caplog.text.count("not written") == 1 and "/private/place" not in caplog.text
    monkeypatch.setattr(bw, "write_warning", real)
    assert not any(world.silent_for(120))
    assert [w["number"] for w in world.on_disk()] == [1] and world.guard.summary()["builder_warnings"]["wait"] == 1


def test_a_stall_gives_evidence_without_a_command_or_a_path(world):
    answers = world.begin().silent_for(WINDOW + 60)
    assert answers[:-1] == [None] * (len(answers) - 1)
    assert answers[-1] == {"silence_seconds": WINDOW + 60,
                           "reasons": ["no_open_waits", "no_live_command", "worktree_unchanged"]}
    assert json.loads(json.dumps(answers[-1])) == answers[-1]
    assert bg.stall_text(answers[-1]) == (
        "stalled_builder: silent for 1860 s (no_open_waits, no_live_command, worktree_unchanged)")


@pytest.mark.parametrize("spoil", [
    lambda world: setattr(world, "table", None), lambda world: setattr(world, "mark", None),
    lambda world: world.guard.unparsed_line(), lambda world: world.guard.heard("tool_use", None)])
def test_what_cannot_be_read_never_stops_and_warns_once(world, spoil):
    spoil(world.begin())
    assert not any(world.silent_for(4 * WINDOW))
    assert [w["kind"] for w in world.on_disk()] == ["unmeasured"]
    assert world.guard.summary()["builder_warnings"]["unmeasured"] == 1


@pytest.mark.parametrize("clock", [None, "soon", float("nan")])
def test_without_a_measurement_there_is_no_summary_and_no_stop(world, clock):
    assert world.guard.summary() is None  # nothing started
    world.now = clock
    world.begin()
    assert world.guard.check() is None and world.guard.summary() is None
