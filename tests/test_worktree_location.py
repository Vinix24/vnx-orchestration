"""ADR-101 phase 2: worktree_location resolver (scratch-volume SV-1)."""
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import config_registry
import worktree_location as wl


def _cfg(values=None, error=None):
    def fake_get(key, *, strict=False):
        assert strict is True
        if error:
            raise ValueError(error)
        return (values or {}).get(key)
    return mock.patch.object(wl.config_runtime, "get", side_effect=fake_get)


def test_unset_gives_repo_default(tmp_path):
    with _cfg():
        loc = wl.resolve_worktree_location("p1", tmp_path)
    assert loc.create_root == tmp_path / ".vnx-data" / "worktrees"
    assert loc.discovery_roots == (loc.create_root,)


def test_set_value_with_project_substitution_and_first_use(tmp_path):
    parent = tmp_path / "vol" / "worktrees"
    parent.mkdir(parents=True)
    with _cfg({wl.WORKTREE_ROOT_KEY: f"{parent}/{{project}}"}):
        loc = wl.resolve_worktree_location("vnx-dev", tmp_path / "repo")
    assert loc.create_root == parent / "vnx-dev"
    assert loc.create_root.is_dir()
    assert stat.S_IMODE(loc.create_root.stat().st_mode) == 0o755


def test_value_without_placeholder_used_as_is(tmp_path):
    (tmp_path / "vol").mkdir()
    with _cfg({wl.WORKTREE_ROOT_KEY: str(tmp_path / "vol" / "wt")}):
        loc = wl.resolve_worktree_location("p", tmp_path)
    assert loc.create_root == tmp_path / "vol" / "wt"


def test_unreadable_config_refuses(tmp_path):
    with _cfg(error="project_config_error"):
        with pytest.raises(wl.WorktreeLocationError) as ei:
            wl.resolve_worktree_location("p", tmp_path)
    assert ei.value.reason == "worktree_root_unreadable"
    assert not (tmp_path / ".vnx-data").exists()


def test_storage_parent_missing_refuses_and_creates_nothing(tmp_path):
    parent = tmp_path / "unmounted"
    with _cfg({wl.WORKTREE_ROOT_KEY: f"{parent}/{{project}}"}):
        with pytest.raises(wl.WorktreeLocationError) as ei:
            wl.resolve_worktree_location("p", tmp_path)
    assert ei.value.reason == "worktree_root_parent_missing"
    assert not parent.exists()


def test_relative_value_refuses(tmp_path):
    with _cfg({wl.WORKTREE_ROOT_KEY: "rel/{project}"}):
        with pytest.raises(wl.WorktreeLocationError) as ei:
            wl.resolve_worktree_location("p", tmp_path)
    assert ei.value.reason == "worktree_root_unreadable"


def test_bad_project_id_refused(tmp_path):
    (tmp_path / "vol").mkdir()
    for bad in ("../x", "a/b", ""):
        with _cfg({wl.WORKTREE_ROOT_KEY: f"{tmp_path}/vol/{{project}}"}):
            with pytest.raises(wl.WorktreeLocationError):
                wl.resolve_worktree_location(bad, tmp_path)


def test_discovery_roots_with_and_without_existing_default(tmp_path):
    repo = tmp_path / "repo"
    (tmp_path / "vol").mkdir()
    values = {wl.WORKTREE_ROOT_KEY: f"{tmp_path}/vol/{{project}}"}
    with _cfg(values):
        without = wl.resolve_worktree_location("p", repo)
    assert without.discovery_roots == (tmp_path / "vol" / "p",)
    (repo / ".vnx-data" / "worktrees").mkdir(parents=True)
    with _cfg(values):
        with_default = wl.resolve_worktree_location("p", repo)
    assert with_default.discovery_roots == (tmp_path / "vol" / "p", repo / ".vnx-data" / "worktrees")


def test_dispatch_tmp_unset_is_none():
    with _cfg():
        assert wl.dispatch_tmp_dir("p", "d1") is None


def test_dispatch_tmp_set_creates_project_dir_only(tmp_path):
    parent = tmp_path / "tmp"
    parent.mkdir()
    with _cfg({wl.DISPATCH_TMP_ROOT_KEY: f"{parent}/{{project}}"}):
        out = wl.dispatch_tmp_dir("p", "d1")
    assert out == parent / "p" / "d1"
    assert (parent / "p").is_dir() and not out.exists()


def test_dispatch_tmp_refusals(tmp_path):
    with _cfg({wl.DISPATCH_TMP_ROOT_KEY: f"{tmp_path}/gone/{{project}}"}):
        with pytest.raises(wl.WorktreeLocationError) as ei:
            wl.dispatch_tmp_dir("p", "d1")
    assert ei.value.reason == "worktree_root_parent_missing"
    with _cfg(error="boom"):
        with pytest.raises(wl.WorktreeLocationError) as ei:
            wl.dispatch_tmp_dir("p", "d1")
    assert ei.value.reason == "worktree_root_unreadable"
    (tmp_path / "t").mkdir()
    with _cfg({wl.DISPATCH_TMP_ROOT_KEY: f"{tmp_path}/t/{{project}}"}):
        for bad in ("../x", "a/b", ""):
            with pytest.raises(wl.WorktreeLocationError):
                wl.dispatch_tmp_dir("p", bad)


def test_repo_root_from_real_worktree_outside_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    run = lambda *a, cwd=repo: subprocess.run(a, cwd=cwd, check=True, env=env, capture_output=True)
    run("git", "init", "-q")
    run("git", "commit", "-q", "--allow-empty", "-m", "i")
    wt = tmp_path / "elsewhere" / "dispatch-x"
    run("git", "worktree", "add", "-q", "-b", "b", str(wt))
    assert wl.repo_root_from_worktree(wt).resolve() == repo.resolve()


def test_repo_root_from_non_git_refuses(tmp_path):
    with pytest.raises(wl.WorktreeLocationError) as ei:
        wl.repo_root_from_worktree(tmp_path)
    assert ei.value.reason == "git_common_dir_unreadable"


def test_bench_override_wins_and_default_unchanged(tmp_path, monkeypatch):
    import dispatch_worktree_isolation as dwi
    monkeypatch.setenv("VNX_BENCH_WORKTREE_ROOT", str(tmp_path / "bench"))
    assert dwi._dispatch_worktree_dir(tmp_path, "abc") == (tmp_path / "bench").resolve() / "dispatch-abc"
    monkeypatch.delenv("VNX_BENCH_WORKTREE_ROOT")
    assert dwi._dispatch_worktree_dir(tmp_path, "abc") == tmp_path / ".vnx-data" / "worktrees" / "dispatch-abc"


def test_registry_rows():
    for key in (wl.WORKTREE_ROOT_KEY, wl.DISPATCH_TMP_ROOT_KEY):
        e = config_registry.CONFIG_REGISTRY[key]
        assert e.default == "" and e.scope == "project"
        assert "worktree_root_parent_missing" in e.description
