"""BS-1 part 3c (ADR-112): the read loop under a guard instead of two clocks, and the thresholds."""
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
import builder_thresholds as bt
import config_runtime
import subprocess_adapter as sa
from provider_spawns import claude_spawn

SAY = "print('{\"type\": \"x\"}', flush=True); "
SILENT = "import time; time.sleep(60)"
CHATTY = "import time\nwhile True: " + SAY + "time.sleep(0.01)"
SPEAKS_LATE = "import sys, time; time.sleep(0.5); print('rubbish'); " + SAY + "sys.exit(7)"
HELD = SAY + "import subprocess, sys; subprocess.Popen([sys.executable, '-c', %r])"  # exits 0, its child keeps stdout
STALL, REQUEST = {"silence": 1900}, {"reason": "wrong branch", "actor": "t0"}
NO_SCRUB = {"scrub_env_keys": frozenset()}


class Guard:  # records every call; check() gives the answers in turn, then None
    def __init__(self, answers=(), broken=None):
        self.calls, self.answers, self.broken = [], iter(answers), broken

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, *args))
            if name == self.broken: raise RuntimeError("guard broke")
            return next(self.answers, None) if name == "check" else None
        return call


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(sa, "CANCEL_POLL_SECONDS", 0.05)
    for name in ("VNX_CHUNK_TIMEOUT", "VNX_TOTAL_DEADLINE", bt.STALL_NAME, bt.WAIT_NAME): monkeypatch.delenv(name, raising=False)


@pytest.fixture
def start():
    children = []
    def _start(script, adapter=None):
        adapter = adapter or sa.SubprocessAdapter()
        adapter._event_store_loaded = True  # and no store: nothing is written
        children.append(subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, start_new_session=True))
        adapter._processes["T1"] = children[-1]
        return adapter, children[-1]
    yield _start
    for child in children:
        try: os.killpg(child.pid, signal.SIGKILL)  # also a grandchild that holds the pipe
        except (ProcessLookupError, PermissionError): pass  # the group is gone; macOS answers EPERM for a zombie
        child.wait(), child.stdout.close()


def _read(adapter, guard, ask=lambda: None, clocks=(0.1, 0.2)):
    return [e.type for e in adapter.read_events_with_timeout("T1", *clocks, cancel_request=ask, guard=guard)]


def _flags(adapter):
    return adapter.stalled.get("T1"), adapter.cancelled.get("T1"), adapter.was_timed_out("T1"), adapter.deadline_exceeded_seconds("T1")


@pytest.mark.parametrize("clocks,exceeded", [((0.1, 0.2), None), ((5.0, 0.2), 0.2)])
def test_without_a_guard_both_clocks_end_the_read(start, monkeypatch, clocks, exceeded):
    monkeypatch.setenv("VNX_CHUNK_TIMEOUT", str(clocks[0]))
    adapter, _ = start(SILENT)
    assert (_read(adapter, None, None, clocks), _flags(adapter)) == ([], (None, None, True, exceeded))


@pytest.mark.parametrize("broken,answers", [
    *[(name, []) for name in (None, "started", "heard", "unparsed_line", "check")], *[(None, [bad] * 99) for bad in ({}, True, "stalled")]])
def test_a_guarded_builder_outlives_both_clocks_and_a_broken_guard(start, caplog, broken, answers):
    adapter, child = start(SPEAKS_LATE)
    guard = Guard(answers, broken)
    assert (_read(adapter, guard), _flags(adapter), adapter._returncode_cache["T1"]) == (["x"], (None, None, False, None), 7)
    assert [c for c in guard.calls if c != ("check",)] == [("started", child.pid), ("unparsed_line",), ("heard", "x", {"type": "x"})]
    assert guard.calls.count(("check",)) > 1 and caplog.text.count("the builder keeps running") == bool(broken or answers)


@pytest.mark.parametrize("request_,flags", [(None, (STALL, None)), (REQUEST, (None, REQUEST))])
def test_a_stall_stops_the_group_and_a_cancel_wins(start, request_, flags):
    adapter, child = start(SILENT)
    assert (_read(adapter, Guard([STALL]), lambda: request_), _flags(adapter)) == ([], (*flags, False, None))
    assert child.returncode == -signal.SIGTERM


def test_a_builder_that_speaks_does_not_hang_and_is_checked_while_busy(start):
    adapter, child = start(CHATTY)
    guard, seen = Guard([STALL]), []
    assert sa.select.select([child.stdout], [], [], 30)[0]  # output waits at the first check, the one with evidence
    for event in adapter.read_events_with_timeout("T1", cancel_request=lambda: REQUEST if len(seen) > 20 else None, guard=guard):
        seen.append(event.type)
    assert len(seen) > 20 and guard.calls.count(("check",)) > 1 and _flags(adapter)[:2] == (None, REQUEST)


def test_a_guard_without_a_cancel_is_refused_before_the_first_read(start):
    adapter, child = start(SAY)
    with pytest.raises(ValueError): _read(adapter, guard := Guard(), None)
    with pytest.raises(ValueError): claude_spawn.spawn_claude("x", "m", "d", "T1", **NO_SCRUB, guard=guard)
    assert guard.calls == [] and child.stdout.read()


@pytest.mark.parametrize("holder", [SILENT, CHATTY])
def test_a_child_that_holds_the_pipe_does_not_keep_the_read(start, holder):
    adapter, child = start(HELD % holder)
    child.wait()
    assert (_read(adapter, Guard([STALL] * 99))[0], _flags(adapter), adapter._returncode_cache["T1"]) == ("x", (None, None, False, None), 0)


@pytest.mark.parametrize("name,raw,expected,warned", [
    (None, "", (1800, 3600, 5400), 0), (bt.STALL_NAME, "700", (700, 3600, 5400), 0), (bt.WAIT_NAME, "80000", (1800, 80000, 5400), 0),
    ("VNX_CHUNK_TIMEOUT", "900", (900, 3600, 5400), 0), ("VNX_TOTAL_DEADLINE", "4000", (1800, 3600, 4000), 0),
    *[(name, raw, (1800, 3600, 5400), 1) for name in (bt.STALL_NAME, bt.WAIT_NAME, "VNX_CHUNK_TIMEOUT", "VNX_TOTAL_DEADLINE")
      for raw in ("soon", "0", "nan", "299", "99999")], ("VNX_CHUNK_TIMEOUT", "300", (1800, 3600, 5400), 1)])
def test_thresholds(monkeypatch, caplog, name, raw, expected, warned):
    if name: monkeypatch.setenv(name, raw)
    assert bt.thresholds(5400) == bt.Thresholds(*expected)
    lines = [r.getMessage() for r in caplog.records if r.name == "builder_thresholds"]
    assert len(lines) == warned and all(name in line and raw not in line.split() for line in lines)


def test_thresholds_survive_an_unreadable_configuration(monkeypatch, caplog):
    monkeypatch.setattr(config_runtime, "get", lambda _key: 1 / 0)
    assert bt.thresholds(5400) == bt.Thresholds(1800, 3600, 5400) and "ZeroDivisionError" in caplog.text


def test_spawn_claude_passes_the_guard_and_returns_the_stall(start, monkeypatch):
    monkeypatch.setattr(sa.SubprocessAdapter, "deliver", lambda adapter, terminal, dispatch_id, **_kw: (
        start(SILENT, adapter) and sa.DeliveryResult(True, terminal, dispatch_id, None, "subprocess")))
    result = claude_spawn.spawn_claude("x", "m", "d", "T1", **NO_SCRUB, cancel_request=lambda: None, guard=Guard([STALL]))
    assert (result.stalled, result.cancelled, result.timed_out) == (STALL, None, False)
