"""OI-3784: a review seat runs the tests in a sandbox that denies ``~/.config/vnx``; the tests then get an empty HOME."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import claude_sandbox
from conftest import leave_a_closed_home


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".config" / "vnx").mkdir(parents=True)
    return tmp_path / "home"


def _close(monkeypatch, folder: Path) -> None:
    """The kernel refuses a sandboxed process; a mode of 000 would not stop a test that runs as root."""
    real_listdir, real_iterdir = os.listdir, Path.iterdir

    def refuse(path):
        if Path(path) == folder:
            raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(os, "listdir", lambda path=".": refuse(path) or real_listdir(path))
    monkeypatch.setattr(Path, "iterdir", lambda self: refuse(self) or real_iterdir(self))


def test_a_closed_folder_gives_the_tests_an_empty_home_in_which_a_builder_can_start(home, tmp_path, monkeypatch):
    _close(monkeypatch, home / ".config" / "vnx")
    with pytest.raises(claude_sandbox.LaneUnsandboxed):
        claude_sandbox.deny_read_paths()
    assert leave_a_closed_home(tmp_path / "empty") is True
    assert Path.home() == tmp_path / "empty"
    assert claude_sandbox.deny_read_paths()


@pytest.mark.parametrize("folder", ["open", "absent", "a file"])
def test_any_other_home_stays_what_it_is(home, tmp_path, folder):
    if folder != "open":
        (home / ".config" / "vnx").rmdir()
    if folder == "a file":
        (home / ".config" / "vnx").write_text("")
    assert leave_a_closed_home(tmp_path / "empty") is False
    assert Path.home() == home and not (tmp_path / "empty").exists()
