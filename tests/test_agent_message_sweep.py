"""ADR-115 MSG-3b: sweep, the report to the operator and the freshness of the scheduled runner."""
from __future__ import annotations

import importlib.util
import sys
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import agent_message_roles as roles  # noqa: E402
import agent_message_sweep as sw  # noqa: E402
import agent_messages as am  # noqa: E402
import operator_queue as oq  # noqa: E402
import operator_queue_ask as qa  # noqa: E402

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
A, B = "alpha/t0", "beta/t0"
SECRET_BODY = "the body nobody may see in a report"


def at(**delta):
    return T0 + timedelta(**delta)


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VNX_MSG_ENABLED", "1")
    for project in ("alpha", "beta"):
        (tmp_path / ".vnx-data" / project / "state").mkdir(parents=True)
    return tmp_path / ".vnx-data" / "_messages"


@pytest.fixture
def bell(monkeypatch):
    rings = []

    def ring(directory, listener, *, timeout_s=10.0):
        rings.append(listener.role)
        return "unverified", "none"

    monkeypatch.setitem(sys.modules, "agent_message_bell", types.SimpleNamespace(ring=ring))
    return rings


def put(box, when, *lines):
    return am.transact(box, lambda fold: lines, now=when)


def sent(box, ident="k1", kind="request", when=T0, frm=A, to=B):
    mid = am.message_id_for(frm, ident)
    put(box, when, {"message_id": mid, "event": "sent", "project_id": frm.split("/")[0], "from_role": frm, "to_role": to,
                    "from_session": "sa", "from_account": "vnx", "from_harness": "claude_code", "generation": 1,
                    "idempotency_key": ident, "kind": kind, "data_class": "own", "body": SECRET_BODY,
                    "ref": None, "reply_to": None})
    return mid


def move(box, mid, start, to, when, by=B):
    cause = {"taken": "ack", "unknown": "release"}.get(to, "update")
    put(box, when, {"message_id": mid, "event": "transition", "project_id": by.split("/")[0], "from": start, "to": to,
                    "by_role": by, "session": "s", "generation": 1, "cause": cause, "note": None, "decision": None})


def listen(box, role=B):
    put(box, T0, {"message_id": None, "event": "listener", "project_id": role.split("/")[0], "role": role,
                  "action": "registered", "session": "s", "harness": "claude_code", "account": "vnx", "pid": 1,
                  "pid_started": "x", "generation": am.read_fold(box).line_count + 1, "run_id": None,
                  "decision": None})


def points(project="alpha"):
    return list(oq.read_state(project)["points"].values())


def run(box, when, runner=None):
    return sw.sweep(box, runner=runner, now=when)


def attempts(box):
    return sorted(key[2] for key in am.read_fold(box).claims)


def test_two_sweeps_at_once_ring_once_and_the_last_attempt_gives_one_point(box, bell):
    listen(box)
    mid = sent(box)
    assert run(box, at(seconds=119))["rung"] == 0
    for seconds in (120, 240):
        threads = [threading.Thread(target=run, args=(box, at(seconds=seconds))) for _ in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    assert bell == [B, B] and attempts(box) == [2, 3] and points() == []
    assert run(box, at(seconds=360))["reported"] == 1
    assert run(box, at(seconds=900))["reported"] == 0
    [point] = points()
    assert point["ref"] == f"msg:{mid}:no_ack" and len(bell) == 2
    assert A in point["vraag"] and B in point["vraag"] and "6 min" in point["vraag"]
    assert SECRET_BODY not in str(oq.read_lines("alpha"))


def test_a_crash_after_the_claim_uses_up_that_attempt(box, bell, monkeypatch):
    def crash(directory, listener, *, timeout_s=10.0):
        raise SystemExit("died")

    listen(box)
    sent(box)
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "agent_message_bell", types.SimpleNamespace(ring=crash))
        with pytest.raises(SystemExit):
            run(box, at(seconds=120))
    assert run(box, at(seconds=121))["rung"] == 0
    assert run(box, at(seconds=240))["rung"] == 1 and attempts(box) == [2, 3] and len(bell) == 1


@pytest.mark.parametrize("module", [None, types.SimpleNamespace(ring=lambda *a, **k: ("rung", "none"))])
def test_a_missing_or_wrong_bell_is_a_failed_attempt_and_an_error(box, monkeypatch, module):
    monkeypatch.setitem(sys.modules, "agent_message_bell", module)
    listen(box)
    sent(box)
    result = run(box, at(seconds=120))
    assert result["rung"] == 0 and len(result["errors"]) == 1
    assert list(am.read_fold(box).rings.values()) == ["failed"]


def test_without_a_listener_no_ring_but_the_same_point_and_info_is_silent(box, bell):
    sent(box, "info", kind="info")
    mid = sent(box)
    assert run(box, at(seconds=359))["reported"] == 0
    assert run(box, at(seconds=360))["reported"] == 1
    assert bell == [] and attempts(box) == [] and [p["ref"] for p in points()] == [f"msg:{mid}:no_ack"]


def test_unknown_and_stale_each_give_one_point_and_waiting_restarts_the_clock(box, bell):
    lost, taken, waiting = sent(box, "lost"), sent(box, "taken"), sent(box, "waiting")
    for mid in (lost, taken, waiting):
        move(box, mid, "new", "taken", at(hours=29))
    move(box, lost, "taken", "unknown", at(hours=29))
    run(box, at(hours=30))  # sent 30 hours ago, taken 1 hour ago
    assert [p["ref"] for p in points()] == [f"msg:{lost}:unknown"]
    move(box, waiting, "taken", "waiting", at(hours=40))
    run(box, at(hours=54))  # taken 25 hours ago; waiting only 14 hours
    run(box, at(hours=55))
    assert sorted(p["ref"] for p in points()) == sorted([f"msg:{lost}:unknown", f"msg:{taken}:stale"])
    run(box, at(hours=65))
    assert f"msg:{waiting}:stale" in [p["ref"] for p in points()] and len(points()) == 3


def test_a_state_line_that_cannot_be_found_is_an_error_and_no_point(box, bell, monkeypatch):
    mid = sent(box)
    move(box, mid, "new", "taken", T0)
    monkeypatch.setattr(sw, "_line_times", lambda directory: {})
    result = run(box, at(hours=30))
    assert result["errors"] == [f"{mid}: age unknown"] and points() == []


@pytest.mark.parametrize("stores,target", [(("alpha", "beta"), "alpha"), (("beta",), "beta"), ((), None)])
def test_the_point_goes_to_the_sender_else_the_receiver_else_nowhere(box, bell, stores, target):
    for project in {"alpha", "beta"} - set(stores):
        (box.parent / project / "state").rmdir()
    mid = sent(box)
    result = run(box, at(hours=1))
    assert [p for p in ("alpha", "beta") if (box.parent / p / "state").is_dir() and points(p)] == \
        ([target] if target else [])
    assert bool(am.read_fold(box).reports) is bool(target)
    assert [mid in e for e in result["errors"]] == ([] if target else [True])
    assert all((box.parent / p / "state").is_dir() is (p in stores) for p in ("alpha", "beta"))


def test_only_a_scheduled_sweep_makes_the_stamp_fresh(box, bell):
    run(box, T0)
    assert sw.runner_is_fresh(am.read_fold(box), now=T0, fresh_s=900) is False
    run(box, T0, runner="porter")
    fold = am.read_fold(box)
    assert sw.runner_is_fresh(fold, now=at(seconds=900), fresh_s=900) is True
    assert sw.runner_is_fresh(fold, now=at(seconds=901), fresh_s=900) is False
    assert sw.runner_is_fresh(fold, now=at(seconds=-1), fresh_s=900) is False


def test_switched_off_only_stamps_and_writes_off(box, bell, monkeypatch):
    listen(box)
    sent(box)
    put(box, T0, {"message_id": None, "event": "switch", "project_id": None, "state": "on"})
    monkeypatch.setenv("VNX_MSG_ENABLED", "0")
    assert run(box, at(hours=1), runner="porter") == {"rung": 0, "reported": 0, "errors": []}
    fold = am.read_fold(box)
    assert fold.switched_on is False and fold.last_runner_sweep == at(hours=1) and points() == [] and bell == []


def test_bad_setting_and_unreadable_ledger_are_failures(box, bell, monkeypatch):
    monkeypatch.setenv("VNX_MSG_RING_AFTER_S", "soon")
    with pytest.raises(am.Refused, match="config_invalid"):
        run(box, T0)
    monkeypatch.delenv("VNX_MSG_RING_AFTER_S")
    box.mkdir(parents=True)
    (box / am.LEDGER).mkdir()
    with pytest.raises(am.LedgerUnreadable):
        run(box, T0)


def test_the_point_closes_only_when_the_message_left_the_state(box, bell):
    mid = sent(box)
    run(box, at(hours=1))

    def read():
        return next(r for r in qa.read_asked("alpha", data_root=box.parent / "alpha") if r["bron"] == 2)

    assert read()["closed"] == [] and read()["unknown"] == []
    (box / am.LEDGER).rename(box / "kept")
    (box / am.LEDGER).mkdir()
    assert len(read()["unknown"]) == 1 and points()[0]["state"] == "open"
    (box / am.LEDGER).rmdir()
    assert len(read()["unknown"]) == 1  # no ledger does not show that the message left
    (box / "kept").rename(box / am.LEDGER)
    move(box, mid, "new", "taken", at(hours=2))
    assert len(read()["closed"]) == 1 and points()[0]["state"] == "beantwoord"


@pytest.mark.skipif(importlib.util.find_spec("agent_message_bell") is None, reason="agent_message_bell is not merged")
def test_the_real_bell_answers_within_the_contract(box):
    listen(box)
    sent(box)
    assert run(box, at(seconds=120))["errors"] == []
    assert set(am.read_fold(box).rings.values()) <= {"failed", "unverified"}


C = "gamma/t0"
# The fields per line as the reader on main has them: an older version refuses anything else.
HEAD = "message_id event schema event_id ts project_id"
OLD_FIELDS = {
    "sent": "from_role to_role from_session from_account from_harness generation idempotency_key kind data_class "
            "body ref reply_to",
    "transition": "from to by_role session generation note cause decision",
    "listener": "role session harness action account pid pid_started generation run_id decision",
    "ring_claimed": "about target_role attempt", "ring": "claim outcome detail",
    "report": "reason occurrence point_ref", "sweep": "runner rung reported",
}


def unknown(box, ident, frm=A):
    mid = sent(box, ident, frm=frm)
    move(box, mid, "new", "taken", T0)
    move(box, mid, "taken", "unknown", T0)
    return mid


def test_forty_three_outcomes_give_one_ring_per_sender_and_none_after(box, bell, tmp_path):
    (tmp_path / ".vnx-data" / "gamma" / "state").mkdir(parents=True)
    listen(box, C)
    listen(box, A)
    for number in range(43):
        unknown(box, f"k{number}", frm=A if number < 40 else C)
    result = run(box, at(seconds=1))
    assert bell == [A, C] and result["rung"] == 2 and result["errors"] == []
    fold = am.read_fold(box)
    assert len(fold.claims) == 43 and list(fold.rings.values()) == ["unverified"] * 43
    assert run(box, at(seconds=2))["rung"] == 0 and len(bell) == 2
    for raw in (box / am.LEDGER).read_text().splitlines():
        line = sw.json.loads(raw)
        assert set(line) == set(f"{HEAD} {OLD_FIELDS[line['event']]}".split())


def test_a_second_ring_and_an_outcome_of_one_role_share_the_ring(box, bell):
    listen(box)
    sent(box)
    other = sent(box, "back", frm=B, to=A)
    move(box, other, "new", "taken", T0, by=A)
    move(box, other, "taken", "done", T0, by=A)
    assert run(box, at(seconds=120))["rung"] == 1 and bell == [B]
    assert attempts(box) == [1, 2]


def test_a_failed_bell_fails_every_claim_and_gives_one_error_with_the_count(box, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent_message_bell",
                        types.SimpleNamespace(ring=lambda *a, **k: 1 / 0))
    listen(box, A)
    for number in range(5):
        unknown(box, f"k{number}")
    result = run(box, at(seconds=1))
    assert result["rung"] == 0 and result["errors"] == [f"{A}: bell failed (ZeroDivisionError), 5 message(s)"]
    assert list(am.read_fold(box).rings.values()) == ["failed"] * 5


@pytest.mark.parametrize("state", ["done", "declined", "new"])
def test_a_sender_that_settles_its_own_request_is_not_rung_for_it(box, bell, state):
    listen(box, A)
    mid = unknown(box, "k1")
    put(box, T0, {"message_id": mid, "event": "transition", "project_id": "alpha", "from": "unknown", "to": state,
                  "by_role": A, "session": "sa", "generation": 1, "cause": "decision", "note": None,
                  "decision": "B-20261222-0a1b2c3d"})
    am.notify(box, [mid], now=T0)
    assert run(box, at(seconds=1))["rung"] == 0 and bell == []
    assert am.read_fold(box).messages[mid].outcomes_unseen == () and am.read_fold(box).claims == {}


def test_a_done_from_the_receiver_still_rings_the_sender(box, bell):
    listen(box, A)
    mid = sent(box)
    move(box, mid, "new", "taken", T0)
    move(box, mid, "taken", "done", T0)
    am.notify(box, [mid], now=T0)
    assert bell == [A] and len(am.read_fold(box).messages[mid].outcomes_unseen) == 1


def test_a_crash_after_the_claims_uses_up_every_attempt_of_that_ring(box, bell, monkeypatch):
    def crash(directory, listener, *, timeout_s=10.0):
        raise SystemExit("died")

    listen(box, A)
    for number in range(3):
        unknown(box, f"k{number}")
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "agent_message_bell", types.SimpleNamespace(ring=crash))
        with pytest.raises(SystemExit):
            run(box, at(seconds=1))
    assert len(am.read_fold(box).claims) == 3 and am.read_fold(box).rings == {}
    assert run(box, at(seconds=2))["rung"] == 0 and bell == []


@pytest.fixture
def left(box, bell, tmp_path, monkeypatch):
    """Conversation ``s`` took a request, a blocker and an info of ``alpha`` and released its role at T0."""
    entries = [{"role": role, "dir": str(tmp_path / role), "accounts": ["vnx"], "max_class": "own"} for role in (A, B)]
    (tmp_path / "roles.json").write_text(sw.json.dumps({"version": 1, "roles": entries, "routes": []}))
    monkeypatch.setenv("VNX_MSG_ROLES_FILE", str(tmp_path / "roles.json"))
    monkeypatch.setattr(roles, "_probe", lambda pid: ("alive", "x"))

    def call(name, session="s", when=T0, **args):
        monkeypatch.setattr(roles, "current_session", lambda: roles.Session(session, "claude_code", "vnx", 1, "x"))
        return getattr(roles, name)(box, cwd=tmp_path / B, now=when, **args)

    left = types.SimpleNamespace(listen=lambda *a: call("listen", *a, run_id=None)[1],
                                 release=lambda *a: call("release", *a, role=None, decision=None))
    left.listen()
    left.ids = [sent(box, kind, kind) for kind in ("request", "blocker", "info")]
    for mid in left.ids:
        move(box, mid, "new", "taken", T0)
    move(box, left.ids[1], "taken", "waiting", T0)
    assert left.release() == ()
    left.states = lambda: [am.read_fold(box).messages[mid].state for mid in left.ids]
    return left


KEPT, GONE = ["taken", "waiting", "taken"], ["unknown", "unknown", "taken"]


def test_the_sweep_frees_what_nobody_came_back_for(box, left):
    listen(box, A)
    released = am.read_fold(box).last_line[B]
    assert run(box, at(seconds=7200))["reported"] == 0 and left.states() == KEPT  # two hours exactly is not older
    result = run(box, at(seconds=7201))
    assert left.states() == GONE and (result["rung"], result["reported"], result["errors"]) == (1, 2, [])  # the same round tells it
    moved = [line for line in map(sw.json.loads, (box / am.LEDGER).read_text().splitlines()) if line.get("to") == "unknown"]
    assert {(line["session"], line["generation"], line["cause"], line["by_role"]) for line in moved} == {
        ("s", released.generation, "release", B)} and not am.read_fold(box).damaged
    assert run(box, at(hours=3))["reported"] == 0 and left.listen() == ()  # once, and the return finds them unknown
    assert left.states() == GONE


# A minute is what a release can be "later" than a round that waited for the lock; more is a wrong clock.
@pytest.mark.parametrize("seconds,states", [(-60, KEPT), (-61, GONE)])
def test_a_release_in_the_future_counts_as_too_old(box, left, seconds, states):
    run(box, at(seconds=seconds))
    assert left.states() == states


def test_a_release_time_that_cannot_be_read_counts_as_too_old(box, left, monkeypatch):
    real = am.read_fold(box).last_line[B].ts
    monkeypatch.setattr(sw.oq, "parse_ts", lambda value, parse=sw.oq.parse_ts: None if value == real else parse(value))
    run(box, at(seconds=1))
    assert left.states() == GONE


def test_a_role_that_is_held_or_messages_that_are_off_change_nothing(box, left, monkeypatch):
    monkeypatch.setenv("VNX_MSG_ENABLED", "0")
    run(box, at(hours=3))
    assert left.states() == KEPT
    monkeypatch.setenv("VNX_MSG_ENABLED", "1")
    assert left.listen() == ()
    run(box, at(hours=3))
    assert left.states() == KEPT


@pytest.mark.parametrize("returns", ["before", "after"])
def test_a_return_during_the_round_keeps_everything_or_finds_everything_unknown(box, left, monkeypatch, returns):
    real, calls = am.transact, []

    def transact(directory, build, *, now):
        first = not calls
        calls.append(1)
        if first and returns == "before":  # the round has read its fold; the sweep does not have the lock yet
            left.listen("s", at(seconds=7199))
        done = real(directory, build, now=now)
        if first and returns == "after":
            left.listen("s", at(seconds=7199))
        return done

    monkeypatch.setattr(am, "transact", transact)
    run(box, at(seconds=7201))
    assert left.states() == (KEPT if returns == "before" else GONE)
    assert am.read_fold(box).listeners[B].session == "s"
