"""ADR-115 MSG-1: the message ledger. Everything runs on tmp_path; the other modules of the track are small fakes."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import agent_messages as am  # noqa: E402

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
A, B = "alpha/t0", "beta/t0"
OPEN_STATES = {"new": [], "taken": ["taken"], "waiting": ["taken", "waiting"], "done": ["taken", "done"],
               "declined": ["taken", "declined"], "unknown": ["taken", "unknown"]}


def sent(ident="k1", **over):
    line = {"event": "sent", "project_id": "alpha", "from_role": A, "to_role": B, "from_session": "sa",
            "from_account": "vnx", "from_harness": "claude_code", "generation": 1, "idempotency_key": ident,
            "kind": "request", "data_class": "own", "body": "hello", "ref": None, "reply_to": None, **over}
    return {"message_id": am.message_id_for(line["from_role"], ident), **line}


def moved(mid, start, to, **over):
    cause = {"taken": "ack", "unknown": "release"}.get(to, "update")
    role, decision = B, None
    if start == "unknown":
        cause, role, decision = "decision", A, "B-20261222-0a1b2c3d"
    return {"message_id": mid, "event": "transition", "project_id": role.split("/")[0], "from": start, "to": to,
            "by_role": role, "session": "s", "generation": 1, "cause": cause, "note": None, "decision": decision, **over}


def listener(role, session, generation, action="registered"):
    return {"message_id": None, "event": "listener", "project_id": role.split("/")[0], "role": role, "action": action,
            "session": session, "harness": "claude_code", "account": "vnx", "pid": 1, "pid_started": "x",
            "generation": generation, "run_id": None, "decision": None}


def put(directory, *lines):
    return am.transact(directory, lambda fold: lines, now=NOW)


def in_state(directory, state, **over):
    first = sent(**over)
    put(directory, first)
    at = "new"
    for to in OPEN_STATES[state]:
        put(directory, moved(first["message_id"], at, to))
        at = to
    return first["message_id"]


def ring(directory, mid, about, role):
    claim = am.claim_ring(directory, mid, about, 1, role, now=NOW)
    am.record_ring(directory, mid, claim, "unverified", "none", now=NOW)
    return claim


def seen(mid, about):
    return {"message_id": mid, "event": "outcome_seen", "project_id": "alpha", "about": about, "by_role": A,
            "session": "sa", "generation": 1}


def ledger(directory):
    return (directory / am.LEDGER).read_bytes()


@pytest.fixture
def box(tmp_path):
    return tmp_path / "_messages"


ALLOWED = [("new", "taken"), ("taken", "waiting"), ("taken", "done"), ("waiting", "done"), ("taken", "declined"),
           ("waiting", "declined"), ("taken", "unknown"), ("waiting", "unknown"), ("unknown", "new"),
           ("unknown", "done"), ("unknown", "declined")]


@pytest.mark.parametrize("start", am.STATES)
@pytest.mark.parametrize("to", am.STATES)
def test_the_transition_table_is_complete(box, start, to):
    mid = in_state(box, start)
    before = ledger(box)
    if (start, to) in ALLOWED:
        fold, lines = put(box, moved(mid, start, to))
        assert fold.messages[mid].state == to and fold.messages[mid].state_about == lines[0]["event_id"]
        assert fold == am.read_fold(box)
    else:
        with pytest.raises(am.Refused) as err:
            put(box, moved(mid, start, to))
        assert err.value.code == "transition_refused" and ledger(box) == before


def test_transition_needs_the_right_side_kind_and_decision(box):
    mid = in_state(box, "new", kind="info")
    with pytest.raises(am.Refused, match="transition_refused"):
        put(box, moved(mid, "new", "taken", by_role=A, project_id="alpha"))
    put(box, moved(mid, "new", "taken"))
    for to in ("waiting", "done", "unknown"):
        with pytest.raises(am.Refused, match="transition_refused"):
            put(box, moved(mid, "taken", to))
    lost = in_state(box, "unknown", ident="k2")
    with pytest.raises(am.Refused, match="decision_missing"):
        put(box, moved(lost, "unknown", "new", decision=None))


@pytest.mark.parametrize("over", [
    {"kind": "order"}, {"kind": None}, {"data_class": "secret"}, {"body": None}, {"body": "é" * 2048 + "x"},
    {"body": "\ud800"}, {"extra": 1}, {"generation": True}, {"generation": float("nan")}, {"project_id": "beta"},
    {"to_role": "../t0"}, {"to_role": "beta/t0\n"}, {"from_account": "a@example.org"}, {"ref": ""}, {"schema": "x"},
    {"message_id": "M-0000000000000000"}, {"event": "sent2"}])
def test_an_invalid_line_is_never_written(box, over):
    with pytest.raises(am.Refused) as err:
        put(box, sent(), {**sent("k2"), **over})
    assert err.value.code == "field_invalid" and not (box / am.LEDGER).exists()


def test_modes_key_order_event_header_and_the_largest_bodies(box):
    old = os.umask(0)
    try:
        _, lines = put(box, sent())
    finally:
        os.umask(old)
    assert [oct(p.stat().st_mode & 0o777) for p in (box, box / am.LEDGER, box / am.LOCK)] == ["0o700", "0o600", "0o600"]
    raw = ledger(box).decode()
    assert raw.startswith('{"message_id":"M-') and list(json.loads(raw))[:5] == [
        "message_id", "event", "schema", "event_id", "ts"] and json.loads(raw) == lines[0]
    put(box, sent("k2", body="é" * 2048), sent("k3", body="\x01" * 4096, ref="\x01" * 512))  # 4 KB, worst escaping
    fold = am.read_fold(box)
    assert fold.line_count == 3 and not fold.damaged


def tear(directory, text):
    with open(directory / am.LEDGER, "ab") as handle:
        handle.write(text.encode())


def test_torn_line_with_a_readable_id_makes_that_message_unknown(box):
    mid, other = in_state(box, "taken"), in_state(box, "new", ident="k2")
    tear(box, f'{{"message_id":"{mid}","event":"transition","sch')
    fold = am.read_fold(box)
    assert fold.damaged == ((4, mid),) and fold.line_count == 4
    assert (fold.messages[mid].state, fold.messages[mid].state_about) == ("unknown", "line:4")
    assert fold.messages[mid].outcomes_unseen == ("line:4",) and fold.messages[other].state == "new"
    put(box, sent("k3"))
    assert ledger(box).count(b"\n") == 5 and am.read_fold(box).damaged == fold.damaged


def test_torn_line_without_an_id_frees_no_taken_message(box):
    put(box, listener(A, "sa", 1))
    taken, new = in_state(box, "taken"), in_state(box, "new", ident="k2")
    tear(box, '{"message_id":"M-12')
    fold = am.read_fold(box)
    assert fold.messages[taken].state == "taken" and fold.messages[new].state == "unknown"
    assert not fold.listeners and fold.last_line[A].session == "sa" and fold.damaged == ((5, None),)


@pytest.mark.parametrize("line, holders", [
    ('{"message_id":null,"event":"listener","x', 0), ('{"message_id":null,"ev', 0), ('{"message_id":null,"event":"sweep",', 1),
    ('{"message_id":null,"event":"nonsense"}', 0)])
def test_a_null_id_changes_no_message_and_a_lost_listener_line_every_holder(box, line, holders):
    put(box, listener(A, "sa", 1))
    mid = in_state(box, "new")
    tear(box, line + "\n")
    fold = am.read_fold(box)
    assert fold.messages[mid].state == "new" and len(fold.listeners) == holders and len(fold.damaged) == 1


def test_lost_sent_line_stays_unknown_without_content(box):
    mid = sent()["message_id"]
    box.mkdir()
    tear(box, f'{{"message_id":"{mid}","event":"sent"\n')
    with pytest.raises(am.Refused, match="transition_refused"):
        put(box, sent())
    message = am.read_fold(box).messages[mid]
    assert (message.state, message.from_role) == ("unknown", None)


def test_listener_generation_is_the_line_number(box):
    fold, _ = put(box, listener(A, "sa", 1), listener(A, "sa", 2, "released"))
    assert not fold.listeners and fold.last_line[A].action == "released"
    with pytest.raises(am.Refused, match="field_invalid"):
        put(box, listener(A, "sb", 2))
    tear(box, "{")  # a torn line has a number too
    assert put(box, listener(A, "sb", 4))[0].listeners[A].generation == 4


def test_short_writes_are_continued_and_a_failed_write_is_no_success(box, monkeypatch):
    real = os.write
    monkeypatch.setattr(am.os, "write", lambda fd, data: real(fd, bytes(data[:7])))
    mid = in_state(box, "new")
    assert am.read_fold(box).messages[mid].body == "hello" and not am.read_fold(box).damaged
    monkeypatch.setattr(am.os, "write", lambda fd, data: 0)
    with pytest.raises(am.LedgerUnwritable):
        put(box, sent("k2"))


def test_unreadable_is_never_empty_and_a_held_lock_is_unwritable(box, tmp_path, monkeypatch):
    assert am.read_fold(box) == am.Fold() and not box.exists()
    put(box, sent())
    monkeypatch.setattr(am, "LOCK_WAIT_S", 0.1)
    with open(box / am.LOCK) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(am.LedgerUnwritable):
            put(box, sent("k2"))
        with pytest.raises(am.LedgerUnreadable):
            am.read_fold(box)
    (box / am.LEDGER).rename(tmp_path / "elsewhere")
    (box / am.LEDGER).symlink_to(tmp_path / "elsewhere")
    for call in (lambda: am.read_fold(box), lambda: put(box, sent("k2"))):
        with pytest.raises(am.LedgerUnreadable):
            call()
    (box / am.LEDGER).unlink()
    (box / am.LEDGER).mkdir()
    with pytest.raises(am.LedgerUnreadable):
        am.read_fold(box)


def test_twenty_processes_give_twenty_whole_lines(box):
    code = ("import sys, json; sys.path[:0] = sys.argv[1:3]; import test_agent_messages as t; from pathlib import Path\n"
            "t.put(Path(sys.argv[3]), t.sent(sys.argv[4], body='x' * 4000))")
    runs = [subprocess.Popen([sys.executable, "-c", code, str(LIB), str(Path(__file__).parent), str(box), f"k{i}"])
            for i in range(20)]
    assert [run.wait(timeout=120) for run in runs] == [0] * 20
    fold = am.read_fold(box)
    assert (len(fold.messages), fold.line_count, fold.damaged) == (20, 20, ())


def test_a_ring_is_claimed_once_and_rung_only_after_an_ack(box):
    mid = in_state(box, "new")
    about = am.read_fold(box).messages[mid].state_about
    claims = [am.claim_ring(box, mid, about, 1, B, now=NOW) for _ in range(2)]
    assert claims[0].startswith("E-") and claims[1] is None
    am.record_ring(box, mid, claims[0], "unverified", "none", now=NOW)
    assert put(box, seen(mid, about))[0].rings == {claims[0]: "unverified"}  # an outcome_seen is no ack
    fold = put(box, moved(mid, "new", "taken"))[0]
    assert fold.rings == {claims[0]: "rung"}
    taken = fold.messages[mid].state_about
    late = ring(box, mid, taken, B)
    fold = put(box, seen(mid, taken))[0]  # ``taken`` never arrived as an outcome
    assert fold.rings[late] == "unverified" and not fold.damaged
    for bad in (lambda: am.record_ring(box, mid, "E-0000000000000000", "failed", "none", now=NOW),
                lambda: am.record_ring(box, mid, claims[0], "rung", "none", now=NOW),
                lambda: am.claim_ring(box, mid, about, 4, B, now=NOW),
                lambda: am.claim_ring(box, "M-0000000000000000", about, 1, B, now=NOW)):
        with pytest.raises(am.Refused):
            bad()


@pytest.mark.parametrize("value, ok", [("", 1), ("~/.vnx-data/_other", 1), ("~/.vnx-data/vnx-dev", 0), ("/tmp/_messages", 0),
                                       ("~/.vnx-data/_x/../vnx-dev", 0), ("~/.vnx-data", 0), ("_messages", 0),
                                       ("~/.vnx-data/_link", 0)])
def test_msg_dir_stays_below_the_sandbox_deny(tmp_path, monkeypatch, value, ok):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".vnx-data").mkdir()
    (tmp_path / ".vnx-data" / "_link").symlink_to(tmp_path)
    monkeypatch.setattr(am.config_registry, "resolve_with_source", lambda key, **kw: (value, "global_config"))
    if ok:
        assert am.msg_dir() == (tmp_path / ".vnx-data" / (Path(value).name or "_messages")).resolve()
    else:
        with pytest.raises(am.Refused, match="msg_dir_refused"):
            am.msg_dir()


def test_an_unreadable_configuration_is_config_invalid(monkeypatch):
    monkeypatch.setattr(am.config_registry, "resolve_with_source", lambda key, **kw: (None, "global_config_error"))
    with pytest.raises(am.Refused, match="config_invalid"):
        am.msg_dir()


def test_a_confirmation_counts_for_its_message_only(box):
    mids = [in_state(box, "new"), in_state(box, "new", ident="k2")]
    tear(box, "{\n")
    claims = [ring(box, mid, "line:3", A) for mid in mids]
    for done, mid in enumerate(mids, 1):
        fold = put(box, seen(mid, "line:3"))[0]
        assert [fold.rings[c] for c in claims] == ["rung"] * done + ["unverified"] * (2 - done)
        assert [fold.messages[m].outcomes_unseen for m in mids] == [()] * done + [("line:3",)] * (2 - done)
