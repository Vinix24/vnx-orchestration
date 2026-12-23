"""ADR-116 SG-1: the standing grants ledger, its lines, fold, reader and writer, with invented content in tmp_path."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import dispatch_start  # noqa: E402
import standing_grants as sg  # noqa: E402

NOW = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
LEDGER, END = "standing_grants.ndjson", "2027-01-06T12:00:00Z"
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


def test_question_and_copy_block():
    (proposal,) = fold(P).proposals.values()
    assert sg.question(proposal) == ("Standing grant: may operating/t0 do read_only_measurement on docs/measurements.md, "
                                     f"1 items, until {END}, at most 3 uses?")
    assert sg.copy_block(P["proposal_sha256"]) == f"grant {P['proposal_sha256'][:12]} accept"
    with pytest.raises(sg.InputRefused, match="input_invalid"):
        sg.question(sg.replace(proposal, scope_ref="d" * 200))


def write(box, *lines, end=b"\n"):
    (box / LEDGER).write_bytes(b"\n".join(enc(one) for one in lines) + end)


def read(box):
    return sg.read_fold(box, "vnx-dev")


def add(box, new):
    return sg._transact(box, "vnx-dev", lambda state: new, now=NOW)


def refused(box, match=""):
    for call in (read, lambda box: add(box, C), lambda box: add(box, None)):  # reader and writer alike
        with pytest.raises(sg.Refused, match="ledger_unreadable.*" + match):
            call(box)


def test_no_file_is_an_empty_fold_and_is_revoked_needs_a_known_grant(tmp_path):
    assert read(tmp_path) == sg.Fold() == read(tmp_path / "absent")
    (tmp_path / "file").touch()
    with pytest.raises(sg.Refused, match="ledger_unreadable"):
        read(tmp_path / "file")
    write(tmp_path, P, G)
    assert sg.is_revoked(tmp_path, "vnx-dev", GID) is False
    with pytest.raises(sg.Refused, match="unknown_grant"):
        sg.is_revoked(tmp_path, "vnx-dev", "G-" + "0" * 16)
    write(tmp_path, P, G, R)
    assert sg.is_revoked(tmp_path, "vnx-dev", GID) is True


def test_the_next_writer_closes_a_complete_half_line(tmp_path):
    write(tmp_path, P, G, end=b"")  # complete JSON: it counts, and the next writer closes it
    assert GID in read(tmp_path).grants
    add(tmp_path, C)
    lines = (P, G, {**C, "ts": "2026-12-24T09:00:00Z"})
    assert (tmp_path / LEDGER).read_bytes() == b"".join(enc(one) + b"\n" for one in lines)


def test_the_writer_validates_and_writes_whole_private_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(sg.os, "write", lambda fd, data, real=os.write: real(fd, bytes(data[:7])))
    state, wrote = add(tmp_path, P)
    assert list(state.proposals) == [P["proposal_sha256"]] and wrote["ts"] == "2026-12-24T09:00:00Z"
    assert state == read(tmp_path) and add(tmp_path, None) == (state, None)
    assert {stat.S_IMODE(one.stat().st_mode) for one in tmp_path.glob(LEDGER + "*")} == {0o600}
    before = (tmp_path / LEDGER).read_bytes()
    for bad in (P, C, {**G, "accepted_by": float("nan")}, {**G, "accepted_by": object()}):
        with pytest.raises(sg.InputRefused, match="input_invalid"):
            add(tmp_path, bad)
    assert (tmp_path / LEDGER).read_bytes() == before
    with pytest.raises(sg.LedgerUnwritable):
        add(tmp_path / "absent", P)
    monkeypatch.setattr(sg.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(sg.LedgerUnwritable):
        add(tmp_path, G)


def test_two_processes_that_append_see_each_other(tmp_path):
    write(tmp_path, P, G)
    code = ("import sys, time; sys.path[:0] = sys.argv[1:3]\nimport standing_grants as sg, test_standing_grants as t\n"
            "def build(fold):\n    n = len(fold.executions) + 1; time.sleep(0.3)\n"
            "    return {**t.C, 'execution': n, 'seq': n}\n"
            "sg._transact(t.Path(sys.argv[3]), 'vnx-dev', build, now=t.NOW)")
    runs = [subprocess.Popen([sys.executable, "-c", code, str(LIB), str(Path(__file__).parent), str(tmp_path)])
            for _ in range(2)]
    assert [run.wait(timeout=60) for run in runs] == [0, 0]
    assert sorted(read(tmp_path).executions) == [(GID, 1), (GID, 2)]


def test_a_held_lock_ends_with_an_error_also_when_its_file_was_replaced(tmp_path, monkeypatch):
    path, real = tmp_path / (LEDGER + ".lock"), fcntl.flock

    def flock(fd, mode):
        monkeypatch.setattr(sg.fcntl, "flock", real)
        real(fd, mode)
        path.unlink()  # the waiter now holds a file that is no longer at the path
        path.touch()
    monkeypatch.setattr(sg.fcntl, "flock", flock)
    monkeypatch.setattr(sg, "LOCK_WAIT_S", 0.05)
    held = sg._lock(tmp_path, fcntl.LOCK_EX)
    with pytest.raises(sg.LedgerUnwritable, match="ledger_unwritable .*TimeoutError"):
        add(tmp_path, P)
    with pytest.raises(sg.Refused, match="ledger_unreadable .*TimeoutError"):
        read(tmp_path)
    os.close(held)
    with pytest.raises(sg.LedgerUnwritable):  # replaced while the writer holds it
        sg._transact(tmp_path, "vnx-dev", lambda state: path.unlink() or path.touch() or P, now=NOW)
    assert not (tmp_path / LEDGER).exists()


def test_a_write_that_stops_halfway_stops_the_next_writer_too(tmp_path, monkeypatch):
    write(tmp_path, P, G)
    before, real = (tmp_path / LEDGER).read_bytes(), os.write

    def full_disk(fd, data):
        monkeypatch.setattr(sg.os, "write", lambda fd, data: 0)
        return real(fd, bytes(data[:40]))
    monkeypatch.setattr(sg.os, "write", full_disk)
    with pytest.raises(sg.LedgerUnwritable, match="ledger_unwritable"):
        add(tmp_path, R)
    monkeypatch.setattr(sg.os, "write", real)
    half = (tmp_path / LEDGER).read_bytes()
    assert half == before + enc({**R, "ts": "2026-12-24T09:00:00Z"})[:40]
    refused(tmp_path, "line 3")
    assert (tmp_path / LEDGER).read_bytes() == half


@pytest.mark.parametrize("name", [LEDGER, LEDGER + ".lock"])
def test_a_symlinked_or_foreign_file_is_refused(tmp_path, monkeypatch, name):
    box, target = tmp_path / "state", tmp_path / "target"
    box.mkdir()
    target.write_bytes(enc(P) + b"\n")
    (box / name).symlink_to(target)
    refused(box)
    assert target.read_bytes() == enc(P) + b"\n"
    (box / name).unlink()
    (box / name).touch()
    read(box)
    monkeypatch.setattr(sg.os, "geteuid", lambda: os.getuid() + 1)
    refused(box, "of this user")


@pytest.fixture
def zone(monkeypatch):
    yield lambda name: (monkeypatch.setenv("TZ", name), time.tzset())
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("wrote, reads, claimed", [
    *((a, b, C["ts"]) for a in ("UTC0", "AAA-14", "BBB11:07") for b in ("UTC0", "AAA-14", "BBB11:07")),
    ("UTC0", "CET-1CEST,M3.5.0,M10.5.0/3", "2026-10-25T00:30:00Z")])  # there 02:30 happens twice; this is the first
def test_another_time_zone_is_not_another_process(monkeypatch, zone, wrote, reads, claimed):
    at, text = sg.am._parse_ts(claimed).timestamp(), dispatch_start._format_lstart
    zone(wrote)
    use = sg.replace(fold(P, G, C).executions[(GID, 1)], ts=claimed, pid_started=text(at - 1))
    zone(reads)
    for start, state in ((at - 1, "in_progress"), (at + 7200, "unknown")):  # after the claim: another process
        monkeypatch.setattr(dispatch_start, "probe_process_started_at", lambda pid, start=start: ("alive", text(start)))
        assert sg.state_of(use) == state


def test_state_of(monkeypatch, zone):
    zone("UTC0")
    use = fold(P, G, C).executions[(GID, 1)]
    for answer, state in {("alive", use.pid_started): "in_progress", ("dead", None): "unknown",
                          ("alive", "Thu Dec 24 08:30:00 2026"): "unknown", ("unknown", None): "in_progress",
                          ("alive", None): "in_progress", ("alive", "no time"): "in_progress",
                          ("nonsense", "x"): "in_progress"}.items():
        monkeypatch.setattr(dispatch_start, "probe_process_started_at", lambda pid, answer=answer: answer)
        assert sg.state_of(use) == state, answer
    monkeypatch.setattr(dispatch_start, "probe_process_started_at", lambda pid: 1 / 0)
    assert sg.state_of(use) == "in_progress"
    monkeypatch.undo()
    assert sg.state_of(sg.replace(use, outcome="failed")) == "failed"
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait(timeout=60)
    assert sg.state_of(sg.replace(use, pid=child.pid)) == "unknown"
    assert sg.state_of(sg.replace(use, pid=None)) == "in_progress"
