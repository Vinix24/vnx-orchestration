"""The store of the merge-result runs (ADR-109 MR-2a)."""
import ast
import inspect
import os
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import merge_result_store as mrs  # noqa: E402

NOW = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
HEAD, BASE, TREE = "a" * 40, "b" * 40, "c" * 40
PAIR = (7, HEAD, BASE)


def make(tmp_path, project="p1", host="h1", alive=True):
    return mrs.MergeResultStore(tmp_path, project, lambda: NOW, timedelta(seconds=120), 100, host,
                                lambda pid: alive)


def running(store):
    run_id = store.create(*PAIR)
    return run_id, store.claim(run_id)


def passed(store, run_id, claim, head=HEAD):
    return store.finish(run_id, claim, "pass", result_tree=TREE, command_digest="d", live_head=head)


def sql(tmp_path, statement, *args):
    conn = sqlite3.connect(tmp_path / "runtime_coordination.db")
    with conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        rows = conn.execute(statement, args).fetchall()
    conn.close()
    return rows


def test_keys_carry_project_id_and_projects_are_apart(tmp_path):
    one = make(tmp_path)
    assert passed(one, *running(one))
    columns = sql(tmp_path, "PRAGMA table_info(merge_result_runs)")
    assert {c[1] for c in columns if c[5]} == {"project_id", "run_id"}
    uniques = [[c[2] for c in sql(tmp_path, f"PRAGMA index_info({i[1]})")]
               for i in sql(tmp_path, "PRAGMA index_list(merge_result_runs)") if i[2]]
    assert len(uniques) == 2 and all("project_id" in u for u in uniques)
    assert make(tmp_path, "p2").evidence(*PAIR).state == "unreadable"
    assert (one.evidence(*PAIR).state, one.evidence(*PAIR).result_tree) == ("pass", TREE)
    assert one.evidence(7, HEAD, BASE[:-1] + "c").state == "unreadable"


@pytest.mark.parametrize("args", [(True, HEAD, BASE), (0, HEAD, BASE), (7, "A" * 40, BASE),
                                  (7, HEAD, "b" * 41), (7, None, BASE)])
def test_create_refuses_bad_input(tmp_path, args):
    with pytest.raises(ValueError):
        make(tmp_path).create(*args)
    with pytest.raises(ValueError):
        make(tmp_path, " ").create(*PAIR)


def test_one_of_two_claims_wins(tmp_path):
    run_id = make(tmp_path).create(*PAIR)
    barrier, got = threading.Barrier(2), []

    def claim():
        barrier.wait()
        got.append(make(tmp_path).claim(run_id))

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(got) == 2 and got.count(None) == 1
    winner = next(c for c in got if c)
    assert make(tmp_path).heartbeat(run_id, winner)
    assert not make(tmp_path).heartbeat(run_id, "other")


@pytest.mark.parametrize("end", ["cancel", "recover"])
def test_ended_run_takes_no_pass(tmp_path, end):
    store = make(tmp_path, alive=end == "cancel")
    run_id, claim = running(store)
    assert store.cancel(run_id, "stop") if end == "cancel" else store.recover() == [run_id]
    before = sql(tmp_path, "SELECT * FROM merge_result_runs")
    assert passed(store, run_id, claim) is False and not store.heartbeat(run_id, claim)
    assert sql(tmp_path, "SELECT * FROM merge_result_runs") == before
    assert '"state":"pass"' not in (tmp_path / mrs.LEDGER).read_text()


def test_pass_on_a_moved_head_and_bad_outcomes(tmp_path):
    store = make(tmp_path)
    run_id, claim = running(store)
    for state, extra in [("pass", {"result_tree": TREE, "command_digest": "d"}), ("running", {}),
                         ("pending", {}), ("nope", {"reason": "x"}), ("fail", {"reason": " "})]:
        with pytest.raises(ValueError):
            store.finish(run_id, claim, state, **extra)
    assert passed(store, run_id, claim, head="d" * 40)
    assert store.evidence(*PAIR).state == "superseded"


@pytest.mark.parametrize("beat,host,alive,ended", [
    ((NOW - timedelta(seconds=121)).isoformat(), "h1", True, True),
    ((NOW + timedelta(seconds=121)).isoformat(), "h1", True, True),
    ("garbage", "h1", True, True), (None, "h1", True, True),
    (NOW.isoformat(), "h1", False, True), (NOW.isoformat(), "h2", False, False),
    (NOW.isoformat(), "h1", True, False)])
def test_recover(tmp_path, beat, host, alive, ended):
    run_id = make(tmp_path).create(*PAIR)  # a pending row
    sql(tmp_path, "UPDATE merge_result_runs SET heartbeat_at=?, runner_host=?", beat, host)
    assert make(tmp_path, alive=alive).recover() == ([run_id] if ended else [])


def test_real_pid_check(monkeypatch):
    assert mrs._pid_alive(os.getpid())
    for error, alive in [(ProcessLookupError, False), (PermissionError, True)]:
        def kill(pid, sig, error=error):
            raise error
        monkeypatch.setattr(mrs.os, "kill", kill)
        assert mrs._pid_alive(5) is alive


@pytest.mark.parametrize("column", ["project_id", "run_id", "pr_number", "head_sha", "base_sha",
                                    "result_tree", "attempt", "state", "reason", "command_digest",
                                    "finished_at", "record_digest"])
@pytest.mark.parametrize("value", ["", b"\x00", "changed"])
def test_a_damaged_column_is_unreadable(tmp_path, column, value):
    store = make(tmp_path)
    assert passed(store, *running(store))
    sql(tmp_path, f"UPDATE merge_result_runs SET {column}=?", value)
    assert store.evidence(*PAIR).state == "unreadable"


def test_a_missing_column_is_unreadable(tmp_path):
    store = make(tmp_path)
    assert passed(store, *running(store))
    assert store.run(store.evidence(*PAIR).run_id).state == "pass" and store.run("x").state == "unreadable"
    sql(tmp_path, "ALTER TABLE merge_result_runs DROP COLUMN command_digest")
    assert store.evidence(*PAIR).state == "unreadable"


def test_missing_stores_are_unreadable_and_stay_untouched(tmp_path):
    store, db = make(tmp_path), tmp_path / "runtime_coordination.db"
    assert store.evidence(*PAIR).state == "unreadable" and not db.exists()
    sql(tmp_path, "CREATE TABLE other (x)")
    assert "no such table" in store.evidence(*PAIR).reason
    db.write_bytes(b"not a database" * 100)
    assert store.evidence(*PAIR).state == "unreadable"


def test_newest_attempt_decides_and_reason_is_masked_and_cut(tmp_path, monkeypatch):
    store = make(tmp_path)
    assert passed(store, *running(store))
    assert store.finish(*running(store), "fail", reason="x" * 600)
    assert (store.evidence(*PAIR).state, len(store.evidence(*PAIR).reason)) == ("fail", 500)

    def broken(text):
        raise RuntimeError

    monkeypatch.setattr(mrs.secret_patterns, "mask", broken)
    assert store.cancel(store.create(*PAIR), "raw")
    assert store.evidence(*PAIR).reason == "reason withheld: masking failed"


def test_failed_ledger_write_leaves_the_row(tmp_path, monkeypatch):
    store = make(tmp_path)
    run_id, claim = running(store)

    def full(path, record):
        raise OSError("disk full")

    monkeypatch.setattr(mrs, "append_locked", full)
    with pytest.raises(OSError):
        passed(store, run_id, claim)
    assert store.evidence(*PAIR).state == "running"


def test_failed_commit_after_the_line_is_no_pass(tmp_path, monkeypatch):
    store = make(tmp_path)
    run_id, claim = running(store)
    real, readers = mrs.append_locked, []

    def append_then_block(path, record):
        real(path, record)
        # A real reader holds a lock that makes the coming commit fail (rollback journal).
        readers.append(sqlite3.connect(tmp_path / "runtime_coordination.db"))
        readers[0].execute("BEGIN")
        readers[0].execute("SELECT * FROM merge_result_runs").fetchall()

    def rollback_journal(state_dir):
        conn = sqlite3.connect(Path(state_dir) / "runtime_coordination.db", timeout=0)
        conn.row_factory = sqlite3.Row
        return mrs.closing(conn)

    sql(tmp_path, "PRAGMA journal_mode = DELETE")
    monkeypatch.setattr(mrs, "get_connection", rollback_journal)
    monkeypatch.setattr(mrs, "append_locked", append_then_block)
    with pytest.raises(sqlite3.OperationalError):
        passed(store, run_id, claim)
    readers[0].close()
    assert '"state":"pass"' in (tmp_path / mrs.LEDGER).read_text()
    assert store.evidence(*PAIR).state == "running"


def test_no_process_and_no_environment():
    tree = ast.parse(inspect.getsource(mrs))
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name) and n.value.id == "os"}
    assert "subprocess" not in names and used == {"kill"}
