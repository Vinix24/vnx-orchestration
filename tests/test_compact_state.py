"""Tests for scripts/compact_state.py — state file rotation and compaction."""
from __future__ import annotations

import datetime
import fcntl
import gzip
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Make scripts/ importable
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
if str(_SCRIPTS_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR / "lib"))

import compact_state as cs
import ndjson_hash_chain as nhc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ndjson_line(timestamp: float, extra: str = "") -> str:
    return json.dumps({"timestamp": timestamp, "data": extra}) + "\n"


def _iso(days_ago: float) -> str:
    ts = datetime.datetime.now(tz=datetime.timezone.utc) - datetime.timedelta(days=days_ago)
    return ts.isoformat()


def _read_archive(archive_path: Path) -> list[str]:
    with gzip.open(archive_path, "rt", encoding="utf-8") as f:
        return [l for l in f.read().splitlines() if l.strip()]


def _setup_state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    return state


# ---------------------------------------------------------------------------
# intelligence_archive tests
# ---------------------------------------------------------------------------

class TestIntelligenceArchive:
    def test_rotation_archives_old_keeps_recent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Synthetic 100MB+ file: lines >7d old are archived; <7d lines stay live."""
        monkeypatch.setattr(cs, "INTELLIGENCE_ARCHIVE_MIN_MB", 0)

        state = _setup_state(tmp_path)
        live = state / "t0_intelligence_archive.ndjson"

        now = time.time()
        old_ts = now - 8 * 86400   # 8 days ago
        new_ts = now - 1 * 86400   # 1 day ago

        # Each line ~10KB; 5000 old + 5000 new ≈ 100MB synthetic file
        padding = "x" * 9900
        old_lines = [_make_ndjson_line(old_ts + i * 0.001, padding) for i in range(5000)]
        new_lines = [_make_ndjson_line(new_ts + i * 0.001, padding) for i in range(5000)]
        live.write_text("".join(old_lines + new_lines), encoding="utf-8")

        rc = cs.compact_intelligence_archive(state)

        assert rc == 0

        archives = list((state / "archive").glob("t0_intelligence_archive_*.ndjson.gz"))
        assert len(archives) == 1, "exactly one archive created"

        archived = _read_archive(archives[0])
        assert len(archived) == 5000, f"expected 5000 archived lines, got {len(archived)}"

        live_lines = [l for l in live.read_text().splitlines() if l.strip()]
        assert len(live_lines) == 5000, f"expected 5000 live lines, got {len(live_lines)}"

        # Confirm live lines are all recent
        for raw in live_lines:
            record = json.loads(raw)
            assert record["timestamp"] >= now - 7 * 86400

    def test_skip_below_threshold(self, tmp_path: Path) -> None:
        """Files below 50MB threshold are not rotated."""
        state = _setup_state(tmp_path)
        live = state / "t0_intelligence_archive.ndjson"
        live.write_text(_make_ndjson_line(time.time() - 10 * 86400), encoding="utf-8")

        rc = cs.compact_intelligence_archive(state)

        assert rc == 0
        assert not (state / "archive").exists() or not list((state / "archive").glob("*.gz"))

    def test_skip_when_file_absent(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        rc = cs.compact_intelligence_archive(state)
        assert rc == 0

    def test_skip_when_all_records_fresh(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cs, "INTELLIGENCE_ARCHIVE_MIN_MB", 0)

        state = _setup_state(tmp_path)
        live = state / "t0_intelligence_archive.ndjson"
        now = time.time()
        live.write_text("".join(_make_ndjson_line(now - i) for i in range(100)), encoding="utf-8")

        rc = cs.compact_intelligence_archive(state)

        assert rc == 0
        archive_dir = state / "archive"
        assert not archive_dir.exists() or not list(archive_dir.glob("*.gz"))


# ---------------------------------------------------------------------------
# receipts tests
# ---------------------------------------------------------------------------

class TestReceipts:
    def test_15000_lines_leaves_10000_archives_5000(self, tmp_path: Path) -> None:
        """15000-line receipts file: 10000 newest retained; 5000 oldest archived."""
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"

        lines = [json.dumps({"seq": i, "timestamp": i}) + "\n" for i in range(15_000)]
        live.write_text("".join(lines), encoding="utf-8")

        rc = cs.compact_receipts(state)

        assert rc == 0

        archives = list((state / "archive").glob("t0_receipts_*.ndjson.gz"))
        assert len(archives) == 1

        archived = _read_archive(archives[0])
        assert len(archived) == 5_000, f"expected 5000 archived, got {len(archived)}"

        # Oldest 5000 are archived (seq 0..4999)
        assert json.loads(archived[0])["seq"] == 0
        assert json.loads(archived[-1])["seq"] == 4_999

        live_lines = [l for l in live.read_text().splitlines() if l.strip()]
        assert len(live_lines) == 10_000

        # Newest 10000 retained (seq 5000..14999)
        assert json.loads(live_lines[0])["seq"] == 5_000
        assert json.loads(live_lines[-1])["seq"] == 14_999

    def test_within_cap_no_rotation(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        lines = [json.dumps({"seq": i}) + "\n" for i in range(500)]
        live.write_text("".join(lines))

        rc = cs.compact_receipts(state)

        assert rc == 0
        assert not list((state / "archive").glob("*.gz")) if not (state / "archive").exists() else not list((state / "archive").glob("*.gz"))

    def test_skip_when_file_absent(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        assert cs.compact_receipts(state) == 0

    def test_atomic_write_preserves_existing_on_verify(self, tmp_path: Path) -> None:
        """After rotation the live file is a complete, valid file (not corrupted)."""
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        lines = [json.dumps({"seq": i}) + "\n" for i in range(12_000)]
        live.write_text("".join(lines))

        rc = cs.compact_receipts(state)
        assert rc == 0

        retained = [json.loads(l) for l in live.read_text().splitlines() if l.strip()]
        assert len(retained) == 10_000
        assert retained[0]["seq"] == 2_000


# ---------------------------------------------------------------------------
# open_items_digest tests
# ---------------------------------------------------------------------------

class TestOpenItemsDigest:
    def _make_digest(self, state: Path, entries: list[dict]) -> Path:
        digest_file = state / "open_items_digest.json"
        digest = {
            "summary": {"open_count": len(entries)},
            "recent_closures": entries,
            "open_items": [],
            "last_updated": datetime.datetime.now(tz=datetime.timezone.utc).isoformat(),
            "digest_generated": datetime.datetime.now(tz=datetime.timezone.utc).isoformat(),
        }
        digest_file.write_text(json.dumps(digest, indent=2))
        return digest_file

    def test_mixed_dates_only_fresh_retained(self, tmp_path: Path) -> None:
        """Entries with last_updated >30d are evicted; fresh entries remain."""
        state = _setup_state(tmp_path)

        entries = [
            {"id": "OI-001", "title": "Very old", "last_updated": _iso(45)},
            {"id": "OI-002", "title": "Exactly old", "last_updated": _iso(31)},
            {"id": "OI-003", "title": "Fresh", "last_updated": _iso(5)},
            {"id": "OI-004", "title": "No date"},  # no last_updated → keep
            {"id": "OI-005", "title": "Very fresh", "last_updated": _iso(0)},
        ]
        digest_file = self._make_digest(state, entries)

        rc = cs.compact_open_items_digest(state)

        assert rc == 0
        result = json.loads(digest_file.read_text())
        remaining_ids = [e["id"] for e in result["recent_closures"]]

        assert "OI-001" not in remaining_ids, "45d-old entry should be evicted"
        assert "OI-002" not in remaining_ids, "31d-old entry should be evicted"
        assert "OI-003" in remaining_ids, "5d-old entry should be retained"
        assert "OI-004" in remaining_ids, "no-date entry should be retained"
        assert "OI-005" in remaining_ids, "fresh entry should be retained"

    def test_all_fresh_no_mutation(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        entries = [
            {"id": "OI-001", "title": "Fresh", "last_updated": _iso(1)},
        ]
        digest_file = self._make_digest(state, entries)
        original = digest_file.read_text()

        rc = cs.compact_open_items_digest(state)

        assert rc == 0
        # File should not have been mutated (no-op)
        assert digest_file.read_text() == original

    def test_skip_when_file_absent(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        assert cs.compact_open_items_digest(state) == 0

    def test_schema_preserved(self, tmp_path: Path) -> None:
        """Top-level scalar fields and other list keys are preserved after eviction."""
        state = _setup_state(tmp_path)
        entries = [
            {"id": "OI-001", "title": "Stale", "last_updated": _iso(60)},
            {"id": "OI-002", "title": "Fresh", "last_updated": _iso(2)},
        ]
        digest_file = self._make_digest(state, entries)

        rc = cs.compact_open_items_digest(state)
        assert rc == 0

        result = json.loads(digest_file.read_text())
        assert "summary" in result
        assert "open_items" in result
        assert "last_updated" in result
        assert "digest_generated" in result


# ---------------------------------------------------------------------------
# Dry-run tests
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_intelligence_archive_dry_run_no_mutation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cs, "INTELLIGENCE_ARCHIVE_MIN_MB", 0)

        state = _setup_state(tmp_path)
        live = state / "t0_intelligence_archive.ndjson"
        now = time.time()
        content = "".join(_make_ndjson_line(now - 10 * 86400) for _ in range(10))
        live.write_text(content)
        original = live.read_text()

        rc = cs.compact_intelligence_archive(state, dry_run=True)

        assert rc == 0
        assert live.read_text() == original, "dry-run must not mutate live file"
        assert not (state / "archive").exists() or not list((state / "archive").glob("*.gz"))

    def test_receipts_dry_run_no_mutation(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        lines = [json.dumps({"seq": i}) + "\n" for i in range(12_000)]
        content = "".join(lines)
        live.write_text(content)

        rc = cs.compact_receipts(state, dry_run=True)

        assert rc == 0
        assert live.read_text() == content, "dry-run must not mutate live file"
        assert not (state / "archive").exists() or not list((state / "archive").glob("*.gz"))

    def test_open_items_digest_dry_run_no_mutation(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        entries = [{"id": "OI-001", "title": "Stale", "last_updated": _iso(60)}]
        digest = {"recent_closures": entries, "summary": {}}
        digest_file = state / "open_items_digest.json"
        digest_file.write_text(json.dumps(digest))
        original = digest_file.read_text()

        rc = cs.compact_open_items_digest(state, dry_run=True)

        assert rc == 0
        assert digest_file.read_text() == original, "dry-run must not mutate digest"


# ---------------------------------------------------------------------------
# Idempotency tests
# ---------------------------------------------------------------------------

class TestIdempotency:
    def test_intelligence_archive_second_run_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Second run is a no-op: today's archive already exists."""
        monkeypatch.setattr(cs, "INTELLIGENCE_ARCHIVE_MIN_MB", 0)

        state = _setup_state(tmp_path)
        live = state / "t0_intelligence_archive.ndjson"
        now = time.time()
        old_ts = now - 10 * 86400
        content = "".join(_make_ndjson_line(old_ts + i) for i in range(20))
        live.write_text(content)

        # First run
        rc1 = cs.compact_intelligence_archive(state)
        assert rc1 == 0

        live_after_1 = live.read_text()
        archives_after_1 = list((state / "archive").glob("*.gz"))
        assert len(archives_after_1) == 1

        # Second run
        rc2 = cs.compact_intelligence_archive(state)
        assert rc2 == 0

        assert live.read_text() == live_after_1, "live file unchanged on 2nd run"
        archives_after_2 = list((state / "archive").glob("*.gz"))
        assert len(archives_after_2) == 1, "no new archive created on 2nd run"

    def test_receipts_second_run_noop(self, tmp_path: Path) -> None:
        """Second run is a no-op: today's archive exists OR file is within cap."""
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        lines = [json.dumps({"seq": i}) + "\n" for i in range(15_000)]
        live.write_text("".join(lines))

        rc1 = cs.compact_receipts(state)
        assert rc1 == 0

        live_after_1 = live.read_text()
        archives_1 = list((state / "archive").glob("*.gz"))
        assert len(archives_1) == 1

        rc2 = cs.compact_receipts(state)
        assert rc2 == 0

        assert live.read_text() == live_after_1, "live file unchanged on 2nd run"
        archives_2 = list((state / "archive").glob("*.gz"))
        assert len(archives_2) == 1, "no new archive on 2nd run"

    def test_open_items_digest_second_run_noop(self, tmp_path: Path) -> None:
        """After eviction, second run finds no stale entries and is a no-op."""
        state = _setup_state(tmp_path)
        entries = [
            {"id": "OI-001", "title": "Old", "last_updated": _iso(40)},
            {"id": "OI-002", "title": "Fresh", "last_updated": _iso(3)},
        ]
        digest_file = state / "open_items_digest.json"
        digest_file.write_text(json.dumps({"recent_closures": entries}))

        rc1 = cs.compact_open_items_digest(state)
        assert rc1 == 0

        content_after_1 = digest_file.read_text()
        remaining = json.loads(content_after_1)["recent_closures"]
        assert len(remaining) == 1  # only fresh entry

        rc2 = cs.compact_open_items_digest(state)
        assert rc2 == 0

        assert digest_file.read_text() == content_after_1, "file unchanged on 2nd run"


# ---------------------------------------------------------------------------
# Regression: Finding 1 — recent_closures eviction via closed_at / digest fallback
# ---------------------------------------------------------------------------

class TestRecentClosuresEviction:
    """Regression tests for compact_state.py:241 — _is_stale() must handle entries that
    carry no last_updated field, which is the production shape of recent_closures entries."""

    def test_evicts_entry_with_old_closed_at(self, tmp_path: Path) -> None:
        """recent_closures entries with closed_at >30d are evicted."""
        state = _setup_state(tmp_path)
        digest_file = state / "open_items_digest.json"
        digest = {
            "recent_closures": [
                {"id": "C-001", "title": "Old closure", "closed_at": _iso(45)},
                {"id": "C-002", "title": "Fresh closure", "closed_at": _iso(5)},
            ],
            "digest_generated": _iso(0),
        }
        digest_file.write_text(json.dumps(digest))

        rc = cs.compact_open_items_digest(state)

        assert rc == 0
        result = json.loads(digest_file.read_text())
        ids = [e["id"] for e in result["recent_closures"]]
        assert "C-001" not in ids, "45d-old closure (closed_at) should be evicted"
        assert "C-002" in ids, "5d-old closure (closed_at) should be retained"

    def test_evicts_no_timestamp_entry_when_digest_is_old(self, tmp_path: Path) -> None:
        """Entries without any per-entry timestamp use digest_generated as fallback.
        This is the exact production shape before closed_at was added to the schema."""
        state = _setup_state(tmp_path)
        digest_file = state / "open_items_digest.json"
        # Old format: {id, title, closed_reason} — no timestamp fields at all
        digest = {
            "recent_closures": [
                {"id": "C-001", "title": "Old (no ts)", "closed_reason": "done"},
                {"id": "C-002", "title": "Also old (no ts)", "closed_reason": "done"},
            ],
            "digest_generated": _iso(45),
        }
        digest_file.write_text(json.dumps(digest))

        rc = cs.compact_open_items_digest(state)

        assert rc == 0
        result = json.loads(digest_file.read_text())
        ids = [e["id"] for e in result["recent_closures"]]
        assert "C-001" not in ids, "no-ts entry with stale digest_generated must be evicted"
        assert "C-002" not in ids, "no-ts entry with stale digest_generated must be evicted"

    def test_retains_no_timestamp_entry_when_digest_is_fresh(self, tmp_path: Path) -> None:
        """Entries without per-entry timestamp are retained when digest_generated is recent."""
        state = _setup_state(tmp_path)
        digest_file = state / "open_items_digest.json"
        digest = {
            "recent_closures": [
                {"id": "C-001", "title": "No ts but fresh digest", "closed_reason": "done"},
            ],
            "digest_generated": _iso(1),
        }
        digest_file.write_text(json.dumps(digest))
        original = digest_file.read_text()

        rc = cs.compact_open_items_digest(state)

        assert rc == 0
        assert digest_file.read_text() == original, "no-op: fresh digest_generated keeps no-ts entry"

    def test_evicts_entry_with_old_updated_at(self, tmp_path: Path) -> None:
        """recent_closures entries with updated_at (legacy fallback) are also evicted."""
        state = _setup_state(tmp_path)
        digest_file = state / "open_items_digest.json"
        digest = {
            "recent_closures": [
                {"id": "C-001", "title": "Old via updated_at", "updated_at": _iso(35)},
                {"id": "C-002", "title": "Fresh via updated_at", "updated_at": _iso(10)},
            ],
            "digest_generated": _iso(0),
        }
        digest_file.write_text(json.dumps(digest))

        rc = cs.compact_open_items_digest(state)

        assert rc == 0
        result = json.loads(digest_file.read_text())
        ids = [e["id"] for e in result["recent_closures"]]
        assert "C-001" not in ids, "35d-old entry via updated_at should be evicted"
        assert "C-002" in ids, "10d-old entry via updated_at should be retained"


# ---------------------------------------------------------------------------
# Regression: Finding 2 — two-phase write leaves no committed archive on failure
# ---------------------------------------------------------------------------

class TestTwoPhaseWrite:
    """Regression tests for compact_state.py:103/152/183/204 — archive must NOT exist
    at its final path when the live-file rewrite fails, so retries can succeed."""

    def test_receipts_no_archive_committed_on_live_write_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        live.write_text("".join(json.dumps({"seq": i}) + "\n" for i in range(15_000)))

        def _fail_rewrite(path: Path, writer) -> None:
            writer(path.read_bytes())
            raise OSError("simulated live failure")

        monkeypatch.setattr(cs.state_writer, "rewrite_locked", _fail_rewrite)

        rc = cs.compact_receipts(state)

        assert rc == 1
        archive_file = cs._archive_path(state, "t0_receipts")
        assert not archive_file.exists(), "archive must not exist when live write failed"

        archive_dir = state / "archive"
        if archive_dir.exists():
            orphans = list(archive_dir.glob(".tmp_archive_*"))
            assert not orphans, f"staging temp not cleaned up: {orphans}"

    def test_intelligence_archive_no_archive_committed_on_live_write_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cs, "INTELLIGENCE_ARCHIVE_MIN_MB", 0)

        state = _setup_state(tmp_path)
        live = state / "t0_intelligence_archive.ndjson"
        now = time.time()
        live.write_text("".join(_make_ndjson_line(now - 10 * 86400) for _ in range(10)))

        monkeypatch.setattr(cs, "_atomic_write_text", lambda *_: (_ for _ in ()).throw(OSError("simulated live failure")))

        rc = cs.compact_intelligence_archive(state)

        assert rc == 1
        archive_file = cs._archive_path(state, "t0_intelligence_archive")
        assert not archive_file.exists(), "archive must not exist when live write failed"

        archive_dir = state / "archive"
        if archive_dir.exists():
            orphans = list(archive_dir.glob(".tmp_archive_*"))
            assert not orphans, f"staging temp not cleaned up: {orphans}"

    def test_receipts_retry_succeeds_after_simulated_partial_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """After a failed run that left no committed archive, a retry completes normally."""
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        live.write_text("".join(json.dumps({"seq": i}) + "\n" for i in range(15_000)))

        # First run: live write fails → archive not committed
        def _fail_rewrite(path: Path, writer) -> None:
            writer(path.read_bytes())
            raise OSError("first-run failure")

        monkeypatch.setattr(cs.state_writer, "rewrite_locked", _fail_rewrite)
        rc1 = cs.compact_receipts(state)
        assert rc1 == 1

        archive_file = cs._archive_path(state, "t0_receipts")
        assert not archive_file.exists()

        # Restore real write; retry should succeed
        monkeypatch.undo()
        rc2 = cs.compact_receipts(state)
        assert rc2 == 0
        assert archive_file.exists(), "archive created on successful retry"


# ---------------------------------------------------------------------------
# K-6 follow-up (OI-2537): an unfinished v3 start never leaves the live file
# ---------------------------------------------------------------------------

def _v3_start(seq: int, *, dispatch_id: str = "d-live", attempt: int = 1) -> str:
    return json.dumps({
        "seq": seq, "timestamp": seq, "event_type": "dispatch_started",
        "project_id": "vnx-dev", "dispatch_id": dispatch_id, "attempt": attempt,
        "lifecycle_mode": "v3",
    }) + "\n"


def _finished(seq: int, *, dispatch_id: str = "d-live", attempt: int = 1) -> str:
    return json.dumps({
        "seq": seq, "timestamp": seq, "event_type": "dispatch_finished",
        "project_id": "vnx-dev", "dispatch_id": dispatch_id, "attempt": attempt,
        "end_state": "completed",
    }) + "\n"


def _legacy_start(seq: int) -> str:
    return json.dumps({
        "seq": seq, "timestamp": seq, "event_type": "dispatch_started",
        "project_id": "vnx-dev", "dispatch_id": "d-legacy", "attempt": 1,
        "lifecycle_mode": "legacy",
    }) + "\n"


def _filler(count: int, start: int = 100) -> list[str]:
    return [json.dumps({"seq": i, "timestamp": i}) + "\n" for i in range(start, start + count)]


class TestReceiptsKeepsUnfinishedV3Starts:
    def test_a_finished_v3_start_in_the_overflow_is_archived(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        live.write_text(_v3_start(0) + _finished(1) + "".join(_filler(12_000, 2)), encoding="utf-8")

        assert cs.compact_receipts(state) == 0

        archived = _read_archive(next((state / "archive").glob("t0_receipts_*.ndjson.gz")))
        assert [json.loads(raw)["seq"] for raw in archived][:2] == [0, 1]
        live_lines = [json.loads(raw) for raw in live.read_text().splitlines() if raw.strip()]
        assert len(live_lines) == cs.RECEIPTS_MAX_RECORDS
        assert live_lines[0]["seq"] == 2_002

    def test_a_legacy_start_in_the_overflow_is_archived(self, tmp_path: Path) -> None:
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        live.write_text(_legacy_start(0) + "".join(_filler(12_000, 1)), encoding="utf-8")

        assert cs.compact_receipts(state) == 0

        archived = _read_archive(next((state / "archive").glob("t0_receipts_*.ndjson.gz")))
        assert [json.loads(raw)["seq"] for raw in archived] == [0] + list(range(1, 2_001))
        live_lines = [json.loads(raw) for raw in live.read_text().splitlines() if raw.strip()]
        assert len(live_lines) == cs.RECEIPTS_MAX_RECORDS
        assert all(line.get("event_type") != "dispatch_started" for line in live_lines)

    def test_dry_run_reports_the_same_numbers_as_the_real_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        state = _setup_state(tmp_path)
        live = state / "t0_receipts.ndjson"
        # Two unfinished v3 starts in the overflow: both stay live.
        live.write_text(_v3_start(0, dispatch_id="d-a") + _v3_start(1, dispatch_id="d-b")
                        + "".join(_filler(12_000, 2)), encoding="utf-8")

        assert cs.compact_receipts(state, dry_run=True) == 0
        dry = _receipts_rotating_report(capsys)
        assert dry["kept_unfinished_v3_starts"] == 2
        assert dry["keep_lines"] == cs.RECEIPTS_MAX_RECORDS + 2
        assert dry["archive_lines"] == 2_000

        assert cs.compact_receipts(state) == 0
        real = _receipts_rotating_report(capsys)
        assert real["kept_unfinished_v3_starts"] == dry["kept_unfinished_v3_starts"]
        assert real["archive_lines"] == dry["archive_lines"]
        assert real["keep_lines"] == dry["keep_lines"]

        live_lines = [json.loads(raw) for raw in live.read_text().splitlines() if raw.strip()]
        assert [line["dispatch_id"] for line in live_lines[:2]] == ["d-a", "d-b"]
        assert len(live_lines) == cs.RECEIPTS_MAX_RECORDS + 2


def _receipts_rotating_report(capsys: pytest.CaptureFixture[str]) -> dict:
    """The one ``receipts_rotating`` event a compaction emits on stderr."""
    events = [json.loads(raw) for raw in capsys.readouterr().err.splitlines() if raw.strip()]
    reports = [event for event in events if event.get("code") == "receipts_rotating"]
    assert len(reports) == 1, events
    return reports[0]


# ---------------------------------------------------------------------------
# OI-3602: a ledger is cut at the newline only
# ---------------------------------------------------------------------------

def _raw_record(seq: int, timestamp: float, data: str = "") -> str:
    return json.dumps({"seq": seq, "timestamp": timestamp, "data": data}, ensure_ascii=False) + "\n"


def _seqs(content: bytes) -> list[int]:
    """The ``seq`` of every line; a line that is half a record fails to parse."""
    return [json.loads(line)["seq"] for line in content.decode("utf-8").split("\n") if line]


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"], ids=["u0085", "u2028", "u2029"])
class TestLedgerCutAtNewlineOnly:
    def _receipts(self, tmp_path: Path, monkeypatch, separator: str) -> Path:
        """Five records over a cap of three; the first one that stays live holds ``separator``."""
        monkeypatch.setattr(cs, "RECEIPTS_MAX_RECORDS", 3)
        live = _setup_state(tmp_path) / "t0_receipts.ndjson"
        live.write_bytes("".join(
            _raw_record(seq, seq, f"a{separator}b" if seq == 2 else "") for seq in range(5)).encode("utf-8"))
        return live

    def test_receipts_rotation_keeps_the_border_record_whole(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str
    ) -> None:
        live = self._receipts(tmp_path, monkeypatch, separator)
        before = live.read_bytes()

        assert cs.compact_receipts(live.parent) == 0

        archived = gzip.decompress(next((live.parent / "archive").glob("*.gz")).read_bytes())
        assert (_seqs(archived), _seqs(live.read_bytes())) == ([0, 1], [2, 3, 4])
        assert archived + live.read_bytes() == before

    def test_dry_run_counts_the_records(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], separator: str
    ) -> None:
        live = self._receipts(tmp_path, monkeypatch, separator)

        assert cs.compact_receipts(live.parent, dry_run=True) == 0
        dry = _receipts_rotating_report(capsys)
        assert cs.compact_receipts(live.parent) == 0
        real = _receipts_rotating_report(capsys)

        assert (dry["archive_lines"], dry["keep_lines"]) == (2, 3)
        assert (real["archive_lines"], real["keep_lines"]) == (2, 3)

    def test_intelligence_archive_moves_the_border_record_whole(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separator: str
    ) -> None:
        monkeypatch.setattr(cs, "INTELLIGENCE_ARCHIVE_MIN_MB", 0)
        live = _setup_state(tmp_path) / "t0_intelligence_archive.ndjson"
        old, new = time.time() - 8 * 86400, time.time()
        before = (_raw_record(0, old) + _raw_record(1, old, f"a{separator}b")
                  + _raw_record(2, new)).encode("utf-8")
        live.write_bytes(before)

        assert cs.compact_intelligence_archive(live.parent) == 0

        archived = gzip.decompress(next((live.parent / "archive").glob("*.gz")).read_bytes())
        assert (_seqs(archived), _seqs(live.read_bytes())) == ([0, 1], [2])
        assert archived + live.read_bytes() == before


@pytest.mark.parametrize("text", ["", "\n", "a", "a\n", "a\n\nb", "a\r\nb\rc\u2028d\n"])
def test_ledger_lines_join_back_to_the_text(text: str) -> None:
    lines = cs._ledger_lines(text)
    assert "".join(lines) == text
    assert len(lines) == text.count("\n") + (text != "" and not text.endswith("\n"))


# ---------------------------------------------------------------------------
# HC-1 (OI-2977): the size limit is measured before a chained ledger is refused
# ---------------------------------------------------------------------------

def _chained_ledger(state: Path, lines: int) -> Path:
    """A ``lines``-line chained ledger that was never sealed; a sealed one rotates (test_ledger_epoch_rotation.py)."""
    live = state / "t0_receipts.ndjson"
    live.write_text('{"seq": -1, "event_type": "task_complete"}\n', encoding="utf-8")
    for seq in range(lines - 1):
        nhc.append_chained_entry(live, {"seq": seq, "event_type": "task_complete"})
    return live


def _events(stderr: str) -> list[dict]:
    return [json.loads(raw) for raw in stderr.splitlines() if raw.startswith("{")]


def _leftovers(state: Path) -> list[str]:
    """Archives and staged temp files: nothing of either may exist after a skip or refusal."""
    return [str(p) for p in state.rglob("*")
            if p.name.startswith((".tmp", ".t0_receipts")) or p.suffix == ".gz"]


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry"])
class TestReceiptsChainedLedger:
    CAP = 5

    def _run(self, tmp_path, monkeypatch, capsys, lines: int, dry_run: bool):
        monkeypatch.setattr(cs, "RECEIPTS_MAX_RECORDS", self.CAP)
        live = _chained_ledger(_setup_state(tmp_path), lines)
        before = live.read_bytes()
        rc = cs.compact_receipts(live.parent, dry_run=dry_run)
        assert live.read_bytes() == before
        assert _leftovers(live.parent) == []
        return rc, _events(capsys.readouterr().err)

    @pytest.mark.parametrize("lines", [CAP - 1, CAP], ids=["under", "at"])
    def test_within_cap_is_a_success(self, tmp_path, monkeypatch, capsys, lines, dry_run) -> None:
        rc, events = self._run(tmp_path, monkeypatch, capsys, lines, dry_run)
        assert rc == 0
        assert [(e["code"], e["reason"], e["line_count"]) for e in events] == [
            ("receipts_skip", "within_cap", lines)]

    def test_one_over_cap_is_refused(self, tmp_path, monkeypatch, capsys, dry_run) -> None:
        rc, events = self._run(tmp_path, monkeypatch, capsys, self.CAP + 1, dry_run)
        assert rc == 1
        assert [e["code"] for e in events] == ["receipts_skip_chained_ledger"]

    def test_refusal_comes_before_the_existing_archive(
        self, tmp_path, monkeypatch, capsys, dry_run
    ) -> None:
        monkeypatch.setattr(cs, "RECEIPTS_MAX_RECORDS", self.CAP)
        live = _chained_ledger(_setup_state(tmp_path), self.CAP + 1)
        archive = cs._archive_path(live.parent, "t0_receipts")
        archive.parent.mkdir()
        archive.write_bytes(b"earlier")
        before = live.read_bytes()
        assert cs.compact_receipts(live.parent, dry_run=dry_run) == 1
        assert [e["code"] for e in _events(capsys.readouterr().err)] == ["receipts_skip_chained_ledger"]
        assert (live.read_bytes(), archive.read_bytes()) == (before, b"earlier")

    def test_refusal_check_holds_the_append_lock(self, tmp_path, monkeypatch, capsys, dry_run) -> None:
        real_refuse, held = cs.refuse_chained_locked, []

        def _probe(path: Path) -> str:
            with nhc.ledger_lock_path(path).open("a+") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held.append(True)
                else:
                    held.append(False)
            return real_refuse(path)

        monkeypatch.setattr(cs, "refuse_chained_locked", _probe)
        rc, _ = self._run(tmp_path, monkeypatch, capsys, self.CAP + 1, dry_run)
        assert (rc, held) == (1, [True])


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry"])
@pytest.mark.parametrize("mode", ["receipts", "all"])
@pytest.mark.parametrize("over", [0, 1], ids=["at_cap", "over_cap"])
def test_nightly_entry_point_on_a_chained_ledger(tmp_path: Path, over: int, mode: str, dry_run: bool) -> None:
    """The command the nightly cron runs, on a chained ledger at the shipped limit."""
    live = _chained_ledger(_setup_state(tmp_path), cs.RECEIPTS_MAX_RECORDS + over)
    before = live.read_bytes()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VNX_", "PROJECT_ROOT"))}
    env.update(VNX_DATA_DIR=str(tmp_path), VNX_DATA_DIR_EXPLICIT="1")
    cmd = [sys.executable, str(_SCRIPTS_DIR / "compact_state.py"), "--mode", mode]
    proc = subprocess.run(cmd + (["--dry-run"] if dry_run else []), env=env, capture_output=True, text=True)

    events = _events(proc.stderr)
    assert proc.returncode == over, proc.stderr
    assert events[-1]["code"] == "compact_state_done" and events[-1]["exit_code"] == over
    receipts = [e for e in events if e["code"].startswith("receipts_")]
    expected = ("receipts_skip_chained_ledger", None) if over else ("receipts_skip", "within_cap")
    assert [(e["code"], e.get("reason")) for e in receipts] == [expected]
    assert live.read_bytes() == before
    assert _leftovers(live.parent) == []
