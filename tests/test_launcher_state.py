"""The launcher pointers, their history, their repair and the cleanup that keeps their releases (ADR-111 decision 3)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / "scripts" / "lib")]

import launcher_state as ls
import vnx_cli.commands.update as update
from test_launchd_stub import CANARY, FAKE, LAUNCHER, PROJECT, SCRIPT, _canary, _handed_over, _start, _store

STAGE = {"kind": "release", "project_id": PROJECT, "script": SCRIPT}
REFUSED = (ls.LauncherStateError, OSError)


def _releases(store: Path, *names: str) -> Path:
    for age, name in enumerate(names):
        (store / "versions" / name / LAUNCHER).parent.mkdir(parents=True)
        (store / "versions" / name / LAUNCHER).write_text("", encoding="utf-8")
        os.utime(store / "versions" / name, (1_700_000_000 + age, 1_700_000_000 + age))
    return store


@pytest.fixture
def store(tmp_path: Path) -> Path:
    return _releases(tmp_path / "store", *(f"v{n}" for n in range(1, 10)))


def _do(store: Path, action: str, tree: str = "", **changes: str) -> dict:
    arguments = {"install": {"tree": tree}, "stage": {"tree": tree, **STAGE, **changes}}.get(action, {})
    with ls.locked(store) as held:
        return ls.write(held, action, **arguments)


def _run(store: Path, *steps: str) -> None:
    for step in steps:
        _do(store, *step.split())


def _files(store: Path) -> dict:
    return {str(p): p.read_bytes() for p in store.rglob("*") if p.is_file() and not p.name.endswith(".lock")}


def _history(store: Path) -> list:
    return [json.loads(line) for line in (store / ls.HISTORY).read_text().splitlines()]


def _shown(store: Path) -> tuple:
    tree = ls.read_tree(store) if (store / ls.TREE).exists() else None
    canary = ls.read_canary(store)
    return tree, canary and canary.tree


def _promoted(store: Path) -> list:
    return [row["new_tree"] for row in ls.promotions(store)]


# --- reading: the stub and the module give one answer ---

@pytest.mark.parametrize("tree", [
    "v1\n", "v1", None, "", "\n", "v1\nv2\n", "v1\n\n", "..\n", ".\n", "/\n", "v1/../v2\n", "v1\r\n",
    "absent\n", "out\n", "./v2\n", "v1..2\n", "bare\n",
])
def test_the_stub_and_the_module_agree_on_launcher_tree(tree, tmp_path: Path) -> None:
    home = _store(tmp_path, tree)
    versions = home / ".vnx-system" / "versions"
    shutil.copytree(versions / "v1", tmp_path / "outside")
    os.symlink(tmp_path / "outside", versions / "out")
    shutil.copytree(versions / "v1", versions / "v1..2")
    (versions / "bare").mkdir()
    stub = _start(home)
    if stub.returncode == 0:
        assert ls.read_tree(home / ".vnx-system") == "v1" == Path(_handed_over(stub)["tree"]).name
        return
    with pytest.raises(ls.LauncherFileInvalid) as caught:
        ls.read_tree(home / ".vnx-system")
    assert stub.returncode == 78 and caught.value.path.name == "launcher-tree" and caught.value.reason


@pytest.mark.parametrize("canary", [
    _canary(), _canary(kind="migration").rstrip("\n"), _canary(staged_at="a=b"), None,
    "", *[_canary(**{key: None}) for key in CANARY], *[_canary(**{key: ""}) for key in CANARY],
    _canary(extra="1"), _canary() + "tree=v2\n", _canary() + "\n", _canary() + "junk\n",
    _canary(kind="other"), _canary(tree=" v2"), _canary().replace("tree=", "tree ="),
    _canary().replace("\n", "\r\n"), _canary(staging_id="s\r1"), _canary(project_id=None) + "tree=v2\n",
    "directory", "dead link", _canary(tree=".."), _canary(tree="v1/../v2"), _canary(tree="absent"),
])
def test_the_stub_and_the_module_agree_on_launcher_canary(canary, tmp_path: Path) -> None:
    special = canary in ("directory", "dead link")
    home = _store(tmp_path, canary=None if special else canary)
    path = home / ".vnx-system" / ls.CANARY
    if special:
        path.mkdir() if canary == "directory" else path.symlink_to(tmp_path / "gone")
    stub = _start(home)
    if stub.returncode == 0 and not stub.stderr:
        found = ls.read_canary(home / ".vnx-system")
        assert _handed_over(stub)["VNX_CANARY_TREE"] == (found.tree if found else "unset")
        return
    with pytest.raises(ls.LauncherFileInvalid) as caught:
        ls.read_canary(home / ".vnx-system")
    assert caught.value.path == path and caught.value.reason


# --- repair: every row of the table in decision 3, stopped at both places ---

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
    append = ls._append

    def fail(*_args):
        raise OSError("stopped")

    def no_end(where, row):
        return append(where, row) if row["phase"] == "intent" else fail()

    with pytest.MonkeyPatch.context() as patch, pytest.raises(OSError, match="stopped"):
        for name in {"intent": ("_put", "_remove"), "between": ("_remove",), "pointer": ()}[place]:
            patch.setattr(ls, name, fail)
        patch.setattr(ls, "_append", no_end)
        _run(store, step)


@pytest.mark.parametrize("row", ROWS)
@pytest.mark.parametrize("place", ["intent", "pointer"])
def test_the_next_call_closes_a_write_that_stopped(row, place, store: Path) -> None:
    before, step, without, with_it = ROWS[row]
    _run(store, *before)
    _stop(store, step, place)
    lines = _history(store)
    assert _shown(store) == (without if place == "intent" else with_it)

    seen = []
    with pytest.MonkeyPatch.context() as patch:  # what the pointers show when the own work of the next call starts
        plan = ls._plan
        patch.setattr(ls, "_plan", lambda where, *rest: seen.append(_shown(where)) or plan(where, *rest))
        _run(store, "install v9")
    assert seen == [without if place == "intent" else with_it]
    after = _history(store)
    end = {**lines[-1], "phase": "put_back" if place == "intent" else "finished", "at": after[len(lines)]["at"]}
    assert after[:len(lines) + 1] == [*lines, end]
    assert [line["phase"] for line in after[len(lines) + 1:]] == ["intent", "done"]
    assert _shown(store)[0] == "v9"


@pytest.mark.parametrize("kind, place", [("release", "between"), ("migration", "intent"), ("migration", "between")])
def test_a_promote_that_reached_the_tree_is_finished_and_removes_the_canary(kind, place, store: Path) -> None:
    candidate = "v1" if kind == "migration" else "v2"
    _run(store, "install v1")
    _do(store, "stage", candidate, kind=kind)
    _stop(store, "promote", place)
    assert _shown(store) == (candidate, candidate)
    assert "launcher promotion" in " ".join(ls.protected_trees(store)[candidate])  # counted before the repair
    with pytest.raises(ls.LauncherRefused, match="needs a canary"):
        _run(store, "cancel")
    assert _shown(store) == (candidate, None) and _promoted(store) == [candidate]
    assert _history(store)[-1]["phase"] == "finished" and _history(store)[-1]["kind"] == kind


@pytest.mark.parametrize("row", [name for name in ROWS if name != "first install"])
def test_a_pointer_changed_by_hand_after_an_intent_is_refused(row, store: Path) -> None:
    before, step, without, with_it = ROWS[row]
    _run(store, *before)
    _stop(store, step, "intent")
    canary = step.split()[0] in ("stage", "cancel")
    (store / ls.CANARY if canary else store / ls.TREE).write_text(_canary(tree="v8") if canary else "v8\n")
    files = _files(store)
    with pytest.raises(ls.LauncherRefused, match="changed by hand") as caught:
        _run(store, "install v9")
    assert all(repr(value) in str(caught.value) for value in (without[canary], with_it[canary]))
    assert _files(store) == files
    with pytest.raises(ls.LauncherRefused):
        ls.protected_trees(store)


def test_a_torn_last_line_counts_as_not_written_and_the_next_write_starts_its_own(store: Path) -> None:
    _run(store, "install v1")
    whole = (store / ls.HISTORY).read_bytes()
    for torn in (b'{"at":', whole.splitlines()[0]):  # also a whole intent that only lacks its newline
        (store / ls.HISTORY).write_bytes(whole + torn)
        assert ls.protected_trees(store) == {"v1": ["named in launcher-tree"]}
        _run(store, "install v2")
        assert (store / ls.HISTORY).read_bytes().startswith(whole + torn + ls.TORN_TAIL_CLOSED + b"\n")
        assert _shown(store) == ("v2", None)
        _run(store, "install v1")


def test_an_intent_that_cannot_be_synced_stops_before_the_pointer(store: Path, monkeypatch) -> None:
    _run(store, "install v1")

    def no_sync(_descriptor):
        raise OSError("no sync")

    with monkeypatch.context() as patch, pytest.raises(OSError, match="no sync"):
        patch.setattr(os, "fsync", no_sync)
        _run(store, "install v2")
    assert _shown(store) == ("v1", None)


# --- the list of promotions, the lock and the arguments ---

def test_a_rollback_walks_the_promotions_that_count_and_stops_at_the_first(store: Path) -> None:
    _run(store, "install v1", "stage v2", "promote", "stage v8", "cancel", "install v7", "stage v3", "promote",
         "stage v9", "stage v8", "cancel", "stage v4", "promote")
    ids = [row["staging_id"] for row in _history(store) if row["action"] == "stage" and row["phase"] == "done"]
    assert len(set(ids)) == 6 and all(part.isalnum() for sid in ids for part in sid.split("-"))
    assert _promoted(store) == ["v2", "v3", "v4"]
    for left in (["v2", "v3"], ["v2"]):
        _run(store, "rollback")
        assert (_shown(store), _promoted(store)) == ((left[-1], None), left)
    files = _files(store)
    with pytest.raises(ls.LauncherRefused, match="promotion before the last one"):
        _run(store, "rollback")
    assert _files(store) == files


def test_two_processes_cannot_hold_the_lock_and_a_write_needs_it(store: Path) -> None:
    code = ("import sys, launcher_state as ls\n"
            "try:\n    with ls.locked(sys.argv[1], timeout=0.1): print('held')\n"
            "except ls.LauncherLocked as exc: print(exc)\n")

    def other() -> str:
        env = {**os.environ, "PYTHONPATH": str(REPO / "scripts" / "lib")}
        return subprocess.run([sys.executable, "-c", code, str(store)], env=env, text=True, capture_output=True,
                              check=True, timeout=60).stdout

    with ls.locked(store) as held:
        assert "still held by another process" in other()
    assert other() == "held\n"
    for no_lock in (held, store, None):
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
    with ls.locked(store) as held, pytest.raises(ls.LauncherStateError):
        ls.write(held, action, **arguments)
    assert _files(store) == files


# --- the cleanup ---

def _prune(store: Path, tmp_path: Path) -> list:
    update._prune_old_versions(store, keep_last=1, dry_run=False, audit_log=tmp_path / "audit.ndjson",
                               registry_path=tmp_path / "none.json", pin_scan_roots=[str(tmp_path / "none")])
    return sorted(path.name for path in (store / "versions").iterdir())


def test_the_cleanup_keeps_what_the_launcher_names(store: Path, tmp_path: Path) -> None:
    _releases(store, "1.2.3")
    os.utime(store / "versions" / "1.2.3", (1, 1))
    _run(store, *(f"{step} v{n}".strip() if step != "promote" else step for n in (1, 2, 3, 4)
                  for step in (["install"] if n == 1 else []) + ["stage", "promote"]), "install v6", "stage 1.2.3")
    # v2, v3, v4: promotions; v6: launcher-tree; 1.2.3: the canary; v9: the newest. v1 is the fourth promotion back.
    assert _prune(store, tmp_path) == ["1.2.3", "v2", "v3", "v4", "v6", "v9"]
    (store / "versions" / "1.2.3").rename(store / "versions" / "v1.2.3")
    os.utime(store / "versions" / "v1.2.3", (1, 1))
    assert "1.2.3" in update._load_launcher_trees(_releases(store, "1.2.3"))  # the name that v1.2.3 is compared by
    assert "v1.2.3" in _prune(store, tmp_path)


def test_without_launcher_files_the_cleanup_does_what_it_did(store: Path, tmp_path: Path) -> None:
    assert ls.protected_trees(store) == {} and ls.promotions(store) == []
    assert _prune(store, tmp_path) == ["v9"]
    assert not (store / "bin").exists() and not (store / "state").exists()


@pytest.mark.parametrize("damage", ["bad line", "wrong field", "end without intent", "unknown phase", "no history",
                                    "empty history", "history is a folder", "no tree", "bad tree", "bad canary"])
def test_the_cleanup_removes_nothing_when_the_state_is_unusable(damage, store: Path, tmp_path: Path) -> None:
    _run(store, "install v1", "stage v2")
    history = store / ls.HISTORY
    first, *rest = history.read_bytes().splitlines(keepends=True)
    lines = {"bad line": [first, b"{torn\n", *rest], "wrong field": [first.replace(b'"kind":null', b'"kind":3'), *rest],
             "end without intent": rest, "unknown phase": [first.replace(b'"intent"', b"null"), *rest],
             "empty history": []}.get(damage)
    if lines is not None:
        history.write_bytes(b"".join(lines))
    elif damage in ("no history", "history is a folder"):
        history.unlink()
        damage == "no history" or history.mkdir()
    elif damage == "no tree":
        (store / ls.TREE).unlink()
    else:
        (store / {"bad tree": ls.TREE, "bad canary": ls.CANARY}[damage]).write_text("v1\nv2\n")
    assert len(_prune(store, tmp_path)) == 9
    assert json.loads((tmp_path / "audit.ndjson").read_text())["event_type"] == "central_install_prune_aborted"
