"""action_ledger (ADR-118 decisions 1, 5 and 7): the one form of a line, and what ``encode`` refuses."""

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


def test_the_example_line_of_the_adr():
    adr = Path(__file__).resolve().parent.parent / "docs/governance/decisions/ADR-118-approval-box.md"
    line = next(row for row in adr.read_text(encoding="utf-8").splitlines() if row.startswith('{"proposal_id"'))
    line = line.replace("5b1f…", "5b1f" * 16).replace("a407cff97d19…", "a407cff97d19".ljust(64, "0"))
    assert al.encode(json.loads(line)) == line.encode() + b"\n"
    assert al.proposal_id("proj-a", "draft-4711") == "A-92ccdbf7cfcde770"
