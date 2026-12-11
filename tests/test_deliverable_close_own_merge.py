"""OI-3337: `vnx deliverable close` accepts a failed base on its own merge receipt (tmp_path stores only)."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import planning_cli  # noqa: E402

PID = "vnx-dev"
BASE = "dlv-aaaaaaaaaaaa"


def _store(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute(
        "CREATE TABLE dispatches (id INTEGER PRIMARY KEY AUTOINCREMENT, dispatch_id TEXT NOT NULL, "
        "project_id TEXT NOT NULL DEFAULT 'vnx-dev', state TEXT NOT NULL, pr_ref TEXT, "
        "updated_at TEXT, metadata_json TEXT DEFAULT '{}', UNIQUE(dispatch_id, project_id))"
    )
    conn.execute(
        "CREATE TABLE coordination_events (id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, "
        "event_type TEXT, entity_type TEXT, entity_id TEXT, from_state TEXT, to_state TEXT, "
        "actor TEXT, reason TEXT, metadata_json TEXT, occurred_at TEXT, project_id TEXT)"
    )
    conn.commit()
    conn.close()
    return state_dir


def _seed(state_dir: Path, dispatch_id: str, state: str) -> None:
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("INSERT INTO dispatches (dispatch_id, project_id, state) VALUES (?,?,?)",
                 (dispatch_id, PID, state))
    conn.commit()
    conn.close()


def _receipt(state_dir: Path, pr: int, branch: str, project: str = PID, dispatch_id: str = BASE) -> None:
    rec = {"event_type": "pr_merged", "conclusion": "merged", "project_id": project,
           "pr_number": pr, "branch": branch, "dispatch_id": dispatch_id,
           "timestamp": "2026-12-11T10:00:00Z"}
    with open(state_dir / "t0_receipts.ndjson", "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def _close(state_dir: Path, evidence: str) -> int:
    return planning_cli.cmd_deliverable_close(argparse.Namespace(
        dispatch_id=BASE, project_id=PID, state_dir=str(state_dir), evidence=evidence, json=True,
    ))


def _row(state_dir: Path) -> sqlite3.Row:
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (BASE,)).fetchone()
    conn.close()
    return row


def _events(state_dir: Path) -> list[dict]:
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM coordination_events")]
    conn.close()
    return rows


@pytest.mark.parametrize("state", ["failed_delivery", "timed_out"])
def test_base_closes_on_its_own_merge_receipt(tmp_path, state):
    sd = _store(tmp_path)
    _seed(sd, BASE, state)
    _receipt(sd, 3392, f"dispatch/{BASE}")
    assert _close(sd, "3392") == 0
    row = _row(sd)
    assert (row["state"], row["pr_ref"]) == ("completed", "#3392")
    events = _events(sd)
    assert [e["event_type"] for e in events] == ["deliverable_completed"]
    meta = json.loads(events[0]["metadata_json"])
    assert meta["attestation"] == "own_merge_receipt" and meta["evidence_pr"] == 3392


def test_evidence_pr_merged_on_another_branch_is_refused(tmp_path):
    sd = _store(tmp_path)
    _seed(sd, BASE, "failed_delivery")
    _receipt(sd, 3392, f"dispatch/{BASE}")
    _receipt(sd, 111, "dispatch/dlv-bbbbbbbbbbbb", dispatch_id="dlv-bbbbbbbbbbbb")
    assert _close(sd, "111") == 2
    assert _row(sd)["state"] == "failed_delivery" and _events(sd) == []


def test_receipt_of_another_project_is_refused(tmp_path):
    sd = _store(tmp_path)
    _seed(sd, BASE, "failed_delivery")
    _receipt(sd, 3392, f"dispatch/{BASE}", project="other-project")
    assert _close(sd, "3392") == 2
    assert _row(sd)["state"] == "failed_delivery" and _events(sd) == []


def test_no_receipt_ledger_is_refused(tmp_path):
    sd = _store(tmp_path)
    _seed(sd, BASE, "failed_delivery")
    assert _close(sd, "3392") == 2
    assert _row(sd)["state"] == "failed_delivery"


def test_unparseable_pr_merged_line_refuses_by_name(tmp_path, capsys):
    sd = _store(tmp_path)
    _seed(sd, BASE, "failed_delivery")
    _receipt(sd, 3392, f"dispatch/{BASE}")
    with open(sd / "t0_receipts.ndjson", "a") as fh:
        fh.write('{"event_type": "pr_merged", broken\n')
    assert _close(sd, "3392") == 2
    assert "receipt ledger cannot be read" in capsys.readouterr().err
    assert _row(sd)["state"] == "failed_delivery" and _events(sd) == []


def test_completed_round_still_wins(tmp_path):
    sd = _store(tmp_path)
    _seed(sd, BASE, "failed_delivery")
    _seed(sd, f"{BASE}-r1", "completed")
    _receipt(sd, 3392, f"dispatch/{BASE}")
    assert _close(sd, "3392") == 0
    assert _row(sd)["state"] == "expired"
    assert [e["event_type"] for e in _events(sd)] == ["deliverable_superseded"]
