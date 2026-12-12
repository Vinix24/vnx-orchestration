#!/usr/bin/env python3
"""
Tests for F50-PR3: feedback loop wiring.

Covers:
- update_confidence_from_outcome: success boosts / failure decays pattern confidence
"""

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "lib"))

from intelligence_persist import update_confidence_from_outcome


# ---------------------------------------------------------------------------
# DB fixture helpers
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS success_patterns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_type TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    pattern_data TEXT NOT NULL,
    confidence_score REAL DEFAULT 0.0,
    usage_count INTEGER DEFAULT 0,
    source_dispatch_ids TEXT,
    first_seen DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_used DATETIME
);

CREATE TABLE IF NOT EXISTS antipatterns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_type TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    pattern_data TEXT NOT NULL,
    why_problematic TEXT NOT NULL,
    severity TEXT DEFAULT 'medium',
    occurrence_count INTEGER DEFAULT 0,
    source_dispatch_ids TEXT,
    first_seen DATETIME DEFAULT CURRENT_TIMESTAMP,
    last_seen DATETIME
);

CREATE TABLE IF NOT EXISTS pattern_usage (
    pattern_id TEXT PRIMARY KEY,
    pattern_title TEXT NOT NULL,
    pattern_hash TEXT NOT NULL,
    used_count INTEGER DEFAULT 0,
    ignored_count INTEGER DEFAULT 0,
    success_count INTEGER DEFAULT 0,
    failure_count INTEGER DEFAULT 0,
    last_used TIMESTAMP,
    last_offered TIMESTAMP,
    confidence REAL DEFAULT 1.0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS confidence_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dispatch_id TEXT NOT NULL,
    terminal TEXT,
    outcome TEXT NOT NULL,
    patterns_boosted INTEGER DEFAULT 0,
    patterns_decayed INTEGER DEFAULT 0,
    confidence_change REAL NOT NULL,
    occurred_at TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT 'vnx-dev'
);
"""


def _make_db(tmp_path: Path) -> Path:
    """Create a minimal quality_intelligence.db for testing."""
    db = tmp_path / "quality_intelligence.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(_SCHEMA_SQL)
    conn.commit()
    conn.close()
    return db


def _insert_pattern(db: Path, dispatch_id: str, confidence: float = 0.6) -> int:
    """Insert a success_pattern linked to a dispatch and return its id."""
    conn = sqlite3.connect(str(db))
    source_ids = json.dumps([dispatch_id])
    cur = conn.execute(
        "INSERT INTO success_patterns "
        "(pattern_type, category, title, description, pattern_data, "
        " confidence_score, usage_count, source_dispatch_ids) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("approach", "governance", "Test pattern", "desc",
         "{}", confidence, 1, source_ids),
    )
    row_id = cur.lastrowid
    conn.commit()
    conn.close()
    return row_id


def _get_confidence(db: Path, pattern_id: int) -> float:
    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT confidence_score FROM success_patterns WHERE id = ?", (pattern_id,)
    ).fetchone()
    conn.close()
    return float(row[0])


def _get_usage_count(db: Path, pattern_id: int) -> int:
    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT usage_count FROM success_patterns WHERE id = ?", (pattern_id,)
    ).fetchone()
    conn.close()
    return int(row[0])


# ---------------------------------------------------------------------------
# 1. test_success_boosts_confidence
# ---------------------------------------------------------------------------

def test_success_boosts_confidence(tmp_path):
    db = _make_db(tmp_path)
    dispatch_id = "dispatch-abc-001"
    pattern_id = _insert_pattern(db, dispatch_id, confidence=0.6)

    result = update_confidence_from_outcome(db, dispatch_id, "T1", "success")

    assert result["boosted"] == 1
    assert result["decayed"] == 0
    # Beta(success+1, failure+1)/(total+2): first success → (1+1)/(1+0+2) = 2/3
    new_conf = _get_confidence(db, pattern_id)
    assert abs(new_conf - 2 / 3) < 1e-4, f"Expected 0.667, got {new_conf}"
    # usage_count should increment on success
    assert _get_usage_count(db, pattern_id) == 2


def test_success_boost_caps_at_1(tmp_path):
    """Beta posterior never reaches 1.0 — Laplace smoothing keeps the score
    strictly below 1 even after a long success streak.
    """
    db = _make_db(tmp_path)
    dispatch_id = "dispatch-cap-test"
    pattern_id = _insert_pattern(db, dispatch_id, confidence=0.98)

    # Run many successes in a row.
    for _ in range(50):
        update_confidence_from_outcome(db, dispatch_id, "T1", "success")

    new_conf = _get_confidence(db, pattern_id)
    assert new_conf < 1.0
    # 50 successes / 0 failures → 51/52 ≈ 0.981
    assert abs(new_conf - 51 / 52) < 1e-4


def test_success_no_matching_patterns_returns_zero(tmp_path):
    db = _make_db(tmp_path)
    result = update_confidence_from_outcome(db, "nonexistent-dispatch", "T1", "success")
    assert result["boosted"] == 0
    assert result["decayed"] == 0


# ---------------------------------------------------------------------------
# 2. test_failure_decays_confidence
# ---------------------------------------------------------------------------

def test_failure_decays_confidence(tmp_path):
    db = _make_db(tmp_path)
    dispatch_id = "dispatch-xyz-002"
    pattern_id = _insert_pattern(db, dispatch_id, confidence=0.7)

    result = update_confidence_from_outcome(db, dispatch_id, "T1", "failure")

    assert result["decayed"] == 1
    assert result["boosted"] == 0
    # Beta first failure → (0+1)/(0+1+2) = 1/3
    new_conf = _get_confidence(db, pattern_id)
    assert abs(new_conf - 1 / 3) < 1e-4, f"Expected 0.333, got {new_conf}"


def test_failure_decay_floors_at_0(tmp_path):
    """Beta posterior never reaches 0.0 — Laplace smoothing keeps the score
    strictly above 0 even after a long failure streak.
    """
    db = _make_db(tmp_path)
    dispatch_id = "dispatch-floor-test"
    pattern_id = _insert_pattern(db, dispatch_id, confidence=0.05)

    for _ in range(50):
        update_confidence_from_outcome(db, dispatch_id, "T1", "failure")

    new_conf = _get_confidence(db, pattern_id)
    assert new_conf > 0.0
    # 0 successes / 50 failures → 1/52 ≈ 0.019
    assert abs(new_conf - 1 / 52) < 1e-4


def test_confidence_event_written(tmp_path):
    db = _make_db(tmp_path)
    dispatch_id = "dispatch-event-audit"
    _insert_pattern(db, dispatch_id, confidence=0.5)

    update_confidence_from_outcome(db, dispatch_id, "T2", "success")

    conn = sqlite3.connect(str(db))
    row = conn.execute(
        "SELECT outcome, patterns_boosted, confidence_change FROM confidence_events "
        "WHERE dispatch_id = ?",
        (dispatch_id,),
    ).fetchone()
    conn.close()
    assert row is not None
    assert row[0] == "success"
    assert row[1] == 1
    assert float(row[2]) > 0


@pytest.fixture(autouse=True)
def _explicit_project_source(monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")
