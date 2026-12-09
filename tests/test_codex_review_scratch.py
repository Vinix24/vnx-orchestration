"""ADR-104: the codex review seat runs the PR's tests inside a per-run scratch boundary."""
from __future__ import annotations

import json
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
        seen["cmd"], seen["env"], seen["cwd"] = cmd, kw["env"], kw["cwd"]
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
    scratch = Path(seen["env"]["TMPDIR"])
    assert scratch.parent == scratch_parent.resolve() and seen["existed"]
    roots = [a for a in cmd if a.startswith("sandbox_workspace_write.writable_roots=")]
    assert [json.loads(a.partition("=")[2]) for a in roots] == [[str(scratch)]]
    assert "--cd" not in cmd and "--skip-git-repo-check" not in cmd
    assert seen["cwd"] == str(worktree)
    assert "sandbox_workspace_write.network_access=false" in cmd
    assert "sandbox_workspace_write.exclude_slash_tmp=true" in cmd
    assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in cmd
    assert seen["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert seen["env"]["VNX_REVIEW_PYTHON"] == sys.executable


@pytest.mark.parametrize("kwargs", [{}, {"returncode": 2}, {"io_status": "timeout"}, {"popen_side_effect": OSError("x")}])
def test_scratch_is_gone_after_every_outcome(tmp_path, scratch_parent, kwargs):
    _, seen, result, _ = _run(tmp_path, **kwargs)
    assert seen["existed"]
    assert list(scratch_parent.iterdir()) == []
    if kwargs.get("io_status") == "timeout":
        assert result["reason"] == "timeout"


@pytest.mark.parametrize("cwd_name,parent_name", [("w", "w/tmp"), ("w", "main/tmp"), (None, "p"), ("main", "p")])
def test_unsafe_scratch_or_cwd_is_refused_and_nothing_spawns(tmp_path, monkeypatch, cwd_name, parent_name):
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports", project_root=tmp_path / "main")
    monkeypatch.setattr(gate_runner, "default_scratch_parent", lambda project_id: tmp_path / parent_name)
    with mock.patch("gate_runner.subprocess.Popen") as popen:
        result = runner._run_in_review_scratch(
            gate="codex_gate", binary="codex", prompt="p", timeout=5, stall_threshold=5,
            request_payload={}, cwd=tmp_path / cwd_name if cwd_name else None)
    popen.assert_not_called()
    assert result["status"] == "failed" and result["spawn_refused"] == "subprocess_error"


def test_writable_root_is_one_quoted_argv_element(tmp_path):
    odd = tmp_path / 'a "b\\ c'
    odd.mkdir()
    argv = cra.codex_review_argv_prefix(odd)
    (root,) = [a for a in argv if "writable_roots" in a]
    assert json.loads(root.partition("=")[2]) == [str(odd)]


@pytest.mark.parametrize("kind", ["relative", "missing", "symlink"])
def test_prefix_refuses_an_unusable_scratch(tmp_path, kind):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    path = {"relative": Path("rel/dir"), "missing": tmp_path / "gone", "symlink": tmp_path / "link"}[kind]
    with pytest.raises(ValueError):
        cra.codex_review_argv_prefix(path)


def test_make_scratch_is_fresh_and_private(tmp_path):
    a = cra.make_review_scratch(tmp_path / "p")
    b = cra.make_review_scratch(tmp_path / "p")
    assert a != b and (a.stat().st_mode & 0o777) == 0o700
