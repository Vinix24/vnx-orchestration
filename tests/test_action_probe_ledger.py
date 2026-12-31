"""The ledger of the probe (ADR-118 decisions 10 and 11): its own schema, and a run that must prove its own result."""
import copy
from datetime import datetime, timezone
from functools import reduce
from operator import getitem
from pathlib import Path

import pytest
from test_action_ledger import ID, P, TABLE, al, at, json, lines, raw
from test_action_ledger_write import refused, w

ADR = Path(__file__).resolve().parent.parent / "docs/governance/decisions/ADR-118-approval-box.md"
FULL, PARTLY, WRONG = (json.loads(next(row for row in ADR.read_text(encoding="utf-8").splitlines() if row.startswith(
    start))) for start in ('{"contract":"vnx-action/1","probe_form"', '{"result":"partial"', '{"result":"failed"'))
PASSED = {"proposal_id": None, "event": "probe_result", "revision_of": None, "seq": 1, "schema": al.PROBE,
          "project_id": P, "ts": "2027-01-14T06:00:05Z",
          **{name: value for name, value in FULL.items() if name not in ("contract", "ok", "project_id")}}
PARTIAL, FAILED = {**PASSED, **PARTLY}, {**PASSED, **WRONG}
CHECK, ROW = "vnx_half.checks.0", "observed_half.accounts.0"


def steps(path):
    return [int(name) if name.isdigit() else name for name in path.split(".")]


def change(line, changes):
    """A copy of ``line`` with a new value at each path such as ``vnx_half.checks.0.ok``."""
    line = copy.deepcopy(line)
    for path, value in changes.items():
        *road, last = steps(path)
        reduce(getitem, road, line)[last] = value
    return line


# A check that is not ok and a wrong account: one of the two can be told wrong while ``result`` stays right.
BOTH = change(FAILED, {f"{CHECK}.got": "accepted", f"{CHECK}.ok": False, "vnx_half.result": "failed",
                       "reasons": ["check_failed:wrong_account_offer", "account_mismatch"]})
NO_CHECK = change(BOTH, {"observed_half": PASSED["observed_half"], "reasons": BOTH["reasons"][:1]})


def fold(*rows, schema=al.PROBE):
    return al.fold(b"".join(map(raw, rows)), P, schema=schema)


def is_damage(line, why=None):
    """After a good line ``line`` is the one damage, it is no result, and the error holds no value of the line."""
    got = fold(PASSED, line)
    assert got.code == "ledger_damaged" and len(got.damaged) == len(got.probe_results) == 1, line
    assert got.damaged[0].why in ([why] if why else {*PASSED, "fields", "form"}), line


@pytest.mark.parametrize("line", [PASSED, PARTIAL, FAILED, BOTH, NO_CHECK])
def test_an_answer_of_the_adr_comes_back_byte_for_byte(line):
    got = fold(line)
    one, = got.probe_results
    assert (got.code, got.schema, got.last_seq, got.last_ts) == (None, al.PROBE, 1, line["ts"])
    assert al.encode(line, al.PROBE) == al.encode(one, al.PROBE) == raw(line)
    for part in (one, one["row"], one["vnx_half"], one["vnx_half"]["checks"][0], one["observed_half"]["accounts"][0]):
        with pytest.raises(TypeError):
            part["result"] = "passed"
    assert type(one["reasons"]) is type(one["vnx_half"]["checks"]) is type(one["observed_half"]["accounts"]) is tuple


CHECKS, GOOD = PASSED["vnx_half"]["checks"], {"result": "passed", "reasons": []}
ABSENT = {"result": "partial", "reasons": ["observed_half_absent"]}


@pytest.mark.parametrize("line, changes, why", [
    (PASSED, {"vnx_half.checks": CHECKS[:6]}, "checks"), (PASSED, {"vnx_half.checks": []}, "checks"),
    (PASSED, {"vnx_half.checks": CHECKS + CHECKS[6:]}, "checks"),
    (PASSED, {"vnx_half.checks": CHECKS[1::-1] + CHECKS[2:]}, "checks"),
    (PASSED, {f"{CHECK}.expected": "claimed", f"{CHECK}.got": "claimed"}, "checks"),
    (PASSED, {f"{CHECK}.got": "accepted"}, "checks"), (NO_CHECK, {f"{CHECK}.got": "account_mismatch"}, "checks"),
    (BOTH, {"vnx_half.result": "passed"}, "vnx_half"), (FAILED, {"vnx_half.result": "failed"}, "vnx_half"),
    (PASSED, {"observed_half.accounts": PASSED["observed_half"]["accounts"] * 2}, "accounts"),
    (PASSED, {f"{ROW}.observed_account": "mailbox-b"}, "accounts"),
    (PASSED, {f"{ROW}.observed_account": None}, "accounts"), (PASSED, {f"{ROW}.ok": False}, "accounts"),
    (FAILED, {f"{ROW}.ok": True}, "accounts"), (FAILED, {f"{ROW}.observed_account": "mailbox-a"}, "accounts"),
    (PARTIAL, {f"{ROW}.observed_account": "mailbox-b", f"{ROW}.reason": "observed_too_old"}, "accounts"),
    (PASSED, {"observed_half.accounts": []}, "observed_half"),
    (PARTIAL, {"observed_half.result": "passed", **GOOD}, "observed_half"),
    (PASSED, {"observed_half.result": "partial", **ABSENT}, "observed_half"),
    *((BOTH, {"observed_half.result": told}, "observed_half") for told in ("partial", "absent", "passed")),
    (PARTIAL, GOOD, "result"), (FAILED, GOOD, "result"), (NO_CHECK, GOOD, "result"), (PASSED, ABSENT, "result"),
    (FAILED, {"result": "partial"}, "result"), (NO_CHECK, {"result": "partial"}, "result"),
    (PASSED, {"reasons": ["account_mismatch"]}, "reasons"), (PARTIAL, {"reasons": []}, "reasons"),
    (FAILED, {"reasons": ["account_mismatch"] * 2}, "reasons"), (FAILED, {"reasons": ["something"]}, "reasons"),
    (FAILED, {"reasons": ["account_mismatch", "check_failed:real_pairs"]}, "reasons"),
    (FAILED, {"reasons": ["account_mismatch", "check_failed:other"]}, "reasons"),
    (BOTH, {"reasons": ["account_mismatch"]}, "reasons"), (PASSED, {"day": "2027-01-13"}, "day"),
    (PASSED, {"started_at": "2027-01-14T06:00:06Z"}, "started_at")])
def test_a_line_that_does_not_prove_its_result(line, changes, why):
    bad = change(line, {**changes, "seq": 2})
    with pytest.raises(ValueError, match=f"^{why}$"):
        al.encode(bad, al.PROBE)
    is_damage(bad, why)


NULLABLE = {"observed_account", "reason", "last_day", "good_until", "proposal_id", "revision_of"}


@pytest.mark.parametrize("path", ["", ".vnx_half", f".{CHECK}", ".observed_half", f".{ROW}", ".row"])
def test_the_form_is_closed_at_each_level(path):
    whole = {"line": {**PASSED, "seq": 2}}
    part = reduce(getitem, steps(f"line{path}"), whole)
    bad = [{k: v for k, v in part.items() if k != name} for name in part] + [{**part, "more": 1}]
    bad += [{**part, name: value} for name in part for value in (
        "planted words", "", 1.5, 1, 0, [1], {}, "a@example.org", *([] if name in NULLABLE else [None]))
        if (name, repr(value)) not in (("days", "0"), ("days", "1"), ("needed", "1"), ("seq", "1"))]
    for one in bad:
        line = change(whole, {f"line{path}": one})["line"]
        with pytest.raises(ValueError) as caught:
            al.encode(line, al.PROBE)
        assert str(caught.value) in {*PASSED, "fields"}
        is_damage(line)
    turned = change(whole, {f"line{path}": dict(reversed(part.items()))})["line"]
    assert al.encode(turned, al.PROBE) == raw(whole["line"]) != raw(turned)
    is_damage(turned, "form")


def test_each_ledger_has_its_own_schema():
    for line, own, there in ((*lines("offer"), al.PROPOSAL, al.PROBE), (PASSED, al.PROBE, al.PROPOSAL)):
        newer = {**line, "schema": own[:-1] + "3"}
        assert [fold(line, schema=own).code, fold(newer, schema=own).code] == [None, "ledger_newer"]
        assert fold(newer, schema=there).code == "ledger_damaged"
        assert [d.why for d in fold(line, schema=there).damaged] == ["schema"]
        refused(None, al.encode, line, there)
    told = {**PASSED, "schema": al.PROPOSAL}  # the right schema for the ledger of proposals, but not the event
    assert fold(told, schema=al.PROPOSAL).damaged[0].why == "schema"
    refused(None, al.encode, told)
    for other in ("action_probe/2", "action_proposal/2", "", None, []):
        refused(None, lambda: al.fold(b"", P, schema=other))


@pytest.mark.parametrize("road", TABLE)
def test_a_proposal_takes_the_same_steps_in_both_ledgers(road):
    one, two = ([(got.code, own, x.state, x.reason, x.claim, x.lease_until) for own, x in got.proposals.items()]
                for got in (fold(*({**line, "schema": name} for line in lines(road)), schema=name)
                            for name in (al.PROPOSAL, al.PROBE)))
    assert one == two and one[0][:3] == (None, ID, TABLE[road][0])


@pytest.mark.parametrize("basis, ts", [("damaged", at(59)), ("restored", at(59)), ("clock", "2026-12-31T00:00:00Z")])
def test_a_repair_empties_the_results(basis, ts):
    then = {"ts": at(58), "started_at": at(57), "day": at(57)[:10]}
    rows = [{**PASSED, **then}, {**FAILED, **then, "seq": 2}]
    assert [one["result"] for one in fold(*rows).probe_results] == ["passed", "failed"]
    rows += [{}] if basis == "damaged" else []  # a line that says nothing
    before = fold(*rows)
    rows.append({**lines("mend")[0], "seq": before.last_seq + 1, "schema": al.PROBE, "ts": ts, "basis": basis,
                 "missing_seq": [], "damaged": [{"offset": d.offset, "length": d.length, "sha256": d.sha256}
                                                for d in before.damaged]})
    assert (fold(*rows).code, fold(*rows).last_repair, fold(*rows).probe_results) == (None, ts, ())
    rows.append({**PASSED, "seq": before.last_seq + 2})
    assert (fold(*rows).code, [one["seq"] for one in fold(*rows).probe_results]) == (None, [before.last_seq + 2])


def test_the_number_the_time_and_the_damage_of_a_result():
    got = fold(PASSED, {**PASSED, "seq": 3})
    assert (got.code, got.missing, got.last_seq) == ("ledger_damaged", (2,), 3)
    is_damage({**FAILED, "seq": 2, "ts": "2027-01-14T06:00:04Z"}, "ts")  # one second back
    got = fold({**lines("offer")[0], "schema": al.PROBE}, {**PASSED, "seq": 2, "day": "2027-01-13"})
    assert (got.code, got.lost, got.proposals[ID].state) == ("ledger_damaged", (), "open")


def test_a_result_through_the_writer(tmp_path):
    mine = {name: value for name, value in PASSED.items() if name not in ("seq", "schema", "project_id", "ts")}
    now = datetime(2027, 1, 14, 6, 0, 5, tzinfo=timezone.utc)
    probe, real = tmp_path / "action_probe.ndjson", tmp_path / "action_proposals.ndjson"
    written = raw({**PASSED, "schema": "action_probe/2"})
    assert w.transact(probe, P, lambda picture: [mine], now=now) == w.read(probe, P) == al.fold(written, P, schema=al.PROBE)
    assert probe.read_bytes() == written and len(w.read(probe, P).probe_results) == 1
    assert (w.read(probe, P).schema, w.read(real, P).schema) == (al.PROBE, al.PROPOSAL)
    for held in (raw({**lines("offer")[0], "expires_at": None}), b""):
        real.write_bytes(held)
        refused("transition_refused", lambda: w.transact(real, P, lambda picture: [mine], now=now))
        assert real.read_bytes() == held
    refused("transition_refused", lambda: w.transact(probe, P, lambda picture: [{**mine, "day": "x"}], now=now))
    assert probe.read_bytes() == written
