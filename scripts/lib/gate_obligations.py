#!/usr/bin/env python3
"""gate_obligations.py — review-gate obligations: the durable link between a
``gate=<name>`` declaration in a dispatch spec and actual review-gate evidence.

OI-876 / OI-881 (2026-07-31): the dispatch spec carried ``gate=codex_gate`` all
the way into the staged bundle, but after ``dispatch_cli.load_spec`` read the
field nothing consumed it — nine dispatches and ten merged PRs produced zero
request records and zero result records while every one of them declared a
gate. A dispatch whose declared gate never ran was indistinguishable from one
whose gate did run.

This module is the registry half of the fix:

  1. The dispatch door (``dispatch_cli.run_dispatch``) calls
     :func:`register_obligation` for every accepted dispatch whose spec
     declares a gate. One obligation record per dispatch, written to
     ``<state_dir>/review_gates/obligations/<dispatch_id>.json``.
  2. ``scripts/gate_obligation_runner.py`` fulfils pending obligations: it
     resolves the dispatch's PR and invokes ``review_gate_manager`` so the
     request record AND the result record actually land — or, when the gate
     cannot run, records a loud ``not_executable``/``failed`` outcome via
     ``gate_recorder`` (which also writes both records). Silence is no longer
     a possible end state.
  3. ``producer_freshness.scan_gate_obligations`` groups obligations per gate
     key and flags a key whose oldest pending declaration exceeds cadence —
     declaration without evidence becomes a finding, per sleutel, never per
     directory.

OI-1388 (2026-08-23): an obligation can also become permanently un-gateable —
its PR merged or closed, or its dispatch died before ever opening one — and
nothing closed the record. It sat ``pending`` forever, indistinguishable from
a dispatch that is still running. :data:`STATUS_RETIRED` books that honestly
(never ``fulfilled``): ``scripts/gate_obligation_runner.py`` closes it going
forward when a dispatch dies without a PR, and the one-time
``scripts/gate_obligation_retire_backlog.py`` books the existing backlog.

Design notes:
  - Best-effort at the door: :func:`register_obligation` never raises; the
    door must never be blocked by bookkeeping (same contract as
    ``_persist_dispatch_row``).
  - Idempotent: re-registering an existing obligation (retry / fix-forward
    with the same dispatch_id) leaves the existing record untouched — a
    fulfilled obligation is never reset to pending.
  - Atomic writes: tmp-file + ``os.replace`` (lint pattern B).
  - No central-DB write path: plain JSON files under the state dir, keeping
    ADR-007 out of scope exactly like the review_gates requests/results
    directories themselves.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

logger = logging.getLogger(__name__)

OBLIGATIONS_SUBDIR = Path("review_gates") / "obligations"

STATUS_PENDING = "pending"
STATUS_FULFILLED = "fulfilled"
STATUS_NOT_EXECUTABLE = "not_executable"
STATUS_FAILED = "failed"
# "unresolvable" is NOT terminal: the runner keeps retrying resolution while
# the environment may be fixed. It is distinct from "pending" (a genuine wait
# for a not-yet-opened PR) so a misconfigured obligation never reads as "not
# yet" forever (OI-1253 fix-forward).
STATUS_UNRESOLVABLE = "unresolvable"
# OI-1388: an obligation whose PR/branch reality means NOTHING can ever gate
# it any more — the PR merged/closed ungated, or the dispatch died without
# ever producing one. Deliberately NOT "fulfilled": fulfilled means "a gate
# actually reviewed this"; retired means "the window to review it is closed
# and nothing did". Every consumer that counts "reviewed" work must key off
# STATUS_FULFILLED specifically, never off TERMINAL_STATUSES membership, or a
# retired obligation would silently inflate that count.
STATUS_RETIRED = "retired"

TERMINAL_STATUSES = frozenset(
    {STATUS_FULFILLED, STATUS_NOT_EXECUTABLE, STATUS_FAILED, STATUS_RETIRED}
)

# The four distinct retirement reasons (OI-1388). The distinction is the
# information this status exists to preserve — collapsing them into one
# generic "retired" reason would throw away exactly what an audit needs.
#
# REASON_NO_PR_BRANCH_EXISTS is part of the vocabulary but is deliberately
# NEVER emitted by this fleet's automation (scripts/gate_obligation_runner.py,
# scripts/gate_obligation_retire_backlog.py): "the dispatch never produced a
# PR, but its branch is still on origin" cannot be told apart from "the
# dispatch is still running" without an age threshold, and OI-1388 forbids
# using age as the discriminator. It stays defined for a human operator who
# has out-of-band evidence the dispatch is dead (e.g. its tmux session is
# gone) to book the same honest end-state by hand.
REASON_PR_MERGED = "pr_merged"
REASON_PR_CLOSED = "pr_closed"
REASON_NO_PR_BRANCH_GONE = "no_pr_branch_gone"
REASON_NO_PR_BRANCH_EXISTS = "no_pr_branch_exists"
# OI-1532 (2026-08-30): a live dispatch holds an occupancy lock on an open file
# description, and the kernel releases it the instant the holder exits
# (scripts/lib/dispatch_worktree_isolation.py:502-520). The runner asks that
# lock to split branch_exists=False ("gone" | "never pushed yet") into three
# answers: gone AND dead, gone but still running, or gone and liveness
# unmeasurable. These three reasons book exactly those branches — never the
# silent default the old two-way ``False`` collapsed them into.
REASON_NO_PR_BRANCH_GONE_LIVE = "no_pr_branch_gone_live"
REASON_NO_PR_BRANCH_GONE_UNMEASURED = "no_pr_branch_gone_unmeasured"
# OI-1532 follow-up (2026-09-30): the SAME occupancy-lock answer, but for an
# obligation whose PR is ALREADY RESOLVED and still OPEN. A fix-forward
# dispatch is registered against an existing PR, so its obligation resolves to
# that PR immediately; the PR head is the PREVIOUS round's code until the
# dispatch pushes. When the dispatch's occupancy lock is positively held, the
# runner must not gate that stale head (nor book any verdict about it) — it
# stays pending under this reason, distinct from REASON_NO_PR_BRANCH_GONE_LIVE
# (which is only emitted when the head BRANCH is gone). Unmeasured liveness
# keeps today's behaviour: the gate may run.
REASON_DISPATCH_STILL_RUNNING = "dispatch_still_running"

# OI-3660: the dispatch ended as a finished build, its branch is gone, it never
# had a PR and no usable verdict exists. The obligation stays PENDING: the work
# was never reviewed. Writer and reader: scripts/gate_obligation_runner.py.
REASON_BUILD_ENDED_WITHOUT_REVIEW = "build_ended_without_review"

# D2e takeover bookings (writer: scripts/gate_obligation_runner.py, the
# ``_find_takeover_successor_evidence`` branch): the declared gate never
# rendered a verdict of its own, but the review-gate takeover chain already
# substituted a successor whose record carries a complete-evidence verdict.
# The obligation then closes fulfilled/failed with ``result_path`` (and
# ``evidence_result_path``) pointing at the SUCCESSOR's result record.
# OI-1719 makes the merge door read exactly this booking; the constants live
# here so writer and readers can never drift on the literal string.
REASON_FULFILLED_BY_TAKEOVER = "fulfilled_by_takeover_evidence"
REASON_FAILED_BY_TAKEOVER = "failed_by_takeover_evidence"

# OI-1943: the gate the obligation names ran and rejected the PR (a record with
# status ``completed`` plus blocking findings). Written by the runner's
# post-execution booking when no required_failure reason applies.
REASON_FAILED_BY_GATE_VERDICT = "failed_by_gate_verdict"

# OI-1721 (2026-09-12): a gate that could not run because it was PARKED
# (provider binary missing / config flag disabled — the runner's
# ``_TEMPORARY_NOT_EXECUTABLE_REASONS`` set) stays pending under a bounded
# retry term, then escalates to the loud terminal ``not_executable`` with
# reason "<parked-reason>_timeout". The runner composes that string (writer:
# scripts/gate_obligation_runner.py, the temporary-refusal escalation branch)
# and scripts/gate_obligation_reopen_stale_evidence.py reads it back to decide
# whether a terminal not_executable obligation was terminally parked. Both
# constants live here so writer and readers can never drift on the literal
# string — the same discipline as REASON_FULFILLED_BY_TAKEOVER above. The
# timeout form is DERIVED from the base, so a rename of the base cannot
# silently strand the reader.
REASON_GATE_PARKED = "gate_parked"
REASON_GATE_PARKED_TIMEOUT = f"{REASON_GATE_PARKED}_timeout"

# R10 (2026-10-22): an obligation whose gate ran twice on one PR head without
# a verdict the runner can book (``gate_execution_degenerate``, a timeout, a
# stall, a partial review) stays PENDING under this reason: the merge door
# still sees no review, and the runner does not run the gate again on that
# head. Writer: scripts/gate_obligation_runner.py (the count lives on the
# record as ``head_runs``, see scripts/lib/gate_run_guard.py); reader:
# scripts/lib/open_outcomes.py, which lists it for the T0. A new head resets
# the count; an operator rerun needs ``--force-rerun --reason``.
REASON_DEGENERATE_RETRY_CAP = "degenerate_retry_cap"

# The same cap, reached by a run that said blocked or fail with no finding
# (reason ``verdict_without_findings``, ADR-080 besluit 3). Writer:
# scripts/lib/gate_run_guard.py; reader: ``_walk_takeover_chain`` in
# scripts/lib/gate_request_handler.py, which passes the gate over for this head.
REASON_VERDICT_WITHOUT_FINDINGS_RETRY_CAP = "verdict_without_findings_retry_cap"

# Every reader of the gate's seat was passed over on this head: pending, no attempt, no end.
# Writer: scripts/gate_obligation_runner.py; text: no_reader_left.py; reader: open_outcomes.py.
REASON_NO_READER_LEFT = "no_reader_left"

# Distinct sentinel gate key for explicit no-gate records (dispatch
# 20260816-gate-never-skippable). Deliberately NOT a member of the Gate enum: a
# no-gate dispatch is not declaring any gate, but the freshness scanner needs a
# stable key to group/count these records under. Using "" here would fall
# through to the per-dispatch filename in scan_gate_obligations and create a
# new key per dispatch instead of one countable bucket.
NO_GATE_KEY = "__no_gate__"

# Whole-string match: bare digits, or the PR-<digits> family. Contract slugs
# like "pr-4d" must NOT resolve to PR 4 — they are not GitHub PRs.
_PR_NUMBER_RE = re.compile(r"^(?:#|PR[- ]?#?)?(\d+)$", re.IGNORECASE)

# ADR-124 decision 2: local change ``L-1`` is 900000001. The row ends before a tenth digit: one width for all.
LOCAL_BASE, LOCAL_MAX = 900_000_000, 999_999_999
_LOCAL_RE = re.compile(r"L-([1-9][0-9]{0,7})", re.IGNORECASE)


def obligations_dir(state_dir: Path) -> Path:
    return Path(state_dir) / OBLIGATIONS_SUBDIR


def obligation_path(state_dir: Path, dispatch_id: str) -> Path:
    return obligations_dir(state_dir) / f"{dispatch_id}.json"


def pr_number_from_pr_id(pr_id: Optional[str]) -> Optional[int]:
    """Extract an integer PR number from a pr_id string.

    Accepts the shapes the fabric actually uses: ``"879"``, ``"PR-879"``,
    ``"pr879"``, ``"#879"``. Returns None when no digits are present (e.g.
    contract slugs like ``pr-4d`` — those are not GitHub PRs).
    ``"L-12"`` is the local change 900000012; a PR above ``LOCAL_BASE`` is None.
    """
    if not pr_id:
        return None
    if local := _LOCAL_RE.fullmatch(str(pr_id).strip()):
        return LOCAL_BASE + int(local.group(1))
    match = _PR_NUMBER_RE.match(str(pr_id).strip())
    if match is None:
        return None
    try:
        number = int(match.group(1))
    except ValueError:
        return None
    return number if number <= LOCAL_BASE else None


def change_label(number: int) -> str:
    """``L-12`` for 900000012; ValueError for a number that is no local change."""
    if type(number) is not int or not LOCAL_BASE < number <= LOCAL_MAX:
        raise ValueError("not the number of a local change")
    return f"L-{number - LOCAL_BASE}"


def normalise_pr_id(pr_id: str) -> str:
    """Normalise an internal PR id for obligation matching.

    "PR-879", "pr879" and "879" all normalise to "879"; "PR-HYG-1" to "HYG-1".
    "L-12" becomes its number, "900000012".
    The door stores the raw spec pr_id on the obligation; every consumer joins
    that against the GitHub PR number, which may differ in case, hyphen and the
    "PR" prefix.

    Promoted here from ``pr_merge._norm_pr_id`` so the merge gate and the
    readiness report answer "which gate does this PR owe" from ONE
    implementation — a second copy is exactly how the two would start
    disagreeing about a PR's obligations.
    """
    s = (pr_id or "").strip().upper()
    if _LOCAL_RE.fullmatch(s):
        return str(pr_number_from_pr_id(s))
    if s.startswith("PR-"):
        return s[3:]
    if len(s) > 2 and s.startswith("PR") and s[2].isdigit():
        return s[2:]
    return s


def obligation_matches_pr(record: Dict[str, Any], pr_ref: Any) -> bool:
    """The PR join every obligation reader answers with — ONE implementation.

    Joins on the GitHub PR number the runner stamps on the obligation, falling
    back to the normalised spec ``pr_id`` for records the runner never touched.
    Promoted out of :func:`declared_gates_for_pr` (OI-1719) so the merge door's
    obligation-evidence route (``closure_verifier``) decides "does this
    obligation belong to this PR" from the SAME code as the readiness report —
    a second copy is exactly how the two would start disagreeing.
    """
    num = str(pr_ref)
    num_forms = {normalise_pr_id(num), normalise_pr_id(f"PR-{num}")}
    rec_num = record.get("pr_number")
    if rec_num is not None and str(rec_num) == num:
        return True
    return normalise_pr_id(str(record.get("pr_id") or "")) in num_forms


def declared_gates_for_pr(state_dir: Path, pr_number: int) -> list:
    """Every review gate declared for ``pr_number``, oldest obligation first.

    The join itself lives in :func:`obligation_matches_pr`. The
    ``__no_gate__`` sentinel and blank gates are excluded: they declare an
    explicit absence, not an obligation.

    Raises ValueError (via :func:`iter_obligations`) when an obligation file is
    unreadable. That is deliberate — an obligation nobody can read is the
    silent-evidence failure this whole mechanism exists to expose, so a caller
    reports it rather than reading it as "this PR owes nothing".
    """
    gates = []
    for _path, record in iter_obligations(state_dir):
        if not obligation_matches_pr(record, pr_number):
            continue
        gate = (record.get("gate") or "").strip()
        if gate and gate != NO_GATE_KEY:
            gates.append(gate)
    return gates


def _utc_now_iso() -> str:
    # Stdlib-only on purpose: this module is imported by the dispatch door,
    # which must never fail on a transitive scripts/-side import chain.
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2))
            fh.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            logger.debug("gate_obligations: tmp cleanup failed for %s", tmp_name)
        raise


class ObligationPrConflict(ValueError):
    """A second, different PR was registered for a dispatch (OI-1563).

    Operator decision 2026-11-14: one dispatch is one PR. A follow-up round on
    the same PR keeps its own dispatch id (``<id>-r2``); a split into a second
    PR takes a new dispatch id (``<id>-c``).
    """


def _pr_identity(pr_number: Any, pr_id: Any) -> Tuple[Optional[int], Optional[str]]:
    """``(number, label)`` a registration names; either side None when absent."""
    number = pr_number if type(pr_number) is int and pr_number > 0 else None  # bool is no PR
    if number is None:
        number = pr_number_from_pr_id(pr_id if isinstance(pr_id, str) else None)
    label = normalise_pr_id(pr_id) if isinstance(pr_id, str) else ""
    return number, (label or None)


def _refuse_second_pr(
    path: Path, dispatch_id: str, pr_number: Optional[int], pr_id: Optional[str],
) -> None:
    """Raise :class:`ObligationPrConflict` when ``path`` names another PR.

    Only positive evidence on BOTH sides decides a conflict: a retry that
    names no PR stays idempotent. An existing record nobody can read cannot
    prove it is the same PR, so a registration that names one is refused
    (ValueError) rather than silently accepted.
    """
    new_number, new_label = _pr_identity(pr_number, pr_id)
    if new_number is None and new_label is None:
        return
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        old_number, old_label = _pr_identity(existing.get("pr_number"), existing.get("pr_id"))
    except (OSError, ValueError, AttributeError) as exc:  # AttributeError: not a JSON object
        raise ValueError(
            f"obligation for dispatch={dispatch_id} is unreadable ({exc}); cannot "
            f"prove PR {new_number or new_label} is the PR it was registered for"
        ) from exc
    # Numbers decide when both sides have one ("#101" and "PR-101" are one PR);
    # labels (PR-HYG-1) decide only when a number is missing on either side.
    if old_number is not None and new_number is not None:
        differs = old_number != new_number
    else:
        differs = old_label is not None and new_label is not None and old_label != new_label
    if differs:
        raise ObligationPrConflict(
            f"dispatch={dispatch_id} already has an obligation on PR "
            f"{old_number or old_label}; refusing PR {new_number or new_label}: one "
            f"dispatch is one PR. A follow-up round on the same PR is <id>-r2; a "
            f"split into a second PR takes a new dispatch id (e.g. {dispatch_id}-c)"
        )


def register_obligation(
    state_dir: Path,
    *,
    dispatch_id: str,
    gate: str,
    project_id: str = "",
    pr_number: Optional[int] = None,
    pr_id: Optional[str] = None,
    branch: Optional[str] = None,
    gate_requirement_resolution: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """Register the review-gate obligation for a door-accepted dispatch.

    Returns the obligation path, or None when the registration was skipped
    (empty gate/dispatch_id, or an OS error on the write — logged, not raised).

    Idempotent: an existing obligation for the same dispatch_id and the same
    PR is left untouched, so a retry never resets a fulfilled obligation to
    pending. Raises :class:`ObligationPrConflict` (OI-1563) when the existing
    obligation names a DIFFERENT PR — one dispatch is one PR — and ValueError
    when the existing record is unreadable while this call names a PR. The
    door turns either into a blocking verdict.

    ``pr_id`` (the internal PR-N/PR-LABEL) is the stable join key the merge
    gate uses to find a PR's declared gate: ``pr_number`` is only derivable
    for numeric pr_ids, so alphanumeric labels (PR-HYG-1) would otherwise be
    unfindable at merge time.

    ``gate_requirement_resolution`` (OI-1462): a snapshot of what THIS
    process — the eiser — resolved for the gate-requirement config flags at
    registration time. The fulfiller process runs later, in a different
    environment, and may resolve the same flags differently;
    :func:`check_gate_requirement_mismatch` compares the two. Shape (when
    the caller attempted a capture):
    ``{"status": "captured", "flags": {"VNX_CI_GATE_REQUIRED": True}, "error": None}``
    on success, or ``{"status": "failed", "flags": None, "error": "<reason>"}``
    when the capture itself raised. THREE distinct states, never collapsed
    to two (OI-1462 residu — a Codex-gate finding on this very obligation
    mechanism): ``None`` (the default) means the caller never attempted a
    capture at all — UNKNOWN, never "no requirement"; ``status="failed"``
    means it tried and the read itself broke — a FAULT, distinguishable from
    both "unknown" and "captured false"; ``status="captured"`` means the
    snapshot is trustworthy. Collapsing "failed" into ``None`` (as an earlier
    version of this fix did) makes a broken flag-read at the eiser
    indistinguishable from "nobody ever asked" — and blinds
    :func:`check_gate_requirement_mismatch` to precisely the OI-1462 failure
    mode: the read that breaks.
    """
    gate = (gate or "").strip()
    dispatch_id = (dispatch_id or "").strip()
    if not gate or not dispatch_id:
        return None
    path = obligation_path(state_dir, dispatch_id)
    if path.exists():
        _refuse_second_pr(path, dispatch_id, pr_number, pr_id)
        return path
    try:
        record: Dict[str, Any] = {
            "schema_version": 1,
            "kind": "review_gate_obligation",
            "dispatch_id": dispatch_id,
            "gate": gate,
            "project_id": project_id or "",
            "declared_at": _utc_now_iso(),
            "pr_number": pr_number,
            "pr_id": pr_id,
            "branch": branch,
            "status": STATUS_PENDING,
            "attempts": 0,
            "last_attempt_at": None,
            "resolved_at": None,
            "request_path": None,
            "result_path": None,
            "reason": None,
            "reason_detail": None,
            "gate_requirement_resolution": gate_requirement_resolution,
        }
        _atomic_write_json(path, record)
        return path
    except OSError as exc:
        logger.warning(
            "gate_obligations: registration failed for dispatch=%s gate=%s (non-fatal): %s",
            dispatch_id, gate, exc,
        )
        return None


def check_gate_requirement_mismatch(
    record: Dict[str, Any], *, flag: str, reader_value: bool,
) -> Optional[Dict[str, Any]]:
    """Compare a fulfiller's own resolution of ``flag`` against the value the
    obligation's writer stamped at registration time (OI-1462: the eiser and
    the vervuller run in different processes / environments and can resolve
    the SAME config flag through ``config_runtime.get_bool`` differently).

    Three input states, THREE different answers — never collapsed to two:

      1. No resolution was ever captured (``gate_requirement_resolution`` is
         absent/not a dict, or its ``status`` field is missing/unrecognised):
         returns None. UNKNOWN, never "no requirement" — this never
         manufactures a mismatch (or a match) out of missing data.
      2. The writer's OWN capture attempt failed (``status == "failed"``):
         returns a ``"kind": "writer_capture_failed"`` finding. This is
         DISTINCT from case 1 — the writer tried and its own flag-read broke,
         which is exactly the OI-1462 failure mode this function exists to
         surface, not silence. No value comparison is possible (there is
         nothing trustworthy to compare against), but the finding itself is
         not nothing: it says the obligation's requirement was never
         reliably established.
      3. The writer captured a real value (``status == "captured"``) and it
         either matches the reader's (returns None — genuine agreement) or
         diverges (returns a ``"kind": "value_mismatch"`` finding with both
         values).

    Returns a dict — never a bare bool — so the caller has concrete detail to
    log and persist instead of a silent skip, for either finding kind.
    """
    resolution = record.get("gate_requirement_resolution")
    if not isinstance(resolution, dict):
        return None
    status = resolution.get("status")
    if status == "failed":
        return {
            "flag": flag,
            "kind": "writer_capture_failed",
            "writer_error": resolution.get("error"),
            "detected_at": _utc_now_iso(),
        }
    if status != "captured":
        return None
    flags = resolution.get("flags")
    if not isinstance(flags, dict) or flag not in flags:
        return None
    writer_value = bool(flags[flag])
    reader_value = bool(reader_value)
    if writer_value == reader_value:
        return None
    return {
        "flag": flag,
        "kind": "value_mismatch",
        "writer_value": writer_value,
        "reader_value": reader_value,
        "detected_at": _utc_now_iso(),
    }


def register_no_gate_obligation(
    state_dir: Path,
    *,
    dispatch_id: str,
    project_id: str = "",
    pr_number: Optional[int] = None,
    pr_id: Optional[str] = None,
    branch: Optional[str] = None,
    reason: str = "no_gate_declared",
    reason_detail: str = "",
) -> Optional[Path]:
    """Record an explicit no-gate decision for a door-accepted dispatch.

    The inverse of :func:`register_obligation`: a read-only dispatch
    legitimately runs without a review gate, but "no gate" must still be an
    explicit, countable record rather than a silent absence. This writes a
    terminal no-gate obligation (status ``not_executable``, resolved at write
    time) under the ``NO_GATE_KEY`` sentinel, so the producer-freshness
    scanner groups every no-gate dispatch under one countable key instead of a
    new key per dispatch.

    Idempotent like :func:`register_obligation`, and refuses a second PR the
    same way (:class:`ObligationPrConflict`).
    """
    dispatch_id = (dispatch_id or "").strip()
    if not dispatch_id:
        return None
    path = obligation_path(state_dir, dispatch_id)
    if path.exists():
        _refuse_second_pr(path, dispatch_id, pr_number, pr_id)
        return path
    try:
        now = _utc_now_iso()
        record: Dict[str, Any] = {
            "schema_version": 1,
            "kind": "review_gate_obligation",
            "dispatch_id": dispatch_id,
            "gate": NO_GATE_KEY,
            "project_id": project_id or "",
            "declared_at": now,
            "pr_number": pr_number,
            "pr_id": pr_id,
            "branch": branch,
            "status": STATUS_NOT_EXECUTABLE,
            "attempts": 0,
            "last_attempt_at": None,
            "resolved_at": now,
            "request_path": None,
            "result_path": None,
            "reason": reason,
            "reason_detail": reason_detail,
            "no_gate": True,
        }
        _atomic_write_json(path, record)
        return path
    except OSError as exc:
        logger.warning(
            "gate_obligations: no-gate registration failed for dispatch=%s (non-fatal): %s",
            dispatch_id, exc,
        )
        return None


def iter_obligations(state_dir: Path) -> Iterator[Tuple[Path, Dict[str, Any]]]:
    """Yield (path, record) for every obligation under ``state_dir``."""
    yield from iter_obligations_in(obligations_dir(state_dir))


def iter_obligations_in(root: Path) -> Iterator[Tuple[Path, Dict[str, Any]]]:
    """Yield (path, record) for every readable obligation in ``root``, sorted by name.

    The same read discipline as :func:`iter_obligations`, rooted at the
    obligations directory itself, for callers that hold a neighbouring path
    rather than the state dir (OI-1719: the merge door derives
    ``results_dir.parent / "obligations"`` — the same derivation
    ``closure_verifier._find_gate_request_payload`` already uses for
    ``requests``).

    Unreadable files raise ValueError — an obligation that cannot be read is
    exactly the class of silent-evidence failure this mechanism exists to
    expose, so callers (the freshness scanner) surface it as a finding
    instead of skipping it.
    """
    root = Path(root)
    if not root.is_dir():
        return
    for entry in sorted(root.glob("*.json")):
        if not entry.is_file():
            continue
        try:
            record = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"unreadable gate obligation {entry.name}: {exc}") from exc
        if not isinstance(record, dict):
            raise ValueError(f"gate obligation {entry.name} is not a JSON object")
        yield entry, record


def update_obligation(path: Path, **fields: Any) -> Dict[str, Any]:
    """Atomically merge ``fields`` into an existing obligation record.

    Returns the updated record. Raises OSError/ValueError on unreadable or
    malformed existing content — the runner treats that as a loud failure,
    never a skip.

    The SCHEDULING writer: claims, retry counters, ``dispatch_still_running``
    and every other piece of the runner's own bookkeeping. An OUTCOME booking
    (the obligation marked fulfilled/failed/not_executable because a gate run
    ended) goes through :func:`book_obligation_outcome` under the result
    slot's lock instead (GE-4c).
    """
    path = Path(path)
    record = _read_obligation_for_update(path)
    record.update(fields)
    _atomic_write_json(path, record)
    return record


def book_obligation_outcome(
    path: Path,
    fields: Dict[str, Any],
    *,
    attempt: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge an obligation OUTCOME booking into the record, idempotent by value (GE-4c).

    The one writer of an obligation outcome, called by
    ``gate_outcome.commit_gate_outcome`` (and its obligation-only sibling) while
    it holds the RESULT slot's lock, so the booking shares the critical section
    of the record and its ``review_gate_result`` receipt (ADR-046 §2 step 8).
    Scheduling state keeps :func:`update_obligation`.

    ``attempt`` stamps ``booked_for`` — ``commit_sha``/``attempt_seq`` off the
    result record, gate and PR off the obligation — but idempotency is by VALUE:
    a booking whose merged record equals the record on disk writes nothing. That
    is what makes the crash recovery land exactly once.

    Raises ValueError on an unreadable, malformed or missing record, the
    discipline of :func:`update_obligation`: a booking into an obligation nobody
    can read is loud, never a silent skip.
    """
    path = Path(path)
    record = _read_obligation_for_update(path)
    merged = {**record, **fields}
    if attempt is not None:
        merged["booked_for"] = {
            "gate": record.get("gate"),
            "pr_number": record.get("pr_number"),
            "commit_sha": attempt.get("commit_sha") or "",
            "attempt_seq": attempt.get("attempt_seq"),
        }
    if merged == record:
        return record
    _atomic_write_json(path, merged)
    return merged


def _read_obligation_for_update(path: Path) -> Dict[str, Any]:
    """The obligation record on disk as a dict; loud on anything unreadable or non-object."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot update unreadable gate obligation {path.name}: {exc}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"gate obligation {path.name} is not a JSON object")
    return record


__all__ = [
    "OBLIGATIONS_SUBDIR",
    "STATUS_PENDING",
    "STATUS_FULFILLED",
    "STATUS_NOT_EXECUTABLE",
    "STATUS_FAILED",
    "STATUS_UNRESOLVABLE",
    "STATUS_RETIRED",
    "REASON_PR_MERGED",
    "REASON_PR_CLOSED",
    "REASON_NO_PR_BRANCH_GONE",
    "REASON_NO_PR_BRANCH_EXISTS",
    "REASON_NO_PR_BRANCH_GONE_LIVE",
    "REASON_NO_PR_BRANCH_GONE_UNMEASURED",
    "REASON_DISPATCH_STILL_RUNNING",
    "REASON_FULFILLED_BY_TAKEOVER",
    "REASON_FAILED_BY_TAKEOVER",
    "REASON_GATE_PARKED",
    "REASON_GATE_PARKED_TIMEOUT",
    "REASON_DEGENERATE_RETRY_CAP",
    "REASON_VERDICT_WITHOUT_FINDINGS_RETRY_CAP",
    "REASON_NO_READER_LEFT",
    "TERMINAL_STATUSES",
    "NO_GATE_KEY",
    "obligations_dir",
    "obligation_path",
    "pr_number_from_pr_id",
    "change_label",
    "normalise_pr_id",
    "obligation_matches_pr",
    "declared_gates_for_pr",
    "register_obligation",
    "register_no_gate_obligation",
    "check_gate_requirement_mismatch",
    "iter_obligations",
    "iter_obligations_in",
    "update_obligation",
    "book_obligation_outcome",
]
