"""`vnx objective resolve-finding`: a phantom_guard block clears only on a merged PR of the same track."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from test_gate_findings_bridge import PROJECT_A, PROJECT_B, _build_db, _insert_dispatch, _oi_rows

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import actor_class  # noqa: E402
import planning_cli  # noqa: E402
import track_reconciler  # noqa: E402
import tracks  # noqa: E402

TRACK, FINDING = "feat-1", "gate:phantom_guard:d-failed"
RECEIPT = {"event_type": "pr_merged", "conclusion": "merged", "project_id": PROJECT_A, "pr_number": 7,
           "dispatch_id": "d-landed", "merge_sha": "abc123def4560", "timestamp": "2999-01-01T00:00:00Z"}


@pytest.fixture()
def sd(tmp_path, monkeypatch):
    state = _build_db(tmp_path)
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        present = {r[1] for r in conn.execute("PRAGMA table_info(dispatches)")}
        for column in {"output_ref", "output_kind"} - present:  # the reconciler reads both; test order decides which exist
            conn.execute(f"ALTER TABLE dispatches ADD COLUMN {column} TEXT")
    monkeypatch.setattr(actor_class, "derive", lambda: "t0")
    for project in (PROJECT_A, PROJECT_B):
        tracks.create_track(state, TRACK, project, "T", "G", phase="active")
        _insert_dispatch(state, "d-landed", project, TRACK)
        with sqlite3.connect(state / "runtime_coordination.db") as conn:
            tracks.link_open_item(state, TRACK, project, FINDING, "blocks", "manual", conn=conn, event_sink=[])
    _insert_dispatch(state, "d-elsewhere", PROJECT_A, "feat-other")
    _ledger(state, RECEIPT)
    return state


def _ledger(state, receipt):
    (state / "t0_receipts.ndjson").write_text(json.dumps(receipt) + "\n")


def _run(state, finding=FINDING, reason="landed"):
    return planning_cli.main(["objective", "resolve-finding", TRACK, "--finding", finding, "--pr", "7",
                              "--reason", reason, "--project-id", PROJECT_A, "--state-dir", str(state)])


def _closed_events(monkeypatch):
    seen = []
    monkeypatch.setattr(tracks, "_emit_track_event", lambda _sd, *spec: seen.append(spec))
    return seen


def test_happy_path_clears_row_and_promote_check(sd, monkeypatch):
    track_reconciler.reconcile_track(sd, TRACK, PROJECT_A)
    assert planning_cli._track_blocks_promotion(sd, PROJECT_A, "d-next", TRACK)
    seen = _closed_events(monkeypatch)
    assert _run(sd) == 0
    row = _oi_rows(sd, TRACK, PROJECT_A)[0]
    assert row["resolved_at"] and row["resolution_reason"] == "PR #7 merged abc123def: landed"
    closed = [e for e in seen if e[0] == "track_oi_closed"]
    assert len(closed) == 1 and closed[0][1:4] == (TRACK, PROJECT_A, "t0")
    assert not planning_cli._track_blocks_promotion(sd, PROJECT_A, "d-next", TRACK)
    assert _oi_rows(sd, TRACK, PROJECT_B)[0]["resolved_at"] is None  # same ids, other project


def _refused(sd, monkeypatch, capsys, message, **kw):
    before, seen = _oi_rows(sd, TRACK, PROJECT_A), _closed_events(monkeypatch)
    assert _run(sd, **kw) != 0
    err = capsys.readouterr().err
    assert message in err and err.count("\n") == 1
    assert _oi_rows(sd, TRACK, PROJECT_A) == before and seen == []


@pytest.mark.parametrize("kw,message", [
    ({"reason": "  "}, "--reason is required"),
    ({"finding": "gate:pre_merge_gate:d-failed"}, "not of the form"),
    ({"finding": "OI-PLAN-feat-1"}, "not of the form"),
    ({"finding": "OI-42"}, "not of the form"),
    ({"finding": "gate:phantom_guard:../x"}, "not of the form"),
    ({"finding": "gate:phantom_guard:d-unknown"}, "no blocks row"),
])
def test_refused_arguments(sd, monkeypatch, capsys, kw, message):
    _refused(sd, monkeypatch, capsys, message, **kw)


def test_refused_when_already_resolved(sd, monkeypatch, capsys):
    tracks.unlink_open_item(sd, TRACK, PROJECT_A, FINDING, "blocks", reason="earlier")
    _refused(sd, monkeypatch, capsys, "already resolved")


@pytest.mark.parametrize("patch,message", [
    ({"project_id": PROJECT_B}, "no pr_merged receipt"),
    ({"pr_number": 8}, "no pr_merged receipt"),
    ({"conclusion": None}, "no pr_merged receipt"),
    ({"conclusion": "unknown"}, "no pr_merged receipt"),
    ({"dispatch_id": "d-elsewhere"}, "not a dispatch of track"),
    ({"dispatch_id": None}, "not a dispatch of track"),
    ({"timestamp": "2000-01-01T00:00:00Z"}, "no merge readably later"),
    ({"timestamp": None}, "no merge readably later"),
    ({"timestamp": "garbage"}, "no merge readably later"),
    ({"merge_sha": None}, "no valid merge_sha"),
    ({"merge_sha": "unknown"}, "no valid merge_sha"),
])
def test_refused_on_evidence(sd, monkeypatch, capsys, patch, message):
    _ledger(sd, {**RECEIPT, **patch})
    _refused(sd, monkeypatch, capsys, message)


def test_times_are_compared_parsed(sd, monkeypatch, capsys):
    with sqlite3.connect(sd / "runtime_coordination.db") as conn:
        conn.execute("UPDATE track_open_items SET linked_at = '2999-01-01T00:00:00.500Z'")
    _refused(sd, monkeypatch, capsys, "no merge readably later")  # as strings, '00Z' sorts after '00.500Z'


@pytest.mark.parametrize("content", [None, '{"event_type": "pr_merged", broken\n'])
def test_refused_on_unreadable_ledger(sd, monkeypatch, capsys, content):
    ledger = sd / "t0_receipts.ndjson"
    ledger.unlink()
    if content:
        ledger.write_text(json.dumps(RECEIPT) + "\n" + content)
    _refused(sd, monkeypatch, capsys, "receipt ledger unreadable")


@pytest.mark.parametrize("actor", ["worker", "automation", "unknown"])
def test_refused_actor(sd, monkeypatch, capsys, actor):
    monkeypatch.setattr(actor_class, "derive", lambda: actor)
    _refused(sd, monkeypatch, capsys, f"actor class {actor!r} may not")


def test_failed_status_refresh_is_visible(sd, monkeypatch, capsys):
    def boom(*_a, **_k):
        raise RuntimeError("reconciler down")
    monkeypatch.setattr(track_reconciler, "reconcile_track", boom)
    assert _run(sd) == 0
    assert "track status was not refreshed (RuntimeError: reconciler down)" in capsys.readouterr().err


@pytest.mark.parametrize("name,writer,message", [
    ("_emit_track_event", lambda *_a: open("/"), "audit event not written (IsADirectoryError"),
    ("unlink_open_item", lambda *_a, **_k: None, "produced no audit event"),
])
def test_no_audit_event_commits_nothing(sd, monkeypatch, capsys, name, writer, message):
    track_reconciler.reconcile_track(sd, TRACK, PROJECT_A)
    with monkeypatch.context() as broken:
        broken.setattr(tracks, name, writer)
        assert _run(sd) == 1
    err = capsys.readouterr().err
    assert message in err and "No change made." in err
    assert _oi_rows(sd, TRACK, PROJECT_A)[0]["resolved_at"] is None
    assert planning_cli._track_blocks_promotion(sd, PROJECT_A, "d-next", TRACK)
    seen = _closed_events(monkeypatch)
    assert _run(sd) == 0
    assert _oi_rows(sd, TRACK, PROJECT_A)[0]["resolved_at"]
    assert [e[0] for e in seen].count("track_oi_closed") == 1


class _CommitFails(sqlite3.Connection):
    def commit(self):
        raise sqlite3.OperationalError("disk I/O error")


def test_commit_failure_after_the_event_is_replayable(sd, monkeypatch, capsys):
    seen, real = _closed_events(monkeypatch), sqlite3.connect
    with monkeypatch.context() as broken:  # only the command's own mode=rw connection
        broken.setattr(sqlite3, "connect", lambda db, *a, **k: real(
            db, *a, **k, **({"factory": _CommitFails} if "mode=rw" in str(db) else {})))
        assert _run(sd) == 1
    err = capsys.readouterr().err
    assert "track_oi_closed was written" in err and "again to complete" in err and "No change made" not in err
    assert [e[0] for e in seen] == ["track_oi_closed"] and _oi_rows(sd, TRACK, PROJECT_A)[0]["resolved_at"] is None
    assert _run(sd) == 0 and _oi_rows(sd, TRACK, PROJECT_A)[0]["resolved_at"]


def test_event_is_written_before_the_commit(sd, monkeypatch):
    seen = []
    def spy(_sd, event_type, *_spec):
        if event_type == "track_oi_closed":
            seen.append(_oi_rows(sd, TRACK, PROJECT_A)[0]["resolved_at"])
    monkeypatch.setattr(tracks, "_emit_track_event", spy)
    assert _run(sd) == 0 and seen == [None]
