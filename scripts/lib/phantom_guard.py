"""phantom_guard.py — reject a worker receipt that claims success but shows no evidence of work.

The fabrication this catches (live SEOcrawler escalation): a text-only worker (e.g. `kimi --print`)
emits a clean "GATE GREEN / done" receipt for a delivery task while changing NOTHING. The receipt
looks governed; the work is fictional.

Load-bearing signal = the WORKTREE diff, supplied EXPLICITLY by the caller. The receipt's own
provenance block is NOT trusted here: it is captured against the main repo (in_worktree=False), so
it reads empty even for a real worktree worker (the known Layer-3 gap in provenance_verification —
info-severity, diffs the wrong tree, never fires). The caller computes the diff of the actual
worktree / pushed branch and passes it in; T0's rule is "verify the pushed branch, not the report".

A FIX-FORWARD dispatch (one that targets an existing PR via ``pr_id`` and pushes its commit onto
that PR's branch instead of its own ``dispatch/<id>`` worktree branch) is the sharpest instance of
this rule: its own-worktree diff reads empty even though the commit really landed. The pure
decision function below does not special-case this — it is still "empty diff -> phantom" — the
caller resolves the pushed branch (``resolve_pr_head_branch`` + ``compute_branch_diff``) and
supplies THAT as ``worktree_diff`` when the own-worktree diff is empty (see
``dispatch_envelope._resolve_fix_forward_diff``).

token_usage is only CORROBORATING: providers that report it (codex/claude) spending >0 tokens proves
an LLM ran; kimi-cli never reports tokens, so its absence/0 is not evidence of a phantom. Reviewers
legitimately produce no diff, so REVIEW_ROLES are exempt.

A read-only review can also arrive WITHOUT a REVIEW_ROLES-matching ``role`` string — e.g. a dispatch
routed through ``task_class="research_structured"`` (the fabric's review/analysis bucket, see
dispatch_router.py ROLE_TO_TASK_CLASS) or one that carries an explicit ``read_only=True`` flag on the
dispatch spec. Both are exempt the same way a REVIEW_ROLES role is: a verdict with real tokens and an
empty diff is expected, not evidence of fabrication.

Decision rule (a delivery worker is a phantom when):
    read_only is not truthy
    AND role NOT in REVIEW_ROLES
    AND task_class NOT in REVIEW_TASK_CLASSES
    AND status claims completion (done/success)
    AND the worktree diff is empty
token_usage is corroborating DETAIL only — token>0 does NOT exempt (it means an LLM thought, not
that a deliverable was produced; a delivery task that changed nothing is a phantom even if tokens
were spent). Reviews are exempt; a legitimate no-op delivery uses VNX_OVERRIDE_PHANTOM_GUARD.
"""
from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from nested_repository import IGNORE_NESTED
_LOG = logging.getLogger(__name__)

# SSOT for review roles — kept in sync with the kimi-routing predicate (item C). A reviewer's
# job is a verdict, not a diff, so it is never a phantom for "no changes".
# "deliberation-panelist" (OI-811, the vnx panel's diverge/contrarian/verify/synthesis
# stage worker) belongs here for the same reason: it produces analysis/prose, not a code
# diff, so an empty worktree diff is expected, never evidence of fabrication.
# "review-gate" (dispatch-20260823-beta2-j): glm_gate.py/kimi_gate.py's own dispatcher
# role — a PR-diff verdict pass, not a delivery worker. Already exempt today via
# task_class="research_structured" (REVIEW_TASK_CLASSES below), but a role-based
# reviewer belongs in the role SSOT too so a future caller that checks role alone
# does not have to rediscover that.
# OI-1614: "research-analyst" is a CANONICAL, T0-dispatched role
# (.vnx/worker_permissions.yaml) with Edit/MultiEdit DENIED and file_write_scope
# limited to the unified-reports drop — structurally incapable of producing a
# worktree diff, the same permission shape as code-reviewer/plan-reviewer above.
# It was simply missing. Cross-checked the rest of worker_permissions.yaml's
# registered roles against this set while fixing it: quality-engineer,
# frontend-developer, system-architect, security-engineer are documented "Build
# role"s there (Edit/MultiEdit allowed, push-mandatory footer, expected to
# deliver a real diff) — adding them here would suppress a genuine phantom for
# those roles, so they stay out. dispatch_router.py's SKILL_TO_TASK_CLASS lists
# a few more names (data-analyst, t0-orchestrator, architect, performance-
# profiler) in its "research_structured" bucket, but none of those are in the
# canonical worker_permissions.yaml registry — that file's own comment says
# legacy/undispatched names are "NOT carried here: nobody dispatches them" — so
# there is no live role behind them to add. A dispatch that genuinely carries
# task_class="research_structured" for one of those names is still exempt via
# REVIEW_TASK_CLASSES below; this set only adds a second, role-string key for
# roles verified to exist and to be permission-locked out of writing.
REVIEW_ROLES = frozenset({
    "plan-reviewer", "code-reviewer", "security-reviewer", "reviewer",
    "deliberation-panelist", "review-gate", "research-analyst",
    "finding-verifier",  # ADR-126: the lane takes a test file, never a diff
})

# SSOT for review/analysis task_class values — a second key onto the same exemption for callers
# that route by task_class rather than a REVIEW_ROLES-matching role string. "research_structured"
# is the fabric's canonical bucket for reviewer/architect/planner/security-engineer/data-analyst
# work (dispatch_router.py ROLE_TO_TASK_CLASS); "02_code_review" is smart_router.py's cost-routing
# classifier bucket for review/audit/lint instructions. "review"/"analysis"/"code_review" are plain
# literal fallbacks for callers that tag task_class without going through either taxonomy. The
# hyphenated variants ("code-review"/"plan-review") were dropped: they are not emitted by any real
# dispatch path (only ever a docstring example), so they widened the exemption for nothing.
REVIEW_TASK_CLASSES = frozenset({
    "research_structured", "02_code_review", "code_review", "review", "analysis",
})

# Receipt status values that assert the work completed.
COMPLETION_STATUSES = frozenset({"done", "success", "complete", "completed"})


@dataclass(frozen=True)
class PhantomDecisionContext:
    """The decision-relevant fields the exemption logic reads — ``role``,
    ``task_class``, ``read_only``, ``status``, ``worktree_diff`` — bundled into ONE
    object so a lane cannot drop one by simply never writing its keyword (OI-1614).

    Before this contract, ``record_phantom_if_any`` accepted these as five
    independent keyword arguments with defaults. Each of the three call sites
    (envelope_govern, dispatch_govern, tmux_interactive_dispatch) picked its own
    subset — NONE of them passed ``task_class`` or ``read_only`` — and Python's
    defaults silently supplied ``None`` for whatever a caller forgot, which the
    decision function reads as "not exempt", not as "nobody asked". The pure
    decision logic in ``_phantom_guard_decision`` was, and is, correct; the bug
    was entirely upstream, in the signal never arriving.

    All five fields are REQUIRED, with no default. Constructing
    ``PhantomDecisionContext(role=x, task_class=y)`` and forgetting
    ``read_only``/``status``/``worktree_diff`` is a ``TypeError`` at the call
    site, not a silently-wrong verdict three call-stack frames away.

    A lane that genuinely has no source for a field (e.g. no caller currently
    computes ``read_only`` — see the three real construction sites) must still
    say so EXPLICITLY (``read_only=None``) rather than omitting the keyword.
    Explicit-``None`` and an omitted keyword read identically to the decision
    logic today (both mean "not exempt via this signal"), but only the former is
    visible to the call-site guard in
    ``tests/test_phantom_guard_context_contract.py`` — an AST scan can only see
    what a call site WROTE, not what a caller silently meant. That test fails
    the moment a call site's inline ``PhantomDecisionContext(...)`` construction
    drops one of these five keywords, whatever the reason.
    """
    role: Optional[str]
    task_class: Optional[str]
    read_only: Optional[bool]
    status: Optional[str]
    worktree_diff: Optional[str]
    # Why a report-only dispatch has no deliverable (report_only.phantom_signal); it voids read_only.
    missing_report: Optional[str]


@dataclass(frozen=True)
class PhantomVerdict:
    is_phantom: bool
    reason: str

    def __bool__(self) -> bool:  # truthy == phantom, for terse call sites
        return self.is_phantom


def _ok(reason: str) -> PhantomVerdict:
    return PhantomVerdict(is_phantom=False, reason=reason)


def _with_report(missing_report: Optional[str], verdict: PhantomVerdict) -> PhantomVerdict:
    """Name the missing report in the reason of a phantom verdict."""
    if not (verdict.is_phantom and missing_report):
        return verdict
    return PhantomVerdict(True, f"{verdict.reason} Report-only dispatch: {missing_report}.")


def phantom_guard(
    *,
    status: Optional[str],
    worktree_diff: Optional[str],
    token_usage: Optional[int] = None,
    role: Optional[str] = None,
    task_class: Optional[str] = None,
    read_only: Optional[bool] = None,
) -> PhantomVerdict:
    """Public guard entry — pure decision PLUS an observe-only counter.

    The guard-fired counter (guard_stats) records every evaluation so a guard
    that sits at 100% not-fired for weeks is visible instead of vanishing
    into logger.debug. The recording NEVER alters the verdict: it wraps the
    return value, it does not touch the decision. A counter failure is
    swallowed inside guard_stats and cannot break the guard.
    """
    verdict = _phantom_guard_decision(
        status=status,
        worktree_diff=worktree_diff,
        token_usage=token_usage,
        role=role,
        task_class=task_class,
        read_only=read_only,
    )
    try:
        import guard_stats  # noqa: PLC0415

        guard_stats.record_guard_evaluation(
            "phantom_guard",
            verdict.is_phantom,
            detail={"status": status, "role": role, "task_class": task_class},
        )
    except Exception as exc:  # noqa: BLE001 — observe-only: never break the guard on the counter
        _LOG.warning("phantom_guard: guard-fired counter failed (verdict unchanged): %s", exc)
    return verdict


def _phantom_guard_decision(
    *,
    status: Optional[str],
    worktree_diff: Optional[str],
    token_usage: Optional[int] = None,
    role: Optional[str] = None,
    task_class: Optional[str] = None,
    read_only: Optional[bool] = None,
) -> PhantomVerdict:
    """Pure decision. See module docstring for the rule. worktree_diff is the REAL diff of the
    worker's worktree/branch (caller-computed), NOT the receipt's main-repo provenance."""
    if read_only:
        return _ok("read_only=True — a verdict, not a diff, is expected")
    if role is not None and role.strip().lower() in REVIEW_ROLES:
        return _ok(f"review role {role!r} — a verdict, not a diff, is expected")
    if task_class is not None and task_class.strip().lower() in REVIEW_TASK_CLASSES:
        return _ok(f"review task_class {task_class!r} — a verdict, not a diff, is expected")
    if (status or "").strip().lower() not in COMPLETION_STATUSES:
        return _ok(f"status {status!r} is not a completion claim — nothing to falsify")
    if (worktree_diff or "").strip():
        return _ok("non-empty worktree diff — work is present")
    # Empty diff on a delivery completion claim = PHANTOM, REGARDLESS of token_usage. token>0
    # means an LLM thought/read, NOT that a deliverable was produced — a delivery task that
    # changed nothing is a phantom even if tokens were spent (the earlier token>0 short-circuit
    # made the guard inert on token-reporting lanes like claude — panel P0.2 finding). Reviews
    # are exempt above; a legitimate no-op delivery uses VNX_OVERRIDE_PHANTOM_GUARD.
    tok = "0/unmeasured" if not token_usage else str(token_usage)
    return PhantomVerdict(
        is_phantom=True,
        reason=(
            f"PHANTOM: status={status!r} claims completion but the worktree diff is EMPTY "
            f"(token_usage={tok}). A delivery worker reported success with no change — the receipt "
            f"is not backed by a deliverable."
        ),
    )


def compute_branch_diff(
    head_ref: str, *, base_ref: str = "origin/main", repo: Optional[Path] = None
) -> str:
    """Diff a pushed branch against its base — T0's 'verify the pushed branch' path.

    Returns the unified diff text ('' on no changes). Raises CalledProcessError on a bad ref.
    """
    cwd = str(repo) if repo else None
    merge_base = subprocess.run(
        ["git", "merge-base", base_ref, head_ref],
        cwd=cwd, capture_output=True, text=True, check=True,
    ).stdout.strip()
    return subprocess.run(
        ["git", "diff", f"{merge_base}..{head_ref}"],
        cwd=cwd, capture_output=True, text=True, check=True,
    ).stdout


def resolve_pr_head_branch(
    pr_id: str, *, repo: Optional[Path] = None, timeout: float = 10.0
) -> Optional[str]:
    """Resolve a PR number/id to its head branch name via ``gh pr view --json headRefName``.

    Best-effort: returns None on ANY failure (gh unavailable, bad pr_id, no network, PR not
    found, malformed JSON) — callers must treat None as 'unresolvable', NEVER as evidence of
    anything (a resolution failure must never manufacture or suppress a phantom verdict).
    """
    pr_id = (pr_id or "").strip()
    if not pr_id:
        return None
    cwd = str(repo) if repo else None
    try:
        proc = subprocess.run(
            ["gh", "pr", "view", pr_id, "--json", "headRefName"],
            cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False,
        )
        if proc.returncode != 0:
            return None
        import json  # noqa: PLC0415
        data = json.loads(proc.stdout)
        branch = data.get("headRefName")
        return branch.strip() if isinstance(branch, str) and branch.strip() else None
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def _normalize_branch_name(branch: str) -> str:
    """Strip common ref prefixes from a work_ref so it can be fetched as origin/<name>.

    ``work_ref`` may be declared as a bare branch name (``dispatch/20260815-foo``) or with a
    remote/refs prefix (``origin/dispatch/20260815-foo``). The fetch below always targets
    ``origin/<name>``, so a leading prefix must not double up.
    """
    name = (branch or "").strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name


def resolve_pushed_work_diff(
    *,
    work_ref: Optional[str] = None,
    pr_id: Optional[str] = None,
    parent_dispatch: Optional[str] = None,
    base_ref: str = "origin/main",
    repo: Optional[Path] = None,
) -> str:
    """Resolve the PUSHED branch diff for a dispatch that declared a work target (fix-forward).

    A fix-forward dispatch commits onto an EXISTING branch and pushes there, so its own
    worktree/branch diff reads empty even though real work landed (the OI-1137 false-reject).
    This resolves the branch where that work actually went — precedence: explicit ``work_ref``
    > ``pr_id`` (resolved via gh) > ``parent_dispatch``-derived ``dispatch/<parent>`` — and
    returns its diff against ``base_ref``. For a fix-forward, ``base_ref`` is the parent's
    branch tip (the point this dispatch branched from), so the diff isolates THIS dispatch's
    contribution rather than the parent's prior work.

    MONOTONIC — the guard-preservation property. This only ever returns a NON-EMPTY diff when
    pushed work actually exists; on any failure (no target declared, gh unresolvable, branch
    not pushed, bad ref) it returns '' so the caller keeps its own (empty) diff and the phantom
    decision is unchanged. It never downgrades a non-empty diff to empty, and a plain dispatch
    (no work_ref/pr_id/parent_dispatch) short-circuits to '' without touching gh/git. So the
    guard's core function — reject an evidence-free success receipt — is never weakened.
    """
    branch: Optional[str] = _normalize_branch_name(work_ref or "") or None
    if not branch:
        _pr = (pr_id or "").strip()
        if _pr:
            try:
                branch = resolve_pr_head_branch(_pr, repo=repo)
            except Exception as exc:  # noqa: BLE001 — fail-open, never manufacture evidence
                _LOG.warning("phantom_guard: pr_id resolution failed pr_id=%s: %s", _pr, exc)
                branch = None
    if not branch:
        _parent = (parent_dispatch or "").strip()
        if _parent:
            try:
                from dispatch_worktree_isolation import _sanitize_dispatch_id  # noqa: PLC0415
                branch = f"dispatch/{_sanitize_dispatch_id(_parent)}"
            except Exception as exc:  # noqa: BLE001 — fail-open
                _LOG.warning(
                    "phantom_guard: parent_dispatch branch derivation failed parent=%s: %s",
                    _parent, exc,
                )
                branch = None
    if not branch:
        return ""
    cwd = str(repo) if repo else None
    try:
        subprocess.run(
            ["git", "fetch", "origin", branch],
            cwd=cwd, capture_output=True, text=True, timeout=30, check=False,
        )
        return compute_branch_diff(f"origin/{branch}", base_ref=base_ref, repo=repo)
    except Exception as exc:  # noqa: BLE001 — best-effort; never raise, never false-reject
        _LOG.warning(
            "phantom_guard: pushed-work diff resolution failed branch=%s: %s", branch, exc,
        )
        return ""


def compute_worktree_diff(worktree_path: Path, *, base_ref: str = "origin/main") -> str:
    """Diff a worker's worktree (committed branch tip + uncommitted) against base_ref.

    Captures BOTH committed work and a still-dirty tree, so a worker that edited but did not commit
    is not misread as a phantom.
    """
    wt = str(worktree_path)
    merge_base = subprocess.run(
        ["git", "merge-base", base_ref, "HEAD"],
        cwd=wt, capture_output=True, text=True, check=True,
    ).stdout.strip()
    committed = subprocess.run(
        ["git", "diff", IGNORE_NESTED, merge_base],  # base..working-tree (includes tracked uncommitted)
        cwd=wt, capture_output=True, text=True, check=True,
    ).stdout
    # F5 (codex): `git diff` IGNORES untracked files — a worker that creates a NEW file without
    # staging it would be false-rejected as phantom. Fold the untracked list into the diff so any
    # new file counts as real work.
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=wt, capture_output=True, text=True, check=True,
    ).stdout
    if untracked.strip():
        committed += "\n[untracked files]\n" + untracked
    return committed


def guard_receipt(
    receipt: Mapping[str, Any],
    *,
    worktree_diff: Optional[str] = None,
    worktree_path: Optional[Path] = None,
    head_ref: Optional[str] = None,
    base_ref: str = "origin/main",
) -> PhantomVerdict:
    """Run the guard against a receipt dict. Supply the diff one of three ways (precedence):
    explicit ``worktree_diff`` > ``worktree_path`` (compute_worktree_diff) > ``head_ref``
    (compute_branch_diff). If none is given, the diff is treated as empty (caller asserted no
    out-of-band evidence) — the strictest reading.
    """
    if worktree_diff is None:
        if worktree_path is not None:
            worktree_diff = compute_worktree_diff(Path(worktree_path), base_ref=base_ref)
        elif head_ref is not None:
            worktree_diff = compute_branch_diff(head_ref, base_ref=base_ref)
        else:
            worktree_diff = ""
    return phantom_guard(
        status=receipt.get("status"),
        worktree_diff=worktree_diff,
        token_usage=_extract_token_usage(receipt),
        role=receipt.get("role") or receipt.get("agent"),
        task_class=receipt.get("task_class"),
        read_only=bool(receipt.get("read_only")),
    )


def guard_at_govern(
    *,
    dispatch_id: str,
    role: Optional[str] = None,
    status: Optional[str] = None,
    token_usage: Optional[int] = None,
    worktree_path: Optional[Path] = None,
    base_sha: Optional[str] = None,
    worktree_diff: Optional[str] = None,
    task_class: Optional[str] = None,
    read_only: Optional[bool] = None,
    work_ref: Optional[str] = None,
    pr_id: Optional[str] = None,
    parent_dispatch: Optional[str] = None,
    repo: Optional[Path] = None,
) -> PhantomVerdict:
    """Inline govern-time phantom check for BOTH lanes (claude tmux via dispatch_govern.govern,
    providers via dispatch_envelope._govern — the kimi/glm/deepseek fabrication vector).

    Resolves the WORKER's diff in this order and NEVER raises / NEVER false-rejects:
      0. ``worktree_diff`` if supplied — a PRE-CAPTURED diff. The provider lane MUST use this: its
         worktree + dispatch/<id> branch are torn down BEFORE govern runs (codex F1), so the diff
         has to be captured while the worktree still exists and passed in here.
      1. else ``worktree_path`` if it exists (the claude tmux lane carries a LIVE worktree on
         GovernSpec — not torn down until after govern),
      2. else the dispatch's own branch ``dispatch/<sanitized id>`` (still-present isolated branch),
      3. else ABSTAIN — return ok (an unresolvable/torn-down ref must never read as "empty diff").

    Fix-forward fallback (OI-1137): when the own diff above reads EMPTY (or the own ref is
    unresolvable) AND the dispatch declares a work target (``work_ref`` / ``pr_id`` /
    ``parent_dispatch``), the PUSHED branch diff is weighed in via ``resolve_pushed_work_diff``.
    This is strictly MONOTONIC — it only ever upgrades an empty diff to a non-empty one when real
    pushed work exists, never the reverse, so a plain evidence-free dispatch is still rejected.

    Honors ``VNX_OVERRIDE_PHANTOM_GUARD=1`` (operator escape for a legitimate no-op delivery). This
    function performs NO receipt I/O — the caller appends the corrective ``failed`` receipt on a
    phantom verdict (keeps phantom_guard free of the append_receipt dependency).
    """
    import os  # noqa: PLC0415

    if os.environ.get("VNX_OVERRIDE_PHANTOM_GUARD") == "1":
        return _ok("phantom-guard overridden (VNX_OVERRIDE_PHANTOM_GUARD=1)")
    base = (base_sha or "").strip() or "origin/main"
    if worktree_diff is not None:
        diff = worktree_diff
    else:
        try:
            if worktree_path is not None and Path(worktree_path).exists():
                diff = compute_worktree_diff(Path(worktree_path), base_ref=base)
            else:
                from dispatch_worktree_isolation import _sanitize_dispatch_id  # noqa: PLC0415
                branch = f"dispatch/{_sanitize_dispatch_id(dispatch_id)}"
                diff = compute_branch_diff(branch, base_ref=base)
        except Exception as exc:  # CalledProcessError / missing ref / reaped worktree
            # A declared work target is still resolvable from the PUSHED branch even when the own
            # worktree/branch is gone (the fix-forward shape) — try that before abstaining.
            diff = resolve_pushed_work_diff(
                work_ref=work_ref, pr_id=pr_id, parent_dispatch=parent_dispatch,
                base_ref=base, repo=repo,
            )
            if not (diff or "").strip():
                return _ok(f"phantom-guard ABSTAINED — worker diff unresolvable ({type(exc).__name__})")
    # Fix-forward fallback (monotonic: only upgrades an empty own diff, never a non-empty one).
    if not (diff or "").strip():
        diff = resolve_pushed_work_diff(
            work_ref=work_ref, pr_id=pr_id, parent_dispatch=parent_dispatch,
            base_ref=base, repo=repo,
        ) or diff
    return phantom_guard(
        status=status, worktree_diff=diff, token_usage=token_usage, role=role,
        task_class=task_class, read_only=read_only,
    )


def record_phantom_if_any(
    *,
    dispatch_id: str,
    context: PhantomDecisionContext,
    token_usage: Optional[int] = None,
    worktree_path: Optional[Path] = None,
    base_sha: Optional[str] = None,
    receipts_file: Optional[str] = None,
    state_dir: Optional[Path] = None,
    work_ref: Optional[str] = None,
    pr_id: Optional[str] = None,
    parent_dispatch: Optional[str] = None,
    repo: Optional[Path] = None,
    provider: Optional[str] = None,
    terminal: Optional[str] = None,
    terminal_id: Optional[str] = None,
) -> PhantomVerdict:
    """``guard_at_govern`` + on a phantom verdict, append a corrective ``failed`` completion receipt.

    OI-1614: ``role``/``status``/``task_class``/``read_only``/``worktree_diff`` — the
    decision-relevant signals — travel as ONE required ``context``
    (``PhantomDecisionContext``) instead of five independent optional keywords. See
    that dataclass's docstring for why: a caller that forgets one no longer produces a
    silently-wrong verdict, it produces a ``TypeError`` at the call site, and the
    call-site AST guard (``tests/test_phantom_guard_context_contract.py``) additionally
    fails the moment an inline construction of it drops a field. ``token_usage``
    is corroborating detail only (never decision-relevant — see the module docstring)
    and stays a plain keyword.

    ``provider``/``terminal`` (the corrective-receipt attribution fix): the dispatch's
    real provider and terminal, supplied by the calling lane that knows them. They are
    stamped onto the corrective receipt so the rejection is attributable (which provider
    fabricated a success). ``terminal_id`` is accepted as an alias for ``terminal``
    (the EnvelopeSpec/GovernSpec field name). A missing value falls back to the door's
    ``VNX_CURRENT_PROVIDER`` / ``VNX_CURRENT_TERMINAL`` env export; when no provider can
    be determined at all the field is left ABSENT (never the literal ``"unknown"``), the
    same discipline the model field already follows — enrichment must not manufacture a
    fake provider from a terminal it could not resolve.

    The corrective receipt uses ``event_type="subprocess_completion"`` (one of the watchers'
    ACTIONABLE_EVENTS — codex F3: a custom ``phantom_rejected`` event_type is invisible to the live
    trigger path) and carries ``phantom_rejected=True``, which ``dedup_completion_receipts`` honors
    as a Tier-0 override (codex F4: a same-second ``...Z`` timestamp tie would otherwise let the
    worker's ``done`` win). So the dispatch resolves FAILED while the worker's original ``done``
    receipt is PRESERVED (the contradiction is recorded, not overwritten — audit-honest, the ISAE
    lens). Never raises: a corrective-append failure is logged, not propagated.

    A phantom verdict also, best-effort, records a `blocks` fabric open-item on the
    dispatch's linked track (via gate_findings_bridge) when ``state_dir`` is supplied —
    the ppb #1039 gap: a blocking finding must surface on the track, not only the
    receipt. Degrades quietly on an unlinked dispatch; never fatal to the guard itself.
    """
    verdict = _with_report(context.missing_report, guard_at_govern(
        dispatch_id=dispatch_id, role=context.role, status=context.status,
        token_usage=token_usage,
        worktree_path=worktree_path, base_sha=base_sha, worktree_diff=context.worktree_diff,
        task_class=context.task_class, read_only=context.read_only and not context.missing_report,
        work_ref=work_ref, pr_id=pr_id, parent_dispatch=parent_dispatch, repo=repo,
    ))
    if verdict.is_phantom and state_dir:
        try:
            from gate_findings_bridge import record_gate_finding  # noqa: PLC0415
            record_gate_finding(
                state_dir, dispatch_id=dispatch_id, gate_name="phantom_guard",
                summary=verdict.reason,
            )
        except Exception as exc:  # noqa: BLE001 — never break the guard on a fabric-link failure
            _LOG.warning(
                "phantom_guard: gate_findings_bridge record failed dispatch=%s: %s",
                dispatch_id, exc,
            )
    if verdict.is_phantom and receipts_file:
        try:
            import os  # noqa: PLC0415
            import sys  # noqa: PLC0415
            from datetime import datetime, timezone  # noqa: PLC0415
            # F2 (codex): append_receipt lives in scripts/, not scripts/lib — under the single-entry
            # PYTHONPATH only scripts/lib is present, so the bare import fails and is swallowed. Put
            # scripts/ on the path first (mirrors dispatch_govern.ensure_receipt).
            _scripts = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if _scripts not in sys.path:
                sys.path.insert(0, _scripts)
            from append_receipt import append_receipt_payload  # noqa: PLC0415
            # Attribution fix: stamp the dispatch's REAL provider/terminal so a
            # rejection is attributable. Explicit slot first (the lane knows it),
            # then the door's env export. A provider that is absent or the
            # sentinel "unknown" is OMITTED, never written as a fake name (the
            # model field's existing discipline) — enrichment resolves a real
            # provider from the terminal when one is known.
            from providers.model_normalizer import is_unknown_provider  # noqa: PLC0415
            _provider = (provider or os.environ.get("VNX_CURRENT_PROVIDER") or "").strip()
            _terminal = (
                terminal or terminal_id or os.environ.get("VNX_CURRENT_TERMINAL") or ""
            ).strip()
            payload = {
                "event_type": "subprocess_completion",
                "receipt_kind": "dispatch",
                "dispatch_id": dispatch_id,
                "status": "failed",
                "phantom_rejected": True,
                "phantom_reason": verdict.reason,
                # OI-1415: the canonical failure_reason field (receipt_schema.py /
                # failure_classification.py, read generically by e.g.
                # dispatch_outcome_classifier._classify_receipts) — same text as
                # phantom_reason above. Lane-specific field is kept unchanged; this
                # is additive so a generic failure-reason reader sees the same
                # rejection a phantom_reason-aware reader already does.
                "failure_reason": verdict.reason,
                "source": "phantom_guard",
                "synthesized": False,
                # dispatch-20260802-model-ssot-en-ketenlink: carry the dispatch
                # model when the door exported it (best-effort; exempt source).
                "model": os.environ.get("VNX_CURRENT_MODEL") or None,
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if _provider and not is_unknown_provider(_provider):
                payload["provider"] = _provider
            if _terminal:
                payload["terminal"] = _terminal
            append_receipt_payload(
                payload,
                receipts_file=str(receipts_file),
                cache_window_seconds=0,
            )
            _LOG.warning("phantom_guard: REJECTED dispatch=%s — %s", dispatch_id, verdict.reason)
        except Exception as exc:  # noqa: BLE001 — never break govern on a corrective-append failure
            _LOG.warning("phantom_guard: corrective receipt append failed dispatch=%s: %s", dispatch_id, exc)
    return verdict


def record_guard_error(
    *,
    dispatch_id: str,
    receipts_file: Optional[str],
    error: object,
) -> None:
    """Best-effort audit signal that the phantom-guard itself errored (fail-open backstop, G4).

    The guard is the single completion chokepoint; if it raises, detection fails open. This
    appends a non-actionable ``phantom_guard_error`` receipt so the failure is recoverable from
    the ledger, not just a scrolled log line. Never raises.
    """
    _LOG.error("phantom_guard: GUARD ERROR dispatch=%s — %s", dispatch_id, error)
    if not receipts_file:
        return
    try:
        import os  # noqa: PLC0415
        import sys  # noqa: PLC0415
        from datetime import datetime, timezone  # noqa: PLC0415
        _scripts = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _scripts not in sys.path:
            sys.path.insert(0, _scripts)
        from append_receipt import append_receipt_payload  # noqa: PLC0415
        error_text = str(error).strip()
        # OI-1415: no lane-specific reason field exists for a guard crash (there is no
        # PhantomVerdict to carry one) — `guard_error` above can itself be blank for an
        # exception with no message, so the canonical field is built to always name the
        # guard and the failure mode, never an empty string or a bare placeholder.
        failure_reason = (
            f"phantom_guard: the guard itself raised {type(error).__name__} before it "
            f"could evaluate dispatch {dispatch_id!r}"
            + (f" — {error_text}" if error_text else " (no error message)")
        )
        append_receipt_payload(
            {
                "event_type": "phantom_guard_error",
                "receipt_kind": "dispatch",
                "dispatch_id": dispatch_id,
                "status": "guard_error",
                "guard_error": str(error),
                "failure_reason": failure_reason,
                "source": "phantom_guard",
                "synthesized": False,
                "model": os.environ.get("VNX_CURRENT_MODEL") or None,
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            receipts_file=str(receipts_file),
            cache_window_seconds=0,
        )
    except Exception as exc:  # noqa: BLE001 — never break the caller on an audit-append failure
        _LOG.error("phantom_guard: guard-error signal append failed dispatch=%s: %s", dispatch_id, exc)


def _extract_token_usage(receipt: Mapping[str, Any]) -> Optional[int]:
    """Best-effort total token count from a receipt; None when unmeasured (e.g. kimi-cli)."""
    tu = receipt.get("token_usage")
    if isinstance(tu, Mapping):
        total = sum(int(tu.get(k, 0) or 0) for k in ("input", "output", "total"))
        return total or None
    if isinstance(tu, (int, float)):
        return int(tu) or None
    return None


def main(argv: Optional[list] = None) -> int:
    import argparse
    import json
    import sys

    p = argparse.ArgumentParser(description="VNX phantom-guard: reject evidence-free GATE-GREEN receipts")
    p.add_argument("--receipt-json", help="Receipt as a JSON string (or use --status/--role).")
    p.add_argument("--status", help="Receipt status (when not passing --receipt-json).")
    p.add_argument("--role", default=None)
    p.add_argument("--task-class", default=None)
    p.add_argument("--read-only", action="store_true")
    p.add_argument("--token-usage", type=int, default=None)
    src = p.add_mutually_exclusive_group()
    src.add_argument("--worktree", help="Path to the worker's worktree (diff it vs --base).")
    src.add_argument("--branch", help="Pushed branch ref to diff vs --base.")
    p.add_argument("--base", default="origin/main")
    args = p.parse_args(argv)

    if args.receipt_json:
        receipt = json.loads(args.receipt_json)
        verdict = guard_receipt(
            receipt,
            worktree_path=Path(args.worktree) if args.worktree else None,
            head_ref=args.branch,
            base_ref=args.base,
        )
    else:
        diff = ""
        if args.worktree:
            diff = compute_worktree_diff(Path(args.worktree), base_ref=args.base)
        elif args.branch:
            diff = compute_branch_diff(args.branch, base_ref=args.base)
        verdict = phantom_guard(
            status=args.status, worktree_diff=diff,
            token_usage=args.token_usage, role=args.role,
            task_class=args.task_class, read_only=args.read_only,
        )

    print(verdict.reason, file=sys.stderr)
    print(json.dumps({"is_phantom": verdict.is_phantom, "reason": verdict.reason}))
    return 1 if verdict.is_phantom else 0


if __name__ == "__main__":
    raise SystemExit(main())
