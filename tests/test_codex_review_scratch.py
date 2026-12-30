"""ADR-104: the codex review seat runs the PR's tests inside a per-run scratch boundary."""
from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(VNX_ROOT / "scripts"), str(VNX_ROOT / "scripts" / "lib")]

import codex_review_argv as cra
import gate_runner
from gate_runner import GateRunner

_REAL_SCRATCH_PARENT = cra.default_scratch_parent  # conftest replaces it for every test


@pytest.fixture
def scratch_parent(tmp_path, monkeypatch):
    parent = tmp_path / "scratch-parent"
    monkeypatch.setattr(gate_runner, "default_scratch_parent", lambda project_id: parent)
    return parent


def _proc(returncode=0):
    fakes = {"poll.return_value": returncode, "stdout.fileno.return_value": 10, "stderr.fileno.return_value": 11}
    return mock.Mock(returncode=returncode, pid=4624242, **fakes)


def _run(tmp_path, *, returncode=0, io_status="done", popen_side_effect=None, leave=lambda scratch: None):
    """One codex_gate spawn with Popen faked; returns (popen mock, seen scratch, result)."""
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports", project_root=tmp_path / "main")
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    seen = {}

    def _spawn(cmd, **kw):
        seen["cmd"], seen["env"], seen["cwd"] = cmd, kw["env"], kw["cwd"]
        seen["existed"] = Path(kw["env"]["TMPDIR"]).is_dir()
        leave(Path(kw["env"]["TMPDIR"]))
        if popen_side_effect:
            raise popen_side_effect
        return _proc(returncode)

    with mock.patch("gate_runner.subprocess.Popen", side_effect=_spawn) as popen, \
            mock.patch.object(GateRunner, "_subprocess_io_loop", return_value=(io_status, 1.0, [b""], [b""], 0)), \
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
    assert (seen["env"]["PYTHONDONTWRITEBYTECODE"], seen["env"]["VNX_REVIEW_PYTHON"]) == ("1", sys.executable)


@pytest.mark.parametrize("kwargs", [{}, {"returncode": 2}, {"io_status": "timeout"}, {"popen_side_effect": OSError("x")}])
def test_scratch_is_gone_after_every_outcome(tmp_path, scratch_parent, kwargs):
    _, seen, result, _ = _run(tmp_path, **kwargs)
    assert seen["existed"]
    assert list(scratch_parent.iterdir()) == []
    if kwargs.get("io_status") == "timeout":
        assert result["reason"] == "timeout"


@pytest.mark.parametrize("healable", [True, False])
def test_read_only_leftover_never_replaces_the_result(tmp_path, scratch_parent, monkeypatch, caplog, healable):
    locked = []
    def _leave(scratch):
        locked.append(scratch / "locked")
        locked[0].mkdir()
        (locked[0] / "file").write_text("x")
        locked[0].chmod(0o500)

    if not healable:
        monkeypatch.setattr(cra, "_make_dirs_writable", lambda root: None, raising=False)
    try:
        _, seen, result, _ = _run(tmp_path, returncode=2, leave=_leave)
        _, _, clean, _ = _run(tmp_path, returncode=2)
        assert {**result, "duration_seconds": 0} == {**clean, "duration_seconds": 0}
        scratch = seen["env"]["TMPDIR"]
        assert Path(scratch).exists() is not healable
        assert caplog.text.count(f"scratch_left: {scratch}") == (0 if healable else 1)
    finally:
        if locked and locked[0].exists():
            locked[0].chmod(0o700)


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
    (root,) = [a for a in cra.codex_review_argv_prefix(odd, cwd=None) if "writable_roots" in a]
    assert json.loads(root.partition("=")[2]) == [str(odd)]


@pytest.mark.parametrize("kind", ["relative", "missing", "symlink"])
def test_prefix_refuses_an_unusable_scratch(tmp_path, kind):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    path = {"relative": Path("rel/dir"), "missing": tmp_path / "gone", "symlink": tmp_path / "link"}[kind]
    with pytest.raises(ValueError):
        cra.codex_review_argv_prefix(path, cwd=None)


def test_make_scratch_is_fresh_and_private(tmp_path):
    a = cra.make_review_scratch(tmp_path / "p")
    b = cra.make_review_scratch(tmp_path / "p")
    assert a != b and (a.stat().st_mode & 0o777) == 0o700


@pytest.fixture(params=[False, True], ids=["native", "forced_unsupported"])
def nofollow_chmod(request, monkeypatch):
    """The code's own platform check; the forced case runs the Linux branch everywhere."""
    if request.param:
        monkeypatch.setattr(cra.os, "supports_follow_symlinks", set())
    return cra._has_nofollow_chmod()


@pytest.mark.parametrize("swap_at, mode", [(None, 0o500), ("before_open", 0o500), ("before_chmod", 0o000)])
def test_permission_repair_never_changes_a_symlink_target(tmp_path, monkeypatch, nofollow_chmod, swap_at, mode):
    outside, scratch = tmp_path / "outside", tmp_path / "scratch"
    outside.mkdir()
    outside.chmod(0o500)
    victim = scratch / "locked"
    victim.mkdir(parents=True)
    victim.chmod(mode)
    (scratch / "link").symlink_to(outside)
    real_open, swapped = os.open, []

    def swap():
        victim.rmdir()
        victim.symlink_to(outside)
        swapped.append(True)

    def racing_open(path, flags, *args, **kwargs):
        if path != "locked" or swapped:
            return real_open(path, flags, *args, **kwargs)
        if swap_at == "before_open":
            swap()
        try:
            return real_open(path, flags, *args, **kwargs)
        except PermissionError:
            swap()  # the open was refused; the name is a symlink by the time of the chmod
            raise

    if swap_at:
        monkeypatch.setattr(cra.os, "open", racing_open)
    try:
        refused = swap_at == "before_chmod" and not nofollow_chmod
        with pytest.raises(PermissionError) if refused else contextlib.nullcontext():
            cra._make_dirs_writable(scratch)
        assert bool(swapped) == bool(swap_at)
        assert outside.stat().st_mode & 0o777 == 0o500
        if not swap_at:
            assert victim.stat().st_mode & 0o777 == 0o700
    finally:
        outside.chmod(0o700)


@pytest.mark.parametrize("mode", [0o000, 0o100, 0o200, 0o300])
def test_scratch_with_an_unreadable_directory_is_removed(tmp_path, scratch_parent, caplog, nofollow_chmod, mode):
    locked = []

    def _leave(scratch):
        locked.append(scratch / "locked")
        locked[0].mkdir()
        (locked[0] / "file").write_text("x")
        locked[0].chmod(mode)

    try:
        _, seen, result, _ = _run(tmp_path, returncode=2, leave=_leave)
        _, _, clean, _ = _run(tmp_path, returncode=2)
        assert {**result, "duration_seconds": 0} == {**clean, "duration_seconds": 0}
        scratch = seen["env"]["TMPDIR"]
        assert Path(scratch).exists() is not nofollow_chmod
        assert caplog.text.count(f"scratch_left: {scratch}") == (0 if nofollow_chmod else 1)
    finally:
        if locked and locked[0].exists():
            locked[0].chmod(0o700)


def test_unreadable_tmp_configuration_is_a_recorded_failure(tmp_path, monkeypatch):
    import gate_recorder
    import worktree_location

    def unreadable(*args, **kwargs):
        raise OSError("config unreadable")

    monkeypatch.setattr(worktree_location.config_runtime, "get", unreadable)
    monkeypatch.setattr(gate_runner, "default_scratch_parent", _REAL_SCRATCH_PARENT)
    runner = GateRunner(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports", project_root=tmp_path / "main")
    with mock.patch("gate_runner.subprocess.Popen") as popen:
        result = runner._run_in_review_scratch(
            gate="codex_gate", binary="codex", prompt="p", timeout=5, stall_threshold=5,
            request_payload={}, cwd=tmp_path / "worktree")
    popen.assert_not_called()
    assert (result["status"], result["reason"]) == ("failed", "review_scratch_location_unresolved")
    assert "config unreadable" in result["reason_detail"] and result["spawn_refused"]
    assert result["reason"] in gate_recorder.EXECUTION_FAILURE_REASONS
