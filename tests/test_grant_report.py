"""ADR-116 SG-3: ``vnx grant report``, with invented content in tmp_path and the real ledger and inbox."""
# ruff: noqa: F811  a fixture that is imported and then asked for
import json
import os
import sqlite3
from datetime import datetime, timedelta

import pytest
import dispatch_start
from test_grant_cli import DAY, NOW, PID, SWITCH, box, cli, gc, oq, sg  # noqa: F401

EARLY, LATE = "2026-12-01T00:00:00+00:00", "2026-12-24T00:00:00+00:00"


@pytest.fixture
def rep(cli, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cli.box.clock

    monkeypatch.setattr(gc, "datetime", Clock)

    def report(since=EARLY, *flags):
        cli.box.clock = NOW + 2 * DAY
        before = cli.bytes()
        got = cli("report", "--since", since, *flags)
        assert cli.bytes() == before  # a report writes nothing
        return got

    cli.report = report
    return cli


def older_point(cli):
    cli.box.clock = NOW - DAY
    oq.open_point(PID, bron=2, ref="grant:" + "a" * 64, vraag="x?", sluit_bij="x", opened_by="T0")


def foreign(cli, mp):
    real, ino = os.fstat, cli.box.ledger.stat().st_ino

    def fstat(fd):
        info = real(fd)
        return os.stat_result((*info[:4], info.st_uid + 1, *info[5:10])) if info.st_ino == ino else info

    mp.setattr(os, "fstat", fstat)


def off(cli, mp):
    with sqlite3.connect(cli.box.state / "runtime_coordination.db") as conn:
        conn.execute("UPDATE project_config SET config_value = '0' WHERE config_key = ?", (SWITCH,))


def half(cli):
    with cli.box.ledger.open("ab") as handle:
        handle.write(b'{"event":')


ZERO, THREE, NOT = "used 0 times", "used 3 times", "not readable: ledger_unreadable"


@pytest.mark.parametrize("steps, change, since, code, last, still_open", [
    ("", None, EARLY, 0, ZERO, 0),
    ("pa", lambda cli, mp: cli.box.ledger.unlink(), EARLY, 5, NOT, 0),
    ("pa", lambda cli, mp: cli.box.ledger.unlink(), LATE, 5, NOT, 0),
    ("pa", lambda cli, mp: (cli.box.ledger.unlink(), cli.box.inbox.write_bytes(b"{\n")), EARLY, 5, NOT, 0),
    ("pa", lambda cli, mp: cli.box.inbox.write_bytes(b"{\n"), EARLY, 5, NOT, 0),
    ("paswgu", lambda cli, mp: half(cli), EARLY, 5, NOT, 0),
    ("paswgu", foreign, EARLY, 5, NOT, 0),
    ("pa", None, EARLY, 0, ZERO, 0),
    ("pa", lambda cli, mp: older_point(cli), EARLY, 5, NOT, 0),
    ("pa", lambda cli, mp: older_point(cli), LATE, 0, ZERO, 0),
    ("paswgu", None, EARLY, 0, THREE, 3),
    ("paswgu", None, LATE, 0, ZERO, 3),
    ("paswgur", None, EARLY, 0, THREE, 3),
    ("paswgu", off, EARLY, 0, THREE, 3),
])
def test_the_answers(rep, monkeypatch, steps, change, since, code, last, still_open):
    rep.go(steps)
    if change:
        change(rep, monkeypatch)
    got, out, err = rep.report(since)
    lines = out.splitlines()
    assert (got, err) == (code, "") and lines[-1].startswith(last), out
    assert sum(line.startswith("open claim ") for line in lines) == still_open
    assert str(rep.box.base) not in out and all(line.isprintable() for line in lines)
    assert ("standing grants are off" in out) == (not sg.enabled(PID, rep.box.state))


def test_the_date_counts_from_its_first_second_and_a_use_has_every_field(rep):
    box = rep.go("paswgu")
    sg.record_result(box.state, PID, box.gid, 1, outcome="done", reason=None, exit_code=0, duration_ms=1,
                     reference=f"standing_grants_output/{box.gid}-1.txt", written_by="run", now=box.clock)
    claims = [one.ts for one in sg.read_fold(box.state, PID).executions.values()]
    after = (sg.am._parse_ts(max(claims)) + timedelta(seconds=1)).isoformat()
    assert rep.report(min(claims))[1].splitlines()[-1] == THREE and rep.report(after)[1].splitlines()[-1] == ZERO
    first = f"{claims[0]} operating/t0 read_only_measurement m-1 {box.gid}#1 done standing_grants_output/{box.gid}-1.txt"
    lines = rep.report()[1].splitlines()
    assert lines[0] == first and [line.split()[-3] for line in lines[1:3]] == [f"{box.gid}#2", f"{box.gid}#3"]
    got, out, err = rep.report(EARLY, "--json")
    data = json.loads(out)
    assert data == gc.report(box.state, PID, since=gc._since(EARLY), now=box.clock) and (got, err) == (0, "")
    assert (data["answer"], data["reason"], len(data["uses"]), len(data["open"])) == ("used", None, 3, 2)


def cannot(pid):
    raise OSError("no probe")


@pytest.mark.parametrize("probe, state", [
    (None, "open"),
    (lambda pid: ("dead", None), "unknown"),
    (lambda pid: ("alive", "Fri Jan 01 00:00:00 2100"), "unknown"),  # the pid was used again
    (cannot, "open"),  # ADR-116, decision 3: only a process that is positively gone is unknown
])
def test_an_open_claim_of_before_the_date_is_shown(rep, monkeypatch, probe, state):
    rep.go("paswgu")
    if probe:
        monkeypatch.setattr(dispatch_start, "probe_process_started_at", probe)
    lines = rep.report(LATE)[1].splitlines()
    assert lines[-1] == ZERO and [line.split()[-2] for line in lines if line.startswith("open claim ")] == [state] * 3


@pytest.mark.parametrize("since", ["2026-12-23T00:00:00", "yesterday", "20261223", "2027-12-01"])
def test_a_wrong_date_is_not_zero_uses(rep, since):
    got, out, err = rep.report(since)
    assert (got, out, err.split()[0]) == (2, "", "input_invalid")


def test_a_date_is_the_start_of_that_day_here_and_the_function_never_raises(rep):
    assert gc._since("2026-12-23") == datetime(2026, 12, 23).astimezone()
    assert gc._since("2026-12-23T00:00:00Z") == gc._since("2026-12-23T01:00:00+01:00")
    assert rep.report("2026-12-23")[0] == 0
    for since in (NOW + DAY, datetime(2026, 12, 23)):  # later than now; without a zone
        answer = gc.report(rep.box.state, PID, since=since, now=NOW)
        assert answer["answer"] == "not_readable" and answer["reason"]
