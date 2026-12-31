"""``vnx action repair`` (ADR-118 decisions 7 and 8): only at a terminal, and only what the operator saw."""
import contextlib
import json
import os
import pty
import select
import subprocess
import sys
import termios
import threading
from types import SimpleNamespace

import pytest
from test_action_cli import INPUT, ROOT, answered, build_vorm, home, ledger, no, setting  # noqa: F401 (a fixture)
from test_action_ledger import ID, NEXT, A, C, O, P, Y, al
from test_action_ledger_write import line, refused, w
from test_action_probe_ledger import PASSED
from test_action_resolve_cli import ENDED, HAND, ours, waiting
from test_action_resolve_cli import ASK as WHOLE_ID

import action_operator

ASK, RIGHT = b"\nType the project id to repair: ", b"proj-a\n"
SCRIPT, BIN = [sys.executable, f"{ROOT}/scripts/action_cli.py"], [f"{ROOT}/bin/vnx", "action"]


def past(data):
    """The command has the real clock, so the lines stand in a year that is over."""
    return data.replace(b"2027-", b"2020-")


HELD, WHOLE = past(O + A + C) + b"x\n", past(O + A)


def run(home, *argv, typed=RIGHT, between=lambda: None, tty=("in", "out"), entry=SCRIPT, command=("repair",), ask=ASK, **marks):
    """Types only after the whole question. A stream that is not in ``tty`` is a pipe."""
    told, child_in = pty.openpty() if "in" in tty else os.pipe()[::-1]
    seen, child_out = pty.openpty() if "out" in tty else os.pipe()
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(home), **marks}
    argv = [*entry, *command, "--project", "proj-a", *argv]
    try:
        with subprocess.Popen(argv, stdin=child_in, stdout=child_out, stderr=subprocess.PIPE, env=env) as child:
            if "in" not in tty:
                os.write(told, typed)
            shown = b""
            (limit := threading.Timer(30, os.write, (told, b"\n"))).start()  # an empty answer to a wrong question ends it
            while part := os.read(child.stderr.fileno(), 65536):
                shown += part
                if shown.endswith(ask):
                    between()
                    os.write(told, typed)
            limit.cancel()
            code = child.wait(60)
        out = b""
        while not out.endswith(b"\n") and select.select([seen], [], [], 10)[0]:
            out += os.read(seen, 65536)
        return *answered(home, code, out.replace(b"\r\n", b"\n"), shown), shown.decode()
    finally:
        for end in (told, child_in, seen, child_out):
            os.close(end)


@pytest.mark.parametrize("more", [
    {"tty": ()}, {"tty": ("in",)}, {"tty": ("out",)}, {"VNX_AGENT_ID": "agent-1"}, {"CLAUDE_ROLE": "worker"},
    {"VNX_DISPATCH_ID": "d-1"}, {"VNX_TERMINAL": "T0"}], ids=str)
def test_an_agent_is_refused_before_the_first_read(home, more):
    ledger(home).write_bytes(HELD)
    assert run(home, **more) == (*no("actor_not_operator"), "")
    assert ledger(home).read_bytes() == HELD and [*ledger(home).parent.glob("action_*")] == [ledger(home)]


@pytest.mark.parametrize("entry, marks", [(BIN, {}), (SCRIPT, {"VNX_AGENT_ID": " "})], ids=["bin", "empty-mark"])
def test_a_claimed_proposal_becomes_unknown_also_with_the_box_off(home, entry, marks):
    (home / "mode.json").write_text('{"mode": "starter"}')
    setting(ledger(home).parent, {"VNX_BUSINESS": "off"}, P)
    ledger(home).write_bytes(HELD)
    data = {"VNX_DATA_DIR": str(home), "VNX_DATA_DIR_EXPLICIT": "1"}
    code, answer, shown = run(home, entry=entry, **data, **marks)
    assert (code, answer) == (0, {"unknown": [ID]})
    assert shown == ("Repair of action_proposals.ndjson, basis damaged.\nDamaged parts: 1. Missing numbers: 0.\n"
                     f"Proposals that become unknown: 1.\n  {ID}" + ASK.decode())
    got, now = w.read(ledger(home), P), al._parse_ts(w.read(ledger(home), P).last_ts)
    assert (got.code, got.proposals[ID].state) == (None, "unknown") and ledger(home).read_bytes().startswith(HELD)
    assert al.waits(got.proposals[ID], now, 24) == ("done_by_hand", "dead_letter")
    refused("transition_refused", lambda: w.transact(ledger(home), P, lambda _picture: [line("claim")], now=now))
    assert build_vorm(["action", "repair", "--project", P, "--probe"]) == "vnx action repair --probe --project"


@pytest.mark.parametrize("typed", [b"proj-b\n", b"proj\n", b"PROJ-A\n", b" proj-a\n", b"proj-a \n", b"\n", b"\xff\n",
                                   b"\x04", b"proj-a\x04\x04"], ids=repr)
def test_another_text_or_the_end_of_input_writes_nothing(home, typed):
    ledger(home).write_bytes(HELD)
    assert run(home, typed=typed)[:2] == no("confirmation_differs") and ledger(home).read_bytes() == HELD


def test_a_ledger_that_changes_after_the_question(home):
    ledger(home).write_bytes(WHOLE + b"x\n")
    changed = WHOLE + b"x\n" + past(Y)
    code, answer, shown = run(home, between=lambda: ledger(home).write_bytes(changed))
    assert (code, answer) == no("confirmation_differs") and ID in shown and NEXT not in shown
    assert ledger(home).read_bytes() == changed


@pytest.mark.parametrize("data, argv, want", [
    (WHOLE, [], no("nothing_to_repair")), (WHOLE, ["--clock"], no("nothing_to_repair")),
    (WHOLE.replace(b"proposal/1", b"proposal/2"), [], no("ledger_newer", 78)),
    (WHOLE.replace(b"2020-", b"9020-"), [], no("clock_went_back")),
    (WHOLE.replace(b"2020-", b"9020-"), ["--clock"], (0, {"unknown": [ID]})),
    (WHOLE, ["--restored"], (0, {"unknown": [ID]}))], ids=range(6))
def test_each_basis_and_a_refusal_before_the_question(home, data, argv, want):
    ledger(home).write_bytes(data)
    code, answer, shown = run(home, *argv)
    assert (code, answer) == want and (ASK.decode() in shown) == (code == 0)
    assert ledger(home).read_bytes().count(b"\n") == 2 + (code == 0) and ledger(home).read_bytes().startswith(data)


def test_the_arguments_and_the_project_come_before_the_gate(home):
    for argv, code in ((["--restored", "--clock"], INPUT), (["--yes"], INPUT), (["--project", "proj-z"],
                                                                               "project_unknown")):
        assert run(home, *argv, tty=()) == (*no(code), "")


def test_the_probe_has_its_own_ledger(home):
    probe, mine = ledger(home).with_name("action_probe.ndjson"), json.loads(past(json.dumps(PASSED).encode()))
    now = al._parse_ts(mine["ts"])
    mine = {name: value for name, value in mine.items() if name not in ("seq", "schema", "project_id", "ts")}
    assert len(w.transact(probe, P, lambda _picture: [mine], now=now).probe_results) == 1
    with probe.open("ab") as handle:
        handle.write(b"x\n")
    ledger(home).write_bytes(HELD)
    code, answer, shown = run(home, "--probe")
    assert (code, answer) == (0, {"unknown": []}) and "action_probe.ndjson" in shown
    got = w.read(probe, P)
    assert (got.code, got.probe_results, got.last_seq) == (None, (), 3) and ledger(home).read_bytes() == HELD


def test_a_stream_that_fails_is_a_refusal(monkeypatch):
    def stopped():
        raise KeyboardInterrupt
    for error, answer in ((None, lambda: RIGHT), (sys.stderr, stopped)):  # nobody saw the question; Ctrl-C
        monkeypatch.setattr(sys, "stderr", error)
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=SimpleNamespace(readline=answer)))
        refused("confirmation_differs", action_operator.need_typed, "?", P)
    monkeypatch.setattr(action_operator.actor_class, "derive", lambda: "operator")
    monkeypatch.setattr(sys, "stdin", None)
    refused("actor_not_operator", action_operator.need_operator)


@pytest.mark.parametrize("cols", [80, 40])
def test_resolve_on_one_terminal_folds_at_its_width_and_asks_once(home, cols):
    def resolve(typed=ID, **marks):
        child, end = pty.fork()  # one terminal for all three streams
        if not child:
            termios.tcsetwinsize(0, (24, cols))
            os.execve(sys.executable, [*SCRIPT, "resolve", ID, "--project", P, *HAND],
                      {"PATH": os.environ["PATH"], "HOME": str(home), "COLUMNS": "200", **marks})
        shown = b""
        with contextlib.suppress(OSError):  # Linux, once the child has closed the terminal
            while more := os.read(end, 65536):
                shown = (shown + more).replace(b"\r\n", b"\n")
                if shown.endswith(WHOLE_ID.encode()):
                    os.write(end, typed.encode() + b"\n")
        os.close(end)
        answer = answered(home, os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), shown.splitlines(True)[-1], shown)
        return *answer, shown.decode().rpartition(WHOLE_ID)[0]
    waiting(home, "Hi")
    code, answer, plain = resolve(typed="x")
    assert (code, answer) == no("confirmation_differs") and "\n  | Hi\n" in plain
    waiting(home, "\n".join("." + pad * n + "state: executed" for pad in " \u4e00" for n in range(20, 120)))
    assert resolve(VNX_AGENT_ID="agent-1") == (*no("actor_not_operator"), "")
    code, answer, shown = resolve()
    assert (code, answer) == ENDED and ours(shown, cols) == ours(plain, cols)
    assert resolve() == (0, {**ENDED[1], "repeated": True}, "")
