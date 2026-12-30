"""OI-3660: builds without a review verdict give one inbox point. Every id, time and project is invented."""
import fcntl
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)
import build_t0_state as bts
import config_store_db
import operator_queue as oq
import operator_queue_ask as ask
import pr_queue_state
import review_rounds as rr
import review_silence as rs

PID, T0 = "proj", datetime(2026, 1, 5, tzinfo=timezone.utc)


@pytest.fixture
def state(tmp_path):
    (tmp_path / "state" / "review_gates").mkdir(parents=True)
    return tmp_path / "state"


def iso(hours):
    return (T0 + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def builds(state, first, last, **other):
    with (state / "t0_receipts.ndjson").open("a") as out:
        out.writelines(json.dumps({"event_type": "dispatch_governed", "status": "success", "task_class": "01_code_generation",
                                   "dispatch_id": f"d-{n}", "timestamp": iso(n), **other}) + "\n" for n in range(first, last + 1))


def verdict(state, hours, seat="codex_gate", outcome="pass", pr=None, **other):
    rr.append_verdict(rr.ledger_path(state / "review_gates"), rr.RoundLine(
        project_id=PID, pr_number=pr or hours + 1, head_sha=f"head{hours}", seat=seat, reviewer=seat, takeover_from="", verdict=outcome,
        blocking_count=int(outcome == "fail"), report_path="r.md", dispatch_id="r", recorded_at=iso(hours), **other))


def setting(state, name, value, hours=0):
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        event = config_store_db.set_config(conn, PID, name, value, actor="op", approval_id="a")["event_id"]
        conn.execute("UPDATE project_config_audit SET changed_at = ? WHERE event_id = ?", (iso(hours), event))


def look(state, hours=1000):  # (status, builds, the points, the line)
    got = rs.refresh(PID, state, now=T0 + timedelta(hours=hours))
    return got["status"], got["builds"], [(p["state"], p["revisie"]) for p in oq.read_state(PID, state_dir=state)["points"].values()], got["line"]


def test_one_point_per_silence(state):
    for n in range(1, 41):
        builds(state, n, n)
        assert look(state, n)[:3] == (("silent", n, [("open", 1)]) if n >= 20 else ("ok", n, []))
    assert [f"{rs.OFF} '<YYYY-MM-DD> <reason>' --project-id {PID}" in line["kopieerblok"] for line in oq.read_lines(PID, state_dir=state)] == [True]
    verdict(state, 41), builds(state, 42, 61), builds(state, 39, 39)  # nobody looked in between, and a late receipt stands last: 1 closes, 2 opens
    assert look(state, 61)[:3] == ("silent", 20, [("beantwoord", 1), ("open", 2)])


@pytest.mark.parametrize("seat, outcome", [(seat, outcome) for seat in sorted(rr.ledger_seat_gates()) for outcome in ("pass", "fail")])
def test_a_verdict_of_each_seat_closes_the_point_and_the_others_do_not(state, seat, outcome):
    verdict(state, 0, seat, outcome, pr=7), builds(state, 1, 10), builds(state, -2, -2), builds(state, 11, 20)  # one late in the middle
    verdict(state, 21, "ci_gate")
    verdict(state, 22, seat, outcome, pr=7, reanchored_from="head0")
    assert look(state, 23)[:3] == ("silent", 20, [("open", 1)])
    verdict(state, 24, seat, outcome, calibration={"original_verdict": "fail"})
    builds(state, 1, 20, timestamp=None), builds(state, 23, 23)  # damage, and a build that ended before the verdict and stands after it
    assert look(state, 25)[:3] == ("ok", 0, [("beantwoord", 1)])
    assert oq.read_lines(PID, state_dir=state)[-1]["bewijs"] == f"verdict {outcome} of {seat} on PR 25, {iso(24)}"


@pytest.mark.parametrize("name, value, then, status, first, closed", [
    (rs.OFF, "<YYYY-MM-DD> <reason>", "<YYYY-MM-DD> <reason>", "silent", "open", "beantwoord"),  # the copy block, not filled in
    (rs.LIMIT, "50", "50", "ok", "vervallen", "vervallen"), (rs.OFF, "2026-01-09 why", "", "off", "vervallen", "vervallen")])
def test_the_setting_its_reader_and_the_days_off(state, name, value, then, status, first, closed):
    builds(state, 1, 20), look(state, 20), setting(state, name, value, 21)
    assert look(state, 22)[:3] == (status, 20, [(first, 1)])
    setting(state, name, then, 23), builds(state, 21, 70)
    for _ in range(2):  # the reader closes an open point 1, because the setting changed, and leaves point 2 open
        ask.read_asked(PID, state_dir=state, data_root=state.parent)
        assert look(state, 70)[:3] == ("silent", 70, [(closed, 1), ("open", 2)])
    setting(state, rs.OFF, "2026-01-07 reviews run elsewhere", 71)
    assert [look(state, hours)[2][1:] for hours in (71.9999, 72, 90)] == [[("vervallen", 2)], *[[("vervallen", 2), ("open", 3)]] * 2]


@pytest.mark.parametrize("name, value, why", [
    (rs.OFF, "2026-03-01", "no reason"), (rs.OFF, "a reason", "a date that exists"), (rs.OFF, "2026-02-30 why", "a date that exists"),
    (rs.OFF, "2026-01-04 why", "in the past"), *[(rs.LIMIT, value, "1 to 100") for value in ("0", "101", "abc")]])
def test_a_value_that_does_not_count(state, monkeypatch, name, value, why):
    monkeypatch.setenv(rs.LIMIT, "99"), monkeypatch.setenv(rs.OFF, "2026-12-31 why")  # the environment never counts
    setting(state, name, value), builds(state, 1, 20)
    assert (got := look(state, 20))[0] == "silent" and why in got[3] and "limit 20" in got[3]


def test_what_counts_and_a_ledger_without_an_answer(state, monkeypatch):
    assert look(state)[:3] == ("ok", 0, [])
    for other in ({"status": "failed"}, {"status": "blocked"}, {"task_class": "04_review"}, {"project_id": "proj-2"}, {}):
        builds(state, 1, 20 if other else 1, **other)  # none of these is a build, and the first one stands there twice
    builds(state, 1, 19)
    with (state / "t0_receipts.ndjson").open("a") as out:
        out.write('{"event_type": "dispatch_gov\n')
    assert look(state)[:3] == ("unmeasured", 19, [])
    builds(state, 20, 20)
    assert look(state)[:3] == ("silent", 20, [("open", 1)])
    monkeypatch.setattr(rs, "_BLOCK", 100), monkeypatch.setattr(rs, "_MOST_BYTES", 500)  # three receipts
    verdict(state, 1001), verdict(state, 1005), builds(state, 1002, 1003), builds(state, 2, 2)  # a verdict of the future proves nothing
    assert "unmeasured, at least" in look(state)[3] and "2 in the round ledger" in look(state)[3]
    assert [look(state, hours)[:2] for hours in (1002, 1006)] == [("unmeasured", 2), ("ok", 0)]  # the receipt read last decides
    (state / "runtime_coordination.db").write_text("no database, so nobody knows whether the signal is off")
    assert "the settings cannot be read" in look(state)[3]
    (state / "runtime_coordination.db").unlink(), (state / "review_gates" / rr.LEDGER_NAME).unlink(), (state / "review_gates" / rr.LEDGER_NAME).mkdir()
    assert look(state)[:3] == ("unmeasured", None, [("beantwoord", 1)])


@pytest.mark.parametrize("text", [b"", b"ab\ncde", b"ab\ncdef", b"ab\ncd\nf\n", b"ab\n\ncdefghij\nk\n"])  # a block is 7 bytes
def test_lines_back_is_the_file_in_reverse(tmp_path, monkeypatch, text):
    monkeypatch.setattr(rs, "_BLOCK", 7), (tmp_path / "f").write_bytes(text)
    assert list(rs._lines_back(tmp_path / "f")) == text.split(b"\n")[::-1]


def test_the_state_builder(state, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", PID)
    monkeypatch.setattr(pr_queue_state, "_get_open_prs", lambda root: ([], None)), monkeypatch.setattr(
        pr_queue_state, "_get_merged_today", lambda root: ([], None, False))
    builds(state, 1, 20)
    docs = [bts.build_t0_state(state, state.parent / "dispatches") for _ in range(2)]
    assert [doc["operator_inbox"]["open_total"] for doc in docs] == [1, 1] and len(oq.read_lines(PID, state_dir=state)) == 1
    assert bts._build_t0_index(docs[1])["review_silence"] == {"status": "silent", "line": "reviews: 20 builds and never a verdict, limit 20"}
    monkeypatch.setattr(rs, "measure", lambda *a, **kw: 1 / 0)
    assert bts._build_t0_index(bts.build_t0_state(state, state.parent / "dispatches"))["review_silence"]["status"] == "unmeasured"


@pytest.mark.parametrize("points, then", [(0, "open"), (1, "beantwoord"), (3, "beantwoord")])
def test_a_held_inbox_lock_stops_nothing_and_takes_one_budget(state, points, then):
    builds(state, 1, 20)
    if points:
        look(state, 20), verdict(state, 21)
    for revision in range(2, points + 1):  # more open points of the same source
        oq.open_point(PID, bron=rs.BRON, ref=rs.REF, revisie=revision, vraag="q", sluit_bij="x", opened_by=rs.OPENED_BY, asked_at=iso(20), state_dir=state)
    ledger = state / oq.LEDGER_FILENAME
    before = ledger.read_bytes() if ledger.exists() else b""
    with (state / oq.LOCK_FILENAME).open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        # a daemon thread: without the deadline the call never comes back, and the test still ends
        got = []
        call = threading.Thread(target=lambda: got.append(look(state, 22)), daemon=True)
        call.start()
        call.join(5)
        assert got, "refresh still waits for the lock"
        assert "the inbox is not up to date (TimeoutError)" in got[0][3]
        assert (ledger.read_bytes() if ledger.exists() else b"") == before
    assert [point[0] for point in look(state, 22)[2]] == [then] * max(points, 1)
