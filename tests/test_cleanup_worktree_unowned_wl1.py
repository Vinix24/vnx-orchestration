"""WL-1 part 2: a tree without a dispatch id goes only on proof that it is old and unused.
The nightly run no longer hands such a tree over (it is not owned), so ``sweep`` does.
Real git repos, a real lsof and a real child process; only GitHub and failure modes are patched."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import worktree_removal_guard as guard  # noqa: E402
from test_cleanup_reviewed_worktrees import crw, fx, git, stub_prs  # noqa: E402, F401
from worktree_inventory import inventory  # noqa: E402


def tree(fx, monkeypatch, name="localtest-x", branch="localtest-x", days=10, root=None):
    monkeypatch.delenv("VNX_WORKTREE_UNOWNED_MIN_AGE_DAYS", raising=False)
    stub_prs(monkeypatch, [])
    path = (root or fx.repo / ".vnx-data" / "worktrees") / name
    git(fx.repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
    then = time.time() - days * 86400 - 60
    os.utime(path / ".git", (then, then))
    return path


def sweep(fx, path):
    """One round of the sweep over the tree at *path*, as measured by the inventory."""
    [e] = [e for e in inventory(fx.repo) if e.path == path.resolve()]
    wt = crw.Candidate(path=e.path, dispatch_dir_id=None, branch=e.branch, head_sha=e.head,
                       lock_reason=e.lock_reason, kind=e.kind)
    return crw._sweep_candidate(fx.repo, wt, "o/r", {}, apply=True)


def kept(fx, path, reason, detail=""):
    entry = sweep(fx, path)
    assert entry["safe_to_release"] and not entry["released"] and path.exists(), entry
    assert entry["guard_reason"] == reason and detail in entry["guard_detail"], entry


def child_in(path):
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], cwd=path)


def test_an_old_unused_tree_is_released(fx, monkeypatch):
    path = tree(fx, monkeypatch)
    entry = sweep(fx, path)
    assert entry["kind"] == "other" and entry["released"] and not path.exists(), entry


@pytest.mark.parametrize("case, reason, detail", [
    ("young", "too_young", "1 day(s) old"),
    ("no-age", "age_unmeasurable", "is not measurable"),
    ("bad-setting", "age_unmeasurable", "not a whole number"),
])
def test_without_proof_of_age_the_tree_stays(fx, monkeypatch, case, reason, detail):
    path = tree(fx, monkeypatch, days=1 if case == "young" else 10)
    if case == "no-age":
        monkeypatch.setattr("worktree_inventory.age_days", lambda wt: None)
    elif case == "bad-setting":
        monkeypatch.setenv("VNX_WORKTREE_UNOWNED_MIN_AGE_DAYS", "three")
    kept(fx, path, reason, detail)


def test_a_process_with_its_working_directory_inside_keeps_the_tree(fx, monkeypatch):
    path = tree(fx, monkeypatch)
    child = child_in(path)
    try:
        kept(fx, path, "liveness_alive", str(child.pid))
    finally:
        child.kill()
        child.wait()


def test_a_process_that_enters_before_the_repository_lock_keeps_the_tree(fx, monkeypatch):
    path, children, real = tree(fx, monkeypatch), [], guard._worktree_lock

    def late(root):
        children.append(child_in(path))
        return real(root)

    monkeypatch.setattr(guard, "_worktree_lock", late)
    try:
        kept(fx, path, "liveness_alive", "use the tree")
        assert len(children) == 1, "the first check passed and the one under the lock refused"
    finally:
        for child in children:
            child.kill()
            child.wait()


@pytest.mark.parametrize("answer, detail", [
    (FileNotFoundError("lsof"), "FileNotFoundError"),
    (subprocess.TimeoutExpired("lsof", 120), "TimeoutExpired"),
    ((1, "lsof: WARNING: can't stat\n"), "can't stat"),
    ((0, ""), "lsof exit 0"),
    ((2, ""), "lsof exit 2"),
    ((-9, ""), "lsof exit -9"),
])
def test_an_lsof_that_does_not_say_nothing_found_keeps_the_tree(fx, monkeypatch, answer, detail):
    path, real = tree(fx, monkeypatch), subprocess.run

    def run(cmd, *args, **kwargs):
        if cmd[0] != "lsof":
            return real(cmd, *args, **kwargs)
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(cmd, answer[0], "", answer[1])

    monkeypatch.setattr(subprocess, "run", run)
    kept(fx, path, "liveness_unknown", detail)


@pytest.mark.parametrize("kind", ["pool", "bench"])
def test_a_pool_or_bench_tree_keeps_its_old_answer(fx, monkeypatch, kind):
    root = fx.tmp.resolve() / "bench" if kind == "bench" else None
    if root:
        monkeypatch.setenv("VNX_BENCH_WORKTREE_ROOT", str(root))
    path = tree(fx, monkeypatch, name=f"{kind}-x", root=root)
    kept(fx, path, "slot_unavailable", "no dispatch_id for the occupancy slot")


def test_an_unreadable_branch_keeps_the_tree(fx, monkeypatch):
    path, real = tree(fx, monkeypatch), guard._git
    monkeypatch.setattr(guard, "_git", lambda cwd, args: (False, "boom")
                        if "--abbrev-ref" in args else real(cwd, args))
    kept(fx, path, "git_unmeasurable", "branch: boom")


def test_a_dispatch_branch_under_another_name_uses_its_slot(fx, monkeypatch):
    path = tree(fx, monkeypatch, branch="dispatch/y1")
    crw_dwi = sys.modules["dispatch_worktree_isolation"]
    crw_dwi._write_claim_atomic("y1", worktree_path=path, project_root=fx.repo)
    crw_dwi._acquire_occupancy("y1", path, fx.repo)
    try:
        kept(fx, path, "occupied", "'y1'")
    finally:
        crw_dwi._release_occupancy(path)
