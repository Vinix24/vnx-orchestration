"""The launcher pointers, their history, their repair and the cleanup that keeps their releases (ADR-111 decision 3)."""
from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import launcher_state as ls
import test_launchd_stub as stub
import vnx_cli.commands.update as update
from launchd_test_support import pinned_store

STAGE = {"kind": "release", "project_id": stub.PROJECT, "script": stub.SCRIPT}


@pytest.fixture
def store(tmp_path: Path) -> Path:
    names = ["1.2.3", *(f"v{n}" for n in range(1, 10))]
    versions = pinned_store(tmp_path, names, scripts={stub.LAUNCHER: ""})
    for age, name in enumerate(names, 1_700_000_000):
        os.utime(versions / name, (age, age))
    return versions.parent


def _run(store: Path, *steps: str, kind: str = "release") -> None:
    for step in steps:
        action, *tree = step.split()
        more = {**STAGE, "kind": kind} if action == "stage" else {}
        with ls.locked(store) as held:
            ls.write(held, action, **more, **dict(zip(("tree",), tree)))


def _files(store: Path) -> dict:
    return {str(p): p.read_bytes() for p in store.rglob("*") if p.is_file() and not p.name.endswith(".lock")}


def _history(store: Path) -> list:
    return [json.loads(line) for line in (store / ls.HISTORY).read_text().splitlines()]


def _shown(store: Path) -> tuple:
    canary = ls.read_canary(store)
    return ls.read_tree(store) if (store / ls.TREE).exists() else None, canary and canary.tree


def _cases(name: str, test) -> list:
    return [(name, content) for content in test.pytestmark[0].args[1]]


@pytest.mark.parametrize("name, content", [
    ("tree", "v1\n"), ("tree", "v1"), *_cases("tree", stub.test_an_invalid_launcher_tree_is_refused),
    ("canary", None), ("canary", stub._canary()), ("canary", stub._canary(kind="migration", staged_at="a=b").rstrip()),
    *_cases("canary", stub.test_a_malformed_canary_never_stops_a_job),
    *[("canary", stub._canary(tree=tree)) for tree in ("..", "v1/../v2", "absent")],
])
def test_the_stub_and_the_module_give_one_answer(name, content, tmp_path: Path) -> None:
    home = stub._store(tmp_path)
    store, path = home / ".vnx-system", home / ".vnx-system" / "bin" / f"launcher-{name}"
    shutil.copytree(store / "versions" / "v1", tmp_path / "outside")
    os.symlink(tmp_path / "outside", store / "versions" / "out")
    shutil.copytree(store / "versions" / "v1", store / "versions" / "v1..2")
    (store / "versions" / "bare").mkdir()
    path.unlink(missing_ok=True)
    if content in ("directory", "dead link"):
        path.mkdir() if content == "directory" else path.symlink_to(tmp_path / "gone")
    elif content is not None:
        path.write_bytes(content.encode())
    started = stub._start(home)
    if started.returncode or started.stderr:  # refused or ignored
        with pytest.raises(ls.LauncherFileInvalid) as caught:
            getattr(ls, f"read_{name}")(store)
        assert caught.value.path == path and caught.value.reason
    else:
        got = stub._handed_over(started)
        assert _shown(store) == (Path(got["tree"]).name if name == "tree" else "v1",
                                 None if got["VNX_CANARY_TREE"] == "unset" else got["VNX_CANARY_TREE"])


ROWS = {  # the steps before, the action that stops, and what the pointers show without and with its effect
    "first install": ([], "install v1", (None, None), ("v1", None)),
    "next install": (["install v1"], "install v2", ("v1", None), ("v2", None)),
    "stage": (["install v1"], "stage v2", ("v1", None), ("v1", "v2")),
    "replace": (["install v1", "stage v2"], "stage v3", ("v1", "v2"), ("v1", "v3")),
    "promote": (["install v1", "stage v2"], "promote", ("v1", "v2"), ("v2", None)),
    "cancel": (["install v1", "stage v2"], "cancel", ("v1", "v2"), ("v1", None)),
    "rollback": (["install v1", "stage v2", "promote", "stage v3", "promote"], "rollback", ("v3", None), ("v2", None)),
}


def _stop(store: Path, step: str, place: str) -> None:
    """Run ``step`` with an error raised right after the intent, between two files, or after the pointer."""
    append, point = ls._append, ls._point
    stops = {"intent": lambda _content: True, "between": lambda content: content is None}.get(place, lambda _: False)
    with pytest.MonkeyPatch.context() as patch, pytest.raises(OSError):
        patch.setattr(ls, "_append", lambda *args: os.close(-1) if args[1] == "done" else append(*args))
        patch.setattr(ls, "_point", lambda *args: os.close(-1) if stops(args[1]) else point(*args))
        _run(store, step)


@pytest.mark.parametrize("row", ROWS)
@pytest.mark.parametrize("place", ["intent", "pointer"])
def test_the_next_call_closes_a_write_that_stopped(row, place, store: Path) -> None:
    before, step, *shown = ROWS[row]
    _run(store, *before)
    _stop(store, step, place)
    lines, expected = _history(store), shown[place == "pointer"]
    assert _shown(store) == expected
    _run(store, "install v9")
    *closed, intent, done = _history(store)
    phase = "put_back" if place == "intent" else "finished"
    assert closed == [*lines, {**lines[-1], "phase": phase, "at": closed[-1]["at"]}]
    assert (intent["phase"], intent["old_tree"], done["phase"]) == ("intent", expected[0], "done")
    assert _shown(store) == ("v9", expected[1])  # an install leaves the canary as the repair left it


@pytest.mark.parametrize("kind, place", [("release", "between"), ("migration", "intent"), ("migration", "between")])
def test_a_promote_that_reached_the_tree_is_finished_and_removes_the_canary(kind, place, store: Path) -> None:
    candidate = "v1" if kind == "migration" else "v2"
    _run(store, "install v1", f"stage {candidate}", kind=kind)
    _stop(store, "promote", place)
    assert _shown(store) == (candidate, candidate)
    assert "launcher promotion" in ls.protected_trees(store)[candidate][-1]  # it counts before the repair
    files, (state, closed) = _files(store), ls.preview(store)
    assert (state.tree, state.canary, closed["phase"], _files(store)) == (candidate, None, "finished", files)
    with pytest.raises(ls.LauncherStateError, match="needs a canary"):
        _run(store, "cancel")
    [counted] = ls.promotions(store)
    assert _shown(store) == (candidate, None) and counted == _history(store)[-1]
    assert (counted["phase"], counted["kind"], counted["new_tree"]) == ("finished", kind, candidate)


@pytest.mark.parametrize("row", [name for name in ROWS if name != "first install"])
def test_a_pointer_changed_by_hand_after_an_intent_is_refused(row, store: Path) -> None:
    before, step, old, new = ROWS[row]
    _run(store, *before)
    _stop(store, step, "intent")
    canary = step.split()[0] in ("stage", "cancel")
    (store / (ls.CANARY if canary else ls.TREE)).write_text(stub._canary(tree="v8") if canary else "v8\n")
    files = _files(store)
    with pytest.raises(ls.LauncherStateError, match="changed by hand") as caught:
        _run(store, "install v9")
    assert all(repr(value) in str(caught.value) for value in (old[canary], new[canary]))
    assert _files(store) == files


def _refused(store: Path, step: str, match: str) -> None:
    files = _files(store)
    with pytest.raises(ls.LauncherStateError, match=match):
        _run(store, step)
    assert _files(store) == files


def test_an_intent_after_an_open_intent_is_refused_and_is_no_repair(store: Path) -> None:
    _run(store, "install v1")
    _stop(store, "install v2", "intent")
    with (store / ls.HISTORY).open("ab") as history:
        history.write((store / ls.HISTORY).read_bytes().splitlines(keepends=True)[-1])
    _refused(store, "install v3", "record 4 is no history line, or not in its place")


def test_an_open_promote_with_another_canary_in_the_file_is_refused(store: Path) -> None:
    _run(store, "install v1", "stage v2")
    _stop(store, "promote", "between")
    (store / ls.CANARY).write_text(stub._canary(tree="v2"))  # the same tree, another staging
    _refused(store, "install v3", "not the promoted .* changed by hand")


@pytest.mark.parametrize("step", ["promote", "cancel", "stage v3"])
@pytest.mark.parametrize("change", ["staging", "tree"])
def test_a_canary_that_the_history_does_not_name_is_refused(step, change, store: Path) -> None:
    _run(store, "install v1", "stage v2")
    named = ls.read_canary(store)._asdict()
    named.update({"staging_id": "s-1"} if change == "staging" else {"tree": "v8"})
    (store / ls.CANARY).write_text(stub._canary(**named))
    _refused(store, step, "the history says .* changed by hand")


def test_a_torn_last_line_counts_as_not_written_and_the_next_write_stands_alone(store: Path, monkeypatch) -> None:
    _run(store, "install v1")
    whole = (store / ls.HISTORY).read_bytes()
    for torn in (b'{"at":', whole.splitlines()[0]):  # also a whole intent that only lacks its newline
        (store / ls.HISTORY).write_bytes(whole + torn)
        assert ls.protected_trees(store) == {"v1": ["named in launcher-tree"]}
        _run(store, "install v2", "install v1")
        assert (store / ls.HISTORY).read_bytes().startswith(whole + torn + ls.TORN_TAIL_CLOSED + b"\n")
    monkeypatch.setattr(os, "fsync", lambda _descriptor: os.close(-1))
    with pytest.raises(OSError):  # an intent that cannot be synced stops the action before the pointer
        _run(store, "install v2")
    assert _shown(store) == ("v1", None)


def test_a_rollback_walks_the_promotions_that_count_and_stops_at_the_first(store: Path) -> None:
    _run(store, "install v1", "stage v2", "promote", "stage v8", "cancel", "install v7", "stage v3", "promote",
         "stage v9", "stage v8", "cancel", "stage v4", "promote")
    assert len({row["staging_id"] for row in _history(store) if row["action"] == "stage"}) == 6
    assert [row["new_tree"] for row in ls.promotions(store)] == ["v2", "v3", "v4"]
    for left in (["v2", "v3"], ["v2"]):
        _run(store, "rollback")
        assert (_shown(store), [row["new_tree"] for row in ls.promotions(store)]) == ((left[-1], None), left)
    files = _files(store)
    with pytest.raises(ls.LauncherStateError, match="promotion before the last one"):
        _run(store, "rollback")
    assert _files(store) == files


def test_two_processes_cannot_hold_the_lock_and_a_write_needs_it(store: Path) -> None:
    code = "import sys, launcher_state as ls\nwith ls.locked(sys.argv[1], timeout=0.1): print('held')"
    env = {**os.environ, "PYTHONPATH": os.path.dirname(ls.__file__)}
    other = lambda: subprocess.run([sys.executable, "-c", code, store], env=env, text=True, capture_output=True)
    with ls.locked(store) as held:
        assert "LauncherLocked" in (refused := other().stderr) and "still held by another process" in refused
    assert other().stdout == "held\n"
    for no_lock in (held, store):
        with pytest.raises(ls.LauncherLocked, match="needs the lock"):
            ls.write(no_lock, "install", tree="v1")
    assert not (store / ls.HISTORY).exists() and not (store / ls.TREE).exists()


@pytest.mark.parametrize("action, arguments", [
    ("remove", {}), ("install", {}), ("promote", {"tree": "v2"}), ("stage", {"tree": "v2"}), ("promote", {}),
    *[("install", {"tree": name}) for name in ("..", "a/b", "absent", "V1", "v1\nv2", "")],
    ("stage", {**STAGE, "tree": "v2", "kind": "other"}), ("stage", {**STAGE, "tree": "v2", "script": "a\nkind=b"}),
])
def test_a_value_that_the_stub_would_not_take_is_never_written(action, arguments, store: Path) -> None:
    _run(store, "install v1")
    files = _files(store)
    with pytest.raises(ls.LauncherStateError), ls.locked(store) as held:
        ls.write(held, action, **arguments)
    assert _files(store) == files


def _prune(store: Path, tmp_path: Path) -> list:
    update._prune_old_versions(store, keep_last=1, dry_run=False, audit_log=tmp_path / "audit.ndjson",
                               registry_path=tmp_path / "none.json", pin_scan_roots=[str(tmp_path / "none")])
    return sorted(path.name for path in (store / "versions").iterdir())


def test_the_cleanup_keeps_what_the_launcher_names(store: Path, tmp_path: Path) -> None:
    _run(store, "install v1", *(step for n in (1, 2, 3, 4) for step in (f"stage v{n}", "promote")),
         "install v6", "stage 1.2.3")
    shutil.copytree(store / "versions" / "1.2.3", store / "versions" / "v1.2.3")  # the same name to the cleanup
    # v2, v3 and v4 are the last promotions, v6 is launcher-tree and v9 the newest; v1 is the fourth promotion back
    assert _prune(store, tmp_path) == ["1.2.3", "v1.2.3", "v2", "v3", "v4", "v6", "v9"]


def test_without_launcher_files_the_cleanup_does_what_it_did(store: Path, tmp_path: Path) -> None:
    assert _prune(store, tmp_path) == ["v9"] and sorted(path.name for path in store.iterdir()) == ["bin", "versions"]
    assert [path.name for path in (store / "bin").iterdir()] == [Path(ls.LOCK).name]


def test_no_launcher_write_comes_between_the_reading_and_the_removal(store: Path, tmp_path: Path, monkeypatch) -> None:
    """An install that stopped after its intent names no release yet: a cleanup that went on would remove the target."""
    now, point = functools.partial(ls.locked, timeout=0), ls._point
    monkeypatch.setattr(ls, "locked", now)
    monkeypatch.setattr(ls, "_point", lambda *args: (len(_prune(store, tmp_path)) == 10 or pytest.fail("removed"), point(*args)))
    _run(store, "install v2")
    event = json.loads((tmp_path / "audit.ndjson").read_text())
    assert event["event_type"] == "central_install_prune_aborted" and event["source"] == str(store / ls.LOCK)
    monkeypatch.setattr(ls, "_point", point)
    removed, remove = [], shutil.rmtree

    def busy(path) -> None:
        with pytest.raises(ls.LauncherLocked), now(store):
            pass
        removed.append(remove(path))

    monkeypatch.setattr(update.shutil, "rmtree", busy)
    assert _prune(store, tmp_path) == ["v2", "v9"] and len(removed) == 8
    _run(store, "install v9")  # the lock is free again


def test_a_dry_run_takes_no_lock_and_a_lock_that_cannot_be_made_removes_nothing(store: Path, capsys) -> None:
    with ls.locked(store):
        update._prune_old_versions(store, keep_last=9, dry_run=True, registry_path=store / "none", pin_scan_roots=[str(store / "none")])
    assert "Would prune" in capsys.readouterr().out
    shutil.rmtree(store / "bin")
    (store / "bin").write_text("a file, no folder")
    assert len(_prune(store, store.parent)) == 10 and "ABORTED" in capsys.readouterr().err


@pytest.mark.parametrize("name, change", [
    (ls.HISTORY, lambda first, *rest: [first, b"{torn\n", *rest]), (ls.HISTORY, lambda _first, *rest: rest),
    (ls.HISTORY, lambda first, *rest: [first.replace(b'"kind":null', b'"kind":3'), *rest]),
    (ls.HISTORY, lambda first, *rest: [first.replace(b'"intent"', b"null"), *rest]), (ls.HISTORY, lambda *_: []),
    (ls.HISTORY, None), (ls.TREE, None), (ls.TREE, lambda *_: [b"v1\nv2\n"]), (ls.CANARY, lambda *_: [b"tree=v2\n"]),
])
def test_the_cleanup_removes_nothing_when_the_state_is_unusable(name, change, store: Path, tmp_path: Path) -> None:
    _run(store, "install v1", "stage v2")
    lines = (store / ls.HISTORY).read_bytes().splitlines(keepends=True)
    (store / name).write_bytes(b"".join(change(*lines))) if change else (store / name).unlink()
    assert len(_prune(store, tmp_path)) == 10
    assert json.loads((tmp_path / "audit.ndjson").read_text())["event_type"] == "central_install_prune_aborted"
