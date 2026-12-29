#!/usr/bin/env python3
"""scripts/lib/session_state_freshness.py — age visibility for the artifacts
T0 reads at SessionStart (golf 3A, "absence-is-loud" criterion 1, OI-1512
fix-forward).

Measured 2026-09-04 (see the golf-3A dispatch report for the full readout):
on 2026-08-29 a T0 session orchestrated a merge against `t0_state.json` that
was 22 days old, while `dashboard_status.json` (63 days) was even older —
and nothing in the SessionStart context said so. The incident was caught only
when the merge was attempted, not when the session opened. Re-measured directly on this
dev store (2026-09-04): `dashboard_status.json.timestamp` = 2026-06-27
(matches the 63-day figure), confirming the file carries a self-declared
timestamp that nothing was reading for staleness.

This module is deliberately NOT a periodic monitor. `producer_freshness.py`
+ `configs/producer_freshness.yaml` already own that job for tables and
directories that get written to on a cadence (dispatches, review gates,
governance metrics) — see that module's docstring for the incidents it
catches. The artifacts here are a different class: point-in-time
SNAPSHOTS that `hooks/sessionstart.sh` (or the T0 role file's own
Read-Only State Sources list) reads once at the top of a session. Grouping
them into the producer registry would mean waiting for the next monitor
sweep to notice; this module runs synchronously, inline, in the hook that
fires on every single SessionStart, so the answer is in front of the reader
before they do anything else.

SESSION_STALE_AFTER_HOURS = 24 is deliberate, not a guess. Measured against
this repo's own commit cadence over the 14 days before this fix (`git log
--since="14 days ago" --format="%at" origin/main`, gaps between consecutive
commits): 108 of 111 gaps (97.3%) were <= 24h; the p90 gap was 7.5h; the
three gaps that exceeded 24h (35.7h, 36.1h, 74.8h) all landed across a
weekend/day-off boundary, not mid-session. 24h is therefore tight enough to
catch a state file that predates the day's work entirely (the 22/63-day
incident is nowhere near this boundary), while comfortably covering a single
long-running autonomous session (T0's own "F60 / overnight feature work"
policy, bounded to one night, not multiple days).

T0_STATE_STALE_AFTER_HOURS = 4.0 is the shorter limit for ``t0_state`` alone
(OI-3056). The 24h figure above answers "does this snapshot predate the day's
work"; it is far too wide for the one snapshot that carries ``live_work``,
``open_outcomes`` and the PR queue, because a T0 read 12-hour-old state of that
kind as ``[fresh]`` on 2026-11-21. Measured 2026-11-22 over the 49 T0 rotations
of the operator's development store between 15 and 22 November
(the rotation run directories under ``state/t0_rotation/``): the time between
rotations has median 2.1h, p75 4.0h and p90 9.7h. A ``t0_state`` older than one
p75 session predates the session that reads it. The other artifacts keep 24h.
Each artifact entry carries its own ``threshold_hours``; the top-level
``threshold_hours`` stays at 24h for existing readers.

Five outcomes per artifact, not two ("nul telling is eerst een meetfout" /
"niet-gemeten is een derde tak, geen derde waarde" — the same discipline
applies to a missing FILE, not just a missing field):

  - "missing"  — the file does not exist. Not evidence of staleness; some
    projects legitimately never populate every artifact.
  - "stale"    — the file exists and its age exceeds SESSION_STALE_AFTER_HOURS.
  - "fresh"    — the file exists and is within the threshold.
  - "unknown"  — the file exists but no timestamp could be read from its
    declared field OR its mtime (corrupt/unreadable) — reported distinctly
    so it is never silently counted as fresh.
  - "parked"   — the artifact would read "stale" or "missing", but its producer
    is parked by operator decision (``beacon_register.PARKED_ARTIFACTS``, one
    reason string per artifact). The age stays visible and the reason travels
    with it: the silence is a decision, not a fault, and it does not count
    toward ``any_stale`` (so it does not put SessionStart on BLOCKED). Parking
    covers absence only: a parked artifact that is fresh reads "fresh", and one
    whose timestamp cannot be read stays "unknown".

Age source per artifact: the file's own declared timestamp field when
present (verified against this dev store below), falling back to mtime —
same precedent as `scripts/lib/t0_state_health.py::_state_build_time`. This
is the file's own REGENERATION age (when was this snapshot last rebuilt),
not a business-semantic field buried in its content (e.g. a terminal's
`last_activity` describes when that terminal was busy, which is legitimate
data, not evidence the snapshot itself is old).

  t0_state.json          generated_at   (confirmed present, 2026-09-04)
  open_items.json        last_updated   (confirmed present, 2026-09-04)
  dashboard_status.json  timestamp      (confirmed present, 2026-09-04)

Read-only. Never writes. `assess_artifact_freshness()` takes `state_dir` as
already resolved by the caller (same convention as `scripts/health_check.py`
takes `--state-dir`) — this module does not re-resolve VNX paths.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from beacon_register import parked_artifact_reason

# One calendar day. See module docstring for the measurement behind this
# number — do not change it without re-measuring the commit-gap cadence it
# is based on.
SESSION_STALE_AFTER_HOURS = 24.0

# One p75 T0 session. See the module docstring for the 49-rotation measurement.
T0_STATE_STALE_AFTER_HOURS = 4.0

# Artifacts with a limit of their own; every other artifact uses the
# ``threshold_hours`` argument (default SESSION_STALE_AFTER_HOURS).
ARTIFACT_STALE_AFTER_HOURS: Dict[str, float] = {
    "t0_state": T0_STATE_STALE_AFTER_HOURS,
}

# name -> (filename under state_dir, content timestamp field or None for mtime-only)
ARTIFACTS: Dict[str, Tuple[str, Optional[str]]] = {
    "t0_state": ("t0_state.json", "generated_at"),
    "open_items": ("open_items.json", "last_updated"),
    "dashboard_status": ("dashboard_status.json", "timestamp"),
}


def _parse_ts(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (``Z`` or ``+00:00``) to aware UTC.

    Returns ``None`` on missing/unparseable input — this is an advisory read
    and must never raise into the caller.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _human_age(age_hours: float) -> str:
    """Render a fractional hour count as a short human age."""
    if age_hours < 1:
        minutes = int(round(age_hours * 60))
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    if age_hours < 48:
        hours = int(round(age_hours))
        return f"{hours} hour{'s' if hours != 1 else ''}"
    days = age_hours / 24.0
    rendered = int(round(days))
    return f"{rendered} day{'s' if rendered != 1 else ''}"


def _content_timestamp(path: Path, field: str) -> Optional[datetime]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return _parse_ts(data.get(field))


def _artifact_timestamp(path: Path, field: Optional[str]) -> Tuple[Optional[datetime], Optional[str]]:
    """Return ``(timestamp, source)``. ``source`` is ``"content"`` when the
    declared field parsed, ``"mtime"`` when falling back to the file's own
    mtime, or ``None`` when neither is readable."""
    if field is not None:
        ts = _content_timestamp(path, field)
        if ts is not None:
            return ts, "content"
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc), "mtime"
    except OSError:
        return None, None


def _entry(
    status: str,
    limit: float,
    *,
    source: Optional[str] = None,
    age_hours: Optional[float] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Build one artifact entry; ``reason`` is only present on a parked one."""
    entry: Dict[str, Any] = {
        "status": status,
        "age_hours": None if age_hours is None else round(age_hours, 2),
        "age_human": None if age_hours is None else _human_age(age_hours),
        "source": source,
        "threshold_hours": limit,
    }
    if reason is not None:
        entry["reason"] = reason
    return entry


def assess_artifact_freshness(
    state_dir: Path,
    now: Optional[datetime] = None,
    threshold_hours: float = SESSION_STALE_AFTER_HOURS,
) -> Dict[str, Any]:
    """Assess every artifact in :data:`ARTIFACTS` under ``state_dir``.

    Returns a dict with ``threshold_hours``, one entry per artifact under
    ``artifacts`` (``status`` in ``missing``/``stale``/``fresh``/``unknown``/
    ``parked``, plus ``age_hours``/``age_human``/``source``, plus ``reason`` on
    a parked entry), and the summary flags ``any_stale`` / ``any_missing`` /
    ``any_unknown`` / ``any_parked``. A parked artifact counts toward
    ``any_parked`` only, never toward ``any_stale`` or ``any_missing``.
    """
    now = now if now is not None else datetime.now(timezone.utc)
    state_dir = Path(state_dir)
    artifacts: Dict[str, Any] = {}
    any_stale = False
    any_missing = False
    any_unknown = False
    any_parked = False

    for name, (filename, field) in ARTIFACTS.items():
        path = state_dir / filename
        limit = ARTIFACT_STALE_AFTER_HOURS.get(name, threshold_hours)
        parked_reason = parked_artifact_reason(name)
        if not path.exists():
            if parked_reason is not None:
                artifacts[name] = _entry("parked", limit, reason=parked_reason)
                any_parked = True
            else:
                artifacts[name] = _entry("missing", limit)
                any_missing = True
            continue

        ts, source = _artifact_timestamp(path, field)
        if ts is None:
            artifacts[name] = _entry("unknown", limit, source=source)
            any_unknown = True
            continue

        age_hours = max(0.0, (now - ts).total_seconds() / 3600.0)
        status = "stale" if age_hours > limit else "fresh"
        extra: Dict[str, Any] = {}
        if status == "stale" and parked_reason is not None:
            status = "parked"
            extra["reason"] = parked_reason
            any_parked = True
        elif status == "stale":
            any_stale = True
        artifacts[name] = _entry(
            status, limit, source=source, age_hours=age_hours, **extra
        )

    return {
        "threshold_hours": threshold_hours,
        "artifacts": artifacts,
        "any_stale": any_stale,
        "any_missing": any_missing,
        "any_unknown": any_unknown,
        "any_parked": any_parked,
    }


def read_live_work(project: str, now: datetime) -> Tuple[Optional[int], Optional[str]]:
    """``(live and starting dispatches, None)`` of the T0 index, or ``(None, why it cannot be read)``."""
    from project_root import resolve_central_data_dir
    try:
        index = json.loads((resolve_central_data_dir(project) / "state" / "t0_index.json").read_bytes())
        if not str(index["schema"]).startswith("t0_index/1."):
            return None, "live_work_unreadable"
        if now - datetime.fromisoformat(index["timestamp"]) > timedelta(hours=T0_STATE_STALE_AFTER_HOURS):
            return None, "live_work_stale"
        if "live_work" not in index:
            return None, "live_work_absent"
        work = index["live_work"]
        counts = [work["counts"][n] for n in ("live", "starting", "unmeasured")]
        if work["available"] is not True or any(type(c) is not int or c < 0 for c in counts) or counts[2] != 0:
            return None, "live_work_unreadable"
        return counts[0] + counts[1], None
    except FileNotFoundError:
        return None, "live_work_absent"
    except (OSError, ValueError, KeyError, TypeError, RecursionError):  # vnx-silent-except: the code says it
        return None, "live_work_unreadable"


def expired_exclusions(project_root: Optional[Path], today: date) -> Optional[list]:
    """Expired exclusions; ``[]`` without any or without a list, ``None`` when a list cannot be read."""
    if project_root is None:
        return []
    path = project_root / "scripts" / "ci" / "test_exclusions.txt"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None if path.is_symlink() else []
    except (OSError, UnicodeDecodeError):
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
    try:
        import exclusion_list
        from check_test_exclusions import _parse_day
    except ImportError:
        return None
    finally:
        sys.path.pop(0)
    expired = []
    for row in exclusion_list.parse_rows(text):
        found, problems = exclusion_list.fields(row)
        if not problems and found.get("runs-in") and "until" not in found:
            continue
        until = _parse_day(found.get("until"))
        if problems or until is None:
            return None
        if today > until:
            expired.append({"row": row.target, "oi": found.get("oi", "no open item"),
                            "until": until.isoformat(), "days": (today - until).days})
    return expired


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, help="Resolved VNX_STATE_DIR")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    parser.add_argument("--project-root", type=Path, help="Project whose test exclusions are read")
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    args = parser.parse_args(argv)

    result = assess_artifact_freshness(Path(args.state_dir))
    result["expired_exclusions"] = expired_exclusions(args.project_root, args.today)
    if args.json:
        print(json.dumps(result))
    else:
        print("Session state freshness (per-artifact limit):")
        for name, info in sorted(result["artifacts"].items()):
            status = info["status"]
            if status == "missing":
                print(f"  [missing] {name}: not found")
            elif status == "unknown":
                print(f"  [unknown] {name}: timestamp unreadable")
            elif status == "parked":
                age = f"age {info['age_human']}" if info["age_human"] else "not found"
                print(f"  [PARKED] {name}: {age} — {info['reason']}")
            else:
                marker = "STALE" if status == "stale" else "fresh"
                print(
                    f"  [{marker}] {name}: age {info['age_human']}, "
                    f"limit {info['threshold_hours']:g}h (source: {info['source']})"
                )
    return 1 if result["any_stale"] else 0


if __name__ == "__main__":
    sys.exit(main())
