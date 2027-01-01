"""The standstill step of ``vnx msg sweep``, run through ``msg_cli._sweep`` on a home in tmp_path (OI-3795)."""
import json
import subprocess
import sys
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_agent_messages import A, LIB, NOW, am, listener, put
from test_msg_cli import msg_cli
import dispatch_start

LOGIN = {"type": "assistant", "isApiErrorMessage": True, "error": "authentication_failed"}
STILL, EXPIRED = f"standstill {A} 31", f"login_expired {A} 0"  # the limit is 30; "older than" leaves 30 itself out


@pytest.fixture
def box(tmp_path, monkeypatch, caplog):
    home, setenv = tmp_path.resolve(), monkeypatch.setenv
    directory, log, calls = home / ".vnx-data/_messages", home / ".claude/projects/p/s-1.jsonl", home / "calls"
    state, script = directory / "standstill_alarm.ndjson", home / "bel"
    index = home / ".vnx-data/alpha/state/t0_index.json"

    def say(ago, **line):
        with log.open("a") as handle:
            handle.write(json.dumps({"type": "user", "timestamp": str(NOW - timedelta(minutes=ago)), **line}) + "\n")
    def live(count):
        work = {"available": True, "counts": {"live": count, "starting": 0, "unmeasured": 0}}
        index.write_text(json.dumps({"schema": "t0_index/1.6", "timestamp": NOW.isoformat(), "live_work": work}))
    def command(end):
        script.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n{end}\n')
        script.chmod(0o755)
        setenv("VNX_ALARM_COMMAND", str(script))
    def hold(**over):
        put(directory, {**listener(A, "s-1", am.read_fold(directory).line_count + 1), **over})
    def probe(answer):
        monkeypatch.setattr(dispatch_start, "probe_process_started_at", lambda pid: (answer, "x"))
    def sweep(later=0):
        caplog.clear()
        code = msg_cli._sweep(msg_cli._parser().parse_args(["sweep"]), NOW + timedelta(minutes=later))
        return code, calls.read_text().splitlines() if calls.exists() else [], caplog.text
    log.parent.mkdir(parents=True), index.parent.mkdir(parents=True)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    setenv("HOME", str(home)), setenv("VNX_STANDSTILL_AFTER_MIN", "30")
    probe("alive"), command("exit 0"), live(0), hold()
    return SimpleNamespace(**locals())


@pytest.mark.parametrize("change, calls, said", [
    (lambda b: (b.live(1), b.say(0, **LOGIN)), [EXPIRED], "alarm"),  # the work that runs needs the same login
    (lambda b: (b.say(0, **LOGIN), b.say(0, type="assistant")), [], ""), (lambda b: b.say(30), [], ""),
    (lambda b: b.say(0, message="API Error: authentication_failed, please run /login"), [], ""),
    (lambda b: b.say(99, isSidechain=True), [STILL], "alarm"), (lambda b: b.live(1), [], ""),
    (lambda b: b.index.write_text("{"), [STILL], "live_work_not_read=live_work_unreadable"),
    (lambda b: b.log.write_text("x" * 500_000 + "\n" + b.log.read_text() + '{"type": "us'), [STILL], "alarm"),
    (lambda b: b.probe("dead"), [], ""), (lambda b: b.hold(harness="codex", pid=None, pid_started=None), [], ""),
    (lambda b: b.hold(action="released"), [], ""), (lambda b: b.probe("unknown"), [], "presence_unknown"),
    (lambda b: b.hold(session="../p/s-1"), [], "no_transcript"), (lambda b: b.log.unlink(), [], "no_transcript"),
    (lambda b: b.log.write_text("{\n"), [], "no_line"), (lambda b: b.say(0, timestamp=None), [], "no_time"),
    (lambda b: b.say(-60), [], "no_time"), (lambda b: b.log.chmod(0), [], "unreadable")])
def test_one_round_after_a_line_of_31_minutes_old(box, change, calls, said):
    box.say(31), change(box)
    code, got, text = box.sweep()
    assert (code, got, box.state.exists()) == (int(bool(said) and not calls), calls, bool(calls))
    assert said in text and bool(text) == bool(said)


def test_one_alarm_per_standstill_without_a_session_or_a_path(box):
    box.say(31)
    assert box.sweep()[1:] == ([STILL], box.caplog.text) and box.sweep() == (0, [STILL], "")
    assert not any(word in box.state.read_text() for word in ("s-1", str(box.home)))
    box.say(-10)
    assert box.sweep(later=10)[1] == [STILL] and box.sweep(later=50)[1] == [STILL, f"standstill {A} 40"]


@pytest.mark.parametrize("end, limit", [("exit 1", 20), ("exec sleep 600", 0.5)])
def test_a_command_that_fails_or_hangs_is_tried_three_times(box, end, limit):
    import standstill_alarm
    box.command(end), box.say(31)
    assert [standstill_alarm.run(box.directory, now=NOW, timeout_s=limit) for _ in range(4)] == [1, 1, 1, 0]
    lines = [json.loads(line) for line in box.state.read_text().splitlines()]
    assert [(line["event"], line["outcome"], line["attempt"]) for line in lines] == [
        (*step, number) for number in (1, 2, 3) for step in (("attempt", None), ("outcome", "failed"))]
    at = str(NOW - timedelta(minutes=31)).replace(" ", "T")
    assert lines[0] == {"event": "attempt", "ts": NOW.isoformat(), "role": A, "kind": "standstill", "last_line_at": at,
                        "minutes": 31, "live_work_not_read": None, "attempt": 1, "outcome": None}


@pytest.mark.parametrize("keep, more, mode, calls, said", [
    (5, "", 0o600, 0, ""), (1, "", 0o600, 1, "attempt=2"),  # a crash between attempt and outcome counts
    (3, "x\n<rest>", 0o600, 0, "damaged lines"), (4, '{"event": "att', 0o600, 1, "attempt=3"),  # middle; half a line
    (4, "", 0o400, 0, "not written"), (4, "", 0, 0, "not read: PermissionError"), *[
        (4, {name: bad}, 0o600, 1, "damaged lines") for name, bad in (
        ("event", "x"), ("outcome", "ok"), ("attempt", None), ("kind", None), ("last_line_at", "x"), ("role", None),
        ("attempt", "1"), ("attempt", True), ("attempt", 1.0))]])
def test_the_next_round_follows_from_the_lines(box, keep, more, mode, calls, said):
    box.command("exit 1"), box.say(31)
    assert [box.sweep()[0] for _ in range(3)] == [1, 1, 1]
    lines = box.state.read_text().splitlines(True)
    if isinstance(more, dict):  # delivered, but for one bad field
        more = json.dumps({**json.loads(lines[3]), "outcome": "delivered", **more}) + "\n"
    box.state.write_text("".join(lines[:keep]) + more.replace("<rest>", "".join(lines[keep:]))), box.state.chmod(mode)
    box.command("exit 0")
    code, got, text = box.sweep()
    assert (code, len(got) - 3) == (int(bool(more) or mode != 0o600), calls) and said in text
    if calls:  # the new lines are whole, also after half a line, so the next round sends nothing
        assert json.loads(box.state.read_text().splitlines()[-1])["outcome"] == "delivered"
    assert box.sweep()[1] == got


def test_without_a_usable_command_the_alarm_is_in_the_state_and_the_output(box):
    box.say(31), box.setenv("VNX_ALARM_COMMAND", "")
    assert box.sweep()[0] == 0 and '"no_command"' in box.state.read_text() and box.sweep()[2] == ""
    for name, bad in (("ALARM_COMMAND", "bel"), ("ALARM_COMMAND", box.log), ("STANDSTILL_AFTER_MIN", "soon")):
        box.setenv(f"VNX_{name}", str(bad))  # relative; not executable; no number
        assert box.sweep()[:2] == (1, []) and f"VNX_{name}" in box.caplog.text
    box.setenv("VNX_STANDSTILL_AFTER_MIN", "30"), box.command("exit 0"), box.state.write_text("{}\n")
    assert box.sweep()[:2] == (1, [STILL]) and "damaged" in box.caplog.text


def test_off_by_default_and_a_step_that_raises_leaves_the_messages_alone(box, monkeypatch, capsys):
    import standstill_alarm
    box.say(31), monkeypatch.delenv("VNX_STANDSTILL_AFTER_MIN")
    monkeypatch.setattr(standstill_alarm, "account_dirs", lambda: 1 / 0)
    assert box.sweep() == (0, [], "") and not box.state.exists()
    plain = capsys.readouterr()
    box.setenv("VNX_STANDSTILL_AFTER_MIN", "30")
    assert box.sweep()[0] == 1 and "standstill not read: ZeroDivisionError" in box.caplog.text
    assert capsys.readouterr() == plain


def test_a_second_standstill_of_the_same_role_starts_with_attempt_1(box):
    box.command("exit 1"), box.say(31), box.sweep(), box.say(-10)
    box.sweep(later=41)
    last = json.loads(box.state.read_text().splitlines()[-1])
    assert (last["minutes"], last["attempt"]) == (31, 1)


def test_the_line_after_a_half_written_one_stands_on_its_own_and_is_read_back(box):
    box.say(31), box.setenv("VNX_ALARM_COMMAND", "")
    box.state.write_text('{"event": "att')
    box.sweep()
    half, line = box.state.read_text().splitlines()
    assert half == '{"event": "att' and json.loads(line)["event"] == "no_command"
    assert f"alarm: {A}" not in box.sweep()[2] and box.state.read_text().splitlines() == [half, line]


# A round of its own process; it leaves a mark when it reaches for a file lock.
ROUND = """
import fcntl, pathlib, sys
from datetime import datetime
sys.path.insert(0, sys.argv[1])
import standstill_alarm
real = fcntl.flock
fcntl.flock = lambda *args: (pathlib.Path(sys.argv[4]).touch(), real(*args))[1]
alarm = {"kind": "standstill", "last_line_at": "2026-12-22T14:29:00+00:00", "minutes": 31, "live_work_not_read": None}
sys.exit(standstill_alarm._deliver(pathlib.Path(sys.argv[2]), {"alpha/t0": alarm}, sys.argv[3], 60.0,
                                   datetime.fromisoformat("2026-12-22T15:00:00+00:00")))
"""


def _until(done, rounds):
    end = time.monotonic() + 60  # only a guard against a hang: the marks decide the outcome
    while not done():
        assert time.monotonic() < end and all(one.poll() in (None, 0) for one in rounds)
        time.sleep(0.01)


def test_two_rounds_at_the_same_time_deliver_one_alarm(box):
    release, rounds = box.home / "release", []
    box.command(f"while [ ! -f {release} ]; do sleep 0.01; done")
    calls = lambda: box.calls.read_text().splitlines() if box.calls.exists() else []

    def start(mark):
        argv = [sys.executable, "-c", ROUND, str(LIB), str(box.state), str(box.script), str(mark)]
        rounds.append(subprocess.Popen(argv))

    try:
        start(box.home / "first")
        _until(lambda: len(calls()) == 1, rounds)
        second = box.home / "second"
        start(second)
        _until(lambda: second.exists() or len(calls()) > 1, rounds)  # at the lock, or already past it
        release.touch()
        assert [one.wait(timeout=60) for one in rounds] == [0, 0]
    finally:
        release.touch()
        for one in rounds:
            one.kill(), one.wait()
    assert calls() == [f"standstill {A} 31"]
