"""ADR-116 SG-1: claim. Every home, folder, role, root and deliverable is invented; the clock is a number of the test."""
import fcntl
import hashlib
import json
import multiprocessing
import os
import sqlite3
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
import actor_class
import deliverable_predecessor_gate as gate
import dispatch_id_use
import dispatch_start
import standing_grants as sg
from test_standing_grants_propose import DAY, NOW, PID, SWITCH, box, propose, row  # noqa: F401  box is a fixture

ROLE, END, START, A, B = "vnx-dev/t0", NOW + DAY, "Wed Dec 23 11:59:00 2026", "dlv-aa", "dlv-bb"
EDGE = "INSERT INTO deliverable_dependencies VALUES (?, ?, 'dlv-pp', ?, NULL)"


def sql(use, text, *values):
    with sqlite3.connect(use.db) as conn:
        conn.execute(text, values)


def take_role(use, role):
    use.roles.write_text(json.dumps({"version": 1, "routes": [], "roles": [
        {"role": role, "dir": str(use.root), "accounts": ["vnx"], "max_class": "own"}]}))
    use.listen("s-1")


def add(use, **fields):
    sg._transact(use.state, PID, lambda fold: fields, now=NOW)


@pytest.fixture
def use(box, monkeypatch):  # noqa: F811  two grants: ``task`` (two deliverables, one use) and ``measure`` (one item, three times)
    box.db, box.plan, box.clock = box.state / "runtime_coordination.db", box.root / "docs/plan.md", 0.0
    box.spec = box.base / "dispatches/pending" / A / "dispatch-spec.json"
    take_role(box, ROLE), row(box, **{SWITCH: "1"})
    sql(box, "CREATE TABLE dispatches (project_id, dispatch_id, state, output_kind, pr_ref)")
    sql(box, "CREATE TABLE deliverable_dependencies (project_id, deliverable_id, depends_on_id, kind, removed_at)")
    for name, state in ((A, "proposed"), (B, "ready"), ("dlv-pp", "ready")):
        sql(box, "INSERT INTO dispatches VALUES (?, ?, ?, 'pr', NULL)", PID, name, state)
        (bundle := box.base / "dispatches/pending" / name).mkdir(parents=True)
        (bundle / "dispatch-spec.json").write_text(json.dumps({"project_id": PID, "dispatch_id": name, "staging_id": name,
            "instruction_file": str(bundle / "instruction.md"), "instruction_sha256": "ab" * 32}))
    for name, over in (("task", {"action": "next_plan_task", "items": [{"id": A}, {"id": B}], "max_uses": 1}), ("measure", {})):
        sha = propose(box, **over, holder_role=ROLE, expires_at=END).proposal_sha256
        setattr(box, name, sg.grant_id_for(PID, sha[:16]))
        add(box, event="granted", accepted_by=ROLE, answered_at="2026-12-23T12:00:00Z", grant_id=getattr(box, name), point_id=sha[:16],
            proposal_sha256=sha, recorded_by="T0")
    monkeypatch.setattr(sg, "time", SimpleNamespace(monotonic=lambda: box.clock, sleep=time.sleep, tzset=time.tzset))
    patch(actor_class, "derive", "t0")(box, monkeypatch), patch(dispatch_start, "probe_process_started_at", ("alive", START))(box, monkeypatch)
    return box


def claim(use, **over):
    return sg.claim(use.state, PID, **{"grant_id": use.task, "item_id": A, "seq": 1, "root": use.root, "cwd": use.root, "now": NOW, **over})


def refused(use, code, **over):
    before, kind = use.ledger.read_bytes(), sg.InputRefused if code in ("not_startable", "input_invalid") else sg.Refused
    with pytest.raises(sg.GrantError) as caught:
        claim(use, **over)
    assert (type(caught.value), caught.value.code, use.ledger.read_bytes()) == (kind, code, getattr(use, "after", before))
    assert not any(hidden in str(caught.value) for hidden in (str(use.base), "plan.md", "dlv-", ROLE))


BREAK = {  # every refusal in the order of decision 4; what a step returns goes into the call
    "disabled": lambda use: sql(use, "UPDATE project_config SET config_value = '0'"), "role_unknown": lambda use: use.be("s-9"),
    "ledger_unreadable": lambda use: use.ledger.write_bytes(use.ledger.read_bytes() + b"{\n") and None,
    "unknown_grant": lambda use: {"grant_id": "G-" + "0" * 16}, "wrong_role": lambda use: take_role(use, "operating/t0"),
    "item_not_in_scope": lambda use: {"seq": 2},
    "restricted_path": lambda use: use.boundary.write_text(json.dumps(
        {"version": 1, "client_roots": [str(use.root / "docs")], "personal_roots": []})) and None,
    "revoked": lambda use: sg.revoke(use.state, PID, use.task, reason="x", revoked_by=None, now=NOW) and None,
    "expired": lambda use: setattr(use, "clock", 86400.0) or {"now": END},  # before the call `now` counts, during it the clock
    "max_uses_reached": lambda use: add(use, event="claimed", execution=1, grant_id=use.task, item_id=B, seq=1, pid=1, pid_started=START,
                                        role=ROLE, session="s", spec_sha256="ab" * 32),
    "scope_changed": lambda use: use.plan.write_text("plan \n") and None,
    "predecessor_open": lambda use: sql(use, EDGE, PID, A, "hard"), "not_startable": lambda use: use.spec.unlink(), "boundary_unreadable": lambda use: use.boundary.write_text("{") and None}
ORDER = list(BREAK)[:-1]
CASES = [*((code,) for code in BREAK), *zip(ORDER, ORDER[1:]), ("item_not_in_scope", "boundary_unreadable"), ("boundary_unreadable", "revoked")]
LATER = [codes for codes in CASES if not {"unknown_grant", "item_not_in_scope"} & set(codes) and codes != tuple(ORDER[1:3])]


@pytest.mark.parametrize("codes, during", [*((codes, False) for codes in CASES), *((codes, True) for codes in LATER)])
def test_the_first_refusal_in_the_order_wins_also_when_it_comes_during_the_walk(use, monkeypatch, codes, during):
    over, real = {}, sg.check_paths
    def step(*args):
        [over.update(BREAK[code](use) or {}) for code in reversed(codes)]
        use.after = use.ledger.read_bytes()  # with the lines of the steps, and none of the claim
        return real(*args) if args else over
    if during:
        monkeypatch.setattr(sg, "check_paths", step)
    refused(use, codes[0], **({} if during else step()))


@pytest.mark.parametrize("task", [True, False])
def test_the_exact_line_and_the_second_call(use, monkeypatch, task):
    over = {} if task else {"grant_id": use.measure, "item_id": "m-1", "seq": 3}
    before, real, digest = use.ledger.read_bytes(), sg.check_paths, hashlib.sha256(use.spec.read_bytes()).hexdigest() if task else None
    monkeypatch.setattr(sg, "check_paths", lambda *args: (real(*args), setattr(use, "clock", use.clock + 5)))  # a walk of 5 s
    first = claim(use, **over)
    line = {"event": "claimed", "execution": 1, "grant_id": use.task, "item_id": A, "pid": os.getpid(), "pid_started": START, "role": ROLE, "seq": 1,
            "project_id": PID, "schema": "standing_grant/1", "session": "s-1", "spec_sha256": digest, "ts": "2026-12-23T12:00:05Z", **over}
    assert first.fresh is True and sg.state_of(first) == "in_progress" and claim(use, **over) == sg.replace(first, fresh=False)
    assert use.ledger.read_bytes() == before + sg._encode(line) + b"\n"


@pytest.mark.parametrize("code", [code for code in BREAK if code not in ("unknown_grant", "item_not_in_scope", "max_uses_reached")])
def test_an_earlier_claim_is_returned_except_to_another_role_or_when_off(use, code):
    first, over = claim(use), BREAK[code](use) or {}
    if code in ORDER[:6]:
        return refused(use, code, **over)
    before = use.ledger.read_bytes()
    assert (claim(use, **over), use.ledger.read_bytes()) == (sg.replace(first, fresh=False), before)


def test_the_clock_is_read_while_the_lock_is_held(use, monkeypatch):
    real, wait = sg._lock, [86399.0, 1.0, 7.0]
    monkeypatch.setattr(sg, "_lock", lambda state, mode: (
        mode == fcntl.LOCK_EX and setattr(use, "clock", use.clock + wait.pop(0)), real(state, mode))[1])
    assert claim(use, grant_id=use.measure, item_id="m-1").ts == "2026-12-24T11:59:59Z"  # the last second
    refused(use, "expired", now=END - timedelta(seconds=1))
    assert sg.revoke(use.state, PID, use.task, reason="x", revoked_by=None, now=NOW)[0].revoked_at == "2026-12-23T12:00:07Z"
    refused(use, "input_invalid", now=None)


def test_every_use_counts_and_nothing_outside_the_items(use):
    assert [claim(use, grant_id=use.measure, item_id="m-1", seq=seq).execution for seq in (2, 1, 3)] == [1, 2, 3]
    for item, seq in (*(("m-1", bad) for bad in (0, -1, 4, True, 1.0, "1", None, [])), ("m-2", 1), ("../m-1", 1), (None, 1), ([], 1)):
        refused(use, "item_not_in_scope", grant_id=use.measure, item_id=item, seq=seq)


def patch(owner, name, value):
    return lambda use, mp: mp.setattr(owner, name, lambda *args: value() if callable(value) else value)


@pytest.mark.parametrize("code, change", [
    ("role_unknown", patch(actor_class, "derive", "worker")),  # decision 2: a plan task is for the class t0 only
    *(("role_unknown", patch(dispatch_start, "probe_process_started_at", answer)) for answer in (
        ("unknown", None), ("dead", None), ("alive", None), ("alive", "x"), ("new", START), None, lambda: 1 / 0)),
    ("restricted_path", patch(sg, "check_paths", lambda: 1 / 0)), ("scope_changed", lambda use, mp: use.plan.unlink()),
    ("scope_changed", lambda use, mp: (use.plan.unlink(), use.plan.mkdir())),
    ("scope_changed", lambda use, mp: (use.plan.rename(use.base / "same.md"), use.plan.symlink_to(use.base / "same.md"))),
    ("predecessor_open", lambda use, mp: use.db.write_bytes(b"no database" * 99)), ("predecessor_open", lambda use, mp: use.db.unlink()),
    ("predecessor_open", lambda use, mp: sql(use, "DROP TABLE deliverable_dependencies")),
    *(("predecessor_open", patch(gate, "assess", found)) for found in (lambda: 1 / 0, None, ("x",), (gate.Finding("p", None, "x"),))),
    *(("not_startable", lambda use, mp, text=text: sql(use, f"UPDATE dispatches SET {text}")) for text in (
        "project_id = 'other-dev'", "state = 'completed'", "state = NULL", "state = 'new'")),
    *(("not_startable", lambda use, mp, over=over: use.spec.write_text(json.dumps({**json.loads(use.spec.read_text()), **over}))) for over in (
        {"project_id": "other-dev"}, {"dispatch_id": B}, {"instruction_sha256": None}, {"instruction_file": "/x/instruction.md"})),
    ("not_startable", lambda use, mp: use.spec.write_text("{")), ("not_startable", lambda use, mp: (use.state / "t0_receipts.ndjson").mkdir()),
    ("not_startable", lambda use, mp: use.spec.rename(use.base / "s") and use.spec.symlink_to(use.base / "s")),
    ("not_startable", lambda use, mp: (use.state / "t0_receipts.ndjson").write_text(json.dumps({"dispatch_id": A}))),
    *(("not_startable", patch(dispatch_id_use, name, None)) for name in ("row_state", "has_receipt"))])
def test_what_is_wrong_or_cannot_be_known_refuses(use, monkeypatch, code, change):
    monkeypatch.setattr(sg, "enabled", lambda *args: True)  # the switch stands in the same database as the edges
    sql(use, EDGE, PID, A, "soft")  # a soft predecessor is no reason to refuse
    change(use, monkeypatch)
    refused(use, code)


@pytest.mark.parametrize("items, results", [((A, A), ["False", "True"]), ((A, B), ["True", "max_uses_reached"])])
def test_two_processes_at_the_same_moment(use, items, results):
    fork = multiprocessing.get_context("fork")  # the children keep the stand-ins of the fixture
    both, out = fork.Barrier(2), fork.SimpleQueue()  # both have read the ledger before one claims
    def run(item):
        sg.check_paths = lambda *args: both.wait(30)
        try:
            out.put(str(claim(use, item_id=item).fresh))
        except sg.GrantError as exc:
            out.put(exc.code)
    before, runs = use.ledger.read_bytes(), [fork.Process(target=run, args=(item,)) for item in items]
    [one.start() for one in runs], [one.join(60) for one in runs]
    assert [one.exitcode for one in runs] == [0, 0] and sorted([out.get(), out.get()]) == results
    assert use.ledger.read_bytes()[len(before):].count(b"\n") == 1
