"""``reload_plist.sh`` says "Loaded:" only when launchd took the job (stubbed ``launchctl``)."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from launchd_test_support import recording_launchctl
from test_reload_plist_pipefail import LAUNCHD_DIR, PROJECT, _engine, _run, _setup

TEMPLATE = "com.vnx.dashboard-generator"
LABEL = f"{TEMPLATE}.{PROJECT}"


class Host:
    def __init__(self, tmp_path: Path, monkeypatch, loaded: list) -> None:
        home, self.env = _setup(tmp_path)
        engine = _engine(tmp_path, home)
        self.log = recording_launchctl(tmp_path / "bin", monkeypatch, loaded)
        self.env.update(PATH=os.environ["PATH"], VNX_HOME=str(engine), VNX_PROJECT_ID=PROJECT)
        self.dest = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"

    def reload(self, **stub: str):
        return _run(["bash", str(LAUNCHD_DIR / "reload_plist.sh"), TEMPLATE], {**self.env, **stub})

    def verbs(self) -> list:
        return [line.split()[0] for line in self.log.read_text().splitlines()]


def _block(entry: str) -> str:
    return f"disabled services = {{\\n\\t{entry}\\n}}\\n"


def test_reload_boots_out_waits_and_bootstraps(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, [LABEL])
    host.dest.write_text("old")
    result = host.reload()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Loaded: {LABEL}" in result.stdout
    assert host.verbs() == ["print-disabled", "bootout", "print", "bootstrap", "print", "print"]
    uid = os.getuid()
    assert f"bootstrap gui/{uid} {host.dest}" in host.log.read_text()


@pytest.mark.parametrize("disabled", [
    "disabled services = {\\n}\\n",
    _block(f'"{LABEL}" => false'),
    _block(f'"{LABEL}" => enabled'),
    _block(f'"{LABEL}-extra" => disabled'),
])
def test_first_install_of_an_enabled_label(tmp_path, monkeypatch, disabled):
    host = Host(tmp_path, monkeypatch, [])
    result = host.reload(STUB_DISABLED=disabled)
    assert result.returncode == 0, result.stdout + result.stderr
    assert host.dest.is_file()


@pytest.mark.parametrize("stub", [
    {"STUB_DISABLED": _block(f'"{LABEL}" => true')},
    {"STUB_DISABLED": _block(f'"{LABEL}" => disabled')},
    {"STUB_DISABLED": _block(f'"{LABEL}" => maybe')},
    {"STUB_DISABLED": ""},
    {"STUB_DISABLED": "garbage"},
    {"STUB_DISABLED": "disabled services = {\\n"},
    {"STUB_DISABLED_RC": "1"},
])
def test_disabled_or_unreadable_state_writes_and_loads_nothing(tmp_path, monkeypatch, stub):
    host = Host(tmp_path, monkeypatch, [LABEL])
    result = host.reload(**stub)
    assert result.returncode != 0
    assert "nothing written or loaded" in result.stderr
    assert not host.dest.exists()
    assert host.verbs() == ["print-disabled"]
    if "=> true" in stub.get("STUB_DISABLED", ""):
        assert f"launchctl enable gui/{os.getuid()}/{LABEL}" in result.stderr


def test_refused_bootstrap_gives_its_exit_code_and_names_the_replaced_plist(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, [LABEL])
    host.dest.write_text("old")
    result = host.reload(STUB_BOOTSTRAP_RC="5")
    assert result.returncode == 5
    assert "Bootstrap failed: stub" in result.stderr
    assert f"not restored: {host.dest}" in result.stderr
    assert "Loaded:" not in result.stdout


def test_print_failing_after_bootstrap_is_a_failure(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, [])
    result = host.reload(STUB_PRINT_RC="7")
    assert result.returncode == 7
    assert "Loaded:" not in result.stdout
    assert "not restored" not in result.stderr


def test_a_loaded_label_that_contains_this_one_does_not_count(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, [f"{LABEL}-extra"])
    result = host.reload(STUB_BOOTSTRAP_RC="5")
    assert result.returncode == 5
    assert "Loaded:" not in result.stdout


@pytest.mark.parametrize("stub", [{"STUB_BOOTOUT_RC": "1"}, {"STUB_STUCK": "1"}, {"STUB_STUCK": "1", "STUB_PRINT_RC": "7"}])
def test_bootout_that_fails_or_never_finishes_writes_nothing(tmp_path, monkeypatch, stub):
    host = Host(tmp_path, monkeypatch, [LABEL])
    sleep = tmp_path / "bin" / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)
    result = host.reload(**stub)
    assert result.returncode != 0
    assert "nothing written" in result.stderr
    assert not host.dest.exists()
    assert "bootstrap" not in host.verbs()


NOT_RUNNING = "\\tstate = spawn scheduled\\n\\tlast exit code = 0\\n\\tcoalition = {\\n\\t\\tstate = running\\n\\t}\\n"


def _no_sleep(tmp_path: Path) -> None:
    sleep = tmp_path / "bin" / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)


@pytest.mark.parametrize("stub", [{"STUB_PRINT_OUT": NOT_RUNNING}, {"STUB_PRINT_OUT": ""}, {"STUB_PID": "changing"}])
def test_keepalive_job_that_does_not_stay_up_is_a_failure(tmp_path, monkeypatch, stub):
    host = Host(tmp_path, monkeypatch, [])
    _no_sleep(tmp_path)
    result = host.reload(**stub)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Loaded:" not in result.stdout
    assert "registered but does not stay up" in result.stderr
    expected = "0" if stub.get("STUB_PRINT_OUT") else "launchctl shows none"
    assert f"last exit code: {expected}" in result.stderr
    assert "logs: /" in result.stderr
    assert "Pid file" not in result.stderr


def test_keepalive_job_with_a_steady_pid_is_loaded(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, [])
    _no_sleep(tmp_path)
    result = host.reload()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Loaded: {LABEL}, running as pid 4242" in result.stdout


def test_timer_job_has_no_extra_wait_or_launchctl_call(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch, [])
    name = "com.vnx.subsystem-probe"
    result = _run(["bash", str(LAUNCHD_DIR / "reload_plist.sh"), name], {**host.env, "STUB_PRINT_OUT": ""})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "running as pid" not in result.stdout
    assert host.verbs() == ["print-disabled", "bootout", "bootstrap", "print"]


def _reload_processor(tmp_path: Path, monkeypatch, pid_text):
    host = Host(tmp_path, monkeypatch, [])
    _no_sleep(tmp_path)
    pids = tmp_path / "home" / ".vnx-data" / PROJECT / "pids"
    pids.mkdir(parents=True)
    if pid_text is not None:
        (pids / "receipt_processor.sh.pid").write_text(pid_text)
    name = "com.vnx.receipt-processor"
    result = _run(["bash", str(LAUNCHD_DIR / "reload_plist.sh"), name], {**host.env, "STUB_PRINT_OUT": NOT_RUNNING})
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Loaded:" not in result.stdout
    return result.stderr


def test_processor_that_ignores_sigterm_is_named_and_left_alive(tmp_path, monkeypatch):
    code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(60)"
    holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        holder.stdout.readline()
        stderr = _reload_processor(tmp_path, monkeypatch, f"{holder.pid}\n")
        assert f"may hold the lock: pid {holder.pid} (" in stderr
        assert f"launchctl kickstart gui/{os.getuid()}/com.vnx.receipt-processor.{PROJECT}" in stderr
        assert holder.poll() is None
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=10)


@pytest.mark.parametrize("pid_text,message", [
    (None, "Pid file is missing"),
    ("", "Pid file is empty"),
    ("not-a-pid\n", "Pid file does not hold a number"),
    ("0\n", "Pid file does not hold a number"),
])
def test_processor_pid_file_without_a_pid_is_named(tmp_path, monkeypatch, pid_text, message):
    stderr = _reload_processor(tmp_path, monkeypatch, pid_text)
    assert message in stderr
    assert "kickstart" not in stderr


def test_live_supervisor_is_named_and_left_alive(tmp_path, monkeypatch):
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pids = tmp_path / "home" / ".vnx-data" / PROJECT / "pids"
        pids.mkdir(parents=True)
        (pids / "receipt_processor_supervisor.pid").write_text(f"{holder.pid}\n")
        host = Host(tmp_path, monkeypatch, [])
        _no_sleep(tmp_path)
        name = "com.vnx.receipt-processor"
        result = _run(["/bin/bash", str(LAUNCHD_DIR / "reload_plist.sh"), name], {**host.env, "STUB_PRINT_OUT": NOT_RUNNING})
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"An earlier supervisor may hold the lock: pid {holder.pid} (" in result.stderr
        assert "Loaded:" not in result.stdout
        assert holder.poll() is None
    finally:
        holder.kill()
        holder.wait(timeout=10)
