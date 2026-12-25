"""ADR-121 part 2: the round over the sessions and its call from ``vnx msg sweep``. Invented content only."""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts")]

import agent_message_sweep  # noqa: E402
import agent_turn_sweep as sweep  # noqa: E402
import agent_turns as at  # noqa: E402
import agent_turns_claude as claude  # noqa: E402
import msg_cli  # noqa: E402
from test_agent_turns_claude import AGENT, END, NOTICE, PLANTED, TYPED, home, process, put, said, user  # noqa: E402,F401

NOW = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
ASK = [user(**TYPED), said("x"), END]
OFF = {"turns": 0, "not_read": 0, "busy": False, "enabled": False}
ABSENT = "agent_turns_absent"  # an adapter that is not built


@pytest.fixture
def on(home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sweep, "ADAPTERS", ("agent_turns_claude", ABSENT))
    at.turns_dir().mkdir(parents=True)
    (at.turns_dir() / sweep.SWITCH).touch()
    return home


def run(minutes=0):
    result = sweep.run(at.turns_dir(), now=NOW + timedelta(minutes=minutes))
    return result, at.read_fold(at.turns_dir())


def ids(fold):
    return {key[1] for key in fold.turns}


def test_the_switch_off_reads_nothing_and_makes_no_folder(home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sweep.importlib, "import_module", lambda name: pytest.fail("a session was looked for"))
    assert sweep.run(at.turns_dir(), now=NOW) == OFF and not at.turns_dir().exists()
    at.turns_dir().mkdir(parents=True)
    assert sweep.run(at.turns_dir(), now=NOW) == OFF and list(at.turns_dir().iterdir()) == []


def test_a_round_writes_the_turns_and_a_second_one_only_its_sweep_line(on):
    put(on, ASK)
    result, fold = run()
    assert result == {"turns": 1, "not_read": 1, "busy": False, "enabled": True}
    assert set(fold.last_read) == {AGENT} and fold.not_read == {ABSENT: "adapter_absent"}
    before = (at.turns_dir() / at.LEDGER).read_bytes()
    assert run(5)[0]["turns"] == 0 and (at.turns_dir() / at.LEDGER).read_bytes()[len(before):].count(b"\n") == 1
    with at.writer(at.turns_dir(), wait_s=0):
        assert run(10)[0] == {**OFF, "enabled": True, "busy": True}


def test_only_the_newest_finished_automatic_turn_is_written_and_an_open_one_gets_its_end(on):
    notice = [user(**NOTICE), said("x"), END]
    put(on, notice * 3 + notice[:1])
    assert [(t.question_ref.line, t.state) for t in run()[1].turns.values()] == [(13, "unknown")]
    put(on, notice * 6)
    states = {t.question_ref.line: t.state for t in run(5)[1].turns.values()}
    assert states == {13: "answered", 19: "answered"}


def test_broken_sessions_stop_nothing_and_their_agent_has_the_code_of_the_newest(on, monkeypatch):
    codes, real = {"b": "file_gone", "c": "file_unreadable", "d": "format_unknown"}, claude.read_turns
    for name, changed in (("a", 400), ("b", 100), ("c", 300), ("d", 200)):
        os.utime(put(on, ASK, name), (NOW.timestamp() + 10 ** 9 + changed,) * 2)

    def broken(session, position):
        if session.session_id in codes:
            raise at.NotRead(codes[session.session_id])
        return real(session, position)
    monkeypatch.setattr(claude, "read_turns", broken)
    result, fold = run()
    assert ids(fold) == {"a"} and result["turns"] == 1 and result["not_read"] == 2
    assert fold.last_read == {} and fold.not_read[AGENT] == "file_unreadable"
    codes.clear()
    put(on, [user(uuid="not an id", **TYPED), said("x"), END], "d")  # refused by the ledger, not by the adapter
    fold = run(5)[1]
    assert ids(fold) == {"a", "b", "c"} and fold.not_read[AGENT] == "format_unknown"
    put(on, ASK, "d")
    assert AGENT not in run(10)[1].not_read


def test_an_adapter_that_fails_keeps_what_it_gave_and_is_taken_back_later(on):
    put(on, ASK)
    (loop := on / ".claude" / "projects" / "-a-loop").symlink_to("-a-loop")
    _result, fold = run()
    assert ids(fold) == {"s-1"} and fold.not_read["agent_turns_claude"] == "file_unreadable"
    loop.unlink()
    assert set(run(5)[1].not_read) == {ABSENT}


def test_a_round_stops_at_its_limit_and_the_next_goes_on_with_the_oldest(on, monkeypatch):
    for name in "abc":
        put(on, ASK[:1], name)  # unfinished, so each stays due in every round
    order, clock, real = [], [0.0], claude.read_turns

    def slow(session, position):
        order.append(session.session_id)
        clock[0] += 11
        return real(session, position)
    monkeypatch.setattr(claude, "read_turns", slow)
    monkeypatch.setattr(sweep, "_clock", lambda: clock[0])
    _result, fold = run()
    assert order == ["a", "b"] and ids(fold) == {"a", "b"}
    assert fold.last_read == {} and set(fold.not_read) == {ABSENT}  # left over is neither
    run(5), run(10)
    assert order == ["a", "b", "c", "a", "b", "a"]
    (at.turns_dir() / sweep.ORDER_FILE).write_text("{")  # only the order is lost
    assert run(15)[0]["turns"] == 0 and order[6:] == ["a", "b"]


@pytest.fixture
def cli(monkeypatch, capsys):
    monkeypatch.setattr(logging.getLogger("config_runtime"), "disabled", True)  # it warns about the folders of a test
    def call(result, *argv):
        monkeypatch.setattr(agent_message_sweep, "sweep", Mock(side_effect=[result]))  # returns it, or raises an error
        return msg_cli.main(["sweep", *argv]), *capsys.readouterr()
    return call


FINE, ERRORS = ({"rung": 1, "reported": 0, "errors": errors} for errors in ([], ["M-1: x"]))
BROKEN = msg_cli.am.LedgerUnreadable("line 3")


def test_the_call_changes_nothing_about_the_messages(home, cli):  # noqa: F811
    process(home, "waiting", pid=2 ** 31 - 2)
    put(home, ASK + ASK[:1])
    expected = {(): (0, "rung=1 reported=0 errors=0\n", ""), ("--json",): (0, json.dumps(FINE, indent=2) + "\n", "")}
    for switched_on in (False, True):
        for argv, answer in expected.items():
            assert cli(FINE, *argv) == answer
        assert cli(ERRORS) == (1, "rung=1 reported=0 errors=1\n", "error: M-1: x\n")
        assert at.turns_dir().exists() is switched_on
        at.turns_dir().mkdir(parents=True, exist_ok=True)
        (at.turns_dir() / sweep.SWITCH).touch()
        assert cli(BROKEN) == (5, "", "ledger unreadable: line 3\n")
        assert len(at.read_fold(at.turns_dir()).turns) == 2  # also when the messages failed
    assert PLANTED not in (at.turns_dir() / at.LEDGER).read_text()


def test_a_failure_of_the_round_is_one_masked_line_and_a_non_zero_exit(on, cli, monkeypatch):
    monkeypatch.setattr(sweep, "run", Mock(side_effect=OSError("first ghp_" + "a1B2" * 9 + "\nsecond")))
    line = "agent turns not read: OSError: first <secret> second\n"
    assert cli(FINE) == (1, "rung=1 reported=0 errors=0\n", line)
    assert cli(BROKEN) == (5, "", "ledger unreadable: line 3\n" + line)  # the reason of the messages stays first
    monkeypatch.setattr("secret_patterns.mask", Mock(side_effect=ValueError))
    assert cli(FINE)[2] == "agent turns not read: not shown\n"
