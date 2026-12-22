"""DS-1: the sweep ends a row without a start line, and nothing else."""

import fcntl
import gzip
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import coordination_db  # noqa: E402
import dispatch_lifecycle as lifecycle  # noqa: E402
import project_id_migration  # noqa: E402
from dispatch_legacy_rows import legacy_candidates  # noqa: E402
from dispatch_worktree_isolation import claims_dir_for_state_dir  # noqa: E402

PROJECT, DID, NOW = "vnx-dev", "20260908-legacy-row", datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
OLD, YOUNG = "2026-09-08T10:00:00.000Z", "2026-12-18T08:00:00.000Z"


@pytest.fixture
def state_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(lifecycle, "lifecycle_enabled", lambda: True)
    sd = tmp_path
    coordination_db.init_schema(sd)
    project_id_migration.run_runtime_coordination_migration(
        coordination_db.db_path_from_state_dir(sd), default_project_id=PROJECT)
    (sd / lifecycle.LEDGER_FILENAME).write_text("")
    return sd


def _seed(sd: Path, *, state: str = "delivering", updated_at: str = OLD, project: str = PROJECT):
    with coordination_db.get_connection(sd) as conn:
        sql = "INSERT INTO dispatches (dispatch_id, project_id, state, updated_at) VALUES (?, ?, ?, ?)"
        conn.execute(sql, (DID, project, state, updated_at))
        conn.commit()


def _ledger(sd: Path, *lines: dict) -> None:
    with (sd / lifecycle.LEDGER_FILENAME).open("a") as handle:
        handle.writelines(json.dumps(line) + "\n" for line in lines)


def _state(sd: Path, project: str = PROJECT) -> str:
    with coordination_db.get_connection(sd) as conn:
        sql = "SELECT state FROM dispatches WHERE dispatch_id = ? AND project_id = ?"
        return conn.execute(sql, (DID, project)).fetchone()[0]


def _events(sd: Path) -> list:
    with coordination_db.get_connection(sd) as conn:
        return [row[0] for row in conn.execute("SELECT reason FROM coordination_events WHERE entity_id = ?", (DID,))]


def _sweep(sd: Path):
    return lifecycle.sweep(state_dir=sd, project_id=PROJECT, now=NOW)


@pytest.mark.parametrize("state", ["delivering", "accepted", "running"])
def test_old_row_without_start_line_ends_once(state_dir, state):
    _seed(state_dir, state=state)
    assert lifecycle.in_flight_counts(state_dir)["legacy_ended"] == 1
    assert _state(state_dir) == state  # the count command changes nothing

    result = _sweep(state_dir)
    assert (result.legacy_ended, result.errors, _state(state_dir)) == (1, (), "timed_out")
    assert _events(state_dir) == ["legacy_no_start_line"]
    assert json.loads(Path(result.heartbeat_path).read_text())["counts"]["legacy_ended"] == 1
    assert (state_dir / lifecycle.LEDGER_FILENAME).read_text() == ""
    assert (_sweep(state_dir).legacy_ended, _events(state_dir)) == (0, ["legacy_no_start_line"])


def test_reason_names_the_last_receipt_of_this_project(state_dir):
    _seed(state_dir)
    _ledger(state_dir, {"event_type": "task_complete", "status": "done", "dispatch_id": DID},
            {"event_type": "task_failed", "status": "x", "dispatch_id": DID, "project_id": "other"},
            {"event_type": "task_failed", "status": "y", "dispatch_id": DID + "-r2"})
    _sweep(state_dir)
    assert _events(state_dir) == ["legacy_no_start_line; last_receipt=task_complete/done"]


@pytest.mark.parametrize("seed", [{"updated_at": YOUNG}, {"state": "queued"}, {"project": "other"}])
def test_row_outside_the_rule_is_untouched(state_dir, seed):
    _seed(state_dir, **seed)
    assert _sweep(state_dir).legacy_ended == 0
    assert _state(state_dir, seed.get("project", PROJECT)) == seed.get("state", "delivering")


@pytest.mark.parametrize("mode", ["v3", "shadow", None])
@pytest.mark.parametrize("archived", [False, True])
def test_row_with_a_start_line_is_never_legacy(state_dir, mode, archived):
    _seed(state_dir)
    line = {"event_type": "dispatch_started", "project_id": PROJECT, "dispatch_id": DID, "attempt": 7,
            "lifecycle_mode": mode, "timestamp": "2026-12-18T11:59:00Z"}
    if archived:
        (state_dir / "archive").mkdir()
        (state_dir / "archive" / "t0_receipts_2026-12-01.ndjson.gz").write_bytes(gzip.compress(f"{json.dumps(line)}\n".encode()))
    else:
        _ledger(state_dir, line)
    assert _sweep(state_dir).legacy_ended == 0
    assert "legacy_no_start_line" not in " ".join(filter(None, _events(state_dir)))


def test_held_occupancy_flock_keeps_the_row(state_dir):
    _seed(state_dir)
    claims = claims_dir_for_state_dir(state_dir)
    claims.mkdir(parents=True, exist_ok=True)
    with (claims / f"{DID}.occupancy").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert _sweep(state_dir).legacy_ended == 0
    assert _state(state_dir) == "delivering"


@pytest.mark.parametrize("damage", ["missing_ledger", "corrupt_archive", "", "garbage"])
def test_evidence_that_cannot_be_read_ends_nothing_and_is_reported(state_dir, damage):
    _seed(state_dir, updated_at=damage if damage in ("", "garbage") else OLD)
    if damage == "missing_ledger":
        (state_dir / lifecycle.LEDGER_FILENAME).unlink()
    elif damage == "corrupt_archive":
        (state_dir / "archive").mkdir()
        (state_dir / "archive" / "t0_receipts_2026-12-01.ndjson.gz").write_bytes(b"not gzip")
    result = _sweep(state_dir)
    assert (result.legacy_ended, _state(state_dir)) == (0, "delivering")
    assert any("legacy" in error for error in result.errors)
    assert lifecycle.in_flight_counts(state_dir)["unreadable"]


@pytest.mark.parametrize("damage", ["locked", "not_a_database"])
def test_store_that_does_not_answer_is_one_quick_error(state_dir, damage):
    _seed(state_dir)
    db = coordination_db.db_path_from_state_dir(state_dir)
    holder = sqlite3.connect(db, isolation_level=None)
    holder.executescript("PRAGMA journal_mode = DELETE; BEGIN EXCLUSIVE")
    if damage == "not_a_database":
        holder.close()
        db.write_bytes(b"not a database" * 100)
    started = time.monotonic()
    rows, errors = legacy_candidates(state_dir, PROJECT, NOW)
    holder.close()
    assert (time.monotonic() - started < 1, rows, len(errors)) == (True, [], 1)
    assert ("legacy rows not judged: " if damage == "locked" else "cannot read ") in errors[0]
