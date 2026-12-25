#!/usr/bin/env python3
"""vnx track — manage feature-tracks in the VNX orchestration system."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Any

from vnx_cli import _engine


def _resolve_state_dir(
    project_dir: str | Path,
    project_id: str | None = None,
    project_dir_explicit: bool = False,
) -> Path:
    # Canonical data-root chain, so pip installs work without .vnx-data/ inside the
    # project. An explicit project_id selects that project's store (ADR-007).
    try:
        return _engine.resolve_project_state_dir(project_dir, project_id, project_dir_explicit)
    except _engine.ProjectStoreError as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        sys.exit(2)


def _state_dir_for(args) -> Path:
    return _resolve_state_dir(
        args.project_dir,
        getattr(args, "project_id", None),
        project_dir_explicit=args.project_dir != ".",
    )


def _require_tracks_lib(state_dir: Path) -> Any:
    _engine.ensure_engine_on_path()
    import tracks as tracks_lib
    return tracks_lib


def _resolve_project_id_for_read(args) -> str:
    """Resolve project_id for read-only commands (list/show).

    Falls back to resolve_project_id() when --project-id not supplied.
    Raises SystemExit if project_id cannot be determined.
    """
    pid = getattr(args, "project_id", None)
    if pid:
        return pid

    _engine.ensure_engine_on_path()
    from project_root import resolve_project_id
    try:
        return resolve_project_id(getattr(args, "project_dir", "."))
    except RuntimeError as exc:
        print(
            f"  Error: --project-id not supplied and auto-resolution failed: {exc}",
            file=sys.stderr,
        )
        sys.exit(2)


def _format_table(rows: list[dict[str, Any]]) -> str:
    """Format tracks list as aligned table."""
    if not rows:
        return "  (no tracks)"

    lines = [f"  {'PHASE':<8} {'NEXT':<5} {'PROJECT':<16} {'ID':<12} {'TITLE':<38} {'PR':<15}"]
    lines.append("  " + "-" * 96)

    for r in rows:
        phase = r.get("phase", "")
        next_flag = "*" if r.get("next_up") else " "
        pid = (r.get("project_id") or "")[:14]
        tid = r.get("track_id", "")
        title = (r.get("title") or "")[:36]
        pr = (r.get("pr_ref") or "")[:14]
        lines.append(f"  {phase:<8} {next_flag:<5} {pid:<16} {tid:<12} {title:<38} {pr:<15}")

    return "\n".join(lines)


def _cmd_new(args) -> int:
    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    try:
        track = tracks_lib.create_track(
            state_dir,
            args.track_id,
            project_id,
            args.title,
            args.goal,
            priority=getattr(args, "priority", None),
        )
        print(f"  Created track {track['track_id']} [{project_id}]: {track['title']}")
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _cmd_activate(args) -> int:
    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    reason = getattr(args, "reason", None)
    try:
        track = tracks_lib.transition_phase(
            state_dir, args.track_id, project_id,
            to_phase="active",
            actor="operator",
            reason=reason,
        )
        print(f"  Activated {track['track_id']} [{project_id}] (phase: {track['phase']})")
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _cmd_park(args) -> int:
    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    reason = getattr(args, "reason", None)
    try:
        track = tracks_lib.transition_phase(
            state_dir, args.track_id, project_id,
            to_phase="parked",
            actor="operator",
            reason=reason,
        )
        print(f"  Parked {track['track_id']} [{project_id}] (phase: {track['phase']})")
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _cmd_unpark(args) -> int:
    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    reason = getattr(args, "reason", None)
    try:
        track = tracks_lib.transition_phase(
            state_dir, args.track_id, project_id,
            to_phase="queued",
            actor="operator",
            reason=reason,
        )
        print(f"  Unparked {track['track_id']} [{project_id}] (phase: {track['phase']})")
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _cmd_done(args) -> int:
    """Close a track on the evidence `objective close` asks for. --reason is required."""
    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    try:
        track = tracks_lib.get_track(state_dir, args.track_id, project_id)
        if track is None or track["phase"] == "done":
            # Unknown or already done: the single writer refuses, or does nothing.
            track = tracks_lib.transition_phase(
                state_dir, args.track_id, project_id,
                to_phase="done", actor="operator", reason=args.reason,
            )
        else:
            rc = _close_on_evidence(args, state_dir, tracks_lib)
            if rc:
                return rc
            track = tracks_lib.get_track(state_dir, args.track_id, project_id)
        print(f"  Closed {track['track_id']} [{project_id}] (phase: {track['phase']})")
        print(f"  Reason: {args.reason}")
        if track.get("completed_at"):
            print(f"  completed_at: {track['completed_at']}")
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _close_on_evidence(args, state_dir: Path, tracks_lib: Any) -> int:
    """Walk the track to done when the close evidence is there; 0 closed, else the exit code.

    Nothing is written unless the read-only derivation already says 'done'.
    """
    import objective_reconcile
    import planning_cli
    import track_reconciler

    track_id, project_id = args.track_id, args.project_id
    repo_root = Path(args.project_dir).resolve() if args.project_dir != "." else None
    evidence = objective_reconcile.gather_close_evidence(
        state_dir, project_id, track_id, repo_root=repo_root)
    merged = evidence["merged_pr_numbers"]
    result = track_reconciler.peek_derived_status(
        state_dir, track_id, project_id, repo_root=repo_root, _merged_pr_numbers=merged)
    if result["derived_status"] == "done":
        result = track_reconciler.close_track_if_done(
            state_dir, track_id, project_id, actor="operator", reason=args.reason,
            repo_root=repo_root, merged_pr_numbers=merged)
        action = result["action"]
        if action == "closed":
            return 0
        if action != "noop_not_terminal":
            hint = " (track is parked: un-park it first)" if action == "rejected_parked" else ""
            print(f"  Error: not closed: {action}{hint} {result.get('error', '')}".rstrip(),
                  file=sys.stderr)
            return 1

    # A PR without an answer from gh is unknown, not unmerged.
    if planning_cli._close_gh_unavailable(evidence):
        unread = evidence["pr_numbers"] - merged
    else:
        unread = {r["number"] for r in evidence["pr_results"] if r["state"] is None} - merged
    _print_not_closed(args, state_dir, tracks_lib, result, evidence, unread)
    return 2


def _print_not_closed(args, state_dir: Path, tracks_lib: Any, result: dict[str, Any],
                      evidence: dict[str, Any], unread: set) -> None:
    """Name on stderr what is missing, then the two commands that close the track."""
    from track_reconciler import TERMINAL_DISPATCH_STATES

    track_id, project_id = args.track_id, args.project_id
    lines = [f"Track {track_id} [{project_id}] was NOT closed."]
    if unread:
        lines.append(f"GitHub could not be read (gh={evidence['gh_health']}): "
                     f"{_pr_list(unread)} not verified, so the evidence is unknown.")
    else:
        lines.append(f"Missing: derived status is '{result['derived_status']}', not 'done'.")
    open_prs = evidence["pr_numbers"] - evidence["merged_pr_numbers"] - unread
    if open_prs:
        lines.append(f"Open PRs: {_pr_list(open_prs)}")
    over = TERMINAL_DISPATCH_STATES | {"withdrawn"}
    open_work = [
        f"{d['dispatch_id']} ({d['state']})"
        for d in tracks_lib.get_linked_dispatches(state_dir, track_id, project_id)
        if d["state"] not in over
    ]
    if open_work:
        lines.append(f"Open deliverables: {', '.join(open_work)}")
    blockers = [
        o["oi_id"] for o in tracks_lib.get_linked_open_items(state_dir, track_id, project_id)
        if o["link_type"] == "blocks"
    ]
    if blockers:
        lines.append(f"Open blocker items: {', '.join(blockers)}")
    deps = (result.get("blocking_detail") or {}).get("blocking_deps") or []
    if deps:
        lines.append(f"Unfinished dependencies: {', '.join(d['track_id'] for d in deps)}")
    if result.get("delivery_hold"):
        lines.append(f"Delivery hold: {result['delivery_hold']['reason']}")
    base = f"vnx objective close {shlex.quote(track_id)} --project-id {shlex.quote(project_id)}"
    lines.append("When the evidence is there:")
    lines.append(f"  {base} --apply --approval-id <id>")
    lines.append("For work without a PR:")
    lines.append(f'  {base} --attest "<reason>" --apply --approval-id <id>')
    print("\n".join(f"  {line}" for line in lines), file=sys.stderr)


def _pr_list(numbers: set) -> str:
    return ", ".join(f"#{n}" for n in sorted(numbers))


def _cmd_oi_close(args) -> int:
    """Non-destructively close a track open-item (sets resolved_at)."""
    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    try:
        tracks_lib.unlink_open_item(
            state_dir, args.track_id, project_id, args.oi_id, args.link_type,
            reason=args.reason,
            actor="operator",
        )
        print(f"  Resolved OI {args.oi_id!r} [{args.link_type}] on track {args.track_id} [{project_id}]")
        print(f"  Reason: {args.reason}")
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _require_dispatch_register():
    _engine.ensure_engine_on_path()
    import dispatch_register
    return dispatch_register


def _cmd_dispatch(args) -> int:
    """Create a dispatch row for a track (state=proposed)."""
    from datetime import datetime, timezone

    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    track = tracks_lib.get_track(state_dir, args.track_id, project_id)
    if not track:
        print(f"  Error: track not found: ({args.track_id!r}, {project_id!r})", file=sys.stderr)
        return 1

    dispatch_id = (
        f"{args.track_id}-{args.pr}"
        f"-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    )
    register = _require_dispatch_register()
    try:
        register.register_proposed_track_dispatch(
            state_dir, dispatch_id, args.terminal, args.track_id, args.pr,
            project_id=project_id,
        )
        print(f"  Created dispatch {dispatch_id}")
        print(f"  State: proposed (awaiting operator_approved_at)")
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _cmd_list(args) -> int:
    all_projects = getattr(args, "all_projects", False)
    if all_projects:
        project_id = ""
    else:
        project_id = _resolve_project_id_for_read(args)

    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    phase = getattr(args, "phase", None)

    try:
        rows = tracks_lib.list_tracks(
            state_dir, project_id, phase=phase, all_projects=all_projects
        )
        print(_format_table(rows))
        return 0
    except Exception as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 1


def _cmd_show(args) -> int:
    project_id = _resolve_project_id_for_read(args)
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    track = tracks_lib.get_track(state_dir, args.track_id, project_id)
    if not track:
        print(f"  Error: track not found: ({args.track_id!r}, {project_id!r})", file=sys.stderr)
        return 1

    print(f"  Track: {track['track_id']}  [{track.get('project_id', project_id)}]")
    print(f"  Title: {track['title']}")
    print(f"  Goal:  {track['goal_state']}")
    print(f"  Phase: {track['phase']}")
    print(f"  Next:  {'yes' if track.get('next_up') else 'no'}")
    print(f"  PR:    {track.get('pr_ref') or '-'}")
    print(f"  Priority: {track.get('priority') or '-'}")

    dispatches = tracks_lib.get_linked_dispatches(state_dir, args.track_id, project_id)
    print(f"\n  Dispatches ({len(dispatches)}):")
    for d in dispatches:
        print(f"    {d.get('dispatch_id', ''):<40} state={d.get('state', '')}")

    ois = tracks_lib.get_linked_open_items(state_dir, args.track_id, project_id)
    print(f"\n  Open Items ({len(ois)}):")
    for oi in ois:
        print(f"    {oi.get('oi_id', ''):<20} [{oi.get('link_type', '')}]")

    receipts = tracks_lib.get_recent_receipts(state_dir, args.track_id, project_id, limit=5)
    print(f"\n  Recent Receipts ({len(receipts)}):")
    for r in receipts:
        print(f"    {r.get('event_type', ''):<25} {r.get('occurred_at', '')}")

    return 0


def _cmd_set_goal(args) -> int:
    """Repair a too-thin track goal (alias for `vnx objective set-goal`).

    ``goal_state`` is set only at creation time (``new --goal`` / ``objective add``),
    and ``vnx track show`` is the surface that displays it — so the track group is
    where a track operator looks to repair a goal the plan-gate refuses. Delegates
    to the same ``tracks_lib.set_goal`` single-writer as the objective verb; the
    threshold comes from the plan-gate's own source so the two never drift.
    """
    project_id = args.project_id
    state_dir = _state_dir_for(args)
    tracks_lib = _require_tracks_lib(state_dir)

    import plan_gate_panel
    min_goal_chars = plan_gate_panel.load_goal_min_chars()

    try:
        track = tracks_lib.set_goal(
            state_dir, args.track_id, project_id, args.goal,
            min_goal_chars=min_goal_chars, actor="operator",
        )
    except tracks_lib.GoalTooThinError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except tracks_lib.TrackNotFoundError as exc:
        print(f"  Error: {exc}", file=sys.stderr)
        return 2

    print(
        f"  Set goal_state on {track['track_id']} [{project_id}] "
        f"({len(args.goal.strip())} meaningful chars)"
    )
    return 0


def vnx_track(args) -> int:
    sub = getattr(args, "track_subcommand", None)
    if sub == "new":
        return _cmd_new(args)
    elif sub == "activate":
        return _cmd_activate(args)
    elif sub == "park":
        return _cmd_park(args)
    elif sub == "unpark":
        return _cmd_unpark(args)
    elif sub == "done":
        return _cmd_done(args)
    elif sub == "oi-close":
        return _cmd_oi_close(args)
    elif sub == "dispatch":
        return _cmd_dispatch(args)
    elif sub == "set-goal":
        return _cmd_set_goal(args)
    elif sub == "list":
        return _cmd_list(args)
    elif sub == "show":
        return _cmd_show(args)
    else:
        print("  vnx track: missing subcommand. See `vnx track --help`")
        return 1
