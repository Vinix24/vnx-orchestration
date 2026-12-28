"""ADR-116 SG-2: ``vnx grant run`` for the next plan task and ``vnx grant sync``. The door is always a script in tmp_path."""
# ruff: noqa: F811  a fixture that is imported and then asked for
import collections
import contextlib
import io
import json
import multiprocessing
import os
import subprocess
import time

import pytest
import dispatch_start
from test_promote_under_grant import ROW, SET, db, rows  # noqa: F401  first: it puts scripts/ on the path; db is a fixture
import dispatch_cli  # noqa: F401  loaded before a fork, so twenty processes do not load it each
import grant_cli as gc
import planning_cli
import standing_grants as sg
from test_grant_cli import cli  # noqa: F401  a fixture
from test_standing_grants_claim import A, BREAK, DAY, END, NOW, PID, ROLE, add, box, claim, patch, propose, sql, use  # noqa: F401

REF, ALIVE, WAIT = f"dispatch:{A}", dispatch_start.probe_process_started_at, subprocess.Popen.wait


def door(db, mp, end="exit 0"):  # one line per start: the arguments, their number, the folder, the names of the variables
    (path := db.base / "door").write_text(f'#!/bin/sh\necho "$*|$#|$(pwd -P)|"$(env | sed "s/=.*//") >> "{db.base}/log"\necho noise\n{end}\n')
    path.chmod(0o755), mp.setattr(gc, "DOOR", path)


def starts(db):
    return (db.base / "log").read_text().splitlines() if (db.base / "log").exists() else []


def uses(db):
    return [(one.outcome, one.reason, one.exit_code, one.reference) for one in sg.read_fold(db.state, PID).executions.values()]


@pytest.fixture
def run(db, cli, monkeypatch):
    monkeypatch.setattr(sg, "time", time), door(db, monkeypatch)  # `clock` of the box is a time here, not a number
    cli.task = ("run", db.task, "--item", A)
    return cli


@pytest.mark.parametrize("state", ["proposed", "ready"])
def test_one_claim_one_start_and_the_second_call_only_reads(run, db, monkeypatch, state):
    sql(db, SET.format(f"state = '{state}'"))
    [monkeypatch.setenv(f"VNX_OVERRIDE_{name}", "0") for name in ("B3", "PLAN_GATE", "X")]
    assert run(*run.task)[:2] == (0, f"{db.task} {A}#1 done, reason: none, reference: {REF}\n")
    (line,), (claimed, result) = starts(db), map(json.loads, (after := db.ledger.read_bytes()).splitlines()[-2:])
    *call, names = line.split("|", 3)
    assert call == [f"dispatch {A}", "2", str(db.root)] and "VNX_DATA_DIR" in names.split() and "VNX_OVERRIDE_" not in names
    assert claimed["event"] == "claimed" and result.pop("duration_ms") >= 0 and result.pop("ts") and result == {
        "event": "use_result", "execution": 1, "exit_code": 0, "grant_id": db.task, "outcome": "done", "project_id": PID, "reason": None,
        "reference": REF, "schema": "standing_grant/1", "written_by": "run"}
    assert rows(db)[0][A] == "ready" and len(rows(db)[1]) == (state == "proposed")
    assert json.loads(run(*run.task, "--json")[1])["state"] == "done" and (db.ledger.read_bytes(), len(starts(db))) == (after, 1)


def test_the_output_of_the_door_goes_to_stderr(db, monkeypatch, capfd):
    door(db, monkeypatch), sql(db, SET.format("state = 'ready'"))
    assert gc.run_plan_task(A, grant_id=db.task, execution=1, project_id=PID, state_dir=db.state, root=db.root)["outcome"] == "done"
    assert capfd.readouterr() == ("", "noise\n")


def broke(*args, **kwargs):
    raise KeyError("x")


def do(owner, name, value=broke):
    return lambda db, mp: mp.setattr(owner, name, value)


def query(text):
    return lambda db, mp: sql(db, text)


@pytest.mark.parametrize("change, end, reason, code, status, started", [  # what happens right after the claim, how the door ends
    (lambda db, mp: sg.revoke(db.state, PID, db.task, reason="x", revoked_by=None, now=NOW), "", "revoked_before_start", None, 7, 0),
    (do(sg, "is_revoked"), "", "internal_error", None, 7, 0), (do(sg, "is_revoked", lambda *a: None), "", "revoked_before_start", None, 7, 0),
    *((change, "", "promote_refused", None, 7, 0) for change in (
        query("UPDATE tracks SET derived_status = 'blocked'"), query(SET.format("state = 'completed'")), lambda db, mp: db.db.unlink(),
        query(SET.format("project_id = 'other-dev'")), lambda db, mp: db.db.write_bytes(b"no database" * 99))),
    (do(gc, "run_plan_task"), "", "internal_error", None, 7, 0), (do(planning_cli, "promote_under_grant"), "", "internal_error", None, 7, 0),
    (lambda db, mp: mp.setattr(gc, "DOOR", db.base / "none"), "", "start_failed", None, 7, 0),
    (None, "exit 3", "door_failed", 3, 7, 1), (None, "kill -9 $$", "door_failed", None, 7, 1),
    (do(subprocess.Popen, "wait", lambda self, timeout=None: (WAIT(self), broke())), "", "internal_error", None, 7, 1),
    (do(sg, "_append", lambda *a: (_ for _ in ()).throw(OSError())), "", None, None, 4, 1), (do(sg, "record_result"), "", None, None, 4, 1)])
def test_what_goes_wrong_after_the_claim(run, db, monkeypatch, change, end, reason, code, status, started):
    real = sg.claim
    door(db, monkeypatch, end), monkeypatch.setattr(sg, "claim", lambda *a, **k: (real(*a, **k), change and change(db, monkeypatch))[0])
    got, out, err = run(*run.task)
    assert (got, len(starts(db)), uses(db)) == (status, started, [("failed" if reason else None, reason, code, REF if reason and started else None)])
    assert "failed" in out if status == 7 else (out, err.split()[0]) == ("", "ledger_unwritable")


@pytest.mark.parametrize("code", [*BREAK, "input_invalid"])
def test_a_refusal_claims_nothing_and_starts_nothing(run, db, code):
    over = {"grant_id": db.measure, "item": "m-1"} if code == "input_invalid" else BREAK[code](db) or {}  # a measurement has no path yet
    db.clock, before = over.get("now", NOW), db.ledger.read_bytes()
    got, out, err = run("run", over.get("grant_id", db.task), "--item", over.get("item", A), "--seq", str(over.get("seq", 1)))
    status = {"disabled": 6, "ledger_unreadable": 5, "not_startable": 2, "input_invalid": 2}.get(code, 3)
    assert (got, out, err.split()[0], db.ledger.read_bytes(), starts(db)) == (status, "", code, before, [])


def grant(db, items, most):  # a grant for new deliverables, each with its row and its staged spec
    for name in items:
        (bundle := db.base / "dispatches/pending" / name).mkdir()
        (bundle / "dispatch-spec.json").write_text(db.spec.read_text().replace(A, name))
        sql(db, f"INSERT INTO dispatches (dispatch_id, project_id, state, track, output_kind) VALUES {ROW}", name)
    sha = propose(db, action=sg.PLAN_TASK, items=[{"id": one} for one in items], max_uses=most, holder_role=ROLE, expires_at=END).proposal_sha256
    add(db, event="granted", accepted_by=ROLE, answered_at="2026-12-23T12:00:00Z", grant_id=(gid := sg.grant_id_for(PID, sha[:16])),
        point_id=sha[:16], proposal_sha256=sha, recorded_by="T0")
    return gid


@pytest.mark.parametrize("many", [False, True])
def test_twenty_processes_at_the_same_time(run, db, monkeypatch, many):
    items = [f"dlv-n{number}" for number in range(20)] if many else [A] * 20
    gid, fork = grant(db, items, 5) if many else db.task, multiprocessing.get_context("fork")
    both, out = fork.Barrier(20), fork.SimpleQueue()  # all have read the ledger before one claims
    monkeypatch.setattr(sg, "check_paths", lambda *args: both.wait(60) and None)

    def one(item):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = gc.main(["run", gid, "--item", item])
        out.put((code, *err.getvalue().split()[:code == 3]))
    runs = [fork.Process(target=one, args=(item,)) for item in items]
    [one.start() for one in runs], [one.join(60) for one in runs]
    assert [one.exitcode for one in runs] == [0] * 20
    ends = collections.Counter(out.get() for _ in runs)
    assert ends == {(0,): 5, (3, "max_uses_reached"): 15} if many else ends[(0,)] >= 1 and set(ends) <= {(0,), (8,)}
    assert len(starts(db)) == len(uses(db)) == (5 if many else 1) and {one[0] for one in uses(db)} == {"done"}


@pytest.mark.parametrize("where", ["claim", "promotion", "door"])
def test_a_killed_run_is_unknown_until_the_receipts_hold_its_dispatch(run, db, monkeypatch, where):
    door(db, monkeypatch, "kill -9 $PPID" if where == "door" else "exit 0")

    def child():
        die, real = lambda *args: os.kill(os.getpid(), 9), planning_cli.promote_under_grant
        if where == "claim":
            sg.is_revoked = die
        elif where == "promotion":
            planning_cli.promote_under_grant = lambda *a, **k: real(*a, **k) or die()
        gc.main(list(run.task))
    (gone := multiprocessing.get_context("fork").Process(target=child)).start(), gone.join(60)
    monkeypatch.setattr(dispatch_start, "probe_process_started_at", ALIVE)  # the real one: the process is really gone
    before, count, receipts = db.ledger.read_bytes(), int(where == "door"), db.state / "t0_receipts.ndjson"
    assert (gone.exitcode, rows(db)[0][A]) == (-9, "proposed" if where == "claim" else "ready")
    assert f"open claim {A}#1 unknown" in run("list")[1] and run(*run.task)[0] == 9 and len(starts(db)) == count
    damaged = json.dumps({"dispatch_id": A})[:-1] + "\n"
    for step in (lambda: None, lambda: receipts.write_text(json.dumps({"dispatch_id": A + "x"})), lambda: receipts.write_text(damaged),
                 lambda: (receipts.unlink(), receipts.mkdir())):
        step()
        got, out, _ = run("sync", "--json")
        assert (got, json.loads(out)["settled"], [one["item_id"] for one in json.loads(out)["unknown"]]) == (0, [], [A])
    assert db.ledger.read_bytes() == before
    receipts.rmdir(), receipts.write_text(damaged + json.dumps({"dispatch_id": A}))
    assert "the door knows it" in run("sync")[1] and uses(db) == [("done", "door_knows", None, REF)]
    assert b'"written_by":"sync"' in (after := run.bytes())[0] and run("sync")[:2] == (0, "nothing to settle\n") and run.bytes() == after
    assert run(*run.task)[0] == 0 and len(starts(db)) == count


def test_sync_opens_the_points_that_are_missing_and_goes_on_after_a_failure(run, db, monkeypatch):
    (first, *_), second = sg.read_fold(db.state, PID).proposals, propose(db, expires_at=END).proposal_sha256
    claim(db), sql(db, "DELETE FROM project_config"), db.be("s-9")  # a live claim; then the switch is off and there is no role
    before, empty, real = db.ledger.read_bytes(), {"opened": [], "settled": [], "unknown": []}, gc.qa.ask
    db.clock = NOW + 30 * DAY
    assert json.loads(run("sync", "--json")[1]) == empty and not db.inbox.exists()  # past their end
    db.clock = NOW
    with monkeypatch.context() as mp:
        mp.setattr(gc.qa, "ask", lambda *a, **k: real(*a, **k) if first not in k["ref"] else (_ for _ in ()).throw(OSError()))
        got, out, err = run("sync", "--json")
    assert (got, err.split()[0], json.loads(out)) == (4, "ledger_unwritable", {**empty, "opened": [second]})
    assert [json.loads(run("sync", "--json")[1]) for _ in "12"] == [{**empty, "opened": [first]}, empty]
    assert [json.loads(line)["opened_by"] for line in db.inbox.read_bytes().splitlines()] == [ROLE, "operating/t0"] and db.ledger.read_bytes() == before


def test_sync_settles_the_second_when_the_first_fails_and_never_a_measurement(run, db, monkeypatch):
    gid, real = grant(db, ["dlv-n1", "dlv-n2"], 2), sg.record_result
    [claim(db, grant_id=one, item_id=item) for one, item in ((gid, "dlv-n1"), (gid, "dlv-n2"), (db.measure, "m-1"))]
    (db.state / "t0_receipts.ndjson").write_text("".join(json.dumps({"dispatch_id": one}) + "\n" for one in ("dlv-n1", "dlv-n2", "m-1")))
    patch(dispatch_start, "probe_process_started_at", ("dead", None))(db, monkeypatch)
    with monkeypatch.context() as mp:
        mp.setattr(sg, "record_result", lambda *a, **k: real(*a, **k) if a[3] == 2 else (_ for _ in ()).throw(sg.LedgerUnwritable("ledger_unwritable")))
        got, out, err = run("sync", "--json")
    named = {kind: [one["item_id"] for one in json.loads(out)[kind]] for kind in ("settled", "unknown")}
    assert (got, err.split()[0], named) == (4, "ledger_unwritable", {"settled": ["dlv-n2"], "unknown": ["dlv-n1", "m-1"]})
    got, out, _ = run("sync")
    assert got == 0 and f"{gid} dlv-n1#1 done" in out and "m-1#1 unknown, VNX never runs this item again" in out


def test_sync_reads_again_what_a_run_wrote_just_before_it_ended(run, db, monkeypatch):
    claim(db), (db.state / "t0_receipts.ndjson").write_text(json.dumps({"dispatch_id": A}))

    def probe(pid):  # the run writes its failure and ends, after the first read of sync
        sg.record_result(db.state, PID, db.task, 1, **gc._result("door_failed", 3, REF), written_by="run", now=NOW)
        return "dead", None
    monkeypatch.setattr(gc, "_rows", lambda *args: []), monkeypatch.setattr(dispatch_start, "probe_process_started_at", probe)
    assert run("sync")[:2] == (0, "nothing to settle\n") and uses(db) == [("failed", "door_failed", 3, REF)]
