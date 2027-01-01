"""``vnx launcher``: a promotion needs the evidence of its night (ADR-111 decisions 3 and 4)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import launcher_promotion as promotion
import launcher_state as ls
import test_launchd_stub as stub
import test_launcher_canary_run as canary_run
import test_launcher_state as state

ENTRANCES = {"pip": [sys.executable, "-m", "vnx_cli.main"], "bin": ["bash", str(stub.REPO / "bin" / "vnx")]}
STAGED, EARLIER = "2020-01-02T00:00:00Z", "2020-01-01T00:00:00Z"  # far past: no test waits for the clock
GOOD = {"staging_id": "s", "tree": "v2", "project_id": stub.PROJECT, "script": stub.SCRIPT, "exit_code": 0,
        "started_at": "2020-01-03T04:00:00Z", "ended_at": "2020-01-03T04:01:00Z", "end_line": True}


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """Releases v1 and v2 with the real launcher; v1 is installed and v2 is staged."""
    home = stub._store(tmp_path, tree=None, real=True)
    stub._project(tmp_path, home, pin="1")
    state._run(home / ".vnx-system", "install v1")
    _stage(home / ".vnx-system", "v2")
    return home / ".vnx-system"


def _stage(store: Path, tree: str, kind: str = "release") -> None:
    state._run(store, f"stage {tree}", kind=kind)
    path = store / ls.CANARY
    path.write_text(re.sub("staged_at=.*", f"staged_at={STAGED}", path.read_text()))


def _line(store: Path, **changes) -> None:
    """One line of evidence for the canary of now; a value of ``...`` leaves the field out."""
    row = {**GOOD, "staging_id": ls.read_canary(store).staging_id, **changes}
    ls.append_line(store, store / ls.RUNS, {name: value for name, value in row.items() if value is not ...})


def _vnx(store: Path, *args: str, entrance: str = "pip") -> tuple:
    env = {name: value for name, value in os.environ.items() if not name.startswith("VNX_")}
    env.update(HOME=str(store.parent), VNX_HOME_ROOT=str(store), PYTHONPATH=str(stub.REPO),
               VNX_PROJECT_ROOT=str(store.parent.parent / "checkout"), VNX_DATA_DIR=str(store.parent / "data"),
               VNX_DATA_DIR_EXPLICIT="1", VNX_CLI_RECORDED=str(os.getpid()))
    done = subprocess.run([*ENTRANCES[entrance], "launcher", *args], cwd=stub.REPO, env=env, text=True,
                          capture_output=True, timeout=120)
    return done.returncode, done.stdout, done.stderr


def _refused(store: Path, match: str, action: str = "promote") -> None:
    """Refused, in a dry run too, and every file of the store is byte for byte the same."""
    files = state._files(store)
    for dry_run in (True, False):
        with pytest.raises(ls.LauncherStateError, match=match):
            promotion.change(store, action, dry_run=dry_run)
        assert state._files(store) == files


def _launcher(store: Path) -> str:
    """The release whose launcher the real stub starts for a job that is not the canary."""
    done = stub._start(store.parent, stub.PROJECT, "scripts/other.py", VNX_LAUNCHER_EXPLAIN="1")
    return Path(stub._handed_over(done)["tree"]).name


@pytest.mark.parametrize("entrance", ENTRANCES)
def test_a_real_night_is_promoted_and_the_other_jobs_follow(entrance, store: Path) -> None:
    canary_run._job(store.parent, "", "scripts/other.py", release="v1")
    canary_run._job(store.parent, f"print({canary_run.END!r})\n", release="v1")  # the pin of the project
    assert "no canary has run yet" in _vnx(store, "status", entrance=entrance)[1] and _launcher(store) == "v1"
    assert canary_run._finish(canary_run._start(store.parent)) == (0, "")
    assert set(canary_run._evidence(store.parent)) == set(GOOD)
    files = state._files(store)
    code, out, _ = _vnx(store, "status", entrance=entrance)
    assert code == 0 and f"candidate: v2 (release), since {STAGED}\n  can be promoted" in out
    code, out, _ = _vnx(store, "promote", "--dry-run", entrance=entrance)
    assert (code, out) == (0, "[dry-run] promote: launcher-tree goes from v1 to v2\n") and state._files(store) == files
    code, out, _ = _vnx(store, "promote", entrance=entrance)
    assert (code, out) == (0, "promote: launcher-tree goes from v1 to v2\n[ok] launcher-tree names v2 (was v1)\n")
    assert state._shown(store) == ("v2", None) and _launcher(store) == "v2"
    files = state._files(store)
    code, out, err = _vnx(store, "promote", entrance=entrance)
    assert (code, out) == (1, "") and len([line for line in err.splitlines() if "needs a canary" in line]) == 1
    for wrong in ([], ["promote", "--force"], ["remove"]):
        assert _vnx(store, *wrong, entrance=entrance)[0] == 2
    assert state._files(store) == files


WRONG = {
    "staged_at": ["soon", "2020-01-02T00:00:00", "2020-01-04T00:00:00Z"],  # of the canary file, not of the line
    "staging_id": ["s-0", 7, ""], "tree": ["v1", 2], "project_id": ["other", 1], "script": ["scripts/other.py", 1],
    "started_at": [STAGED, EARLIER, "2020-01-03T04:02:00Z", "2020-01-03T04:00:00", "2020-01-03", "soon", 1577934000],
    "ended_at": ["9999-01-01T00:00:00Z", "2020-01-03T04:01:00", 1577934000],
    "exit_code": [1, 143, "0", False, 0.0], "end_line": [False, 1, "true"],
}


@pytest.mark.parametrize("name, value", [(name, value) for name in WRONG for value in (*WRONG[name], *((None, ...) if name in GOOD else ()))])
def test_a_field_with_any_other_value_refuses(name, value, store: Path) -> None:
    _line(store, **{name: value} if name in GOOD else {})
    if name == "staged_at":
        (store / ls.CANARY).write_text((store / ls.CANARY).read_text().replace(STAGED, value))
    _refused(store, "holds no run of v2" if value == "s-0" else
             "line 1 is no line of evidence" if name == "staging_id" else f"line 1 .* is no evidence: .*{name}")


@pytest.mark.parametrize("steps", [["stage v2"], ["cancel", "stage v2"]])
def test_the_run_of_a_replaced_or_cancelled_staging_does_not_count(steps, store: Path) -> None:
    _line(store)
    state._run(store, *steps)
    _refused(store, "holds no run of v2")


def test_the_newest_run_decides(store: Path) -> None:
    _line(store)
    _line(store, exit_code=3)
    _refused(store, "line 2 .* the newest run of v2, is no evidence: exit_code is 3")
    _line(store)
    _line(store, staging_id="s-0", exit_code=3)  # the run of another staging
    promotion.change(store, "promote")
    assert state._shown(store) == ("v2", None)


@pytest.mark.parametrize("content, match", [
    (None, "no canary has run yet"), (lambda _good: b"", "holds no run"), (lambda good: good[:-1], "holds no run"),
    (lambda good: good + b"{broken\n" + good, "line 2 is no line of evidence"),
    (lambda good: good + b"\xff\n", "line 2 is no line of evidence"), (lambda good: b"[]\n" + good, "line 1 is no line"),
    (lambda good: good + b'{"a":' * 200_000 + b"\n", "launcher-canary-runs"), ("folder", "cannot be read"),
    (lambda good: good + b'{"staging_id":', None),  # a torn line, as it is and as the next writer closes it
    (lambda good: good + b'{"staging_id":' + ls.TORN_TAIL_CLOSED + b"\n", None),
])
def test_only_a_torn_line_of_the_ledger_is_passed_over(content, match, store: Path) -> None:
    _line(store)
    path = store / ls.RUNS
    good = path.read_bytes()
    path.unlink()
    if content == "folder":
        path.mkdir()
    elif content:
        path.write_bytes(content(good))
    if match:
        return _refused(store, match)
    promotion.change(store, "promote")
    assert state._shown(store) == ("v2", None)


def test_a_migration_canary_gets_its_promotion_on_the_same_tree(store: Path) -> None:
    promotion.change(store, "cancel")
    _stage(store, "v1", "migration")
    _line(store, tree="v1")
    promotion.change(store, "promote")
    done = state._history(store)[-1]
    assert [done[name] for name in ("phase", "action", "kind", "old_tree", "new_tree")] == ["done", "promote", "migration", "v1", "v1"]
    assert state._shown(store) == ("v1", None)


def test_of_two_promotes_at_the_same_time_one_works(store: Path) -> None:
    _line(store)
    with ThreadPoolExecutor() as pool:
        ended = sorted(pool.map(lambda _: _vnx(store, "promote"), range(2)))
    assert [code for code, _, _ in ended] == [0, 1] and "needs a canary" in ended[1][2]
    assert [row["phase"] for row in state._history(store) if row["action"] == "promote"] == ["intent", "done"]


@pytest.mark.parametrize("place, phases", [("intent", ["intent", "put_back", "intent", "done"]),
                                           ("between", ["intent", "finished"]), ("pointer", ["intent", "finished"])])
def test_the_next_promote_closes_one_that_stopped(place, phases, store: Path) -> None:
    _line(store)
    state._stop(store, "promote", place)
    assert promotion.status(store)["stopped"]["phase"] == phases[1]
    assert f"the next write closes it as {phases[1]}" in _vnx(store, "status")[1]
    promotion.change(store, "promote", dry_run=True)
    promotion.change(store, "promote")
    assert [row["phase"] for row in state._history(store) if row["action"] == "promote"] == phases
    assert state._shown(store) == ("v2", None)


def test_no_staging_comes_between_the_evidence_and_the_write(store: Path, monkeypatch) -> None:
    _line(store)
    code = ("import sys, launcher_state as ls\nwith ls.locked(sys.argv[1], timeout=0.1) as held:\n"
            f"    ls.write(held, 'stage', tree='v1', **{state.STAGE!r})")
    env, read, tried = {**os.environ, "PYTHONPATH": os.path.dirname(ls.__file__)}, promotion.evidence, []

    def then_stage(*args) -> dict:
        found = read(*args)
        tried.append(subprocess.run([sys.executable, "-c", code, store], env=env, capture_output=True, text=True).stderr)
        return found

    monkeypatch.setattr(promotion, "evidence", then_stage)
    promotion.change(store, "promote")
    assert len(tried) == 1 and "LauncherLocked" in tried[0]
    assert [row["action"] for row in state._history(store)][-3:] == ["stage", "promote", "promote"]


def test_rollback_goes_one_promotion_back_and_status_says_so(store: Path) -> None:
    _line(store)
    promotion.change(store, "promote")
    _refused(store, "promotion before the last one", "rollback")
    for tree in ("v1", "v2"):
        _stage(store, tree)
        _line(store, tree=tree)
        promotion.change(store, "promote")
    state._stop(store, "rollback", "pointer")
    promotion.change(store, "rollback")  # finishes the one that stopped, and goes no further back
    assert state._shown(store) == ("v1", None) and len(ls.promotions(store)) == 2
    assert _vnx(store, "rollback")[:2] == (
        0, "rollback: launcher-tree goes from v1 to v2\n[ok] launcher-tree names v2 (was v1)\n")
    out = _vnx(store, "status")[1]
    assert "launcher-tree: v2 (rollback, " in out and out.count("promotion: v2 (release)") == out.count("promotion: ") == 1


def test_cancel_names_both_trees_and_a_dry_run_changes_nothing(store: Path) -> None:
    files = state._files(store)
    said = "cancel: the candidate v2 goes, launcher-tree stays at v1\n"
    assert _vnx(store, "cancel", "--dry-run")[:2] == (0, f"[dry-run] {said}") and state._files(store) == files
    assert _vnx(store, "cancel")[:2] == (0, f"{said}[ok] the candidate v2 is gone, launcher-tree names v1\n")
    assert state._shown(store) == ("v1", None)


def test_status_takes_no_lock_and_writes_nothing(store: Path) -> None:
    files = state._files(store)
    with ls.locked(store):
        code, out, err = _vnx(store, "status", "--json")
    seen = json.loads(out)
    assert (code, seen["launcher_tree"], seen["candidate"]["tree"], seen["stopped"]) == (0, "v1", "v2", None), err
    assert state._files(store) == files
    (store / ls.HISTORY).write_text("no json\n")
    code, out, err = _vnx(store, "status")
    assert (code, out) == (1, "") and len([line for line in err.splitlines() if "launcher-history.ndjson cannot be read" in line]) == 1
    empty = store.parent / "empty"
    empty.mkdir()
    assert "launcher-tree: none" in _vnx(empty, "status")[1] and not list(empty.iterdir())
