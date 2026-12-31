#!/usr/bin/env python3
"""Tests for dispatch-agent claude-CLI preflight (audit-dx-dispatch-preflight).

Covers:
  1. Missing `claude` CLI on PATH -> preflight warning printed to stderr (non-Claude lanes
     remain valid, so this is a warning, not a hard block).
  2. Present `claude` CLI -> no preflight warning.
  3. Failed door result -> actionable `vnx doctor` hint printed, exit code 1.
  4. Successful door result -> no failure hint, exit code 0.

deliver_via_door is patched to return the door result instead of routing through the real
single-entry door's bridge_dispatch, which would attempt to stage and spawn a real dispatch.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))

_REAL_WHICH = shutil.which


def _make_agent(base: Path, name: str = "hello-world", default_instruction: str = "Say hi") -> Path:
    agent_dir = base / "examples" / name
    agent_dir.mkdir(parents=True)
    (agent_dir / "CLAUDE.md").write_text(f"# {name} agent")
    (agent_dir / "config.yaml").write_text(
        f'governance_profile: minimal\ndefault_instruction: "{default_instruction}"\n'
    )
    return agent_dir


def _run_dispatch(tmp_path: Path, monkeypatch, *, claude_present: bool, door_success: bool) -> int:
    """Invoke vnx_dispatch_agent with the door patched to return door_success."""
    _make_agent(tmp_path)

    def fake_which(tool):
        if tool == "claude":
            return "/usr/local/bin/claude" if claude_present else None
        return _REAL_WHICH(tool)

    from vnx_cli import _engine
    with patch.object(_engine, "engine_root", return_value=tmp_path), \
         patch("vnx_cli.commands.dispatch_agent._engine.ensure_engine_on_path"), \
         patch("shutil.which", side_effect=fake_which), \
         patch("dispatch_bridge.deliver_via_door", return_value=door_success):
        from vnx_cli.commands.dispatch_agent import vnx_dispatch_agent
        args = Namespace(agent="hello-world", instruction=None, model="sonnet", project_dir=str(tmp_path))
        rc = vnx_dispatch_agent(args)
    return rc


class TestClaudePreflightWarning:
    def test_missing_claude_prints_warning(self, tmp_path, monkeypatch, capsys):
        rc = _run_dispatch(tmp_path, monkeypatch, claude_present=False, door_success=True)

        captured = capsys.readouterr()
        assert "'claude' CLI not found" in captured.err
        assert "vnx doctor" in captured.err
        assert rc == 0

    def test_present_claude_no_warning(self, tmp_path, monkeypatch, capsys):
        rc = _run_dispatch(tmp_path, monkeypatch, claude_present=True, door_success=True)

        captured = capsys.readouterr()
        assert "not found on PATH" not in captured.err
        assert rc == 0


class TestFailedDispatchHint:
    def test_failed_dispatch_prints_actionable_hint_and_nonzero_exit(self, tmp_path, monkeypatch, capsys):
        rc = _run_dispatch(tmp_path, monkeypatch, claude_present=False, door_success=False)

        captured = capsys.readouterr()
        assert rc == 1
        assert "status      : failed" in captured.out
        assert "vnx doctor" in captured.err
        assert "Dispatch failed" in captured.err

    def test_successful_dispatch_has_no_failure_hint(self, tmp_path, monkeypatch, capsys):
        rc = _run_dispatch(tmp_path, monkeypatch, claude_present=True, door_success=True)

        captured = capsys.readouterr()
        assert rc == 0
        assert "status      : done" in captured.out
        assert "Dispatch failed" not in captured.err


# F9: a folder in which no dispatch can start says what to run, before anything is claimed.

def _git(folder: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "protocol.file.allow=always", *args],
        check=True, capture_output=True,
    )


def _repo(folder: Path, *, commit: bool = True, branch: str = "main") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    _git(folder, "init", "-q", "-b", branch)
    if commit:
        _git(folder, "commit", "-q", "--allow-empty", "-m", "first")
    return folder


def _published(tmp_path: Path, branch: str = "main") -> Path:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", branch, str(bare)], check=True)
    work = _repo(tmp_path / "work", branch=branch)
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", branch)
    return work


def _layout(tmp_path: Path, name: str) -> Path:
    if name == "plain folder":
        folder = tmp_path / "plain"
        folder.mkdir()
        return folder
    if name == "no commit":
        return _repo(tmp_path / "empty", commit=False)
    if name == "no origin":
        return _repo(tmp_path / "alone")
    if name == "main branch is master":
        return _published(tmp_path, "master")
    work = _published(tmp_path)
    if name == "worktree":
        _git(work, "worktree", "add", "-q", str(tmp_path / "tree"), "-b", "side")
        return tmp_path / "tree"
    if name == "submodule":
        parent = _repo(tmp_path / "parent")
        _git(parent, "submodule", "add", "-q", str(tmp_path / "remote.git"), "sub")
        return parent / "sub"
    if name == "subfolder":
        (work / "below").mkdir()
        return work / "below"
    if name == "base not fetched yet":
        _git(work, "update-ref", "-d", "refs/remotes/origin/main")
    return work


@pytest.mark.parametrize("name, base, reason", [
    ("plain folder", "origin/main", "no_work_tree"),
    ("no commit", "origin/main", "no_commit"),
    ("no origin", "origin/main", "no_origin"),
    ("no origin", "main", "ok"),
    ("main branch is master", "origin/main", "base_unresolved"),
    ("main branch is master", "origin/master", "ok"),
    ("ready", "origin/main", "ok"),
    ("ready", "no-such-ref", "base_unresolved"),
    ("worktree", "origin/main", "ok"),
    ("submodule", "origin/main", "ok"),
    ("subfolder", "origin/main", "ok"),
    ("base not fetched yet", "origin/main", "ok"),
])
def test_check_stays_on_the_side_of_the_door(tmp_path, name, base, reason):
    import dispatch_cli
    import dispatch_start
    from vnx_cli import git_readiness

    folder = _layout(tmp_path, name)
    assert git_readiness.check_git(folder, base).reason == reason
    with patch("dispatch_worktree_isolation.resolve_consumer_project_root", return_value=folder):
        if reason == "ok":
            dispatch_cli._resolve_start_base_sha(Namespace(base_ref=base))
        else:
            with pytest.raises(dispatch_start.StartRefused, match="base_ref_unresolved"):
                dispatch_cli._resolve_start_base_sha(Namespace(base_ref=base))


def _cli_dispatch(tmp_path: Path, monkeypatch, folder: Path, *flags: str):
    """``vnx dispatch-agent`` through the real parser; only the door itself is patched."""
    home = tmp_path / "home"
    home.mkdir()
    _make_agent(tmp_path / "engine")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VNX_PROJECT_ROOT", str(folder))
    monkeypatch.setattr(sys, "argv", ["vnx", "dispatch-agent", "--agent", "hello-world",
                                      "--project-dir", str(folder), "--dispatch-id",
                                      "20260101-000000-f9", *flags])
    from vnx_cli import _engine
    from vnx_cli.main import main
    _engine.ensure_engine_on_path()
    with patch.object(_engine, "engine_root", return_value=tmp_path / "engine"), \
         patch.object(_engine, "ensure_engine_on_path"), \
         patch("dispatch_bridge.deliver_via_door", return_value=True) as door, \
         pytest.raises(SystemExit) as stop:
        main()
    return stop.value.code, door.called, home


@pytest.mark.parametrize("name, flags, expected", [
    ("plain folder", (), ["git init -b main", "git commit -m", "git remote add origin <url", "git push -u origin"]),
    ("no commit", (), ["has no commit", "git commit -m", "git remote add origin", "git push -u origin"]),
    ("no origin", (), ["no remote 'origin'", "git remote add origin", "git push -u origin HEAD:main"]),
    ("no origin", ("--work-ref", "no-such-branch"), ["origin/no-such-branch", "git remote add origin"]),
    ("main branch is master", (), ["'origin/main' does not resolve", "git push", "git fetch origin main"]),
    ("no origin", ("--base-ref", "origin/develop"), ["git push -u origin HEAD:develop"]),
])
def test_refusal_names_the_commands_and_writes_nothing(tmp_path, monkeypatch, capsys, name, flags, expected):
    folder = _layout(tmp_path, name)
    before = sorted(folder.rglob("*"))

    rc, door_called, home = _cli_dispatch(tmp_path, monkeypatch, folder, *flags)

    err = capsys.readouterr().err
    assert rc == 1 and not door_called
    assert all(part in err for part in expected), err
    assert not any("git add" in line and "git push" in line for line in err.splitlines()), err
    if "  git add -A\n" in err:
        assert -1 < err.find(".gitignore") < err.find("  git add -A\n") and "private repository" in err, err
    assert sorted(folder.rglob("*")) == before and not (folder / ".vnx-data").exists()
    assert not list(home.iterdir()), "a refusal left a claim or a bundle"


@pytest.mark.parametrize("name, flags", [
    ("ready", ()),
    ("no origin", ("--base-ref", "main")),
    ("no origin", ("--work-ref", "main")),
    ("no origin", ("--pr-id", "12")),
])
def test_dispatch_that_needs_no_new_setup_reaches_the_door(tmp_path, monkeypatch, name, flags):
    rc, door_called, _home = _cli_dispatch(tmp_path, monkeypatch, _layout(tmp_path, name), *flags)

    assert rc == 0 and door_called


def test_git_that_does_not_answer_is_unmeasured_and_blocks_nothing(tmp_path, monkeypatch):
    from vnx_cli import git_readiness

    folder = _layout(tmp_path, "plain folder")
    with patch.object(git_readiness.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 5)):
        assert git_readiness.check_git(folder, "origin/main").reason == "unmeasured"
    # Only the check's own git calls go silent: the CLI still resolves its root and reaches the check.
    with patch.object(git_readiness, "_git", return_value=None):
        rc, door_called, _home = _cli_dispatch(tmp_path, monkeypatch, folder)

    assert rc == 0 and door_called


def test_a_git_failure_other_than_no_repository_is_unmeasured(tmp_path):
    from vnx_cli import git_readiness

    (tmp_path / ".git").write_text("not a gitdir line\n")

    assert git_readiness.check_git(tmp_path, "origin/main").reason == "unmeasured"


def test_a_remote_that_does_not_answer_is_unmeasured(tmp_path):
    from vnx_cli import git_readiness

    work = _repo(tmp_path / "work")
    _git(work, "remote", "add", "origin", str(tmp_path / "gone.git"))

    assert git_readiness.check_git(work, "origin/main").reason == "unmeasured"
