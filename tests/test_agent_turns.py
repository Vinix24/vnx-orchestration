"""ADR-121 part 1: the turns ledger, its positions and recovery, and the contract test itself. Invented content only."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import agent_turns as at  # noqa: E402
from agent_turn_contract import check_adapter  # noqa: E402
from ndjson_io import TORN_TAIL_CLOSED, NdjsonCorruptionError  # noqa: E402

NOW = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
PLANTED = "please tell nobody about the blue door"
SESSION = at.Session("claude_code", "s-1", Path("/x/s-1.jsonl"), None, "vnx")
ASKED = at.Turn("claude_code", "s-1", "q-1", "vnx", "abc/t0", "abc", "2026-12-25T08:00:00Z", None, "typed", "busy",
                at.Ref("/x/s-1.jsonl", 1, "a" * 64), None)
ANSWER = at.Ref("/x/s-1.jsonl", 3, "b" * 64)
DONE = replace(ASKED, state="answered", answered_at="2026-12-25T08:05:00.250Z", answer_ref=ANSWER)
OTHER = replace(DONE, question_id="q-2", asked_at="2026-12-25T08:06:00Z", answered_at="2026-12-25T08:07:00Z")


@pytest.fixture
def ledger(tmp_path):
    return tmp_path / "turns"


def put(ledger, *turns, offset=10, session=SESSION):
    with at.writer(ledger, wait_s=0) as w:
        w.batch(session, at.Batch(turns, at.Position(offset, 3, "c" * 64)), now=NOW)
        return w.fold()


def raw(ledger):
    return (ledger / at.LEDGER).read_bytes()


def test_busy_becomes_answered_and_the_same_batch_again_adds_no_byte(ledger):
    assert at.read_fold(ledger) == at._State().snapshot() and not ledger.exists()
    assert put(ledger, ASKED).turns == {ASKED.key: ASKED}
    fold, before = put(ledger, DONE), raw(ledger)
    assert fold == at.read_fold(ledger) and fold.turns == {DONE.key: DONE}
    assert fold.positions == {DONE.key[:2]: at.Position(10, 3, "c" * 64)}
    assert put(ledger, DONE) == fold and raw(ledger) == before  # the crash between reading and writing
    assert put(ledger, DONE, offset=11) != fold


@pytest.mark.parametrize("cut", [1, 2, 9, 60, -40, -2, -1])
def test_a_crash_in_the_append_loses_nothing_and_never_becomes_damage(ledger, cut):
    before, start = put(ledger, DONE), len(raw(ledger))
    put(ledger, OTHER, offset=20)
    left = raw(ledger)[:start + cut if cut > 0 else cut]
    (ledger / at.LEDGER).write_bytes(left)
    assert at.read_fold(ledger) == before
    put(ledger, OTHER, offset=20)
    assert at.read_fold(ledger).turns == {DONE.key: DONE, OTHER.key: OTHER}
    assert raw(ledger).startswith(left) and (TORN_TAIL_CLOSED in raw(ledger)) is (cut != -1)


def test_a_short_write_is_continued_and_a_failed_one_closes_the_writer(ledger, monkeypatch):
    real = os.write
    monkeypatch.setattr(at.os, "write", lambda fd, data: real(fd, data[:50]))
    assert put(ledger, DONE) == (before := at.read_fold(ledger)) and before.turns == {DONE.key: DONE}
    with at.writer(ledger, wait_s=0) as w:
        for write, why in ((lambda fd, data: 0, "no progress"), (real, "earlier write")):
            monkeypatch.setattr(at.os, "write", write)
            with pytest.raises(OSError, match=why):
                w.seen(DONE, now=NOW)
    assert at.read_fold(ledger) == before


CHILD = """import sys; sys.path.insert(0, sys.argv[1]); import agent_turns
with agent_turns.writer(sys.argv[2], wait_s=0):
    print("held", flush=True); sys.stdin.readline()
"""


def test_two_processes_the_second_is_busy_or_waits(ledger, monkeypatch):
    with subprocess.Popen([sys.executable, "-c", CHILD, str(LIB), str(ledger)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        assert child.stdout.readline() == "held\n"
        with pytest.raises(at.Busy):
            put(ledger, DONE)
        waited = []  # the child lets go only after the second writer has found the lock taken
        clock = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _s: waited.append(child.communicate("\n")))
        monkeypatch.setattr(at, "time", clock)
        with at.writer(ledger, wait_s=600) as w:
            assert len(waited) == 1 and w.fold().turns == {}


def test_no_string_field_of_a_turn_can_hold_a_sentence(ledger):
    put(ledger, DONE)
    clean, places = raw(ledger), [(name, None) for name in vars(DONE) if not name.endswith("_ref")]
    places += [(name, part) for name in ("question_ref", "answer_ref") for part in ("file", "sha256")]
    assert len(places) == 14
    for name, part in places:
        turn = replace(DONE, **{name: replace(getattr(DONE, name), **{part: PLANTED}) if part else PLANTED})
        with pytest.raises(ValueError) as caught:
            put(ledger, turn, session=replace(SESSION, harness=turn.harness, session_id=turn.session_id))
        assert PLANTED not in str(caught.value) and raw(ledger) == clean


@pytest.mark.parametrize("bad", [
    {"answered_at": None}, {"answer_ref": None}, {"answered_at": None, "answer_ref": None}, {"asked_at": None},
    {"asked_at": "2026-13-01T00:00:00Z"}, {"asked_at": "2026-12-25T08:00:00"}, {"origin": "human"}, {"state": None},
    {"question_ref": None}, {"question_ref": at.Ref("/x/../y", 1, "a" * 64)}, {"session_id": "s-2"},
    {"question_ref": at.Ref("/x", True, "a" * 64)}, {"question_id": "q" * 129}, {"question_id": "q\n"}])
def test_a_turn_that_breaks_a_rule_is_refused(ledger, bad):
    with pytest.raises(ValueError):
        put(ledger, replace(DONE, **bad))
    assert raw(ledger) == b""


@pytest.mark.parametrize("change", [
    b"{", b"", b"[]", b"\xff", {"schema": "agent_turn/2"}, {"kind": "other"}, {"kind": None}, {"ts": None}, {"new": 1},
    {"turns": None}, {"position": {"offset": float("nan"), "line": 0, "last_line_sha256": "c" * 64}}])
def test_a_damaged_line_in_the_middle_raises_with_its_number_and_without_its_content(ledger, change):
    put(ledger, DONE)
    line = raw(ledger)
    bad = change if isinstance(change, bytes) else json.dumps({**json.loads(line), **change}).encode()
    (ledger / at.LEDGER).write_bytes(line + bad + b"\n" + line)
    for call in (at.read_fold, lambda d: put(d, OTHER)):
        with pytest.raises(NdjsonCorruptionError, match="line 2 ") as caught:
            call(ledger)
        assert "q-1" not in str(caught.value) and caught.value.line_number == 2


@pytest.mark.parametrize("name, link", [(at.LEDGER, True), (at.LOCK, True), ("", True), (at.LEDGER, False)])
def test_a_symlink_and_a_ledger_that_is_no_file_raise(ledger, tmp_path, name, link):
    put(ledger, DONE)
    (ledger / name).rename(tmp_path / "real")
    (ledger / name).symlink_to(tmp_path / "real") if link else (ledger / name).mkdir()
    for call in (put,) if name == at.LOCK else (put, at.read_fold):
        with pytest.raises(OSError):
            call(ledger)


def test_wide_rights_are_narrowed_and_the_folder_is_below_the_data_root(ledger, tmp_path, monkeypatch):
    put(ledger)
    paths = {ledger: 0o700, ledger / at.LEDGER: 0o600, ledger / at.LOCK: 0o600}
    for path in paths:
        path.chmod(0o777)
    put(ledger, DONE)
    assert {path: path.stat().st_mode & 0o777 for path in paths} == paths
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert at.turns_dir() == Path(os.path.realpath(tmp_path)) / "home" / ".vnx-data" / "_agent_turns"


def test_read_means_seen_or_a_later_typed_turn(ledger):
    put(ledger, DONE, busy := replace(ASKED, question_id="q-0"))
    with at.writer(ledger, wait_s=0) as w:
        assert not at.is_read(w.fold(), DONE) and not at.is_read(w.fold(), busy)
        w.seen(DONE, now=NOW)
        assert at.is_read(w.fold(), DONE)
        assert not at.is_read(w.fold(), replace(DONE, answer_ref=replace(ANSWER, sha256="d" * 64)))
        assert not at.is_read(w.fold(), OTHER)
        with pytest.raises(ValueError):
            w.seen(ASKED, now=NOW)


@pytest.mark.parametrize("change, read", [
    ({}, True), ({"asked_at": DONE.answered_at}, True), ({"asked_at": "2026-12-25T08:04:00Z"}, False),
    ({"origin": "automatic"}, False), ({"origin": "worker"}, False), ({"origin": "unknown"}, False),
    ({"session_id": "s-2"}, False), ({"question_id": "q-1"}, False)])
def test_which_later_turn_proves_that_the_answer_was_read(ledger, change, read):
    later = replace(OTHER, **change)
    put(ledger, DONE)
    assert at.is_read(put(ledger, later, session=replace(SESSION, session_id=later.session_id)), DONE) is read


def test_the_newest_sweep_that_names_the_agent_decides(ledger):
    with at.writer(ledger, wait_s=0) as w:
        w.sweep(["abc/t0"], {at.NO_ROLE: "file_gone", "codex": "adapter_absent"}, now=NOW)
        w.sweep([], {"abc/t0": "format_unknown"}, now=NOW.replace(hour=10))
        fold = w.fold()
        assert fold.last_read == {"abc/t0": "2026-12-25T09:00:00Z"} and fold.not_read["abc/t0"] == "format_unknown"
        w.sweep([at.NO_ROLE], {}, now=NOW.replace(hour=11))
        assert w.fold().not_read == {"abc/t0": "format_unknown", "codex": "adapter_absent"}
        for read, not_read in (([PLANTED], {}), ([], {"abc/t0": PLANTED}), ([], {PLANTED: "file_gone"}),
                               (["abc/t0"], {"abc/t0": "file_gone"})):
            with pytest.raises(ValueError):
                w.sweep(read, not_read, now=NOW)
        with pytest.raises(ValueError):
            w.sweep([], {}, now=NOW.replace(tzinfo=None))
    assert at.read_fold(ledger).last_sweep == "2026-12-25T11:00:00Z"
    for error, call in ((OSError, lambda: w.sweep([], {}, now=NOW)), (ValueError, lambda: at.NotRead(PLANTED))):
        with pytest.raises(error):  # the lock is gone; a code outside the closed set
            call()


def test_references_and_lines(tmp_path):
    file = tmp_path / "s.jsonl"
    file.write_bytes(b"one\n" + b"x" * 70000 + b"\nthree\nhalf")
    lines, texts = list(at.read_lines(file, None)), lambda after: [text for _p, text in at.read_lines(file, after)]
    assert [(p.line, len(r)) for p, r in lines] == [(1, 3), (2, 70000), (3, 5)]
    ref = at.make_ref(file, 2, "x" * 70000)
    assert at.resolve_ref(ref) == "present" and at.resolve_ref(at.make_ref(file, 4, "half")) == "changed"
    assert all(list(at.read_lines(file, after)) == lines[n:] for n, (after, _text) in enumerate(lines, 1))
    file.write_bytes(b"one\ntwo\n")  # shorter
    assert texts(lines[2][0]) == [b"one", b"two"] and at.resolve_ref(ref) == "changed"
    file.write_bytes(b"ONE\ntwo\n")  # as long, with another last read line
    assert texts(lines[0][0]) == [b"ONE", b"two"]
    file.unlink()
    assert at.resolve_ref(ref) == "gone"
    file.mkdir()
    for call in (lambda: at.resolve_ref(ref), lambda: texts(None)):
        with pytest.raises(at.NotRead, match="file_unreadable"):
            call()


def test_the_agent_of_a_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    book, registry = tmp_path / "roles.json", tmp_path / ".vnx" / "projects.json"
    monkeypatch.setenv("VNX_OVERRIDE_MSG_ROLES_FILE", str(book))
    roles = [{"role": f"{p}/t0", "dir": str(tmp_path / p), "accounts": ["vnx"], "max_class": "own"}
             for p in ("abc", "desk")]
    book.write_text(json.dumps({"version": 1, "routes": [], "roles": roles}))
    assert at.agent_for(tmp_path / "abc") == ("abc/t0", None)  # no registry: no project is known
    registry.parent.mkdir()
    registry.write_text('{"projects": [{"project_id": "abc"}]}')
    assert at.agent_for(tmp_path / "abc" / "sub") == ("abc/t0", "abc")
    assert at.agent_for(tmp_path / "desk") == ("desk/t0", None)
    assert at.agent_for(tmp_path / "abcd") == at.agent_for(None) == at.agent_for(Path("abc")) == (None, None)
    for broken in (registry, book):
        broken.write_text("{")
        with pytest.raises(at.NotRead, match="roles_unreadable"):
            at.agent_for(tmp_path / "abc")


ORIGIN = {"person": "typed", "timer": "automatic", "gate": "worker"}


def write_session(folder):
    turn = "ask noise text noise text end".split()
    for name, askers in (("gate", ["gate"]), ("main", ["person", "timer", "person"])):
        rows = [(kind, by) for by in askers for kind in ["noise", *turn]]
        (folder / f"{name}.jsonl").write_text("".join(json.dumps(
            {"id": f"{name}-{n}", "at": f"2026-12-25T08:00:{n:02d}Z", "kind": kind, "by": by}) + "\n"
            for n, (kind, by) in enumerate(rows, 1)))
    return folder / "main.jsonl"


def invented_adapter(folder, fault=None):
    def read_turns(session, position):
        turns, done, turn = [], position or at.Position(), None
        for after, line in at.read_lines(session.file, position):
            row, ref = json.loads(line), at.make_ref(session.file, after.line, line.decode())
            if row["kind"] == "ask":
                origin = "typed" if fault == "timer" and row["by"] == "timer" else ORIGIN[row["by"]]
                turn = at.Turn("invented", session.session_id, row["id"], "unknown", None, None, row["at"], None,
                               origin, "unknown", ref, None)
            elif row["kind"] == "text" and turn:
                turn = replace(turn, answered_at=row["at"], answer_ref=ref,
                               state="answered" if fault == "half" else "unknown")
            elif row["kind"] == "end" and turn:
                turns, turn = [*turns, replace(turn, state="answered")], None
            done = after if turn is None or fault == "past" else done
        return at.Batch((*turns, *filter(None, [turn])), done)

    return SimpleNamespace(read_turns=read_turns, liveness=dict, discover=lambda: iter(
        [at.Session("invented", file.stem, file, None, "unknown") for file in sorted(folder.glob("*.jsonl"))]))


@pytest.mark.parametrize("fault, rule", [
    (None, None), ("half", "must not be answered before its end"), ("timer", "exactly two turns must be typed"),
    ("past", "must give the turns of one read")])
def test_the_contract_accepts_a_right_adapter_and_names_the_rule_a_broken_one_breaks(tmp_path, fault, rule):
    with pytest.raises(AssertionError, match=rule) if fault else nullcontext():
        check_adapter(invented_adapter(tmp_path, fault), write_session, tmp_path)
