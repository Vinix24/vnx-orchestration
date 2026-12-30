"""worktree_removal_guard.py — the one gate before a worktree is removed (PR-4a).

Holds the tree's slot through the removal, keeps it when process liveness is
unknown, and revalidates HEAD + a clean status under the slot before removing.
The removal is bound to the HEAD sha its caller evaluated: a tree that moved
off that sha is refused (``head_moved``), never force-removed.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from worktree_lane_files import LaneFiles

from gate_worktree import _release_lifetime_lock, _worktree_lock, gate_lifetime_lock_path
from nested_repository import IGNORE_NESTED, find_nested_repository

log = logging.getLogger(__name__)

REASON_REMOVED = "removed"
REASON_DRY_RUN = "dry_run"
REASON_ABSENT = "absent"
REASON_OCCUPIED = "occupied"
REASON_SLOT_UNAVAILABLE = "slot_unavailable"
REASON_GATE_SEAT_LIVE = "gate_seat_live"
REASON_GATE_SEAT_UNKNOWN = "gate_seat_unknown"
REASON_LIVENESS_ALIVE = "liveness_alive"
REASON_LIVENESS_UNKNOWN = "liveness_unknown"
REASON_DIRTY = "dirty"
REASON_HEAD_MOVED = "head_moved"
REASON_GIT_UNMEASURABLE = "git_unmeasurable"
REASON_SALVAGE_UNPROVEN = "salvage_unproven"
REASON_REMOVE_FAILED = "remove_failed"
REASON_DECISION_UNRECORDED = "decision_unrecorded"

_GATE_PREFIX = "gate-"
_UNOWNED_AGE_KEY = "VNX_WORKTREE_UNOWNED_MIN_AGE_DAYS"


@dataclass(frozen=True)
class GuardResult:
    removed: bool
    reason: str
    detail: str = ""
    dry_run: bool = False
    would_remove: bool = False


def _git(cwd: Path, args: "list[str]") -> "tuple[bool, str]":
    try:
        p = subprocess.run(
            ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if p.returncode != 0:
        return False, (p.stderr or p.stdout or "").strip() or "git failed"
    return True, p.stdout


def _evidence(
    wt: Path, dirty_proof: "Optional[Callable[[], str]]" = None,
    proof_reason: str = REASON_SALVAGE_UNPROVEN,
) -> "tuple[Optional[str], str, str]":
    """HEAD plus, when a salvage proof is supplied, that proof's verdict.

    ``dirty_proof`` is only set by a caller that wrote and verified a salvage
    (``--include-dirty``); it is re-run here on every sample, including the one
    under the repository lock right before the removal. It runs whether or not
    the ordinary status is clean: ``git status --porcelain`` does not list
    ignored files, yet the salvage archives them, so a clean status is no
    evidence that the archived ignored content is still the content on disk.
    Without a proof nothing changes: a change is ``dirty``, never a pass."""
    ok, head = _git(wt, ["rev-parse", "HEAD"])
    if not ok or not head.strip():
        return None, REASON_GIT_UNMEASURABLE, f"HEAD: {head}"
    ok, status = _git(wt, ["status", "--porcelain", IGNORE_NESTED])
    if not ok:
        return None, REASON_GIT_UNMEASURABLE, f"status: {status}"
    if dirty_proof is not None:
        problem = dirty_proof()
        if problem:
            return None, proof_reason, problem
    elif (nested := find_nested_repository(wt)) is not None:
        return None, REASON_DIRTY, f"nested_repository: {nested}"
    elif status.strip():
        return None, REASON_DIRTY, "uncommitted or untracked changes"
    return head.strip(), "", ""


def liveness_refusal(dispatch_id: str, root: Path) -> "tuple[str, str]":
    """``(reason, detail)`` when a live or unmeasurable holder keeps the tree.

    Public because the sweep gates on this before it salvages: a tree with a
    live holder is kept with this reason, never salvaged first."""
    if not dispatch_id:
        return "", ""
    from dispatch_process_registry import live_process_groups

    try:
        report = live_process_groups(dispatch_id, repo_root=root)
    except OSError as exc:
        return REASON_LIVENESS_UNKNOWN, f"registry not measurable: {exc}"
    if report.unmeasurable:
        return REASON_LIVENESS_UNKNOWN, report.unmeasurable
    if report.alive:
        return REASON_LIVENESS_ALIVE, f"process group(s) {list(report.alive)} still alive"
    if report.unknown:
        return REASON_LIVENESS_UNKNOWN, f"process group(s) {list(report.unknown)} not measurable"
    return "", ""


def _branch_dispatch_id(wt: Path) -> "tuple[str, str]":
    """``(id of branch dispatch/<id> or "", why the branch could not be read or "")``."""
    ok, branch = _git(wt, ["rev-parse", "--abbrev-ref", "HEAD"])
    if not ok or not branch.strip():
        return "", f"branch: {branch}"
    m = re.fullmatch(r"dispatch/([A-Za-z0-9][A-Za-z0-9_-]*)", branch.strip())
    return (m.group(1) if m else ""), ""


def _unowned_refusal(wt: Path) -> "tuple[str, str]":
    """``("", "")`` only when a tree without a dispatch id is old and ``lsof`` finds no working
    directory or open file inside it.

    Limit: without root, ``lsof`` sees only processes of the current user."""
    import config_registry
    from worktree_inventory import age_days

    raw = str(config_registry.get(_UNOWNED_AGE_KEY) or "").strip()
    if not (raw.isascii() and raw.isdecimal()):
        return "age_unmeasurable", f"{_UNOWNED_AGE_KEY}={raw!r} is not a whole number of days"
    age = age_days(wt)
    if age is None:
        return "age_unmeasurable", f"age of {wt} is not measurable"
    if age <= int(raw):
        return "too_young", f"{age} day(s) old, a tree without a dispatch id must be older than {raw}"
    try:
        p = subprocess.run(
            ["lsof", "-t", "+D", str(wt.resolve())], capture_output=True, text=True, timeout=120,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return REASON_LIVENESS_UNKNOWN, f"lsof not measurable: {type(exc).__name__}: {exc}"
    if p.stdout.split():
        return REASON_LIVENESS_ALIVE, f"process(es) {p.stdout.split()} use the tree"
    if p.returncode == 1 and not p.stderr.strip():
        return "", ""
    return REASON_LIVENESS_UNKNOWN, f"lsof exit {p.returncode}: {p.stderr.strip()[:300]}"


def _no_recheck() -> "tuple[str, str]":
    return "", ""


def _gate_seat(wt: Path, dry_run: bool) -> "tuple[Optional[int], Optional[GuardResult]]":
    sidecar = gate_lifetime_lock_path(wt)
    fd = None
    try:
        fd = os.open(sidecar, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None, GuardResult(
            False, REASON_GATE_SEAT_LIVE, f"{sidecar} is held by a live gate seat", dry_run,
        )
    except FileNotFoundError:
        return None, GuardResult(False, REASON_GATE_SEAT_UNKNOWN, f"no sidecar at {sidecar}", dry_run)
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        return None, GuardResult(False, REASON_GATE_SEAT_UNKNOWN, f"{sidecar}: {exc}", dry_run)
    return fd, None


def _dispatch_slot(
    dispatch_id: str, wt: Path, root: Path, dry_run: bool,
) -> "tuple[object | None, Optional[GuardResult]]":
    """Hold the dispatch's occupancy slot for the duration of the assessment.

    The slot is really acquired and released even when *dry_run* is true — the
    guard must prove that no process holds it — so a read-only run briefly
    holds a real slot, and a concurrent claim or reap for the same dispatch id
    can transiently observe it held.
    """
    import dispatch_worktree_isolation as dwi

    claims = dwi._claim_dir(root)
    reason = ""
    try:
        state = dwi.probe_occupancy(claims, dispatch_id)
        if state == "held":
            return None, GuardResult(False, REASON_OCCUPIED, f"dispatch {dispatch_id!r} holds the slot", dry_run)
        if state not in ("absent", "released"):
            return None, GuardResult(False, REASON_SLOT_UNAVAILABLE, f"occupancy state {state!r}", dry_run)
        fh, reason = dwi._hold_occupancy_for_reap(dispatch_id, wt, root, None)
        if fh is None and dwi.probe_occupancy(claims, dispatch_id) == "held":
            return None, GuardResult(False, REASON_OCCUPIED, reason, dry_run)
    except OSError as exc:
        return None, GuardResult(False, REASON_SLOT_UNAVAILABLE, f"occupancy not measurable: {exc}", dry_run)
    if fh is None:
        return None, GuardResult(False, REASON_SLOT_UNAVAILABLE, reason, dry_run)
    return fh, None


def _record_removal_decision(dispatch_id: str, wt: Path, head: str, *,
                            evidence: str = "clean status") -> str:
    """Persist the removal decision before the tree is removed (ADR-005).

    Returns ``""`` only when the line actually landed in the ledger; anything
    else is the named reason the write produced no recorded evidence.
    """
    try:
        from state_mutation import emit_state_mutation
    except ImportError as exc:
        return f"state_mutation is not importable: {exc}"
    # The existing helper carries three free fields; together they name the
    # dispatch, the tree and the evidence that cleared it.
    section = (
        f"head={head} dispatch_id={dispatch_id or '-'} "
        f"evidence={evidence}, HEAD unchanged under the repository lock"
    )
    try:
        result = emit_state_mutation(
            str(wt),
            trigger=f"worktree_remove:{dispatch_id or '-'}",
            section=section,
        )
    except Exception as exc:  # a failed ledger write must refuse, never remove
        return f"emit_state_mutation raised: {exc}"
    if result is None:
        return "emit_state_mutation reported no write"
    status = getattr(result, "status", None)
    if status not in ("appended", "duplicate"):
        return f"emit_state_mutation status {status!r} is not a recorded write"
    return ""


def _head_moved(expected_head: str, observed: str, where: str) -> "tuple[str, str]":
    return REASON_HEAD_MOVED, (
        f"HEAD moved {expected_head[:12]} -> {observed[:12]}{where}: "
        "the worktree no longer sits on the HEAD evaluate_candidate cleared"
    )


def _assess(
    wt: Path, root: Path, dispatch_id: str, expected_head: str, *, dry_run: bool,
    pause_hook: "Optional[Callable[[str], None]]",
    before_remove: "Optional[Callable[[str], None]]" = None,
    dirty_proof: "Optional[Callable[[], str]]" = None,
    lane: "Optional[LaneFiles]" = None,
    recheck: "Callable[[], tuple[str, str]]" = _no_recheck,
) -> GuardResult:
    """Judge and (unless dry_run) remove, while the caller holds the slot.

    ``before_remove`` runs last among the steps that can refuse: under the
    repository lock, after the revalidation and after the removal decision is
    persisted, immediately before ``git worktree remove``. A result that keeps
    the tree therefore never had its lock dropped.

    ``dirty_proof`` (``--include-dirty``) lets a tree through only while it
    keeps returning "": it runs on every evidence sample, including the one
    under the repository lock, and also when the ordinary status is clean (a
    changed ignored file is invisible to ``git status --porcelain`` but not to
    the salvage's ``verify``), so later work keeps the tree."""
    evidence = partial(_evidence, wt, dirty_proof)
    if lane is not None:
        evidence = partial(_evidence, wt, lane.proof, REASON_DIRTY)
    reason, detail = liveness_refusal(dispatch_id, root)
    if not reason:
        reason, detail = recheck()
    if not reason:
        head, reason, detail = evidence()
    if not reason and head != expected_head:
        reason, detail = _head_moved(expected_head, head, "")
    if not reason and pause_hook is not None:
        pause_hook("before_revalidation")
        again, reason, detail = evidence()
        if not reason and again != head:
            reason, detail = REASON_HEAD_MOVED, f"HEAD moved {head[:12]} -> {again[:12]}"
    if reason:
        return GuardResult(False, reason, detail, dry_run)
    if dry_run:
        return GuardResult(
            False, REASON_DRY_RUN, "clean under the slot", dry_run=True, would_remove=True,
        )
    with _worktree_lock(root):
        # Revalidate every call, not only with a pause_hook: taking the
        # repository lock can block, and anything written into the tree or
        # committed there during that wait must be seen before it is deleted.
        again, reason, detail = evidence()
        if not reason and again != expected_head:
            reason, detail = _head_moved(expected_head, again, " under the repository lock")
        if reason:
            return GuardResult(False, reason, detail, dry_run)
        failure = _record_removal_decision(
            dispatch_id, wt, again,
            evidence="verified salvage" if dirty_proof is not None else "clean status",
        )
        if failure:
            return GuardResult(False, REASON_DECISION_UNRECORDED, failure, dry_run)
        reason, detail = recheck()
        if reason:
            return GuardResult(False, reason, detail)
        return _remove_under_lock(wt, root, before_remove, lane)


def _remove_under_lock(
    wt: Path, root: Path, before_remove: "Optional[Callable[[str], None]]",
    lane: "Optional[LaneFiles]",
) -> GuardResult:
    """The last steps, under the caller's repository lock and after the persisted decision."""
    if lane is not None:
        refused = lane.archive(root)
        if refused:
            reason, _, detail = refused.partition(": ")
            return GuardResult(False, reason, detail)
    # Every refusal that needs no removal attempt is behind us now, so this is the first
    # point at which the caller may drop a lock: a tree the guard keeps keeps its lock.
    if before_remove is not None:
        before_remove("before_remove")
    if lane is None:
        ok, detail = _git(root, ["worktree", "remove", "--force", str(wt)])
    else:  # never --force; git still deletes ignored files, so lane.remove measures right before it
        ok, detail = lane.remove(lambda: _git(root, ["worktree", "remove", str(wt)]))
    if ok:
        return GuardResult(True, REASON_REMOVED)
    return GuardResult(False, REASON_REMOVE_FAILED, detail)


def _slotless(
    wt: Path, kind: str, dry_run: bool, assess: "Callable[..., GuardResult]",
) -> "tuple[str, Optional[GuardResult]]":
    """A tree whose directory names no dispatch: ``(id from its branch, None)`` or a final result.

    Only inventory kind ``other`` may use its branch id or go without one."""
    from worktree_inventory import KIND_OTHER

    if kind != KIND_OTHER:
        return "", GuardResult(
            False, REASON_SLOT_UNAVAILABLE, "no dispatch_id for the occupancy slot", dry_run,
        )
    dispatch_id, unreadable = _branch_dispatch_id(wt)
    if unreadable:
        return "", GuardResult(False, REASON_GIT_UNMEASURABLE, unreadable, dry_run)
    if dispatch_id:
        return dispatch_id, None
    return "", assess(dispatch_id="", recheck=partial(_unowned_refusal, wt))


def guarded_remove(
    worktree_path: Path,
    *,
    expected_head: str,
    dispatch_id: str,
    repo_root: Path,
    dry_run: bool = True,
    pause_hook: "Optional[Callable[[str], None]]" = None,
    before_remove: "Optional[Callable[[str], None]]" = None,
    dirty_proof: "Optional[Callable[[], str]]" = None,
    lane: "Optional[LaneFiles]" = None,
    kind: str = "",
) -> GuardResult:
    """Remove only on evidence measured under the held slot; ``dry_run`` removes nothing.

    Every refusal has a reason.  The clean/HEAD evidence is taken again under
    the repository lock immediately before the removal, so a change made while
    the guard waited for that lock is refused instead of force-removed.
    *expected_head* is the sha ``evaluate_candidate`` judged: the removal is
    bound to it, and a tree whose HEAD is no longer that sha is refused with
    ``head_moved`` naming both shas — a commit made after the evidence
    evaluation never rides along on it.
    *pause_hook* (before the repository lock) exists so a test can move the
    evidence during the lock wait.  *before_remove* runs inside that lock
    after the revalidation and after the removal decision is persisted,
    immediately before ``git worktree remove`` — every refusal is behind it,
    so a hook that drops a lock can never unlock a tree the guard keeps.  The
    removal decision is persisted to the state-mutation ledger before
    ``git worktree remove``; if that write does not land, nothing is removed.
    *dirty_proof* re-proves a verified salvage on every evidence sample;
    *lane* names the untracked and ignored lane files that are archived before
    a removal without ``--force``, which is refused when the lane directories are
    not empty just before it (see ``LaneFiles.remove``). *kind* is the inventory's kind.
    """
    wt, root = Path(worktree_path), Path(repo_root)
    if not wt.exists():
        return GuardResult(False, REASON_ABSENT, f"{wt} does not exist", dry_run)
    if not expected_head:
        return GuardResult(
            False, REASON_HEAD_MOVED,
            "no evaluated HEAD sha to bind the removal to", dry_run,
        )
    assess = partial(
        _assess, wt, root, expected_head=expected_head, dry_run=dry_run, lane=lane,
        pause_hook=pause_hook, before_remove=before_remove, dirty_proof=dirty_proof,
    )
    if wt.name.startswith(_GATE_PREFIX) or gate_lifetime_lock_path(wt).exists():
        fd, refused = _gate_seat(wt, dry_run)
        if refused is not None:
            return refused
        try:
            return assess(dispatch_id=dispatch_id)
        finally:
            os.close(fd)
            if not wt.exists():
                _release_lifetime_lock(wt)  # drops the sidecar once the tree is gone
    if not dispatch_id:
        dispatch_id, final = _slotless(wt, kind, dry_run, assess)
        if final is not None:
            return final
    fh, refused = _dispatch_slot(dispatch_id, wt, root, dry_run)
    if refused is not None:
        return refused
    try:
        return assess(dispatch_id=dispatch_id)
    finally:
        import dispatch_worktree_isolation as dwi

        dwi._unlock_and_close(fh, wt)
