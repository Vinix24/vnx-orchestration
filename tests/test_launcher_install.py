"""The real ``install-central.sh`` places the stub once and lets the launcher files follow each release (ADR-111)."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import launcher_state as ls
import test_launchd_stub as stub
import test_launcher_state as state

V1, V2, V3, V4, BARE = "v1.0.0", "v2.0.0", "v3.0.0", "v4.0.0", "v9.0.0"  # BARE has no version launcher
ROUTES = {"install": [], "materialize": ["--materialize-only"], "publish": None}
RUNS = "state/launcher-canary-runs.ndjson"
# The canary job of ADR-111 decision 3, with the script as its own plist hands it to the stub.
JOB = ("vnx-dev", plistlib.loads((stub.LAUNCHD / "com.vnx.cleanup-reviewed-worktrees.plist").read_bytes())["ProgramArguments"][3])
FLAG = "--replace-canary"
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
    for tag in (V1, V2, V3, V4, BARE):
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
            command = [sys.executable, "-m", "vnx_cli.main", "release", "publish", "--tag", version,
                       "--repo", str(source), *flags]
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


def _migrate(store: Path) -> None:
    state._run(store, f"stage {V1}", "promote", kind="migration")


def _canary(store: Path) -> dict:
    assert (store / ls.CANARY).is_file(), "nothing is staged"
    return dict(line.split("=", 1) for line in (store / ls.CANARY).read_text().splitlines())


@pytest.mark.parametrize("route", ROUTES)
def test_after_the_migration_a_release_is_staged_for_a_night(route, install) -> None:
    store, again = install.store, "install" if route == "install" else "materialize"
    _ok(install(V1, route=again))
    _migrate(store)
    seen, before = _seen(store), _phases(store)
    dry = _ok(install(V2, "--dry-run", route=again))
    assert f"[dry-run] stage {V2} in launcher-canary: " in dry.stdout and _seen(store) == seen
    result = _ok(install(V2, route=route))
    [line] = [line for line in result.stdout.splitlines() if f"staged {V2} in launcher-canary: " in line]
    assert "waits for a night" in line and "`vnx launcher promote`" in line
    *_, intent, done = state._history(store)
    assert _canary(store) == {"staging_id": done["staging_id"], "tree": V2, "staged_at": intent["at"],
                              "project_id": JOB[0], "script": JOB[1], "kind": "release"}
    assert _phases(store) == [*before, ("intent", "stage", None, V2), ("done", "stage", None, V2)]
    assert _seen(store)["launcher-tree"] == seen["launcher-tree"]
    for job, release in ((JOB, V2), ((JOB[0], "scripts/other.py"), V1), (("other", JOB[1]), V1)):
        assert stub._handed_over(stub._start(install.home, *job))["tree"] == stub._release(install.home, release)
    seen = _seen(store)
    for release, name in ((V2, "launcher-canary"), (V1, "launcher-tree")):
        for flags in ((), (FLAG,), (FLAG, "--dry-run")):
            result = _ok(install(release, *flags, route=again))
            assert f"{name} already names {release}" in result.stdout and _seen(store) == seen


@pytest.mark.parametrize("route", ROUTES)
def test_only_the_flag_replaces_a_release_canary(route, install) -> None:
    store = install.store
    _ok(install(V1))
    _migrate(store)
    _ok(install(V2, FLAG, route=route))  # without a canary the flag changes nothing about the staging
    first, seen = _canary(store), _seen(store)
    assert first["tree"] == V2
    for flags in ((), ("--dry-run",)):
        held = _ok(install(V3, *flags))
        assert f"{V3} is not staged; {FLAG} stages it" in held.stderr and _seen(store) == seen
    dry = _ok(install(V4, FLAG, "--dry-run", route=route))
    assert (f"--materialize-only {FLAG})" if route == "publish" else f"stage {V4} in launcher-canary in the place of {V2}") in dry.stdout
    assert _seen(store) == seen
    _ok(install(V4, FLAG, route=route))
    assert _canary(store)["tree"] == V4 and _canary(store)["staging_id"] != first["staging_id"]
    assert _phases(store)[-2:] == [("intent", "stage", V2, V4), ("done", "stage", V2, V4)]
    assert _seen(store)["launcher-tree"] == seen["launcher-tree"]


@pytest.mark.parametrize("migrated", [False, True])
def test_a_migration_canary_is_never_replaced(migrated, install) -> None:
    store = install.store
    _ok(install(V1))
    if migrated:
        _migrate(store)
    state._run(store, f"stage {V1}", kind="migration")
    seen = _seen(store)
    for flags in ((), (FLAG,), (FLAG, "--dry-run")):
        result = _ok(install(V2, *flags))
        assert f"{V2} is not staged" in result.stderr and "`vnx launcher cancel`" in result.stderr
        assert _seen(store) == seen


def test_before_the_migration_the_flag_does_nothing_and_says_so(install) -> None:
    store, said = install.store, f"{FLAG} does nothing before the migration"
    _ok(install(V1, FLAG))
    assert said in _ok(install(V2, FLAG, "--dry-run")).stdout and (store / ls.TREE).read_text() == V1 + "\n"
    assert said in _ok(install(V2, FLAG)).stdout
    assert _phases(store)[-1] == ("done", "install", V1, V2) and not (store / ls.CANARY).exists()
    state._run(store, f"stage {V1}")
    seen = _seen(store)
    assert said in _ok(install(V3, FLAG)).stdout and _seen(store) == seen


@pytest.mark.parametrize("before, step, place, closed, old", [
    ([f"stage {V1}", "promote"], f"stage {V2}", "intent", ("put_back", "stage", None, V2), None),
    ([f"stage {V1}", "promote"], f"stage {V2}", "pointer", ("finished", "stage", None, V2), V2),
    ([f"stage {V1}"], "promote", "between", ("finished", "promote", V1, V1), None),
])
def test_the_next_install_closes_what_stopped_and_stages(before, step, place, closed, old, install) -> None:
    store = install.store
    _ok(install(V2))
    _ok(install(V1))
    state._run(store, *before, kind="migration")
    state._stop(store, step, place)
    seen = _seen(store)
    dry = _ok(install(V3, FLAG, "--dry-run")).stdout
    assert f"stopped halfway: {closed[0]}" in dry and f"[dry-run] stage {V3} in" in dry and _seen(store) == seen
    _ok(install(V3, FLAG))
    assert _phases(store)[-3:] == [closed, ("intent", "stage", old, V3), ("done", "stage", old, V3)]
    assert _canary(store)["tree"] == V3 and (store / ls.TREE).read_text() == V1 + "\n"


def test_a_migration_promote_that_was_put_back_does_not_count_as_migrated(install) -> None:
    store = install.store
    _ok(install(V2))
    _ok(install(V1))
    state._run(store, f"stage {V2}", kind="migration")
    state._stop(store, "promote", "intent")
    result = _ok(install(V3))
    assert "stopped halfway: put_back" in result.stdout and "canary of the kind migration" in result.stderr
    state._run(store, "cancel")
    _ok(install(V3))
    assert (store / ls.TREE).read_text() == V3 + "\n" and not (store / ls.CANARY).exists()


def test_a_rolled_back_migration_promotion_still_counts_as_migrated(install) -> None:
    store = install.store
    _ok(install(V1))
    state._run(store, f"stage {V1}", "promote")
    _migrate(store)
    state._run(store, "rollback")
    assert [row["kind"] for row in ls.promotions(store)] == ["release"]
    _ok(install(V2))
    assert _canary(store)["tree"] == V2 and (store / ls.TREE).read_text() == V1 + "\n"


def test_a_canary_changed_by_hand_is_not_replaced_and_a_dry_run_says_so(install) -> None:
    store = install.store
    _ok(install(V1))
    _migrate(store)
    _ok(install(V2))
    (store / ls.CANARY).write_text(stub._canary(**{**_canary(store), "staging_id": "s-1"}))
    seen = _seen(store)
    for flags in ((FLAG, "--dry-run"), (FLAG,)):
        result = _ok(install(V3, *flags))
        assert "changed by hand" in result.stderr and f"{V3} in launcher-canary" not in result.stdout
        assert _seen(store) == seen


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
    (_migrate, BARE, "which is no release with"),
    (lambda store: _migrate(store) or (store / ls.HISTORY).write_text("no json\n"), V2, "launcher-history.ndjson cannot be read"),
    (lambda store: _migrate(store) or (store / ls.CANARY).write_text(f"tree={V1}\n"), V2, "launcher-canary misses"),
    (lambda store: state._run(store, f"stage {V1}"), V2, "canary of the kind release"),
    (lambda store: state._run(store, f"stage {V1}", kind="migration"), V2, "canary of the kind migration"),
    (_lost, V2, "the history was lost"), (_by_hand, V2, "changed by hand"),
    (lambda store: (store / ls.HISTORY).write_text("no json\n"), V2, "launcher-history.ndjson cannot be read"),
    (lambda store: (store / ls.CANARY).write_text(f"tree={V1}\n"), V2, "launcher-canary misses"),
    (lambda store: (store / ls.TREE).unlink(), V2, f"is missing although the history says that it holds '{V1}'"),
    (lambda store: None, BARE, "which is no release with"), (_no_ledger_lock, V2, "Is a directory"),
], ids=["migrated, no launcher", "migrated, history", "migrated, malformed canary", "release canary", "migration canary", "lost",
        "by hand", "history", "malformed canary", "no launcher-tree", "no launcher", "write error"])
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


@pytest.mark.parametrize("migrated, action", [(False, "write"), (True, "stage")])
def test_a_dry_run_judges_a_release_that_is_there(migrated, action, install) -> None:
    _ok(install(V1))
    if migrated:
        _migrate(install.store)
    _ok(install(BARE))
    result = _ok(install(BARE, "--dry-run"))
    assert "which is no release with" in result.stderr and f"{action} {BARE} " not in result.stdout


@pytest.mark.parametrize("route", ["install", "materialize"])
def test_a_dry_run_leaves_an_empty_store_empty(route, install) -> None:
    result = _ok(install(V1, "--dry-run", route=route))
    assert "[dry-run] write launchd stub to" in result.stdout and f"[dry-run] write {V1} to" in result.stdout
    assert not install.store.exists() and not list(install.home.iterdir())
