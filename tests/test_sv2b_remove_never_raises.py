"""SV-2b (scratch-volume): ``remove_dispatch_worktree`` never raises when the root is unresolved.

``VNX_WORKTREE_ROOT`` points at a directory whose storage parent does not exist (an unmounted
scratch volume). Absence is not proven, so the claim stays; this process's occupancy lock goes.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (REPO_ROOT, REPO_ROOT / "scripts", REPO_ROOT / "scripts" / "lib"):
    sys.path.insert(0, str(_p))

import dispatch_worktree_isolation as dwi

DISPATCH = "dlv-sv2b-test"


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    (repo / ".vnx-project-id").write_text("sv2bproj\n", encoding="utf-8")
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    data = tmp_path / "data"
    data.mkdir()
    for name in ("VNX_BENCH_WORKTREE_ROOT", "VNX_PROJECT_ID", "VNX_DISPATCH_TMP_ROOT",
                 "VNX_WORKTREE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VNX_DATA_DIR", str(data))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.chdir(repo)
    dwi._OCCUPANCY_LOCKS.clear()
    yield {"repo": repo.resolve(), "tmp": tmp_path}
    for key in list(dwi._OCCUPANCY_LOCKS):
        dwi._release_occupancy(Path(key))


def _claim_and_lock(repo):
    """Write a claim and register an occupancy lock, as the creating process would."""
    wt = dwi._dispatch_worktree_dir(repo, DISPATCH)
    dwi._write_claim_atomic(DISPATCH, worktree_path=wt, project_root=repo)
    dwi._acquire_occupancy(DISPATCH, wt, repo)
    assert dwi._read_claim(DISPATCH, repo) is not None
    return wt


def _unmount(env, monkeypatch):
    monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{env['tmp'] / 'gone-volume'}/{{project}}")


def test_returns_location_unresolved_and_does_not_raise(env, monkeypatch):
    _claim_and_lock(env["repo"])
    _unmount(env, monkeypatch)
    assert dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"]) == "location_unresolved"


def test_claim_stays_on_disk(env, monkeypatch):
    _claim_and_lock(env["repo"])
    _unmount(env, monkeypatch)
    dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"])
    assert dwi._read_claim(DISPATCH, env["repo"]) is not None


def test_occupancy_lock_is_released(env, monkeypatch):
    wt = _claim_and_lock(env["repo"])
    assert str(wt.resolve()) in dwi._OCCUPANCY_LOCKS
    _unmount(env, monkeypatch)
    dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"])
    assert dwi._OCCUPANCY_LOCKS == {}


def test_other_dispatch_lock_is_kept(env, monkeypatch):
    repo = env["repo"]
    other = dwi._dispatch_worktree_dir(repo, DISPATCH + "-2")
    dwi._acquire_occupancy(DISPATCH + "-2", other, repo)
    _claim_and_lock(repo)
    _unmount(env, monkeypatch)
    dwi.remove_dispatch_worktree(DISPATCH, project_root=repo)
    assert list(dwi._OCCUPANCY_LOCKS) == [str(other.resolve())]


def test_programming_error_in_resolution_propagates(env, monkeypatch):
    def boom(*_a, **_k):
        raise TypeError("bug")

    monkeypatch.setattr(dwi, "_dispatch_worktree_dir", boom)
    with pytest.raises(TypeError):
        dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"])


def test_key_unset_absent_worktree_returns_none_and_clears_claim(env):
    _claim_and_lock(env["repo"])
    assert dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"]) is None
    assert dwi._read_claim(DISPATCH, env["repo"]) is None


def test_if_present_reports_unresolved_as_not_reaped(env, monkeypatch):
    """A caller must not read ``location_unresolved`` as a completed reap."""
    repo = env["repo"]
    wt = _claim_and_lock(repo)
    wt.mkdir(parents=True)
    # The reaper takes the lock itself and refuses a tree this process still occupies.
    dwi._release_occupancy(wt)
    calls = []

    def stub(dispatch_id, **kwargs):
        calls.append(dispatch_id)
        return dwi.LOCATION_UNRESOLVED

    monkeypatch.setattr(dwi, "remove_dispatch_worktree", stub)
    assert dwi.remove_dispatch_worktree_if_present(DISPATCH, project_root=repo) is False
    assert calls == [DISPATCH]


def test_if_present_reports_a_real_classification_as_reaped(env, monkeypatch):
    """Control: the same setup with a real classification returns True."""
    repo = env["repo"]
    wt = _claim_and_lock(repo)
    wt.mkdir(parents=True)
    dwi._release_occupancy(wt)
    monkeypatch.setattr(dwi, "remove_dispatch_worktree", lambda *a, **k: "clean")
    assert dwi.remove_dispatch_worktree_if_present(DISPATCH, project_root=repo) is True


def _made_under_root_a(env, monkeypatch) -> Path:
    for name in ("a", "b"):
        (env["tmp"] / name).mkdir()
    monkeypatch.setenv("VNX_WORKTREE_ROOT", str(env["tmp"] / "a"))
    wt = dwi.create_dispatch_worktree(DISPATCH, project_root=env["repo"], base_ref="main")
    monkeypatch.setenv("VNX_WORKTREE_ROOT", str(env["tmp"] / "b"))
    return wt


@pytest.mark.parametrize("setting", ["moved", "gone"])
def test_teardown_removes_the_tree_the_claim_names(env, monkeypatch, setting):
    wt = _made_under_root_a(env, monkeypatch)
    if setting == "gone":
        monkeypatch.delenv("VNX_WORKTREE_ROOT")
    data = env["tmp"] / "data"
    assert dwi.remove_dispatch_worktree(
        DISPATCH, project_root=env["repo"], terminal_id="T1", data_dir=data) == "clean"
    assert not wt.exists()
    assert dwi._read_claim(DISPATCH, env["repo"]) is None
    assert str(wt) in (data / "events" / "T1" / f"{DISPATCH}.ndjson").read_text(encoding="utf-8")


def test_dirty_tree_under_the_old_root_is_kept_with_its_claim(env, monkeypatch):
    wt = _made_under_root_a(env, monkeypatch)
    (wt / "f.txt").write_text("work\n", encoding="utf-8")
    assert dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"]) == "dirty"
    assert (wt / "f.txt").read_text(encoding="utf-8") == "work\n"
    assert dwi._read_claim(DISPATCH, env["repo"]) is not None


def test_parent_side_reap_finds_the_tree_under_the_old_root(env, monkeypatch):
    wt = _made_under_root_a(env, monkeypatch)
    dwi._release_occupancy(wt)
    assert dwi.remove_dispatch_worktree_if_present(
        DISPATCH, project_root=env["repo"], data_dir=env["tmp"] / "data") is True
    assert not wt.exists()


@pytest.mark.parametrize("kind", ["outside", "symlink", "relative", "foreign"])
def test_a_claim_that_may_not_be_followed_keeps_tree_and_claim(env, monkeypatch, caplog, kind):
    outside = env["tmp"] / "elsewhere" / f"dispatch-{DISPATCH}"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("keep\n", encoding="utf-8")
    named = outside
    if kind == "symlink":
        named = env["tmp"] / f"dispatch-{DISPATCH}"
        named.symlink_to(outside, target_is_directory=True)
    claim = dwi._claim_path(DISPATCH, env["repo"])
    claim.parent.mkdir(parents=True)
    claim.write_text(json.dumps({
        "dispatch_id": "another" if kind == "foreign" else DISPATCH,
        "worktree_path": "relative/tree/dispatch-" + DISPATCH if kind == "relative" else str(named),
    }), encoding="utf-8")
    if kind == "foreign":
        with pytest.raises(dwi.WorktreeIdentityConflict):
            dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"])
    else:
        assert dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"]) == dwi.LOCATION_UNRESOLVED
        assert caplog.text.count("tree and claim of dispatch") == 1
    assert (outside / "keep.txt").exists()
    assert claim.exists()


@pytest.mark.parametrize("away", ["unmounted", "unreadable"])
def test_an_old_root_that_cannot_be_read_keeps_the_claim(env, monkeypatch, caplog, away):
    wt = _made_under_root_a(env, monkeypatch)
    real_lstat = dwi.os.lstat

    def denied(path, *args, **kwargs):
        if str(path) == str(wt):
            raise PermissionError(13, "denied", str(path))
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if away == "unmounted":
            (env["tmp"] / "a").rename(env["tmp"] / "a-away")
        else:
            patch.setattr(dwi.os, "lstat", denied)
        assert dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"]) == dwi.LOCATION_UNRESOLVED
    assert dwi._read_claim(DISPATCH, env["repo"]) is not None
    assert caplog.text.count("tree and claim of dispatch") == 1
    assert str(wt) in caplog.text
    if away == "unmounted":
        (env["tmp"] / "a-away").rename(env["tmp"] / "a")
    assert dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"]) == "clean"
    assert not wt.exists()
    assert dwi._read_claim(DISPATCH, env["repo"]) is None


def test_a_tree_gone_from_a_readable_old_root_clears_the_claim(env, monkeypatch):
    wt = _made_under_root_a(env, monkeypatch)
    _git(env["repo"], "worktree", "remove", "--force", str(wt))
    assert dwi.remove_dispatch_worktree(DISPATCH, project_root=env["repo"]) is None
    assert dwi._read_claim(DISPATCH, env["repo"]) is None
