"""action_resolve (ADR-118 decisions 5 and 12): a person ends a proposal, and the clock closes the rest. Ids are invented."""
import json
from datetime import datetime

import pytest
from test_action_ledger import ID, NEXT, SHA, P, al, at, lines, raw
from test_action_ledger_write import SPAWN, SWEEP, events, line, put, refused, stopping, trio, w  # noqa: F401  trio is a fixture
from test_action_output import GITHUB as TOKEN
from test_action_repair import NEWER, ledger, now  # noqa: F401  ledger is a fixture

import action_output
import action_resolve as ar

HAND, DEAD, NONE = "done_by_hand", "dead_letter", "A-" + "0" * 16
NEW, AGAIN, OVER, STEP = "new", "repeated", "already_ended", "transition_refused"
UNKNOWN = [f"{offer} claim {end}" for offer in ("offer approve", "rule") for end in ("differ", "lease")] + ["lost"]
# Each state by its road, and what ``done_by_hand`` and ``dead_letter`` give there.
TABLE = [
    *((road, NEW, STEP) for road in ("offer", "offer approve", "offer approve void", "offer approve lapse")),
    *((road, NEW, NEW) for road in ("rule", "log", "rule void", *UNKNOWN)),
    *((road, STEP, STEP) for road in ("offer approve claim", "rule claim")),
    *((road, OVER, OVER) for road in ("offer approve claim done", "offer approve claim fail", "offer reject", "offer expire",
                                      "rule claim done", "rule claim fail", "rule expire")),
    *((road, AGAIN, OVER) for road in ("offer hand", "rule hand")),
    *((road, OVER, AGAIN) for road in ("rule dead", "offer approve claim differ dead"))]


def made(ledger, road):  # noqa: F811
    """The bytes of a road without an expiry, so that only its own lines move the proposal."""
    first, *rest = lines(road)
    ledger.write_bytes(raw({**first, "expires_at": first["expires_at"] if "expire" in road else None}) + b"".join(map(raw, rest)))
    return ledger.read_bytes()


def plan(ledger, outcome=HAND, minute=41, own=ID):  # noqa: F811
    return ar.plan(ledger, P, own, outcome=outcome, now=now(minute))


def resolve(ledger, outcome=HAND, minute=41, own=ID, reason="seen", final=None, shown=None):  # noqa: F811
    return ar.resolve(ledger, P, own, outcome=outcome, reason=reason, final_sha256=final, shown=shown, now=now(minute))


@pytest.mark.parametrize("outcome", [HAND, DEAD])
@pytest.mark.parametrize("road, hand, dead", TABLE, ids=[row[0] for row in TABLE])
def test_each_state_against_each_outcome(ledger, road, hand, dead, outcome):  # noqa: F811
    want, minute = hand if outcome == HAND else dead, 41 if {"lapse", "lease", "expire"} & {*road.split()} else 10
    before = made(ledger, road)
    if want in (OVER, STEP):
        refused(want, plan, ledger, outcome, minute)
        refused(want, resolve, ledger, outcome, minute)  # ``shown`` is wrong here, and it is the last check
        assert ledger.read_bytes() == before
        return
    shown = plan(ledger, outcome, minute)
    assert shown == w.read(ledger, P).proposals[ID] and ledger.read_bytes() == before
    if want == NEW:
        for wrong in (None, {}, al.fold(raw(lines("next")[0]), P).proposals.get(NEXT)):
            refused("confirmation_differs", resolve, ledger, outcome, minute, ID, "seen", None, wrong)
        assert ledger.read_bytes() == before
        assert resolve(ledger, outcome, minute, shown=shown) == ar.Resolved(outcome, False)
        before = ledger.read_bytes()
        assert w.read(ledger, P).proposals[ID].state == outcome
    again = resolve(ledger, outcome, minute + 1, reason="another", final=SHA if outcome == HAND else None)
    assert again == ar.Resolved(outcome, True) and ledger.read_bytes() == before


def test_an_open_claim_is_refused_and_the_same_call_after_the_lease_ends_it(ledger):  # noqa: F811
    before = made(ledger, "rule claim")
    for call in (plan, resolve):
        refused(STEP, call, ledger, DEAD, 29)
    assert ledger.read_bytes() == before
    shown = plan(ledger, DEAD, 30)
    assert (shown.state, shown.reason) == ("unknown", "lease_passed") and ledger.read_bytes() == before
    # The operator needs a minute to type, and the sweep then writes another time than the plan showed.
    assert resolve(ledger, DEAD, 31, shown=shown) == ar.Resolved(DEAD, False)
    assert [json.loads(one)["event"] for one in ledger.read_bytes().splitlines()[2:]] == ["lease_passed", "resolved"]


@pytest.mark.parametrize("result, code, state", [("differ", "confirmation_differs", "unknown"), ("done", OVER, "executed")])
def test_a_result_between_plan_and_resolve_stands(ledger, result, code, state):  # noqa: F811
    made(ledger, "rule claim lease")
    shown = plan(ledger)
    put(ledger, 41, line(result, claim=2))
    before = ledger.read_bytes()
    refused(code, resolve, ledger, HAND, 41, ID, "seen", None, shown)
    assert ledger.read_bytes() == before and w.read(ledger, P).proposals[ID].state == state


def test_the_order_of_the_codes_before_the_state(ledger):  # noqa: F811
    for call in (plan, resolve):
        refused("ledger_unreadable", call, ledger.parent / "absent" / ledger.name)
    refused("proposal_unknown", plan, ledger)
    assert not list(ledger.parent.glob("a*"))
    before = made(ledger, "rule")
    for data, minute, own, code in ((before + b"x\n", -10, NONE, "ledger_damaged"), (NEWER, -10, NONE, "ledger_newer"),
                                    (before, -10, NONE, "clock_went_back"), (before, 20, NONE, "proposal_unknown")):
        ledger.write_bytes(data)
        for call in (plan, resolve):
            refused(code, call, ledger, HAND, minute, own)
        assert ledger.read_bytes() == data
    bad = [(name, field, value) for name, field, values in (
        ("own", "proposal_id", (None, 5, "A-1", TOKEN)),
        ("outcome", "outcome", (None, [HAND], "executed", "rejected", "expired", "open", TOKEN)),
        ("reason", "reason", (None, 5, "", " \n", "x" * 501, "\ud800")),
        ("final", "final_sha256", (5, "", "A" * 64, SHA[1:], SHA + "\n", TOKEN))) for value in values]
    ledger.write_bytes(before + b"x\n")  # each of these comes before what the ledger gives
    for name, field, value in bad:
        for call in (plan, resolve)[name in ("reason", "final"):]:
            refused(f"input_invalid: {field}", lambda: call(ledger, **{name: value}))
    refused("input_invalid: final_sha256", lambda: resolve(ledger, DEAD, final=SHA))
    assert ledger.read_bytes() == before + b"x\n"


@pytest.mark.parametrize("outcome, final, reason, text", [
    (HAND, SHA, f"  sent, see {TOKEN} ", None), (HAND, None, "é" * 500 + "\n", "é" * 500), (DEAD, "not_readable", "gone", "gone")])
def test_the_whole_line_and_a_secret_in_the_reason(ledger, monkeypatch, outcome, final, reason, text):  # noqa: F811
    before = made(ledger, "rule")

    def written():
        ledger.write_bytes(before)
        resolve(ledger, outcome, reason=reason, final=final, shown=plan(ledger))
        assert TOKEN not in ledger.read_text()
        return json.loads(ledger.read_bytes()[len(before):])
    whole = {"proposal_id": ID, "event": "resolved", "revision_of": None, "seq": 2, "schema": "action_proposal/2", "project_id": P,
             "ts": at(41), "state": outcome, "method": "terminal", "text": text or action_output.masked(reason.strip()),
             "final_sha256": final or "not_readable"}
    assert written() == whole and whole["text"].startswith((text or "sent, see "))
    monkeypatch.setattr(action_output.secret_patterns, "mask", lambda value: [][len(value)])
    assert written() == {**whole, "text": action_output.LEFT_OUT}


def test_a_stop_at_each_byte_of_the_line(ledger, monkeypatch):  # noqa: F811
    before, shown = made(ledger, "rule"), plan(ledger)
    resolve(ledger, shown=shown)
    for stop in range(len(ledger.read_bytes()) - len(before)):
        ledger.write_bytes(before)
        with monkeypatch.context() as patch:
            stopping(patch, stop)
            refused("write_failed", resolve, ledger, HAND, 41, ID, "seen", None, shown)
        assert w.read(ledger, P).code == ("ledger_damaged" if stop else None)
        assert w.read(ledger, P).proposals[ID] == shown


def test_the_sweep_names_its_own_lines_and_only_those(trio, monkeypatch):  # noqa: F811
    before, nothing = trio.read_bytes(), ar.Swept((), (), ())
    assert ar.sweep(trio, P, now=now(29)) == nothing and trio.read_bytes() == before
    assert ar.sweep(trio, P, now=now(30)) == ar.Swept((ID,), (NEXT,), (al.proposal_id(P, "k-3"),)) and events(trio) == SWEEP
    swept = trio.read_bytes()
    assert ar.sweep(trio, P, now=now(30)) == nothing and trio.read_bytes() == swept
    trio.write_bytes(before)
    real = w._lock

    def after_the_other(path, mode):  # its sweep has the same second, and it leaves one passed offer
        child = SPAWN.Process(target=put, args=(path, 30, line("offer", 7)))
        child.start()
        child.join()
        assert child.exitcode == 0
        return real(path, mode)
    monkeypatch.setattr(w, "_lock", after_the_other)
    assert ar.sweep(trio, P, now=now(30)) == ar.Swept((al.proposal_id(P, "k-7"),), (), ())
    assert events(trio) == [*SWEEP, "offered", "expired"]


def test_the_sweep_without_a_ledger_and_with_one_that_it_must_refuse(ledger):  # noqa: F811
    def sweep(path=ledger, when=now(41)):
        return ar.sweep(path, P, now=when)
    assert sweep() == ar.Swept((), (), ()) and not list(ledger.parent.glob("a*"))
    refused("ledger_unreadable", sweep, ledger.parent / "absent" / ledger.name)
    refused(None, sweep, ledger.with_name("other"))
    refused(None, sweep, ledger, datetime(2027, 1, 1))
    assert not list(ledger.parent.glob("a*"))
    before = made(ledger, "rule claim")
    for data, minute, code in ((before + b"x\n", 41, "ledger_damaged"), (before, -10, "clock_went_back")):
        ledger.write_bytes(data)
        refused(code, sweep, ledger, now(minute))
        assert ledger.read_bytes() == data
