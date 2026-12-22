"""``reload_plist.sh`` says "Loaded:" only when launchd took the job.

The real script runs with a tmp ``HOME`` and the recording ``launchctl`` stub.
"""
from __future__ import annotations

import os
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
    assert host.verbs() == ["print-disabled", "bootout", "print", "bootstrap", "print"]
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
