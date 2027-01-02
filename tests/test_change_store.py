"""change_store: number, table and ledger line of a local change (ADR-124 decisions 2, 22, 23, 24)."""
import importlib
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

LIB = Path(__file__).resolve().parents[1] / "scripts" / "lib"
sys.path.insert(0, str(LIB))
import gate_obligations as go  # noqa: E402
cs = importlib.import_module("change_store") if (LIB / "change_store.py").exists() else None  # None: the base

A, B, FIRST = "a" * 40, "b" * 40, 900000001
OPENER = """import sys; sys.path.insert(0, sys.argv[1]); import change_store as cs
for branch in ("shared", sys.argv[3] + "-1", sys.argv[3] + "-2"):
    try: print(cs.open_local_change(sys.argv[2], "proj-a", branch=branch, base_sha="a"*40, head_sha="b"*40, title="t")["change_number"])
    except cs.ChangeError as exc: print(exc.code)"""


def _open(state, project="proj-a", branch="work", title="a title"):
    assert cs, "the store does not exist"
    return cs.open_local_change(state, project, branch=branch, base_sha=A, head_sha=B, title=title)["change_number"]


def _refused(code, call, *args, **kw):
    with pytest.raises(RuntimeError, match=f"^{code}: ") as caught:
        call(*args, **kw)
    return str(caught.value)


def test_projects_stay_apart_and_a_closed_change_frees_its_branch_only(tmp_path):
    assert [_open(tmp_path), _open(tmp_path, "proj-ab")] == [FIRST, FIRST]
    _refused("branch_has_open_change", _open, tmp_path)
    cs.move_head(tmp_path, "proj-a", FIRST, A)
    cs.close_local_change(tmp_path, "proj-a", FIRST)
    _refused("change_not_open", cs.move_head, tmp_path, "proj-a", FIRST, B)
    assert _open(tmp_path) == FIRST + 1
    assert [(c["head_sha"], c["state"]) for c in cs.list_changes(tmp_path, "proj-a")] == [(A, "closed"), (B, "open")]
    assert [(cs.read_change(tmp_path, "proj-ab", FIRST + n) or {}).get("state") for n in (0, 1)] == ["open", None]
    assert cs.ledger_differences(tmp_path, "proj-a") == cs.ledger_differences(tmp_path, "proj-ab") == []
    _refused("unknown_state", cs.list_changes, tmp_path, "proj-a", "done")


def test_openers_at_the_same_time_never_share_a_number_or_a_branch(tmp_path):
    runs = [subprocess.Popen([sys.executable, "-c", OPENER, str(LIB), str(tmp_path), f"p{n}"], text=True,
                             stdout=subprocess.PIPE) for n in range(4)]
    said = sorted(line for run in runs for line in run.communicate(timeout=120)[0].split())
    assert said == [str(FIRST + n) for n in range(9)] + ["branch_has_open_change"] * 3


def _hold(state):
    """Another process that makes the same new database: the switch to WAL fails at once, without its timeout."""
    holder = sqlite3.connect(state / "runtime_coordination.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_a_setup_that_is_locked_for_a_short_time_opens_the_change_once(tmp_path, monkeypatch):
    holder = _hold(tmp_path)
    monkeypatch.setattr(time, "sleep", lambda _: holder.rollback())  # the lock goes in the first pause
    assert _open(tmp_path) == FIRST and not holder.in_transaction
    assert len((tmp_path / cs.LEDGER).read_text().splitlines()) == len(cs.list_changes(tmp_path, "proj-a")) == 1


def test_a_setup_that_stays_locked_or_fails_otherwise_is_refused_without_a_line(tmp_path, monkeypatch):
    assert cs, "the store does not exist"
    (tmp_path / "broken" / "runtime_coordination.db").mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(time, "sleep", lambda _: pytest.fail("only a lock is tried again"))
        _refused("store_failed", _open, tmp_path / "broken")
    holder = _hold(tmp_path)
    monkeypatch.setattr(cs, "LOCK_WAIT_S", 0.1)
    assert "database is locked" in _refused("store_failed", _open, tmp_path)
    holder.close()
    assert not list(tmp_path.rglob(cs.LEDGER)) and cs.list_changes(tmp_path, "proj-a") == []


def test_a_writer_that_does_not_append_leaves_the_table_as_it_was(tmp_path, monkeypatch):
    _open(tmp_path)
    before = cs.list_changes(tmp_path, "proj-a")
    monkeypatch.setattr("governance_receipts.append_receipt_payload", lambda *a, **kw: SimpleNamespace(status="duplicate"))
    _refused("ledger_refused", cs.close_local_change, tmp_path, "proj-a", FIRST)
    assert cs.list_changes(tmp_path, "proj-a") == before


def test_a_refusing_ledger_leaves_the_table_as_it_was(tmp_path):
    _open(tmp_path)
    before = cs.list_changes(tmp_path, "proj-a")
    (tmp_path / cs.LEDGER).rename(tmp_path / "kept")
    (tmp_path / cs.LEDGER).mkdir()
    _refused("ledger_unreadable", _open, tmp_path, branch="other")
    _refused("ledger_unreadable", cs.ledger_differences, tmp_path, "proj-a")
    assert cs.list_changes(tmp_path, "proj-a") == before
    (tmp_path / "runtime_coordination.db").write_bytes(b"no database" * 99)
    _refused("store_unreadable", cs.list_changes, tmp_path, "proj-a")


def _halfway(state, call, *args, **kw):
    """The receipt of this write is appended and its SQL write fails, as in a crash between the two."""
    conn = sqlite3.connect(state / "runtime_coordination.db", isolation_level=None)
    conn.execute("CREATE TRIGGER crash BEFORE INSERT ON local_changes BEGIN SELECT RAISE(ABORT, 'crash'); END")
    _refused("store_failed", call, state, *args, **kw)
    conn.execute("DROP TRIGGER crash")
    assert [d["problem"] for d in cs.ledger_differences(state, "proj-a")] == ["line_without_row"]


def _equal(state, lines, project="proj-a"):
    """Number, head and state of each change; the table and the ledger are equal, and the ledger has these lines."""
    assert cs.ledger_differences(state, project) == [] and len((state / cs.LEDGER).read_text().splitlines()) == lines
    return [(c["change_number"], c["head_sha"], c["state"]) for c in cs.list_changes(state, project)]


def test_a_close_that_failed_halfway_stands_for_the_next_write(tmp_path):
    _open(tmp_path)
    _halfway(tmp_path, cs.close_local_change, "proj-a", FIRST)
    assert cs.read_change(tmp_path, "proj-a", FIRST)["state"] == "open"  # reading repairs nothing
    _refused("change_not_open", cs.move_head, tmp_path, "proj-a", FIRST, A)
    assert _equal(tmp_path, 2) == [(FIRST, B, "closed")]


def test_an_open_that_failed_halfway_keeps_its_branch_until_a_close_that_did_too(tmp_path):
    _open(tmp_path, branch="other")
    _halfway(tmp_path, _open)
    _refused("branch_has_open_change", _open, tmp_path)
    assert _equal(tmp_path, 2) == [(FIRST, B, "open"), (FIRST + 1, B, "open")]
    _halfway(tmp_path, cs.close_local_change, "proj-a", FIRST + 1)
    assert _open(tmp_path) == FIRST + 2 and _equal(tmp_path, 4)[1:] == [(FIRST + 1, B, "closed"), (FIRST + 2, B, "open")]


def test_a_move_that_failed_halfway_is_in_the_closed_row(tmp_path):
    _open(tmp_path)
    _halfway(tmp_path, cs.move_head, "proj-a", FIRST, A)
    cs.close_local_change(tmp_path, "proj-a", FIRST)
    assert _equal(tmp_path, 3) == [(FIRST, A, "closed")]


def test_a_row_without_its_line_or_a_damaged_line_refuses_every_write(tmp_path):
    _open(tmp_path)
    opened = (tmp_path / cs.LEDGER).read_text()
    cs.move_head(tmp_path, "proj-a", FIRST, A)
    before = cs.list_changes(tmp_path, "proj-a")
    damaged = [opened.replace(*pair) for pair in (('"state":', '"stat":'), ('"open"', '"done"'), ('"open"', "null"),
                                                  ('{"project_id":"proj-a"', '{"project_id":"proj-b"'))]
    for text in ("", opened, *damaged):
        code = "ledger_unreadable" if text in damaged else "row_without_line"
        (tmp_path / cs.LEDGER).write_text(text)
        _refused(code, _open, tmp_path, branch="other")
        _refused(code, cs.move_head, tmp_path, "proj-a", FIRST, B)
        assert text in damaged or "L-1" in _refused(code, cs.close_local_change, tmp_path, "proj-a", FIRST)
        assert text in damaged or [d["problem"] for d in cs.ledger_differences(tmp_path, "proj-a")] == [code]
        assert (tmp_path / cs.LEDGER).read_text() == text and cs.list_changes(tmp_path, "proj-a") == before


def test_a_difference_in_one_project_does_not_touch_the_other(tmp_path):
    _open(tmp_path), _open(tmp_path, "proj-ab")
    _halfway(tmp_path, cs.close_local_change, "proj-a", FIRST)
    cs.move_head(tmp_path, "proj-ab", FIRST, A)
    assert _equal(tmp_path, 4, "proj-ab") == [(FIRST, A, "open")] and len(cs.ledger_differences(tmp_path, "proj-a")) == 1
    _refused("change_not_open", cs.close_local_change, tmp_path, "proj-a", FIRST)
    assert _equal(tmp_path, 4) == [(FIRST, B, "closed")] and _equal(tmp_path, 4, "proj-ab") == [(FIRST, A, "open")]


def test_a_planted_secret_reaches_neither_ledger_nor_table_nor_message(tmp_path):
    planted = "sk-" + "a1" * 12
    for field in ("title", "branch"):
        assert planted not in _refused("secret_in_text", _open, tmp_path, **{field: planted})
    assert not (tmp_path / cs.LEDGER).exists() and cs.list_changes(tmp_path, "proj-a") == []


def _states(state):
    """What the reader sees; reading leaves the same files in the folder."""
    names = sorted(state.iterdir())
    try:
        return [change["state"] for change in cs.list_changes(state, "proj-a")]
    finally:
        assert sorted(state.iterdir()) == names


def _write(state, mode, sql="UPDATE local_changes SET state='merged'"):
    """An open write transaction whose pages are already in the file or its log."""
    conn = sqlite3.connect(state / "runtime_coordination.db", isolation_level=None)
    conn.execute(f"PRAGMA journal_mode={mode}")
    conn.executescript(f"PRAGMA cache_size=1; BEGIN IMMEDIATE; {sql}; CREATE TABLE filler (x);")
    conn.executemany("INSERT INTO filler VALUES (?)", [(b"x" * 4000,)] * 50)
    return conn


def _copy(state, name, *suffixes):
    """The files as a crash leaves them."""
    (crashed := state.parent / name).mkdir()
    for suffix in ("", *suffixes):
        file = f"runtime_coordination.db{suffix}"
        (crashed / file).write_bytes((state / file).read_bytes())
    return crashed


def test_an_unfinished_write_with_a_rollback_journal_is_never_read(tmp_path, monkeypatch):
    (state := tmp_path / "state").mkdir()
    _open(state)
    monkeypatch.setattr(cs, "LOCK_WAIT_S", 0.1)
    writer = _write(state, "DELETE")
    assert b"merged" in (state / "runtime_coordination.db").read_bytes()  # the half transaction is in the file
    _refused("store_unreadable", _states, state)
    for version in (b"\1\1", b"\2\1", b"\1\2"):  # WAL mode is a 2 in both bytes
        crashed = _copy(state, f"crashed-{version.hex()}", "-journal")
        with (crashed / "runtime_coordination.db").open("r+b") as file:
            file.seek(18)
            file.write(version)
        _refused("store_unreadable", _states, crashed)
    writer.rollback()
    assert _states(state) == ["open"]


def test_a_log_without_its_index_is_refused_until_the_next_writer_repairs_it(tmp_path):
    (state := tmp_path / "state").mkdir()
    _open(state)
    (state / "runtime_coordination.db-wal").touch()  # an empty log holds nothing to read
    assert _states(state) == ["open"]
    writer = _write(state, "WAL")
    writer.commit()
    assert _states(state) == ["merged"]
    crashed = _copy(state, "crashed", "-wal")
    assert "next writer repairs it" in _refused("store_unreadable", _states, crashed)
    sqlite3.connect(crashed / "runtime_coordination.db").execute("SELECT * FROM local_changes").connection.close()
    assert _states(crashed) == ["merged"]


@pytest.mark.parametrize("times,torn", [(1, False), (1, True), (2, False), (2, True)])
def test_a_store_that_changes_during_the_read_is_read_once_more(tmp_path, monkeypatch, times, torn):
    _open(tmp_path)
    connect, opened = sqlite3.connect, []

    def racing(target, *args, **kw):
        if "mode=ro" in str(target):
            opened.append(target)
            if len(opened) <= times:
                with cs.closing(connect(tmp_path / "runtime_coordination.db")) as writer, writer:
                    writer.execute(f"CREATE TABLE filler{len(opened)} (x)")
                if torn:
                    raise sqlite3.DatabaseError("database disk image is malformed")
        return connect(target, *args, **kw)
    monkeypatch.setattr(sqlite3, "connect", racing)
    if times == 1:
        assert _states(tmp_path) == ["open"]
    else:
        assert "changed while it was read" in _refused("store_unreadable", _states, tmp_path)
    assert len(opened) == 2


def test_the_forms_of_a_local_number():
    assert [go.pr_number_from_pr_id(t) for t in ("L-12", "l-12", "900000000")] == [900000012, 900000012, 900000000]
    for text in ("L-0", "L-", "L-12a", "L-012", "L12", "L-100000000", "900000001", "PR-900000012"):
        assert go.pr_number_from_pr_id(text) is None, text
    assert go.change_label(900000012) == "L-12" and go.normalise_pr_id("l-12") == "900000012"
    assert go.obligation_matches_pr({"pr_id": "L-12"}, 900000012) and not go.obligation_matches_pr({"pr_id": "L-12"}, 12)
    for number in (900000000, 1000000000, True, "900000012", None):
        pytest.raises(ValueError, go.change_label, number)
