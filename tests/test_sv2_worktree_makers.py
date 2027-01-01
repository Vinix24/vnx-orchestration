"""SV-2 (scratch-volume): every worktree maker creates under worktree_location's create_root."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import dispatch_worktree_isolation as dwi
import gate_worktree
import pool_worktree_manager as pwm
import tmux_worktree
import worktree_location as wl

SETUP_SH = Path(__file__).resolve().parents[1] / "scripts" / "vnx_worktree_setup.sh"
COMMANDS = Path(__file__).resolve().parents[1] / "scripts" / "commands"


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    r = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(r)], check=True, capture_output=True)
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "t")
    (r / "f.txt").write_text("x")
    _git(r, "add", "f.txt")
    _git(r, "commit", "-m", "init")
    _git(r, "remote", "add", "origin", str(origin))
    _git(r, "push", "origin", "main")
    _git(r, "fetch", "origin")
    monkeypatch.setenv("VNX_PROJECT_ID", "sv2-test")
    monkeypatch.delenv("VNX_WORKTREE_ROOT", raising=False)
    monkeypatch.delenv("VNX_BENCH_WORKTREE_ROOT", raising=False)
    return r


@pytest.fixture
def volume(tmp_path, monkeypatch):
    parent = tmp_path / "vol" / "worktrees"
    parent.mkdir(parents=True)
    monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{parent}/{{project}}")
    return parent / "sv2-test"


def _makers(repo):
    return {
        "dispatch": lambda: dwi._dispatch_worktree_dir(repo, "dlv-abc"),
        "gate": lambda: gate_worktree._worktree_dir(repo, "codex", "pr-1"),
        "pool": lambda: pwm._worktree_dir(repo, "T1"),
    }


@pytest.mark.parametrize("name", ["dispatch", "gate", "pool"])
def test_path_builders_use_create_root(repo, volume, name):
    path = _makers(repo)[name]()
    assert path.parent == volume


@pytest.mark.parametrize("name", ["dispatch", "gate", "pool"])
def test_path_builders_default_under_repo(repo, name):
    path = _makers(repo)[name]()
    assert path.parent == repo / ".vnx-data" / "worktrees"


@pytest.mark.parametrize("name", ["dispatch", "gate", "pool"])
def test_path_builders_refuse_missing_parent(repo, tmp_path, monkeypatch, name):
    monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{tmp_path}/not-mounted/{{project}}")
    with pytest.raises(wl.WorktreeLocationError) as exc:
        _makers(repo)[name]()
    assert exc.value.reason == "worktree_root_parent_missing"


def test_bench_override_still_wins(repo, volume, tmp_path, monkeypatch):
    bench = tmp_path / "bench"
    monkeypatch.setenv("VNX_BENCH_WORKTREE_ROOT", str(bench))
    assert dwi._dispatch_worktree_dir(repo, "dlv-abc").parent == bench.resolve()


def test_pool_creates_real_worktree_on_volume(repo, volume):
    path = pwm.create_worker_worktree("T1", "main", project_root=repo)
    assert path == volume / "pool-T1" and (path / "f.txt").exists()
    assert not (repo / ".vnx-data" / "worktrees").exists()


def test_pool_creates_real_worktree_default(repo):
    path = pwm.create_worker_worktree("T1", "main", project_root=repo)
    assert path == repo / ".vnx-data" / "worktrees" / "pool-T1"


def test_pool_refuses_missing_parent_without_fallback(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{tmp_path}/gone/{{project}}")
    with pytest.raises(wl.WorktreeLocationError):
        pwm.create_worker_worktree("T1", "main", project_root=repo)
    assert not (repo / ".vnx-data" / "worktrees").exists()


def test_tmux_allocate_on_volume(repo, volume):
    handle = tmux_worktree.allocate("dlv-abc", base_ref="main", repo_root=repo)
    assert handle.path == volume / "dispatch-dlv-abc"
    assert (handle.path / "f.txt").exists()


def test_tmux_allocate_default(repo):
    handle = tmux_worktree.allocate("dlv-abc", base_ref="main", repo_root=repo)
    assert handle.path == repo / ".vnx-data" / "worktrees" / "dispatch-dlv-abc"


def test_tmux_allocate_refuses_missing_parent(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{tmp_path}/gone/{{project}}")
    with pytest.raises(wl.WorktreeLocationError):
        tmux_worktree.allocate("dlv-abc", base_ref="main", repo_root=repo)


def test_gate_creates_real_worktree_on_volume(repo, volume):
    path = gate_worktree.create_gate_worktree(
        branch="main", gate="codex", identifier="pr-1", project_root=repo)
    assert path.parent == volume and (path / "f.txt").exists()


def _setup_sh(repo, env_extra, *args):
    """Run the real setup script from an isolated copy whose vnx_paths.sh only pins PROJECT_ROOT.

    The real vnx_paths.sh re-derives PROJECT_ROOT from the script location and the CWD, which
    would point the script at the checkout running the tests.
    """
    base = repo.parent / "home" / "scripts"
    (base / "lib").mkdir(parents=True, exist_ok=True)
    (base / "vnx_worktree_setup.sh").write_text(SETUP_SH.read_text())
    (base / "lib" / "vnx_paths.sh").write_text('export PROJECT_ROOT="${PROJECT_ROOT:?}"\n')
    for module in ("worktree_location.py", "nested_repository.py"):
        link = base / "lib" / module
        if not link.exists():
            link.symlink_to(LIB / module)
    env = {k: v for k, v in os.environ.items() if k != "VNX_WORKTREE_ROOT"}
    env.update({"PROJECT_ROOT": str(repo), "VNX_PROJECT_ID": "sv2-test", **env_extra})
    return subprocess.run(["bash", str(base / "vnx_worktree_setup.sh"), *args], cwd=repo, env=env,
                          capture_output=True, text=True)


def test_setup_sh_creates_under_volume(repo, volume):
    res = _setup_sh(repo, {"VNX_WORKTREE_ROOT": f"{volume.parent}/{{project}}"}, "create", "fp1", "main")
    assert res.returncode == 0, res.stderr
    assert (volume / "wt-fp1" / "f.txt").exists()


def test_setup_sh_unset_keeps_sibling_layout(repo):
    res = _setup_sh(repo, {}, "create", "fp1", "main")
    assert res.returncode == 0, res.stderr
    assert Path(f"{repo}-wt-fp1").is_dir()


def test_setup_sh_refuses_missing_parent(repo, tmp_path):
    res = _setup_sh(repo, {"VNX_WORKTREE_ROOT": f"{tmp_path}/gone/{{project}}"}, "create", "fp1", "main")
    assert res.returncode != 0
    assert "worktree_root_parent_missing" in res.stderr
    assert not Path(f"{repo}-wt-fp1").exists()


def test_cli_prints_create_root_and_empty_when_unset(repo, volume):
    cli = [sys.executable, str(LIB / "worktree_location.py")]
    out = subprocess.run([*cli, "create-root", str(repo)], capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == str(volume)
    env = {k: v for k, v in os.environ.items() if k != "VNX_WORKTREE_ROOT"}
    out = subprocess.run([*cli, "configured-create-root", str(repo)], capture_output=True, text=True, env=env)
    assert out.returncode == 0 and out.stdout.strip() == ""


def test_cli_bad_usage_and_refusal(repo, tmp_path):
    cli = [sys.executable, str(LIB / "worktree_location.py")]
    assert subprocess.run([*cli, "nope"], capture_output=True, text=True).returncode == 64
    env = {**os.environ, "VNX_PROJECT_ID": "sv2-test", "VNX_WORKTREE_ROOT": f"{tmp_path}/gone/{{project}}"}
    out = subprocess.run([*cli, "create-root", str(repo)], capture_output=True, text=True, env=env)
    assert out.returncode == 2 and "worktree_root_parent_missing" in out.stderr


def test_dispatch_creates_real_worktree_on_volume(repo, volume):
    path = dwi.create_dispatch_worktree("dlv-abc", project_root=repo, base_ref="origin/main")
    assert path == volume / "dispatch-dlv-abc" and (path / "f.txt").exists()
    assert not (repo / ".vnx-data" / "worktrees").exists()


def test_dispatch_refuses_missing_parent_without_fallback(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{tmp_path}/gone/{{project}}")
    with pytest.raises(wl.WorktreeLocationError) as exc:
        dwi.create_dispatch_worktree("dlv-abc", project_root=repo, base_ref="origin/main")
    assert exc.value.reason == "worktree_root_parent_missing"
    assert not (repo / ".vnx-data" / "worktrees").exists()


def _registered(repo, path):
    out = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                         check=True, capture_output=True, text=True).stdout
    blocks = [b for b in out.split("\n\n") if f"worktree {path}\n" in b + "\n"]
    return blocks[0] if blocks else None


def _has_branch(repo, branch):
    out = subprocess.run(["git", "-C", str(repo), "branch", "--list", branch],
                         check=True, capture_output=True, text=True).stdout
    return out.strip() != ""


def test_tmux_reap_dirty_on_volume_locks(repo, volume):
    handle = tmux_worktree.allocate("dlv-abc", base_ref="main", repo_root=repo)
    (handle.path / "dirty.txt").write_text("work")
    result = tmux_worktree.reap(handle, "dirty")
    assert not result.removed and handle.path.is_dir()
    assert "\nlocked" in _registered(repo, handle.path)


def test_tmux_reap_clean_on_volume_drops_registration_and_branch(repo, volume):
    handle = tmux_worktree.allocate("dlv-abc", base_ref="main", repo_root=repo)
    result = tmux_worktree.reap(handle, "clean")
    assert result.removed and not handle.path.exists()
    assert _registered(repo, handle.path) is None
    assert not _has_branch(repo, handle.branch)


def test_tmux_reap_reconstructed_handle_resolves_repo_from_git(repo, volume):
    made = tmux_worktree.allocate("dlv-abc", base_ref="main", repo_root=repo)
    handle = tmux_worktree.WorktreeHandle(path=made.path, branch=made.branch, base_sha=made.base_sha,
                                          base_ref=made.base_ref, dispatch_id=made.dispatch_id)
    assert handle.repo_root is None
    result = tmux_worktree.reap(handle, "clean")
    assert result.removed and _registered(repo, made.path) is None
    assert not _has_branch(repo, made.branch)


@pytest.mark.parametrize("classification", ["clean", "pushed", "committed", "dirty"])
def test_tmux_reap_unresolvable_repo_removes_nothing(repo, volume, classification):
    wt = volume / "dispatch-dlv-orphan"
    wt.mkdir(parents=True)
    (wt / "keep.txt").write_text("work")
    handle = tmux_worktree.WorktreeHandle(path=wt, branch="dispatch/dlv-orphan", base_sha="",
                                          base_ref="main", dispatch_id="dlv-orphan")
    result = tmux_worktree.reap(handle, classification)
    assert not result.removed and result.preserved_path == wt
    assert (wt / "keep.txt").read_text() == "work"
    assert any("repo_root_unresolved" in e for e in result.errors)


ROOT_UNSET, ROOT_SET = "unset", "set"


def _env_for(volume_or_none):
    return {"VNX_WORKTREE_ROOT": f"{volume_or_none.parent}/{{project}}"} if volume_or_none else {}


@pytest.fixture(params=[ROOT_SET, ROOT_UNSET])
def layout(request, repo, tmp_path):
    """(env, expected worktree dir of fp1) for a configured root and for the legacy sibling."""
    if request.param == ROOT_UNSET:
        return {}, Path(f"{repo}-wt-fp1")
    parent = tmp_path / "vol" / "worktrees"
    parent.mkdir(parents=True)
    return _env_for(parent / "sv2-test"), parent / "sv2-test" / "wt-fp1"


def test_setup_sh_list_finds_what_create_made(repo, layout):
    env, wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    res = _setup_sh(repo, env, "list")
    assert res.returncode == 0, res.stderr
    assert "wt-fp1" in res.stdout and "(none)" not in res.stdout
    assert _setup_sh(repo, env, "path", "fp1").stdout.strip() == str(wt)


def test_setup_sh_list_none_and_git_failure(repo, volume, tmp_path):
    env = _env_for(volume)
    assert "(none)" in _setup_sh(repo, env, "list").stdout
    (tmp_path / "not-a-repo").mkdir()
    res = _setup_sh(tmp_path / "not-a-repo", env, "list")
    assert res.returncode != 0 and "(none)" not in res.stdout


def test_setup_sh_legacy_worktree_still_found_after_root_is_set(repo, volume):
    assert _setup_sh(repo, {}, "create", "fp1", "main").returncode == 0
    env = _env_for(volume)
    assert f"{repo}-wt-fp1" in _setup_sh(repo, env, "list").stdout
    assert _setup_sh(repo, env, "path", "fp1").stdout.strip() == f"{repo}-wt-fp1"
    res = _setup_sh(repo, env, "remove", "fp1")
    assert res.returncode == 0, res.stderr
    assert not Path(f"{repo}-wt-fp1").exists()


def _command(repo, env, command, *args):
    """Source a bin/vnx command file with VNX_HOME at the _setup_sh copy and run its cmd_ function."""
    script = (f'err() {{ echo "ERR $*" >&2; }}; log() {{ echo "$*"; }}; '
              f'source "{COMMANDS / (command + ".sh")}"; cmd_{command} "$@"')
    full_env = {k: v for k, v in os.environ.items() if k != "VNX_WORKTREE_ROOT"}
    full_env.update({"PROJECT_ROOT": str(repo), "VNX_PROJECT_ID": "sv2-test",
                     "VNX_HOME": str(repo.parent / "home"), **env})
    return subprocess.run(["bash", "-c", script, "cmd", *args], cwd=repo, env=full_env,
                          capture_output=True, text=True)


@pytest.mark.parametrize("command", ["merge_preflight", "finish_worktree"])
def test_worktree_commands_look_where_create_makes(repo, layout, command):
    env, wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    res = _command(repo, env, command, "nope")
    assert res.returncode != 0
    assert f"Worktree not found: {wt.parent / wt.name.replace('fp1', 'nope')}" in res.stderr


def test_merge_preflight_finds_what_create_made(repo, layout):
    env, _wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    res = _command(repo, env, "merge_preflight", "fp1", "--json")
    assert "Worktree not found" not in res.stderr
    assert '"branch": "vnx/fp1"' in res.stdout, res.stderr


def test_merge_preflight_does_not_enter_a_nested_repository(repo, layout, tmp_path):
    env, wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    inner, marker, script = wt / "inner", tmp_path / "marker", tmp_path / "monitor.sh"
    identity = ("-c", "user.email=t@example.com", "-c", "user.name=t")
    _git(wt, "init", "-q", str(inner))
    _git(inner, *identity, "commit", "-qm", "inner", "--allow-empty")
    _git(wt, "add", "inner")
    script.write_text(f"#!/bin/sh\necho entered >> '{marker}'\n")
    script.chmod(0o755)
    _git(inner, "config", "core.fsmonitor", str(script))
    res = _command(repo, env, "merge_preflight", "fp1", "--json")
    assert '"branch": "vnx/fp1"' in res.stdout, res.stderr
    assert not marker.exists()


def _nest_changed_repository(wt):
    """Commit a repository below *wt*, then change a file in it."""
    inner, identity = wt / "inner", ("-c", "user.email=t@example.com", "-c", "user.name=t")
    _git(wt, "init", "-q", str(inner))
    (inner / "g.txt").write_text("a")
    _git(inner, "add", "g.txt")
    _git(inner, *identity, "commit", "-qm", "inner")
    _git(wt, "add", "inner")
    _git(wt, *identity, "commit", "-qm", "link")
    (inner / "g.txt").write_text("b")


@pytest.mark.parametrize("nested", [True, False])
def test_merge_preflight_blocks_only_on_a_nested_repository(repo, layout, nested):
    env, wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    if nested:
        _nest_changed_repository(wt)
    res = _command(repo, env, "merge_preflight", "fp1", "--json")
    report = json.loads(res.stdout)
    assert report["verdict"] == "NO-GO"  # the copy has no CI check, so the verdict alone proves nothing
    assert report["git_dirty"] is nested
    assert ("nested_repository: inner inside the worktree" in res.stderr) is nested


def test_merge_preflight_blocks_when_it_cannot_look(repo, layout):
    env, wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    (repo.parent / "home" / "scripts" / "lib" / "nested_repository.py").unlink()
    res = _command(repo, env, "merge_preflight", "fp1", "--json")
    assert res.returncode != 0
    assert json.loads(res.stdout)["git_dirty"] is True
    assert "Could not look for a repository inside the worktree" in res.stderr


def test_finish_worktree_stops_on_a_nested_repository(repo, layout):
    env, wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    _nest_changed_repository(wt)
    (wt / ".vnx-data").mkdir(exist_ok=True)
    (wt / ".vnx-data" / "keep").write_text("x")
    res = _command(repo, env, "finish_worktree", "fp1")
    assert res.returncode != 0
    assert "nested_repository: inner inside the worktree" in res.stderr
    assert (wt / "inner" / "g.txt").read_text() == "b" and (wt / ".vnx-data" / "keep").exists()


def _worktree_that_cannot_be_searched(repo, layout):
    env, wt = layout
    assert _setup_sh(repo, env, "create", "fp1", "main").returncode == 0
    (repo.parent / "home" / "scripts" / "lib" / "nested_repository.py").unlink()  # python3 then exits 2
    (wt / ".vnx-data").mkdir(exist_ok=True)
    (wt / ".vnx-data" / "keep").write_text("x")
    return env, wt


SEARCH_FAILED = "Could not look for a repository inside the worktree (exit 2); it was not read completely"


def test_finish_worktree_removes_nothing_when_the_search_fails(repo, layout):
    env, wt = _worktree_that_cannot_be_searched(repo, layout)
    res = _command(repo, env, "finish_worktree", "fp1")
    assert res.returncode != 0
    assert f"ERR [finish-worktree] {SEARCH_FAILED}" in res.stderr
    assert (wt / ".vnx-data" / "keep").exists() and _registered(repo, wt)


def test_finish_worktree_force_warns_when_the_search_fails_and_goes_on(repo, layout):
    env, wt = _worktree_that_cannot_be_searched(repo, layout)
    res = _command(repo, env, "finish_worktree", "fp1", "--force")
    assert res.returncode == 0, res.stderr
    assert f"WARN: {SEARCH_FAILED} — proceeding with --force" in res.stdout
    assert not wt.exists()


def test_nested_repository_cli_cannot_look_is_not_none(tmp_path):
    cli = [sys.executable, str(LIB / "nested_repository.py")]
    for args in ([], [""], [str(tmp_path / "absent")]):
        res = subprocess.run([*cli, *args], capture_output=True, text=True)
        assert res.returncode == 2 and "could not look" in res.stderr


def test_status_held_worktrees_counts_configured_root(repo, volume):
    sys.path.insert(0, str(LIB.parents[1]))
    from vnx_cli.commands import status as status_cmd
    wt = dwi.create_dispatch_worktree("dlv-held", project_root=repo, base_ref="origin/main")
    (wt / "g.txt").write_text("unpublished")
    _git(wt, "add", "g.txt")
    _git(wt, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-m", "feat: held")
    assert wt.parent == volume
    assert status_cmd._held_worktrees_line(repo) == "held worktrees: 1 (newest dlv-held)"


def test_status_held_worktrees_refusal_is_visible(repo, tmp_path, monkeypatch):
    sys.path.insert(0, str(LIB.parents[1]))
    from vnx_cli.commands import status as status_cmd
    monkeypatch.setenv("VNX_WORKTREE_ROOT", f"{tmp_path}/gone/{{project}}")
    assert "worktree_root_parent_missing" in status_cmd._held_worktrees_text(repo)
