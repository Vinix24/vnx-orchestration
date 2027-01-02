#!/usr/bin/env python3
"""Unified T0 state builder — produces a single JSON snapshot of all T0 state.

Replaces 8+ separate startup scripts (generate_t0_brief.sh, reconcile_queue_state.py,
open_items_manager.py digest, runtime_core_cli.py check-terminal x3,
reconcile_terminal_state.py). Called by SessionStart hook.

Usage:
    python3 scripts/build_t0_state.py [--output PATH] [--format {state,brief}]

Output schema: schema_version "2.2" (t0_state.json)
With --format brief: schema 1.0 backward-compat (t0_brief.json format)

Schema 2.2 changes (fabric-freshness):
  - Additive, backward-compatible: a top-level ``track_freshness`` marker
    {derived_refreshed, tracks, drifted, drifted_tracks, reason, seconds,
    store, last_reconcile_at, last_reconcile_age_hours, gh_health,
    nominated_not_closed, autoclose_degraded, autoclose_reason}.
    Before projecting, the builder runs the advisory track reconciler against
    the central tracks SSOT and records declared-vs-derived drift here, so the
    SessionStart snapshot carries its own freshness. ``derived_refreshed``
    (renamed from ``reconciled``, which over-claimed) reports ONLY the
    derived-status refresh. The auto-close reconciler's real health — last run
    time/age, gh health, nominated-but-not-closed backlog, and the
    ``autoclose_degraded`` boolean — is read from reconcile_summary.json, so a
    downed auto-close reconciler is visible instead of reading as green. A
    compact form {derived_refreshed, drifted, tracks, reason,
    autoclose_degraded, autoclose_reason} is also surfaced in t0_index.json
    (the always-loaded cold-start file).

Schema 2.2 addition (OI-896, auto-dream reviews):
  - Additive, backward-compatible: a top-level ``dream_reviews`` section
    {available, pending_count, oldest_age_seconds, pending_reviews} surfacing
    auto-dream (ADR-019) consolidation cycles awaiting mandatory T0 review.
    Mirrored to t0_detail/dream_reviews.json. The zero-pending case is
    explicitly reported so an absent review queue is as visible as a full one.

Schema 2.2 change (D8 fabric-state-herstel, dead and bloated sections out):
  - t0_state.json drops ``feature_state``, ``pr_progress``, ``canonical_tracks``,
    ``human_gate_queue``, ``dispatch_register_events``, ``recent_dispatches``,
    ``intelligence_brief`` and ``dispatch_insights``. Measured 2026-09-29 on the
    real vnx-dev store: 507 of 603 KB, and no code reader outside this builder.
    Tracks and the human gate come from ``planning_cli.py`` (``vnx objective``,
    ``vnx deliverable list``), dispatches from ``receipt_query.py``.
  - ``pr_queue.queued_features`` is gone (514 items, 50 KB, no reader). The
    t0_detail files ``feature_state.json`` and ``dispatch_register.json`` are
    no longer written, and the brief (t0_brief.json, schema 1.0) carries no
    ``pr_progress``. tests/test_t0_state_slim.py holds t0_state under 80 KB and
    pins that the removed sections stay removed.

Schema 2.2 change (D5 fabric-state-herstel, live work):
  - ``live_work`` replaces ``active_work``: in-flight ``dispatches`` rows of
    this project (runtime_coordination.db, read-only) classified by their
    occupancy flock as live / starting / stale / unmeasured, with open PRs
    linked by ``dispatch/<id>``. A failed read is ``available: false`` with a
    reason and degrades system_health (``degraded_reasons``).
  - ``queues.pending_count`` counts staged spec bundles
    (``pending/<id>/dispatch-spec.json``) and ``pending/<id>.md`` files, one
    per id; ``queues.active_count`` is gone. A ``pending/`` or
    ``conflicts/`` directory that exists but cannot be listed is not zero:
    its count is ``null`` with a ``*_unmeasured_reason`` and it degrades
    system_health, so the dispatch guard reads WAIT, never GO.
  - t0_index.json schema ``t0_index/1.12`` (ADR-134) adds ``state_truth``: the fields against their source, after the write.
  - t0_index.json schema ``t0_index/1.11``: ``contract_invalid.total`` leaves the index and the state.
  - t0_index.json schema ``t0_index/1.10`` (B-20270101-4f10ea52): ``tracks`` (A, B, C) and ``uptime_seconds`` leave the
    index, the state and the brief. ``open_outcomes`` leaves readings out and counts them in ``readings_left_out``. Open
    items come from ``open_items.json``; an unreadable source gives ``queue.blocking_open_items: null`` plus an
    ``open_items`` block with the reason. ``quality_digest`` says ``available``. ``git_checkout`` (``checkout`` in
    ``git_context``) names the checkout that git was read in: ``main`` or the name of the worktree folder.
  - t0_index.json schema ``t0_index/1.9`` (ADR-131) adds ``setup_steps``: the T0 start line, empty without an open step.
  - t0_index.json schema ``t0_index/1.8`` (RA-1d, ADR-128) adds ``pr_chains``: the pr-carry chains that no longer run.
  - t0_index.json schema ``t0_index/1.7`` adds ``review_silence`` (OI-3660) and ``logins`` (OI-3664): status and line.
  - t0_index.json schema ``t0_index/1.6`` (permissieblokkades-leren L6) adds ``permission_proposals``: the open
    proposals and notifications of the proposal store, at most 5 plus ``more``; an unreadable store is
    ``available: false`` with a reason.
  - t0_index.json schema ``t0_index/1.5`` (besluitenregister B4) adds ``besluiten`` (counts, ids; titles in the state).
  - t0_index.json schema ``t0_index/1.4`` (operator-vragen-tot-antwoord Q5) adds
    ``operator_inbox``: the open points of the operator queue, at most 5 plus
    ``more``. Building it never writes a ``presented`` line.
  - t0_index.json schema ``t0_index/1.3`` makes ``queue.open_prs`` nullable: ``null``
    plus a top-level ``pr_queue_unavailable`` (the reason) when the open-PR read
    failed, instead of ``0``. The key is absent when the read succeeded. The
    ``pr_queue`` section (``pr_queue/1.1``) carries ``available``/``reason`` and
    per row ``head_sha``, ``mergeable``, ``merge_state`` and ``ci``.
  - t0_index.json schema ``t0_index/1.2`` (D4b) adds ``open_outcomes``:
    dispatches without an outcome a T0 decided on, at most 10 items
    plus counts. The full section is ``open_outcomes`` in t0_state.json.
  - t0_index.json (schema ``t0_index/1.1``) drops ``terminals``,
    ``queue.active`` and ``active_dispatches`` for a compact ``live_work``.
    T-B2 (terminal-binding-afbouwen) removes ``terminals`` from t0_state.json
    and from the brief adapter as well: what is running is ``live_work``, and
    building the state never probes tmux.

Schema 2.1 changes (W4E / OI-1199):
  - feature_state union-merges register-canonical aggregation with the
    FEATURE_PLAN.md fallback fields (current_pr/next_task/assigned_track/
    assigned_role/completion_pct/total_prs/completed_prs/feature_name) so
    consumers see a single stable shape regardless of register population.
  - feature_state aggregation accepts events identified by any single ID
    (dispatch_id OR pr_number OR feature_id), matching the writer
    contract in dispatch_register.append_event. Events with no
    identifying fields are still dropped.

Index/detail split (Sprint 4a):
  - t0_index.json: cheap always-loaded index (≤50 fields, ≤5KB)
  - t0_detail/<section>.json: full per-section files loaded on-demand
  - t0_state.json: the compact snapshot behind the index (held under 80 KB by
    tests/test_t0_state_slim.py); orientation reads t0_index.json first and
    t0_detail/*.json on demand.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Path bootstrap — before importing any lib modules
# ---------------------------------------------------------------------------

_SCRIPT_DIR = Path(__file__).resolve().parent
_LIB_DIR = _SCRIPT_DIR / "lib"


def _prefer_lib_path() -> None:
    """Put scripts/lib at sys.path[0], also when PYTHONPATH already listed it.

    Run as a script, sys.path[0] is scripts/, where daily_metrics.py shadows the
    scripts/lib/daily_metrics package unless scripts/lib comes first.
    """
    lib = str(_LIB_DIR)
    while lib in sys.path:
        sys.path.remove(lib)
    sys.path.insert(0, lib)


_prefer_lib_path()

from config_runtime import central_db_flag as _central_db_flag  # noqa: E402
import state_truth  # noqa: E402
from health_status import worst_status  # noqa: E402
from ndjson_io import iter_text_lines, tail_text_lines  # noqa: E402
from event_outcome_semantics import COMPLETION_EVENT_TYPES  # noqa: E402
from vnx_paths import ensure_env, project_id_from_state_dir  # noqa: E402
from contract_invalid_ledger import build_contract_invalid_summary as _build_contract_invalid_summary_counts  # noqa: E402
from receipt_outcome import (  # noqa: E402
    BOOKKEEPING_EVENT_TYPES,
    INVALID_DISPATCH_IDS,
    OUTCOME_READER_EPOCH,
    noise_reason,
    summarize as _summarize_outcomes,
)
from open_outcomes import (
    INDEX_LIMIT as _OPEN_OUTCOMES_INDEX_LIMIT,
    build_open_outcomes as _build_open_outcomes_section,
)
try:
    from vnx_paths import resolve_central_data_dir  # noqa: E402
except ImportError:
    resolve_central_data_dir = None  # type: ignore[assignment]

_PATHS = ensure_env()
_STATE_DIR = Path(_PATHS["VNX_STATE_DIR"])
_DISPATCH_DIR = Path(_PATHS["VNX_DISPATCH_DIR"])
_DATA_DIR = Path(_PATHS["VNX_DATA_DIR"])
_PROJECT_ROOT = Path(_PATHS["PROJECT_ROOT"])

try:
    from pr_queue_state import build_pr_queue_state as _build_pqs
except ImportError:
    _build_pqs = None

try:
    import shadow_verifier as _shadow_verifier  # noqa: E402
    import shadow_logger as _shadow_logger  # noqa: E402
except ImportError:
    _shadow_verifier = None  # type: ignore[assignment]
    _shadow_logger = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(ts: str) -> Optional[datetime]:
    """Parse ISO-8601 UTC timestamp tolerating both microsecond and second
    precision and a trailing ``Z`` suffix. Returns ``None`` on failure.

    OI-949: needed for datetime-aware event sorting so mixed-precision
    timestamps (e.g. "…00.123456Z" vs "…00Z") are ordered by actual time,
    not by lexicographic collation where "." sorts before "Z".

    D1: a timestamp with neither a trailing ``Z`` nor an explicit UTC offset
    (e.g. "2026-08-07T08:01:47") parses as a NAIVE datetime. Left as-is, a
    sort key mixing this return value with an aware one (or with an aware
    fallback for a missing timestamp) raises "can't compare offset-naive and
    offset-aware datetimes" — the crash that silently took down every
    build_t0_state run for any event set containing one non-Z timestamp.
    Normalizing here, once, means every caller gets an aware value (or
    None) and never has to reason about naive/aware mixing itself.
    """
    if not ts:
        return None
    s = ts
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# D1: the aware equivalent of `datetime.min`, for sort-key fallbacks paired
# with `_parse_iso`. `_parse_iso` now always returns an aware datetime (or
# None), but a naive `datetime.min` fallback for the None case would still
# crash the comparison the moment any other element in the same sort parsed
# successfully — both sides of a sort key must share the same awareness.
_MIN_AWARE_DATETIME = datetime.min.replace(tzinfo=timezone.utc)


def _safe_json(path: Path) -> Optional[Dict[str, Any]]:
    """Load JSON from path. Returns None on OSError (absent file).
    Raises json.JSONDecodeError if the file exists but contains malformed JSON (R7.3)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    data = json.loads(text)  # propagates JSONDecodeError to caller
    return data if isinstance(data, dict) else None


def _central_state_dir_for(state_dir: Path) -> Optional[Path]:
    """Return the central state dir for the current project_id, derived from state_dir.

    Phase 6 P3: resolves project_id from the explicit ``state_dir`` first
    (central hierarchy or nearby ``.vnx-project-id``), and falls back to
    ambient ``VNX_PROJECT_ID`` only when state_dir itself is not attributable.

    Returns None when:
    - VNX_USE_CENTRAL_DB != '1' (explicit opt-in required until P5 cutover)
    - resolve_central_data_dir is unavailable
    - no project_id can be derived from state_dir and no ambient project_id exists
    - central state dir does not exist on filesystem
    - central == primary (P5 cutover guard — skip double-read)
    """
    if _central_db_flag() != "1":
        return None
    if resolve_central_data_dir is None:
        return None
    project_id = project_id_from_state_dir(state_dir) or os.environ.get("VNX_PROJECT_ID", "").strip()
    if not project_id:
        return None
    try:
        central_base = resolve_central_data_dir(project_id)
        central_state = central_base / "state"
        if not central_state.exists():
            return None
        if central_state.resolve() == state_dir.resolve():
            return None
        return central_state
    except Exception:
        return None


def _shadow_log(cmp: Any, project_id: str, read_site: str) -> None:
    """Write comparison divergences to shadow ledger if any."""
    if _shadow_logger is None or not cmp.divergences:
        return
    _shadow_logger.write_comparison_result(cmp, project_id, read_site)


def _count_md(directory: Path) -> int:
    """``.md`` files in ``directory``; 0 when it does not exist.

    Raises OSError when the directory exists but cannot be listed: not
    measurable is not zero (see _measure_queue_count).
    """
    if not directory.is_dir():
        return 0
    return sum(1 for f in directory.iterdir() if f.is_file() and f.suffix == ".md")


def _count_pending_dispatches(directory: Path) -> int:
    """Pending dispatches in both forms a store can hold, one per id.

    - ``pending/<id>/dispatch-spec.json``: the headless door's staged bundle
      (dispatch_bridge.stage). A gate bundle holding only ``final_prompt.md``
      (provider_dispatch) is not a staged dispatch and does not count.
    - ``pending/<id>.md``: the older form. Nothing writes it any more, but a
      file left in a store is still work, so it keeps counting.

    A missing directory is 0: nothing is demonstrably staged there. Raises
    OSError when the directory exists but cannot be listed.
    """
    if not directory.is_dir():
        return 0
    ids = {
        entry.stem if entry.is_file() else entry.name
        for entry in directory.iterdir()
        if (entry.is_file() and entry.suffix == ".md")
        or (entry.is_dir() and (entry / "dispatch-spec.json").is_file())
    }
    return len(ids)


_STALE_STAGED_DEFAULT_MINUTES = 30
_STALE_STAGED_MAX_ITEMS = 10


def _stale_staged_threshold() -> Tuple[int, Optional[str]]:
    """(minutes, note): the staleness threshold is the constant, and there is never a note."""
    return _STALE_STAGED_DEFAULT_MINUTES, None


def _receipt_dispatch_ids(receipts_path: Path) -> set:
    """Dispatch ids named by any receipt line; raises OSError when unreadable."""
    if not receipts_path.exists():
        return set()
    ids: set = set()
    for line in iter_text_lines(receipts_path):
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # vnx-silent-except: a torn line names no dispatch; the file read itself is what must not fail
        if isinstance(rec, dict) and rec.get("dispatch_id"):
            ids.add(str(rec["dispatch_id"]))
    return ids


def _has_dispatch_worktree(dispatch_id: str, project_root: Path, state_dir: Path) -> bool:
    """A dispatch worktree dir or its occupancy claim exists (as _build_live_work resolves it)."""
    from dispatch_worktree_isolation import (
        _dispatch_worktree_dir, _sanitize_dispatch_id, claims_dir_for_state_dir,
    )
    safe_id = _sanitize_dispatch_id(dispatch_id)
    claim = claims_dir_for_state_dir(state_dir) / f"{safe_id}.json"
    from worktree_discovery import WorktreeLocationError, discovery_roots
    if claim.exists():
        return True
    try:
        if _dispatch_worktree_dir(project_root, dispatch_id).exists():
            return True
    except WorktreeLocationError as exc:
        # Stale needs positive evidence of "no worktree"; an unresolvable location is not that.
        log.warning("worktree location unresolved for %s: %s", dispatch_id, exc)
        return True
    # The tree may live in any discovery root (create root or an old root that still holds trees).
    try:
        roots = discovery_roots(project_root)
    except WorktreeLocationError as exc:
        # Stale needs positive evidence of "no worktree"; an unresolvable location is not that.
        log.warning("worktree location unresolved for %s: %s", dispatch_id, exc)
        return True
    return any((root / f"dispatch-{safe_id}").exists() for root in roots)


def _build_stale_staged(
    dispatch_dir: Path,
    state_dir: Path,
    project_root: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Staged bundles older than the threshold with no receipt and no worktree (OI-1553).

    A failed read gives ``available: False`` with a reason, never an empty list.
    """
    minutes, note = _stale_staged_threshold()
    _central = _central_state_dir_for(state_dir)
    receipts_path = (_central if _central is not None else state_dir) / "t0_receipts.ndjson"
    pending = dispatch_dir / "pending"
    actual_now = (now if now is not None else _now_utc()).timestamp()
    try:
        if project_root is None:
            from dispatch_worktree_isolation import resolve_consumer_project_root
            project_root = resolve_consumer_project_root()
        receipted = _receipt_dispatch_ids(receipts_path)
        found: List[Tuple[float, str]] = []
        for entry in (sorted(pending.iterdir()) if pending.is_dir() else []):
            spec = entry / "dispatch-spec.json"
            if not (entry.is_dir() and spec.is_file()):
                continue
            age = (actual_now - spec.stat().st_mtime) / 60.0
            if (
                age >= minutes
                and entry.name not in receipted
                and not _has_dispatch_worktree(entry.name, project_root, state_dir)
            ):
                found.append((age, entry.name))
    except Exception as exc:  # vnx-silent-except: surfaced as available:false with the reason
        log.warning("stale_staged unreadable: %s", exc)
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}", "threshold_minutes": minutes}
    found.sort(reverse=True)
    out: Dict[str, Any] = {
        "available": True,
        "threshold_minutes": minutes,
        "count": len(found),
        "items": [
            {"dispatch_id": did, "age_minutes": int(age)}
            for age, did in found[:_STALE_STAGED_MAX_ITEMS]
        ],
        "more": max(0, len(found) - _STALE_STAGED_MAX_ITEMS),
    }
    if note:
        out["threshold_note"] = note
    return out


def _stale_staged_index_summary(section: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(section, dict) or section.get("available") is not True:
        reason = section.get("reason") if isinstance(section, dict) else None
        return {"available": False, "reason": reason or "not measured"}
    items = section.get("items") or []
    return {
        "available": True,
        "count": section.get("count", 0),
        "oldest_id": items[0]["dispatch_id"] if items else None,
    }


def _measure_queue_count(
    counter: Callable[[Path], int], directory: Path
) -> Tuple[Optional[int], Optional[str]]:
    """``(count, None)``, or ``(None, reason)`` when the directory is unreadable.

    The count feeds dispatch_guard.sh (queues.pending_count /
    queues.conflict_count). Folding a read error to 0 would read as GO while
    work may be staged, so an unreadable directory yields no number at all.
    """
    try:
        return counter(directory), None
    except OSError as exc:
        log.warning("queue directory %s unreadable: %s", directory, exc)
        return None, f"{type(exc).__name__}: {exc}"


def _queue_degraded_reasons(queues: Dict[str, Any]) -> List[str]:
    """One system_health reason per queue count that could not be measured."""
    return [
        f"queues.{field} unmeasured: {queues[reason_key]}"
        for field, reason_key in (
            ("pending_count", "pending_unmeasured_reason"),
            ("conflict_count", "conflict_unmeasured_reason"),
        )
        if queues.get(reason_key)
    ]


# ---------------------------------------------------------------------------
# DB health classification (R6.1)
# ---------------------------------------------------------------------------

_PREMIGRATION_OPS_MSGS: frozenset = frozenset({"no such table", "no such column"})


def _classify_db_error(exc: Exception) -> str:
    """Classify a sqlite3 exception for health signaling.

    Returns 'premigration' for expected missing-table/column (fallback ok),
    'degraded' for SQLITE_BUSY/LOCKED or other transient OperationalError,
    'failed' for malformed / disk-error DatabaseError.
    """
    msg = str(exc).lower()
    if any(pat in msg for pat in _PREMIGRATION_OPS_MSGS):
        return "premigration"
    if isinstance(exc, sqlite3.OperationalError):
        return "degraded"
    return "failed"


_DB_PROBE_BUSY_TIMEOUT_SECONDS = 2


def _probe_db_health_reason(db_path: Path) -> Tuple[str, Optional[str]]:
    """Read-only probe that returns ``(health, reason)`` (R6.1).

    ``health`` is 'healthy' when the file is absent (pre-migration) or when
    PRAGMA integrity_check passes, 'degraded' for SQLITE_BUSY/LOCKED, 'failed'
    for malformed / disk errors. ``reason`` is the exception text (or the
    integrity_check verdict) for anything that is not healthy, so a locked
    database reads as degraded WITH its cause instead of a bare status.
    The connection is ``mode=ro`` with a bounded busy timeout: a health probe
    must never take a write lock nor wait longer than that on a busy store.
    Non-pre-migration OperationalErrors are NOT silently swallowed as legacy
    fallbacks. PRAGMA integrity_check (not SELECT 1) is used so page-level
    corruption and garbage files are detected.
    """
    if not db_path.exists():
        return "healthy", None
    try:
        conn = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro",
            uri=True,
            timeout=_DB_PROBE_BUSY_TIMEOUT_SECONDS,
        )
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()
            if result is None or result[0] != "ok":
                return "failed", f"integrity_check: {result[0] if result else 'no result'}"
        finally:
            conn.close()
        return "healthy", None
    except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
        return _classify_db_error(exc), f"{type(exc).__name__}: {exc}"


def _probe_db_health(db_path: Path) -> str:
    """Health classification only; see ``_probe_db_health_reason``."""
    return _probe_db_health_reason(db_path)[0]


# ---------------------------------------------------------------------------
# Staleness helper (R6.4) — consumers call this at read time
# ---------------------------------------------------------------------------


def compute_staleness_seconds(
    state: Dict[str, Any],
    now: Optional[datetime] = None,
) -> float:
    """Compute real staleness from a state dict's generated_at timestamp (R6.4).

    Consumers MUST call this at read time rather than relying on any persisted
    staleness_seconds field (which was always written as 0 at build time).
    Returns 0.0 if generated_at is absent or unparseable.
    """
    ts_raw = str(state.get("generated_at") or "").strip()
    if not ts_raw:
        return 0.0
    try:
        ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        actual_now = now if now is not None else _now_utc()
        return max(0.0, (actual_now - ts).total_seconds())
    except (ValueError, AttributeError, TypeError):
        return 0.0


def describe_freshness(
    state: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> str:
    """Human-readable age of a t0_state snapshot (OI-1073 defect 3).

    The projection carries its own build timestamp in ``generated_at`` (an
    ISO-8601 UTC string written at build time). A reader built on a file
    nobody writes is the actual complaint: this helper turns that timestamp
    into a self-evident age string so "nobody wrote this since June" is
    impossible to miss. ``None`` / a dict with no ``generated_at`` reports
    "never built" rather than a misleading "0 seconds".

    Returns one of:
      - "never built"          — state is None or lacks a generated_at stamp
      - "built <human age> ago" — e.g. "built 5 minutes ago", "built 3 days ago"
      - "built just now"        — under 2 seconds old
      - "built (age unknown)"   — generated_at present but unparseable

    ``state`` is a full t0_state.json dict or the lighter t0_index.json dict
    (both carry generated_at/timestamp); callers that only have a path should
    load it first (see ``state_freshness_for_file``).
    """
    if not isinstance(state, dict):
        return "never built"
    ts_raw = str(state.get("generated_at") or state.get("timestamp") or "").strip()
    if not ts_raw:
        return "never built"
    try:
        ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError, TypeError):
        return "built (age unknown)"
    actual_now = now if now is not None else _now_utc()
    seconds = max(0.0, (actual_now - ts).total_seconds())
    return f"built {_humanize_age(seconds)} ago"


def _humanize_age(seconds: float) -> str:
    """Render a duration in seconds as a short human-readable age."""
    s = int(seconds)
    if s < 2:
        return "just now"
    if s < 60:
        return f"{s} seconds"
    if s < 3600:
        return f"{s // 60} minute{'s' if s // 60 != 1 else ''}"
    if s < 86400:
        return f"{s // 3600} hour{'s' if s // 3600 != 1 else ''}"
    days = s // 86400
    return f"{days} day{'s' if days != 1 else ''}"


def state_freshness_for_file(
    path: Path,
    now: Optional[datetime] = None,
) -> str:
    """Read a t0_state.json / t0_index.json file and return its freshness.

    Returns "never built" when the file is absent (the real complaint behind
    OI-1073: a reader on a file nobody writes). A malformed file reports
    "built (age unknown)" rather than raising — freshness is advisory.
    """
    try:
        data = _safe_json(path)
    except (OSError, json.JSONDecodeError):
        return "built (age unknown)" if path.exists() else "never built"
    return describe_freshness(data, now=now)


# ---------------------------------------------------------------------------
# Step 1: Schema init (absorbed from runtime_coordination_init.py)
# ---------------------------------------------------------------------------

def _running_from_linked_worktree() -> bool:
    """True when this ``build_t0_state.py`` lives in a linked git worktree.

    Rule: the tree root is the parent of ``scripts/``. In a linked worktree its
    ``.git`` is a file holding ``gitdir: <main>/.git/worktrees/<name>``; in a
    main checkout ``.git`` is a directory. No subprocess is started.

    The same ``.git`` rule also lives in ``git_target_guard.resolves_to_main_checkout``
    and in ``launchd_install_guard.refusal_reason``. Neither is reused here: the
    first runs ``git rev-parse`` for any path, the second is not a predicate but
    one refusal among several, and it counts every ``.git`` file (a submodule
    too) as a linked worktree.
    """
    git_entry = _SCRIPT_DIR.parent / ".git"
    if not git_entry.is_file():
        return False
    try:
        first = git_entry.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return False
    gitdir = first.partition(":")[2].strip().replace("\\", "/")
    return "/worktrees/" in gitdir


def _is_central_store_state_dir(state_dir: Path) -> bool:
    """True when ``state_dir`` is ``<central data dir>/state`` of a project.

    Uses the central resolver; a state dir outside the central root (a tmp dir
    passed by a caller or a test) is not a central store. Raises when it cannot
    decide: the caller in a linked worktree treats that as central.
    """
    if resolve_central_data_dir is None:
        raise RuntimeError("central data dir resolver unavailable")
    project_id = project_id_from_state_dir(state_dir)
    if not project_id:
        return False
    central_state = resolve_central_data_dir(project_id) / "state"
    return central_state.resolve() == Path(state_dir).resolve()


def _migration_skip(state_dir: Path) -> Optional[Dict[str, str]]:
    """Why schema init and migrations are skipped for ``state_dir``; None when they run.

    A worktree's unmerged migrations must not migrate the live central store.
    Outside a linked worktree nothing is skipped. Inside one, the central store
    is skipped, and so is a store the central-store check cannot decide on
    (fail closed). Each skip logs one WARNING naming the tree and the store.
    """
    if not _running_from_linked_worktree():
        return None
    tree = _SCRIPT_DIR.parent
    try:
        central = _is_central_store_state_dir(state_dir)
    except Exception as exc:  # vnx-silent-except: fail closed, the skip is logged here and written to system_health
        log.warning(
            "linked worktree %s: central-store check for %s raised %s; "
            "schema init and migrations skipped (fail closed)",
            tree, state_dir, type(exc).__name__,
        )
        return {
            "tree": str(tree),
            "store": str(state_dir),
            "reason": f"central-store check raised {type(exc).__name__}",
        }
    if not central:
        return None
    log.warning(
        "linked worktree %s: schema init and migrations skipped for central store %s",
        tree, state_dir,
    )
    return {"tree": str(tree), "store": str(state_dir), "reason": "central store"}


_SKIP_UNDECIDED: Any = object()


def _init_and_check_db(state_dir: Path, migration_skip: Any = _SKIP_UNDECIDED) -> bool:
    """Idempotent schema init. Returns True if DB is operational.

    ``migration_skip`` is the verdict of ``_migration_skip`` when the caller
    already took it (``build_t0_state`` also writes it into system_health, so
    it is taken once per build). Left out, it is taken here: every caller of
    this function is guarded.
    """
    from project_scope import TenantUnresolved
    from project_id_refusals import record_project_id_refusal

    if migration_skip is _SKIP_UNDECIDED:
        migration_skip = _migration_skip(state_dir)
    guarded = migration_skip is not None
    if not guarded:
        try:
            from coordination_db import db_path_from_state_dir, init_schema
            init_schema(state_dir)
            # PR-6.5d: auto-apply any pending numbered migrations (e.g. 0020 pool tables)
            # before downstream readers touch the DB. Best-effort: a migration error
            # must not block SessionStart, but surface at WARNING for operator visibility.
            try:
                from migrations.auto_apply import auto_apply
                auto_apply(db_path_from_state_dir(state_dir))
            except TenantUnresolved:
                raise
            except Exception as e:
                log.warning("migration auto_apply failed: %s", e)
            return True
        except TenantUnresolved as exc:
            record_project_id_refusal("coordination_db", state_dir, "project_id_unresolved",
                                     hook="build_t0_state_hook", error=str(exc))
            return False
        except (ImportError, OSError, sqlite3.OperationalError) as e:
            log.debug("coordination_db init failed, falling back: %s", e)
    # Fallback: check if DB already exists and has tables
    db_path = state_dir / "runtime_coordination.db"
    if not db_path.exists():
        return False
    try:
        with sqlite3.connect(str(db_path)) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            if "terminal_leases" not in tables:
                return False
    except Exception:
        return False
    # PR-6.5d fallback: DB exists but coordination_db init failed (e.g. locked).
    # Still attempt auto_apply with the known path so pending migrations run.
    if guarded:
        return True
    try:
        from migrations.auto_apply import auto_apply
        auto_apply(db_path)
    except TenantUnresolved as exc:
        record_project_id_refusal("coordination_db", state_dir, "project_id_unresolved",
                                 hook="build_t0_state_hook", error=str(exc))
        return False
    except Exception as e:
        log.warning("migration auto_apply (fallback path) failed: %s", e)
    return True


# ---------------------------------------------------------------------------
# Queue counts
# ---------------------------------------------------------------------------

def _build_queues(dispatch_dir: Path, state_dir: Path) -> Dict[str, Any]:
    # D5: what is active comes from live_work (DB + occupancy flock), not
    # from a directory the headless door never writes.
    pending, pending_reason = _measure_queue_count(
        _count_pending_dispatches, dispatch_dir / "pending"
    )
    conflict, conflict_reason = _measure_queue_count(_count_md, dispatch_dir / "conflicts")

    completed_last_hour = 0
    # Phase 6 P3: prefer central receipts when available (derived from state_dir)
    _central = _central_state_dir_for(state_dir)
    receipts_path = (_central if _central is not None else state_dir) / "t0_receipts.ndjson"
    # Wave 2a: filter central receipts by project_id to prevent cross-project contamination.
    _receipts_project_id = (
        (project_id_from_state_dir(state_dir) or os.environ.get("VNX_PROJECT_ID", "").strip())
        if _central is not None
        else None
    )
    if receipts_path.exists():
        cutoff = _now_utc() - timedelta(hours=1)
        try:
            for line in tail_text_lines(receipts_path, 500):
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                # Skip receipts from other projects; receipts without project_id pass (backward compat).
                if _receipts_project_id:
                    receipt_pid = (e.get("project_id") or "").strip()
                    if receipt_pid and receipt_pid != _receipts_project_id:
                        continue
                event = e.get("event_type") or e.get("event", "")
                if event not in COMPLETION_EVENT_TYPES and event != "quality_gate_verification":
                    continue
                ts_raw = e.get("timestamp")
                if not ts_raw:
                    continue
                try:
                    dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt.astimezone(timezone.utc) >= cutoff:
                        completed_last_hour += 1
                except ValueError as e:
                    log.debug("Malformed receipt timestamp: %s", e)
        except OSError as e:
            log.debug("Could not read receipts file %s: %s", receipts_path, e)

    queues: Dict[str, Any] = {
        "pending_count": pending,
        "completed_last_hour": completed_last_hour,
        "conflict_count": conflict,
    }
    if pending_reason:
        queues["pending_unmeasured_reason"] = pending_reason
    if conflict_reason:
        queues["conflict_unmeasured_reason"] = conflict_reason
    return queues


# ---------------------------------------------------------------------------
# Contract-invalid visibility (OI-1638)
# ---------------------------------------------------------------------------
#
# envelope_govern.py's report-body-contract check already stamps
# ``status: "contract_invalid"`` on a receipt when a worker's report fails
# validate_body() — measured 05-09 at 350+ live receipts across every
# provider lane. Nothing surfaced that count at SessionStart before this:
# every existing reader (weekly_digest.py, learning_loop.py,
# check_active_drain.py, ...) treats it as one more failure-bucket literal
# for its own purpose, never as a standalone signal a human sees on arrival.
# This reader mirrors _build_queues' central-store-aware receipts-path
# resolution so the count reflects whichever ledger this session's tracks
# actually live in (central per-project store when opted in, else local).

def _build_contract_invalid_summary(state_dir: Path) -> Dict[str, Any]:
    """SessionStart counters for contract_invalid receipts (OI-1638 gevolg 1).

    Never raises: an absent/unreadable ledger degrades to an all-zero
    summary via contract_invalid_ledger.build_contract_invalid_summary,
    which itself never raises on a missing file.
    """
    _central = _central_state_dir_for(state_dir)
    receipts_path = (_central if _central is not None else state_dir) / "t0_receipts.ndjson"
    _project_id = (
        (project_id_from_state_dir(state_dir) or os.environ.get("VNX_PROJECT_ID", "").strip())
        if _central is not None
        else None
    )
    summary = _build_contract_invalid_summary_counts(receipts_path, project_id=_project_id)
    summary.pop("total", None)  # it only grows, so it asks for nothing at a start
    return summary


# ---------------------------------------------------------------------------
# Auto-dream review queue (ADR-019 / OI-896)
# ---------------------------------------------------------------------------
#
# ADR-019 §3 makes T0 review mandatory for every auto-dream consolidation
# cycle in its first 30 days. The consolidator writes a pending-review.json
# per completed cycle, but before this reader NOTHING in the fabric consumed
# it (grep for list_pending_reviews hit only scripts/dream/ itself). A
# mandatory human gate without a notification is skipped by construction.
# This section surfaces the queue at every SessionStart — and the zero case
# explicitly (pending_count: 0), because an absent review queue is as much a
# signal as a populated one.

def _resolve_dream_data_root(state_dir: Path) -> Path:
    """Resolve the data root that owns the dream/ state subtree.

    Central installs keep dream reviews under the central data root
    (``~/.vnx-data/<project_id>/state/dream``); repo-local installs under
    ``<data>/state/dream`` where ``state_dir`` is ``<data>/state``.
    """
    central = _central_state_dir_for(state_dir)
    if central is not None:
        return central.parent
    return state_dir.parent if state_dir.name == "state" else state_dir


def _build_dream_reviews(state_dir: Path, project_id: str) -> Dict[str, Any]:
    """Pending auto-dream consolidation reviews awaiting T0 approval (OI-896).

    Best-effort and never raises: an unavailable identity, an import failure,
    or an unreadable review dir degrades to ``available=False`` with a visible
    ``pending_count: 0`` rather than blocking SessionStart.

    Returned shape:
      - ``available``: True when the reader ran (even for a zero queue).
      - ``pending_count``: number of cycles awaiting operator review.
      - ``oldest_age_seconds``: age of the oldest waiting review, or None
        when the queue is empty.
      - ``pending_reviews``: per-cycle summary (cycle_id, input_count,
        created_at, age_seconds, created_at_source).
      - ``unreadable_count``: review files that did not parse; a zero queue
        only counts as measured while this is 0.
    """
    empty: Dict[str, Any] = {
        "available": False,
        "pending_count": 0,
        "oldest_age_seconds": None,
        "unreadable_count": 0,
        "pending_reviews": [],
    }
    pid = (project_id or "").strip()
    if not pid:
        return empty
    try:
        _prefer_lib_path()
        from dream_liveness import read_reviews
        return read_reviews(_resolve_dream_data_root(state_dir), pid, now=_now_utc())
    except Exception:
        return empty


# ---------------------------------------------------------------------------
# Open items (open_items.json, the source; open_items_digest.json is a copy)
# ---------------------------------------------------------------------------

# Wave 1 shadow — _collect_open_items is the 3-state dispatcher; the read
# itself lives in _collect_open_items_per_project.

_OPEN_ITEMS_SQL_TEMPLATE = "open_items.json"
_OPEN_ITEM_STATUSES = frozenset({"open", "done", "deferred", "wontfix"})
_OPEN_ITEM_SEVERITIES = frozenset({"blocker", "warn", "info"})


def _section_unavailable(reason: str) -> Dict[str, Any]:
    """A section whose source gives no answer: the reason and no number."""
    return {"available": False, "reason": reason}


def _collect_open_items_per_project(project_id: str, state_dir: Path) -> Dict[str, Any]:
    """Counts and top blockers of this project's items in ``open_items.json``.

    A source that is absent, empty or corrupt is ``available: false`` without a number. An item of another project
    is left out (ADR-007). ``unknown_count``: open-or-not or the severity could not be told; absent when it is 0.
    """
    if not project_id:
        return _section_unavailable("no project_id: open items are read per project (ADR-007)")
    try:
        if not (state_dir / "open_items.json").is_file():
            return _section_unavailable("open_items.json is absent")
        from open_items_manager import read_items
        raw = read_items(state_dir).get("items")
    except (Exception, SystemExit) as exc:  # vnx-silent-except: returned as unavailable with its kind
        return _section_unavailable(f"open_items.json is unreadable, empty or corrupt ({type(exc).__name__})")
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        return _section_unavailable("open_items.json holds no valid list of items")
    own = [item for item in raw if item.get("project_id") in (None, "", project_id)]
    still_open = [item for item in own if item.get("status") == "open"]
    blockers = [item for item in still_open if item.get("severity") == "blocker"]
    unknown = sum(str(item.get("status")) not in _OPEN_ITEM_STATUSES for item in own)
    unknown += sum(str(item.get("severity")) not in _OPEN_ITEM_SEVERITIES for item in still_open)
    return {
        "available": True,
        "open_count": len(still_open),
        "blocker_count": len(blockers),
        "top_blockers": [{key: item.get(key) for key in ("id", "title", "pr_id")} for item in blockers[:3]],
        **({"unknown_count": unknown} if unknown else {}),
    }


def _collect_open_items_central(project_id: str) -> Dict[str, Any]:
    if not project_id or resolve_central_data_dir is None:
        return _section_unavailable("the central store cannot be resolved")
    try:
        central_state = resolve_central_data_dir(project_id) / "state"
    except Exception as exc:  # vnx-silent-except: returned as unavailable with its kind
        return _section_unavailable(f"the central store cannot be resolved ({type(exc).__name__})")
    return _collect_open_items_per_project(project_id, central_state)


def _collect_open_items(project_id: str, state_dir: Path) -> Dict[str, Any]:
    flag = _central_db_flag()
    if flag == "":
        return _collect_open_items_per_project(project_id, state_dir)
    if flag == "1":
        return _collect_open_items_central(project_id)
    # flag == "shadow": read both, compare via metric 4; metric 1 skipped because
    # a section is counts, without a project_id field to scope-check against.
    legacy_result = _collect_open_items_per_project(project_id, state_dir)
    central_result = _collect_open_items_central(project_id)
    if _shadow_verifier is not None:
        cmp = _shadow_verifier.compare(
            [legacy_result],
            [central_result],
            project_id=project_id,
            read_site="build_t0_state._collect_open_items",
            sql_template=_OPEN_ITEMS_SQL_TEMPLATE,
            metric_id=4,
            table="open_items",
        )
        _shadow_log(cmp, project_id, "build_t0_state._collect_open_items")
    return legacy_result


# ---------------------------------------------------------------------------
# Quality digest (reads t0_quality_digest.json)
# ---------------------------------------------------------------------------

def _build_quality_digest(state_dir: Path) -> Dict[str, Any]:
    """Counts of ``t0_quality_digest.json``; absent, empty or corrupt is ``available: false`` and no zeros."""
    digest_path = state_dir / "t0_quality_digest.json"
    if not digest_path.exists():
        return _section_unavailable("t0_quality_digest.json is absent")
    try:
        data = _safe_json(digest_path)
        summary = data["summary"]
        sections = summary["sections"]
        counts = {
            "operational_defects": sections["operational_defects"],
            "prompt_tuning_items": sections["prompt_config_tuning"],
            "governance_health_items": sections["governance_health"],
            "total_items": summary["total_recommendations"],
            "critical_high_count": summary["critical_or_high_count"],
        }
    except (ValueError, KeyError, TypeError) as exc:
        return _section_unavailable(f"t0_quality_digest.json is unreadable, empty or corrupt ({type(exc).__name__})")
    if any(type(count) is not int for count in counts.values()):
        return _section_unavailable("t0_quality_digest.json holds a count that is no number")
    # the writer names its time ``updated_at`` in this file and ``run_at`` in the NDJSON one
    return {"available": True, **counts, "generated_at": data.get("updated_at") or data.get("run_at")}


# ---------------------------------------------------------------------------
# Live work (D5 fabric-state-herstel): runtime_coordination.db + occupancy flock
# ---------------------------------------------------------------------------
#
# What is running now comes from the two places that know: the ``dispatches``
# rows the door moves to claimed/delivering (dispatch_cli.py) and the occupancy
# flock the envelope holds from worktree creation to removal
# (dispatch_worktree_isolation._acquire_occupancy). The old readers scanned
# ``dispatches/active/``, which the headless door never writes, and the
# terminals, which the headless lane does not use.
#
# Life is "lock held", not "row is young": a headless run of 90 minutes is
# live as long as its holder is alive, and the kernel drops the lock the
# instant the holder dies. A row in flight without a held lock gets a short
# run-up (claim -> worktree) and is stale after that.

_LIVE_WORK_STARTUP_GRACE_SECONDS = 120
_LIVE_WORK_DB_BUSY_TIMEOUT_MS = 2000
_INDEX_LIVE_WORK_LIVE_CAP = 8
_INDEX_LIVE_WORK_STALE_CAP = 5
_DISPATCH_BRANCH_PREFIX = "dispatch/"


def _parse_utc(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _live_work_unavailable(reason: str, *, read_error: bool) -> Dict[str, Any]:
    """``read_error`` separates a read that raised (locked, malformed: health
    degrades) from a precondition that was not met (no project_id, no DB, a
    pre-migration schema: the R6.1 fallback, reported but not degrading)."""
    return {"available": False, "reason": reason, "read_error": read_error}


# Without these the read is unscoped (project_id, ADR-007) or has nothing to
# classify: a store lacking one is pre-migration and live_work is unavailable.
_LIVE_WORK_REQUIRED_COLUMNS = ("dispatch_id", "state", "project_id")
# Selected when present, NULL otherwise. claimed_at arrives only with
# migration 0026 (website-vincentvandeth had none on 29-09); the others are in
# the base schema but a legacy table without them still has live work.
_LIVE_WORK_OPTIONAL_COLUMNS = ("track", "gate", "created_at", "updated_at", "claimed_at")


class LiveWorkSchemaError(Exception):
    """The ``dispatches`` table lacks a column live_work cannot do without."""

    def __init__(self, missing: List[str], table_exists: bool = True) -> None:
        self.missing = missing
        super().__init__(
            f"dispatches lacks required column(s): {', '.join(missing)}"
            if table_exists else "no dispatches table"
        )


def _read_in_flight_rows(db_path: Path, project_id: str, states: List[str]) -> List[tuple]:
    """In-flight ``dispatches`` rows of *project_id*, newest first.

    Each row is ``(dispatch_id, state, track, gate, created_at, updated_at,
    claimed_at)``; an optional column the table does not have reads as None.
    Raises LiveWorkSchemaError for a missing required column, sqlite3.Error
    for a read that fails.
    """
    conn = sqlite3.connect(
        f"file:{db_path}?mode=ro", uri=True,
        timeout=_LIVE_WORK_DB_BUSY_TIMEOUT_MS / 1000,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout = {_LIVE_WORK_DB_BUSY_TIMEOUT_MS}")
        present = {row[1] for row in conn.execute("PRAGMA table_info(dispatches)")}
        missing = [c for c in _LIVE_WORK_REQUIRED_COLUMNS if c not in present]
        if missing:
            raise LiveWorkSchemaError(missing, table_exists=bool(present))
        select = ", ".join(
            [*_LIVE_WORK_REQUIRED_COLUMNS[:2]]
            + [c if c in present else f"NULL AS {c}" for c in _LIVE_WORK_OPTIONAL_COLUMNS]
        )
        order = "created_at DESC" if "created_at" in present else "rowid DESC"
        placeholders = ",".join("?" for _ in states)
        return conn.execute(
            f"SELECT {select} FROM dispatches"
            f" WHERE project_id = ? AND state IN ({placeholders}) ORDER BY {order}",
            (project_id, *states),
        ).fetchall()
    finally:
        conn.close()


def _link_open_prs(
    pr_queue: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Map dispatch_id -> PR number via ``dispatch/<id>`` branches, plus every open PR."""
    pr_by_dispatch: Dict[str, Any] = {}
    linked_prs: List[Dict[str, Any]] = []
    for pr in (pr_queue or {}).get("open_prs") or []:
        branch = str(pr.get("branch") or "")
        dispatch_id = (
            branch[len(_DISPATCH_BRANCH_PREFIX):]
            if branch.startswith(_DISPATCH_BRANCH_PREFIX) else None
        )
        if dispatch_id:
            pr_by_dispatch[dispatch_id] = pr.get("number")
        linked_prs.append({"number": pr.get("number"), "dispatch_id": dispatch_id})
    return pr_by_dispatch, linked_prs


def _classify_live_row(
    row: tuple, claims_dir: Path, now: datetime, pr_by_dispatch: Dict[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    """(bucket, item) for one in-flight row, judged by the lock in *claims_dir*."""
    from dispatch_worktree_isolation import probe_occupancy

    dispatch_id, state, track, gate, created_at, updated_at, claimed_at = row
    started = _parse_utc(claimed_at) or _parse_utc(updated_at) or _parse_utc(created_at)
    age = int((now - started).total_seconds()) if started else None
    try:
        lock = probe_occupancy(claims_dir, dispatch_id)
    except OSError as exc:
        lock = f"unmeasured: {exc}"
    if lock == "held":
        bucket = "live"
    elif lock.startswith("unmeasured"):
        bucket = "unmeasured"
    elif age is not None and age < _LIVE_WORK_STARTUP_GRACE_SECONDS:
        bucket = "starting"
    else:
        bucket = "stale"
    return bucket, {
        "dispatch_id": dispatch_id,
        "state": state,
        "age_seconds": age,
        "lock": lock,
        "track": track,
        "gate": gate,
        "started_at": started.isoformat() if started else None,
        "pr": pr_by_dispatch.get(dispatch_id),
    }


def _bucket_live_rows(
    rows: List[tuple], claims_dir: Path, now: datetime, pr_by_dispatch: Dict[str, Any],
) -> Dict[str, List[Dict[str, Any]]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {
        "live": [], "starting": [], "stale": [], "unmeasured": [],
    }
    for row in rows:
        bucket, item = _classify_live_row(row, claims_dir, now, pr_by_dispatch)
        buckets[bucket].append(item)
    return buckets


def _attach_warnings(buckets: Dict[str, List[Dict[str, Any]]], state_dir: Path, project_id: str) -> None:
    """Give every item its builder warnings (ADR-112); the folder is listed once per build."""
    listing = None
    for item in (i for items in buckets.values() for i in items):
        try:
            import builder_warnings

            listing = listing or builder_warnings.list_warnings(state_dir, project_id)
            item["warnings"] = builder_warnings.read_warnings(
                state_dir, project_id, item["dispatch_id"],
                since=_parse_utc(item["started_at"]), listing=listing,
            )
        except Exception as exc:  # vnx-silent-except: returned as a visible unreadable entry; never breaks the state build
            item["warnings"] = [{"kind": "unreadable", "reason": f"reader_raised:{type(exc).__name__}"}]


def _build_live_work(
    state_dir: Path,
    project_id: str,
    pr_queue: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """In-flight dispatches of *project_id*, classified by their occupancy lock.

    ``live``: lock held. ``starting``: no lock yet, younger than the run-up.
    ``stale``: no lock, older than the run-up. ``unmeasured``: the lock probe
    itself raised. Open PRs are linked to their dispatch via ``dispatch/<id>``.

    ADR-007: the rows are filtered on project_id and the lock is probed in the
    claim registry of the same state dir, which belongs to one project only
    (``claims_dir_for_state_dir``, shared with the writer). Another project's
    lock under a colliding dispatch_id lives in its own state dir and is never
    seen here.

    A failed DB read returns ``{"available": False, "reason": ...}``, never an
    empty list that reads as "nothing running".
    """
    from coordination_db import IN_FLIGHT_DISPATCH_STATES
    from dispatch_worktree_isolation import claims_dir_for_state_dir
    from project_scope import TenantUnresolved, resolve_stamp_project_id
    from project_id_refusals import record_project_id_refusal

    db_path = state_dir / "runtime_coordination.db"
    try:
        if not project_id:
            raise TenantUnresolved("no project_id: refusing an unscoped dispatches read")
        project_id = resolve_stamp_project_id(explicit=project_id, db_path=db_path)
    except TenantUnresolved as exc:
        record_project_id_refusal("coordination_db", state_dir, "project_id_unresolved",
                                 hook="build_t0_state_hook", error=str(exc))
        return _live_work_unavailable(
            f"project_id_unresolved: no project_id for live work: {exc}", read_error=False,
        )
    if not db_path.exists():
        return _live_work_unavailable(
            f"runtime_coordination.db not found at {db_path}", read_error=False,
        )

    states = sorted(IN_FLIGHT_DISPATCH_STATES)
    try:
        rows = _read_in_flight_rows(db_path, project_id, states)
    except LiveWorkSchemaError as exc:
        return _live_work_unavailable(f"premigration: {exc}", read_error=False)
    except sqlite3.Error as exc:
        kind = _classify_db_error(exc)
        return _live_work_unavailable(
            f"{kind}: {type(exc).__name__}: {exc}", read_error=(kind != "premigration"),
        )

    pr_by_dispatch, linked_prs = _link_open_prs(pr_queue)
    actual_now = now if now is not None else _now_utc()
    claims_dir = claims_dir_for_state_dir(state_dir)
    buckets = _bucket_live_rows(rows, claims_dir, actual_now, pr_by_dispatch)
    _attach_warnings(buckets, state_dir, project_id)

    return {
        "available": True,
        "in_flight_states": states,
        "startup_grace_seconds": _LIVE_WORK_STARTUP_GRACE_SECONDS,
        **buckets,
        "counts": {name: len(items) for name, items in buckets.items()},
        "open_prs": linked_prs,
    }


def _project_id_for(state_dir: Path) -> str:
    """The project a state dir belongs to; ambient VNX_PROJECT_ID as the fallback."""
    return project_id_from_state_dir(state_dir) or os.environ.get("VNX_PROJECT_ID", "").strip()


def _live_degraded_reasons(live_work: Dict[str, Any], queues: Dict[str, Any]) -> List[str]:
    """One system_health reason per live section whose read raised.

    A precondition that was not met (no DB, no project_id, a pre-migration
    schema) is ``available: false`` without ``read_error`` and is no reason.
    """
    return (
        ([f"live_work unavailable: {live_work.get('reason')}"] if live_work.get("read_error") else [])
        + _queue_degraded_reasons(queues)
    )


def measure_live_sections(
    state_dir: Path,
    dispatch_dir: Path,
    pr_queue: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """``live_work`` and ``queues`` measured now, from the sources build_t0_state reads.

    ``vnx status --json --live`` calls this so dispatch_guard.sh decides on the
    dispatches table, the occupancy flock and ``dispatches/pending`` as they are
    at the call, not as the last build saw them (OI-2268). *pr_queue* only links
    open PRs to their rows; it decides nothing.

    A section whose measurement raises comes back unavailable (``live_work``)
    or with ``None`` counts plus a ``*_unmeasured_reason`` (``queues``), never
    as an empty list or a zero. ``degraded_reasons`` names every read that
    failed, in the words build_t0_state puts in system_health.
    """
    try:
        live_work = _build_live_work(state_dir, _project_id_for(state_dir), pr_queue)
    except Exception as exc:  # vnx-silent-except: the failure is returned as live_work unavailable with its reason, and degrades system_health
        live_work = _live_work_unavailable(
            f"measurement raised: {type(exc).__name__}: {exc}", read_error=True,
        )
    try:
        queues = _build_queues(dispatch_dir, state_dir)
    except Exception as exc:  # vnx-silent-except: the failure is returned as unmeasured counts with their reason, and degrades system_health
        reason = f"measurement raised: {type(exc).__name__}: {exc}"
        queues = {
            "pending_count": None,
            "conflict_count": None,
            "pending_unmeasured_reason": reason,
            "conflict_unmeasured_reason": reason,
        }
    return {
        "live_work": live_work,
        "queues": queues,
        "degraded_reasons": _live_degraded_reasons(live_work, queues),
    }


def _slim_warnings(warnings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The index has a size budget: the command is cut shorter there."""
    return [{**w, "waits_on": w["waits_on"][:60]} if w.get("waits_on") else w for w in warnings]


def _live_work_index_summary(live_work: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact live_work for the always-loaded t0_index.json (<=5KB budget).

    Lists are capped; ``counts`` keeps the true totals so a cap never reads
    as "fewer running".
    """
    live_work = live_work or {}
    if not live_work.get("available"):
        return {"available": False, "reason": live_work.get("reason") or "live_work not built"}

    def _slim(item: Dict[str, Any], *keys: str) -> Dict[str, Any]:
        slim = {k: item.get(k) for k in keys}
        if item.get("warnings"):
            slim["warnings"] = _slim_warnings(item["warnings"])
        return slim

    running = (live_work.get("live") or []) + (live_work.get("starting") or [])
    unmeasured = (live_work.get("unmeasured") or [])[:_INDEX_LIVE_WORK_STALE_CAP]
    warned = {i.get("dispatch_id"): _slim_warnings(i["warnings"]) for i in unmeasured if i.get("warnings")}
    return {
        **({"unmeasured_warnings": warned} if warned else {}),
        "available": True,
        "counts": live_work.get("counts") or {},
        "live": [
            _slim(i, "dispatch_id", "state", "age_seconds", "pr")
            for i in running[:_INDEX_LIVE_WORK_LIVE_CAP]
        ],
        "stale": [
            _slim(i, "dispatch_id", "state", "age_seconds", "lock")
            for i in (live_work.get("stale") or [])[:_INDEX_LIVE_WORK_STALE_CAP]
        ],
        "unmeasured": [i.get("dispatch_id") for i in unmeasured],
        "open_prs": [
            p for p in (live_work.get("open_prs") or []) if p.get("dispatch_id")
        ][:_INDEX_LIVE_WORK_LIVE_CAP],
    }


# ---------------------------------------------------------------------------
# Open outcomes (fabric-state-herstel D4b)
# ---------------------------------------------------------------------------

def _build_open_outcomes(state_dir: Path, project_id: str) -> Dict[str, Any]:
    """Dispatches of this project without an outcome a T0 decided on.

    Read from the same store as the receipts (central when enabled). Replaces
    the byte cursor of ``receipt_query.py pull``: nothing is consumed, every
    T0 sees the same list, and a dispatch leaves it through a decision in
    ``t0_decision_log.jsonl`` (``receipt_query.py decide``). A review-gate
    obligation parked at the retry cap (R10, kind ``gate_retry_cap``) is read
    from this project's own state dir, where the obligation runner writes it.
    """
    _central = _central_state_dir_for(state_dir)
    try:
        return _build_open_outcomes_section(
            _central if _central is not None else state_dir,
            project_id=project_id,
            limit=_OPEN_OUTCOMES_INDEX_LIMIT,
            obligations_dir=state_dir / "review_gates" / "obligations",
        )
    except Exception as exc:  # vnx-silent-except: a bad section must not break the build; it says why
        log.warning("open_outcomes unavailable: %s", exc)
        return {"available": False, "reason": f"open_outcomes read failed: {exc}"}


_INDEX_OPEN_OUTCOME_REASON_MAX = 60
_INDEX_PR_CHAINS_LIMIT = 5


def _build_pr_chains(state_dir: Path, project_id: str, pr_queue: Dict[str, Any]) -> Dict[str, Any]:
    """The pr-carry chains T0 has to look at (RA-1d); only a complete list of open PRs leaves one out."""
    try:
        import pr_carry  # type: ignore[import]
        from pr_queue_state import OPEN_PR_LIMIT  # type: ignore[import]
        rows = pr_queue.get("open_prs")
        measured = (pr_queue.get("available") is True and isinstance(rows, list) and len(rows) < OPEN_PR_LIMIT
                    and all(type(row.get("number")) is int for row in rows))
        open_prs = {row["number"] for row in rows} if measured else None
        found = pr_carry.waiting_chains(_central_state_dir_for(state_dir) or state_dir, project_id, open_prs)
        return {"available": True, "prs_measured": measured, **found}
    except Exception as exc:  # vnx-silent-except: a bad section must not break the build; it says why
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}


def _pr_chains_index_summary(section: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Short ``pr_chains`` for t0_index.json; the full items are in t0_state.json."""
    section = section or {}
    if section.get("available") is not True:
        return {"available": False, "reason": section.get("reason") or "pr_chains missing from the state"}
    items = section["items"]
    short = {"available": True, "counts": section["counts"],
             "items": [{k: i[k] for k in ("pr", "code", "step") if k in i} for i in items[:_INDEX_PR_CHAINS_LIMIT]]}
    if len(items) > _INDEX_PR_CHAINS_LIMIT:
        short["more"] = len(items) - _INDEX_PR_CHAINS_LIMIT
    return short


def _permission_open_view(state_dir: Path, project_id: str) -> Dict[str, Any]:
    """Open permission proposals plus notifications, read only (permissieblokkades-leren L6)."""
    try:
        import permission_chain  # type: ignore[import]
        return permission_chain.open_view(state_dir, project_id)
    except Exception as exc:  # vnx-silent-except: a bad section must not break the build; it says why
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}


def _open_outcomes_index_summary(oo: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact open_outcomes for the always-loaded t0_index.json (<=5KB budget):
    the counts (also per kind), and per item only what a T0 needs to pick it
    up. The full items (kind, status, last_seen) are in t0_state.json."""
    oo = oo or {}
    if not oo.get("available"):
        return {"available": False, "reason": oo.get("reason") or "open_outcomes not built"}
    return {
        "available": True,
        "total": oo.get("total", 0),
        "by_outcome": oo.get("by_outcome") or {},
        "by_kind": oo.get("by_kind") or {},
        "more": oo.get("more", 0),
        "readings_left_out": oo.get("readings_left_out"),
        "items": [
            {
                "dispatch_id": i.get("dispatch_id"),
                "outcome": i.get("outcome"),
                "reason": (i.get("reason") or "")[:_INDEX_OPEN_OUTCOME_REASON_MAX],
            }
            for i in (oo.get("items") or [])[:_OPEN_OUTCOMES_INDEX_LIMIT]
        ],
    }


# ---------------------------------------------------------------------------
# Recent receipts (last N lines from t0_receipts.ndjson)
# ---------------------------------------------------------------------------

# The ledger carries test noise (pytest fixtures, temp-dir report paths,
# MagicMock leaks) and two outcome receipts per dispatch. Which lines are noise
# and what a dispatch's outcome is now belongs to ``receipt_outcome`` (fabric-
# state-herstel D3/D4a); this reader only lays the outcome out as a T0 view.
# OUTCOME_READER_EPOCH dates that switch: the ledger is append-only (ADR-005),
# only the reader's interpretation changed, so a delta against an older cached
# view has an auditable reason.
RECENT_RECEIPTS_OUTCOME_EPOCH = OUTCOME_READER_EPOCH


_UNSCOPED_PROJECT = "\x00unscoped"


def _infer_next_action(r: Dict[str, Any]) -> str:
    s = (r.get("status") or "").lower()
    if s in ("done", "success"):
        return "review" if r.get("pr_id") or r.get("pr") else "merge_ready"
    if s in ("failed", "failure"):
        return "fix_needed"
    if s in ("requested", "queued", "running"):
        return "wait"
    return "verify"


def _build_recent_receipts(
    state_dir: Path,
    project_id: str = "",
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """Top-N most recent receipts (any status), with T0-view filter.

    Filters by project_id when provided; accepts receipts with no project_id
    for backward compat. Returns T0-relevant fields only — token_usage and
    contract_hash are intentionally excluded to keep the snapshot lean.
    """
    # Phase 6 P3: prefer central receipts when available
    _central = _central_state_dir_for(state_dir)
    receipts_path = (_central if _central is not None else state_dir) / "t0_receipts.ndjson"
    if not receipts_path.exists():
        return []

    try:
        lines = tail_text_lines(receipts_path, 2000)
    except OSError:
        return []

    receipts: List[Dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if isinstance(r, dict):
            receipts.append(r)

    if not project_id:
        # No project given: read the ledger unscoped, as before. The outcome
        # fold keys its foreign-project filter on a concrete id.
        receipts = [{k: v for k, v in r.items() if k != "project_id"} for r in receipts]
        project_id = _UNSCOPED_PROJECT

    outcomes = _summarize_outcomes(receipts, project_id=project_id)["outcomes"]

    lines_by_dispatch: Dict[str, List[Dict[str, Any]]] = {}
    for r in receipts:
        did = str(r.get("dispatch_id") or "").strip()
        if (did.lower() in INVALID_DISPATCH_IDS
                or r.get("event_type") in BOOKKEEPING_EVENT_TYPES
                or noise_reason(r, project_id) is not None):
            continue
        lines_by_dispatch.setdefault(did, []).append(r)

    recs: List[Dict[str, Any]] = []
    for outcome in outcomes:
        own = lines_by_dispatch.get(outcome["dispatch_id"])
        if not own:
            continue
        view = _outcome_view(outcome, own)
        recs.append(view)
    return sorted(
        recs,
        key=lambda x: (
            _parse_iso(str(x.get("timestamp") or "")) or _MIN_AWARE_DATETIME,
            str(x.get("timestamp") or ""),
        ),
        reverse=True,
    )[:limit]


def _outcome_view(outcome: Dict[str, Any], own: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One T0 row for a dispatch: the outcome's status, plus the newest known
    terminal, commit, PR and report path from the dispatch's own lines."""
    def newest(*keys: str) -> Any:
        for r in reversed(own):
            for key in keys:
                value = r.get(key)
                if value not in (None, "", "unknown"):
                    return value
        return None

    last = own[-1]
    return {
        "timestamp": last.get("timestamp"),
        "dispatch_id": outcome["dispatch_id"],
        "event_type": last.get("event_type") or last.get("event"),
        "status": outcome["status"],
        "terminal": newest("terminal"),
        "commit_hash": newest("commit_hash", "commit"),
        "pr_id": newest("pr_id", "pr"),
        "report_evidence_path": newest("report_path", "evidence"),
        "next_action": _infer_next_action({"status": outcome["status"], "pr_id": newest("pr_id", "pr")}),
    }


# ---------------------------------------------------------------------------
# Git context
# ---------------------------------------------------------------------------

def _checkout_name(rev_parse: str) -> str:
    """``main``, the folder name of a linked worktree, or ``unknown``; never a path. Reads git dir, common dir, top."""
    lines = rev_parse.splitlines()
    if len(lines) != 3:
        return "unknown"
    return "main" if lines[0] == lines[1] else Path(lines[2]).name


def _build_git_context() -> Dict[str, Any]:
    def _run(*cmd: str) -> str:
        try:
            return subprocess.check_output(
                list(cmd), cwd=str(_PROJECT_ROOT),
                stderr=subprocess.DEVNULL, text=True, timeout=3,
            ).strip()
        except Exception:
            return ""

    branch = _run("git", "rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    log_out = _run("git", "log", "--oneline", "-5")
    commits = [l.strip() for l in log_out.splitlines() if l.strip()] if log_out else []
    status_out = _run("git", "status", "--porcelain")
    uncommitted = bool(status_out.strip())

    return {
        "branch": branch,
        "checkout": _checkout_name(_run("git", "rev-parse", "--path-format=absolute", "--git-dir",
                                        "--git-common-dir", "--show-toplevel")),
        "last_5_commits": commits,
        "uncommitted_changes": uncommitted,
    }


# ---------------------------------------------------------------------------
# Launchd-job liveness (Golf 1B, absence-is-loud / ledger-is-falsifiable)
#
# daemon_liveness (D2, above) already gives t0_state.json first-class, tri-
# state (running/absent/unknown) visibility into the always-on daemons
# launchd keeps alive (the daemon_register table). It covers ONLY that
# table. The seven com.vnx.* launchd-scheduled BATCH jobs declared in
# scripts/launchd/*.plist (producer-freshness-monitor, gate-obligation-
# runner, nightly-intelligence-pipeline, receipt-classifier-batch, ledger-
# health, conversation-analyzer, headless-trigger) had ZERO visibility here
# before this: measured live while building this module, `launchctl list`
# showed conversation-analyzer/gate-obligation-runner/ledger-health/producer-
# freshness-monitor loaded (TWO of those four with a nonzero last-exit-status
# -- gate-obligation-runner=11, ledger-health=1, i.e. loaded but failing)
# while headless-trigger/nightly-intelligence-pipeline/receipt-classifier-
# batch were not loaded at all. A "the process exists" proxy (daemon_liveness)
# cannot see any of this: these jobs are not supposed to be a running PID
# most of the time, only loaded-and-scheduled.
#
# Same tri-state discipline as daemon_register.py, never collapsed to two
# values: "loaded" (measured, now) / "not_loaded" (measured absence, a real
# finding) / "unknown" (launchctl itself could not be queried). A fourth state,
# "parked", is a measured absence that an operator decision explains
# (beacon_register.PARKED_LAUNCHD_JOBS, with a reason): it is not a finding and
# does not count toward overall. Parking covers the absence only; a parked job
# that IS loaded reads "loaded", with its live exit status. "since when"
# is a SEPARATE fact -- launchctl list carries no timestamp, so it comes from
# the most recent matching record in job_exits.ndjson's existing launchd-
# harvest stream (scripts/lib/job_exit_capture.py) when one exists, and is
# explicitly None (with since_measured=False) -- never a fabricated value --
# when no harvest history exists yet.
# ---------------------------------------------------------------------------

_JOB_EXITS_TAIL_LINES = 2000


# OI-1509/OI-1510 (golf 3): a per-project launchd template's Label carries
# this literal placeholder in the TEMPLATE FILE (e.g.
# "com.vnx.gate-obligation-runner.${VNX_PROJECT_ID}") so two projects
# installing it never collide on one launchd Label -- see
# scripts/launchd/com.vnx.gate-obligation-runner.plist and
# scripts/launchd/reload_plist.sh. The INSTALLED job's real Label has this
# resolved to an actual project id (e.g. "...vnx-dev"). A register built
# from the raw, un-resolved template text would therefore never match what
# `launchctl list` actually reports for that job -- see
# _resolve_launchd_label below.
_LAUNCHD_PROJECT_ID_PLACEHOLDER = "${VNX_PROJECT_ID}"


def _resolve_launchd_label(label: str, project_id: Optional[str]) -> str:
    """Resolve a launchd Label read from a template against this project's
    own id, mirroring the substitution ``reload_plist.sh`` and
    ``vnx_cli.commands.init_cmd._install_launchd_agent`` apply at install
    time. A label with no placeholder is returned unchanged -- most
    templates in this repo are not per-project. A label WITH the
    placeholder but no resolvable ``project_id`` is ALSO returned
    unchanged, deliberately: the caller cannot then match that literal,
    unresolved string against any real ``launchctl list`` label, and reads
    it as "cannot judge this job" (an explicit unknown) rather than
    fabricating a guessed label that would either never match (permanent
    false fail) or accidentally match another project's job of the same
    family."""
    if _LAUNCHD_PROJECT_ID_PLACEHOLDER not in label:
        return label
    if not project_id:
        return label
    return label.replace(_LAUNCHD_PROJECT_ID_PLACEHOLDER, project_id)


def _scan_launchd_dir(
    launchd_dir: Optional[Path] = None, *, project_id: Optional[str] = None
) -> "tuple[List[str], List[str]]":
    """Expected launchd job labels, read explicitly from each plist's own
    Label key -- never guessed off the filename -- then resolved against
    ``project_id`` via ``_resolve_launchd_label`` (OI-1509/OI-1510: a
    per-project template's raw Label carries the literal
    ``${VNX_PROJECT_ID}`` placeholder, which never matches a real installed
    job's Label; resolving it here is what lets the register compare
    like-for-like against ``launchctl list``). Returns ``(labels,
    unparseable_filenames)``: a plist that fails to parse is excluded from
    ``labels`` (one broken file must not blank out the rest of the register)
    but its filename is NOT silently dropped -- it is returned so the caller
    can surface it as a loud finding instead of a debug-log line nobody
    reads. This is exactly the failure mode this dispatch exists to prevent:
    measured live while building this module,
    ``scripts/launchd/com.vnx.gate-obligation-runner.plist`` contained a
    literal ``--`` inside an XML comment ("...the --project-id value...")
    which is invalid XML (comments may never contain ``--``) -- a real,
    currently-broken plist in this repo, not a hypothetical one. OI-1621
    fixed that specific file (the comment no longer says "--project-id");
    the fail-soft path itself stays, since any future plist edit can
    reintroduce an unparseable file the same way -- see
    ``scripts/lib/path_parity.check_repo_launchd_templates`` and
    ``tests/test_launchd_plist_guard.py`` for the regression guard.
    """
    directory = launchd_dir if launchd_dir is not None else (_PROJECT_ROOT / "scripts" / "launchd")
    labels: List[str] = []
    unparseable: List[str] = []
    try:
        plist_paths = sorted(directory.glob("*.plist"))
    except OSError as exc:
        log.debug("_scan_launchd_dir: cannot list %s: %s", directory, exc)
        return labels, unparseable
    for path in plist_paths:
        try:
            with open(path, "rb") as fh:
                data = plistlib.load(fh)
        except Exception as exc:  # vnx-silent-except: one unparseable plist must not blank out the rest of the register; the filename itself is returned to the caller, not swallowed
            log.debug("_scan_launchd_dir: could not parse %s: %s", path, exc)
            unparseable.append(path.name)
            continue
        label = data.get("Label") if isinstance(data, dict) else None
        if isinstance(label, str) and label:
            labels.append(_resolve_launchd_label(label, project_id))
        else:
            unparseable.append(path.name)
    return sorted(set(labels)), sorted(unparseable)


def _discover_launchd_jobs(
    launchd_dir: Optional[Path] = None, *, project_id: Optional[str] = None
) -> List[str]:
    """Expected launchd job labels only. See ``_scan_launchd_dir`` for the
    variant that also surfaces filenames that failed to parse -- used by
    ``_measure_launchd_liveness`` so a broken plist is a loud finding, not a
    silently-dropped debug line.

    A missing/unreadable directory or zero parseable labels is simply an
    empty list, never raised: the caller (``_measure_launchd_liveness``)
    treats a resulting empty list as its own signal ("could not establish a
    register"), not as "zero jobs expected".
    """
    labels, _unparseable = _scan_launchd_dir(launchd_dir, project_id=project_id)
    return labels


def _measure_launchd_now(
    labels: Sequence[str],
    *,
    runner: Any = None,
    which_fn: Any = None,
    timeout: int = 10,
) -> Dict[str, Any]:
    """Query ``launchctl list`` once, live, for the current loaded/exit-status
    state of every label. Reuses job_exit_capture's own output parser rather
    than a second hand-rolled regex.

    Returns ``{"measured": True, "applicable": True, "jobs": {label: {...}}}``
    on success (only labels launchctl actually reports are present -- a
    requested label simply absent from the dict means "not loaded", it is
    the caller's job to turn that into the "not_loaded" state), or
    ``{"measured": False, "applicable": bool, "reason": "..."}`` when
    launchctl itself could not be queried -- this is the 'unmeasurable' half
    of the tri-state contract; it must never collapse into an empty (and
    therefore "everything absent") jobs dict.

    ``applicable`` distinguishes two different kinds of "could not measure"
    (PR #1755 CI failure, both on a Linux CI runner AND reproduced
    independently on a real macOS dev machine): ``applicable=False`` means
    ``launchctl`` does not exist on this platform AT ALL (checked via
    ``which_fn``, default ``shutil.which``, BEFORE spawning any subprocess)
    -- a structural, permanent fact (every non-macOS machine, forever), not
    a transient failure worth investigating. ``applicable=True`` (the prior,
    only behavior) means launchctl exists but this particular invocation
    failed (a race where the binary vanished after the which() check,
    non-zero exit, timeout) -- "tried on a platform where it should work,
    and this one attempt failed", a genuinely different, more actionable
    claim than "not applicable here".
    """
    which = which_fn or shutil.which
    if which("launchctl") is None:
        return {"measured": False, "applicable": False, "reason": "launchctl not present on this platform"}

    run = runner or subprocess.run
    try:
        proc = run(["launchctl", "list"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"measured": False, "applicable": True, "reason": f"launchctl unavailable: {exc}"}
    if proc.returncode != 0:
        return {"measured": False, "applicable": True, "reason": f"launchctl list exited {proc.returncode}"}

    try:
        from job_exit_capture import _parse_launchctl_list
    except ImportError as exc:
        return {"measured": False, "applicable": True, "reason": f"job_exit_capture unavailable: {exc}"}

    jobs = {job["label"]: job for job in _parse_launchctl_list(proc.stdout)}
    return {"measured": True, "applicable": True, "jobs": jobs}


def _last_job_exit_by_label(state_dir: Path, labels: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Best-effort: the most recent ``job_exit`` record per label from
    ``job_exits.ndjson`` (mirrors the tail-read convention this file already
    uses for t0_receipts.ndjson -- ``.splitlines()[-N:]``). A missing file,
    or a label with no matching record, is simply absent from the result --
    the caller reports that as an explicit "since not measured", never as
    "never ran" (those are different claims; a job can be loaded and healthy
    with no harvest history yet because the harvest itself has not run)."""
    path = state_dir / "job_exits.ndjson"
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}

    label_set = set(labels)
    result: Dict[str, Dict[str, Any]] = {}
    for line in text.splitlines()[-_JOB_EXITS_TAIL_LINES:]:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("event_type") != "job_exit":
            continue
        job = record.get("job")
        if job not in label_set:
            continue
        prev = result.get(job)
        ts = str(record.get("timestamp") or "")
        if prev is None or ts >= str(prev.get("timestamp") or ""):
            result[job] = record
    return result


def _combine_liveness_overall(*values: Optional[str], strict: Optional[str] = None) -> str:
    """Fold sub-signal ``overall`` values (the ``"ok"``/``"fail"``/``"unknown"``
    vocabulary daemon_liveness already established) into one, mirroring the
    stop_conditions.py ``CheckStatus``/``_combine`` combination rule (PR
    #1754, not on this branch's main yet -- rebuilt here in this file's own
    idiom rather than imported, since 'unmeasurable' must stay a distinct
    branch, never collapsed into either of the other two): ANY ``"fail"`` ->
    ``"fail"``; else ANY ``"ok"`` -> ``"ok"``; else ``"unknown"`` (every
    sub-signal was itself unmeasured, or there were none at all).

    ``strict`` is one extra component folded as the worst of ``fail`` >
    ``unknown`` > ``ok`` (the processor heartbeat, ADR-055): where the values
    above let an ``ok`` outvote an ``unknown``, this component cannot be
    outvoted. ``None`` means the component was not supplied; any value other
    than ``"ok"`` or ``"fail"`` counts as ``unknown``."""
    present = [v for v in values if v is not None]
    if any(v == "fail" for v in present):
        base = "fail"
    elif any(v == "ok" for v in present):
        base = "ok"
    else:
        base = "unknown"
    if strict is None or strict == "ok":
        return base
    if strict == "fail" or base == "fail":
        return "fail"
    return "unknown"


def _measure_launchd_liveness(
    state_dir: Path,
    *,
    launchd_dir: Optional[Path] = None,
    runner: Any = None,
    which_fn: Any = None,
    project_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Measure whether every expected launchd job is currently loaded, and
    since when its last recorded exit is known.

    ``project_id`` (default: derived from ``state_dir`` via
    ``project_id_from_state_dir``, the same resolver this file already uses
    elsewhere) resolves a per-project template's ``${VNX_PROJECT_ID}``-
    carrying Label against this project's own id before comparing it to
    ``launchctl list`` -- see ``_resolve_launchd_label``. Without this, a
    per-project job's expected label stays the literal, unresolved
    placeholder text, which can never match what launchctl actually
    reports, making every SessionStart read that job as permanently
    not_loaded regardless of its real state (OI-1509/OI-1510 fix-forward).

    Returns ``{"overall": "ok"|"fail"|"unknown", "jobs": {label: {...}}}``,
    plus ``"unparseable_plists"`` (filenames, non-empty only when at least
    one exists).

    ``overall`` is ``"fail"`` ONLY when a label was actually measured
    (launchctl ran, on a platform where it applies) and found not loaded --
    a real, actionable finding. A label that is not loaded but is registered
    as parked (``beacon_register.PARKED_LAUNCHD_JOBS``) reads ``state:
    "parked"`` with its ``reason`` and is NOT such a finding: an operator
    decision explains the absence. Parking covers absence only: a parked job
    that IS loaded reads ``"loaded"`` and carries the live ``last_exit_status``
    launchctl reports, so a failing job is never laundered into a decision.
    Everything else this module could not establish -- launchctl not
    applicable on this platform, launchctl applicable but this invocation
    failed, OR a plist that failed to parse and so names a producer this
    module cannot even identify -- folds into ``"unknown"``. This is a deliberate correction (PR #1755 CI failure):
    an unparseable plist used to force ``"fail"`` unconditionally, which
    made ONE broken, cross-platform, this-module-cannot-fix-it plist a
    permanent, unfalsifiable "everything is unhealthy" signal on every
    single measurement forever -- niet-gemeten is een derde tak, geen derde
    waarde: "we could not identify this producer" is a "we don't know", not
    a "we know and it's broken", and treating it as the latter is exactly
    the kind of noise that makes a REAL "fail" easy to tune out. The
    ``unparseable_plists`` finding stays fully visible either way -- it is
    never dropped, only kept out of the pass/fail verdict. A genuinely
    measured not-loaded label still wins over an unrelated unparseable
    plist (a real finding is never laundered away by an unrelated unknown).

    Zero discovered plist labels (register + zero valid AND zero
    unparseable) is its own "unknown" case (a register that could not be
    established at all, exactly the discipline
    ``daemon_register.read_daemon_register`` already applies to a
    structurally-empty parse) -- it must never silently read as "ok,
    nothing to report".

    A label that STILL carries the literal ``${VNX_PROJECT_ID}`` placeholder
    after resolution (this project's own id could not be established) reads
    as ``"unknown"`` and is excluded from the pass/fail verdict, same
    treatment as an unparseable plist: this module could not identify what
    job to expect, which is a "we don't know", never a fabricated "not
    loaded".
    """
    from beacon_register import parked_launchd_reason

    resolved_project_id = project_id if project_id is not None else project_id_from_state_dir(state_dir)
    labels, unparseable = _scan_launchd_dir(launchd_dir, project_id=resolved_project_id)
    if not labels and not unparseable:
        return {"overall": "unknown", "jobs": {}, "reason": "no launchd plist files discovered"}

    now_result = (
        _measure_launchd_now(labels, runner=runner, which_fn=which_fn) if labels
        else {"measured": True, "applicable": True, "jobs": {}}
    )
    exit_history = _last_job_exit_by_label(state_dir, labels)

    jobs: Dict[str, Any] = {}
    any_not_loaded = False
    any_unresolved_placeholder = False
    for label in labels:
        history = exit_history.get(label)
        since = history.get("timestamp") if history else None
        unresolved_placeholder = _LAUNCHD_PROJECT_ID_PLACEHOLDER in label
        # Platform-level facts (not_applicable / launchctl invocation
        # itself failed) apply to every expected job identically and take
        # priority over the label-specific unresolved-placeholder case:
        # when launchctl was never even queried, whether we could resolve
        # a per-project label is moot. The placeholder only matters once we
        # actually HAVE live launchctl data to compare it against.
        parked_reason = parked_launchd_reason(label)
        if now_result["measured"]:
            if unresolved_placeholder:
                state = "unknown"
            elif label in now_result["jobs"]:
                state = "loaded"
            elif parked_reason is not None:
                state = "parked"
            else:
                state = "not_loaded"
        elif not now_result.get("applicable", True):
            state = "not_applicable"
        else:
            state = "unknown"
        jobs[label] = {
            "expected": True,
            "state": state,
            "since": since,
            "since_measured": since is not None,
            "last_exit_code": history.get("exit_code") if history else None,
        }
        if state == "loaded":
            jobs[label]["last_exit_status"] = now_result["jobs"][label]["last_exit_status"]
        elif state == "parked":
            jobs[label]["reason"] = parked_reason
        if state == "not_loaded":
            any_not_loaded = True
        if now_result["measured"] and unresolved_placeholder:
            any_unresolved_placeholder = True

    if now_result["measured"] and any_not_loaded:
        overall = "fail"
    elif not now_result["measured"] or unparseable or any_unresolved_placeholder:
        overall = "unknown"
    else:
        overall = "ok"

    result: Dict[str, Any] = {"overall": overall, "jobs": jobs}
    if unparseable:
        result["unparseable_plists"] = unparseable
    if not now_result["measured"]:
        result["reason"] = now_result["reason"]
    return result


# ---------------------------------------------------------------------------
# System health
# ---------------------------------------------------------------------------

def _db_reason_fields(db_health: str, db_reason: Optional[str]) -> Dict[str, str]:
    """The probe's reason, only when it explains a failed/degraded verdict.

    Already folded into ``status`` through ``db_health``; this is the text that
    says why, not a second signal.
    """
    if db_health in ("failed", "degraded") and db_reason:
        return {"db_reason": db_reason}
    return {}


def _migrations_skipped_fields(migration_skip: Optional[Dict[str, str]]) -> Dict[str, Any]:
    """The guard's skip of schema init and migrations, only when it skipped.

    A note, not a health signal, so it does not feed ``status``: a linked
    worktree's build writes the central t0_state.json every T0 reads, and the
    skip is the intended outcome there, not a fault. The WARNING of the guard
    goes to stderr, which the SessionStart hook drops on exit 0; this field is
    what stays visible.
    """
    if migration_skip:
        return {"migrations_skipped": dict(migration_skip)}
    return {}


def _producer_liveness_summary(
    daemon_liveness: Optional[Dict[str, Any]],
    launchd_liveness: Optional[Dict[str, Any]],
    processor_overall: Optional[str] = None,
) -> Dict[str, Any]:
    """The combined producer verdict plus each class's own overall, nothing more.

    Derived from the two liveness signals, not a third one, so it carries
    their ``overall`` values only; the per-daemon and per-job detail stays in
    the sibling ``daemon_liveness`` and ``launchd_liveness`` keys.
    """
    daemon_overall = daemon_liveness.get("overall") if daemon_liveness else None
    launchd_overall = launchd_liveness.get("overall") if launchd_liveness else None
    summary = {
        "overall": _combine_liveness_overall(daemon_overall, launchd_overall, strict=processor_overall),
        "daemon_overall": daemon_overall,
        "launchd_overall": launchd_overall,
    }
    if processor_overall is not None:
        summary["processor_overall"] = processor_overall
    return summary


def _processor_liveness_component(
    state_dir: Path,
    processor_liveness: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], str]:
    """Ledger PR 1: the receipt processor's heartbeat is its own component.

    A supplied dict is used as is. A read that raises is "unknown", never a
    skipped signal. An overall outside ok/fail/unknown is "unknown".
    """
    if processor_liveness is None:
        try:
            from processor_liveness import read_processor_liveness
            processor_liveness = read_processor_liveness(state_dir)
        except Exception as exc:  # vnx-silent-except: logged and surfaced as an explicit unknown state, never dropped
            log.debug("read_processor_liveness failed (non-critical): %s", exc)
            processor_liveness = {"state": "unknown", "overall": "unknown", "reason": f"measurement raised: {exc}"}
    processor_overall = processor_liveness.get("overall")
    if processor_overall not in ("ok", "fail", "unknown"):
        # Missing or unrecognised evidence is unknown, never "not supplied".
        processor_overall = "unknown"
    return processor_liveness, processor_overall


def _attach_processor_and_producer_liveness(
    result: Dict[str, Any],
    state_dir: Path,
    processor_liveness: Optional[Dict[str, Any]],
) -> None:
    """Add the processor heartbeat and the producer summary to ``result``.

    The heartbeat is folded into ``result["status"]`` fail-closed: only a
    measured "ok" keeps it healthy, absent/unknown/fail degrade. The producer
    summary reads the daemon and launchd dicts back from ``result``, so a
    missing daemon_liveness is still ``None`` there, as before.
    """
    processor_liveness, processor_overall = _processor_liveness_component(state_dir, processor_liveness)
    result["status"] = worst_status(result["status"], None if processor_overall == "ok" else "degraded")
    # Derived copy (dict literal): the caller's dict is never aliased into the state.
    result["processor_liveness"] = dict(processor_liveness)
    result["producer_liveness"] = _producer_liveness_summary(
        result.get("daemon_liveness"), result.get("launchd_liveness"), processor_overall,
    )


def _build_system_health(
    state_dir: Path,
    db_initialized: bool,
    *,
    db_health: str = "healthy",
    daemon_liveness: Optional[Dict[str, Any]] = None,
    expected_beacon_components: Optional[Sequence[str]] = None,
    launchd_liveness: Optional[Dict[str, Any]] = None, processor_liveness: Optional[Dict[str, Any]] = None,
    degraded_reasons: Optional[Sequence[str]] = None,
    db_reason: Optional[str] = None,
    migration_skip: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    # R6.1: DB health (locked/malformed) takes precedence over other signals.
    if db_health in ("failed", "degraded"):
        status = db_health
    elif not (state_dir / "t0_receipts.ndjson").exists():
        status = "degraded"
    else:
        status = "healthy"

    # R6.3: read component health beacons so stale/failing subsystems are
    # visible in t0_state.json on every session start. Best-effort: a
    # beacon read failure must not break the session-start hot path.
    # Beacons live under <data_dir>/health/, one level above state_dir.
    #
    # D3a (gap 2): a component that is expected to write a beacon (per
    # beacon_register's static discovery of HealthBeacon(...) call sites)
    # but never has is the most suspect case of all — invisible to a plain
    # glob over what already exists in health/. expected_beacon_components
    # is injectable (mirrors daemon_liveness above) so tests isolate from
    # this repo's real beacon-writer set the same way they already isolate
    # from real daemon-process state; production leaves it unset and gets
    # the live register. A register-discovery failure must not blank out an
    # otherwise-successful beacon read, so it has its own inner try/except.
    #
    # Same register, same expectations as the SessionStart hook (which hands
    # health_check.py both --expected and --parked): a component parked by
    # operator decision (beacon_register.PARKED_COMPONENTS) reads "parked", not
    # "stale", and an event-driven writer is not in the expected set at all.
    # Two readers of one beacon store must not give two verdicts.
    beacon_health: Optional[Dict[str, Any]] = None
    try:
        from health_beacon import beacon_summary
        data_dir = state_dir.parent
        parked_beacon_components: Sequence[str] = ()
        try:
            from beacon_register import expected_component_names, parked_component_names
            parked_beacon_components = parked_component_names()
            if expected_beacon_components is None:
                expected_beacon_components = expected_component_names()
        except Exception as exc:  # vnx-silent-except: register discovery is best-effort, mirrors beacon_health/daemon_liveness's own best-effort contract
            log.debug("beacon_register unavailable (non-critical): %s", exc)
            if expected_beacon_components is None:
                expected_beacon_components = ()
        beacon_health = beacon_summary(
            data_dir,
            expected=expected_beacon_components,
            parked=parked_beacon_components,
        )
    except Exception as exc:
        log.debug("beacon_summary failed (non-critical): %s", exc)

    # R6.4 (D2): daemon-liveness is a second nested health signal, read the
    # same best-effort way as beacon_health above. Callers (tests) may inject
    # a precomputed result to avoid depending on real process state.
    if daemon_liveness is None:
        try:
            from daemon_register import measure_daemon_liveness
            daemon_liveness = measure_daemon_liveness()
        except Exception as exc:  # vnx-silent-except: daemon-liveness read is best-effort, mirrors beacon_health above; a failure here must not break the session-start hot path
            log.debug("measure_daemon_liveness failed (non-critical): %s", exc)

    # Golf 1B: launchd-scheduled batch jobs are a second producer class
    # daemon_liveness above does not cover at all (it measures ONLY
    # the daemon_register table). Read the same best-effort way
    # as beacon_health/daemon_liveness -- but, unlike those two, NEVER
    # silently omitted from `result` when the measurement raises: an absent
    # key looks like "nobody wired this in", an explicit "unknown" says "we
    # tried and could not tell" -- niet-gemeten is een derde tak, geen derde
    # waarde, en zeker geen weggelaten veld.
    if launchd_liveness is None:
        try:
            launchd_liveness = _measure_launchd_liveness(state_dir)
        except Exception as exc:  # vnx-silent-except: launchd-liveness read is best-effort, mirrors beacon_health/daemon_liveness above; a failure here must not break the session-start hot path
            log.debug("measure_launchd_liveness failed (non-critical): %s", exc)
            launchd_liveness = {"overall": "unknown", "jobs": {}, "reason": f"measurement raised: {exc}"}

    # R6.4 (D2): a summary can never report healthier than the worst thing it
    # summarizes. Before this, `status` was computed once above (from
    # db_health/artifact-presence) and never revisited, so
    # `beacon_health.overall == "fail"` could sit right next to
    # `status: "healthy"` in the same object -- a structurally possible
    # outcome of the code, not a fluke (measured 2026-08-30 in production
    # t0_state.json). Every nested health field added here must feed this
    # aggregation, including daemon_liveness, launchd_liveness and the D5
    # degraded_reasons (a section that could not be read degrades health
    # with its reason, instead of reading as an empty, healthy section).
    reasons = [r for r in (degraded_reasons or ()) if r]
    status = worst_status(
        status,
        beacon_health.get("overall") if beacon_health else None,
        daemon_liveness.get("overall") if daemon_liveness else None,
        launchd_liveness.get("overall") if launchd_liveness else None,
        "degraded" if reasons else None,
    )

    result: Dict[str, Any] = {
        "status": status,
        "db_initialized": db_initialized,
    }
    if reasons:
        result["degraded_reasons"] = reasons
    result.update(_db_reason_fields(db_health, db_reason))
    result.update(_migrations_skipped_fields(migration_skip))
    if beacon_health is not None:
        result["beacon_health"] = beacon_health
    if daemon_liveness is not None:
        result["daemon_liveness"] = daemon_liveness
    # launchd_liveness is unconditional -- see the "never silently omitted"
    # note above; it is always a dict by this point, never None.
    result["launchd_liveness"] = launchd_liveness
    # producer_liveness: the single first-class liveness field a caller can
    # check without knowing daemon_liveness and launchd_liveness are two
    # separate producer classes that need combining by hand. Folds both via
    # _combine_liveness_overall -- also unconditional, always a dict.
    #
    # Deliberately a SUMMARY, not a re-embedding of the full daemon_liveness/
    # launchd_liveness dicts: those already sit as sibling keys in this same
    # result, and t0_index.json copies system_health wholesale into its
    # cheap, always-loaded ``health`` field under a hard <=5KB budget
    # (measured live building this module: duplicating both full dicts here
    # pushed a real t0_index.json from 3559 to 8024 bytes). Per-daemon and
    # per-job detail is one field away (daemon_liveness/launchd_liveness
    # above) for a caller that wants it.
    _attach_processor_and_producer_liveness(result, state_dir, processor_liveness)
    return result


# ---------------------------------------------------------------------------
# Strategic state (Phase 2 W-state-5: surface strategy/ folder under t0_state)
# ---------------------------------------------------------------------------


def _resolve_strategy_dir(state_dir: Path) -> Path:
    """Resolve strategy/ folder. ``<data>/strategy`` by convention.

    When ``state_dir`` follows the conventional ``<data>/state`` layout, the
    strategy folder lives next to it under ``<data>/strategy``. We prefer the
    sibling-of-state path so tests passing an arbitrary tmp ``state_dir`` see a
    co-located strategy/ rather than the global ``_DATA_DIR`` fallback.
    """
    candidate = state_dir.parent / "strategy"
    if candidate.exists():
        return candidate
    return _DATA_DIR / "strategy"


def _decision_to_light_dict(d: Any) -> Dict[str, Any]:
    rationale = getattr(d, "rationale", "") or ""
    return {
        "decision_id": getattr(d, "decision_id", ""),
        "scope": getattr(d, "scope", ""),
        "ts": getattr(d, "ts", ""),
        "rationale": rationale[:200],
    }


def _decision_to_full_dict(d: Any) -> Dict[str, Any]:
    rec: Dict[str, Any] = {
        "decision_id": getattr(d, "decision_id", ""),
        "scope": getattr(d, "scope", ""),
        "ts": getattr(d, "ts", ""),
        "rationale": getattr(d, "rationale", "") or "",
    }
    supersedes = getattr(d, "supersedes", None)
    if supersedes:
        rec["supersedes"] = supersedes
    evidence_path = getattr(d, "evidence_path", None)
    if evidence_path:
        rec["evidence_path"] = evidence_path
    return rec


def _doc_entry_to_dict(e: Any) -> Dict[str, Any]:
    return {
        "id": getattr(e, "id", ""),
        "path": getattr(e, "path", ""),
        "version": getattr(e, "version", ""),
        "status": getattr(e, "status", ""),
        "supersedes": getattr(e, "supersedes", None),
        "title": getattr(e, "title", ""),
    }


def _strategy_unavailable(reason: str) -> Dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "current_focus": None,
        "next_actionable_wave_id": None,
        "recent_decisions": [],
        "available_indexes": [],
    }


def _build_strategic_state(
    state_dir: Path, *, strategy_dir: Optional[Path] = None
) -> Dict[str, Any]:
    """Light strategic-state surface for ``t0_state.json.strategic_state``.

    Defensive: a missing strategy/ folder, malformed roadmap.yaml, or any
    unexpected error yields ``available=false`` with no crash. Budget: must
    not regress total build_t0_state runtime by more than 200ms (W-state-5).

    Returned shape (when ``available=true``):
      - ``current_focus``: ``{wave_id, title, phase_id}`` or None
      - ``next_actionable_wave_id``: wave_id of the first ready wave, or None
      - ``recent_decisions``: up to 5 entries, oldest-first, with truncated
        ``rationale`` (≤200 chars) for cheap ingest
      - ``available_indexes``: presence summary for prd/adr indexes
    """
    target = strategy_dir if strategy_dir is not None else _resolve_strategy_dir(state_dir)
    if not target.exists() or not target.is_dir():
        return _strategy_unavailable("strategy/ folder not found")

    try:
        from strategy.loaders import load_strategy_for_boot
        from strategy.roadmap import next_actionable_wave
    except Exception as e:
        return _strategy_unavailable(f"strategy module import failed: {type(e).__name__}")

    try:
        loaded = load_strategy_for_boot(target, decisions_n=5)
    except Exception as e:
        return _strategy_unavailable(f"load failed: {type(e).__name__}")

    roadmap = loaded.get("roadmap")
    next_wave_id: Optional[str] = None
    current_focus: Optional[Dict[str, Any]] = None
    if roadmap is not None:
        try:
            nw = next_actionable_wave(roadmap)
        except Exception:
            nw = None
        if nw is not None:
            next_wave_id = nw.wave_id
            current_focus = {
                "wave_id": nw.wave_id,
                "title": nw.title,
                "phase_id": nw.phase_id,
            }
        else:
            for w in (roadmap.waves or []):
                if w.status == "in_progress":
                    current_focus = {
                        "wave_id": w.wave_id,
                        "title": w.title,
                        "phase_id": w.phase_id,
                    }
                    break

    recent_decisions_light = [
        _decision_to_light_dict(d) for d in (loaded.get("decisions") or [])
    ]

    available_indexes: List[Dict[str, Any]] = []
    prd = loaded.get("prd_index") or []
    adr = loaded.get("adr_index") or []
    if prd:
        available_indexes.append({"name": "prd_index", "count": len(prd)})
    if adr:
        available_indexes.append({"name": "adr_index", "count": len(adr)})

    return {
        "available": True,
        "strategy_dir": str(target),
        "current_focus": current_focus,
        "next_actionable_wave_id": next_wave_id,
        "recent_decisions": recent_decisions_light,
        "available_indexes": available_indexes,
    }


def _build_strategic_state_heavy(
    state_dir: Path, *, strategy_dir: Optional[Path] = None
) -> Dict[str, Any]:
    """Heavy strategic-state surface for ``t0_detail/strategic_state.json``.

    Includes the full roadmap, last 20 decisions, and full prd/adr index
    payloads. Defensive: same crash semantics as the light builder.
    """
    target = strategy_dir if strategy_dir is not None else _resolve_strategy_dir(state_dir)
    if not target.exists() or not target.is_dir():
        return {"available": False, "reason": "strategy/ folder not found"}

    try:
        from strategy.loaders import load_strategy_for_boot
        from strategy.roadmap import roadmap_to_dict
    except Exception as e:
        return {
            "available": False,
            "reason": f"strategy module import failed: {type(e).__name__}",
        }

    try:
        loaded = load_strategy_for_boot(target, decisions_n=20)
    except Exception as e:
        return {"available": False, "reason": f"load failed: {type(e).__name__}"}

    roadmap = loaded.get("roadmap")
    roadmap_dict: Optional[Dict[str, Any]] = None
    if roadmap is not None:
        try:
            roadmap_dict = roadmap_to_dict(roadmap)
        except Exception:
            roadmap_dict = None

    decisions_full = [
        _decision_to_full_dict(d) for d in (loaded.get("decisions") or [])
    ]
    prd_index = [_doc_entry_to_dict(e) for e in (loaded.get("prd_index") or [])]
    adr_index = [_doc_entry_to_dict(e) for e in (loaded.get("adr_index") or [])]

    return {
        "available": True,
        "strategy_dir": str(target),
        "roadmap": roadmap_dict,
        "decisions": decisions_full,
        "prd_index": prd_index,
        "adr_index": adr_index,
    }


# ---------------------------------------------------------------------------
# PR queue section helper (extracted for R7.1 — keeps build_t0_state ≤70 lines)
# ---------------------------------------------------------------------------

def _pytest_db_isolation_guard(state_dir: Path) -> None:
    """Refuse to read/mutate a DB when running under pytest without explicit isolation.

    Active whenever pytest is loaded (collection OR execution), so an
    import-time module-level call is also guarded. Two conditions must hold:
    1. VNX_DATA_DIR_EXPLICIT=1 must be set.
    2. The resolved state_dir must be under tempfile.gettempdir() and NOT
       under ~/.vnx-data.

    The second check prevents tests from passing the flag while still resolving
    to the real canonical data location — a false sense of isolation.

    Production is unaffected: pytest is never in sys.modules outside a test run.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") is None and "pytest" not in sys.modules:
        return
    if os.environ.get("VNX_DATA_DIR_EXPLICIT") != "1":
        raise RuntimeError(
            "[TEST ISOLATION GUARD] build_t0_state() called under pytest "
            "without VNX_DATA_DIR_EXPLICIT=1. This would read/mutate the live database. "
            "Ensure the _fsr_migration_module_isolation fixture is active (tests/conftest.py), "
            "or set VNX_DATA_DIR_EXPLICIT=1 and VNX_DATA_DIR=<tmp_path> in your test."
        )
    # Flag is set — validate the resolved state_dir is actually temp-owned.
    resolved = state_dir.resolve()
    tmp_root = Path(tempfile.gettempdir()).resolve()
    canonical = (Path.home() / ".vnx-data").resolve()
    _sep = os.sep
    under_tmp = (
        str(resolved) == str(tmp_root)
        or str(resolved).startswith(str(tmp_root) + _sep)
    )
    under_canonical = (
        str(resolved) == str(canonical)
        or str(resolved).startswith(str(canonical) + _sep)
    )
    if under_canonical or not under_tmp:
        raise RuntimeError(
            f"[TEST ISOLATION GUARD] VNX_DATA_DIR_EXPLICIT=1 is set but state_dir "
            f"'{resolved}' is NOT under the system temp directory ('{tmp_root}'). "
            "Setting the flag while pointing at the canonical ~/.vnx-data location is unsafe. "
            "Ensure state_dir is a pytest-managed tmp_path."
        )

def _build_pr_queue_section(state_dir: Path) -> Dict[str, Any]:
    """Build pr_queue section. Best-effort — never raises.

    A builder that is missing or raises gives ``available: false`` with
    ``builder_failed`` and the exception type, never an empty list that reads
    as "no open PRs".
    """
    reason = "builder_failed: pr_queue_state not importable"
    if _build_pqs is not None:
        try:
            return _build_pqs(state_dir, project_root=_PROJECT_ROOT)
        except Exception as e:
            log.warning("pr_queue_state build failed (best-effort): %s", e)
            reason = f"builder_failed: {type(e).__name__}"
    return {
        "schema": "pr_queue/1.1",
        "timestamp": _now_iso(),
        "available": False,
        "reason": reason,
        "open_prs": [],
        "merged_today": [],
    }


# ---------------------------------------------------------------------------
# Track freshness (fabric-freshness): reconcile derived_status before projecting
# ---------------------------------------------------------------------------

def _resolve_tracks_store(state_dir: Path, project_id: str) -> Path:
    """Resolve the store that actually holds the tracks for ``project_id``.

    The tracks/objectives SSOT is the central per-project store
    (``~/.vnx-data/<project>/state``). The repo-local ``.vnx-data/state`` is a
    degraded fallback that frequently has no ``tracks`` table at all. The
    ambient ``_STATE_DIR`` only points at central when ``VNX_DATA_DIR`` is set,
    so resolve central explicitly (env-independent) and fall back to
    ``state_dir`` when central cannot be resolved or has no DB yet.
    """
    if resolve_central_data_dir is not None and project_id:
        try:
            central_state = resolve_central_data_dir(project_id) / "state"
            if (central_state / "runtime_coordination.db").exists():
                return central_state
        except Exception as exc:
            log.debug("central tracks-store resolution failed: %s", exc)
    return state_dir


# ---------------------------------------------------------------------------
# Auto-close reconciler health (reconcile_summary.json)
# ---------------------------------------------------------------------------

_RECONCILE_SUMMARY_FILENAME = "reconcile_summary.json"

# A full day without a single auto-close run means the reconciler is down. The
# measured inter-run cadence is minutes (median ~8 min, p90 ~3.2 h over 443
# observed gaps in reconcile_history.ndjson), so 24 h flags a dead reconciler
# (the 31 h outage that motivated this work) with a wide margin against any
# ordinary idle period.
_AUTOCLOSE_STALE_HOURS = 24.0


def _parse_reconcile_timestamp(value: Any) -> Optional[datetime]:
    """Parse a reconcile_summary ``finished_at`` ISO string to an aware datetime."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _autoclose_health(store: Path, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Read the auto-close reconciler's health from reconcile_summary.json.

    Returns:
      last_reconcile_at        — ``finished_at`` from the summary (ISO or None).
      last_reconcile_age_hours — age of that run in hours (float or None).
      gh_health                — ``evidence_source_health.gh`` (or None).
      nominated_not_closed     — counts.nominated minus counts.closed.
      autoclose_degraded       — True when auto-close is unhealthy.
      autoclose_reason         — short human-readable reason.

    Degraded means: gh is not "ok" (absent/auth_failed/timeout/unknown), OR the
    last run has nominated-but-unverified tracks the reconciler could not
    verify (unverified > 0 with nominated_not_closed > 0 — this is the stuck
    backlog, distinct from guard-declined closes like stale_candidate which
    keep nominated_not_closed > 0 on healthy runs), OR the last run is older
    than _AUTOCLOSE_STALE_HOURS, OR the last-run age cannot be determined
    (missing or unparseable finished_at), OR the counts block is malformed
    (non-numeric values or wrong type in an otherwise valid JSON). A missing
    summary is itself a degraded signal: it means the auto-close reconciler
    has never written a summary, and the block is still emitted rather than
    omitted.
    """
    now = now or datetime.now(timezone.utc)
    summary_path = store / _RECONCILE_SUMMARY_FILENAME
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "last_reconcile_at": None,
            "last_reconcile_age_hours": None,
            "gh_health": None,
            "nominated_not_closed": None,
            "autoclose_degraded": True,
            "autoclose_reason": "no_reconcile_summary",
        }

    gh_health = (summary.get("evidence_source_health") or {}).get("gh")

    finished_raw = summary.get("finished_at")
    finished_dt = _parse_reconcile_timestamp(finished_raw)
    if finished_dt is not None:
        age_hours = round(max(0.0, (now - finished_dt).total_seconds() / 3600.0), 1)
    else:
        age_hours = None

    try:
        counts = summary.get("counts") or {}
        nominated = int(counts.get("nominated", 0) or 0)
        closed = int(counts.get("closed", 0) or 0)
        unverified = int(counts.get("unverified", 0) or 0)
    except (ValueError, TypeError, AttributeError):
        return {
            "last_reconcile_at": finished_raw or None,
            "last_reconcile_age_hours": age_hours,
            "gh_health": gh_health,
            "nominated_not_closed": None,
            "autoclose_degraded": True,
            "autoclose_reason": "malformed_counts",
        }

    nominated_not_closed = nominated - closed

    gh_bad = gh_health != "ok"
    stuck = unverified > 0 and nominated_not_closed > 0
    stale = age_hours is not None and age_hours > _AUTOCLOSE_STALE_HOURS
    indeterminate_age = age_hours is None

    if gh_bad:
        reason = "gh_absent" if gh_health == "absent" else f"gh_{gh_health or 'unknown'}"
    elif stuck:
        reason = "nominated_not_closed"
    elif stale:
        reason = "stale"
    elif indeterminate_age:
        reason = "indeterminate_age"
    else:
        reason = "ok"

    return {
        "last_reconcile_at": finished_raw or None,
        "last_reconcile_age_hours": age_hours,
        "gh_health": gh_health,
        "nominated_not_closed": nominated_not_closed,
        "autoclose_degraded": gh_bad or stuck or stale or indeterminate_age,
        "autoclose_reason": reason,
    }


def _reconcile_tracks_fresh(
    state_dir: Path, project_id: str, *, store: Optional[Path] = None
) -> Dict[str, Any]:
    """Reconcile track ``derived_status`` BEFORE projection and return a
    freshness marker. Advisory-only and never raises.

    build_t0_state runs at EVERY SessionStart. Without this, a track whose PR
    merged (but whose declared phase was never advanced) stays silently stale
    until a human writes a handoff. Running the advisory reconciler here
    recomputes derived_status from dispatch/event state and surfaces any
    declared-vs-derived drift in the projection itself — so the SessionStart
    snapshot carries its own freshness instead of a hand-written handoff.

    Targets the CENTRAL tracks SSOT (see ``_resolve_tracks_store``): the reconcile
    therefore performs a per-track ``UPDATE tracks.derived_status`` (tenant-scoped,
    ADR-007-safe) on the central multi-tenant DB on every SessionStart. The
    writes use WAL + a 10s busy-timeout (``track_reconciler._get_conn``), so
    concurrent session starts serialize safely and contention degrades to an
    ``error:OperationalError`` marker rather than corrupting state. The pass is
    idempotent, so a partial batch (some tracks written, then a failure) is
    self-healing — the next SessionStart re-reconciles.

    Precondition: the ``derived_status`` column (migration 0028) is applied
    out-of-band by ``migrate_future_system.py`` — NOT by ``_init_and_check_db``
    (no ``apply_0028.py`` runner). On a store that has not run it, the reconcile
    degrades to a ``precondition_unmet`` marker (safe, never raises).
    """
    marker: Dict[str, Any] = {
        "derived_refreshed": False,
        "tracks": 0,
        "drifted": 0,
        "drifted_tracks": [],
        # D9: tracks held ONLY by the plan-first gate (OI-PLAN-* blockers, no
        # blocking dependency) are intended blocks, counted apart from drift.
        "plan_gated": 0,
        "plan_gated_tracks": [],
        "reason": None,
        "seconds": 0.0,
        "store": None,
        # Auto-close reconciler health (from reconcile_summary.json).
        "last_reconcile_at": None,
        "last_reconcile_age_hours": None,
        "gh_health": None,
        "nominated_not_closed": None,
        "autoclose_degraded": False,
        "autoclose_reason": None,
    }
    pid = (project_id or "").strip()
    if not pid:
        marker["reason"] = "no_project_id"
        return marker

    # Use the caller-resolved store when given (guarantees coherence with the
    # canonical projection); otherwise resolve it here.
    store = store if store is not None else _resolve_tracks_store(state_dir, pid)
    marker["store"] = str(store)
    # Auto-close health is independent of the derived-status refresh below:
    # surface it even when that refresh degrades to precondition_unmet/error.
    marker.update(_autoclose_health(store))
    t0 = time.monotonic()
    try:
        _prefer_lib_path()
        from track_reconciler import reconcile_all_tracks

        results = reconcile_all_tracks(store, pid, repo_root=_PROJECT_ROOT)
    except RuntimeError as exc:
        # derived_status column absent (migration 0028 not applied to this
        # store). Not an error — reconcile is N/A here.
        marker["reason"] = "precondition_unmet"
        log.debug("track reconcile skipped (precondition): %s", exc)
        return marker
    except Exception as exc:  # never break the hot path
        marker["reason"] = f"error:{type(exc).__name__}"
        log.warning("track reconcile failed (projection continues): %s", exc)
        return marker

    diverged = [r for r in results if r.get("drifted")]
    plan_gated = [r for r in diverged if _is_plan_gated(r)]
    drifted = [r for r in diverged if not _is_plan_gated(r)]

    def _row(r: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "track_id": r.get("track_id"),
            "declared_phase": r.get("declared_phase"),
            "derived_status": r.get("derived_status"),
        }

    marker.update(
        derived_refreshed=True,
        tracks=len(results),
        drifted=len(drifted),
        drifted_tracks=[_row(r) for r in drifted],
        plan_gated=len(plan_gated),
        plan_gated_tracks=[_row(r) for r in plan_gated],
        seconds=round(time.monotonic() - t0, 3),
    )
    return marker


_PLAN_GATE_OI_PREFIX = "OI-PLAN-"


def _is_plan_gated(result: Dict[str, Any]) -> bool:
    """True when a reconcile result is blocked ONLY by plan-first-gate OIs.

    Measured 2026-09-29 (D9): 91 of the 94 vnx-dev tracks declared 'queued' and
    derived 'blocked' are held by nothing but an ``OI-PLAN-*`` blocker. Those
    are intended blocks (the plan-gate has not run or was refused), not drift.
    A track with any other blocking OI or any blocking dependency is drift.
    """
    if result.get("derived_status") != "blocked":
        return False
    detail = result.get("blocking_detail") or {}
    ois = detail.get("blocking_ois") or []
    if not ois or detail.get("blocking_deps"):
        return False
    return all(str(oi.get("oi_id") or "").startswith(_PLAN_GATE_OI_PREFIX) for oi in ois)


# ---------------------------------------------------------------------------
# Main builder
# ---------------------------------------------------------------------------

#: ADR-045 plan row 6 (K-6b): one bounded sweep per build; it never fails the build.
LIFECYCLE_SWEEP_BUDGET_SECONDS = 2.0


def _lifecycle_sweep_section(state_dir: Path) -> Dict[str, Any]:
    """ADR-045 §6 + plan row 6: one bounded sweep per build, inside its own guard.

    The result lands in ``t0_state.json``; a sweep that raises never fails the
    build and never changes its exit code.
    """
    try:
        from dispatch_lifecycle import sweep  # noqa: PLC0415
        result = sweep(state_dir=state_dir, budget_seconds=LIFECYCLE_SWEEP_BUDGET_SECONDS)
    except Exception as exc:  # vnx-silent-except: the build's own exit code must not depend on the sweep
        log.warning("lifecycle sweep failed (build continues): %s", exc)
        return {"abandoned": 0, "errors": 1, "budget_exhausted": False}
    return {"abandoned": result.abandoned, "errors": len(result.errors), "budget_exhausted": result.budget_exhausted}


def _review_silence_section(project_id: str, state_dir: Path) -> Dict[str, Any]:
    """OI-3660: builds since the last review verdict, and its one inbox point; an error is ``unmeasured``, never a raise."""
    try:
        import review_silence  # noqa: PLC0415
        return review_silence.refresh(project_id, state_dir, now=_now_utc(), receipts=(_central_state_dir_for(state_dir) or state_dir) / "t0_receipts.ndjson")
    except Exception as exc:  # vnx-silent-except: reported as status=unmeasured in the section itself
        return {"status": "unmeasured", "line": f"reviews: unmeasured ({type(exc).__name__}: {exc})"[:300]}


def _logins_section(project_id: str, state_dir: Path) -> Dict[str, Any]:
    """OI-3664: when each claude login ends, and the one inbox point of this machine; an error is ``unseen``, never a raise."""
    try:
        import login_notice  # noqa: PLC0415
        return login_notice.refresh(project_id, state_dir, now=_now_utc())
    except Exception as exc:  # vnx-silent-except: reported as status=unseen in the section itself
        return {"status": "unseen", "logins": [], "renew": None, "line": f"logins: not measured ({type(exc).__name__})"}


def _setup_steps_section(project_id: str, state_dir: Path) -> Dict[str, Any]:
    """ADR-131 decision 5: the open setup steps and the line for the T0 start; an error is ``unreadable``, never a raise."""
    try:
        import setup_steps  # noqa: PLC0415
        rows = [row._asdict() for row in setup_steps.open_steps(state_dir, project_id, now=_now_utc())]
    except Exception as exc:  # vnx-silent-except: reported as status=unreadable in the section itself
        return {"status": "unreadable", "open_steps": None,
                "line": f"setup: the step ledger cannot be read ({type(exc).__name__}); see: vnx setup status"}
    return {"status": "ok", "open_steps": rows,
            "line": f"setup: {len(rows)} open step(s); see: vnx setup status" if rows else ""}


def _lifecycle_count_index_summary(state_dir: Path) -> Dict[str, Any]:
    """ADR-045 K-9 rule 6: the count beacon, compact, for the SessionStart briefing.

    Reads ``health/lifecycle_count.json`` (ledger_health's beacon, one level above
    the state dir) instead of recounting: its timestamp says how old the count is.
    An absent or unreadable beacon is UNMEASURED in the line, never a row of zeros.
    """
    from lifecycle_count import briefing_line  # noqa: PLC0415

    path = state_dir.parent / "health" / "lifecycle_count.json"
    try:
        details = json.loads(path.read_text(encoding="utf-8"))["details"]
        if not isinstance(details, dict): raise ValueError("details is not an object")
    except FileNotFoundError:
        return {"line": "lifecycle: unmeasured (no lifecycle_count beacon); sweep unknown"}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"line": f"lifecycle: unmeasured (unreadable {path}: {exc}); sweep unknown"}
    try:
        line = briefing_line(details)
    except (TypeError, AttributeError, ValueError) as exc:  # a malformed beacon is unmeasured, not a crash
        return {"line": f"lifecycle: unmeasured (malformed beacon {path}: {exc}); sweep unknown"}
    return {"line": line, "counts": details.get("counts"),
            "sweep_heartbeat_age_seconds": details.get("sweep_heartbeat_age_seconds"),
            "counted_at": details.get("counted_at")}


def _memory_ledger_counts(state_dir: Path, now: datetime) -> Dict[str, int]:
    """Notes in the ledger's last state and how many are out of force (M3's rule)."""
    import memory_ledger as ml
    from operator_memory_indexer import OperatorMemory, filter_valid_memories

    last: Dict[Tuple[str, str], dict] = {}
    for rec in ml.read_ledger(state_dir / ml.LEDGER_FILE)[0]:
        if rec["event"] in ml._STATE_EVENTS:
            last[(rec["source"], rec["note"])] = rec  # later lines win
    live = [r for r in last.values() if r["event"] != "removed"]
    mems = [
        OperatorMemory(
            name=r["note"], description="", type="", file_path=Path(r["note"]), body="",
            tags=frozenset(), referenced_files=frozenset(), valid_from=r["valid_from"],
            invalid_at=r["invalid_at"], superseded_by=r["superseded_by"],
        )
        for r in live
    ]
    return {"notes": len(live), "out_of_force": len(live) - len(filter_valid_memories(mems, now))}


def _build_memory_ledger(state_dir: Path) -> Dict[str, Any]:
    """ADR-078 section 7: scan within 2 s; a failure becomes status=error, never a raise."""
    try:
        import memory_ledger as ml

        res = ml.scan(state_dir, budget=2.0)
        block: Dict[str, Any] = {"status": res["status"], "reason": res["reason"]}
        if res["status"] == "unbound":
            return block
        counts = _memory_ledger_counts(state_dir, _now_utc())
        block.update(
            notes=counts["notes"], written=res["written"], unknown=res["unreadable"],
            out_of_force=counts["out_of_force"],
        )
        return block
    except Exception as exc:  # ADR-078 section 7: an error never breaks SessionStart
        # reason = class + message only; the message of a scan error holds no note text
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:200]}


def _build_operator_inbox(project_id: str, state_dir: Path) -> Dict[str, Any]:
    """ADR-076 besluit 10 and its 2026-11-22 amendment: the open points from the summary the ledger writer keeps.

    This function runs no reader and writes nothing. A stale or missing summary is never ok and never zero;
    an error becomes status=error, never a raise."""
    try:
        import operator_queue as oq
        import operator_queue_inbox as inbox

        got = oq.read_inbox_summary(project_id, state_dir=state_dir)
        summary = got["summary"]
        base = {"as_of": summary["generated_at"] if summary else None, "freshness": got["freshness"],
                "open_total": None, "more": None, "points": []}
        if got["freshness"] != "current":
            return {"status": "unknown", "reason": got["reason"], **base}
        if summary["status"] != "ok":
            return {"status": "unknown", "reason": summary["reason"], **base}
        now = datetime.now(timezone.utc)
        points = [{"point_id": p["point_id"], "vraag": p["vraag"], "presented": p["presented"],
                   "kopieerblok": p["kopieerblok"],
                   "age": inbox._age(int((now - oq.parse_ts(p["asked_at"])).total_seconds()))}
                  for p in summary["points"]]
        return {**base, "status": "ok", "reason": None, "open_total": summary["open_total"],
                "more": summary["more"], "points": points}
    except Exception as exc:  # vnx-silent-except: reported as status=error in the block itself
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:200]}


def _besluiten_logdir() -> Path:
    """The register folder: <project root>/daily-log."""
    return _PROJECT_ROOT / "daily-log"


def _build_besluiten(project_id: str, state_dir: Path) -> Dict[str, Any]:
    """besluitenregister B4: the register block, read-only; an error becomes status=error, never a raise."""
    try:
        import besluiten_adapter
        return besluiten_adapter.state_block(project_id, _besluiten_logdir(), state_dir=state_dir)
    except Exception as exc:  # vnx-silent-except: reported as status=error in the block itself
        return {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:200]}


def _besluiten_index(block: Any) -> Dict[str, Any]:
    if not isinstance(block, dict) or not block:
        return {"status": "error", "reason": "besluiten missing from the state"}
    import besluiten_adapter
    return besluiten_adapter.compact(block)


def build_t0_state(
    state_dir: Path,
    dispatch_dir: Path,
) -> Dict[str, Any]:
    """Build the full T0 state document. Never raises — errors produce safe fallbacks.

    Raises RuntimeError under pytest when VNX_DATA_DIR_EXPLICIT=1 is not set
    (test isolation guard, R8.6 / PR-0).
    """
    _pytest_db_isolation_guard(state_dir)
    start = time.monotonic()

    project_id = _project_id_for(state_dir)
    migration_skip = _migration_skip(state_dir)
    db_ok = _init_and_check_db(state_dir, migration_skip)
    # R6.1: probe quality_intelligence.db; classify locked/malformed (not premigration)
    db_health, db_reason = _probe_db_health_reason(state_dir / "quality_intelligence.db")

    # Fabric-freshness: resolve the tracks store ONCE (the central per-project
    # SSOT, with local fallback) and use it for BOTH the reconcile AND the
    # canonical projection, so the freshness marker and canonical_tracks never
    # reflect different stores. (Migration 0028 / derived_status is applied by
    # migrate_future_system.py, NOT by _init_and_check_db; a store without it
    # degrades to a precondition_unmet marker.)
    tracks_store = _resolve_tracks_store(state_dir, project_id)
    track_freshness = _reconcile_tracks_fresh(state_dir, project_id, store=tracks_store)

    queues = _build_queues(dispatch_dir, state_dir)
    stale_staged = _build_stale_staged(dispatch_dir, state_dir)  # OI-1553
    dream_reviews = _build_dream_reviews(state_dir, project_id)  # auto-dream cycles awaiting T0 review (OI-896)
    contract_invalid = _build_contract_invalid_summary(state_dir)  # contract_invalid receipt counters (OI-1638)
    open_items = _collect_open_items(project_id, state_dir)
    quality_digest = _build_quality_digest(state_dir)
    recent_receipts = _build_recent_receipts(state_dir, project_id=project_id, limit=20)
    open_outcomes = _build_open_outcomes(state_dir, project_id)  # D4b/D4b2: no outcome a T0 decided on
    git_context = _build_git_context()
    pr_queue = _build_pr_queue_section(state_dir)  # R7.1: extracted helper
    live_work = _build_live_work(state_dir, project_id, pr_queue)  # D5: DB + occupancy flock
    strategic_state = _build_strategic_state(state_dir)
    strategic_state_heavy = _build_strategic_state_heavy(state_dir)
    lifecycle_sweep = _lifecycle_sweep_section(state_dir)
    lifecycle_count = _lifecycle_count_index_summary(state_dir)
    memory_ledger = _build_memory_ledger(state_dir)  # geheugen-in-de-store M4
    review_silence = _review_silence_section(project_id, state_dir)  # OI-3660: before the inbox, it can open a point
    logins = _logins_section(project_id, state_dir)  # OI-3664: before the inbox, it can open a point
    operator_inbox = _build_operator_inbox(project_id, state_dir)  # operator-vragen-tot-antwoord Q5
    besluiten = _build_besluiten(project_id, state_dir)  # besluitenregister B4
    permission_proposals = _permission_open_view(state_dir, project_id)  # permissieblokkades-leren L6
    elapsed = time.monotonic() - start
    system_health = _build_system_health(
        state_dir, db_ok, db_health=db_health,
        db_reason=db_reason,
        migration_skip=migration_skip,
        degraded_reasons=_live_degraded_reasons(live_work, queues),
    )

    return {
        "schema_version": "2.2",
        "generated_at": _now_iso(),
        # staleness_seconds removed (R6.4): call compute_staleness_seconds() at read time
        "queues": queues,
        "stale_staged": stale_staged,
        "track_freshness": track_freshness,
        "dream_reviews": dream_reviews,
        "contract_invalid": contract_invalid,
        "open_items": open_items,
        "quality_digest": quality_digest,
        "live_work": live_work,
        "recent_receipts": recent_receipts,
        "open_outcomes": open_outcomes,
        "permission_proposals": permission_proposals,
        "git_context": git_context,
        "system_health": system_health,
        "pr_queue": pr_queue, "pr_chains": _build_pr_chains(state_dir, project_id, pr_queue),  # RA-1d
        "strategic_state": strategic_state,
        "lifecycle_sweep": lifecycle_sweep,
        "lifecycle_count": lifecycle_count,
        "memory_ledger": memory_ledger,
        "review_silence": review_silence,
        "logins": logins,
        "operator_inbox": operator_inbox,
        "besluiten": besluiten, "setup_steps": _setup_steps_section(project_id, state_dir),
        "_strategic_state_heavy": strategic_state_heavy,
        "_build_seconds": round(elapsed, 2),
    }


# ---------------------------------------------------------------------------
# Brief format adapter (backward-compat t0_brief.json)
# ---------------------------------------------------------------------------

def _state_to_brief(state: Dict[str, Any]) -> Dict[str, Any]:
    """Convert schema 2.0 state to schema 1.0 t0_brief.json format.

    T-B2: the brief carries no ``terminals`` block. The state no longer has one
    (a terminal is not a unit of work any more), and ``live_work`` cannot fill
    it honestly — it names dispatches, not terminals. Readers that still ask
    for ``.terminals`` get their documented fallback.
    """
    queues = state.get("queues") or {}
    oi = state.get("open_items") or {}
    sh = state.get("system_health") or {}
    # D5: the brief's active_work (schema 1.0 shape) is the running part of
    # live_work, no longer a scan of dispatches/active/.
    live_work = state.get("live_work") or {}
    active_work = [
        {
            "dispatch_id": item.get("dispatch_id"),
            "track": item.get("track"),
            "gate": item.get("gate"),
            "started_at": item.get("started_at"),
        }
        for item in (live_work.get("live") or []) + (live_work.get("starting") or [])
    ]

    blockers = (oi.get("top_blockers") or [])[:3]
    next_gates = [
        item["gate"]
        for item in active_work
        if item.get("gate")
    ]

    return {
        "timestamp": state.get("generated_at", _now_iso()),
        "version": "1.0",
        "queues": {
            "pending": queues.get("pending_count", 0),
            "active": len(active_work),
            "completed_last_hour": queues.get("completed_last_hour", 0),
            "conflicts": queues.get("conflict_count", 0),
        },
        "active_work": active_work,
        "recent_receipts": state.get("recent_receipts", []),
        "blockers": blockers,
        "next_gates": next_gates,
        "open_items_summary": {
            "open_count": oi.get("open_count"),  # null: not measured
            "blocker_count": oi.get("blocker_count"),
            "top_blockers": (oi.get("top_blockers") or [])[:2],
        },
        "system_health": {
            "status": sh.get("status", "unknown"),
            "warnings": [],
            "db_initialized": sh.get("db_initialized", False),
            "beacon_health": sh.get("beacon_health"),
            "daemon_liveness": sh.get("daemon_liveness"),
            "launchd_liveness": sh.get("launchd_liveness"),
            "producer_liveness": sh.get("producer_liveness"),
            "processor_liveness": sh.get("processor_liveness"),
        },
    }


# ---------------------------------------------------------------------------
# Index / detail split (Sprint 4a)
# ---------------------------------------------------------------------------

# Maps state-dict key → detail file stem (t0_detail/<stem>.json)
_DETAIL_SECTION_MAP: Dict[str, str] = {
    "quality_digest": "quality_digest",
    "open_items": "open_items",
    "active_chains": "active_chains",
    "intelligence": "intelligence",
    "dream_reviews": "dream_reviews",
    # Phase 2 W-state-5: heavy strategic_state lives in a private state key
    # (``_strategic_state_heavy``) so it is excluded from t0_state.json/the
    # brief output but still mirrored to t0_detail/strategic_state.json.
    "_strategic_state_heavy": "strategic_state",
}


_INDEX_FAILING_BEACONS_MAX = 5


def _slim_health_for_index(system_health: Dict[str, Any]) -> Dict[str, Any]:
    """Compact projection of system_health for the cheap, always-loaded
    t0_index.json (<=5KB budget, enforced by TestIntegrationWithBuildT0State
    in tests/test_t0_index_split.py).

    Per-daemon (daemon_liveness.daemons), per-job (launchd_liveness.jobs),
    and per-beacon (beacon_health.beacons) detail stays ONLY in the full
    system_health (t0_state.json / t0_detail); the index keeps just each
    nested signal's ``overall`` value -- still enough to answer "is
    everything healthy" without loading anything else, matching the
    module's own index/detail split ("t0_index.json: cheap always-loaded
    index... t0_detail/<section>.json: full per-section files loaded on-
    demand"). Measured live while adding launchd_liveness/producer_liveness
    to this file: re-embedding their full per-item breakdowns in the index
    pushed a real t0_index.json from 3559 to 8024 bytes, over budget --
    slimming here (not shrinking the fields themselves) is the fix.
    """
    slim: Dict[str, Any] = {
        "status": system_health.get("status"),
        "db_initialized": system_health.get("db_initialized"),
    }
    if system_health.get("db_reason"):
        slim["db_reason"] = system_health["db_reason"]
    if system_health.get("migrations_skipped"):
        slim["migrations_skipped"] = system_health["migrations_skipped"]
    for key in ("beacon_health", "daemon_liveness", "launchd_liveness", "processor_liveness"):
        nested = system_health.get(key)
        if nested is not None:
            slim[key] = {"overall": nested.get("overall")}
    beacons = (system_health.get("beacon_health") or {}).get("beacons") or {}
    failing = sorted(
        name for name, b in beacons.items()
        if (b or {}).get("health") not in ("ok", "parked")
    )
    if "daily_metrics" in failing:
        measurement = beacons["daily_metrics"]
        reason = measurement.get("reason") or "measurement health unknown"
        if reason == "no_measurement_36h":
            reason = f"no measurement for {measurement['age_hours']:g} h ({reason})"
        failing.remove("daily_metrics")
        # Keep the measurement visible even when the bounded list is full.
        failing.insert(0, f"daily_metrics ({measurement.get('project_id') or 'unknown'}): {reason}")
    if failing:
        slim["beacon_health"]["failing"] = failing[:_INDEX_FAILING_BEACONS_MAX]
        slim["beacon_health"]["failing_total"] = len(failing)
    if "producer_liveness" in system_health:
        # Already a lightweight summary (overall + two sub-overalls) -- no
        # per-item breakdown to strip.
        slim["producer_liveness"] = system_health.get("producer_liveness")
    return slim


def _build_t0_index(state: Dict[str, Any]) -> Dict[str, Any]:
    """Build the cheap, always-loaded index from full state dict.

    Guaranteed ≤50 top-level keys and ≤5KB serialized. Suitable for
    cold-start orientation without loading any heavy section data.
    """
    queues = state.get("queues") or {}
    open_items = state.get("open_items") or {}
    git_ctx = state.get("git_context") or {}

    last_commits: List[str] = git_ctx.get("last_5_commits") or []
    raw_head = last_commits[0].split()[0] if last_commits else ""

    pr_queue = state.get("pr_queue") or {}
    pr_unavailable = pr_queue.get("available") is False
    index = {
        "schema": "t0_index/1.12",
        "timestamp": state.get("generated_at", ""),
        "git_branch": git_ctx.get("branch", ""),
        "git_head": raw_head[:7],
        "git_checkout": git_ctx.get("checkout") or "unknown",
        "queue": {
            "pending": queues.get("pending_count", 0),
            "open_prs": None if pr_unavailable else len(pr_queue.get("open_prs") or []),
            "blocking_open_items": open_items.get("blocker_count"),
        },
        "live_work": _live_work_index_summary(state.get("live_work")),  # D5: replaces terminals and queue.active
        "pr_chains": _pr_chains_index_summary(state.get("pr_chains")),
        "stale_staged": _stale_staged_index_summary(state.get("stale_staged")),
        "recent_receipts": (state.get("recent_receipts") or [])[:3],
        # D4b: what a T0 still has to decide on; replaces the receipt pull cursor
        "open_outcomes": _open_outcomes_index_summary(state.get("open_outcomes")),
        "health": _slim_health_for_index(state.get("system_health") or {}),
        "track_freshness": _track_freshness_summary(state.get("track_freshness")),
        "contract_invalid": _contract_invalid_index_summary(state.get("contract_invalid")),
        "lifecycle": state.get("lifecycle_count") or {},
        "review_silence": {key: (state.get("review_silence") or {}).get(key, "unmeasured") for key in ("status", "line")},
        "logins": {key: (state.get("logins") or {}).get(key, "unseen") for key in ("status", "line")},
        "last_rebuild_seconds": state.get("_build_seconds"),
        "operator_inbox": state.get("operator_inbox")
        or {"status": "error", "reason": "operator_inbox missing from the state"},
        "besluiten": _besluiten_index(state.get("besluiten")), "setup_steps": {"line": (state.get("setup_steps") or {}).get("line", "setup: not measured; see: vnx setup status")},
        "permission_proposals": state.get("permission_proposals")
        or {"available": False, "reason": "permission_proposals missing from the state"},
        "state_truth": state_truth.not_measured("not_compared_yet"),
    }
    if pr_unavailable:
        index["pr_queue_unavailable"] = pr_queue.get("reason") or "unknown"
    if open_items.get("blocker_count") is None:
        index["open_items"] = _section_unavailable(open_items.get("reason") or "open_items missing from the state")
    elif open_items.get("unknown_count"):
        index["open_items"] = {"available": True, "unknown_count": open_items["unknown_count"]}
    return index


def _contract_invalid_index_summary(ci: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact contract_invalid counters for the always-loaded t0_index.json
    (OI-1638). The full per-provider breakdown stays in t0_state.json/detail;
    the index carries only the count of the last day; ``None`` is not measured.
    """
    return {"last_24h": (ci or {}).get("last_24h")}


def _track_freshness_summary(tf: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact track-freshness marker for the always-loaded index (F3).

    The full marker (with per-track drift detail) lives in the state doc; the
    index carries only the cheap orientation fields so a cold-start session sees
    whether the projection is fresh, how many tracks drifted, and whether the
    auto-close reconciler is degraded.
    """
    tf = tf or {}
    return {
        "derived_refreshed": bool(tf.get("derived_refreshed", False)),
        "drifted": tf.get("drifted", 0),
        "plan_gated": tf.get("plan_gated", 0),
        "tracks": tf.get("tracks", 0),
        "reason": tf.get("reason"),
        "autoclose_degraded": bool(tf.get("autoclose_degraded", False)),
        "autoclose_reason": tf.get("autoclose_reason"),
    }


def _write_detail_files(state: Dict[str, Any], detail_dir: Path) -> Dict[str, str]:
    """Write per-section detail files atomically; return manifest of written paths."""
    detail_dir.mkdir(parents=True, exist_ok=True)
    manifest: Dict[str, str] = {}
    for state_key, file_stem in _DETAIL_SECTION_MAP.items():
        if state_key not in state:
            continue
        section_path = detail_dir / f"{file_stem}.json"
        fd, tmp_str = tempfile.mkstemp(
            prefix=section_path.name + ".tmp.", dir=str(detail_dir)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state[state_key], fh, indent=2, default=str)
            os.replace(tmp_str, str(section_path))
            manifest[state_key] = str(section_path)
        except Exception:
            try:
                os.unlink(tmp_str)
            except OSError as e:
                log.debug("Could not remove temp file %s during detail write cleanup: %s", tmp_str, e)
    return manifest


# ---------------------------------------------------------------------------
# GC: retention sweep for t0_detail snapshots (W-UX-4)
# ---------------------------------------------------------------------------

_T0_DETAIL_RETENTION_DAYS = 14


def _gc_t0_detail(detail_dir: Path) -> int:
    """Prune t0_detail/*.json files older than _T0_DETAIL_RETENTION_DAYS (14) days.

    Only touches *.json files inside detail_dir — never t0_state.json or t0_index.json.
    Idempotent: a second call after files are already pruned deletes nothing more.
    Returns the count of files deleted.
    """
    retention_days = _T0_DETAIL_RETENTION_DAYS

    if not detail_dir.is_dir():
        return 0

    cutoff = time.time() - retention_days * 86400
    deleted = 0
    try:
        for p in detail_dir.glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    deleted += 1
            except OSError as e:
                log.debug("GC: could not remove stale detail file %s: %s", p, e)
    except OSError as e:
        log.debug("GC: could not enumerate detail dir %s: %s", detail_dir, e)
    return deleted


# ---------------------------------------------------------------------------
# Atomic write
# ---------------------------------------------------------------------------

def _write_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(prefix=path.name + ".tmp.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp_str, str(path))
    except Exception:
        try:
            os.unlink(tmp_str)
        except OSError as e:
            log.debug("Could not remove temp file %s during atomic write cleanup: %s", tmp_str, e)
        raise


# ---------------------------------------------------------------------------
# CLI helpers (extracted for R7.1 — keeps main() ≤70 lines)
# ---------------------------------------------------------------------------


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build unified T0 state JSON from all runtime sources."
    )
    parser.add_argument(
        "--format", choices=["state", "brief"], default="state",
        help="Output format: 'state' (schema 2.0) or 'brief' (backward-compat 1.0)",
    )
    parser.add_argument(
        "--output", default=None,
        help=(
            "Output path (default: t0_state.json for --format state, "
            "t0_brief.json for --format brief)"
        ),
    )
    return parser.parse_args()


def _resolve_output_path(args: argparse.Namespace) -> Path:
    if args.output is not None:
        return Path(args.output)
    if args.format == "brief":
        return _STATE_DIR / "t0_brief.json"
    return _STATE_DIR / "t0_state.json"


def _write_all_state_outputs(
    state: Dict[str, Any], state_dir: Path, strategic_heavy: Any,
    *,
    project_root: Optional[Path] = None,
    skip_paths: Optional[set] = None,
) -> bool:
    """Write secondary outputs (index, detail, brief, status). All best-effort.

    Returns True if any core state-file write failed (caller should mark build degraded).
    The optional helper module (build_project_status) is not counted as a write
    failure when unavailable — only atomic state-file writes are.

    project_root: root whose ``scripts/`` directory holds build_project_status
                  (defaults to _PROJECT_ROOT). Tests pass an isolated tmp path so
                  the helper is resolved there instead of the real checkout.
    skip_paths: resolved Path objects to skip (prevents double-writing the primary output
                when --format brief is used; caller passes {output_path.resolve()}).
    """
    write_failed = False
    try:
        with state_truth.index_lock(state_dir):
            _write_atomic(state_dir / "t0_index.json", _build_t0_index(state))
    except Exception as exc:
        log.warning("Failed to write t0_index.json: %s", exc)
        write_failed = True
    try:
        if strategic_heavy is not None:
            state["_strategic_state_heavy"] = strategic_heavy
        _write_detail_files(state, state_dir / "t0_detail")
    except Exception as exc:
        log.warning("Failed to write t0_detail/ files: %s", exc)
        write_failed = True
    finally:
        state.pop("_strategic_state_heavy", None)
    try:
        _gc_t0_detail(state_dir / "t0_detail")
    except Exception as exc:
        log.debug("GC of t0_detail failed (non-critical): %s", exc)
    try:
        pqs = state.get("pr_queue")
        if pqs:
            _write_atomic(state_dir / "pr_queue_state.json", pqs)
    except Exception as exc:
        log.warning("Failed to write pr_queue_state.json: %s", exc)
        write_failed = True
    # Warning 4: guard against double-write when output_path == brief_path
    brief_path = state_dir / "t0_brief.json"
    if skip_paths is None or brief_path.resolve() not in skip_paths:
        try:
            _write_atomic(brief_path, _state_to_brief(state))
        except Exception as exc:
            log.warning("Failed to write t0_brief.json: %s", exc)
            write_failed = True
    effective_root = project_root if project_root is not None else _PROJECT_ROOT
    try:
        sys.path.insert(0, str(effective_root / "scripts"))
        _prefer_lib_path()
        from build_project_status import write_project_status
        write_project_status(state_dir)
    except Exception as exc:
        log.debug("build_project_status unavailable or failed (non-critical): %s", exc)
    return write_failed


def _state_truth_limit(state_dir: Path, project_id: str) -> Optional[int]:
    """ADR-134: the seconds a build of this project may compare; None for a value that cannot be read or is out of range."""
    import config_registry

    try:  # the registry refuses a value below 0, and an unreadable store
        limit = int(config_registry.get_for_project("VNX_STATE_TRUTH_LIMIT_S", project_id, state_dir))
    except (sqlite3.Error, OSError, TypeError, ValueError):  # vnx-silent-except: measure() says limit_unreadable
        return None
    return limit if limit <= 600 else None  # the build holds its lock this long


def _add_state_truth(state_dir: Path, built_at: Optional[str]) -> None:
    """ADR-134: compare the fields on disk with their source and add the result to that same index.

    The index is complete before this starts, and says ``not_compared_yet`` until the result is there. Never raises."""
    try:
        path = state_dir / "t0_index.json"
        if not path.is_file():
            return  # its write failed, and that is logged and counted already
        project_id = _project_id_for(state_dir)
        found = state_truth.measure(state_dir, project_id, _state_truth_limit(state_dir, project_id))
        with state_truth.index_lock(state_dir):
            index = json.loads(path.read_text(encoding="utf-8"))
            if index["timestamp"] != built_at:
                return  # a newer build wrote its own index, and compares that one itself
            index["state_truth"] = found
            if found["status"] == "measured":
                index["state_truth"] = state_truth.kept(index)
            _write_atomic(path, index)
    except Exception as exc:  # the index on disk keeps saying that it was not compared
        log.warning("state_truth not added to t0_index.json: %s", type(exc).__name__)


def _emit_build_signal(output_path: Path, elapsed: float) -> None:
    """Emit state mutation event (best-effort)."""
    try:
        _prefer_lib_path()
        from state_mutation import emit_state_mutation
        size_bytes = output_path.stat().st_size if output_path.exists() else 0
        emit_state_mutation(
            output_path.name, trigger="auto_rebuild",
            rebuild_seconds=elapsed, size_bytes=size_bytes,
        )
    except Exception as e:
        log.warning("emit_state_mutation failed (non-critical): %s", e)


def _emit_health_beacon(
    output_path: Path, fmt: str, elapsed: float, succeeded: bool,
    track_freshness: Optional[Dict[str, Any]] = None,
) -> None:
    """Emit HealthBeacon heartbeat (best-effort).

    Carries a compact track-freshness summary so reconcile health (e.g.
    ``derived_refreshed=False`` with an ``error:*`` reason, or a degraded
    auto-close reconciler) is observable on the beacon, not only inside the
    projection. A benign skip (``no_project_id``/``precondition_unmet``) is
    reported but does NOT flip the beacon to ``fail`` — only a real build/write
    failure does.
    """
    details: Dict[str, Any] = {
        "format": fmt,
        "output": str(output_path),
        "elapsed_seconds": round(elapsed, 3),
    }
    if track_freshness is not None:
        details["track_freshness"] = {
            "derived_refreshed": bool(track_freshness.get("derived_refreshed", False)),
            "drifted": track_freshness.get("drifted", 0),
            "plan_gated": track_freshness.get("plan_gated", 0),
            "reason": track_freshness.get("reason"),
            "autoclose_degraded": bool(track_freshness.get("autoclose_degraded", False)),
            "autoclose_reason": track_freshness.get("autoclose_reason"),
        }
    try:
        from health_beacon import HealthBeacon
        HealthBeacon(
            _DATA_DIR, "t0_state_builder", expected_interval_seconds=1800,
        ).heartbeat(
            status="ok" if succeeded else "fail",
            details=details,
        )
    except Exception as e:
        log.debug("HealthBeacon heartbeat failed (non-critical): %s", e)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

# D1: three outcomes main() must let a caller (build_t0_state_hook.sh and any
# other invoker) tell apart. Before this fix every non-clean path returned 0,
# so a caller that trusted the exit code treated a crash as a clean no-op
# forever. Keep these distinct: _EXIT_HEALTH_DEGRADED means the build DID
# write a fresh t0_state.json (the fabric itself is what's unhealthy);
# collapsing it into _EXIT_BUILD_FAILED would make "t0_state.json not
# refreshed" a lie the moment a healthy build routinely carries a degraded
# system_health (see D1 dispatch "PAS OP" note).
_EXIT_OK = 0
_EXIT_HEALTH_DEGRADED = 1
_EXIT_BUILD_FAILED = 2


def main() -> int:
    args = _parse_args()
    output_path = _resolve_output_path(args)

    elapsed = 0.0
    _build_succeeded = False
    write_failed = False
    state: Optional[Dict[str, Any]] = None

    try:
        t_start = time.monotonic()
        state = build_t0_state(_STATE_DIR, _DISPATCH_DIR)
        _strategic_heavy = state.pop("_strategic_state_heavy", None)
        payload = _state_to_brief(state) if args.format == "brief" else state
        _write_atomic(output_path, payload)
        write_failed = _write_all_state_outputs(
            state, _STATE_DIR, _strategic_heavy,
            project_root=_PROJECT_ROOT,
            skip_paths={output_path.resolve()},
        )
        # Error 1: patch health + re-persist BEFORE the beacon fires so on-disk state is honest
        if write_failed:
            sh = state.get("system_health") or {}
            if sh.get("status") not in ("degraded", "failed"):
                state["system_health"] = {**sh, "status": "degraded"}
            try:
                re_payload = _state_to_brief(state) if args.format == "brief" else state
                _write_atomic(output_path, re_payload)
            except Exception as exc:
                log.warning("Failed to re-persist patched state after write errors: %s", exc)
            brief_path = _STATE_DIR / "t0_brief.json"
            if brief_path.resolve() != output_path.resolve():
                try:
                    _write_atomic(brief_path, _state_to_brief(state))
                except Exception as exc:
                    log.warning("Failed to re-write brief with degraded status: %s", exc)
        elapsed = time.monotonic() - t_start
        _build_succeeded = True
    except Exception as exc:
        log.warning("build_t0_state failed (SessionStart continues): %s", exc)

    if _build_succeeded:
        _add_state_truth(_STATE_DIR, state.get("generated_at"))
        _emit_build_signal(output_path, elapsed)

    # Error 1: beacon status reflects both build success AND write health
    _emit_health_beacon(
        output_path, args.format, elapsed,
        _build_succeeded and not write_failed,
        track_freshness=(state or {}).get("track_freshness") if state else None,
    )

    if not _build_succeeded:
        # D1: the build raised before a state file could be produced — the
        # exact "t0_state.json not refreshed" case. A caller ignoring this
        # exit code (as the SessionStart hook did before D1) never learns the
        # build stopped happening at all.
        return _EXIT_BUILD_FAILED

    if state is not None:
        sh_status = (state.get("system_health") or {}).get("status", "healthy")
        if sh_status in ("degraded", "failed"):
            return _EXIT_HEALTH_DEGRADED
    return _EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
