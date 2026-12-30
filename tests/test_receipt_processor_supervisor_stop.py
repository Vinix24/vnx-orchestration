"""OI-3811: a supervisor stopped from outside exits non-zero, so launchd starts it again."""
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
RUNNING = "trap 'exit 0' TERM\necho $$ >> \"$RUNS\"\nwhile :; do sleep 0.2; done\n"
CRASHING = "echo $$ >> \"$RUNS\"\nexit 1\n"


def _wait_for(path: Path, text: str, count: int = 1) -> str:
    deadline = time.time() + 30
    while time.time() < deadline:
        seen = path.read_text() if path.exists() else ""
        if seen.count(text) >= count:
            return seen
        time.sleep(0.05)
    raise TimeoutError(f"{text!r} x{count} not in {path}")


@pytest.fixture
def start(tmp_path: Path):
    """Start the real supervisor in a copy of scripts/ with a stand-in processor."""
    (tmp_path / "scripts" / "lib").mkdir(parents=True)
    for entry in (SCRIPTS / "lib").iterdir():
        (tmp_path / "scripts" / "lib" / entry.name).symlink_to(entry)
    for name in ("singleton_enforcer.sh", "receipt_processor_supervisor.sh"):
        (tmp_path / "scripts" / name).write_text((SCRIPTS / name).read_text())
    env = {k: v for k, v in os.environ.items() if not k.startswith("VNX_")}
    env["RUNS"] = str(tmp_path / "runs")
    for key in ("DATA", "STATE", "DISPATCH", "LOGS", "PIDS", "LOCKS", "REPORTS", "DB"):
        env[f"VNX_{key}_DIR"] = str(tmp_path / key.lower())
    (tmp_path / "state").mkdir()
    env["VNX_SUPERVISOR_BACKOFF_INIT"] = "5"
    procs = []
    # A caught handler is reset to default in the child; an inherited "ignore" could not be trapped.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)

    def _start(body: str = RUNNING) -> subprocess.Popen:
        for folder in ("scripts", "scripts/lib"):
            (tmp_path / folder / "receipt_processor.sh").write_text("#!/bin/bash\n" + body)
        procs.append(subprocess.Popen(
            ["/bin/bash", str(tmp_path / "scripts" / "receipt_processor_supervisor.sh")],
            env=env, cwd=tmp_path, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        return procs[-1]

    yield _start
    signal.signal(signal.SIGINT, previous)
    for proc in procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the whole group has already ended
        proc.wait(timeout=10)


def _pid_file(tmp_path: Path) -> Path:
    return tmp_path / "pids" / "receipt_processor_supervisor.pid"


def _log(tmp_path: Path) -> Path:
    return tmp_path / "logs" / "receipt_processor_supervisor.log"


@pytest.mark.parametrize("sig, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_stop_while_processor_runs(tmp_path: Path, start, sig, code):
    sup = start()
    child = int(_wait_for(tmp_path / "runs", "\n").split()[0])
    _wait_for(_log(tmp_path), "Receipt processor running")
    sup.send_signal(sig)
    assert sup.wait(timeout=30) == code
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    assert not _pid_file(tmp_path).exists()


@pytest.mark.parametrize("sig, code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_stop_between_two_starts(tmp_path: Path, start, sig, code):
    sup = start(CRASHING)
    _wait_for(_log(tmp_path), "Restarting receipt_processor in")
    sup.send_signal(sig)
    assert sup.wait(timeout=30) == code
    assert len((tmp_path / "runs").read_text().split()) == 1
    assert not _pid_file(tmp_path).exists()


def test_second_supervisor_on_a_held_lock_exits_zero(tmp_path: Path, start):
    first = start()
    _wait_for(_log(tmp_path), "Receipt processor running")
    assert start().wait(timeout=30) == 0
    assert first.poll() is None


def test_start_under_paused_marker_exits_zero(tmp_path: Path, start):
    (tmp_path / "state" / "PAUSED").write_text("{}\n")
    assert start().wait(timeout=30) == 0
    assert not (tmp_path / "runs").exists()


def test_new_start_runs_after_a_stop(tmp_path: Path, start):
    first = start()
    _wait_for(_log(tmp_path), "Receipt processor running")
    first.send_signal(signal.SIGTERM)
    first.wait(timeout=30)
    second = start()
    _wait_for(tmp_path / "runs", "\n", count=2)
    assert second.poll() is None
