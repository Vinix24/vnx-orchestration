"""SV-1c: the three worktree path-name checks go through git (scratch-volume).

A worktree outside ``<repo>/.vnx-data/worktrees`` must be recognised by
``_record_worktree_pgid``, the gate rmtree fallback and
``_repo_root_from_worktree_path``. A path git cannot classify keeps the old
safe answer: never removed, never reported dead. Real git repos and real
processes under ``tmp_path``.
"""
from __future__ import annotations

import signal
import subprocess
from pathlib import Path
from unittest import mock

import pytest

import dispatch_worktree_isolation as dwi
import gate_worktree
import worktree_location
from subprocess_adapter import SubprocessAdapter
from worktree_removal_guard import REASON_LIVENESS_ALIVE, liveness_refusal


def _git(args, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, timeout=30)


def _init(path: Path) -> Path:
    path.mkdir()
    _git(["init", "-q", "-b", "main"], path)
    _git(["-c", "user.email=t@example.invalid", "-c", "user.name=t",
          "commit", "-q", "--allow-empty", "-m", "seed"], path)
    return path.resolve()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _init(tmp_path / "repo")


def _outside_worktree(repo: Path, tmp_path: Path, name: str) -> Path:
    wt = tmp_path / "elsewhere" / name
    _git(["worktree", "add", "-q", "--detach", str(wt)], repo)
    return wt.resolve()


@pytest.fixture
def live_worker(monkeypatch):
    # ``ps -g`` is refused in the worker sandbox; a new session's only member is its leader.
    import dispatch_process_registry
    monkeypatch.setattr(dispatch_process_registry, "_snapshot_group_members", lambda pgid: [pgid])
    procs = []

    def spawn(cwd: Path):
        proc = subprocess.Popen(["sleep", "60"], cwd=str(cwd), start_new_session=True)
        procs.append(proc)
        return proc

    yield spawn
    for proc in procs:
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)


def _cfg(values=None, error=None):
    def fake_get(key, *, strict=False):
        if error:
            raise ValueError(error)
        return (values or {}).get(key)
    return mock.patch.object(worktree_location.config_runtime, "get", side_effect=fake_get)


# --- _record_worktree_pgid -------------------------------------------------

def test_live_worker_outside_the_repo_is_alive(repo, tmp_path, live_worker):
    wt = _outside_worktree(repo, tmp_path, "dispatch-sv1c-out")
    proc = live_worker(wt)
    SubprocessAdapter._record_worktree_pgid("sv1c-out", wt, proc)
    assert liveness_refusal("sv1c-out", repo)[0] == REASON_LIVENESS_ALIVE


def test_unclassifiable_in_repo_layout_keeps_old_answer(repo, live_worker):
    # A plain directory at the repo-default layout: git does not see a linked worktree.
    wt = repo / ".vnx-data" / "worktrees" / "dispatch-sv1c-plain"
    wt.mkdir(parents=True)
    proc = live_worker(wt)
    SubprocessAdapter._record_worktree_pgid("sv1c-plain", wt, proc)
    assert liveness_refusal("sv1c-plain", repo)[0] == REASON_LIVENESS_ALIVE


def test_unclassifiable_outside_path_records_nothing_and_does_not_raise(repo, tmp_path, live_worker):
    wt = tmp_path / "loose" / "dispatch-sv1c-loose"
    wt.mkdir(parents=True)
    proc = live_worker(wt)
    SubprocessAdapter._record_worktree_pgid("sv1c-loose", wt, proc)
    assert not (repo / ".vnx-data" / "state" / "dispatch_pgids").exists()


# --- _repo_root_from_worktree_path -----------------------------------------

def test_repo_root_of_outside_worktree_comes_from_git(repo, tmp_path):
    wt = _outside_worktree(repo, tmp_path, "dispatch-sv1c-root")
    assert dwi._repo_root_from_worktree_path(wt) == repo


def test_repo_root_of_main_checkout_or_loose_dir_refuses(repo, tmp_path):
    loose = tmp_path / "loose" / "dispatch-x"
    loose.mkdir(parents=True)
    for path in (repo, loose, tmp_path / "missing" / "dispatch-y"):
        with pytest.raises(dwi.WorktreeClaimError, match="cannot derive"):
            dwi._repo_root_from_worktree_path(path)


def test_repo_root_with_git_unreachable_keeps_layout_answer(repo):
    wt = repo / ".vnx-data" / "worktrees" / "dispatch-gone"
    with mock.patch.object(worktree_location.subprocess, "run", side_effect=OSError("no git")):
        assert dwi._repo_root_from_worktree_path(wt) == repo
        assert worktree_location.main_checkout_via_git(repo) is None
    assert worktree_location.main_checkout_via_git(Path(f"{repo}\0x")) is None  # ValueError


# --- gate_worktree rmtree fallback -----------------------------------------

def _gate_dir(root: Path) -> Path:
    gate = root / "gate-codex_gate-1-sv1c"
    gate.mkdir(parents=True)
    (gate / "marker.txt").write_text("scratch\n")
    return gate


def test_rmtree_fallback_removes_gate_dir_under_configured_root(repo, tmp_path):
    root = tmp_path / "scratch" / "wt"
    root.mkdir(parents=True)
    gate = _gate_dir(root)  # unregistered: git worktree remove fails, the fallback runs
    with _cfg({"VNX_WORKTREE_ROOT": str(root)}):
        gate_worktree.remove_gate_worktree(gate, project_root=repo)
    assert not gate.exists()


def test_rmtree_fallback_keeps_tree_when_roots_unresolvable(repo, tmp_path):
    root = tmp_path / "scratch" / "wt"
    gate = _gate_dir(root)
    with _cfg(error="config unreadable"):
        gate_worktree.remove_gate_worktree(gate, project_root=repo)
    assert (gate / "marker.txt").exists()


def test_rmtree_fallback_keeps_tree_outside_discovery_roots(repo, tmp_path):
    gate = _gate_dir(tmp_path / "not-a-root")
    with _cfg():
        gate_worktree.remove_gate_worktree(gate, project_root=repo)
    assert (gate / "marker.txt").exists()


def test_rmtree_fallback_keeps_worktree_of_another_repo(repo, tmp_path):
    other = _init(tmp_path / "other")
    root = tmp_path / "scratch" / "wt"
    root.mkdir(parents=True)
    gate = root / "gate-codex_gate-1-foreign"
    _git(["worktree", "add", "-q", "--detach", str(gate)], other)
    with _cfg({"VNX_WORKTREE_ROOT": str(root)}):
        refusal = gate_worktree._rmtree_fallback_refusal(gate.resolve(), repo)
    assert "another repo" in refusal


# --- SV-1c r2: the fallback deletes only on positive evidence ---------------

_REAL_RUN = subprocess.run


def _classify_fails(mode: str):
    """``git rev-parse --show-toplevel`` raises OSError or exits non-zero; other git runs real."""
    def fake(args, *a, **kw):
        if "--show-toplevel" in args:
            if mode == "oserror":
                raise OSError("no git")
            return subprocess.CompletedProcess(args, 128, "", "fatal: classify failed")
        return _REAL_RUN(args, *a, **kw)
    return mock.patch.object(worktree_location.subprocess, "run", side_effect=fake)


def _gate_with_git_file(root: Path) -> Path:
    gate = _gate_dir(root)
    (gate / ".git").write_text("gitdir: /nonexistent/.git/worktrees/x\n")
    return gate


def test_rmtree_fallback_keeps_foreign_main_checkout(repo, tmp_path):
    root = tmp_path / "scratch" / "wt"
    root.mkdir(parents=True)
    gate = _init(root / "gate-codex_gate-1-foreignmain")
    with _cfg({"VNX_WORKTREE_ROOT": str(root)}):
        assert gate_worktree._rmtree_fallback_refusal(gate, repo)
        gate_worktree.remove_gate_worktree(gate, project_root=repo)
    assert (gate / ".git").is_dir()


@pytest.mark.parametrize("mode", ["oserror", "nonzero"])
def test_rmtree_fallback_keeps_git_file_when_classification_fails(repo, tmp_path, mode):
    root = tmp_path / "scratch" / "wt"
    root.mkdir(parents=True)
    gate = _gate_with_git_file(root)
    with _cfg({"VNX_WORKTREE_ROOT": str(root)}), _classify_fails(mode):
        assert gate_worktree._rmtree_fallback_refusal(gate.resolve(), repo)
        gate_worktree.remove_gate_worktree(gate, project_root=repo)
    assert (gate / ".git").is_file() and (gate / "marker.txt").exists()


def test_rmtree_fallback_keeps_git_file_when_classification_raises(repo, tmp_path):
    root = tmp_path / "scratch" / "wt"
    root.mkdir(parents=True)
    gate = _gate_with_git_file(root)
    boom = mock.patch.object(worktree_location, "main_checkout_via_git",
                             side_effect=RuntimeError("unexpected"))
    with _cfg({"VNX_WORKTREE_ROOT": str(root)}), boom:
        assert "unexpected" in gate_worktree._rmtree_fallback_refusal(gate.resolve(), repo)
        gate_worktree.remove_gate_worktree(gate, project_root=repo)
    assert (gate / "marker.txt").exists()


def test_rmtree_fallback_removes_own_linked_worktree_git_refuses(repo, tmp_path):
    root = tmp_path / "scratch" / "wt"
    root.mkdir(parents=True)
    gate = root / "gate-codex_gate-1-own"
    _git(["worktree", "add", "-q", "--detach", str(gate)], repo)
    _git(["worktree", "lock", str(gate)], repo)  # a single --force refuses a locked worktree
    with _cfg({"VNX_WORKTREE_ROOT": str(root)}):
        assert gate_worktree._rmtree_fallback_refusal(gate.resolve(), repo) == ""
        gate_worktree.remove_gate_worktree(gate, project_root=repo)
    assert not gate.exists()
