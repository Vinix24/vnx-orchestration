"""OI-3664 part 2: the state, doctor and one inbox point say when a claude login ends. The CLI is a stand-in script."""
from __future__ import annotations

import fcntl
import json
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT / "scripts" / "lib"))

import build_t0_state  # noqa: E402
import config_store_db  # noqa: E402
import login_notice  # noqa: E402
import operator_queue as oq  # noqa: E402
from vnx_cli.commands import doctor  # noqa: E402

from test_claude_login import _NOW, _PRIVATE, _answer, _iso, cli  # noqa: E402,F401

_WEEK = timedelta(days=7)
_WINDOW = timedelta(days=3)


@pytest.fixture
def folders(cli, tmp_path, monkeypatch):
    """A temp home with the default folder and a declared second one."""
    home = (tmp_path / "home").resolve()
    default, second = home / ".claude", home / ".claude-second"
    default.mkdir(parents=True)
    second.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VNX_ACCOUNT_DIRS", json.dumps([{"map": "~/.claude-second", "slot": "sm"}]))
    # Wide, so a slow machine cannot turn an answer into a timeout.
    monkeypatch.setattr(login_notice, "_TIMEOUT_SECONDS", 60)
    return NS(home=home, default=default, second=second)


def _install(cli, folders, first: str, second: str):
    cli.install(first, per_folder={"": first, str(folders.second): second})


def _dated(ends: datetime, logged_in=True) -> str:
    return _answer(logged_in, _iso(ends))


def _measure(**other):
    return login_notice.measure(now=_NOW, **other)


def _states(got):
    return [entry["state"] for entry in got["logins"]]


def test_each_folder_is_asked_with_its_own_variable(cli, folders):
    _install(cli, folders, _dated(_NOW + timedelta(days=100)), _dated(_NOW + timedelta(days=200)))
    got = _measure()
    assert [call["env"].get("CLAUDE_CONFIG_DIR") for call in cli.calls()] == [None, str(folders.second)]
    assert [(e["folder"], e["last_date"]) for e in got["logins"]] == [
        ("~/.claude", (_NOW + timedelta(days=100)).isoformat()),
        ("~/.claude-second", (_NOW + timedelta(days=200)).isoformat())]
    assert got["logins"][0]["first_date"] == (_NOW + timedelta(days=97)).isoformat()
    assert (got["status"], got["renew"], got["line"]) == ("good", None, "logins: every claude login is good")


def test_the_folder_of_this_process_is_asked_and_the_default_still_without_it(cli, folders, monkeypatch):
    own = folders.home / "own"
    own.mkdir()
    spelled = f"{own}/"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", spelled)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "invented")
    cli.install(_answer())
    assert _states(_measure()) == ["good"] * 3
    asked = [call["env"].get("CLAUDE_CONFIG_DIR") for call in cli.calls()]
    assert asked == [None, spelled, str(folders.second)]
    assert not any("ANTHROPIC_API_KEY" in call["env"] for call in cli.calls())


@pytest.mark.parametrize("days", [0, 7])
@pytest.mark.parametrize("before,state", [(timedelta(seconds=1), "good"), (timedelta(0), "ending")])
def test_the_border_of_ending(cli, folders, days, before, state):
    ends = _NOW + _WINDOW + timedelta(days=days) + before
    _install(cli, folders, _dated(ends), _answer())
    assert _states(_measure(days=days))[0] == state


@pytest.mark.parametrize("offset,state", [
    (timedelta(seconds=1), "ending"), (timedelta(0), "ended"), (timedelta(seconds=-1), "ended")])
@pytest.mark.parametrize("logged_in", [True, False])
def test_the_border_of_ended(cli, folders, offset, state, logged_in):
    _install(cli, folders, _dated(_NOW + offset, logged_in), _answer())
    expected = "unseen" if not logged_in and state == "ending" else state
    assert _states(_measure())[0] == expected


def test_the_default_days_are_a_week(cli, folders):
    _install(cli, folders, _dated(_NOW + _WINDOW + _WEEK), _answer())
    assert login_notice.DEFAULT_DAYS == 7 and _measure()["status"] == "ending"


@pytest.mark.parametrize("answer,code,why", [
    (_answer(False), 1, "signed out from here"),
    (_answer(False, "not a date"), 1, "signed out from here"),
    ("not json", 0, "no answer"),
    ("", 2, "no answer"),
    (_answer(ends_at="soon"), 0, "no answer"),
])
def test_an_answer_that_says_nothing_is_unseen_never_ended(cli, folders, answer, code, why):
    cli.install(answer, code=code)
    got = _measure()
    assert got["status"] == "unseen" and got["renew"] is None
    assert [(e["state"], e["why"], e["last_date"]) for e in got["logins"]] == [("unseen", why, None)] * 2
    assert f"~/.claude is not seen ({why})" in got["line"]


def test_a_timeout_is_unseen(cli, folders, monkeypatch):
    monkeypatch.setattr(login_notice, "_TIMEOUT_SECONDS", 0.2)
    cli.install(_answer(), sleep=30)
    got = _measure()
    assert got["status"] == "unseen" and [e["why"] for e in got["logins"]] == ["no answer"] * 2


def test_no_binary_is_unseen(cli, folders, monkeypatch):
    monkeypatch.setenv("PATH", str(cli.bin))
    got = _measure()
    assert got["status"] == "unseen" and [e["why"] for e in got["logins"]] == ["no binary"] * 2


_PAIR = {
    "ended": _dated(_NOW - timedelta(days=1)),
    "ending": _dated(_NOW + timedelta(days=4)),
    "good": _dated(_NOW + timedelta(days=100)),
    "unseen": _answer(False),
}


@pytest.mark.parametrize("first", list(_PAIR))
@pytest.mark.parametrize("second", list(_PAIR))
def test_every_pair_of_states(cli, folders, first, second):
    _install(cli, folders, _PAIR[first], _PAIR[second])
    got = _measure()
    order = ["ended", "ending", "unseen", "good"]
    assert _states(got) == [first, second]
    assert got["status"] == next(state for state in order if state in (first, second))
    for name, state in (("~/.claude ", first), ("~/.claude-second ", second)):
        assert (name in got["line"]) == (state != "good")


@pytest.mark.parametrize("first,second,renews_second", [
    ("ending", "ended", True), ("ended", "ending", False), ("good", "ending", True), ("ending", "unseen", False)])
def test_the_command_is_for_the_login_that_ends_first(cli, folders, first, second, renews_second):
    _install(cli, folders, _PAIR[first], _PAIR[second])
    got = _measure()
    expected = f"CLAUDE_CONFIG_DIR={folders.second} claude auth login" if renews_second else "claude auth login"
    assert got["renew"] == expected and got["line"].endswith(f", log in again with: {expected}")


def test_the_line_for_an_ending_login(cli, folders):
    _install(cli, folders, _dated(datetime(2030, 5, 7, tzinfo=timezone.utc)), _answer())
    assert _measure()["line"] == (
        "logins: ~/.claude ends between 2030-05-04 and 2030-05-07, log in again with: claude auth login")


def test_a_folder_that_is_not_there_is_not_asked_and_not_made(cli, folders):
    folders.default.rmdir()
    folders.second.rmdir()
    cli.install(_answer())
    got = _measure()
    assert [e["why"] for e in got["logins"]] == ["no such folder"] * 2
    assert cli.calls() == [] and not folders.default.exists() and not folders.second.exists()


def test_the_settings_file_alone_makes_the_default_folder_asked(cli, folders):
    folders.default.rmdir()
    (folders.home / ".claude.json").write_text("{}", encoding="utf-8")
    cli.install(_answer())
    assert _states(_measure()) == ["good", "good"] and not folders.default.exists()


def test_unreadable_account_folders_are_unseen_for_the_whole(cli, folders, monkeypatch):
    monkeypatch.setenv("VNX_ACCOUNT_DIRS", "not json")
    got = _measure()
    assert (got["status"], got["logins"], got["renew"]) == ("unseen", [], None)
    assert "account folders cannot be read: ValueError" in got["line"] and cli.calls() == []


def _build(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    (data / "dispatches").mkdir()
    monkeypatch.setenv("VNX_DATA_DIR", str(data))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_STATE_DIR", str(data / "state"))
    state = build_t0_state.build_t0_state(data / "state", data / "dispatches")
    return state, build_t0_state._build_t0_index(state)


def test_the_state_and_the_index_hold_it(cli, folders, tmp_path, monkeypatch):
    cli.install(_dated(datetime.now(timezone.utc) + timedelta(days=4)))
    state, index = _build(tmp_path, monkeypatch)
    assert state["logins"]["status"] == "ending"
    assert index["logins"] == {"status": "ending", "line": state["logins"]["line"]}


def test_a_measurement_that_raises_does_not_fail_the_build(tmp_path, monkeypatch):
    monkeypatch.setattr(login_notice, "measure", lambda **kw: 1 / 0)
    state, index = _build(tmp_path, monkeypatch)
    assert state["logins"]["status"] == "unseen"
    assert index["logins"]["line"] == "logins: not measured (ZeroDivisionError)"


@pytest.mark.parametrize("offset,status", [(timedelta(days=100), "PASS"), (timedelta(days=4), "WARN"),
                                           (timedelta(days=-1), "WARN")])
def test_doctor_on_the_dates(cli, folders, offset, status):
    cli.install(_dated(datetime.now(timezone.utc) + offset))
    got = doctor._check_claude_login()
    assert (got.name, got.status) == ("claude:login", getattr(doctor, status))
    assert got.detail.startswith("logins: ")


def test_doctor_warns_on_one_good_and_one_unseen_login(cli, folders):
    _install(cli, folders, _answer(), _answer(False))
    got = doctor._check_claude_login()
    assert got.status == doctor.WARN and "~/.claude-second is not seen" in got.detail


def test_doctor_without_claude_passes(cli, folders, monkeypatch):
    monkeypatch.setenv("PATH", str(cli.bin))
    got = doctor._check_claude_login()
    assert (got.status, got.detail) == (doctor.PASS, "there is no claude here")


def test_doctor_turns_an_error_into_a_warning(cli, folders, monkeypatch):
    cli.install(_answer())
    monkeypatch.setattr(login_notice, "measure", lambda **kw: 1 / 0)
    got = doctor._check_claude_login()
    assert got.status == doctor.WARN and "ZeroDivisionError" in got.detail


@pytest.mark.parametrize("answer", [
    _answer(), _answer(False), _answer(ends_at="2020-01-01T00:00:00Z"), _answer(ends_at=_PRIVATE[0]), _answer()[:-7]])
def test_nothing_else_of_the_answer_leaves(cli, folders, tmp_path, monkeypatch, caplog, capsys, answer):
    cli.install(answer)
    caplog.set_level("DEBUG")
    state, index = _build(tmp_path, monkeypatch)
    check = doctor._check_claude_login()
    out = capsys.readouterr()
    everything = json.dumps([state["logins"], index["logins"], check.detail]) + caplog.text + out.out + out.err
    assert cli.calls() and not [word for word in _PRIVATE if word in everything]


@pytest.fixture
def inbox(cli, folders, tmp_path):
    """``build(project)`` is one state build; ``points(project)`` its points as (state, revision, folder)."""
    def where(project):
        path = tmp_path / "stores" / project / "state"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def build(project="one"):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(build_t0_state, "_now_utc", lambda: _NOW)
            return build_t0_state._logins_section(project, where(project))

    def lines(project="one"):
        return oq.read_lines(project, state_dir=where(project))

    def points(project="one"):
        about = {one["point_id"]: one["login_folder"] for one in lines(project) if one["kind"] == "opened"}
        return [(p["state"], p["revisie"], about[p["point_id"]])
                for p in oq.read_state(project, state_dir=where(project))["points"].values()]

    def registry(text):
        (folders.home / ".vnx").mkdir(exist_ok=True)
        (folders.home / ".vnx" / "projects.json").write_text(text, encoding="utf-8")

    def setting(value, project="one"):
        with sqlite3.connect(where(project) / "runtime_coordination.db") as conn:
            config_store_db.set_config(conn, project, login_notice.DAYS, value, actor="op", approval_id="a")

    return NS(build=build, lines=lines, points=points, registry=registry, setting=setting, where=where)


_TWO = json.dumps({"projects": [{"project_id": "one"}, {"project_id": "another"}]})
_FIRST, _SECOND = "~/.claude", "~/.claude-second"


@pytest.mark.parametrize("registry,other", [
    (_TWO, 0), (None, 1), ("not json", 1), ("[]", 1), ('{"projects": []}', 1), ('{"projects": [{"path": "/x"}]}', 1),
    ('{"projects": [{"project_id": 5}]}', 1), ('{"projects": [{"project_id": "../x"}]}', 1)])
def test_only_the_first_project_of_the_registry_has_the_point(cli, folders, inbox, registry, other):
    _install(cli, folders, _PAIR["ending"], _PAIR["good"])
    if registry is not None:
        inbox.registry(registry)
    for project in ("another", "one") * 3:
        assert inbox.build(project)["status"] == "ending"
    assert inbox.points("one") == [("open", 1, _FIRST)]
    assert inbox.points("another") == [("open", 1, _FIRST)] * other


@pytest.mark.parametrize("state,verb", [("ending", "ends between 2030-05-02 and 2030-05-05"),
                                        ("ended", "has ended, its end lay between 2030-04-27 and 2030-04-30")])
def test_what_the_point_says(cli, folders, inbox, state, verb):
    _install(cli, folders, _PAIR["good"], _PAIR[state])
    inbox.build()
    (point,) = inbox.lines()
    assert (point["bron"], point["ref"], point["opened_by"]) == (8, "config:VNX_LOGIN_NOTICE_DAYS", "login-notice")
    assert verb in point["vraag"] and _SECOND in point["vraag"] and len(point["vraag"]) <= 200
    assert point["kopieerblok"] == f"CLAUDE_CONFIG_DIR={folders.second} claude auth login"


def test_only_the_renewal_of_that_folder_answers_the_point(cli, folders, inbox):
    _install(cli, folders, _PAIR["ending"], _PAIR["unseen"])
    inbox.build()
    for first, second in (("unseen", "unseen"), ("unseen", "good"), ("ended", "good")):
        _install(cli, folders, _PAIR[first], _PAIR[second])
        inbox.build()
        assert inbox.points() == [("open", 1, _FIRST)]
    _install(cli, folders, _PAIR["good"], _PAIR["unseen"])
    inbox.build()
    assert inbox.points() == [("beantwoord", 1, _FIRST)]
    assert (_NOW + timedelta(days=100)).isoformat() in inbox.lines()[-1]["bewijs"]


def test_two_logins_due_give_one_point_at_a_time(cli, folders, inbox):
    _install(cli, folders, _PAIR["ending"], _PAIR["ended"])
    inbox.build(), inbox.build()
    assert inbox.points() == [("open", 1, _SECOND)]
    _install(cli, folders, _PAIR["ending"], _PAIR["good"])
    inbox.build()
    assert inbox.points() == [("beantwoord", 1, _SECOND)]
    inbox.build(), inbox.build()
    assert inbox.points() == [("beantwoord", 1, _SECOND), ("open", 2, _FIRST)]


@pytest.mark.parametrize("value", ["0", "1"])  # with 1 the same end date is good again: that is no renewal
def test_the_setting_closes_the_point_as_expired(cli, folders, inbox, value):
    _install(cli, folders, _dated(_NOW + timedelta(days=5)), _PAIR["good"])
    inbox.build()
    inbox.setting(value)
    inbox.build(), inbox.build()
    assert inbox.points() == [("vervallen", 1, _FIRST)]


@pytest.mark.parametrize("value", ["-1", "31", "abc", None])
def test_a_value_that_does_not_count_is_a_week(cli, folders, inbox, monkeypatch, value):
    monkeypatch.setenv(login_notice.DAYS, "0")  # the environment never counts
    if value:
        inbox.setting(value)
    _install(cli, folders, _dated(_NOW + _WINDOW + _WEEK), _dated(_NOW + _WINDOW + _WEEK + timedelta(seconds=1)))
    got = inbox.build()
    assert [entry["state"] for entry in got["logins"]] == ["ending", "good"]
    assert ("does not count" in got["line"]) == bool(value) and inbox.points() == [("open", 1, _FIRST)]


@pytest.mark.parametrize("name", ["runtime_coordination.db", oq.LEDGER_FILENAME])
def test_a_store_that_cannot_be_read_stands_in_the_line(cli, folders, inbox, name):
    _install(cli, folders, _PAIR["ending"], _PAIR["good"])
    (inbox.where("one") / name).write_text("this is damaged\n", encoding="utf-8")
    got = inbox.build()
    assert got["status"] == "ending" and "the inbox is not up to date" in got["line"]
    assert not (inbox.where("one") / oq.STATE_FILENAME).exists()


@pytest.mark.parametrize("closing", [False, True])
def test_a_held_inbox_lock_stops_nothing_and_the_next_build_writes(cli, folders, inbox, monkeypatch, closing):
    _install(cli, folders, _PAIR["ending"], _PAIR["ended"])
    if closing:  # two open points, each due to close
        for revision, folder in enumerate((_FIRST, _SECOND), 1):
            oq.open_point("one", bron=login_notice.BRON, ref=login_notice.REF, revisie=revision, vraag="q",
                          sluit_bij="x", opened_by=login_notice.OPENED_BY, state_dir=inbox.where("one"),
                          extra={"login_folder": folder, "login_last_date": None})
        _install(cli, folders, _PAIR["good"], _PAIR["good"])
    measured = _measure()  # measured up front: only the inbox is inside the 5 seconds
    monkeypatch.setattr(login_notice, "measure", lambda **kw: dict(measured))
    ledger = inbox.where("one") / oq.LEDGER_FILENAME
    before = ledger.read_bytes() if closing else b""
    got = []
    # a daemon thread: without the deadline the call never comes back, and the test still ends
    call = threading.Thread(target=lambda: got.append(inbox.build()), daemon=True)
    with (inbox.where("one") / oq.LOCK_FILENAME).open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        call.start()
        call.join(5)
        returned, after = list(got), ledger.read_bytes() if ledger.exists() else b""
    call.join(5)
    assert returned, "refresh still waits for the lock"
    assert returned[0]["line"] == measured["line"] + "; the inbox is not up to date (TimeoutError)"
    assert after == before
    inbox.build()
    assert inbox.points() == ([("beantwoord", 1, _FIRST), ("beantwoord", 2, _SECOND)] if closing
                              else [("open", 1, _SECOND)])


def test_a_good_login_does_not_wait_for_a_held_inbox_lock(cli, folders, inbox, monkeypatch):
    monkeypatch.setenv("VNX_ACCOUNT_DIRS", "[]")
    cli.install(_PAIR["good"])
    measured = _measure()
    assert len(measured["logins"]) == 1
    monkeypatch.setattr(login_notice, "measure", lambda **kw: dict(measured))
    got = []
    call = threading.Thread(target=lambda: got.append(inbox.build()), daemon=True)
    with (inbox.where("one") / oq.LOCK_FILENAME).open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        call.start()
        call.join(5)
        returned = list(got)
    assert returned and returned[0]["line"] == "logins: every claude login is good"
