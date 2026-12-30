"""Sessions that keep waiting for their deep analysis: one count and one set of lines."""

import os
import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Set

from .client_refusals import CLIENT_REFUSED
from .models import log

SETTING = "VNX_ANALYZER_WAIT_ALERT_NIGHTS"
DEFAULT_NIGHTS = 3
TRANSCRIPT_GONE = "transcript_gone"


def alert_nights() -> int:
    import config_runtime
    try:
        nights = int(config_runtime.get(SETTING))
    except (TypeError, ValueError):
        nights = 0
    if nights >= 1:
        return nights
    log("WARNING", f"{SETTING} is not a whole number of 1 or more; using {DEFAULT_NIGHTS}")
    return DEFAULT_NIGHTS


def _transcript_ids(projects_dir: Path) -> Optional[Set[str]]:
    """Every transcript stem from one listing, or None when the listing failed."""
    try:
        with os.scandir(projects_dir) as entries:
            folders = [entry.path for entry in entries if entry.is_dir()]
        return {name[:-len(".jsonl")] for folder in folders
                for name in os.listdir(folder) if name.endswith(".jsonl")}
    except OSError as exc:
        log("WARNING", f"Transcripts not listed ({type(exc).__name__}): none is counted as gone")
        return None


def count_waiting_too_long(conn: sqlite3.Connection, project_id: str,
                           projects_dir: Path) -> Dict[str, int]:
    """Number per reason. A row whose stored date cannot be read counts as too old."""
    rows = conn.execute(
        "SELECT session_id, deep_deferred_reason FROM session_analytics "
        "WHERE project_id = ? AND deep_deferred_reason IS NOT NULL AND deep_analysis_json IS NULL "
        "AND (date(analyzed_at) IS NULL OR julianday(date('now')) - julianday(date(analyzed_at)) > ?)",
        (project_id, alert_nights()),
    ).fetchall()
    present = _transcript_ids(projects_dir) if rows else None
    counts: Dict[str, int] = {}
    for session_id, reason in rows:
        # A client's no stays the reason: it holds with or without a transcript.
        if present is not None and session_id not in present and reason != CLIENT_REFUSED:
            reason = TRANSCRIPT_GONE
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def waiting_lines(counts: Dict[str, int]) -> List[str]:
    if not counts:
        return []
    per_reason = ", ".join(f"{reason}: {n}" for reason, n in sorted(counts.items()))
    return [f"- **Sessions waiting too long**: {sum(counts.values())} ({per_reason})"]
