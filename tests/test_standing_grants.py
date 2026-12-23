"""ADR-116 SG-1: the lines of the standing grants ledger and their fold, with invented content and no file."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import standing_grants as sg  # noqa: E402

END = "2027-01-06T12:00:00Z"
NULLABLE = {("granted", "accepted_by"), ("revoked", "revoked_by"), ("claimed", "spec_sha256"),
            *(("use_result", name) for name in ("reason", "exit_code", "duration_ms", "reference"))}


def enc(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def body(**over):
    return {"action": "read_only_measurement", "expires_at": END, "holder_role": "operating/t0",
            "items": [{"argv": ["wc", "-l", "CHANGELOG.md"], "id": "ledger-lines", "timeout_s": 30, "times": 3}],
            "max_uses": 3, "project_id": "vnx-dev", "schema": "standing_grant_proposal/1",
            "scope_ref": "docs/measurements.md", "scope_sha256": sha(b"plan"), **over}


def plan():
    return body(action="next_plan_task", holder_role="vnx-dev/t0", items=[{"id": "dlv-0a1b"}], max_uses=1)


def line(event, ts, **fields):
    return {"event": event, "project_id": "vnx-dev", "schema": "standing_grant/1", "ts": ts, **fields}


def proposed(proposal):
    return line("proposed", "2026-12-23T12:00:00Z", proposal=proposal, proposal_sha256=sha(enc(proposal)),
                proposed_by="operating/t0")


def chain(proposal=None, point="eb6ae5e0b911d9b2"):
    """The five example lines of the ADR, with real hashes."""
    first = proposed(proposal or body())
    task, item = first["proposal"]["action"] == "next_plan_task", first["proposal"]["items"][0]["id"]
    gid = "G-" + sha(enc(["vnx-dev", point]))[:16]
    return [first,
            line("granted", "2026-12-23T13:00:00Z", accepted_by="vnx-dev/t0", answered_at="2026-12-23T12:55:00Z",
                 grant_id=gid, point_id=point, proposal_sha256=first["proposal_sha256"], recorded_by="T0"),
            line("claimed", "2026-12-24T08:00:00Z", execution=1, grant_id=gid, item_id=item, pid=4242,
                 pid_started="Thu Dec 24 07:59:59 2026", role=first["proposal"]["holder_role"], seq=1,
                 session="77aa01fe", spec_sha256=sha(b"spec") if task else None),
            line("use_result", "2026-12-24T08:00:01Z", duration_ms=12, execution=1, exit_code=0, grant_id=gid,
                 outcome="done", reason=None, written_by="run",
                 reference=f"dispatch:{item}" if task else f"standing_grants_output/{gid}-1.txt"),
            line("revoked", "2026-12-25T09:00:00Z", grant_id=gid, reason="No longer needed.", revoked_by=None)]


P, G, C, U, R = chain()
ITEM = body()["items"][0]


def fold(*lines):
    return sg._fold(b"".join(enc(one) + b"\n" for one in lines), "vnx-dev").snapshot()


def unreadable(match, *lines):
    with pytest.raises(sg.Refused, match=match) as caught:
        fold(*lines)
    assert caught.value.code == "ledger_unreadable"


def test_the_five_example_lines_fold_to_one_revoked_grant():
    state = fold(P, G, C, U, R)
    (proposal,), (grant,), (use,) = state.proposals.values(), state.grants.values(), state.executions.values()
    assert sg.proposal_sha256(P["proposal"]) == proposal.proposal_sha256 == P["proposal_sha256"]
    assert sg.grant_id_for("vnx-dev", G["point_id"]) == grant.grant_id == G["grant_id"]
    assert (use.outcome, use.exit_code, use.fresh) == ("done", 0, False)
    assert (grant.revoked_at, grant.reason, grant.revoked_by) == (R["ts"], R["reason"], None)
    assert fold() == sg.Fold() and state.first_ts == datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def test_canonical_is_one_fixed_text():
    fixed = body(scope_ref="docs/é.md", scope_sha256="ab" * 32)
    text = ('{"action":"read_only_measurement","expires_at":"2027-01-06T12:00:00Z","holder_role":"operating/t0",'
            '"items":[{"argv":["wc","-l","CHANGELOG.md"],"id":"ledger-lines","timeout_s":30,"times":3}],"max_uses":3,'
            '"project_id":"vnx-dev","schema":"standing_grant_proposal/1","scope_ref":"docs/é.md",'
            '"scope_sha256":"' + "ab" * 32 + '"}')
    assert sg.canonical(fixed) == text.encode("utf-8") == sg.canonical(dict(reversed(fixed.items())))
    assert sg.proposal_sha256(body(scope_ref="docs/e\u0301.md", scope_sha256="ab" * 32)) != sg.proposal_sha256(fixed)
    assert sg.canonical(["b", "a"]) == b'["b","a"]' != sg.canonical(["a", "b"])


@pytest.mark.parametrize("bad", [
    body(max_uses=3.0), body(max_uses=True), body(max_uses=None), body(extra="x"), {"schema": "x"}, None, 1.0, [True],
    "\ud800", {1: "x"}, body(max_uses=0), body(max_uses=4), body(items=[]), body(items=[ITEM, ITEM]),
    body(items=["x"]), body(items=[{**ITEM, "note": "x"}]), body(items=[{**ITEM, "timeout_s": 601}]),
    body(items=[{**ITEM, "timeout_s": 0}]), body(items=[{**ITEM, "times": 0}]), body(items=[{**ITEM, "argv": "wc"}]),
    body(items=[{**ITEM, "argv": []}]), body(items=[{**ITEM, "argv": ["wc", None]}]), body(items=[{**ITEM, "id": "-x"}]),
    body(scope_ref="/etc/x"), body(scope_ref="a/../b"), body(expires_at="2027-1-6T12:00:00Z"), body(action="merge"),
    body(expires_at="2027-02-30T12:00:00Z"), {**plan(), "items": [ITEM]}, {**plan(), "holder_role": "operating/t0"}])
def test_canonical_refuses_what_is_no_proposal(bad):
    with pytest.raises(sg.InputRefused) as caught:
        sg.canonical(bad)
    assert caught.value.code == "input_invalid"


@pytest.mark.parametrize("at, name", [(i, name) for i, one in enumerate((P, G, C, U, R)) for name in one])
def test_every_field_is_required_and_typed(at, name):
    lines = [P, G, C, U, R][:at + 1]
    whole = lines.pop()
    gone = {key: value for key, value in whole.items() if key != name}
    unreadable("event is unknown" if name == "event" else "fields are not", *lines, gone)
    why = {"event": "event is unknown", "proposal": "proposal"}.get(name, f"{name} is invalid")
    for value in [[], True, 1.5, {}] + ([] if (whole["event"], name) in NULLABLE else [None]):
        unreadable(why, *lines, {**whole, name: value})
    unreadable("fields are not exactly", *lines, {**whole, "extra": "x"})


def test_every_field_of_a_stored_proposal_is_checked_and_hashed():
    for name, value in body().items():
        unreadable("proposal: fields", proposed({k: v for k, v in body().items() if k != name}))  # the hash fits
        unreadable(f"proposal: {name} is invalid", proposed(body(**{name: True})))
    for name, value in {"holder_role": "operating/t1", "scope_ref": "docs/measurements.mD", "max_uses": 2,
                        "expires_at": "2027-01-07T12:00:00Z", "scope_sha256": sha(b"other"),
                        "items": [{**ITEM, "argv": ["wc", "-c", "CHANGELOG.md"]}]}.items():
        unreadable("hash", {**P, "proposal": body(**{name: value})})


GID, ONCE, TASK = G["grant_id"], chain(body(max_uses=1)), chain(plan())
SECOND = {**C, "execution": 2, "seq": 2}
FAILED = {**U, "outcome": "failed", "reason": "timeout", "exit_code": None, "reference": None}


@pytest.mark.parametrize("why, lines", [
    ("proposed before", [P, P]), ("no such proposal", [G]), ("granted before", [P, G, G]),
    ("granted before", [P, G, chain(point="0" * 16)[1]]), ("granted before", [P, G, proposed(plan()), TASK[1]]),
    ("does not match", [P, {**G, "grant_id": "G-" + "0" * 16}]), ("no such grant", [P, R]), ("revoked before", [P, G, R, R]),
    ("no such grant", [P, C]), ("is revoked", [P, G, R, C]), ("expired", [P, G, {**C, "ts": END}]),
    ("execution number", [P, G, {**C, "execution": 2}]), ("execution number", [P, G, C, {**SECOND, "execution": 1}]),
    ("max_uses", [*ONCE[:3], SECOND]), ("not in items", [P, G, {**C, "item_id": "other"}]),
    ("not in items", [P, G, {**C, "seq": 4}]), ("not in items", [*TASK[:2], {**TASK[2], "seq": 2}]),
    ("claimed before", [P, G, C, {**SECOND, "seq": 1}]), ("holder_role", [P, G, {**C, "role": "vnx-dev/t0"}]),
    ("spec_sha256", [P, G, {**C, "spec_sha256": sha(b"x")}]), ("spec_sha256", [*TASK[:2], {**TASK[2], "spec_sha256": None}]),
    ("no such claim", [P, G, U]), ("result before", [P, G, C, U, U]), ("result before", [P, G, C, U, FAILED]),
    ("reference", [P, G, C, {**U, "reference": "dispatch:x"}]), ("reason", [P, G, C, {**U, "reason": "timeout"}]),
    ("reason", [P, G, C, {**FAILED, "reason": None}]), ("another project", [P, {**G, "project_id": "other-dev"}]),
    ("another project", [proposed(body(project_id="other-dev"))])])
def test_a_transition_outside_the_table_makes_the_ledger_unreadable(why, lines):
    fold(*lines[:-1])
    unreadable(why, *lines)


@pytest.mark.parametrize("lines, outcome", [
    ([P, G, C, R, U], "done"), ([P, G, {**C, "ts": "2027-01-06T11:59:59Z"}, {**U, "ts": "2027-01-07T00:00:00Z"}], "done"),
    ([P, G, C, SECOND, FAILED], "failed"), (TASK, "done"),
    ([*TASK[:3], {**TASK[3], "reason": "door_knows", "written_by": "sync", "exit_code": None, "duration_ms": None}], "done")])
def test_allowed_transitions(lines, outcome):
    assert fold(*lines).executions[(lines[1]["grant_id"], 1)].outcome == outcome


@pytest.mark.parametrize("middle", [b"{", b"", b"\xff", b"[]", b"[" * 100000, enc(G).replace(b",", b", ", 1),
                                    enc(G)[:-1] + b',"ts":"2026-12-23T13:00:00Z"}'], ids=list("abcdefg"))
def test_a_broken_line_in_the_middle_is_never_skipped(middle):
    with pytest.raises(sg.Refused, match="ledger_unreadable line 2"):
        sg._fold(enc(P) + b"\n" + middle + b"\n" + enc(proposed(plan())) + b"\n", "vnx-dev")


def test_a_half_last_line_counts_only_when_it_is_complete():
    whole = enc(P) + b"\n" + enc(G)
    assert GID in sg._fold(whole, "vnx-dev").snapshot().grants and sg._fold(whole, "vnx-dev").torn
    with pytest.raises(sg.Refused, match="ledger_unreadable line 3"):  # it may have been a revocation
        sg._fold(whole + b"\n" + enc(R)[:40], "vnx-dev")


def test_an_error_text_is_masked(monkeypatch):
    secret = "sk-" + "a1" * 12
    error = sg.Refused("revoked", f"key {secret}")
    assert error.code == "revoked" and secret not in str(error) and "<secret>" in str(error)
    monkeypatch.setattr(sg.secret_patterns, "mask", lambda text: 1 / 0)
    assert str(sg.InputRefused("input_invalid", secret)) == "input_invalid: the text could not be masked"
