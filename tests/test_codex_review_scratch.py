"""ADR-104: the codex review seat runs the PR's tests inside a per-run scratch boundary."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(VNX_ROOT / "scripts"), str(VNX_ROOT / "scripts" / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import codex_review_argv as cra
import gate_runner
from gate_runner import GateRunner


@pytest.fixture
def scratch_parent(tmp_path, monkeypatch):
    parent = tmp_path / "scratch-parent"
    monkeypatch.setattr(gate_runner, "default_scratch_parent", lambda project_id: parent)
    return parent


def _proc(returncode=0):
    proc = mock.Mock()
    proc.stdin, proc.stdout, proc.stderr = mock.Mock(), mock.Mock(), mock.Mock()
    proc.stdout.fileno.return_value, proc.stderr.fileno.return_value = 10, 11
    proc.poll.return_value = returncode
    proc.returncode = returncode
    proc.pid = 424242
    return proc


def _run(tmp_path, *, returncode=0, io_status="done", popen_side_effect=None):
    """One codex_gate spawn with Popen faked; returns (popen mock, seen scratch, result)."""
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports", project_root=tmp_path / "main")
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    seen = {}

    def _spawn(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        seen["existed"] = Path(kw["env"]["TMPDIR"]).is_dir()
        if popen_side_effect:
            raise popen_side_effect
        return _proc(returncode)

    io = (io_status, 1.0, [b""], [b""], 0)
    with mock.patch("gate_runner.subprocess.Popen", side_effect=_spawn) as popen, \
            mock.patch.object(GateRunner, "_subprocess_io_loop", return_value=io), \
            mock.patch.object(gate_runner, "_run_interpreter", return_value=(sys.executable, 3)):
        result = runner._run_in_review_scratch(
            gate="codex_gate", binary="codex", prompt="review", timeout=5, stall_threshold=5,
            request_payload={}, cwd=worktree)
    return popen, seen, result, worktree


def test_spawn_argv_and_env_carry_the_scratch_boundary(tmp_path, scratch_parent):
    _, seen, _, worktree = _run(tmp_path)
    cmd = seen["cmd"]
    assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
    scratch = Path(cmd[cmd.index("--cd") + 1])
    assert scratch.parent == scratch_parent.resolve()
    assert scratch not in (worktree, tmp_path / "main") and seen["existed"]
    assert "--skip-git-repo-check" in cmd  # codex exec refuses a non-git --cd without it
    assert "sandbox_workspace_write.network_access=false" in cmd
    assert "sandbox_workspace_write.exclude_slash_tmp=true" in cmd
    assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in cmd
    assert seen["env"]["TMPDIR"] == str(scratch)
    assert seen["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert seen["env"]["VNX_REVIEW_PYTHON"] == sys.executable


@pytest.mark.parametrize("kwargs", [
    {}, {"returncode": 2}, {"io_status": "timeout"}, {"popen_side_effect": OSError("no binary")},
])
def test_scratch_is_gone_after_every_outcome(tmp_path, scratch_parent, kwargs):
    _, seen, result, _ = _run(tmp_path, **kwargs)
    assert seen["existed"]
    assert list(scratch_parent.iterdir()) == []
    if kwargs.get("io_status") == "timeout":
        assert result["reason"] == "timeout"


def test_scratch_inside_the_worktree_is_refused_and_nothing_spawns(tmp_path, monkeypatch):
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports", project_root=tmp_path / "main")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(gate_runner, "default_scratch_parent", lambda project_id: worktree / "tmp")
    with mock.patch("gate_runner.subprocess.Popen") as popen:
        result = runner._run_in_review_scratch(
            gate="codex_gate", binary="codex", prompt="p", timeout=5, stall_threshold=5,
            request_payload={}, cwd=worktree)
    popen.assert_not_called()
    assert result["status"] == "failed" and result["spawn_refused"] == "subprocess_error"


def test_prefix_without_scratch_is_read_only():
    assert "--skip-git-repo-check" not in cra.codex_review_argv_prefix()
    assert cra.codex_review_argv_prefix() == ["codex", "exec", "--json", "--sandbox", "read-only"]


@pytest.mark.parametrize("kind", ["relative", "missing", "symlink"])
def test_prefix_refuses_an_unusable_scratch(tmp_path, kind):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    path = {"relative": Path("rel/dir"), "missing": tmp_path / "gone", "symlink": tmp_path / "link"}[kind]
    with pytest.raises(ValueError):
        cra.codex_review_argv_prefix(path)


def test_make_scratch_is_fresh_private_and_refuses_forbidden_trees(tmp_path):
    a = cra.make_review_scratch(tmp_path / "p")
    b = cra.make_review_scratch(tmp_path / "p")
    assert a != b and (a.stat().st_mode & 0o777) == 0o700
    with pytest.raises(ValueError):
        cra.make_review_scratch(tmp_path / "checkout" / "tmp", forbidden=[tmp_path / "checkout"])
