"""action_ledger (ADR-118 decisions 1, 5 and 7): the one form of a line, every step, and what is damage."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import action_ledger as al

SHA, OTHER, P = "a" * 64, "b" * 64, "proj-a"
ID, NEXT = al.proposal_id(P, "k-1"), al.proposal_id(P, "k-2")
BASE = {"proposal_id": ID, "event": "", "revision_of": None, "seq": 0, "schema": "action_proposal/1", "project_id": P}


def at(minute):
    return f"2027-01-01T09:{minute:02d}:00Z"


OFFER = {"state": "open", "reason": None, "idempotency_key": "k-1", "chain_id": ID, "action": "probe.noop",
         "class": "outward", "gate": "operator", "register_version": 1, "register_sha256": SHA,
         "content_schema": "mail/1", "content_sha256": SHA, "content_ref": "item-1", "client_ref": None,
         "account_ref": "box-a", "data_class": "own", "expires_at": at(30), "description": "Do nothing",
         "producer": {"role": None, "provider": "claude", "model": "opus", "account": "vnx"}, "trigger_ref": "t-1"}
SEEN = {"content_sha256": SHA, "method": "terminal", "shown_at": at(0)}
RESULT = {"claim": 0, "state": "executed", "reason": None, "differs_in": [], "readback_sha256": SHA,
          "observed_account": "box-a", "result_ref": "r-1"}
HAND = {"state": "done_by_hand", "method": "terminal", "text": "seen \"it\"\né", "final_sha256": "not_readable"}
# name: event and fields; a sweep line stands at minute 40, after every limit
STEP = {
    "offer": ("offered", OFFER), "rule": ("offered", {**OFFER, "gate": "rule", "state": "approved"}),
    "log": ("offered", {**OFFER, "gate": "log", "state": "approved"}),
    "lost": ("offered", {**OFFER, "state": "unknown", "reason": "offer_lost"}),
    "next": ("offered", {**OFFER, "proposal_id": NEXT, "idempotency_key": "k-2", "revision_of": ID}),
    "approve": ("approved", {**SEEN, "approval_expires_at": at(30)}), "reject": ("rejected", {**SEEN, "text": "no"}),
    "void": ("approval_voided", {"offered_sha256": OTHER, "observed_account": None}),
    "claim": ("claimed", {"content_sha256": SHA, "register_sha256": SHA, "observed_account": "box-a",
                          "lease_until": at(30)}),
    "done": ("result", {**RESULT, "state": "executed"}),
    "fail": ("result", {**RESULT, "state": "dead_letter", "reason": "login_failed", "readback_sha256": None}),
    "differ": ("result", {**RESULT, "state": "unknown", "reason": "readback_differs", "differs_in": ["to"],
                          "readback_sha256": OTHER}),
    "hand": ("resolved", {**HAND, "state": "done_by_hand"}), "dead": ("resolved", {**HAND, "state": "dead_letter"}),
    "observe": ("observed", {"claim": 0, "final_sha256": OTHER}),
    "expire": ("expired", {"reason": "clock_passed", "ts": at(40)}),
    "lapse": ("approval_lapsed", {"reason": "approval_lapsed", "ts": at(40)}),
    "lease": ("lease_passed", {"reason": "lease_passed", "ts": at(40)})}


def lines(road, **last):
    """The lines of a road such as ``offer approve claim``; ``last`` replaces fields of the last one."""
    out, names = [], road.split()
    for seq, name in enumerate(names, 1):
        event, fields = STEP[name]
        line = {**BASE, "event": event, "seq": seq, "ts": max(at(seq), out[-1]["ts"] if out else ""), **fields}
        if "claim" in fields:
            line["claim"] = names.index("claim") + 1 if "claim" in names else 1
        out.append(line)
    out[-1].update(last)
    return out


def raw(line):
    return json.dumps(line, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"


NEAR = {"ts": ["2027-02-30T09:00:00Z", "2027-1-01T09:00:00Z", at(9) + "\n"], "seq": [0, 2**53, "1"],
        **{name: ["a@example.org"] for name in ("client_ref", "account_ref", "content_ref", "trigger_ref", "result_ref",
                                                "observed_account")},
        "content_sha256": ["A" * 64, "a" * 63], "revision_of": ["A-1"], "differs_in": [["to", "to"], ["zq"], "to"],
        "schema": ["action_probe/1", "action_proposal/0", "action_proposal/2"],
        "event": ["repaired", "probe_result"], "producer": [
            {**OFFER["producer"], **own} for own in ({"model": None}, {"x": 1}, {"account": "a@example.org"})]}
NULLABLE = {"revision_of", "reason", "client_ref", "account_ref", "expires_at", "observed_account", "readback_sha256",
            "result_ref"}


@pytest.mark.parametrize("name", STEP)
def test_every_wrong_value_in_a_line_is_refused(name):
    line = lines(name)[0]
    assert al.encode(line) == al.encode(dict(reversed(line.items()))) == raw(line) != raw(dict(reversed(line.items())))
    bad = [{k: v for k, v in line.items() if k != field} for field in line]
    bad += [{**line, "extra": 1}, None, [], {}]
    for field in line:
        values = [1.5, True, "", {}, [1], "\x00", 10**400] + NEAR.get(field, []) + ([] if field in NULLABLE else [None])
        bad += [{**line, field: value} for value in values if (field, value) != ("text", "\x00")]
    for one in bad:
        with pytest.raises(ValueError):
            al.encode(one)


@pytest.mark.parametrize("name, last, why", [
    ("offer", {"state": "approved"}, "state"), ("offer", {"gate": "log"}, "state"),
    ("offer", {"gate": "rule"}, "state"), ("offer", {"gate": "dispatch_door"}, "state"),
    ("offer", {"reason": "offer_lost"}, "state"), ("rule", {"reason": "offer_lost"}, "state"),
    ("rule", {"state": "claimed"}, "state"),
    ("lost", {"reason": None}, "state"), ("lost", {"reason": "superseded"}, "state"),
    ("offer", {"proposal_id": NEXT}, "proposal_id"), ("offer", {"idempotency_key": "k-2"}, "proposal_id"),
    ("offer", {"project_id": "proj-b"}, "proposal_id"), ("lost", {"proposal_id": NEXT}, "proposal_id"),
    ("offer", {"chain_id": NEXT}, "chain_id"), ("next", {"revision_of": None}, "chain_id"),
    ("lost", {"revision_of": ID}, "revision_of"),
    *((name, {"revision_of": NEXT}, "revision_of") for name in STEP if STEP[name][0] != "offered"),
    ("done", {"reason": "readback_missing"}, "reason"), ("done", {"state": "open"}, "reason"),
    ("fail", {"reason": None}, "reason"), ("fail", {"reason": "readback_missing"}, "reason"),
    ("differ", {"reason": None}, "reason"), ("differ", {"reason": "login_failed"}, "reason"),
    ("differ", {"differs_in": []}, "differs_in"), ("differ", {"reason": "readback_missing"}, "differs_in"),
    ("done", {"differs_in": ["to"]}, "differs_in"), ("fail", {"differs_in": ["to"]}, "differs_in"),
    *(("done", {field: None}, "executed") for field in ("readback_sha256", "observed_account", "result_ref"))])
def test_fields_that_do_not_belong_together_are_refused(name, last, why):
    with pytest.raises(ValueError, match=f"^{why}$"):
        al.encode(lines(name, **last)[0])


def folded(road, **last):
    return al.fold(b"".join(map(al.encode, lines(road, **last))), P)


def damaged_last(good, bad):
    """``bad`` after the lines ``good`` is one damage of exactly those bytes, and the picture stays as it was."""
    before, got = al.fold(good, P), al.fold(good + bad, P)
    assert before.code is None and got.code == "ledger_damaged", bad
    found = [(d.offset, d.length, d.sha256) for d in got.damaged]
    assert found == [(len(good), len(bad), al.hashlib.sha256(bad).hexdigest())]
    assert (got.proposals, got.last_seq, got.last_ts) == (before.proposals, before.last_seq, before.last_ts)


# The table of decision 5 by hand: road to a state -> that state and every good step with the state after it.
HANDS = {"hand": "done_by_hand", "dead": "dead_letter"}
OPEN = {"approve": "approved", "reject": "rejected", "expire": "expired", "hand": "done_by_hand", "next": "expired"}
NOT_AGAIN = {name: state for name, state in OPEN.items() if name != "approve"}
CLAIMED = {"done": "executed", "fail": "dead_letter", "differ": "unknown", "lease": "unknown"}
UNKNOWN = {"done": "executed", "differ": "unknown", **HANDS}
RULE = {"claim": "claimed", "void": "open", "expire": "expired", "next": "expired", **HANDS}
TABLE = {
    "offer": ("open", OPEN), "offer approve lapse": ("open", NOT_AGAIN), "offer approve void": ("open", NOT_AGAIN),
    "offer approve": ("approved", {"claim": "claimed", "void": "open", "lapse": "open", **NOT_AGAIN}),
    "rule": ("approved", RULE), "log": ("approved", RULE),
    "rule void": ("open", {"expire": "expired", "next": "expired", **HANDS}),
    "offer approve claim": ("claimed", CLAIMED), "log claim": ("claimed", CLAIMED), "rule claim": ("claimed", CLAIMED),
    "rule claim lease": ("unknown", UNKNOWN), "rule claim differ": ("unknown", HANDS),
    "rule claim lease differ": ("unknown", HANDS), "lost": ("unknown", HANDS),
    "rule claim done": ("executed", {"observe": "executed"}),
    "rule claim lease done": ("executed", {"observe": "executed"}), "offer reject": ("rejected", {"next": "rejected"}),
    "offer expire": ("expired", {"next": "expired"}), "rule claim fail": ("dead_letter", {"next": "dead_letter"}),
    "rule dead": ("dead_letter", {"next": "dead_letter"}), "offer hand": ("done_by_hand", {}),
    "offer next": ("expired", {})}


@pytest.mark.parametrize("road", TABLE)
def test_every_pair_of_a_state_and_an_event(road):
    state, good = TABLE[road]
    data = b"".join(map(al.encode, lines(road)))
    assert al.fold(data, P).code is None and al.fold(data, P).proposals[ID].state == state
    for name in STEP:
        bad = al.encode(lines(f"{road} {name}")[-1])
        if name in good:
            got = al.fold(data + bad, P)
            assert got.proposals[ID].state == good[name] and got.code is None, name
        else:
            damaged_last(data, bad)


def test_only_an_offer_starts_a_proposal():
    for name in STEP:
        assert (folded(name).code is None) == (name in ("offer", "rule", "log", "lost")), name


THERE = al.proposal_id("proj-b", "k-1")


@pytest.mark.parametrize("road, last", [
    *((road, {"content_sha256": OTHER}) for road in ("offer approve", "offer reject", "rule claim")),
    ("rule void", {"offered_sha256": SHA}), ("rule claim done observe", {"claim": 1}),
    *(("rule claim done", last) for last in ({"claim": 1}, {"readback_sha256": OTHER}, {"observed_account": "box-b"})),
    *((road, {"ts": at(29)}) for road in ("offer expire", "offer approve lapse", "rule claim lease")),
    ("offer approve claim", {"ts": at(30)}), ("offer approve", {"ts": at(30)}), ("offer approve", {"ts": at(0)}),
    ("rule claim lease differ", {"reason": "readback_missing", "differs_in": []}), ("offer next", {"chain_id": NEXT}),
    ("offer approve", {"seq": 1}), ("offer approve", {"seq": 3}), ("offer approve", {"proposal_id": NEXT}),
    ("offer", {"project_id": "proj-b", "proposal_id": THERE, "chain_id": THERE})])
def test_a_condition_that_the_lines_show(road, last):
    *good, bad = map(al.encode, lines(road, **last))
    damaged_last(b"".join(good), bad)


@pytest.mark.parametrize("road", [
    "offer", "offer approve", "offer reject", "rule void", "rule claim", "rule claim done", "rule claim fail",
    "rule hand", "rule claim differ", "rule claim lease", "rule claim done observe", "offer expire",
    "offer approve lapse"])
def test_every_wrong_value_is_damage(road):
    *good, line = lines(road)
    good = b"".join(map(al.encode, good))
    bad = [{k: v for k, v in line.items() if k != name} for name in line] + [{**line, "extra": 1}]
    for name in line:
        values = [1.5, True, "", {}, [1], "\x00", 10**400] + NEAR.get(name, []) + ([] if name in NULLABLE else [None])
        # A text may hold a NUL, and a higher schema is ``ledger_newer``: that one has its own test.
        bad += [{**line, name: value} for value in values if (name, value) != ("text", "\x00")
                and value != "action_proposal/2"]
    for one in [*bad, {**line, "state": "unknown", "reason": "offer_lost", "revision_of": ID}]:  # "offer": itself
        damaged_last(good, raw(one))


def test_bytes_that_are_no_line():
    good, line = al.encode(lines("offer")[0]), al.encode(lines("offer hand")[1])
    seqs = [line.replace(b":2,", x) for x in (b":" + b"9" * 5000 + b",", b":NaN,", b":2,\"seq\":2,", b": 2,")]
    accents = [line.replace("é".encode(), new) for new in (b"\\u00e9", b"\\ud800")]
    for bad in (b"\n", b"\xff\n", b"[" * 100_000 + b"\n", b"[]\n", b"NaN\n", *seqs, *accents,
                line.replace(b"\n", b"\r\n"), raw(dict(reversed(lines("offer hand")[1].items())))):
        damaged_last(good, bad)
    assert al.fold(b"", P) == al.Fold({}, 0, None, (), None)


def test_a_torn_claim_never_counts():
    good, claim = al.encode(lines("rule")[0]), al.encode(lines("rule claim")[1])
    for end in range(1, len(claim)):
        damaged_last(good, claim[:end])
    assert al.fold(good + claim, P).proposals[ID].claim == 2


def test_a_newer_schema_wins_over_damage():
    rule, claim, done = map(al.encode, lines("rule claim done"))
    newer = raw({**lines("rule claim")[1], "schema": "action_proposal/12", "more": 1})
    for data, count in ((rule + newer, 0), (rule + b"x\n" + newer + claim + b"y\n", 2), (rule + newer + b"x\n", 1)):
        got = al.fold(data, P)
        assert (got.code, len(got.damaged), got.last_seq) == ("ledger_newer", count, 1)
        assert got.proposals[ID].state == "approved"
    assert al.fold(rule + newer[:-1], P).code == "ledger_damaged"
    got = al.fold(rule + done + claim + b"x\n", P)  # the claim is good in itself, but nothing is a step after damage
    assert [d.offset for d in got.damaged] == [len(rule), len(rule + done + claim)] and got.proposals[ID].claim is None


def test_what_a_proposal_holds():
    got = folded("rule claim lease differ").proposals[ID]
    assert (got.claim, got.lease_until, got.state_since, got.reason) == (2, at(30), at(40), "readback_differs")
    assert (got.difference_seen, got.differs_in) == (True, ("to",))
    got = folded("offer approve void").proposals[ID]
    assert (got.voided, got.reason, got.approval_expires_at, got.state_since) == (True, "content_changed", None, at(3))
    got = folded("offer approve next").proposals
    assert (got[ID].reason, got[ID].successor) == ("superseded", NEXT)
    assert (got[NEXT].offered["chain_id"], got[NEXT].state) == (ID, "open")
    lost = {"state": "unknown", "reason": "offer_lost"}
    assert folded("rule claim next", **lost).proposals[ID].state == "claimed"
    assert folded("next", **lost, chain_id=NEXT).code is None
    for frozen in (got, got[ID].offered, got[ID].offered["producer"]):
        with pytest.raises(TypeError):
            frozen["x"] = 1


def test_the_example_line_of_the_adr():
    adr = Path(__file__).resolve().parent.parent / "docs/governance/decisions/ADR-118-approval-box.md"
    line = next(row for row in adr.read_text(encoding="utf-8").splitlines() if row.startswith('{"proposal_id"'))
    line = line.replace("5b1f…", "5b1f" * 16).replace("a407cff97d19…", "a407cff97d19".ljust(64, "0"))
    assert al.encode(json.loads(line)) == line.encode() + b"\n"
    assert al.proposal_id("proj-a", "draft-4711") == "A-92ccdbf7cfcde770"


def fold_events(count):
    """Folds ``count`` rule lines and returns the trace events of the frames in ``al``."""
    ids = {n: al.proposal_id(P, f"k-{n}") for n in range(1, count + 1)}
    data = b"".join(raw({**lines("rule")[0], "seq": n, "idempotency_key": f"k-{n}", "proposal_id": own,
                         "chain_id": own}) for n, own in ids.items())
    events = 0

    def trace(frame, event, arg):
        nonlocal events
        if frame.f_code.co_filename != al.__file__:
            return None
        events += 1
        return trace

    previous = sys.gettrace()
    try:
        sys.settrace(trace)
        got = al.fold(data, P)
    finally:
        sys.settrace(previous)
    assert (got.code, got.last_seq) == (None, count)
    return events


def extra_events_per_line():
    short, middle, long = (fold_events(n) for n in (100, 200, 400))
    return (middle - short) / 100, (long - middle) / 200


def test_a_long_ledger_costs_the_same_per_line():
    """It finds a loop over the earlier lines in this module, and not a copy inside one built-in call."""
    first, second = extra_events_per_line()
    assert first > 0 and first == second


def test_the_measure_sees_a_loop_over_the_earlier_lines(monkeypatch):
    source = "def step(proposals, line):\n    for _ in proposals:\n        pass\n    real(proposals, line)\n"
    namespace = {"real": al._step}
    exec(compile(source, al.__file__, "exec"), namespace)
    monkeypatch.setattr(al, "_step", namespace["step"])
    first, second = extra_events_per_line()
    assert first < second
