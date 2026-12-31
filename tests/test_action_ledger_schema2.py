"""The second form of a line in the approval box (ADR-123): its fields, its steps, and both forms in one file."""
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from test_action_ledger import (BASE, ID, OTHER, P, SHA, STEP, TABLE, al, at, damaged_last, hurt, lines,
                                mended, raw)
from test_action_probe_ledger import PASSED

ONE, TWO, KEY = "action_proposal/1", "action_proposal/2", "K-" + "0a" * 8
NEW = {"approved": {"key_id": None}, "rejected": {"key_id": None, "follow_up": None, "round": 1},
       "approval_voided": {"reason": "content_changed"}}
PHONE = {"method": "passkey", "key_id": KEY, "shown_at": None}
WITHDRAWN = {"offered_sha256": None, "reason": "key_withdrawn"}
NOTHING = {"follow_up": None, "round": None, "method": None, "key_id": None}
DAY = {"day": "2027-01-01", "ran": True, "box": "on", "items_in": 3, "items_offered": 2, "items_incomplete": 1}
STEPS = {**STEP, "day": ("day_checked", {"proposal_id": None, **DAY}),
         "accept": ("day_accepted", {"proposal_id": None, "day": DAY["day"], "method": "terminal", "text": "seen"})}


def second(line, **last):
    return {**line, "schema": TWO, **NEW.get(line["event"], {}), **last}


def step(seq, name, n=1, of=None, first=False, **last):
    """Line ``seq`` about proposal ``n`` of the chain of proposal 1, in the second form unless ``first``."""
    event, fields = STEPS[name]
    own = {"proposal_id": al.proposal_id(P, f"k-{n}")}
    if event == "offered":
        own.update({"idempotency_key": f"k-{n}", "chain_id": ID, "revision_of": of and al.proposal_id(P, f"k-{of}")})
    line = {**BASE, "event": event, "seq": seq, "ts": at(seq), **fields, **({} if "day" in fields else own)}
    return raw({**line, **last} if first else second(line, **last))


def good(data, n=1):
    got = al.fold(data, P)
    assert got.code is None, got.damaged
    return got.proposals[al.proposal_id(P, f"k-{n}")]


def new(one):
    return {name: getattr(one, name) for name in NOTHING}


@pytest.mark.parametrize("road", TABLE)
def test_both_forms_give_the_same_picture_in_every_order(road):
    first, pictures = lines(road), []
    for forms in ((ONE,), (TWO,), (ONE, TWO), (TWO, ONE)):
        rows = [second(line) if forms[n % len(forms)] == TWO else line for n, line in enumerate(first)]
        got = al.fold(b"".join(map(raw, rows)), P)
        assert got.code is None and got.proposals[ID].state == TABLE[road][0]
        stands = road.startswith(("offer approve", "offer reject")) and road.split()[-1] not in ("void", "lapse")
        said = {**NOTHING, "method": "terminal" if stands else None}
        assert forms != (ONE,) or all(new(one) == said for one in got.proposals.values())
        pictures.append([replace(one, offered={**one.offered, "schema": ONE}, follow_up=None, round=None, key_id=None)
                         for one in got.proposals.values()])
    assert pictures == pictures[:1] * 4


WRONG_KEY, WRONG_DAY = ["K-1", "K-" + "A" * 16, KEY + "\n", "", 1, True], [None, "2027-02-30", "2027-1-01", "", 1]
CHOICE = {"method": ["phone", None, 1, "passkey"], "key_id": [KEY, *WRONG_KEY], "shown_at": [None, "", 1]}
BY_PHONE = {"method": ["terminal"], "key_id": [None, *WRONG_KEY], "shown_at": [at(0)]}
COUNTS = [None, -1, 1.0, True, "1", 2**53]


@pytest.mark.parametrize("before, name, base, wrong", [
    ("offer", "approve", {}, CHOICE), ("offer", "approve", PHONE, BY_PHONE), ("offer", "reject", PHONE, BY_PHONE),
    ("offer", "reject", {}, {**CHOICE, "follow_up": ["", "again", 1, True], "round": [0, 2, *COUNTS]}),
    ("offer approve", "void", {}, {"reason": [None, "", "clock_passed", 1, "key_withdrawn"],
                                   "offered_sha256": [None, SHA, "x", 1]}),
    ("offer approve", "void", WITHDRAWN, {"reason": ["content_changed"], "offered_sha256": [OTHER]}),
    ("offer", "day", {}, {"day": WRONG_DAY, "ran": [None, 1, "true"], "box": [None, "off", "", True],
                          "items_in": [1, *COUNTS], "items_offered": [4, *COUNTS], "items_incomplete": [4, *COUNTS],
                          "proposal_id": [ID, ""]}),
    ("offer", "accept", {}, {"day": WRONG_DAY, "method": ["passkey", None, 1], "text": [None, "", 1],
                             "proposal_id": [ID, ""]})])
def test_each_field_missing_wrong_or_next_to_another_that_does_not_fit(before, name, base, wrong):
    data = b"".join(step(seq, one) for seq, one in enumerate(before.split(), 1))
    whole = step(before.count(" ") + 2, name, **base)
    line = al.json.loads(whole)
    assert al.fold(data + whole, P).code is None and al.encode(dict(reversed(line.items())), TWO) == whole
    bad = [{k: v for k, v in line.items() if k != field} for field in line]
    bad += [{**line, "more": 1}, {**line, "schema": ONE}, dict(reversed(line.items()))]
    bad += [{**line, field: value} for field, values in wrong.items() for value in values]
    for one in bad:
        damaged_last(data, raw(one))


def test_the_round_counts_the_good_offers_of_the_chain():
    data = step(1, "offer") + step(2, "reject", follow_up="revise") + step(3, "offer", 2, of=1)
    data += step(4, "offer", 3, of=2, first=True) + step(5, "offer", 7, chain_id=al.proposal_id(P, "k-7"))
    data += hurt(step(6, "offer", 4, of=1))
    data += mended(data)
    assert good(data, 2).reason == "superseded" and good(data, 3).state == "open"
    assert new(good(data)) == {**NOTHING, "follow_up": "revise", "round": 1, "method": "terminal"}
    for wrong in (1, 2, 4):
        damaged_last(data, step(8, "reject", 3, round=wrong))
    assert good(data + step(8, "reject", 3, round=3), 3).round == 3
    assert good(data + step(8, "reject", 7, round=1), 7).round == 1


OFFER = step(1, "offer")
SAID = {"revise": {"follow_up": "revise"}, "null": {}, "drop": {"follow_up": "drop"}, "first": {"first": True}}


@pytest.mark.parametrize("said", SAID)
def test_what_follows_a_rejection(said):
    data = OFFER + step(2, "reject", **SAID[said])
    second_only = {} if said == "first" else {"round": 1, "follow_up": SAID[said].get("follow_up")}
    assert new(good(data)) == {**NOTHING, "method": "terminal", **second_only}
    for again in SAID:
        last = step(3, "reject", **SAID[again])
        if (said, again) != ("revise", "drop"):
            damaged_last(data, last)
            continue
        damaged_last(data, step(3, "reject", follow_up="drop", round=2))
        dropped = good(data + last)
        assert (dropped.state, dropped.state_since, dropped.follow_up, dropped.round) == ("rejected", at(2), "drop", 1)
        for more in SAID:
            damaged_last(data + last, step(4, "reject", **SAID[more]))
        damaged_last(data + last, step(4, "offer", 2, of=1))
    for lost in ({}, {"state": "unknown", "reason": "offer_lost"}):
        after = step(3, "offer", 2, of=1, **lost)
        if said == "drop":
            damaged_last(data, after)
            continue
        assert good(data + after).successor == al.proposal_id(P, "k-2")
        for number in (1, 2):
            damaged_last(data + after, step(4, "reject", follow_up="drop", round=number))


def test_a_withdrawn_key_opens_the_proposal_and_never_for_the_same_text():
    data = OFFER + step(2, "approve", **PHONE)
    assert new(good(data)) == {**NOTHING, "method": "passkey", "key_id": KEY}
    assert new(good(data + step(3, "lapse"))) == NOTHING
    data += step(3, "void", **WITHDRAWN)
    one = good(data)
    assert (one.state, one.voided, one.reason, new(one)) == ("open", True, "key_withdrawn", NOTHING)
    assert al.waits(one, datetime(2027, 1, 1, tzinfo=timezone.utc), 24) == ("reject", "done_by_hand")
    for last in ({}, PHONE, {"first": True}):
        damaged_last(data, step(4, "approve", **last))
    assert good(data + step(4, "reject", **PHONE)).key_id == KEY


def test_a_repaired_proposal_has_none_of_the_new_values():
    data = OFFER + step(2, "approve", **PHONE) + hurt(step(3, "claim"))
    one = good(data + mended(data))
    assert (one.state, one.reason, new(one)) == ("unknown", "ledger_repaired", NOTHING)


def test_a_day_moves_no_proposal_and_its_damage_loses_none():
    data = OFFER + step(2, "day")
    assert good(data) == good(OFFER) and good(data + step(3, "accept")) == good(OFFER)
    damaged_last(data, step(3, "day", ran=False))
    assert good(data + step(3, "day", day="2027-01-02")).state == "open"
    for name in ("day", "accept"):
        whole = step(2, name)
        for end in range(whole.index(b'"seq"'), len(whole)):
            torn = OFFER + whole[:end] + b"#\n"
            assert (al.fold(OFFER + whole[:end], P).lost, al.fold(torn, P).lost) == ((), ())
            assert good(torn + mended(torn) + step(4, name)).state == "open"  # the damaged day was not seen


def test_the_ledger_of_the_probe_knows_the_second_form_and_no_day():
    probe = {**PASSED, "schema": "action_probe/2"}
    assert al.fold(raw(PASSED) + raw({**probe, "seq": 2}), P, schema=al.PROBE).code is None
    for schema, why in (("action_probe/2", "schema"), (TWO, "fields")):  # another ledger: judged by the first form
        for name in ("day", "accept"):
            got = al.fold(step(1, name, schema=schema), P, schema=al.PROBE)
            assert (got.code, [d.why for d in got.damaged]) == ("ledger_damaged", [why])
    assert al.fold(raw({**probe, "schema": TWO}), P).code == "ledger_damaged"


def test_the_third_form_wins_over_damage():
    for number in ("3", "9", "10"):
        got = al.fold(OFFER + b"x\n" + step(3, "approve", schema=TWO[:-1] + number), P)
        assert (got.code, len(got.damaged), len(got.lines)) == ("ledger_newer", 1, 1)


def test_the_lines_are_the_good_ones_in_order_and_cannot_be_changed():
    rows = [OFFER, hurt(step(2, "approve")), step(4, "day"), raw({**PASSED, "seq": 5})]
    rows.insert(2, mended(b"".join(rows[:2])))
    got = al.fold(b"".join(rows), P)
    assert [al.encode(one, one["schema"]) for one in got.lines] == [rows[0], rows[2], rows[3]]
    assert type(got.lines) is type(got.lines[1]["damaged"]) is tuple
    for part in (got.lines, got.lines[0], got.lines[0]["producer"], got.lines[1]["damaged"][0]):
        with pytest.raises(TypeError):
            part[0] = "x"
