"""SV-3b: each worktree cleaner deletes only inside a discovery root, only what git lists, never
through a symlink; with ``VNX_WORKTREE_ROOT`` unset it still cleans the default root."""
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT / "scripts", REPO_ROOT / "scripts" / "lib"):
    sys.path.insert(0, str(_p))

import cleanup_reviewed_worktrees as crw
import dispatch_worktree_isolation as dwi
import orphan_sweep as osweep
import worktree_release

PROJECT = "svproj"
KEY = "VNX_WORKTREE_ROOT"


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture()
def proj(tmp_path, monkeypatch):
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(bare), str(repo))
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "maintenance.auto", "false")
    (repo / ".vnx-project-id").write_text(PROJECT + "\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".vnx-data/\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "-u", "origin", "main")
    (vol := tmp_path / "vol").joinpath(PROJECT).mkdir(parents=True)
    for name in ("VNX_BENCH_WORKTREE_ROOT", "VNX_PROJECT_ID", "VNX_CURRENT_DISPATCH_ID", "VNX_DISPATCH_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(KEY, f"{vol}/{{project}}")
    return {"repo": repo, "root": vol / PROJECT, "tmp": tmp_path, "mp": monkeypatch}


def _worktree(repo: Path, path: Path, wid: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", f"dispatch/{wid}", str(path), "origin/main")
    return path


def _run_orphan_sweep(proj, path: Path):
    store = proj["tmp"] / "store"
    (store / "state").mkdir(parents=True, exist_ok=True)
    return osweep.sweep(project_id=PROJECT, repo_root=proj["repo"], data_dir=store)


def _lock(proj, path: Path) -> str:
    subprocess.run(["git", "-C", str(proj["repo"]), "worktree", "lock", "--reason", "vnx preserve",
                    str(path.resolve())], capture_output=True)
    return "vnx preserve"


def _run_cleanup(proj, path: Path) -> None:
    head = _git(proj["repo"], "rev-parse", "HEAD")
    wid = path.name[len("dispatch-"):]
    cand = crw.Candidate(path=path, dispatch_dir_id=wid, branch=f"dispatch/{wid}",
                         head_sha=head, lock_reason=_lock(proj, path), kind="dispatch")
    # the claim and unheld slot create_dispatch_worktree leaves: only SV-3b may keep the tree
    dwi._write_claim_atomic(wid, worktree_path=path, project_root=proj["repo"])
    dwi._acquire_occupancy(wid, path, proj["repo"])
    dwi._release_occupancy(path)
    crw.remove_candidate(proj["repo"], cand, expected_head=head, delete_branch=False, dry_run=False)


def _run_release(proj, path: Path) -> None:
    _lock(proj, path)
    worktree_release.release_locked_worktrees(repo_root=proj["repo"], dry_run=False)


CLEANERS = {"orphan_sweep": _run_orphan_sweep, "cleanup_reviewed_worktrees": _run_cleanup,
            "worktree_release": _run_release}


@pytest.mark.parametrize("cleaner", sorted(CLEANERS))
def test_clean_worktree_under_the_new_root_is_removed(proj, cleaner):
    wt = _worktree(proj["repo"], proj["root"] / "dispatch-done1", "done1")
    CLEANERS[cleaner](proj, wt)
    assert not wt.exists()
    assert str(wt.resolve()) not in _git(proj["repo"], "worktree", "list", "--porcelain")


@pytest.mark.parametrize("cleaner", sorted(CLEANERS))
def test_directory_git_does_not_list_is_kept(proj, cleaner):
    stray = proj["root"] / "dispatch-stray1"
    stray.mkdir()
    (stray / "keep.txt").write_text("not a worktree\n", encoding="utf-8")
    CLEANERS[cleaner](proj, stray)
    assert (stray / "keep.txt").read_text(encoding="utf-8") == "not a worktree\n"


@pytest.mark.parametrize("cleaner", sorted(CLEANERS))
def test_symlink_inside_the_root_pointing_outside_is_kept(proj, cleaner):
    target = _worktree(proj["repo"], proj["tmp"] / "outside" / "dispatch-link1", "link1")
    link = proj["root"] / "dispatch-link1"
    link.symlink_to(target, target_is_directory=True)
    CLEANERS[cleaner](proj, link)
    assert link.is_symlink()
    assert (target / ".gitignore").is_file()


@pytest.mark.parametrize("cleaner", sorted(CLEANERS))
def test_key_unset_removes_under_the_default_root(proj, cleaner):
    proj["mp"].delenv(KEY, raising=False)
    wt = _worktree(proj["repo"], proj["repo"] / ".vnx-data" / "worktrees" / "dispatch-old1", "old1")
    CLEANERS[cleaner](proj, wt)
    assert not wt.exists()


def test_release_keeps_a_locked_worktree_outside_every_root(proj):
    wt = _worktree(proj["repo"], proj["tmp"] / "elsewhere" / "dispatch-far1", "far1")
    _git(proj["repo"], "worktree", "lock", str(wt))
    report = worktree_release.release_locked_worktrees(repo_root=proj["repo"], dry_run=False)
    assert wt.is_dir()
    assert [e.error.split(":")[1].strip() for e in report.entries] == ["worktree_outside_discovery_roots"]


def test_delete_refusal_refuses_when_git_cannot_list(proj, monkeypatch):
    import worktree_discovery

    wt = _worktree(proj["repo"], proj["root"] / "dispatch-git1", "git1")

    monkeypatch.setattr(worktree_discovery, "git_listed_worktrees",
                        lambda _root: (_ for _ in ()).throw(OSError("git worktree list exit 128")))
    assert worktree_discovery.delete_refusal(wt, proj["repo"]).startswith("git_worktree_list_unreadable:")


def test_orphan_sweep_records_unresolvable_roots_and_reaps_nothing(proj, tmp_path):
    wt = _worktree(proj["repo"], proj["root"] / "dispatch-vol1", "vol1")
    proj["mp"].setenv(KEY, f"{tmp_path / 'unmounted'}/{{project}}")
    res = _run_orphan_sweep(proj, wt)
    assert wt.is_dir()
    assert any(e.get("kind") == "worktree_location" for e in res.errors)
