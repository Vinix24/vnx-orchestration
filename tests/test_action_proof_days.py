"""The days of a process and the run of good days (ADR-123 decisions 12 to 14). The home, ids and numbers are invented."""
import fcntl
import json
from datetime import datetime, timezone

import pytest
from test_action_cli import home, ledger  # noqa: F401  a fixture
from test_action_ledger import P, al, hurt, raw
from test_action_ledger_schema2 import step
from test_action_probe_ledger import FAILED, PARTIAL, PASSED
from test_action_proof_report import put
from test_action_repair import r

import action_ledger_write as w
import action_proof as ap

GOOD = {"ran": True, "box": "on", "items_in": 1, "items_offered": 1, "items_incomplete": 0, "items_no_action": 0}
QUIET, OK, D = {"items_in": 0, "items_offered": 0}, ("counted", []), "2027-01-{:02}".format


@pytest.fixture
def box(home):  # noqa: F811
    assert "items_no_action" in al.DAY_CHECKED, "no day is judged yet"  # without it each test fails here
    return ledger(home)


def at(n, *clock):
    return datetime(2027, 1, n, *(clock or (6,)), tzinfo=timezone.utc)


def check(box, /, *days, **last):
    for n in days:
        put(box, at(n + 1), ("day", 1, {"day": D(n), **GOOD, **last}))


def report(box, first, last, now=at(20)):
    return ap.report(P, state_dir=box.parent, first=D(first), last=D(last), now=now)


def days(box, first, last, now=at(20)):
    return {int(one["day"][-2:]): (one["state"], one["reasons"]) for one in report(box, first, last, now)["days"]}


def mend(path, when, basis="damaged"):
    r.repair(path, P, basis=basis, expected=r.plan(path, P, basis=basis, now=when).unknown, now=when)


def probed(box, *rows):  # runs of the probe: a line, and the moment that it started and ended
    path = box.with_name("action_probe.ndjson")
    path.write_bytes(b"".join(raw({**line, "seq": seq, "day": f"{when:%Y-%m-%d}", **dict.fromkeys(
        ("ts", "started_at"), f"{when:%Y-%m-%dT%H:%M:%SZ}")}) for seq, (line, when) in enumerate(rows, 1)))
    return path


@pytest.mark.parametrize("last, state, reasons", [
    ({}, "counted", []), (QUIET, "quiet", []), ({"items_offered": 0, "items_no_action": 1}, "counted", []), (None, "broken",
    ["check_missing"]), ({"box": "not_on"}, "broken", ["box_off"]), ({"box": "unknown"}, "broken", ["box_unknown"]),
    ({"items_in": 2, "items_incomplete": 1}, "broken", ["check_failed"]), ({"items_offered": 0}, "broken", ["items_unexplained"]),
    ({"items_no_action": 1}, "broken", ["items_unexplained"]), ({"ran": False}, "broken", ["process_not_run"]),
    ({"ran": False, **QUIET}, "broken", ["process_not_run"]),
    ({"box": "not_on", "items_incomplete": 1}, "broken", ["box_off", "check_failed", "items_unexplained"]),
    ({"ran": False, "items_in": 2}, "broken", ["items_unexplained", "process_not_run"])], ids=str)
def test_the_check_of_a_day_alone_and_all_its_reasons(box, last, state, reasons):
    check(box, 3), last is None or check(box, 4, **last), check(box, 5)
    assert days(box, 3, 5) == {3: OK, 4: (state, reasons), 5: OK}
    one, = report(box, 4, 4)["days"]
    assert (one["check"], one["probe"], one["accepted"]) == (None if last is None else {**GOOD, **last}, "none", None)


def test_a_chain_that_ended_without_an_answer_breaks_only_the_day_that_it_started(box):
    put(box, at(3), ("offer", 1, {"expires_at": None}), ("reject", 1, {"follow_up": "revise"})), check(box, 3, 4, 5)
    box.write_bytes(box.read_bytes() + hurt(step(6, "offer", 2, of=1)))  # its successor was lost on day 6
    mend(box, at(6, 8)), check(box, 6, 7)
    want = {3: OK, 4: OK, 5: OK, 6: ("broken", ["ledger_unreadable"]), 7: OK}
    assert days(box, 3, 7) == want  # the chain is ``unknown``, so it has not ended
    put(box, at(9), ("hand", 2, {}))
    assert days(box, 3, 7) == {**want, 3: ("broken", ["answer_missing"])}


def test_the_stretch_of_a_damaged_ledger_of_the_box(box):
    check(box, 3), box.write_bytes(box.read_bytes() + b"x\n")  # the line of the check is the last good one, on day 4
    with pytest.raises(w.ActionRefused, match="^ledger_damaged$"):
        report(box, 3, 3)
    mend(box, at(6)), check(box, 6, 7)
    lost = ("broken", ["ledger_unreadable", "check_missing"])
    assert days(box, 3, 7) == {3: OK, 4: lost, 5: lost, 6: ("broken", ["ledger_unreadable"]), 7: OK}


@pytest.mark.parametrize("basis, good, repaired", [
    ("damaged", at(4, 0), at(6, 23, 59, 59)), ("restored", at(4, 0), at(6, 23, 59, 59)), ("clock", at(6, 23, 59, 59), at(4, 0))])
def test_the_stretch_of_the_probe_to_the_second(box, basis, good, repaired):
    check(box, *range(2, 10))
    path, bad = probed(box, (PASSED, good)), ("broken", ["probe_unreadable"])
    assert days(box, 2, 9) == dict.fromkeys(range(2, 10), OK)
    if basis == "damaged":
        path.write_bytes(path.read_bytes() + b"x\n")
        assert days(box, 2, 9) == {n: bad if n >= 4 else OK for n in range(2, 10)}  # damaged now: it has no end
    mend(path, repaired, basis)
    assert days(box, 2, 9) == {n: bad if 4 <= n <= 6 else OK for n in range(2, 10)}


def test_a_probe_that_cannot_be_opened_breaks_every_day_and_a_held_one_gives_no_report(box, monkeypatch):
    check(box, 3, 4), monkeypatch.setattr(w, "LOCK_WAIT_S", 0)
    path = probed(box, (PASSED, at(3)))
    with open(f"{path}.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(w.ActionRefused, match="^lock_timeout$"):
            report(box, 3, 4)
    path.unlink(), path.mkdir()
    assert days(box, 3, 4) == dict.fromkeys((3, 4), ("broken", ["probe_unreadable"]))


def test_the_result_of_the_probe_is_shown_and_breaks_no_day(box):
    check(box, *range(3, 8))
    probed(box, (PASSED, at(3)), (PARTIAL, at(4)), (PARTIAL, at(5)), (PASSED, at(5)), (FAILED, at(6)), (PASSED, at(6)))
    got = report(box, 3, 7)
    assert [one["probe"] for one in got["days"]] == ["passed", "partial", "passed", "failed", "none"]
    assert {one["state"] for one in got["days"]} == {"counted"} and json.dumps(got) == json.dumps(report(box, 3, 7))


def test_yesterday_and_today_around_midnight(box):
    check(box, 2)
    before, after, missing = at(5, 23, 59, 59), at(6, 0, 0, 1), ("broken", ["check_missing"])
    assert days(box, 1, 5, before) == {1: missing, 2: OK, 3: missing, 4: ("pending", []), 5: ("pending", [])}
    assert days(box, 4, 6, after) == {4: missing, 5: ("pending", []), 6: ("pending", [])}
    check(box, 4)
    assert days(box, 4, 5, before) == {4: OK, 5: ("pending", [])}


def test_the_run_with_a_quiet_a_broken_and_an_accepted_day_for_every_period(box):
    def run(now=at(18)):
        found = [report(box, first, last, now)["run"] for first, last in ((1, 17), (12, 13), (17, 17))]
        assert found == found[:1] * 3
        return tuple(found[0].values())
    assert run() == (0, 0, 0, None, None)
    check(box, *range(2, 5)), check(box, 5, **QUIET), check(box, *range(6, 17))
    assert list(report(box, 1, 1)["run"]) == ["counted", "quiet", "accepted", "first", "last"]
    assert run() == run(at(17)) == (14, 1, 0, D(2), D(16))  # day 1 has no check, and day 17 can still get one
    assert run(at(19)) == (0, 0, 0, None, None)
    check(box, 17, box="not_on"), check(box, 18)
    assert run(at(19)) == (1, 0, 0, D(18), D(18))
    put(box, at(19, 7), ("accept", 1, {"day": D(17)}))
    assert run(at(19, 8)) == (15, 1, 1, D(2), D(18))
    one, = report(box, 17, 17)["days"]
    assert (one["state"], one["reasons"], one["accepted"]) == ("broken", ["box_off"], {"ts": "2027-01-19T07:00:00Z", "text": "seen"})


def test_a_line_from_before_items_no_action_stays_readable_and_its_day_is_broken(box):
    check(box, 3), box.write_bytes(old := box.read_bytes().replace(b',"items_no_action":0', b""))
    one, = report(box, 3, 3)["days"]
    assert (one["state"], one["reasons"]) == ("broken", ["items_unexplained"]) and one["check"]["items_no_action"] is None
    with pytest.raises(w.ActionRefused, match="^already_checked$"):
        ap.check({"day": D(3), **{k: v for k, v in GOOD.items() if k != "box"}}, project_id=P, state_dir=box.parent, now=at(4))
    check(box, 4)
    assert box.read_bytes().startswith(old) and days(box, 4, 4) == {4: OK}
