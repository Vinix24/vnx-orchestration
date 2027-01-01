"""Tests for _build_t0_index() and _write_detail_files() in build_t0_state.py (PR-5).

Covers:
  1. _build_t0_index returns ≤50 keys at top level
  2. Index has all required fields (schema, timestamp, queue, live_work, recent_receipts)
  3. _write_detail_files creates t0_detail/ with per-section files
  4. Detail files contain exactly the section content
  5. Index size in bytes <5KB (cheap-load constraint)
  6. Detail files NOT loaded when index is loaded (separate files, separate read paths)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
sys.path.insert(0, str(_REPO_ROOT / "scripts" / "lib"))

from build_t0_state import _build_t0_index, _write_detail_files, build_t0_state


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_full_state(
    *,
    branch: str = "main",
    head_commit: str = "abc1234 some message",
    terminal_count: int = 3,
    pending: int = 2,
    blocker_count: int = 5,
    receipts_count: int = 5,
) -> dict:
    terminals = {
        f"T{i}": {"status": "idle", "lease_expires_at": None, "track": "A"}
        for i in range(1, terminal_count + 1)
    }
    receipts = [
        {
            "terminal": f"T{i}",
            "status": "ok",
            "event_type": "task_complete",
            "timestamp": f"2026-04-28T00:00:0{i}Z",
            "dispatch_id": f"d-{i:04d}",
            "gate": None,
        }
        for i in range(receipts_count)
    ]
    return {
        "schema_version": "2.0",
        "generated_at": "2026-04-28T12:00:00+00:00",
        "staleness_seconds": 0,
        "git_context": {
            "branch": branch,
            "last_5_commits": [head_commit, "older1 msg", "older2 msg"],
            "uncommitted_changes": False,
        },
        "terminals": terminals,
        "queues": {
            "pending_count": pending,
            "completed_last_hour": 3,
            "conflict_count": 0,
        },
        "open_items": {
            "open_count": 12,
            "blocker_count": blocker_count,
            "top_blockers": [{"id": "OI-1", "title": "Critical bug"}],
        },
        "live_work": {
            "available": True,
            "live": [{"dispatch_id": "d-active-01", "state": "running",
                      "age_seconds": 600, "lock": "held", "pr": 77}],
            "starting": [],
            "stale": [{"dispatch_id": "d-zombie-01", "state": "delivering",
                       "age_seconds": 259200, "lock": "released"}],
            "unmeasured": [],
            "counts": {"live": 1, "starting": 0, "stale": 1, "unmeasured": 0},
            "open_prs": [{"number": 77, "dispatch_id": "d-active-01"}],
        },
        "recent_receipts": receipts,
        "quality_digest": {
            "operational_defects": 2,
            "total_items": 10,
            "generated_at": "2026-04-28T11:00:00Z",
        },
        "system_health": {
            "status": "healthy",
            "db_initialized": True,
            "uptime_seconds": 3600,
        },
        "_build_seconds": 1.42,
    }


# ---------------------------------------------------------------------------
# 1. _build_t0_index returns ≤50 keys at top level
# ---------------------------------------------------------------------------

class TestIndexKeyCount:
    def test_top_level_keys_at_most_50(self):
        state = _make_full_state()
        index = _build_t0_index(state)
        assert len(index) <= 50, (
            f"Index has {len(index)} top-level keys, expected ≤50; keys: {list(index)}"
        )

    def test_empty_state_still_within_50(self):
        index = _build_t0_index({})
        assert len(index) <= 50


# ---------------------------------------------------------------------------
# 2. Index has all required fields
# ---------------------------------------------------------------------------

_REQUIRED_FIELDS = ("schema", "timestamp", "queue", "live_work", "recent_receipts",
                    "git_branch", "git_head", "health",
                    "last_rebuild_seconds")


class TestIndexRequiredFields:
    def test_all_required_fields_present(self):
        index = _build_t0_index(_make_full_state())
        missing = [f for f in _REQUIRED_FIELDS if f not in index]
        assert not missing, f"Missing required fields: {missing}"

    def test_schema_value(self):
        index = _build_t0_index(_make_full_state())
        assert index["schema"] == "t0_index/1.11"

    def test_timestamp_from_generated_at(self):
        state = _make_full_state()
        index = _build_t0_index(state)
        assert index["timestamp"] == state["generated_at"]

    def test_git_branch(self):
        state = _make_full_state(branch="feat/my-feature")
        index = _build_t0_index(state)
        assert index["git_branch"] == "feat/my-feature"

    def test_git_head_7_chars(self):
        state = _make_full_state(head_commit="abc1234 some commit message")
        index = _build_t0_index(state)
        assert index["git_head"] == "abc1234"

    def test_index_carries_no_terminals(self):
        # D5: the headless lane uses no terminals; live work is live_work.
        assert "terminals" not in _build_t0_index(_make_full_state())

    def test_queue_has_three_subfields(self):
        index = _build_t0_index(_make_full_state())
        q = index["queue"]
        assert set(q) == {"pending", "open_prs", "blocking_open_items"}

    def test_queue_values_correct(self):
        state = _make_full_state(pending=3, blocker_count=7)
        index = _build_t0_index(state)
        assert index["queue"]["pending"] == 3
        assert index["queue"]["blocking_open_items"] == 7

    def test_recent_receipts_at_most_3(self):
        state = _make_full_state(receipts_count=10)
        index = _build_t0_index(state)
        assert len(index["recent_receipts"]) <= 3

    def test_recent_receipts_are_the_newest_three(self):
        # _build_recent_receipts returns newest-first; the index must keep the head.
        state = _make_full_state(receipts_count=0)
        state["recent_receipts"] = [
            {"dispatch_id": f"d-{n:02d}", "timestamp": f"2026-09-29T10:{59 - n:02d}:00Z"}
            for n in range(20)
        ]
        index = _build_t0_index(state)
        assert [r["dispatch_id"] for r in index["recent_receipts"]] == ["d-00", "d-01", "d-02"]

    def test_open_prs_counts_pr_queue_not_pr_progress(self):
        state = _make_full_state()
        state["pr_progress"] = {"in_progress": [], "total": 0, "completed": 0}
        state["pr_queue"] = {"open_prs": [{"number": 101}, {"number": 102}]}
        assert _build_t0_index(state)["queue"]["open_prs"] == 2

    def test_open_prs_zero_without_pr_queue(self):
        state = _make_full_state()
        state.pop("pr_queue", None)
        assert _build_t0_index(state)["queue"]["open_prs"] == 0

    def test_live_work_lists_live_and_stale_apart(self):
        live = _build_t0_index(_make_full_state())["live_work"]
        assert [i["dispatch_id"] for i in live["live"]] == ["d-active-01"]
        assert live["live"][0]["pr"] == 77
        assert [i["dispatch_id"] for i in live["stale"]] == ["d-zombie-01"]
        assert live["counts"] == {"live": 1, "starting": 0, "stale": 1, "unmeasured": 0}

    def test_last_rebuild_seconds(self):
        state = _make_full_state()
        index = _build_t0_index(state)
        assert index["last_rebuild_seconds"] == pytest.approx(1.42)

    def test_empty_state_no_crash(self):
        index = _build_t0_index({})
        assert index["schema"] == "t0_index/1.11"
        assert "terminals" not in index
        assert index["live_work"]["available"] is False
        assert index["recent_receipts"] == []


# ---------------------------------------------------------------------------
# 3. _write_detail_files creates t0_detail/ with per-section files
# ---------------------------------------------------------------------------

class TestWriteDetailFilesCreation:
    def test_creates_detail_dir(self, tmp_path):
        detail_dir = tmp_path / "t0_detail"
        assert not detail_dir.exists()
        _write_detail_files(_make_full_state(), detail_dir)
        assert detail_dir.is_dir()

    def test_creates_quality_digest_file(self, tmp_path):
        detail_dir = tmp_path / "t0_detail"
        _write_detail_files(_make_full_state(), detail_dir)
        assert (detail_dir / "quality_digest.json").exists()

    def test_creates_open_items_file(self, tmp_path):
        detail_dir = tmp_path / "t0_detail"
        _write_detail_files(_make_full_state(), detail_dir)
        assert (detail_dir / "open_items.json").exists()

    def test_skips_missing_sections(self, tmp_path):
        state = {"open_items": {"open_count": 1}}
        detail_dir = tmp_path / "t0_detail"
        manifest = _write_detail_files(state, detail_dir)
        assert "open_items" in manifest
        assert "quality_digest" not in manifest

    def test_returns_manifest_with_paths(self, tmp_path):
        detail_dir = tmp_path / "t0_detail"
        manifest = _write_detail_files(_make_full_state(), detail_dir)
        assert isinstance(manifest, dict)
        for key, path_str in manifest.items():
            assert Path(path_str).exists(), f"Manifest path for {key} does not exist: {path_str}"

    def test_no_tmp_files_left_behind(self, tmp_path):
        detail_dir = tmp_path / "t0_detail"
        _write_detail_files(_make_full_state(), detail_dir)
        tmp_files = list(detail_dir.glob("*.tmp.*"))
        assert tmp_files == [], f"Leftover tmp files: {tmp_files}"


# ---------------------------------------------------------------------------
# 4. Detail files contain exactly the section content
# ---------------------------------------------------------------------------

class TestDetailFileContent:
    def test_quality_digest_content_matches(self, tmp_path):
        state = _make_full_state()
        detail_dir = tmp_path / "t0_detail"
        _write_detail_files(state, detail_dir)
        on_disk = json.loads((detail_dir / "quality_digest.json").read_text())
        assert on_disk == state["quality_digest"]

    def test_open_items_content_matches(self, tmp_path):
        state = _make_full_state()
        detail_dir = tmp_path / "t0_detail"
        _write_detail_files(state, detail_dir)
        on_disk = json.loads((detail_dir / "open_items.json").read_text())
        assert on_disk == state["open_items"]


# ---------------------------------------------------------------------------
# 5. Index size in bytes <5KB
# ---------------------------------------------------------------------------

class TestIndexSizeConstraint:
    def test_index_under_5kb(self):
        state = _make_full_state(receipts_count=10, terminal_count=3)
        index = _build_t0_index(state)
        serialized = json.dumps(index, indent=2, default=str).encode("utf-8")
        assert len(serialized) < 5 * 1024, (
            f"Index is {len(serialized)} bytes, expected < 5120"
        )

    def test_index_written_to_disk_under_5kb(self, tmp_path):
        state = _make_full_state(receipts_count=10)
        index_path = tmp_path / "t0_index.json"
        index_path.write_text(
            json.dumps(_build_t0_index(state), indent=2, default=str),
            encoding="utf-8",
        )
        assert index_path.stat().st_size < 5 * 1024, (
            f"Index file is {index_path.stat().st_size} bytes, expected < 5120"
        )


# ---------------------------------------------------------------------------
# 6. Detail files NOT loaded when index is loaded (separate read paths)
# ---------------------------------------------------------------------------

class TestIndexDetailSeparation:
    def test_removed_sections_get_no_detail_file(self, tmp_path):
        # D8: feature_state and dispatch_register_events are gone from the
        # builder; a state that still carries them must not resurrect a file.
        state = _make_full_state()
        state["feature_state"] = {"source": "dispatch_register"}
        state["dispatch_register_events"] = [{"event": "dispatch_created"}]
        detail_dir = tmp_path / "t0_detail"
        manifest = _write_detail_files(state, detail_dir)
        assert "feature_state" not in manifest
        assert "dispatch_register_events" not in manifest
        assert not (detail_dir / "feature_state.json").exists()
        assert not (detail_dir / "dispatch_register.json").exists()

    def test_index_and_detail_are_separate_files(self, tmp_path):
        state = _make_full_state()
        index = _build_t0_index(state)
        detail_dir = tmp_path / "t0_detail"
        manifest = _write_detail_files(state, detail_dir)

        # Index read path: only reads the index dict (no detail sections)
        index_keys = set(index.keys())
        assert "quality_digest" not in index_keys
        assert "open_items" not in index_keys

        # Detail read path: only reads section files
        detail_keys = set(manifest.keys())
        assert "schema" not in detail_keys
        assert "terminals" not in detail_keys
        assert "queue" not in detail_keys

    def test_reading_index_without_detail_dir_is_possible(self, tmp_path):
        state = _make_full_state()
        index = _build_t0_index(state)
        # Index builds without needing t0_detail/ to exist
        assert index["schema"] == "t0_index/1.11"
        assert not (tmp_path / "t0_detail").exists()


# ---------------------------------------------------------------------------
# Integration: build_t0_state produces state compatible with both functions
# ---------------------------------------------------------------------------

class TestIntegrationWithBuildT0State:
    def test_build_t0_state_output_feeds_index(self, tmp_path, monkeypatch):
        from test_besluiten_adapter import populate_register
        populate_register(tmp_path / "register", 60, 8)
        monkeypatch.setattr("build_t0_state._besluiten_logdir", lambda: tmp_path / "register")
        state_dir = tmp_path / "state"
        dispatch_dir = tmp_path / "dispatches"
        state_dir.mkdir(parents=True)
        for sub in ("pending", "active", "conflicts"):
            (dispatch_dir / sub).mkdir(parents=True)

        state = build_t0_state(state_dir=state_dir, dispatch_dir=dispatch_dir)
        index = _build_t0_index(state)

        assert index["schema"] == "t0_index/1.11"
        assert len(index) <= 50
        serialized = json.dumps(index, indent=2, default=str).encode("utf-8")
        assert index["besluiten"]["geldig"] == 60 and len(json.dumps(index["besluiten"])) <= 400
        assert len(serialized) < 5 * 1024

    def test_build_t0_state_output_feeds_detail_files(self, tmp_path):
        state_dir = tmp_path / "state"
        dispatch_dir = tmp_path / "dispatches"
        state_dir.mkdir(parents=True)
        for sub in ("pending", "active", "conflicts"):
            (dispatch_dir / sub).mkdir(parents=True)

        state = build_t0_state(state_dir=state_dir, dispatch_dir=dispatch_dir)
        detail_dir = tmp_path / "t0_detail"
        manifest = _write_detail_files(state, detail_dir)

        assert isinstance(manifest, dict)
        for key, path_str in manifest.items():
            assert Path(path_str).exists(), f"{key} detail file not found: {path_str}"


# ---------------------------------------------------------------------------
# 7. queue.open_prs is null, never 0, when the open-PR read failed (P5)
# ---------------------------------------------------------------------------

class TestOpenPrsWhenTheReadFailed:
    _REASON = "rc=4: " + "x" * 120

    def _state(self, pr_queue):
        state = _make_full_state()
        state["pr_queue"] = pr_queue
        return state

    def test_unavailable_section_gives_null_and_the_reason(self):
        index = _build_t0_index(self._state({"available": False, "reason": self._REASON, "open_prs": []}))
        assert index["queue"]["open_prs"] is None
        assert index["pr_queue_unavailable"] == self._REASON

    def test_available_section_gives_the_count_and_no_marker(self):
        index = _build_t0_index(self._state({"available": True, "reason": None, "open_prs": [{"number": 1}]}))
        assert index["queue"]["open_prs"] == 1
        assert "pr_queue_unavailable" not in index

    def test_available_and_empty_is_zero(self):
        index = _build_t0_index(self._state({"available": True, "reason": None, "open_prs": []}))
        assert index["queue"]["open_prs"] == 0

    def test_index_with_the_marker_stays_under_5kb(self):
        state = self._state({"available": False, "reason": self._REASON, "open_prs": []})
        serialized = json.dumps(_build_t0_index(state), indent=2, default=str).encode("utf-8")
        assert len(serialized) < 5120


# ---------------------------------------------------------------------------
# pr_chains (RA-1d)
# ---------------------------------------------------------------------------

class TestPrChains:
    def test_the_section_is_in_the_state_and_the_short_form_in_the_index(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
        (tmp_path / "state" / "pr_carry").mkdir(parents=True)
        for number in range(1, 8):
            (tmp_path / "state" / "pr_carry" / f"{number}.json").write_text("{half")
        monkeypatch.setattr("build_t0_state._central_state_dir_for", lambda _dir: None)
        monkeypatch.setattr("build_t0_state._build_pr_queue_section", lambda _dir: {"available": False})
        state = build_t0_state(tmp_path / "state", tmp_path / "dispatches")
        assert state["pr_chains"]["counts"] == {"state_unreadable": 7}
        short = _build_t0_index(state)["pr_chains"]
        assert len(short["items"]) == 5 and short["more"] == 2
        assert short["items"][0] == {"pr": 1, "code": "state_unreadable"}

    def test_a_fault_in_the_reader_is_named_and_the_build_is_complete(self, tmp_path, monkeypatch):
        monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")

        def boom(*_args):
            raise PermissionError("no access")

        monkeypatch.setattr("pr_carry.waiting_chains", boom)
        state = build_t0_state(tmp_path / "state", tmp_path / "dispatches")
        assert state["pr_chains"] == {"available": False, "reason": "PermissionError: no access"}
        assert "pr_queue" in state and "system_health" in state
        assert _build_t0_index(state)["pr_chains"] == state["pr_chains"]
