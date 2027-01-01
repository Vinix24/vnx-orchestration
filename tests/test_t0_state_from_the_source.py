"""A3a: the old sections are gone from the state of a T0, and its counts come from the source. Every id is invented."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "lib"), str(ROOT / "scripts" / "analysis")]

import build_project_status as bps
import build_t0_state as bts
import open_outcomes as oo
import pr_queue_state
import receipt_query as rq
import state_truth_audit as sta

PID, NEAR, TS = "proj-a", "proj-ab", "2026-10-05T11:30:00+00:00"
READINGS = ("plan-gate-x-1", "panel-x-synth-1", "plan-tiebreak-1", "review-cap-tiebreak-1")
RESEMBLES = ("panelist-1", "plan-gateway-1", "x-panel-1")
DIGEST = {"updated_at": TS, "summary": {"total_recommendations": 4, "critical_or_high_count": 1, "sections": {
    "operational_defects": 1, "prompt_config_tuning": 2, "governance_health": 1}}}
NO_ANSWER = {"absent": None, "empty": "", "corrupt": '{"items": [', "no_content": "{}", "another_shape": "[1]"}


def item(number, severity="blocker", status="open", **other):
    return {"id": f"OI-{number}", "title": f"Point {number}", "severity": severity, "status": status, **other}


def receipt(did, project=PID):
    return {"event_type": "task_complete", "status": "failed", "dispatch_id": did, "project_id": project, "timestamp": TS}


@pytest.fixture
def store(tmp_path, monkeypatch):
    state = tmp_path / "data" / "state"
    state.mkdir(parents=True)
    for name in ("pending", "active", "conflicts"):
        (tmp_path / "data" / "dispatches" / name).mkdir(parents=True)
    monkeypatch.setenv("VNX_PROJECT_ID", PID)
    monkeypatch.delenv("VNX_USE_CENTRAL_DB", raising=False)
    monkeypatch.setattr(pr_queue_state, "_get_open_prs", lambda project_root: ([], None))
    monkeypatch.setattr(pr_queue_state, "_get_merged_today", lambda project_root: ([], None, False))
    ledger = [receipt(one) for one in ("d-1", *READINGS, *RESEMBLES)] + [receipt("d-9", NEAR), receipt("panel-9", NEAR)]
    (state / "t0_receipts.ndjson").write_text("".join(json.dumps(one) + "\n" for one in ledger))
    (state / "t0_decision_log.jsonl").write_text(json.dumps({"note": "x"}) + "\n")
    (state / "open_items.json").write_text(json.dumps({"items": [
        item(1), item(2, "warn", project_id=PID), item(3, status="done"), item(4, project_id=NEAR), item(5, project_id=NEAR)]}))
    (state / "open_items_digest.json").write_text(json.dumps({"summary": {"open_count": 70, "blocker_count": 60}, "top_blockers": [item(6)]}))
    (state / "t0_quality_digest.json").write_text(json.dumps(DIGEST))
    (state / "progress_state.yaml").write_text("tracks:\n  A: {status: working, active_dispatch_id: d-old, current_gate: g}\n")
    (state / "panes.json").write_text("{}")
    return state


def build(state):
    """Build and write as the script does; returns what the state and the index say on disk."""
    made = bts.build_t0_state(state, state.parent / "dispatches")
    heavy = made.pop("_strategic_state_heavy", None)
    bts._write_atomic(state / "t0_state.json", made)
    assert bts._write_all_state_outputs(made, state, heavy, project_root=state.parent) is False
    return [json.loads((state / name).read_text()) for name in ("t0_state.json", "t0_index.json")]


def test_the_old_sections_are_gone(store):
    build(store)
    for name in ("t0_state.json", "t0_index.json", "t0_brief.json"):
        text = (store / name).read_text()
        assert "tracks" not in json.loads(text) and "uptime_seconds" not in text and "d-old" not in text, name


def test_a_reading_is_no_open_outcome_and_is_counted_apart(store):
    for section in (one["open_outcomes"] for one in build(store)):
        assert (section["total"], section.get("readings_left_out")) == (1 + len(RESEMBLES), len(READINGS))
        assert {one["dispatch_id"] for one in section["items"]} == {"d-1", *RESEMBLES}


def test_decide_on_a_reading_keeps_working(store):
    assert rq.main(["decide", READINGS[0], "accept", "--reason", "read", "--state-dir", str(store), "--project-id", PID]) == 0
    section = oo.build_open_outcomes(store, project_id=PID)
    assert (section["total"], section.get("readings_left_out")) == (1 + len(RESEMBLES), len(READINGS) - 1)


def test_open_items_come_from_the_source_and_not_from_the_digest(store):
    state, index = build(store)
    assert state["open_items"] == {"available": True, "open_count": 2, "blocker_count": 1,
                                   "top_blockers": [{"id": "OI-1", "title": "Point 1", "pr_id": None}]}
    assert index["queue"]["blocking_open_items"] == 1 and "open_items" not in index


def test_an_item_that_cannot_be_read_is_counted_as_unknown(store):
    (store / "open_items.json").write_text(json.dumps({"items": [item(1), item(2, status=None), item(3, "huge"), item(4, status="opne")]}))
    state, index = build(store)
    assert (state["open_items"]["open_count"], state["open_items"].get("unknown_count")) == (2, 3)
    assert index.get("open_items") == {"available": True, "unknown_count": 3}


@pytest.mark.parametrize("how", NO_ANSWER)
def test_a_source_without_an_answer_gives_a_reason_and_no_number(store, how):
    for name in ("open_items.json", "t0_quality_digest.json"):
        (store / name).unlink()
        if NO_ANSWER[how] is not None:
            (store / name).write_text(NO_ANSWER[how])
    state, index = build(store)
    for section in (state["open_items"], state["quality_digest"], index.get("open_items", {})):
        assert set(section) == {"available", "reason"} and section["available"] is False and section["reason"]
    assert index["queue"]["blocking_open_items"] is None
    assert "Open items (blockers): not measured (open_items.json" in bps.build_project_status(store)
    assert json.loads((store / "t0_brief.json").read_text())["open_items_summary"]["open_count"] is None


def test_a_good_quality_digest_is_read_with_its_time(store):
    section = build(store)[0]["quality_digest"]
    assert (section.get("available"), section["total_items"], section["generated_at"]) == (True, 4, TS)


def test_the_audit_finds_nothing_untrue_in_a_fresh_build(store):
    build(store)
    fields = {one["field"]: one for one in sta.audit(store, PID)["fields"]}
    assert [one for one in fields.values() if one["result"] == "untrue"] == []
    for name in ("t0_index.open_outcomes.total", "t0_index.queue.blocking_open_items", "t0_state.open_items.open_count",
                 "t0_state.quality_digest.total_items"):
        assert fields[name]["result"] == "true", fields[name]


def test_git_names_the_checkout_and_never_a_path(tmp_path, monkeypatch):
    main, tree = tmp_path / "repo", tmp_path / "trees" / "my-tree"

    def git(*args):
        subprocess.run(["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)
    main.mkdir()
    git("init", "-q"), git("commit", "-q", "--allow-empty", "-m", "one"), git("worktree", "add", "-q", str(tree))
    said = {}
    for folder in (main, tree, tmp_path / "gone"):
        monkeypatch.setattr(bts, "_PROJECT_ROOT", folder)
        said[folder.name] = bts._build_t0_index({"git_context": bts._build_git_context()}).get("git_checkout")
    assert said == {"repo": "main", "my-tree": "my-tree", "gone": "unknown"}
