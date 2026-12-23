"""ADR-116 SG-1: accept, revoke and record_result, with invented content in tmp_path and the real inbox writer."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import operator_queue as oq  # noqa: E402
import standing_grants as sg  # noqa: E402

PID, NOW = "vnx-dev", datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc)
END = datetime(2027, 1, 6, 12, 0, tzinfo=timezone.utc)
BODY = {"action": "read_only_measurement", "expires_at": "2027-01-06T12:00:00Z", "holder_role": "operating/t0",
        "items": [{"argv": ["wc", "-l", "CHANGELOG.md"], "id": "ledger-lines", "timeout_s": 30, "times": 3}],
        "max_uses": 3, "project_id": PID, "schema": "standing_grant_proposal/1",
        "scope_ref": "docs/measurements.md", "scope_sha256": "ab" * 32}
SHA, OTHER_SHA = sg.proposal_sha256(BODY), sg.proposal_sha256({**BODY, "project_id": "other-dev"})
REF, BLOCK, POINT = f"grant:{SHA}", sg.copy_block(SHA), oq.point_id(PID, 2, f"grant:{SHA}", 1)
QUESTION = ("Standing grant: may operating/t0 do read_only_measurement on docs/measurements.md, 1 items, "
            "until 2027-01-06T12:00:00Z, at most 3 uses?")
SHOWN, ANSWER = ("presented", "kickoff", "2026-12-23T12:50:00Z"), ("answer", BLOCK, "2026-12-23T13:55:00.5+01:00")
WHO = "T0 ghp_" + "c3D4" * 9  # a fake secret; the ledger holds it masked
BOTH, CLI = (SHOWN, ANSWER), ("presented", "cli", "2026-12-23T12:40:00Z")
SAME, LATE = (("presented", "kickoff", f"2026-12-23T12:{at}Z") for at in ("55:00.5", "56:00"))
RESULT = {"outcome": "done", "reason": None, "exit_code": 0, "duration_ms": 12, "reference": None, "written_by": "run"}


def ledger(box):
    return (box / sg.LEDGER).read_bytes()


def add(box, event, **fields):
    sg._transact(box, PID, lambda fold: {"event": event, **fields}, now=NOW)


def setup(box, *steps, bron=2, ref=REF, revisie=1, vraag=QUESTION, block=BLOCK):
    """The proposal in the ledger, its point in the inbox, then the steps; returns the id of the point."""
    add(box, "proposed", proposal=BODY, proposal_sha256=SHA, proposed_by="operating/t0")
    point = oq.open_point(PID, bron=bron, ref=ref, revisie=revisie, vraag=vraag, sluit_bij="x", opened_by="T0",
                          kopieerblok=block or "", now="2026-12-23T12:30:00Z", state_dir=box)["point_id"]
    if block is None:  # a line without the field
        (inbox := box / oq.LEDGER_FILENAME).write_text(inbox.read_text().replace('"kopieerblok": "", ', ""))
    for kind, value, ts in steps:
        fields = {"kanaal": value, "sessie": "s1"} if kind == "presented" else {"citaat": value, "vastgelegd_door": WHO}
        oq.append_line(PID, kind, {"point_id": point, **fields}, now=ts, state_dir=box)
    return point


def accept(box, point=POINT, now=NOW, by="vnx-dev/t0"):
    return sg.accept(box, PID, point, accepted_by=by, now=now)


def refused(box, kind, code, call):
    """The call is refused with this class and code, names no path, and leaves the ledger byte for byte equal."""
    before = ledger(box)
    with pytest.raises(sg.GrantError) as caught:
        call()
    assert (type(caught.value), caught.value.code, ledger(box)) == (kind, code, before)
    assert str(box) not in str(caught.value) and "hidden" not in str(caught.value)
    return str(caught.value)


def granted(box, claims=0):
    """A grant with this many claims."""
    grant = accept(box, setup(box, *BOTH))
    for number in range(1, claims + 1):
        add(box, "claimed", execution=number, grant_id=grant.grant_id, item_id="ledger-lines", pid=4242, seq=number,
            pid_started="Wed Dec 23 12:59:59 2026", role="operating/t0", session="77aa01fe", spec_sha256=None)
    return grant.grant_id


def record(box, gid, execution=1, now=NOW, **over):
    return sg.record_result(box, PID, gid, execution, now=now, **{**RESULT, **over})


def revoke(box, gid, reason="No longer needed.", now=NOW, by=None):
    return sg.revoke(box, PID, gid, reason=reason, revoked_by=by, now=now)


@pytest.mark.parametrize("by", ["vnx-dev/t0", None])
def test_accept_writes_one_line_and_twice_gives_the_same_grant(tmp_path, by):
    setup(tmp_path, CLI, *BOTH)
    inbox = (tmp_path / oq.LEDGER_FILENAME).read_bytes()
    grant = accept(tmp_path, by=by, now=END - timedelta(seconds=1))
    first, line = map(json.loads, ledger(tmp_path).splitlines())
    assert first["event"] == "proposed" and line == {
        "accepted_by": by, "answered_at": "2026-12-23T12:55:00Z", "event": "granted", "point_id": POINT,
        "grant_id": sg.grant_id_for(PID, POINT), "project_id": PID, "proposal_sha256": SHA, "recorded_by": "T0 <secret>",
        "schema": "standing_grant/1", "ts": "2027-01-06T11:59:59Z"}
    whole = ledger(tmp_path)
    assert accept(tmp_path) == accept(tmp_path, now=END) == grant and ledger(tmp_path) == whole
    taken, _ = revoke(tmp_path, grant.grant_id)
    whole = ledger(tmp_path)
    assert (tmp_path / oq.LEDGER_FILENAME).read_bytes() == inbox
    (tmp_path / oq.LEDGER_FILENAME).write_bytes(b"{\n")  # a grant that stands needs no inbox
    assert accept(tmp_path) == accept(tmp_path, now=END) == taken != grant and ledger(tmp_path) == whole


@pytest.mark.parametrize("code, steps, point", [
    ("point_unknown", BOTH, {"bron": 3}), ("point_unknown", BOTH, {"revisie": 2}),
    *(("point_unknown", BOTH, {"ref": ref}) for ref in (
        REF[:-1], f"grant:{SHA.upper()}", REF + "\n", " " + REF, f"grant:{OTHER_SHA}", f"antwoord:{SHA}")),
    ("question_differs", BOTH, {"vraag": QUESTION.replace("most 3", "most 2")}),
    *(("question_differs", BOTH, {"block": block}) for block in (BLOCK + " ", "", None)),
    ("not_answered", (SHOWN,), {}),
    *(("answer_differs", (SHOWN, ("answer", text, ANSWER[2])), {}) for text in (
        "yes", BLOCK + " ", BLOCK + "\n", BLOCK.capitalize(), f"grant {SHA} accept")),
    ("answer_differs", (*BOTH, ANSWER), {}), ("answer_differs", (*BOTH, ("answer", "no", ANSWER[2])), {}),
    *(("not_presented", steps, {}) for steps in (
        (ANSWER,), (CLI, ANSWER), (ANSWER, LATE), (ANSWER, SHOWN), (LATE, ANSWER), (SAME, ANSWER)))])
def test_accept_refuses_without_the_right_point_and_answer(tmp_path, code, steps, point):
    made = setup(tmp_path, *steps, **point)
    refused(tmp_path, sg.InputRefused, code, lambda: accept(tmp_path, made))


def test_accept_refuses_an_unknown_point_the_end_date_and_a_wrong_role(tmp_path):
    setup(tmp_path, *BOTH)
    for point in ("0" * 16, "", None, b"x", "../hidden"):
        refused(tmp_path, sg.InputRefused, "point_unknown", lambda: accept(tmp_path, point))
    refused(tmp_path, sg.Refused, "expired", lambda: accept(tmp_path, now=END))
    refused(tmp_path, sg.InputRefused, "input_invalid", lambda: accept(tmp_path, by="hidden"))


@pytest.mark.parametrize("damage", [b"{\n", b"\xff\n", b'{"kind":[]}\n', b"[" * 100000,
                                    b'{"kind":"answer","project_id":"vnx-dev","ts":null}\n'])
def test_accept_refuses_an_inbox_with_one_damaged_line(tmp_path, damage):
    setup(tmp_path, *BOTH)
    with open(tmp_path / oq.LEDGER_FILENAME, "ab") as handle:
        handle.write(damage)
    assert "inbox" in refused(tmp_path, sg.Refused, "ledger_unreadable", lambda: accept(tmp_path))


@pytest.mark.parametrize("name", sorted(BODY))
def test_one_changed_character_in_the_stored_proposal_gives_no_grant(tmp_path, name):
    setup(tmp_path, *BOTH)
    line = json.loads(ledger(tmp_path))
    old = json.dumps(line["proposal"][name])
    at = max(i for i, char in enumerate(old) if char.isalnum())
    line["proposal"][name] = json.loads(old[:at] + ("2" if old[at] != "2" else "1") + old[at + 1:])
    (tmp_path / sg.LEDGER).write_bytes(sg._encode(line) + b"\n")
    refused(tmp_path, sg.Refused, "ledger_unreadable", lambda: accept(tmp_path))


def test_revoke_returns_the_open_claims_and_stands_once(tmp_path):
    gid = granted(tmp_path, claims=2)
    record(tmp_path, gid)
    for unknown in ("G-" + "0" * 16, None, []):
        refused(tmp_path, sg.Refused, "unknown_grant", lambda: revoke(tmp_path, unknown))
    refused(tmp_path, sg.InputRefused, "input_invalid", lambda: revoke(tmp_path, gid, by="hidden"))
    grant, claims = revoke(tmp_path, gid, now=END)
    assert (grant.revoked_at, grant.reason, grant.revoked_by) == ("2027-01-06T12:00:00Z", "No longer needed.", None)
    assert [(one.execution, one.outcome) for one in claims] == [(2, None)]
    whole = ledger(tmp_path)
    assert revoke(tmp_path, gid, reason="other", by="vnx-dev/t0") == (grant, claims) and ledger(tmp_path) == whole


@pytest.mark.parametrize("reason, mask", [
    *((reason, sg.secret_patterns.mask) for reason in ("ghp_" + "a1B2" * 9, "\ud800", None)), ("hidden", lambda text: 1 / 0)])
def test_nothing_in_the_reason_stops_a_revocation_or_leaks(tmp_path, monkeypatch, reason, mask):
    gid = granted(tmp_path)
    monkeypatch.setattr(sg.secret_patterns, "mask", mask)
    grant, _ = revoke(tmp_path, gid, reason=reason)
    assert grant.reason and grant.reason != reason and sg.is_revoked(tmp_path, PID, gid)
    files = [one for one in tmp_path.iterdir() if one.is_file()]
    assert not any(json.dumps(reason).strip('"').encode() in one.read_bytes() for one in files if reason)


@pytest.mark.parametrize("first, second", [
    ({}, {"outcome": "failed", "reason": "timeout"}),
    ({"outcome": "failed", "reason": "nonzero_exit", "exit_code": 2}, {}), ({"written_by": "sync"}, {"outcome": "hidden"})])
@pytest.mark.parametrize("revoked", [False, True])
def test_record_result_writes_once_also_after_revocation_and_the_end(tmp_path, first, second, revoked):
    gid = granted(tmp_path, claims=1)
    if revoked:
        revoke(tmp_path, gid)
    done = record(tmp_path, gid, now=END, **first)
    assert {name: getattr(done, name) for name in RESULT} == {**RESULT, **first} and done.result_ts == "2027-01-06T12:00:00Z"
    whole = ledger(tmp_path)
    assert record(tmp_path, gid, **second) == done and ledger(tmp_path) == whole
    refused(tmp_path, sg.InputRefused, "input_invalid", lambda: record(tmp_path, gid, execution=True))


@pytest.mark.parametrize("over", [
    {"execution": 2}, {"execution": True}, {"execution": None}, {"execution": []}, {"outcome": None}, {"outcome": "hidden"},
    {"reason": "timeout"}, {"outcome": "failed"}, {"outcome": "failed", "reason": "hidden"}, {"exit_code": 1.5},
    {"duration_ms": -1}, {"reference": "hidden"}, {"written_by": None}])
def test_record_result_refuses_what_does_not_fit(tmp_path, over):
    gid = granted(tmp_path, claims=1)
    refused(tmp_path, sg.InputRefused, "input_invalid", lambda: record(tmp_path, gid, **over))
    refused(tmp_path, sg.Refused, "unknown_grant", lambda: record(tmp_path, "G-" + "0" * 16, **over))
