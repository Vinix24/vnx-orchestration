"""One state rebuild at a time, at most one after it (OI-3447, OI-3503)."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import state_rebuild_trigger as srt

# Records its start and end, then waits for the file the test makes.
_STAND_IN = """import os, pathlib, subprocess, sys, time
data = pathlib.Path(os.environ["VNX_STATE_DIR"]).parent
def note(line):
    with open(data / "builds.log", "a") as fh:
        fh.write(line + "\\n")
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
note(f"start {os.getpid()} {os.getppid()} {child.pid}")
while not (data / "go").exists():
    time.sleep(0.02)
child.kill()
note("end")
"""


@pytest.fixture
def engine(tmp_path: Path):
    (tmp_path / "engine" / "scripts" / "lib").mkdir(parents=True)
    for name in ("state_rebuild_trigger.py", "event_outcome_semantics.py"):
        shutil.copy(LIB / name, tmp_path / "engine" / "scripts" / "lib")
    (tmp_path / "engine" / "scripts" / "build_t0_state.py").write_text(_STAND_IN)
    env = {k: v for k, v in os.environ.items() if not k.startswith("VNX_")}
    env.update(VNX_STATE_DIR=str(tmp_path / "state"), VNX_PYTHON=sys.executable, PYTHONPATH=str(LIB))
    started = []

    def fire(**extra: str) -> subprocess.Popen:
        script = str(tmp_path / "engine" / "scripts" / "lib" / "state_rebuild_trigger.py")
        argv = [sys.executable, script, "--event", "task_complete", "--wait"]
        started.append(subprocess.Popen(argv, env={**env, **extra}))
        return started[-1]

    yield fire
    (tmp_path / "go").touch()  # lets every stand-in that is still waiting finish
    for proc in started:
        proc.wait(timeout=60)


def _lines(data: Path) -> list:
    text = (data / "builds.log").read_text() if (data / "builds.log").exists() else ""
    return [line.split() for line in text.split("\n")[:-1]]


def _until(ready) -> None:
    deadline = time.monotonic() + 60
    while not ready():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


@pytest.mark.parametrize("events", [1, 5])
def test_events_during_a_build_give_exactly_one_more(tmp_path, engine, events) -> None:
    first = engine()
    _until(lambda: _lines(tmp_path))
    for _ in range(events):
        later = engine()
        _until(lambda: later.poll() is not None or len(_lines(tmp_path)) > 1)
    assert [line[0] for line in _lines(tmp_path)] == ["start"], "builds overlap"
    (tmp_path / "go").touch()
    assert first.wait(timeout=60) == 0
    assert [line[0] for line in _lines(tmp_path)] == ["start", "end", "start", "end"]


def test_a_hung_build_is_ended_with_its_children_and_the_next_one_builds(tmp_path, engine) -> None:
    engine(VNX_STATE_REBUILD_TIMEOUT_S="5").wait(timeout=60)
    _, build, _, child = _lines(tmp_path)[0]
    for pid in (build, child):
        _until(lambda: subprocess.run(["kill", "-0", pid], capture_output=True).returncode)
    assert "5 s time limit" in (tmp_path / "logs" / "build_t0_state.err").read_text()
    (tmp_path / "go").touch(), engine().wait(timeout=60)
    assert [line[0] for line in _lines(tmp_path)] == ["start", "start", "end"]


def test_a_killed_runner_leaves_no_lock_behind(tmp_path, engine) -> None:
    first = engine()
    _until(lambda: _lines(tmp_path))
    _, build, runner, child = _lines(tmp_path)[0]
    os.kill(int(runner), signal.SIGKILL)
    os.killpg(int(build), signal.SIGKILL)
    first.wait(timeout=60)
    engine()
    _until(lambda: len(_lines(tmp_path)) == 2)


def test_a_request_between_the_last_look_and_the_release_is_built(tmp_path, monkeypatch) -> None:
    builds, real_take, refused = [], srt._take_request, mock.Mock(side_effect=PermissionError("no"))
    monkeypatch.setenv("VNX_STATE_REBUILD_NICE", "3")
    monkeypatch.setattr(os, "nice", refused)

    def take(request: Path) -> bool:
        taken = real_take(request)
        if not taken and len(builds) == 1:
            request.touch()  # arrives after the last look, before the release
        return taken

    monkeypatch.setattr(srt, "_take_request", take)
    monkeypatch.setattr(srt, "_build_once", builds.append)
    (tmp_path / srt._REQUEST).touch()
    srt._main(["--run", "--state-dir", str(tmp_path)])
    assert len(builds) == 2 and refused.call_args.args == (3,)
    assert "priority not lowered" in (tmp_path.parent / "logs" / "state_rebuild.log").read_text()


@pytest.mark.parametrize("value", ["", "soon", "0", "-5"])
def test_an_unusable_setting_gives_the_default_and_says_so(tmp_path, monkeypatch, value) -> None:
    monkeypatch.setenv("VNX_STATE_REBUILD_TIMEOUT_S", value)
    assert srt.setting("VNX_STATE_REBUILD_TIMEOUT_S", tmp_path / "state", least=1) == 900
    assert "VNX_STATE_REBUILD_TIMEOUT_S unreadable" in (tmp_path / "logs" / "build_t0_state.err").read_text()
