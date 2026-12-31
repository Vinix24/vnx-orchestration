"""dispatch_envelope.py — Flag-gated unified dispatch envelope (PR-1 codex, PR-2 claude-subprocess).

Strangler-fig approach: legacy default OFF, each lane activated per VNX_UNIFIED_ENVELOPE_LANES.
Activate with VNX_UNIFIED_ENVELOPE=1 and VNX_UNIFIED_ENVELOPE_LANES containing "codex"
and/or "claude-subprocess".

Seams: PREPARE -> ROUTE -> EXECUTE -> GOVERN

GOVERN decouples the work fate from the receipt fate (OI-1179): a missing
receipt_path is recorded as a proof-chain gap (loud log + trail) — never silent
and never flipped into a `failed` work status. Report is emitted before the
receipt so the receipt carries the linkage even when the report file is new
(ADR-005).

OI-1287: decoupling the work fate from the receipt fate must not also mean
laundering a proof-chain gap into a plain "success". ``_envelope_outcome``
(used by every envelope entry point below) degrades the caller-visible
EnvelopeResult to status="receipt_missing"/returncode=1 whenever GOVERN's
receipt_path comes back None for otherwise-successful work — never by
rewriting the WORK status itself, only the dispatch-level outcome built on
top of it.

Per-lane dual-receipt safety: GOVERN emits both report AND receipt. When the
receipt NDJSON already contains a line for this dispatch_id (e.g. written by
deliver_with_recovery's internal close-out), the GOVERN receipt write is skipped
(idempotent dedup). No double-emit.

Reuses:
  - spawn_codex from provider_spawns.codex_spawn (no reimplementation)
  - spawn_claude from provider_spawns.claude_spawn (no reimplementation)
  - emit_dispatch_receipt + emit_unified_report from governance_emit

No new hooks. Idempotent receipts (governance_emit uses fcntl.flock).
EventStore wiring and cost emission are open items for later PRs (PR-1 scope: flag-gate only).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from functools import partial, wraps
from pathlib import Path
from typing import Any, Callable, Dict, Optional

sys.path.insert(0, str(Path(__file__).parent))

# ExecutionPlan / ExecutionPermit: the plan + permit types routed by the
# adapters and run_envelope_plan. Runtime import (not TYPE_CHECKING) so
# typing.get_type_hints() on these signatures resolves them — the F821
# unresolved-name finding (OI-288) was hiding a get_type_hints NameError.
# No import cycle: dispatch_plan -> dispatch_spec and dispatch_internal
# are stdlib-only leaf modules.
from dispatch_internal import ExecutionPermit  # noqa: E402
from dispatch_plan import ExecutionPlan  # noqa: E402

# Runtime import (not TYPE_CHECKING): typing.get_type_hints() on functions
# defined here (e.g. run_envelope_plan) resolves against THIS module's
# __globals__, so these names must be bound at runtime, not just for
# static type checkers.
from envelope_types import (  # noqa: E402
    EnvelopeGovernError,
    EnvelopeResult,
    EnvelopeSpec,
    _AdapterResult,
)
from envelope_prepare import (  # noqa: E402
    _prepare,
    _record_integrity,
    _verify_role_application,
)
from envelope_govern_support import (  # noqa: E402
    _archive_dispatch_events,
    _archive_late_dispatch_events,
    _clear_dispatch_events,
    _receipt_exists_for_dispatch,
    _resolve_fix_forward_diff,
    _resolve_phantom_diff,
    _unknown_verification,
    _verification_from_report,
)
from envelope_govern import _govern  # noqa: E402
from envelope_adapters_claude import (  # noqa: E402
    ClaudeSubprocessAdapter,
    CodexAdapter,
)
from envelope_adapters_provider import ProviderAdapter  # noqa: E402
from content_class import PERSONAL_PROVIDERS, content_paths, work_refusal  # noqa: E402
from paid_lane_budget import (  # noqa: E402
    PaidLaneBudgetExceededError,
    enforce_daily_budget,
)
from builder_guard import BuilderGuard  # noqa: E402
from lane_reproduction import is_verifier, release_commits, take_reproduction  # noqa: E402
from dispatch_cancel import read_request, settle  # noqa: E402
from nested_repository import IGNORE_NESTED, find_nested_repository
# ADR-045 K-5: the one end line per lane exit, published BEFORE the occupancy
# flock is released (remove_dispatch_worktree below).
from dispatch_exit import (  # noqa: E402
    REASON_CANCELLED,
    REASON_GOVERN_ERROR,
    REASON_PRE_SPAWN_ERROR,
    REASON_STALLED,
    finalize_exit,
    finalize_lane_exit,
    now_utc,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Rij-7 (lane-matrix): push+PR-verplichting op de envelope-lanes.
#
# Both envelope lanes (run_envelope_plan / run_envelope_headless_plan) create a
# dispatch worktree and run a worker in it. Until this hook, neither lane bound
# the push+PR obligation: a worker that committed but never pushed (or pushed
# but never opened a PR) completed with status="success" and work stranded.
#
# The per-state decision is NOT reimplemented here — it lives in the ONE binding
# site, pr_enforcement.enforce_pr_exists, which the tmux lane already calls. The
# envelope lanes reuse that same module and the shared classify_path() verdict,
# so two copies of the decision can never drift (the exact OI-1099 mistake).
#
# Runs BEFORE remove_dispatch_worktree (the worktree is the only handle to the
# local branch) and BEFORE _govern (so a push/PR failure is reflected in the
# governed report and the EnvelopeResult, not a silent "success").
# ---------------------------------------------------------------------------


def _raw_paths(plan) -> tuple:
    """The plan's dispatch_paths as ``path:access`` strings, the form ``EnvelopeSpec`` carries."""
    from dispatch_spec import dispatch_paths_raw  # noqa: PLC0415
    return tuple(dispatch_paths_raw(plan.dispatch_paths))


def _collect_lane_report(dispatch_id, wt_path, data_dir, attempt_started_at=None) -> None:
    if data_dir is None:
        return
    from lane_publication import collect_report  # noqa: PLC0415
    try:
        collect_report(dispatch_id=dispatch_id, wt_path=wt_path, data_dir=Path(data_dir),
                       attempt_started_at=attempt_started_at)
    except Exception as exc:  # vnx-silent-except: logged; collection never blocks publication or governance
        logger.warning("envelope: report collection errored dispatch=%s: %s", dispatch_id, exc)


def _append_pre_push_report(data_dir, dispatch_id, published, attempt_started_at=None) -> None:
    """Show the pre-push state in the collected report (the red lines too), under its own heading."""
    path = Path(data_dir or "") / "unified_reports" / f"{dispatch_id}.md"
    if data_dir is None or not published.pre_push or not path.exists():
        return  # never create the report: a stub would stand in for the governed one
    from governance_emit import report_predates_attempt  # noqa: PLC0415
    if attempt_started_at is not None and report_predates_attempt(path, attempt_started_at):
        return  # an earlier attempt's report: a write would make it look like this one's
    from atomic_io import atomic_write_text  # noqa: PLC0415
    body = "\n".join(published.pre_push_lines)
    section = f"\n\n## Pre-push check (lane)\n\npre_push: {published.pre_push}\n" + (f"\n```\n{body}\n```\n" if body else "")
    try:
        atomic_write_text(path, path.read_text(encoding="utf-8") + section)
    except (OSError, UnicodeError) as exc:  # vnx-silent-except: the report note never blocks the failure it explains
        logger.warning("envelope: pre-push report note failed dispatch=%s: %s", dispatch_id, exc)


def _lane_publish(state, dispatch_id, wt_path, repo_root, ref, base_sha, result, data_dir=None, *,
                  remote_url=None, skip_pr=False, receipts_file=None, provider=None, terminal=None, attempt_started_at=None):
    """ADR-100 decision 3 (S3): the lane pushes the pinned commit through trusted git
    and opens the PR; enforce_pr_exists then finds both in place (a worker that already
    pushed the same sha is not an error). Returns (result, state); state is None when the
    publication was rejected, and "pushed" after a real publication so that
    enforce_pr_exists never runs its own, untrusted push. Only states that hold commits
    are published. Before that, whatever the worker left as ``.vnx/report/<id>.md`` and
    ``<id>.junit.xml`` is collected into the store's unified_reports (S3b), in every state."""
    _collect_lane_report(dispatch_id, wt_path, data_dir, attempt_started_at)  # a no-op when _work_then_govern already collected it
    result.pushed = False  # nothing is pushed until the publication says so (ADR-119 decision 5)
    if state not in ("committed", "pushed"):
        return _unpublished_commits_fail(state, dispatch_id, wt_path, base_sha, result, receipts_file,
                                         provider, terminal, ref), state
    from lane_publication import publish  # noqa: PLC0415
    from pr_enforcement import _normalize_work_ref  # noqa: PLC0415
    published = publish(
        dispatch_id=dispatch_id, wt_path=wt_path, repo_root=repo_root,
        ref=_normalize_work_ref(ref) or ref, base_sha=base_sha,
        remote_url=remote_url, skip_pr=skip_pr,
    )
    result.pushed = published.pushed
    _append_pre_push_report(data_dir, dispatch_id, published, attempt_started_at)
    if not published.ok:
        logger.warning("envelope: lane publication REJECTED dispatch=%s reason=%s %s",
                       dispatch_id, published.reason, published.detail)
        error = f"{published.reason}: {published.detail}".rstrip(": ")
        if receipts_file is not None:
            from pr_enforcement import _record_corrective_receipt
            _record_corrective_receipt(
                dispatch_id=dispatch_id, branch=ref, reason=error, receipts_file=receipts_file,
                kind=published.reason, provider=provider, terminal=terminal)
        # replace(): the failure keeps model_resolved, governed_status and every other field.
        return dataclasses.replace(result, returncode=1, status="failure", error=error), None
    if published.pre_push in ("not_run", "stale", "dirty"):
        result = dataclasses.replace(
            result, completion_text=f"{result.completion_text}\n[lane-publication] pre_push: {published.pre_push}")
    if published.detail and published.detail not in ("nothing_to_publish", "pr_skipped"):
        logger.warning("envelope: lane publication fallback dispatch=%s: %s", dispatch_id, published.detail)
        result = dataclasses.replace(
            result, completion_text=f"{result.completion_text}\n[lane-publication] {published.detail}")
    return result, ("pushed" if published.detail != "nothing_to_publish" else state)


def _note_later_push(result, pr_result) -> None:
    """The own push of ``enforce_pr_exists`` (a salvage) counts too; one that broke off hides no push that landed."""
    if pr_result.landed is True or (pr_result.landed is None and result.pushed is not True):
        result.pushed = pr_result.landed


def _unpublished_commits_fail(state, dispatch_id, wt_path, base_sha, result, receipts_file,
                              provider, terminal, ref):
    """A worker success with commits past base whose state the lane did not publish is a failure.

    ``dirty`` keeps its salvage path (enforce_pr_exists); ``None`` is a rejected publication.
    Any other state (``clean`` or unknown) with HEAD != base is ``lane_not_published``.
    """
    if state in ("dirty", None) or not base_sha or getattr(result, "status", None) != "success":
        return result
    import subprocess  # noqa: PLC0415
    head = subprocess.run(["git", "--no-replace-objects", "-C", str(wt_path), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    sha = head.stdout.strip()
    if head.returncode != 0 or not sha or sha == base_sha:
        return result
    error = f"lane_not_published: HEAD {sha[:12]} is past base {base_sha[:12]} but state={state!r}"
    logger.warning("envelope: %s dispatch=%s", error, dispatch_id)
    if receipts_file is not None:
        from pr_enforcement import _record_corrective_receipt  # noqa: PLC0415
        _record_corrective_receipt(
            dispatch_id=dispatch_id, branch=ref, reason=error, receipts_file=receipts_file,
            kind="lane_not_published", provider=provider, terminal=terminal)
    return dataclasses.replace(result, returncode=1, status="failure", error=error)


def _only_untracked(wt_path) -> bool:
    """True only when ``git status --porcelain`` succeeded and every entry is untracked (``??``)."""
    import subprocess  # noqa: PLC0415
    proc = subprocess.run(
        ["git", "-c", "core.fileMode=false", "-c", "core.autocrlf=input", "-C", str(wt_path),
         "status", "--porcelain", IGNORE_NESTED], capture_output=True, text=True)
    lines = proc.stdout.splitlines() if proc.returncode == 0 else []
    return bool(lines) and all(line.startswith("?? ") for line in lines)


def _publication_state(wt_path, branch, dispatch_id, base_sha):
    """The shared classify_path() verdict for the worktree, ignoring untracked-only scratch."""
    from tmux_worktree import classify_path  # noqa: PLC0415
    state = classify_path(wt=wt_path, branch=branch, dispatch_id=dispatch_id, base_sha=base_sha)
    if state == "dirty" and _only_untracked(wt_path):
        # OI-3142: untracked files (the worker's .vnx/report/*) are never pushed; the push
        # carries the pinned sha only, so the verdict comes from the commits alone.
        state = classify_path(wt=wt_path, branch=branch, dispatch_id=dispatch_id,
                              base_sha=base_sha, ignore_working_tree=True)
    return state


def _capture_remote_url(repo_root):
    """The raw push target, read before the worker starts (ADR-100 decision 3); None if unreadable."""
    from lane_publication import read_remote_url
    try:
        return read_remote_url(Path(repo_root))
    except Exception as exc:  # vnx-silent-except: logged; None makes the lane push fail closed with remote_url_unresolved
        logger.warning("envelope: remote url capture failed: %s", exc)
        return None


def _capture_commit_inputs(plan, project_root, wt_path, state_dir):
    """``(inputs, write rule)`` for the commit by the lane, read before the worker; None unless codex builds."""
    from dispatch_spec import Provider  # noqa: PLC0415
    if plan.provider != Provider.CODEX or is_verifier(plan.role):
        return None
    from lane_commit import read_inputs, write_rule  # noqa: PLC0415
    text = Path(plan.instruction_file).read_text(encoding="utf-8")
    inputs = read_inputs(project_root=Path(project_root), wt_path=Path(wt_path), dispatch_id=plan.dispatch_id, instruction=text)
    return inputs, write_rule(plan.role, list(_raw_paths(plan)), state_dir=state_dir)


def _commit_builder_work(plan, result, captured, wt_path, project_root):
    """Commit what a successful codex builder left (ADR-100); a refusal is a failed run with its reason."""
    if captured is None or result.status != "success":
        return result
    from dispatch_worktree_isolation import read_worktree_base_sha  # noqa: PLC0415
    from lane_commit import LaneCommitRefused, commit_builder_work  # noqa: PLC0415
    try:
        note = commit_builder_work(
            inputs=captured[0], allowed=captured[1], project_root=Path(project_root), wt_path=Path(wt_path),
            base_sha=read_worktree_base_sha(plan.dispatch_id, project_root=project_root)[0],
            dispatch_id=plan.dispatch_id, provider=plan.provider.value, model=plan.model or "default")
    except LaneCommitRefused as exc:
        logger.warning("envelope: lane commit REFUSED dispatch=%s: %s", plan.dispatch_id, exc)
        return dataclasses.replace(result, returncode=1, status="failure", error=str(exc))
    return dataclasses.replace(result, completion_text=f"{result.completion_text}\n[lane-commit] {note}") if note else result


def _settle_publication(enforce):
    """Every end of *enforce* is held against the remote (``publication_outcome.settle``)."""
    @wraps(enforce)
    def settled(**kwargs):
        result = enforce(**kwargs)
        import publication_outcome  # noqa: PLC0415
        from dispatch_worktree_isolation import read_worktree_base_sha  # noqa: PLC0415
        from pr_enforcement import _normalize_work_ref  # noqa: PLC0415
        from tmux_worktree import resolve_effective_branch  # noqa: PLC0415
        dispatch_id, wt_path, repo_root = kwargs["dispatch_id"], kwargs["wt_path"], kwargs["repo_root"]
        try:
            base_sha = read_worktree_base_sha(dispatch_id, project_root=repo_root)[0] or _resolve_base_sha(
                repo_root=repo_root, base_ref=kwargs.get("base_ref", "origin/main"))
            ref = _normalize_work_ref(kwargs.get("work_ref")) or resolve_effective_branch(
                wt=wt_path, expected_branch=kwargs["branch"], dispatch_id=dispatch_id)
        except Exception as exc:  # no base and no branch read: judged as unproven, never as published
            logger.warning("envelope: publication check inputs unreadable dispatch=%s: %s", dispatch_id, exc)
            base_sha, ref = None, kwargs["branch"]
        return publication_outcome.settle(
            result, wt_path=wt_path, base_sha=base_sha, remote_url=kwargs.get("remote_url"), ref=ref,
            **{key: kwargs.get(key) for key in ("dispatch_id", "receipts_file", "data_dir", "provider",
                                                "terminal", "attempt_started_at")})
    return settled


@_settle_publication
def _enforce_push_pr(
    *,
    dispatch_id: str,
    branch: str,
    wt_path: Path,
    repo_root: Path,
    receipts_file: "str | Path",
    result: "_AdapterResult",
    base_ref: str = "origin/main",
    target_remote_head: "Optional[str]" = None,
    skip_pr: bool = False,
    work_ref: "Optional[str]" = None,
    provider: "Optional[str]" = None,
    terminal: "Optional[str]" = None, data_dir: "Optional[Path]" = None, remote_url: "Optional[str]" = None, attempt_started_at=None,
) -> "_AdapterResult":
    """Enforce the rij-7 push+PR obligation on an envelope-lane worktree.

    Classifies the worktree via the shared tmux_worktree.classify_path() and calls
    pr_enforcement.enforce_pr_exists() — the same module the tmux lane uses. When
    enforcement is applicable and fails (push or PR), the adapter result is
    rewritten to status="failure" so the governed EnvelopeResult is non-zero.
    pr_enforcement appends the corrective receipt itself.

    *target_remote_head* (OI-1113): the remote HEAD of *branch* captured BEFORE
    the worker started.  Passed through to enforce_pr_exists for containment
    verification after push.

    *skip_pr* (OI-1115): when True, the auto-PR creation is skipped.  Set when
    *base_ref* is a dispatch branch (the PR already exists).

    *work_ref* (OI-1906): the spec's delivery branch (a fix-forward pushes
    ``HEAD:<work_ref>`` while the worktree stays on its own local name). Passed
    through to enforce_pr_exists, whose OI-1392 path looks for the PR of that
    branch instead of opening a second PR on the same sha for the local name.
    ``None`` leaves the behaviour unchanged.

    *provider* / *terminal* (attribution fix): the dispatch's real provider and
    terminal from the EnvelopeSpec, passed through to enforce_pr_exists so its
    corrective receipts name the lane/provider that failed to open the PR
    instead of stamping the literal ``"unknown"``.

    A non-applicable state (clean, or dirty with only untracked scratch — see
    OI-1119) leaves *result* unchanged. A ``dirty`` worktree with substantive
    uncommitted (tracked) changes IS applicable — enforce_pr_exists salvages it
    (commits it under an unmistakable ``[SALVAGED, UNREVIEWED]`` marker, pushes,
    opens a draft PR) and still reports ok=False, so it takes the same
    status="failure" path as a failed push below; it is treated exactly like a
    committed-but-unpushed branch, because that is what the reaper would
    otherwise destroy. Two exceptions keep the outcome instead (OI-1846): a
    dirty tree holding only generated files (FEATURE_PLAN.md) is enforced as
    the commit state it hides, and a failing SALVAGE push after the worker
    already pushed with a PR is a warning, not a failure. Never raises: an internal error fails open (the worktree
    is still torn down by the caller's finally block), matching the tmux lane's
    _enforce_pr_exists contract.

    ``base_ref`` is kept as a last-resort fallback only. The authoritative base
    SHA is read from the worktree claim ``create_dispatch_worktree`` wrote
    (``read_worktree_base_sha``) — the SAME source ``remove_dispatch_worktree``
    uses for L3 reap, so the allocator's recorded base is the single
    classification input across every lane. Re-deriving ``base_sha`` from
    ``plan.base_ref`` (the prior behavior) was OI-1106's root cause: the
    allocator bases the worktree on ``origin/main`` (or
    ``VNX_BENCH_WORKTREE_BASE_REF``) while ``plan.base_ref`` often names a local
    ``main`` ref; when the two disagree (a stale local ``main`` behind
    ``origin/main``, or a PR merge-commit checkout), a commit-less worktree is
    misclassified ``committed``/``pushed`` and the guard rejects a real success
    with ``status="failure"``. A guard that flips a different test each run is
    worse than none, so the base is never re-derived from a lane-local ref when
    the claim is available. When the claim is absent (test fixture that stubs
    the allocator), the explicit ``base_ref`` is resolved with a loud
    degradation log; when even that is unresolvable, ``classify_path`` degrades
    clean-safe and the degradation is surfaced, never guessed ``committed``.
    """
    try:
        from dispatch_worktree_isolation import (  # noqa: PLC0415
            read_worktree_base_sha,
        )
        base_sha, _claim_reason = read_worktree_base_sha(dispatch_id, project_root=repo_root)
        if base_sha is None:
            # Claim unavailable (stubbed allocator in tests, or pre-L3 claim).
            # Fall back to the explicit base_ref, LOUDLY — never silently guess.
            base_sha = _resolve_base_sha(repo_root=repo_root, base_ref=base_ref)
            logger.warning(
                "envelope: base_sha from claim unavailable for dispatch=%s (%s) — "
                "falling back to base_ref=%r resolved=%s; classify_path will degrade "
                "clean-safe if this too is unresolvable.",
                dispatch_id, _claim_reason, base_ref,
                base_sha[:12] if base_sha else None,
            )
        from tmux_worktree import resolve_effective_branch  # noqa: PLC0415
        # OI-1372: a dispatch instruction can prescribe its own branch name — the
        # worker then pushes THAT branch, never touching dispatch/<id> at all. Read
        # the ACTUAL checked-out branch (mirrors _resolve_phantom_diff's OI-870
        # fix) instead of enforcing push+PR against a name that was never used, or
        # the guard rejects a real, delivered success as dispatch_branch_no_pr.
        effective_branch = resolve_effective_branch(
            wt=wt_path, expected_branch=branch, dispatch_id=dispatch_id,
        )
        if effective_branch != branch:
            logger.info("envelope: PR-enforcement branch resolved dispatch=%s expected=%r actual=%r (OI-1372)",
                        dispatch_id, branch, effective_branch)
        state = _publication_state(wt_path, effective_branch, dispatch_id, base_sha)
        result, state = _lane_publish(
            state, dispatch_id, wt_path, repo_root, work_ref or effective_branch, base_sha, result, data_dir,
            remote_url=remote_url, skip_pr=skip_pr, receipts_file=receipts_file, provider=provider, terminal=terminal, attempt_started_at=attempt_started_at)
        if state is None:
            return result
        from pr_enforcement import enforce_pr_exists  # noqa: PLC0415
        pr_result = enforce_pr_exists(
            dispatch_id=dispatch_id,
            branch=effective_branch,
            worktree_state=state,
            repo_root=repo_root,
            receipts_file=receipts_file,
            pr_title=f"dispatch({dispatch_id}): auto-created by VNX envelope lane",
            pr_body=(
                f"Auto-created by VNX envelope build-dispatch completion "
                f"(dispatch `{dispatch_id}`) — the worker left this branch "
                "without an open PR. Please review before merging."
            ),
            target_remote_head=target_remote_head,
            skip_pr=skip_pr,
            # OI-1119: lets enforce_pr_exists split a "dirty" verdict into
            # substantive (loud + salvaged) vs scratch-only (unchanged). The
            # worktree still exists here — this call runs BEFORE
            # remove_dispatch_worktree in the caller's finally block.
            # OI-1846: it is also where git push and gh run from.
            wt_path=wt_path,
            # OI-1846: the same base classify_path was given, for the case where
            # a dirty tree holds only generated files and the commit state is
            # read again without the working-tree verdict.
            base_sha=base_sha,
            work_ref=work_ref,
            provider=provider,
            terminal=terminal,
        )
    except Exception as exc:  # noqa: BLE001 — never block a real completion on this guard
        logger.error(
            "envelope: PR-enforcement guard errored dispatch=%s: %s", dispatch_id, exc,
        )
        return result

    _note_later_push(result, pr_result)
    if not pr_result.applicable:
        return result
    if pr_result.ok:
        logger.info(
            "envelope: PR-enforcement OK dispatch=%s state=%s pr=%s created=%s",
            dispatch_id, state, pr_result.pr_number, pr_result.created,
        )
        if pr_result.warning:
            # OI-1846: delivered work, a cleanup step stumbled. The outcome
            # follows the work; the stumble stays loud.
            logger.warning(
                "envelope: PR-enforcement OK WITH WARNING dispatch=%s state=%s — %s",
                dispatch_id, state, pr_result.warning,
            )
        return result

    logger.warning(
        "envelope: PR-enforcement REJECTED dispatch=%s state=%s — %s",
        dispatch_id, state, pr_result.reason,
    )
    # replace(): the failure keeps model_resolved and pushed.
    return dataclasses.replace(result, returncode=1, status="failure",
                               error=_publication_error(state, pr_result.reason or ""))


def _publication_error(state: str, reason: str) -> str:
    """``dispatch_branch_no_pr`` only when there is none; a question GitHub did not answer keeps its own code."""
    code = "lane_pr_failed" if reason.startswith("failed:") else "dispatch_branch_no_pr"
    return reason if reason.startswith("rate_limited") else f"{code} (state={state}): {reason}"


def _resolve_base_sha(*, repo_root: Path, base_ref: str) -> "str | None":
    """Resolve the SHA of *base_ref* (``origin/main`` by default) in *repo_root*.

    Mirrors the tmux lane's ``WorktreeHandle.base_sha`` resolution: the commit a
    dispatch worktree was based on, resolved BEFORE ``git worktree add``. Returns
    None when the ref cannot be resolved (shallow clone without ``origin/main``,
    detached checkout, etc.) — ``classify_path`` then falls back to its own
    merge-base logic and, failing that, to a clean-safe default rather than a
    false ``committed``. Never raises: a resolve error is logged and treated as
    "base unknown", which degrades to the conservative clean path.
    """
    import subprocess  # noqa: PLC0415
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", base_ref],
            capture_output=True, text=True, timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 — resolve failure degrades, never crashes
        logger.warning("envelope: base_sha resolve raised for %s: %s", base_ref, exc)
        return None
    if proc.returncode != 0:
        logger.info(
            "envelope: base_ref %s unresolvable in %s — classify_path will fall back",
            base_ref, repo_root,
        )
        return None
    return proc.stdout.strip() or None


def _dispatch_branch_name(dispatch_id: str) -> str:
    """The local branch name create_dispatch_worktree allocates for *dispatch_id*."""
    from dispatch_worktree_isolation import _sanitize_dispatch_id  # noqa: PLC0415
    return f"dispatch/{_sanitize_dispatch_id(dispatch_id)}"


def _receipts_file_for(state_dir: Path) -> Path:
    """The NDJSON ledger the corrective receipt is appended to — the same path
    envelope_govern._govern writes the dispatch receipt to
    (``<state_dir>/t0_receipts.ndjson``), mirroring the tmux lane's
    self._receipts_file convention."""
    return Path(state_dir) / "t0_receipts.ndjson"


# ---------------------------------------------------------------------------
# Adapters -- CodexAdapter, ClaudeSubprocessAdapter moved to
# envelope_adapters_claude.py (dispatch-monolith-split, PR-5 of 6); imported
# above at bare name so every existing dispatch_envelope.CodexAdapter /
# dispatch_envelope.ClaudeSubprocessAdapter-shaped coupling keeps binding.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Lane router
# ---------------------------------------------------------------------------

_LANE_REGISTRY: Dict[str, type] = {
    "codex": CodexAdapter,
    "claude-subprocess": ClaudeSubprocessAdapter,
}


class LaneRouter:
    """Maps a lane name to an adapter instance."""

    def get(self, lane: str) -> object:
        cls = _LANE_REGISTRY.get(lane)
        if cls is None:
            raise ValueError(f"LaneRouter: no adapter registered for lane={lane!r}")
        return cls()


# ---------------------------------------------------------------------------
# PREPARE — _prepare, _record_integrity, _verify_role_application moved to
# envelope_prepare.py (dispatch-monolith-split, PR-2 of 6); imported above
# at bare name so every existing dispatch_envelope._prepare-shaped coupling
# keeps binding.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# GOVERN support -- _receipt_exists_for_dispatch, _resolve_fix_forward_diff,
# _resolve_phantom_diff, _unknown_verification, _verification_from_report,
# _archive_dispatch_events, _clear_dispatch_events moved to
# envelope_govern_support.py (dispatch-monolith-split, PR-3 of 6); imported
# above at bare name so every existing dispatch_envelope._name-shaped
# coupling keeps binding.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# GOVERN -- _govern moved to envelope_govern.py (dispatch-monolith-split,
# PR-4 of 6); imported above at bare name so every existing
# dispatch_envelope._govern-shaped coupling keeps binding. Every call site
# below (run_envelope, run_envelope_plan, run_envelope_headless_plan) stays
# in this facade, so patch("dispatch_envelope._govern") keeps binding
# against THIS module's globals unchanged by the move.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Envelope entry point
# ---------------------------------------------------------------------------

# OI-1287: the WORK outcome (did the adapter finish its job) and the PROOF
# outcome (did a ledger line land) are different facts. OI-1179 correctly
# stopped a receipt-emit failure from flipping a successful dispatch to
# `failed` — but the fix left the dispatch-level EnvelopeResult reading a
# plain "success" with returncode 0 even when GOVERN reported no receipt_path
# at all, so a proof-chain gap could land silently as a clean pass. This
# status is stamped only in that gap — never in place of a real
# "failure"/"timeout", and never by rewriting adapter_result.status itself
# (envelope_govern._record_receipt_emit_failure's trail record still carries
# the true work_status untouched).
RECEIPT_MISSING_STATUS = "receipt_missing"



def _envelope_outcome(
    work_status: str, receipt_path: Optional[Path], error: Optional[str],
) -> "tuple[str, int, Optional[str]]":
    """Derive the caller-visible (status, returncode, error) for an
    EnvelopeResult from the WORK status and whether GOVERN actually produced
    a ledger receipt.

    work_status == "success" with receipt_path is None is the OI-1287 proof-
    chain gap: the outcome is degraded to RECEIPT_MISSING_STATUS/returncode 1
    so it can never be mistaken for a clean pass, while work_status itself
    (recorded separately in the receipt_emit_failures.ndjson trail written by
    envelope_govern._record_receipt_emit_failure) is never rewritten. Every
    other combination — including idempotent dedup, where receipt_path is a
    real path pointing at the existing ledger — passes through unchanged.
    """
    if work_status == "success" and receipt_path is None:
        return (
            RECEIPT_MISSING_STATUS,
            1,
            error or (
                "work succeeded but no ledger receipt was written "
                "(proof-chain gap — see receipt_emit_failures.ndjson)"
            ),
        )
    return work_status, (0 if work_status == "success" else 1), error


def run_envelope(spec: EnvelopeSpec, lane: str = "codex") -> EnvelopeResult:
    """Run PREPARE -> ROUTE -> EXECUTE -> GOVERN for the given lane.

    Returns EnvelopeResult on success / failure / timeout / receipt_missing.

    OI-1179: a receipt-emit failure no longer raises — ``_govern`` records a
    proof-chain gap (loud error log + ``receipt_emit_failures.ndjson`` trail)
    and returns ``receipt_path=None``; the WORK status recorded in that trail
    is never rewritten. OI-1287: ``_envelope_outcome`` still degrades the
    returned status/returncode to "receipt_missing"/1 in that gap so the
    caller-visible outcome is never a plain, unqualified "success" with no
    ledger line behind it.
    """
    # ROUTE
    router = LaneRouter()
    adapter = router.get(lane)

    # PREPARE — enrich instruction (best-effort; failure falls back to original)
    enriched_instruction = _prepare(spec)
    enriched_spec = EnvelopeSpec(
        dispatch_id=spec.dispatch_id,
        terminal_id=spec.terminal_id,
        provider=spec.provider,
        model=spec.model,
        instruction=enriched_instruction,
        role=spec.role,
        pr_id=spec.pr_id,
        state_dir=spec.state_dir,
        data_dir=spec.data_dir,
        deadline_seconds=spec.deadline_seconds,
        # Chain-link — carried through PREPARE unchanged.
        parent_dispatch=spec.parent_dispatch,
        task_class=spec.task_class,
        tier_from=spec.tier_from,
        tier_to=spec.tier_to,
        work_ref=spec.work_ref, requires_mcp=spec.requires_mcp, skill=spec.skill,
    )

    # INTEGRITY — persist the enriched final prompt + verify raw+injections reconstruct it
    integrity = _record_integrity(enriched_spec, enriched_instruction, spec.instruction)
    if (_refused := _refuse_content(enriched_spec, lane, integrity, spec.dispatch_paths)) is not None: return _refused

    # EXECUTE — OI-1743: an exception in adapter.run must not skip GOVERN.
    # Before this, a raised exception here propagated straight past the
    # `_govern` call below it, so no report and no receipt were emitted for a
    # dispatch that died mid-spawn. Catch it, build a failure result, and fall
    # through to GOVERN so the dispatch still gets a receipt. Same rationale as
    # the work block in run_envelope_headless_plan / run_envelope_plan.
    start_time = datetime.now(timezone.utc)
    end_time = start_time
    adapter_result: "_AdapterResult"
    try:
        adapter_result = adapter.run(enriched_spec)
        end_time = datetime.now(timezone.utc)
    except Exception as _work_exc:  # noqa: BLE001 — never let a spawn error skip GOVERN
        logger.exception(
            "envelope: adapter.run raised dispatch=%s — building failure result so "
            "_govern still emits a report+receipt (OI-1743)",
            spec.dispatch_id,
        )
        adapter_result = _AdapterResult(
            returncode=1,
            completion_text="",
            status="failure",
            error=f"adapter.run raised: {_work_exc!r} (OI-1743)",
        )

    # GOVERN (fail-closed on receipt)
    report_path, receipt_path = _govern(
        enriched_spec, adapter_result, start_time, end_time, integrity=integrity
    )

    _status, _returncode, _error = _envelope_outcome(
        adapter_result.status, receipt_path, adapter_result.error,
    )
    return EnvelopeResult(
        status=_status,
        returncode=_returncode,
        report_path=report_path,
        receipt_path=receipt_path,
        completion_text=adapter_result.completion_text,
        error=_error,
    )


# ---------------------------------------------------------------------------
# PR-3: ProviderAdapter -- _fail_loud_on_empty_success, _map_generic_spawn_result,
# ProviderAdapter moved to envelope_adapters_provider.py (dispatch-monolith-split,
# PR-6 of 6); imported above at bare name so every existing
# dispatch_envelope.ProviderAdapter-shaped coupling keeps binding.
# ---------------------------------------------------------------------------


def _pre_spawn_failure(
    handover, state_dir: Path, *, reason: str, error: str,
    report_path=None, receipt_path=None,
) -> "EnvelopeResult":
    """An exit BEFORE the spawn: the end line first, then the same failure result.

    ADR-045 §1/§5: every exit after the hand-over becomes an end line. These
    happen before any worktree exists, so ``finalize_exit`` writes ``failed`` with
    the caller's reason and ``no_push:no_worktree`` — a no-op for a legacy
    hand-over, which keeps the K-4c result byte-for-byte, ``EnvelopeResult`` included.
    """
    finalize_exit(handover, state_dir=state_dir, status="failure", reason=reason)
    return EnvelopeResult(
        status="failure", returncode=1, report_path=report_path,
        receipt_path=receipt_path, completion_text="", error=error,
    )


def _prompt_receiver(lane: str, model: str) -> str:
    """Who really gets the prompt on ``lane``: ``claude`` follows ``ANTHROPIC_BASE_URL``, which no lane overlays. A redirect answers with its host's family,
    never a ``claude-`` name (``family_of`` reads that as Claude); ``unknown-host`` is in no map, so it stays closed."""
    if lane != "claude-subprocess":
        return lane
    import provider_switch  # noqa: PLC0415
    from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS  # noqa: PLC0415
    from provider_spawns.claude_spawn import _BASE_URL_ENV, _received_env_value  # noqa: PLC0415
    base_url = _received_env_value(_BASE_URL_ENV, None, DEFAULT_SCRUB_KEY_PATTERNS)
    if base_url is None:
        return "claude"
    try:
        return provider_switch.family_of_host(base_url, model=model)
    except provider_switch.UnknownProviderError:
        return "unknown-host"


def _refuse_content(spec, lane, integrity, dispatch_paths, project_id=None, handover=None) -> "Optional[EnvelopeResult]":
    """The binding content check (ADR-117) on the final prompt, project and paths: a governed refusal, or None. No ``observed``: the door logged it."""
    from vnx_paths import project_id_from_state_dir  # noqa: PLC0415
    receiver, text, root, paths = _prompt_receiver(lane, spec.model), spec.instruction, None, []
    try:  # Claude and local models get everything, so their start resolves no project root
        if receiver not in PERSONAL_PROVIDERS: root, *paths = content_paths(dispatch_paths)
    except Exception as exc:  # ``text`` None refuses every outside provider
        text = None
        logger.warning("envelope: content check: project root or paths unreadable (%s)", type(exc).__name__)
    error = work_refusal(receiver, text=text, project_root=root, paths=paths,
                         project_id=project_id or project_id_from_state_dir(spec.state_dir))
    if error is None:
        return None
    logger.error("envelope: dispatch=%s refused: %s", spec.dispatch_id, error)
    failed = _AdapterResult(returncode=1, completion_text="", status="failure", error=error,
                            spawn_refused="content_class_provider")
    now = datetime.now(timezone.utc)
    report_path, receipt_path = _govern(spec, failed, now, now, integrity=integrity,
                                        lifecycle_v3=getattr(handover, "is_v3", False))
    return _pre_spawn_failure(handover, spec.state_dir, reason=REASON_PRE_SPAWN_ERROR, error=error,
                              report_path=report_path, receipt_path=receipt_path)


def _spawn_marker(handover, on_spawn, marks: Dict[str, str]):
    """The lane's own ``on_spawn`` wrapper: stamp ``spawned_at`` for the end line.

    Only a v3 hand-over gets one — a legacy fire passes the caller's hook through
    untouched, so its spawn behaviour is exactly the K-4c one. The stamp is taken
    first, so a raising hook cannot cost the exit its ``spawned_at``.
    """
    if handover is None or not getattr(handover, "is_v3", False):
        return on_spawn

    def _mark_and_forward(child_pid: int) -> None:
        marks.setdefault("spawned_at", now_utc())
        if on_spawn is not None:
            on_spawn(child_pid)

    return _mark_and_forward


class _LaneExit:
    """One lane attempt's exit: GOVERN → governed outcome → one end line → teardown.

    ADR-045 §2/§5 (K-5 r2): the end line is frozen once written and the teardown
    releases the occupancy flock, so both come AFTER governance and carry the
    GOVERNED outcome — K-5's head booked a worker success ``completed`` before
    ``_govern`` could fail it. ``close()`` publishes once: ``govern()`` or the
    lane's ``finally`` (``BaseException``), whichever gets there first.
    """

    def __init__(self, handover, *, state_dir, wt_path, dispatch_id, project_root,
                 terminal_id, spawn_marks=None, cancel=False):
        self.handover, self.state_dir, self.wt_path = handover, state_dir, wt_path
        self.dispatch_id, self.project_root, self.terminal_id = (
            dispatch_id, project_root, terminal_id)
        self.spawn_marks: Dict[str, str] = {} if spawn_marks is None else spawn_marks
        self.cancel_key = (state_dir, handover.project_id, handover.dispatch_id, handover.attempt) if (
            cancel and getattr(handover, "is_v3", False)) else None  # ADR-112: the builder's call, and a nameable attempt
        self.cancel_args = {"cancel_request": lambda: read_request(*self.cancel_key)} if self.cancel_key else {}
        self.guard: Optional[BuilderGuard] = None
        self.result: "Optional[_AdapterResult]" = None
        self.status, self.reason, self._closed = None, None, False
        # OI-2519: the status the END LINE carries. Equal to ``status`` except
        # when GOVERN rejected the report: the caller-visible EnvelopeResult keeps
        # the ``_envelope_outcome`` status while the frozen end line (§2/§5) says
        # what governance decided.
        self.exit_status: "Optional[str]" = None
        self.returncode, self.error = 1, None
        self.disposable = False  # ADR-126: take_reproduction says when a finding-verifier's tree may go
        self._receipted = False  # SV-4b: the TMPDIR goes only after a report and a receipt

    def guard_args(self, deadline_seconds: float) -> Dict[str, Any]:
        """The guard that takes the place of both clocks: only for an attempt that can be cancelled (ADR-112)."""
        if not self.cancel_key:
            return {}
        self.guard = BuilderGuard(self.cancel_key, self.wt_path, deadline_seconds)
        return {"guard": self.guard}

    def govern(self, spec, result, start, end, *, phantom_diff=None, integrity=None,
               base_ref=None) -> "EnvelopeResult":
        self.result = result
        if getattr(result, "cancelled", None):
            self.reason = REASON_CANCELLED
        elif getattr(result, "stalled", None):
            self.reason = REASON_STALLED
        if self.guard is not None:
            result.guard_summary = self.guard.summary()
        try:
            report_path, receipt_path = _govern(
                spec, result, start, end, phantom_diff=phantom_diff,
                integrity=integrity, base_ref=base_ref,
                # ADR-054: a v3 attempt's governance record is ``dispatch_governed``.
                lifecycle_v3=bool(getattr(self.handover, "is_v3", False)))
        except BaseException as exc:
            self.status, self.reason = "failure", REASON_GOVERN_ERROR
            logger.exception("envelope: _govern raised dispatch=%s: %r", self.dispatch_id, exc)
            self.close()
            raise
        self.status, self.returncode, self.error = _envelope_outcome(
            result.status, receipt_path, result.error)
        self._receipted = bool(report_path) and bool(receipt_path)
        # OI-2519: the end line follows the GOVERNED verdict. When the work
        # succeeded (and only then) but governance downgraded it — a report body
        # that fails the contract, a phantom delivery — the attempt is that
        # governed status, never `completed`; any governed downgrade counts, not
        # one named value, and `dispatch_exit.GOVERNED_END_STATES` fails an
        # unknown one closed. A non-success outcome of `_envelope_outcome`
        # (failure/timeout/receipt_missing) wins unchanged.
        self.exit_status = self.status
        _governed = getattr(result, "governed_status", None)
        if self.status == "success" and _governed and _governed != "success":
            self.exit_status = _governed
        self.close()
        return EnvelopeResult(
            status=self.status, returncode=self.returncode, report_path=report_path,
            receipt_path=receipt_path, completion_text=result.completion_text,
            error=self.error)

    def close(self, result: "Optional[_AdapterResult]" = None) -> None:
        if self._closed:
            return
        self._closed = True
        self.result = self.result or result
        try:
            finalize_lane_exit(
                self.handover, state_dir=self.state_dir, result=self.result,
                status=self.exit_status or self.status or "failure", reason=self.reason,
                wt_path=self.wt_path, spawned_at=self.spawn_marks.get("spawned_at"))
        finally:
            if self.cancel_key:
                settle(self.cancel_key, stopped=bool(getattr(self.result, "cancelled", None)))
            from dispatch_worktree_isolation import remove_dispatch_worktree  # noqa: PLC0415
            from publication_outcome import OUTCOME_UNKNOWN, keeps_tree  # noqa: PLC0415
            try:
                if self.disposable:
                    release_commits(self.dispatch_id, self.wt_path, self.project_root)
                remove_dispatch_worktree(self.dispatch_id, project_root=self.project_root,
                                         terminal_id=self.terminal_id, **({"review_only": True} if self.disposable else {}),
                                         **({"keep": OUTCOME_UNKNOWN} if keeps_tree(self.result) else {}))
            finally:
                # K-5 r3: the teardown event is written AFTER _govern archived
                # the stream (the teardown releases the occupancy flock, so it
                # stays last), so the events it wrote are appended to the
                # dispatch's archive here, with no live stream left behind.
                _archive_late_dispatch_events(self.terminal_id, self.dispatch_id)
                if self._receipted:  # SV-4b: after the report, the receipt and the teardown
                    import worktree_location  # noqa: PLC0415
                    worktree_location.close_dispatch_tmp(
                        self.dispatch_id, self.state_dir, repo_root=self.project_root)


def run_envelope_plan(
    plan: "ExecutionPlan",
    permit: "ExecutionPermit",
    *,
    state_dir: Path,
    data_dir: Path,
    role: Optional[str] = None, handover: "Optional[Any]" = None, base_sha: Optional[str] = None,
) -> EnvelopeResult:
    """Execute a validated ExecutionPlan for the provider lane.

    Provider lane covers codex, kimi, gemini, litellm:*, deepseek-harness,
    local-gemma. The claude_headless lane runs through run_envelope_headless_plan.

    *handover* (ADR-045 K-4b) is the door's ``dispatch_start.Handover``. This lane
    accepts and ignores it in K-4b; K-4c/K-5 read it at the spawn and the exit.

    *base_sha* (OI-2510 p. 5) is the immutable commit the door resolved once in the
    consumer repo; when given it is what the worktree is built on, never a re-resolved
    ref (the start line and the worktree must name the same commit).

    require_permit is the first action — un-evadable and cannot be moved.

    Raises:
        PermissionError: permit was not issued by issue_permit for this plan.
        ValueError: plan.lane is not "provider".
    """
    from dispatch_internal import require_permit  # noqa: PLC0415

    require_permit(plan, permit)  # un-evadable backstop — FIRST action

    if plan.lane != "provider":
        raise ValueError(
            f"run_envelope_plan handles the provider lane only; got lane={plan.lane!r} "
            f"(claude_headless runs through run_envelope_headless_plan)"
        )

    # P0-3 (PR-4c): REQUIRE a valid 64-hex plan hash before delivery — fail-CLOSED,
    # then the TOCTOU re-read: a mutated instruction file never spawns.
    instruction, _refused = _verified_instruction(plan, handover, state_dir)
    if _refused is not None:
        return _refused

    spec = EnvelopeSpec(
        dispatch_id=plan.dispatch_id,
        terminal_id=plan.target_id,
        provider=plan.provider.value,
        model=plan.model,
        instruction=instruction,
        role=role,  # mirror run_envelope_headless_plan: thread the spec role so the worker
        # resolves it (not the code-worker fallback); still feeds the F2 codex
        # phantom-guard review-exemption.
        pr_id=plan.pr_id,
        state_dir=state_dir,
        data_dir=data_dir,
        deadline_seconds=plan.deadline_seconds,
        # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): from the plan,
        # which the door computed from the spec.
        parent_dispatch=plan.parent_dispatch,
        task_class=plan.task_class,
        tier_from=plan.tier_from,
        tier_to=plan.tier_to,
        work_ref=plan.work_ref, requires_mcp=plan.requires_mcp, skill=plan.skill, dispatch_paths=_raw_paths(plan),
    )

    enriched_instruction = _prepare(spec)
    # Every EnvelopeSpec field carried over, only the instruction enriched.
    enriched_spec = dataclasses.replace(spec, instruction=enriched_instruction)

    # INTEGRITY — the bundle dir is the pending/<id>/ that hosts instruction.md.
    integrity = _record_integrity(
        enriched_spec,
        enriched_instruction,
        instruction,
        bundle_dir=Path(plan.instruction_file).parent,
    )

    # PAID-LANE DAILY BUDGET (golf 2B) — refuse before any worktree/worker
    # cost is incurred when today's cumulative spend on a metered-API lane
    # (DEEPSEEK_API_KEY / OPENROUTER_API_KEY) already meets the daily cap.
    # No-op for claude/codex/gemini/kimi/local-gemma (subscription/OAuth/free
    # lanes) and for litellm:moonshot (its own key, not in scope here). This
    # is THE choke point for the door: dispatch_cli.py calls run_envelope_plan
    # directly for every provider-lane dispatch, so gating here covers the
    # door without touching dispatch_cli.py itself.
    try:
        enforce_daily_budget(plan.provider.value, state_dir=state_dir)
    except PaidLaneBudgetExceededError as _budget_exc:
        _budget_fail_result = _AdapterResult(
            returncode=1,
            completion_text="",
            status="failure",
            error=str(_budget_exc), spawn_refused="paid_lane_budget_exceeded",
        )
        _budget_fail_start = _budget_fail_end = datetime.now(timezone.utc)
        report_path, receipt_path = _govern(
            enriched_spec, _budget_fail_result, _budget_fail_start, _budget_fail_end,
            integrity=integrity, lifecycle_v3=getattr(handover, "is_v3", False),
        )
        return _pre_spawn_failure(
            handover, state_dir, reason=REASON_PRE_SPAWN_ERROR, error=str(_budget_exc),
            report_path=report_path, receipt_path=receipt_path,
        )

    # Resolved BEFORE worktree creation so create_dispatch_worktree honors the
    # plan's actual base_ref instead of silently defaulting to origin/main
    # (OI-1170-class: a fix-forward dispatch with base_ref=origin/dispatch/<branch>
    # was previously always built on origin/main with no signal). The CONSUMER
    # project root is resolved explicitly (P0 provider-worktree-root-fix), once,
    # and any failure is the same fail-loud refusal: no shared-checkout fallback.
    _base_ref = plan.base_ref or "origin/main"

    wt_path, _consumer_project_root, _refused = _isolated_worktree(
        plan, enriched_spec, base_ref=(base_sha or "").strip() or _base_ref, integrity=integrity,
        handover=handover, state_dir=state_dir, lane_fn="run_envelope_plan",
        requirement="isolation required (require_worktree)")
    if _refused is not None:
        return _refused

    # ── OI-1113 pre-measurement: capture remote HEAD of the target branch ──
    # BEFORE the worker runs, so we can verify after the push that the new HEAD
    # contains this one.  For a new branch (first dispatch), there is no remote
    # HEAD — target_remote_head stays None and containment is skipped.  The
    # capture runs BEFORE the worker so a force-push during the run is detectable.
    _target_branch = _dispatch_branch_name(plan.dispatch_id)
    _target_remote_head: Optional[str] = None
    from pr_enforcement import is_dispatch_branch_ref  # noqa: PLC0415
    try:
        from pr_enforcement import _get_remote_head  # noqa: PLC0415
        _target_remote_head = _get_remote_head(branch=_target_branch, repo_root=_consumer_project_root)
    except Exception:  # noqa: BLE001 — best-effort; None → containment skipped
        _target_remote_head = None

    # ── OI-1115: skip auto-PR when the dispatch works on an existing branch ──
    _skip_pr = is_dispatch_branch_ref(_base_ref)

    # OI-1743: a successful dispatch must write its OWN completion receipt on
    # the success path. Before this, the worker run + _enforce_push_pr lived in
    # a `try` with only a `finally` (worktree teardown) and NO `except`. Any
    # exception raised inside that block propagated past the `_govern` call
    # below it, so NO report and NO receipt were emitted — the exact gap the
    # background converter only papered over (and which sat silent for three
    # weeks). See run_envelope_headless_plan for the full rationale. The fix
    # mirrors that lane: catch the exception, build a failure _AdapterResult
    # preserving whatever the worker produced, and fall through to _govern.
    # ADR-045 §8: this lane never sees the child, so the hand-off IS its spawn boundary.
    _exit = _LaneExit(handover, state_dir=state_dir, wt_path=wt_path,
                      dispatch_id=plan.dispatch_id, project_root=_consumer_project_root,
                      terminal_id=plan.target_id)

    def _run_worker():
        _exit.spawn_marks.setdefault("spawned_at", now_utc())
        return ProviderAdapter().run(plan, enriched_spec.instruction, cwd=wt_path, role=role)

    return _work_then_govern(
        _exit, plan, enriched_spec, _run_worker,
        lane_word="provider", state_dir=state_dir, wt_path=wt_path,
        project_root=_consumer_project_root, base_ref=_base_ref, target_branch=_target_branch,
        target_remote_head=_target_remote_head, skip_pr=_skip_pr, integrity=integrity)


def _verified_instruction(plan, handover, state_dir):
    """The plan-hash check and the TOCTOU re-read: ``(instruction, refusal)``."""
    from dispatch_internal import is_valid_instruction_hash  # noqa: PLC0415

    if not is_valid_instruction_hash(plan.instruction_sha256):
        return None, _pre_spawn_failure(
            handover, state_dir, reason=REASON_PRE_SPAWN_ERROR,
            error=(
                f"plan.instruction_sha256 is not a valid 64-hex digest "
                f"(got {plan.instruction_sha256!r}); refusing to deliver (fail-closed)"
            ),
        )
    instruction = Path(plan.instruction_file).read_text(encoding="utf-8")
    actual = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
    if actual != plan.instruction_sha256:
        return None, _pre_spawn_failure(
            handover, state_dir, reason=REASON_PRE_SPAWN_ERROR,
            error=(
                f"instruction file mutated after permit: sha256 mismatch "
                f"(expected {plan.instruction_sha256[:12]}…, got {actual[:12]}…)"
            ),
        )
    return instruction, None


def _prepare_with_data_dir(spec: "EnvelopeSpec") -> str:
    """Run ``_prepare(spec)`` under the ambient data-dir contract, then restore it.

    A-bis-2: _prepare() (via _inject_skill_context -> PromptAssembler.assemble())
    fills base_worker.md's REPORT_PATH_PLACEHOLDER from dispatch_metadata["data_dir"]
    when present, else the ambient VNX_DATA_DIR + VNX_DATA_DIR_EXPLICIT=1 two-key
    contract already used fleet-wide (plan_gate_panel._resolve_data_dir). The
    headless lane's dispatch_metadata carries no data_dir key, so the ambient
    contract is set here, scoped and restored so a resolved data_dir never leaks
    into an unrelated dispatch processed later in the same orchestrator process.
    """
    _prev_vnx_data_dir = os.environ.get("VNX_DATA_DIR")
    _prev_vnx_data_dir_explicit = os.environ.get("VNX_DATA_DIR_EXPLICIT")
    os.environ["VNX_DATA_DIR"] = str(spec.data_dir)
    os.environ["VNX_DATA_DIR_EXPLICIT"] = "1"
    _prev_in_wt = os.environ.get("VNX_REPORT_IN_WORKTREE")
    os.environ["VNX_REPORT_IN_WORKTREE"] = "1"  # the sandboxed builder reports inside its worktree
    try:
        return _prepare(spec)
    finally:
        if _prev_in_wt is None:
            os.environ.pop("VNX_REPORT_IN_WORKTREE", None)
        else:
            os.environ["VNX_REPORT_IN_WORKTREE"] = _prev_in_wt
        if _prev_vnx_data_dir is None:
            os.environ.pop("VNX_DATA_DIR", None)
        else:
            os.environ["VNX_DATA_DIR"] = _prev_vnx_data_dir
        if _prev_vnx_data_dir_explicit is None:
            os.environ.pop("VNX_DATA_DIR_EXPLICIT", None)
        else:
            os.environ["VNX_DATA_DIR_EXPLICIT"] = _prev_vnx_data_dir_explicit


def _stamp_headless_start(plan: "ExecutionPlan", spec: "EnvelopeSpec", state_dir: Path) -> None:
    """ADR-071 besluit 2: the headless lane's one ``dispatch_metadata`` row, at the start."""
    from dispatch_metadata_db import stamp_lane_start  # noqa: PLC0415
    stamp_lane_start(
        state_dir, dispatch_id=spec.dispatch_id, terminal=spec.terminal_id,
        provider=spec.provider, model=spec.model, role=spec.role, pr_id=spec.pr_id,
        parent_dispatch=plan.parent_dispatch,
        difficulty_json=(json.dumps(plan.difficulty, sort_keys=True) if plan.difficulty else None),
    )


def run_envelope_headless_plan(
    plan: "ExecutionPlan",
    permit: "ExecutionPermit",
    *,
    state_dir: Path, data_dir: Path,
    role: Optional[str] = None, handover: "Optional[Any]" = None, base_sha: Optional[str] = None,
    on_spawn: "Optional[Callable[[int], None]]" = None,
) -> EnvelopeResult:
    """Execute a validated ExecutionPlan for the claude_headless lane.

    Billing is auth-derived, not lane-derived (OI-1156): a headless dispatch
    without an own ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL bills as
    ``subscription``, not ``api_metered`` — see
    dispatch_plan.claude_auth_is_api_metered.

    Headless lane routes to ClaudeSubprocessAdapter (spawn_claude, claude -p) with the
    same require_permit + instruction-sha256 TOCTOU verify + fail-closed GOVERN as the
    provider lane. ClaudeSubprocessAdapter is reused — not reimplemented.

    *handover* (ADR-045 K-4b) is the door's ``dispatch_start.Handover``. This lane
    accepts and ignores it in K-4b; K-4c/K-5 read it at the spawn and the exit.

    *on_spawn* (ADR-045 K-4c) is the spawn-evidence hook: ``on_spawn(child_pid)`` is
    called once, right after the child exists and before anything reads from it.
    Default None keeps the lane byte-for-byte unchanged (legacy hand-over, every
    other caller). A hook failure never changes the worker's outcome.

    *base_sha* (OI-2510 p. 5) is the immutable commit the door resolved once in the
    consumer repo; when given it is what the worktree is built on, never a re-resolved
    ref (the start line and the worktree must name the same commit).

    Raises:
        PermissionError: permit was not issued by issue_permit for this plan.
        ValueError: plan.lane is not "claude_headless".
    """
    from dispatch_internal import require_permit  # noqa: PLC0415

    require_permit(plan, permit)  # un-evadable backstop — FIRST action

    if plan.lane != "claude_headless":
        raise ValueError(
            f"run_envelope_headless_plan handles lane='claude_headless' only; "
            f"got lane={plan.lane!r}"
        )

    # P0-3: REQUIRE a valid 64-hex plan hash before delivery — fail-CLOSED,
    # then the TOCTOU re-read: a mutated instruction file never spawns.
    instruction, _refused = _verified_instruction(plan, handover, state_dir)
    if _refused is not None:
        return _refused

    from dispatch_spec import dispatch_paths_raw  # noqa: PLC0415

    # OI-1886: convert the plan's typed DispatchPath tuple to raw wire strings
    # once, threaded through both EnvelopeSpec constructions below so
    # ClaudeSubprocessAdapter.run can export VNX_DISPATCH_PATHS.
    _dispatch_paths_raw = tuple(dispatch_paths_raw(plan.dispatch_paths))

    spec = EnvelopeSpec(
        dispatch_id=plan.dispatch_id,
        terminal_id=plan.target_id,
        provider="claude",
        model=plan.model,
        instruction=instruction,
        role=role,
        pr_id=plan.pr_id,
        state_dir=state_dir,
        data_dir=data_dir,
        deadline_seconds=plan.deadline_seconds,
        # Chain-link (OI-985): same four fields as run_envelope_plan —
        # without these, every claude_headless dispatch drops the chain.
        parent_dispatch=plan.parent_dispatch,
        task_class=plan.task_class,
        tier_from=plan.tier_from,
        tier_to=plan.tier_to,
        work_ref=plan.work_ref, requires_mcp=plan.requires_mcp, skill=plan.skill,
        dispatch_paths=_dispatch_paths_raw,
    )

    enriched_instruction = _prepare_with_data_dir(spec)
    _stamp_headless_start(plan, spec, state_dir)
    # Every EnvelopeSpec field carried over, only the instruction enriched.
    enriched_spec = dataclasses.replace(spec, instruction=enriched_instruction)

    # INTEGRITY — persist the enriched final prompt + verify reconstruction
    integrity = _record_integrity(
        enriched_spec,
        enriched_instruction,
        instruction,
        bundle_dir=Path(plan.instruction_file).parent,
    )

    # Resolved BEFORE worktree creation so create_dispatch_worktree honors the
    # plan's actual base_ref instead of silently defaulting to origin/main —
    # the headless-lane blocker this dispatch fixes.
    _base_ref = plan.base_ref or "origin/main"

    wt_path, _consumer_project_root, _refused = _worktree_with_inputs(
        plan, enriched_spec, base_ref=(base_sha or "").strip() or _base_ref, integrity=integrity,
        handover=handover, state_dir=state_dir, lane_fn="run_envelope_headless_plan",
        requirement="isolation required")
    if _refused is not None:
        return _refused

    # ── OI-1113 pre-measurement: capture remote HEAD of the target branch ──
    # BEFORE the worker runs, so we can verify after the push that the new HEAD
    # contains this one.  For a new branch (first dispatch), there is no remote
    # HEAD — target_remote_head stays None and containment is skipped.
    _target_branch = _dispatch_branch_name(plan.dispatch_id)
    _target_remote_head: Optional[str] = None
    from pr_enforcement import is_dispatch_branch_ref  # noqa: PLC0415
    try:
        from pr_enforcement import _get_remote_head  # noqa: PLC0415
        _target_remote_head = _get_remote_head(branch=_target_branch, repo_root=_consumer_project_root)
    except Exception:  # noqa: BLE001 — best-effort; None → containment skipped
        _target_remote_head = None

    # ── OI-1115: skip auto-PR when the dispatch works on an existing branch ──
    _skip_pr = is_dispatch_branch_ref(_base_ref)

    # OI-1743: a successful dispatch must write its OWN completion receipt on
    # the success path — not rely on the background converter's safety net.
    # Before this, the worker run + _enforce_push_pr lived in a `try` with only
    # a `finally` (worktree teardown) and NO `except`. Any exception raised
    # inside that block (an unguarded spawn error, a push/PR-enforcement
    # import, anything after the worker already reported success) propagated
    # straight past the `_govern` call below it, so NO report and NO receipt
    # were emitted. A fast FAILURE reached _govern (the failure path skips
    # _enforce_push_pr), but a SUCCESS that then stumbled did not — the exact
    # inversion this dispatch closes. The fix wraps the work block so an
    # exception is caught, turned into a failure _AdapterResult that preserves
    # whatever the worker already produced, and execution falls through to
    # _govern regardless. A receipt that says "the worker succeeded, the
    # close-out failed" is better than no receipt: silence is the failure
    # mode we remove here. The net (vangnet) stays the second line, not the
    # first.
    _spawn_marks: Dict[str, str] = {}  # ADR-045 §8 spawned_at, stamped by the spawn hook
    _exit = _LaneExit(handover, state_dir=state_dir, wt_path=wt_path,
                      dispatch_id=plan.dispatch_id, project_root=_consumer_project_root,
                      terminal_id=plan.target_id, spawn_marks=_spawn_marks, cancel=True)
    return _work_then_govern(
        _exit, plan, enriched_spec,
        lambda: ClaudeSubprocessAdapter().run(
            enriched_spec, cwd=wt_path, on_spawn=_spawn_marker(handover, on_spawn, _spawn_marks), report_in_worktree=True, **_exit.cancel_args, **_exit.guard_args(plan.deadline_seconds)),
        lane_word="headless", state_dir=state_dir, wt_path=wt_path,
        project_root=_consumer_project_root, base_ref=_base_ref, target_branch=_target_branch,
        target_remote_head=_target_remote_head, skip_pr=_skip_pr, integrity=integrity)


def _refuse_nested(dispatch_id, result, nested: str):
    error = f"nested_repository: {nested!r}"
    logger.warning("envelope: %s dispatch=%s; nothing is published from this worktree", error, dispatch_id)
    result.pushed = False
    return dataclasses.replace(result, returncode=1, status="failure", error=error)


def _phantom_diff_or_none(dispatch_id, base_ref, wt_path, project_root) -> Optional[str]:
    try:
        return _resolve_phantom_diff(dispatch_id, base_ref=base_ref, wt_path=wt_path, repo=project_root)
    except Exception:  # noqa: BLE001 — best-effort; None -> guard abstains, never false-rejects
        return None


def _isolated_worktree(plan, spec, *, base_ref, integrity, handover, state_dir, lane_fn, requirement):
    """The content check, then the dispatch worktree, or a governed refusal: ``(wt, root, refusal)``."""
    from dispatch_worktree_isolation import (  # noqa: PLC0415
        create_dispatch_worktree,
        resolve_consumer_project_root,
    )

    receiver = "claude-subprocess" if plan.lane == "claude_headless" else plan.provider.value
    if (refused := _refuse_content(spec, receiver, integrity, plan.dispatch_paths, plan.project_id, handover)) is not None:
        return None, None, refused
    try:
        _consumer_project_root = resolve_consumer_project_root()
        wt_path = create_dispatch_worktree(
            plan.dispatch_id, project_root=_consumer_project_root, base_ref=base_ref)
    except Exception as _wt_exc:
        _isolation_error = (
            f"{requirement} but worktree creation failed "
            f"for {plan.dispatch_id}: {_wt_exc} — aborting; no shared-checkout fallback"
        )
        logger.error(lane_fn + ": %s", _isolation_error)
        _fail_result = _AdapterResult(
            returncode=1,
            completion_text="",
            status="failure",
            error=_isolation_error, spawn_refused="worktree_creation_failed",
        )
        _fail_start = _fail_end = datetime.now(timezone.utc)
        report_path, receipt_path = _govern(
            spec, _fail_result, _fail_start, _fail_end, integrity=integrity,
            lifecycle_v3=getattr(handover, "is_v3", False))
        return None, None, _pre_spawn_failure(
            handover, state_dir, reason=REASON_PRE_SPAWN_ERROR, error=_isolation_error,
            report_path=report_path, receipt_path=receipt_path,
        )
    return wt_path, _consumer_project_root, None


def _worktree_with_inputs(plan, spec, **isolation):
    """The worktree plus the builder's ``.vnx/inputs/`` (ADR-100 A2), or a governed refusal."""
    from lane_inputs import LaneInputsRefused, bring_inputs  # noqa: PLC0415

    wt_path, root, refused = _isolated_worktree(plan, spec, **isolation)
    if refused is not None:
        return wt_path, root, refused
    try:
        # The base by NAME: the door's pinned sha can be neither fetched nor matched to a branch.
        bring_inputs(wt_path=wt_path, project_root=root, base_ref=plan.base_ref or "origin/main",
                     dispatch_id=plan.dispatch_id, project_id=plan.project_id,
                     data_dir=Path(spec.data_dir), state_dir=Path(isolation["state_dir"]))
    except LaneInputsRefused as exc:
        lane_exit = _LaneExit(isolation["handover"], state_dir=isolation["state_dir"], wt_path=wt_path,
                              dispatch_id=plan.dispatch_id, project_root=root, terminal_id=plan.target_id)
        lane_exit.reason = REASON_PRE_SPAWN_ERROR
        failed = _AdapterResult(returncode=1, completion_text="", status="failure",
                                error=str(exc), spawn_refused=exc.reason)
        now = datetime.now(timezone.utc)
        return None, None, lane_exit.govern(spec, failed, now, now, integrity=isolation["integrity"])
    return wt_path, root, None


def _work_then_govern(_exit, plan, enriched_spec, run_worker, *, lane_word, state_dir, wt_path,
                      project_root, base_ref, target_branch, target_remote_head, skip_pr,
                      integrity) -> EnvelopeResult:
    """The lane's work block: worker, phantom diff, push+PR, then GOVERN on every exit (OI-1743)."""
    _phantom_diff: Optional[str] = None
    _prior_result: "Optional[_AdapterResult]" = None  # worker output before any close-out stumble
    result: "Optional[_AdapterResult]" = None  # bound for the exit's end line, even if the block raises
    start = end = datetime.now(timezone.utc)
    remote_url = _capture_remote_url(project_root)  # must run before the worker: it shares this config
    try:
        commit_inputs = _capture_commit_inputs(plan, project_root, wt_path, state_dir)
        result = _prior_result = run_worker()
        end = datetime.now(timezone.utc)
        _collect_lane_report(plan.dispatch_id, wt_path, enriched_spec.data_dir, start)
        if (nested := find_nested_repository(wt_path)) is not None:  # before the lane's first git command (OI-3819)
            result = _refuse_nested(plan.dispatch_id, result, nested)
            return _exit.govern(enriched_spec, result, start, end, integrity=integrity, base_ref=base_ref)
        result = _commit_builder_work(plan, result, commit_inputs, wt_path, project_root)
        _phantom_diff = _phantom_diff_or_none(plan.dispatch_id, base_ref, wt_path, project_root)
        # Rij-7: enforce push+PR BEFORE the teardown removes the worktree (the only
        # handle to the local branch). Only when the worker itself reported success.
        # A finding-verifier publishes nothing: the lane takes its test file (ADR-126).
        result.pushed = False  # a skipped publication is no push; the publication step overwrites it
        if result.status == "success" or is_verifier(enriched_spec.role):
            result = (partial(take_reproduction, _exit) if is_verifier(enriched_spec.role) else _enforce_push_pr)(
                dispatch_id=plan.dispatch_id,
                branch=target_branch,
                wt_path=wt_path,
                repo_root=project_root,
                receipts_file=_receipts_file_for(state_dir),
                result=result,
                base_ref=base_ref,
                target_remote_head=target_remote_head,
                skip_pr=skip_pr,
                work_ref=plan.work_ref,
                provider=enriched_spec.provider, terminal=enriched_spec.terminal_id,
                data_dir=enriched_spec.data_dir,
                remote_url=remote_url, attempt_started_at=start,
            )
    except Exception as _work_exc:  # noqa: BLE001 — never let a close-out error skip GOVERN
        logger.exception(
            "envelope: " + lane_word + " work block raised dispatch=%s — building failure "
            "result so _govern still emits a report+receipt (OI-1743)",
            plan.dispatch_id,
        )
        # Preserve whatever the worker produced before the stumble (a real
        # success completion_text + tokens is still the worker's truth), but
        # mark the dispatch a failure so the governed receipt never reads as a
        # clean pass. If the worker never returned a result at all, build one.
        _collect_lane_report(plan.dispatch_id, wt_path, enriched_spec.data_dir, start)
        result = _AdapterResult(
            returncode=_prior_result.returncode if _prior_result is not None else 1,
            completion_text=_prior_result.completion_text if _prior_result is not None else "",
            status="failure",
            token_usage=_prior_result.token_usage if _prior_result is not None else {},
            error=(
                f"{lane_word} dispatch close-out raised: {_work_exc!r} — "
                f"worker status was "
                f"{_prior_result.status!r} before the failure (OI-1743)"
                if _prior_result is not None
                else f"{lane_word} dispatch raised before any worker result: {_work_exc!r} (OI-1743)"
            ),
            **{name: getattr(_prior_result, name, None) for name in (
                "session_id", "model", "model_resolved", "pushed")},
        )
        return _exit.govern(enriched_spec, result, start, end,
                            phantom_diff=_phantom_diff, integrity=integrity, base_ref=base_ref)
    else:
        return _exit.govern(enriched_spec, result, start, end,
                            phantom_diff=_phantom_diff, integrity=integrity, base_ref=base_ref)
    finally:
        # A BaseException (KeyboardInterrupt/SystemExit) skipped both exits above.
        _exit.close(result)
