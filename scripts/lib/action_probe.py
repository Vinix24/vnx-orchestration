"""The probe of the approval box (ADR-118 decision 10): does its newest good run still open the claims."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import action_ledger as al
import action_ledger_write as w


def newest_good(state_dir: Path, project_id: str, now: datetime, max_age_h: int) -> Optional[datetime]:
    """The start of the newest ``passed`` run, or None, and None closes the claims. Never raises.

    A ``failed`` run came after it when it started later or when its line stands later."""
    try:
        w._aware(now)
        picture = w.read(state_dir / "action_probe.ndjson", project_id)
        runs = [(run["started_at"], at, run["result"]) for at, run in enumerate(picture.probe_results)]
        start, place, _ = max(run for run in runs if run[2] == "passed")  # without one this raises
        if picture.code is not None or any(run[2] == "failed" and (run[0] > start or run[1] > place) for run in runs):
            return None
        started = al._parse_ts(start)
        # The clock of the writer: it refuses one that went back more than 300 s.
        return started if started + timedelta(hours=max_age_h) > al._parse_ts(w._stamp(picture.last_ts, now)) else None
    except Exception:  # vnx-silent-except: None is the refusal, the caller answers ``probe_stale``
        return None
