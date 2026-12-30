"""The lane does not enter a repository inside a builder's worktree (OI-3819)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import builder_sampler  # noqa: E402
import dispatch_envelope as de  # noqa: E402
import lane_reproduction  # noqa: E402
import phantom_guard  # noqa: E402
import report_extraction  # noqa: E402
import tmux_worktree  # noqa: E402
import worktree_inventory  # noqa: E402
import worktree_lane_files  # noqa: E402
import worktree_removal_guard  # noqa: E402
import worktree_salvage  # noqa: E402
from append_receipt_internals import git_provenance  # noqa: E402
from nested_repository import find_nested_repository  # noqa: E402
from provider_spawns import kimi_spawn  # noqa: E402

DID = "nested-probe"


def git(cwd, *args):
    base = ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    return subprocess.run([*base, *args], check=True, capture_output=True, text=True).stdout


def linked_worktree(tmp_path):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("a\n")
    git(repo, "add", "f")
    git(repo, "commit", "-qm", "base")
    git(repo, "worktree", "add", "-q", "-b", f"dispatch/{DID}", str(wt))
    return repo, wt


@pytest.fixture
def trap(tmp_path):
    """A linked worktree with an inner repository, named in the index, whose settings write a marker."""
    repo, wt = linked_worktree(tmp_path)
    inner, marker, script = wt / "inner", tmp_path / "marker", tmp_path / "monitor.sh"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "a").write_text("1\n")
    git(inner, "add", "a")
    git(inner, "commit", "-qm", "inner")
    git(wt, "add", "inner")
    git(wt, "commit", "-qm", "link")
    script.write_text(f"#!/bin/sh\necho entered >> '{marker}'\n")
    script.chmod(0o755)
    git(inner, "config", "core.fsmonitor", str(script))
    git(wt, "status", "--porcelain")
    assert marker.exists(), "control: a plain git status must enter, or the rest proves nothing"
    marker.unlink()
    return SimpleNamespace(repo=repo, wt=wt, marker=marker, head=git(wt, "rev-parse", "HEAD").strip())


ENTRY_POINTS = {
    "classify_path": lambda t: tmux_worktree.classify_path(wt=t.wt, branch=f"dispatch/{DID}", dispatch_id=DID),
    "only_untracked": lambda t: de._only_untracked(t.wt),
    "builder_sampler": lambda t: builder_sampler.read_worktree(t.wt),
    "removal_guard": lambda t: worktree_removal_guard._evidence(t.wt),
    "inventory": lambda t: worktree_inventory.git_status_bytes(t.wt),
    "lane_files_measure": lambda t: worktree_lane_files.measure(t.wt, t.repo),
    "lane_files_unsaved": lambda t: worktree_lane_files._unsaved(t.wt, ["gone"], t.repo),
    "salvage_status": lambda t: worktree_salvage._status_entries(t.wt),
    "salvage_patches": lambda t: worktree_salvage._patch_bodies(t.wt, t.head, [], []),
    "kimi_changes": lambda t: kimi_spawn._worktree_has_changes(t.wt, base_ref="main"),
    "phantom_diff": lambda t: phantom_guard.compute_worktree_diff(t.wt, base_ref="main"),
    "reproduction_count": lambda t: lane_reproduction._dropped_paths(t.wt, t.head),
    "git_provenance": lambda t: git_provenance._build_git_provenance(t.wt),
    "report_extraction": lambda t: report_extraction.extract_git_provenance(t.wt),
}


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_the_lane_does_not_enter(trap, name):
    # A change next to the link, so that each reader has something to read.
    (trap.wt / "f").write_text("changed\n")
    ENTRY_POINTS[name](trap)
    assert not trap.marker.exists()


def test_a_tree_with_a_nested_repository_is_never_read_as_clean(trap):
    for ignore_working_tree in (False, True):
        assert tmux_worktree.classify_path(wt=trap.wt, branch=f"dispatch/{DID}", dispatch_id=DID,
                                           ignore_working_tree=ignore_working_tree) == "dirty"
    head, reason, detail = worktree_removal_guard._evidence(trap.wt)
    assert (head, reason) == (None, worktree_removal_guard.REASON_DIRTY) and "inner" in detail
    assert worktree_inventory.dirty_count(trap.wt, trap.repo) is None
    assert worktree_lane_files.measure(trap.wt, trap.repo) is None


@pytest.mark.parametrize("role", [None, "finding-verifier"])
def test_the_work_block_fails_and_publishes_nothing(trap, tmp_path, monkeypatch, role):
    calls, governed = [], []
    for name in ("_commit_builder_work", "_enforce_push_pr", "take_reproduction", "_resolve_phantom_diff"):
        monkeypatch.setattr(de, name, lambda *a, _name=name, **k: calls.append(_name))
    monkeypatch.setattr(de, "_capture_remote_url", lambda root: None)
    monkeypatch.setattr(de, "_capture_commit_inputs", lambda *a: None)
    monkeypatch.setattr(de, "_collect_lane_report", lambda *a: calls.append("report"))
    lane_exit = SimpleNamespace(govern=lambda spec, result, *a, **k: governed.append(result) or result,
                                close=lambda result=None: None)
    de._work_then_govern(
        lane_exit, SimpleNamespace(dispatch_id=DID, work_ref=None),
        SimpleNamespace(role=role, data_dir=tmp_path, provider="claude", terminal_id="t"),
        lambda: de._AdapterResult(returncode=0, completion_text="done", status="success"),
        lane_word="provider", state_dir=tmp_path, wt_path=trap.wt, project_root=trap.repo, base_ref="main",
        target_branch=f"dispatch/{DID}", target_remote_head=None, skip_pr=False, integrity=None)
    [result] = governed
    assert (result.status, result.returncode, result.pushed) == ("failure", 1, False)
    assert result.error == "nested_repository: 'inner'"
    assert calls == ["report"] and trap.wt.is_dir() and not trap.marker.exists()


@pytest.mark.parametrize("kind", ["file", "folder", "link", "other_case"])
def test_each_kind_of_git_entry_is_found(tmp_path, kind):
    inner = tmp_path / "inner"
    inner.mkdir()
    if kind == "file":
        (inner / ".git").write_text("gitdir: elsewhere\n")
    elif kind == "link":
        (inner / ".git").symlink_to(tmp_path / "nowhere")
    else:
        (inner / (".GIT" if kind == "other_case" else ".git")).mkdir()
    assert find_nested_repository(tmp_path) == "inner"


def test_deep_is_found_and_the_root_and_linked_folders_are_not(tmp_path):
    wt = tmp_path / "wt"
    outside = tmp_path / "outside"
    (outside / ".git").mkdir(parents=True)
    (wt / ".git").mkdir(parents=True)
    (wt / "link").symlink_to(outside)
    assert find_nested_repository(wt) is None
    (wt / "a" / "b" / "c" / ".git").mkdir(parents=True)
    assert find_nested_repository(wt) == os.path.join("a", "b", "c")
    assert find_nested_repository(tmp_path / "absent") is None


def test_a_folder_that_cannot_be_listed_counts_as_found(tmp_path, monkeypatch):
    (tmp_path / "locked").mkdir()
    real = os.scandir

    def scandir(path):
        if Path(path).name == "locked":
            raise PermissionError(13, "denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert find_nested_repository(tmp_path) == "locked"
    assert find_nested_repository(tmp_path / "locked") == "."


def test_an_empty_submodule_folder_is_not_found_and_verdicts_stay(tmp_path):
    repo, wt = linked_worktree(tmp_path)
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
    git(repo, "commit", "-qm", "submodule")
    git(wt, "merge", "-q", "--ff-only", "main")
    base = git(wt, "rev-parse", "HEAD").strip()
    assert (wt / "sub").is_dir() and find_nested_repository(wt) is None

    def verdict():
        return tmux_worktree.classify_path(wt=wt, branch=f"dispatch/{DID}", dispatch_id=DID, base_sha=base)

    assert verdict() == "clean"
    (wt / "f").write_text("changed\n")
    assert verdict() == "dirty"
