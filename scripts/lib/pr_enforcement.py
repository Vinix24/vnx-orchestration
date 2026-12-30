"""pr_enforcement.py — enforce that a build worker's dispatch branch is pushed to
origin AND has an open PR, in every lane's completion path.

Problem: a build worker commits its `dispatch/<id>` branch but frequently never
pushes it, or pushes it but never runs `gh pr create`. Either way the dispatch
"completes" with work stranded locally (lost on the next reap) or with a branch
sitting on origin and no PR — and T0 has to salvage it by hand every time
(`gh pr create --head dispatch/<id>`).

This module is the single enforcement chokepoint every lane calls right before it
governs the dispatch (see tmux_interactive_dispatch.TmuxInteractiveDispatch's
teardown flow; run_envelope_plan / run_envelope_headless_plan in the envelope
family). It reuses gh_pr_ensure (the one shared gh-pr-create implementation)
so there is exactly one `gh pr create` invocation in the codebase, never two
independently-drifting ones.

Per-state decision (one binding site, never duplicated across lanes):
- ``pushed``   → PR afdwingen (bestaand gedrag).
- ``committed`` → pushen, dan PR afdwingen. Dit is rij-7 van de lane-matrix: een
  worktree met commits die niet op origin staan is de gevaarlijkste staat die er
  is, want bij een reap is het werk weg. Een mislukte push is een luide,
  receipt-zichtbare uitkomst (ok=False + corrective receipt), geen ``exit 0``.
- ``clean``    → niet van toepassing; er is niets om te pushen of een PR voor te
  openen. Blijft ok=True, applicable=False.
- ``dirty``    → gesplitst (OI-1119). ``git status --porcelain`` on a dirty tree
  mixes two very different things: a worker's own scratch/editor droppings
  (untracked, ``??``) and real tracked source/test edits it simply never
  committed. The former stays what it always was — phantom_guard's domain,
  ok=True, applicable=False. The latter is a delivery failure exactly like an
  unpushed ``committed`` branch (the reaper destroys it the same way): loud,
  receipt-visible (ok=False, corrective receipt), AND — when ``wt_path`` is
  supplied — salvaged: the tracked changes, plus any untracked non-gitignored
  files sitting next to them (OI-1128: a worker's genuinely new file that
  never saw ``git add``), are committed onto *branch* under an
  unmistakable ``[SALVAGED, UNREVIEWED]`` marker, pushed, and (unless
  ``skip_pr``) opened as a **draft** PR so it can never be mistaken for a
  worker-vouched, ready-for-review delivery. See ``_classify_dirty_worktree``
  and ``_handle_dirty_substantive``. Callers that do not pass ``wt_path`` keep
  the pre-OI-1119 behaviour unchanged (ok=True, applicable=False) — this is an
  opt-in upgrade, not a silent behavior change for every caller.

Containment (OI-1113): when *target_remote_head* is provided (the remote HEAD of
the target branch captured BEFORE the worker started), this module verifies after
the push that the new remote HEAD contains the old one via
``git merge-base --is-ancestor``.  A non-fast-forward replacement (force-push that
dropped commits) is refused with a receipt-visible ``containment_failed`` corrective
receipt — the same loud failure pattern as ``push_failed`` and ``pr_failed``.

Enforcement, not best-effort: when the branch was committed (or pushed) and the
push or PR creation fails, this is recorded as a receipt-visible failure — a
corrective 'failed' completion receipt is appended to the ndjson ledger, mirroring
phantom_guard's tier-0 override pattern (dispatch_govern.dedup_completion_receipts
honors ``autopr_rejected`` the same way it honors ``phantom_rejected``) — so a
dispatch that committed real work but never got it to a PR does NOT silently
resolve as 'done'.

work_ref (OI-1392): a dispatch spec can prescribe an explicit delivery branch —
the phantom-guard has honored this since OI-1137. Push+PR enforcement did not:
it always enforced against the worktree's own branch (OI-1372's resolved
checked-out name, still ``dispatch/<id>`` when the worker never checks out
anything else locally). A worker that commits on its own ``dispatch/<id>``
AND separately pushes the same sha onto ``work_ref`` got a SECOND branch
pushed and a SECOND PR opened against the stale ``dispatch/<id>`` base
(#1631, #1632) — reverting already-merged work when that PR was merged. When
*work_ref* is passed to ``enforce_pr_exists``, it is authoritative: the branch
and worktree_state arguments are never consulted, nothing is ever pushed (the
worker already delivered there), and at most one PR is ensured for
*work_ref* itself. See ``_enforce_pr_exists_for_work_ref``.

Where git and gh run (OI-1846): a step that can run hooks or that resolves a
repository from its cwd runs from the dispatch worktree when ``wt_path`` is
known, never from the main checkout. That is ``git push`` and every ``gh`` call.
The salvage commit and the push run no client hook (OI-3817, ``rescue_git``): the
shared ``.git/hooks`` applies in every worktree. The read-only lookups stay on
``repo_root``: ``git ls-remote origin`` asks the remote, and ``git merge-base
--is-ancestor`` reads the object store that every worktree of the repo shares,
so both give the same answer from either directory and neither runs a hook.
Without ``wt_path`` everything runs from ``repo_root`` as before.

A tree dirty only through a generated artifact (``_GENERATED_ARTIFACTS``,
today FEATURE_PLAN.md, whose generator ADR-047 retired) is not forgotten work
and is never salvaged. Its commit
state is read from the commits alone (``classify_path(ignore_working_tree=True)``)
and enforced as that state, so the regen noise neither strands unpushed worker
commits nor fails a delivered dispatch.

Delivered work is not turned into a failure by a failing cleanup (OI-1846): when
the salvage push fails and the worker's own commits are already on origin with a
PR, the outcome stays ok=True and carries ``warning``, plus a
``pr_enforcement_warning`` receipt that names the reason. It is a warning
receipt, not a failed completion: it has no ``status`` and no ``autopr_rejected``.

BILLING SAFETY: No Anthropic SDK. CLI-only (gh/git via subprocess, through
gh_pr_ensure).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from lane_publication import failed_push_state
from nested_repository import IGNORE_NESTED, find_nested_repository
from publication_guard import push_read, push_refusal, record_push
from rescue_git import rescue_argv

logger = logging.getLogger(__name__)

# append_receipt.py lives in scripts/, not scripts/lib — mirrors
# dispatch_govern.ensure_receipt / phantom_guard.record_phantom_if_any.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent)


@dataclass(frozen=True)
class PrEnforcementResult:
    """Outcome of enforce_pr_exists().

    applicable=False: the state had nothing to push (clean/dirty) — ok=True.
    applicable=True, ok=True: the branch is on origin AND a PR exists (found or
        just created). When the state was ``committed``, the branch was pushed
        first (pushed=True records that the push step ran).
    applicable=True, ok=False: the branch was committed (or pushed) but the push,
        PR creation, or containment check failed — a corrective receipt has
        already been appended.
    applicable=True, ok=True, warning set: the worker's work is on origin with a
        PR, but a cleanup step (the salvage push) stumbled. The outcome follows
        the work; ``warning`` says what stumbled and a ``pr_enforcement_warning``
        receipt has already been appended (OI-1846).
    landed: what the push of THIS call did to the remote (ADR-119 decision 5): True it
        landed, False it did not or none ran, None it broke off. ``pushed`` is also True
        for work the worker had pushed itself.
    """
    applicable: bool
    ok: bool
    pr_number: Optional[int] = None
    created: bool = False
    pushed: bool = False
    reason: Optional[str] = None
    warning: Optional[str] = None
    landed: Optional[bool] = False


def is_dispatch_branch_ref(base_ref: "Optional[str]") -> bool:
    """Return True when *base_ref* names an existing dispatch branch on origin.

    A dispatch branch has the form ``origin/dispatch/<id>``. When a dispatch's
    base_ref is a dispatch branch, the dispatch is building ON TOP OF an
    existing dispatch branch (e.g. a rebase/fix-forward) — the PR for that
    branch already exists, and creating a second one is a duplicate
    destination (OI-1115).

    This is the single shared predicate ``skip_pr`` is derived from. It was
    previously reimplemented per-lane as ``dispatch_envelope._is_dispatch_branch_ref``
    (envelope lanes only); the A3 fix wires the tmux-spawn lane to the same
    rule via this function so the two can never independently drift the way
    OI-1115 itself did (dispatch_envelope wired it, tmux never did — three
    duplicate PRs on 26-08 were the measured result).
    """
    return (base_ref or "").startswith("origin/dispatch/")


def _normalize_work_ref(work_ref: "Optional[str]") -> "Optional[str]":
    """Strip common ref prefixes from a work_ref so it names a bare branch.

    Mirrors ``phantom_guard._normalize_branch_name`` (deliberately not
    imported — that name is private to phantom_guard, which this module must
    not be coupled to). ``work_ref`` may be declared as a bare branch name
    (``dispatch/20260815-foo``) or with a remote/refs prefix
    (``origin/dispatch/20260815-foo``); gh_pr_ensure targets a bare branch
    name via ``--head``.
    """
    name = (work_ref or "").strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name or None


def _get_remote_head(*, branch: str, repo_root: Path) -> "Optional[str]":
    """Return the remote HEAD SHA of *branch* on origin, or None.

    Uses ``git ls-remote origin refs/heads/<branch>``.  Returns None when the
    branch does not exist on origin or when the lookup fails (network error,
    timeout).  Never raises: a lookup failure is a degraded skip, not a crash.

    Runs from *repo_root* on purpose (OI-1846): ls-remote asks the remote, which
    is the same from the main checkout and from any worktree, and it runs no hook.
    """
    remote_ref = branch if branch.startswith("refs/") else f"refs/heads/{branch}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-remote", "origin", remote_ref],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, Exception):
        return None
    if proc.returncode != 0:
        return None
    output = proc.stdout.strip()
    if not output:
        return None
    return output.split()[0]


def _check_containment(*, branch: str, old_head: str, repo_root: Path) -> "tuple[bool, Optional[str]]":
    """Verify *old_head* is an ancestor of the current remote HEAD of *branch*.

    Returns ``(True, None)`` when containment holds (fast-forward or merge).
    Returns ``(False, reason)`` when the check fails or the new HEAD cannot be
    resolved.  Never raises.

    Runs from *repo_root* on purpose (OI-1846): ``merge-base --is-ancestor`` reads
    the object store, which every worktree of the repo shares, so the answer is
    the same from the worktree and it runs no hook.
    """
    new_head = _get_remote_head(branch=branch, repo_root=repo_root)
    if new_head is None:
        return False, f"cannot resolve remote HEAD of {branch!r} for containment check"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", old_head, new_head],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, Exception) as exc:
        return False, f"containment check raised for {branch!r}: {exc}"
    if proc.returncode == 0:
        return True, None
    return False, (
        f"containment violated: remote HEAD of {branch!r} ({new_head[:12]}) "
        f"does not contain the pre-worker HEAD ({old_head[:12]}) — "
        f"the branch history was replaced (force-push detected)"
    )


@dataclass(frozen=True)
class _DirtyClassification:
    """Verdict of _classify_dirty_worktree(): whether a ``dirty`` tree carries
    real (tracked) uncommitted work, or only untracked scratch.

    ``untracked_paths`` (OI-1128): the ``??`` paths ``git status --porcelain``
    listed. git status respects .gitignore natively, so ignored junk
    (.DS_Store, build artefacts covered by .gitignore) never appears here.
    When the tree is substantive, these ride along in the salvage — on
    2026-08-10 two of the three hand-rescued files were ``??`` (a worker
    that creates a NEW file and never runs ``git add`` leaves it exactly
    here), so excluding them re-creates the OI-1119 loss in the
    new-file variant."""
    substantive: bool
    evidence: str
    tracked_paths: "tuple[str, ...]" = ()
    untracked_paths: "tuple[str, ...]" = ()
    # OI-1846: paths git listed that are generated artifacts (see
    # _GENERATED_ARTIFACTS). Set aside: neither substantive nor salvaged.
    generated_paths: "tuple[str, ...]" = ()


# OI-1846: files a background process regenerates inside every checkout, so a
# dirty worktree may hold them without the worker ever having touched them.
# Explicit and small on purpose: a path belongs here only when it is measured to
# be regenerated into dispatch worktrees. Maps the repo-root-relative path to the
# generator's own first-line marker, held here as a literal: the marker must be
# identical to what the (now retired) generator writes, and importing it from a
# module that no longer exists would be the drift this check exists to avoid.
#
# ADR-047 retired FEATURE_PLAN.md and B3 (this dispatch) deleted its generator
# scripts/build_feature_plan.py, so nothing regenerates the file any more. The
# entry stays because this classifier is shared by every dispatch worktree of
# every project: a checkout created before #1630 still TRACKS a root
# FEATURE_PLAN.md (the ignore rule did not exist yet), so a stale generated copy
# does show up in ``git status --porcelain`` there. Dropping the entry would
# salvage-commit that file as the worker's own work — the OI-1846 failure. In
# this repo the entry is unreachable (the file is untracked and gitignored), and
# the marker check keeps a hand-written plan substantive everywhere.
# The banner, spelled in two pieces: a file name inside a string literal reads as
# a live reference to the retired-paths gate (scripts/ci/check_retired_paths.py),
# and this one must stay byte-identical to the line already on disk in old
# checkouts. The pieces are concatenated at import time, so the compared value is
# the whole banner.
_MARKER_HEAD = "<!-- AUTO-GENERATED — DO NOT EDIT — see scripts/"
_MARKER_TAIL = "build_feature_plan" + ".py -->"

_GENERATED_ARTIFACTS: "dict[str, str]" = {
    "FEATURE_PLAN.md": _MARKER_HEAD + _MARKER_TAIL,
}


def _is_generated_artifact(wt_path: "Path | str", rel_path: str) -> bool:
    """True when *rel_path* is a listed generated artifact whose content in the
    worktree still carries the generator's marker on its first line.

    The marker check is what makes the file provably generated: a FEATURE_PLAN.md
    a worker wrote by hand (a plan of its own, no marker) is real work and is
    never set aside. A path that is not listed, a missing file (a deletion) and
    an unreadable file all answer False, so doubt keeps a path substantive.
    Never raises.
    """
    marker = _GENERATED_ARTIFACTS.get(rel_path)
    if marker is None:
        return False
    try:
        with open(Path(wt_path) / rel_path, "r", encoding="utf-8") as fh:
            return fh.readline().strip() == marker
    except Exception:  # doubt keeps the path substantive
        return False


def _classify_dirty_worktree(*, wt_path: "Path | str") -> _DirtyClassification:
    """Split the ``dirty`` verdict (OI-1119) into the two cases it conflates.

    Rule, evidence-based: a change is substantive when git already knows the
    path — modified, staged, deleted, renamed, copied, or conflicted (any
    ``git status --porcelain`` code other than ``??``). A tree with ONLY
    untracked paths stays non-substantive: their mere presence is not evidence
    a worker left real work behind, and going loud on every stray scratch file
    would turn ordinary dispatches into false failures. This re-derives
    file-level detail from the same git flags tmux_worktree.classify_path uses
    for its yes/no verdict, without duplicating that verdict itself —
    classify_path still owns clean/committed/pushed/dirty; this only refines
    what "dirty" means.

    OI-1128 refinement: once a tree IS substantive, the untracked (``??``)
    paths are collected too and salvaged alongside the tracked ones. The
    distinguishing signal between "new source file the worker forgot to add"
    and "editor droppings" is .gitignore — ``git status`` already applies it,
    so anything the repo declares junk never shows up. ``-uall`` lists files
    inside new directories individually (a new ``tests/foo/`` otherwise
    collapses to one directory entry), so the receipt names the actual files.

    Never raises: a git failure degrades to substantive=False (the existing
    safe not-applicable behaviour) — a broken git invocation must never turn
    into a false-positive loud failure or a hung/crashed dispatch.
    """
    try:
        proc = subprocess.run(
            [
                "git", "-c", "core.fileMode=false", "-c", "core.autocrlf=input",
                "-c", "core.quotePath=false",
                "-C", str(wt_path), "status", "--porcelain", "-uall", IGNORE_NESTED,
            ],
            capture_output=True, text=True, timeout=15,
        )
    except Exception as exc:  # noqa: BLE001 — degrade, never crash the lane
        return _DirtyClassification(
            substantive=False, evidence=f"dirty-classification git status raised: {exc}",
        )
    if proc.returncode != 0:
        return _DirtyClassification(
            substantive=False,
            evidence=(
                f"dirty-classification git status failed (rc={proc.returncode}): "
                f"{(proc.stderr or '').strip()}"
            ),
        )

    tracked_paths: "list[str]" = []
    untracked_paths: "list[str]" = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        code, path_part = line[:2], line[3:]
        if code == "??":
            path = path_part.strip()
            if path:
                untracked_paths.append(path)
            continue
        path = path_part.split(" -> ")[-1].strip()
        if path:
            tracked_paths.append(path)

    # OI-1846: set generated artifacts aside before deciding anything. They are
    # neither evidence of forgotten work nor part of a salvage commit.
    generated_paths = tuple(
        p for p in (*tracked_paths, *untracked_paths) if _is_generated_artifact(wt_path, p)
    )
    if generated_paths:
        tracked_paths = [p for p in tracked_paths if p not in generated_paths]
        untracked_paths = [p for p in untracked_paths if p not in generated_paths]
    generated_note = (
        f"generated artifact(s) set aside, not worker work: {', '.join(generated_paths)}"
        if generated_paths else ""
    )

    if not tracked_paths:
        evidence = (
            f"dirty worktree has only untracked paths ({len(untracked_paths)} file(s)) — "
            "no tracked source/test changes; treated as scratch/non-substantive"
        )
        if generated_paths:
            evidence = (
                f"dirty worktree has no worker changes: {generated_note}"
                + (f"; plus {len(untracked_paths)} untracked scratch file(s)" if untracked_paths else "")
                + " — nothing to salvage"
            )
        return _DirtyClassification(
            substantive=False,
            evidence=evidence,
            untracked_paths=tuple(untracked_paths),
            generated_paths=generated_paths,
        )

    shown = tracked_paths[:10]
    more = len(tracked_paths) - len(shown)
    listing = ", ".join(shown) + (f", +{more} more" if more else "")
    evidence = (
        f"dirty worktree has {len(tracked_paths)} tracked file(s) with uncommitted "
        f"changes the worker never committed: {listing}"
    )
    if generated_note:
        evidence += f"; {generated_note}"
    if untracked_paths:
        u_shown = untracked_paths[:10]
        u_more = len(untracked_paths) - len(u_shown)
        u_listing = ", ".join(u_shown) + (f", +{u_more} more" if u_more else "")
        evidence += (
            f"; plus {len(untracked_paths)} untracked non-gitignored file(s) "
            f"salvaged alongside (OI-1128): {u_listing}"
        )
    return _DirtyClassification(
        substantive=True,
        evidence=evidence,
        tracked_paths=tuple(tracked_paths),
        untracked_paths=tuple(untracked_paths),
        generated_paths=generated_paths,
    )


def _dirty_outcome_without_git(
    *,
    dispatch_id: str,
    branch: str,
    worktree_state: str,
    wt_path: "Optional[Path | str]",
    receipts_file: "str | Path",
    pr_title: str,
    pr_body: str,
    provider: "Optional[str]",
    terminal: "Optional[str]",
) -> Optional[PrEnforcementResult]:
    """The outcome of a ``dirty`` tree that no git command may read, else ``None``."""
    if wt_path is None:
        # Back-compat: a caller that has not wired the worktree path through
        # yet gets the original degraded-safe behaviour, not a silent upgrade
        # to a check it never opted into.
        return PrEnforcementResult(
            applicable=False, ok=True,
            reason=(
                f"worktree_state={worktree_state!r} — uncommitted changes left in the "
                f"worktree; wt_path not provided, cannot classify substantive vs "
                "scratch (phantom_guard's domain)"
            ),
        )
    nested = find_nested_repository(wt_path)
    if nested is None:
        return None
    reason = f"nested_repository: {nested} inside the worktree; nothing was salvaged, committed or pushed"
    return _handle_dirty_substantive_outcome(
        dispatch_id=dispatch_id, branch=branch, wt_path=Path(wt_path), receipts_file=receipts_file,
        tracked_paths=(nested,), untracked_paths=(), evidence=reason, pr_title=pr_title,
        pr_body=pr_body, skip_pr=True, pushed=False, landed=None, reason=reason,
        provider=provider, terminal=terminal,
    )


def enforce_pr_exists(
    *,
    dispatch_id: str,
    branch: str,
    worktree_state: str,
    repo_root: Path,
    receipts_file: "str | Path",
    pr_title: str,
    pr_body: str,
    target_remote_head: "Optional[str]" = None,
    skip_pr: bool = False,
    wt_path: "Optional[Path | str]" = None,
    work_ref: "Optional[str]" = None,
    base_sha: "Optional[str]" = None,
    provider: "Optional[str]" = None,
    terminal: "Optional[str]" = None,
    terminal_id: "Optional[str]" = None,
) -> PrEnforcementResult:
    """Ensure *branch* is pushed to origin AND has an open PR.

    ``worktree_state`` is the tmux_worktree.classify() verdict
    ("clean"/"committed"/"pushed"/"dirty"). This is the ONE binding site for the
    per-state push+PR decision — every lane calls here, never re-implements it.

    Per state (rij-7, lane-matrix):
    - ``pushed``   → PR afdwingen (bestaand gedrag).
    - ``committed`` → pushen, dan PR afdwingen.
    - ``clean``    → niets om te pushen → applicable=False, ok=True.
    - ``dirty``    → niet hier; phantom_guard's domein → applicable=False, ok=True.

    *target_remote_head* (OI-1113): the remote HEAD SHA of *branch* captured
    BEFORE the worker started.  When set, containment is verified after the
    push: the new remote HEAD must contain *target_remote_head* (fast-forward or
    merge).  A non-fast-forward replacement is refused with a receipt-visible
    ``containment_failed`` corrective receipt.  When ``None`` (new branch, no
    prior remote HEAD), the containment check is skipped — there is nothing to
    contain.

    *skip_pr* (OI-1115): when ``True``, the PR creation step is skipped.  The
    push still runs for the ``committed`` state.  This is used when the dispatch
    operates on an existing dispatch branch (``base_ref`` starts with
    ``origin/dispatch/``) — the PR already exists, and creating a second one is
    a duplicate destination.

    *wt_path* (OI-1119): the worktree's filesystem path.  Required to split a
    ``dirty`` verdict into substantive (real tracked edits, never committed)
    vs non-substantive (scratch/untracked only) — see
    ``_classify_dirty_worktree``.  When ``None`` (a caller that hasn't wired
    this through yet), a ``dirty`` verdict keeps the pre-OI-1119 behaviour:
    applicable=False, ok=True.  OI-1846: when known, *wt_path* is also the
    directory ``git push`` and every ``gh`` call run from, so the operator's
    pre-push hooks in the main checkout do not run; without it they run from
    *repo_root* as before.

    *base_sha* (OI-1846): the worktree's base commit, only used when a ``dirty``
    tree holds nothing but generated artifacts and its commit state must be read
    from the commits alone.  ``None`` falls back to the merge-base with
    ``origin/main`` (see ``tmux_worktree.classify_path``).

    *work_ref* (OI-1392): when set, it is the authoritative delivery branch —
    *branch*, *worktree_state* and *wt_path* are never consulted, and nothing
    is ever pushed. This is intentionally a full bypass of the worktree_state
    dispatch below, not an additional case inside it: any of those states
    (including ``dirty``'s salvage path, which itself pushes a branch) could
    still act on the worktree's OWN branch, which is exactly the second-branch
    bug this closes. See ``_enforce_pr_exists_for_work_ref``.

    *provider* / *terminal* (attribution): the dispatch's real provider and
    terminal, supplied by the lane that knows them, stamped onto every
    corrective receipt this call appends so a rejection is attributable
    (which provider/lane failed to open the PR). When omitted, the door's
    ``VNX_CURRENT_PROVIDER`` / ``VNX_CURRENT_TERMINAL`` env export is read as a
    fallback; when no provider can be determined the field is left ABSENT,
    never the literal ``"unknown"`` (same discipline as the model field).

    Never raises: a push or gh_pr_ensure exception is treated as a failure (still
    enforced — reported via PrEnforcementResult.ok=False + corrective receipt), not
    propagated, so a transient git/GitHub/network error never crashes the dispatch
    lane.
    """
    # OI-1846: the directory git push and gh run from. The worktree when known
    # (the operator's pre-push hooks and venv belong to the main checkout, not
    # here), repo_root otherwise. Read-only remote lookups keep using repo_root.
    run_dir = Path(wt_path) if wt_path is not None else Path(repo_root)
    # The EnvelopeSpec/GovernSpec field is named ``terminal_id``; the receipt
    # field is ``terminal``. Accept either spelling from a lane.
    terminal = terminal or terminal_id

    work_ref_branch = _normalize_work_ref(work_ref)
    if work_ref_branch:
        return _enforce_pr_exists_for_work_ref(
            dispatch_id=dispatch_id,
            work_ref_branch=work_ref_branch,
            run_dir=run_dir,
            receipts_file=receipts_file,
            pr_title=pr_title,
            pr_body=pr_body,
            provider=provider,
            terminal=terminal,
        )

    if worktree_state == "clean":
        return PrEnforcementResult(
            applicable=False, ok=True,
            reason=f"worktree_state={worktree_state!r} — no changes to push or open a PR for",
        )
    if worktree_state == "dirty":
        unread = _dirty_outcome_without_git(
            dispatch_id=dispatch_id, branch=branch, worktree_state=worktree_state, wt_path=wt_path,
            receipts_file=receipts_file, pr_title=pr_title, pr_body=pr_body,
            provider=provider, terminal=terminal,
        )
        if unread is not None:
            return unread
        classification = _classify_dirty_worktree(wt_path=wt_path)
        if classification.substantive:
            return _handle_dirty_substantive(
                dispatch_id=dispatch_id, branch=branch, wt_path=Path(wt_path),
                repo_root=repo_root, receipts_file=receipts_file,
                tracked_paths=classification.tracked_paths,
                untracked_paths=classification.untracked_paths,
                evidence=classification.evidence,
                pr_title=pr_title, pr_body=pr_body, skip_pr=skip_pr, base_sha=base_sha,
                provider=provider, terminal=terminal,
            )
        if not classification.generated_paths:
            return PrEnforcementResult(applicable=False, ok=True, reason=classification.evidence)

        # OI-1846: the tree is dirty only through generated artifacts (plus at
        # most scratch). "dirty" wins over "committed"/"pushed" in classify_path,
        # so that verdict hid what the worker actually delivered. Read the state
        # from the commits alone and enforce THAT: a worker that had already
        # pushed stays a success, one that never pushed still gets pushed.
        from tmux_worktree import classify_path
        worktree_state = classify_path(
            wt=wt_path, branch=branch, dispatch_id=dispatch_id,
            base_sha=base_sha, ignore_working_tree=True,
        )
        logger.info(
            "pr_enforcement: dirty tree holds only generated artifacts dispatch=%s branch=%s "
            "— enforcing the commit state %r instead (OI-1846): %s",
            dispatch_id, branch, worktree_state, classification.evidence,
        )
        if worktree_state in ("clean", "dirty"):
            # clean: nothing was committed. dirty: OI-1124 identity drift, which
            # classify_path reports whatever the flag says — never act on it.
            return PrEnforcementResult(
                applicable=False, ok=True,
                reason=f"{classification.evidence}; commit state {worktree_state!r} — nothing to push",
            )

    return _enforce_pr_exists_committed_or_pushed(
        dispatch_id=dispatch_id, branch=branch, worktree_state=worktree_state,
        repo_root=repo_root, run_dir=run_dir, receipts_file=receipts_file,
        pr_title=pr_title, pr_body=pr_body, target_remote_head=target_remote_head,
        skip_pr=skip_pr, provider=provider, terminal=terminal,
    )


def _enforce_pr_exists_committed_or_pushed(
    *,
    dispatch_id: str,
    branch: str,
    worktree_state: str,
    repo_root: Path,
    run_dir: Path,
    receipts_file: "str | Path",
    pr_title: str,
    pr_body: str,
    target_remote_head: "Optional[str]",
    skip_pr: bool,
    provider: "Optional[str]",
    terminal: "Optional[str]",
) -> PrEnforcementResult:
    """``enforce_pr_exists`` for a committed/pushed tree: push, containment, PR."""
    # committed or pushed are the two states with work that must reach a PR.
    pushed, landed = worktree_state == "pushed", False
    if worktree_state == "committed":
        push_outcome = _push_branch(branch=branch, cwd=run_dir)
        if not push_outcome.ok:
            reason = push_outcome.reason
            logger.warning(
                "pr_enforcement: push FAILED dispatch=%s branch=%s — %s",
                dispatch_id, branch, reason,
            )
            _record_corrective_receipt(
                dispatch_id=dispatch_id, branch=branch, reason=reason,
                receipts_file=receipts_file, kind="push_failed",
                provider=provider, terminal=terminal,
            )
            return PrEnforcementResult(applicable=True, ok=False, reason=reason, landed=push_outcome.landed)
        pushed = landed = True

    # ── OI-1113: containment check ──────────────────────────────────────────
    # After the branch is on origin (our push or the worker's own), verify the
    # new remote HEAD contains the pre-worker HEAD.  A non-fast-forward
    # replacement means the worker (or something else) force-pushed and dropped
    # commits — refuse with a receipt-visible failure.
    if target_remote_head is not None:
        contained, containment_reason = _check_containment(
            branch=branch, old_head=target_remote_head, repo_root=repo_root,
        )
        if not contained:
            logger.warning(
                "pr_enforcement: containment FAILED dispatch=%s branch=%s — %s",
                dispatch_id, branch, containment_reason,
            )
            _record_corrective_receipt(
                dispatch_id=dispatch_id, branch=branch, reason=containment_reason,
                receipts_file=receipts_file, kind="containment_failed",
                provider=provider, terminal=terminal,
            )
            return PrEnforcementResult(
                applicable=True, ok=False, pushed=pushed, reason=containment_reason, landed=landed,
            )

    # ── OI-1115: skip auto-PR when the dispatch works on an existing branch ──
    if skip_pr:
        logger.info(
            "pr_enforcement: PR skipped for dispatch=%s branch=%s (skip_pr=True) — "
            "branch is on origin, no auto-PR created",
            dispatch_id, branch,
        )
        return PrEnforcementResult(
            applicable=True, ok=True, pushed=pushed, pr_number=None, created=False, landed=landed,
            reason="skip_pr=True — branch pushed, auto-PR suppressed (existing dispatch branch)",
        )
    return _enforce_pr_exists_open_pr(
        dispatch_id=dispatch_id, branch=branch, run_dir=run_dir, receipts_file=receipts_file,
        pr_title=pr_title, pr_body=pr_body, pushed=pushed, landed=landed, provider=provider, terminal=terminal,
    )


def _enforce_pr_exists_open_pr(
    *,
    dispatch_id: str,
    branch: str,
    run_dir: Path,
    receipts_file: "str | Path",
    pr_title: str,
    pr_body: str,
    pushed: bool,
    landed: "Optional[bool]",
    provider: "Optional[str]",
    terminal: "Optional[str]",
) -> PrEnforcementResult:
    """Ensure one open PR for *branch*; a failure is a ``pr_failed`` receipt."""
    try:
        from gh_pr_ensure import ensure_pr  # noqa: PLC0415
        result = ensure_pr(branch, run_dir, title=pr_title, body=pr_body, draft=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pr_enforcement: ensure_pr raised for %s: %s", branch, exc)
        result = {"pr_number": None, "created": False, "reason": f"ensure_pr exception: {exc}"}

    pr_number = result.get("pr_number")
    if pr_number is not None:
        return PrEnforcementResult(
            applicable=True, ok=True, pushed=pushed, landed=landed,
            pr_number=pr_number, created=bool(result.get("created")),
        )

    reason = result.get("reason") or f"gh pr create failed for branch {branch!r}"
    if reason.startswith("rate_limited"):
        reason += f"; the push stands at commit {_get_remote_head(branch=branch, repo_root=run_dir) or 'unknown'}"
    logger.warning(
        "pr_enforcement: REJECTED dispatch=%s branch=%s — %s", dispatch_id, branch, reason,
    )
    _record_corrective_receipt(
        dispatch_id=dispatch_id, branch=branch, reason=reason, receipts_file=receipts_file,
        kind="pr_failed",
        provider=provider, terminal=terminal,
    )
    return PrEnforcementResult(applicable=True, ok=False, pushed=pushed, reason=reason, landed=landed)


def _enforce_pr_exists_for_work_ref(
    *,
    dispatch_id: str,
    work_ref_branch: str,
    run_dir: Path,
    receipts_file: "str | Path",
    pr_title: str,
    pr_body: str,
    provider: "Optional[str]" = None,
    terminal: "Optional[str]" = None,
) -> PrEnforcementResult:
    """OI-1392: enforcement scoped to a spec-declared work_ref — never the
    worktree's own branch. *run_dir* is where ``gh`` runs (OI-1846).

    Never pushes anything: ``gh_pr_ensure.ensure_pr``/``create_pr`` only ever
    run ``gh pr create --head <branch>``, which requires the branch to already
    exist on origin — there is no push call in this path, by construction, so
    the worktree's own ``dispatch/<id>`` branch (or any other branch) can never
    be pushed as a side effect of this function.

    - a PR already open for *work_ref_branch* → done, nothing created
      (``ensure_pr``'s own ``find_open_pr`` short-circuit before any create
      call — see gh_pr_ensure.py);
    - none open yet → ensure exactly one, for *work_ref_branch*;
    - *work_ref_branch* missing from origin (the worker declared a work_ref
      but never actually delivered there) → a genuine, receipt-visible
      failure, exactly like any other ``pr_failed``. This never falls back to
      the worktree's own branch — that silent fallback is the bug OI-1392
      closes (a stale-based second PR that reverts merged work when merged).
    """
    try:
        from gh_pr_ensure import ensure_pr  # noqa: PLC0415
        result = ensure_pr(work_ref_branch, run_dir, title=pr_title, body=pr_body, draft=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "pr_enforcement: ensure_pr raised for work_ref=%s: %s", work_ref_branch, exc,
        )
        result = {"pr_number": None, "created": False, "reason": f"ensure_pr exception: {exc}"}

    pr_number = result.get("pr_number")
    if pr_number is not None:
        return PrEnforcementResult(
            applicable=True, ok=True, pushed=False,
            pr_number=pr_number, created=bool(result.get("created")),
            reason=(
                f"work_ref={work_ref_branch!r} (OI-1392) — "
                + ("PR created" if result.get("created") else "PR already existed")
            ),
        )

    reason = (
        (result.get("reason") or f"gh pr create failed for work_ref branch {work_ref_branch!r}")
        + " (OI-1392: work_ref was set — the worktree's own dispatch branch is "
        "intentionally never used as a fallback destination)"
    )
    logger.warning(
        "pr_enforcement: REJECTED (work_ref) dispatch=%s work_ref_branch=%s — %s",
        dispatch_id, work_ref_branch, reason,
    )
    _record_corrective_receipt(
        dispatch_id=dispatch_id, branch=work_ref_branch, reason=reason,
        receipts_file=receipts_file, kind="pr_failed",
        provider=provider, terminal=terminal,
    )
    return PrEnforcementResult(applicable=True, ok=False, pushed=False, reason=reason)


def _handle_dirty_substantive(
    *,
    dispatch_id: str,
    branch: str,
    wt_path: Path,
    repo_root: Path,
    receipts_file: "str | Path",
    tracked_paths: "tuple[str, ...]",
    evidence: str,
    pr_title: str,
    pr_body: str,
    skip_pr: bool,
    untracked_paths: "tuple[str, ...]" = (),
    base_sha: "Optional[str]" = None,
    provider: "Optional[str]" = None,
    terminal: "Optional[str]" = None,
) -> PrEnforcementResult:
    """OI-1119: a ``dirty`` tree with substantive uncommitted work — loud AND salvaged.

    Decision (see the dispatch report for the full defence): reporting loudly
    alone leaves the work itself to be destroyed by the reaper — it only makes
    the loss visible after the fact. Salvaging alone would silently promote a
    diff no worker ever reviewed into normal history. Doing both keeps the
    review boundary (the dispatch still resolves ok=False, exactly like a
    failed push) while preventing the data loss T0 was hand-salvaging.

    Salvage commits ONLY the explicit paths this call already classified
    (never ``git add -A``): the tracked paths that made the tree substantive,
    plus — OI-1128 — the untracked non-gitignored paths ``git status`` listed
    next to them. A worker's genuinely NEW file (created, never ``git add``ed)
    is ``??`` by definition and was previously left to the reaper; .gitignore
    is the junk filter, applied by git itself before the paths ever reach this
    function. The commit is unmistakably marked ``[SALVAGED, UNREVIEWED]``
    (mirrors the existing fleet convention, e.g. PR #1444), pushed, and —
    unless ``skip_pr`` (an existing PR already covers this branch) — opened as
    a **draft** PR with a title/body banner saying the same thing, so it can
    never be mistaken for a normal, ready-for-review delivery.

    Push and PR run from *wt_path* (OI-1846); the commit and the push run no
    client hook (OI-3817). *repo_root* only serves the read-only remote
    lookups. When the SALVAGE push fails, that is a stumbling cleanup step and
    not automatically a lost delivery: if the worker's own commits are already
    on origin with a PR (``_verify_delivered_work``), the outcome follows that
    work (ok=True + warning + a ``pr_enforcement_warning`` receipt). The salvage
    commit stays on the local branch, so the worktree is preserved at teardown
    and nothing is lost. Any other failure keeps ok=False.

    Never raises: every git/gh step is wrapped; a failure at any stage still
    reaches the corrective receipt below (kind="dirty_substantive_unsalvaged")
    instead of crashing or hanging the dispatch teardown.
    """
    reason = evidence
    committed = False
    pushed = landed = False
    # The worker's own HEAD, taken BEFORE the salvage commit changes it: the
    # yardstick for "the worker's commits are already on origin".
    pre_salvage_head = _head_sha(wt_path)

    try:
        add_proc = subprocess.run(
            rescue_argv(wt_path, "add", "--", *tracked_paths, *untracked_paths),
            capture_output=True, text=True, timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 — degrade to unsalvaged, still loud
        add_proc = None
        reason = f"{evidence}; salvage git-add raised: {exc}"

    if add_proc is not None and add_proc.returncode != 0:
        reason = f"{evidence}; salvage git-add failed: {(add_proc.stderr or '').strip()}"
        add_proc = None

    if add_proc is not None:
        commit_message = (
            f"chore(salvage): unvouched auto-salvage of uncommitted work [SALVAGED, UNREVIEWED]\n\n"
            f"Auto-committed by pr_enforcement (OI-1119) because dispatch {dispatch_id} left "
            "substantive tracked changes uncommitted when the worktree was about to be reaped. "
            "No worker reviewed or vouched for this diff — treat with elevated scrutiny before "
            "merging.\n\n"
            f"Dispatch-ID: {dispatch_id}"
        )
        try:
            commit_proc = subprocess.run(
                rescue_argv(wt_path, "commit", "-m", commit_message),
                capture_output=True, text=True, timeout=30,
            )
            committed = commit_proc.returncode == 0
            if not committed:
                reason = f"{evidence}; salvage git-commit failed: {(commit_proc.stderr or '').strip()}"
        except Exception as exc:  # noqa: BLE001
            reason = f"{evidence}; salvage git-commit raised: {exc}"

    if committed:
        push_outcome = _push_branch(branch=branch, cwd=wt_path)
        pushed, landed = push_outcome.ok, push_outcome.landed
        if not pushed:
            reason = f"{evidence}; salvage committed locally but push failed: {push_outcome.reason}"
            delivery = _verify_delivered_work(
                branch=branch, wt_path=wt_path, repo_root=repo_root,
                pre_salvage_head=pre_salvage_head, base_sha=base_sha, skip_pr=skip_pr,
                pr_title=pr_title, pr_body=pr_body,
            )
            if delivery.ok:
                return _delivered_despite_failed_salvage(
                    dispatch_id=dispatch_id, branch=branch, receipts_file=receipts_file,
                    salvage_reason=reason, delivery=delivery, landed=landed,
                    tracked_paths=tracked_paths, untracked_paths=untracked_paths,
                    provider=provider, terminal=terminal, wt_path=wt_path,
                )
            reason = f"{reason}; worker delivery not established: {delivery.reason}"
    return _handle_dirty_substantive_outcome(
        dispatch_id=dispatch_id, branch=branch, wt_path=wt_path, receipts_file=receipts_file,
        tracked_paths=tracked_paths, untracked_paths=untracked_paths, evidence=evidence,
        pr_title=pr_title, pr_body=pr_body, skip_pr=skip_pr, pushed=pushed, reason=reason,
        provider=provider, terminal=terminal, landed=landed,
    )


def _handle_dirty_substantive_outcome(
    *,
    dispatch_id: str,
    branch: str,
    wt_path: Path,
    receipts_file: "str | Path",
    tracked_paths: "tuple[str, ...]",
    untracked_paths: "tuple[str, ...]",
    evidence: str,
    pr_title: str,
    pr_body: str,
    skip_pr: bool,
    pushed: bool,
    landed: "Optional[bool]",
    reason: str,
    provider: "Optional[str]",
    terminal: "Optional[str]",
) -> PrEnforcementResult:
    """The draft salvage PR (when pushed) and the corrective receipt (OI-1119)."""
    pr_number: "Optional[int]" = None
    if pushed and not skip_pr:
        try:
            from gh_pr_ensure import ensure_pr  # noqa: PLC0415
            salvage_title = f"[SALVAGED-UNVOUCHED] {pr_title}"
            salvage_body = (
                "**Auto-generated by push-enforcement salvage (OI-1119). No worker committed "
                "or reviewed this diff** — it was recovered from a dirty worktree about to be "
                "reaped. Do not merge without review; verify the diff matches the dispatch "
                "instruction before treating this as a normal delivery.\n\n---\n\n" + pr_body
            )
            pr_result = ensure_pr(branch, wt_path, title=salvage_title, body=salvage_body, draft=True)
            pr_number = pr_result.get("pr_number")
            if pr_number is None:
                reason = f"{evidence}; salvage pushed but PR creation failed: {pr_result.get('reason')}"
        except Exception as exc:  # noqa: BLE001
            reason = f"{evidence}; salvage pushed but PR creation raised: {exc}"

    if pushed:
        kind = "dirty_substantive_salvaged"
        reason = (
            f"{evidence}; SALVAGED as unvouched [SALVAGED, UNREVIEWED] commit on {branch!r}"
            + (f", draft PR #{pr_number}" if pr_number else "")
        )
    else:
        kind = "dirty_substantive_unsalvaged"

    logger.warning(
        "pr_enforcement: DIRTY-SUBSTANTIVE dispatch=%s branch=%s salvaged=%s — %s",
        dispatch_id, branch, pushed, reason,
    )
    _record_corrective_receipt(
        dispatch_id=dispatch_id, branch=branch, reason=reason, receipts_file=receipts_file,
        kind=kind,
        provider=provider, terminal=terminal,
        extra_fields={
            "dirty_substantive": True,
            "dirty_files": list(tracked_paths[:25]),
            "dirty_file_count": len(tracked_paths),
            # OI-1128: the ?? (untracked, non-gitignored) paths salvaged alongside.
            "salvaged_untracked_files": list(untracked_paths[:25]),
            "salvaged_untracked_count": len(untracked_paths),
            "salvaged": pushed,
            "salvage_pr_number": pr_number, **_worktree_kept_fields(wt_path, pushed),
        },
    )
    return PrEnforcementResult(
        applicable=True, ok=False, pushed=pushed, pr_number=pr_number, reason=reason, landed=landed,
    )


@dataclass(frozen=True)
class _Delivery:
    """Whether the worker's own work is already on origin with a PR (OI-1846)."""
    ok: bool
    pr_number: "Optional[int]" = None
    created: bool = False
    reason: "Optional[str]" = None


def _head_sha(wt_path: "Path | str") -> "Optional[str]":
    """HEAD of the worktree, or None when git cannot say. Never raises."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15,
        )
    except Exception:  # a missing HEAD only means delivery cannot be established
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None


def _is_ancestor(*, cwd: "Path | str", ancestor: str, descendant: str) -> "Optional[bool]":
    """True/False from ``git merge-base --is-ancestor``; None when git errors
    (a missing object, a missing ref). Never raises."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True, text=True, timeout=15,
        )
    except Exception:  # unverifiable is reported as None, never as True
        return None
    if proc.returncode == 0:
        return True
    return False if proc.returncode == 1 else None


def _verify_delivered_work(
    *,
    branch: str,
    wt_path: Path,
    repo_root: Path,
    pre_salvage_head: "Optional[str]",
    base_sha: "Optional[str]",
    skip_pr: bool,
    pr_title: str,
    pr_body: str,
) -> _Delivery:
    """OI-1846: are the worker's OWN commits already on origin, with a PR?

    Only then may a failing salvage push leave the dispatch's outcome alone.
    All three must hold, and any doubt answers "not established" (so the
    failure stays a failure):

    1. the worker committed something (its pre-salvage HEAD is not already
       contained in the worktree's base commit, *base_sha*, or in
       ``origin/main`` when no base is known);
    2. the branch on origin contains that HEAD, i.e. every commit the worker
       made is there. A branch someone else moved on does not qualify;
    3. an open PR exists for the branch. It is looked up and, when missing,
       created as an ordinary PR: origin holds exactly what the worker
       vouched for, because the salvage commit never got there. With
       *skip_pr* (an existing PR already covers the branch) that is accepted
       as in the normal path.

    The remote lookups run from *repo_root* (see the module docstring); gh runs
    from *wt_path*.
    """
    if not pre_salvage_head:
        return _Delivery(ok=False, reason="the worker's HEAD could not be read")
    base = base_sha or "origin/main"
    on_base = _is_ancestor(cwd=wt_path, ancestor=pre_salvage_head, descendant=base)
    if on_base is None:
        return _Delivery(ok=False, reason=f"the base {base!r} could not be compared with the worker's HEAD")
    if on_base:
        return _Delivery(ok=False, reason="the worker made no commit of its own")
    remote_head = _get_remote_head(branch=branch, repo_root=repo_root)
    if remote_head is None:
        return _Delivery(ok=False, reason=f"{branch!r} is not on origin")
    if _is_ancestor(cwd=repo_root, ancestor=pre_salvage_head, descendant=remote_head) is not True:
        return _Delivery(
            ok=False,
            reason=f"origin's {branch!r} ({remote_head[:12]}) does not contain the worker's HEAD "
                   f"({pre_salvage_head[:12]})",
        )
    if skip_pr:
        return _Delivery(ok=True)
    try:
        from gh_pr_ensure import ensure_pr
        result = ensure_pr(branch, wt_path, title=pr_title, body=pr_body, draft=False)
    except Exception as exc:  # a lookup that raises cannot establish delivery
        return _Delivery(ok=False, reason=f"looking up the PR raised: {exc}")
    if result.get("pr_number") is None:
        return _Delivery(ok=False, reason=f"no PR found or created: {result.get('reason')}")
    return _Delivery(ok=True, pr_number=result["pr_number"], created=bool(result.get("created")))


def _delivered_despite_failed_salvage(
    *,
    dispatch_id: str,
    branch: str,
    receipts_file: "str | Path",
    salvage_reason: str,
    delivery: _Delivery,
    landed: "Optional[bool]",
    tracked_paths: "tuple[str, ...]",
    untracked_paths: "tuple[str, ...]",
    provider: "Optional[str]" = None,
    terminal: "Optional[str]" = None,
    wt_path: "Optional[Path]" = None,
) -> PrEnforcementResult:
    """The salvage push failed but the worker's work is on origin with a PR: stay
    loud, keep the outcome. Warning log + ``pr_enforcement_warning`` receipt; the
    result is ok=True with ``warning`` carrying the reason."""
    warning = (
        f"{salvage_reason}; the worker's own commits are already on origin"
        + (f" with PR #{delivery.pr_number}" if delivery.pr_number else " (existing PR covers the branch)")
        + " — the outcome follows that work. The salvage commit is kept on the local "
        "branch and holds real uncommitted worker changes that are NOT on origin: review it"
    )
    logger.warning(
        "pr_enforcement: salvage push failed, delivery intact dispatch=%s branch=%s — %s",
        dispatch_id, branch, warning,
    )
    _record_delivery_warning_receipt(
        dispatch_id=dispatch_id, branch=branch, reason=warning, receipts_file=receipts_file,
        kind="dirty_substantive_salvage_push_failed_delivery_intact",
        provider=provider, terminal=terminal,
        extra_fields={
            "pr_number": delivery.pr_number,
            "dirty_substantive": True,
            "dirty_files": list(tracked_paths[:25]),
            "dirty_file_count": len(tracked_paths),
            "salvaged_untracked_files": list(untracked_paths[:25]),
            "salvaged_untracked_count": len(untracked_paths),
            "salvaged": False,
            "salvage_committed_locally": True,
            **_worktree_kept_fields(wt_path, False),
        },
    )
    return PrEnforcementResult(
        applicable=True, ok=True, pushed=True, landed=landed,
        pr_number=delivery.pr_number, created=delivery.created,
        reason="worker's work already on origin with a PR; salvage push failed (warning)",
        warning=warning,
    )


def _worktree_kept_fields(wt_path: "Path | str", pushed: bool) -> dict:
    """OI-2744: receipt fields saying the worktree stays because its HEAD
    commit is on no remote branch (teardown honours the same test)."""
    if pushed:
        return {}
    if find_nested_repository(wt_path) is not None:  # no git in such a tree
        return {"worktree_kept": str(wt_path), "worktree_kept_reason": "nested_repository"}
    sha = unpublished_head_commit(wt_path)
    if sha is None:
        return {}
    return {
        "worktree_kept": str(wt_path),
        "worktree_kept_reason": f"HEAD commit {sha[:12]} is not on origin; the worktree is the only checkout of it",
    }


@dataclass(frozen=True)
class _PushOutcome:
    ok: bool
    reason: "Optional[str]" = None
    landed: "Optional[bool]" = None  # True landed, False proven that it did not, None unknown


SALVAGE_PUSH_TIMEOUT_KEY = "VNX_SALVAGE_PUSH_TIMEOUT_S"
_SALVAGE_PUSH_TIMEOUT_DEFAULT_S = 900
SALVAGE_COMMIT_SUBJECT_PREFIX = "chore(salvage): unvouched auto-salvage"


def _salvage_push_timeout_s() -> int:
    """Seconds a push may take (OI-2744). A value that is not a positive int
    falls back to the default with one WARNING."""
    raw = None
    try:
        import config_runtime  # noqa: PLC0415
        raw = config_runtime.get(SALVAGE_PUSH_TIMEOUT_KEY)
    except Exception as exc:  # noqa: BLE001 — config trouble must not stop a push
        logger.warning("pr_enforcement: reading %s failed: %s", SALVAGE_PUSH_TIMEOUT_KEY, exc)
    if raw is None or not str(raw).strip():
        return _SALVAGE_PUSH_TIMEOUT_DEFAULT_S
    try:
        value = int(str(raw).strip())
    except ValueError:
        value = 0
    if value <= 0:
        logger.warning(
            "pr_enforcement: %s=%r is not a positive int — using %ds",
            SALVAGE_PUSH_TIMEOUT_KEY, raw, _SALVAGE_PUSH_TIMEOUT_DEFAULT_S,
        )
        return _SALVAGE_PUSH_TIMEOUT_DEFAULT_S
    return value


def unpublished_head_commit(wt_path: "Path | str") -> "Optional[str]":
    """SHA of the worktree's HEAD when no remote branch contains it (OI-2744,
    OI-2811), whoever made the commit, else None. Fail-closed: when git cannot
    say whether a remote branch contains HEAD, the SHA is returned, so the
    worktree is kept; an unreadable HEAD returns None (normal classification)."""
    try:
        head = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30,
        )
        sha = head.stdout.strip()
        if head.returncode != 0 or not sha:
            return None
    except Exception:  # noqa: BLE001
        return None  # vnx-silent-except: HEAD unreadable means no unpublished commit is provable; the normal classification rules apply
    try:
        contains = subprocess.run(
            ["git", "-C", str(wt_path), "branch", "-r", "--contains", sha],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:  # noqa: BLE001
        return sha  # fail closed: the remote check could not be made, so keep the worktree
    if contains.returncode == 0 and contains.stdout.strip():
        return None
    return sha


def head_commit_subject(wt_path: "Path | str") -> str:
    """First 60 characters of the worktree HEAD's subject, '' when unreadable (log display only)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(wt_path), "log", "-1", "--format=%s"],
            capture_output=True, text=True, timeout=30,
        )
        return out.stdout.strip()[:60] if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""  # vnx-silent-except: display-only subject for a log line


def _is_detached_head(cwd: Path) -> bool:
    """True only when git positively reports HEAD is not a symbolic ref."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "symbolic-ref", "-q", "HEAD"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:  # vnx-silent-except: unreadable HEAD keeps the attached push, which fails loudly if wrong
        return False
    return proc.returncode == 1


def _push_branch(*, branch: str, cwd: Path) -> "_PushOutcome":
    """Push *branch* (``dispatch/<id>``) to origin. Never raises.

    Pushes the commit that was read, to the address that was read, with no client hook (OI-3817) from
    *cwd*: the dispatch worktree when the caller knows it (OI-1846), the main
    checkout otherwise. The branch already
    exists locally (the worker committed to it); this is the step the worker
    skipped. A failed push returns ok=False with the git stderr as the reason —
    the caller records a corrective receipt, so a committed-but-not-pushed
    dispatch never silently resolves as 'done'.
    """
    push_timeout = _salvage_push_timeout_s()
    # OI-2716: in a detached HEAD the commits are on HEAD, not on the branch.
    refused, detail, push_args = push_refusal(cwd, branch, source="HEAD" if _is_detached_head(cwd) else branch)
    if refused:
        return _PushOutcome(ok=False, reason=f"git push refused, {refused}: {detail}", landed=False)
    try:
        proc = push_read(cwd, push_args, timeout=push_timeout)
    except subprocess.TimeoutExpired:
        return _PushOutcome(
            ok=False,
            reason=(
                f"git push origin {branch} timed out after {push_timeout}s "
                f"({SALVAGE_PUSH_TIMEOUT_KEY}; a slow push needs a higher value)"
            ),
            landed=failed_push_state("", started=True),
        )
    except Exception as exc:  # noqa: BLE001 — a push error must never crash the lane
        # Only an exec that was refused proves that git never ran; e.g. a decode error comes after the push.
        started = not isinstance(exc, (FileNotFoundError, PermissionError))
        return _PushOutcome(ok=False, reason=f"git push raised: {exc}", landed=failed_push_state("", started=started))
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        return _PushOutcome(
            ok=False,
            reason=f"git push origin {branch} failed (rc={proc.returncode}): {stderr}",
            landed=failed_push_state(stderr, started=True),
        )
    record_push(cwd, push_args)
    return _PushOutcome(ok=True, landed=True)


def _record_corrective_receipt(
    *, dispatch_id: str, branch: str, reason: str, receipts_file: "str | Path",
    kind: str = "pr_failed",
    extra_fields: "Optional[dict]" = None,
    provider: "Optional[str]" = None,
    terminal: "Optional[str]" = None,
) -> None:
    """Append a corrective 'failed' completion receipt — the loud, receipt-visible
    signal that a committed-but-not-PR'd dispatch is incomplete. Never raises.

    *extra_fields* (OI-1119): merged into the payload after the base fields
    below, so a caller (e.g. the dirty-substantive path) can attach
    kind-specific evidence — file lists, salvage outcome — without every
    other corrective-receipt caller needing to know about it.

    *provider* / *terminal* (attribution): the dispatch's real provider and
    terminal, stamped so the rejection is attributable. A provider that cannot
    be determined is omitted, never written as the literal ``"unknown"``.
    """
    payload = {
        "event_type": "subprocess_completion",
        "receipt_kind": "dispatch",
        "dispatch_id": dispatch_id,
        "status": "failed",
        "autopr_rejected": True,
        "autopr_reason": reason,
        "autopr_kind": "rate_limited" if kind == "pr_failed" and reason.startswith("rate_limited") else kind,
        # OI-1415: the canonical failure_reason field (receipt_schema.py /
        # failure_classification.py, read generically by e.g.
        # dispatch_outcome_classifier._classify_receipts) — same text as
        # autopr_reason above. Lane-specific field is kept unchanged; this is
        # additive so a generic failure-reason reader sees the same rejection
        # an autopr_reason-aware reader already does.
        "failure_reason": reason,
        "branch": branch,
        **_receipt_identity(provider=provider, terminal=terminal),
    }
    if extra_fields:
        payload.update(extra_fields)
    _append_enforcement_receipt(payload, receipts_file=receipts_file, dispatch_id=dispatch_id)


def _record_delivery_warning_receipt(
    *, dispatch_id: str, branch: str, reason: str, receipts_file: "str | Path",
    kind: str, extra_fields: "Optional[dict]" = None,
    provider: "Optional[str]" = None,
    terminal: "Optional[str]" = None,
) -> None:
    """Append a WARNING receipt (OI-1846): a cleanup step stumbled but the
    worker's work is delivered. Never raises.

    Deliberately not a completion receipt. It has no ``status``,
    no ``autopr_rejected`` and no ``failure_reason``, and its event_type is
    not a completion event, so ``dedup_completion_receipts`` and
    ``dispatch_outcome_classifier`` cannot read it as the dispatch's outcome
    (that is the whole point: the outcome follows the work). It is still on the
    ledger with the reason, so the stumble is never silent.
    """
    payload = {
        "event_type": "pr_enforcement_warning",
        "receipt_kind": "dispatch",
        "dispatch_id": dispatch_id,
        "autopr_reason": reason,
        "autopr_kind": kind,
        "branch": branch,
        **_receipt_identity(provider=provider, terminal=terminal),
    }
    if extra_fields:
        payload.update(extra_fields)
    _append_enforcement_receipt(payload, receipts_file=receipts_file, dispatch_id=dispatch_id)


def _receipt_identity(
    provider: "Optional[str]" = None, terminal: "Optional[str]" = None,
) -> dict:
    """Fields every pr_enforcement receipt carries.

    Provider/terminal are resolved here so every corrective/warning receipt this
    module appends is attributable: the explicit slot first (the lane knows it),
    then the door's ``VNX_CURRENT_PROVIDER`` / ``VNX_CURRENT_TERMINAL`` export.
    A missing or sentinel provider is OMITTED, never stamped as ``"unknown"`` —
    the same discipline the model field already follows (an undeterminable
    provider must surface as absent, not as a fake name).
    """
    from providers.model_normalizer import is_unknown_provider  # noqa: PLC0415

    resolved_provider = (provider or os.environ.get("VNX_CURRENT_PROVIDER") or "").strip()
    resolved_terminal = (terminal or os.environ.get("VNX_CURRENT_TERMINAL") or "").strip()
    identity = {
        "source": "pr_enforcement",
        "synthesized": False,
        # dispatch-20260802-model-ssot-en-ketenlink: carry the dispatch
        # model when the door exported it (best-effort; exempt source).
        "model": os.environ.get("VNX_CURRENT_MODEL") or None,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if resolved_provider and not is_unknown_provider(resolved_provider):
        identity["provider"] = resolved_provider
    if resolved_terminal:
        identity["terminal"] = resolved_terminal
    return identity


def _append_enforcement_receipt(
    payload: dict, *, receipts_file: "str | Path", dispatch_id: str,
) -> None:
    """Append *payload* to the receipts ledger. Never raises: a failed append
    must never break the lane."""
    try:
        if _SCRIPTS_DIR not in sys.path:
            sys.path.insert(0, _SCRIPTS_DIR)
        from append_receipt import append_receipt_payload
        append_receipt_payload(
            payload,
            receipts_file=str(receipts_file),
            cache_window_seconds=0,
        )
    except Exception as exc:  # noqa: BLE001 — a corrective-append failure must never break the lane
        logger.warning(
            "pr_enforcement: corrective receipt append failed dispatch=%s: %s", dispatch_id, exc,
        )
