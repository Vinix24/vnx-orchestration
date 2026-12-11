"""SV-6: places that leave a linked worktree find the main checkout through git.

A worktree on a scratch volume (``VNX_WORKTREE_ROOT``) is not under
``<repo>/.vnx-data/worktrees/``, so an upward walk from ``__file__`` or a path match on
``*/.vnx-data/worktrees/*`` misses it. Every fixture here creates a real ``git worktree add``
under ``tmp_path``, outside the main checkout.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = VNX_ROOT / "scripts"
AUDIT = SCRIPTS / "commands" / "t0_role_audit.sh"
_LIB_FILES = ("worktree_location.py", "config_runtime.py", "config_registry.py")
_ENV_DROP = ("VNX_DATA_DIR", "VNX_STATE_DIR", "VNX_DISPATCH_DIR", "GIT_DIR", "GIT_WORK_TREE",
             "GIT_COMMON_DIR", "GIT_INDEX_FILE")


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _clean_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _ENV_DROP}
    env.update(extra)
    return env


@pytest.fixture
def repo_with_volume_worktree(tmp_path: Path) -> dict:
    main = tmp_path / "main"
    main.mkdir()
    _git("init", "-q", "-b", "main", cwd=main)
    _git("config", "user.email", "t@example.invalid", cwd=main)
    _git("config", "user.name", "T", cwd=main)
    (main / "README.md").write_text("x\n", encoding="utf-8")
    _git("add", "README.md", cwd=main)
    _git("commit", "-q", "-m", "init", cwd=main)
    volume = tmp_path / "volume" / "worktrees"
    volume.mkdir(parents=True)
    wt = volume / "dispatch-x"
    _git("worktree", "add", "-q", "-b", "feat", str(wt), cwd=main)
    return {"main": main.resolve(), "wt": wt.resolve(), "tmp": tmp_path}


def _install_load_dispatch(checkout: Path) -> Path:
    (checkout / "scripts" / "lib").mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCRIPTS / "load_dispatch.py", checkout / "scripts" / "load_dispatch.py")
    for name in _LIB_FILES:
        shutil.copy2(SCRIPTS / "lib" / name, checkout / "scripts" / "lib" / name)
    return checkout / "scripts" / "load_dispatch.py"


def _seed_bundle(main: Path, dispatch_id: str) -> None:
    (main / ".vnx-data" / "state").mkdir(parents=True)
    bundle_dir = main / ".vnx-data" / "dispatches" / dispatch_id
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "bundle.json").write_text(json.dumps({"dispatch_id": dispatch_id}), encoding="utf-8")
    (bundle_dir / "prompt.txt").write_text("do the work\n", encoding="utf-8")


def _defaults(script: Path, cwd: Path) -> list:
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import load_dispatch as l; "
            "print(l._default_state_dir()); print(l._default_dispatch_dir())")
    proc = subprocess.run([sys.executable, "-c", code, str(script.parent)], cwd=str(cwd),
                          env=_clean_env(), capture_output=True, text=True, check=True)
    return proc.stdout.splitlines()


def test_load_dispatch_defaults_resolve_main_checkout_from_volume_worktree(repo_with_volume_worktree):
    main, wt, tmp = (repo_with_volume_worktree[k] for k in ("main", "wt", "tmp"))
    _seed_bundle(main, "dlv-abc")
    script = _install_load_dispatch(wt)
    state, dispatches = _defaults(script, cwd=tmp)
    assert Path(state).resolve() == main / ".vnx-data" / "state"
    assert Path(dispatches).resolve() == main / ".vnx-data" / "dispatches"


def test_load_dispatch_cli_from_volume_worktree_loads_the_bundle(repo_with_volume_worktree):
    main, wt = repo_with_volume_worktree["main"], repo_with_volume_worktree["wt"]
    _seed_bundle(main, "dlv-abc")
    script = _install_load_dispatch(wt)
    proc = subprocess.run([sys.executable, str(script), "--dispatch-id", "dlv-abc", "--json"],
                          cwd=str(wt), env=_clean_env(), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["_prompt"] == "do the work\n"


def test_load_dispatch_env_still_wins(repo_with_volume_worktree, tmp_path):
    wt = repo_with_volume_worktree["wt"]
    script = _install_load_dispatch(wt)
    data = tmp_path / "explicit"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import load_dispatch as l; "
            "print(l._default_state_dir()); print(l._default_dispatch_dir())")
    out = subprocess.run([sys.executable, "-c", code, str(script.parent)], cwd=str(wt),
                         env=_clean_env(VNX_DATA_DIR=str(data)), capture_output=True, text=True,
                         check=True).stdout.splitlines()
    assert out == [str(data / "state"), str(data / "dispatches")]


def test_load_dispatch_outside_git_is_not_found(tmp_path):
    """No git checkout: the default stays the cwd-relative path and the bundle is not found."""
    loose = tmp_path / "loose"
    script = _install_load_dispatch(loose)
    state, dispatches = _defaults(script, cwd=tmp_path)
    assert (state, dispatches) == (".vnx-data/state", ".vnx-data/dispatches")
    proc = subprocess.run([sys.executable, str(script), "--dispatch-id", "dlv-abc"], cwd=str(tmp_path),
                          env=_clean_env(), capture_output=True, text=True)
    assert proc.returncode == 1
    assert "not found" in proc.stderr


def _run_audit(tmp: Path, panes: list) -> str:
    fake_bin = tmp / "fakebin"
    fake_bin.mkdir(exist_ok=True)
    listing = tmp / "panes.txt"
    listing.write_text("".join(f"%{i} 1 {p}\n" for i, p in enumerate(panes)), encoding="utf-8")
    tmux = fake_bin / "tmux"
    tmux.write_text(f'#!/usr/bin/env bash\ncat "{listing}"\n', encoding="utf-8")
    tmux.chmod(0o755)
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env = _clean_env(PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}", HOME=str(home))
    proc = subprocess.run(["bash", str(AUDIT)], cwd=str(tmp), env=env, capture_output=True, text=True)
    return proc.stdout


def _add_role_file(checkout: Path) -> None:
    t0 = checkout / ".claude" / "terminals" / "T0"
    t0.mkdir(parents=True, exist_ok=True)
    (t0 / "CLAUDE.md").write_text("# T0\n", encoding="utf-8")


def test_t0_audit_skips_a_volume_worktree_pane(repo_with_volume_worktree):
    main, wt, tmp = (repo_with_volume_worktree[k] for k in ("main", "wt", "tmp"))
    _add_role_file(main)
    _add_role_file(wt)
    out = _run_audit(tmp, [str(wt), str(wt / ".claude" / "terminals" / "T0"),
                           str(main / ".claude" / "terminals" / "T0")])
    assert str(wt) not in out
    rows = [line for line in out.splitlines() if line.startswith("main ")]
    assert len(rows) == 1 and " yes " in rows[0], out


def test_t0_audit_lists_a_main_checkout_root_pane(repo_with_volume_worktree):
    main, tmp = repo_with_volume_worktree["main"], repo_with_volume_worktree["tmp"]
    _add_role_file(main)
    out = _run_audit(tmp, [str(main)])
    rows = [line for line in out.splitlines() if line.startswith("main ")]
    assert len(rows) == 1 and " no " in rows[0], out


def test_t0_audit_keeps_the_path_match_for_a_non_git_layout(tmp_path):
    """A pane under */.vnx-data/worktrees/* is skipped even when git cannot read it."""
    pane = tmp_path / "repo" / ".vnx-data" / "worktrees" / "w1"
    _add_role_file(pane)
    out = _run_audit(tmp_path, [str(pane)])
    assert str(pane) not in out
    assert "(no live T0 sessions found)" in out
