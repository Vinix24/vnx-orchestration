"""The real ``install-central.sh`` places the stub once and lets ``launcher-tree`` follow each release (ADR-111)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import launcher_state as ls
import test_launchd_stub as stub
import test_launcher_state as state

V1, V2, V3, BARE = "v1.0.0", "v2.0.0", "v3.0.0", "v9.0.0"  # BARE has no version launcher
ROUTES = {"install": [], "materialize": ["--materialize-only"], "publish": None}
RUNS = "state/launcher-canary-runs.ndjson"
pytestmark = pytest.mark.usefixtures("restore_writable_tmp")


@pytest.fixture(scope="module")
def source(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("source")
    git = lambda *args: subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=repo, check=True, capture_output=True)
    git("init", "-b", "main")
    launcher = repo / stub.LAUNCHER
    launcher.parent.mkdir(parents=True)
    launcher.write_text(stub.FAKE)
    for tag in (V1, V2, V3, BARE):
        (repo / "VERSION").write_text(tag[1:] + "\n")
        if tag == BARE:
            launcher.unlink()
        git("add", "-A")
        git("commit", "-m", tag)
        git("tag", tag)
    return repo


@pytest.fixture
def install(source: Path, tmp_path: Path):
    """``install(version, *flags, route=...)`` into ``<tmp>/home/.vnx-system``, with this Python as ``python3``."""
    home, tools = tmp_path / "home", tmp_path / "tools"
    home.mkdir()
    tools.mkdir()
    (tools / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (tools / "python3").chmod(0o755)
    store = home / ".vnx-system"
    env = {name: value for name, value in os.environ.items() if not name.startswith("VNX_")}
    env.update(HOME=str(home), PATH=f"{tools}{os.pathsep}{env['PATH']}", VNX_HOME_ROOT=str(store),
               VNX_DATA_DIR=str(tmp_path / "data"), VNX_CLI_RECORDED=str(os.getpid()))  # no child outlives a test

    def run(version: str, *flags: str, route: str = "install") -> subprocess.CompletedProcess:
        command = ["bash", str(stub.REPO / "install-central.sh"), "--version", version, "--target", str(store),
                   "--source", str(source), *(ROUTES[route] or ()), *flags]
        if route == "publish":
            command = [sys.executable, "-m", "vnx_cli.main", "release", "publish", "--tag", version, "--repo", str(source)]
        # the time limit is far above the 10 s of the lock: only an endless wait reaches it
        return subprocess.run(command, cwd=stub.REPO, env=env, capture_output=True, text=True, timeout=120)

    run.store, run.home = store, home
    return run


def _ok(result: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def _seen(store: Path) -> dict:
    """Identity, time and bytes of the launcher files and the history."""
    paths = [*(store / "bin").glob("launcher-*"), *(store / "state").glob("launcher-*")]
    return {path.name: (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes()) for path in paths}


def _phases(store: Path) -> list:
    return [(row["phase"], row["action"], row["old_tree"], row["new_tree"]) for row in state._history(store)]


@pytest.mark.parametrize("route", ROUTES)
def test_the_stub_is_placed_once_and_launcher_tree_follows(route, install, monkeypatch) -> None:
    store, placed = install.store, install.store / "bin" / "vnx_pinned_launcher.sh"
    _ok(install(V1, route=route))
    assert placed.is_file(), "the installer placed no stub"
    assert placed.read_bytes() == stub.STUB.read_bytes() and placed.stat().st_mode & 0o7777 == 0o755
    first = [("intent", "install", None, V1), ("done", "install", None, V1)]
    assert (store / ls.TREE).read_text() == V1 + "\n" and _phases(store) == first
    monkeypatch.setattr(stub, "STUB", placed)
    assert stub._handed_over(stub._start(install.home))["tree"] == stub._release(install.home, V1)
    before = placed.stat()
    _ok(install(V2, route=route))
    assert (placed.stat().st_ino, placed.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert stub._handed_over(stub._start(install.home))["tree"] == stub._release(install.home, V2)
    assert _phases(store) == [*first, ("intent", "install", V1, V2), ("done", "install", V1, V2)]
    full = route == "install"
    assert [os.path.lexists(store / name) for name in ("current", "bin/vnx")] == [full, full]
    seen = _seen(store)
    again = _ok(install(V2, route="install" if full else "materialize"))  # publish refuses a release that is there
    assert f"launcher-tree already names {V2}" in again.stdout and _seen(store) == seen
    assert not list((store / "bin").glob("*.tmp*"))


@pytest.mark.parametrize("place", ["other bytes", "link", "folder"])
def test_anything_else_in_the_place_of_the_stub_is_refused_before_the_clone(place, install, tmp_path: Path) -> None:
    store, placed = install.store, install.store / "bin" / "vnx_pinned_launcher.sh"
    _ok(install(V1))
    assert placed.is_file(), "the installer placed no stub"
    placed.unlink()
    if place == "link":  # also a link to the right bytes
        placed.symlink_to(stub.STUB)
    else:
        placed.mkdir() if place == "folder" else placed.write_bytes(stub.STUB.read_bytes() + b"\n")
    seen, current = _seen(store), os.readlink(store / "current")
    for route, *flags in (("install",), ("materialize",), ("publish",), ("install", "--dry-run"),
                          ("materialize", "--dry-run")):
        result = install(V2, *flags, route=route)
        assert result.returncode == (1 if route == "publish" else 78), result.stderr
        assert route != "publish" or "exit status 78" in result.stderr  # publish has one exit code for every failure
        assert "vnx_pinned_launcher-2.sh" in result.stderr and "migration round" in result.stderr
        assert [path.name for path in (store / "versions").iterdir()] == [V1]
        assert (_seen(store), os.readlink(store / "current")) == (seen, current)
    assert placed.is_symlink() == (place == "link") and placed.is_dir() == (place == "folder")


@pytest.mark.parametrize("place, phase, shown", [("intent", "put_back", V1), ("pointer", "finished", V2)])
def test_the_next_install_closes_one_that_stopped(place, phase, shown, install) -> None:
    store = install.store
    _ok(install(V2))
    _ok(install(V1))
    state._stop(store, f"install {V2}", place)
    seen = _seen(store)
    dry = _ok(install(V3, "--dry-run"))
    assert f"[dry-run] close the install that stopped halfway: {phase}" in dry.stdout
    assert f"[dry-run] write {V3} to" in dry.stdout and f"(now {shown})" in dry.stdout and _seen(store) == seen
    _ok(install(V3))
    assert _phases(store)[-4:] == [("intent", "install", V1, V2), (phase, "install", V1, V2),
                                   ("intent", "install", shown, V3), ("done", "install", shown, V3)]
    assert (store / ls.TREE).read_text() == V3 + "\n"


def _lost(store: Path) -> None:
    shutil.rmtree(store / "state")
    (store / ls.TREE).unlink()
    (store / RUNS).parent.mkdir()
    (store / RUNS).touch()


def _by_hand(store: Path) -> None:
    state._stop(store, f"install {V1}", "intent")
    (store / ls.TREE).write_text("v0\n")
    shutil.copytree(store / "versions" / V1, store / "versions" / "v0")


def _no_ledger_lock(store: Path) -> None:
    (lock := store / "state" / f".{Path(ls.HISTORY).name}.sentinel.lock").unlink()
    lock.mkdir()


@pytest.mark.parametrize("change, release, reason", [
    (lambda store: state._run(store, f"stage {V1}", "promote", kind="migration"), V2, "finished promotion of the kind migration"),
    (lambda store: state._run(store, f"stage {V1}"), V2, "canary of the kind release"),
    (lambda store: state._run(store, f"stage {V1}", kind="migration"), V2, "canary of the kind migration"),
    (_lost, V2, "the history was lost"), (_by_hand, V2, "changed by hand"),
    (lambda store: (store / ls.HISTORY).write_text("no json\n"), V2, "launcher-history.ndjson cannot be read"),
    (lambda store: (store / ls.CANARY).write_text(f"tree={V1}\n"), V2, "launcher-canary misses"),
    (lambda store: (store / ls.TREE).unlink(), V2, f"is missing although the history says that it holds '{V1}'"),
    (lambda store: None, BARE, "which is no release with"), (_no_ledger_lock, V2, "Is a directory"),
], ids=["promoted", "release canary", "migration canary", "lost", "by hand", "history", "malformed canary",
        "no launcher-tree", "no launcher", "write error"])
def test_the_launcher_step_touches_nothing_and_the_install_goes_on(change, release, reason, install) -> None:
    store = install.store
    _ok(install(V1))
    assert (store / ls.TREE).is_file(), "the installer wrote no launcher-tree"
    change(store)
    seen = _seen(store)
    result = _ok(install(release))
    assert _seen(store) == seen
    assert len([line for line in result.stderr.splitlines() if "[!] launcher-tree" in line and reason in line]) == 1
    assert ("The launcher step did not finish" in result.stderr) == ("of the kind" not in reason)
    assert "is not staged" in result.stderr or "of the kind" not in reason
    assert Path(os.readlink(store / "current")).name == release and "ROLLBACK" not in result.stdout


@pytest.mark.parametrize("step, kind", [("cancel", "migration"), ("promote", "release")])
def test_launcher_tree_follows_again_after(step, kind, install) -> None:
    _ok(install(V1))
    state._run(install.store, f"stage {V1}", step, kind=kind)
    _ok(install(V2))
    assert (install.store / ls.TREE).read_text() == V2 + "\n"


def test_a_lock_that_stays_held_gives_a_warning_and_a_dry_run_takes_none(install) -> None:
    store = install.store
    _ok(install(V1))
    with ls.locked(store):
        seen = _seen(store)
        dry = _ok(install(V2, "--dry-run"))
        assert f"[dry-run] write {V2} to {store / ls.TREE} (now {V1})" in dry.stdout and "[!]" not in dry.stderr
        assert "still held by another process" in _ok(install(V2)).stderr
        assert _seen(store) == seen and Path(os.readlink(store / "current")).name == V2


def test_a_dry_run_judges_a_release_that_is_there(install) -> None:
    _ok(install(V1))
    _ok(install(BARE))
    result = _ok(install(BARE, "--dry-run"))
    assert "which is no release with" in result.stderr and f"write {BARE} to" not in result.stdout


@pytest.mark.parametrize("route", ["install", "materialize"])
def test_a_dry_run_leaves_an_empty_store_empty(route, install) -> None:
    result = _ok(install(V1, "--dry-run", route=route))
    assert "[dry-run] write launchd stub to" in result.stdout and f"[dry-run] write {V1} to" in result.stdout
    assert not install.store.exists() and not list(install.home.iterdir())
