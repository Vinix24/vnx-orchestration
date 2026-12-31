"""OI-1329: a refused second start leaves the live dispatch with the same id alone.

Dispatch-ID: dlv-e67c1d2e98c5

Observed 2026-08-17: a second start of a running id was refused, and the failure
handling after the refusal wrote ``status=failure`` to the receipt ledger under the
live id and overwrote its report. The live attempt here is what the door itself
leaves behind: a ``delivering`` row, a ``v3`` start line naming a real process, that
process holding the occupancy flock, a route decision and a report on disk. The
second start runs through the real door against these stores; only the network
fetch, the runtime snapshot and the worker spawn are patched.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

VNX_ROOT = Path(__file__).resolve().parents[1]
for _path in (VNX_ROOT / "tests", VNX_ROOT / "scripts", VNX_ROOT / "scripts" / "lib"):
    sys.path.insert(0, str(_path))

import coordination_db  # noqa: E402
import dispatch_cli  # noqa: E402
import dispatch_start  # noqa: E402
import receipt_query  # noqa: E402
import runtime_coordination as rc  # noqa: E402
from ledger_attempt_state import KIND_LIVE, attempt_verdict  # noqa: E402
from dispatch_worktree_isolation import claims_dir_for_state_dir, probe_occupancy  # noqa: E402
from test_k4b_door_hand_over import (  # noqa: E402
    PROJECT,
    _clean_snapshot,
    _door_env,
    _make_bundle,
    _patched_fetch,
)

pytestmark = pytest.mark.usefixtures("temp_lock_home")

DISPATCH_ID = "20261222-oi1329-live"
REPORT_BODY = "## Summary\n\nWritten by the live attempt.\n"
_HOLD_FLOCK = (
    "import fcntl, sys\n"
    "handle = open(sys.argv[1], 'a')\n"
    "fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.fixture
def live(tmp_path, monkeypatch):
    """The live attempt; yields ``(data_dir, state_dir, spec_file, report)``."""
    data_dir, spec_file = _make_bundle(tmp_path, dispatch_id=DISPATCH_ID)
    state_dir = _door_env(monkeypatch, data_dir, lifecycle=True)
    claims = claims_dir_for_state_dir(state_dir)
    claims.mkdir(parents=True, exist_ok=True)
    owner = subprocess.Popen(
        [sys.executable, "-c", _HOLD_FLOCK, str(claims / f"{DISPATCH_ID}.occupancy")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert owner.stdout.readline().strip() == "held"
        _seed_row_and_attempt(state_dir)
        _seed_start_line(state_dir, spec_file, owner.pid)
        _seed_route_decision(state_dir)
        report = data_dir / "unified_reports" / f"{DISPATCH_ID}.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(REPORT_BODY, encoding="utf-8")
        os.utime(report, (1_700_000_000, 1_700_000_000))
        yield data_dir, state_dir, spec_file, report
    finally:
        owner.communicate(timeout=10)


def _seed_row_and_attempt(state_dir: Path) -> None:
    with rc.get_connection(state_dir) as conn:
        rc.register_dispatch(conn, dispatch_id=DISPATCH_ID, project_id=PROJECT, actor="test")
        for state in ("claimed", "delivering"):
            rc.transition_dispatch(
                conn, dispatch_id=DISPATCH_ID, to_state=state, actor="test", project_id=PROJECT,
            )
        rc.increment_attempt_count(conn, DISPATCH_ID)
        attempt = rc.create_attempt(
            conn, dispatch_id=DISPATCH_ID, project_id=PROJECT, terminal_id="T0",
            attempt_number=1, actor="test",
        )
        rc.update_attempt(conn, attempt_id=attempt["attempt_id"], state="delivering", actor="test")
        conn.commit()


def _seed_start_line(state_dir: Path, spec_file: Path, door_pid: int) -> None:
    """The door's own start-line writer, naming the process that holds the flock."""
    started = dispatch_start.process_started_at(door_pid)
    assert started, "the live process must have a measurable start time"
    handover = dispatch_start.Handover(
        project_id=PROJECT, dispatch_id=DISPATCH_ID, attempt=1, lifecycle_mode="v3",
        door_pid=door_pid, door_started_at=started, started_at=dispatch_start._now(),
        role="backend-developer",
    )
    dispatch_start._append_start_line(
        handover, role=handover.role, base_sha="live-base", spec_bytes=spec_file.read_bytes(),
        target_slot="T0", state_dir=state_dir,
    )


def _seed_route_decision(state_dir: Path) -> None:
    line = json.dumps({"dispatch_id": DISPATCH_ID, "decision": {}}, separators=(",", ":"))
    (state_dir / "route_decisions.ndjson").write_text(line + "\n", encoding="utf-8")


def _rows(state_dir: Path, sql: str) -> list:
    conn = sqlite3.connect(str(coordination_db.db_path_from_state_dir(state_dir)))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, (DISPATCH_ID,)).fetchall()]
    finally:
        conn.close()


def _ledger(state_dir: Path) -> list:
    text = (state_dir / "t0_receipts.ndjson").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _snapshot_of_live(state_dir: Path, report: Path) -> dict:
    row = _rows(state_dir, "SELECT state, attempt_count FROM dispatches WHERE dispatch_id = ?")
    return {
        "row": row,
        "attempts": _rows(state_dir, "SELECT * FROM dispatch_attempts WHERE dispatch_id = ?"),
        "report": report.read_bytes(),
        "report_mtime": report.stat().st_mtime_ns,
    }


def _assert_reads_in_flight(state_dir: Path, capsys) -> None:
    capsys.readouterr()
    base = ["--state-dir", str(state_dir), "--project-id", PROJECT, "--json"]

    assert receipt_query.main(["by-dispatch", DISPATCH_ID, *base]) == 0
    receipts = json.loads(capsys.readouterr().out)["receipts"]
    assert "dispatch_started" in [r.get("event_type") for r in receipts]
    assert "dispatch_finished" not in [r.get("event_type") for r in receipts]

    assert receipt_query.main(["open-outcomes", *base]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["available"] is True
    assert DISPATCH_ID not in [item["dispatch_id"] for item in result["items"]]

    assert attempt_verdict(state_dir, PROJECT, DISPATCH_ID).kind == KIND_LIVE


@pytest.mark.parametrize(
    ("refire_reason", "why"),
    [(None, ("refire-blocked", "route decision")),
     ("test", ("start-line-refused", "refire_attempt_live", "is live"))],
    ids=["without-refire", "with-refire"],
)
def test_refused_second_start_leaves_the_live_attempt_alone(live, capsys, refire_reason, why):
    _data_dir, state_dir, spec_file, report = live
    before = _snapshot_of_live(state_dir, report)
    assert [r["state"] for r in before["row"]] == ["delivering"]

    with _patched_fetch(), \
         patch("dispatch_cli.build_runtime_snapshot", return_value=_clean_snapshot()), \
         patch("dispatch_cli._execute_claude_headless", return_value=0) as spawn:
        returncode = dispatch_cli.run_dispatch(spec_file, refire_reason=refire_reason)

    err = capsys.readouterr().err
    assert returncode == 1, err
    spawn.assert_not_called()
    for needle in why:
        assert needle in err

    lines = [line for line in _ledger(state_dir) if line.get("dispatch_id") == DISPATCH_ID]
    assert not [l for l in lines if l.get("status") in ("failure", "failed", "error")], lines
    assert not [l for l in lines if l.get("event_type") == "dispatch_finished"], lines
    refusals = [l for l in lines if l.get("status") == "blocked"]
    assert len(refusals) == (1 if refire_reason else 0), lines
    assert all(l.get("delivery_state") == "delivery_refused" for l in refusals), refusals
    assert _snapshot_of_live(state_dir, report) == before
    assert probe_occupancy(claims_dir_for_state_dir(state_dir), DISPATCH_ID) == "held"
    _assert_reads_in_flight(state_dir, capsys)
