"""`vnx objective closeout` (CG-1a): deliverables and open items on a real store per case;
checks 2 and 3 (pull requests, CI on main) are unmeasured until CG-1b."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_ROOT = Path(__file__).resolve().parent.parent
for _p in (_ROOT / "scripts" / "lib", _ROOT / "scripts", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import planning_cli  # noqa: E402
import track_closeout  # noqa: E402
import tracks as tracks_lib  # noqa: E402
from fixtures.closure_track_fixture import build_tracks_db  # noqa: E402

PROJECT = "proj-a"
TRACK = "trk"


def _build_state(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    build_tracks_db(state_dir)
    return state_dir


def _sql(state_dir: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    conn.execute("PRAGMA ignore_check_constraints = ON")  # the 0022 CHECK predates `withdrawn`
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _dispatch(state_dir: Path, dispatch_id: str, state: str, *, output_ref: Optional[str] = None,
              project: str = PROJECT, track: str = TRACK) -> None:
    _sql(state_dir,
         "INSERT INTO dispatches (dispatch_id, project_id, state, track, output_ref, output_kind) "
         "VALUES (?, ?, ?, ?, ?, ?)",
         (dispatch_id, project, state, track, output_ref, "pr" if output_ref else None))


def _event(state_dir: Path, dispatch_id: str, reason: Optional[str], project: str = PROJECT) -> None:
    _sql(state_dir,
         "INSERT INTO coordination_events (event_id, event_type, entity_id, reason, occurred_at, project_id) "
         "VALUES (?, 'deliverable_withdrawn', ?, ?, '2026-01-01T00:00:00Z', ?)",
         (f"e-{dispatch_id}-{reason}", dispatch_id, reason, project))


def _items(state_dir: Path, items: List[Dict[str, Any]]) -> None:
    (state_dir / "open_items.json").write_text(
        json.dumps({"schema_version": "1.0", "items": items, "next_id": 99}), encoding="utf-8")


def _track(state_dir: Path, track_id: str = TRACK, project: str = PROJECT, pr_ref: Optional[str] = None,
           phase: str = "queued") -> None:
    tracks_lib.create_track(state_dir, track_id, project, title=track_id, goal_state="g", phase=phase,
                            horizon="now")
    if pr_ref:
        _sql(state_dir, "UPDATE tracks SET pr_ref = ? WHERE track_id = ? AND project_id = ?",
             (pr_ref, track_id, project))


@pytest.fixture()
def state(tmp_path: Path) -> Path:
    """A track with one completed deliverable and one done item."""
    sd = _build_state(tmp_path)
    _track(sd)
    _dispatch(sd, "dlv-1", "completed", output_ref="pr:dlv-1")
    _items(sd, [{"id": "OI-1", "status": "done", "origin_dispatch_id": "dlv-1"}])
    return sd


def _closeout(sd: Path, track: str = TRACK, project: str = PROJECT) -> Dict[str, Any]:
    return track_closeout.run_closeout(sd, project, track)


def _by_name(result: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {c["name"]: c for c in result["checks"]}


def _detail(check: Dict[str, Any]) -> str:
    return " | ".join(f"{f['status']} {f['id']} {f['detail']}" for f in check["findings"])


def test_clean_track_is_exit_2_with_checks_2_and_3_unmeasured(state):
    result = _closeout(state)
    assert [c["status"] for c in result["checks"]] == ["pass", "unmeasured", "unmeasured", "pass"]
    by = _by_name(result)
    assert "not built yet (CG-1b)" in _detail(by["pull_requests"])
    assert "not built yet (CG-1b)" in _detail(by["ci_on_main"])
    assert result["exit_code"] == 2


def test_deliverable_not_completed_fails_naming_the_id(state):
    _dispatch(state, "dlv-2", "ready", output_ref="pr:dlv-2")
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "fail" and "dlv-2" in _detail(check)


@pytest.mark.parametrize("round_id", ["dlv-2-r2", "dlv-2-a"])
def test_failed_row_with_completed_later_round_passes_and_names_it(state, round_id):
    _dispatch(state, "dlv-2", "failed", output_ref="pr:dlv-2")
    _dispatch(state, round_id, "completed")
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "pass" and round_id in _detail(check)


@pytest.mark.parametrize("old_state", ["failed", "timed_out", "dead_letter"])
def test_failed_row_without_a_completed_round_fails(state, old_state):
    _dispatch(state, "dlv-2", old_state, output_ref="pr:dlv-2")
    _dispatch(state, "dlv-2-r2", "failed")
    _dispatch(state, "dlv-3-r2", "completed")  # a round of another deliverable
    _dispatch(state, "dlv-2-r0", "completed")  # not a round shape
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "fail" and "dlv-2" in _detail(check)


def test_withdrawn_with_reason_passes_and_without_reason_fails(state):
    _dispatch(state, "dlv-2", "withdrawn", output_ref="pr:dlv-2")
    assert _by_name(_closeout(state))["deliverables"]["status"] == "fail"
    _event(state, "dlv-2", "   ")
    _event(state, "dlv-2", "scope moved", project="other")
    assert _by_name(_closeout(state))["deliverables"]["status"] == "fail"
    _event(state, "dlv-2", "scope moved")
    check = _by_name(_closeout(state))["deliverables"]
    assert check["status"] == "pass" and "scope moved" in _detail(check)


def test_open_item_linked_to_track_fails_and_names_it(state):
    _items(state, [{"id": "OI-7", "status": "open"}])
    _sql(state, "INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
                "VALUES (?, ?, 'OI-7', 'related', 'manual')", (TRACK, PROJECT))
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "fail" and "OI-7" in _detail(check)


def test_open_item_created_by_a_track_dispatch_fails(state):
    _items(state, [{"id": "OI-8", "status": "open", "origin_dispatch_id": "dlv-1"},
                   {"id": "OI-9", "status": "open", "origin_dispatch_id": "unrelated"}])
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "fail" and "OI-8" in _detail(check) and "OI-9" not in _detail(check)


def test_open_item_linked_to_another_open_track_passes_but_not_to_a_done_one(state):
    _track(state, "other", pr_ref=None, phase="active")
    _track(state, "finished", pr_ref=None, phase="done")
    _items(state, [{"id": "OI-8", "status": "open", "origin_dispatch_id": "dlv-1"}])
    link = ("INSERT INTO track_open_items (track_id, project_id, oi_id, link_type, link_source) "
            "VALUES (?, ?, 'OI-8', 'related', 'manual')")
    _sql(state, link, ("finished", PROJECT))
    assert _by_name(_closeout(state))["open_items"]["status"] == "fail"
    _sql(state, link, ("other", PROJECT))
    check = _by_name(_closeout(state))["open_items"]
    assert check["status"] == "pass" and "other" in _detail(check)


@pytest.mark.parametrize("item,expected", [
    ({"status": "deferred", "closed_reason": "later track"}, "pass"),
    ({"status": "wontfix"}, "pass"),
    ({"status": "deferred"}, "fail"),
    ({"status": "deferred", "closed_reason": "  "}, "fail"),
    ({"status": "deferred", "closed_reason": None}, "fail"),
    ({"status": None}, "fail"),
    ({}, "fail"),
    ({"status": "mystery"}, "fail"),
])
def test_open_item_status_vocabulary(state, item, expected):
    _items(state, [{"id": "OI-5", "origin_dispatch_id": "dlv-1", **item}])
    assert _by_name(_closeout(state))["open_items"]["status"] == expected


def test_open_items_file_absent_or_corrupt_is_unmeasured(state):
    (state / "open_items.json").unlink()
    assert _by_name(_closeout(state))["open_items"]["status"] == "unmeasured"
    (state / "open_items.json").write_text("{not json", encoding="utf-8")
    assert _by_name(_closeout(state))["open_items"]["status"] == "unmeasured"


def test_open_item_of_another_project_is_not_read(state):
    _items(state, [{"id": "OI-2", "status": "open", "origin_dispatch_id": "dlv-1", "project_id": "other"}])
    assert _by_name(_closeout(state))["open_items"]["status"] == "pass"


def test_a_fail_outranks_unmeasured(state):
    _dispatch(state, "dlv-2", "ready", output_ref="pr:dlv-2")
    assert _closeout(state)["exit_code"] == 1


def test_unknown_track_exits_3(state):
    assert _closeout(state, track="nope")["exit_code"] == 3


def test_same_track_id_in_another_project_does_not_leak(state):
    _track(state, TRACK, project="proj-b", pr_ref="#99")
    _dispatch(state, "dlv-x", "failed", output_ref="pr:dlv-x", project="proj-b")
    _items(state, [{"id": "OI-1", "status": "done", "origin_dispatch_id": "dlv-1"},
                   {"id": "OI-3", "status": "open", "origin_dispatch_id": "dlv-x"}])
    by = _by_name(_closeout(state))
    assert by["deliverables"]["status"] == by["open_items"]["status"] == "pass"
    assert _closeout(state, project="proj-c")["exit_code"] == 3


def test_track_with_nothing_recorded_is_not_a_pass(tmp_path):
    sd = _build_state(tmp_path)
    _track(sd, pr_ref=None)
    _items(sd, [])
    result = _closeout(sd)
    by = _by_name(result)
    assert by["deliverables"]["status"] == "unmeasured" and "nothing was recorded" in _detail(by["deliverables"])
    assert result["exit_code"] == 2


def test_missing_store_raises_instead_of_reading_as_empty(tmp_path):
    with pytest.raises(track_closeout.CloseoutError):
        track_closeout.run_closeout(tmp_path / "nowhere", PROJECT, TRACK)


def _fingerprint(sd: Path) -> Dict[str, str]:
    return {str(p.relative_to(sd.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(sd.parent.rglob("*")) if p.is_file()}


def test_store_is_byte_identical_after_a_run(state):
    before = _fingerprint(state)
    _closeout(state)
    after = _fingerprint(state)
    assert {k: v for k, v in after.items() if v != before.get(k)} == {}
    assert after.keys() == before.keys()


def test_cli_text_json_and_exit_codes(state, capsys):
    base = ["objective", "closeout", TRACK, "--project-id", PROJECT, "--state-dir", str(state)]
    assert planning_cli.main(base) == 2
    out = capsys.readouterr().out
    assert "deliverables" in out and "dlv-1" in out and "exit 2" in out
    assert planning_cli.main(base + ["--json"]) == 2
    assert json.loads(capsys.readouterr().out)["exit_code"] == 2
    assert planning_cli.main(["objective", "closeout", "nope", "--project-id", PROJECT,
                              "--state-dir", str(state)]) == 3
    assert planning_cli.main(["objective", "closeout", TRACK, "--project-id", PROJECT,
                              "--state-dir", str(state.parent / "missing")]) == 2
    assert "nothing measured" in capsys.readouterr().err
