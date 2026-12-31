"""OI-3507: the lane files beside a report survive the removal of the dispatch worktree.
Real git: a bare origin, a clone and a worktree made by the allocator, all in tmp_path."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import dispatch_worktree_isolation as dwi
import worktree_lane_files as lane

ID = "oi3507"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=True)


class _Tree:
    def __init__(self, tmp: Path, ignored: bool) -> None:
        self.main, self.data = tmp / "main", tmp / "data"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp / "o.git")], check=True)
        subprocess.run(["git", "clone", "-q", str(tmp / "o.git"), str(self.main)], check=True, capture_output=True)
        _git(self.main, "checkout", "-B", "main")
        (self.main / ".gitignore").write_text(".vnx-data/\n" + (".vnx/report/\n" if ignored else ""))
        _git(self.main, "add", ".")
        _git(self.main, "-c", "user.name=T", "-c", "user.email=t@test.local", "commit", "-m", "initial")
        _git(self.main, "push", "origin", "main")
        self.wt = dwi.create_dispatch_worktree(ID, project_root=self.main)
        self.claim = dwi._claim_path(ID, self.main, self.data)  # the registry the teardown is pinned to
        self.claim.parent.mkdir(parents=True)
        self.claim.write_bytes(dwi._claim_path(ID, self.main).read_bytes())
        self.report = self.wt / ".vnx" / "report"
        self.report.mkdir(parents=True)
        self.unified = self.data / "unified_reports"
        self.unified.mkdir(parents=True)
        self.salvage = self.data / "salvage"
        self.archive = self.salvage / "lane-files" / self.wt.name / ".vnx" / "report"

    def teardown(self, **kw) -> "str | None":
        return dwi.remove_dispatch_worktree(ID, project_root=self.main, data_dir=self.data, terminal_id="T1", **kw)

    def assert_kept(self, result: "str | None", caplog, reason: str) -> None:
        assert result == "dirty" and self.wt.exists() and self.claim.exists()
        warns = [r.getMessage() for r in caplog.records if "OI-3507" in r.getMessage()]
        assert len(warns) == 1 and ID in warns[0] and str(self.wt) in warns[0] and reason in warns[0]
        events = [json.loads(x) for x in (self.data / "events" / "T1" / f"{ID}.ndjson").read_text().splitlines()]
        assert [reason in e["data"]["preserved_reason"] for e in events] == [True, True]


@pytest.fixture()
def tree(tmp_path: Path) -> _Tree:
    return _Tree(tmp_path, ignored=True)


def test_only_the_extra_file_is_archived_and_the_tree_is_gone(tree, caplog):
    caplog.set_level(logging.INFO)
    for name in (f"{ID}.md", f"{ID}.junit.xml"):
        (tree.report / name).write_text(name)
        (tree.unified / name).write_text(name)
    (tree.report / "measure.log").write_bytes(b"\x00 42\n")
    os.mkfifo(tree.report / "pipe")  # like a socket: no bytes to lose, so not copied and no reason to stay
    assert tree.teardown() == "clean"
    assert not tree.wt.exists() and not tree.claim.exists()
    assert [p.name for p in tree.archive.iterdir()] == ["measure.log"]
    assert (tree.archive / "measure.log").read_bytes() == b"\x00 42\n"
    assert str(tree.salvage / "lane-files" / tree.wt.name) in caplog.text


def test_a_failed_copy_keeps_tree_claim_and_file(tree, caplog):
    (tree.report / "a.log").write_text("a")
    tree.salvage.write_text("a file where the folder must come")
    tree.assert_kept(tree.teardown(), caplog, "lane_archive_failed")
    assert (tree.report / "a.log").read_text() == "a"


def test_other_bytes_under_the_same_name_keep_the_tree(tree, caplog):
    (tree.report / "a.log").write_text("new")
    tree.archive.mkdir(parents=True)
    (tree.archive / "a.log").write_text("old")
    tree.assert_kept(tree.teardown(), caplog, "lane_archive_conflict")
    assert (tree.archive / "a.log").read_text() == "old"


@pytest.mark.parametrize("kind", ["symlink", "folder"])
def test_a_symlink_or_folder_is_not_copied_and_keeps_the_tree(tree, caplog, tmp_path, kind):
    (tmp_path / "secret").write_text("s")
    if kind == "symlink":
        (tree.report / "x").symlink_to(tmp_path / "secret")
    else:
        (tree.report / "x").mkdir()
        (tree.report / "x" / "f").write_text("s")
    tree.assert_kept(tree.teardown(), caplog, "is not a regular file")
    assert not tree.salvage.exists()


def test_no_extra_file_makes_no_folder_and_no_git_call(tree, monkeypatch):
    (tree.report / f"{ID}.md").write_text("r")
    (tree.unified / f"{ID}.md").write_text("r")
    monkeypatch.setattr(lane, "_git_names", lambda *a: pytest.fail("git was asked"))
    assert tree.teardown() == "clean"
    assert not tree.wt.exists() and not tree.salvage.exists()


def test_git_failure_with_an_extra_file_keeps_the_tree(tree, caplog, monkeypatch):
    (tree.report / "a.log").write_text("a")
    real = lane._git_names
    monkeypatch.setattr(lane, "_git_names", lambda wt, args: real(wt, ["status", "--no-such-flag"]))
    tree.assert_kept(tree.teardown(), caplog, "not measurable")


@pytest.mark.parametrize("fails", [False, True])
def test_review_only_archives_before_its_reset(tmp_path, caplog, fails):
    tree = _Tree(tmp_path, ignored=False)  # so that `git clean -fd` would delete the files
    for name in ("loose.log", "staged.log"):
        (tree.report / name).write_text(name)
    _git(tree.wt, "add", ".vnx/report/staged.log")
    if fails:
        tree.salvage.write_text("in the way")
        tree.assert_kept(tree.teardown(review_only=True), caplog, "lane_archive_failed")
        assert (tree.report / "loose.log").exists() and (tree.report / "staged.log").exists()
    else:
        assert tree.teardown(review_only=True) == "clean" and not tree.wt.exists()
        assert sorted(p.name for p in tree.archive.iterdir()) == ["loose.log", "staged.log"]


def test_without_data_dir_the_ambient_root_holds_the_archive(tree, tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "ambient"))
    (tree.report / "a.log").write_text("a")
    dwi.remove_dispatch_worktree(ID, project_root=tree.main)
    assert (tmp_path / "ambient" / tree.archive.relative_to(tree.data) / "a.log").read_text() == "a"
    assert not tree.wt.exists() and not tree.salvage.exists()
