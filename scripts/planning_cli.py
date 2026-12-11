#!/usr/bin/env python3
"""planning_cli.py — planning layer read/write surface (Phase 1 + Phase 2).

Delegated from `bin/vnx`:
  vnx objective list [--horizon now|next|later] [--phase ...] [--json]
  vnx objective show <track_id> [--json]
  vnx objective queue [--objective <track_id>] [--all] [--json]
  vnx objective sync [--apply] [--roadmap PATH] [--json]
  vnx objective drift [--json]
  vnx objective add <track_id> <title> <goal> --plan-scope architecture|light
  vnx objective set-plan-scope <track_id> architecture|light --reason "..."
  vnx deliverable add --objective <track_id> --output-kind <kind> --title "..."
                       [--task-class <class>] [--routing-floor <floor>]
                       [--dispatch-paths <p1,p2>]
  vnx deliverable list [--objective <track_id>] [--json]
  vnx deliverable promote <dispatch_id>
  vnx deliverable close <dispatch_id> --evidence <pr>
  vnx deliverable set <dispatch_id> [--task-class <class>] [--routing-floor <floor>]
  vnx deliverable depend|undepend <dlv> --on <dlv> [--kind soft | --reason "..."]; deps <dlv> [--json]
  vnx deliverable fireable [--horizon now|next|later] [--json]  (ADR-096 §18: all tracks by default)
                       [--dispatch-paths <p1,p2>]

NO-NODE model: a deliverable is a proposed dispatch row with output_kind.
`vnx deliverable promote` is the human gate (proposed -> ready).
`vnx deliverable close` closes the loop (ready -> completed) on an
operator-attested delivering PR.
`vnx deliverable set` tags an EXISTING deliverable with task_class/routing_floor
metadata (rubric axes 3/5 the plan-gate reads via `_format_deliverable_for_plan`)
without recreating it. `task_class` is validated against smart_router's closed
set (01_code_generation .. 07_translation); `routing_floor` is free text (no
canonical vocabulary exists for it — see `plan_gate_panel.py`'s "quality
FLOOR" framing).
The PR-queue command is the door (`vnx dispatch <id>`) — NOT the same.

File import + advisory drift (ADR-047: the tracks DB is the only plan source):
  `objective sync --roadmap <file>` imports one ROADMAP-shaped file into tracks.
    The path is REQUIRED: without it the command exits 2 and imports nothing.
    Default = CHECK (dry-run): report would-change set, write nothing.
    --apply  = idempotent projection of the named file onto tracks. NEVER
               writes the file and NEVER promotes deliverables (human gate
               kept). Nothing reads a ROADMAP from a derived path any more.
  `objective drift` runs the advisory reconciler and reports tracks whose
    declared phase != derived_status. ADVISORY: always exits 0, writes
    planning_drift.json for the dashboard / T0. Never writes a plan file.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

logger = logging.getLogger(__name__)

_HERE = Path(__file__).resolve().parent
_LIB = _HERE / "lib"
for _p in (_LIB, _HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import tracks as tracks_lib  # noqa: E402
import seed_tracks_from_roadmap as seeder  # noqa: E402
import track_reconciler  # noqa: E402
import objective_reconcile  # noqa: E402
import plan_gate_enforcement  # noqa: E402
import actor_class  # noqa: E402
import deliverable_dependencies as dlv_deps
import deliverable_predecessor_gate
import deliverable_fireable as dlv_fireable
from delivery_identity import delivery_identity_fields
import plan_scope
from project_scope import TenantUnresolved, resolve_stamp_project_id
import plan_gaps
import provider_switch
import schema_manifest
import open_outcomes

_HORIZON_ORDER = ["now", "next", "later"]
_HORIZON_LABEL = {"now": "NOW", "next": "NEXT", "later": "LATER", None: "UNSCHEDULED"}

# `horizon queue` (C1): the readable "what is queued" overview. A row's state is
# the `deliverables` VIEW's derived_status; measured on migration 0027 that
# vocabulary is done|in_progress|failed|ready|proposed. `closed` and `cancelled`
# are the other terminal spellings a store may carry, so the default view hides
# all three (`--all` shows them).
_QUEUE_HIDDEN_STATES = frozenset({"done", "closed", "cancelled"})
_QUEUE_TITLE_WIDTH = 56
_QUEUE_MISSING_TITLE = "(missing — not set on this deliverable)"

# lane_hint: a descriptive dispatch-routing hint carried on the track record
# (e.g. "this track is meant to be dispatched governed vs direct") so a
# cold-start T0 does not have to rediscover that judgment from a prior
# session. Stored inside tracks.metadata_json rather than a dedicated column —
# metadata_json is the existing extensibility slot for per-track attributes
# that have not (yet) earned a first-class column (see
# seed_tracks_from_roadmap.py's metadata.pr_queue). Descriptive only: it never
# changes dispatch routing — the door still decides the lane.
_VALID_LANE_HINTS = tracks_lib.VALID_LANE_HINTS
_LANE_HINT_DEFAULT = "unset"

# Help text for `objective link-pr --delivery` (horizon-skill-leveringsregel r5).
# Hoisted out of _build_parser so that function stops growing; the ratchet
# (check_function_size_ratchet.py) refuses any growth of an over-70-line
# function, and this string was pushing _build_parser past its measured base.
_LINK_PR_DELIVERY_HELP = (
    "delivery_kind for the linked PR(s): 'partial' ships a slice of the "
    "plan, 'complete' ships the whole thing (default: partial). A track "
    "closes only when EVERY linked PR is 'complete' (_delivery_hold in "
    "track_reconciler.py): one explicit 'partial' holds it, so when the "
    "last slice merges, re-link every PR of the track with --delivery "
    "complete. Fail-closed ONLY once migration 0032 (track_pr_delivery) is "
    "applied to this DB; if it is missing, pr_ref is still linked but the "
    "delivery marking is NOT recorded (a loud stderr error and --json "
    "'error' field say so; apply 0032 and re-run to record it)"
)

# Help text for `objective sync --roadmap` (ADR-047 / retire-feature-plan C2).
# Hoisted for the same reason as _LINK_PR_DELIVERY_HELP: the size ratchet
# refuses any growth of an over-70-line function.
_SYNC_ROADMAP_HELP = (
    "REQUIRED: the ROADMAP-shaped file to import. Nothing is derived for you "
    "(ADR-047: the tracks DB is the plan source)"
)


def _resolve_state_dir(explicit: str) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("VNX_STATE_DIR", "")
    if env:
        return Path(env)
    # Canonical resolver: VNX_DATA_DIR + VNX_HOME + project-marker aware.
    # resolve_project_root(__file__) resolves the KEYSTONE in a central install
    # (and ignores VNX_DATA_DIR). See central-mode-path-correctness.
    from vnx_paths import resolve_state_dir as _canonical_state_dir
    return _canonical_state_dir()


def _resolve_repo_root(explicit: str) -> Path | None:
    """Resolve the project repo root ONLY when explicitly provided.

    Returns None when no --repo-root is given, so track_reconciler's own
    CWD-git-root fallback runs for its ``gh`` merge-state lookup. Deriving a
    default via resolve_project_root(__file__) would yield the KEYSTONE in a
    central install, and -- because the reconciler treats any non-None
    repo_root as explicit -- run ``gh`` against the wrong repository.
    Pass --repo-root to override when the CWD is not the project repo.
    """
    if explicit:
        return Path(explicit).resolve()
    return None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically: temp file in the same dir + os.replace."""
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, default=str)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _dependency_edges_for(state_dir: Path, track_id: str, project_id: str) -> list[dict[str, Any]]:
    """Return this track's outgoing edges: to_track_id, to_project_id, kind (every kind)."""
    import sqlite3
    db = Path(state_dir) / tracks_lib.DB_FILENAME
    conn = sqlite3.connect(str(db), timeout=10.0)
    try:
        rows = conn.execute(
            """
            SELECT to_track_id, to_project_id, kind FROM track_dependencies
            WHERE from_track_id = ? AND from_project_id = ?
            ORDER BY to_track_id, to_project_id
            """,
            (track_id, project_id),
        ).fetchall()
        return [
            {"to_track_id": r[0], "to_project_id": r[1], "kind": r[2]} for r in rows
        ]
    finally:
        conn.close()


def _dependencies_for(state_dir: Path, track_id: str, project_id: str) -> list[str]:
    """Return the to_track_ids this track depends on (every kind)."""
    return [e["to_track_id"] for e in _dependency_edges_for(state_dir, track_id, project_id)]


def _format_dependency_edges(edges: list[dict[str, Any]]) -> str:
    """Render edges for the text views; a soft/overlap edge is labelled advisory (D9)."""
    parts = []
    for e in edges:
        if e["kind"] in track_reconciler.ADVISORY_DEPENDENCY_KINDS:
            parts.append(f"{e['to_track_id']} ({e['kind']}, advisory)")
        else:
            parts.append(e["to_track_id"])
    return ", ".join(parts)


def _horizon_key(track: dict[str, Any]) -> Optional[str]:
    h = track.get("horizon")
    return h if h in _HORIZON_ORDER else None


def _lane_hint_of(track: dict[str, Any]) -> str:
    """Read the lane_hint carried in tracks.metadata_json.

    Old records (no metadata_json, malformed JSON, or a JSON object missing
    the key) all resolve to the default 'unset' — no migration, no error.
    """
    try:
        meta = json.loads(track.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    value = meta.get("lane_hint")
    return value if value in _VALID_LANE_HINTS else _LANE_HINT_DEFAULT


def _objective_list_json_row(
    t: dict[str, Any], review: str, scope: "plan_scope.ScopeReading", depends_on: list[str],
) -> dict[str, Any]:
    """One track in ``objective list --json``."""
    return {
        "track_id": t["track_id"],
        "title": t["title"],
        "phase": t["phase"],
        "derived_status": t.get("derived_status"),
        "horizon": t.get("horizon"),
        "priority": t.get("priority"),
        "pr_ref": t.get("pr_ref"),
        "next_up": bool(t.get("next_up")),
        "plan_gate_review": review,
        "plan_scope": scope.scope,
        "depends_on": depends_on,
    }


def cmd_objective_list(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    if getattr(args, "count_blocked", False):
        return _cmd_list_count_blocked(args, state_dir, project_id)
    tracks = tracks_lib.list_tracks(state_dir, project_id, phase=args.phase)

    if args.horizon:
        tracks = [t for t in tracks if _horizon_key(t) == args.horizon]

    # Actionable-by-default: hide done tracks unless --all or an explicit
    # --phase done. Done work stays in its band and the receipt ledger; the
    # default view should surface only what still needs a human, so a
    # reconciled-but-unarchived track no longer reads as live drift.
    hidden_done = 0
    if not getattr(args, "all", False) and args.phase is None:
        before = len(tracks)
        tracks = [t for t in tracks if t["phase"] != "done"]
        hidden_done = before - len(tracks)

    # Plan-gate review split (derived, never stored). The open OI-PLAN blocker
    # set is read ONCE; each track's disposition is classified from that set
    # plus its durable decision_ref (OI-1190) — no second truth, no per-track
    # read. "blocked" alone hid unread (never reviewed) and refused (reviewed
    # and rejected) under one name; this surfaces the difference while the
    # total stays derivable from the ~blocked badge.
    plan_blocked_ids = set(list_plan_blocked_tracks(state_dir, project_id))
    review_by_track = {
        t["track_id"]: plan_gate_enforcement.classify_review_state(
            open_plan_blocker=t["track_id"] in plan_blocked_ids,
            decision_ref=t.get("decision_ref"),
        )
        for t in tracks
    }
    # Plan scope (P1), from the same open-blocker set: no per-track read.
    scope_by_track = {
        t["track_id"]: plan_scope.read_scope(
            t.get("metadata_json"), open_plan_blocker=t["track_id"] in plan_blocked_ids,
        )
        for t in tracks
    }

    if args.json:
        out = [
            _objective_list_json_row(
                t, review_by_track[t["track_id"]], scope_by_track[t["track_id"]],
                _dependencies_for(state_dir, t["track_id"], project_id),
            )
            for t in tracks
        ]
        print(json.dumps(out, indent=2))
        return 0

    if not tracks:
        if hidden_done:
            print(f"No open objectives for project '{project_id}' "
                  f"({hidden_done} done hidden — --all to show).")
        else:
            print(f"No objectives found for project '{project_id}'.")
            print(
                "Import a ROADMAP file: python3 scripts/seed_tracks_from_roadmap.py "
                "--roadmap <file> --apply"
            )
        return 0

    _print_objective_list(state_dir, project_id, tracks, review_by_track, scope_by_track, hidden_done)
    return 0


def _print_objective_list(
    state_dir: str | Path,
    project_id: str,
    tracks: list[dict[str, Any]],
    review_by_track: dict[str, str],
    scope_by_track: dict[str, "plan_scope.ScopeReading"],
    hidden_done: int,
) -> None:
    """Render the grouped-by-horizon table — the non-JSON ``objective list`` view."""
    grouped: dict[Optional[str], list[dict[str, Any]]] = {h: [] for h in _HORIZON_ORDER}
    grouped[None] = []
    for t in tracks:
        grouped[_horizon_key(t)].append(t)

    print(f"\nVNX objectives — project '{project_id}'\n")
    for band in _HORIZON_ORDER + [None]:
        items = grouped.get(band) or []
        if not items:
            continue
        print(f"=== {_HORIZON_LABEL[band]} ({len(items)}) ===")
        for t in items:
            dep_edges = _dependency_edges_for(state_dir, t["track_id"], project_id)
            marker = "*" if t.get("next_up") else " "
            dep_str = f"  deps: {_format_dependency_edges(dep_edges)}" if dep_edges else ""
            pr_str = f"  pr: {t['pr_ref']}" if t.get("pr_ref") else ""
            scope_str = f"  scope: {scope_by_track[t['track_id']].tag()}"
            review = review_by_track[t["track_id"]]
            if review in (plan_gate_enforcement.UNREAD, plan_gate_enforcement.REFUSED):
                drift_badge = f" ~blocked:{review}"
            else:
                derived = t.get("derived_status")
                drift_badge = f" ~{derived}" if derived and derived != t["phase"] else ""
            print(
                f" {marker} {t['track_id']:<28} [{t['phase']:<7}]{drift_badge} "
                f"{t.get('priority') or '-':<3} {t['title']}{pr_str}{dep_str}{scope_str}"
            )
        print()
    unread = sum(1 for t in tracks if review_by_track[t["track_id"]] == plan_gate_enforcement.UNREAD)
    refused = sum(1 for t in tracks if review_by_track[t["track_id"]] == plan_gate_enforcement.REFUSED)
    if unread or refused:
        print(
            f"plan-gate review: {unread + refused} blocked on the plan gate "
            f"({unread} unread, {refused} refused)\n"
        )
    if hidden_done:
        print(f"({hidden_done} done hidden — --all or --phase done to show)\n")


# --- `objective list --count-blocked` (cluster point 11): one repeatable number.
#
# The cluster measures whether the number of blocked tracks FALLS from the 76
# measured on 14-08. A later number is only comparable when the same definition
# produces it: every track whose stored derived_status is 'blocked' (exactly
# what `objective list --all --json` reports — the 76/106 definition) over ALL
# tracks, never a live re-derivation and never a phase/horizon slice. Each
# blocked track is counted ONCE, in the first matching category of a fixed
# order, so the split always adds up to the total; `--json` still lists every
# reason per track, so overlap (plan gate AND dependency) stays visible.

_BLOCKED_CATEGORIES = ("plan-gate", "dependency", "other")


def _blocked_reasons(detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Every recorded reason a blocked track is blocked (ordered, overlap kept).

    Fail-closed: a track whose stored derived_status is 'blocked' but whose
    blocker/dependency rows have gone still yields one 'derived' reason, so it
    is counted under 'other' instead of silently dropping out of the tally.
    """
    reasons: list[dict[str, Any]] = []
    for oi in detail.get("blocking_ois") or []:
        oi_id = oi.get("oi_id")
        is_plan = isinstance(oi_id, str) and oi_id.startswith(_PLAN_OI_PREFIX)
        reasons.append({"kind": "plan-gate" if is_plan else "other", "oi_id": oi_id})
    for dep in detail.get("blocking_deps") or []:
        reasons.append({
            "kind": "dependency",
            "track_id": dep.get("track_id"),
            "phase": dep.get("phase"),
            "edge_kind": dep.get("kind"),
        })
    if not reasons:
        reasons.append({
            "kind": "derived",
            "reason": "derived_status is 'blocked' but no open blocker or unmet hard "
                      "dependency is recorded now; reconcile before trusting a drop",
        })
    return reasons


def _blocked_category(reasons: list[dict[str, Any]]) -> str:
    """First matching category of the fixed order plan-gate > dependency > other."""
    kinds = {reason["kind"] for reason in reasons}
    if "plan-gate" in kinds:
        return "plan-gate"
    if "dependency" in kinds:
        return "dependency"
    return "other"


def blocked_track_counts(state_dir: str | Path, project_id: str) -> dict[str, Any]:
    """READ-ONLY tally of blocked tracks plus every reason per track.

    Total is keyed on the STORED derived_status over ALL tracks — the same
    definition `objective list --all --json` reports, and therefore the same
    definition behind the 14-08 baseline of 76. No phase write, no reconcile.
    """
    blocked = [
        track for track in tracks_lib.list_tracks(state_dir, project_id)
        if track.get("derived_status") == "blocked"
    ]
    details = track_reconciler.blocking_details_for(
        state_dir, project_id, [track["track_id"] for track in blocked]
    )
    split = {category: 0 for category in _BLOCKED_CATEGORIES}
    rows: list[dict[str, Any]] = []
    for track in blocked:
        reasons = _blocked_reasons(details.get(track["track_id"]) or {})
        category = _blocked_category(reasons)
        split[category] += 1
        rows.append({
            "track_id": track["track_id"],
            "title": track["title"],
            "phase": track["phase"],
            "derived_status": track["derived_status"],
            "category": category,
            "reasons": reasons,
        })
    return {"total": len(rows), "split": split, "tracks": rows}


def _cmd_list_count_blocked(
    args: argparse.Namespace, state_dir: Path, project_id: str,
) -> int:
    """`objective list --count-blocked`: print the tally (text, or --json)."""
    if args.horizon or args.phase:
        print(
            "objective list --count-blocked counts ALL tracks (the 14-08 definition) "
            "— --horizon/--phase do not apply",
            file=sys.stderr,
        )
        return 2
    counts = blocked_track_counts(state_dir, project_id)
    if args.json:
        print(json.dumps(counts, indent=2))
        return 0
    split = counts["split"]
    print(
        f"{counts['total']} blocked ({split['plan-gate']} plan-gate, "
        f"{split['dependency']} dependency, {split['other']} other)"
    )
    return 0


def cmd_objective_show(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track = tracks_lib.get_track(state_dir, args.track_id, project_id)
    if track is None:
        print(f"Objective not found: {args.track_id!r} (project {project_id!r})", file=sys.stderr)
        return 1

    dep_edges = _dependency_edges_for(state_dir, args.track_id, project_id)
    deps = [e["to_track_id"] for e in dep_edges]
    open_items = tracks_lib.get_linked_open_items(state_dir, args.track_id, project_id)

    # Plan-gate review disposition, derived from facts already loaded: the open
    # OI-PLAN blocker (from the unresolved open-items read) + the durable
    # decision_ref. No second store, no extra read.
    open_plan_blocker = any(
        oi.get("oi_id") == _plan_blocker_oi(args.track_id) and oi.get("link_type") == "blocks"
        for oi in open_items
    )
    review = plan_gate_enforcement.classify_review_state(
        open_plan_blocker=open_plan_blocker,
        decision_ref=track.get("decision_ref"),
    )
    scope = plan_scope.read_scope(track.get("metadata_json"), open_plan_blocker=open_plan_blocker)

    conn = _db_conn(state_dir)
    try:
        pr_delivery = _load_pr_delivery(conn, project_id, args.track_id)
    finally:
        conn.close()
    delivery_entries = _pr_delivery_breakdown(track.get("pr_ref"), pr_delivery)

    if args.json:
        out = dict(track)
        out["depends_on"] = deps
        out["dependency_edges"] = dep_edges
        out["open_items"] = open_items
        out["lane_hint"] = _lane_hint_of(track)
        out["plan_gate_review"] = review
        out["plan_scope"] = scope.scope
        out["plan_scope_rule"] = scope.rule
        out["plan_scope_source"] = scope.source
        out["pr_delivery"] = delivery_entries
        print(json.dumps(out, indent=2, default=str))
        return 0

    print(f"\nObjective: {track['track_id']}  (project {project_id})")
    print(f"  title    : {track['title']}")
    print(f"  phase    : {track['phase']}")
    print(f"  horizon  : {track.get('horizon') or '(unscheduled)'}")
    print(f"  priority : {track.get('priority') or '-'}")
    print(f"  lane_hint: {_lane_hint_of(track)}")
    print(f"  next_up  : {bool(track.get('next_up'))}")
    print(f"  pr_ref   : {track.get('pr_ref') or '-'}")
    print(f"  delivery : {_format_pr_delivery(delivery_entries)}")
    print(f"  decision_ref: {_format_decision_ref(track.get('decision_ref'))}")
    print(f"  plan-gate: {review}")
    print(f"  plan_scope: {scope.describe()}")
    print(f"  goal     : {track.get('goal_state') or '-'}")
    print(f"  depends  : {_format_dependency_edges(dep_edges) if dep_edges else '(none)'}")
    if open_items:
        print("  open items (unresolved):")
        for oi in open_items:
            print(f"    - [{oi['link_type']}] {oi['oi_id']}  (linked {oi.get('linked_at', '?')})")
    else:
        print("  open items : (none)")
    print()
    return 0


def cmd_objective_sync(args: argparse.Namespace) -> int:
    """Import ONE explicitly named ROADMAP-shaped file into the tracks DB.

    The tracks DB is the only plan source (ADR-047); a file is imported only
    when the operator names it. No path is derived for the caller: without
    ``--roadmap`` this exits 2 and writes nothing.

    CHECK mode (default): dry-run — report the would-change set, write nothing.
    --apply: idempotent projection. NEVER writes the imported file, NEVER
    promotes deliverables (the human gate is preserved).
    """
    state_dir = _resolve_state_dir(args.state_dir)
    raw_roadmap = getattr(args, "roadmap", None)
    if not raw_roadmap:
        print(
            "objective sync: --roadmap <file> is required — the tracks DB is the "
            "plan source (ADR-047); a ROADMAP file is imported only when named.",
            file=sys.stderr,
        )
        return 2
    roadmap_path = Path(raw_roadmap)
    project_id = args.project_id

    if not roadmap_path.exists():
        print(f"ROADMAP not found: {roadmap_path}", file=sys.stderr)
        return 1

    # Pure reuse: the seeder owns all projection logic. Dry-run writes nothing.
    # The seeder rebuilds metadata_json wholesale and has no notion of lane_hint
    # or plan_scope; tracks.update_authored_fields keeps those keys as they are
    # stored at write time, in the transaction it writes in, so a scope raised
    # while the sync runs is never put back to an older value.
    report = seeder.seed(state_dir, roadmap_path, project_id, apply=args.apply)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
        return 0

    s = report["summary"]
    mode = "APPLY (idempotent)" if args.apply else "CHECK (dry-run, no writes)"
    print(f"\nvnx objective sync — {mode}")
    print(f"  project_id : {project_id}")
    print(f"  roadmap    : {roadmap_path}")
    print(
        f"  created={s['created']}  updated={s['updated']}  unchanged={s['unchanged']}"
        f"  phase_drift={s['phase_drift']}  orphan={s['orphan']}"
    )
    if report["created"]:
        verb = "+ created" if args.apply else "+ would create"
        print(f"  {verb} : {', '.join(report['created'])}")
    if report["updated"]:
        verb = "~ updated" if args.apply else "~ would update"
        print(f"  {verb} : {', '.join(report['updated'])}")
    if report["phase_drift"]:
        print("  ! phase drift (declared status differs — reported, NOT synced):")
        for d in report["phase_drift"]:
            print(f"      {d['track_id']}: db={d['db_phase']} roadmap={d['roadmap_phase']}")
    if report["orphan"]:
        print(f"  ? orphan (in DB, gone from ROADMAP — not deleted): {', '.join(report['orphan'])}")
    if not args.apply and (report["created"] or report["updated"]):
        print("  (check mode: re-run with --apply to project onto tracks)")
    print()
    return 0


def _drift_reason(
    state_dir: Path,
    track_id: str,
    project_id: str,
    declared: Optional[str],
    derived: str,
) -> str:
    """Best-effort explanation for why derived_status diverges from declared phase.

    Mirrors the reconciler's decision order (blocker OI -> unmet dep -> dispatch
    evidence) without duplicating its computation — purely for operator-readable
    signal. Falls back to a generic message when no specific cause is found.
    """
    conn = _db_conn(state_dir)
    try:
        if derived == "blocked":
            if _has_table(conn, "track_open_items"):
                has_pid = _has_col(conn, "track_open_items", "project_id")
                has_resolved_at = _has_col(conn, "track_open_items", "resolved_at")
                select_sql = "SELECT oi_id FROM track_open_items WHERE track_id = ?"
                params: list = [track_id]
                if has_pid:
                    select_sql += " AND project_id = ?"
                    params.append(project_id)
                select_sql += " AND link_type = 'blocks'"
                if has_resolved_at:
                    select_sql += " AND resolved_at IS NULL"
                select_sql += " ORDER BY oi_id ASC LIMIT 1"
                blocker = conn.execute(select_sql, params).fetchone()
                if blocker:
                    oi_id = blocker["oi_id"]
                    # OI-823: a single "blocked by open item" reason hid two
                    # structurally different facts behind the synthetic
                    # OI-PLAN-<track> blocker — a plan the gate never
                    # reviewed (queue depth, not a real problem) and a plan
                    # the gate reviewed and REFUSED (a finding is on
                    # record). Reuse the exact classifier cmd_objective_list
                    # already surfaces as its unread/refused badge, so
                    # drift's per-row reason and that badge can never
                    # disagree. A generic (non-plan-gate) blocking open item
                    # keeps the plain, unqualified label.
                    if oi_id and oi_id.startswith(_PLAN_OI_PREFIX):
                        decision_ref = None
                        if _has_col(conn, "tracks", "decision_ref"):
                            row = conn.execute(
                                "SELECT decision_ref FROM tracks WHERE track_id = ? AND project_id = ?",
                                (track_id, project_id),
                            ).fetchone()
                            decision_ref = row["decision_ref"] if row else None
                        review = plan_gate_enforcement.classify_review_state(
                            open_plan_blocker=True, decision_ref=decision_ref,
                        )
                        if review == plan_gate_enforcement.REFUSED:
                            return f"blocked: plan-gate refused ({oi_id})"
                        return f"blocked: plan-gate unread ({oi_id})"
                    return f"blocked by open item: {oi_id}"
            # D9: name a BLOCKING edge (hard, or an unknown kind fail-closed),
            # never a soft/overlap one — same helper the reconciler derives with.
            unmet = track_reconciler._unfinished_dependencies(conn, track_id, project_id)
            if unmet["blocking"]:
                return f"blocked by dependency: {unmet['blocking'][0]['track_id']}"
            return "blocked"

        # OI-1098: a delivery-held track (explicit non-'complete' marking on
        # a linked PR) must NAME that hold as the drift reason — never let it
        # read as a generic "dispatches in flight" / "no evidence".
        track_row = conn.execute(
            "SELECT pr_ref FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        hold = track_reconciler._delivery_hold(
            conn, track_id, project_id, track_row["pr_ref"] if track_row else None
        )
        if hold is not None and derived != "done":
            return hold["reason"]

        count = conn.execute(
            "SELECT COUNT(*) FROM dispatches WHERE track = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()[0]
        if count == 0:
            return "no linked dispatch/PR evidence"
        if derived == "in_progress":
            return "dispatches complete; PR merge not yet confirmed" \
                if (declared or "") == "done" else "linked dispatches in flight"
        if derived == "done" and (declared or "") != "done":
            return "all linked work terminal/merged; declared phase lags"
    finally:
        conn.close()
    return "derived from linked dispatch/event state"


def cmd_objective_reconcile(args: argparse.Namespace) -> int:
    """Batch git-grounded auto-close: verify PR merge state via gh, close done tracks.

    CHECK mode (default): nominates candidates and verifies PR states but does NOT
    advance declared phase. Refreshes derived_status for all tracks in both modes.

    --apply: for each CONFIRMED candidate (all PRs merged), calls close_track_if_done
    with actor=system and an auto-reconcile approval_id. Writes a full audit trail.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id

    try:
        repo_root = _resolve_repo_root(getattr(args, "repo_root", ""))
    except Exception as exc:
        print(f"reconcile: cannot resolve repo root: {exc}", file=sys.stderr)
        return 2

    try:
        summary, exit_code = objective_reconcile.run_reconcile(
            state_dir, project_id,
            repo_root=repo_root,
            apply=args.apply,
            allow_closed_siblings=args.allow_closed_siblings,
            max_gh_calls=args.max_gh_calls,
        )
    except Exception as exc:
        print(f"reconcile: unexpected error: {exc}", file=sys.stderr)
        return 3

    if args.json:
        print(json.dumps(summary, indent=2, default=str))
        return exit_code

    mode = summary.get("mode", "check")
    gh = summary.get("evidence_source_health", {}).get("gh", "?")
    c = summary.get("counts", {})
    prov = summary.get("provenance", {})

    print(f"\nvnx objective reconcile — {mode.upper()} (project '{project_id}')\n")
    print(f"  gh health   : {gh}")
    print(f"  provenance  : scanned={prov.get('scanned', 0)}  linked={prov.get('linked', 0)}")
    print(f"  tracks      : {c.get('tracks', 0)}")
    print(f"  nominated   : {c.get('nominated', 0)}")
    print(f"  confirmed   : {c.get('confirmed', 0)}")
    if mode == "apply":
        print(f"  closed      : {c.get('closed', 0)}")
        if c.get("stale", 0):
            print(f"  stale       : {c.get('stale', 0)}")
    print(
        f"  skipped     : closed_sibling={c.get('closed_sibling', 0)}"
        f"  open_pr={c.get('open_pr', 0)}"
        f"  unverified={c.get('unverified', 0)}"
        f"  deferred={c.get('deferred', 0)}"
        f"  reopened_guard={c.get('reopened_guard', 0)}"
        f"  delivery_hold={c.get('delivery_hold', 0)}"
        f"  open_deliverable={c.get('open_deliverable', 0)}"
    )

    per_track = summary.get("per_track", [])
    if per_track:
        print()
        for pt in per_track:
            verdict = pt.get("verdict", "?")
            cr = pt.get("close_result", "")
            suffix = f" -> {cr}" if cr else ""
            reason = f"  — {pt['reason']}" if pt.get("reason") else ""
            print(
                f"  {pt['track_id']:<32} {verdict}{suffix}  (pr_ref: {pt.get('pr_ref', '-')})"
                f"{reason}"
            )

    if exit_code == 0 and mode == "apply" and c.get("closed", 0):
        print(f"\n  [ok] closed {c['closed']} track(s)")
    elif exit_code == 3:
        print(f"\n  [!] degraded — check unverified={c.get('unverified', 0)}, gh={gh}")
    elif c.get("nominated", 0) == 0:
        print("\n  (no tracks nominated — all have no pr_ref or are already done/parked)")

    print()
    return exit_code


def cmd_objective_reconcile_review(args: argparse.Namespace) -> int:
    """Record an operator review of a reconcile run (ok or false-candidate).

    Appends a review record to reconcile_history.ndjson. Exits 2 when the
    run_id is not found in the history file.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    run_id = args.run_id
    reviewer = args.reviewer
    verdict = args.verdict
    note = getattr(args, "note", None) or ""

    try:
        objective_reconcile.record_review(state_dir, run_id, reviewer, verdict, note)
    except ValueError as exc:
        print(f"reconcile-review: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"reconcile-review: {exc}", file=sys.stderr)
        return 1

    print(f"Recorded review: run_id={run_id}  verdict={verdict}  reviewer={reviewer}")
    return 0


def cmd_objective_reconcile_streak(args: argparse.Namespace) -> int:
    """Compute the consecutive clean-run streak for the VNX_AUTO_CLOSE flip decision.

    A streak run is clean (gh==ok, zero unverified) with no false-candidate reviews.
    The flip criterion is met when the streak has ≥7 clean runs AND ≥1 confirmed
    candidate with an ok review in the current streak.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id

    result = objective_reconcile.compute_streak(state_dir, project_id)

    if args.json:
        print(json.dumps(result, indent=2, default=str))
        return 0

    streak = result["streak_length"]
    required = result["required_streak"]
    flip = result["flip_criterion_met"]
    reviewed_confirmed = result["has_reviewed_confirmed"]

    print(f"\nvnx objective reconcile-streak (project '{project_id}')\n")
    print(f"  streak_length         : {streak}/{required}")
    print(f"  has_reviewed_confirmed: {reviewed_confirmed}")
    print(f"  flip_criterion_met    : {flip}")

    if flip:
        print(
            "\n  [ok] VNX_AUTO_CLOSE flip criterion met: streak reached "
            f"{required} consecutive clean runs with a confirmed ok-reviewed candidate."
        )
    else:
        if streak == 0:
            print(
                "\n  [!] no clean consecutive runs yet "
                "(degraded run or false-candidate review breaks the streak)"
            )
        elif streak < required:
            print(
                f"\n  [!] streak {streak}/{required}: need {required - streak} more "
                "consecutive clean run(s) before the flip criterion can be met"
            )
        if not reviewed_confirmed:
            print(
                "\n  [!] no confirmed candidate with an ok review in the current streak"
            )

    if result["runs"]:
        print(f"\n  streak runs (newest first):")
        for r in result["runs"]:
            conf = r.get("confirmed", 0)
            rev_count = len(r.get("reviews", []))
            print(f"    {r['run_id']}  confirmed={conf}  reviews={rev_count}")

    print()
    return 0


def cmd_objective_drift(args: argparse.Namespace) -> int:
    """ADVISORY drift-gate: report tracks where declared phase != derived_status.

    Runs the shipped reconciler (advisory; writes only tracks.derived_status,
    never ROADMAP, never tracks.phase). Writes a drift summary to
    planning_drift.json for the dashboard / T0. ALWAYS exits 0 — this is a
    planning signal, not a CI gate.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id

    try:
        repo_root = _resolve_repo_root(getattr(args, "repo_root", ""))
    except Exception as exc:
        logger.warning("drift: cannot resolve repo root, ROADMAP source-3 disabled: %s", exc)
        repo_root = None

    results = track_reconciler.reconcile_all_tracks(state_dir, project_id, repo_root=repo_root)

    divergent = []
    close_candidates = []
    for r in results:
        close_candidates.extend(r.get("deliverable_close_candidates", []))
        if r["drifted"]:
            divergent.append({
                "track_id": r["track_id"],
                "declared_phase": r["declared_phase"],
                "derived_status": r["derived_status"],
                "reason": _drift_reason(
                    state_dir, r["track_id"], project_id,
                    r["declared_phase"], r["derived_status"],
                ),
            })

    note = (
        "Advisory only. Many initial divergences reflect historical dispatches "
        "not yet linked to tracks (linkage backfill is a separate step). Read "
        "this as a planning signal, not a failure."
    )
    summary = {
        "generated_at": _now_utc(),
        "project_id": project_id,
        "total_tracks": len(results),
        "divergent_count": len(divergent),
        "divergent": divergent,
        "deliverable_close_candidates": close_candidates,
        "note": note,
    }

    # Persist for the dashboard / T0 (atomic, best-effort). Write failure must
    # not break the advisory exit-0 contract.
    drift_path = state_dir / "planning_drift.json"
    try:
        _atomic_write_json(drift_path, summary)
    except Exception as exc:
        logger.warning("drift: could not persist state file %s: %s", drift_path, exc)

    if args.json:
        print(json.dumps(summary, indent=2, default=str))
        return 0

    print(f"\nvnx objective drift — ADVISORY (project '{project_id}')\n")
    print(f"  tracks reconciled : {len(results)}")
    print(f"  divergent         : {len(divergent)}")
    if divergent:
        print()
        for d in divergent:
            print(
                f"  ~ {d['track_id']:<28} declared={d['declared_phase'] or '-':<7} "
                f"derived={d['derived_status']:<12} ({d['reason']})"
            )
    if close_candidates:
        print(
            f"\n  deliverable close candidates: {len(close_candidates)} "
            "(evidence seen on the track; close with "
            "`vnx deliverable close <id> --evidence <pr>`)"
        )
        for c in close_candidates:
            print(
                f"  > {c['dispatch_id']:<32} [{c['state']}] track={c['track_id']} "
                f"({c['evidence']})"
            )
    print(f"\n  note: {note}")
    print(f"  written: {drift_path}\n")
    return 0


# Re-exported for callers that reference planning_cli._close_evidence / _phase_path_to.
# The implementations live in track_reconciler so close_track_if_done can use them.
_close_evidence = track_reconciler._close_evidence
_phase_path_to = track_reconciler._phase_path_to


def _normalize_pr_ref(raw: str) -> Optional[str]:
    """Parse '#756', '756', or 'PR-42' -> '#756'. Returns None on failure."""
    try:
        n = int(str(raw).strip().lstrip("#").strip())
    except (TypeError, ValueError):
        return None
    return f"#{n}"


def _normalize_pr_list_item(raw: str) -> Optional[str]:
    ref = _normalize_pr_ref(raw)
    return ref if ref is not None and int(ref[1:]) > 0 else None


def _normalize_pr_ref_list(raw: object) -> Optional[str]:
    """'#3118, 3117' -> '#3118,#3117'; None when any item is not a positive PR number."""
    refs = [_normalize_pr_list_item(t) for t in str(raw).split(",")]
    return ",".join(refs) if all(refs) else None


def _merge_pr_refs(existing: Optional[str], incoming: list[str]) -> tuple[Optional[str], list[str], list[str]]:
    """Merge new PR refs into an existing comma-separated pr_ref.

    Returns (new_pr_ref, added_refs, already_present_refs). Preserves order and
    deduplicates by PR number.
    """
    seen: set[int] = set()
    merged: list[str] = []

    def _add(raw: str) -> tuple[Optional[str], bool]:
        norm = _normalize_pr_ref(raw)
        if norm is None:
            return None, False
        n = int(norm.lstrip("#"))
        if n in seen:
            return norm, False
        seen.add(n)
        merged.append(norm)
        return norm, True

    # Existing first (preserve order).
    for tok in str(existing or "").split(","):
        _add(tok)

    added: list[str] = []
    already: list[str] = []
    for raw in incoming:
        # Accept comma-separated or repeated args.
        for tok in str(raw).split(","):
            tok = tok.strip()
            if not tok:
                continue
            norm, is_new = _add(tok)
            if norm is None:
                continue
            (added if is_new else already).append(norm)

    new_ref = ",".join(merged) if merged else None
    return new_ref, added, already


def _remove_pr_refs(existing: Optional[str], to_remove: list[str]) -> tuple[Optional[str], list[str], list[str]]:
    """Remove PR refs from an existing comma-separated pr_ref (inverse of `_merge_pr_refs`).

    Returns (new_pr_ref, removed_refs, not_present_refs). Preserves the order of
    `existing`; `removed_refs` lists refs in that same order, `not_present_refs`
    lists requested-but-absent refs in request order. Deduplicates by PR number
    on both sides. `new_pr_ref` is None when nothing remains (mirrors
    `_merge_pr_refs`'s empty-is-None convention).
    """
    current: list[str] = []
    seen: set[int] = set()
    for tok in str(existing or "").split(","):
        norm = _normalize_pr_ref(tok.strip())
        if norm is None:
            continue
        n = int(norm.lstrip("#"))
        if n in seen:
            continue
        seen.add(n)
        current.append(norm)

    remove_set: set[int] = set()
    requested_order: list[int] = []
    for raw in to_remove:
        for tok in str(raw).split(","):
            norm = _normalize_pr_ref(tok.strip())
            if norm is None:
                continue
            n = int(norm.lstrip("#"))
            if n not in remove_set:
                remove_set.add(n)
                requested_order.append(n)

    present_nums = {int(ref.lstrip("#")) for ref in current}
    removed = [ref for ref in current if int(ref.lstrip("#")) in remove_set]
    remaining = [ref for ref in current if int(ref.lstrip("#")) not in remove_set]
    not_present = [f"#{n}" for n in requested_order if n not in present_nums]

    new_ref = ",".join(remaining) if remaining else None
    return new_ref, removed, not_present


def _existing_pr_ref_tokens(existing: Optional[str]) -> list[str]:
    """Every token of an existing pr_ref, in order and deduplicated.

    PR refs come back normalized to '#N' (deduplicated by number); anything that
    is not a PR ref, such as an 'ops-attest:<date>' stamp, is kept verbatim.
    `_merge_pr_refs` cannot do this on its own: it only understands PR refs and
    drops every other token, which is fine for `link-pr` but would erase an
    earlier attestation when `close --attest` appends to the same column.
    """
    tokens: list[str] = []
    for tok in str(existing or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        norm = _normalize_pr_ref(tok)
        keep = norm if norm is not None else tok
        if keep not in tokens:
            tokens.append(keep)
    return tokens


# OI-1167: link-pr's pr_ref write and its delivery-marking write are two
# separate facts. Linking the PR reference genuinely succeeds even when
# track_pr_delivery is absent (pre-0032 store) -- that is legitimate
# bookkeeping many legacy tracks rely on, and the reconciler's own OI-1167
# hold (track_reconciler._delivery_hold) independently protects auto-close
# on such a track regardless of what link-pr records here. So the exit code
# stays 0 for a successful pr_ref write. What must change is the LIE: the
# old shape (print a soft "WARNING" bullet buried among success output,
# still exit 0) let the caller believe --delivery had recorded a fail-closed
# marking when nothing was written at all. This is fixed by making the
# failure starkly visible instead -- an ERROR-level line on stderr (not
# stdout) plus an explicit "error" key in --json output -- so a caller who
# checks either surface cannot miss it, even though the overall command still
# reports success for the part that did succeed.
_DELIVERY_TABLE_MISSING_MSG = (
    "delivery NOT recorded: track_pr_delivery table is absent (migration 0032 "
    "not applied to this DB). pr_ref is still linked, but the OI-829 "
    "fail-closed auto-close gate has nothing to check for this track's PR(s) "
    "until 0032 is applied -- apply the migration, then re-run this command "
    "with --delivery to record the marking."
)
# The mirror image for the commands that REMOVE a marker: on a pre-0032 store
# no marker can exist, so there is nothing to remove and the output says so.
_DELIVERY_TABLE_ABSENT_MSG = (
    "track_pr_delivery table is absent (migration 0032 not applied to this DB), "
    "so no delivery marker exists to remove"
)


def _write_pr_delivery(
    conn: sqlite3.Connection,
    project_id: str,
    track_id: str,
    pr_numbers: list[int],
    kind: str,
    *,
    set_by: str,
) -> bool:
    """Upsert delivery_kind for each PR — OI-829 fail-closed auto-close gate.

    Re-linking an already-present PR with a different --delivery value updates
    the existing row (e.g. upgrading '#1239' from 'partial' to 'complete' once
    it's confirmed to ship the whole plan), rather than being rejected as a
    duplicate.

    Returns False (no write attempted) when migration 0032 hasn't been applied
    to this DB yet — the caller must surface this to the operator rather than
    silently claim the delivery marking was recorded.
    """
    if not _has_table(conn, "track_pr_delivery"):
        return False
    for n in pr_numbers:
        conn.execute(
            "INSERT INTO track_pr_delivery "
            "(project_id, track_id, pr_number, delivery_kind, set_by, set_at) "
            "VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
            "ON CONFLICT(project_id, track_id, pr_number) DO UPDATE SET "
            "delivery_kind=excluded.delivery_kind, set_by=excluded.set_by, "
            "set_at=excluded.set_at",
            (project_id, track_id, n, kind, set_by),
        )
    return True


def _delete_pr_delivery(
    conn: sqlite3.Connection,
    project_id: str,
    track_id: str,
    pr_numbers: list[int],
) -> Optional[tuple[list[int], list[int]]]:
    """Delete the delivery marker of each PR — inverse of `_write_pr_delivery`.

    "Unmarked" means no row, so removing the marker is a DELETE, scoped to
    (project_id, track_id, pr_number) per ADR-007: the same track_id and PR
    under another project_id is a different row and is never touched.

    Returns (removed, no_row) in request order, or None when migration 0032
    hasn't been applied to this DB (no table, hence no marker to remove) — the
    caller must say so rather than report a removal that could not happen.
    """
    if not _has_table(conn, "track_pr_delivery"):
        return None
    removed: list[int] = []
    no_row: list[int] = []
    for n in pr_numbers:
        cur = conn.execute(
            "DELETE FROM track_pr_delivery "
            "WHERE project_id = ? AND track_id = ? AND pr_number = ?",
            (project_id, track_id, n),
        )
        (removed if cur.rowcount else no_row).append(n)
    return removed, no_row


def _pr_numbers_from_refs(refs: list[str]) -> list[int]:
    """PR numbers of comma-separated or repeated refs ('#5', '5', '5,6'), in
    request order and deduplicated. Tokens that are not PR refs are skipped."""
    numbers: list[int] = []
    for raw in refs:
        for tok in str(raw).split(","):
            norm = _normalize_pr_ref(tok.strip())
            if norm is None:
                continue
            n = int(norm.lstrip("#"))
            if n not in numbers:
                numbers.append(n)
    return numbers


def _fmt_prs(numbers: list[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def cmd_objective_link_pr(args: argparse.Namespace) -> int:
    """Manually link PR ref(s) to a track (retroactive/override; audited).

    Accepts comma-separated or repeated PR arguments. Normalizes each to #NNN,
    deduplicates against the track's existing pr_ref, and preserves order.

    --delivery {partial,complete} (default: partial — fail-closed) is recorded
    in track_pr_delivery for every PR referenced in THIS call, whether newly
    added to pr_ref or already present (so a follow-up call can upgrade an
    already-linked PR from 'partial' to 'complete').
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id
    delivery_kind = getattr(args, "delivery", "partial")

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"objective link-pr: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 1

    existing = track.get("pr_ref")
    new_ref, added, already = _merge_pr_refs(existing, list(args.pr))

    if new_ref is None:
        print(
            f"objective link-pr: no valid PR refs provided for {track_id!r}. "
            "No change made.",
            file=sys.stderr,
        )
        return 2

    touched_prs = sorted({int(ref.lstrip("#")) for ref in (added + already)})

    if new_ref == (existing or ""):
        return _link_pr_noop(
            args, state_dir, project_id, track_id, new_ref, added, already,
            touched_prs, delivery_kind,
        )

    # ADR-007: write is scoped to (track_id, project_id).
    conn = _db_conn(state_dir)
    try:
        conn.execute(
            "UPDATE tracks SET pr_ref = ? WHERE track_id = ? AND project_id = ?",
            (new_ref, track_id, project_id),
        )
        delivery_written = _write_pr_delivery(
            conn, project_id, track_id, touched_prs, delivery_kind, set_by="operator"
        )
        conn.commit()
    finally:
        conn.close()

    # ADR-005 audit event: specific operator action.
    tracks_lib._emit_track_event(
        state_dir,
        "track_pr_linked",
        track_id,
        project_id,
        "operator",
        {"added": added, "already_present": already, "pr_ref": new_ref, "delivery": delivery_kind},
    )

    payload = {
        "track_id": track_id,
        "project_id": project_id,
        "pr_ref": new_ref,
        "added": added,
        "already_present": already,
        "delivery": delivery_kind,
        "delivery_written": delivery_written,
        "action": "linked",
        "applied": True,
    }
    if not delivery_written:
        payload["error"] = _DELIVERY_TABLE_MISSING_MSG
    _link_pr_print_linked(
        args, payload, track_id, project_id, new_ref, added, already,
        delivery_written, delivery_kind, touched_prs,
    )
    return 0


def _link_pr_noop(
    args, state_dir, project_id, track_id, new_ref, added, already,
    touched_prs, delivery_kind,
) -> int:
    # pr_ref itself is unchanged, but the delivery marking is still an
    # explicit operator assertion — write/upgrade it regardless.
    conn = _db_conn(state_dir)
    try:
        delivery_written = _write_pr_delivery(
            conn, project_id, track_id, touched_prs, delivery_kind, set_by="operator"
        )
        conn.commit()
    finally:
        conn.close()
    payload = {
        "track_id": track_id,
        "project_id": project_id,
        "pr_ref": new_ref,
        "added": added,
        "already_present": already,
        "delivery": delivery_kind,
        "delivery_written": delivery_written,
        "action": "noop_no_change",
        "applied": False,
    }
    if not delivery_written:
        payload["error"] = _DELIVERY_TABLE_MISSING_MSG
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"\nvnx objective link-pr — {track_id} (project '{project_id}')")
        print(f"  pr_ref: {new_ref}")
        if delivery_written:
            print(f"  delivery ({delivery_kind}) recorded for: {', '.join(f'#{n}' for n in touched_prs)}")
        else:
            print(f"  ERROR: {_DELIVERY_TABLE_MISSING_MSG}", file=sys.stderr)
        print(f"  all provided PR refs already present; no pr_ref change made.\n")
    return 0


def _link_pr_print_linked(
    args, payload, track_id, project_id, new_ref, added, already,
    delivery_written, delivery_kind, touched_prs,
) -> None:
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"\nvnx objective link-pr — {track_id} (project '{project_id}')")
        print(f"  pr_ref: {new_ref}")
        if added:
            print(f"  + added: {', '.join(added)}")
        if already:
            print(f"  = already present: {', '.join(already)}")
        if delivery_written:
            print(f"  delivery ({delivery_kind}) recorded for: {', '.join(f'#{n}' for n in touched_prs)}")
        else:
            print(f"  ERROR: {_DELIVERY_TABLE_MISSING_MSG}", file=sys.stderr)
        print()


def cmd_objective_unlink_pr(args: argparse.Namespace) -> int:
    """Manually unlink PR ref(s) from a track (inverse of `link-pr`; operator-gated; audited).

    Removes PR reference(s) from `tracks.pr_ref`, scoped to (track_id, project_id)
    per ADR-007 -- same scoping shape as `link-pr`'s write. Unlink is more
    destructive than link (it removes evidence), so a non-empty --reason is
    REQUIRED: an empty reason is a refusal, not a silent bypass, mirroring
    `pr_merge.py`'s `--override-contract-invalid` shape. Unlinking a PR that
    is not currently present is a no-op that says so -- not an error.

    The delivery marker (`track_pr_delivery` row) of every PR removed from
    pr_ref is deleted in the same transaction, so no orphan marker outlives its
    ref (OI-1872). A store without that table (pre-0032) has no marker to
    delete, and the output says so.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id
    reason = (args.reason or "").strip()

    if not reason:
        print(
            "objective unlink-pr: --reason is required and must not be empty "
            "(no silent bypass). No change made.",
            file=sys.stderr,
        )
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"objective unlink-pr: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 1

    existing = track.get("pr_ref")
    new_ref, removed, not_present = _remove_pr_refs(existing, list(args.pr))

    if not removed:
        payload = {
            "track_id": track_id,
            "project_id": project_id,
            "pr_ref": existing or "",
            "removed": removed,
            "not_present": not_present,
            "reason": reason,
            "action": "noop_not_present",
            "applied": False,
        }
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(f"\nvnx objective unlink-pr — {track_id} (project '{project_id}')")
            print(f"  pr_ref: {existing or ''}")
            print(f"  none of the provided PR refs are present; no change made.\n")
        return 0

    # ADR-007: writes are scoped to (track_id, project_id) -- same shape as link-pr.
    # The pr_ref update and the delivery-marker delete share one transaction: a
    # ref must not leave without its marker, nor a marker without its ref.
    removed_numbers = _pr_numbers_from_refs(removed)
    conn = _db_conn(state_dir)
    try:
        conn.execute(
            "UPDATE tracks SET pr_ref = ? WHERE track_id = ? AND project_id = ?",
            (new_ref, track_id, project_id),
        )
        delivery_result = _delete_pr_delivery(conn, project_id, track_id, removed_numbers)
        conn.commit()
    finally:
        conn.close()
    delivery_table_present = delivery_result is not None
    delivery_removed = delivery_result[0] if delivery_result else []

    # ADR-005 audit event: specific operator action, reason recorded.
    tracks_lib._emit_track_event(
        state_dir,
        "track_pr_unlinked",
        track_id,
        project_id,
        "operator",
        {
            "removed": removed,
            "not_present": not_present,
            "pr_ref": new_ref,
            "reason": reason,
            "delivery_removed": [f"#{n}" for n in delivery_removed],
        },
    )

    payload = {
        "track_id": track_id,
        "project_id": project_id,
        "pr_ref": new_ref,
        "removed": removed,
        "not_present": not_present,
        "delivery_removed": [f"#{n}" for n in delivery_removed],
        "delivery_table_present": delivery_table_present,
        "reason": reason,
        "action": "unlinked",
        "applied": True,
    }
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"\nvnx objective unlink-pr — {track_id} (project '{project_id}')")
        print(f"  pr_ref: {new_ref or '(none)'}")
        print(f"  - removed: {', '.join(removed)}")
        if not_present:
            print(f"  = not present: {', '.join(not_present)}")
        if not delivery_table_present:
            print(f"  delivery markers: none removed ({_DELIVERY_TABLE_ABSENT_MSG})")
        elif delivery_removed:
            print(f"  - delivery markers removed: {_fmt_prs(delivery_removed)}")
        else:
            print("  delivery markers: none had a marker")
        print(f"  reason: {reason}")
        print()
    return 0


def cmd_objective_remove_dependency(args: argparse.Namespace) -> int:
    """Remove one dependency edge from a track (operator-gated; audited).

    The edge is identified by its full key (track_id, --project-id, to_track_id,
    --to-project-id); --to-project-id defaults to --project-id. The delete is
    scoped to exactly that key (ADR-007), so an edge of another project with the
    same track ids is never touched. A non-empty --reason is REQUIRED (an empty
    reason is a refusal, same shape as unlink-pr). Removing an edge that does
    not exist is a no-op that says so, not an error. The removal writes a
    ``track_dep_removed`` event carrying the removed kind and the reason.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    to_project_id = args.to_project_id or project_id
    reason = (args.reason or "").strip()

    if not reason:
        print(
            "objective remove-dependency: --reason is required and must not be empty "
            "(no silent bypass). No change made.",
            file=sys.stderr,
        )
        return 2

    for tid, pid in ((args.track_id, project_id), (args.to_track_id, to_project_id)):
        if tracks_lib.get_track(state_dir, tid, pid) is None:
            print(
                f"objective remove-dependency: track not found: {tid!r} "
                f"(project {pid!r}). No change made.",
                file=sys.stderr,
            )
            return 1

    removed = tracks_lib.remove_dependency(
        state_dir, args.track_id, project_id, args.to_track_id, to_project_id,
        reason=reason, actor="operator",
    )
    payload = {
        "track_id": args.track_id,
        "project_id": project_id,
        "to_track_id": args.to_track_id,
        "to_project_id": to_project_id,
        "kind": removed["kind"] if removed else None,
        "reason": reason,
        "action": "removed" if removed else "noop_not_present",
        "applied": removed is not None,
    }
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0
    print(f"\nvnx objective remove-dependency — {args.track_id} (project '{project_id}')")
    edge = f"{args.track_id} -> {args.to_track_id} (project '{to_project_id}')"
    if removed:
        print(f"  - removed {removed['kind']} edge: {edge}")
        print(f"  reason: {reason}")
    else:
        print(f"  no edge {edge}; no change made.")
    print()
    return 0


def cmd_objective_unmark_delivery(args: argparse.Namespace) -> int:
    """Remove the delivery marker of PR(s) on a track (operator-gated; audited).

    `track_pr_delivery` holds one row per (project_id, track_id, pr_number) with
    delivery_kind partial|complete; "unmarked" means no row. `link-pr` always
    writes a row (default 'partial', fail-closed) and, until now, nothing could
    take one back: `unlink-pr` dropped the ref and left the marker behind, and a
    PR could never return to unmarked (OI-1872). This deletes the row(s) for the
    given PR(s) on this track, scoped to (project_id, track_id) per ADR-007, and
    leaves `tracks.pr_ref` alone. A PR without a row is reported as such, not an
    error. Like `unlink-pr` it removes evidence, so a non-empty --reason is
    REQUIRED; the removal is recorded as a `track_delivery_unmarked` audit event
    carrying that reason. Only an actual removal writes an event.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id
    reason = (args.reason or "").strip()

    if not reason:
        print(
            "objective unmark-delivery: --reason is required and must not be empty "
            "(no silent bypass). No change made.",
            file=sys.stderr,
        )
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"objective unmark-delivery: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 1

    numbers = _pr_numbers_from_refs(list(args.pr))
    if not numbers:
        print(
            f"objective unmark-delivery: no valid PR refs provided for {track_id!r}. "
            "No change made.",
            file=sys.stderr,
        )
        return 2

    conn = _db_conn(state_dir)
    try:
        result = _delete_pr_delivery(conn, project_id, track_id, numbers)
        conn.commit()
    finally:
        conn.close()

    payload: dict[str, Any] = {
        "track_id": track_id,
        "project_id": project_id,
        "pr_ref": track.get("pr_ref") or "",
        "reason": reason,
        "delivery_table_present": result is not None,
    }
    if result is None:
        # Pre-0032 store: no marker can exist, so the requested state (unmarked)
        # already holds. Say why nothing was removed instead of claiming a removal.
        payload.update(
            removed=[], no_row=[f"#{n}" for n in numbers],
            action="noop_table_absent", applied=False, note=_DELIVERY_TABLE_ABSENT_MSG,
        )
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(f"\nvnx objective unmark-delivery — {track_id} (project '{project_id}')")
            print(f"  nothing to remove: {_DELIVERY_TABLE_ABSENT_MSG}\n", file=sys.stderr)
        return 0

    removed, no_row = result
    payload.update(
        removed=[f"#{n}" for n in removed], no_row=[f"#{n}" for n in no_row],
        action="unmarked" if removed else "noop_no_row", applied=bool(removed),
    )

    if removed:
        # ADR-005 audit event: same shape as `track_pr_unlinked`, reason recorded.
        tracks_lib._emit_track_event(
            state_dir,
            "track_delivery_unmarked",
            track_id,
            project_id,
            "operator",
            {"removed": payload["removed"], "no_row": payload["no_row"], "reason": reason},
        )

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"\nvnx objective unmark-delivery — {track_id} (project '{project_id}')")
        print(f"  pr_ref (unchanged): {track.get('pr_ref') or '(none)'}")
        if removed:
            print(f"  - delivery marker removed: {_fmt_prs(removed)}")
        if no_row:
            print(f"  = no marker to remove: {_fmt_prs(no_row)}")
        print(f"  reason: {reason}")
        print()
    return 0


def _close_with_attest(
    args: argparse.Namespace,
    state_dir: Path,
    track_id: str,
    project_id: str,
    reason: str,
    repo_root: Optional[str | Path],
) -> int:
    """Attested close path for ops-tracks with no PR evidence.

    Human-gated: --attest REQUIRES --apply AND --approval-id. When --pr is given,
    APPENDS the real delivering PR ref(s) (normalized and deduplicated via
    `_merge_pr_refs`, the same merge `link-pr` uses) to the track's existing
    pr_ref instead of the date stamp — this grounds the track for the
    reconciler. Without --pr, fails open by appending 'ops-attest:<YYYY-MM-DD>'
    to the existing pr_ref. Neither path ever replaces refs already on the
    track (OI-1872: a replace lost 17 refs from the record). Either way an
    audit event is emitted, then the track's declared phase is walked to 'done'
    through tracks.transition_phase (the single-writer). This is an explicit
    operator override; it does NOT resolve blocker open-items.
    """
    approval_id = _attest_approval_id(args)
    if approval_id is None:
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"objective close --attest: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 1

    declared = track["phase"]
    target = "done"
    payload: dict[str, Any] = {
        "track_id": track_id,
        "project_id": project_id,
        "declared_phase": declared,
        "action": None,
        "applied": False,
    }

    if declared == target:
        payload["action"] = "noop_already_closed"
        _attest_render(args, payload, track_id, project_id, f"  already closed (phase={declared}).\n")
        return 0

    # Respect the same deliberate stop-signal as the evidence-grounded path.
    if declared == "parked" and not getattr(args, "include_parked", False):
        payload["action"] = "rejected_parked"
        _attest_render(
            args, payload, track_id, project_id,
            "  track is PARKED (a deliberate stop). Pass --include-parked to close "
            "it anyway, or un-park it first. No change made.\n",
        )
        return 2

    path = _phase_path_to(declared, target)
    if path is None:
        payload["action"] = "rejected_no_path"
        _attest_render(
            args, payload, track_id, project_id,
            f"  ERROR: no legal transition path {declared} -> {target} "
            f"(ALLOWED_TRANSITIONS). No change made.\n",
        )
        return 2
    payload["path"] = [declared, *path]

    # Resolve what to append to pr_ref: the real PR(s) (via --pr, normalized and
    # deduplicated like `link-pr`) when given, else the fail-open ops-attest date
    # stamp. Both APPEND to the refs already on the track, never replace them.
    existing_ref = track.get("pr_ref")
    raw_pr_args = list(getattr(args, "pr", None) or [])
    ref_tokens, resolved_pr_ref = _attest_ref_tokens(existing_ref, raw_pr_args)
    if ref_tokens is None:
        payload["action"] = "rejected_invalid_pr"
        _attest_render(
            args, payload, track_id, project_id,
            f"  ERROR: no valid PR refs provided via --pr: {raw_pr_args!r}. "
            "No change made.\n",
        )
        return 2

    # Stamp the explicit attestation on the track, then audit it.
    attest_ref = ",".join(ref_tokens)
    _attest_stamp(
        state_dir, track_id, project_id, attest_ref,
        {
            "reason": reason,
            "approval_id": approval_id,
            "pr_ref": attest_ref,
            "pr_ref_before": existing_ref or "",
            "pr_arg_raw": raw_pr_args,
            "pr_arg_resolved": resolved_pr_ref,
        },
    )

    # Walk the legal phase path via the single-writer.
    walk_exit = _attest_walk(
        args, payload, state_dir, track_id, project_id,
        declared=declared, target=target, path=path, reason=reason, approval_id=approval_id,
    )
    if walk_exit is not None:
        return walk_exit

    # Best-effort refresh of derived_status now that phase is 'done'.
    try:
        track_reconciler.reconcile_track(state_dir, track_id, project_id, repo_root=repo_root)
    except Exception:
        logger.warning("close --attest: derived refresh failed after transition", exc_info=True)

    payload["action"] = "closed"
    payload["applied"] = True
    payload["declared_phase"] = target
    payload["pr_ref"] = attest_ref

    _attest_render(
        args, payload, track_id, project_id,
        f"  attested: {reason}",
        f"  pr_ref set: {attest_ref}",
        f"  closed: {' -> '.join([declared, *path])} "
        f"(actor=operator, approval={approval_id}).\n",
    )
    return 0


def _attest_approval_id(args: argparse.Namespace) -> Optional[str]:
    """The operator's gate token for ``close --attest``; None after naming the refusal."""
    if not args.apply:
        print(
            "objective close --attest: --apply is required to write an attestation. "
            "No change made.",
            file=sys.stderr,
        )
        return None
    approval_id = (args.approval_id or "").strip()
    if not approval_id:
        print(
            "objective close --attest: --approval-id is required (the operator's gate token). "
            "No change made.",
            file=sys.stderr,
        )
        return None
    return approval_id


def _attest_render(args: argparse.Namespace, payload: dict[str, Any], track_id: str,
                   project_id: str, *lines: str) -> None:
    """Print one ``close --attest`` outcome: the payload as JSON, or the header and lines."""
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"\nvnx objective close --attest — {track_id} (project '{project_id}')\n")
        for line in lines:
            print(line)


def _attest_ref_tokens(
    existing_ref: Optional[str], raw_pr_args: list[str]
) -> tuple[Optional[list[str]], Optional[str]]:
    """The pr_ref tokens ``close --attest`` stamps, and the resolved --pr ref.

    The real PR(s) (via --pr, normalized and deduplicated like `link-pr`) when
    given, else the fail-open ops-attest date stamp. Both APPEND to the refs
    already on the track, never replace them. The tokens are None when --pr
    was given but held no valid ref.
    """
    resolved_pr_ref: Optional[str] = None
    ref_tokens = _existing_pr_ref_tokens(existing_ref)
    if raw_pr_args:
        resolved_pr_ref, _, _ = _merge_pr_refs(None, raw_pr_args)
        if resolved_pr_ref is None:
            return None, None
        _, pr_added, _ = _merge_pr_refs(existing_ref, raw_pr_args)
        ref_tokens.extend(pr_added)
    else:
        stamp = f"ops-attest:{date.today().isoformat()}"
        if stamp not in ref_tokens:
            ref_tokens.append(stamp)
    return ref_tokens, resolved_pr_ref


def _attest_stamp(
    state_dir: Path, track_id: str, project_id: str, attest_ref: str, details: dict[str, Any]
) -> None:
    """Write the attested pr_ref on the track, then emit the ``track_ops_attest`` audit event.

    The event carries the reason, the approval_id and the full PR provenance:
    the raw --pr args as given, and the resolved ref actually stamped.
    """
    conn = _db_conn(state_dir)
    try:
        conn.execute(
            "UPDATE tracks SET pr_ref = ? WHERE track_id = ? AND project_id = ?",
            (attest_ref, track_id, project_id),
        )
        conn.commit()
    finally:
        conn.close()
    tracks_lib._emit_track_event(
        state_dir, "track_ops_attest", track_id, project_id, "operator", details,
    )


def _attest_walk(
    args: argparse.Namespace, payload: dict[str, Any], state_dir: Path, track_id: str,
    project_id: str, *, declared: str, target: str, path: list[str], reason: str,
    approval_id: str,
) -> Optional[int]:
    """Walk the attested phase path; None when it reached the target, else exit 2."""
    cur = declared
    try:
        for step in path:
            tracks_lib.transition_phase(
                state_dir, track_id, project_id, step,
                actor="operator",
                reason=f"close-the-loop attested ({declared}->{target}): {reason}",
                approval_id=approval_id,
            )
            cur = step
    except tracks_lib.TrackNotFoundError as exc:
        payload["declared_phase"] = cur
        payload["action"] = "rejected_not_found"
        payload["error"] = str(exc)
        _attest_render(args, payload, track_id, project_id, f"  ERROR: {exc}\n")
        return 2
    except tracks_lib.InvalidTransitionError as exc:
        payload["declared_phase"] = cur
        payload["action"] = "rejected_walk_failed"
        payload["error"] = str(exc)
        _attest_render(
            args, payload, track_id, project_id,
            f"  ERROR: transition failed at '{cur}': {exc}. Track left at '{cur}'.\n",
        )
        return 2
    except Exception as exc:
        payload["declared_phase"] = cur
        payload["action"] = "rejected_walk_failed"
        payload["error"] = f"{type(exc).__name__}: {exc}"
        _attest_render(
            args, payload, track_id, project_id,
            f"  ERROR: transition failed at '{cur}': {exc}. Track left at '{cur}'.\n",
        )
        return 2
    return None


def cmd_objective_close(args: argparse.Namespace) -> int:
    """Close-the-loop: resolve phase_drift by advancing a track's DECLARED phase
    to its derived_status when the work is genuinely done (PR merged).

    `objective drift` / `objective sync` only REPORT drift; nothing advances the
    declared phase, so a merged-and-deployed track stays queued/parked forever
    (the gap that bit the MC #284 sprint). This closes that loop — but as a
    HUMAN-GATED operation, never an automatic side effect of merge:

      - Default is a dry-run (--check); --apply is required to write.
      - --apply additionally requires --approval-id (the operator's gate token).
      - Only a TERMINAL derived_status ('done') closes; a non-terminal derived
        status is a no-op (nothing to close yet).
      - The write goes through tracks.transition_phase (the single-writer): it
        enforces ALLOWED_TRANSITIONS, stamps completed_at, and records a
        track_phase_history row + event with the approval_id (full audit trail).

    --attest <reason> is the escape hatch for ops-tracks with no PR evidence
    (e.g. a fleet-sync or docs-sweep). It still requires --apply + --approval-id,
    emits an audit event, then walks the phase to 'done'. It does NOT resolve
    blocker open-items. When --pr is also given, it appends the real delivering
    PR (normalized and deduplicated like `link-pr`) to tracks.pr_ref, so the
    track can later be grounded by the reconciler instead of carrying a date
    stamp forever. Without --pr, it fails open by appending
    'ops-attest:<date>'. Neither path replaces refs already on the track.
    --pr without --attest is rejected — use `link-pr` to link a ref without
    closing.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    repo_root = _close_repo_root(args)

    attest_reason = getattr(args, "attest", None)
    if getattr(args, "pr", None) and attest_reason is None:
        print(
            "objective close: --pr requires --attest (to record the delivering PR on an "
            "attested close). To link a PR ref without closing the track, use "
            "`vnx objective link-pr <track_id> <pr>` instead. No change made.",
            file=sys.stderr,
        )
        return 2
    if attest_reason is not None:
        return _close_with_attest(args, state_dir, track_id, project_id, attest_reason, repo_root)

    # OI-1071: gather the same gh-confirmed merge evidence run_reconcile builds
    # and thread it into every derivation step below, so a track whose PRs
    # merged via a bare ``gh pr merge`` (no local pr_merged receipt) derives
    # 'done' via the verb. Without this, the dry-run peek / --apply reconcile /
    # close_track_if_done all fall back to the locally-loaded set and re-derive
    # 'queued', refusing the close. The helper
    # bounds live gh calls by --max-gh-calls and reuses the per-PR cache, and
    # degrades honestly (consulted_gh=False) when gh is unreachable.
    max_gh_calls = int(getattr(args, "max_gh_calls", 50))
    close_evidence = objective_reconcile.gather_close_evidence(
        state_dir, project_id, track_id,
        repo_root=repo_root, max_gh_calls=max_gh_calls,
    )
    evidence_merged_pr_numbers = close_evidence["merged_pr_numbers"]

    reconciled, result = _close_reconcile(
        args, state_dir, track_id, project_id, repo_root, evidence_merged_pr_numbers,
    )
    if not reconciled:
        return 1

    derived = result["derived_status"]
    declared = result["declared_phase"]
    target = "done"  # only 'done' closes the loop; other derived states are interim

    payload = {
        "track_id": track_id,
        "project_id": project_id,
        "declared_phase": declared,
        "derived_status": derived,
        "action": None,
        "applied": False,
    }
    # OI-1071: when the track has a pr_ref but gh could not be consulted, the
    # derived_status was computed from local sources ONLY. A 'not terminal'
    # refusal on that basis must not read as "this track is not done" — the
    # real cause may be "could not reach GitHub". Surface it so the operator
    # knows to re-run when gh is back. consulted_gh is False both when gh was
    # unreachable AND when
    # the track has no pr_ref to verify; only flag the former.
    gh_unavailable = _close_gh_unavailable(close_evidence)
    if gh_unavailable:
        payload["gh_health"] = close_evidence["gh_health"]

    def _emit(action: str, applied: bool, message: str, rc: int) -> int:
        payload["action"] = action
        payload["applied"] = applied
        _close_render(
            args, payload, track_id, project_id, declared, derived, result,
            close_evidence, gh_unavailable, action, message,
        )
        return rc

    if derived != target:
        return _emit(
            "noop_not_terminal", False,
            f"nothing to close: derived_status={derived} is not terminal ('{target}').", 0,
        )
    if declared == target:
        return _emit("noop_already_closed", False, f"already closed (phase={declared}).", 0)

    # 'parked' is a DELIBERATE human stop-signal (stronger than 'queued'). Walking
    # parked -> queued -> active -> done would silently un-park it. Require an
    # explicit --include-parked so closing a parked track is never accidental.
    if declared == "parked" and not getattr(args, "include_parked", False):
        return _emit(
            "rejected_parked", False,
            "track is PARKED (a deliberate stop). Pass --include-parked to close "
            "it anyway, or un-park it first. No change made.", 2,
        )

    # Surface the done-evidence so the operator gate is informed: the reconciler
    # derives 'done' from ANY terminal dispatch state, including expired/dead_letter.
    # Thread the gathered evidence set so the pr_ref subset check reflects the same
    # gh-confirmed UNION the derivation saw (OI-1071), matching the --apply path
    # via close_track_if_done.
    payload["evidence"] = _close_evidence(
        state_dir, track_id, project_id, repo_root=repo_root,
        merged_pr_numbers=evidence_merged_pr_numbers,
    )

    # The state machine forbids skips (e.g. queued -> done is illegal: a track
    # must pass through 'active'). A merged track stuck at queued/parked is
    # exactly the MC scenario, so walk the SHORTEST legal path to 'done' rather
    # than reject it. No path -> reject (don't force an illegal write).
    path = _phase_path_to(declared, target)
    if path is None:
        return _emit("rejected_no_path", False,
                     f"ERROR: no legal transition path {declared} -> {target} "
                     f"(ALLOWED_TRANSITIONS). No change made.", 2)
    payload["path"] = [declared, *path]

    if not args.apply:
        return _emit(
            "dry_run", False,
            f"[dry-run] would transition {' -> '.join([declared, *path])}. "
            f"Re-run with --apply --approval-id <id> to write.", 0,
        )
    if not args.approval_id:
        return _emit(
            "rejected_no_approval", False,
            "ERROR: --apply requires --approval-id (the human gate). No change made.", 2,
        )

    # Delegate the walk (and a fresh reconcile) to the shared library function.
    # close_track_if_done reconciles fresh before walking so the transition acts on
    # current state; the second reconcile is idempotent with the one above. The
    # gathered evidence set is forwarded so the internal reconcile_track sees the
    # same gh-confirmed UNION (OI-1071), not the local-only fallback.
    lib = track_reconciler.close_track_if_done(
        state_dir, track_id, project_id,
        actor="operator",
        approval_id=args.approval_id,
        include_parked=getattr(args, "include_parked", False),
        repo_root=repo_root,
        merged_pr_numbers=evidence_merged_pr_numbers,
    )
    return _close_emit_library_result(lib, args, payload, declared, derived, path, target, _emit)


def _close_repo_root(args):
    """The repo root for ROADMAP source-3, or ``None`` (logged) when it cannot be resolved."""
    try:
        repo_root = _resolve_repo_root(getattr(args, "repo_root", ""))
    except Exception as exc:
        logger.warning("close: cannot resolve repo root, ROADMAP source-3 disabled: %s", exc)
        repo_root = None
    return repo_root


def _close_reconcile(args, state_dir, track_id, project_id, repo_root, evidence_merged_pr_numbers):
    """``(True, result)`` from the reconcile (``--apply``) or peek (dry-run); ``(False, None)`` on failure."""
    try:
        # Dry-run is READ-ONLY: peek computes derived_status without persisting.
        # --apply reconciles fresh (and persists derived_status) right before the
        # write, so the transition acts on current state. Both paths receive the
        # gathered evidence set so the derivation matches what the close path sees.
        if args.apply:
            result = track_reconciler.reconcile_track(
                state_dir, track_id, project_id, repo_root=repo_root,
                _merged_pr_numbers=evidence_merged_pr_numbers,
            )
        else:
            result = track_reconciler.peek_derived_status(
                state_dir, track_id, project_id, repo_root=repo_root,
                _merged_pr_numbers=evidence_merged_pr_numbers,
            )
    except Exception as exc:
        print(f"objective close failed: cannot reconcile {track_id}: {exc}", file=sys.stderr)
        return False, None
    return True, result


def _close_gh_unavailable(close_evidence) -> bool:
    """True when the track has PRs to verify but gh was unreachable (local evidence only)."""
    return (
        not close_evidence["consulted_gh"]
        and close_evidence["gh_health"] in ("absent", "auth_failed", "timeout")
        and bool(close_evidence["pr_numbers"])
    )


def _close_render(
    args, payload, track_id, project_id, declared, derived, result,
    close_evidence, gh_unavailable, action, message,
) -> None:
    """Print the ``objective close`` outcome: the JSON payload, or the operator text."""
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"\nvnx objective close — {track_id} (project '{project_id}')\n")
        print(f"  declared={declared or '-'}  derived={derived}")
        ev = payload.get("evidence")
        if ev:
            print(
                f"  evidence: completed={ev['completed']} "
                f"failed_terminal={ev['failed_terminal']} in_flight={ev['in_flight']} "
                f"pr_ref={ev['pr_ref'] or '-'} pr_merged={ev['pr_merged']}"
            )
            if not ev["has_success_signal"]:
                print("  ! WARNING: derived 'done' has NO success signal "
                      "(no completed dispatch, no merged PR) — likely all-failed. "
                      "Confirm this is really done before --apply.")
        print(f"  {message}\n")
        # OI-1071: surface the gh-unavailable degradation so a 'not terminal'
        # refusal never reads as "not done" when its real cause is "could not
        # reach GitHub".
        if gh_unavailable:
            print(
                f"  ! NOTE: could not consult GitHub (gh={close_evidence['gh_health']}); "
                f"derived_status used local evidence only. If the track's PRs merged "
                f"via a bare `gh pr merge`, re-run when gh is reachable."
            )
        # Surface D5's blocker hint when close is blocked (guarded: no crash
        # until D5 lands format_blocking_hint + blocking_detail).
        if action == "noop_not_terminal" and derived == "blocked":
            _fmt = getattr(track_reconciler, "format_blocking_hint", None)
            detail = result.get("blocking_detail") if isinstance(result, dict) else None
            if _fmt and detail:
                print(_fmt(detail))


def _close_emit_library_result(lib, args, payload, declared, derived, path, target, _emit) -> int:
    """Map ``close_track_if_done``'s result onto ``objective close``'s action, message and rc."""
    lib_action = lib.get("action")

    # Merge updated fields from the library result into payload for JSON output.
    for _k in ("declared_phase", "applied", "path", "evidence"):
        if _k in lib:
            payload[_k] = lib[_k]

    if lib_action == "closed":
        final_path = lib.get("path", [declared, *path])
        return _emit("closed", True,
                     f"closed: {' -> '.join(final_path)} "
                     f"(actor=operator, approval={args.approval_id}).", 0)

    if lib_action == "rejected_walk_failed":
        cur = lib.get("declared_phase", declared)
        error_detail = lib.get("error", "unknown error")
        payload["declared_phase"] = cur
        return _emit("rejected_walk_failed", False,
                     f"ERROR: transition failed at '{cur}': {error_detail}. "
                     f"Track left at '{cur}' — re-run `objective close` to resume.", 2)

    if lib_action == "rejected_not_found":
        return _emit("rejected_not_found", False,
                     f"ERROR: {lib.get('error', 'track not found')}", 2)

    if lib_action == "stale_candidate":
        return _emit("stale_candidate", False,
                     "close aborted: stale candidate (state changed after nomination). "
                     "No change made.", 2)

    # Race-condition early-returns: reconcile in close_track_if_done computed a
    # different result than our initial reconcile above. Map to the same messages.
    _race_msgs: dict = {
        "noop_not_terminal": (
            f"nothing to close: derived_status="
            f"{lib.get('derived_status', derived)} is not terminal ('{target}').", 0),
        "noop_already_closed": (
            f"already closed (phase={lib.get('declared_phase', declared)}).", 0),
        "rejected_parked": (
            "track is PARKED (a deliberate stop). Pass --include-parked to close "
            "it anyway, or un-park it first. No change made.", 2),
        "rejected_no_path": (
            f"ERROR: no legal transition path "
            f"{lib.get('declared_phase', declared)} -> {target} "
            f"(ALLOWED_TRANSITIONS). No change made.", 2),
    }
    if lib_action in _race_msgs:
        msg, rc = _race_msgs[lib_action]
        return _emit(lib_action, False, msg, rc)

    return _emit(lib_action or "unknown", False,
                 f"unexpected result from library: {lib_action}", 2)


def cmd_objective_reopen(args: argparse.Namespace) -> int:
    """Reopen a done track: done -> active (operator-gated, audited).

    Both --approval-id and --reason are mandatory; exit 2 without them or
    when the track is not in phase done. The reason stored in track_phase_history
    is prefixed with a machine-parseable stamp: 'reopen pr_ref=<value> | <text>'
    so the re-close guard in objective reconcile can detect when the pr_ref
    changes (re-arming the track for the next auto-close cycle).
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    approval_id = (getattr(args, "approval_id", None) or "").strip()
    if not approval_id:
        print(
            "objective reopen: --approval-id is required (the operator's gate token). "
            "No change made.",
            file=sys.stderr,
        )
        return 2

    reason_text = (getattr(args, "reason", None) or "").strip()
    if not reason_text:
        print(
            "objective reopen: --reason is required. No change made.",
            file=sys.stderr,
        )
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"objective reopen: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 2

    if track["phase"] != "done":
        print(
            f"objective reopen: track {track_id!r} is not in phase 'done' "
            f"(current phase: {track['phase']!r}). Only done tracks can be reopened.",
            file=sys.stderr,
        )
        return 2

    current_pr_ref = (track.get("pr_ref") or "").strip() or "-"
    stamped_reason = f"reopen pr_ref={json.dumps(current_pr_ref)} | {reason_text}"

    try:
        tracks_lib.transition_phase(
            state_dir, track_id, project_id, "active",
            actor="operator",
            reason=stamped_reason,
            approval_id=approval_id,
        )
    except tracks_lib.InvalidTransitionError as exc:
        print(f"objective reopen: transition failed: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"objective reopen: unexpected error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Reopened {track_id}: done -> active  "
        f"(pr_ref={current_pr_ref}, approval={approval_id})"
    )
    return 0


_VALID_OUTPUT_KINDS = ("pr", "post", "deal", "doc")


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _db_conn(state_dir: Path) -> sqlite3.Connection:
    db = state_dir / tracks_lib.DB_FILENAME
    conn = sqlite3.connect(str(db), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(
        row[1] == col for row in conn.execute(f"PRAGMA table_info('{table}')")
    )


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone())


def _load_pr_delivery(conn: sqlite3.Connection, project_id: str, track_id: str) -> dict[int, str]:
    """Load {pr_number: delivery_kind} for (project_id, track_id) from track_pr_delivery.

    Fails loudly (RuntimeError) on an unrecognized delivery_kind — absence of a
    'complete' marking must never silently read as evidence of completion
    (OI-829, mirrors track_reconciler.close_track_if_done). Returns {} when
    migration 0032 hasn't been applied yet (no such table).
    """
    if not _has_table(conn, "track_pr_delivery"):
        return {}
    rows = conn.execute(
        "SELECT pr_number, delivery_kind FROM track_pr_delivery "
        "WHERE project_id = ? AND track_id = ?",
        (project_id, track_id),
    ).fetchall()
    result: dict[int, str] = {}
    for row in rows:
        kind = row["delivery_kind"]
        if kind not in ("partial", "complete"):
            raise RuntimeError(
                f"track_pr_delivery: unrecognized delivery_kind {kind!r} for "
                f"project_id={project_id!r} track_id={track_id!r} pr_number={row['pr_number']!r}"
            )
        result[int(row["pr_number"])] = kind
    return result


def _pr_delivery_breakdown(pr_ref: Optional[str], delivery: dict[int, str]) -> list[dict[str, Any]]:
    """Parse a pr_ref string ('#1221,#1239') into per-PR delivery entries,
    preserving order. PRs with no track_pr_delivery row show as 'unmarked'."""
    entries: list[dict[str, Any]] = []
    for tok in str(pr_ref or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            n = int(tok.lstrip("#"))
        except ValueError:
            entries.append({"pr_number": tok, "delivery_kind": "unmarked"})
            continue
        entries.append({"pr_number": n, "delivery_kind": delivery.get(n, "unmarked")})
    return entries


def _format_pr_delivery(entries: list[dict[str, Any]]) -> str:
    if not entries:
        return "(no linked PRs)"
    return ", ".join(f"#{e['pr_number']} {e['delivery_kind']}" for e in entries)


def _format_decision_ref(decision_ref: Optional[str]) -> str:
    """Compact one-line summary of a track's decision_ref (OI-1190).

    ``decision_ref`` is the JSON payload written by plan_gate_panel.build_decision_ref:
    decision + report count + rejected-alternative count. An absent field renders '-';
    an unparseable one is echoed raw rather than guessed at.
    """
    if not decision_ref:
        return "-"
    try:
        payload = json.loads(decision_ref)
    except (json.JSONDecodeError, ValueError):
        return decision_ref
    decision = payload.get("decision", "?")
    reports = payload.get("reports") or []
    rejected = payload.get("rejected_alternatives") or []
    n_reports = len(reports) if isinstance(reports, list) else 0
    n_rejected = len(rejected) if isinstance(rejected, list) else 0
    return f"{decision} ({n_reports} report(s), {n_rejected} rejected alternative(s))"


def _derived_actor(name: str, metadata: Optional[dict] = None) -> dict:
    """``actor`` and ``metadata`` kwargs for an event: *name* stays in the legacy column and
    ``metadata.actor_class`` carries the class derived from the signals (ADR-056)."""
    return {
        "actor": name,
        "metadata": {**(metadata or {}), "actor_class": actor_class.derive()},
    }


def _append_coordination_event(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    dispatch_id: str,
    from_state: Optional[str],
    to_state: Optional[str],
    actor: str,
    reason: Optional[str] = None,
    project_id: str,
    metadata: Optional[dict] = None,
) -> None:
    if not _has_table(conn, "coordination_events"):
        return
    event_id = str(uuid.uuid4()).replace("-", "")[:16]
    ts = _now_utc()
    metadata_json = json.dumps(metadata or {}, default=str)
    has_pid = _has_col(conn, "coordination_events", "project_id")
    if has_pid:
        conn.execute(
            """
            INSERT INTO coordination_events
                (event_id, event_type, entity_type, entity_id,
                 from_state, to_state, actor, reason, metadata_json, occurred_at, project_id)
            VALUES (?, ?, 'dispatch', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (event_id, event_type, dispatch_id,
             from_state, to_state, actor, reason, metadata_json, ts, project_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO coordination_events
                (event_id, event_type, entity_type, entity_id,
                 from_state, to_state, actor, reason, metadata_json, occurred_at)
            VALUES (?, ?, 'dispatch', ?, ?, ?, ?, ?, ?, ?)
            """,
            (event_id, event_type, dispatch_id,
             from_state, to_state, actor, reason, metadata_json, ts),
        )


_PLAN_OI_PREFIX = "OI-PLAN-"


def _plan_blocker_oi(track_id: str) -> str:
    return f"{_PLAN_OI_PREFIX}{track_id}"


def _seed_plan_blocker(
    state_dir: Path, track_id: str, project_id: str, reason: Optional[str] = None
) -> bool:
    """Seed (or, with ``reason``, re-block) the OI-PLAN-<track> blocker.

    The write lives in ``plan_scope.seed_plan_blocker`` so the dispatch door seeds
    through the same path when a track moves up to architecture; reblock must not
    grow a second write path to ``track_open_items`` either.
    """
    return plan_scope.seed_plan_blocker(state_dir, track_id, project_id, reason=reason)


def _compose_plan_resolution_reason(
    resolver: str, reason: str, approval_id: Optional[str] = None
) -> str:
    """Canonical ``resolution_reason`` for a plan-gate blocker.

    Prefixes the operator/panel reason with a resolver tag so a later audit can
    tell a panel pass from an operator attestation without parsing free text:
    ``[panel] PASS (2 pass / 0 revise / 0 block, 3 seats)`` vs
    ``[attest:APR-1] already shipped+merged pre-gate``.

    The backfill and reblock verbs reuse this with resolver tags ``backfill`` and
    ``reblock`` respectively, so a later reader can tell a reason recorded at
    resolution time (``panel``/``attest``) from one added after the fact.
    """
    tag = f"{resolver}:{approval_id}" if approval_id else resolver
    return f"[{tag}] {reason.strip()}"


def _compose_plan_reblock_reason(
    reason: str, approval_id: str, resolved_at: str, prior_reason: Optional[str]
) -> str:
    """Canonical ``resolution_reason`` for a re-blocked plan-gate blocker.

    Records the reversal AND preserves the history that the gate was once lifted:
    the original ``resolved_at`` and the prior ``resolution_reason`` (when it had
    one) are embedded, so re-blocking a wrongly-lifted row never silently wipes
    the evidence it was ever open. A reasonless prior resolution reads ``(none)``.
    """
    prior = (prior_reason or "").strip() or "(none)"
    head = _compose_plan_resolution_reason("reblock", reason, approval_id)
    return (
        f"{head} (reversing a wrongly-lifted plan-gate blocker; "
        f"was resolved {resolved_at}; prior reason: {prior})"
    )


def _resolve_plan_blocker(
    state_dir: Path,
    track_id: str,
    project_id: str,
    *,
    reason: str,
    resolver: str,
    approval_id: Optional[str] = None,
) -> bool:
    """Resolve the OI-PLAN-<track> blocker (the plan gate passed), recording WHO
    cleared it and WHY in ``resolution_reason``.

    Fail-closed: an empty/whitespace reason raises ValueError — a plan-gate
    blocker must never be cleared without a non-empty ``resolution_reason``. This
    is the write-layer half of the bug this fixes: the CLI demanded a reason and
    the UPDATE dropped it, leaving 87 resolved rows with no reason.

    Delegates the UPDATE to ``tracks_lib.unlink_open_item`` (the single write path
    to ``resolution_reason``) so there is exactly one place that resolves an OI row
    — two write paths to the same column is what caused the drift.

    Returns True when a row was resolved; False when the gate is unsupported, not
    seeded, or already resolved. Reconciles the track on success.
    """
    reason_text = (reason or "").strip()
    if not reason_text:
        raise ValueError(
            "plan blocker resolution requires a non-empty resolution_reason "
            f"(track {track_id!r}); refusing to clear without recording why"
        )
    conn = _db_conn(state_dir)
    try:
        if not plan_scope.plan_gate_supported(conn):
            return False
        oi = _plan_blocker_oi(track_id)
        row = conn.execute(
            "SELECT resolved_at FROM track_open_items "
            "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = 'blocks'",
            (track_id, project_id, oi),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row["resolved_at"] is not None:
        # Not seeded, or already resolved: nothing to clear (honest no-op).
        return False
    full_reason = _compose_plan_resolution_reason(resolver, reason_text, approval_id)
    tracks_lib.unlink_open_item(
        state_dir, track_id, project_id, oi, "blocks",
        reason=full_reason, actor=resolver,
    )
    track_reconciler.reconcile_track(state_dir, track_id, project_id)
    return True


def _emit_plan_gate_pass_record(
    *,
    repo_root: Optional[str],
    track_id: str,
    project_id: str,
    resolver: str,
    approval_id: Optional[str] = None,
    reason: Optional[str] = None,
    seats: Optional[int] = None,
    scope: Optional[str] = None,
    governance_variant: Optional[str] = None,
    gov_trace: Optional[str] = None,
) -> bool:
    """Best-effort durable ``plan_gate_pass`` record (ADR-030 primitive).

    Shared by ``plan-gate run`` (resolver="run", with the seat count + scope that
    certified the pass, plus ``governance_variant``/``gov_trace`` — the
    governance decision that sized it) and ``plan-gate attest`` (resolver="attest",
    which performs no derivation and therefore passes neither). Resolves the
    repo root from ``args.repo_root`` when the CLI passes one, else ``git
    rev-parse``, else cwd. Never raises — a record failure must never break the
    plan-gate resolution it hangs off (the runtime audit trail stays authoritative).
    """
    try:
        import subprocess as _sp  # noqa: PLC0415
        import plan_gate_evidence  # noqa: PLC0415
        root = repo_root
        if not root:
            try:
                root = _sp.check_output(
                    ["git", "rev-parse", "--show-toplevel"],
                    text=True, stderr=_sp.DEVNULL,
                ).strip() or str(Path.cwd())
            except Exception:  # noqa: BLE001
                root = str(Path.cwd())
        record = plan_gate_evidence.emit_plan_gate_pass(
            repo_root=root, track_id=track_id, project_id=project_id,
            resolver=resolver, timestamp=_now_utc(),
            approval_id=approval_id, reason=reason,
            seats=seats, scope=scope,
            governance_variant=governance_variant, gov_trace=gov_trace,
        )
        # emit_plan_gate_pass returns the appended record on success, None on any
        # failure (it never raises), so the try/except above cannot catch a failed
        # write - the return value IS the failure signal. None means "not written"
        # and must surface as a False, not as a silent success.
        return record is not None
    except Exception:  # vnx-silent-except: evidence emission must never break the gate
        return False


def cmd_objective_add(args: argparse.Namespace) -> int:
    """Add an ad-hoc objective (track) without a ROADMAP edit.

    Thin wrapper over ``tracks_lib.create_track`` (the single-writer), so the PM
    can queue a feature directly while keeping tracks.py the only writer of
    track-authored fields. The ROADMAP seeder remains the path for
    ROADMAP-authored tracks; this is for ad-hoc PM-driven features. New tracks
    start ``queued``.

    ``--plan-scope`` is required (P1): ``architecture`` seeds ``OI-PLAN-<track>``,
    so the plan-first gate must pass before any deliverable promotes (see
    cmd_deliverable_promote); ``light`` seeds nothing. Without it nothing is
    created.
    """
    scope = getattr(args, "plan_scope", None)
    if scope not in plan_scope.PLAN_SCOPES:
        print(
            "objective add: --plan-scope is required for a new track: "
            "--plan-scope architecture (OI-PLAN-<track> is seeded, the plan-gate runs "
            "before the track is built) or --plan-scope light (no plan-gate). "
            "No track created.",
            file=sys.stderr,
        )
        return 2
    state_dir = _resolve_state_dir(args.state_dir)
    metadata_json = tracks_lib.metadata_json_with(
        None, {"lane_hint": getattr(args, "lane_hint", None), plan_scope.SCOPE_KEY: scope},
    )
    try:
        track = tracks_lib.create_track(
            state_dir,
            args.track_id,
            args.project_id,
            args.title,
            args.goal_state,
            phase="queued",
            horizon=args.horizon,
            priority=args.priority,
            metadata_json=metadata_json,
            scope_origin="horizon add",
        )
    except Exception as exc:  # duplicate id, invalid horizon/priority, etc.
        print(f"objective add failed: {exc}", file=sys.stderr)
        return 1

    tid = track.get("track_id", args.track_id) if isinstance(track, dict) else args.track_id

    # Plan-first for an architecture track: seed the synthetic OI-PLAN blocker so
    # the track is born blocked. Nothing promotes until the plan gate passes
    # (PM-SKILL). Graceful no-op on DBs that predate the plan-gate schema. A light
    # track gets no plan-gate. A failed seed leaves a stored architecture track
    # without OI-PLAN; the next door pass or set-plan-scope seeds it
    # (plan_scope._recover_in).
    plan_gated = False
    if scope == plan_scope.ARCHITECTURE:
        try:
            plan_gated = _seed_plan_blocker(state_dir, tid, args.project_id)
        except Exception as exc:  # never let gate-seeding break track creation
            print(
                f"warning: could not seed plan-first blocker for {tid}: {exc}. Without "
                f"{_plan_blocker_oi(tid)} this architecture track gets it on the next build "
                f"dispatch at the door, or now with `vnx horizon set-plan-scope {tid} "
                "architecture --reason \"...\"`.",
                file=sys.stderr,
            )

    gate_note = " — plan-gated (blocked until the plan panel passes)" if plan_gated else ""
    print(
        f"Added objective {tid} (phase=queued, horizon={args.horizon or 'unset'}, "
        f"plan_scope={scope}){gate_note}"
    )
    return 0


def cmd_objective_set_lane_hint(args: argparse.Namespace) -> int:
    """Set the lane_hint (governed|direct|unset) on an existing track.

    Descriptive only: this never changes dispatch routing — the door still
    decides the lane. It exists so a cold-start T0 can read how a track is
    MEANT to be dispatched without relying on judgment carried over from a
    prior session. Writes via tracks_lib.set_lane_hint, which merges the hint
    into the metadata stored at write time, so plan_scope is never touched.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"objective set-lane-hint: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 2

    try:
        tracks_lib.set_lane_hint(state_dir, track_id, project_id, args.lane_hint)
    except Exception as exc:
        print(f"objective set-lane-hint failed: {exc}", file=sys.stderr)
        return 1

    print(f"Set lane_hint={args.lane_hint} on {track_id}")
    return 0


def cmd_objective_set_horizon(args: argparse.Namespace) -> int:
    """Move an existing track to now|next|later; audited with old and new.

    Writes via tracks_lib.set_horizon (one IMMEDIATE transaction, one
    ``track_horizon_set`` event). Already at the requested horizon is a no-op:
    exit 0, "unchanged", no event.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"objective set-horizon: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 2

    old_horizon = track.get("horizon")
    if old_horizon == args.horizon:
        print(f"{track_id}: horizon unchanged ({args.horizon}); no event written")
        return 0

    try:
        tracks_lib.set_horizon(state_dir, track_id, project_id, args.horizon)
    except Exception as exc:
        print(f"objective set-horizon failed: {exc}", file=sys.stderr)
        return 1

    print(f"Set horizon={args.horizon} on {track_id} (was {old_horizon or 'unset'})")
    return 0


def cmd_objective_set_autonomous_promotion(args: argparse.Namespace) -> int:
    """Set the track opt-in ``autonomous_promotion_eligible`` (true|false); audited with the actor class."""
    state_dir = _resolve_state_dir(args.state_dir)
    try:
        tracks_lib.set_autonomous_promotion_eligible(
            state_dir, args.track_id, args.project_id, args.eligible == "true",
            actor="operator", actor_class=actor_class.derive(),
        )
    except tracks_lib.TrackNotFoundError:
        print(
            f"objective set-autonomous-promotion: track not found: {args.track_id!r} "
            f"(project {args.project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 2
    print(f"Set autonomous_promotion_eligible={args.eligible} on {args.track_id}")
    return 0


def cmd_objective_set_plan_scope(args: argparse.Namespace) -> int:
    """Set a track's plan_scope by hand (architecture|light), always with ``--reason``.

    The only way DOWN to light (P1): the automatic rules only move a track up.
    Writes one ``track_plan_scope_set`` event with the old value, the new value
    and the reason. Going down never closes or attests ``OI-PLAN-<track>``: that
    stays with the plan-gate or the operator. Going up seeds it, as the
    automatic rules do.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    reason = (getattr(args, "reason", None) or "").strip()
    if not reason:
        print(
            f"objective set-plan-scope: --reason is required: say why {args.track_id} "
            f"becomes {args.plan_scope}. No change made.",
            file=sys.stderr,
        )
        return 2
    try:
        change = plan_scope.set_by_hand(
            state_dir, args.track_id, args.project_id, args.plan_scope, reason=reason,
        )
    except tracks_lib.TrackNotFoundError:
        print(
            f"objective set-plan-scope: track not found: {args.track_id!r} "
            f"(project {args.project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 2
    print(change.line())
    return 0


def _plan_scope_deliverables(
    state_dir: Path, project_id: str, track_id: str, conn: Optional[sqlite3.Connection] = None,
) -> list[dict]:
    """The track's deliverables as ``plan_scope.propose`` reads them (on ``conn`` when given)."""
    recs = _fetch_deliverable_records(state_dir, project_id, track_id, include_metadata=True, conn=conn)
    return [{**(r["metadata"] if isinstance(r.get("metadata"), dict) else {}), "ref": r.get("deliverable_ref")}
            for r in recs]


def _confirm_plan_scope(
    state_dir: Path, project_id: str, printed: "plan_scope.ReviewRow", approval_id: str,
) -> dict:
    """Store the proposal of one printed row; a light one also resolves its OI-PLAN.

    The proposal is re-read and both writes happen in one transaction
    (``plan_scope.confirm_proposal``): a deliverable added after the review
    makes the row skip, never close the gate of a track that is architecture again.
    """
    reason = f"operator-decision: {approval_id}"
    result = plan_scope.confirm_proposal(
        state_dir, printed.track_id, project_id, printed.proposal, reason=reason,
        resolution_reason=_compose_plan_resolution_reason("attest", reason, approval_id),
        deliverables_in=lambda conn, t: _plan_scope_deliverables(state_dir, project_id, t, conn=conn),
    )
    if result.change is None:
        return {"track_id": printed.track_id, "outcome": "skipped", "detail": result.skipped}
    return {"track_id": printed.track_id, "outcome": "confirmed", "detail": result.change.line()}


def cmd_objective_plan_scope_review(args: argparse.Namespace) -> int:
    """``plan-scope review``: read-only; ``--confirm``/``--confirm-all`` write, only with ``--approval-id``."""
    state_dir = _resolve_state_dir(args.state_dir)
    names = [n.strip() for n in (args.confirm or "").split(",") if n.strip()]
    approval_id = (args.approval_id or "").strip()
    confirming = bool(names) or args.confirm_all
    refusal = None
    if names and args.confirm_all:
        refusal = "use --confirm or --confirm-all, not both"
    elif confirming and not approval_id:
        refusal = "--confirm and --confirm-all require --approval-id (the operator's gate token)"
    elif approval_id and not confirming:
        refusal = "--approval-id belongs to --confirm or --confirm-all"
    rows = plan_scope.review(
        state_dir, args.project_id, lambda t: _plan_scope_deliverables(state_dir, args.project_id, t))
    unknown = [n for n in names if n not in {r.track_id for r in rows}]
    if refusal is None and unknown:
        refusal = f"no open OI-PLAN for: {', '.join(unknown)}"
    if refusal:
        print(f"objective plan-scope review: {refusal}. No change made.", file=sys.stderr)
        return 2
    targets = [r for r in rows if args.confirm_all or r.track_id in names]
    results, failed = [], False
    for row in targets if confirming else []:
        try:
            results.append(_confirm_plan_scope(state_dir, args.project_id, row, approval_id))
        except Exception as exc:
            failed = True
            results.append({"track_id": row.track_id, "outcome": "failed", "detail": str(exc)})
    if args.json:
        print(json.dumps({"project_id": args.project_id, "tracks": [r.as_dict() for r in rows],
                          "confirm": results}, indent=2))
    else:
        for r in rows:
            print(f"{r.track_id}  horizon={r.horizon or '-'}  plan_scope={r.reading.scope} "
                  f"({r.reading.source})  proposal={r.proposal.scope}  reason: {r.proposal.reason}")
        for res in results:
            print(f"{res['outcome']}: {res['track_id']}: {res['detail']}")
    return 1 if failed else 0


def cmd_objective_set_goal(args: argparse.Namespace) -> int:
    """Set a track's ``goal_state``, validated against the plan-gate threshold.

    The only operator-facing repair for a too-thin goal after creation: the
    plan-first gate refuses a goal under ``goal_min_chars`` meaningful characters,
    and before this verb no command could raise it without an operator-attest
    (which books the track as done) or a forbidden direct DB write. Reads the
    threshold from the plan-gate's own source (``plan_gate_panel.load_goal_min_chars``)
    so the two never drift apart. Writes via ``tracks_lib.set_goal``, the
    single-writer; never touches ``phase`` or ``derived_status``.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    import plan_gate_panel  # noqa: PLC0415
    min_goal_chars = plan_gate_panel.load_goal_min_chars()

    try:
        track = tracks_lib.set_goal(
            state_dir, track_id, project_id, args.goal,
            min_goal_chars=min_goal_chars, actor="operator",
        )
    except tracks_lib.GoalTooThinError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except tracks_lib.TrackNotFoundError as exc:
        print(
            f"objective set-goal: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 2

    print(
        f"Set goal_state on {track_id} [{project_id}] "
        f"({len(args.goal.strip())} meaningful chars)"
    )
    return 0


def _load_valid_task_classes() -> frozenset[str]:
    """The canonical task_class vocabulary for the Horizon planning layer:
    smart_router's own closed set (01_code_generation .. 07_translation) —
    the SAME vocabulary `vnx horizon plan-gate run --task-class` already
    documents (HORIZON_PLANNING.md: ``task_class == 01_code_generation``
    marks a new feature). Not the separate FP-C execution-routing vocabulary
    in `execution_target_registry.VALID_TASK_CLASSES`
    (coding_interactive/research_structured/...) — that one classifies
    dispatch TARGETS at execution time, a different axis from the
    deliverable-planning tag this validates.

    Lazy import (matches ``_derive_panel_weight``'s convention): keeps
    ``_build_parser()`` free of engine-module imports at argparse-build time.
    """
    import smart_router  # noqa: PLC0415

    return frozenset(smart_router.TASK_CLASSES.keys())


def _validate_task_class(task_class: Optional[str]) -> None:
    """Raise ValueError with an actionable message on an unknown task_class.

    A falsy value (None or empty string) is not validated — nothing to check
    when the field is simply absent, which is the normal case pre-#1560.
    """
    if not task_class:
        return
    valid = _load_valid_task_classes()
    if task_class not in valid:
        raise ValueError(
            f"unknown task_class {task_class!r}. Must be one of the "
            f"smart-router closed set: {sorted(valid)}"
        )


def _split_dispatch_paths(raw: Optional[str]) -> list[str]:
    """``--dispatch-paths a,b`` as a list: the comma form ``plan-gate run`` takes too."""
    return [p.strip() for p in (raw or "").split(",") if p.strip()]


def _deliverable_metadata(args: argparse.Namespace) -> dict[str, Any]:
    """What a new deliverable carries: its title, the marker, and the optional fields.

    ``dispatch_paths`` is what a plan-gate run on the track reads when the run
    itself names no paths (the schema/security/irreversible case for the second seat).
    """
    meta: dict[str, Any] = {"title": args.title, "deliverable": True}
    for key in ("task_class", "routing_floor", "proposal_id"):
        if getattr(args, key, None):
            meta[key] = getattr(args, key)
    paths = _split_dispatch_paths(getattr(args, "dispatch_paths", None))
    if paths:
        meta["dispatch_paths"] = paths
    return meta


def _print_deliverable_created(
    dispatch_id: str, track_id: str, output_kind: str, output_ref: str, meta: dict[str, Any],
) -> None:
    print(f"Deliverable created: {dispatch_id}")
    print(f"  objective    : {track_id}")
    print(f"  output_kind  : {output_kind}")
    print(f"  output_ref   : {output_ref}")
    print("  state        : proposed")
    print(f"  title        : {meta['title']}")
    print(f"  task_class   : {meta.get('task_class') or '(not set)'}")
    print(f"  routing_floor: {meta.get('routing_floor') or '(not set)'}")
    if meta.get("dispatch_paths"):
        print(f"  dispatch_paths: {', '.join(meta['dispatch_paths'])}")
    print(f"  next         : vnx deliverable promote {dispatch_id}")


def _apply_deliverable_scope_rule(
    state_dir: Path, project_id: str, track_id: str, *,
    task_class: Optional[str], verb: str = "add", done: str = "created",
    stream: Optional[TextIO] = None,
) -> bool:
    """A deliverable with task_class 03_refactoring makes a light track architecture
    (P6; the deliverable count no longer counts); one line says so.

    The deliverable row is already committed when this runs, so a rule that
    cannot be applied is printed as a warning naming ``vnx horizon
    set-plan-scope`` as the way out — it is NOT a failed add. The bool return is
    informational only (True when the rule was applied or none was due);
    ``cmd_deliverable_add`` always returns 0 after this, because the store does
    hold the deliverable. ``retarget`` runs it on its target (``stream``: off a JSON stdout).
    """
    rule = plan_scope.deliverable_task_class_rule(task_class)
    if rule is None:
        return True
    try:
        change = plan_scope.raise_to_architecture(
            state_dir, track_id, project_id, rule=f"deliverable {verb}: {rule}",
        )
    except Exception as exc:  # the deliverable is already committed: say what is missing
        print(
            f"deliverable {verb}: the deliverable was {done}, but the plan-scope rule "
            f"({rule}) could not be applied to {track_id}: {exc}. Set it by hand with "
            f"`vnx horizon set-plan-scope {track_id} architecture --reason \"...\"`.",
            file=sys.stderr,
        )
        return False
    if change is not None:
        print(change.line(), file=stream)
    return True


def _existing_proposal_deliverable(conn, dispatch_id, project_id, track_id, output_kind, metadata) -> bool:
    """Internal proposal retries match the exact tenant/id and original specification under the DB lock."""
    if "proposal_id" not in metadata:
        return False
    row = conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
                       (dispatch_id, project_id)).fetchone()
    if row is None:
        return False
    stored = json.loads(row["metadata_json"])
    if (not isinstance(stored, dict) or row["track"] != track_id or row["output_kind"] != output_kind
            or any(stored.get(k) != v for k, v in metadata.items())):
        raise ValueError(f"{dispatch_id}: proposal deliverable conflict")
    return True


def cmd_deliverable_add(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.objective
    output_kind = args.output_kind
    task_class = getattr(args, "task_class", None)

    try:
        _validate_task_class(task_class)
    except ValueError as exc:
        print(f"deliverable add: {exc}. No change made.", file=sys.stderr)
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"Objective not found: {track_id!r} (project {project_id!r}). "
            "Create it with `vnx objective add` or seed from ROADMAP first.",
            file=sys.stderr,
        )
        return 1

    dispatch_id = getattr(args, "dispatch_id", None) or f"dlv-{uuid.uuid4().hex[:12]}"
    output_ref = f"{output_kind}:{dispatch_id}"
    metadata_dict = _deliverable_metadata(args)
    metadata = json.dumps(metadata_dict)
    now = _now_utc()

    conn = _db_conn(state_dir)
    try:
        # The insert and every dependency edge share one write lock: a refused edge rolls back the deliverable.
        conn.execute("BEGIN IMMEDIATE")
        if _existing_proposal_deliverable(conn, dispatch_id, project_id, track_id, output_kind, metadata_dict):
            return 0
        has_oaa = _has_col(conn, "dispatches", "operator_approved_at")
        has_ok = _has_col(conn, "dispatches", "output_kind")
        has_or = _has_col(conn, "dispatches", "output_ref")

        cols = ["dispatch_id", "project_id", "state", "track", "metadata_json", "created_at", "updated_at"]
        vals: list[Any] = [dispatch_id, project_id, "proposed", track_id, metadata, now, now]

        if has_ok:
            cols.append("output_kind")
            vals.append(output_kind)
        if has_or:
            cols.append("output_ref")
            vals.append(output_ref)
        if has_oaa:
            cols.append("operator_approved_at")
            vals.append(None)

        placeholders = ", ".join("?" * len(vals))
        col_list = ", ".join(cols)
        conn.execute(f"INSERT INTO dispatches ({col_list}) VALUES ({placeholders})", vals)

        _append_coordination_event(
            conn,
            event_type="deliverable_created",
            dispatch_id=dispatch_id,
            from_state=None,
            to_state="proposed",
            reason=f"deliverable add: {args.title!r}",
            project_id=project_id,
            **_derived_actor("operator", metadata=delivery_identity_fields(dispatch_id, project_id)),
        )
        for on_id in _split_dispatch_paths(getattr(args, "depends_on", None)):
            dlv_deps.depend(conn, project_id, dispatch_id, on_id, kind="hard",
                            created_by=actor_class.derive(), now=now)
        conn.commit()
    except dlv_deps.DependencyRefused as exc:
        conn.rollback()
        print(f"deliverable add: {exc}. No change made.", file=sys.stderr)
        return 2
    finally:
        conn.close()

    _print_deliverable_created(dispatch_id, track_id, output_kind, output_ref, metadata_dict)
    # The deliverable is committed, so the add succeeded whatever the scope rule
    # did: a scope-raise that could not run is a warning (the way out is named),
    # never a non-zero exit that misstates the store. No caller relies on a
    # distinct code here, so the add returns 0.
    _apply_deliverable_scope_rule(state_dir, project_id, track_id,
                                  task_class=metadata_dict.get("task_class"))
    return 0


def _dependency_change(args: argparse.Namespace, verb: str, change: Callable[..., str]) -> int:
    """Run one ``depend``/``undepend`` under ``BEGIN IMMEDIATE``; a refusal prints the DAO's reason, exit 2."""
    project_id = (args.project_id or "").strip()
    conn = _db_conn(_resolve_state_dir(args.state_dir))
    try:
        conn.execute("BEGIN IMMEDIATE")  # the DAO's checks and its write under one lock
        line = change(conn, project_id, actor_class.derive(), _now_utc())
        conn.commit()
    except dlv_deps.DependencyRefused as exc:
        conn.rollback()
        print(f"deliverable {verb}: {exc}. No change made.", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(line)
    return 0


def cmd_deliverable_depend(args: argparse.Namespace) -> int:
    """``deliverable depend <dlv> --on <dlv> [--kind soft]`` (ADR-096 §1): an unknown id or a cycle is refused."""
    def change(conn: sqlite3.Connection, pid: str, actor: str, now: str) -> str:
        outcome = dlv_deps.depend(conn, pid, args.dispatch_id, args.on, kind=args.kind, created_by=actor, now=now)
        return f"{outcome}: {args.dispatch_id} depends on {args.on} ({args.kind})"
    return _dependency_change(args, "depend", change)


def cmd_deliverable_undepend(args: argparse.Namespace) -> int:
    """``deliverable undepend <dlv> --on <dlv> --reason "..."`` (ADR-096 §2): the row stays, marked removed."""
    def change(conn: sqlite3.Connection, pid: str, actor: str, now: str) -> str:
        dlv_deps.undepend(conn, pid, args.dispatch_id, args.on, reason=args.reason, removed_by=actor, now=now)
        return f"removed: {args.dispatch_id} no longer depends on {args.on} (reason: {args.reason.strip()})"
    return _dependency_change(args, "undepend", change)


def cmd_deliverable_deps(args: argparse.Namespace) -> int:
    """``deliverable deps <dlv> [--json]``: active and removed dependencies, both directions."""
    project_id = (args.project_id or "").strip()
    conn = _db_conn(_resolve_state_dir(args.state_dir))
    try:
        if not project_id:
            raise dlv_deps.DependencyRefused("--project-id is required (ADR-007)")
        deps = dlv_deps.dependencies(conn, project_id, args.dispatch_id)
    except dlv_deps.DependencyRefused as exc:
        print(f"deliverable deps: {exc}.", file=sys.stderr)
        return 2
    finally:
        conn.close()
    if args.json:
        print(json.dumps(deps, indent=2))
        return 0
    print(f"{deps['deliverable']} (project {deps['project_id']})")
    for title, rows, other in (("depends on", deps["depends_on"], "depends_on_id"),
                               ("depended on by", deps["depended_on_by"], "deliverable_id")):
        print(f"  {title}:" + ("" if rows else " none"))
        for r in rows:
            state = "active" if r["active"] else f"removed {r['removed_at']} ({r['removed_reason']})"
            print(f"    {r[other]:<18} {r['kind']:<5} {state}")
    return 0


def cmd_deliverable_fireable(args: argparse.Namespace) -> int:
    """``deliverable fireable [--horizon now|next|later] [--json]`` (ADR-096 §18, B5): what a T0 can fire together now.

    Read-only. Lists the ``ready`` deliverables whose hard predecessors are all satisfied and that
    overlap no live work or open PR, then greedily picks a mutually overlap-free set by track
    priority and then age. Every drop carries its reason. All tracks of the project by default;
    ``--horizon`` narrows to one band. Exit 0 also when the list is empty.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = (args.project_id or "").strip()
    if not project_id:
        print("deliverable fireable: --project-id is required (ADR-007)", file=sys.stderr)
        return 2
    repo_root = Path(getattr(args, "repo_root", "") or getattr(args, "project_dir", "") or ".").resolve()
    try:
        selection = dlv_fireable.select(
            state_dir=state_dir, project_id=project_id, repo_root=repo_root,
            sources=dlv_fireable.default_sources(state_dir, project_id, repo_root),
            horizon=args.horizon,
        )
    except sqlite3.Error as exc:
        print(f"deliverable fireable: the store cannot be read: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({
            "fireable": [{"deliverable_id": e.deliverable_id, "track": e.track, "reason": e.reason}
                         for e in selection.fireable],
            "dropped": [{"deliverable_id": e.deliverable_id, "track": e.track, "reason": e.reason}
                        for e in selection.dropped],
        }, indent=2))
        return 0
    print(f"\nVNX deliverable fireable — project '{project_id}' — "
          f"{'horizon ' + args.horizon if args.horizon else 'all tracks'}\n")
    for title, rows in (("fireable", selection.fireable), ("dropped", selection.dropped)):
        print(f"  {title}:" + ("" if rows else " none"))
        for e in rows:
            print(f"    {e.deliverable_id:<28} {e.track or '-':<20} {e.reason or '-'}")
    print()
    return 0


def _fetch_deliverable_records(state_dir, project_id: str, objective: Optional[str] = None, *,
                               include_metadata: bool = False, include_withdrawn: bool = False,
                               conn: Optional[sqlite3.Connection] = None) -> list[dict]:
    """The single read path over the deliverable plane — the view rollup when
    migration 0027 has been applied, the raw-dispatches fallback otherwise.

    ``cmd_deliverable_list`` (``vnx deliverable list``) and the plan-gate's
    goal+deliverables plan source (``resolve_plan_source`` via
    ``run_plan_gate_for_track``) both call this instead of each carrying their
    own query — one read path, so the two can never see a different shape of
    "what deliverables does this track have" for the same DB.

    ``include_metadata=False`` (the ``vnx deliverable list`` default) returns
    exactly the fields that command already rendered before this function was
    extracted — no behavior change. ``include_metadata=True`` additionally
    parses each deliverable's ``metadata_json`` into ``title`` (always) and
    ``metadata`` (the full parsed dict, so a caller can read fields like
    ``task_class``/``routing_floor`` that are not modeled as their own view
    columns yet). A ``withdrawn`` deliverable is no open or planned work (ADR-049):
    it is left out unless ``include_withdrawn``.

    ``conn`` reads on the caller's connection (a row-factory ``sqlite3.Row``
    connection to the same store), so a caller inside a write transaction sees
    the deliverables as that transaction does; the caller keeps ownership and
    this function does not close it.
    """
    if conn is not None:
        return _deliverable_records_on(conn, project_id, objective, include_metadata, include_withdrawn)
    conn = _db_conn(state_dir)
    try:
        return _deliverable_records_on(conn, project_id, objective, include_metadata, include_withdrawn)
    finally:
        conn.close()


def _deliverable_records_on(conn, project_id: str, objective: Optional[str],
                            include_metadata: bool, include_withdrawn: bool) -> list[dict]:
    """Pick the view rollup or the raw-dispatches fallback on ``conn``."""
    has_view = any(
        row[0] == "deliverables"
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='view'")
    )
    if has_view:
        return _deliverable_records_from_view(conn, project_id, objective, include_metadata, include_withdrawn)
    return _deliverable_records_from_dispatches(conn, project_id, objective, include_metadata)


def _deliverable_records_from_view(conn, project_id: str, objective: Optional[str],
                                   include_metadata: bool, include_withdrawn: bool) -> list[dict]:
    base_cols = (
        "deliverable_ref, output_kind, track, dispatch_count, "
        "derived_status, last_activity"
    )
    meta_col = (
        ", (SELECT d2.metadata_json FROM dispatches d2 "
        "WHERE d2.project_id = deliverables.project_id "
        "AND d2.output_ref = deliverables.deliverable_ref "
        "ORDER BY d2.updated_at DESC LIMIT 1) AS metadata_json"
        if include_metadata else ""
    )
    if objective:
        rows = conn.execute(
            f"""
            SELECT {base_cols}{meta_col}
            FROM deliverables
            WHERE project_id = ? AND track = ?
            ORDER BY last_activity DESC
            """,
            (project_id, objective),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT {base_cols}{meta_col}
            FROM deliverables
            WHERE project_id = ?
            ORDER BY track, last_activity DESC
            """,
            (project_id,),
        ).fetchall()
    records = [dict(r) for r in rows if include_withdrawn or r["derived_status"] != WITHDRAWN_STATE]
    if include_metadata:
        for r in records:
            meta = json.loads(r.pop("metadata_json", None) or "{}")
            r["title"] = meta.get("title", "")
            r["metadata"] = meta
    return records


def _deliverable_records_from_dispatches(conn, project_id: str, objective: Optional[str],
                                         include_metadata: bool) -> list[dict]:
    # Fallback: read raw dispatches when view hasn't been applied yet
    filter_clause = "AND track = ?" if objective else ""
    params: list[Any] = [project_id]
    if objective:
        params.append(objective)
    raw = conn.execute(
        f"""
        SELECT dispatch_id, state, track, output_kind, output_ref, metadata_json, updated_at
        FROM dispatches
        WHERE project_id = ? AND state IN ('proposed', 'ready') {filter_clause}
        ORDER BY track, updated_at DESC
        """,
        params,
    ).fetchall()
    records = []
    for r in raw:
        meta = json.loads(r["metadata_json"] or "{}")
        # OI-1615: state IN ('proposed', 'ready') alone is NOT unique
        # to deliverables — it is the door's ordinary rest state for
        # ANY accepted dispatch (dispatch_cli.py's
        # _persist_dispatch_row). Without this check this fallback
        # lists every plain door dispatch as a "deliverable" the
        # moment a store hits it (a store predating migration 0027,
        # where the `deliverables` VIEW that normally shields this
        # path via `output_ref IS NOT NULL` does not exist yet).
        # Same discriminator as #1747/OI-1609's
        # the human-gate queue fix (build_t0_state, since removed by D8): only a
        # dispatch cmd_deliverable_add actually created carries
        # metadata_json.deliverable == true.
        if not (isinstance(meta, dict) and meta.get("deliverable") is True):
            continue
        rec = {
            "deliverable_ref": r["output_ref"] or r["dispatch_id"],
            "output_kind": r["output_kind"] or "-",
            "track": r["track"] or "-",
            "dispatch_count": 1,
            "derived_status": r["state"],
            "last_activity": r["updated_at"],
            "title": meta.get("title", ""),
        }
        if include_metadata:
            rec["metadata"] = meta
        records.append(rec)
    return records


def cmd_deliverable_list(args: argparse.Namespace) -> int:
    """List deliverables, one section per track.

    Fetches WITH metadata (``include_metadata=True``) and surfaces
    ``task_class``/``routing_floor`` explicitly — the same two fields the
    plan-gate reads via ``_format_deliverable_for_plan`` (rubric axes 3/5) —
    so an operator can see, before the gate ever runs, exactly what the
    panelists will see: a real value, or an explicit "not set" rather than
    the field silently disappearing from the listing.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    records = _fetch_deliverable_records(
        state_dir, project_id, args.objective, include_metadata=True, include_withdrawn=True,
    )
    hidden = 0 if args.all else sum(r.get("derived_status") == WITHDRAWN_STATE for r in records)
    records = [r for r in records if args.all or r.get("derived_status") != WITHDRAWN_STATE]
    for r in records:
        meta = r.get("metadata") or {}
        r["task_class"] = meta.get("task_class")
        r["routing_floor"] = meta.get("routing_floor")

    if args.json:
        grants: dict[str, Any] = {}  # one grant lookup per track per call
        for r in records:
            if r.get("derived_status") == "proposed":
                r["promote_grant"] = _promote_grant_view(
                    state_dir, project_id, r.get("track"), r.get("output_kind"), grants,
                )
        print(json.dumps(records, indent=2, default=str))
        return 0

    if not records:
        print(f"No deliverables for project '{project_id}'.")
        if args.objective:
            print(f"Add one: vnx deliverable add --objective {args.objective} --output-kind post --title '...'")
        return 0

    print(f"\nVNX deliverables — project '{project_id}'\n")
    cur_track = None
    for r in records:
        track = r.get("track") or "-"
        if track != cur_track:
            print(f"  [{track}]")
            cur_track = track
        ref = r.get("deliverable_ref") or "-"
        status = r.get("derived_status") or "-"
        kind = r.get("output_kind") or "-"
        count = r.get("dispatch_count", 1)
        meta = r.get("metadata") or {}
        # The text view rendered only the synthetic <kind>:dlv-<hex> ref, never
        # the title `_fetch_deliverable_records` already parses from
        # metadata_json (and `--json` already emits) — an operator scanning
        # this list had no way to tell what any row was without switching to
        # --json. Same "(missing...)" fallback text as
        # _format_deliverable_for_plan's title handling, for consistency.
        title = r.get("title") or "(missing — not set on this deliverable)"
        print(f"    {ref:<36} {kind:<6} {status:<12} ({count} dispatch(es))")
        print(f"        {title}")
        print(f"        {_format_deliverable_field(meta, 'task_class')}")
        print(f"        {_format_deliverable_field(meta, 'routing_floor')}")
    if hidden:
        print(f"\n  ({hidden} withdrawn hidden — --all to show)")
    print()
    return 0


def _queue_root_dispatch_id(
    conn: sqlite3.Connection, project_id: str, deliverable_ref: str,
) -> str:
    """The dispatch_id a deliverables-view row is keyed by.

    ``deliverable_ref`` is ``output_ref`` as ``cmd_deliverable_add`` writes it
    (``pr:dlv-<hex>``); the root dispatch row is the one that carries it. A
    follow-up round (``<dlv>-r2``) has ``output_ref`` NULL, so the round match
    is built from this root id, never from the view ref.
    """
    row = conn.execute(
        "SELECT dispatch_id FROM dispatches WHERE project_id = ? AND output_ref = ? "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
        (project_id, deliverable_ref),
    ).fetchone()
    if row is not None:
        return row["dispatch_id"]
    return str(deliverable_ref).split(":", 1)[-1]


def _queue_pr_number(
    conn: sqlite3.Connection, project_id: str, root_id: str,
) -> Optional[int]:
    """The delivering PR of a deliverable root or any of its ``-r<n>`` rounds.

    The PR lives on ``dispatches.pr_ref`` (``vnx deliverable close --evidence``
    writes it there); a round can carry it too but its ``output_ref`` is NULL,
    so the match is the root id plus its ``<id>-rK`` prefix for a positive
    integer ``K`` — ``schema_manifest.is_round_of`` decides that shape, so a row
    like ``<id>-r0`` or ``<id>-rX`` is not read as a round. The most recent
    non-empty ``pr_ref`` wins. A present-but-unparseable ``pr_ref`` raises
    ``ValueError`` instead of reading as "no PR" (fail-closed on evidence).
    """
    escaped = root_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        """
        SELECT dispatch_id, pr_ref FROM dispatches
        WHERE project_id = ? AND pr_ref IS NOT NULL AND pr_ref != ''
          AND (dispatch_id = ? OR dispatch_id LIKE ? ESCAPE '\\')
        ORDER BY updated_at DESC, id DESC
        """,
        (project_id, root_id, escaped + schema_manifest.ROUND_SEPARATOR + "%"),
    ).fetchall()
    row = next((r for r in rows
                if r["dispatch_id"] == root_id
                or schema_manifest.is_round_of(root_id, r["dispatch_id"])), None)
    if row is None:
        return None
    normalized = _normalize_pr_ref(str(row["pr_ref"]).split(",", 1)[0].strip())
    if normalized is None:
        raise ValueError(
            f"unparseable pr_ref {row['pr_ref']!r} on dispatch {row['dispatch_id']!r}"
        )
    return int(normalized.lstrip("#"))


def _queue_depends_on(state_dir: Path, project_id: str, track_id: str) -> list[dict[str, str]]:
    """A row's dependencies: its track's edges (no per-deliverable dependency exists)."""
    return [
        {"track": edge["to_track_id"], "kind": edge["kind"]}
        for edge in _dependency_edges_for(state_dir, track_id, project_id)
    ]


def _queue_title(title: str, width: int = _QUEUE_TITLE_WIDTH) -> str:
    """The fixed-width title column; ``--json`` keeps the untruncated title."""
    text = (title or "").strip() or _QUEUE_MISSING_TITLE
    if len(text) <= width:
        return text
    return text[: width - 1].rstrip() + "…"


def _queue_ordered_tracks(
    state_dir: Path, project_id: str, objective: Optional[str],
) -> list[dict[str, Any]]:
    """Tracks in ``objective list`` order: horizon band, stable within a band."""
    tracks = tracks_lib.list_tracks(state_dir, project_id)
    if objective:
        tracks = [t for t in tracks if t["track_id"] == objective]
    tracks.sort(
        key=lambda t: _HORIZON_ORDER.index(t["horizon"])
        if t.get("horizon") in _HORIZON_ORDER else len(_HORIZON_ORDER)
    )
    return tracks


def _print_queue_text(
    rows: list[dict[str, Any]], project_id: str, tracks: list[dict[str, Any]],
) -> None:
    """The grouped text form: one section per track, one line per deliverable."""
    print(f"\nVNX queue — project '{project_id}'\n")
    by_track: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_track.setdefault(row["track"], []).append(row)
    ordered = [t["track_id"] for t in tracks]
    for track_id in ordered + sorted(set(by_track) - set(ordered)):
        track_rows = by_track.get(track_id) or []
        if not track_rows:
            continue
        print(f"  [{track_id}]")
        for row in track_rows:
            deps = ", ".join(
                f"{d['track']}({d['kind']})" for d in row["depends_on"]
            ) or "-"
            pr = f"#{row['pr']}" if row["pr"] is not None else "-"
            print(
                f"    {row['deliverable']:<18} {row['state']:<12} {pr:<7} "
                f"{deps:<28}  {_queue_title(row['title'])}"
            )
        print()


def cmd_objective_queue(args: argparse.Namespace) -> int:
    """``vnx horizon queue``: what is queued, per deliverable, from the DB.

    Read-only. Uses the same ``_fetch_deliverable_records`` read path as
    ``deliverable list``, plus ``dispatches.pr_ref`` for the delivering PR and
    the track's ``track_dependencies`` edges. One row per deliverable, grouped
    by track in ``objective list`` order (horizon band, then the list's
    priority order). Without ``--all`` a done/closed/cancelled/withdrawn row is hidden.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    records = _fetch_deliverable_records(
        state_dir, project_id, args.objective, include_metadata=True, include_withdrawn=args.all,
    )
    if not args.all:
        records = [
            r for r in records
            if r.get("derived_status") not in _QUEUE_HIDDEN_STATES
        ]

    conn = _db_conn(state_dir)
    try:
        rows: list[dict[str, Any]] = []
        deps_by_track: dict[str, list[dict[str, str]]] = {}
        for record in records:
            root_id = _queue_root_dispatch_id(conn, project_id, record["deliverable_ref"])
            track_id = record.get("track") or "-"
            if track_id not in deps_by_track:
                deps_by_track[track_id] = _queue_depends_on(state_dir, project_id, track_id)
            rows.append({
                "track": track_id,
                "deliverable": root_id,
                "state": record.get("derived_status") or "-",
                "pr": _queue_pr_number(conn, project_id, root_id),
                "depends_on": deps_by_track[track_id],
                "title": record.get("title") or "",
            })
    except ValueError as exc:
        print(f"vnx horizon queue: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()

    if not rows:
        print(f"No deliverables queued for project '{project_id}'.")
        return 0

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    _print_queue_text(
        rows, project_id, _queue_ordered_tracks(state_dir, project_id, args.objective),
    )
    return 0


def _track_blocks_promotion(
    state_dir: Path, project_id: str, dispatch_id: str, track_id: str,
) -> bool:
    """True when a deliverable's track still blocks its promotion (PM plan-first lock).

    Two signals, either of which refuses: derived_status (the reconciler's
    projection — the promote-lock's usual read) and the open-items store itself,
    the source of truth. P1e (OI-2178): the projection can lag after a failed
    reconcile, so an open OI-PLAN-<track> must refuse promotion even when
    derived_status reads stale. Prints the refusal and returns True; False when
    nothing blocks.
    """
    trk = tracks_lib.get_track(state_dir, track_id, project_id)
    stale_projection = (
        trk and (trk.get("derived_status") if isinstance(trk, dict) else None) == "blocked"
    )
    plan_open = (
        plan_gate_enforcement.plan_gate_state(
            state_dir / tracks_lib.DB_FILENAME, track_id, project_id
        )
        == plan_gate_enforcement.UNRESOLVED
    )
    if not (stale_projection or plan_open):
        return False
    print(
        f"Cannot promote {dispatch_id!r}: track {track_id!r} is blocked "
        "(plan-first gate not passed, or a hard dependency is open). "
        "Close the blocking open-items first, then re-run promote.",
        file=sys.stderr,
    )
    return True


def _promotion_refusal(
    state_dir: Path, project_id: str, row: Any, track_id: Optional[str],
) -> tuple[Optional[str], dict]:
    """``(refusal, extra_metadata)`` for a promote by this actor (ADR-056, "Wie mag promoveren").

    The operator promotes as before. Any other class is refused unless the rule of
    ``VNX_T0_PROMOTION_MANDATE`` lets the T0 through (``_mandate_refusal``); then the
    mandate and the grant travel in the event metadata. Learning and dreaming
    outcomes are never promoted by an agent. Anything unreadable refuses.
    """
    cls = actor_class.derive()
    if cls == actor_class.OPERATOR:
        return None, {}
    kind = row["output_kind"] if "output_kind" in row.keys() else None
    if kind in tracks_lib.OPERATOR_ONLY_OUTPUT_KINDS:
        return f"output_kind {kind!r} is never promoted by an agent (actor class {cls!r})", {}
    mandate, why = _promotion_mandate(state_dir, project_id)
    if mandate is None:
        return f"actor class {cls!r} may not promote: {why}; the operator promotes", {}
    refusal, grant = _mandate_refusal(state_dir, project_id, track_id, cls, mandate, {})
    return (refusal, {}) if refusal else (None, {
        "mandate": mandate, "grant": {"track_id": track_id, "project_id": project_id, "state": grant.value}})


_MANDATE_KEY = "VNX_T0_PROMOTION_MANDATE"
_MANDATE_VALUES = ("off", "signed", "plan_gate_cleared")


def _promotion_mandate(state_dir: Path, project_id: str) -> tuple[Optional[str], str]:
    """``(mandate, "")`` from the approved project_config row, else ``off``; ``(None, why)`` fails closed.

    No env, override or global layer: the process sets those, so a T0 could grant itself the mandate.
    """
    try:
        import config_registry
        import config_store_db
        value, source = config_registry.resolve_with_source(
            _MANDATE_KEY, project_id,
            config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True),
            strict_resolver=True, layers=("project_config", "default"),
        )
    except Exception as exc:  # vnx-silent-except: an unreadable mandate refuses the promote; the reason is returned
        return None, f"{_MANDATE_KEY} is unreadable ({type(exc).__name__}: {exc})"
    if source.endswith("_error") or value not in _MANDATE_VALUES:
        return None, f"{_MANDATE_KEY} reads {value!r} from {source}, not one of {', '.join(_MANDATE_VALUES)}"
    return value, ""


@dataclass(frozen=True)
class _LightTrackGrant:
    """Stands in for a plan-gate grant when the light-track rule allowed the promote (OI-3202)."""
    value: str = "light_track_no_plan_blocker"


_LIGHT_TRACK_GRANT = _LightTrackGrant()


def _track_row_exists(db_path: Path, project_id: str, track_id: str) -> bool:
    """True when a ``tracks`` row exists for exactly ``(track_id, project_id)``. Read-only; raises on a read failure."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    try:
        return conn.execute(
            "SELECT 1 FROM tracks WHERE track_id=? AND project_id=? LIMIT 1", (track_id, project_id),
        ).fetchone() is not None
    finally:
        conn.close()


def _light_track_without_plan_blocker(state_dir: Path, project_id: str, track_id: str, grant: Any) -> bool:
    """True only on positive evidence: no grant exists, the track exists in the exact project, the plan
    scope reads light and no OI-PLAN row exists. A missing or other-project track stays refused.

    A signature_invalid grant, an unreadable scope, an open, resolved or unreadable plan gate and any read
    failure all return False, so the promote stays refused.
    """
    if grant != plan_gate_enforcement.PromotionGrant.ABSENT:
        return False
    pge = plan_gate_enforcement
    db_path = state_dir / tracks_lib.DB_FILENAME
    try:
        if not _track_row_exists(db_path, project_id, track_id):
            return False
        facts = pge.track_plan_facts(db_path, track_id, project_id)
    except Exception:  # vnx-silent-except: an unreadable plan fact keeps the promote refused; the caller returns the grant refusal
        return False
    return facts.scope == "light" and not facts.scope_unreadable and facts.blocker == pge.BLOCKER_NONE


def _mandate_refusal(
    state_dir: Path, project_id: str, track_id: Optional[str], cls: str, mandate: str,
    grants: dict[str, Any],
) -> tuple[Optional[str], Any]:
    """``(refusal, grant)`` for a non-operator promote; ``refusal`` is None when allowed. Only the T0 class.

    off: opt-in AND VERIFIED. signed: VERIFIED. plan_gate_cleared: VERIFIED or PRESENT_UNSIGNED
    (exact project) AND no open OI-PLAN-<track> blocker. ``grants`` caches the grant per track.
    """
    pge = plan_gate_enforcement
    if mandate == "off" and (not track_id or not tracks_lib.track_autonomous_promotion_eligible(
            state_dir, track_id, project_id)):
        return (f"actor class {cls!r} may not promote: {_MANDATE_KEY}=off and track {track_id!r} has no "
                "autonomous_promotion_eligible opt-in; the operator promotes", None)
    if not track_id or track_id == "-":
        return f"actor class {cls!r} may not promote: the deliverable has no track; the operator promotes", None
    if cls != actor_class.T0:
        return (f"actor class {cls!r} may not promote under {_MANDATE_KEY}={mandate}, "
                "only the operator or the T0", None)
    if track_id not in grants:
        grants[track_id] = _promotion_grant(project_id, track_id)
    grant = grants[track_id]
    accepted = (pge.PromotionGrant.VERIFIED,) + (
        (pge.PromotionGrant.PRESENT_UNSIGNED,) if mandate == "plan_gate_cleared" else ())
    if grant not in accepted and mandate == "plan_gate_cleared" and _light_track_without_plan_blocker(
            state_dir, project_id, track_id, grant):
        return None, _LIGHT_TRACK_GRANT
    if grant not in accepted:
        return (f"plan-gate grant for track {track_id!r} is {grant.value}, not "
                f"{' or '.join(g.value for g in accepted)} "
                f"({_MANDATE_KEY}={mandate})", grant)
    if mandate == "plan_gate_cleared":
        try:
            state = pge.plan_gate_state(state_dir / tracks_lib.DB_FILENAME, track_id, project_id)
        except Exception as exc:  # vnx-silent-except: an unreadable plan-gate state refuses; the reason is returned
            state = f"unreadable ({type(exc).__name__})"
        if state != pge.PASSED:
            return (f"plan gate of track {track_id!r} is {state}, not cleared "
                    f"({_MANDATE_KEY}=plan_gate_cleared)", grant)
    return None, grant


def _promote_grant_view(
    state_dir: Path, project_id: str, track_id: Optional[str], kind: Optional[str],
    grants: dict[str, Any],
) -> dict[str, Any]:
    """Read-only view of who may promote a proposed row: the conditions ``_promotion_refusal`` applies to a T0.

    ``t0_can_promote`` is true only for a kind outside ``OPERATOR_ONLY_OUTPUT_KINDS``
    that the project's promote mandate lets the T0 promote. ``grants`` caches the grant per track.
    A row without a track (or the ``-`` placeholder) is never opted in.
    """
    if not track_id or track_id == "-":
        return {"track_opt_in": False, "grant": "absent", "t0_can_promote": False}
    opt_in = bool(tracks_lib.track_autonomous_promotion_eligible(state_dir, track_id, project_id))
    if track_id not in grants:
        grants[track_id] = _promotion_grant(project_id, track_id)
    mandate, _why = _promotion_mandate(state_dir, project_id)
    refusal = mandate is None or _mandate_refusal(
        state_dir, project_id, track_id, actor_class.T0, mandate, grants)[0] is not None
    return {
        "track_opt_in": opt_in,
        "grant": grants[track_id].value,
        "t0_can_promote": bool(kind not in tracks_lib.OPERATOR_ONLY_OUTPUT_KINDS and not refusal),
    }


def _sign_refusal(signers: Optional[Path], identity: str) -> Optional[str]:
    """Why ``plan-gate sign`` must not write, checked before any append; ``None`` when it may sign."""
    if signers is None:
        return "no allowed_signers file found (.vnx-attest/allowed_signers or .vnx/allowed_signers)"
    try:
        lines = Path(signers).read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return f"allowed_signers file {signers} is unreadable: {exc}"
    principals = {p for ln in lines if ln.split() and not ln.lstrip().startswith("#") for p in ln.split()[0].split(",")}
    return None if identity in principals else f"identity {identity!r} is not in allowed_signers file {signers}"


def cmd_plan_gate_sign(args: argparse.Namespace) -> int:
    """`plan-gate sign`: the operator (never a T0) signs a copy of the latest pass of a track (OI-2849, ADR-056).

    Exit 2: not the operator; 3: no pass; 4: no trust anchor, identity not in it, or not verified.
    """
    import delegation_mandate  # lazy, like _promotion_grant
    import plan_gate_evidence  # lazy, like _emit_plan_gate_pass_record
    from ndjson_hash_chain import compute_entry_hash  # the chain hash walk_chain gives an entry
    cls = actor_class.derive()
    if cls != actor_class.OPERATOR:
        print(f"plan-gate sign: actor class {cls!r} may not sign, only the operator. Nothing written.", file=sys.stderr)
        return 2
    track_id, project_id = args.track_id, args.project_id  # root: vnx_cli's --repo-root (from --project-dir) first
    repo_root = Path(getattr(args, "repo_root", "") or os.environ.get("VNX_PROJECT_ROOT", os.getcwd()))
    _state, record = plan_gate_evidence.verify_plan_gate_pass(repo_root, track_id, project_id)
    if record is None:
        print(f"plan-gate sign: no plan_gate_pass for {track_id!r} ({project_id!r}). Nothing written.", file=sys.stderr)
        return 3
    signers = delegation_mandate.resolve_allowed_signers_for_runtime(repo_root)
    reason = _sign_refusal(signers, args.identity)
    if reason is None:
        skip = {"type", "prev_hash", "signature", "signer_identity", "track_id", "project_id", "resolver", "resolved_at"}
        fields = {k: v for k, v in record.items() if k not in skip}
        fields.update(signed_by_operator_at=_now_utc(), signs_record_hash=compute_entry_hash(record))
        try:
            if plan_gate_evidence.emit_plan_gate_pass(
                repo_root=repo_root, track_id=track_id, project_id=project_id,
                resolver=str(record.get("resolver") or ""), timestamp=str(record.get("resolved_at") or ""),
                signer_identity=args.identity, key_path=args.key, extra_fields=fields, verify_with=signers,
                expect_latest_hash=fields["signs_record_hash"],
            ) is None:
                reason = f"signing with {args.key} failed or does not verify against {signers}"
        except plan_gate_evidence.LatestPassChanged:
            reason = "the latest plan-gate pass changed while signing; nothing written, sign again"
    grant = plan_gate_enforcement.verify_promotion_grant(track_id, project_id, repo_root, signers)
    print(f"plan-gate sign: {track_id} (project {project_id!r}) grant {grant.value}")
    reason = reason or (None if grant == plan_gate_enforcement.PromotionGrant.VERIFIED else f"grant reads {grant.value}")
    if reason is not None:
        print(f"plan-gate sign: not verified: {reason}", file=sys.stderr)
        return 4
    return 0


def _promotion_grant(project_id: str, track_id: str) -> "plan_gate_enforcement.PromotionGrant":
    """The grant state of a track; a failing verifier or missing trust anchor is never VERIFIED."""
    absent = plan_gate_enforcement.PromotionGrant.ABSENT
    try:
        import delegation_mandate  # noqa: PLC0415
        repo_root = Path(os.environ.get("VNX_PROJECT_ROOT", os.getcwd()))
        signers = delegation_mandate.resolve_allowed_signers_for_runtime(repo_root)
        return plan_gate_enforcement.verify_promotion_grant(track_id, project_id, repo_root, signers)
    except Exception as exc:  # vnx-silent-except: a failing verifier refuses the promote (ABSENT), reason printed by the caller
        logging.getLogger(__name__).warning("promotion grant lookup failed: %s: %s", type(exc).__name__, exc)
        return absent


def cmd_deliverable_promote(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    dispatch_id = args.dispatch_id

    conn = _db_conn(state_dir)
    try:
        row = conn.execute(
            "SELECT * FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
            (dispatch_id, project_id),
        ).fetchone()

        if row is None:
            print(
                f"Dispatch not found: {dispatch_id!r} (project {project_id!r})",
                file=sys.stderr,
            )
            return 1

        current_state = row["state"]
        if current_state != "proposed":
            print(
                f"Cannot promote dispatch {dispatch_id!r}: "
                f"expected state 'proposed', found {current_state!r}",
                file=sys.stderr,
            )
            return 1

        # PM plan-first lock (PM-SKILL-DESIGN-2026-06-20 step 3): refuse promotion
        # while the deliverable's track is blocked. Graceful: a deliverable with
        # no track, or a track whose gate is clear, is not gated here.
        track_id = row["track"] if _has_col(conn, "dispatches", "track") else None
        if track_id and _track_blocks_promotion(state_dir, project_id, dispatch_id, track_id):
            return 1

        refusal, grant_meta = _promotion_refusal(state_dir, project_id, row, track_id)
        if refusal:
            print(f"Cannot promote {dispatch_id!r}: {refusal}", file=sys.stderr)
            return 1

        now = _now_utc()
        has_oaa = _has_col(conn, "dispatches", "operator_approved_at")
        if has_oaa:
            conn.execute(
                """
                UPDATE dispatches
                SET state = 'ready', operator_approved_at = ?, updated_at = ?
                WHERE dispatch_id = ? AND project_id = ?
                """,
                (now, now, dispatch_id, project_id),
            )
        else:
            conn.execute(
                """
                UPDATE dispatches
                SET state = 'ready', updated_at = ?
                WHERE dispatch_id = ? AND project_id = ?
                """,
                (now, dispatch_id, project_id),
            )

        _append_coordination_event(
            conn,
            event_type="deliverable_promoted",
            dispatch_id=dispatch_id,
            from_state="proposed",
            to_state="ready",
            **_derived_actor("operator", grant_meta),
            reason="operator gate: proposed -> ready",
            project_id=project_id,
        )
        conn.commit()
    finally:
        conn.close()

    print(f"Promoted {dispatch_id}: proposed -> ready")
    return 0


def cmd_deliverable_close(args: argparse.Namespace) -> int:
    """Close (afboeken) a deliverable: ready -> completed, operator-attested.

    The missing half of the deliverable lifecycle: ``promote`` gates
    proposed -> ready, but nothing moves a ready deliverable to a terminal
    state once its work lands via a burn-PR. Ready deliverables would otherwise
    stay ready forever. This verb closes that loop.

    Human-gated by construction: ``--evidence <pr>`` is REQUIRED (a PR number,
    not a bare flag) and must normalize via ``_normalize_pr_ref`` to ``#NNN``.
    The evidence is an OPERATOR ATTESTATION: VNX records it structurally (who,
    when, what) but does NOT verify the PR's merge state at close time. That is
    deliberate. The deliverable plane is the lightweight NO-NODE model — a
    single dispatch row, not a track with a reconciler — so there is no merge
    evidence gather to reuse, and bolting live ``gh`` verification onto it would
    make close fail whenever gh is unreachable (the exact degradation the
    objective-close path already struggles with). The operator signed at
    promote; the operator signs again here, and the attestation is named as
    such in the audit event so it is never mistaken for a verified merge.

    Three endings, one rule (ADR-049 amendment for OI-2262, OI-3337). A ``ready``
    deliverable ends ``completed`` on the operator's evidence, as before. A
    ``failed_delivery`` or ``timed_out`` base ends ``expired`` when its own ``<id>-rK`` round
    is ``completed``, booked on that round's evidence and never on a PR that did not deliver
    it; or it ends ``completed`` (``attestation: own_merge_receipt``) when the receipt ledger
    holds a ``pr_merged`` receipt of this project, on branch ``dispatch/<id>``, for the
    ``--evidence`` PR: its own merge is not foreign evidence. Without either: refused,
    nothing changes.

    ADR-007: the lookup AND the audit event both carry the resolved project_id.
    No silent 'vnx-dev' fallback — an empty project_id is refused with exit 2.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = (args.project_id or "").strip()
    dispatch_id = args.dispatch_id

    if not project_id:
        print(
            "deliverable close: --project-id is required (ADR-007): no project_id "
            "was supplied and none could be resolved. No change made.",
            file=sys.stderr,
        )
        return 2

    raw_evidence = getattr(args, "evidence", None)
    pr_ref = _normalize_pr_ref_list(raw_evidence) if raw_evidence else None  # ADR-096 §3 amendment: the gate reads this ordered list
    if pr_ref is None:
        print(
            "deliverable close: --evidence <pr> is REQUIRED (the delivering PR, as #NNN or NNN, or a comma list "
            "#NNN,#MMM for a deliverable shipped in parts). It records an operator attestation of what delivered "
            "the work — not just a bare flag. No change made.",
            file=sys.stderr,
        )
        return 2
    evidence_number = int(pr_ref.split(",")[0].lstrip("#"))

    conn = _db_conn(state_dir)
    try:
        row = conn.execute(
            "SELECT * FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
            (dispatch_id, project_id),
        ).fetchone()

        if row is None:
            print(
                f"deliverable close: deliverable not found: {dispatch_id!r} "
                f"(project {project_id!r}). No change made.",
                file=sys.stderr,
            )
            return 1

        current_state = row["state"]

        if current_state == "completed":
            if args.json:
                print(json.dumps({
                    "deliverable": dispatch_id,
                    "project_id": project_id,
                    "action": "noop_already_closed",
                    "applied": False,
                }, indent=2, default=str))
            else:
                print(f"\nvnx deliverable close — {dispatch_id} (project '{project_id}')\n")
                print(f"  already closed (state={current_state}).\n")
            return 0

        if current_state != "ready":
            return _close_off_ready(
                args, conn, project_id=project_id, dispatch_id=dispatch_id, state_dir=state_dir,
                current_state=current_state, pr_ref=pr_ref, evidence_number=evidence_number,
            )

        now = _now_utc()
        conn.execute(
            """
            UPDATE dispatches
            SET state = 'completed', pr_ref = ?, updated_at = ?
            WHERE dispatch_id = ? AND project_id = ? AND state = 'ready'
            """,
            (pr_ref, now, dispatch_id, project_id),
        )
        _append_coordination_event(
            conn,
            event_type="deliverable_completed",
            dispatch_id=dispatch_id,
            from_state="ready",
            to_state="completed",
            reason=f"deliverable close: PR {pr_ref} (operator attestation)",
            project_id=project_id,
            **_derived_actor("operator", {
                "evidence_pr": evidence_number,
                "pr_ref": pr_ref,
                "attestation": "operator",
            }),
        )
        conn.commit()
    finally:
        conn.close()

    if args.json:
        print(json.dumps({
            "deliverable": dispatch_id,
            "project_id": project_id,
            "from_state": "ready",
            "to_state": "completed",
            "evidence_pr": evidence_number,
            "pr_ref": pr_ref,
            "attestation": "operator",
            "action": "closed",
            "applied": True,
        }, indent=2, default=str))
    else:
        print(f"\nvnx deliverable close — {dispatch_id} (project '{project_id}')\n")
        print(f"  ready -> completed (operator attestation: PR {pr_ref})\n")
    return 0


# ---------------------------------------------------------------------------
# Close a deliverable that is not `ready` (ADR-049 amendment, OI-2262)
# ---------------------------------------------------------------------------

#: States in which the deliverable's own attempt failed; only its own round can close one.
SUPERSEDED_CLOSE_STATES = frozenset({"failed_delivery", "timed_out"})
#: ``dead_letter`` joins them only behind the T0's own reject of that base (OI-2803): since
#: OI-2262 the drain moves a base there on a reject, so the reject in the decision log is
#: the evidence that the attempt was ended on purpose and not lost.
DEAD_LETTER_STATE = "dead_letter"
SUPERSEDED_EVENT = "deliverable_superseded"


def _completed_round(conn: sqlite3.Connection, project_id: str, dispatch_id: str) -> Optional[str]:
    """The newest ``<dispatch_id>-rK`` row of *project_id* in ``completed``, or None.

    Fail-closed: no round, another project's row, an id that is not ``-rK`` for a positive
    integer ``K`` and any state but ``completed`` are not evidence, so the caller keeps
    refusing. The id shape is decided by ``schema_manifest.is_round_of`` — the same rule
    the v37 view applies in SQL — so the round this close records is exactly the round the
    view reads back as delivered (``-r0``, ``-r03``, ``-rX`` and a bare ``-r`` are not).
    """
    esc = dispatch_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        "SELECT dispatch_id, state FROM dispatches "
        "WHERE project_id = ? AND dispatch_id LIKE ? ESCAPE '\\' "
        "ORDER BY updated_at DESC, id DESC",
        (project_id, esc + schema_manifest.ROUND_SEPARATOR + "%"),
    ).fetchall()
    for row in rows:
        if (schema_manifest.is_round_of(dispatch_id, row["dispatch_id"])
                and row["state"] == "completed"):
            return row["dispatch_id"]
    return None


def _read_superseded_row(
    conn: sqlite3.Connection, project_id: str, dispatch_id: str,
) -> Optional[sqlite3.Row]:
    """The row the supersede close binds: its state and its ``metadata_json`` text, read under the lock.

    Both values are bound into the UPDATE's predicate, so a writer that changed either one
    after A started its close — even one that bypasses ``BEGIN IMMEDIATE`` — makes the write
    miss instead of overwriting the change it never saw.
    """
    return conn.execute(
        "SELECT state, metadata_json FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
        (dispatch_id, project_id),
    ).fetchone()


def _newest_reject(state_dir: Path, project_id: str, dispatch_id: str) -> dict:
    """Whether the T0's newest decision for *dispatch_id* in the decision log is ``reject``.

    Returns ``{"reason": None, "decided_at": <timestamp>}`` on a reject, else ``{"reason": key}``
    with ``no_decision_log`` (no file), ``log_unreadable`` (the read raised; ``detail`` names the
    line), ``no_decision`` (the project never decided on this base) or ``newest_not_reject``
    (the last word was an accept). Fail-closed: only a positive ``reject`` passes; the log is
    read by ``open_outcomes.read_outcome_decisions_strict``, which keeps the last decision in
    file order and refuses on any line it cannot read, whichever dispatch it belongs to.
    """
    log_path = state_dir / open_outcomes.DECISION_LOG_NAME
    if not log_path.exists():
        return {"reason": "no_decision_log"}
    try:
        decision = open_outcomes.read_outcome_decisions_strict(log_path, project_id).get(dispatch_id)
    except open_outcomes.DecisionLogUnreadable as exc:
        return {"reason": "log_unreadable", "detail": str(exc)}
    except (OSError, ValueError):
        return {"reason": "log_unreadable"}
    if decision is None:
        return {"reason": "no_decision"}
    if decision.get("decision") != "reject":
        return {"reason": "newest_not_reject"}
    return {"reason": None, "decided_at": decision.get("timestamp")}


def _book_superseded_attempt(
    conn: sqlite3.Connection, *, project_id: str, dispatch_id: str, from_state: str,
    pr_ref: str, evidence_number: int, extra_metadata: Optional[dict] = None,
) -> dict:
    """The work under the lock: find the round, merge the metadata, write the row and the event.

    Leaves the transaction open — ``_close_superseded_attempt`` commits or rolls it back.
    Returns ``superseded``, ``no_round``, ``bad_metadata`` (metadata_json does not parse:
    never overwritten) or ``row_changed`` (nothing written).
    """
    round_id = _completed_round(conn, project_id, dispatch_id)
    if round_id is None:
        return {"action": "no_round"}
    row = _read_superseded_row(conn, project_id, dispatch_id)
    if row is None or row["state"] != from_state:
        return {"action": "row_changed"}
    metadata_text = row["metadata_json"]
    try:
        metadata = json.loads(metadata_text or "{}")
    except (TypeError, ValueError):
        return {"action": "bad_metadata"}
    if not isinstance(metadata, dict):
        return {"action": "bad_metadata"}
    now = _now_utc()
    metadata.update(superseded_by=round_id, superseded_from=from_state,
                    superseded_evidence_pr=evidence_number, superseded_at=now,
                    attestation="operator", **(extra_metadata or {}))
    changed = conn.execute(
        """
        UPDATE dispatches
        SET state = 'expired', pr_ref = ?, metadata_json = ?, updated_at = ?
        WHERE dispatch_id = ? AND project_id = ? AND state = ? AND metadata_json IS ?
        """,
        (pr_ref, json.dumps(metadata, default=str), now, dispatch_id, project_id, from_state,
         metadata_text),
    ).rowcount
    if changed != 1:
        return {"action": "row_changed"}
    _append_coordination_event(
        conn,
        event_type=SUPERSEDED_EVENT,
        dispatch_id=dispatch_id,
        from_state=from_state,
        to_state="expired",
        reason=f"deliverable close: PR {pr_ref} delivered by round {round_id} (operator attestation)",
        project_id=project_id,
        **_derived_actor("operator", {"evidence_pr": evidence_number, "pr_ref": pr_ref,
                                      "superseded_by": round_id, "attestation": "operator"}),
    )
    return {"action": "superseded", "round": round_id}


def _close_superseded_attempt(
    conn: sqlite3.Connection, *, project_id: str, dispatch_id: str, from_state: str,
    pr_ref: str, evidence_number: int, extra_metadata: Optional[dict] = None,
) -> dict:
    """Book a base on its own completed round: ``expired`` plus ``metadata_json.superseded_by``.

    ``expired`` is terminal and no delivery claim; the v37 view reads the pair as the
    evidence. ``BEGIN IMMEDIATE`` goes on BEFORE the row is read, so the read, the merge,
    the UPDATE and the one ``deliverable_superseded`` event are one serialized transaction:
    no writer can change the state or the metadata between the read and the write. The
    UPDATE still compares against both values it read (the compare-and-swap), so a writer
    that bypasses the lock is caught instead of overwritten. Returns ``superseded``,
    ``no_round``, ``bad_metadata`` (metadata_json does not parse: never overwritten) or
    ``row_changed`` (nothing written).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        outcome = _book_superseded_attempt(
            conn, project_id=project_id, dispatch_id=dispatch_id, from_state=from_state,
            pr_ref=pr_ref, evidence_number=evidence_number, extra_metadata=extra_metadata,
        )
    except BaseException:
        conn.rollback()
        raise
    if outcome["action"] == "superseded":
        conn.commit()
    else:
        conn.rollback()
    return outcome


def _superseded_refusal(action: str, dispatch_id: str, current_state: str, detail: Optional[str] = None) -> str:
    """The named reason a supersede close was refused (``action`` is the outcome key; ``detail`` names an unreadable line)."""
    if action == "log_unreadable" and detail:
        return f"{detail}, so no T0 reject of this base can be shown (OI-2803)"
    reasons = {
        "no_round": f"no round {dispatch_id}-rK is 'completed', so nothing of its own "
                    "delivered this work (ADR-049: never closed on foreign evidence)",
        "bad_metadata": "its metadata_json does not parse, so the row is not rewritten",
        "receipt_unreadable": "the receipt ledger cannot be read, so its own merge cannot be shown",
        "no_own_merge": f"no round {dispatch_id}-rK is 'completed', so nothing of its own "
                        "delivered this work, and the receipt ledger shows no merged PR of its own "
                        "on branch dispatch/<id> for the evidence PR (ADR-049: never closed on "
                        "foreign evidence)",
        "row_changed": f"its state or its metadata_json changed under the read (it must still "
                       f"be {current_state!r} with the metadata the write compared against)",
        "no_decision_log": "there is no t0_decision_log.jsonl, so no T0 reject of this base "
                           "is on record (OI-2803: a dead_letter base closes only behind that reject)",
        "log_unreadable": "the t0_decision_log.jsonl cannot be read, so no T0 reject of this "
                          "base can be shown (OI-2803)",
        "no_decision": "the T0 never decided on this base in this project, so no reject of "
                       "it is on record (OI-2803)",
        "newest_not_reject": "the T0's newest decision on this base is not a reject "
                             "(OI-2803: a dead_letter base closes only behind a reject)",
    }
    return reasons.get(action, "the transition was refused")


def _own_merge_receipt_state(
    state_dir: Path, project_id: str, dispatch_id: str, evidence_number: int,
) -> str:
    """``found``, ``receipt_unreadable`` or ``no_own_merge``: is the evidence PR the base's own merge?

    Reuses ``deliverable_predecessor_gate.read_merged`` (no second ledger reader): the base must
    have a ``pr_merged``/``merged`` receipt of this project on ``dispatch/<id>``, and the evidence
    PR a merged receipt of this project on that same branch. Only the positive match is ``found``.
    """
    ledger = state_dir / RETARGET_RECEIPTS_NAME
    if not ledger.exists():
        return "no_own_merge"  # no ledger holds no merge receipt; an existing one that fails to read is refused below
    by_pr: dict = {evidence_number: []}
    merged = deliverable_predecessor_gate.read_merged(
        ledger, project_id, {dispatch_id}, by_pr=by_pr,
    )
    if merged is None:
        return "receipt_unreadable"
    if dispatch_id in merged and f"dispatch/{dispatch_id}" in by_pr[evidence_number]:
        return "found"
    return "no_own_merge"


def _close_on_own_merge(
    conn: sqlite3.Connection, *, project_id: str, dispatch_id: str, from_state: str,
    pr_ref: str, evidence_number: int,
) -> dict:
    """Book a base on its own merge receipt: ``completed`` plus ``deliverable_completed`` (``own_merge_receipt``).

    One ``BEGIN IMMEDIATE`` transaction; the UPDATE compares against the state it read
    (compare-and-swap). Returns ``own_merge`` or ``row_changed`` (nothing written).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _read_superseded_row(conn, project_id, dispatch_id)
        if row is None or row["state"] != from_state:
            conn.rollback()
            return {"action": "row_changed"}
        now = _now_utc()
        changed = conn.execute(
            "UPDATE dispatches SET state = 'completed', pr_ref = ?, updated_at = ? "
            "WHERE dispatch_id = ? AND project_id = ? AND state = ?",
            (pr_ref, now, dispatch_id, project_id, from_state),
        ).rowcount
        if changed != 1:
            conn.rollback()
            return {"action": "row_changed"}
        _append_coordination_event(
            conn, event_type="deliverable_completed", dispatch_id=dispatch_id,
            from_state=from_state, to_state="completed",
            reason=f"deliverable close: PR {pr_ref} is its own merge receipt (own_merge_receipt)",
            project_id=project_id,
            **_derived_actor("operator", {
                "evidence_pr": evidence_number, "pr_ref": pr_ref,
                "attestation": "own_merge_receipt", "receipt_branch": f"dispatch/{dispatch_id}",
                "attested_at": now,
            }),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"action": "own_merge"}


def _print_closed_on_own_merge(args: argparse.Namespace, project_id: str, dispatch_id: str,
                               from_state: str, pr_ref: str, evidence_number: int) -> None:
    if args.json:
        print(json.dumps({
            "deliverable": dispatch_id, "project_id": project_id, "from_state": from_state,
            "to_state": "completed", "evidence_pr": evidence_number, "pr_ref": pr_ref,
            "attestation": "own_merge_receipt", "action": "closed_on_own_merge", "applied": True,
        }, indent=2, default=str))
    else:
        print(f"\nvnx deliverable close — {dispatch_id} (project '{project_id}')\n")
        print(f"  {from_state} -> completed (own merge receipt: PR {pr_ref})\n")


def _try_own_merge(
    conn: sqlite3.Connection, *, state_dir: Path, project_id: str, dispatch_id: str,
    from_state: str, pr_ref: str, evidence_number: int,
) -> dict:
    """The own-merge ending after ``no_round``: the receipt check, then the booking; else the refusal key."""
    shown = _own_merge_receipt_state(state_dir, project_id, dispatch_id, evidence_number)
    if shown != "found":
        return {"action": shown}
    return _close_on_own_merge(
        conn, project_id=project_id, dispatch_id=dispatch_id, from_state=from_state,
        pr_ref=pr_ref, evidence_number=evidence_number,
    )


def _close_off_ready(
    args: argparse.Namespace, conn: sqlite3.Connection, *, project_id: str, dispatch_id: str,
    current_state: str, pr_ref: str, evidence_number: int, state_dir: Path,
) -> int:
    """A ``failed_delivery``/``timed_out`` base, or a ``dead_letter`` one the T0 rejected: booked on its own round, or refused by name."""
    if current_state in SUPERSEDED_CLOSE_STATES or current_state == DEAD_LETTER_STATE:
        extra_metadata = None
        outcome = {"action": "pending"}
        if current_state == DEAD_LETTER_STATE:
            reject = _newest_reject(state_dir, project_id, dispatch_id)
            if reject["reason"] is None:
                extra_metadata = {"superseded_decision_at": reject["decided_at"]}
            else:
                outcome = {"action": reject["reason"], "detail": reject.get("detail")}
        if outcome["action"] == "pending":
            outcome = _close_superseded_attempt(
                conn, project_id=project_id, dispatch_id=dispatch_id, from_state=current_state,
                pr_ref=pr_ref, evidence_number=evidence_number, extra_metadata=extra_metadata,
            )
        if outcome["action"] == "no_round" and current_state in SUPERSEDED_CLOSE_STATES:
            outcome = _try_own_merge(
                conn, state_dir=state_dir, project_id=project_id, dispatch_id=dispatch_id,
                from_state=current_state, pr_ref=pr_ref, evidence_number=evidence_number,
            )
            if outcome["action"] == "own_merge":
                _print_closed_on_own_merge(args, project_id, dispatch_id, current_state, pr_ref, evidence_number)
                return 0
        if outcome["action"] == "superseded":
            round_id = outcome["round"]
            if args.json:
                print(json.dumps({
                    "deliverable": dispatch_id, "project_id": project_id,
                    "from_state": current_state, "to_state": "expired",
                    "superseded_by": round_id, "evidence_pr": evidence_number,
                    "pr_ref": pr_ref, "attestation": "operator",
                    "action": "closed_on_round", "applied": True,
                }, indent=2, default=str))
            else:
                print(f"\nvnx deliverable close — {dispatch_id} (project '{project_id}')\n")
                print(f"  {current_state} -> expired; delivered by round {round_id} "
                      f"(operator attestation: PR {pr_ref})\n")
            return 0
        print(
            f"deliverable close: cannot close {dispatch_id!r}: state {current_state!r}, and "
            f"{_superseded_refusal(outcome['action'], dispatch_id, current_state, outcome.get('detail'))}. No change made.",
            file=sys.stderr,
        )
        return 2

    hint = (
        "Promote it first with `vnx deliverable promote "
        f"{dispatch_id}`." if current_state == "proposed" else ""
    )
    print(
        f"deliverable close: cannot close {dispatch_id!r}: expected state "
        f"'ready', found {current_state!r}. {hint}No change made.".strip(),
        file=sys.stderr,
    )
    return 2


# Back to plan: ready -> proposed (R2b, ADR-041)
# ---------------------------------------------------------------------------

RETURNED_TO_PLAN_EVENT = "deliverable_returned_to_plan"
_ENDED_STATES = ("completed", "expired", "dead_letter")


@dataclass(frozen=True)
class DeliverableLink:
    """The deliverable a dispatch builds, or why the store names none.

    The link is the dispatch's ``output_ref``: the key the ``deliverables``
    view groups on, so the dispatch counts in that deliverable's
    ``dispatch_count`` and ``derived_status``. ``dispatch_id`` is the
    deliverable's own row (``metadata_json.deliverable``), the row ``promote``
    and ``close`` act on; ``""`` with ``reason`` when there is none. Nothing
    is inferred from the track (OI-1969): ``track`` and ``reason`` only name
    what the operator can look at.
    """

    dispatch_id: str = ""
    output_ref: str = ""
    state: str = ""
    track: str = ""
    reason: str = ""


def _is_deliverable_row(metadata_json: Optional[str]) -> bool:
    try:
        meta = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("deliverable") is True


def linked_deliverable(state_dir: Path, project_id: str, dispatch_id: str) -> DeliverableLink:
    """The deliverable ``dispatch_id`` builds in project ``project_id`` (ADR-007), through its ``output_ref``."""
    conn = _db_conn(state_dir)
    try:
        if not (_has_table(conn, "dispatches") and _has_col(conn, "dispatches", "output_ref")):
            return DeliverableLink(reason=f"the store {state_dir} keeps no deliverable plane (no dispatches.output_ref)")
        row = conn.execute(
            "SELECT track, output_ref FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
            (dispatch_id, project_id),
        ).fetchone()
        if row is None:
            return DeliverableLink(reason=f"dispatch {dispatch_id!r} is not in the store of project {project_id!r}")
        ref, track = (row["output_ref"] or "").strip(), row["track"] or ""
        if not ref:
            return DeliverableLink(track=track, reason=_unlinked_reason(conn, project_id, dispatch_id, track))
        anchors = [
            found for found in conn.execute(
                "SELECT dispatch_id, state, track, metadata_json FROM dispatches WHERE project_id = ? AND output_ref = ?",
                (project_id, ref),
            ).fetchall() if _is_deliverable_row(found["metadata_json"])
        ]
        if len(anchors) != 1:
            return DeliverableLink(
                output_ref=ref, track=track,
                reason=f"output_ref {ref} of dispatch {dispatch_id!r} has {len(anchors)} deliverable rows, not one",
            )
        anchor = anchors[0]
        return DeliverableLink(anchor["dispatch_id"], ref, anchor["state"], anchor["track"] or track)
    finally:
        conn.close()


def _unlinked_reason(conn: sqlite3.Connection, project_id: str, dispatch_id: str, track: str) -> str:
    """Why a dispatch without ``output_ref`` links to no deliverable, naming the open ones on its track."""
    text = f"dispatch {dispatch_id!r} carries no output_ref, so it builds no deliverable the store can name (OI-1969)"
    if not track:
        return text
    open_refs = [
        f"{found['dispatch_id']} ({found['state']})" for found in conn.execute(
            "SELECT dispatch_id, state, metadata_json FROM dispatches WHERE project_id = ? AND track = ? "
            f"AND output_ref IS NOT NULL AND output_ref != '' AND state NOT IN ({', '.join('?' for _ in _ENDED_STATES)})",
            (project_id, track, *_ENDED_STATES),
        ).fetchall() if _is_deliverable_row(found["metadata_json"])
    ]
    return f"{text}; open deliverables on track {track}: {', '.join(open_refs) or 'none'}"


def return_deliverable_to_plan(
    state_dir: Path, project_id: str, dispatch_id: str, *, actor: str, reason: str,
    metadata: Optional[dict] = None, journal: Optional[Callable[[str, str], None]] = None,
) -> tuple[str, str]:
    """Send a ``ready`` deliverable back to ``proposed``: ``(status, from_state)``.

    The one way back in the lifecycle (``promote`` is proposed -> ready,
    ``close`` ready -> completed). A tiebreaker's ``terug-naar-plan`` at the
    B3 review cap sends the deliverable back, so it needs the operator's
    promote again: its ``operator_approved_at`` is cleared. In one
    transaction with a ``deliverable_returned_to_plan`` coordination event
    (from-state, to-state, ``actor``, ``reason``), and idempotent on ``actor``:
    an event of this actor on this deliverable means it went back already.

    ``journal(status, from_state)`` runs inside that transaction, after the
    change is made and before it is committed (ADR-005: the canonical record
    first, the derived write after it). The caller writes the transition's
    receipt there; a journal that raises rolls the change back.

    Status: ``returned`` (moved now), ``already_returned`` (an earlier call of
    this actor moved it; nothing written), ``already_proposed`` (it stood
    proposed; nothing to move), ``not_returnable`` (any other state, which
    ``from_state`` names; not moved) or ``not_found``. ADR-007: the row and the
    event are keyed on ``project_id``.
    """
    conn = _db_conn(state_dir)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = _return_to_plan(conn, project_id, dispatch_id, actor, reason, metadata)
            if journal is not None:
                journal(*result)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    finally:
        conn.close()
    return result


def _returned_by(conn: sqlite3.Connection, project_id: str, dispatch_id: str, actor: str) -> Optional[sqlite3.Row]:
    if not _has_table(conn, "coordination_events"):
        return None
    scoped = _has_col(conn, "coordination_events", "project_id")
    return conn.execute(
        "SELECT from_state FROM coordination_events WHERE event_type = ? AND entity_id = ? AND actor = ?"
        + (" AND project_id = ?" if scoped else "") + " LIMIT 1",
        (RETURNED_TO_PLAN_EVENT, dispatch_id, actor, *((project_id,) if scoped else ())),
    ).fetchone()


def _return_to_plan(
    conn: sqlite3.Connection, project_id: str, dispatch_id: str, actor: str, reason: str,
    metadata: Optional[dict],
) -> tuple[str, str]:
    earlier = _returned_by(conn, project_id, dispatch_id, actor)
    if earlier is not None:
        return "already_returned", earlier["from_state"] or ""
    row = conn.execute(
        "SELECT state FROM dispatches WHERE dispatch_id = ? AND project_id = ?", (dispatch_id, project_id),
    ).fetchone()
    if row is None:
        return "not_found", ""
    if row["state"] != "ready":
        return ("already_proposed" if row["state"] == "proposed" else "not_returnable"), row["state"]
    approval = ", operator_approved_at = NULL" if _has_col(conn, "dispatches", "operator_approved_at") else ""
    conn.execute(
        f"UPDATE dispatches SET state = 'proposed', updated_at = ?{approval} "
        "WHERE dispatch_id = ? AND project_id = ? AND state = 'ready'",
        (_now_utc(), dispatch_id, project_id),
    )
    _append_coordination_event(
        conn, event_type=RETURNED_TO_PLAN_EVENT, dispatch_id=dispatch_id, from_state="ready",
        to_state="proposed", actor=actor, reason=reason, project_id=project_id, metadata=metadata,
    )
    return "returned", "ready"


def _deliverable_set_fields(args: argparse.Namespace) -> dict[str, Any]:
    """The metadata fields ``deliverable set`` patches, only those given."""
    fields: dict[str, Any] = {
        key: getattr(args, key) for key in ("task_class", "routing_floor") if getattr(args, key, None)
    }
    paths = _split_dispatch_paths(getattr(args, "dispatch_paths", None))
    if paths:
        fields["dispatch_paths"] = paths
    return fields


def apply_deliverable_metadata_fields(
    conn: sqlite3.Connection, project_id: str, dispatch_id: str, fields: dict[str, Any],
    *, actor: str = "operator", reason: Optional[str] = None,
) -> Optional[str]:
    """Patch metadata fields on an existing deliverable; ``None`` when the row is gone.

    The one write path of ``vnx deliverable set`` and the plan backfill. The
    caller owns the transaction (there is no commit here).
    """
    row = conn.execute("SELECT state, metadata_json FROM dispatches "
                       "WHERE dispatch_id = ? AND project_id = ?", (dispatch_id, project_id)).fetchone()
    if row is None:
        return None
    meta = json.loads(row[1] or "{}")
    meta.update(fields)
    conn.execute("UPDATE dispatches SET metadata_json = ?, updated_at = ? "
                 "WHERE dispatch_id = ? AND project_id = ?",
                 (json.dumps(meta), _now_utc(), dispatch_id, project_id))
    _append_coordination_event(conn, event_type="deliverable_metadata_set", dispatch_id=dispatch_id,
                               from_state=row[0], to_state=row[0], actor=actor,
                               reason=reason or ("deliverable set: " + "/".join(fields)),
                               project_id=project_id, metadata=fields)
    return row[0]


def cmd_deliverable_set(args: argparse.Namespace) -> int:
    """Set task_class, routing_floor and/or dispatch_paths metadata on an EXISTING deliverable.

    The write-side half of what PR #1560 shipped read-only:
    `_format_deliverable_for_plan` has rendered task_class/routing_floor from
    deliverable metadata since that PR, `deliverable add` can now set them at
    creation time (this same dispatch), but nothing could set them on a
    deliverable that already exists — the exact "state the gate demands with
    no door to reach it" pattern `objective set-goal` and `deliverable close`
    were each built to close, a third instance of it.

    A dedicated verb rather than an idempotent `add` upsert: `add` always
    mints a fresh `dispatch_id` (a new row), so reusing it for an in-place
    update would either silently create a duplicate deliverable or need a
    fragile lookup-by-title heuristic. `set` looks up the existing row by
    `dispatch_id` instead — the same identifier `promote`/`close` already key
    on — and patches only the metadata JSON blob. No schema change: this is
    the same `metadata_json` column `add` already writes to (ADR-007 does not
    apply — no new table, no new column, no project_id-scoped uniqueness to
    add).

    Only the given field(s) are touched: passing `--task-class` alone leaves
    an existing `routing_floor` (or its absence) untouched, and vice versa.
    `title` and any other existing metadata keys survive unmodified — this is
    a patch, not a replace.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    dispatch_id = args.dispatch_id
    task_class = getattr(args, "task_class", None)
    fields = _deliverable_set_fields(args)

    if not fields:
        print(
            "deliverable set: nothing to set — pass --task-class, --routing-floor "
            "and/or --dispatch-paths. No change made.",
            file=sys.stderr,
        )
        return 2

    try:
        _validate_task_class(task_class)
    except ValueError as exc:
        print(f"deliverable set: {exc}. No change made.", file=sys.stderr)
        return 2

    conn = _db_conn(state_dir)
    try:
        state = apply_deliverable_metadata_fields(
            conn, project_id, dispatch_id, fields,
            actor="operator", reason="deliverable set: " + "/".join(fields),
        )
        if state is None:
            print(
                f"deliverable set: deliverable not found: {dispatch_id!r} "
                f"(project {project_id!r}). No change made.",
                file=sys.stderr,
            )
            return 1
        conn.commit()
    finally:
        conn.close()

    parts = [
        f"{key}={','.join(value) if isinstance(value, list) else value}"
        for key, value in fields.items()
    ]
    print(f"Set {', '.join(parts)} on {dispatch_id} (project {project_id!r})")
    return 0


# ---------------------------------------------------------------------------
# Another track: retarget (track deliverable-retarget-withdraw)
# ---------------------------------------------------------------------------

RETARGETED_EVENT = "deliverable_retargeted"
RETARGET_RECEIPTS_NAME = "t0_receipts.ndjson"


class _RetargetRefused(Exception):
    """A retarget precondition that does not hold: exit 2, nothing written."""


class _RetargetLedgerFailed(Exception):
    """A retarget (or withdraw) receipt did not land in the canonical ledger."""


def _retarget_refused(message: object, rc: int = 2) -> int:
    print(f"deliverable retarget: {message}. No change made.", file=sys.stderr)
    return rc


def _retarget_receipt(
    state_dir: Path, trigger: str, decision: dict[str, Any], verb: str = "retarget", **observed: Any,
) -> None:
    """Append one ``state_mutation`` receipt for a retarget or withdraw decision to the store's ledger (ADR-005).

    Raises ``_RetargetLedgerFailed`` unless ``append_receipt_payload`` reports ``appended``: a
    ``duplicate``, no result or any other status means this line is not in the ledger.
    ``status`` carries the decision's ``<verb>_id``. The ledger dedups a receipt with a
    ``dispatch_id`` on its outcome identity (ADR-038: dispatch_id, event_type, status, commit_sha,
    gate, pr_number) across the whole ledger, so without it a second move of the same deliverable,
    and the aborted line after its intent line, would come back ``duplicate`` and never be written.
    """
    receipt = {
        "timestamp": _now_utc(), "event_type": "state_mutation", "receipt_kind": "state_mutation",
        "terminal": "T0", "source": "vnx_planning", "trigger": trigger,
        "status": f"{trigger}:{decision[verb + '_id']}", **decision, **observed,
    }
    try:
        from append_receipt import append_receipt_payload
        result = append_receipt_payload(
            receipt, receipts_file=str(state_dir / RETARGET_RECEIPTS_NAME), skip_enrichment=True,
        )
    except (Exception, SystemExit) as exc:  # SystemExit: append_receipt's import bootstrap failing
        raise _RetargetLedgerFailed(f"the {trigger} receipt was not written to the ledger ({exc})") from exc
    status = getattr(result, "status", None)
    if status != "appended":
        raise _RetargetLedgerFailed(f"the {trigger} receipt was not written to the ledger (append result {status!r})")


def _retarget_aborted(
    conn: sqlite3.Connection, state_dir: Path, project_id: str, decision: dict[str, Any], cause: str,
    verb: str = "retarget",
) -> str:
    """Record that the intent line did not become a move; best-effort, a failure goes to stderr.

    The receipt carries the re-read ``state`` and ``track`` (both None when the row is gone, plus
    ``reread_error`` when the read itself failed). Returns that row as text for the refusal message.
    """
    try:
        now = conn.execute("SELECT state, track FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
                           (decision["dispatch_id"], project_id)).fetchone()
        observed: dict[str, Any] = {"state": now["state"], "track": now["track"]} if now else \
            {"state": None, "track": None}
        shown = str(dict(now)) if now else "gone"
    except sqlite3.Error as exc:
        observed, shown = {"state": None, "track": None, "reread_error": str(exc)}, f"unreadable ({exc})"
    try:
        _retarget_receipt(state_dir, f"deliverable_{verb}_aborted", decision, verb, abort_cause=cause, **observed)
    except _RetargetLedgerFailed as exc:
        print(f"deliverable {verb}: {exc}; the ledger holds the intent line of "
              f"{decision[verb + '_id']} without its abort.", file=sys.stderr)
    return shown


def _deliverable_mutation(
    conn: sqlite3.Connection, state_dir: Path, project_id: str, decision: dict[str, Any], verb: str,
    write: Callable[[], bool], read: str,
) -> Optional[str]:
    """Book the intent receipt, then run *write*; None when the row changed, else the exit-1 message.

    Ledger first (ADR-005). *write* rolls itself back on any error, so after the intent line every
    failure books the aborted line: a store error or a lost compare-and-swap returns the message,
    anything else is raised once the aborted line is booked. *read* names the row as it was read.
    """
    _retarget_receipt(state_dir, f"deliverable_{verb}", decision, verb)
    try:
        if write():
            return None
    except sqlite3.Error as exc:
        _retarget_aborted(conn, state_dir, project_id, decision, f"store_error: {exc}", verb)
        return f"the store refused the {verb} ({exc})"
    except BaseException as exc:
        _retarget_aborted(conn, state_dir, project_id, decision, f"error: {type(exc).__name__}: {exc}", verb)
        raise
    now = _retarget_aborted(conn, state_dir, project_id, decision, "row_changed", verb)
    return f"{decision['dispatch_id']!r} changed while this command ran: read {read}, now {now}"


def _retarget_check(
    conn: sqlite3.Connection, state_dir: Path, project_id: str, args: argparse.Namespace,
) -> sqlite3.Row:
    """The deliverable row to move, or ``_RetargetRefused`` naming why it may not move."""
    dispatch_id, target = args.dispatch_id, args.objective
    row = conn.execute(
        "SELECT * FROM dispatches WHERE dispatch_id = ? AND project_id = ?", (dispatch_id, project_id),
    ).fetchone()
    if row is None:
        raise _RetargetRefused(f"deliverable not found: {dispatch_id!r} (project {project_id!r})")
    ref = (row["output_ref"] or "").strip() if "output_ref" in row.keys() else ""
    if not ref or not _is_deliverable_row(row["metadata_json"]):
        raise _RetargetRefused(f"{dispatch_id!r} is not a deliverable (no output_ref, or not marked as one)")
    if row["state"] not in ("proposed", "ready"):
        raise _RetargetRefused(f"{dispatch_id!r} has state {row['state']!r}: only proposed or ready can move")
    if target == row["track"]:
        raise _RetargetRefused(f"{dispatch_id!r} is already on track {target!r}")
    track = tracks_lib.get_track(state_dir, target, project_id)
    if track is None:
        raise _RetargetRefused(f"target track not found: {target!r} (project {project_id!r})")
    phase = track.get("phase")
    if phase not in (("queued", "active", "parked") if args.include_parked else ("queued", "active")):
        hint = "; pass --include-parked to move onto it" if phase == "parked" else ""
        raise _RetargetRefused(f"target track {target!r} is in phase {phase!r}{hint}")
    if not _has_table(conn, "coordination_events"):
        raise _RetargetRefused("the store has no coordination_events table, so the move cannot be recorded")
    return row


def _retarget_write(
    conn: sqlite3.Connection, project_id: str, dispatch_id: str, row: sqlite3.Row,
    to_track: str, reason: str,
) -> bool:
    """Swap the row on its read track+state and write the event in one transaction; False if it moved.

    A ready row's approval was for the old track, so it is cleared (as ``_return_to_plan`` does).
    Any error, a failed commit included, rolls the transaction back before it propagates.
    """
    from_track, prior = row["track"], row["state"]
    approval = ", operator_approved_at = NULL" if "operator_approved_at" in row.keys() else ""
    conn.execute("BEGIN IMMEDIATE")
    try:
        changed = conn.execute(
            f"UPDATE dispatches SET track = ?, state = 'proposed', updated_at = ?{approval} "
            "WHERE dispatch_id = ? AND project_id = ? AND track IS ? AND state = ?",
            (to_track, _now_utc(), dispatch_id, project_id, from_track, prior),
        ).rowcount
        if changed == 1:
            _append_coordination_event(
                conn, event_type=RETARGETED_EVENT, dispatch_id=dispatch_id, from_state=prior,
                to_state="proposed", actor="operator", reason=reason, project_id=project_id,
                metadata={"from_track": from_track, "to_track": to_track, "prior_state": prior},
            )
            conn.commit()
            return True
    except BaseException:
        conn.rollback()
        raise
    conn.rollback()
    return False


def _deliverable_task_class(metadata_json: Optional[str]) -> Optional[str]:
    """The task_class a deliverable row carries, or None. Unparseable metadata
    yields None: ``_retarget_check`` has already read it as a deliverable row."""
    try:
        meta = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return None
    value = meta.get("task_class") if isinstance(meta, dict) else None
    return value if isinstance(value, str) else None


def cmd_deliverable_retarget(args: argparse.Namespace) -> int:
    """Move a proposed/ready deliverable to another track with one event (``close`` would attest a PR).

    Ledger first (ADR-005): once every check holds, the decision is a ``state_mutation`` receipt in
    the store's ``t0_receipts.ndjson``, and only then does the row move. A refusal is exit 2 with
    nothing written. A ledger that does not take the receipt is exit 1 with the row untouched; a row
    that changed in between or a store error after the receipt is exit 1 plus an aborted receipt;
    any other error after the receipt is raised once the aborted receipt is booked.
    No project_id is refused (ADR-007).
    """
    project_id, reason = (args.project_id or "").strip(), (args.reason or "").strip()
    if not project_id:
        return _retarget_refused("--project-id is required (ADR-007): none was supplied or resolved")
    if not reason:
        return _retarget_refused("--reason is required and may not be empty")
    state_dir = _resolve_state_dir(args.state_dir)
    conn = _db_conn(state_dir)
    try:
        row = _retarget_check(conn, state_dir, project_id, args)
        decision = {
            "retarget_id": uuid.uuid4().hex, "dispatch_id": args.dispatch_id, "project_id": project_id,
            "from_track": row["track"], "to_track": args.objective, "prior_state": row["state"],
            "to_state": "proposed", "actor": "operator", "reason": reason,
        }
        failed = _deliverable_mutation(
            conn, state_dir, project_id, decision, "retarget",
            lambda: _retarget_write(conn, project_id, args.dispatch_id, row, args.objective, reason),
            f"{row['state']!r} on {row['track']!r}",
        )
        if failed:
            return _retarget_refused(failed, rc=1)
    except _RetargetRefused as exc:
        return _retarget_refused(exc)
    except _RetargetLedgerFailed as exc:
        return _retarget_refused(exc, rc=1)
    except sqlite3.Error as exc:  # a read in the checks failed: no receipt, no move
        return _retarget_refused(f"the store refused the move ({exc})", rc=1)
    finally:
        conn.close()

    from_track, prior = row["track"], row["state"]
    if args.json:
        print(json.dumps({
            "deliverable": args.dispatch_id, "project_id": project_id, "from_track": from_track,
            "to_track": args.objective, "prior_state": prior, "state": "proposed", "reason": reason,
            "action": "retargeted", "applied": True,
        }, indent=2))
    else:
        print(f"\nvnx deliverable retarget: {args.dispatch_id} (project '{project_id}')\n")
        print(f"  track {from_track} -> {args.objective} (reason: {reason})")
        if prior == "ready":
            print(f"  ready -> proposed: the promote approval was for {from_track}; promote again "
                  f"with `vnx deliverable promote {args.dispatch_id}`.")
        print()
    _apply_deliverable_scope_rule(state_dir, project_id, args.objective,
                                  task_class=_deliverable_task_class(row["metadata_json"]),
                                  verb="retarget", done="moved",
                                  stream=sys.stderr if args.json else None)
    return 0


# ---------------------------------------------------------------------------
# Never built: withdraw (track deliverable-retarget-withdraw, ADR-049)
# ---------------------------------------------------------------------------

WITHDRAWN_EVENT = "deliverable_withdrawn"
WITHDRAWN_STATE = "withdrawn"
_WITHDRAW_SCHEMA_VERSION = 36  # migration 0036: the view and the state CHECK know withdrawn
# Not dead_letter: that one closes only behind a T0 reject (OI-2803).
_WITHDRAWABLE_STATES = ("proposed", "ready", "failed_delivery", "timed_out")


class _WithdrawRefused(Exception):
    """A withdraw precondition that does not hold: exit 2, nothing written."""


def _withdraw_refused(message: object, rc: int = 2) -> int:
    print(f"deliverable withdraw: {message}. No change made.", file=sys.stderr)
    return rc


def _withdraw_check(conn: sqlite3.Connection, project_id: str, dispatch_id: str) -> sqlite3.Row:
    """The deliverable row to withdraw, or ``_WithdrawRefused`` naming why it may not be withdrawn."""
    row = conn.execute(
        "SELECT * FROM dispatches WHERE dispatch_id = ? AND project_id = ?", (dispatch_id, project_id),
    ).fetchone()
    if row is None:
        raise _WithdrawRefused(f"deliverable not found: {dispatch_id!r} (project {project_id!r})")
    ref = (row["output_ref"] or "").strip() if "output_ref" in row.keys() else ""
    if not ref or not _is_deliverable_row(row["metadata_json"]):
        raise _WithdrawRefused(f"{dispatch_id!r} is not a deliverable (no output_ref, or not marked as one)")
    if row["state"] not in _WITHDRAWABLE_STATES:
        why = "it has delivery evidence" if row["state"] == "completed" else \
            "only proposed, ready, failed_delivery or timed_out can be withdrawn"
        raise _WithdrawRefused(f"{dispatch_id!r} has state {row['state']!r}: {why}")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < _WITHDRAW_SCHEMA_VERSION:
        raise _WithdrawRefused(f"the store is at schema v{version}: migration 0036 (the withdrawn state) is not applied")
    table_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'dispatches'").fetchone()[0]
    check = re.search(r"CHECK\s*\(\s*state\s+IN\s*\(([^)]*)\)", table_sql, re.IGNORECASE)
    if check is not None and f"'{WITHDRAWN_STATE}'" not in check.group(1):
        raise _WithdrawRefused("the store's dispatches.state CHECK (the 0022 shape) does not admit 'withdrawn'")
    if not _has_table(conn, "coordination_events"):
        raise _WithdrawRefused("the store has no coordination_events table, so the withdraw cannot be recorded")
    return row


def _withdraw_write(conn: sqlite3.Connection, project_id: str, dispatch_id: str, row: sqlite3.Row, reason: str) -> bool:
    """Swap the row from its read track+state to withdrawn with its event in one transaction; False if it changed.

    The track is in the swap: a retarget that moved the row in between leaves it untouched, so the
    event never names a track the deliverable has left. Any error, a failed commit included, rolls
    the transaction back before it propagates.
    """
    track, prior = row["track"], row["state"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute(
            "UPDATE dispatches SET state = ?, updated_at = ? "
            "WHERE dispatch_id = ? AND project_id = ? AND track IS ? AND state = ?",
            (WITHDRAWN_STATE, _now_utc(), dispatch_id, project_id, track, prior),
        ).rowcount == 1:
            _append_coordination_event(
                conn, event_type=WITHDRAWN_EVENT, dispatch_id=dispatch_id, from_state=prior,
                to_state=WITHDRAWN_STATE, actor="operator", reason=reason, project_id=project_id,
                metadata={"track": track, "prior_state": prior},
            )
            conn.commit()
            return True
    except BaseException:
        conn.rollback()
        raise
    conn.rollback()
    return False


def cmd_deliverable_withdraw(args: argparse.Namespace) -> int:
    """End a deliverable this row will not deliver: ``withdrawn``, with one event (ADR-049).

    Takes ``proposed``, ``ready``, ``failed_delivery`` and ``timed_out``; the event's
    ``prior_state`` tells a withdrawn failed delivery from a withdrawn plan item.
    Same order and exits as ``retarget``: every check (a refusal is exit 2, nothing written), the
    ``state_mutation`` receipt, then the compare-and-swap with its ``deliverable_withdrawn`` event.
    """
    project_id, reason = (args.project_id or "").strip(), (args.reason or "").strip()
    if not project_id:
        return _withdraw_refused("--project-id is required (ADR-007): none was supplied or resolved")
    if not reason:
        return _withdraw_refused("--reason is required and may not be empty")
    state_dir = _resolve_state_dir(args.state_dir)
    conn = _db_conn(state_dir)
    try:
        row = _withdraw_check(conn, project_id, args.dispatch_id)
        prior = row["state"]
        decision = {
            "withdraw_id": uuid.uuid4().hex, "dispatch_id": args.dispatch_id, "project_id": project_id,
            "track": row["track"], "prior_state": prior, "to_state": WITHDRAWN_STATE, "actor": "operator",
            "reason": reason,
        }
        failed = _deliverable_mutation(
            conn, state_dir, project_id, decision, "withdraw",
            lambda: _withdraw_write(conn, project_id, args.dispatch_id, row, reason),
            f"{prior!r} on {row['track']!r}",
        )
        if failed:
            return _withdraw_refused(failed, rc=1)
    except _WithdrawRefused as exc:
        return _withdraw_refused(exc)
    except _RetargetLedgerFailed as exc:
        return _withdraw_refused(exc, rc=1)
    except sqlite3.Error as exc:  # a read in the checks failed: no receipt, no change
        return _withdraw_refused(f"the store refused the withdraw ({exc})", rc=1)
    finally:
        conn.close()

    if args.json:
        print(json.dumps({
            "deliverable": args.dispatch_id, "project_id": project_id, "track": row["track"],
            "prior_state": prior, "state": WITHDRAWN_STATE, "reason": reason, "action": "withdrawn", "applied": True,
        }, indent=2))
    else:
        print(f"\nvnx deliverable withdraw: {args.dispatch_id} (project '{project_id}')\n")
        print(f"  {prior} -> withdrawn on {row['track']} (reason: {reason})\n")
    return 0


# ---------------------------------------------------------------------------
# plan-gate plan-source resolution (OPSCHALING cluster, point 2): `--doc` is
# optional; when absent the plan is composed from the track's `goal_state` AND
# its deliverables (rubric axes 3/5 judge deliverables — a bare goal cannot
# answer them). The choice, the threshold check, and the refusals live here as
# a plain function so a batch loop can call it directly, not only through the
# argparse handler. No DB access in this function: the caller fetches
# `deliverables` (same as it already fetches `goal_state`) and passes them in.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PlanSource:
    """The plan text the gate will review, plus which source supplied it."""
    plan_text: str
    source: str          # "doc" | "goal"
    ignored_goal: bool = False


class PlanRefusal(Exception):
    """No acceptable plan text, and no ``--doc`` was supplied to substitute one.

    Two distinct causes, kept as ONE exception type (single ``except`` at the
    call site) but tagged by ``kind`` so the caller renders — and the batch
    tallies — a reason that actually names what is missing, never a generic
    refusal that blurs "goal too short" with "goal is fine but nothing is
    scoped to review":

    - ``kind="thin_goal"``: the track's goal is too thin (or absent) to stand
      in for a plan at all. Carries ``length``/``threshold``.
    - ``kind="no_deliverables"``: the goal clears the length floor, but the
      track has zero deliverables — rubric axes 3 (deliverables) and 5
      (routing FLOOR per deliverable) would be structurally unanswerable, so a
      panel round is refused before it burns seats on a plan it cannot judge
      on those axes.

    Construct via the ``thin_goal``/``no_deliverables`` factories, never the
    bare constructor — that keeps ``kind`` and the message text from being
    able to disagree.
    """

    def __init__(
        self, message: str, *, kind: str, length: Optional[int] = None, threshold: Optional[int] = None,
    ) -> None:
        self.kind = kind
        self.length = length
        self.threshold = threshold
        super().__init__(message)

    @classmethod
    def thin_goal(cls, length: int, threshold: int) -> "PlanRefusal":
        return cls(
            f"plan-gate refused: track goal is too thin to be a plan "
            f"(measured {length} meaningful chars, threshold {threshold}). "
            f"Fill in the track's goal to at least {threshold} meaningful "
            f"characters, or pass --doc <path> with a plan document.",
            kind="thin_goal", length=length, threshold=threshold,
        )

    @classmethod
    def no_deliverables(cls, track_id: str) -> "PlanRefusal":
        return cls(
            f"plan-gate refused: track {track_id!r} has zero deliverables and no "
            "--doc was supplied. The rubric judges deliverables directly "
            "(scoped/shippable, task_class tag, a routing FLOOR per "
            "deliverable) — a goal alone gives the panel nothing to review on "
            "those axes, so the panel would revise every time. Add one with "
            f"`vnx deliverable add --objective {track_id} --output-kind <kind> "
            "--title \"...\"`, or pass --doc <path> with a plan document.",
            kind="no_deliverables",
        )


def resolve_plan_source(
    *,
    doc_text: Optional[str],
    goal_state: Optional[str],
    deliverables: Optional[list[dict]],
    min_goal_chars: int,
    track_id: str,
) -> PlanSource:
    """Resolve which plan text the gate reviews, and refuse loud when it cannot.

    ``--doc`` wins explicitly: when ``doc_text`` is not None it is the plan, and
    a non-empty ``goal_state`` is marked ``ignored_goal`` (the caller surfaces
    that so the user never has to guess which source the gate judged) — the
    track's deliverables are not consulted in this branch at all.

    Otherwise the plan is composed from the track's ``goal_state`` AND its
    ``deliverables``. The goal must carry at least ``min_goal_chars``
    MEANINGFUL characters — the length is measured AFTER stripping whitespace,
    so a goal of 200 spaces is refused — this floor guards against an empty
    goal field, nothing more; it is not a plannability test on its own. The
    track must ALSO have at least one deliverable: the rubric judges
    deliverables directly (axes 3 and 5), and a thick goal with zero
    deliverables cannot answer either one. Either gap raises
    :class:`PlanRefusal` (thin goal, or zero deliverables — see its
    docstring): never silently passed to a panel that cannot judge it, and
    never a silent refusal without a reason.
    """
    if doc_text is not None:
        return PlanSource(
            plan_text=doc_text,
            source="doc",
            ignored_goal=bool((goal_state or "").strip()),
        )
    goal = (goal_state or "").strip()
    if len(goal) < min_goal_chars:
        raise PlanRefusal.thin_goal(len(goal), min_goal_chars)
    deliverables = deliverables or []
    if not deliverables:
        raise PlanRefusal.no_deliverables(track_id)
    plan_text = _compose_goal_and_deliverables_plan(goal, deliverables)
    return PlanSource(plan_text=plan_text, source="goal")


def _format_deliverable_field(meta: dict, key: str) -> str:
    """Render one metadata field for the plan text: the value when present, an
    explicit "(missing...)" marker when it is not — a panelist must be able to
    tell "this deliverable has no task_class" from "this line was omitted",
    since only the first is a real gap the rubric should flag."""
    value = meta.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return f"{key}: (missing — not set on this deliverable)"
    return f"{key}: {value}"


def _format_deliverable_for_plan(deliverable: dict) -> str:
    """Render one deliverable record as a rubric-readable block: id,
    output_kind, title, status always; task_class and routing_floor from the
    deliverable's metadata when present, explicitly marked missing when not
    (see ``_format_deliverable_field``) — the rubric (axes 3/5) needs to see
    the difference, not have it silently disappear."""
    meta = deliverable.get("metadata") or {}
    title = deliverable.get("title") or "(missing — not set on this deliverable)"
    lines = [
        f"- id: {deliverable.get('deliverable_ref', '-')}",
        f"  output_kind: {deliverable.get('output_kind', '-')}",
        f"  title: {title}",
        f"  status: {deliverable.get('derived_status', '-')}",
        f"  {_format_deliverable_field(meta, 'task_class')}",
        f"  {_format_deliverable_field(meta, 'routing_floor')}",
    ]
    return "\n".join(lines)


def _compose_goal_and_deliverables_plan(goal: str, deliverables: list[dict]) -> str:
    """Compose the plan text handed to the panel from the track's goal_state
    AND its deliverables, so rubric axes 3 (deliverables, scoped/task_class)
    and 5 (routing FLOOR per deliverable) have something to judge — before
    this, only the goal text reached the panel and those axes were
    structurally unanswerable regardless of how many deliverables existed.
    """
    blocks = "\n".join(_format_deliverable_for_plan(d) for d in deliverables)
    return (
        f"{goal}\n\n"
        f"----- DELIVERABLES ({len(deliverables)}) -----\n"
        f"{blocks}\n"
        "----- END DELIVERABLES -----\n"
    )


def cmd_plan_gate_seed(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir(args.state_dir)
    track = tracks_lib.get_track(state_dir, args.track_id, args.project_id)
    if not track:
        print(f"track not found: {args.track_id!r} (project {args.project_id!r})", file=sys.stderr)
        return 1
    if not _seed_plan_blocker(state_dir, args.track_id, args.project_id):
        print(
            "plan-gate schema absent (need track_open_items + tracks.derived_status); "
            "apply migrations 0022/0028 first",
            file=sys.stderr,
        )
        return 1
    print(
        f"Seeded plan-first blocker {_plan_blocker_oi(args.track_id)} — "
        f"track {args.track_id} is blocked until the plan panel passes"
    )
    return 0


# The outcome of a run the operator's provider switch refused before anything was
# dispatched: a seat panel below its floor, a --panel-seats naming a switched-off
# seat, or a switched-off tiebreaker. No round is booked and the track stays blocked.
PLAN_GATE_SWITCH_REFUSED = "REFUSED_PROVIDER_SWITCHED_OFF"


@dataclass
class PlanGateRunResult:
    """Structured outcome of one ``run_plan_gate_for_track`` call.

    The single execution path fills this once; ``cmd_plan_gate_run`` renders it
    for the interactive single-track command and ``cmd_plan_gate_batch``
    consumes it in a loop. ``exit_code`` is the single-track exit code (0 PASS,
    2 REVISE/refused/still-blocked, 1 infra error, 4 refused by the provider
    switch); ``outcome`` is the batch bucket (PASS / REVISE / REFUSED_THIN /
    REFUSED_NO_DELIVERABLES / REFUSED_PROVIDER_SWITCHED_OFF / ERROR).
    """
    track_id: str
    project_id: str
    exit_code: int
    outcome: str
    decision: str = ""
    seats: int = 0
    variant: str = ""
    chosen_by: str = ""
    gov_trace: str = ""
    plan_source: str = ""
    plan_source_info: dict = field(default_factory=dict)
    ignored_goal: bool = False
    resolved: bool = False
    derived_status: Optional[str] = None
    still_blocked: bool = False
    thin_length: Optional[int] = None
    thin_threshold: Optional[int] = None
    error: str = ""
    result: Optional[dict] = None
    stderr_lines: list = field(default_factory=list)
    stdout_text: list = field(default_factory=list)
    stdout_json: Optional[str] = None


def _record_stop_open_items(
    state_dir, *, track_id, project_id, seat_verdicts, round_number, stderr_lines,
) -> None:
    """Punt 9: the seat's findings on this plan version become open items.

    They land in the central state dir the command already resolved (never a
    CWD store). Best-effort: no central state dir means nothing is recorded,
    and that is said on stderr; the gate result still stands.
    """
    import plan_gate_tiebreaker

    findings = plan_gate_tiebreaker.seat_findings(seat_verdicts)
    oi_state_dir = plan_gate_tiebreaker.open_items_state_dir_from(state_dir)
    if oi_state_dir is None:
        if findings:
            stderr_lines.append(
                "WARNING: no central state dir resolved; the STOP findings "
                f"for track {track_id} were NOT recorded as open items."
            )
        return
    recorded = plan_gate_tiebreaker.remaining_findings_to_open_items(
        track_id=track_id, project_id=project_id, findings=findings,
        dispatch_id=f"plan-tiebreak-{track_id}-{round_number}",
        state_dir=oi_state_dir,
    )
    if recorded:
        stderr_lines.append(
            f"  STOP: recorded {len(recorded)} open item(s) from the seat's "
            f"findings on this plan version."
        )


def _call_tiebreaker(
    *, doc_path, doc_text, track_id, project_id, round_number, seat_verdicts,
    data_dir, seat_timeout, tb_cfg, stderr_lines,
):
    """Call the tiebreaker once: ``(result, None)``, or ``(None, failure)`` on a loud failure.

    ``failure`` holds the ``exit_code``, ``outcome`` and ``error`` of the run's
    result; the reason is also on ``stderr_lines``. Every failure keeps the track
    blocked, and none of them is a decision:
      - the provider switch refused the tiebreaker before any call
        (``PLAN_GATE_SWITCH_REFUSED``, exit 4);
      - the lane delivered no answer (OI-1219), exit 1;
      - the answer failed the strict contract, exit 1;
      - anything else the tiebreaker raised, exit 1.
    """
    import plan_gate_tiebreaker

    try:
        result = plan_gate_tiebreaker.run_tiebreaker(
            doc_path,
            doc_text=doc_text,
            track_id=track_id, project_id=project_id,
            round_number=round_number,
            seat_verdicts=seat_verdicts,
            data_dir=data_dir,
            timeout_seconds=seat_timeout,
            config=tb_cfg,
        )
    except plan_gate_tiebreaker.TiebreakerSwitchedOffError as exc:
        stderr_lines.append(str(exc))
        return None, {
            "exit_code": provider_switch.EXIT_PROVIDER_SWITCHED_OFF,
            "outcome": PLAN_GATE_SWITCH_REFUSED, "error": str(exc),
        }
    except plan_gate_tiebreaker.TiebreakerNoAnswerError as exc:
        # OI-1219: the lane delivered no answer (a governance-synthesized
        # report: timeout / error / no report file). This is NOT a parse
        # failure — there was no model decision to parse. The reason names the
        # lane status so the operator sees the cause, not the parser.
        stderr_lines.append(
            f"plan-gate tiebreaker: the lane delivered no answer "
            f"(status={exc.status}); the track stays blocked. The governance "
            f"layer synthesized the report (no worker authored one: timeout, "
            f"error, or no report file), so there is no model decision to parse."
        )
        return None, {
            "exit_code": 1, "outcome": "ERROR",
            "error": (
                f"tiebreaker lane delivered no answer (status={exc.status}); "
                "the track stays blocked"
            ),
        }
    except plan_gate_tiebreaker.TiebreakerParseError as exc:
        stderr_lines.append(
            f"plan-gate tiebreaker FAILED to parse the decision: {exc}. "
            "The track stays blocked. The model's answer did not satisfy the "
            "strict contract (binary START/STOP, at most one change, no "
            f"findings list). Raw output:\n{(exc.raw or '')[:1200]}"
        )
        return None, {
            "exit_code": 1, "outcome": "ERROR",
            "error": "tiebreaker parse failure; the track stays blocked",
        }
    except Exception as exc:
        stderr_lines.append(f"plan-gate tiebreaker failed: {exc}")
        return None, {
            "exit_code": 1, "outcome": "ERROR", "error": f"plan-gate tiebreaker failed: {exc}",
        }
    return result, None


def _run_tiebreaker_for_track(
    *,
    state_dir,
    track_id,
    project_id,
    doc_path,
    doc_text,
    data_dir,
    seat_ledger_path,
    tb_cfg,
    round_number,
    seat_timeout,
    repo_root,
    gov_trace,
    plan_source,
    plan_source_info,
    ignored_goal,
    plan_hash,
    seat_verdicts,
    seat_round,
    stderr_lines,
    stdout_text,
) -> PlanGateRunResult:
    """Run the single tiebreaker round and resolve the blocker either way.

    Called by ``run_plan_gate_for_track`` — the ONE shared path both the
    single-track command and the batch loop drive — once the stop-rule
    threshold is reached over plan versions (P2). It reads the latest plan
    version (``doc_text``, sha256 ``plan_hash``) and the seat's verdict on it
    (``seat_verdicts``). ``seat_round`` is that seat round's result when it ran
    in this same invocation, else None; ``stderr_lines`` and ``stdout_text`` are
    the caller's, so the seat round's output and this round's land in one run.
    The tiebreaker's outcome is binary:
      START -> clear the gate (the plan is good enough to build), with a
               ``resolution_reason`` that names the tiebreaker model + round.
      STOP  -> record the seat's findings on this plan version as open items
               (punt 9), then clear the blocker with a ``resolution_reason``
               that names the tiebreaker model + round + outcome. A blocker may
               not vanish without a reason since #1511; both outcomes carry one.

    A ``TiebreakerParseError`` (no fence, wrong outcome, a findings list, more
    than one change) is a loud failure: exit 1, the track stays blocked, the
    operator sees the raw model output. We never silently fill in a decision.
    A tiebreaker whose provider the operator switched off refuses before any
    call (``PLAN_GATE_SWITCH_REFUSED``, exit 4); the track stays blocked.
    """
    import plan_gate_panel
    import plan_gate_tiebreaker

    stdout_json: Optional[str] = None

    # Captured BEFORE the tiebreaker touches anything: the panel round's
    # decision_ref (if any) is what the tiebreak payload below supersedes.
    # Best-effort — a failed read just means the tiebreak payload carries no
    # inherited history, never a hard dependency for the gate itself.
    previous_decision_ref: Optional[str] = None
    try:
        pre_track = tracks_lib.get_track(state_dir, track_id, project_id)
        previous_decision_ref = (pre_track or {}).get("decision_ref")
    except Exception:  # vnx-silent-except: reading prior decision_ref is best-effort context only
        previous_decision_ref = None

    def _find_tiebreak_report_path() -> Optional[str]:
        """The tiebreak report's own filename (no ``.md``), or ``None``.

        ``run_tiebreaker`` generates its own dispatch id internally
        (``plan-tiebreak-<track_id>-<8-hex>``) and does not return it, so the
        actual report file is discovered post-hoc the same way the backfill
        script does: youngest matching file by mtime wins. The hash suffix is
        validated (8 lowercase hex chars) so a track_id that is itself a
        prefix of another track_id (e.g. ``foo`` vs ``foo-bar``) cannot match
        the wrong track's report.
        """
        reports_dir = Path(data_dir) / "unified_reports"
        if not reports_dir.is_dir():
            return None
        prefix = f"plan-tiebreak-{track_id}-"
        hexdigits = set("0123456789abcdef")
        candidates = []
        for p in reports_dir.glob(f"{prefix}*.md"):
            suffix = p.stem[len(prefix):]
            if len(suffix) == 8 and set(suffix) <= hexdigits:
                candidates.append(p)
        return max(candidates, key=lambda p: p.stat().st_mtime).stem if candidates else None

    def _result(**kw) -> PlanGateRunResult:
        return PlanGateRunResult(
            track_id=track_id, project_id=project_id, seats=0,
            variant="tiebreaker", gov_trace=gov_trace,
            plan_source=plan_source, plan_source_info=plan_source_info,
            ignored_goal=ignored_goal, result=seat_round,
            stderr_lines=stderr_lines, stdout_text=stdout_text,
            stdout_json=stdout_json, **kw,
        )

    result, failure = _call_tiebreaker(
        doc_path=doc_path, doc_text=doc_text, track_id=track_id, project_id=project_id,
        round_number=round_number, seat_verdicts=seat_verdicts, data_dir=data_dir,
        seat_timeout=seat_timeout, tb_cfg=tb_cfg, stderr_lines=stderr_lines,
    )
    if failure is not None:
        return _result(**failure)

    # Record the tiebreaker round in the seat ledger (outcome names the
    # decision so the round history is auditable alongside the seat verdicts).
    # scored_seats=0 is a fact, not a placeholder: no panel seats sat in a
    # tiebreaker round, so this round contributes nothing to the readable-round
    # count the stop-rule reads (OI-1280).
    plan_gate_tiebreaker.record_round(
        seat_ledger_path,
        track_id=track_id, project_id=project_id,
        round_number=round_number,
        outcome=f"tiebreak:{result.outcome}", model=result.model,
        governance_variant="tiebreaker", gov_trace=gov_trace,
        scored_seats=0, plan_sha256=plan_hash,
    )

    # Persist the durable half of the tiebreak decision onto the track — the
    # SAME contract the panel path uses (OI-1190's build_decision_ref /
    # set_decision_ref), but for the tiebreaker outcome. Without this the
    # track's decision_ref keeps showing the last PANEL round (e.g. REVISE)
    # even after a tiebreaker START clears the gate — a reader who only
    # checks decision_ref never sees the actual clearing decision. Written for
    # BOTH START and STOP, and BEFORE _resolve_plan_blocker below so a failed
    # unblock never loses a decision_ref that was already recorded.
    # Best-effort: a decision_ref write must never break the gate it hangs off
    # (same contract as the panel path).
    try:
        tb_payload = plan_gate_panel.build_tiebreak_decision_ref(
            {
                "outcome": result.outcome,
                "model": result.model,
                "round": result.round,
                "required_change": result.required_change,
                "rationale": result.rationale,
                "report_path": _find_tiebreak_report_path(),
            },
            previous_decision_ref=previous_decision_ref,
        )
        tracks_lib.set_decision_ref(
            state_dir, track_id, project_id, tb_payload, actor="system"
        )
    except Exception as exc:  # vnx-silent-except: decision_ref persistence must never break the gate
        stderr_lines.append(
            f"WARNING: could not persist tiebreak decision_ref for track {track_id}: {exc}"
        )

    if result.outcome == plan_gate_tiebreaker.STOP:
        _record_stop_open_items(
            state_dir, track_id=track_id, project_id=project_id,
            seat_verdicts=seat_verdicts, round_number=round_number,
            stderr_lines=stderr_lines,
        )

    # Both START and STOP clear the blocker, with a resolution_reason that
    # names the tiebreaker (which model, which round, which outcome). A blocker
    # may not vanish without a reason since #1511; this path respects that.
    reason = (
        plan_gate_tiebreaker.start_open_items_reason(result)
        if result.outcome == plan_gate_tiebreaker.START
        else plan_gate_tiebreaker.stop_open_items_reason(result)
    )
    try:
        resolved = _resolve_plan_blocker(
            state_dir, track_id, project_id,
            reason=reason, resolver="tiebreaker",
        )
        post = tracks_lib.get_track(state_dir, track_id, project_id)
    except Exception as exc:
        stderr_lines.append(
            f"tiebreaker {result.outcome}, but unblocking track {track_id} "
            f"failed: {exc}. Track state unchanged — investigate before promoting."
        )
        return _result(
            exit_code=1, outcome="ERROR",
            error=f"tiebreaker {result.outcome}, but unblocking failed: {exc}",
        )
    derived = post.get("derived_status") if isinstance(post, dict) else None
    if derived == "blocked":
        stderr_lines.append(
            f"tiebreaker {result.outcome}, but track {track_id} is STILL "
            f"blocked (plan blocker resolved={resolved}; another blocker or hard "
            "dependency remains). Promote stays refused — clear the remaining "
            "blocker first."
        )
        return _result(
            exit_code=2, outcome="PASS", decision=result.outcome,
            resolved=resolved, derived_status=derived, still_blocked=True,
        )

    # Emit a durable plan_gate_pass record so the merge gate recognises this
    # resolution (resolver="run", scope names the tiebreaker, seats=0 because
    # no seats certified this round). Best-effort: surface a warning when the
    # record is not written, never a silent success.
    wrote = _emit_plan_gate_pass_record(
        repo_root=repo_root,
        track_id=track_id, project_id=project_id, resolver="run",
        seats=0, scope=f"tiebreaker:{result.outcome}",
        reason=(
            f"tiebreaker {result.outcome} (model={result.model}, "
            f"round={result.round})"
        ),
        governance_variant="tiebreaker", gov_trace=gov_trace,
    )
    if not wrote:
        stderr_lines.append(
            f"WARNING: plan_gate_pass evidence NOT written for track "
            f"{track_id} (resolver=run, tiebreaker {result.outcome}). "
            "The plan blocker IS resolved, but the durable pass record is "
            "missing - the merge gate may not recognize this pass."
        )

    change_clause = f" required change: {result.required_change!r}." if result.required_change else ""
    stdout_json = json.dumps({
        "decision": "PASS" if result.outcome == plan_gate_tiebreaker.START else "STOP",
        "tiebreaker": {
            "outcome": result.outcome, "model": result.model,
            "round": result.round, "required_change": result.required_change,
            "rationale": result.rationale,
        },
        "resolved": resolved, "derived_status": derived, "seat_round": seat_round,
    }, indent=2)
    stdout_text.append(
        f"tiebreaker {result.outcome} — plan gate cleared by {result.model} "
        f"(round {result.round}).{_plan_blocker_oi(track_id)} "
        f"resolved={resolved}; track derived_status={derived}.{change_clause}"
    )
    return _result(
        exit_code=0, outcome="PASS", decision=result.outcome,
        resolved=resolved, derived_status=derived,
    )


def _deliverable_dispatch_paths(state_dir, project_id: str, track_id: str) -> list[str]:
    """The ``dispatch_paths`` the track's deliverables carry, in order, without repeats.

    Both read paths of the deliverable plane (the view and its fallback) need
    ``dispatches.output_ref``; a store without that column predates the plane
    and holds no deliverable to read paths from.
    """
    conn = _db_conn(state_dir)
    try:
        if not _has_col(conn, "dispatches", "output_ref"):
            return []
    finally:
        conn.close()
    paths: list[str] = []
    for record in _fetch_deliverable_records(state_dir, project_id, track_id, include_metadata=True):
        for path in (record.get("metadata") or {}).get("dispatch_paths") or []:
            if isinstance(path, str) and path.strip() and path.strip() not in paths:
                paths.append(path.strip())
    return paths


def _profile_panel_inputs(project_id):
    """``(plan_gate_seats, "<profile> (<source>)")`` from the gate profile (gate-profiel P4).

    ``plan_gate_seats`` is None when the profile contributes nothing (``standard``, unset,
    or an operator value on the field's own key). The label is None while the key is not set
    at all, so the trace of an unconfigured project stays what it was. A malformed profile raises
    ``GateProfileConfigError``: the plan-gate refuses rather than run on a default.
    """
    import gate_profile

    resolution = gate_profile.resolve(project_id)
    seats = gate_profile.value("plan_gate_seats", project_id, resolution=resolution)
    if resolution.source in ("default", "unset"):
        return seats, None
    return seats, f"{resolution.profile} ({resolution.source})"


def _panel_gov_trace(variant, composition, switched) -> str:
    """The ``gov_trace`` of one composition: weight, seats, why, profile, left-out seats."""
    labels = ", ".join(s["label"] for s in composition.seats)
    trace = f"weight={variant} -> {len(composition.seats)} seat(s) by {composition.chosen_by} ({labels})"
    if composition.chosen_by == "operator":
        trace += f"; OVERRIDES the default seat {composition.default_label}"
    elif composition.second_seat:
        trace += f"; both seats from the start ({composition.second_seat})"
    elif composition.escalation is not None:
        trace += f"; {composition.escalation['label']} reads on BLOCK"
    elif len(composition.seats) > 1:
        trace += "; both seats from the start (gate profile)"
    if composition.profile:
        trace += f"; profile={composition.profile}"
    if switched.left_out:
        trace += f"; {switched.note()}"
    return trace


def _derive_panel_weight(
    *, panel_seats, dispatch_paths, task_class, irreversible, deliverable_paths=None,
    project_id=None,
):
    """Derive the panel composition for one run, and the governance variant for its trace.

    Shared by ``run_plan_gate_for_track`` (the real gate) and the batch
    ``--dry-run`` preview so the two can never disagree about the seats. Since
    P2 (operator decision 2026-10-17) the variant no longer sizes the panel: a
    run uses the configured default seat, plus the escalation seat on a BLOCK,
    or exactly the seats an operator names with ``--panel-seats``
    (``plan_gate_panel.compose_panel``). Since P1 the escalation seat also sits
    from the start when the paths fall in the schema, security or an
    irreversible class (``plan_gate_panel.second_seat_from_start``): the
    run's ``--dispatch-paths``, or, when the run names none, what the
    ``deliverable_paths`` callable returns (read only then). The variant stays in the trace and the round record so the
    history stays readable. The operator's provider switch then removes every
    seat whose family is switched off for ``project_id`` (the track's project,
    ``plan_gate_panel.apply_provider_switch``): the seats and the trace are the
    seats that remain, the trace names the left-out ones, and ``switched``
    carries the result, including the refusal when the run may not go. Returns
    a dict (panel, escalation, quorum, variant, chosen_by, gov_trace, seats,
    switched). Raises on an invalid config or an unknown seat label — fail-loud,
    the same contract as the single-run path.
    """
    import plan_gate_panel
    import smart_router

    paths = _split_dispatch_paths(dispatch_paths) or None
    # derive_variant reads no configuration, so an unreadable
    # VNX_DEFAULT_REVIEW_STACK (a review-gate setting this path never uses)
    # cannot fail a plan-gate.
    gov = smart_router.derive_variant(
        dispatch_paths=paths,
        task_class=task_class,
        irreversible=bool(irreversible),
    )
    requested = [s.strip() for s in (panel_seats or "").split(",") if s.strip()]
    if not paths and deliverable_paths is not None:
        second_seat_paths = list(deliverable_paths())
    else:
        second_seat_paths = paths or []
    profile_seats, profile_label = _profile_panel_inputs(project_id)
    switched = plan_gate_panel.apply_provider_switch(
        plan_gate_panel.compose_panel(
            requested or None, dispatch_paths=second_seat_paths,
            profile_seats=profile_seats, profile=profile_label,
        ),
        project_id=project_id,
    )
    composition = switched.composition
    gov_trace = _panel_gov_trace(gov.variant, composition, switched)
    return {
        "panel": composition.seats,
        "escalation": composition.escalation,
        "quorum": composition.quorum,
        "variant": gov.variant,
        "chosen_by": composition.chosen_by,
        "gov_trace": gov_trace,
        "seats": len(composition.seats),
        "switched": switched,
    }


def _switch_refused(track_id, project_id, message, stderr_lines) -> PlanGateRunResult:
    """A run the provider switch refused before anything was dispatched.

    Exit 4 (``EXIT_PROVIDER_SWITCHED_OFF``) with the refusal on stderr and as the
    error. No seat ran and no round was booked, so the track stays blocked and the
    next run, after the operator re-enabled the provider, starts clean.
    """
    stderr_lines.append(message)
    return PlanGateRunResult(
        track_id=track_id, project_id=project_id,
        exit_code=provider_switch.EXIT_PROVIDER_SWITCHED_OFF, outcome=PLAN_GATE_SWITCH_REFUSED,
        error=message, stderr_lines=stderr_lines,
    )


def _panel_weight_lines(weight) -> list[str]:
    """The run-output lines of a panel composition: the trace, then one line per
    seat the provider switch left out, with its full decision."""
    import plan_gate_panel

    seats_label = "override" if weight["chosen_by"] == "operator" else "seats"
    lines = [f"plan-gate {seats_label}: {weight['gov_trace']}."]
    for seat in weight["switched"].left_out:
        lines.append(
            f"plan-gate {plan_gate_panel.SWITCHED_OFF_NOTE}: {seat['label']} "
            f"({seat['role']}): {seat['detail']}"
        )
    return lines


def _resolve_gate_plan_source(
    *, doc, track, state_dir, project_id, track_id, min_goal_chars,
    stderr_lines, error,
):
    """Resolve the plan text one gate run reviews, and say where it came from.

    ``--doc`` wins explicitly over the track's ``goal_state``; without ``--doc``
    the plan is the ``goal_state`` PLUS the track's deliverables (the
    deliverables are fetched here, not inside ``resolve_plan_source``, which
    stays a plain DB-free function — same contract as ``goal_state`` arriving
    already read from ``track``).

    Returns the finished ``PlanGateRunResult`` when no plan source can be
    resolved: a missing or unreadable doc goes through the caller's ``error``
    (exit 1, outcome ERROR, an infra failure and never a weight decision), and a
    ``PlanRefusal`` carries its own exit 2 with ``REFUSED_NO_DELIVERABLES`` or
    ``REFUSED_THIN`` plus the measured length and the threshold. Otherwise it
    returns ``(plan_text, source, ignored_goal, deliverables, plan_source_info)``.

    ``stderr_lines`` is the caller's own list, so the refusal message and the
    source note land on it in the order they always did.
    """
    source = "goal"
    ignored_goal = False
    doc_path: Optional[Path] = None
    deliverables: list = []
    if doc:
        doc_path = Path(doc)
        if not doc_path.is_file():
            return error(f"plan doc not found: {doc_path}")
        # An unreadable doc is an infra error, never a weight decision.
        try:
            plan_text = doc_path.read_text(encoding="utf-8")
        except OSError as exc:
            return error(f"plan doc unreadable: {doc_path}: {exc}")
        source = "doc"
        ignored_goal = bool((track.get("goal_state") or "").strip())
    else:
        deliverables = _fetch_deliverable_records(
            state_dir, project_id, track_id, include_metadata=True,
        )
        try:
            resolved = resolve_plan_source(
                doc_text=None,
                goal_state=track.get("goal_state"),
                deliverables=deliverables,
                min_goal_chars=min_goal_chars,
                track_id=track_id,
            )
        except PlanRefusal as exc:
            stderr_lines.append(str(exc))
            outcome = "REFUSED_NO_DELIVERABLES" if exc.kind == "no_deliverables" else "REFUSED_THIN"
            return PlanGateRunResult(
                track_id=track_id, project_id=project_id, exit_code=2,
                outcome=outcome, error=str(exc),
                thin_length=exc.length, thin_threshold=exc.threshold,
                stderr_lines=stderr_lines,
            )
        plan_text = resolved.plan_text

    if source == "doc":
        note = f"plan-gate source: doc {doc_path}"
        if ignored_goal:
            note += " (track goal_state ignored)"
        stderr_lines.append(note)
    else:
        stderr_lines.append(
            f"plan-gate source: track goal_state + {len(deliverables)} deliverable(s) "
            f"({len(plan_text.strip())} chars total)"
        )

    plan_source_info = {"source": source, "ignored_goal": ignored_goal}
    if source == "doc":
        plan_source_info["doc_path"] = str(doc_path)
    else:
        plan_source_info["goal_chars"] = len((track.get("goal_state") or "").strip())
        plan_source_info["deliverable_count"] = len(deliverables)
    return plan_text, source, ignored_goal, deliverables, plan_source_info


def _append_verdict_text(stdout_text: list, result: dict) -> None:
    """Append the human verdict text of one panel result to ``stdout_text``.

    The decision with its tally, the truncation warning when the gate read only
    part of the document (a verdict on an incomplete plan must say so), the
    panel's rationale, then one line per seat — its verdict, or NO-VERDICT when
    the lane never answered — with every blocking finding under it.
    ``result["panelists"]`` is ``run_panel``'s own list.
    """
    s = result["summary"]
    stdout_text.append(
        f"Plan gate: {result['decision']}  "
        f"({s['pass_count']} pass / {s['revise_count']} revise / {s['block_count']} block)"
    )
    trunc = result.get("doc_truncation") or {}
    if trunc.get("truncated"):
        pct = 100.0 * trunc["kept_chars"] / trunc["original_chars"]
        stdout_text.append(
            f"  ** PLAN DOC TRUNCATED: gate read {trunc['kept_chars']} of "
            f"{trunc['original_chars']} chars ({pct:.1f}%) — this verdict may be based "
            "on an incomplete plan **"
        )
    stdout_text.append(f"  {s['rationale']}")
    for p in result["panelists"]:
        mark = p["verdict"].upper() if p["dispatched"] else "NO-VERDICT"
        detail = p.get("rationale") or p.get("error") or ""
        stdout_text.append(f"  - {p['label']:16} {mark}  {detail}")
        for finding in p.get("blocking_findings", []):
            stdout_text.append(f"      · {finding}")


def _append_planning_gaps_text(stdout_text: list, gaps: list) -> None:
    """Append the planning-gap lines next to the verdict (B9), one per gap.

    Reporting only: ``plan_gaps.find`` never changes the verdict or the exit
    code. A clean, readable doc + store says ``planning_gaps: none`` so an
    operator can tell "checked, clean" from "not checked" — an unreadable doc or
    store is itself one ``unknown`` gap, never silence.
    """
    if not gaps:
        stdout_text.append("planning_gaps: none")
        return
    for gap in gaps:
        subject = gap.get("deliverable") or gap.get("label") or "-"
        stdout_text.append(f"planning_gap {gap['kind']} {subject}: {gap['detail']}")


def _persist_decision_ref(state_dir, track_id, project_id, result, stderr_lines) -> None:
    """Persist the durable half of the plan decision onto the track (OI-1190).

    The report path(s) + the rejected alternatives with their reasons, so the
    decision is findable from the track. Written for EVERY outcome
    (PASS/REVISE/BLOCK/INFRA_FAIL), not just PASS: a REVISE/BLOCK is exactly when
    the rejected alternatives matter most. Best-effort: a decision_ref write must
    never break the gate it hangs off (same contract as
    ``_emit_plan_gate_pass_record``).
    """
    import plan_gate_panel

    try:
        payload = plan_gate_panel.build_decision_ref(
            result["decision"], result["panelists"], source="plan-gate"
        )
        tracks_lib.set_decision_ref(
            state_dir, track_id, project_id, payload, actor="system"
        )
    except Exception as exc:  # vnx-silent-except: decision_ref persistence must never break the gate
        stderr_lines.append(
            f"WARNING: could not persist decision_ref for track {track_id}: {exc}"
        )


def _record_plan_gate_pass(
    *, repo_root, track_id, project_id, resolved, seats, scope, weight, stderr_lines,
) -> None:
    """Write the durable ``plan_gate_pass`` record for a PASS that clears the gate.

    A PASS that CLEARS is a real pass: the hash-chained record carries
    resolver="run" and the seat count + derived weight (scope=governance
    variant) that certified it. Before this, only ``plan-gate attest`` ever
    wrote a record, so the ledger was all-attest and the effectiveness probe
    read every gate as manually overridden even when the panel had actually
    converged.

    Nothing is written when the blocker did not resolve (``resolved`` false:
    another blocker or a hard dependency still holds the track). A record the
    ledger refused is reported on ``stderr_lines`` and never raised — the
    blocker IS resolved either way, and the missing evidence is the merge
    gate's problem, not the run's.
    """
    if not resolved:
        return
    wrote = _emit_plan_gate_pass_record(
        repo_root=repo_root, track_id=track_id, project_id=project_id,
        resolver="run", seats=seats, scope=scope,
        reason=weight["gov_trace"],
        governance_variant=scope, gov_trace=weight["gov_trace"],
    )
    if not wrote:
        stderr_lines.append(
            f"WARNING: plan_gate_pass evidence NOT written for track "
            f"{track_id} (resolver=run, seats={seats}, scope={scope}). "
            "The plan blocker IS resolved, but the durable pass record is "
            "missing - the merge gate may not recognize this pass."
        )


def run_plan_gate_for_track(
    *,
    state_dir,
    track_id,
    project_id,
    doc=None,
    panel_seats=None,
    seat_timeout=None,
    dispatch_paths=None,
    task_class=None,
    irreversible=False,
    repo_root=None,
    data_dir=None,
    min_goal_chars=None,
) -> PlanGateRunResult:
    """Execute the plan-first gate for ONE track and return a structured result.

    This is the single implementation the interactive ``plan-gate run`` and the
    ``plan-gate batch`` loop both call — a batch that ran its own copy would
    drift from the single command within a week. Rendering (stderr lines, stdout
    text, stdout json) is built here so ``cmd_plan_gate_run`` stays a thin
    renderer and the batch reads the same result object.

    One run (P2): a plan version without a read seat round gets its seat round;
    when that round does not PASS and ``max_rounds`` versions are now read, the
    tiebreaker decides in the same run. A version already read goes straight to
    the tiebreaker at the threshold and, below it, must change first
    (``plan_gate_tiebreaker.route_plan_gate``).
    """
    import plan_gate_panel

    state_dir = Path(state_dir)
    stderr_lines: list = []
    stdout_text: list = []
    stdout_json: Optional[str] = None

    def _error(message: str, *, exit_code: int = 1, outcome: str = "ERROR") -> PlanGateRunResult:
        stderr_lines.append(message)
        return PlanGateRunResult(
            track_id=track_id, project_id=project_id, exit_code=exit_code,
            outcome=outcome, error=message, stderr_lines=stderr_lines,
        )

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if not track:
        return _error(f"track not found: {track_id!r} (project {project_id!r})")

    if min_goal_chars is None:
        min_goal_chars = plan_gate_panel.load_goal_min_chars()
    if data_dir is None:
        data_dir = os.environ.get("VNX_DATA_DIR") or str(Path(state_dir).parent)

    # Resolve the plan source: --doc wins explicitly over the track's goal_state;
    # without --doc the plan is the goal_state PLUS the track's deliverables.
    resolved_source = _resolve_gate_plan_source(
        doc=doc, track=track, state_dir=state_dir, project_id=project_id,
        track_id=track_id, min_goal_chars=min_goal_chars,
        stderr_lines=stderr_lines, error=_error,
    )
    if isinstance(resolved_source, PlanGateRunResult):
        return resolved_source
    plan_text, source, ignored_goal, deliverables, plan_source_info = resolved_source
    # The panel and the tiebreaker take the doc path, not the doc text; the helper
    # resolved what to READ from it, this is the same Path it built.
    doc_path = Path(doc) if doc else None

    try:
        weight = _derive_panel_weight(
            panel_seats=panel_seats, dispatch_paths=dispatch_paths,
            task_class=task_class, irreversible=irreversible, project_id=project_id,
            deliverable_paths=lambda: _deliverable_dispatch_paths(state_dir, project_id, track_id),
        )
    except Exception as exc:
        return _error(f"plan-gate run failed: {exc}")

    panel, variant = weight["panel"], weight["variant"]
    stderr_lines.extend(_panel_weight_lines(weight))

    def _run_result(**kw) -> PlanGateRunResult:
        return PlanGateRunResult(
            track_id=track_id, project_id=project_id, seats=len(panel),
            variant=variant, chosen_by=weight["chosen_by"], gov_trace=weight["gov_trace"],
            plan_source=source, plan_source_info=plan_source_info,
            ignored_goal=ignored_goal, stderr_lines=stderr_lines,
            stdout_text=stdout_text, stdout_json=stdout_json, **kw,
        )

    # Stop-rule over plan versions (punten 7-9, P2). Rounds count per plan
    # version: the sha256 of the plan text on each round record, read back from
    # the seat ledger (the existing plan-gate state), so a restart still sees
    # them. A version with no read seat round gets its seat round first; the
    # tiebreaker decides once max_rounds versions were read without a PASS, in
    # the same run as the seat round that reached the threshold. The batch drives
    # this same path, so it inherits the rule — not a second implementation.
    import plan_gate_tiebreaker

    seat_ledger_path = plan_gate_panel._resolve_seat_ledger_path(data_dir)
    tb_cfg = plan_gate_tiebreaker.load_tiebreaker_config()
    plan_hash = plan_gate_tiebreaker.plan_sha256(plan_text)
    versions = plan_gate_tiebreaker.plan_versions(seat_ledger_path, track_id, project_id)
    route = plan_gate_tiebreaker.route_plan_gate(
        versions, plan_hash, max_rounds=tb_cfg["max_rounds"],
    )
    rounds_done = plan_gate_tiebreaker.read_round_count(seat_ledger_path, track_id, project_id)
    stderr_lines.append(f"plan-gate rounds: {route.rationale}.")

    def _tiebreaker(round_number, seat_verdicts, seat_round=None) -> PlanGateRunResult:
        stderr_lines.append(f"plan-gate stop-rule: the tiebreaker decides (model={tb_cfg['model']}).")
        return _run_tiebreaker_for_track(
            state_dir=state_dir, track_id=track_id, project_id=project_id,
            doc_path=doc_path, doc_text=plan_text, data_dir=data_dir,
            seat_ledger_path=seat_ledger_path, tb_cfg=tb_cfg,
            round_number=round_number, seat_timeout=seat_timeout,
            repo_root=repo_root, gov_trace=weight["gov_trace"],
            plan_source=source, plan_source_info=plan_source_info,
            ignored_goal=ignored_goal, plan_hash=plan_hash,
            seat_verdicts=seat_verdicts, seat_round=seat_round,
            stderr_lines=stderr_lines, stdout_text=stdout_text,
        )

    if route.action == plan_gate_tiebreaker.ROUTE_TIEBREAKER:
        return _tiebreaker(rounds_done + 1, route.seat_verdicts)
    if route.action == plan_gate_tiebreaker.ROUTE_PLAN_UNCHANGED:
        return _run_result(
            exit_code=2, outcome="REVISE", decision="PLAN_UNCHANGED", error=route.rationale,
        )
    if weight["switched"].refusal:  # the seat round would run: refuse before any dispatch
        return _switch_refused(track_id, project_id, weight["switched"].refusal, stderr_lines)

    try:
        result = plan_gate_panel.run_panel(
            doc_path=doc_path,
            doc_text=plan_text,
            track_id=track_id, project_id=project_id, data_dir=data_dir,
            panel=panel, escalation_seat=weight["escalation"], quorum=weight["quorum"],
            timeout_seconds=seat_timeout, switched_off_seats=weight["switched"].left_out,
        )
    except Exception as exc:
        return _error(f"plan-gate run failed: {exc}")

    # Record this seat round in the seat ledger for EVERY non-PASS outcome (a
    # PASS clears the gate; no further round is needed). Best-effort: a failed
    # record must never break the gate (same contract as the seat records).
    # The record carries the plan's hash and what the seats said (P2), and how
    # many seats actually READ the plan (OI-1280): a round nobody read is no
    # plan version for the stop-rule.
    seat_verdicts = plan_gate_panel.seat_verdicts_of(result.get("panelists") or [])
    scored_seats = plan_gate_panel.count_scoring_seats(result.get("panelists") or [])
    if result["decision"] != "PASS":
        plan_gate_tiebreaker.record_round(
            seat_ledger_path,
            track_id=track_id, project_id=project_id,
            round_number=rounds_done + 1, outcome=plan_gate_tiebreaker.SEAT_ROUND_OUTCOME,
            governance_variant=variant, gov_trace=weight["gov_trace"],
            scored_seats=scored_seats, plan_sha256=plan_hash, seat_verdicts=seat_verdicts,
        )

    # OI-1190: persist the durable half of the plan decision onto the track.
    _persist_decision_ref(state_dir, track_id, project_id, result, stderr_lines)

    # Build the verdict output (both forms) BEFORE resolving the blocker, so the
    # verdict is rendered even when the resolution below fails or the track is
    # still blocked. The planning gaps ride along; they never alter the verdict.
    gaps = plan_gaps.find(doc_path, track_id, project_id, state_dir)
    out = dict(result)
    out["plan_source"] = plan_source_info
    out["planning_gaps"] = gaps
    stdout_json = json.dumps(out, indent=2)

    _append_verdict_text(stdout_text, result)
    _append_planning_gaps_text(stdout_text, gaps)

    if result["decision"] == "PASS":
        # A PASS verdict only counts as "unblocked" if the track actually reconciled
        # away from blocked. If a second blocker (a hard dependency, another OI) or a
        # schema gap leaves it blocked, say so — never claim unblocked dishonestly. A
        # DB/reconciler failure here returns a defined exit code, not a crash.
        summary = result["summary"]
        panel_reason = (
            f"{result['decision']} ({summary['pass_count']} pass / "
            f"{summary['revise_count']} revise / {summary['block_count']} block, "
            f"{len(panel)} seats)"
        )
        try:
            resolved = _resolve_plan_blocker(
                state_dir, track_id, project_id,
                reason=panel_reason, resolver="panel",
            )
            post = tracks_lib.get_track(state_dir, track_id, project_id)
        except Exception as exc:
            return _error(
                f"PASS verdict, but unblocking track {track_id} failed: {exc}. "
                "Track state unchanged — investigate before promoting.",
            )
        derived = post.get("derived_status") if isinstance(post, dict) else None
        if derived == "blocked":
            stderr_lines.append(
                f"PASS verdict, but track {track_id} is STILL blocked "
                f"(plan blocker resolved={resolved}; another blocker or hard dependency "
                "remains). Promote stays refused — clear the remaining blocker first."
            )
            return _run_result(
                exit_code=2, outcome="PASS", decision=result["decision"],
                resolved=resolved, derived_status=derived, still_blocked=True, result=result,
            )
        _record_plan_gate_pass(
            repo_root=repo_root, track_id=track_id, project_id=project_id,
            resolved=resolved, seats=len(panel), scope=variant, weight=weight,
            stderr_lines=stderr_lines,
        )
        stdout_text.append(
            f"PASS — plan gate cleared. {_plan_blocker_oi(track_id)} "
            f"resolved={resolved}; track derived_status={derived}."
        )
        return _run_result(
            exit_code=0, outcome="PASS", decision=result["decision"],
            resolved=resolved, derived_status=derived, result=result,
        )

    if result["decision"] == "INFRA_FAIL":
        # 0 readable verdicts: no lane reviewed the plan, so there is no plan
        # judgment to act on. This is an infrastructure failure (exit 1, like the
        # other infra errors above) — NOT a content REVISE. "Revise the plan and
        # re-run" would send the operator to fix a plan no lane ever saw. The
        # version stays unread, so the next run gives it its seat round again.
        stderr_lines.append(
            "INFRA_FAIL — plan gate could not run: no lane produced a readable "
            "verdict, so the plan was NOT reviewed. Fix the lanes (see the "
            "per-panelist errors above) and re-run the gate. Track stays blocked."
        )
        return _run_result(
            exit_code=1, outcome="ERROR", decision=result["decision"],
            error="INFRA_FAIL: no readable verdict", result=result,
        )

    # The seat read this plan version without a PASS. When that brings the
    # read versions to max_rounds, the tiebreaker decides now, on this version
    # and this seat's verdict, in the same run (P2).
    after = plan_gate_tiebreaker.route_plan_gate(
        plan_gate_tiebreaker.with_seat_round(
            versions, plan_hash, scored_seats=scored_seats, seat_verdicts=seat_verdicts,
        ),
        plan_hash, max_rounds=tb_cfg["max_rounds"],
    )
    if after.action == plan_gate_tiebreaker.ROUTE_TIEBREAKER:
        stderr_lines.append(f"plan-gate rounds: {after.rationale}.")
        return _tiebreaker(rounds_done + 2, seat_verdicts, seat_round=out)

    stderr_lines.append(
        f"{result['decision']} — plan gate NOT cleared; track stays blocked. "
        "Revise the plan and re-run."
    )
    return _run_result(
        exit_code=2, outcome="REVISE", decision=result["decision"], result=result,
    )


def cmd_plan_gate_run(args: argparse.Namespace) -> int:
    """Run the plan-first panel over a plan; on PASS, resolve the OI-PLAN blocker.

    The plan text comes from ``--doc`` (a file) when given, otherwise from the
    track's ``goal_state`` PLUS its deliverables — the rubric judges
    deliverables directly (scope/task_class, routing FLOOR), so those two axes
    need the deliverables in the reviewed text, not just the goal. A goal under
    ``goal_min_chars`` meaningful characters (whitespace-stripped, configured in
    ``configs/plan_gate_panel.yaml``) is refused loud, and so is a track with
    zero deliverables — never silently passed to a panel it cannot inform,
    never silently dropped. ``--doc`` wins explicitly over goal+deliverables,
    and the output names which source the gate judged.

    Exit codes: 0 = PASS (track unblocked), 2 = REVISE/BLOCK, a too-thin goal,
    or zero deliverables (track stays blocked), 1 = infra error (doc/track
    missing, panel could not run), 4 = refused by the provider switch before
    anything was dispatched (track stays blocked, no round booked).

    This is now a thin renderer over :func:`run_plan_gate_for_track` — the same
    execution path the batch command drives, so the two can never drift.
    """
    result = run_plan_gate_for_track(
        state_dir=_resolve_state_dir(args.state_dir),
        track_id=args.track_id,
        project_id=args.project_id,
        doc=getattr(args, "doc", None),
        panel_seats=getattr(args, "panel_seats", None),
        seat_timeout=getattr(args, "seat_timeout", None),
        dispatch_paths=getattr(args, "dispatch_paths", None),
        task_class=getattr(args, "task_class", None),
        irreversible=bool(getattr(args, "irreversible", False)),
        repo_root=getattr(args, "repo_root", None),
    )
    for line in result.stderr_lines:
        print(line, file=sys.stderr)
    if getattr(args, "json", False) and result.stdout_json is not None:
        print(result.stdout_json)
    elif result.stdout_text:
        for line in result.stdout_text:
            print(line)
    return result.exit_code


def cmd_plan_gate_status(args: argparse.Namespace) -> int:
    state_dir = _resolve_state_dir(args.state_dir)
    track = tracks_lib.get_track(state_dir, args.track_id, args.project_id)
    if not track:
        print(f"track not found: {args.track_id!r} (project {args.project_id!r})", file=sys.stderr)
        return 1
    derived = track.get("derived_status") if isinstance(track, dict) else None

    conn = _db_conn(state_dir)
    try:
        has_resolved = _has_col(conn, "track_open_items", "resolved_at")
        oi = _plan_blocker_oi(args.track_id)
        if _has_col(conn, "track_open_items", "project_id"):
            row = conn.execute(
                "SELECT resolved_at FROM track_open_items "
                "WHERE track_id=? AND project_id=? AND oi_id=? AND link_type='blocks'",
                (args.track_id, args.project_id, oi),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT resolved_at FROM track_open_items "
                "WHERE track_id=? AND oi_id=? AND link_type='blocks'",
                (args.track_id, oi),
            ).fetchone()
    finally:
        conn.close()

    if row is None:
        gate = "not-seeded"
    elif has_resolved and row["resolved_at"]:
        gate = f"passed (resolved {row['resolved_at']})"
    else:
        gate = "open (blocking)"
    print(f"track {args.track_id}: derived_status={derived}  plan-gate={gate}")
    return 0


def cmd_plan_gate_attest(args: argparse.Namespace) -> int:
    """Operator escape-hatch: attest a track's plan gate as passed WITHOUT re-running
    the panel (mirrors `_close_with_attest`'s design for the sibling ops-track case).

    For the class of bug the track-linkage arc fixes: work already shipped, merged,
    and CI-green via an ad-hoc dispatch BEFORE the plan-gate ran. Re-running a
    pre-work plan panel against already-merged work is category-wrong; this is the
    human-gated override.

    Human-gated: --reason AND --approval-id are BOTH required. On success, resolves
    the OI-PLAN-<track_id> blocker via `_resolve_plan_blocker` (which also
    reconciles the track) and emits a `plan_gate_attest` audit event. Never claims a
    clear that didn't happen: a track with no unresolved plan blocker (not seeded,
    or already passed) is reported honestly and exits non-zero; a track still
    blocked by another blocker/dependency after resolving is reported plainly
    (mirrors the honesty in `cmd_plan_gate_run`).
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    reason = (getattr(args, "reason", None) or "").strip()
    approval_id = (getattr(args, "approval_id", None) or "").strip()
    if not reason or not approval_id:
        print(
            "plan-gate attest: --reason and --approval-id are both required "
            "(the operator's gate token). No change made.",
            file=sys.stderr,
        )
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"plan-gate attest: track not found: {track_id!r} (project {project_id!r}). "
            "No change made.",
            file=sys.stderr,
        )
        return 1

    payload: dict[str, Any] = {
        "track_id": track_id,
        "project_id": project_id,
        "action": None,
        "applied": False,
    }

    try:
        resolved = _resolve_plan_blocker(
            state_dir, track_id, project_id,
            reason=reason, resolver="attest", approval_id=approval_id,
        )
    except Exception as exc:
        print(f"plan-gate attest: unexpected error resolving blocker: {exc}", file=sys.stderr)
        return 1

    if not resolved:
        payload["action"] = "noop_not_blocked"
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(f"\nvnx horizon plan-gate attest — {track_id} (project '{project_id}')\n")
            print(
                "  no unresolved plan blocker found (gate not seeded, or already "
                "passed). No change made.\n"
            )
        return 1

    # Audit the operator attestation (reason + approval_id + track_id).
    tracks_lib._emit_track_event(
        state_dir,
        "plan_gate_attest",
        track_id,
        project_id,
        "operator",
        {"reason": reason, "approval_id": approval_id, "track_id": track_id},
    )

    # ADR-030 merge-gate primitive: a repo-committed, hash-chained plan_gate_pass
    # record so the pass is verifiable at PR/merge time (the front link of the
    # requirements-traceability chain). Best-effort, unsigned bootstrap — the
    # runtime event above stays the authoritative audit; this never blocks attest.
    wrote = _emit_plan_gate_pass_record(
        repo_root=getattr(args, "repo_root", None),
        track_id=track_id, project_id=project_id, resolver="attest",
        approval_id=approval_id, reason=reason,
    )
    if not wrote:
        print(
            f"WARNING: plan_gate_pass evidence NOT written for track {track_id} "
            "(resolver=attest). The plan blocker IS resolved, but the durable pass "
            "record is missing - the merge gate may not recognize this attest.",
            file=sys.stderr,
        )

    post = tracks_lib.get_track(state_dir, track_id, project_id)
    derived = post.get("derived_status") if isinstance(post, dict) else None
    payload["action"] = "attested"
    payload["applied"] = True
    payload["derived_status"] = derived

    if derived == "blocked":
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(f"\nvnx horizon plan-gate attest — {track_id} (project '{project_id}')\n")
            print(f"  attested: {reason} (approval={approval_id})")
            print(
                f"  plan blocker resolved={resolved}, but track {track_id} is STILL "
                "blocked (another blocker or hard dependency remains). Clear the "
                "remaining blocker first.\n"
            )
        return 2

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"\nvnx horizon plan-gate attest — {track_id} (project '{project_id}')\n")
        print(f"  attested: {reason} (approval={approval_id})")
        print(f"  plan gate cleared. derived_status={derived}.\n")
    return 0


def cmd_plan_gate_missing_reasons(args: argparse.Namespace) -> int:
    """Read-only audit: list RESOLVED plan-gate blockers that carry no
    ``resolution_reason`` (the rows the pre-fix write path dropped the reason on).

    Never rewrites them — backfilling a reason after the fact is worse than an
    empty one. Lists track-id, project-id and the resolution date so the operator
    can dispose of each row by hand. Exit 0 with an empty list when there is
    nothing to dispose (a clean DB is a success, not a failure).
    """
    state_dir = _resolve_state_dir(args.state_dir)
    conn = _db_conn(state_dir)
    rows: list[dict[str, Any]] = []
    try:
        if not _has_table(conn, "track_open_items"):
            print(
                "plan-gate missing-reasons: track_open_items absent "
                "(apply migrations 0022+0030 first)",
                file=sys.stderr,
            )
            return 1
        if not (
            _has_col(conn, "track_open_items", "resolved_at")
            and _has_col(conn, "track_open_items", "resolution_reason")
        ):
            print(
                "plan-gate missing-reasons: resolution_reason column absent "
                "(apply migration 0030 first)",
                file=sys.stderr,
            )
            return 1
        cur = conn.execute(
            "SELECT track_id, project_id, oi_id, resolved_at, linked_at "
            "FROM track_open_items "
            "WHERE oi_id LIKE ? AND project_id = ? AND resolved_at IS NOT NULL "
            "AND (resolution_reason IS NULL OR TRIM(resolution_reason) = '') "
            "ORDER BY resolved_at ASC",
            (f"{_PLAN_OI_PREFIX}%", (args.project_id or "").strip()),
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    if args.json:
        print(json.dumps({"unreported": rows, "count": len(rows)}, indent=2, default=str))
    elif not rows:
        print("no resolved plan-gate blockers without a resolution_reason")
    else:
        print(
            f"{len(rows)} resolved plan-gate blocker(s) without a resolution_reason:\n"
        )
        for r in rows:
            print(
                f"  {r['track_id']}  (project {r['project_id']})  "
                f"resolved {r['resolved_at']}"
            )
    return 0


def cmd_plan_gate_backfill_reason(args: argparse.Namespace) -> int:
    """Operator disposition: record the missing ``resolution_reason`` on an ALREADY
    resolved OI-PLAN blocker (the rows the pre-fix write path left reasonless).

    Backfill is NOT a resolution — the gate was already cleared. This writes only
    the reason (never ``resolved_at``) and stamps it ``[backfill:<approval-id>]``
    so a later reader can tell it apart from a reason recorded at resolution time
    (``[panel] ...`` / ``[attest:...] ...``).

    Human-gated: --reason AND --approval-id are BOTH required. Refuses a row that
    is NOT resolved (that is ``attest``'s job, named explicitly in the error) and
    a row that ALREADY carries a non-empty reason (overwriting one is
    falsification, not backfill — the existing reason is shown so the operator
    sees what they would erase).
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    reason = (getattr(args, "reason", None) or "").strip()
    approval_id = (getattr(args, "approval_id", None) or "").strip()
    if not reason or not approval_id:
        print(
            "plan-gate backfill-reason: --reason and --approval-id are both "
            "required (the operator's gate token). No change made.",
            file=sys.stderr,
        )
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"plan-gate backfill-reason: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 1

    conn = _db_conn(state_dir)
    try:
        if not plan_scope.plan_gate_supported(conn):
            print(
                "plan-gate backfill-reason: plan-gate schema absent "
                "(need track_open_items + tracks.derived_status); apply migrations "
                "0022/0028/0030 first",
                file=sys.stderr,
            )
            return 1
        oi = _plan_blocker_oi(track_id)
        row = conn.execute(
            "SELECT resolved_at, resolution_reason FROM track_open_items "
            "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = 'blocks'",
            (track_id, project_id, oi),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        print(
            f"plan-gate backfill-reason: no plan-gate blocker seeded for track "
            f"{track_id!r} (project {project_id!r}); nothing to backfill.",
            file=sys.stderr,
        )
        return 1
    if row["resolved_at"] is None:
        print(
            f"plan-gate backfill-reason: track {track_id!r} is still blocked "
            "(the OI-PLAN blocker is unresolved). backfill fills a reason on an "
            "already-resolved row — to resolve it now, use `plan-gate attest`.",
            file=sys.stderr,
        )
        return 1
    existing = (row["resolution_reason"] or "").strip()
    if existing:
        print(
            f"plan-gate backfill-reason: track {track_id!r} already carries a "
            f"resolution_reason; overwriting it is falsification, not backfill. "
            f"Existing reason: {existing!r}",
            file=sys.stderr,
        )
        return 1

    full_reason = _compose_plan_resolution_reason("backfill", reason, approval_id)
    try:
        tracks_lib.unlink_open_item(
            state_dir, track_id, project_id, oi, "blocks",
            reason=full_reason, actor="backfill", backfill=True,
        )
    except Exception as exc:
        print(f"plan-gate backfill-reason: unexpected error: {exc}", file=sys.stderr)
        return 1

    tracks_lib._emit_track_event(
        state_dir, "plan_gate_backfill", track_id, project_id, "operator",
        {"reason": reason, "approval_id": approval_id, "track_id": track_id},
    )

    if args.json:
        print(json.dumps({
            "track_id": track_id,
            "project_id": project_id,
            "action": "backfilled",
            "applied": True,
            "resolution_reason": full_reason,
        }, indent=2, default=str))
    else:
        print(
            f"\nvnx horizon plan-gate backfill-reason — {track_id} "
            f"(project '{project_id}')\n"
        )
        print(f"  backfilled: {reason} (approval={approval_id})")
        print(f"  resolution_reason: {full_reason}\n")
    return 0


def cmd_plan_gate_reblock(args: argparse.Namespace) -> int:
    """Operator disposition: put back a wrongly-lifted plan-gate blocker.

    For a track whose OI-PLAN blocker was cleared without a real gate pass, this
    re-blocks it: ``resolved_at`` is cleared via the SAME path ``seed`` uses
    (``_seed_plan_blocker``) and the reversal is recorded in ``resolution_reason``
    with the prior resolution history embedded — the row keeps visible evidence it
    was once lifted, plus a reason saying it was turned back.

    Human-gated: --reason AND --approval-id are BOTH required. Refuses when there
    is already an UNRESOLVED plan blocker (nothing to put back) and when no
    blocker was ever seeded. After re-blocking, verifies ``derived_status``
    actually reflects the block, exactly as ``seed`` does.
    """
    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id
    track_id = args.track_id

    reason = (getattr(args, "reason", None) or "").strip()
    approval_id = (getattr(args, "approval_id", None) or "").strip()
    if not reason or not approval_id:
        print(
            "plan-gate reblock: --reason and --approval-id are both required "
            "(the operator's gate token). No change made.",
            file=sys.stderr,
        )
        return 2

    track = tracks_lib.get_track(state_dir, track_id, project_id)
    if track is None:
        print(
            f"plan-gate reblock: track not found: {track_id!r} "
            f"(project {project_id!r}). No change made.",
            file=sys.stderr,
        )
        return 1

    conn = _db_conn(state_dir)
    try:
        if not plan_scope.plan_gate_supported(conn):
            print(
                "plan-gate reblock: plan-gate schema absent "
                "(need track_open_items + tracks.derived_status); apply migrations "
                "0022/0028/0030 first",
                file=sys.stderr,
            )
            return 1
        oi = _plan_blocker_oi(track_id)
        row = conn.execute(
            "SELECT resolved_at, resolution_reason FROM track_open_items "
            "WHERE track_id = ? AND project_id = ? AND oi_id = ? AND link_type = 'blocks'",
            (track_id, project_id, oi),
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        print(
            f"plan-gate reblock: no plan-gate blocker seeded for track {track_id!r} "
            f"(project {project_id!r}); nothing to put back.",
            file=sys.stderr,
        )
        return 1
    if row["resolved_at"] is None:
        print(
            f"plan-gate reblock: track {track_id!r} already has an unresolved "
            "plan-gate blocker; there is nothing to put back.",
            file=sys.stderr,
        )
        return 1

    composed = _compose_plan_reblock_reason(
        reason, approval_id, row["resolved_at"], row["resolution_reason"],
    )
    if not _seed_plan_blocker(state_dir, track_id, project_id, reason=composed):
        print(
            "plan-gate reblock: plan-gate schema absent (need track_open_items + "
            "tracks.derived_status); apply migrations 0022/0028/0030 first",
            file=sys.stderr,
        )
        return 1

    post = tracks_lib.get_track(state_dir, track_id, project_id)
    derived = post.get("derived_status") if isinstance(post, dict) else None
    if derived != "blocked":
        print(
            f"plan-gate reblock: track {track_id!r} re-blocked (resolved_at cleared), "
            f"but derived_status={derived!r} does not reflect the block. The "
            "reconciler did not mark it blocked — investigate before relying on the gate.",
            file=sys.stderr,
        )
        return 1

    tracks_lib._emit_track_event(
        state_dir, "plan_gate_reblock", track_id, project_id, "operator",
        {
            "reason": reason,
            "approval_id": approval_id,
            "track_id": track_id,
            "prior_resolved_at": row["resolved_at"],
            "prior_reason": row["resolution_reason"],
        },
    )

    if args.json:
        print(json.dumps({
            "track_id": track_id,
            "project_id": project_id,
            "action": "reblocked",
            "applied": True,
            "derived_status": derived,
            "resolution_reason": composed,
        }, indent=2, default=str))
    else:
        print(f"\nvnx horizon plan-gate reblock — {track_id} (project '{project_id}')\n")
        print(f"  reblocked: {reason} (approval={approval_id})")
        print(f"  derived_status={derived}")
        print(f"  resolution_reason: {composed}\n")
    return 0


# ---------------------------------------------------------------------------
# plan-gate batch (OPSCHALING cluster, point 4): run the plan gate over a set
# of tracks blocked on an open OI-PLAN blocker. Resumeable, interruptible,
# dry-run first. One shared execution path (run_plan_gate_for_track) — no copy.
# ---------------------------------------------------------------------------

_BATCH_PROGRESS_FILENAME = "plan_gate_batch_progress.json"
_BATCH_PROGRESS_VERSION = 1

# Display labels for the batch tally; the internal outcome values stay stable
# (PASS/REVISE/REFUSED_THIN/REFUSED_NO_DELIVERABLES/REFUSED_PROVIDER_SWITCHED_OFF/
# ERROR) for JSON consumers.
_BATCH_OUTCOME_LABEL = {
    "PASS": "PASS",
    "REVISE": "REVISE",
    "REFUSED_THIN": "GEWEIGERD-te-dun",
    "REFUSED_NO_DELIVERABLES": "GEWEIGERD-geen-deliverables",
    PLAN_GATE_SWITCH_REFUSED: "GEWEIGERD-provider-uit",
    "ERROR": "FOUT",
}

_batch_interrupted = False


def _batch_sigint_handler(signum, frame):
    """SIGINT during a batch: let the running track finish, then stop.

    The loop checks ``_batch_interrupted`` BETWEEN tracks, so a track already
    mid-run is allowed to complete and write its progress; already-processed
    tracks stay in the store untouched.
    """
    global _batch_interrupted
    _batch_interrupted = True


def list_plan_blocked_tracks(state_dir, project_id) -> list:
    """Track ids with an OPEN OI-PLAN blocker, in stable order.

    Only ``resolved_at IS NULL`` rows count — a plan blocker that was lifted is
    not a batch candidate. Ordered by track_id so the batch order is deterministic
    across runs (and a ``--limit N`` always takes the same first N).
    """
    conn = _db_conn(state_dir)
    try:
        if not plan_scope.plan_gate_supported(conn):
            return []
        rows = conn.execute(
            "SELECT track_id FROM track_open_items "
            "WHERE project_id = ? AND oi_id LIKE ? "
            "AND link_type = 'blocks' AND resolved_at IS NULL "
            "ORDER BY track_id ASC",
            (project_id, _PLAN_OI_PREFIX + "%"),
        ).fetchall()
        return [r["track_id"] for r in rows]
    finally:
        conn.close()


def _batch_progress_path(state_dir) -> Path:
    return Path(state_dir) / _BATCH_PROGRESS_FILENAME


def load_batch_progress(state_dir) -> dict:
    """Read the batch progress store: ``{track_id: record}``; {} when absent.

    A corrupt/partial store (interrupted write) yields {} rather than a crash —
    the batch just re-runs. The resume path READS THE STORE BACK instead of
    trusting any in-memory return value (a batch that resumes from a stale copy
    silently re-runs tracks, which is exactly the "silent skip" shape this
    cluster is for).
    """
    path = _batch_progress_path(state_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    tracks_map = data.get("tracks") if isinstance(data, dict) else None
    if not isinstance(tracks_map, dict):
        return {}
    return {k: v for k, v in tracks_map.items() if isinstance(v, dict)}


def _save_batch_progress(state_dir, progress: dict) -> None:
    _atomic_write_json(
        _batch_progress_path(state_dir),
        {"version": _BATCH_PROGRESS_VERSION, "tracks": progress},
    )


def _resolve_batch_selection(state_dir, project_id, *, track_filter, limit):
    """Ordered, validated track ids for the batch.

    ``track_filter`` (from repeatable ``--track``) wins explicitly: unknown ids
    FAIL LOUD — silently skipping a named track is forbidden. Without it, every
    track with an open OI-PLAN blocker is selected. ``--limit`` caps the count
    and composes with ``--track`` (the two never silently exclude each other).
    """
    if track_filter:
        ids = list(dict.fromkeys(track_filter))  # dedupe, keep first-seen order
        missing = [
            tid for tid in ids
            if tracks_lib.get_track(state_dir, tid, project_id) is None
        ]
        if missing:
            raise ValueError(
                f"plan-gate batch: unknown track id(s): {', '.join(missing)}. "
                "Confirm with `vnx horizon plan-gate status <track>` or "
                "`vnx objective list`; the batch refuses to skip a track it "
                "cannot find."
            )
    else:
        ids = list_plan_blocked_tracks(state_dir, project_id)
    if limit is not None:
        ids = ids[:limit]
    return ids


def _dry_run_track(state_dir, track_id, project_id, *, run_kwargs, min_goal_chars):
    """Preview ONE track's gate class + seat count WITHOUT calling any model.

    Reads the SAME ladder ``run_plan_gate_for_track`` uses (via
    ``_derive_panel_weight``) plus the goal thickness, so the preview and the
    real run can never disagree about the seat count.
    """
    track = tracks_lib.get_track(state_dir, track_id, project_id)
    weight = _derive_panel_weight(
        panel_seats=run_kwargs.get("panel_seats"),
        dispatch_paths=run_kwargs.get("dispatch_paths"),
        task_class=run_kwargs.get("task_class"),
        irreversible=run_kwargs.get("irreversible", False),
        deliverable_paths=lambda: _deliverable_dispatch_paths(state_dir, project_id, track_id),
        project_id=project_id,
    )
    goal = (track.get("goal_state") or "") if isinstance(track, dict) else ""
    goal_chars = len(goal.strip())
    thin = goal_chars < min_goal_chars
    detail = f"class={weight['variant']} seats={weight['seats']}"
    switched = weight["switched"]
    if switched.left_out:
        detail += f"; {switched.note()}" + ("; refused by the provider switch" if switched.refusal else "")
    if thin:
        detail += f"; thin-goal ({goal_chars} chars < {min_goal_chars})"
    return {
        "track_id": track_id,
        "outcome": "DRY_RUN",
        "seats": weight["seats"],
        "variant": weight["variant"],
        "decision": "",
        "detail": detail,
        "thin": thin,
    }


def _batch_detail(outcome: PlanGateRunResult) -> str:
    """One short reason line per batch result — the outcome and why."""
    if outcome.outcome == "REFUSED_THIN":
        return (
            f"goal too thin: {outcome.thin_length} meaningful chars "
            f"(threshold {outcome.thin_threshold})"
        )
    if outcome.outcome in ("REFUSED_NO_DELIVERABLES", PLAN_GATE_SWITCH_REFUSED, "ERROR"):
        return outcome.error
    if outcome.outcome == "PASS":
        if outcome.still_blocked:
            return "gate passed but track STILL blocked by another open item"
        if outcome.variant == "tiebreaker":
            if outcome.decision == "STOP":
                return "tiebreaker STOP — gate cleared; findings recorded as open items"
            return "tiebreaker START — gate cleared"
        return "gate passed; plan blocker resolved"
    return f"{outcome.decision or 'not cleared'} — plan gate not cleared"


def _execute_batch(
    selection,
    *,
    state_dir,
    project_id,
    run_kwargs,
    restart,
    min_goal_chars,
    run_one=run_plan_gate_for_track,
    interrupt_check=None,
):
    """Run the gate over ``selection``, persisting progress after EACH track.

    Returns {"results": [...], "tally": {...}, "skipped": [...], "interrupted": bool}.
    ``run_one`` (injectable, default the shared ``run_plan_gate_for_track``) is
    called per track; ``interrupt_check`` (injectable, default the SIGINT flag)
    stops the loop between tracks.
    """
    if interrupt_check is None:
        interrupt_check = lambda: _batch_interrupted

    progress = {} if restart else load_batch_progress(state_dir)
    results: list = []
    skipped: list = []
    interrupted = False

    for track_id in selection:
        if interrupt_check():
            interrupted = True
            break
        done = progress.get(track_id)
        if not restart and isinstance(done, dict) and done.get("project_id") == project_id:
            skipped.append(track_id)
            continue
        outcome = run_one(
            state_dir=state_dir, track_id=track_id, project_id=project_id,
            min_goal_chars=min_goal_chars,
            **run_kwargs,
        )
        rec = {
            "track_id": track_id,
            "outcome": outcome.outcome,
            "seats": outcome.seats,
            "variant": outcome.variant,
            "decision": outcome.decision,
            "detail": _batch_detail(outcome),
            "thin_length": outcome.thin_length,
            "thin_threshold": outcome.thin_threshold,
            "still_blocked": outcome.still_blocked,
        }
        results.append(rec)
        if outcome.outcome == PLAN_GATE_SWITCH_REFUSED:
            continue  # nothing ran: the next batch picks the track up again, no --restart needed
        progress[track_id] = {
            **rec,
            "project_id": project_id,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_batch_progress(state_dir, progress)

    tally = {"PASS": 0, "REVISE": 0, "REFUSED_THIN": 0, "REFUSED_NO_DELIVERABLES": 0,
             PLAN_GATE_SWITCH_REFUSED: 0, "ERROR": 0}
    for rec in results:
        if rec["outcome"] in tally:
            tally[rec["outcome"]] += 1
    return {"results": results, "tally": tally, "skipped": skipped, "interrupted": interrupted}


def _render_batch_dry_run(selection, *, state_dir, project_id, run_kwargs, min_goal_chars, as_json):
    previews = [
        _dry_run_track(state_dir, tid, project_id, run_kwargs=run_kwargs, min_goal_chars=min_goal_chars)
        for tid in selection
    ]
    if as_json:
        print(json.dumps({
            "dry_run": True,
            "tracks": previews,
            "total_seats": sum(p["seats"] for p in previews),
            "refused_thin": sum(1 for p in previews if p["thin"]),
        }, indent=2, default=str))
        return 0
    if not previews:
        print("plan-gate batch --dry-run: no tracks selected.")
        return 0
    print("plan-gate batch --dry-run (no model will be called):")
    for p in previews:
        print(f"  {p['track_id']:32} {p['detail']}")
    total_seats = sum(p["seats"] for p in previews)
    thin = sum(1 for p in previews if p["thin"])
    print(
        f"Total: {len(previews)} track(s), {total_seats} seat(s) across the "
        f"derived ladder; {thin} would be refused as thin."
    )
    return 0


def _render_batch_summary(summary, *, as_json):
    if as_json:
        print(json.dumps({
            "results": summary["results"],
            "tally": summary["tally"],
            "skipped": summary["skipped"],
            "interrupted": summary["interrupted"],
        }, indent=2, default=str))
        return
    for rec in summary["results"]:
        label = _BATCH_OUTCOME_LABEL.get(rec["outcome"], rec["outcome"])
        line = f"{rec['track_id']:32} {label:20} {rec.get('seats', 0)} seat(s)"
        variant = rec.get("variant", "")
        if variant:
            line += f" ({variant})"
        print(line)
        if rec.get("detail"):
            print(f"    {rec['detail']}")
    if summary["skipped"]:
        print(f"Skipped (already done): {', '.join(summary['skipped'])}")
    parts = [
        f"{_BATCH_OUTCOME_LABEL[outcome]}={summary['tally'].get(outcome, 0)}"
        for outcome in ("PASS", "REVISE", "REFUSED_THIN", "REFUSED_NO_DELIVERABLES",
                        PLAN_GATE_SWITCH_REFUSED, "ERROR")
    ]
    print(f"Tally: {'  '.join(parts)}  ({len(summary['results'])} processed)")


def cmd_plan_gate_batch(args: argparse.Namespace) -> int:
    """Run the plan-first gate over a set of OI-PLAN-blocked tracks.

    Selection: all open OI-PLAN blockers by default; ``--track`` (repeatable)
    selects an explicit set (unknown ids fail loud); ``--limit N`` caps the
    count and composes with ``--track``. ``--dry-run`` (the standard first step)
    shows each track's gate class + seat count WITHOUT calling any model.

    Resume/interrupt: progress is written as soon as a track completes; a second
    run skips completed tracks (read back from the store); ``--restart`` forces
    a re-run; SIGINT lets the running track finish and stops before the next,
    leaving processed tracks intact.
    """
    import plan_gate_panel

    state_dir = _resolve_state_dir(args.state_dir)
    project_id = args.project_id

    try:
        min_goal_chars = plan_gate_panel.load_goal_min_chars()
    except ValueError as exc:
        print(f"plan-gate batch: {exc}", file=sys.stderr)
        return 1

    limit = getattr(args, "limit", None)
    if limit is not None and limit < 1:
        print("plan-gate batch: --limit must be >= 1", file=sys.stderr)
        return 2

    try:
        selection = _resolve_batch_selection(
            state_dir, project_id,
            track_filter=getattr(args, "track", None),
            limit=limit,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    run_kwargs = {
        "panel_seats": getattr(args, "panel_seats", None),
        "seat_timeout": getattr(args, "seat_timeout", None),
        "dispatch_paths": getattr(args, "dispatch_paths", None),
        "task_class": getattr(args, "task_class", None),
        "irreversible": bool(getattr(args, "irreversible", False)),
        "repo_root": getattr(args, "repo_root", None),
    }
    dry_run = bool(getattr(args, "dry_run", False))
    restart = bool(getattr(args, "restart", False))

    if dry_run:
        return _render_batch_dry_run(
            selection, state_dir=state_dir, project_id=project_id,
            run_kwargs=run_kwargs, min_goal_chars=min_goal_chars,
            as_json=bool(getattr(args, "json", False)),
        )

    prev_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _batch_sigint_handler)
    try:
        summary = _execute_batch(
            selection, state_dir=state_dir, project_id=project_id,
            run_kwargs=run_kwargs, restart=restart, min_goal_chars=min_goal_chars,
        )
    finally:
        signal.signal(signal.SIGINT, prev_handler)

    _render_batch_summary(summary, as_json=bool(getattr(args, "json", False)))
    if summary["interrupted"]:
        print(
            "Interrupted — processed tracks are saved; re-run to resume.",
            file=sys.stderr,
        )
        return 130
    return 0


def _add_deliverable_add_parser(dlv_sub: Any, common: Any) -> None:
    """``deliverable add``: plan a deliverable (a proposed dispatch)."""
    p_dadd = dlv_sub.add_parser("add", help="plan a deliverable (proposed dispatch)")
    common(p_dadd)
    p_dadd.add_argument("--objective", required=True, metavar="TRACK_ID",
                        help="track/objective this deliverable belongs to")
    p_dadd.add_argument("--output-kind", required=True, choices=_VALID_OUTPUT_KINDS,
                        metavar="KIND", dest="output_kind")
    p_dadd.add_argument("--title", required=True)
    p_dadd.add_argument(
        "--task-class", dest="task_class", default=None, metavar="CLASS",
        help="optional task class from the smart-router closed set "
             "(01_code_generation .. 07_translation) — the same rubric axis "
             "the plan-gate reads. Unknown values are refused.",
    )
    p_dadd.add_argument(
        "--routing-floor", dest="routing_floor", default=None, metavar="FLOOR",
        help="optional model-routing quality floor for this deliverable "
             "(free text, e.g. a model name) — the plan-gate's rubric axis 5.",
    )
    p_dadd.add_argument(
        "--dispatch-paths", dest="dispatch_paths", default=None, metavar="P1,P2",
        help="optional comma-separated repo paths this deliverable will touch. "
             "A plan-gate run without --dispatch-paths reads them: a schema or "
             "security path brings the second seat in from the start.",
    )
    p_dadd.add_argument("--depends-on", dest="depends_on", default=None, metavar="DLV1,DLV2",
                        help="comma-separated deliverables this one depends on (hard); an unknown id "
                             "or a cycle refuses the whole add (ADR-096)")
    p_dadd.set_defaults(func=cmd_deliverable_add)


def _add_deliverable_parsers(sub: Any, common: Any) -> None:
    """The ``deliverable`` subcommand (Phase 2): the deliverable plane (proposed dispatches)."""
    dlv = sub.add_parser("deliverable", help="deliverable plane (proposed dispatches)")
    dlv_sub = dlv.add_subparsers(dest="action", required=True)

    _add_deliverable_add_parser(dlv_sub, common)

    p_dlist = dlv_sub.add_parser("list", help="list deliverables grouped by objective")
    common(p_dlist)
    p_dlist.add_argument("--objective", default=None, metavar="TRACK_ID")
    p_dlist.add_argument("--all", action="store_true", help="also show withdrawn deliverables (hidden by default)")
    p_dlist.set_defaults(func=cmd_deliverable_list)

    p_dpromote = dlv_sub.add_parser(
        "promote",
        help="human gate: promote deliverable from proposed -> ready",
    )
    common(p_dpromote)
    p_dpromote.add_argument("dispatch_id")
    p_dpromote.set_defaults(func=cmd_deliverable_promote)

    p_dclose = dlv_sub.add_parser(
        "close",
        help="afboeken (done): close a ready deliverable -> completed "
             "(operator-attested PR evidence), a failed_delivery/timed_out "
             "base -> expired on its own completed round <id>-rK, or such a base "
             "-> completed on its own pr_merged receipt for the evidence PR",
    )
    common(p_dclose)
    p_dclose.add_argument("dispatch_id")
    p_dclose.add_argument(
        "--evidence", required=True, metavar="PR",
        help="delivering PR as #NNN or NNN, or a comma list #NNN,#MMM for a "
             "deliverable shipped in parts (REQUIRED). Records an operator "
             "attestation of what delivered the work; VNX does not verify the "
             "merge state at close time.",
    )
    p_dclose.set_defaults(func=cmd_deliverable_close)

    p_dset = dlv_sub.add_parser(
        "set",
        help="tag an EXISTING deliverable with task_class/routing_floor "
             "(the rubric fields the plan-gate reads)",
    )
    common(p_dset)
    p_dset.add_argument("dispatch_id")
    p_dset.add_argument(
        "--task-class", dest="task_class", default=None, metavar="CLASS",
        help="task class from the smart-router closed set (01_code_generation "
             ".. 07_translation). Unknown values are refused. At least one of "
             "--task-class/--routing-floor/--dispatch-paths is required.",
    )
    p_dset.add_argument(
        "--routing-floor", dest="routing_floor", default=None, metavar="FLOOR",
        help="model-routing quality floor for this deliverable (free text, "
             "e.g. a model name). At least one of "
             "--task-class/--routing-floor/--dispatch-paths is required.",
    )
    p_dset.add_argument(
        "--dispatch-paths", dest="dispatch_paths", default=None, metavar="P1,P2",
        help="comma-separated repo paths this deliverable will touch (replaces "
             "the stored list). Read by a plan-gate run that names no paths.",
    )
    p_dset.set_defaults(func=cmd_deliverable_set)
    _add_deliverable_retarget_parser(dlv_sub, common)
    _add_deliverable_dependency_parsers(dlv_sub, common)


def _add_deliverable_dependency_parsers(dlv_sub: Any, common: Any) -> None:
    """``deliverable depend``, ``undepend`` and ``deps``: order between deliverables (ADR-096)."""
    p = dlv_sub.add_parser("depend", help="record that a deliverable depends on another (a cycle is refused)")
    common(p)
    p.add_argument("dispatch_id")
    p.add_argument("--on", required=True, metavar="DLV", help="the deliverable it depends on")
    p.add_argument("--kind", choices=dlv_deps.KINDS, default="hard", help="hard (default) or soft")
    p.set_defaults(func=cmd_deliverable_depend)
    p = dlv_sub.add_parser("undepend", help="remove a dependency; the row stays with the reason")
    common(p)
    p.add_argument("dispatch_id")
    p.add_argument("--on", required=True, metavar="DLV", help="the deliverable it no longer depends on")
    p.add_argument("--reason", required=True, help="why it is removed (REQUIRED, may not be empty)")
    p.set_defaults(func=cmd_deliverable_undepend)
    p = dlv_sub.add_parser("deps", help="dependencies of a deliverable, both directions, active and removed")
    common(p)
    p.add_argument("dispatch_id")
    p.set_defaults(func=cmd_deliverable_deps)
    p = dlv_sub.add_parser(
        "fireable",
        help="the ready deliverables a T0 can fire together now: no open predecessor, no overlap "
             "(all tracks of the project; --horizon narrows to one band)",
    )
    common(p)
    p.add_argument("--horizon", choices=("now", "next", "later"), default=None,
                   help="limit to deliverables on tracks in that horizon band (default: all tracks)")
    p.add_argument("--repo-root", default="", dest="repo_root", metavar="PATH",
                   help="git repo root for the open-PR and directory lookups (default: the project dir)")
    p.set_defaults(func=cmd_deliverable_fireable)


def _add_deliverable_retarget_parser(dlv_sub: Any, common: Any) -> None:
    """``deliverable retarget`` and ``withdraw``: move a deliverable, or end it without delivery."""
    p = dlv_sub.add_parser("retarget", help="move a proposed/ready deliverable to another track")
    common(p)
    p.add_argument("dispatch_id")
    p.add_argument("--objective", required=True, metavar="TRACK_ID", help="the track to move it to")
    p.add_argument("--reason", required=True, help="why it moves (REQUIRED, in the audit event)")
    p.add_argument("--include-parked", action="store_true", dest="include_parked", help="allow a parked target")
    p.set_defaults(func=cmd_deliverable_retarget)
    p = dlv_sub.add_parser("withdraw", help="end a proposed/ready/failed_delivery/timed_out deliverable")
    common(p)
    p.add_argument("dispatch_id")
    p.add_argument("--reason", required=True, help="why it is not built (REQUIRED, in the audit event)")
    p.set_defaults(func=cmd_deliverable_withdraw)


def _add_objective_queue_parser(obj_sub: Any, common: Any) -> None:
    """``objective queue`` (alias ``horizon queue``): the queued-work overview."""
    p_queue = obj_sub.add_parser(
        "queue",
        help="queued deliverables per track: state, delivering PR, dependencies",
    )
    common(p_queue)
    p_queue.add_argument(
        "--objective", default=None, metavar="TRACK_ID",
        help="only show the deliverables of this track",
    )
    p_queue.add_argument(
        "--all", action="store_true",
        help="also show closed/done/cancelled/withdrawn deliverables (hidden by default)",
    )
    p_queue.set_defaults(func=cmd_objective_queue)


def _add_planning_parsers(sub: Any, obj_sub: Any, common: Any) -> None:
    """The planning subcommands registered beside ``objective`` at the top level.

    A single call from ``_build_parser`` keeps that already-over-limit function
    from growing (the function-size ratchet refuses any growth there).
    """
    _add_objective_queue_parser(obj_sub, common)
    _add_deliverable_parsers(sub, common)


def _add_objective_list_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """`objective list`: the horizon table plus the repeatable blocked-track count.

    Extracted from ``_build_parser``, which is already over the 70-executable-line
    ratchet limit: a flag added inline there would grow it.
    """
    p_list = obj_sub.add_parser("list", help="list objectives grouped by horizon")
    common(p_list)
    p_list.add_argument("--horizon", choices=_HORIZON_ORDER, default=None)
    p_list.add_argument("--phase", choices=sorted(tracks_lib.VALID_PHASES), default=None)
    p_list.add_argument("--all", action="store_true",
                        help="include done tracks (hidden by default)")
    p_list.add_argument(
        "--count-blocked", action="store_true", dest="count_blocked",
        help="print one repeatable count of blocked tracks: every track whose stored "
             "derived_status is 'blocked', over ALL tracks — the same definition as "
             "the 14-08 baseline of 76 — split plan-gate (open OI-PLAN-* blocker) > "
             "dependency (unmet hard dependency) > other, each track counted once; "
             "--json lists every reason per track",
    )
    p_list.set_defaults(func=cmd_objective_list)


def _add_plan_gate_seed_parser(pg_sub: Any, common: Callable[[Any], None]) -> None:
    """`plan-gate seed`: plant the OI-PLAN blocker on one track."""
    p_seed = pg_sub.add_parser(
        "seed", help="seed the OI-PLAN blocker (track stays blocked until the gate passes)",
    )
    common(p_seed)
    p_seed.add_argument("track_id")
    p_seed.set_defaults(func=cmd_plan_gate_seed)


def _add_plan_gate_run_parser(pg_sub: Any, common: Callable[[Any], None]) -> None:
    """`plan-gate run`: run the panel over a plan doc and resolve on PASS."""
    p_run = pg_sub.add_parser(
        "run", help="run the panel over a plan doc; on PASS, resolve the blocker",
    )
    common(p_run)
    p_run.add_argument("track_id")
    p_run.add_argument(
        "--doc", default=None,
        help="path to the plan doc under review. Optional: when omitted, the "
             "track's goal_state is the plan (it must carry at least "
             "goal_min_chars meaningful characters from configs/plan_gate_panel.yaml).",
    )
    p_run.add_argument(
        "--panel-seats",
        dest="panel_seats",
        default="",
        help="comma-separated seat labels to run instead of the default seat; "
             "logged as an override, unknown labels fail loud. Default: default_seat.",
    )
    p_run.add_argument(
        "--seat-timeout",
        dest="seat_timeout",
        type=int,
        default=None,
        help="per-seat deadline in seconds before a panelist times out and books a "
             "fabricated abstention (OI-1068). Defaults to 900.",
    )
    p_run.add_argument(
        "--dispatch-paths",
        dest="dispatch_paths",
        default=None,
        help="comma-separated repo paths the plan touches; they derive the governance "
             "weight (variant) in the trace. The seat count does not follow it: one "
             "default seat, a second on BLOCK.",
    )
    p_run.add_argument(
        "--task-class",
        dest="task_class",
        default=None,
        help="task class for the plan from the smart-router closed set; it feeds "
             "the governance weight in the trace. A new feature no longer gets "
             "more seats.",
    )
    p_run.add_argument(
        "--irreversible",
        dest="irreversible",
        action="store_true",
        help="declare the change irreversible (deletion/rename/big architecture "
             "refactor); forces coding-strict in the trace, not more seats.",
    )
    p_run.set_defaults(func=cmd_plan_gate_run)


def _add_plan_gate_status_parser(pg_sub: Any, common: Callable[[Any], None]) -> None:
    """`plan-gate status`: show a track's plan-gate state and derived status."""
    p_status = pg_sub.add_parser(
        "status", help="show a track's plan-gate state + derived_status",
    )
    common(p_status)
    p_status.add_argument("track_id")
    p_status.set_defaults(func=cmd_plan_gate_status)


def _add_plan_gate_attest_parser(pg_sub: Any, common: Callable[[Any], None]) -> None:
    """`plan-gate attest`: the operator escape-hatch that passes the gate by hand."""
    p_attest = pg_sub.add_parser(
        "attest",
        help="operator escape-hatch: attest the plan gate as passed without re-running the panel",
    )
    common(p_attest)
    p_attest.add_argument("track_id")
    p_attest.add_argument("--reason", default="", help="operator attestation reason (REQUIRED)")
    p_attest.add_argument(
        "--approval-id", default="", dest="approval_id",
        help="operator approval token (REQUIRED)",
    )
    p_attest.set_defaults(func=cmd_plan_gate_attest)


def _add_plan_gate_sign_parser(pg_sub: Any, common: Callable[[Any], None]) -> None:
    """`plan-gate sign`: the operator signs the latest plan-gate pass of a track (OI-2849)."""
    p_sign = pg_sub.add_parser("sign", help="operator only: sign the latest plan-gate pass so a T0 may promote (ADR-056)")
    p_sign.add_argument("--project-id", default=None)  # no --state-dir/--json: unused
    p_sign.add_argument("track_id")
    p_sign.add_argument("--key", required=True, help="the operator's SSH private key path")
    p_sign.add_argument("--identity", required=True, help="signer identity, as in allowed_signers")
    p_sign.set_defaults(func=cmd_plan_gate_sign)


def _add_plan_gate_missing_reasons_parser(
    pg_sub: Any, common: Callable[[Any], None],
) -> None:
    """`plan-gate missing-reasons`: list resolved blockers without a reason."""
    p_pmiss = pg_sub.add_parser(
        "missing-reasons",
        help="list resolved plan-gate blockers with no resolution_reason (read-only)",
    )
    common(p_pmiss)
    p_pmiss.set_defaults(func=cmd_plan_gate_missing_reasons)


def _add_plan_gate_backfill_reason_parser(
    pg_sub: Any, common: Callable[[Any], None],
) -> None:
    """`plan-gate backfill-reason`: record a missing reason on a resolved blocker."""
    p_pbackfill = pg_sub.add_parser(
        "backfill-reason",
        help="record the missing resolution_reason on an already-resolved plan-gate blocker",
    )
    common(p_pbackfill)
    p_pbackfill.add_argument("track_id")
    p_pbackfill.add_argument("--reason", default="", help="operator reason (REQUIRED)")
    p_pbackfill.add_argument(
        "--approval-id", default="", dest="approval_id",
        help="operator approval token (REQUIRED)",
    )
    p_pbackfill.set_defaults(func=cmd_plan_gate_backfill_reason)


def _add_plan_gate_reblock_parser(pg_sub: Any, common: Callable[[Any], None]) -> None:
    """`plan-gate reblock`: put a wrongly-lifted blocker back on the track."""
    p_preblock = pg_sub.add_parser(
        "reblock",
        help="put back a wrongly-lifted plan-gate blocker (track is blocked again)",
    )
    common(p_preblock)
    p_preblock.add_argument("track_id")
    p_preblock.add_argument("--reason", default="", help="operator reason (REQUIRED)")
    p_preblock.add_argument(
        "--approval-id", default="", dest="approval_id",
        help="operator approval token (REQUIRED)",
    )
    p_preblock.set_defaults(func=cmd_plan_gate_reblock)


def _add_plan_gate_batch_parser(pg_sub: Any, common: Callable[[Any], None]) -> None:
    """`plan-gate batch`: run the gate over a set of OI-PLAN-blocked tracks."""
    p_pbatch = pg_sub.add_parser(
        "batch",
        help="run the gate over a set of OI-PLAN-blocked tracks (resumeable; "
             "--dry-run first shows the class + seat count WITHOUT calling a model)",
    )
    common(p_pbatch)
    p_pbatch.add_argument(
        "--track", action="append", default=None, metavar="TRACK_ID",
        help="explicit track id(s) to gate (repeatable); unknown ids fail loud. "
             "Default: every track with an open OI-PLAN blocker.",
    )
    p_pbatch.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="cap the number of tracks processed; composes with --track (not "
             "mutually exclusive).",
    )
    p_pbatch.add_argument(
        "--restart", action="store_true",
        help="re-run all selected tracks, ignoring the resume store.",
    )
    p_pbatch.add_argument(
        "--dry-run", action="store_true",
        help="show each track's gate class + seat count without calling any "
             "model. Standard first step before a real batch.",
    )
    p_pbatch.add_argument(
        "--panel-seats",
        dest="panel_seats",
        default="",
        help="comma-separated seat labels to run instead of the default seat; "
             "logged as an override, unknown labels fail loud. Default: default_seat.",
    )
    p_pbatch.add_argument(
        "--seat-timeout",
        dest="seat_timeout",
        type=int,
        default=None,
        help="per-seat deadline in seconds before a panelist times out and books a "
             "fabricated abstention (OI-1068). Defaults to 900.",
    )
    p_pbatch.add_argument(
        "--dispatch-paths",
        dest="dispatch_paths",
        default=None,
        help="comma-separated repo paths the plan touches; they derive the governance "
             "weight (variant) in the trace, not the seat count.",
    )
    p_pbatch.add_argument(
        "--task-class",
        dest="task_class",
        default=None,
        help="task class for the plan from the smart-router closed set; it feeds "
             "the governance weight in the trace. A new feature no longer gets "
             "more seats.",
    )
    p_pbatch.add_argument(
        "--irreversible",
        dest="irreversible",
        action="store_true",
        help="declare the change irreversible (deletion/rename/big architecture "
             "refactor); forces coding-strict in the trace, not more seats.",
    )
    p_pbatch.set_defaults(func=cmd_plan_gate_batch)


def _add_plan_gate_parsers(sub: Any, common: Callable[[Any], None]) -> None:
    """The `plan-gate` parser, built one action builder at a time.

    Extracted from ``_build_parser`` (the functies-onder-200 track): that function
    is far past the 70-executable-line ratchet, so the domain moves out one
    builder per action, in the order the actions were originally added.
    """
    pg = sub.add_parser(
        "plan-gate",
        help="plan-first gate: a multi-model panel reviews a plan before any build",
    )
    pg_sub = pg.add_subparsers(dest="action", required=True)
    _add_plan_gate_seed_parser(pg_sub, common)
    _add_plan_gate_run_parser(pg_sub, common)
    _add_plan_gate_status_parser(pg_sub, common)
    _add_plan_gate_attest_parser(pg_sub, common)
    _add_plan_gate_sign_parser(pg_sub, common)
    _add_plan_gate_missing_reasons_parser(pg_sub, common)
    _add_plan_gate_backfill_reason_parser(pg_sub, common)
    _add_plan_gate_reblock_parser(pg_sub, common)
    _add_plan_gate_batch_parser(pg_sub, common)


def _add_objective_close_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """`objective close`: advance a track's declared phase to a terminal status."""
    p_close = obj_sub.add_parser(
        "close",
        help="close-the-loop: advance declared phase to a terminal derived_status (human-gated)",
    )
    common(p_close)
    p_close.add_argument("track_id")
    p_close.add_argument("--apply", action="store_true",
                         help="write the transition (default: dry-run check)")
    p_close.add_argument("--approval-id", default="",
                         help="operator approval token (REQUIRED with --apply)")
    p_close.add_argument("--include-parked", action="store_true",
                         help="allow closing a PARKED track (un-parks it; off by default)")
    p_close.add_argument(
        "--repo-root", default="", dest="repo_root",
        metavar="PATH",
        help="git repo root for ROADMAP lookups (default: auto-resolved from project root)",
    )
    p_close.add_argument(
        "--attest", default=None, metavar="REASON",
        help="operator attestation for ops-tracks with no PR evidence (requires --apply "
             "--approval-id). Appends the real PR via --pr when given, else fails open by "
             "appending ops-attest:<date>; refs already on the track are kept",
    )
    p_close.add_argument(
        "--pr", action="append", default=None, metavar="NNN",
        help="delivering PR ref(s) as #NNN or NNN, comma-separated or repeated. Only valid "
             "with --attest: APPENDS the real PR to the track's existing pr_ref (deduplicated, "
             "order kept, nothing replaced) instead of ops-attest:<date>. "
             "Without --attest, use `vnx objective link-pr` instead.",
    )
    p_close.add_argument(
        "--max-gh-calls", type=int, default=50, dest="max_gh_calls",
        metavar="N",
        help="cap live gh pr view calls for the track's pr_ref (default 50; a single "
             "close handles one track so the cap is rarely reached). Bounds the "
             "evidence gather so it is explicit rather than unbounded.",
    )
    p_close.set_defaults(func=cmd_objective_close)


def _add_objective_link_pr_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """`objective link-pr`: attach PR ref(s) to a track, retroactively."""
    p_link_pr = obj_sub.add_parser(
        "link-pr",
        help="manually link PR ref(s) to a track (retroactive/override; audited)",
    )
    common(p_link_pr)
    p_link_pr.add_argument("track_id")
    p_link_pr.add_argument(
        "pr", nargs="+",
        help="PR reference(s) as #NNN or NNN; comma-separated or repeated",
    )
    p_link_pr.add_argument(
        "--delivery", choices=("partial", "complete"), default="partial",
        help=_LINK_PR_DELIVERY_HELP,
    )
    p_link_pr.set_defaults(func=cmd_objective_link_pr)


def _add_objective_unlink_pr_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """`objective unlink-pr`: remove PR ref(s) and their delivery markers."""
    p_unlink_pr = obj_sub.add_parser(
        "unlink-pr",
        help="manually unlink PR ref(s) from a track (inverse of link-pr; operator-gated; "
             "audited); also removes their delivery markers",
    )
    common(p_unlink_pr)
    p_unlink_pr.add_argument("track_id")
    p_unlink_pr.add_argument(
        "pr", nargs="+",
        help="PR reference(s) as #NNN or NNN; comma-separated or repeated",
    )
    p_unlink_pr.add_argument(
        "--reason", default="",
        help="REQUIRED, non-empty: why this PR reference is being removed (audited; "
             "no silent bypass -- an empty reason is refused)",
    )
    p_unlink_pr.set_defaults(func=cmd_objective_unlink_pr)


def _add_objective_remove_dependency_parser(
    obj_sub: Any, common: Callable[[Any], None],
) -> None:
    """`objective remove-dependency`: drop one dependency edge from a track."""
    p_remove_dep = obj_sub.add_parser(
        "remove-dependency",
        help="remove one dependency edge from a track, by its full key "
             "(operator-gated; audited)",
    )
    common(p_remove_dep)
    p_remove_dep.add_argument("track_id", help="the dependent (from) track")
    p_remove_dep.add_argument("to_track_id", help="the track it depends on")
    p_remove_dep.add_argument(
        "--to-project-id", default="", dest="to_project_id",
        help="project of the to-track (default: --project-id)",
    )
    p_remove_dep.add_argument(
        "--reason", default="",
        help="REQUIRED, non-empty: why this edge is being removed (audited; "
             "no silent bypass -- an empty reason is refused)",
    )
    p_remove_dep.set_defaults(func=cmd_objective_remove_dependency)


def _add_objective_unmark_delivery_parser(
    obj_sub: Any, common: Callable[[Any], None],
) -> None:
    """`objective unmark-delivery`: strip the delivery marker of PR(s) on a track."""
    p_unmark_delivery = obj_sub.add_parser(
        "unmark-delivery",
        help="remove the delivery marker (partial|complete) of PR(s) on a track, returning "
             "them to unmarked; pr_ref is left alone (operator-gated; audited)",
    )
    common(p_unmark_delivery)
    p_unmark_delivery.add_argument("track_id")
    p_unmark_delivery.add_argument(
        "pr", nargs="+",
        help="PR reference(s) as #NNN or NNN; comma-separated or repeated",
    )
    p_unmark_delivery.add_argument(
        "--reason", default="",
        help="REQUIRED, non-empty: why this delivery marker is being removed (audited; "
             "no silent bypass -- an empty reason is refused)",
    )
    p_unmark_delivery.set_defaults(func=cmd_objective_unmark_delivery)


def _add_objective_reopen_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """`objective reopen`: move a done track back to active."""
    p_reopen = obj_sub.add_parser(
        "reopen",
        help="reopen a done track: done -> active (operator-gated, audited)",
    )
    common(p_reopen)
    p_reopen.add_argument("track_id")
    p_reopen.add_argument(
        "--approval-id", default="", dest="approval_id",
        help="operator approval token (REQUIRED)",
    )
    p_reopen.add_argument(
        "--reason", default="",
        help="reason for reopening (REQUIRED); stored with a pr_ref stamp for the re-close guard",
    )
    p_reopen.set_defaults(func=cmd_objective_reopen)


def _add_objective_add_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """`objective add`: create one ad-hoc track."""
    p_add = obj_sub.add_parser(
        "add",
        help="add an ad-hoc objective/track (thin wrapper over the single-writer)",
    )
    common(p_add)
    p_add.add_argument("track_id")
    p_add.add_argument("title")
    p_add.add_argument("goal_state", help="what 'done' looks like for this track")
    p_add.add_argument("--horizon", choices=_HORIZON_ORDER, default=None)
    p_add.add_argument("--priority", default=None)
    p_add.add_argument(
        "--lane-hint", choices=sorted(_VALID_LANE_HINTS), default=None, dest="lane_hint",
        help="descriptive dispatch-routing hint (governed|direct|unset); default unset",
    )
    p_add.add_argument(
        "--plan-scope", choices=plan_scope.PLAN_SCOPES, default=None, dest="plan_scope",
        help="REQUIRED for a new track: architecture (OI-PLAN-<track> is seeded, the "
             "plan-gate runs) or light (no plan-gate)",
    )
    p_add.set_defaults(func=cmd_objective_add)


def _add_objective_set_goal_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """`objective set-goal`: repair a too-thin goal on an existing track."""
    p_set_goal = obj_sub.add_parser(
        "set-goal",
        help="repair a too-thin track goal: set goal_state on an existing track "
             "(validated against the plan-gate's goal_min_chars threshold)",
    )
    common(p_set_goal)
    p_set_goal.add_argument("track_id")
    p_set_goal.add_argument(
        "goal",
        help="what 'done' looks like for this track (>= goal_min_chars meaningful chars)",
    )
    p_set_goal.set_defaults(func=cmd_objective_set_goal)


def _add_objective_set_autonomous_promotion_parser(obj_sub: Any, common: Callable[[Any], None]) -> None:
    p = obj_sub.add_parser(
        "set-autonomous-promotion",
        help="set the track opt-in autonomous_promotion_eligible (true|false); default false",
    )
    common(p)
    p.add_argument("track_id")
    p.add_argument("eligible", choices=("true", "false"))
    p.set_defaults(func=cmd_objective_set_autonomous_promotion)


def _add_objective_write_parsers(obj_sub: Any, common: Callable[[Any], None]) -> None:
    """The `objective` write actions, one builder each.

    Extracted from ``_build_parser`` (the functies-onder-200 track): that function
    is far past the 70-executable-line ratchet, so the domain moves out in the
    order the actions were originally added. ``set-horizon`` (OI-2272) lives here
    inline: it is the newest write action and has no separate builder yet.
    """
    _add_objective_close_parser(obj_sub, common)
    _add_objective_link_pr_parser(obj_sub, common)
    _add_objective_unlink_pr_parser(obj_sub, common)
    _add_objective_remove_dependency_parser(obj_sub, common)
    _add_objective_unmark_delivery_parser(obj_sub, common)
    _add_objective_reopen_parser(obj_sub, common)
    _add_objective_set_autonomous_promotion_parser(obj_sub, common)
    _add_objective_add_parser(obj_sub, common)
    _add_objective_set_goal_parser(obj_sub, common)

    p_set_horizon = obj_sub.add_parser(
        "set-horizon", help="move an existing track to now|next|later (audited)")
    common(p_set_horizon)
    p_set_horizon.add_argument("track_id")
    p_set_horizon.add_argument("horizon", choices=_HORIZON_ORDER)
    p_set_horizon.set_defaults(func=cmd_objective_set_horizon)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vnx", description="VNX planning read surface")
    sub = parser.add_subparsers(dest="domain", required=True)

    obj = sub.add_parser("objective", aliases=["horizon"], help="strategic-layer objectives (tracks)")
    obj_sub = obj.add_subparsers(dest="action", required=True)

    def _common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--project-id", default=None)
        p.add_argument("--state-dir", default="")
        p.add_argument("--json", action="store_true", help="emit JSON instead of a table")

    _add_objective_list_parser(obj_sub, _common)

    _add_objective_show_sync_drift_parsers(obj_sub, _common)
    _add_objective_reconcile_parser(obj_sub, _common)

    _add_objective_write_parsers(obj_sub, _common)

    _add_objective_hint_and_review_parsers(obj_sub, _common)

    _add_planning_parsers(sub, obj_sub, _common)

    # ------------------------------------------------------------------
    # plan-gate subcommand (PM plan-first gate)
    # ------------------------------------------------------------------
    _add_plan_gate_parsers(sub, _common)

    return parser


def _add_objective_show_sync_drift_parsers(obj_sub, _common) -> None:
    p_show = obj_sub.add_parser("show", help="show one objective")
    _common(p_show)
    p_show.add_argument("track_id")
    p_show.set_defaults(func=cmd_objective_show)

    p_sync = obj_sub.add_parser(
        "sync",
        help="import one named ROADMAP file -> tracks (CHECK by default; --apply to write)",
    )
    _common(p_sync)
    p_sync.add_argument("--apply", action="store_true",
                        help="apply the idempotent projection (default: dry-run check)")
    p_sync.add_argument("--roadmap", default=None, metavar="FILE", help=_SYNC_ROADMAP_HELP)
    p_sync.set_defaults(func=cmd_objective_sync)

    p_drift = obj_sub.add_parser(
        "drift",
        help="advisory drift-gate: report declared-vs-derived divergence (exit 0); drift reports, `objective reconcile` fixes",
    )
    _common(p_drift)
    p_drift.add_argument(
        "--repo-root", default="", dest="repo_root",
        metavar="PATH",
        help="git repo root for ROADMAP lookups (default: auto-resolved from project root)",
    )
    p_drift.set_defaults(func=cmd_objective_drift)


def _add_objective_reconcile_parser(obj_sub, _common) -> None:
    p_reconcile = obj_sub.add_parser(
        "reconcile",
        help="batch git-grounded auto-close: verify PR merge state via gh and close done tracks",
    )
    _common(p_reconcile)
    p_reconcile.add_argument(
        "--apply", action="store_true",
        help="close CONFIRMED tracks (default: check only — no phase writes)",
    )
    p_reconcile.add_argument(
        "--allow-closed-siblings", action="store_true", dest="allow_closed_siblings",
        help="CONFIRMED if ≥1 PR merged even when siblings are CLOSED-unmerged",
    )
    p_reconcile.add_argument(
        "--max-gh-calls", type=int, default=50, dest="max_gh_calls",
        metavar="N",
        help="cap live gh pr view calls per run (default 50; excess → deferred). "
             "Bounds ONLY gh pr view calls — other git calls (the single batched "
             "ls-remote dispatch-branch probe, OI-1078) are not counted",
    )
    p_reconcile.add_argument(
        "--repo-root", default="", dest="repo_root",
        metavar="PATH",
        help="git repo root for gh calls (default: auto-resolved from project root)",
    )
    p_reconcile.set_defaults(func=cmd_objective_reconcile)


def _add_objective_hint_and_review_parsers(obj_sub, _common) -> None:
    p_lane_hint = obj_sub.add_parser(
        "set-lane-hint",
        help="set the descriptive dispatch lane_hint (governed|direct|unset) on a track",
    )
    _common(p_lane_hint)
    p_lane_hint.add_argument("track_id")
    p_lane_hint.add_argument("lane_hint", choices=sorted(_VALID_LANE_HINTS))
    p_lane_hint.set_defaults(func=cmd_objective_set_lane_hint)

    p_plan_scope = obj_sub.add_parser(
        "set-plan-scope",
        help="set a track's plan_scope by hand (the only way down to light); --reason required",
    )
    _common(p_plan_scope)
    p_plan_scope.add_argument("track_id")
    p_plan_scope.add_argument("plan_scope", choices=plan_scope.PLAN_SCOPES)
    p_plan_scope.add_argument("--reason", default="", help="REQUIRED: why the scope changes")
    p_plan_scope.set_defaults(func=cmd_objective_set_plan_scope)

    p_ps_review = obj_sub.add_parser(
        "plan-scope", help="clean up open OI-PLAN: review proposes a scope per track, confirm needs --approval-id",
    ).add_subparsers(dest="scope_action", required=True).add_parser(
        "review", help="list tracks with an open OI-PLAN and the proposed scope (read-only)",
    )
    _common(p_ps_review)
    p_ps_review.add_argument("--confirm", default="", help="comma-separated tracks whose proposal to store")
    p_ps_review.add_argument("--confirm-all", action="store_true", help="confirm every track the review prints")
    p_ps_review.add_argument("--approval-id", default="", help="REQUIRED with --confirm/--confirm-all")
    p_ps_review.set_defaults(func=cmd_objective_plan_scope_review)

    p_rec_review = obj_sub.add_parser(
        "reconcile-review",
        help="record an operator review of a reconcile run (ok or false-candidate)",
    )
    _common(p_rec_review)
    p_rec_review.add_argument("run_id", help="run_id from reconcile_history.ndjson")
    p_rec_review.add_argument("--reviewer", required=True, help="reviewer name or id")
    p_rec_review.add_argument(
        "--verdict", required=True,
        choices=["ok", "false-candidate"],
        help="ok = candidate is correct; false-candidate = reconcile over-nominated this track",
    )
    p_rec_review.add_argument("--note", default="", help="optional review note")
    p_rec_review.set_defaults(func=cmd_objective_reconcile_review)

    p_rec_streak = obj_sub.add_parser(
        "reconcile-streak",
        help="compute the consecutive clean-run streak for the VNX_AUTO_CLOSE flip decision",
    )
    _common(p_rec_streak)
    p_rec_streak.set_defaults(func=cmd_objective_reconcile_streak)


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        args.project_id = resolve_stamp_project_id(
            args.project_id or os.environ.get("VNX_PROJECT_ID"),
            _resolve_state_dir(getattr(args, "state_dir", "")) / "runtime_coordination.db")
    except TenantUnresolved as exc:
        print(f"{exc} (ADR-007). No change made.", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
