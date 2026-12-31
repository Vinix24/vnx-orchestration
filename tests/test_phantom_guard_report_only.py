"""A dispatch that may only write its report is no phantom, and its false block closes on that proof."""

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from test_gate_findings_bridge import PROJECT_A, PROJECT_B, _build_db, _insert_dispatch, _oi_rows

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import actor_class  # noqa: E402
import dispatch_start  # noqa: E402
import planning_cli  # noqa: E402
import track_reconciler  # noqa: E402
import tracks  # noqa: E402
from envelope_govern import _govern  # noqa: E402
from envelope_types import EnvelopeSpec, _AdapterResult  # noqa: E402
from lane_publication import collect_report  # noqa: E402
from governance_emit import emit_dispatch_receipt  # noqa: E402
from report_only import is_report_only  # noqa: E402

DID, TRACK = "plan-1", "feat-1"
FINDING = f"gate:phantom_guard:{DID}"
OWN = f".vnx/report/{DID}.md"
READ = {"path": "scripts/a.py", "access": "read"}
REPORT = ("# R\n\n## Summary\n\nThe plan was measured, written down and handed over to the operator for review.\n\n"
          "## Changes\n\nNone.\n\n## Verification\n\nRead the code.\n\n## Open Items\n\nNone.\n")


@pytest.mark.parametrize("paths", [
    [OWN], [f"./{OWN}:read_write", "scripts/a.py:read"], [{"path": OWN}, READ],
])
def test_report_only(paths):
    assert is_report_only(DID, paths)


@pytest.mark.parametrize("paths", [
    None, [], OWN, [READ], [f"{OWN}:read"], [f"{OWN}:write"], [OWN, OWN], [OWN, "scripts/a.py"],
    [OWN, "scripts/a.py:create"], [".vnx/report"], [f"{OWN}/"], [".vnx/report/*.md"], [f"/{OWN}"],
    [f".vnx/report/../report/{DID}.md"], [".vnx/report/plan-2.md"], [OWN, None], [OWN, {"path": 3}],
    [OWN, {"path": "x", "access": "unknown"}], [{"path": OWN, "access": None}],
])
def test_not_report_only(paths):
    assert not is_report_only(DID, paths)


@pytest.fixture()
def sd(tmp_path, monkeypatch):
    state = _build_db(tmp_path)
    monkeypatch.setenv("VNX_STATE_DIR", str(state))
    monkeypatch.setenv("VNX_DATA_DIR", str(state.parent))
    monkeypatch.setenv("VNX_PROJECT_ID", PROJECT_A)
    monkeypatch.delenv("VNX_OVERRIDE_PHANTOM_GUARD", raising=False)
    monkeypatch.setattr(actor_class, "derive", lambda: "t0")
    tracks.create_track(state, TRACK, PROJECT_A, "T", "G", phase="active")
    _insert_dispatch(state, DID, PROJECT_A, TRACK)
    return state


def _write_report(state, text):
    path = state.parent / "unified_reports" / f"{DID}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def _run_govern(state, paths, report):
    if report is not None:  # written during the attempt, whatever the clock says
        os.utime(_write_report(state, report), (4_000_000_000, 4_000_000_000))
    spec = EnvelopeSpec(dispatch_id=DID, terminal_id="T1", provider="claude", model="sonnet", instruction="plan",
                        role="backend-developer", pr_id=None, state_dir=state, data_dir=state.parent,
                        dispatch_paths=tuple(paths))
    result = _AdapterResult(returncode=0, completion_text="done", status="success")
    now = datetime.now(timezone.utc)
    _govern(spec, result, now, now, phantom_diff="")
    ledger = (state / "t0_receipts.ndjson").read_text().splitlines()
    return [r for r in map(json.loads, ledger) if r.get("phantom_rejected")], _oi_rows(state, TRACK, PROJECT_A)


def test_valid_report_is_no_phantom(sd):
    assert _run_govern(sd, [f"{OWN}:read_write"], REPORT) == ([], [])


def test_second_attempt_without_a_report_is_phantom(sd):
    source = sd.parent / "wt" / ".vnx" / "report" / f"{DID}.md"
    source.parent.mkdir(parents=True)
    source.write_text(REPORT)
    for path in (source, _write_report(sd, REPORT)):  # both left by attempt 1
        os.utime(path, (1_000_000_000, 1_000_000_000))
    collect_report(dispatch_id=DID, wt_path=sd.parent / "wt", data_dir=sd.parent,
                   attempt_started_at=datetime.now(timezone.utc))
    rejected, rows = _run_govern(sd, [f"{OWN}:read_write"], None)
    assert len(rejected) == 1 and "from before this attempt" in rejected[0]["phantom_reason"]
    assert len(rows) == 1 and not rows[0]["resolved_at"]


@pytest.mark.parametrize("report", [None, "# half a report\n"])
def test_missing_or_bad_report_stays_phantom(sd, report):
    rejected, rows = _run_govern(sd, [f"{OWN}:read_write"], report)
    assert len(rejected) == 1 and f"report {DID}.md" in rejected[0]["phantom_reason"]
    assert len(rows) == 1 and not rows[0]["resolved_at"]


def test_build_spec_stays_phantom_whatever_the_report_says(sd):
    rejected, rows = _run_govern(sd, ["scripts/a.py:read_write"], REPORT + "This dispatch was report-only.\n")
    assert len(rejected) == 1 and len(rows) == 1


SPEC = {"dispatch_id": DID, "track_id": TRACK, "project_id": PROJECT_A, "dispatch_paths": [{"path": OWN}, READ]}


NO_USAGE = dict(zip(("token_usage", "cost_usd"), ({}, None)))


def _governed(state, status="success", did=DID, extra=None):
    ledger = emit_dispatch_receipt(
        dispatch_id=did, terminal_id="T1", provider="claude", model="sonnet", pr_id=None, status=status,
        completion_pct=100, risk=0.0, findings=[], duration_seconds=1.0, **NO_USAGE,
        state_dir=state, receipt_kind="dispatch", lifecycle_v3=True)
    if extra:  # the writer has no project_id field; a line that names one is edited after it
        *head, last = ledger.read_text().splitlines()
        ledger.write_text("\n".join([*head, json.dumps({**json.loads(last), **extra})]) + "\n")


def _started(state, project=PROJECT_A, did=DID):
    """The door's own writer of the line, without a dispatch: dispatch_start._append_start_line."""
    handover = dispatch_start.Handover(project_id=project, dispatch_id=did, attempt=1, lifecycle_mode="v3",
                                       door_pid=1, door_started_at="x", started_at="2026-12-23T10:00:00Z",
                                       role="backend-developer")
    spec_file = state.parent / "staged-spec.json"
    spec_file.write_text("{}")
    dispatch_start._append_start_line(handover, role=handover.role, base_sha="abc1234", spec_bytes=spec_file.read_bytes(),
                                      target_slot=None, state_dir=state)


def _proof(state, spec=SPEC, report=REPORT, governed={}, started=(PROJECT_A,), tail=""):
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        present = {r[1] for r in conn.execute("PRAGMA table_info(dispatches)")}
        for column in {"output_ref", "output_kind"} - present:  # the reconciler reads both
            conn.execute(f"ALTER TABLE dispatches ADD COLUMN {column} TEXT")
        tracks.link_open_item(state, TRACK, PROJECT_A, FINDING, "blocks", "manual", conn=conn, event_sink=[])
    bundle = state.parent / "dispatches" / "completed" / DID
    bundle.mkdir(parents=True)
    (bundle / "dispatch-spec.json").write_text(json.dumps(spec))
    if report is not None:
        _write_report(state, report)
    for project in started:
        _started(state, project, governed.get("did", DID))
    _governed(state, **governed)
    with open(state / "t0_receipts.ndjson", "a") as fh:
        fh.write(tail)


def _resolve(state, *proof):
    return planning_cli.main(["objective", "resolve-finding", TRACK, "--finding", FINDING, *proof,
                              "--reason", "plan delivered", "--project-id", PROJECT_A, "--state-dir", str(state)])


def test_resolve_report_only_closes_and_unblocks(sd, monkeypatch):
    _proof(sd)
    track_reconciler.reconcile_track(sd, TRACK, PROJECT_A)
    assert planning_cli._track_blocks_promotion(sd, PROJECT_A, "d-next", TRACK)
    seen = []
    monkeypatch.setattr(tracks, "_emit_track_event", lambda _sd, *spec: seen.append(spec))
    assert _resolve(sd, "--report-only") == 0
    assert _oi_rows(sd, TRACK, PROJECT_A)[0]["resolution_reason"] == "report-only: plan delivered"
    assert [e[0] for e in seen].count("track_oi_closed") == 1
    assert not planning_cli._track_blocks_promotion(sd, PROJECT_A, "d-next", TRACK)


@pytest.mark.parametrize("proof,message", [
    ({"spec": {**SPEC, "dispatch_paths": [{"path": "scripts/a.py"}]}}, "not report-only"),
    ({"spec": {**SPEC, "track_id": "feat-other"}}, "does not name"),
    ({"spec": {**SPEC, "dispatch_id": "plan-2"}}, "does not name"),
    ({"spec": []}, "does not name"),
    ({"report": None}, "missing or unreadable"),
    ({"report": "# half\n"}, "fails the report contract"),
    ({"governed": {"status": "failed"}}, "no dispatch_governed receipt"),
    ({"governed": {"status": "unknown"}}, "no dispatch_governed receipt"),
    ({"governed": {"extra": {"status": None}}}, "no dispatch_governed receipt"),
    ({"governed": {"extra": {"project_id": PROJECT_B}}}, "no dispatch_governed receipt"),
    ({"governed": {"extra": {"project_id": None}}}, "no dispatch_governed receipt"),
    ({"governed": {"did": DID + "0"}}, "no dispatch_governed receipt"),
    ({"started": ()}, "no dispatch_started line"),
    ({"started": (PROJECT_B,)}, "of another project"),
    ({"started": (PROJECT_A, PROJECT_B)}, "of another project"),
    ({"tail": '{"event_type": "dispatch_governed", broken\n'}, "receipt ledger unreadable"),
])
def test_resolve_report_only_refuses(sd, capsys, proof, message):
    _proof(sd, **proof)
    assert _resolve(sd, "--report-only") == 1
    assert message in capsys.readouterr().err
    assert not _oi_rows(sd, TRACK, PROJECT_A)[0]["resolved_at"]


def test_resolve_report_only_refuses_a_worker(sd, monkeypatch, capsys):
    _proof(sd)
    monkeypatch.setattr(actor_class, "derive", lambda: "worker")
    assert _resolve(sd, "--report-only") == 1
    assert "may not resolve" in capsys.readouterr().err


@pytest.mark.parametrize("proof", [(), ("--report-only", "--pr", "7")])
def test_resolve_needs_exactly_one_proof(sd, proof):
    with pytest.raises(SystemExit):
        _resolve(sd, *proof)
