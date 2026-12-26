"""``conftest`` gives the resource tracker of multiprocessing its own names of ``os``.

A test that replaces ``os.write`` replaces it for the whole process. The tracker writes to its
helper whenever a semaphore of an earlier test is cleaned up, so it used up the bytes such a
test had allowed for its own file.
"""

from __future__ import annotations

import gc
import multiprocessing
import os
import subprocess
import sys
from multiprocessing import resource_tracker
from pathlib import Path


def test_the_tracker_probe_does_not_reach_a_replaced_os_write(monkeypatch):
    assert hasattr(resource_tracker, "os"), "resource_tracker has no `os`: redo the isolation in conftest.py"
    real, calls = os.write, []

    def counting(fd, data):
        calls.append(bytes(data))
        return real(fd, data)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", counting)
        resource_tracker.ensure_running()
        resource_tracker.ensure_running()  # the helper runs now, so this one sends the probe
    assert calls == []


def test_a_semaphore_cleaned_up_in_between_takes_no_bytes_of_the_test(tmp_path, monkeypatch):
    # "spawn": a "fork" semaphore is unlinked at once and never told to the tracker.
    cycle = [multiprocessing.get_context("spawn").Lock()]
    cycle.append(cycle)
    real, room, target = os.write, [10], tmp_path / "ten-bytes"

    def limited(fd, data):
        written = real(fd, data[:room[0]]) if room[0] else 0
        room[0] -= written
        return written

    fd = os.open(target, os.O_WRONLY | os.O_CREAT)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "write", limited)
            del cycle
            gc.collect()
            os.write(fd, b"0123456789")
    finally:
        os.close(fd)
    assert target.read_bytes() == b"0123456789"


def _child(body: str) -> subprocess.CompletedProcess:
    """Run ``body`` behind the real ``conftest``; returns after the child's tracker has ended too."""
    head = "import conftest, gc, multiprocessing, os\nspawn = multiprocessing.get_context('spawn')\n"
    return subprocess.run(
        [sys.executable, "-c", head + body], cwd=Path(__file__).parent,
        capture_output=True, text=True, timeout=120,
    )


def test_register_and_unregister_under_a_replaced_os_write_warn_nothing():
    done = _child(
        "real = os.write\n"
        "os.write = lambda fd, data: real(fd, data[:10])\n"
        "lock = spawn.Lock()\n"
        "del lock\n"
        "gc.collect()\n"
        "os.write = real\n"
    )
    assert done.returncode == 0, done.stderr
    assert "resource_tracker" not in done.stderr and "Traceback" not in done.stderr, done.stderr


def test_child_processes_still_start_and_the_tracker_still_cleans_up():
    done = _child(
        "for method in ('spawn', 'fork'):\n"
        "    child = multiprocessing.get_context(method).Process(target=os.getpid)\n"
        "    child.start()\n"
        "    child.join()\n"
        "    assert child.exitcode == 0, (method, child.exitcode)\n"
        "lock = spawn.Lock()\n"
        "os._exit(0)\n"  # no finalizer runs: only the tracker can remove the semaphore
    )
    assert done.returncode == 0, done.stderr
    assert "leaked semaphore" in done.stderr, done.stderr
