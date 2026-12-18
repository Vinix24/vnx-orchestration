"""WL-2 (OI-3426): an internal symlink is unlinked before the removal; its target is never touched.
Real git repos; only the GitHub calls and the repo slug are stubbed."""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import worktree_removal_guard as guard  # noqa: E402
from test_cleanup_reviewed_worktrees import fx, git, run_main  # noqa: E402, F401
from test_cleanup_worktree_lifecycle_wl1 import MERGED, stub  # noqa: E402

LINK = "frontend/node_modules"


def listing(root: Path) -> dict[str, tuple[int, str]]:
    return {str(p.relative_to(root)): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir")
            for p in sorted(root.rglob("*"))}


def tree(fx, monkeypatch, target: Path | None = None, rel: str = LINK):
    """A merged tree holding one untracked link to *target* (default: a directory in the main checkout)."""
    if target is None:
        target = fx.repo / "frontend" / "node_modules"
        (target / "pkg").mkdir(parents=True)
        (target / "pkg" / "index.js").write_text("module.exports = 1\n")
        (target / "top.txt").write_text("top\n")
    wt = fx.worktree("x")
    stub(monkeypatch, [MERGED])
    link = wt.path / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, link)
    return wt, link, target


def in_the_window(monkeypatch, change):
    """Run *change* after the evaluation, while the guard waits for the repository lock."""
    real = guard._worktree_lock
    monkeypatch.setattr(guard, "_worktree_lock", lambda root: (change(), real(root))[1])


def test_a_tree_with_only_an_internal_link_is_released_and_the_target_is_untouched(fx, monkeypatch):
    wt, _link, target = tree(fx, monkeypatch)
    before = listing(target)
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is True and not wt.path.exists(), entry
    assert entry["removed_links"] == {LINK: str(target)}
    assert listing(target) == before and len(before) == 3


def test_a_lane_file_next_to_the_link_is_archived_and_the_link_is_not(fx, monkeypatch):
    wt, _link, target = tree(fx, monkeypatch)
    (wt.path / ".vnx/report").mkdir(parents=True)
    (wt.path / ".vnx/report/x.md").write_bytes(b"report\n")
    before = listing(target)
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is True and not wt.path.exists(), entry
    archive = Path.home() / ".vnx-data/alpha/salvage/lane-files" / wt.path.name
    assert [str(p.relative_to(archive)) for p in archive.rglob("*") if not p.is_dir()] == [".vnx/report/x.md"]
    assert listing(target) == before


def test_a_link_to_a_file_is_handled_the_same_way(fx, monkeypatch):
    target = fx.repo / "local.env"
    target.write_text("A=1\n")
    wt, _link, _ = tree(fx, monkeypatch, target, "local.env")
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is True and not wt.path.exists(), entry
    assert entry["removed_links"] == {"local.env": str(target)} and target.read_text() == "A=1\n"


@pytest.mark.parametrize("case", ["outside", "beside-a-real-file"])
def test_an_outside_link_or_a_real_file_keeps_the_tree(fx, monkeypatch, tmp_path, case):
    target = None
    if case == "outside":
        (target := tmp_path / "elsewhere").mkdir()
    wt, link, target = tree(fx, monkeypatch, target)
    if case != "outside":
        (wt.path / "notes.txt").write_text("work\n")
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is False and "niet schoon" in entry["reason"], entry
    assert link.is_symlink() and target.is_dir() and "removed_links" not in entry


@pytest.mark.parametrize("case", ["real-directory", "other-text", "new-link"])
def test_a_link_that_changes_after_the_evaluation_keeps_the_tree(fx, monkeypatch, case):
    wt, link, target = tree(fx, monkeypatch)

    def change():
        if case == "new-link":
            os.symlink(target, wt.path / "second")
            return
        link.unlink()
        if case == "other-text":
            os.symlink(fx.repo, link)
        else:
            link.mkdir()
            (link / "work.txt").write_text("work\n")

    in_the_window(monkeypatch, change)
    before = listing(target)
    entry = run_main(fx)["candidates"][0]
    assert entry["released"] is False and entry["guard_reason"] == "dirty", entry
    assert listing(target) == before and wt.path.exists()
    if case == "real-directory":
        assert not link.is_symlink() and (link / "work.txt").read_text() == "work\n"
    else:
        assert os.readlink(link) == str(fx.repo if case == "other-text" else target)


def test_a_link_that_changes_right_before_the_unlink_is_not_removed(fx, monkeypatch):
    wt, link, target = tree(fx, monkeypatch)
    real = guard._remove_under_lock

    def swapped(w, r, before_remove, lane):
        def hook(label):
            before_remove(label)
            shutil.move(link, wt.path.parent / "moved-aside")
            os.symlink(fx.repo, link)
        return real(w, r, hook, lane)

    monkeypatch.setattr(guard, "_remove_under_lock", swapped)
    entry = run_main(fx)["candidates"][0]
    assert entry["guard_reason"] == "remove_failed" and "changed after the evaluation" in entry["guard_detail"], entry
    assert os.readlink(link) == str(fx.repo)


def test_a_failed_removal_puts_the_link_back(fx, monkeypatch):
    wt, link, target = tree(fx, monkeypatch)
    real, seen = guard._git, []

    def failing(cwd, args):
        if args[:2] != ["worktree", "remove"]:
            return real(cwd, args)
        seen.append((list(args), os.path.lexists(link)))
        return False, "simulated removal failure"

    monkeypatch.setattr(guard, "_git", failing)
    before = listing(target)
    entry = run_main(fx)["candidates"][0]
    assert entry["guard_reason"] == "remove_failed" and "removed_links" not in entry, entry
    assert seen == [(["worktree", "remove", str(wt.path)], False)], "link out first, no --force"
    assert os.readlink(link) == str(target) and listing(target) == before
