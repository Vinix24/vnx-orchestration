"""``vnx action proof-check`` (ADR-123 decision 13): one line per day. The home, ids and numbers are invented."""
import contextlib
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_action_cli import INPUT, MAX, action_cli, call, home, ledger, no  # noqa: F401
from test_action_ledger import ID, P
from test_action_list import made
from test_action_point_cli import points

import config_store_db as store

DAY, NOW = "2027-01-14", datetime(2027, 1, 15, 6, tzinfo=timezone.utc)
CHECK = {"day": DAY, "ran": True, "items_in": 3, "items_offered": 2, "items_incomplete": 0, "items_no_action": 1}
GOOD, SWITCH = json.dumps(CHECK).encode(), "VNX_BUSINESS"
EARLY, BEFORE, START, AFTER = "2027-01-02T09:00:00.000Z", "2027-01-13T23:59:59.000Z", f"{DAY}T00:00:00.000Z", f"{DAY}T00:00:01.000Z"
NOON, LAST, END = f"{DAY}T12:00:00.000Z", f"{DAY}T23:59:59.999Z", "2027-01-15T00:00:00.000Z"
ROWS, VALUE = "UPDATE project_config_audit SET ", "UPDATE project_config SET "


@pytest.fixture
def check(home, call, monkeypatch):  # noqa: F811
    def run(stdin=GOOD, now=NOW, **change):
        monkeypatch.setattr(action_cli, "datetime", SimpleNamespace(now=lambda _zone: now))
        stdin = json.dumps({**CHECK, **change}).encode() if change else stdin
        return call("proof-check", "--project", P, "--json", stdin=stdin)
    return run


def done(box="on", repeated=False, day=DAY):
    return 0, {"day": day, "box": box, "repeated": repeated}


def switched(home, *rows, then=()):  # noqa: F811
    """The switch through the real writer, each change (None: unset) at its own time; then what damages the store."""
    db = ledger(home).with_name("runtime_coordination.db")
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript("DELETE FROM project_config; DELETE FROM project_config_audit")
        for when, value in rows:
            who = {"actor": "op", "approval_id": "B-1"}
            store.unset_config(conn, P, SWITCH, **who) if value is None else store.set_config(conn, P, SWITCH, value, **who)
            conn.execute(ROWS + "changed_at = ? WHERE id = (SELECT max(id) FROM project_config_audit)", (when,))
        for sql in then:
            conn.execute(sql)
        conn.commit()
    return db


def written(home):  # noqa: F811
    return [json.loads(line) for line in ledger(home).read_bytes().splitlines()] if ledger(home).exists() else []


def test_the_line_and_the_same_check_again_also_after_the_box_changed(home, check):
    switched(home, (EARLY, "on"))
    assert check() == done()
    line, = written(home)
    assert line == {"proposal_id": None, "event": "day_checked", "revision_of": None, "seq": 1, "project_id": P,
                    "schema": "action_proposal/2", "ts": "2027-01-15T06:00:00Z", **CHECK, "box": "on"}
    switched(home, (EARLY, "off"))
    assert check() == done(repeated=True)
    for other in ({"ran": False}, {"items_in": 4}, {"items_offered": 1}, {"items_incomplete": 1}, {"items_no_action": 0}):
        assert check(**other) == no("already_checked")
    assert written(home) == [line]
    assert check(now=NOW + timedelta(days=1), day="2027-01-15") == done("not_on", day="2027-01-15")
    assert [one["day"] for one in written(home)] == [DAY, "2027-01-15"]


COUNTS = [None, True, 1.0, "1", -1, 2**53, [1]]
WRONG = {"day": [None, "", 20270114, "2027-02-30", "2027-1-14", DAY + "\n", DAY + "T00:00:00Z"],
         "ran": [None, 1, 0, "true"], "items_in": COUNTS, "items_offered": [*COUNTS, 4], "items_incomplete": [*COUNTS, 4],
         "items_no_action": [*COUNTS, 4]}


@pytest.mark.parametrize("name", WRONG)
def test_a_field_that_is_missing_or_wrong(home, check, name):
    assert check(json.dumps({key: value for key, value in CHECK.items() if key != name}).encode()) == no(INPUT, field=name)
    for value in WRONG[name]:
        assert check(**{name: value}) == no(INPUT, field=name), value
    assert check(extra=1) == no(INPUT) and not ledger(home).exists()


@pytest.mark.parametrize("stdin", [
    b"", b"[]", b"3", b"{", GOOD[:-1] + b',"ran":true}', GOOD.replace(b"3", b"NaN"), GOOD.replace(b"3", b"-Infinity"),
    GOOD.replace(b"3", b"9" * 5000), GOOD.replace(b"3", b"[" * 99_999), GOOD.replace(b"day", b"\xff"), GOOD.ljust(MAX + 1),
    None, SimpleNamespace(isatty=lambda: True, buffer=io.BytesIO(GOOD))], ids=range(13))
def test_stdin_that_is_not_one_strict_object(home, check, stdin):
    assert check(stdin) == no(INPUT, field="stdin") and not ledger(home).exists()


@pytest.mark.parametrize("now, day", [
    (datetime(2027, 1, 14, 23, 59, 59, tzinfo=timezone.utc), "2027-01-13"),
    (datetime(2027, 1, 15, 0, 0, 1, tzinfo=timezone.utc), DAY),
    (datetime(2027, 1, 15, 1, 30, tzinfo=timezone(timedelta(hours=2))), "2027-01-13"),  # 23:30 UTC, the day before
    (datetime(2027, 1, 14, 20, tzinfo=timezone(timedelta(hours=-5))), DAY)])  # 01:00 UTC, the day after
def test_only_yesterday_in_utc_is_open(home, check, now, day):
    open_day = datetime.fromisoformat(day)
    for off in (-1, 1, 2):
        assert check(now=now, day=f"{open_day + timedelta(days=off):%Y-%m-%d}") == no("day_not_open")
    assert not ledger(home).exists() and check(now=now, day=day) == done("unknown", day=day)


def test_a_damaged_and_a_newer_ledger_write_nothing(home, check):
    assert check()[0] == 0
    newer = ledger(home).read_bytes().replace(b"action_proposal/2", b"action_proposal/3")
    for data, code in ((b"x\n", "ledger_damaged"), (newer, "ledger_newer")):
        ledger(home).write_bytes(data)
        assert check() == no(code, 78) and ledger(home).read_bytes() == data


@pytest.mark.parametrize("box, rows, then", [
    ("on", [(BEFORE, "on")], ()), ("on", [(START, "on")], ()), ("on", [(BEFORE, "on"), (END, "off")], ()),
    ("on", [(BEFORE, "on"), (NOON, "on")], ()), ("on", [(EARLY, "on"), (EARLY, None), (BEFORE, "on")], ()),
    ("not_on", [], ()), ("not_on", [(AFTER, "on")], ()), ("not_on", [(END, "on")], ()),
    ("not_on", [(BEFORE, "on"), (START, "off")], ()), ("not_on", [(BEFORE, "on"), (LAST, "off")], ()),
    ("not_on", [(BEFORE, "on"), (AFTER, "off"), (NOON, "on")], ()), ("not_on", [(BEFORE, "on"), (NOON, None)], ()),
    ("not_on", [(EARLY, "on"), (BEFORE, None)], ()), ("not_on", [(BEFORE, "trial")], ()), ("not_on", [(BEFORE, "shadow")], ()),
    *(("not_on", [(BEFORE, "on")], [change + f"approval_id = {none}" for change in (ROWS, VALUE)]) for none in ("NULL", "' '")),
    ("not_on", [(BEFORE, "on")], [change + "project_id = 'proj-ab'" for change in (ROWS, VALUE)]),  # of another project
    ("unknown", [(BEFORE, "on")], ["DELETE FROM project_config_audit"]),
    ("unknown", [(BEFORE, "on")], ["DELETE FROM project_config"]),
    ("unknown", [(BEFORE, "on")], [VALUE + "config_value = 'off'"]), ("unknown", [(BEFORE, "on")], [VALUE + "approval_id = NULL"]),
    *(("unknown", [(when, "on")], [ROWS + "old_value = 'on'"]) for when in (AFTER, END)),
    ("unknown", [(BEFORE, "on"), (AFTER, "off"), (NOON, "on")], ["DELETE FROM project_config_audit WHERE new_value = 'off'"]),
    *(("unknown", [(BEFORE, "on")], [ROWS + f"changed_at = {when}"]) for when in ("''", "'soon'", "5", f"'{DAY}'")),
    ("unknown", [(NOON, "on"), (BEFORE, "on")], ()), ("unknown", [(BEFORE, "on")], [ROWS + "operation = 'other'"]),
    ("unknown", [(BEFORE, "on")], ["ALTER TABLE project_config_audit DROP COLUMN operation"]),
    *(("unknown", [(BEFORE, "on")], [f"DROP TABLE {name}"]) for name in ("project_config", "project_config_audit"))])
def test_the_box_of_the_whole_day_and_the_store_is_not_changed(home, check, box, rows, then):
    db = switched(home, *rows, then=then)
    before = db.read_bytes()
    assert check() == done(box) and written(home)[0]["box"] == box
    assert db.read_bytes() == before


@pytest.mark.parametrize("data", [None, b"", b"no database" * 99], ids=["absent", "empty", "damaged"])
def test_a_store_that_cannot_be_read_is_unknown_and_the_line_is_written(home, check, data):
    db = ledger(home).with_name("runtime_coordination.db")
    db.unlink() if data is None else db.write_bytes(data)
    assert check() == done("unknown") and written(home)[0]["box"] == "unknown"
    assert db.exists() is (data is not None) and (data is None or db.read_bytes() == data)


def test_the_missing_points_are_opened_as_after_every_command_that_writes(home, check):
    ledger(home).write_bytes(made("offer", expires_at=None))
    assert check()[0] == 0 and points(home) == [(f"action:{ID}", "open")]


def test_a_time_without_a_zone_is_an_error(home, check):
    assert check(now=NOW.replace(tzinfo=None)) == (1, {"code": "internal_error", "detail": "ValueError"})
    assert not ledger(home).exists()
