"""``vnx action proof`` (ADR-123 decisions 6, 8 to 11, 15): who decided, and how often a person helped. All is invented."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_action_cli import INPUT, action_cli, call, home, ledger, no, setting  # noqa: F401  two are fixtures
from test_action_ledger import ID, OTHER, P, SHA, al, hurt
from test_action_ledger_schema2 import PHONE, step
from test_action_repair import NEWER, mend, now

import action_ledger_write as w
import action_proof as ap
import operator_queue as oq

DAY, NEXT_DAY, GONE, HERE = "2027-01-01", "2027-01-02", "missing", "present"
TWO, THREE, EIGHT, NINE = (al.proposal_id(P, f"k-{n}") for n in (2, 3, 8, 9))
STOP, BY_HAND, WHOLE = ("reject", 3, {"follow_up": "drop", "round": 3}), {"final_sha256": OTHER}, dict.fromkeys(("who", "model", "account", "reason"), HERE)


@pytest.fixture
def box(home):  # noqa: F811
    assert hasattr(ap, "report"), "there is no report yet"  # without it each test fails here
    return ledger(home)


def put(box, when, *steps):
    """Lines through the one writer; a step is a name of ``STEPS``, the number of its proposal, and other fields."""
    made = [json.loads(step(1, name, n, **last)).items() for name, n, last in steps]
    w.transact(box, P, lambda _: [{k: v for k, v in one if k not in ("seq", "schema", "project_id", "ts")} for one in made], now=when)


def chain(n, name="rule"):
    return name, n, {"chain_id": al.proposal_id(P, f"k-{n}"), "expires_at": None}


def report(box, first=DAY, last=DAY, when=now(50)):
    return ap.report(P, state_dir=box.parent, first=first, last=last, now=when)


def ask(box, about=None):
    oq.open_point(P, bron=8, ref="antwoord:" + "0a" * 6, vraag="Go on?", sluit_bij="an answer", opened_by="t0",
                  state_dir=box.parent, extra={"about": about} if about else None)


OFFER, NEXT, DONE = ("offer", 1, {}), ("offer", 2, {"of": 1, "expires_at": None}), [("claim", 1, {}), ("done", 1, {"claim": 3})]
YES, NO, AGAIN = (("approve", 1, {}), ("reject", 1, {"follow_up": "drop"}), ("reject", 1, {"follow_up": "revise"}))
CASES = {  # what follows on the offer, or a whole ledger; ``steered``, ``steered_by``, the state, the totals that are not zero
    "revise": ([AGAIN], True, ["revise"], "rejected", {}), "drop": ([NO], False, [], "rejected", {"dropped": 1}),
    "another text by hand": ([("hand", 1, BY_HAND)], True, ["changed_by_hand"], "done_by_hand", {}),
    "the same text by hand": ([("hand", 1, {"final_sha256": SHA})], False, [], "done_by_hand", {}),
    "not readable": ([("hand", 1, {})], None, [], "done_by_hand", {}), "expired": ([], False, [], "expired", {"expired": 1}),
    "a fact beside not readable": ([AGAIN, NEXT, ("hand", 2, {})], True, ["revise"], "done_by_hand", {}),
    "a drop after all": ([AGAIN, NO], True, ["revise"], "rejected", {"dropped": 1}), "replaced": ([NEXT], False, [], "open", {"replaced": 1}),
    "withdrawal": ([("reject", 1, {})], False, [], "rejected", {"withdrawn": 1}), "approval": ([YES, *DONE], False, [], "executed", {"terminal": 1}),
    "phone": ([("approve", 1, PHONE), *DONE, ("observe", 1, {"claim": 3, "final_sha256": SHA})], False, [], "executed", {"passkey": 1}),
    "changed later": ([YES, *DONE, ("observe", 1, {"claim": 3})], False, [], "executed", {"terminal": 1, "changed_after_execution": 1}),
    "offer lost": (step(1, "offer", state="unknown", reason="offer_lost"), None, [], "unknown", {}),
    "first form": (step(1, "offer", first=True) + step(2, "reject", first=True), None, [], "rejected", {})}


@pytest.mark.parametrize("case", CASES)
def test_each_fact_alone_and_with_each_inbox(box, case):
    steps, steered, by, state, totals = CASES[case]
    box.write_bytes(steps if isinstance(steps, bytes) else b"")
    for minute, one in enumerate([] if isinstance(steps, bytes) else [OFFER, *steps], 1):
        put(box, now(minute), one)
    inbox = box.with_name(oq.LEDGER_FILENAME)
    def got():
        (one,), sums = (answer := report(box))["chains"], answer["totals"]
        assert (one["chain_id"], one["started_at"][:10], one["state"]) == (ID, DAY, state)
        assert (sums["steered"], sums["steered_unknown"]) == (one["steered"] is True, one["steered"] is None)
        assert {name: n for name, n in {**sums, **sums["approved_by_method"]}.items() if n and name in (*ap._COUNTED, "terminal", "passkey")} == totals
        return one["steered"], one["steered_by"]
    assert got() == (steered, by) and not inbox.exists()  # no file is an empty inbox, as its reader says
    for about, want in ((None, (steered, by)), (NINE, (steered, by)), (ID, (True, [*by, "question"]))):
        assert ask(box, about) is None and got() == want
        inbox.unlink()
    for bad in (b"x\n", b'{"kind":[]}\n', b"[" * 99_999, b"\xff", None):
        inbox.write_bytes(bad) if bad else (inbox.unlink(), inbox.mkdir())
        assert got() == (True if by else None, by)


@pytest.mark.parametrize("last, limit, want", [
    (STOP, "2", True), (("hand", 3, {}), "2", True), (STOP, "3", False), (("reject", 3, {"round": 3}), "2", False), (("approve", 3, {}), "2", False)])
def test_rounds_and_escalated(box, last, limit, want):
    setting(box.parent, {"VNX_ACTION_REVISION_ROUNDS": limit}, P)
    for minute, one in enumerate([OFFER, AGAIN, NEXT, ("offer", 3, {"of": 2}), last], 1):
        put(box, now(minute), one)
    one, = report(box, when=now(20))["chains"]
    assert (one["rounds"], one["escalated"], one["open_to_decision_s"]) == (3, want, 60)


@pytest.mark.parametrize("seconds, fast", [(0, 1), (10, 1), (11, 0)])
def test_the_clock_of_a_decision_and_who_decided(box, seconds, fast):
    def seen(when):
        (one,), sums = (answer := report(box, when=when))["chains"], answer["totals"]
        return one["open_to_decision_s"], one["answers"][0]["who"], sums["approved_fast"]
    put(box, now(1), OFFER)
    assert (seen(now(2)), seen(now(50))) == ((None, GONE, 0), (None, HERE, 0))  # at minute 30 the clock decides
    put(box, now(1, seconds), ("approve", 1, {"approval_expires_at": "2027-01-01T09:10:00Z"}))
    assert (seen(now(5)), seen(now(20))) == ((seconds, HERE, fast), (seconds, GONE, fast))  # it lapsed at minute 10
    put(box, now(20), ("approve", 1, {}))  # open again since minute 10, and not since the line of the sweep
    assert seen(now(21)) == (seconds, HERE, fast)


@pytest.mark.parametrize("name, decided", [("offer", True), ("rule", False), ("log", False)])
def test_each_answer_missing_alone_for_each_gate(box, name, decided):
    one = al.fold(step(1, name), P).proposals[ID]
    maker = [(answer, {"producer": {**one.offered["producer"], key: bad}}) for bad in (None, "", 5)
             for answer, key in (("model", "model"), ("model", "provider"), ("account", "account"))]
    rule = [] if decided else [("who", {"class": None}), ("who", {"class": ""}), ("who", {"register_sha256": None})]
    for answer, bad in (("", {}), ("who", {"gate": None}), ("who", {"gate": "zq"}), ("reason", {"trigger_ref": None}), *maker, *rule):
        got = ap._answers(ID, replace(one, offered={**one.offered, **bad}), decided)
        assert got == {"proposal_id": ID, **WHOLE, **({answer: GONE} if answer else {})}


@pytest.mark.parametrize("count, last, share, reason", [
    (29, None, None, "too_few"), (30, None, 0.0, None), (31, BY_HAND, 1 / 31, None), (30, {}, None, "steered_unknown")])
def test_the_share(box, count, last, share, reason):
    put(box, now(1), *map(chain, range(1, count + 1)), *([] if last is None else [("hand", 1, last)]))
    assert report(box)["totals"].items() >= {"chains": count, "share": share, "share_reason": reason}.items()


def test_the_period_and_a_successor_that_starts_no_chain(box):
    start, day = datetime(2027, 1, 1, tzinfo=timezone.utc), timedelta(days=1)
    for n, when in ((7, start - timedelta(seconds=1)), (8, start), (1, start + day - timedelta(seconds=1))):
        put(box, when, chain(n, "offer"))
    put(box, start + day, NEXT, chain(9))
    for first, last, want in ((DAY, DAY, [EIGHT, ID]), (NEXT_DAY, NEXT_DAY, [NINE]), (DAY, NEXT_DAY, [EIGHT, ID, NINE])):
        assert [one["chain_id"] for one in report(box, first, last, start + 2 * day)["chains"]] == want
    for first, last, name in ((NEXT_DAY, DAY, "from"), (DAY, "2027-01-04", "to"), (None, DAY, "from"), (DAY, "2027-1-1", "to")):
        with pytest.raises(w.ActionRefused, match=f"^{INPUT}: {name}$"):
            report(box, first, last, start + 2 * day)


def test_a_repair_hides_no_chain_and_what_is_lost_is_never_a_no(box):
    put(box, now(1), OFFER, chain(9))
    box.write_bytes(box.read_bytes() + hurt(step(3, "reject", follow_up="revise")) + hurt(step(4, "offer", 3, chain_id=THREE)))
    mend(box, "damaged")
    lost, first, other = report(box)["chains"]
    assert lost == {"chain_id": THREE, "started_at": None, "steered": None, "steered_by": [], "rounds": None, "state": "unknown",
                    "escalated": None, "open_to_decision_s": None, "answers": [{"proposal_id": THREE, **dict.fromkeys(WHOLE, GONE)}]}
    assert first.items() >= {"steered": None, "state": "unknown", "rounds": 1, "escalated": None,
                             "answers": [{"proposal_id": ID, **WHOLE, "who": GONE}]}.items()
    assert other["steered"] is False and report(box, NEXT_DAY, NEXT_DAY, now(24 * 60))["chains"] == []
    put(box, now(30), ("hand", 1, BY_HAND), ("hand", 3, BY_HAND))
    lost, first, _ = report(box)["chains"]  # of the lost offer nobody knows the hash, so nobody can compare
    assert (lost["steered"], first["steered_by"], first["open_to_decision_s"]) == (None, ["changed_by_hand"], None)


def test_the_command_writes_nothing_and_gives_the_same_bytes(box, home, call, monkeypatch, capfdbinary):  # noqa: F811
    argv = ["proof", "--project", P, "--from", DAY, "--to", DAY, "--json"]
    monkeypatch.setattr(action_cli, "datetime", SimpleNamespace(now=lambda _zone: now(50)))
    setting(box.parent, {"VNX_BUSINESS": "off"}, P)
    put(box, now(1), OFFER), ask(box, ID)  # it has expired at minute 50, and a sweep would say so
    files = {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
    printed = [(action_cli.main(argv), capfdbinary.readouterr().out) for _ in range(2)]
    assert printed[0] == printed[1] and json.loads(printed[0][1]) == {"contract": "vnx-action/1", "ok": True, **report(box)}
    assert {path: path.read_bytes() for path in home.rglob("*") if path.is_file()} == files
    for data, code in ((b"x\n", "ledger_damaged"), (NEWER, "ledger_newer")):
        box.write_bytes(data)
        assert call(*argv) == no(code, 78)
