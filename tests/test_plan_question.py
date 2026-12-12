"""P10 (plan-gate-alleen-voor-architectuur): a track is architecture only with a named design question,
and nothing but a person moves its scope. Real migrated store, real door; only the model lane is faked."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_p3_plan_gate_door_rules import SEVERITY, _assert, _env, _spec, door, sd  # noqa: E402,F401
from test_plan_scope import (  # noqa: E402,F401
    PID, _add_deliverable, _cli, _door_store, _fire_at, _make_track, _meta, _open_plan_blocker,
    _plan_rows, _restore_environ, _scope_changes, _seat_report, _show, gate, state_dir,
)

import tracks  # noqa: E402

Q = "How does the door learn which lane is sandboxed?"
_ADD = ("horizon", "add", "t", "T", "shipped", "--plan-scope")
_SET = ("horizon", "set-plan-scope", "t")


@pytest.fixture
def check(sd, monkeypatch):
    """The door's track-link verdict in one enforcement mode."""
    def run(track_id, mode, waived=None, **spec):
        monkeypatch.setenv("VNX_PLAN_GATE_ENFORCE", mode)
        return door._check_track_link_verdict(_spec(track_id, **spec), state_dir=sd, waived_guarantees=waived)
    return run


@pytest.mark.parametrize("scope, flags, text", [
    ("architecture", (), "new functionality or a large change"),
    ("architecture", ("--plan-question", ""), "use --plan-scope light"),
    ("architecture", ("--plan-question", " \n "), "use --plan-scope light"),
    ("light", ("--plan-question", Q), "--plan-question belongs to architecture"),
])
def test_add_with_a_scope_and_question_that_do_not_match_creates_nothing(state_dir, scope, flags, text):
    rc, _, err = _cli(state_dir, *_ADD, scope, *flags)
    assert rc == 2 and text in err
    assert tracks.get_track(state_dir, "t", PID) is None


def test_add_architecture_with_a_question_stores_seeds_and_shows_it(state_dir):
    rc, _, err = _cli(state_dir, *_ADD, "architecture", "--plan-question", f"  {Q}\n")
    assert rc == 0, err
    assert _meta(state_dir, "t")["plan_question"] == Q
    assert _open_plan_blocker(state_dir, "t")
    assert _show(state_dir, "t")["plan_question"] == Q
    assert f"question : {Q}" in _cli(state_dir, "horizon", "show", "t")[1]


def test_set_plan_scope_up_needs_a_question_and_down_keeps_it(state_dir):
    _make_track(state_dir, "t", {"plan_scope": "light"})
    rc, _, err = _cli(state_dir, *_SET, "architecture", "--reason", "r")
    assert rc == 2 and "new functionality or a large change" in err
    assert _scope_changes(state_dir, "t") == [] and _plan_rows(state_dir, "t") == []
    assert _cli(state_dir, *_SET, "light", "--reason", "r", "--plan-question", Q)[0] == 2
    assert _cli(state_dir, *_SET, "architecture", "--reason", "r", "--plan-question", Q)[0] == 0
    assert _open_plan_blocker(state_dir, "t")
    assert _cli(state_dir, *_SET, "light", "--reason", "settled")[0] == 0
    meta = _meta(state_dir, "t")
    assert (meta["plan_scope"], meta["plan_question"]) == ("light", Q)


@pytest.mark.parametrize("stored", [None, 7, " "])
def test_an_existing_architecture_track_without_a_question_is_shown_not_refused(state_dir, stored):
    meta = {"plan_scope": "architecture"} if stored is None else {"plan_scope": "architecture", "plan_question": stored}
    _make_track(state_dir, "t", meta, seed=True)
    rc, out, _ = _cli(state_dir, "horizon", "show", "t")
    assert rc == 0 and "no design question recorded" in out
    assert _show(state_dir, "t")["plan_question"] is None


def test_the_question_is_at_the_top_of_the_plan_the_seat_reads(gate, state_dir):
    tracks.set_plan_scope(state_dir, "feat-gate", PID, "architecture", old_scope="architecture", reason="r", question=Q)
    read = []
    assert gate(lambda _p, _m, text, _d: read.append(text) or _seat_report("pass")).decision == "PASS"
    assert f"Design question: {Q}\n\n## Problem\nA plan." in read[0]


@pytest.mark.parametrize("path, task_class", [
    ("scripts/lib/worker_permissions.py", None), ("schemas/migrations/0099_x.sql", None),
    ("docs/modules/worker-permissions.md", None), ("docs/core/HORIZON_PLANNING.md", "03_refactoring"),
])
def test_a_build_dispatch_leaves_a_light_track_light(tmp_path, monkeypatch, path, task_class):
    store = _door_store(tmp_path, monkeypatch)
    _make_track(store, "feat-door", {"plan_scope": "light"})
    rc, worker = _fire_at(store, [path], "20261212-light", task_class=task_class)
    assert rc == 0
    worker.assert_called_once()
    assert _meta(store, "feat-door")["plan_scope"] == "light"
    assert _plan_rows(store, "feat-door") == [] and _scope_changes(store, "feat-door") == []


def test_a_refactor_deliverable_leaves_both_tracks_light(state_dir, tmp_path, monkeypatch):
    from conftest import pin_vnx_data_dir
    pin_vnx_data_dir(monkeypatch, tmp_path / "data")
    for track in ("t", "t2"):
        _make_track(state_dir, track, {"plan_scope": "light"})
    rc, out, err = _add_deliverable(state_dir, "t", "Refactor", "--task-class", "03_refactoring")
    assert rc == 0, err
    dlv = out.splitlines()[0].split(": ", 1)[1]
    assert _cli(state_dir, "deliverable", "retarget", dlv, "--objective", "t2", "--reason", "r")[0] == 0
    for track in ("t", "t2"):
        assert _meta(state_dir, track)["plan_scope"] == "light" and _plan_rows(state_dir, track) == []


def test_the_door_judges_a_light_track_with_an_open_blocker_by_its_stored_scope(sd, check):
    _make_track(sd, "t", {"plan_scope": "light"}, seed=True)
    assert check("t", "required") is None


def test_an_open_oi_plan_still_refuses_a_build_on_an_architecture_track(sd, check):
    _make_track(sd, "t", {"plan_scope": "architecture"}, seed=True)
    _assert(check("t", "required"), "plan-gate-unresolved", "blocking")


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_new_functionality_without_a_track_is_refused(check, mode):
    verdict = check(None, mode, paths=("docs/x.md",), task_class="01_code_generation")
    _assert(verdict, "plan_gate_track_unlinked", SEVERITY[mode])
    assert "new functionality needs a track" in verdict.message


@pytest.mark.parametrize("mode, task_class, tags", [
    ("off", "01_code_generation", ()), ("required", "01_code_generation", ("no-track:spike",)),
    ("required", "05_debugging", ()), ("required", "03_refactoring", ()),
])
def test_every_other_unlinked_dispatch_passes_as_today(check, caplog, mode, task_class, tags):
    waived = []
    with caplog.at_level(logging.INFO):
        verdict = check(None, mode, waived=waived, task_class=task_class, tags=tags)
    _assert(verdict, "track_unlinked", "warn")
    assert any("no-track escape" in r.getMessage() for r in caplog.records) == bool(tags)
    assert any(w["source"] == (tags[0] if tags else "track_unlinked") for w in waived)


_BUILD = "Implement a new endpoint for the export."


@pytest.fixture
def fire(tmp_path, monkeypatch):
    """One real door fire without a track: (rc, worker, track verdict, booked task class)."""
    store = _door_store(tmp_path, monkeypatch)
    build, taken = door.build_runtime_snapshot, []

    def recorded(*args, **kwargs):
        taken.append(build(*args, **kwargs))
        return taken[-1]

    monkeypatch.setattr(door, "build_runtime_snapshot", recorded)

    def run(mode, instruction, **spec):
        monkeypatch.setenv("VNX_PLAN_GATE_ENFORCE", mode)
        rc, worker = _fire_at(store, ["docs/x.md"], "20261212-unlinked", None, text=instruction, **spec)
        verdict = next(v for v in taken[-1].constraint_verdicts if "unlinked" in v.code)
        return rc, worker, verdict, taken[-1].task_class
    return run


@pytest.mark.parametrize("mode", ["required", "advisory"])
def test_an_undeclared_build_without_a_track_is_refused(fire, mode):
    rc, worker, verdict, _ = fire(mode, _BUILD)
    _assert(verdict, "plan_gate_track_unlinked", SEVERITY[mode])
    for part in ("declares no task_class", "01_code_generation", "link it to a track", "no-track:<reason>"):
        assert part in verdict.message
    assert (rc == 0, worker.called) == ((mode == "advisory"),) * 2


def test_an_undeclared_build_with_a_no_track_tag_passes(fire):
    rc, worker, verdict, _ = fire("required", _BUILD, tags=("no-track:spike",))
    _assert(verdict, "track_unlinked", "warn")
    assert rc == 0 and worker.called


@pytest.mark.parametrize("instruction, booked", [
    (_BUILD, "01_code_generation"), ("Change the code.", "01_code_generation"),
    ("Fix bug in the export.", "05_debugging"), ("Update the docs for the export.", "04_documentation"),
])
def test_rule5_judges_the_class_the_door_books(fire, instruction, booked):
    rc, _, verdict, task_class = fire("required", instruction)
    assert task_class == booked
    refused = booked == "01_code_generation"
    _assert(verdict, *(("plan_gate_track_unlinked", "blocking") if refused else ("track_unlinked", "warn")))
    assert (rc != 0) == refused


def test_a_classifier_that_raises_is_refused(fire, monkeypatch, caplog):
    import smart_router

    def broken(*_args):
        raise RuntimeError("classifier down")

    monkeypatch.setattr(smart_router, "classify_task", broken)
    rc, worker, verdict, task_class = fire("required", "Fix bug in the export.")
    _assert(verdict, "plan_gate_track_unlinked", "blocking")
    assert task_class == "01_code_generation" and rc != 0 and not worker.called
    assert any("classifier down" in r.getMessage() for r in caplog.records)


def test_an_instruction_that_cannot_be_read_is_refused(check):
    _assert(check(None, "required"), "plan_gate_track_unlinked", "blocking")


def test_the_class_is_resolved_only_when_rule_5_needs_it(sd, check, monkeypatch):
    import smart_router

    _make_track(sd, "t", {"plan_scope": "light"})
    monkeypatch.setattr(smart_router, "classify_task", lambda *_a: pytest.fail("classified without need"))
    assert check("t", "required") is None
    _assert(check(None, "off"), "track_unlinked", "warn")
    _assert(check(None, "required", task_class="05_debugging"), "track_unlinked", "warn")
