"""ADR-116 SG-2: one deliverable is promoted under an open claim of this process. Every home, id and role is invented."""
import argparse
import contextlib
import json
import multiprocessing
import os
import sqlite3

import pytest
import actor_class
import dispatch_start
from test_planning_cli_objective_add import _bootstrap  # first: it puts scripts/ on the path
from migrations.apply_0027 import ensure_dispatches_output_columns
import operator_queue as oq
import plan_gate_enforcement as pge
import planning_cli
import standing_grants as sg
import test_operator_queue_grant_point as point
import tracks
from test_standing_grants_claim import A, B, END, NOW, PID, ROLE, add, box, claim, patch, propose, sql, use  # noqa: F401  box, use: fixtures

ROW, SET = "(?, 'vnx-dev', 'proposed', 'trk-1', 'pr')", "UPDATE dispatches SET {} WHERE dispatch_id = 'dlv-aa'"


@pytest.fixture
def db(use):  # noqa: F811  the planning tables in the place of the small table of ``use``
    sql(use, "DROP TABLE dispatches"), _bootstrap(use.base)
    with sqlite3.connect(use.db) as conn:
        ensure_dispatches_output_columns(conn)  # only what a hook of another test did not add
    tracks.create_track(use.state, "trk-1", PID, "T", "goal", phase="active")
    sql(use, f"INSERT INTO dispatches (dispatch_id, project_id, state, track, output_kind) VALUES {', '.join([ROW] * 3)}", A, B, "dlv-cc")
    return use


def rows(db):
    with sqlite3.connect(db.db) as conn:
        states = dict(conn.execute("SELECT dispatch_id, state FROM dispatches"))
        table = conn.execute("SELECT name FROM sqlite_master WHERE name IN ('coordination_events', 'gone_events')").fetchone()[0]
        return states, conn.execute(f"SELECT actor, reason, metadata_json FROM {table} WHERE event_type = 'deliverable_promoted'").fetchall()


def promote(db, item=A, **over):
    return planning_cli.promote_under_grant(db.state, PID, item, **{"grant_id": db.task, "execution": 1, **over})


def command(db, item=A):
    return planning_cli.cmd_deliverable_promote(argparse.Namespace(state_dir=str(db.state), project_id=PID, dispatch_id=item))


def result(db, outcome):
    add(db, event="use_result", grant_id=db.task, execution=1, outcome=outcome, reason=None if outcome == "done" else "start_failed",
        exit_code=None, duration_ms=None, reference=None, written_by="run")


def measured(db):  # an open claim of a measurement whose item has the name of the deliverable
    sha = propose(db, items=[{"id": A, "argv": ["wc", "-l", "docs/plan.md"], "times": 3, "timeout_s": 30}], holder_role=ROLE, expires_at=END).proposal_sha256
    add(db, event="granted", accepted_by=ROLE, answered_at="2026-12-23T12:00:00Z", grant_id=sg.grant_id_for(PID, sha[:16]), point_id=sha[:16],
        proposal_sha256=sha, recorded_by="T0")
    return {"grant_id": claim(db, grant_id=sg.grant_id_for(PID, sha[:16])).grant_id}


def test_the_open_claim_of_this_process_promotes_once(db, capsys):
    claim(db)
    assert promote(db) is None and capsys.readouterr() == ("", "")
    states, ((actor, reason, meta),) = rows(db)
    assert states == {A: "ready", B: "proposed", "dlv-cc": "proposed"} and (actor, reason) == ("t0", "standing grant: proposed -> ready")
    assert json.loads(meta) == {"actor_class": "t0", "standing_grant": {"grant_id": db.task, "execution": 1}}
    assert promote(db).startswith("not_startable") and len(rows(db)[1]) == 1
    db.db.unlink()
    assert promote(db).startswith("not_startable") and not db.db.exists()  # it makes no database


def do(*args, call=sql):  # a change of the world that leaves the call as it is
    return lambda db, mp: call(db, *args) and None


def off(name, *values):
    return [patch(*name, value) for value in values]


CLASS, ON, PROBE, CRASH = (actor_class, "derive"), (sg, "enabled"), (dispatch_start, "probe_process_started_at"), {}.popitem  # a KeyError
CASES = [  # (code, claimed item, what changes after the claim; a dict it returns goes into the call)
    *(("disabled", A, one) for one in (do("UPDATE project_config SET config_value = '0'"), do("DELETE FROM project_config"),
                                       do("ALTER TABLE project_config RENAME TO gone"), *off(ON, None, 1, "1"))),
    *(("role_unknown", A, one) for one in off(CLASS, "operator", "worker", "automation", "unknown", None, "T0")),
    *(("internal_error: KeyError", A, one) for name in (CLASS, ON, (sg, "read_fold"), (sg, "_own_start")) for one in off(name, CRASH)),
    ("ledger_unreadable", A, lambda db, mp: db.ledger.write_bytes(db.ledger.read_bytes() + b"{\n") and None), ("unknown_grant", A, lambda db, mp: db.ledger.write_bytes(b"") and None),
    ("ledger_unreadable", A, lambda db, mp: (db.ledger.rename(db.base / "l"), db.ledger.symlink_to(db.base / "l")) and None),
    *(("unknown_grant", A, lambda db, mp, gid=gid: {"grant_id": gid}) for gid in (None, "", "G-" + "0" * 16)),
    *(("item_not_in_scope", A, lambda db, mp, number=number: {"execution": number}) for number in (None, 0, 2, True, 1.0, "1", [])),
    ("item_not_in_scope", None, lambda db, mp: None), ("item_not_in_scope", B, lambda db, mp: None),  # no claim; another item
    ("item_not_in_scope", None, lambda db, mp: claim(db, grant_id=db.measure, item_id="m-1") and None),  # the claim of another grant
    ("item_not_in_scope", None, lambda db, mp: measured(db)), ("item_not_in_scope", A, lambda db, mp: {"item": "dlv-cc"}),
    *(("promote_refused: this execution has", A, do(outcome, call=result)) for outcome in ("done", "failed")),
    ("promote_refused: the claim is of another", A, lambda db, mp: mp.setattr(os, "getpid", lambda: 4242)),
    ("promote_refused: the claim is of another", A, off(PROBE, ("alive", "Wed Dec 23 11:59:01 2026"))[0]), ("internal_error: TypeError", A, lambda db, mp: {"grant_id": []}),
    *(("role_unknown", A, one) for one in off(PROBE, ("unknown", None), ("dead", None), ("alive", "x"), None, CRASH)),
    ("revoked", A, lambda db, mp: sg.revoke(db.state, PID, db.task, reason="x", revoked_by=None, now=NOW) and None),
    ("promote_refused: the track", A, do("UPDATE tracks SET derived_status = 'blocked'")), ("not_startable", A, lambda db, mp: {"item": "dlv-zz"}),
    *(("promote_refused: this output kind", A, do(SET.format(f"output_kind = '{kind}'"))) for kind in ("learning", "dreaming")),
    ("not_startable", A, do(SET.format("state = 'ready'"))), ("not_startable", A, do(SET.format("project_id = 'other-dev'"))),
    ("not_startable: no row changed", A, do("CREATE TRIGGER t BEFORE UPDATE ON dispatches BEGIN SELECT RAISE(IGNORE); END")),
    ("internal_error: IntegrityError", A, do("CREATE TRIGGER t BEFORE INSERT ON coordination_events BEGIN SELECT RAISE(ABORT, 'x'); END")),
    ("promote_refused: the promotion cannot", A, do("ALTER TABLE coordination_events RENAME TO gone_events")), ("internal_error: KeyError", A, off((pge, "plan_gate_state"), CRASH)[0])]


@pytest.mark.parametrize("code, item, change", CASES)
def test_without_positive_proof_nothing_is_promoted(db, monkeypatch, capsys, code, item, change):
    item and claim(db, item_id=item)
    over = change(db, monkeypatch) or {}
    before, ledger = rows(db), db.ledger.read_bytes()
    said = promote(db, **over)
    assert said.startswith(code) and not any(hidden in said for hidden in (str(db.base), "dlv-", ROLE, "G-"))
    assert (rows(db), db.ledger.read_bytes(), before[1], capsys.readouterr()) == (before, ledger, [], ("", ""))


@pytest.mark.parametrize("call, who, good", [(promote, "t0", None), (command, "operator", 0)])
def test_two_processes_promote_one_row_once(db, monkeypatch, call, who, good):
    fork, number = multiprocessing.get_context("fork"), os.getpid()
    both, out = fork.Barrier(2), fork.SimpleQueue()
    patch(actor_class, "derive", "t0")(db, monkeypatch), claim(db), patch(actor_class, "derive", who)(db, monkeypatch)

    def meet(*args):  # past the check of the state: a second process gets here only when the first holds no lock
        with contextlib.suppress(RuntimeError):
            both.wait(1)
        return pge.PASSED

    def run():
        os.getpid = lambda: number  # both hold the claim, so only the row decides
        out.put(call(db) == good)
    monkeypatch.setattr(pge, "plan_gate_state", meet)
    runs = [fork.Process(target=run) for _ in range(2)]
    [one.start() for one in runs], [one.join(60) for one in runs]
    assert [one.exitcode for one in runs] == [0, 0] and sorted([out.get(), out.get()]) == [False, True]
    assert rows(db)[0][A] == "ready" and len(rows(db)[1]) == 1


@pytest.mark.parametrize("who, change, item, said", [
    ("operator", "", A, None), ("operator", "", "dlv-zz", "Dispatch not found: 'dlv-zz' (project 'vnx-dev')\n"),
    ("operator", SET.format("state = 'ready'"), A, "Cannot promote dispatch 'dlv-aa': expected state 'proposed', found 'ready'\n"),
    ("operator", "UPDATE tracks SET derived_status = 'blocked'", A, "Cannot promote 'dlv-aa': track 'trk-1' is blocked (plan-first gate not passed, or a "
     "hard dependency is open). Close the blocking open-items first, then re-run promote.\n"),
    ("worker", "", A, "Cannot promote 'dlv-aa': actor class 'worker' may not promote: VNX_T0_PROMOTION_MANDATE=off and track 'trk-1' has no "
     "autonomous_promotion_eligible opt-in; the operator promotes\nThe operator runs this in an own terminal:\n  vnx deliverable promote dlv-aa --project-id vnx-dev\nor, for the whole track:\n  vnx deliverable promote --track trk-1 --project-id vnx-dev\n")])
def test_the_command_says_what_it_always_said(db, monkeypatch, capsys, who, change, item, said):
    patch(actor_class, "derive", who)(db, monkeypatch), sql(db, change)
    assert (command(db, item), *capsys.readouterr()) == ((1, "", said) if said else (0, "Promoted dlv-aa: proposed -> ready\n", ""))
    assert rows(db)[1] == ([] if said else [("operator", "operator gate: proposed -> ready", '{"actor_class": "operator"}')])


@pytest.mark.parametrize("now", ["2026-12-23T12:50:00Z", "2026-12-23T13:50:00+01:00", "2026-12-23T12:49:59Z"])
def test_a_grant_point_is_answered_after_the_second_it_was_shown(tmp_path, monkeypatch, now):  # OI-3557
    point.add(tmp_path, "proposed", proposal=point.BODY, proposal_sha256=point.SHA, proposed_by="operating/t0")
    point.opened(tmp_path, "kickoff")
    late, real = point.inbox(tmp_path), oq.append_line
    point.refused(tmp_path, oq.QueueRefused, "try again in a second", lambda: point.answer(tmp_path, now=now))
    (path := tmp_path / oq.LEDGER_FILENAME).write_bytes(late.replace(b"12:50:00Z", b"12:40:00Z"))  # long before at the first check,
    monkeypatch.setattr(oq, "append_line", lambda *args, **kw: (path.write_bytes(late), real(*args, **kw))[1])  # not under the lock
    with pytest.raises(oq.QueueRefused, match="try again in a second"):
        point.answer(tmp_path, now=now)
    assert point.inbox(tmp_path) == late and point.read(tmp_path, now) == ("open", None)
    assert point.answer(tmp_path, now="2026-12-23T12:50:01Z") and point.accept(tmp_path).proposal_sha256 == point.SHA
