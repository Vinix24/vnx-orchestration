#!/usr/bin/env python3
"""gate_obligation_runner.py — fulfil declared review-gate obligations.

OI-876 / OI-881: a dispatch spec that declares ``gate=<name>`` must produce a
review-gate request record AND a result record. The dispatch door registers
one obligation per such dispatch (``scripts/lib/gate_obligations.py``); this
runner fulfils them:

  1. Resolve the dispatch's PR number — from the obligation itself (rework
     dispatches carry spec.pr_id), from the dispatch_metadata row the receipt
     pipeline stamps, from a review-gate request naming the builder dispatch,
     or from GitHub by head branch (``dispatch/<id>``).
  2. Invoke ``review_gate_manager.request_and_execute`` for exactly the
     declared gate — the same path ``vnx gate`` / ``t0_gate_enforcement.sh``
     use — so the request record and the result record land in
     ``review_gates/requests`` / ``review_gates/results``.
  3. If the gate cannot run, that is a LOUD, REGISTERED outcome:
     ``gate_recorder.record_not_executable`` writes both records with status
     ``not_executable`` plus a skip-rationale audit entry. Silence is not an
     end state.
  4. If no PR exists yet the obligation stays ``pending`` — a genuine wait for
     a PR that has not been opened, which the producer freshness monitor
     (``review_gate_obligations`` producer) flags per gate key once the oldest
     pending declaration exceeds cadence.
  5. If the PR cannot be resolved because the environment is wrong — the
     project has no attributable GitHub ``owner/repo`` (no checkout registered
     in ``~/.vnx/projects.json`` and no GitHub ``origin`` remote) — the
     obligation is recorded in the distinct ``unresolvable`` status (a fault,
     NOT a wait). It stays retryable for a bounded term and then escalates to
     the loud terminal ``not_executable`` with ``reason=unresolvable_timeout``.
  6. OI-1388: "no PR yet" (4) is only a genuine wait while the dispatch could
     still produce one. If no PR ever showed up AND the dispatch's head branch
     (``dispatch/<id>``) no longer exists on GitHub, the dispatch is dead —
     nothing will ever gate this obligation. That is recorded in the terminal
     ``retired`` status (``reason=no_pr_branch_gone``), distinct from
     ``fulfilled`` (no gate ever actually reviewed it). The discriminator is
     the branch's existence, never an age threshold: a branch that still
     exists (or whose existence gh could not determine) leaves the obligation
     ``pending`` exactly as before — a live dispatch must never be closed on
     ambiguous evidence.
  7. OI-1388 residu: a retirement (6) or an unresolvable-timeout escalation
     (5) can be about to book a dispatch as never-reviewed when it was in
     fact gated — the branch was cleaned up, or the environment broke, only
     AFTER a gate already ran. Before either terminal write, the runner
     looks for an existing ``review_gates/results`` record matching the same
     ``dispatch_id`` + ``gate`` that carries complete evidence (non-empty
     ``contract_hash`` and ``report_path``, and the report file still on
     disk — the same bar ``closure_verifier`` enforces). Found, that record
     IS the discriminator: the obligation is booked ``fulfilled``
     (``reason=fulfilled_by_existing_evidence``), never retired or escalated
     over evidence that was there all along.
  8. BETA3-C2 (2026-08-26): item 7's evidence check only asked "is the
     evidence trail complete" (non-empty ``contract_hash``/``report_path``),
     never "what does the verdict say". That let a REJECTED review get
     stamped ``fulfilled`` — glm_gate and kimi_gate have emitted both
     evidence fields on a FAILED run since #1669, and PR #1692's own
     glm_gate verdict on itself (a genuine ``fail`` with complete evidence)
     is the live record that proved it. The discriminator now asks a second
     question before writing, using :func:`gate_status.decided_verdict`
     (OI-1943: a pass, or a fail status, or a ``completed`` record carrying
     blocking evidence) — never a new vocabulary of its own:
     a decided PASS still books ``fulfilled`` exactly as item 7 describes; a
     decided FAIL books the distinct, already-defined terminal ``failed``
     status instead (``reason=failed_by_existing_evidence``) — the
     obligation is discharged, because a gate did review it, but the outcome
     stays visibly negative, never disguised as a clean pass. ``not_executable``
     is REJECTED as evidence outright, inside :func:`_fulfilling_result`
     itself rather than by a caller-side check (the #1688 lesson: a
     caller-side check drifts the moment a new call site is added) — the
     gate never ran, so there is no verdict to rescue anything with, no
     matter what its evidence fields contain.
  9. D2e (2026-08-30, dispatch 20260830-120000-d2e-takeover-keten-bewijs):
     items 1-8 above only ever look at the DECLARED gate's own result file
     (``manager._result_path(gate, pr_number)``). But the review-gate
     takeover chain (default ``codex_gate -> kimi_gate -> claude_gate -> deepseek_gate``,
     ``gate_request_handler._build_review_gate_takeover_chain``, BETA3-E1)
     can already have substituted a SUCCESSOR gate as the reader at request
     time — and that successor writes its verdict under its OWN name, never
     the declared gate's. Live evidence, PR #1726: ``pr-1726-codex_gate.json``
     stayed a stale ``lane_exhausted`` record forever while
     ``pr-1726-kimi_gate.json`` carried a real, complete-evidence verdict —
     evidence that existed, was complete, and was invisible to the only
     party looking for it. CONTRACT: when the declared gate's own record is
     not itself a decided, complete-evidence verdict, the runner now walks
     the SAME chain (never a second, locally-defined copy —
     :func:`_find_takeover_successor_evidence`) looking for the first
     successor that IS one. Found, the obligation is booked
     ``fulfilled``/``failed`` exactly as items 7/8 already do for the
     declared gate, but the record ALSO carries ``resolved_by_gate`` (the
     successor's name — never silently attributed to the declared gate) and
     ``takeover_hops`` (the full walk). Incomplete evidence at a successor
     (missing ``contract_hash``/``report_path``, or a ``report_path`` whose
     file no longer exists) does NOT count — that is a third, distinct
     outcome (chain walked, nothing usable found anywhere), never conflated
     with either "found at the declared gate" or "found via takeover".
  10. OI-1612: items 7-9's evidence lookup was keyed ONLY on
      ``(dispatch_id, gate)`` — matching a result record only when its OWN
      ``dispatch_id`` field equals the obligation's. That join holds for a
      result THIS runner just wrote itself (``request_and_execute`` stamps
      the obligation's ``dispatch_id`` onto whatever it produces), but a gate
      result file is written per ``(pr_number, gate)`` regardless of who ran
      it — a manually-triggered poortrun, a takeover successor, or any other
      process writes its OWN dispatch_id (the poortrun's, not the build
      dispatch's) into that same slot. Measured live: 345 of 524 results on
      vnx-dev carry a dispatch_id, and it is essentially always the
      poortrun's — the dispatch_id join for a RESOLVED obligation (a PR
      already known) could structurally never match pre-existing evidence
      from any run other than this runner's own, and ``would_stamp`` stayed
      at 0 across the whole store. The evidence index now also keys on
      ``(pr_number, gate)`` (gate results are one-per-(pr_number, gate),
      never one-per-dispatch — the same convention item 9 already documents
      for ``manager._result_path``), and the RESOLVED branch of
      :func:`_pre_execution_decision` looks evidence up by ITS OWN resolved
      ``pr_number`` in addition to ``dispatch_id``. AWAITING/UNRESOLVABLE
      obligations have no ``pr_number`` to look up by definition (that is
      exactly why the dispatch_id join existed in the first place) and keep
      using the dispatch_id-only lookup unchanged. The sha-binding check
      (item 9's :func:`_has_decided_evidence`) is untouched either way — a
      pr_number-matched candidate is rejected exactly as a dispatch_id-
      matched one is when its ``commit_sha`` does not match the PR's current
      head.
  11. OI-1532 (2026-08-30): item 6's ``branch_exists is False`` retirement folded
      two states into one — "the branch existed and was deleted" (the dispatch
      is dead) and "the branch was never pushed because the dispatch is STILL
      RUNNING" (it is alive). Retiring on the second was caught live on
      ``20260830-124500-sidedoor``: ``would_retire`` while the dispatch held an
      occupancy lock (13 min runtime, held by pid 82207). The fix adds a THIRD
      discriminator — the dispatch's occupancy lock
      (``<state_dir>/dispatch_worktree_claims/<safe_id>.occupancy``, an
      fcntl.flock on an open file description the kernel releases the instant
      its holder exits) — so ``branch_exists is False`` splits three ways:
      dead (retire, unchanged), alive (stay pending, never retired), and
      liveness-unmeasurable (stay pending, visibly, never a silent default for
      either). The genuine-wait branch (item 4) was also unbounded — it retried
      forever with no escalation; measured on mission-control, 11 obligations
      sat on 776 attempts (8+ days) with nothing alarming. It now escalates
      loudly past the SAME threshold the other bounded branches use
      (``_STAY_PENDING_ESCALATION_ATTEMPTS`` reuses
      ``_UNRESOLVABLE_ESCALATION_ATTEMPTS`` — never a second, drift-prone bound).
      OI-1587 (2026-09-02): the liveness-unmeasurable branch was unbounded the
      same way — its return sat before the attempts check. It now shares the
      SAME threshold: a state that could not be measured once is "unknown", a
      state that failed 96 consecutive measurements is a defect in the
      measurement, escalated loudly under its own reason
      (``stay_pending_unmeasured_timeout``). The alive branch stays
      DELIBERATELY unbounded — a held occupancy lock is kernel-enforced proof
      of a live process and self-corrects the instant the holder exits, so an
      attempt count must never escalate over a provably-running dispatch.
  12. OI-1751 (2026-09-17): items 1-11 above all describe how this runner
      fulfils an obligation that ALREADY EXISTS as a file on disk. None of
      them can ever notice a PR that has no obligation registered for it in
      the first place — and item 1's own PR-discovery mechanism (GitHub
      search by ``dispatch/<dispatch_id>`` head branch) is exactly why a PR
      never gets one: a PR on any other branch (``docs/...``, ``fix/...``, a
      hand-created branch) never matches, so no obligation is ever attached
      and it falls silently out of the review-gate stack. Measured live on
      mission-control: five poortruns in one day, none invoked the stack,
      because that day's PRs were named ``docs/`` and ``fix/``.
      :func:`_find_prs_without_obligation` is a THIRD full-store diagnostic
      (alongside :func:`_terminal_evidence_contradictions`), run
      unconditionally on every :func:`run` call: it lists every open PR and
      LOUDLY reports (``_LOG.warning`` + ``governance_audit.ndjson``, plus
      ``summary["prs_without_obligation"]``) the ones matching neither a
      known ``dispatch/<dispatch_id>`` branch nor a ``pr_number`` already
      stamped on a resolved obligation. It is a visibility fix, not a
      resolver fix — decoupling obligation REGISTRATION itself from the
      branch name is a separate, larger change (registration happens at
      ``vnx dispatch`` time, before any PR exists to bind an identifier to)
      and is filed as an open item rather than forced into this sweep.
  13. Fix-forward head race (2026-09-30). Two gaps let the runner book a
      verdict about OLDER code onto an obligation for a fix-forward dispatch.
      (a) The RESOLVED branch of :func:`_pre_execution_decision` returned
      ``attempt_gate`` the moment the PR was OPEN, never asking whether the
      obligation's OWN dispatch was still running. A fix-forward dispatch is
      registered against an existing PR, so its obligation resolves to that
      PR immediately — but until the dispatch pushes, the PR head is the
      PREVIOUS round's code. The occupancy-lock probe
      :func:`_dispatch_is_live` (OI-1532) existed but was consulted only when
      the head branch was gone. It is now consulted FIRST in the RESOLVED
      branch too: when the lock is positively held the obligation stays
      pending under :data:`REASON_DISPATCH_STILL_RUNNING`, no gate runs, and
      no pre-existing verdict about the stale head is booked. Liveness that
      cannot be measured (no lock file) keeps today's behaviour — the gate
      may run. (b) :func:`fulfill_obligation` read the PR head ONCE before
      ``request_and_execute`` and judged the result against that pre-run
      snapshot. A gate run takes minutes; a push landing mid-run left the
      result's ``commit_sha`` equal to the stale pre-run head, so it read as
      current and the obligation was booked although the head had moved. The
      head is now re-resolved AFTER the gate ran and the result is judged
      against that value: a provable mismatch stays pending (reason
      ``stale_evidence_sha_mismatch``, naming both short shas), while an
      unknown sha on either side keeps the existing "binding unverifiable"
      handling and is never treated as a mismatch. A result on the current
      head — including the takeover-successor path — still fulfils/fails
      exactly as before.
  14. R10, one run per PR head (2026-10-22, ``claudedocs/2026-10-22-codex-druk.md``).
      Measured: PR #2151 head ``24412e26`` got 13 codex runs, one per launchd
      cycle, each refused as ``gate_execution_degenerate``; PR #2170 head
      ``83bad6a0`` got a launchd run while a manual run on that head was still
      going. Three guards around ``attempt_gate`` (:func:`_guard_launch`):
      (a) the run lock of (project, PR, gate, head) from
      ``scripts/lib/gate_run_guard.py``, non-blocking: held elsewhere, the
      launch does not run, writes nothing to the obligation (no attempt
      counted) and reports ``in_flight``; (b) under that lock the obligation
      and the evidence are read again, so a verdict or a booking that landed
      while this launch was on its way is used, never run over; (c) the retry
      cap: at most ``gate_run_guard.MAX_REVIEWER_RUNS_PER_HEAD`` runs on one
      head in which the reviewer ran without a bookable verdict
      (counted at the launch point, ``execute_gate``; read back here by
      :func:`_report_cap_reached`), after which the obligation stays pending
      under ``degenerate_retry_cap`` and reports ``retry_capped`` until the
      head changes. A refusal that ran no reviewer (quota, capacity, a setup
      failure) does not count. A run on a head that already has a decided,
      complete-evidence verdict was already refused before this (item 10,
      the RESOLVED branch of :func:`_pre_execution_decision`); (b) closes the
      concurrent case. ``--force-rerun --reason`` is the one operator way past
      (b) and (c), never past (a), and never past the round ledger's own
      refusal of a second verdict in a seat (R1): the reason lands in the log,
      on the obligation, the request and the result record.
  15. OI-2459 round 2 — the tick's GitHub budget is BOUNDED, and the head after
      a gate run is read LIVE. Round 1 read every PR fact from one snapshot,
      but a snapshot is a point-in-time view: reading the PR head from it
      AFTER a gate ran (minutes) books a verdict about code that may no
      longer exist. The post-run head lookup therefore always calls
      :func:`_get_pr_head_sha_for_gate` (one live ``gh pr view``, never the
      snapshot); the pre-run baseline of a LAUNCH reads the snapshot only
      while the PR data it holds is younger than
      ``_LAUNCH_HEAD_SNAPSHOT_MAX_AGE_SECONDS`` (60 s), because a tick runs
      gates back to back and the start-of-tick snapshot is minutes old by the
      third launch. State and branch lookups that only decide retire/pending
      keep the snapshot: a state that changed during the tick is seen on the
      next tick, and an unknown answer stays a wait (OI-1388).
      Worst case per tick, in GitHub calls:

        _PR_SNAPSHOT_CALLS_PER_TICK                              (1)
        + ceil(dispatch_refs / _BRANCH_LISTING_PAGE_SIZE)        (pages)
        + _LIVE_HEAD_READS_PER_GATE_LAUNCH * gate_launches        (<= 2 each)
        + min(per_obligation_fallbacks, _FALLBACK_CALL_CAP_PER_TICK)   (<= 20)
        + min(terminal_bookings, _LIVE_CONFIRM_CAP_PER_TICK)     (<= 20)
        + open_heads (only with a quiet time above 0, item 17)

      The per-obligation fallback — used only when the snapshot failed or is
      suspect — is capped per tick; past the cap every lookup answers
      ``None``/``""`` (unknown = a wait, never a retirement or a pass) and one
      warning line names how many lookups were skipped. A fallback refused on
      a rate limit (gh names ``rate limit``, or HTTP 403/429) stops all further
      fallback calls in this tick — backoff to the next tick — so a broken
      snapshot can never reproduce the per-obligation request pattern that
      exhausted the core quota. Commit-date reads (item 17) do not count against
      the cap, else with more open heads than that the same ones always wait.
  16. OI-2461 (round 3): **the snapshot filters, a live read books.** A
      snapshot is a point-in-time view, so a fact taken from it may be stale
      by the time a TERMINAL status is booked on it. Measured on PR #2353
      (``9eeeb8f4``), both defects reproduced: (a) ``_fulfilling_result``
      judged the evidence's head against the SNAPSHOT, so a verdict on
      commit A booked ``fulfilled`` after the PR had advanced to B (the same
      evidence against B is rejected), and (b) a lookup the tick's budget
      SKIPPED answered ``None`` — indistinguishable from a genuine gh
      failure, so a skip advanced ``attempts`` and could escalate the
      obligation to the terminal ``not_executable`` at
      ``_UNRESOLVABLE_ESCALATION_ATTEMPTS``. Now every decision that books a
      terminal status on a snapshot-derived fact confirms that fact with
      exactly ONE live read right before the booking: the evidence's PR head
      in :func:`_fulfilling_result`, the ``MERGED``/``CLOSED`` state before a
      :func:`_pre_execution_decision` retire, and the gone-branch fact before
      a ``REASON_NO_PR_BRANCH_GONE*`` retire. A live answer that DIFFERS from
      the snapshot, or that cannot be read, books nothing: the obligation is
      ``deferred`` for this tick (no write, no attempt counted) and the next
      tick decides on a fresh snapshot. The live confirmations are bounded by
      ``_LIVE_CONFIRM_CAP_PER_TICK`` — past the cap the decision is deferred
      too — so the tick's worst-case cost stays a constant (the formula in
      item 15 gained its last term). A lookup SKIPPED by the fallback cap, by
      the rate-limit stop or by the live-confirm cap is its own outcome
      (:data:`DEFERRED` at the lookup, ``{"kind": "deferred"}`` at the
      decision), never the ``None`` that means "could not be determined": a
      deferred obligation is never written, its ``attempts`` never moves, and
      it can never reach ``escalate``/``not_executable`` through deferrals. A
      GENUINE failure (gh missing, timed out, an unrecognised reply) keeps
      today's ``unresolvable``/``escalate`` path exactly.
  17. OI-3649: ``VNX_GATE_OBLIGATION_QUIET_MINUTES`` (default 0, off) defers a
      launch on an OPEN PR whose head commit is younger than the value, by
      ``commit.committer.date``: the moment of the commit, not of the push, so a
      commit made long before its push is reviewed at once. An unreadable date
      (one WARNING) or ``--force-rerun`` does not wait; a date GitHub refuses on a
      NAMED rate limit (not a bare 403) waits for the next tick. The setting only delays:
      the obligation stays pending and the merge door is unchanged.
  18. ``VNX_GATE_OBLIGATION_SKIP_DRAFTS`` (default 0, off) defers a launch on an
      OPEN PR that the tick's snapshot marks ``isDraft`` exactly ``true``, until
      ``gh pr ready``. Nothing is written and no attempt is counted.
      ``--force-rerun`` does not wait; an unusable value counts as off.
  19. ``VNX_GATE_OBLIGATION_AFTER_GATE`` (default empty, off) names one review gate. On an
      OPEN PR another review peer starts only after a pass of that gate on the live head.
      The wait works as in item 18 (``obligation_after_gate``).
  20. A seat whose every reader was passed over leaves the obligation pending under
      ``no_reader_left``: asked again every tick, no attempt counted, never escalated.
  21. ``VNX_GATE_OBLIGATION_AFTER_CI`` (default 0, off): on an OPEN PR a review peer starts only
      when no required check of the head blocks (``obligation_after_ci``). It comes after items 17
      and 18 and before item 19, and waits as item 18 does; CI that cannot be read does not hold back.

Scheduling: launchd ``com.vnx.gate-obligation-runner.plist`` (StartInterval
900s); also safe to run manually at any time — fulfilment is idempotent
(terminal obligations are never re-run), and two runners never review one head
at the same time (item 14).

Exit codes: 0 = no open obligations remain after this run;
11 = one or more obligations still open (pending or unresolvable);
20 = state dir / configuration error.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import config_registry
import config_runtime
import forge
import gate_run_guard
import no_reader_left
import obligation_after_ci
import obligation_after_gate
from gate_obligations import (  # noqa: E402
    NO_GATE_KEY,
    REASON_BUILD_ENDED_WITHOUT_REVIEW,
    REASON_DISPATCH_STILL_RUNNING,
    REASON_FAILED_BY_GATE_VERDICT,
    REASON_FAILED_BY_TAKEOVER,
    REASON_FULFILLED_BY_TAKEOVER,
    REASON_GATE_PARKED,
    REASON_GATE_PARKED_TIMEOUT,
    REASON_NO_PR_BRANCH_GONE,
    REASON_NO_PR_BRANCH_GONE_LIVE,
    REASON_NO_PR_BRANCH_GONE_UNMEASURED,
    REASON_NO_READER_LEFT,
    REASON_PR_CLOSED,
    REASON_PR_MERGED,
    REASON_VERDICT_WITHOUT_FINDINGS_RETRY_CAP,
    STATUS_FAILED,
    STATUS_FULFILLED,
    STATUS_NOT_EXECUTABLE,
    STATUS_PENDING,
    STATUS_RETIRED,
    STATUS_UNRESOLVABLE,
    TERMINAL_STATUSES,
    iter_obligations,
    pr_number_from_pr_id,
    update_obligation,
)
from gate_status import (  # noqa: E402
    PASS_STATES as _GATE_RESULT_PASS_STATES,
    UNAVAILABLE_STATES as _GATE_RESULT_UNAVAILABLE_STATES,
    canonical_status as _gate_canonical_status,
    decided_verdict as _gate_decided_verdict,
    has_complete_evidence,
    has_evidence_fields as _gate_has_evidence_fields,
    is_pass as _gate_is_pass,
    is_terminal as _gate_is_terminal,
)
from gate_executor import _classify_sha_binding  # noqa: E402
from forge_project_target import project_checkout_path as _project_checkout_path

_LOG = logging.getLogger("gate_obligation_runner")

_GH_TIMEOUT_SECONDS = 20
_QUIET_MINUTES_KEY = "VNX_GATE_OBLIGATION_QUIET_MINUTES"
_SKIP_DRAFTS_KEY = "VNX_GATE_OBLIGATION_SKIP_DRAFTS"

# An obligation whose PR can't be resolved because the environment is wrong
# (repo unattributable, no GitHub remote, gh unusable) is a config FAULT, not a
# wait. It stays retryable in the distinct ``unresolvable`` status for a bounded
# term, then escalates to the loud terminal ``not_executable``. 96 attempts at
# the launchd 900s cadence ≈ 24h — the same window the producer-freshness
# monitor uses before flagging a silently-pending gate key.
_UNRESOLVABLE_ESCALATION_ATTEMPTS = 96

# A gate RESULT can itself report a TEMPORARY refusal rather than a real
# verdict on the code: ``status=running`` means a CI check is still in flight
# (gate_executor's ci_gate path — not all checks reached a terminal bucket
# yet), ``status=not_executable`` with a reason in
# ``_TEMPORARY_NOT_EXECUTABLE_REASONS`` means the gate could not run for a
# reason that can change by itself (gate_result_parser._classify_unavailable /
# gate_request_handler._mark_gate_unavailable), and ``status=unavailable``
# (gate_status.py's UNAVAILABLE_STATES — gate_recorder.record_failure books
# this for an execution failure: crash, timeout, stall, a failed worktree
# checkout) means the provider never produced a verdict at all. None of these
# says anything about the code; all are "not yet", not "no". Treating any of
# them as terminal burns the obligation forever — measured live against PR
# #1627 (OI-1384): CI had actually passed, but the recorded obligation was a
# dead not_executable/provider_disabled with no report_path, no contract_hash,
# no branch, no commit_sha. A consumer project separately measured two more
# shapes of the same bug (OI-1400): PR #967 booked ``fulfilled`` off an
# unavailable/worktree-checkout-failed result (fixed by the
# _GATE_RESULT_UNAVAILABLE_STATES branch below, and by the "anything I don't
# recognise as a pass is NOT a pass" fallback for a status this runner has
# never seen at all), and PR #966 booked ``fulfilled`` off a
# not_executable/provider-not-installed result — both with empty
# contract_hash and empty report_path. PR #966's shape survived that first
# OI-1400 fix: ``not_executable`` is already a known TERMINAL_STATUSES member,
# so it never reached the unknown-status fallback; it fell straight into the
# terminal branch because ``provider_not_installed`` was not yet in this
# frozenset (OI-1400 residu). A provider missing today can be installed
# tomorrow — exactly as fixable as the ``provider_disabled`` config flag — so
# it gets the identical bounded pending/escalate treatment. All temporary
# cases stay pending under a bounded retry term, then escalate to the loud
# terminal not_executable — a temporary refusal that recurs forever must
# still eventually alarm someone, just not on the first attempt.
_TEMPORARY_RESULT_STATUSES = frozenset({"running"})
_TEMPORARY_NOT_EXECUTABLE_REASONS = frozenset({
    # OI-1384: parked by config (e.g. VNX_CI_GATE_REQUIRED=0) — flipping the
    # flag is an operator action that can happen at any time, not a verdict.
    "provider_disabled",
    # OI-1400 residu: the CLI binary is not on PATH right now. A provider that
    # is not installed today can be installed tomorrow, so this is a bounded
    # wait for the environment to catch up, not a permanent refusal.
    "provider_not_installed",
})
_TEMPORARY_REFUSAL_ESCALATION_ATTEMPTS = _UNRESOLVABLE_ESCALATION_ATTEMPTS

# OI-1569 Klaar item 8: a genuine gate run measures 91-405s; a quota refusal
# measures 3-15s; a silent stale-evidence fulfilment (the PR #1719/#1736
# defect this dispatch fixes) measured 7s. None of duration_seconds (absent
# on some lanes by design), recorded_at (cannot tell "just written" from
# "written minutes ago" on its own), or the result file's mtime alone proves
# which of these a booking is — together they can. 60s is comfortably above
# the fastest real quota-refusal bucket and comfortably below the fastest
# genuine-run bucket measured; see _flag_fast_fulfillment_if_evidence_predates_attempt.
_FAST_FULFILLMENT_MTIME_THRESHOLD_SECONDS = 60

# OI-1532: the ``stay_pending`` branch (a genuine wait for a PR the dispatch
# could still produce) used to retry FOREVER — no attempt bound, no
# escalation. Measured live on mission-control 2026-08-30: 11 obligations on
# 776 attempts, three on 779, one on 724 — at the 900s launchd cadence that is
# over EIGHT DAYS of unbroken retrying with nothing alarming. Reuse the SAME
# constant and the SAME mechanism as the two existing bounded branches
# (``_UNRESOLVABLE_ESCALATION_ATTEMPTS`` on :854 and the temporary-
# refusal escalation via ``_TEMPORARY_REFUSAL_ESCALATION_ATTEMPTS`` on :1261) —
# a SECOND bound that drifts out of step with these is the next defect. 96
# attempts at 900s ≈ 24h, matching the producer-freshness cadence window; a wait
# that exceeds a full day without producing a PR is no longer "not yet" but a
# loud terminal ``not_executable`` so someone is forced to look. OI-1587: the
# liveness-unmeasurable branch (``stay_pending_unmeasured``) shares this SAME
# bound — an unmeasurable state that never resolves is a measurement defect,
# not a wait. The ``stay_pending_live`` branch is the ONE deliberate exception:
# it carries kernel-enforced proof of a live process and self-corrects on
# holder exit, so no attempt count applies to it (see the branch's own
# comment in :func:`_pre_execution_decision`).
_STAY_PENDING_ESCALATION_ATTEMPTS = _UNRESOLVABLE_ESCALATION_ATTEMPTS

# R10 (item 14 of the module docstring): the two outcomes a guarded launch adds.
# Both leave the obligation open, so both count toward ``pending_after``.
ACTION_IN_FLIGHT = "in_flight"
ACTION_RETRY_CAPPED = "retry_capped"
_OPEN_ACTIONS = frozenset({"pending", "unresolvable", ACTION_IN_FLIGHT, ACTION_RETRY_CAPPED})

# OI-1532: stay_pending_live and stay_pending_unmeasured stay pending too (a live
# / unmeasured dispatch is never closed), so their dry-run labels count toward
# the pending backlog alongside the normal wait. escalate_stay_pending is
# terminal and does NOT count.
_DRY_RUN_OPEN_ACTIONS = frozenset({
    "would_stay_pending",
    "would_stay_pending_live",
    "would_stay_pending_dispatch_live",
    "would_stay_pending_unmeasured",
    "would_stay_unresolvable",
    "would_fulfill",
    "would_stay_pending_sha_unverifiable",
    # OI-2461: a dry run writes nothing, so a deferred obligation is still
    # pending — and it must count toward the forecast backlog.
    "would_defer",
})

# R10: the decisions an operator force-rerun turns into a run on an OPEN PR. A
# verdict rescue is exactly what ``--force-rerun`` exists to pass; every other
# decision (a live dispatch, a merged PR, an environment fault) stands.
_FORCEABLE_DECISIONS = frozenset({"fulfill_by_evidence", "fulfill_by_failed_evidence", "sha_unverifiable"})
_FORCE_RERUN_SET_BY = "gate_obligation_runner --force-rerun"

# PR-resolution outcomes. The runner must tell "no PR yet" (a wait) apart from
# "cannot resolve because the environment is wrong" (a fault) IN THE RECORD,
# not only in a log line — a pending obligation that is actually misconfigured
# reads as "not yet" forever and never alarms anyone (OI-1253 fix-forward).
RESOLUTION_RESOLVED = "resolved"
RESOLUTION_AWAITING = "awaiting"
RESOLUTION_UNRESOLVABLE = "unresolvable"
# OI-2461: a lookup the tick's budget skipped. NOT "no PR yet" and NOT a
# fault: nothing was asked, so nothing may be concluded — the obligation is
# deferred (no write) and re-evaluated next tick.
RESOLUTION_DEFERRED = "deferred"


class _DeferredLookup:
    """The answer of a lookup the tick's budget SKIPPED (OI-2461).

    Distinct from ``None``/``""`` on purpose: those mean "asked and could not
    determine" (a genuine failure, which keeps today's unresolvable/escalate
    path), while this sentinel means "never asked, because this tick had no
    budget left for it". A caller must answer ``deferred`` — never a booking
    and never a failure count.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return "DEFERRED"


# The one instance every lookup returns; identity (``is DEFERRED``) is the test.
DEFERRED = _DeferredLookup()


@dataclass
class PrResolution:
    """Outcome of resolving an obligation's PR number.

    ``branch_exists`` is only populated when ``status == RESOLUTION_AWAITING``:
    ``True``/``False`` when GitHub was actually queried, ``None`` when it
    could not be determined (or wasn't queried) — never treated as "gone"
    (OI-1388: an obligation must never be retired on ambiguous evidence).

    ``dispatch_live`` (OI-1532) splits the ``branch_exists is False`` case in
    two: a branch that is gone because the dispatch DIED (``False``) vs gone
    because the dispatch is STILL RUNNING and has not pushed yet (``True``).
    ``None`` means liveness could not be measured (no occupancy lock file, or
    the probe failed) — a THIRD state the caller must not collapse into either
    of the other two: retiring on ``None`` reintroduces the exact defect this
    field exists to close. Only populated when ``status == RESOLUTION_AWAITING``
    and ``branch_exists is False``; the other branches do not need it.

    ``status == RESOLUTION_DEFERRED`` (OI-2461) means a lookup the tick's
    budget skipped, so neither "no PR yet" nor "the environment is broken" was
    established: the obligation must be deferred (no write, no attempt) and
    re-evaluated on the next tick's fresh snapshot.
    """

    status: str
    pr_number: Optional[int] = None
    owner_repo: Optional[str] = None
    reason: Optional[str] = None
    branch_exists: Optional[bool] = None
    dispatch_live: Optional[bool] = None


def utc_now_iso() -> str:
    from datetime import datetime, timezone  # noqa: PLC0415

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Scope filtering (OI-1378: --since / --dispatch-prefix)
# ---------------------------------------------------------------------------

_DISPATCH_ID_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})-")


def _parse_declared_at_date(value: Any) -> Optional[str]:
    """Return the ``YYYY-MM-DD`` prefix of a parseable ISO8601 ``declared_at``.

    Returns None when the value is missing, blank, or not a parseable
    timestamp — the caller falls back to the dispatch_id date prefix rather
    than guess.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    from datetime import datetime  # noqa: PLC0415

    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return text[:10]


def _dispatch_id_date(dispatch_id: str) -> Optional[str]:
    """Return the ``YYYY-MM-DD`` date prefix of a ``YYYYMMDD-...`` dispatch_id."""
    match = _DISPATCH_ID_DATE_RE.match(dispatch_id or "")
    if not match:
        return None
    year, month, day = match.groups()
    from datetime import date  # noqa: PLC0415

    try:
        date(int(year), int(month), int(day))
    except ValueError:
        return None
    return f"{year}-{month}-{day}"


def _obligation_scope_date(record: Dict[str, Any], dispatch_id: str) -> Optional[str]:
    """Resolve the date used to test an obligation against ``--since``.

    Prefers ``declared_at``; falls back to the dispatch_id's date prefix when
    ``declared_at`` is absent or unparseable. Returns None when neither source
    yields a real date — an obligation with no known date counts as OUT of
    scope under an active ``--since`` (scope means scope, no silent inclusion).
    """
    return _parse_declared_at_date(record.get("declared_at")) or _dispatch_id_date(dispatch_id)


def _valid_since_date(value: str) -> str:
    """argparse type= validator for ``--since``: must be a real YYYY-MM-DD date."""
    from datetime import date  # noqa: PLC0415

    parts = value.split("-")
    try:
        if len(parts) != 3:
            raise ValueError(value)
        date(int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid --since date {value!r}: expected YYYY-MM-DD"
        ) from None
    return value


def _in_scope(
    path: Path,
    record: Dict[str, Any],
    *,
    since: Optional[str],
    dispatch_prefix: Optional[str],
) -> bool:
    """Whether an obligation is inside the ``--since`` / ``--dispatch-prefix`` scope."""
    dispatch_id = str(record.get("dispatch_id") or path.stem)
    if dispatch_prefix and not dispatch_id.startswith(dispatch_prefix):
        return False
    if since:
        scope_date = _obligation_scope_date(record, dispatch_id)
        if scope_date is None or scope_date < since:
            return False
    return True


# ---------------------------------------------------------------------------
# PR / branch resolution
# ---------------------------------------------------------------------------


def _pr_from_dispatch_metadata(state_dir: Path, dispatch_id: str) -> Optional[int]:
    """Read the pr_id the receipt pipeline stamped for this dispatch (read-only)."""
    db_path = Path(state_dir) / "quality_intelligence.db"
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT pr_id FROM dispatch_metadata "
                "WHERE dispatch_id = ? AND pr_id IS NOT NULL AND pr_id != '' "
                "ORDER BY id DESC LIMIT 1",
                (dispatch_id,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _LOG.debug("dispatch_metadata lookup failed for %s: %s", dispatch_id, exc)
        return None
    if not row:
        return None
    return pr_number_from_pr_id(str(row[0]))


def _gh_json(
    args: List[str], *, owner_repo: Optional[str] = None,
    budget: Optional[_FallbackBudget] = None,
) -> Optional[Any]:
    """Run a gh CLI command scoped to ``owner_repo``, returning parsed JSON.

    ``owner_repo`` (``owner/repo``) is injected as ``--repo`` so the query never
    depends on the ambient cwd. A central install's cwd is the install tree
    whose ``origin`` is a release-time temp checkout; bare ``gh`` resolves that
    as the repo and returns nothing, which read as an eternal "no PR yet"
    instead of the misconfiguration it actually is (OI-1253 fix-forward).
    Returns None on any failure (gh missing, timeout, non-zero exit, non-JSON).

    ``budget`` (OI-2459 round 2) is the tick's fallback budget; the snapshot's
    own fetches do not pass one (they are the bounded per-tick cost, not a
    per-obligation fallback). A rate-limit refusal is reported to it so the
    rest of the tick stops calling.
    """
    if shutil.which("gh") is None:
        return None
    cmd = ["gh"]
    if owner_repo:
        cmd += ["--repo", owner_repo]
    cmd += args
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=_GH_TIMEOUT_SECONDS, check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        _LOG.debug("gh %s failed: %s", args[:2], exc)
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        if budget is not None and _is_rate_limit_failure(proc.stdout, proc.stderr):
            budget.note_rate_limit(proc.stdout, proc.stderr)
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# OI-2459: one PR snapshot + one branch listing per tick, not one gh call per
# obligation
# ---------------------------------------------------------------------------
#
# Measured 2026-10-28 (OI-2459): one run() of this runner asked GitHub once per
# obligation — a ``pr list --head dispatch/<id>`` per dispatch, a ``pr view <n>
# --json state/headRefName/headRefOid`` per PR, and one REST branch-existence
# call per obligation without a PR. The account's core quota stood at
# 5000/5000 when that was measured, a second project's gates got 403s, and a
# codex obligation here was booked not_executable on the rate limit. The
# per-tick cost must be a constant, so every GitHub fact this module needs is
# read from ONE snapshot, built lazily and at most once per run() — the same
# shape :func:`_list_open_prs` already had (OI-1764/OI-1766).
#
# ``_PR_SNAPSHOT_LIMIT`` covers every PR an in-scope obligation can name: the
# oldest obligations in scope predate PR #1469 and the repo carried ~2350 PRs
# on 2026-10-28, so 3000 newest-first rows cover the whole history with room to
# grow while staying a single bounded query. A list that reaches the limit is
# SUSPECT (possibly truncated, exactly like :func:`_list_open_prs`) and a
# suspect snapshot is trusted only for PRs it actually contains.
_PR_SNAPSHOT_LIMIT = 3000
_DISPATCH_REF_PREFIX = "refs/heads/dispatch/"

# OI-2459 round 2: the tick's worst case, in GitHub calls:
#
#   _PR_SNAPSHOT_CALLS_PER_TICK                                    (1)
#   + ceil(dispatch refs / _BRANCH_LISTING_PAGE_SIZE)              (pages)
#   + _LIVE_HEAD_READS_PER_GATE_LAUNCH * gate launches             (<= 2 each)
#   + min(per-obligation fallbacks, _FALLBACK_CALL_CAP_PER_TICK)   (<= 20)
#
# Nothing else in the tick asks GitHub. The two live head reads per launch are
# the only reads that MUST reflect the state at booking time; everything else
# is answered from the snapshot or bounded by the fallback cap below.
_PR_SNAPSHOT_CALLS_PER_TICK = 1
# GitHub returns at most 100 matching refs per page; ``--paginate --slurp``
# follows every page, so this is the divisor of the listing's page count.
_BRANCH_LISTING_PAGE_SIZE = 100
# A failed/suspect snapshot degrades to one call per obligation. That is the
# pattern that exhausted the 5000-call core quota on 2026-10-28, so it is
# capped: past this many fallback calls the remaining lookups answer DEFERRED
# (a wait with no write, never a retirement or a pass, OI-1388/OI-2461) and
# the tick logs one line.
_FALLBACK_CALL_CAP_PER_TICK = 20
# OI-2461: a terminal booking on a snapshot-derived fact must confirm that
# fact with ONE live read first (the snapshot may be minutes old by the time
# the decision is taken). That read is a gh call per booking, so it is capped
# like the fallback: past this many confirmations in one tick the remaining
# decisions are DEFERRED — no write, attempts unchanged, re-evaluated next
# tick on a fresh snapshot. 20 is the same order as the fallback cap, i.e. a
# bounded constant on top of the one snapshot + one listing, and it keeps the
# worst case well inside a 5000/hour core quota even for a full backlog tick.
_LIVE_CONFIRM_CAP_PER_TICK = 20
# At most one pre-run head read (only when the snapshot is too old) and one
# post-run read per gate launch.
_LIVE_HEAD_READS_PER_GATE_LAUNCH = 2
# A tick runs gates back to back, so the start-of-tick snapshot is minutes old
# by the third launch. A snapshot older than a minute is no longer a safe
# pre-run baseline: the head can have moved since it was fetched, and the
# mid-run push detection would then compare against the wrong "before". Within
# a minute the snapshot is still inside the same launch window and saves the
# call. ("60 s" is the named constant the plan gate asked for.)
_LAUNCH_HEAD_SNAPSHOT_MAX_AGE_SECONDS = 60
# gh names a core-quota refusal in one of these ways; HTTP 403/429 is the
# API-level equivalent.
_RATE_LIMIT_MARKERS = ("rate limit", "api rate limit exceeded")
_RATE_LIMIT_HTTP_RE = re.compile(r"\b(?:http[ /:-]*)?(?:403|429)\b", re.IGNORECASE)
# A bare 403 can be a missing right; only a NAMED limit makes a commit date wait.
_HTTP_429_RE = re.compile(r"\bhttp[ /:-]*429\b", re.IGNORECASE)


class _FallbackBudget:
    """Per-tick cap on the gh calls a tick may still make per obligation.

    Two instances per tick, each with its own limit and label: the FALLBACK
    budget (a failed or suspect snapshot degrades to one call per obligation,
    OI-2459 round 2) and the LIVE-CONFIRM budget (a terminal booking on a
    snapshot-derived fact must be confirmed live first, OI-2461).

    A lookup past the cap — or after a rate-limit refusal — answers
    :data:`DEFERRED`, never ``None``/``""``: the caller must not write
    anything and must not count an attempt. A rate-limit refusal stops every
    further call of that budget in this tick; the next tick starts with a
    fresh budget, because the quota is shared and hammering it inside one tick
    is exactly what must not happen.
    """

    def __init__(
        self, limit: int = _FALLBACK_CALL_CAP_PER_TICK, label: str = "fallback",
    ) -> None:
        self.limit = limit
        self.label = label
        self.calls = 0
        self.skipped = 0
        self.stopped_reason = ""
        self.limit_named = False

    def consume(self) -> bool:
        """True when a call may be made now; False means the lookup DEFERS."""
        if self.stopped_reason:
            self.skipped += 1
            return False
        if self.calls >= self.limit:
            self.stopped_reason = "cap"
            self.skipped += 1
            return False
        self.calls += 1
        return True

    def note_rate_limit(self, stdout: str = "", stderr: str = "") -> None:
        """Stop all further calls of this budget in this tick (backoff to the next tick)."""
        if _names_rate_limit(stdout, stderr):
            self.limit_named = True
        self.stopped_reason = "rate limit"

    def finish(self) -> None:
        """One warning line for a tick that skipped lookups; silent when it did not."""
        if not self.skipped:
            return
        _LOG.warning(
            "gate_obligation_runner: GitHub %s budget this tick: %d/%d "
            "%s call(s) made, %d lookup(s) skipped (%s) — a skipped lookup is "
            "deferred (no write, attempts unchanged) and is re-evaluated next "
            "tick (OI-2459/OI-2461)",
            self.label, self.calls, self.limit, self.label, self.skipped,
            self.stopped_reason or "cap",
        )


def _is_rate_limit_failure(stdout: str, stderr: str) -> bool:
    """Whether gh's output names a rate-limit / HTTP 403 / 429 refusal."""
    text = f"{stdout or ''}\n{stderr or ''}".lower()
    if any(marker in text for marker in _RATE_LIMIT_MARKERS):
        return True
    return _RATE_LIMIT_HTTP_RE.search(text) is not None


def _names_rate_limit(stdout: str, stderr: str) -> bool:
    """Whether gh's output NAMES the limit (a marker or HTTP 429), not merely a 403."""
    text = f"{stdout or ''}\n{stderr or ''}".lower()
    if any(marker in text for marker in _RATE_LIMIT_MARKERS):
        return True
    return _HTTP_429_RE.search(text) is not None


def _fallback_budget(snapshot: Optional["_GithubSnapshot"]) -> Optional[_FallbackBudget]:
    """The tick's fallback budget, carried by the snapshot (None when no snapshot)."""
    return snapshot.fallback if snapshot is not None else None


def _live_confirm_budget(snapshot: Optional["_GithubSnapshot"]) -> Optional[_FallbackBudget]:
    """The tick's live-confirm budget, carried by the snapshot (None when no snapshot)."""
    return snapshot.live_confirms if snapshot is not None else None


def _live_confirm_allowed(snapshot: Optional["_GithubSnapshot"]) -> bool:
    """Consume one live-confirm slot; False means the decision must DEFER.

    Only ever asked when the fact under decision came from the SNAPSHOT — a
    fact a lookup already read live needs no second read. Such a fact can
    only exist when there is a snapshot, so the no-budget branch is the
    direct-caller case (tests, ``fulfill_obligation`` called by hand): one
    call, no tick context to bound it.
    """
    budget = _live_confirm_budget(snapshot)
    if budget is None:
        return True
    return budget.consume()


def _as_sha(value: Any) -> str:
    """``value`` as a head sha for callers where the read is NOT a booking fact.

    A deferred or missing answer collapses to the empty sha ("unknown"), which
    every one of those callers already handles: a pre-run baseline, a
    read-only diagnostic, or an evidence-binding check that must suspend
    judgement. Only the decision points that BOOK a terminal status test for
    :data:`DEFERRED` themselves.
    """
    return value if isinstance(value, str) else ""


def _snapshot_for(
    snapshot: Optional["_GithubSnapshot"], owner_repo: Optional[str],
) -> Optional["_GithubSnapshot"]:
    """``snapshot`` when it belongs to ``owner_repo``, else None.

    A caller resolves the owner/repo per obligation; a snapshot is only
    authoritative for the repo it was built from. Passing the wrong one is
    never an error, it just means "no snapshot" (and today's single call).
    """
    if snapshot is None or not owner_repo or snapshot.owner_repo != owner_repo:
        return None
    return snapshot


# ---------------------------------------------------------------------------
# OI-2461: read a fact from the snapshot, and confirm it LIVE before it books
# ---------------------------------------------------------------------------
#
# These three answer exactly what the corresponding lookup asks the snapshot,
# and ``None`` means "the snapshot cannot answer this one" — the caller then
# uses the lookup's own live fallback. They exist so a decision point can tell
# a SNAPSHOT-derived fact (which must be confirmed live before a terminal
# booking) from one a lookup already read live (which must not be read twice).


def _snapshot_head_sha(
    pr_number: Optional[int], snapshot: Optional["_GithubSnapshot"],
) -> Optional[str]:
    """The PR head the snapshot holds, or None when it cannot answer."""
    if snapshot is None or not isinstance(pr_number, int) or pr_number <= 0:
        return None
    pr = snapshot.pr_by_number(pr_number)
    sha = pr.get("headRefOid") if isinstance(pr, dict) else None
    if isinstance(sha, str) and sha.strip():
        return sha.strip()
    return None


def _snapshot_pr_state(
    pr_number: Optional[int], snapshot: Optional["_GithubSnapshot"],
) -> Optional[str]:
    """The PR state the snapshot holds, or None when it cannot answer."""
    if snapshot is None or not isinstance(pr_number, int):
        return None
    pr = snapshot.pr_by_number(pr_number)
    state = pr.get("state") if isinstance(pr, dict) else None
    if isinstance(state, str) and state.strip():
        return state.strip().upper()
    return None


def _snapshot_branch_exists(
    dispatch_id: str, snapshot: Optional["_GithubSnapshot"],
) -> Optional[bool]:
    """The branch listing's answer for ``dispatch/<dispatch_id>``, or None."""
    if snapshot is None:
        return None
    refs = snapshot.branch_refs()
    if refs is None:
        return None
    return f"{_DISPATCH_REF_PREFIX}{dispatch_id}" in refs


def _confirm_head_live(pr_number: int, snapshot: Optional["_GithubSnapshot"]) -> Any:
    """One live head read confirming a snapshot head; DEFERRED past the cap."""
    if not _live_confirm_allowed(snapshot):
        return DEFERRED
    return _get_pr_head_sha_for_gate(pr_number)


def _confirm_pr_state_live(
    pr_number: int, owner_repo: str, snapshot: Optional["_GithubSnapshot"],
) -> Any:
    """One live state read confirming a snapshot state; DEFERRED past the cap."""
    if not _live_confirm_allowed(snapshot):
        return DEFERRED
    return _pr_state_from_github(pr_number, owner_repo)


def _confirm_branch_live(
    dispatch_id: str, owner_repo: Optional[str], snapshot: Optional["_GithubSnapshot"],
) -> Any:
    """One live branch-existence read confirming the listing; DEFERRED past the cap."""
    if not owner_repo:
        return None
    if not _live_confirm_allowed(snapshot):
        return DEFERRED
    return _branch_exists_on_github(dispatch_id, owner_repo)


class _GithubSnapshot:
    """One tick's view of the repo's PRs and its ``dispatch/*`` head refs.

    Both halves are fetched lazily, at most once per instance, and an instance
    never outlives a :func:`run` call (tests run ``run()`` many times in one
    process, so a module-level cache would go stale between ticks).

    Fail-closed contract: a failed fetch answers ``None``/``known=False``, which
    every caller turns into today's single call. A failed fetch is NEVER read
    as "absent" — only a COMPLETE PR list can say "no PR", because a truncated
    or failed one cannot distinguish "none" from "not fetched".
    """

    def __init__(self, owner_repo: str) -> None:
        self.owner_repo = owner_repo
        self._prs: Optional[List[Dict[str, Any]]] = None
        self._prs_loaded = False
        self._prs_suspect = True
        self._prs_fetched_at: Optional[float] = None
        self._refs: Optional[Set[str]] = None
        self._refs_loaded = False
        # OI-3649: the project's quiet time and one commit-date read per head.
        self.quiet_minutes = 0
        self.skip_drafts = False
        self.after_gate = ""
        self.required_ci: Optional[obligation_after_ci.RequiredCI] = None
        self._commit_dates: Dict[str, Any] = {}
        # The tick's per-obligation fallback cap (OI-2459 round 2). Carried by
        # the snapshot because the snapshot IS the tick's GitHub context.
        self.fallback = _FallbackBudget()
        # OI-2461: the cap on live reads that confirm a snapshot-derived fact
        # before a terminal booking. Same carrier, same reason.
        self.live_confirms = _FallbackBudget(
            limit=_LIVE_CONFIRM_CAP_PER_TICK, label="live-confirm",
        )

    def prs(self) -> Optional[List[Dict[str, Any]]]:
        """The newest PRs (all states); None when the call itself failed."""
        if not self._prs_loaded:
            self._prs_loaded = True
            data = forge.in_state(
                "all", "number,state,headRefName,headRefOid,isDraft", str(_PR_SNAPSHOT_LIMIT),
                run=_gh_json, owner_repo=self.owner_repo,
            )
            # Monotonic: the age of the PR data, for the launch guard below.
            self._prs_fetched_at = time.monotonic()
            if isinstance(data, list):
                self._prs = data
                self._prs_suspect = len(data) >= _PR_SNAPSHOT_LIMIT
        return self._prs

    def prs_age_seconds(self) -> Optional[float]:
        """Seconds since the PR list was fetched; None when it was never fetched.

        An unfetched snapshot answers with a read that fetches NOW, so it
        counts as fresh — the caller's read *is* the fetch.
        """
        if not self._prs_loaded or self._prs_fetched_at is None:
            return None
        return time.monotonic() - self._prs_fetched_at

    def pr_by_number(self, pr_number: int) -> Optional[Dict[str, Any]]:
        """The PR row for ``pr_number`` when the snapshot holds it, else None.

        None means "the snapshot cannot answer" (failed fetch, or a PR older
        than the newest L) — the caller falls back to today's single call, so
        absence is never mistaken for the answer.
        """
        prs = self.prs()
        if not isinstance(prs, list):
            return None
        for pr in prs:
            if isinstance(pr, dict) and pr.get("number") == pr_number:
                return pr
        return None

    def head_lookup(self, branch: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """``(known, pr)`` for the PR whose head branch is ``branch``.

        ``known`` is False when the snapshot cannot answer (failed fetch, or a
        list that hit L and does not contain the branch) — the caller must fall
        back to today's single call. ``known`` True with ``pr`` None is a
        definite "no PR": only a complete list can say that.
        """
        prs = self.prs()
        if not isinstance(prs, list):
            return False, None
        for pr in prs:
            if isinstance(pr, dict) and pr.get("headRefName") == branch:
                return True, pr
        if self._prs_suspect:
            return False, None
        return True, None

    def commit_date(self, sha: str) -> Any:
        """The committer date of ``sha``; None (one WARNING) when unusable, DEFERRED on a rate limit."""
        if sha not in self._commit_dates:
            data = None
            if not self.fallback.limit_named:
                data = forge.commit(sha, repo=self.owner_repo, run=_gh_json, budget=self.fallback)
            if data is None and self.fallback.limit_named:
                self.fallback.skipped += 1
                return DEFERRED
            self._commit_dates[sha] = _parse_commit_date(data, sha)
        return self._commit_dates[sha]

    def branch_refs(self) -> Optional[Set[str]]:
        """Every ``refs/heads/dispatch/*`` ref on GitHub; None when the call failed.

        ``gh api --paginate`` follows the Link pages to exhaustion, so a
        successful listing is complete — there is no truncation state to
        account for, unlike the PR list's ``--limit``.
        """
        if not self._refs_loaded:
            self._refs_loaded = True
            data = forge.branches_under("dispatch/", repo=self.owner_repo, run=_gh_json, owner_repo=None)
            refs: Set[str] = set()
            if isinstance(data, list):
                # ``--slurp`` yields an array of pages; a single page may come
                # back as the bare array. Flatten both shapes.
                stack: List[Any] = list(data)
                while stack:
                    item = stack.pop()
                    if isinstance(item, list):
                        stack.extend(item)
                    elif isinstance(item, dict) and isinstance(item.get("ref"), str):
                        refs.add(item["ref"])
                self._refs = refs
        return self._refs


def _utc_now() -> Any:
    from datetime import datetime, timezone  # noqa: PLC0415

    return datetime.now(timezone.utc)


def _parse_commit_date(data: Any, sha: str) -> Any:
    """``commit.committer.date`` as an aware datetime in the past, else None with a WARNING."""
    from datetime import datetime  # noqa: PLC0415

    try:
        text = data["commit"]["committer"]["date"]
        date = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if date.tzinfo is None:
            raise ValueError("no time zone")
        if date > _utc_now():
            raise ValueError("date in the future")
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        _LOG.warning(
            "gate_obligation_runner: no usable commit date for %s (%s: %s) — the review "
            "starts without a quiet wait", sha[:8], type(exc).__name__, exc,
        )
        return None
    return date


def _read_project_setting(state_dir: Path, key: str) -> str:
    """``key`` for the project whose store is ``state_dir``; ValueError when a layer is unreadable."""
    resolver, project_id = None, None
    if config_runtime.autowire(state_dir=state_dir):
        resolver, project_id = config_runtime.strict_resolver()
    value, source = config_registry.resolve_with_source(
        key, project_id, resolver, use_default_resolver=False, strict_resolver=True,
    )
    if source in config_registry.ERROR_SOURCES:
        raise ValueError(source)
    return value


def _read_switch(state_dir: Path, key: str, when_off: str) -> bool:
    """Whether ``key`` is on; unusable counts as off, so a broken setting never holds a review back."""
    try:
        value = str(_read_project_setting(state_dir, key)).strip().lower()
        if value not in ("1", "true", "yes", "on", "0", "false", "no", "off", ""):
            raise ValueError(f"not a boolean: {value!r}")
    except (TypeError, ValueError) as exc:
        _LOG.warning("gate_obligation_runner: %s unusable (%s), %s", key, exc, when_off)
        return False
    return value in ("1", "true", "yes", "on")


def _read_quiet_minutes(state_dir: Path) -> int:
    """The quiet time of the project whose store is ``state_dir``; unusable counts as 0."""
    try:
        return int(_read_project_setting(state_dir, _QUIET_MINUTES_KEY))
    except (TypeError, ValueError) as exc:
        _LOG.warning("gate_obligation_runner: %s unusable (%s), no quiet wait", _QUIET_MINUTES_KEY, exc)
        return 0


def _quiet_wait_decision(
    pr_number: Optional[int], snapshot: Optional[_GithubSnapshot],
) -> Optional[Dict[str, Any]]:
    """A deferral while the PR head is younger than the quiet time, else None (OI-3649)."""
    if snapshot is None or snapshot.quiet_minutes <= 0:
        return None
    sha = _pr_head_sha_for_gate(pr_number, snapshot)
    if sha is DEFERRED:
        return _deferred_decision(f"PR #{pr_number} head lookup skipped by the fallback budget")
    if not sha:
        _LOG.warning("gate_obligation_runner: PR #%s head unknown, no quiet wait", pr_number)
    date = snapshot.commit_date(sha) if sha else None
    if date is DEFERRED:
        return {**_deferred_decision(
            f"PR #{pr_number} head {sha[:8]} has no commit date: GitHub refused on its rate "
            f"limit, the review waits for the next tick ({_QUIET_MINUTES_KEY})"
        ), "quiet_wait": True}
    age_seconds = (_utc_now() - date).total_seconds() if date else None
    if age_seconds is None or age_seconds >= snapshot.quiet_minutes * 60:
        return None
    return {**_deferred_decision(
        f"PR #{pr_number} head {sha[:8]} is {int(age_seconds // 60)} minutes old, younger "
        f"than the quiet time of {snapshot.quiet_minutes} minutes ({_QUIET_MINUTES_KEY})"
    ), "quiet_wait": True}


def _draft_wait_decision(
    pr_number: Optional[int], snapshot: Optional[_GithubSnapshot],
) -> Optional[Dict[str, Any]]:
    """A deferral while the snapshot says the PR is a draft, else None (item 18)."""
    if snapshot is None or not snapshot.skip_drafts:
        return None
    row = snapshot.pr_by_number(pr_number)
    if not row or row.get("isDraft") is not True:
        return None
    head = str(row.get("headRefOid") or "unknown")[:8]
    return {**_deferred_decision(
        f"PR #{pr_number} head {head} is a draft: the review waits until "
        f"`gh pr ready {pr_number}` ({_SKIP_DRAFTS_KEY})"
    ), "draft_wait": True}


def _ci_wait_decision(
    gate: str, pr_number: Optional[int], snapshot: Optional[_GithubSnapshot], head: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """A deferral while a required check of ``head`` (default: the snapshot's) blocks, else None (item 21)."""
    if snapshot is None or snapshot.required_ci is None:
        return None
    from review_seats import review_peer_gates  # noqa: PLC0415

    if gate not in review_peer_gates():
        return None
    if head is None:
        head = _as_sha(_pr_head_sha_for_gate(pr_number, snapshot))
    text = snapshot.required_ci.wait_text(pr_number, head)
    return {**_deferred_decision(text), "ci_wait": True} if text else None


def _after_gate_wait_decision(
    dispatch_id: str, gate: str, pr_number: Optional[int], result_index: GateResultIndex,
    snapshot: Optional[_GithubSnapshot],
) -> Optional[Dict[str, Any]]:
    """A deferral while the named gate has no pass on the live head, else None (item 19)."""
    if snapshot is None or not obligation_after_gate.must_wait_for(snapshot.after_gate, gate):
        return None
    named = snapshot.after_gate
    lookup = _fulfilling_result(result_index, dispatch_id, named, pr_number=pr_number, snapshot=snapshot)
    if lookup["kind"] == "found" and _gate_is_pass(lookup["entry"][1])[0]:
        return None
    head = _as_sha(_pr_head_sha_for_gate(pr_number, snapshot))
    exhausted = next((record for _path, record in result_index.by_pr.get((pr_number, named), [])
                      if record.get("status") == no_reader_left.CHAIN_EXHAUSTED), None)
    return {**_deferred_decision(
        obligation_after_gate.wait_text(named, pr_number, head, lookup, exhausted)), "after_gate_wait": True}


def _new_github_snapshot(owner_repo: Optional[str]) -> Optional[_GithubSnapshot]:
    """This tick's snapshot, or None when no owner/repo resolves (no gh either)."""
    return _GithubSnapshot(owner_repo) if owner_repo else None


def _launch_head_snapshot(
    snapshot: Optional[_GithubSnapshot],
) -> Optional[_GithubSnapshot]:
    """The snapshot as a PRE-RUN head baseline, or None when it is too old.

    A tick runs gates one after the other (minutes each), so a snapshot taken
    at the start is minutes old by the third launch. A stale pre-run baseline
    is not harmless: :func:`fulfill_obligation` compares the post-run head
    with it to detect a push that landed mid-run, and any comparison against a
    baseline that was already wrong can book a verdict about superseded code.
    Only while the PR data is younger than
    ``_LAUNCH_HEAD_SNAPSHOT_MAX_AGE_SECONDS`` is it a safe baseline; older, the
    launch reads the live head once (the same single call the post-run
    resolution makes). An unfetched snapshot counts as fresh: the read that
    follows is itself the fetch.

    State and branch lookups that merely decide retire/pending do NOT go
    through this guard — they keep the snapshot, because a change mid-tick is
    seen on the next tick and ``None`` stays a wait (OI-1388).
    """
    if snapshot is None:
        return None
    age = snapshot.prs_age_seconds()
    if age is None or age <= _LAUNCH_HEAD_SNAPSHOT_MAX_AGE_SECONDS:
        return snapshot
    return None


def _tick_github_context(
    state_dir: Path,
) -> Tuple[Optional[str], Optional[_GithubSnapshot]]:
    """The tick's ``(owner/repo, snapshot)``, resolved once (OI-2459).

    ``owner_repo`` is also what the read-only diagnostics at the end of
    :func:`run` need; the snapshot is None exactly when no GitHub repo
    resolves, in which case every lookup keeps today's unresolvable path.
    """
    owner_repo = _resolve_github_owner_repo(state_dir)
    snapshot = _new_github_snapshot(owner_repo)
    if snapshot is not None:
        snapshot.quiet_minutes = _read_quiet_minutes(state_dir)
        snapshot.skip_drafts = _read_switch(state_dir, _SKIP_DRAFTS_KEY, "drafts are reviewed")
        snapshot.after_gate = obligation_after_gate.named_gate(
            lambda: _read_project_setting(state_dir, obligation_after_gate.AFTER_GATE_KEY))
        if _read_switch(state_dir, obligation_after_ci.AFTER_CI_KEY, "no review waits for CI"):
            snapshot.required_ci = obligation_after_ci.RequiredCI(
                lambda: (_resolve_github_checkout(state_dir) or (None,))[0])
    return owner_repo, snapshot


def _pr_from_github(
    dispatch_id: str, owner_repo: str, snapshot: Optional[_GithubSnapshot] = None,
) -> Any:
    """Find the open/merged PR whose head branch is dispatch/<dispatch_id>.

    OI-2459: reads the tick's snapshot first. A complete snapshot answers
    definitively (found or genuinely no PR); a failed/suspect one falls back to
    today's single ``gh pr list --head`` call, capped by the tick's fallback
    budget. OI-2461: a skipped fallback answers :data:`DEFERRED` — the caller
    defers the obligation rather than reading the skip as "no PR yet".
    """
    snap = _snapshot_for(snapshot, owner_repo)
    if snap is not None:
        known, pr = snap.head_lookup(f"dispatch/{dispatch_id}")
        if known:
            number = pr.get("number") if isinstance(pr, dict) else None
            return number if isinstance(number, int) else None
    budget = _fallback_budget(snapshot)
    if budget is not None and not budget.consume():
        return DEFERRED
    data = forge.newest_of_branch(
        f"dispatch/{dispatch_id}", "number", "1", run=_gh_json, owner_repo=owner_repo, budget=budget,
    )
    if isinstance(data, list) and data:
        number = data[0].get("number")
        if isinstance(number, int):
            return number
    return None


def _branch_from_github(
    pr_number: int, owner_repo: str, snapshot: Optional[_GithubSnapshot] = None,
) -> Any:
    """The PR's head branch; answered from the snapshot when it holds the PR.

    OI-2461: a skipped fallback answers :data:`DEFERRED`. This is not a
    booking fact (it only names the branch on the obligation record), so the
    caller degrades to ``dispatch/<dispatch_id>`` exactly as it does for an
    unknown answer.
    """
    snap = _snapshot_for(snapshot, owner_repo)
    if snap is not None:
        pr = snap.pr_by_number(pr_number)
        branch = pr.get("headRefName") if isinstance(pr, dict) else None
        if isinstance(branch, str) and branch.strip():
            return branch.strip()
    budget = _fallback_budget(snapshot)
    if budget is not None and not budget.consume():
        return DEFERRED
    data = forge.change(pr_number, "headRefName", run=_gh_json, owner_repo=owner_repo, budget=budget)
    if isinstance(data, dict):
        branch = data.get("headRefName")
        if isinstance(branch, str) and branch.strip():
            return branch.strip()
    return None


def _branch_exists_on_github(
    dispatch_id: str, owner_repo: str, snapshot: Optional[_GithubSnapshot] = None,
) -> Any:
    """Whether ``dispatch/<dispatch_id>`` still exists as a head ref on GitHub.

    Returns ``True``/``False`` on a definite answer, ``None`` when it cannot be
    determined (gh missing, timeout, network error, or any non-404 failure),
    and :data:`DEFERRED` when the tick's fallback budget skipped the call
    (OI-2461). OI-1388: a caller may only treat ``False`` as "the dispatch
    died without a PR" — ``None`` must stay a wait, never a retirement, so a
    transient gh hiccup can never close an obligation on ambiguous evidence;
    ``DEFERRED`` is a wait too, but a distinct one (nothing was asked).

    OI-2459: a successful per-tick listing (``dispatch/*`` refs, fetched once
    by :class:`_GithubSnapshot`) answers membership directly. A FAILED listing
    falls through to today's single REST call, which keeps its 404-versus-other
    split — so ``None`` still means "unknown, wait" and never retires. The
    single call is a per-obligation fallback and runs under the tick's
    fallback budget.
    """
    snap = _snapshot_for(snapshot, owner_repo)
    if snap is not None:
        refs = snap.branch_refs()
        if refs is not None:
            return f"{_DISPATCH_REF_PREFIX}{dispatch_id}" in refs
    if shutil.which("gh") is None:
        return None
    budget = _fallback_budget(snapshot)
    if budget is not None and not budget.consume():
        return DEFERRED
    branch = f"dispatch/{dispatch_id}"
    try:
        proc = forge.branch(branch, repo=owner_repo, timeout=_GH_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        _LOG.debug("branch existence check failed for %s: %s", branch, exc)
        return None
    if proc.returncode == 0:
        return True
    if budget is not None and _is_rate_limit_failure(proc.stdout, proc.stderr):
        budget.note_rate_limit(proc.stdout, proc.stderr)
    combined = f"{proc.stdout}\n{proc.stderr}"
    if "404" in combined or "Not Found" in combined:
        return False
    _LOG.debug(
        "branch existence check for %s returned an unrecognised failure "
        "(rc=%s) — treating as unknown, not gone: %s",
        branch, proc.returncode, combined.strip(),
    )
    return None


# ---------------------------------------------------------------------------
# OI-1532: is this dispatch still RUNNING?
# ---------------------------------------------------------------------------
#
# ``_branch_exists_on_github`` returns ``False`` for two states this runner used
# to fold into one: "the branch existed and was deleted" (the dispatch is dead)
# and "the branch was never pushed because the dispatch is still in flight" (it
# is alive). Retiring on the second is the defect this dispatch fixes.
#
# The discriminator that splits them is the occupancy lock
# ``<state_dir>/dispatch_worktree_claims/<safe_id>.occupancy`` — an fcntl.flock
# on an OPEN FILE DESCRIPTION whose holder the KERNEL releases the instant its
# process exits (scripts/lib/dispatch_worktree_isolation.py:502-520). A
# non-blocking flock against that file answers "is a live process still holding
# this dispatch" hard, with no timer and no gh call.
#
# Three-valued on purpose (OI-1532, mirroring the three-valued
# ``_branch_exists_on_github``): True (alive), False (dead), None (liveness
# could not be measured — a THIRD answer, never a silent default for either of
# the other two). ``None`` can mean the lock file does not exist at all (the
# dispatch never created a worktree — e.g. a dry-run, a hand-registered
# obligation, or a lane that does not use occupancy locks) OR that the probe
# itself failed; the caller must treat both as "unmeasured" and choose the safe
# side (do not retire), visibly.
#
# The lock is per-OPEN-FILE-DESCRIPTION, not per-process: a probe that takes the
# lock in the same process that already holds it would measure itself. This
# function opens its OWN file descriptor and asks for LOCK_SH | LOCK_NB, which a
# holder's LOCK_EX blocks — it never re-enters the holder's own description, so
# it is safe to call from any process, including the one that dispatched (a
# dispatch's worker runs in a different process than this runner anyway).
_DISPATCH_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_-]")
_DISPATCH_MAX_SAFE_ID_LEN = 60


def _sanitize_dispatch_id_local(dispatch_id: str) -> str:
    """Mirror ``dispatch_worktree_isolation._sanitize_dispatch_id``.

    The runner stays a lightweight stdlib script and must not import that
    module (same contract as ``_owner_repo_from_remote_url`` mirroring
    ``chain_origin_anchor``). The regex and length cap are copied verbatim so
    the safe id this computes matches the one the isolation layer wrote the
    occupancy lock under — a drift here would probe a non-existent file and
    silently read ``None`` (unmeasured) for a dispatch that is in fact alive.
    """
    return _DISPATCH_UNSAFE_RE.sub("-", dispatch_id or "")[:_DISPATCH_MAX_SAFE_ID_LEN]


def _occupancy_lock_path(state_dir: Path, dispatch_id: str) -> Path:
    """Resolve the occupancy lock file for ``dispatch_id`` under ``state_dir``.

    The claim registry lives at ``<data_dir>/state/dispatch_worktree_claims``
    (ADR-026 SSOT, see ``dispatch_worktree_isolation._claim_dir``). The runner's
    ``state_dir`` IS that ``<data_dir>/state``, so the lock file is
    ``<state_dir>/dispatch_worktree_claims/<safe_id>.occupancy``.
    """
    safe_id = _sanitize_dispatch_id_local(dispatch_id)
    return Path(state_dir) / "dispatch_worktree_claims" / f"{safe_id}.occupancy"


def _dispatch_is_live(state_dir: Path, dispatch_id: str) -> Optional[bool]:
    """Whether a live process is still holding the dispatch's worktree.

    Returns ``True`` when another live process holds the occupancy lock (a
    running dispatch that has not pushed its branch yet), ``False`` when the
    lock file exists but no process holds it (the dispatch ended and its lock
    was released, or the holder crashed and the kernel freed the lock), and
    ``None`` when liveness could not be measured: the lock file does not exist
    (no worktree was ever created for this dispatch) or the probe itself raised.

    OI-1532: the caller must treat ``None`` as a THIRD state — "do not know" —
    never as ``False`` ("dead"). Retiring on ``None`` would reintroduce the
    exact defect retiring on ``branch_exists is False`` had for a live
    dispatch. See :func:`_pre_execution_decision`.
    """
    lock_path = _occupancy_lock_path(state_dir, dispatch_id)
    try:
        # O_EXCL semantics do not apply here — the isolation layer creates the
        # file with open(..., "a") before flock-ing it, so a missing file means
        # no worktree was ever claimed for this dispatch. Do NOT create it: a
        # probe that fabricates the lock file would mask a real "never created"
        # state and could interfere with a dispatch that creates one later.
        if not lock_path.exists():
            return None
        fh = open(lock_path, "a")
    except OSError as exc:
        _LOG.debug(
            "occupancy probe could not open %s for %s: %s — treating as "
            "unmeasured, not dead",
            lock_path, dispatch_id, exc,
        )
        return None
    try:
        # LOCK_SH | LOCK_NB: a shared, non-blocking request. A holder's LOCK_EX
        # blocks this (BlockingIOError => a live holder => True); success means
        # no holder holds it (the dispatch is not running => False). We release
        # immediately so this probe never interferes with a future holder.
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        # We acquired the shared lock — no exclusive holder exists. Release it.
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False
    except OSError as exc:
        _LOG.debug(
            "occupancy probe flock failed for %s: %s — treating as "
            "unmeasured, not dead",
            lock_path, exc,
        )
        return None
    finally:
        try:
            fh.close()
        except OSError:
            pass


def _pr_state_from_github(
    pr_number: int, owner_repo: str, snapshot: Optional[_GithubSnapshot] = None,
) -> Any:
    """Whether a resolved PR is ``OPEN``, ``MERGED``, or ``CLOSED`` on GitHub.

    OI-1508: the RESOLVED branch of :func:`_pre_execution_decision` knows a
    PR number but nothing about its live disposition — measuring it here is
    the read-only ``gh pr view <n> --json state`` call that the RESOLVED
    branch was missing entirely, unconditionally treating every resolved PR
    as still open and re-attempting the gate on it.

    Returns the state string on a definite answer, ``None`` when it cannot
    be determined (gh missing, timeout, network error, or an unrecognised
    response) — mirrors :func:`_branch_exists_on_github`: a caller may only
    retire on a definite ``MERGED``/``CLOSED``, never on ``None`` (OI-1388:
    ambiguous evidence must never close an obligation).

    OI-2459: answered from the tick's snapshot when it holds the PR; a failed
    or non-covering snapshot keeps today's single ``gh pr view`` call, capped
    by the tick's fallback budget. OI-2461: a skipped fallback answers
    :data:`DEFERRED` — a wait with no write, never a retirement and never an
    attempt (the skip is not a failure).
    """
    snap = _snapshot_for(snapshot, owner_repo)
    if snap is not None:
        pr = snap.pr_by_number(pr_number)
        state = pr.get("state") if isinstance(pr, dict) else None
        if isinstance(state, str) and state.strip():
            return state.strip().upper()
    budget = _fallback_budget(snapshot)
    if budget is not None and not budget.consume():
        return DEFERRED
    data = forge.change(pr_number, "state", run=_gh_json, owner_repo=owner_repo, budget=budget)
    if isinstance(data, dict):
        state = data.get("state")
        if isinstance(state, str) and state.strip():
            return state.strip().upper()
    return None


def _owner_repo_from_remote_url(url: str) -> Optional[str]:
    """Derive ``owner/repo`` from a GitHub remote URL (https or ssh form).

    Mirrors the regex in ``chain_origin_anchor._owner_repo_from_remote``; the
    runner stays a lightweight stdlib script and must not import that module.
    Returns None for any non-GitHub URL — including a local-filesystem origin,
    which is a release/install artifact, never a project identity (OI-1253).
    """
    match = re.search(r"github\.com[:/]+([^/]+)/(.+?)(?:\.git)?/?$", url.strip())
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def _git_remote_origin(project_root: Path) -> Optional[str]:
    """Return the ``origin`` remote URL for ``project_root``, or None."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout.strip()


def _resolve_github_owner_repo(state_dir: Path) -> Optional[str]:
    """The GitHub ``owner/repo`` of :func:`_resolve_github_checkout`, or None."""
    found = _resolve_github_checkout(state_dir)
    return found[1] if found else None


def _resolve_github_checkout(state_dir: Path) -> Optional[Tuple[Path, str]]:
    """Resolve the checkout and GitHub ``owner/repo`` whose PRs this runner's obligations live in.

    CWD-independent on purpose: ``gh`` must never infer the repo from the
    ambient cwd, because a central install's cwd is the install tree (its origin
    is a release-time temp checkout). Resolution order:

      1. The checkout registered for the runner's project_id
         (``~/.vnx/projects.json``) — its ``origin`` remote is the project's
         real GitHub URL, even when the runner runs from ``$VNX_HOME``.
      2. The current working directory — only as a convenience fallback for a
         dev checkout run from within the repo. A local-path origin never
         matches, so this fallback cannot fabricate an owner/repo from an
         install's temp checkout.

    Returns None when neither source yields a GitHub remote — the caller turns
    that into the distinct, loud ``unresolvable`` state, never a silent wait.
    """
    import vnx_paths  # noqa: PLC0415

    pid = (
        vnx_paths.project_id_from_state_dir(state_dir)
        or (os.environ.get("VNX_PROJECT_ID") or "").strip()
    )
    candidates: List[Path] = []
    if pid:
        checkout = _project_checkout_path(pid)
        if checkout is not None:
            candidates.append(checkout)
    candidates.append(Path.cwd().resolve())

    for root in candidates:
        url = _git_remote_origin(root)
        if not url:
            continue
        owner_repo = _owner_repo_from_remote_url(url)
        if owner_repo:
            return root, owner_repo
    return None


def _pr_from_registration(state_dir: Path, record: Dict[str, Any]) -> Optional[int]:
    """The PR the dispatch registration names, or None (OI-1751).

    In order: the stamped ``pr_number``, the door-registered spec ``pr_id``
    (records that predate the stamp carry only that), then the receipt
    pipeline's ``dispatch_metadata``. Only a positive int or a PR-shaped pr_id
    counts; the ``dispatch/<id>`` branch is the caller's fallback, never the link.
    """
    pr_number = record.get("pr_number")
    if isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0:
        return pr_number
    pr_id = record.get("pr_id")
    from_pr_id = pr_number_from_pr_id(pr_id) if isinstance(pr_id, str) else None
    if from_pr_id:
        return from_pr_id
    dispatch_id = str(record.get("dispatch_id") or "")
    return _pr_from_dispatch_metadata(state_dir, dispatch_id) if dispatch_id else None


def _pr_from_gate_requests(state_dir: Path, dispatch_id: str) -> Optional[int]:
    """One unambiguous builder PR in this project's requests; warn on bad files."""
    numbers: Set[int] = set()
    for path in sorted((Path(state_dir) / "review_gates" / "requests").glob("*.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request is not an object")
            builder = request.get("builder_vendor", {})
            if not isinstance(builder, dict):
                raise ValueError("builder_vendor is not an object")
            if builder.get("dispatch_id") != dispatch_id:
                continue
            number = request.get("pr_number")
            if type(number) is not int or number <= 0:
                raise ValueError("pr_number is not a positive integer")
        except (OSError, ValueError) as exc:
            _LOG.warning("skipping review-gate request %s: %s", path, exc)
            continue
        numbers.add(number)
    if len(numbers) > 1:
        _LOG.warning("conflicting review-gate request PR numbers for %s: %s", dispatch_id, sorted(numbers))
        return None
    return next(iter(numbers), None)


def _pr_resolution_from_gate_request(
    state_dir: Path, dispatch_id: str, owner_repo: str, snapshot: Optional[_GithubSnapshot],
) -> Optional[PrResolution]:
    """Accept only a live OPEN PR; unknown/deferred state must block retirement."""
    number = _pr_from_gate_requests(state_dir, dispatch_id)
    if number is None:
        return None
    if _snapshot_pr_state(number, _snapshot_for(snapshot, owner_repo)) is not None:
        state = _confirm_pr_state_live(number, owner_repo, snapshot)
    else:
        state = _pr_state_from_github(number, owner_repo, snapshot=snapshot)
    if state == "OPEN":
        return PrResolution(RESOLUTION_RESOLVED, pr_number=number, owner_repo=owner_repo)
    if state in ("MERGED", "CLOSED"):
        return None
    status = RESOLUTION_DEFERRED if state is DEFERRED else RESOLUTION_UNRESOLVABLE
    return PrResolution(status, owner_repo=owner_repo, reason=(
        f"review-gate request PR #{number} state lookup "
        + ("deferred to the next tick (budget)" if state is DEFERRED else "could not confirm an open PR")
    ))


def resolve_pr_number(
    state_dir: Path, record: Dict[str, Any], snapshot: Optional[_GithubSnapshot] = None,
) -> PrResolution:
    """Resolve the obligation's PR number from every available source.

    Returns a :class:`PrResolution` carrying one of four statuses so the caller
    can record the distinction in the obligation's state:

      - ``resolved``   — a PR number is known (registration, builder gate
                         request, then the ``dispatch/<id>`` head on GitHub).
      - ``awaiting``   — the repo resolves and ``gh`` works, but no PR exists yet
                         for the head branch: a genuine wait, stays ``pending``.
      - ``unresolvable`` — the environment is wrong (no GitHub owner/repo, no
                         checkout, gh missing), or a request PR's state is
                         unknown: a fault, recorded distinctly.
      - ``deferred``   — a lookup was skipped by the tick's GitHub budget.
    """
    from_registration = _pr_from_registration(state_dir, record)
    if from_registration:
        return PrResolution(RESOLUTION_RESOLVED, pr_number=from_registration)
    dispatch_id = str(record.get("dispatch_id") or "")
    if not dispatch_id:
        return PrResolution(
            RESOLUTION_UNRESOLVABLE,
            reason="obligation has no dispatch_id to resolve a PR for",
        )
    owner_repo = _resolve_github_owner_repo(state_dir)
    if not owner_repo:
        return PrResolution(
            RESOLUTION_UNRESOLVABLE,
            reason=(
                "cannot resolve a GitHub owner/repo for this runner: the "
                "project checkout is not registered (~/.vnx/projects.json) and "
                "no GitHub 'origin' remote resolves from the checkout or cwd. "
                "gh would otherwise infer the repo from the ambient cwd, which "
                "for a central install is a release-time temp checkout (OI-1253)"
            ),
        )
    from_request = _pr_resolution_from_gate_request(state_dir, dispatch_id, owner_repo, snapshot)
    if from_request is not None:
        return from_request
    _LOG.info(
        "no dispatch registration or gate request resolves a PR for %s; falling back to head branch dispatch/%s",
        dispatch_id, dispatch_id,
    )
    from_github = _pr_from_github(dispatch_id, owner_repo, snapshot=snapshot)
    if from_github is DEFERRED:
        # OI-2461: the tick had no budget for this lookup. Nothing was asked,
        # so nothing may be concluded — not "no PR yet", not a fault.
        return PrResolution(
            RESOLUTION_DEFERRED, owner_repo=owner_repo,
            reason=f"PR lookup for dispatch/{dispatch_id} deferred to the next tick (budget)",
        )
    if from_github:
        return PrResolution(
            RESOLUTION_RESOLVED, pr_number=from_github, owner_repo=owner_repo,
        )
    # OI-1388: no PR exists yet, but that reads as "not yet" forever unless we
    # also ask whether the dispatch could still produce one. A dead branch is
    # the one fact that answers that without a timer.
    branch_exists = _branch_exists_on_github(dispatch_id, owner_repo, snapshot=snapshot)
    if branch_exists is DEFERRED:
        return PrResolution(
            RESOLUTION_DEFERRED, owner_repo=owner_repo,
            reason=(
                f"branch-existence lookup for dispatch/{dispatch_id} deferred "
                "to the next tick (budget)"
            ),
        )
    # OI-1532: ``branch_exists is False`` folds two states into one. Before
    # retiring on it (the caller's temptation), split it with the occupancy
    # lock: a live holder means the dispatch is still running and has simply
    # not pushed yet. Probe only when the branch is gone — the other cases
    # (exists / unknown) never reach the retire branch, so liveness adds no
    # information there and probing it would be wasted work on every pending
    # obligation that still has a branch.
    dispatch_live: Optional[bool] = None
    if branch_exists is False:
        dispatch_live = _dispatch_is_live(state_dir, dispatch_id)
    return PrResolution(
        RESOLUTION_AWAITING,
        owner_repo=owner_repo,
        branch_exists=branch_exists,
        dispatch_live=dispatch_live,
        reason=f"no PR yet for head branch dispatch/{dispatch_id}",
    )


# ---------------------------------------------------------------------------
# OI-1751: PRs the obligation store can never see
# ---------------------------------------------------------------------------
#
# Every obligation this runner fulfils already exists as a file under
# ``review_gate_obligations`` before this module ever runs (registered at
# ``vnx dispatch`` time by ``gate_obligations.py``). The per-obligation loop
# in :func:`run` can therefore only ever act on a PR that ALREADY has an
# obligation — it structurally cannot notice a PR that never got one
# registered in the first place. ``resolve_pr_number`` above only answers
# "which PR belongs to this obligation", by matching the PR's head branch
# against ``dispatch/<dispatch_id>`` (or a ``pr_number`` a prior run already
# stamped on the record) — the inverse question, "which open PRs have NO
# obligation at all", was never asked anywhere. A PR on any other branch
# (``docs/...``, ``fix/...``, a hand-created branch) falls out of the
# review-gate stack with nothing to say so: measured live on mission-control,
# five poortruns in one day, none invoked the stack, because that day's PRs
# were named ``docs/`` and ``fix/``.
#
# :func:`_find_prs_without_obligation` closes the VISIBILITY gap: it lists
# every open PR and reports the ones matching NEITHER identifier an
# obligation can be looked up by. It is read-only and additive — it never
# mutates the obligation store, so it is safe to run on every invocation of
# :func:`run`, ``write=True`` or not, exactly like the existing
# :func:`_terminal_evidence_contradictions` full-store diagnostic it sits
# alongside. Decoupling obligation REGISTRATION itself from the branch name
# is a separate, larger change — registration happens before any PR exists,
# so there is no PR identifier to bind to yet at that point — and is filed as
# an open item with a concrete proposal rather than forced into this sweep.
#
# OI-1764 fix-forward (PR #1865 review): :func:`_stale_terminal_evidence`
# below needs this SAME open-PR list to scope its own sweep. The single
# ``gh pr list --state open`` call is now factored into :func:`_list_open_prs`
# and fetched ONCE per :func:`run` call, shared by both diagnostics — never a
# second network round-trip for the same question.

_OPEN_PR_LIST_LIMIT = 200


def _list_open_prs(owner_repo: str) -> Dict[str, Any]:
    """Fetch the open-PR list ONCE, shared by :func:`_find_prs_without_obligation`
    and :func:`_stale_terminal_evidence` (OI-1764 fix-forward) so :func:`run`
    never issues the same ``gh pr list --state open`` query twice.

    Returns ``{"prs": <list-or-None>, "suspect": <bool>}``.

    ``prs`` is ``None`` when the ``gh`` call itself failed (see
    :func:`_gh_json`: missing binary, timeout, non-zero exit, non-JSON) —
    never silently treated by a caller as "there are no open PRs then".

    ``suspect`` is ``True`` when the returned count hits the ``--limit`` cap
    exactly: the real open-PR count could be larger and this call has no way
    to say so (OI-1766) — a caller relying on completeness (like the
    stale-evidence sweep) must treat a suspect list as partial coverage, not
    as the whole truth.
    """
    open_prs = forge.in_state(
        "open", "number,headRefName", str(_OPEN_PR_LIST_LIMIT), run=_gh_json, owner_repo=owner_repo,
    )
    if not isinstance(open_prs, list):
        return {"prs": None, "suspect": True}
    return {"prs": open_prs, "suspect": len(open_prs) >= _OPEN_PR_LIST_LIMIT}


def _open_pr_lookup(owner_repo: Optional[str]) -> Dict[str, Any]:
    """The shared open-PR list, or "coverage undetermined" when no repo resolves.

    PR #1865 review: an unresolvable owner/repo must never read as
    ``{"prs": [], "suspect": False}`` — that is indistinguishable from
    "resolved, genuinely zero open PRs", and :func:`_stale_terminal_evidence`
    would silently read "not checked" as "checked, nothing found". It degrades
    to the same ``prs is None`` shape :func:`_list_open_prs` returns on an
    outright gh failure, with an ``owner_repo_unresolvable`` marker so the
    caller can name the real cause.
    """
    if not owner_repo:
        return {"prs": None, "suspect": True, "owner_repo_unresolvable": True}
    return _list_open_prs(owner_repo)


def _find_prs_without_obligation(
    open_prs: Optional[List[Dict[str, Any]]],
    obligations: List[Tuple[Path, Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Report every OPEN PR whose obligation cannot be found by either
    identifier :func:`resolve_pr_number` looks up by: a ``dispatch/<id>``
    head branch matching a KNOWN ``dispatch_id`` in ``obligations``, or a
    ``pr_number`` already stamped on a resolved obligation record.

    ``open_prs`` is the ``"prs"`` field of :func:`_list_open_prs`'s result —
    fetched ONCE by :func:`run` and shared with :func:`_stale_terminal_evidence`
    rather than this function issuing its own ``gh`` call.

    Returns ``[]`` (never raises) when ``open_prs`` is ``None`` (the shared
    ``gh`` query failed) — the same tolerant contract :func:`_gh_json`
    already gives every other caller in this module; a network hiccup here
    must never crash a run over a diagnostic sweep.
    """
    if not isinstance(open_prs, list):
        return []
    known_dispatch_ids = {
        str(record.get("dispatch_id") or path.stem) for path, record in obligations
    }
    known_pr_numbers = {
        record.get("pr_number")
        for _, record in obligations
        if isinstance(record.get("pr_number"), int)
    }
    prefix = "dispatch/"
    unlinked: List[Dict[str, Any]] = []
    for pr in open_prs:
        if not isinstance(pr, dict):
            continue
        number = pr.get("number")
        branch = pr.get("headRefName")
        if not isinstance(number, int) or not isinstance(branch, str) or not branch:
            continue
        if number in known_pr_numbers:
            continue
        if branch.startswith(prefix) and branch[len(prefix):] in known_dispatch_ids:
            continue
        unlinked.append({
            "pr_number": number,
            "branch": branch,
            "reason": (
                f"no review-gate obligation resolves to PR #{number} "
                f"(branch {branch!r}): the obligation store links a PR only "
                "via the dispatch/<dispatch_id> branch-name convention or a "
                "pr_number already stamped on a resolved obligation, and "
                "neither matched — this PR is invisible to the review-gate "
                "stack (OI-1751)"
            ),
        })
    return unlinked


def _report_prs_without_obligation(
    state_dir: Path, findings: List[Dict[str, Any]], write: bool,
) -> None:
    """LOUD log line (and, on a write run, audit entry) per unlinked open PR.

    Extracted from :func:`run` so the tick's function size stays inside the
    ratchet while OI-2459 round 2 adds its own end-of-tick step.
    """
    for finding in findings:
        _LOG.warning(
            "PR #%s (branch %s) carries no review-gate obligation: %s",
            finding["pr_number"], finding["branch"], finding["reason"],
        )
        if write:
            _audit_log_pr_without_obligation(state_dir, finding)


def _count_actions(outcomes: List[Dict[str, Any]]) -> Dict[str, int]:
    """The per-action tally of a tick's outcomes (``summary["action_counts"]``)."""
    counts: Dict[str, int] = {}
    for outcome in outcomes:
        action = outcome.get("action", "")
        counts[action] = counts.get(action, 0) + 1
    return counts


def _audit_log_pr_without_obligation(state_dir: Path, finding: Dict[str, Any]) -> None:
    """Append a LOUD entry to the repo's existing governance audit trail
    (``governance_audit.ndjson``) for a PR the obligation store cannot link
    to any dispatch (OI-1751).

    Mirrors :func:`_audit_log_provider_not_installed_removal`'s reuse of the
    SAME general-purpose trail rather than inventing a second one, and its
    best-effort tolerance: an audit-write failure must never hide (or
    unwind) the ``_LOG.warning`` the caller already emitted for this finding.
    """
    try:
        os.environ["VNX_DATA_DIR"] = str(Path(state_dir).parent)
        from governance_audit import log_enforcement  # noqa: PLC0415

        log_enforcement(
            check_name="pr_without_gate_obligation",
            level=1,
            result=False,
            context={"pr_number": finding["pr_number"], "branch": finding["branch"]},
            message=finding["reason"],
        )
    except Exception as exc:  # noqa: BLE001 — audit-write failure must not unwind the sweep
        _LOG.warning(
            "gate_obligation_runner: could not write governance_audit entry "
            "for PR #%s without obligation: %s", finding.get("pr_number"), exc,
        )


# ---------------------------------------------------------------------------
# Fulfilment
# ---------------------------------------------------------------------------


def _get_pr_head_sha_for_gate(pr_number: Optional[int]) -> str:
    """The PR's current GitHub head commit sha, for OI-1571 tak 3 sha-binding
    checks (:func:`_has_decided_evidence`).

    A thin wrapper around ``gate_recorder.get_pr_head_sha`` -- the SAME
    canonical source ``gate_executor._execute_requested_gates`` already uses
    for its own sha-binding check (OI-1307/B6: gh, never a local ``git
    rev-parse HEAD``, which would answer for the runner's own checkout, not
    the PR). A separate, module-level wrapper here (rather than a call
    inline) so tests can monkeypatch this runner's own resolution
    independently of gate_executor's identical call. Returns "" for a
    missing/invalid pr_number -- :func:`gate_executor._classify_sha_binding`
    already treats an empty sha on either side as ``unknown``, never a
    ``mismatch``.
    """
    if not isinstance(pr_number, int) or pr_number <= 0:
        return ""
    from gate_recorder import get_pr_head_sha  # noqa: PLC0415

    return get_pr_head_sha(pr_number)


def _pr_head_sha_for_gate(
    pr_number: Optional[int], snapshot: Optional[_GithubSnapshot] = None,
) -> Any:
    """The PR head sha, from the tick's snapshot when it holds the PR (OI-2459).

    Same answer as :func:`_get_pr_head_sha_for_gate` — that function is the
    canonical gh path and stays the fallback — but an ordinary tick answers it
    from the one PR snapshot instead of a ``gh pr view --json headRefOid`` per
    obligation. An empty snapshot answer (PR outside L, failed fetch) falls
    through to ONE fallback call under the tick's per-obligation budget;
    OI-2461: past the cap it answers :data:`DEFERRED` instead of ``""``, so a
    decision point can tell "the tick ran out of budget" from "gh said
    nothing" (a genuine failure, which stays the unknown sha). Callers where
    the head is NOT a booking fact collapse both through :func:`_as_sha`.
    The fallback remains the canonical ``_get_pr_head_sha_for_gate`` (tests
    and other callers patch THAT seam, and the merge door uses the same
    source); its stderr is swallowed by the recorder, so a rate limit there
    is not observable — the cap still bounds it, and every ``_gh_json``-based
    fallback reports rate limits to the same budget.

    The post-run head in :func:`fulfill_obligation` deliberately calls
    ``_get_pr_head_sha_for_gate`` directly: the head after a gate ran must be
    live, because the snapshot was taken before the run (OI-2459 round 2).
    """
    if isinstance(pr_number, int) and pr_number > 0 and snapshot is not None:
        sha = _snapshot_head_sha(pr_number, snapshot)
        if sha is not None:
            return sha
        if not snapshot.fallback.consume():
            return DEFERRED
    return _get_pr_head_sha_for_gate(pr_number)


def _flag_fast_fulfillment_if_evidence_predates_attempt(
    result_file: Path, gate: str, pr_number: int, dispatch_id: str,
) -> Optional[str]:
    """OI-1569 Klaar item 8: a fulfilment/failure booked from a result FILE
    that was not actually touched by this attempt is not provably a fresh
    run this cycle. A LOUD warning, never a new blocking mechanism — a
    dispatch with no new commits can legitimately reuse an already-current
    evidence file, and that must still fulfil — this only makes the shape
    VISIBLE (log line + returned detail for the outcome) so a silent
    stale-evidence fulfilment stays observable even if some future change
    reopens the hole the sha check in :func:`fulfill_obligation` closes.

    Returns None when the file is missing/unreadable or was touched
    recently enough (age < :data:`_FAST_FULFILLMENT_MTIME_THRESHOLD_SECONDS`)
    — the overwhelmingly common, unremarkable case.
    """
    try:
        mtime = result_file.stat().st_mtime
    except OSError:
        return None
    from datetime import datetime, timezone  # noqa: PLC0415

    age_seconds = datetime.now(timezone.utc).timestamp() - mtime
    if age_seconds < _FAST_FULFILLMENT_MTIME_THRESHOLD_SECONDS:
        return None
    detail = (
        f"{gate} fulfilment for PR #{pr_number} (dispatch {dispatch_id}) used "
        f"evidence whose file was last written {age_seconds:.0f}s before this "
        "attempt resolved — not provably a fresh run this cycle (OI-1569 Klaar item 8)"
    )
    _LOG.warning("gate_obligation_runner: %s", detail)
    return detail


def _build_manager(state_dir: Path):
    """Construct a ReviewGateManager pinned to the runner's state dir.

    ensure_env() only fills MISSING env keys, so pinning VNX_DATA_DIR /
    VNX_STATE_DIR before the import-time path resolution makes the manager
    write into exactly the store this runner was pointed at — never into an
    ambient default store.
    """
    state_dir = Path(state_dir)
    # VNX_STATE_DIR is honored directly by resolve_paths(); VNX_DATA_DIR only
    # via the explicit-override pair. Pin both so a runner pointed at store X
    # can never scatter request/result/report paths across an ambient store.
    os.environ["VNX_STATE_DIR"] = str(state_dir)
    os.environ["VNX_DATA_DIR"] = str(state_dir.parent)
    os.environ["VNX_DATA_DIR_EXPLICIT"] = "1"
    from review_gate_manager import ReviewGateManager  # noqa: PLC0415

    return ReviewGateManager()


def _record_loud_not_executable(
    state_dir: Path,
    *,
    gate: str,
    pr_number: int,
    dispatch_id: str,
    reason: str,
    reason_detail: str,
) -> Dict[str, Any]:
    """Write the loud request+result records for a gate that could not run."""
    from gate_recorder import record_not_executable  # noqa: PLC0415

    # The manager's own __init__ normally creates these, but we land here
    # precisely when the manager could not run — never let a missing dir turn
    # the loud failure path into a silent one.
    requests_dir = Path(state_dir) / "review_gates" / "requests"
    results_dir = Path(state_dir) / "review_gates" / "results"
    requests_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    request_payload: Dict[str, Any] = {
        "gate": gate,
        "pr_number": pr_number,
        "dispatch_id": dispatch_id,
        "mode": "per_pr",
        "origin": "gate_obligation_runner",
        "requested_at": utc_now_iso(),
    }
    return record_not_executable(
        gate=gate,
        pr_number=pr_number,
        pr_id="",
        reason=reason,
        reason_detail=reason_detail,
        request_payload=request_payload,
        requests_dir=requests_dir,
        results_dir=results_dir,
        state_dir=Path(state_dir),
    )


class GateResultIndex(NamedTuple):
    """Two views over ``review_gates/results``, built once per :func:`run` call.

    ``by_dispatch`` keys on ``(dispatch_id, gate)`` — the join that holds for
    a result THIS runner wrote itself (``manager.request_and_execute(...,
    dispatch_id=dispatch_id)`` stamps the obligation's own dispatch_id onto
    whatever it produces). AWAITING/UNRESOLVABLE obligations have no
    ``pr_number`` at all, so this is the only lookup available to them.

    ``by_pr`` keys on ``(pr_number, gate)`` — a gate result file is written
    one-per-(pr_number, gate) regardless of which poortrun produced it (the
    same convention :func:`_find_takeover_successor_evidence`'s docstring
    already documents via ``manager._result_path(gate, pr_number)``). OI-1612:
    this is the join a RESOLVED obligation (``pr_number`` already known)
    actually needs — its own ``dispatch_id`` almost never equals the
    dispatch_id a pre-existing result record carries, because that field
    records the POORTRUN that produced the result, not the build dispatch the
    obligation was declared for.
    """

    by_dispatch: Dict[Tuple[str, str], List[Tuple[Path, Dict[str, Any]]]]
    by_pr: Dict[Tuple[int, str], List[Tuple[Path, Dict[str, Any]]]]
    #: ``review_silence.BuildReceipts``, read lazily and once per run (OI-3660).
    builds: Any = None


def _build_receipts(state_dir: Path) -> Any:
    import review_silence  # noqa: PLC0415
    import vnx_paths  # noqa: PLC0415

    project_id = vnx_paths.project_id_from_state_dir(state_dir) or (os.environ.get("VNX_PROJECT_ID") or "").strip()
    return review_silence.BuildReceipts(Path(state_dir) / "t0_receipts.ndjson", project_id)


class ProviderNotInstalledSweepResult(NamedTuple):
    """Outcome of one :func:`_sweep_stale_provider_not_installed_results` call
    (golf Bx, D1 — codex findings on PR #1817, the PR that introduced the
    sweep itself).

    ``removed`` — filenames of records actually unlinked (unchanged OI-1663
    behaviour). ``unreadable`` — absolute paths of records the sweep could
    not even parse (``OSError``/``json.JSONDecodeError``). These are left ON
    DISK, never removed: a record that cannot be read cannot be verified
    against the narrow ``status=not_executable`` + ``reason=
    provider_not_installed`` predicate this sweep targets, and deleting on
    evidence the sweep never actually read could destroy a genuine gate
    verdict that merely failed to parse (a corrupt write, a write caught
    mid-flush) — the exact silent-outcome failure mode golf Bx exists to
    close, so each one is also logged loudly rather than folded into a bare
    ``continue``.
    """

    removed: List[str]
    unreadable: List[str]


def _audit_log_provider_not_installed_removal(
    state_dir: Path, entry: Path, record: Dict[str, Any],
) -> None:
    """Append a removal entry to the governance audit trail (ADR-005).

    ``entry.unlink()`` alone erases a governance record with nothing left
    behind to show it ever existed. This reuses the repo's EXISTING
    general-purpose governance audit trail
    (``scripts/lib/governance_audit.py`` → ``governance_audit.ndjson``)
    rather than introducing a new file: ``cleanup_orphan_gates.py`` already
    calls the identical ``log_enforcement`` for the same shape of action (a
    stale gate record cleaned up, logged under its own ``check_name``).
    ``gate_recorder.write_skip_rationale`` (``gate_execution_audit.ndjson``,
    GATE-9) was considered and rejected: its schema is a fixed
    ``provider_check`` block answering "why was this gate never requested",
    not "an existing record was deleted" — forcing this event through it
    would mean inventing fields that schema was never designed to carry.

    ``log_enforcement`` only stores a few fields as top-level plaintext
    (``pr_number``, ``dispatch_id``, ``message``) — everything else passed
    via ``context`` is HASHED, not kept in the clear (see
    ``governance_audit._context_hash``). The dispatch's minimum bar — path,
    gate, PR number, the reason the record carried, and why it was removed —
    is therefore put directly into ``message`` (always recoverable in
    plaintext from the audit line itself), with ``pr_number``/``dispatch_id``
    additionally carried as their own dedicated top-level fields.

    ``governance_audit._data_dir()`` resolves ``VNX_DATA_DIR`` from the
    AMBIENT environment, never from an argument. Pinning it here to this
    sweep's own ``state_dir`` mirrors ``_build_manager``'s identical pin
    a few hundred lines below — the same fix for the same class of bug: a
    store-scoped write must never depend on whatever ``VNX_DATA_DIR``
    happens to be set to elsewhere in the process (Codex Defense Checklist:
    state dir override must come from the explicit argument, never ambient
    env).

    Best-effort: an audit-write failure must never re-open the (already
    correct, already-completed) removal decision — logged loudly via
    ``_LOG.warning``, never raised, mirroring ``cleanup_orphan_gates.py``'s
    identical tolerance for this exact class of write.
    """
    try:
        os.environ["VNX_DATA_DIR"] = str(Path(state_dir).parent)
        from governance_audit import log_enforcement  # noqa: PLC0415

        dispatch_id = record.get("dispatch_id") or None
        pr_number = record.get("pr_number")
        context: Dict[str, Any] = {
            "path": str(entry),
            "gate": record.get("gate"),
            "reason": record.get("reason"),
        }
        if isinstance(pr_number, int):
            context["pr_number"] = pr_number
        log_enforcement(
            check_name="provider_not_installed_sweep",
            level=1,
            result=True,
            context=context,
            message=(
                f"removed stale provider_not_installed result {entry.name} "
                f"(path={entry}, gate={record.get('gate')!r}, "
                f"reason={record.get('reason')!r}): provider availability is "
                "an environment fact about whichever process wrote it, "
                "never PR evidence (OI-1469/OI-1663)"
            ),
            dispatch_id=dispatch_id,
        )
    except Exception as exc:  # noqa: BLE001 — audit-write failure must not unwind the sweep
        _LOG.warning(
            "gate_obligation_runner: could not write governance_audit entry "
            "for removed %s: %s", entry, exc,
        )


def _sweep_stale_provider_not_installed_results(
    state_dir: Path,
) -> ProviderNotInstalledSweepResult:
    """Remove every ``provider_not_installed`` result record on disk,
    regardless of which process wrote it (OI-1663).

    The OI-1469 cleanup inside :func:`fulfill_obligation` only removes a
    record THIS runner's own ``request_and_execute`` call just caused the
    engine to write, in the same process, in the same call — it has no way
    to see a record written by a SEPARATE process. Measured live on vnx-dev
    (2026-09-08): 97 ``provider_not_installed`` records survived on disk
    weeks after OI-1469 closed, including ``pr-1809-codex_gate.json`` and
    ``pr-1802-codex_gate.json`` (2026-09-07, golf-B PRs) and
    ``pr-1792-gemini_review.json`` (2026-09-06, no ``dispatch_id`` field at
    all). All three carry the signature of ``scripts/review_gate_manager.py``
    ``request-and-execute`` invoked directly — documented at
    ``templates/terminals/T0.md`` as T0's own PR-review-gate workflow ("PR
    review gate ... scripts/review_gate_manager.py request-and-execute (or
    scripts/t0_gate_enforcement.sh wrapper)") — a process this runner never
    shares state with.

    Deliberately narrow: only ``status == not_executable`` AND
    ``reason == "provider_not_installed"`` is removed, the exact same
    predicate OI-1469 already established as "never PR evidence, always an
    environment fact about whichever process wrote it" (see the
    ``test_runner_removes_provider_not_installed_result_record`` docstring).
    A decided pass/fail, or a ``not_executable`` for any OTHER reason (e.g.
    ``provider_disabled`` — a config decision, not an environment gap), is
    left untouched; the guard the request-time writer already goes through
    (``gate_recorder.write_result_guarded``) means a record that clears this
    predicate was never protecting real evidence in the first place.

    Called once per :func:`run`, over the WHOLE ``review_gates/results``
    directory — not scoped to this run's own obligations — so a stale record
    is swept on the very next launchd tick (900s) regardless of whether any
    obligation still references the PR it names. Returns a
    :class:`ProviderNotInstalledSweepResult` — ``removed`` filenames (empty
    when nothing was stale), each also logged loudly and given a matching
    ``governance_audit.ndjson`` entry (:func:`_audit_log_provider_not_installed_removal`,
    ADR-005) so a deleted governance record leaves a trace behind; and
    ``unreadable`` paths for anything the sweep could not even parse — never
    deleted, always logged loudly, never folded silently into the same
    ``continue`` a genuinely-uninteresting record takes (golf Bx, D1).
    """
    results_dir = Path(state_dir) / "review_gates" / "results"
    removed: List[str] = []
    unreadable: List[str] = []
    if not results_dir.is_dir():
        return ProviderNotInstalledSweepResult(removed=removed, unreadable=unreadable)
    for entry in sorted(results_dir.glob("*.json")):
        try:
            record = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            unreadable.append(str(entry))
            _LOG.warning(
                "gate_obligation_runner: could not read %s during the "
                "provider_not_installed sweep (%s) — leaving it in place; "
                "a record this sweep could not verify is never removed "
                "(golf Bx, D1)",
                entry, exc,
            )
            continue
        if not isinstance(record, dict):
            continue
        if record.get("status") != STATUS_NOT_EXECUTABLE:
            continue
        if record.get("reason") != "provider_not_installed":
            continue
        try:
            entry.unlink()
        except OSError as exc:
            _LOG.debug(
                "gate_obligation_runner: could not sweep stale provider_not_installed "
                "result %s: %s", entry, exc,
            )
            continue
        removed.append(entry.name)
        _LOG.warning(
            "gate_obligation_runner: swept stale provider_not_installed result %s "
            "written by another process — provider availability is an environment "
            "fact, never PR evidence (OI-1469/OI-1663)",
            entry.name,
        )
        _audit_log_provider_not_installed_removal(state_dir, entry, record)
    return ProviderNotInstalledSweepResult(removed=removed, unreadable=unreadable)


def _index_gate_results(state_dir: Path) -> GateResultIndex:
    """Index ``review_gates/results`` records by ``(dispatch_id, gate)`` AND
    by ``(pr_number, gate)`` — see :class:`GateResultIndex`.

    Built once per :func:`run` call so the OI-1388 evidence discriminator
    (defect 1) costs O(results) instead of O(obligations * results). A
    malformed/unreadable result file is skipped, never raised — the same
    tolerance :func:`fulfill_obligation` already applies when it reads a
    result file's status back after invoking a gate.

    OI-1612: a record is indexed by whichever key(s) it actually carries — a
    record with a ``pr_number`` but no ``dispatch_id`` (179 of 524, measured
    live) used to be skipped entirely; it now lands in ``by_pr`` even though
    ``by_dispatch`` has nothing for it. A record needs at least ``gate`` and
    one of ``dispatch_id``/``pr_number`` to be indexed at all.
    """
    results_dir = Path(state_dir) / "review_gates" / "results"
    by_dispatch: Dict[Tuple[str, str], List[Tuple[Path, Dict[str, Any]]]] = {}
    by_pr: Dict[Tuple[int, str], List[Tuple[Path, Dict[str, Any]]]] = {}
    if not results_dir.is_dir():
        return GateResultIndex(by_dispatch, by_pr, _build_receipts(state_dir))
    for entry in sorted(results_dir.glob("*.json")):
        try:
            record = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        gate = str(record.get("gate") or "")
        if not gate:
            continue
        dispatch_id = str(record.get("dispatch_id") or "")
        if dispatch_id:
            by_dispatch.setdefault((dispatch_id, gate), []).append((entry, record))
        pr_number = record.get("pr_number")
        if isinstance(pr_number, int):
            by_pr.setdefault((pr_number, gate), []).append((entry, record))
    return GateResultIndex(by_dispatch, by_pr, _build_receipts(state_dir))


# OI-1571 tak 3: four outcomes for "is this record usable evidence", never
# collapsed to a bare bool. A record can be structurally decided (complete
# evidence, on-disk report, a real pass/fail verdict) and STILL not count —
# because it is evidence about a DIFFERENT commit than the PR head, or
# because whether it is current or not cannot even be determined.
_EVIDENCE_NOT_DECIDED = "not_decided"
_EVIDENCE_USABLE = "usable"
_EVIDENCE_MISMATCH = "mismatch"
_EVIDENCE_UNKNOWN_SHA = "unknown_sha"


def _has_decided_evidence(record: Dict[str, Any], head_sha: str) -> Tuple[str, str]:
    """Classify whether ``record`` is USABLE evidence for the PR at ``head_sha``.

    "Complete evidence" mirrors ``gate_status.has_complete_evidence``
    (non-empty ``contract_hash`` AND ``report_path`` — the same bar
    ``closure_verifier`` enforces at merge time), plus an on-disk check that
    the report file the record points to still exists, plus (BETA3-C2) a
    DECIDED-verdict check: ``not_executable`` is never evidence regardless
    of what its evidence fields contain (the gate never ran), and neither is
    any other record that is not a decided pass/fail (incomplete,
    ``unavailable``, or unrecognised) — only :func:`gate_status.decided_verdict`
    returning ``"pass"`` or ``"fail"`` counts (OI-1943: a review rejection,
    ``completed`` plus blocking findings, is a ``"fail"``; its evidence bar is
    terminal plus populated fields, without the coverage clause). The sha
    binding below applies to a rejection exactly as to a pass.
    Any of these gaps returns :data:`_EVIDENCE_NOT_DECIDED`.

    OI-1571 tak 3: a record that clears every check above can still be
    evidence about ANOTHER commit -- measured live on PR #1719 (a glm_gate
    verdict from the day before, about a since-superseded head) and PR #1736
    (a codex_gate verdict left on disk by an earlier dispatch against the
    same PR, picked up unchanged by a later one). This function is the
    single place that decides that, via
    :func:`gate_executor._classify_sha_binding` -- the SAME function the
    merge door and the fresh-execution path already use, never a second sha
    comparison:

      - ``match``    -> :data:`_EVIDENCE_USABLE`: the ONLY outcome a caller
        may treat as found.
      - ``mismatch`` -> :data:`_EVIDENCE_MISMATCH`: provably about a
        different commit. A caller must reject it exactly as it would
        reject "no evidence", but the returned detail names both shas so
        whatever record documents the rejection can carry the reason.
      - ``unknown``  -> :data:`_EVIDENCE_UNKNOWN_SHA`: the binding itself
        could not be determined (``head_sha`` or the record's own
        ``commit_sha`` is empty). A THIRD outcome, distinct from both
        ``usable`` and ``mismatch`` -- a caller must suspend judgement
        (never silently accept, never silently refuse) rather than guess
        which of the two this unverifiable case actually is.

    Factored out of :func:`_fulfilling_result` (D2e) so the OI-1388
    evidence-index lookup and the takeover-chain walk
    (:func:`_find_takeover_successor_evidence`, which reads records fresh
    off disk rather than through an index) share exactly ONE "is this
    usable evidence" predicate instead of two that could silently drift
    apart -- and, since D2e, the declared-gate gating check inside
    :func:`fulfill_obligation` shares it too: a THIRD direct call site,
    not just the two above.
    """
    verdict = _gate_decided_verdict(record)
    if verdict == "fail":
        # OI-1943: a rejection needs terminal status plus populated evidence
        # fields. The coverage clause of has_complete_evidence does not apply:
        # a rejection of the part the gate saw still stands.
        evidence_complete = _gate_is_terminal(record) and _gate_has_evidence_fields(record)
    else:
        evidence_complete = has_complete_evidence(record)
    if not evidence_complete:
        return _EVIDENCE_NOT_DECIDED, "incomplete evidence (contract_hash/report_path)"
    if not Path(str(record.get("report_path"))).exists():
        return _EVIDENCE_NOT_DECIDED, "report_path no longer exists on disk"
    status = _gate_canonical_status(record)
    if status == "not_executable":
        return _EVIDENCE_NOT_DECIDED, "not_executable is never evidence — the gate never ran"
    if not verdict:
        return _EVIDENCE_NOT_DECIDED, f"status {status!r} is not a decided pass/fail verdict"

    result_sha = str(record.get("commit_sha") or "")
    binding = _classify_sha_binding(head_sha, result_sha)
    if binding == "match":
        return _EVIDENCE_USABLE, "commit_sha matches the PR head"
    if binding == "mismatch":
        return _EVIDENCE_MISMATCH, (
            f"result records commit {result_sha[:8] or '?'} but the PR head is "
            f"{head_sha[:8] or '?'} — this verdict is about other code"
        )
    return _EVIDENCE_UNKNOWN_SHA, (
        "sha binding unknown — head_sha or the record's commit_sha is missing; "
        "cannot verify whether this evidence belongs to the current head"
    )


def _classify_evidence_candidate(
    dispatch_id: str,
    gate: str,
    record: Dict[str, Any],
    snapshot: Optional[_GithubSnapshot], *, snapshot_is_final: bool = False,
) -> Tuple[str, str]:
    """Classify ONE candidate result record — the body of the evidence scan.

    Returns ``(kind, detail)`` where ``kind`` is one of the four
    ``_EVIDENCE_*`` answers, or ``"deferred"`` (OI-2461): the tick could not
    decide this candidate — the head lookup was skipped by the fallback budget,
    the live confirmation was skipped by ``_LIVE_CONFIRM_CAP_PER_TICK``, or the
    live head did not confirm the snapshot's. ``detail`` carries the reason.

    OI-2461: the snapshot may only SELECT a candidate. A candidate the snapshot
    answers as CURRENT is re-checked against a LIVE head read (exactly one, and
    only when the snapshot answered at all), so a verdict about commit A can
    never be booked once the PR has advanced to B. A candidate with no snapshot
    answer goes through the single-call lookup, whose own skip is a deferral.
    ``snapshot_is_final`` (OI-2459) drops the live re-check of a snapshot head;
    only a caller that books nothing may set it.
    """
    candidate_pr = record.get("pr_number")
    if not isinstance(candidate_pr, int):
        return _has_decided_evidence(record, "")
    snapshot_sha = _snapshot_head_sha(candidate_pr, snapshot)
    if snapshot_sha is None:
        # No snapshot answer: the lookup IS the live single call, budgeted by
        # the fallback cap — its skip is a deferral, never an unknown head.
        head_sha = _pr_head_sha_for_gate(candidate_pr, snapshot)
        if head_sha is DEFERRED:
            return "deferred", (
                f"head lookup for PR #{candidate_pr} ({gate} evidence of dispatch "
                f"{dispatch_id}) deferred to the next tick (budget) — nothing is "
                "booked (OI-2461)"
            )
        return _has_decided_evidence(record, head_sha)
    kind, detail = _has_decided_evidence(record, snapshot_sha)
    if kind != _EVIDENCE_USABLE or snapshot_is_final:
        return kind, detail
    live_sha = _confirm_head_live(candidate_pr, snapshot)
    if live_sha is DEFERRED:
        return "deferred", (
            f"{gate} evidence for dispatch {dispatch_id} looks current against "
            f"the snapshot head {snapshot_sha[:8]}, but this tick's live-confirm "
            "budget ran out — nothing is booked, re-checked next tick (OI-2461)"
        )
    live_kind, live_detail = _has_decided_evidence(record, live_sha)
    if live_kind == _EVIDENCE_USABLE:
        return live_kind, live_detail
    # The snapshot said this evidence is current; the live head says otherwise
    # (or could not be read). Nothing terminal may be booked on the snapshot.
    _LOG.warning(
        "gate_obligation_runner: %s evidence for dispatch %s read as current "
        "against the snapshot head %s but the live head says otherwise (%s) — "
        "deferring the obligation to the next tick (OI-2461)",
        gate, dispatch_id, snapshot_sha[:8] or "?", live_detail,
    )
    return "deferred", (
        f"{gate} evidence for dispatch {dispatch_id} is current against the "
        f"snapshot head {snapshot_sha[:8] or '?'} but not against the live head "
        f"({live_detail}) — nothing is booked on a snapshot fact, re-checked "
        "next tick (OI-2461)"
    )


def _fulfilling_result(
    index: GateResultIndex,
    dispatch_id: str,
    gate: str,
    pr_number: Optional[int] = None, snapshot: Optional[_GithubSnapshot] = None, *, snapshot_is_final: bool = False,
) -> Dict[str, Any]:
    """Scan for a complete-evidence, DECIDED, sha-CURRENT result — a gate
    that actually ran, reached a verdict, and is provably about the PR's
    current head.

    OI-1612: candidates come from BOTH of :class:`GateResultIndex`'s views —
    ``index.by_dispatch[(dispatch_id, gate)]`` (a result THIS runner wrote
    itself for this exact obligation) and, when ``pr_number`` is given,
    ``index.by_pr[(pr_number, gate)]`` (any result for this PR+gate,
    regardless of which poortrun's dispatch_id it carries — see
    :class:`GateResultIndex`). A record present in both is scanned once, not
    twice. ``pr_number`` is only available for a RESOLVED obligation; the
    AWAITING/UNRESOLVABLE callers pass ``None`` and get exactly the
    pre-OI-1612 dispatch_id-only behaviour.

    OI-1388 defect 1: a terminal retirement/escalation must never overwrite
    evidence that a gate already produced. OI-1571 tak 3 tightens "already
    produced" to also mean "still about the current commit" — each
    candidate's PR head is resolved fresh via
    :func:`_get_pr_head_sha_for_gate` off the CANDIDATE record's own
    ``pr_number`` (never the caller's obligation, which by construction
    could not resolve one — that is exactly why this rescue path exists).
    This sha check applies identically to every candidate regardless of
    which index found it — a pr_number-matched candidate about a different
    commit is rejected exactly like a dispatch_id-matched one would be.

    Returns a dict, never a bare ``Optional[Tuple]`` (OI-1571 tak 3: an
    UNVERIFIABLE candidate must not collapse into "nothing found" — that
    would silently retire/escalate over evidence that might still be
    current):

      - ``{"kind": "found", "entry": (path, record)}`` — sha-matching,
        decided evidence. The only outcome a caller may fulfil/fail on.
      - ``{"kind": "unverifiable", "entry": (path, record), "detail": ...}``
        — decided evidence exists but its sha binding could not be
        verified. A caller must suspend judgement, not retire/escalate.
      - ``{"kind": "absent", "detail": Optional[str]}`` — nothing decided
        and current was found. ``detail`` carries the reason for the first
        MISMATCH seen (both shas), when one was, so a caller's
        retire/escalate record can document why a candidate was rejected
        rather than silently proceeding as if nothing existed at all.
      - ``{"kind": "deferred", "detail": ...}`` (OI-2461) — the tick could not
        decide: the head lookup was skipped by the fallback cap / rate-limit
        stop, the live confirmation was skipped by
        ``_LIVE_CONFIRM_CAP_PER_TICK``, or the live head DID NOT CONFIRM the
        snapshot's (it differed, or could not be read). The caller must not
        book anything and must not count an attempt — this is the round-3
        defect: the snapshot said commit A was current, the PR had advanced
        to B, and the obligation was permanently closed with zero live reads.

    OI-2461: the SNAPSHOT may only SELECT a candidate. Before this function
    answers ``"found"``, the candidate's head is read LIVE (exactly one
    ``gh pr view --json headRefOid``, bounded per tick) and
    :func:`_has_decided_evidence` is judged against THAT sha. A candidate the
    snapshot cannot answer (PR outside it, or no snapshot) is read live once.
    ``snapshot_is_final`` (OI-2459) skips the re-read; only a caller that books
    nothing may set it.

    The caller determines PASS vs. FAIL on a ``"found"`` entry via
    :func:`gate_status.is_pass`, never this function.
    """
    candidates: List[Tuple[Path, Dict[str, Any]]] = list(index.by_dispatch.get((dispatch_id, gate), []))
    if isinstance(pr_number, int):
        seen_paths = {path for path, _record in candidates}
        for entry in index.by_pr.get((pr_number, gate), []):
            path, _record = entry
            if path not in seen_paths:
                candidates.append(entry)
                seen_paths.add(path)

    unverifiable: Optional[Tuple[Path, Dict[str, Any], str]] = None
    mismatch_detail: Optional[str] = None
    for entry, record in candidates:
        kind, detail = _classify_evidence_candidate(dispatch_id, gate, record, snapshot, snapshot_is_final=snapshot_is_final)
        if kind == "deferred":
            return {"kind": "deferred", "detail": detail}
        if kind == _EVIDENCE_USABLE:
            return {"kind": "found", "entry": (entry, record)}
        if kind == _EVIDENCE_UNKNOWN_SHA and unverifiable is None:
            unverifiable = (entry, record, detail)
        if kind == _EVIDENCE_MISMATCH and mismatch_detail is None:
            mismatch_detail = detail
    if unverifiable is not None:
        entry, record, detail = unverifiable
        return {"kind": "unverifiable", "entry": (entry, record), "detail": detail}
    return {"kind": "absent", "detail": mismatch_detail}


def _find_takeover_successor_evidence(
    manager: Any,
    declared_gate: str,
    pr_number: int,
    head_sha: str,
) -> Optional[Tuple[str, Path, Dict[str, Any], List[str]]]:
    """D2e (dispatch 20260830-120000-d2e-takeover-keten-bewijs): walk the
    review-gate takeover chain FORWARD from ``declared_gate``, reading each
    successor's OWN result record FRESH off disk, looking for the first one
    carrying decided, complete evidence.

    ``gate_request_handler._dispatch_review_seat`` already substitutes a
    successor gate as the READER at request time once the declared gate's
    own last-recorded result classifies as ``lane_exhausted`` — but it
    writes the request/result records under the SUCCESSOR's own name
    (``pr-<n>-<successor>.json``), never under the declared gate's. A
    declared-gate obligation whose own result file never advances past that
    exhaustion (live evidence, PR #1726: ``pr-1726-codex_gate.json`` stayed
    the stale exhaustion record while ``pr-1726-kimi_gate.json`` carried the
    real, complete-evidence verdict) must still be able to find that
    verdict — this is the READ-side mirror of the SAME operator-configured
    chain, sourced from the single place it is built
    (``gate_request_handler._build_review_gate_takeover_chain``) rather than
    a second, locally-defined copy that could drift out of step with it.

    Read FRESH from disk via ``manager._result_path`` — never a
    pre-execution :func:`_index_gate_results` snapshot — because the caller
    invokes this immediately after ``manager.request_and_execute`` may have
    just written or updated exactly the successor record being looked for.
    Keyed by ``pr_number`` alone, matching the SAME convention the
    pre-existing declared-gate lookup two lines above this call site
    already uses (``manager._result_path(gate, pr_number)``) — gate result
    files are one-per-(pr_number, gate), never indexed by dispatch_id.

    Returns ``(gate, path, record, hops)`` for the first successor with
    usable evidence — ``hops`` is the full walk INCLUDING ``declared_gate``
    at index 0, so the obligation record can carry the whole path, not just
    the landing. Returns ``None`` when the chain runs out (or
    ``declared_gate`` has no configured successor at all) with nothing
    found — the caller falls through to the pre-existing declared-gate-only
    handling unchanged. That is its own visible outcome (the third branch
    D2e requires), never silently folded into either "found at the declared
    gate" or "found via takeover": a chain that legitimately ends at
    ``deepseek_gate`` (a named, ratified skip — its runner ships in a
    separate dispatch, E2) walks off the end of ``chain`` here exactly the
    same way a chain that never produced any evidence at all does, and
    both correctly return ``None``.

    OI-1571 tak 3: a successor's own record can ALSO be decided/complete
    but about a different commit (the live PR #1719 case: a glm_gate PASS
    from the day before) or sha-unverifiable. Both are rejected here via
    :func:`_has_decided_evidence` exactly like an incomplete/undecided
    record — the walk simply keeps going. The caller
    (:func:`fulfill_obligation`) is the one that must not silently retire a
    dispatch just because THIS walk found nothing usable; the walk itself
    only ever answers "found" or "found nothing", same as before D2e.
    """
    from gate_request_handler import _build_review_gate_takeover_chain  # noqa: PLC0415

    chain = _build_review_gate_takeover_chain()
    hops = [declared_gate]
    current = declared_gate
    while current in chain:
        current = chain[current]
        hops.append(current)
        candidate_path = manager._result_path(current, pr_number)
        if not candidate_path.exists():
            continue
        try:
            candidate_record = json.loads(candidate_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(candidate_record, dict):
            continue
        kind, _detail = _has_decided_evidence(candidate_record, head_sha)
        if kind != _EVIDENCE_USABLE:
            continue
        return current, candidate_path, candidate_record, hops
    return None


def _terminal_evidence_contradictions(
    obligations: List[Tuple[Path, Dict[str, Any]]],
    result_index: GateResultIndex,
    snapshot: Optional[_GithubSnapshot] = None,
) -> Dict[str, Any]:
    """Report ALREADY-terminal obligations whose evidence contradicts them.

    Read-only diagnostic (OI-1388 residu — measured live on both
    ~/.vnx-data/<project-id> and ~/.vnx-data/mission-control 2026-08-26): a
    retirement/escalation booked before this dispatch's fix landed can have
    left an obligation ``retired``/``not_executable`` even though a
    complete-evidence gate result already existed for the same dispatch_id +
    gate. This never rewrites those records — flipping a terminal status
    back is its own write action with its own risk — it only surfaces them
    so a human can decide.

    Only ``STATUS_RETIRED``/``STATUS_NOT_EXECUTABLE`` are checked: those are
    the two statuses this dispatch's fix intercepts pre-write. A ``no_gate``
    obligation (``gate == NO_GATE_KEY``) never had a gate to review it, so it
    is excluded — there is no dispatch_id+gate result to contradict it.

    OI-1612: the obligation's own ``pr_number`` is passed to the lookup too.

    OI-2459: it books nothing, so the snapshot head is final; a PR it cannot
    answer is read live. ``deferred``/``unverifiable`` is no answer (ADR-063)
    and is counted as unchecked. Returns the summary keys of this report.
    """
    contradictions: List[Dict[str, Any]] = []
    unchecked = 0
    for path, record in obligations:
        status = record.get("status")
        if status not in (STATUS_RETIRED, STATUS_NOT_EXECUTABLE):
            continue
        gate = str(record.get("gate") or "")
        if not gate or gate == NO_GATE_KEY:
            continue
        dispatch_id = str(record.get("dispatch_id") or path.stem)
        obligation_pr_number = record.get("pr_number")
        lookup = _fulfilling_result(
            result_index, dispatch_id, gate,
            pr_number=obligation_pr_number if isinstance(obligation_pr_number, int) else None,
            snapshot=snapshot, snapshot_is_final=True,
        )
        unchecked += lookup["kind"] in ("deferred", "unverifiable")
        if lookup["kind"] != "found":
            continue
        evidence_path, _evidence_record = lookup["entry"]
        reason = record.get("reason")
        contradictions.append(
            {
                "dispatch_id": dispatch_id,
                "gate": gate,
                "obligation_status": status,
                "obligation_reason": reason,
                # OI-1388 residu (T0 addendum): a MISSING reason (None) is
                # distinct from an EMPTY string and from a KNOWN reason
                # value — never collapse the three into one bucket.
                "obligation_reason_bucket": (
                    "missing" if reason is None
                    else "empty" if reason == ""
                    else "known"
                ),
                "obligation_path": str(path),
                "evidence_result_path": str(evidence_path),
            }
        )
    return {
        "terminal_evidence_contradictions": contradictions,
        "terminal_evidence_contradiction_count": len(contradictions),
        "terminal_evidence_contradictions_unchecked": unchecked,
    }


# ---------------------------------------------------------------------------
# OI-1764: terminal evidence that went stale AFTER the obligation closed
# ---------------------------------------------------------------------------
#
# The per-obligation loop in :func:`run` skips every already-terminal record
# outright (``if status in TERMINAL_STATUSES: continue``) — correct: a closed
# obligation must never be re-run. The pre-execution sha-binding check
# (:func:`_has_decided_evidence`, OI-1571 tak 3) only runs while an
# obligation is still PENDING, so it can only ever catch evidence that was
# ALREADY stale at the moment a decision was being made — a record that was
# sha-CURRENT the instant it closed and only drifted stale afterward (a
# fix-forward push lands a new head on the same PR after the gate already
# booked fulfilled/failed) is invisible to every check this runner already
# has. Live measured 2026-09-17 on PR #1864: the fix-forward push landed head
# ff5183e8 while the glm_gate record on disk still named the pre-push
# commit e222601b; the obligation happened to still be PENDING at that
# instant, so the next run's sha check caught it. Had it already been
# fulfilled, nothing would have noticed — :func:`_stale_terminal_evidence` is
# the read-only detector for exactly that gap.
#
# PR #1865 review (fix-forward): the first shipped version resolved the PR
# head for EVERY unique PR number across the FULL store, terminal or not,
# open or closed. Measured live 2026-09-17: 746 terminal obligations, 384 of
# them carrying an evidence path, 291 unique PR numbers among those — at a
# measured ~0.53s per ``get_pr_head_sha`` call, a single :func:`run` paid
# ~156s for this ONE diagnostic, unconditionally, even under ``--no-write``
# or a ``--dispatch-prefix``-scoped run. Worse: a MERGED PR's head is frozen,
# so a record that just misses that frozen head reads as "stale" on every
# future run forever — permanent noise, not a signal, drowning the handful
# of cases that matter. This function is now scoped to obligations whose
# ``pr_number`` is a currently OPEN PR (same live store: 3 candidates, not
# 291) — a closed/merged PR's terminal evidence is never re-examined here.


def _stale_terminal_evidence(
    obligations: List[Tuple[Path, Dict[str, Any]]],
    open_pr_lookup: Dict[str, Any], snapshot: Optional[_GithubSnapshot] = None,
) -> List[Dict[str, Any]]:
    """Report every TERMINAL obligation, for a currently OPEN PR, whose own
    evidence record no longer binds to the PR's current head.

    Read-only, over the FULL (unscoped) obligation store but narrowed to
    OPEN PRs — a third full-store diagnostic sitting alongside
    :func:`_terminal_evidence_contradictions` and OI-1751's
    ``prs_without_obligation``, run unconditionally on every :func:`run`
    call. Reuses :func:`_classify_sha_binding` — the SAME classifier
    :func:`_has_decided_evidence` already delegates to (OI-1571 tak 3) —
    never a second sha comparison.

    ``open_pr_lookup`` is :func:`_list_open_prs`'s result, fetched ONCE by
    :func:`run` and shared with :func:`_find_prs_without_obligation` — this
    function issues no ``gh`` call of its own beyond the per-PR head
    resolution (:func:`_get_pr_head_sha_for_gate`), and only for PRs that
    are both open and carry a terminal obligation with an evidence path.

    A merged/closed PR's head is frozen, so re-checking it every run would
    only ever repeat the SAME finding forever (noise, not signal) — those
    obligations are silently excluded, not reported as stale.

    When ``open_pr_lookup["prs"]`` is ``None``, this function has no way to
    know which obligations belong to a still-open PR — it does NOT fall back
    to resolving the full store (that would reintroduce the exact cost this
    scoping removes) and does NOT silently return ``[]`` either, which would
    read as "nothing is stale" when the truth is "coverage could not be
    checked" (OI-1766). It returns a single loud ``binding: "unknown"``
    finding with no ``dispatch_id`` instead, in the same spirit as the
    per-obligation ``unknown`` branch below, and skips the per-obligation
    sweep entirely for that run. ``prs`` is ``None`` for two distinct
    reasons, each getting its own accurate ``detail`` text rather than one
    generic message (PR #1865 review, second fix-forward):
    ``open_pr_lookup["owner_repo_unresolvable"]`` — no GitHub owner/repo
    could be resolved at all, so the ``gh pr list`` call was never even
    attempted — versus the shared ``gh`` call itself failing (binary
    missing, auth failure, timeout, non-JSON).

    When ``open_pr_lookup["suspect"]`` is ``True`` (the open-PR list hit the
    ``--limit`` cap, so more open PRs may exist beyond it, OI-1766), the
    obligations for the PRs actually returned are still checked — dropping
    real findings because the list MIGHT be incomplete would be worse than
    reporting them — but one more loud ``unknown`` finding is appended
    noting that this run's coverage is not guaranteed complete.

    Checks ``evidence_result_path`` first, falling back to ``result_path``
    — an obligation carrying neither (e.g. ``retired``, which by
    construction was never reviewed by anything) has no evidence that could
    have gone stale and is silently skipped, exactly as today.

    NEVER mutates anything. The corrective tool for a genuinely stale
    obligation is the already-audited, hand-triggered
    ``scripts/gate_obligation_reopen_stale_evidence.py`` — this function
    only surfaces the candidates for a human (or that script) to act on.

    Returns one entry per obligation whose binding is ``mismatch`` (evidence
    provably about other code) or ``unknown`` (binding undeterminable — no
    evidence file, unreadable, or either sha missing, or the list-coverage
    findings described above) — both loud, neither silently treated as fine
    or as broken. A ``match``, or an obligation with no evidence path
    recorded at all, produces no entry.
    """
    open_prs = open_pr_lookup.get("prs")
    if open_prs is None:
        if open_pr_lookup.get("owner_repo_unresolvable"):
            detail = (
                "no GitHub owner/repo could be resolved for this runner — "
                "the project checkout is not registered (~/.vnx/projects.json) "
                "and no GitHub 'origin' remote resolves from the checkout or "
                "cwd, so `gh pr list` was never even attempted — "
                "stale-terminal-evidence coverage is undetermined this run, "
                "not clear: an empty result here must never be read as "
                "'nothing is stale'. Register the project checkout, or run "
                "from within it, then rerun."
            )
        else:
            detail = (
                "the open-PR list could not be resolved (gh failure) — "
                "stale-terminal-evidence coverage is undetermined this run, "
                "not clear: an empty result here must never be read as "
                "'nothing is stale'. Rerun once `gh pr list` succeeds."
            )
        return [{
            "dispatch_id": None,
            "gate": None,
            "pr_number": None,
            "obligation_status": None,
            "obligation_path": None,
            "evidence_result_path": None,
            "head_sha": "",
            "evidence_commit_sha": "",
            "binding": "unknown",
            "detail": detail,
        }]
    open_pr_numbers: Set[int] = {
        pr.get("number") for pr in open_prs
        if isinstance(pr, dict) and isinstance(pr.get("number"), int)
    }

    findings: List[Dict[str, Any]] = []
    head_sha_cache: Dict[Any, str] = {}
    for path, record in obligations:
        status = record.get("status")
        if status not in TERMINAL_STATUSES:
            continue
        pr_number = record.get("pr_number")
        if pr_number not in open_pr_numbers:
            continue
        evidence_path_str = record.get("evidence_result_path") or record.get("result_path")
        if not evidence_path_str:
            continue
        dispatch_id = str(record.get("dispatch_id") or path.stem)
        gate = str(record.get("gate") or "")

        result_sha, read_error = _read_evidence_commit_sha(evidence_path_str)

        # OI-2459 round 2: this read-only diagnostic keeps the snapshot on
        # purpose. It books nothing — it reports binding drift for a human —
        # and it is re-run every tick, so a push that lands during this tick is
        # seen on the next one. Making it live would be one call per open
        # terminal obligation with evidence, i.e. exactly the unbounded
        # per-obligation pattern OI-2459 removed.
        if pr_number not in head_sha_cache:
            # OI-2461: a skipped lookup reads as the unknown head here — this
            # is a read-only diagnostic that books nothing, so "unknown" (a
            # loud finding) is the correct, safe answer for a deferred read.
            head_sha_cache[pr_number] = _as_sha(_pr_head_sha_for_gate(
                pr_number if isinstance(pr_number, int) else None, snapshot,
            ))
        head_sha = head_sha_cache[pr_number]

        binding = _classify_sha_binding(head_sha, result_sha)
        if binding == "match":
            continue
        finding: Dict[str, Any] = {
            "dispatch_id": dispatch_id,
            "gate": gate,
            "pr_number": pr_number,
            "obligation_status": status,
            "obligation_path": str(path),
            "evidence_result_path": evidence_path_str,
            "head_sha": head_sha,
            "evidence_commit_sha": result_sha,
            "binding": binding,
        }
        if binding == "mismatch":
            finding["detail"] = (
                f"{gate} obligation for dispatch {dispatch_id} (PR #{pr_number}) "
                f"closed {status!r} against commit {result_sha[:8] or '?'}, but "
                f"the PR head is now {head_sha[:8] or '?'} — this evidence is "
                "about code that is no longer the PR's head. NOT auto-fixed: "
                "reopen by hand via scripts/gate_obligation_reopen_stale_evidence.py."
            )
        else:
            finding["detail"] = (
                f"{gate} obligation for dispatch {dispatch_id} (PR #{pr_number}) "
                f"closed {status!r} but its sha binding to the PR head could "
                "not be verified"
                + (f" ({read_error})" if read_error else "")
                + " — undetermined, not cleared: review manually or via "
                "scripts/gate_obligation_reopen_stale_evidence.py."
            )
        findings.append(finding)
    if open_pr_lookup.get("suspect"):
        findings.append(_open_pr_list_capped_finding(len(open_prs)))
    return findings


def _read_evidence_commit_sha(evidence_path_str: str) -> Tuple[str, Optional[str]]:
    """(commit_sha, read_error) of one evidence file; an unreadable or non-object file is ("", why)."""
    evidence_record: Optional[Dict[str, Any]] = None
    read_error: Optional[str] = None
    try:
        evidence_record = json.loads(Path(evidence_path_str).read_text(encoding="utf-8"))
    except OSError as exc:
        read_error = f"evidence file unreadable: {exc}"
    except json.JSONDecodeError as exc:
        read_error = f"evidence file is not valid JSON: {exc}"
    if not isinstance(evidence_record, dict):
        if read_error is None:
            read_error = "evidence file does not contain a JSON object"
        evidence_record = {}
    result_sha = str(evidence_record.get("commit_sha") or "")
    return result_sha, read_error


def _open_pr_list_capped_finding(returned: int) -> Dict[str, Any]:
    """The loud ``unknown`` finding when the open-PR list hit the ``--limit`` cap (OI-1766)."""
    return {
        "dispatch_id": None,
        "gate": None,
        "pr_number": None,
        "obligation_status": None,
        "obligation_path": None,
        "evidence_result_path": None,
        "head_sha": "",
        "evidence_commit_sha": "",
        "binding": "unknown",
        "detail": (
            f"the open-PR list hit the --limit {_OPEN_PR_LIST_LIMIT} cap "
            f"({returned} PRs returned) — additional open PRs may "
            "exist beyond the cap and were not checked this run "
            "(OI-1766): coverage is undetermined, not complete."
        ),
    }


def _evidence_decision(evidence: Tuple[Path, Dict[str, Any]]) -> Dict[str, Any]:
    """Turn OI-1388-rescue evidence into a decision, split by verdict (BETA3-C2).

    ``_fulfilling_result`` guarantees ``evidence`` is a DECIDED verdict (never
    ``not_executable``, never an incomplete/unavailable/unrecognised status)
    — but decided can still mean PASS or FAIL, and the two must never be
    booked the same way. A PASS is exactly the OI-1388 defect-1 rescue:
    ``fulfill_by_evidence`` -> ``STATUS_FULFILLED``, unchanged. A FAIL must
    NOT reuse that path — ``fulfilled`` reads as "reviewed, no problem" to
    every downstream consumer that scans for it, and PR #1692's own
    glm_gate verdict on itself is the live record of exactly what that would
    launder: a rejection turned into a clean pass. ``fulfill_by_failed_evidence``
    keeps the obligation discharged (a gate DID review this) while keeping
    the negative outcome visible.
    """
    _path, record = evidence
    passed, _reason = _gate_is_pass(record)
    kind = "fulfill_by_evidence" if passed else "fulfill_by_failed_evidence"
    return {"kind": kind, "evidence": evidence}


def _pre_execution_decision(
    state_dir: Path,
    dispatch_id: str,
    gate: str,
    resolution: PrResolution,
    attempts: int,
    result_index: GateResultIndex, snapshot: Optional[_GithubSnapshot] = None,
) -> Dict[str, Any]:
    """Decide what happens to an obligation before any gate is actually run.

    Shared by the real run (:func:`fulfill_obligation`, which then acts on
    the decision) and the dry run (:func:`_dry_run_outcome`, which only
    reports it) so the two paths can never diverge into two decision trees
    (OI-1388 defect 2). Every input here is already read-only-derivable: PR
    resolution and the branch-existence check both happen inside
    :func:`resolve_pr_number` via read-only ``gh`` calls (safe in a dry run),
    the evidence lookup is a local file read, and the RESOLVED branch's own
    ``gh pr view`` state check (:func:`_pr_state_from_github`, OI-1508) is
    read-only too — ``state_dir`` is only needed to resolve an owner/repo
    that :func:`resolve_pr_number` did not already attach to ``resolution``
    (it only does when a PR was actually found via GitHub search; a
    ``pr_number`` sourced from the record itself or dispatch metadata
    carries no owner/repo at all).

    Returns ``{"kind": ..., ...}`` where ``kind`` is one of:
      - ``unresolvable``               — env fault, stays retryable (below
        threshold). OI-1508: also reused by the RESOLVED branch when a
        known PR's live state (open/merged/closed) could not be determined
        — the same class of fault (the environment cannot answer a
        required question) even though the PR number itself is known;
        deliberately NOT a new status vocabulary member every other
        consumer of ``STATUS_*`` would need to learn about. Carries
        ``decision["detail"]`` naming what could not be determined.
      - ``escalate``                   — env fault, past threshold: terminal
        escalation. Same OI-1508 reuse as ``unresolvable`` above.
      - ``stay_pending``               — genuine wait (branch exists, or its
        existence could not be determined), below the stay-pending threshold
      - ``escalate_stay_pending``      — OI-1532: a ``stay_pending`` that has
        retried past the stay-pending threshold without producing a PR — the
        unbounded wait is replaced by a loud terminal escalation, exactly as
        the two other bounded branches already do
      - ``retire``                     — dead dispatch (branch gone AND not
        live), no rescuing evidence. OI-1508: also returned by the RESOLVED
        branch when ``gh`` confirms the PR is MERGED or CLOSED (never on
        OPEN, and never without first checking for rescuing evidence) —
        carries ``decision["retire_reason"]`` (``REASON_PR_MERGED``/
        ``REASON_PR_CLOSED``) so the caller can distinguish it from the
        pre-existing "branch gone, no PR ever" retirement.
      - ``stay_pending_live``          — OI-1532: branch gone but the dispatch
        is still running — stays pending (NOT retired), carried distinctly so
        the caller records WHY it stayed pending, not just that it did.
        OI-1587: DELIBERATELY unbounded, no attempts threshold — see the
        branch's own comment for the reasoning
      - ``stay_pending_dispatch_live``  — fix-forward defect (2026-09-30): the
        PR is RESOLVED and OPEN but the obligation's own dispatch is
        positively live (occupancy lock held) — the current head is the
        PREVIOUS round's code, so the gate is not run and nothing is booked
        against that head. Stays pending under
        :data:`REASON_DISPATCH_STILL_RUNNING`; like ``stay_pending_live`` it is
        deliberately UNBOUNDED (kernel-released on holder exit)
      - ``stay_pending_unmeasured``    — OI-1532 third state: branch gone and
        liveness could not be measured — stays pending (never retired on
        ambiguous evidence), carried distinctly; OI-1587: bounded by the SAME
        stay-pending threshold
      - ``escalate_stay_pending_unmeasured`` — OI-1587: liveness unmeasurable
        past the stay-pending threshold. An unmeasurable state that never
        resolves is a defect in the measurement, not a wait — escalated to
        the same loud terminal outcome, under its own reason so the record
        says the MEASUREMENT failed, never that a dispatch outwaited a PR
      - ``fulfill_by_evidence``        — OI-1388 defect 1: a complete-evidence
        DECIDED PASS, sha-current with the PR head, already exists for this
        dispatch_id + gate; carried as ``decision["evidence"] = (path, record)``
      - ``fulfill_by_failed_evidence`` — BETA3-C2: same rescue, but the
        existing evidence is a DECIDED FAIL — never booked as
        ``fulfill_by_evidence``, or the obligation would launder a rejection
        into a clean pass; also carries ``decision["evidence"]``
      - ``sha_unverifiable``           — OI-1571 tak 3: a complete, decided
        result exists but its sha binding to the PR head could not be
        verified. NEITHER a rescue NOR a retire/escalate — a third outcome
        that suspends judgement; carries ``decision["detail"]``
      - ``attempt_gate``               — PR resolved AND (for a RESOLVED
        resolution) confirmed OPEN, or no evidence-check applies at all:
        the caller must actually run the gate to learn the outcome (only
        the real run does this)
      - ``deferred``                   — OI-2461: this tick could not decide
        and must book NOTHING (no write, no attempt counted, never an
        escalation). Three causes: a lookup the tick's budget SKIPPED (the
        fallback cap, a rate-limit stop, or ``_LIVE_CONFIRM_CAP_PER_TICK``),
        a live confirmation that came back DIFFERENT from the snapshot fact,
        or one that could not be read. Carries ``decision["detail"]``. The
        next tick decides on a fresh snapshot.

    ``not_executable`` and any other undecided status are never returned as
    evidence here — :func:`_fulfilling_result` rejects those itself, so a
    dispatch whose only "evidence" is a never-ran gate falls straight through
    to ``retire``/``escalate``/``unresolvable`` exactly as if no result
    existed at all. A DECIDED result about a DIFFERENT commit (OI-1571 tak 3
    ``mismatch``) is rejected the same way, but the retire/escalate decision
    carries ``decision["mismatch_detail"]`` when one was seen, so whatever
    record documents the retirement/escalation can also document why the
    rejected evidence did not count.

    OI-1532 — the AWAITING branch is THREE-valued on ``branch_exists is False``:
      - ``dispatch_live is False`` -> the dispatch is dead and its branch is
        gone: ``retire`` (the existing, correct behaviour).
      - ``dispatch_live is True``  -> the dispatch is still RUNNING and has not
        pushed yet: ``stay_pending``, never ``retire`` (the defect this fixes).
      - ``dispatch_live is None``  -> liveness could not be measured: a THIRD
        answer. Choosing ``retire`` here reintroduces the defect for a live
        dispatch whose lock file is absent (e.g. a lane that does not use
        occupancy locks); choosing ``stay_pending`` silently hides a genuinely
        dead dispatch. The safe choice is to NOT retire (a live dispatch must
        never be closed on ambiguous evidence, per the OI-1388 docstring) and
        to record the liveness-unmeasured state VISIBLY so it is not mistaken
        for a normal wait — carried as ``decision["liveness"] = "unmeasured"``
        and routed through ``stay_pending_unmeasured`` (which stays pending,
        never retires — and since OI-1587 is bounded by the SAME
        ``_STAY_PENDING_ESCALATION_ATTEMPTS``: an unmeasurable state that
        never resolves is a measurement defect, escalated loudly via
        ``escalate_stay_pending_unmeasured``, not waited out forever).

    The sha check and the liveness check answer DIFFERENT questions and are
    never folded into a single rejection: the sha check answers whether THIS
    evidence counts, the liveness check answers whether MORE evidence is
    still coming. So on ``branch_exists is False`` the order is: usable
    (sha-matching, decided) evidence fulfils REGARDLESS of liveness; with no
    usable evidence, liveness decides — a live or unmeasured dispatch stays
    pending (its own gate run may still produce current evidence), only a
    DEAD dispatch is retired, with ``mismatch_detail`` recorded when rejected
    evidence existed (OI-1571 tak 3 meets OI-1532).

    OI-1508: before this fix, ``resolution.status == RESOLUTION_RESOLVED``
    returned ``attempt_gate`` unconditionally — never checking for existing
    evidence, never checking whether the PR was still open. Measured live
    against the central store: 258 obligations would re-run a gate
    (110-880s each) that in most cases had already merged or closed, and at
    least 19 of them already carried a DECIDED PASS this branch was
    silently discarding.
    """
    if resolution.status == RESOLUTION_DEFERRED:
        # OI-2461: a lookup the tick's budget skipped. Nothing was asked, so
        # nothing may be concluded — and above all not an attempt, which
        # could escalate this to the terminal not_executable later.
        return {
            "kind": "deferred",
            "detail": resolution.reason or "PR resolution deferred to the next tick (budget)",
        }

    if resolution.status == RESOLUTION_UNRESOLVABLE:
        return _unresolvable_decision(dispatch_id, gate, attempts, result_index, snapshot)

    if resolution.status == RESOLUTION_AWAITING:
        # OI-1532: branch_exists is False folds "dead and deleted" together
        # with "still running, not pushed yet". Split it with the occupancy
        # lock before any retire decision — see PrResolution.dispatch_live.
        if resolution.branch_exists is False:
            return _awaiting_gone_decision(
                dispatch_id, gate, resolution, attempts, result_index, snapshot,
            )
        return _awaiting_wait_decision(attempts)

    # RESOLUTION_RESOLVED (OI-1508): a PR is known, but that alone was never
    # checked against existing evidence or the PR's live state.
    return _resolved_decision(
        state_dir, dispatch_id, gate, resolution, attempts, result_index, snapshot,
    )


_DEFERRED_NO_DETAIL = (
    "this tick cannot confirm the fact a booking would rest on — the obligation "
    "stays pending and is re-decided on a fresh snapshot (OI-2461)"
)


def _deferred_decision(detail: Optional[str]) -> Dict[str, Any]:
    """OI-2461: the tick could not decide, so NOTHING is written and no attempt is counted."""
    return {"kind": "deferred", "detail": detail or _DEFERRED_NO_DETAIL}


def _unresolvable_decision(
    dispatch_id: str,
    gate: str,
    attempts: int,
    result_index: GateResultIndex,
    snapshot: Optional[_GithubSnapshot],
) -> Dict[str, Any]:
    """The obligation's PR could not be resolved at all (no repo, no checkout).

    Existing evidence still rescues it (OI-1388); otherwise past the attempts
    threshold it escalates under its own reason. OI-2461: a DEFERRED evidence
    lookup is checked BEFORE that threshold, on purpose — a tick that asked
    nothing must never count an attempt, or a skip could escalate the
    obligation to the terminal ``not_executable``.
    """
    lookup = _fulfilling_result(result_index, dispatch_id, gate, snapshot=snapshot)
    if lookup["kind"] == "found":
        return _evidence_decision(lookup["entry"])
    if lookup["kind"] == "deferred":
        return _deferred_decision(lookup.get("detail"))
    if lookup["kind"] == "unverifiable":
        return {"kind": "sha_unverifiable", "detail": lookup["detail"]}
    if attempts >= _UNRESOLVABLE_ESCALATION_ATTEMPTS:
        return {"kind": "escalate", "mismatch_detail": lookup.get("detail")}
    return {"kind": "unresolvable"}


def _awaiting_wait_decision(attempts: int) -> Dict[str, Any]:
    """The branch still exists (or gh could not tell) — a genuine wait.

    OI-1532: this branch was unbounded; since OI-1587 it escalates loudly past
    the same threshold the other branches use, so a wait that never produces a
    PR cannot retry silently for eight days (measured on mission-control
    2026-08-30).
    """
    if attempts >= _STAY_PENDING_ESCALATION_ATTEMPTS:
        return {"kind": "escalate_stay_pending"}
    return {"kind": "stay_pending"}


def _awaiting_gone_decision(
    dispatch_id: str,
    gate: str,
    resolution: PrResolution,
    attempts: int,
    result_index: GateResultIndex,
    snapshot: Optional[_GithubSnapshot],
) -> Dict[str, Any]:
    """No PR exists and the branch is GONE — the OI-1532 three-valued split.

    The sha check and the liveness check answer DIFFERENT questions and are
    never folded into a single rejection: the sha check answers whether THIS
    evidence counts, the liveness check answers whether MORE evidence is still
    coming. So usable (sha-matching, decided) evidence fulfils REGARDLESS of
    liveness; with no usable evidence, liveness decides — a live or unmeasured
    dispatch stays pending (its own run may still produce current evidence),
    only a DEAD dispatch is retired, with ``mismatch_detail`` recorded when
    rejected evidence existed (OI-1571 tak 3 meets OI-1532).
    """
    lookup = _fulfilling_result(result_index, dispatch_id, gate, snapshot=snapshot)
    if lookup["kind"] == "found":
        # The gate already reviewed this dispatch; the branch being gone
        # afterwards changes nothing about that.
        return _evidence_decision(lookup["entry"])
    if lookup["kind"] == "deferred":
        # OI-2461: a skipped lookup is NOT "no usable evidence" — it could
        # hide evidence that is current. Nothing is concluded.
        return _deferred_decision(lookup.get("detail"))
    if resolution.dispatch_live is True:
        # The dispatch is still running — it has simply not pushed its branch
        # yet. Retiring here is the defect OI-1532 fixes (live on
        # 20260830-124500-sidedoor). Stays pending, distinctly labelled so the
        # recorded reason says "live, not pushed" and not a generic "no PR".
        # DELIBERATELY UNBOUNDED — no attempts threshold here, on purpose: a
        # held occupancy lock is kernel-enforced POSITIVE evidence that a live
        # process owns this dispatch right now, and the kernel releases the
        # lock the instant the holder exits (clean finish OR crash), so the
        # state self-corrects without a timer. The remaining unbounded case (a
        # holder that never exits AND never pushes) is a HUNG dispatch, which
        # needs a runtime/stall signal owned by dispatch supervision, not a
        # gate-obligation runner that only sees the lock every 900s.
        return {
            "kind": "stay_pending_live",
            "mismatch_detail": lookup.get("detail"),
            "rejected_evidence": lookup["kind"],
        }
    if resolution.dispatch_live is None:
        # Liveness could not be measured — a THIRD state. Do not retire (a
        # live dispatch must never be closed on ambiguous evidence) and carry
        # the reason visibly so it is not mistaken for a normal wait. OI-1587:
        # this branch IS bounded by _STAY_PENDING_ESCALATION_ATTEMPTS — a
        # state that failed 96 consecutive measurements (≈24h at the 900s
        # cadence) is a defect in the MEASUREMENT itself, not a wait, so it
        # escalates loudly under its own reason instead of retrying forever.
        kind = (
            "escalate_stay_pending_unmeasured"
            if attempts >= _STAY_PENDING_ESCALATION_ATTEMPTS
            else "stay_pending_unmeasured"
        )
        return {
            "kind": kind,
            "liveness": "unmeasured",
            "mismatch_detail": lookup.get("detail"),
            "rejected_evidence": lookup["kind"],
        }
    return _unreviewed_build_decision(result_index, dispatch_id, lookup) or _gone_branch_retire_decision(
        dispatch_id, resolution, lookup, snapshot)


def _unreviewed_build_decision(
    result_index: GateResultIndex, dispatch_id: str, lookup: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """A finished build is not written off (OI-3660); ``None`` means: retire as before.

    Books no terminal state, so it needs no live read of the branch.
    """
    if result_index.builds is None:
        return None
    try:
        ended = result_index.builds.ended_as_build(dispatch_id)
    except OSError as exc:
        return _deferred_decision(f"the receipts cannot be read ({type(exc).__name__}: {exc}) — not retired")
    if ended is None:
        return _deferred_decision(f"the receipts give no answer on how dispatch {dispatch_id} ended — not retired")
    if not ended:
        return None
    return {
        "kind": "unreviewed_build",
        "detail": f"dispatch {dispatch_id} ended as a finished build and its work was never reviewed.",
        "mismatch_detail": lookup.get("detail"),
        "rejected_evidence": lookup["kind"],
    }


#: What a record marked ``build_ended_without_review`` still acts on; every other
#: decision would move its counters or escalate its wait.
_UNREVIEWED_ACTS_ON = frozenset({"deferred", "fulfill_by_evidence", "fulfill_by_failed_evidence", "attempt_gate"})


def _decide(
    state_dir: Path, record: Dict[str, Any], dispatch_id: str, gate: str, resolution: PrResolution,
    attempts: int, result_index: GateResultIndex, snapshot: Optional[_GithubSnapshot] = None,
) -> Dict[str, Any]:
    """:func:`_pre_execution_decision`, holding a record already marked as an unreviewed build."""
    marked = (record.get("reason") == REASON_BUILD_ENDED_WITHOUT_REVIEW
              and record.get("status") == STATUS_PENDING)
    if marked and result_index.builds is not None:
        result_index.builds.known(dispatch_id)
    decision = _pre_execution_decision(
        state_dir, dispatch_id, gate, resolution, attempts, result_index, snapshot=snapshot)
    closed_pr = decision.get("retire_reason") in (REASON_PR_MERGED, REASON_PR_CLOSED)
    if marked and not closed_pr and decision["kind"] not in _UNREVIEWED_ACTS_ON:
        return {"kind": "unreviewed_build", "detail": str(record.get("reason_detail") or "")}
    return decision


def _deferred_or_unreviewed(
    path: Path, record: Dict[str, Any], decision: Dict[str, Any], outcome: Dict[str, Any],
) -> Dict[str, Any]:
    """The two decisions that leave the obligation open without counting an attempt."""
    if decision["kind"] == "deferred":
        return _deferred_outcome(outcome, decision)
    outcome["detail"] = decision["detail"]
    if record.get("reason") != REASON_BUILD_ENDED_WITHOUT_REVIEW or record.get("status") != STATUS_PENDING:
        update_obligation(
            path, status=STATUS_PENDING, reason=REASON_BUILD_ENDED_WITHOUT_REVIEW,
            reason_detail=decision["detail"] + _rejected_evidence_note(outcome["gate"], decision),
            last_attempt_at=utc_now_iso(),
        )
    return outcome


def _gone_branch_retire_decision(
    dispatch_id: str,
    resolution: PrResolution,
    lookup: Dict[str, Any],
    snapshot: Optional[_GithubSnapshot],
) -> Dict[str, Any]:
    """The dispatch ended and its branch is gone: retire — live-confirmed (OI-2461).

    This books a TERMINAL retire on the branch-gone fact, so that fact is
    confirmed with ONE live read right before the booking — but only when it
    came from the branch LISTING; a branch check that already went over the
    single live call needs no second read. A live answer that is not "gone"
    (still there, or unknown) or a capped confirmation books nothing: deferred
    to the next tick, which decides on a fresh snapshot.
    """
    if _snapshot_branch_exists(dispatch_id, snapshot) is False:
        live_branch = _confirm_branch_live(dispatch_id, resolution.owner_repo, snapshot)
        if live_branch is DEFERRED:
            return _deferred_decision(
                f"branch dispatch/{dispatch_id} is gone in this tick's listing, "
                "but the live-confirm budget ran out before the retire — nothing "
                "is booked, re-checked next tick (OI-2461)"
            )
        if live_branch is not False:
            _LOG.warning(
                "gate_obligation_runner: dispatch %s retires on a branch reported "
                "gone in the listing, but the live check says %r — deferring "
                "instead of retiring on a stale snapshot fact (OI-2461)",
                dispatch_id, live_branch,
            )
            return _deferred_decision(
                f"branch dispatch/{dispatch_id} is gone in this tick's listing "
                f"but the live check answered {live_branch!r} — nothing is booked "
                "on a snapshot fact, re-checked next tick (OI-2461)"
            )
    return {
        "kind": "retire",
        "mismatch_detail": lookup.get("detail"),
        "rejected_evidence": lookup["kind"],
    }


def _resolved_decision(
    state_dir: Path,
    dispatch_id: str,
    gate: str,
    resolution: PrResolution,
    attempts: int,
    result_index: GateResultIndex,
    snapshot: Optional[_GithubSnapshot],
) -> Dict[str, Any]:
    """A PR is known: existing evidence first, then the PR's live disposition."""
    # Fix-forward defect (2026-09-30): an obligation whose OWN dispatch is
    # positively live (its occupancy lock is held by a live process) must not
    # be gated against the PR's CURRENT head, and no verdict about that head
    # may be booked for it either. A fix-forward dispatch is registered
    # against an existing PR, so this branch resolves to that PR immediately —
    # but until the dispatch pushes, that head is the PREVIOUS round's code.
    # Gating it wastes a full run and books the new obligation with a verdict
    # about code that does not contain the dispatch's changes (a PASS for
    # unreviewed code at the merge door). The occupancy lock is the one
    # positive signal that the dispatch is still working and has not pushed
    # yet, so it takes precedence over the evidence rescue too: an existing
    # result that still matches the stale head is exactly as much a verdict
    # about other code. The obligation stays pending until the holder exits,
    # and is deliberately UNBOUNDED by attempts — the kernel releases the lock
    # the instant the holder exits, so the state self-corrects without a timer
    # (same reasoning as the AWAITING branch's ``stay_pending_live``).
    #
    # ``is True`` is load-bearing: ``False`` (the lock file exists but no
    # holder) and ``None`` (no lock file, or the probe failed) both keep
    # today's behaviour — the gate may run. Only positive proof of a live
    # dispatch blocks.
    if _dispatch_is_live(state_dir, dispatch_id) is True:
        return {
            "kind": "stay_pending_dispatch_live",
            "detail": (
                f"dispatch {dispatch_id} is still running (its occupancy lock "
                f"is held by a live process) — PR #{resolution.pr_number} is "
                "not gated and no verdict is booked against its current head "
                "until the dispatch has pushed and exited"
            ),
        }

    # OI-1612: this is the ONE branch that can pass pr_number into the
    # lookup — the dispatch_id-only join could structurally never find
    # pre-existing evidence here (see GateResultIndex/_fulfilling_result):
    # resolution.pr_number is already known, so the lookup also checks
    # index.by_pr[(pr_number, gate)], which is how a poortrun's own
    # differently-named dispatch_id no longer hides its evidence from this
    # obligation.
    lookup = _fulfilling_result(
        result_index, dispatch_id, gate, pr_number=resolution.pr_number, snapshot=snapshot,
    )
    if lookup["kind"] == "found":
        return _evidence_decision(lookup["entry"])
    if lookup["kind"] == "deferred":
        # OI-2461: a skipped lookup is not "no evidence" — it may hide
        # evidence that is current, so nothing is concluded this tick.
        return _deferred_decision(lookup.get("detail"))
    if lookup["kind"] == "unverifiable":
        return {"kind": "sha_unverifiable", "detail": lookup["detail"]}
    owner_repo = resolution.owner_repo or _resolve_github_owner_repo(state_dir)
    decision = _pr_state_decision(resolution.pr_number, owner_repo, lookup, attempts, snapshot)
    if decision["kind"] != "attempt_gate":
        return decision
    return _ci_wait_decision(gate, resolution.pr_number, snapshot) or _after_gate_wait_decision(
        dispatch_id, gate, resolution.pr_number, result_index, snapshot) or decision


def _pr_state_decision(
    pr_number: Optional[int],
    owner_repo: Optional[str],
    lookup: Dict[str, Any],
    attempts: int,
    snapshot: Optional[_GithubSnapshot],
) -> Dict[str, Any]:
    """May a gate run on this PR at all — or is it already merged/closed?

    OI-2459 round 2: this is a PRE-run retire/pending decision, so it keeps the
    snapshot. A PR that merged or closed during the tick is read on the next
    tick; the decision here is "may a gate run at all", and a slightly older
    OPEN can only cost one extra pre-run check (the launch re-reads the head),
    never a wrong booking.

    OI-2461: a SKIPPED lookup (the fallback cap or the rate-limit stop) is
    DEFERRED, never ``None`` — the ``None`` path advances ``attempts`` and
    eventually escalates to the terminal ``not_executable``, which a skip must
    never cause. A genuine failure still reaches that path unchanged.
    """
    pr_state = (
        _pr_state_from_github(pr_number, owner_repo, snapshot=snapshot)
        if pr_number and owner_repo else None
    )
    if pr_state is DEFERRED:
        return _deferred_decision(
            f"PR #{pr_number} state lookup on {owner_repo} was skipped by this "
            "tick's fallback budget (cap or rate limit) — not a failure, nothing "
            "is booked, re-checked next tick (OI-2461)"
        )
    if pr_state == "OPEN":
        return (_draft_wait_decision(pr_number, snapshot)
                or _quiet_wait_decision(pr_number, snapshot) or {"kind": "attempt_gate"})
    if pr_state in ("MERGED", "CLOSED"):
        return _pr_retire_decision(pr_number, owner_repo, pr_state, lookup, snapshot)
    return _pr_state_unknown_decision(pr_number, owner_repo, lookup, attempts)


def _pr_retire_decision(
    pr_number: Optional[int],
    owner_repo: Optional[str],
    pr_state: str,
    lookup: Dict[str, Any],
    snapshot: Optional[_GithubSnapshot],
) -> Dict[str, Any]:
    """``MERGED``/``CLOSED`` retires the obligation — live-confirmed (OI-2461).

    This books a TERMINAL retire, so a state taken from the SNAPSHOT is
    confirmed with exactly ONE live read right before it. A state the lookup
    already read live (the snapshot could not answer, or there is none) needs
    no second read. Anything but the same live answer — a different state, an
    unknown one, or a capped confirmation — books nothing.
    """
    retire_reason = REASON_PR_MERGED if pr_state == "MERGED" else REASON_PR_CLOSED
    if _snapshot_pr_state(pr_number, snapshot) is not None:
        live_state = _confirm_pr_state_live(pr_number, owner_repo, snapshot)
        if live_state is DEFERRED:
            return _deferred_decision(
                f"PR #{pr_number} reads {pr_state} in this tick's snapshot, but "
                "the live-confirm budget ran out before the retire — nothing is "
                "booked, re-checked next tick (OI-2461)"
            )
        if live_state != pr_state:
            _LOG.warning(
                "gate_obligation_runner: PR #%s reads %s in this tick's snapshot "
                "but %r live — deferring instead of retiring on a stale snapshot "
                "fact (OI-2461)",
                pr_number, pr_state, live_state,
            )
            return _deferred_decision(
                f"PR #{pr_number} reads {pr_state} in this tick's snapshot but "
                f"{live_state!r} live — nothing is booked on a snapshot fact, "
                "re-checked next tick (OI-2461)"
            )
    return {
        "kind": "retire",
        "retire_reason": retire_reason,
        "mismatch_detail": lookup.get("detail"),
    }


def _pr_state_unknown_decision(
    pr_number: Optional[int],
    owner_repo: Optional[str],
    lookup: Dict[str, Any],
    attempts: int,
) -> Dict[str, Any]:
    """The PR state could not be determined — a THIRD outcome, not a retire.

    OI-1388: ambiguous evidence must never retire an obligation; an
    unqueryable PR state must not silently gate on it either, since it might
    just as well already be closed.
    """
    if pr_number and owner_repo:
        detail = (
            f"PR #{pr_number} state on {owner_repo} could not be determined "
            "(gh unreachable, timed out, or returned an unrecognised "
            "response) — cannot safely retire or gate it"
        )
    else:
        detail = (
            "PR resolved but its owner/repo could not be determined to "
            "query PR state — cannot safely retire or gate it"
        )
    if attempts >= _UNRESOLVABLE_ESCALATION_ATTEMPTS:
        return {"kind": "escalate", "detail": detail, "mismatch_detail": lookup.get("detail")}
    return {"kind": "unresolvable", "detail": detail}

_DRY_RUN_ACTION_LABELS: Dict[str, str] = {
    "unresolvable": "would_stay_unresolvable",
    "escalate": "would_escalate_not_executable",
    "fulfill_by_evidence": "would_stamp",
    "fulfill_by_failed_evidence": "would_stamp_failed",
    "sha_unverifiable": "would_stay_pending_sha_unverifiable",
    "retire": "would_retire",
    "stay_pending_live": "would_stay_pending_live",
    "stay_pending_dispatch_live": "would_stay_pending_dispatch_live",
    "stay_pending_unmeasured": "would_stay_pending_unmeasured",
    "stay_pending": "would_stay_pending",
    "escalate_stay_pending": "would_escalate_stay_pending",
    "escalate_stay_pending_unmeasured": "would_escalate_stay_pending_unmeasured",
    "attempt_gate": "would_fulfill",
    # OI-2461: a deferred decision writes nothing, so a dry run forecasts the
    # obligation as still pending — distinct from "no PR yet" on purpose.
    "deferred": "would_defer",
    "unreviewed_build": "would_stay_pending",
}


def _with_mismatch_note(outcome: Dict[str, Any], decision: Dict[str, Any]) -> None:
    """Append the rejected-evidence note to a dry-run detail when one was recorded."""
    if decision.get("mismatch_detail"):
        outcome["detail"] = (
            f"{outcome['detail']} (rejected mismatched evidence: {decision['mismatch_detail']})"
        )


def _dry_run_outcome(
    state_dir: Path,
    path: Path,
    record: Dict[str, Any],
    result_index: GateResultIndex, snapshot: Optional[_GithubSnapshot] = None,
) -> Dict[str, Any]:
    """Report the action a real run would take for one obligation — never writes.

    OI-1388 defect 2: runs the exact pre-execution decision
    :func:`fulfill_obligation` would (PR resolution + branch check via
    :func:`resolve_pr_number`, then :func:`_pre_execution_decision`) so the
    summary's retirements/rescues are the real forecast, not a uniform
    "would_fulfill" guess. ``attempt_gate`` is the one decision this cannot
    carry further without actually invoking the gate — not a read-only
    action a dry run may take — so it is reported as an attempt, not an
    outcome.
    """
    dispatch_id = str(record.get("dispatch_id") or path.stem)
    gate = str(record.get("gate") or "")
    if not gate:
        return {
            "dispatch_id": dispatch_id,
            "gate": gate,
            "action": "would_error",
            "detail": "obligation has no gate",
        }

    attempts = int(record.get("attempts") or 0) + 1
    resolution = resolve_pr_number(state_dir, record, snapshot=snapshot)
    decision = _decide(state_dir, record, dispatch_id, gate, resolution, attempts, result_index, snapshot=snapshot)
    outcome: Dict[str, Any] = {
        "dispatch_id": dispatch_id,
        "gate": gate,
        "action": _DRY_RUN_ACTION_LABELS[decision["kind"]],
    }
    if decision["kind"] == "fulfill_by_evidence":
        evidence_path, _evidence_record = decision["evidence"]
        outcome["detail"] = f"would be rescued by the OI-1388 evidence discriminator ({evidence_path})"
        outcome["result_path"] = str(evidence_path)
    elif decision["kind"] == "fulfill_by_failed_evidence":
        evidence_path, _evidence_record = decision["evidence"]
        outcome["detail"] = (
            "would be rescued by the OI-1388 evidence discriminator as a FAILED "
            f"verdict — never a clean pass ({evidence_path})"
        )
        outcome["result_path"] = str(evidence_path)
    elif decision["kind"] == "sha_unverifiable":
        outcome["detail"] = decision.get("detail")
    elif decision["kind"] in ("deferred", "unreviewed_build"):
        outcome["detail"] = decision.get("detail") or _DEFERRED_NO_DETAIL
    elif decision["kind"] == "retire":
        # OI-1508: retire_reason distinguishes the RESOLVED branch's own
        # merged/closed retirement from the pre-existing "branch gone, no
        # PR ever" retirement — resolution.reason is unset for the former
        # (RESOLUTION_RESOLVED never populates it), so it must not be used
        # as the fallback text there.
        retire_reason = decision.get("retire_reason")
        if retire_reason in (REASON_PR_MERGED, REASON_PR_CLOSED):
            state_word = "merged" if retire_reason == REASON_PR_MERGED else "closed without merge"
            outcome["detail"] = (
                f"PR #{resolution.pr_number} is {state_word} and no rescuing "
                f"{gate} evidence was found"
            )
        else:
            outcome["detail"] = resolution.reason or "dispatch died without ever producing a PR; branch gone"
        _with_mismatch_note(outcome, decision)
    elif decision["kind"] == "stay_pending_live":
        outcome["detail"] = (
            "dispatch branch is gone on GitHub but the dispatch is still RUNNING "
            "(occupancy lock held) — not pushed yet, NOT retired (OI-1532)"
        )
        _with_mismatch_note(outcome, decision)
    elif decision["kind"] == "stay_pending_dispatch_live":
        outcome["detail"] = decision.get("detail") or (
            "PR is open but the obligation's own dispatch is still running "
            "(occupancy lock held) — not gated against the previous head"
        )
    elif decision["kind"] == "stay_pending_unmeasured":
        outcome["detail"] = (
            "dispatch branch is gone on GitHub but liveness could not be measured "
            "(no occupancy lock file or probe failed) — staying pending rather than "
            "retiring on ambiguous evidence (OI-1532)"
        )
        _with_mismatch_note(outcome, decision)
    elif decision["kind"] == "escalate_stay_pending":
        outcome["detail"] = (
            f"obligation has waited {attempts} attempts for a PR that never appeared "
            f"(branch exists or undetermined) — escalating the unbounded wait to a "
            f"loud terminal outcome (OI-1532)"
        )
    elif decision["kind"] == "escalate_stay_pending_unmeasured":
        outcome["detail"] = (
            "dispatch branch is gone on GitHub and liveness could not be measured "
            f"for {attempts} consecutive attempts — an unmeasurable state that "
            "never resolves is a measurement defect, not a wait; escalating to a "
            "loud terminal outcome (OI-1587)"
        )
        _with_mismatch_note(outcome, decision)
    elif decision["kind"] in ("unresolvable", "escalate"):
        # OI-1508: decision["detail"] carries the RESOLVED branch's own
        # "PR state undeterminable" message when present — resolution.reason
        # is unset for RESOLUTION_RESOLVED, so it is only the fallback for
        # the pre-existing RESOLUTION_UNRESOLVABLE origin of this branch.
        outcome["detail"] = decision.get("detail") or resolution.reason
        _with_mismatch_note(outcome, decision)
    return outcome


def _rejected_evidence_note(gate: str, decision: Dict[str, Any]) -> str:
    """Render the audit note for evidence a decision REJECTED, or ``""``.

    Two rejected shapes reach a retire/escalate/stay-pending record (OI-1571
    tak 3 meets OI-1532): a proven ``mismatch`` (the verdict is about another
    commit) and an ``unverifiable`` binding (whether it is current could not
    even be determined). The note must name the shape accurately — claiming
    "about a DIFFERENT commit" for a merely unverifiable record would assert
    as proven what was actually unmeasurable. ``decision["mismatch_detail"]``
    carries the underlying detail text either way (both shas for a mismatch,
    the missing-sha explanation for the unverifiable case).
    """
    detail = decision.get("mismatch_detail")
    if not detail:
        return ""
    if decision.get("rejected_evidence") == "unverifiable":
        return (
            f" A prior {gate} result exists for this dispatch but its sha "
            f"binding to the PR head could not be verified ({detail}); it was "
            "rejected as rescue evidence, never silently reused (OI-1571 tak 3)."
        )
    return (
        f" A prior {gate} result exists for this dispatch but is about a "
        f"DIFFERENT commit ({detail}) and was "
        "rejected as rescue evidence, never silently reused (OI-1571 tak 3)."
    )


def _book_obligation_outcome(path: Path, **fields: Any) -> Dict[str, Any]:
    """Book an obligation OUTCOME through ``gate_outcome``, under the result slot's lock (GE-4c).

    The booking lands inside the slot lock the gate's record and its
    ``review_gate_result`` receipt were written under, with the attempt identity
    stamped as ``booked_for``; it returns the obligation record, like
    ``update_obligation``. Only OUTCOMES go through here (fulfilled/failed/
    not_executable because a run ended): scheduling state — claims, counters,
    ``dispatch_still_running`` — keeps ``update_obligation``. ``fields`` must
    name that record in ``result_path`` (every outcome booking does): it is the
    slot whose lock this booking joins, never inferred from the obligation file.
    """
    from gate_outcome import GateObligation, commit_obligation_outcome  # deferred: it imports gate_recorder

    record_path = fields.get("result_path")
    if not record_path:
        raise ValueError("an obligation outcome names the result record it books (result_path)")
    return commit_obligation_outcome(GateObligation(path=path, fields=fields), result_path=Path(record_path))


def _book_existing_evidence(
    path: Path,
    record: Dict[str, Any],
    decision: Dict[str, Any],
    outcome: Dict[str, Any],
    *,
    dispatch_id: str,
    gate: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    """Book the obligation from a verdict a gate already produced, never run again.

    ``decision`` is a ``fulfill_by_evidence`` or ``fulfill_by_failed_evidence``
    decision (:func:`_evidence_decision`); :func:`_fulfilling_result` never hands
    either a not_executable or undecided-status record. Two callers: the
    pre-execution rescue in :func:`fulfill_obligation`, and the recheck under the
    run lock (:func:`_guard_launch`, R10), where a verdict that landed while this
    launch was on its way is booked the same way.
    """
    evidence_path, evidence_record = decision["evidence"]
    evidence_pr_number = evidence_record.get("pr_number") or record.get("pr_number")
    booked = {
        "pr_number": evidence_pr_number,
        "branch": evidence_record.get("branch") or record.get("branch"),
        "attempts": attempts,
        "last_attempt_at": now,
        "resolved_at": now,
        "result_path": str(evidence_path),
        "fulfilled_by": gate,
        "takeover_gate": None,
        "evidence_result_path": str(evidence_path),
    }
    if decision["kind"] == "fulfill_by_evidence":
        # OI-1388 defect 1: a gate already produced a complete-evidence PASS
        # for this dispatch+gate — book it fulfilled, never retired/escalated
        # as unreviewed, regardless of why the retirement/escalation path was
        # about to fire. BETA3-C2: this branch is PASS-only — a DECIDED FAIL
        # takes the fulfill_by_failed_evidence branch below instead.
        # OI-1764 point 2: this early (pre-execution) route computes the same
        # fast-fulfillment warning the late (post-execution) route always does
        # for the same terminal outcome — two routes to the same
        # STATUS_FULFILLED outcome must carry the same tripwire.
        fast_fulfillment_warning = _flag_fast_fulfillment_if_evidence_predates_attempt(
            evidence_path, gate, evidence_pr_number, dispatch_id,
        )
        updated = _book_obligation_outcome(
            path,
            status=STATUS_FULFILLED,
            reason="fulfilled_by_existing_evidence",
            reason_detail=(
                f"{gate} already produced a complete-evidence PASS for "
                f"dispatch {dispatch_id} ({evidence_path}) — OI-1388 defect 1: "
                "a dispatch a gate already reviewed must never be retired or "
                "escalated as unreviewed"
            ),
            **booked,
        )
        outcome["action"] = STATUS_FULFILLED
        outcome["detail"] = (
            "rescued by the OI-1388 evidence discriminator — a gate had "
            "already reviewed and approved this dispatch"
        )
        outcome["result_path"] = updated.get("result_path")
        if fast_fulfillment_warning:
            outcome["fast_fulfillment_warning"] = fast_fulfillment_warning
        return outcome

    # BETA3-C2 (2026-08-26): a gate already produced a complete-evidence
    # FAIL/ERRORED/BLOCKED verdict for this dispatch+gate. The obligation IS
    # discharged — a gate genuinely reviewed this dispatch — but it must never
    # be stamped STATUS_FULFILLED: every consumer that counts "reviewed" work
    # treats fulfilled as a clean bill, and PR #1692's own glm_gate verdict on
    # itself (pr-1692-glm_gate.json — a real ``fail`` with contract_hash and
    # report_path both populated) is the live record of exactly what that
    # would launder: a rejection rewritten into a pass. STATUS_FAILED is the
    # pre-existing, already terminal vocabulary member gate_obligations.py
    # defines for exactly this shape (see TERMINAL_STATUSES and
    # producer_freshness.scan_gate_obligations's own "fulfilled /
    # not_executable / failed" doc comment).
    _passed, verdict_reason = _gate_is_pass(evidence_record)
    updated = _book_obligation_outcome(
        path,
        status=STATUS_FAILED,
        reason="failed_by_existing_evidence",
        reason_detail=(
            f"{gate} already produced a complete-evidence FAIL for "
            f"dispatch {dispatch_id} ({evidence_path}, {verdict_reason}) — "
            "BETA3-C2: the gate DID review this, so the obligation is "
            "discharged, but a rejection must never be booked as fulfilled"
        ),
        **booked,
    )
    outcome["action"] = STATUS_FAILED
    outcome["detail"] = (
        "rescued by the OI-1388 evidence discriminator as a FAILED "
        f"verdict ({verdict_reason}) — a gate had already reviewed and "
        "rejected this dispatch; never a clean pass"
    )
    outcome["result_path"] = updated.get("result_path")
    return outcome


def _temporary_refusal(
    gate: str, pr_number: int, result_status: str, result_reason: str,
) -> Tuple[Optional[str], Optional[str]]:
    """``(reason, detail)`` when a gate result is a temporary refusal, ``(None, None)`` for a terminal one.

    A temporary refusal stays pending under a bounded retry term, then
    escalates loudly (OI-1384) — never burns the obligation on the first one.
    """
    if result_status in _TEMPORARY_RESULT_STATUSES:
        return "gate_run_in_progress", (
            f"{gate} for PR #{pr_number} is still running — no verdict yet, "
            "not a failure; will be re-attempted on the next run"
        )
    if result_status == STATUS_NOT_EXECUTABLE and result_reason in _TEMPORARY_NOT_EXECUTABLE_REASONS:
        if result_reason == "provider_not_installed":
            temp_cause = "the provider binary is not on PATH in this environment yet"
        else:
            temp_cause = "a config flag has it disabled"
        return REASON_GATE_PARKED, (
            f"{gate} is parked ({result_reason}: {temp_cause}), "
            "not broken — the obligation waits for it to be re-enabled/installed "
            "or for a future run, not permanently refused"
        )
    if result_status in _GATE_RESULT_UNAVAILABLE_STATES:
        return "gate_run_unavailable", (
            f"{gate} for PR #{pr_number} reported unavailable"
            + (f" ({result_reason})" if result_reason else "")
            + " — the provider produced no verdict at all (outage, quota, "
            "timeout, or a failed setup step such as a worktree checkout), "
            "not a judgment on the code; will be re-attempted on the next run"
        )
    if result_status in TERMINAL_STATUSES or result_status in _GATE_RESULT_PASS_STATES:
        return None, None
    # OI-1400: a status that is neither a known terminal obligation state nor
    # a known gate-result pass must NEVER fall through to "fulfilled" — that
    # silent default is exactly how PR #966/#967 in a consumer project landed
    # as vervuld with zero evidence (empty contract_hash, empty report_path).
    # Treat an unrecognised status the same as the other temporary refusals
    # above: pending, loud, and bounded — never a quiet pass.
    _LOG.warning(
        "gate_obligation_runner: unrecognised result status %r for "
        "pr=%s gate=%s (reason=%r) — NOT marking the obligation "
        "fulfilled (OI-1400)",
        result_status, pr_number, gate, result_reason,
    )
    return "gate_status_unknown", (
        f"{gate} for PR #{pr_number} returned an unrecognised result "
        f"status ({result_status!r}) — refusing to record that as "
        "fulfilled; staying pending until a recognised status is seen "
        "or this escalates"
    )


def _read_obligation_record(path: Path) -> Optional[Dict[str, Any]]:
    """The obligation as it is on disk now, ``None`` when it cannot be read (logged)."""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.warning("gate_obligation_runner: obligation %s unreadable on re-read: %s", Path(path).name, exc)
        return None
    return record if isinstance(record, dict) else None


@dataclass
class _LaunchGuard:
    """What :func:`_guard_launch` decided: run while holding ``lock``, book ``evidence``, or refuse.

    Exactly one of ``lock``, ``evidence`` and ``refusal`` is set. ``refusal``
    holds the outcome fields of a launch that does not run; ``record`` is the
    obligation as re-read under the lock.
    """

    record: Dict[str, Any]
    lock: Optional[gate_run_guard.RunLock] = None
    evidence: Optional[Dict[str, Any]] = None
    refusal: Optional[Dict[str, Any]] = None


def _guard_launch(
    state_dir: Path,
    path: Path,
    record: Dict[str, Any],
    *,
    dispatch_id: str,
    gate: str,
    pr_number: int,
    head_sha: str,
    force_rerun: str,
    snapshot: Optional[_GithubSnapshot] = None,
) -> _LaunchGuard:
    """R10: take the run lock of (PR, gate, head), then recheck what may have changed on the way.

    Held elsewhere (another runner, a manual ``request-and-execute``, another
    thread), the launch is refused as ``in_flight``: the lock module logs the
    one line naming the key and the holder's pid, and nothing is written to the
    obligation, so no attempt is counted. Once held, the obligation and the
    evidence are read again (:func:`_recheck_under_lock`): the decision that
    led here was taken before the lock, and another launch may have booked the
    obligation or produced a verdict on this head since.
    """
    lock = gate_run_guard.acquire(state_dir, pr_ref=pr_number, gate=gate, head_sha=head_sha)
    if not lock.acquired:
        return _LaunchGuard(record=record, refusal={
            "action": ACTION_IN_FLIGHT,
            "detail": lock.refusal_text(),
            "run_lock": str(lock.path),
            "holder_pid": lock.holder_pid,
        })
    fresh = _read_obligation_record(path) or record
    refusal, evidence = _recheck_under_lock(
        state_dir, path, fresh, dispatch_id=dispatch_id, gate=gate, pr_number=pr_number,
        head_sha=head_sha, force_rerun=force_rerun, snapshot=snapshot,
    )
    if refusal is not None or evidence is not None:
        lock.release()
        return _LaunchGuard(record=fresh, evidence=evidence, refusal=refusal)
    if force_rerun:
        _LOG.warning(
            "gate_obligation_runner: %s for %s on PR #%s head %s (dispatch %s) -- reason: %s. The round "
            "ledger still refuses a second verdict in a seat that has one on this head (R1)",
            gate_run_guard.FORCE_RERUN_USAGE, gate, pr_number, (head_sha or "unknown")[:12], dispatch_id,
            force_rerun,
        )
        update_obligation(path, force_rerun=gate_run_guard.force_rerun_record(
            force_rerun, head_sha=head_sha, set_by=_FORCE_RERUN_SET_BY,
        ))
    return _LaunchGuard(record=fresh, lock=lock)


def _recheck_under_lock(
    state_dir: Path,
    path: Path,
    fresh: Dict[str, Any],
    *,
    dispatch_id: str,
    gate: str,
    pr_number: int,
    head_sha: str,
    force_rerun: str,
    snapshot: Optional[_GithubSnapshot] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """``(refusal, evidence)`` for a launch that holds the run lock; both ``None``: it runs.

    In this order: an obligation another runner already booked is not run
    again; without a force-rerun, an obligation at the retry cap on this head
    is parked (:func:`_park_at_cap`) unless :func:`_passed_over`, and a decided, complete-evidence verdict
    on this head that landed since the pre-execution decision is booked
    (:func:`_book_existing_evidence`) instead of run over.
    """
    status = fresh.get("status", STATUS_PENDING)
    if status in TERMINAL_STATUSES:
        return {
            "action": status,
            "detail": f"booked {status} by another run while this launch waited for the run lock — not run again",
        }, None
    if force_rerun:
        return None, None
    if gate_run_guard.cap_reached(fresh.get("head_runs"), head_sha) and not _passed_over(fresh, head_sha):
        return _park_at_cap(path, fresh, gate=gate, pr_number=pr_number, dispatch_id=dispatch_id), None
    lookup = _fulfilling_result(
        _index_gate_results(state_dir), dispatch_id, gate, pr_number=pr_number, snapshot=snapshot,
    )
    if lookup["kind"] == "found":
        return None, _evidence_decision(lookup["entry"])
    if lookup["kind"] == "deferred":
        # OI-2461: a verdict may have landed on this head while this launch
        # was on its way, and this tick cannot confirm it — so neither book it
        # nor overwrite it with a run. The launch is refused, nothing is
        # written, and the next tick decides on a fresh snapshot.
        return {
            "action": "pending",
            "detail": lookup.get("detail") or (
                "a verdict on this head may have landed while this launch "
                "waited, but this tick could not confirm it — not run again "
                "this tick (OI-2461)"
            ),
            "deferred": True,
        }, None
    return None, None


def _passed_over(record: Dict[str, Any], head_sha: str, result: Any = None, gate: str = "") -> bool:
    """ADR-080 besluit 3: at the verdict-without-findings cap on this head (the hop's own proof) the declared gate does not run; with ``result``, it did not run in that call."""
    runs, cap = record.get("head_runs"), REASON_VERDICT_WITHOUT_FINDINGS_RETRY_CAP
    ran = [e for e in (result or {}).get("gates") or [] if e.get("gate") == gate and e.get("request_status") == "requested"]
    return record.get("reason") == cap == gate_run_guard.cap_reason(runs) and gate_run_guard.cap_reached(runs, head_sha) and not ran


def _exhausted_seat(result: Any, gate: str) -> Optional[Dict[str, Any]]:
    """The record of a seat this call found no reader for, else None (then :func:`_temporary_refusal` judges, never a pass)."""
    for entry in (result or {}).get("gates") or []:
        if entry.get("gate") == gate and entry.get("request_status") == no_reader_left.CHAIN_EXHAUSTED:
            detail = entry.get("detail")
            return {**(detail if isinstance(detail, dict) else {}), "status": no_reader_left.CHAIN_EXHAUSTED}
    return None


def _wait_without_reader(
    path: Path, outcome: Dict[str, Any], reason: str, detail: str, exhausted: Dict[str, Any], **fields: Any,
) -> Dict[str, Any]:
    """The seat has no reader left: pending, no attempt counted, written only when it says something new."""
    fields = {**fields, "status": STATUS_PENDING, "reason": reason, "reason_detail": detail,
              "no_reader_head": no_reader_left.record_head(exhausted)}
    current = _read_obligation_record(path) or {}
    if any(current.get(key) != value for key, value in fields.items()):
        update_obligation(path, last_attempt_at=utc_now_iso(), **fields)
    outcome.update(action="pending", detail=detail, reason=reason)
    return outcome


def _forget_old_head(path: Path, record: Dict[str, Any], resolution: PrResolution, snapshot) -> Dict[str, Any]:
    """Take ``no_reader_left`` off an obligation whose PR has another head now, also when this tick only waits."""
    if record.get("reason") != REASON_NO_READER_LEFT:
        return record
    head = _snapshot_head_sha(resolution.pr_number, snapshot) or ""
    current = _read_obligation_record(path) or {}  # as it is now: another run may have booked it
    if (current.get("status") != STATUS_PENDING or current.get("reason") != REASON_NO_READER_LEFT
            or _classify_sha_binding(head, current.get("no_reader_head") or "") != "mismatch"):
        return record
    return update_obligation(path, reason=None, reason_detail=None, no_reader_head=None)


def _temporary_refusal_or_hop(record, head_sha: str, result: Any, declared: Tuple[str, str, Any], gate: str, pr_number):
    """:func:`_temporary_refusal` of the declared record, or, when the seat went on (:func:`_passed_over`), the cap reason: that record is old and is not judged.

    A seat without a reader comes back with its own record. At the cap the reason stays the cap's: the request-time hop reads it."""
    exhausted = _exhausted_seat(result, gate)
    if exhausted is not None:
        reason = REASON_VERDICT_WITHOUT_FINDINGS_RETRY_CAP if _passed_over(record, head_sha, result, gate) else REASON_NO_READER_LEFT
        return reason, no_reader_left.text(exhausted, gate, pr_number, no_reader_left.record_head(exhausted)), exhausted
    if _passed_over(record, head_sha, result, gate):
        return REASON_VERDICT_WITHOUT_FINDINGS_RETRY_CAP, f"{gate} passed over on head {head_sha[:8]} (ADR-080 besluit 3); its successor has no verdict yet", None
    return (*_temporary_refusal(gate, pr_number, declared[0], declared[1]), declared[2])


def _park_at_cap(
    path: Path, fresh: Dict[str, Any], *, gate: str, pr_number: int, dispatch_id: str,
) -> Dict[str, Any]:
    """R10: the obligation stays pending under ``gate_run_guard.cap_reason``, which the request-time hop reads."""
    head_runs = fresh.get("head_runs") or {}
    reason = gate_run_guard.cap_reason(head_runs)
    detail = gate_run_guard.cap_detail(gate, pr_number, dispatch_id, head_runs)
    if fresh.get("reason") != reason:
        update_obligation(path, reason=reason, reason_detail=detail)
    return {"action": ACTION_RETRY_CAPPED, "detail": detail, "reason": reason}


def _report_cap_reached(
    path: Path, head_sha: str, result_data: Optional[Dict[str, Any]], outcome: Dict[str, Any],
    *, gate: str, pr_number: int, dispatch_id: str,
) -> None:
    """R10: report ``retry_capped`` when this run brought the obligation to the cap on ``head_sha``.

    ``execute_gate`` counted the run (``gate_run_guard.book_reviewer_run``);
    this reads the count back, never counts again. Only a pending obligation,
    only a known head, only a run in which the reviewer ran. The temporary
    refusal booked just before wrote its own reason, so :func:`_park_at_cap`
    writes the cap reason back.
    """
    if not head_sha or not gate_run_guard.reviewer_ran(result_data):
        return
    fresh = _read_obligation_record(path)
    if not fresh or fresh.get("status") != STATUS_PENDING:
        return
    if gate_run_guard.cap_reached(fresh.get("head_runs"), head_sha):
        outcome.update(_park_at_cap(path, fresh, gate=gate, pr_number=pr_number, dispatch_id=dispatch_id))


def _apply_force_rerun(
    state_dir: Path, resolution: PrResolution, decision: Dict[str, Any], force_rerun: str,
    snapshot: Optional[_GithubSnapshot] = None,
) -> Dict[str, Any]:
    """R10: an operator force-rerun turns a verdict rescue on an OPEN PR into a run; nothing else changes.

    Only a decision in :data:`_FORCEABLE_DECISIONS`, only for a resolved PR,
    and only when gh confirms the PR is still OPEN: a merged or closed PR keeps
    its rescue, and so does a PR whose state cannot be read. A quiet wait
    (OI-3649), a draft wait (item 18) or a wait for another gate (item 19) or CI (item 21) is
    passed too: the operator asked for the run now.
    """
    if force_rerun and decision.get("draft_wait"):
        return {"kind": "attempt_gate", "forced_over": "draft_wait"}
    if force_rerun and decision.get("quiet_wait"):
        return {"kind": "attempt_gate", "forced_over": "quiet_wait"}
    if force_rerun and decision.get("ci_wait"):
        return {"kind": "attempt_gate", "forced_over": "ci_wait"}
    if force_rerun and decision.get("after_gate_wait"):
        return {"kind": "attempt_gate", "forced_over": "after_gate_wait"}
    if not force_rerun or decision["kind"] not in _FORCEABLE_DECISIONS:
        return decision
    if resolution.status != RESOLUTION_RESOLVED or not resolution.pr_number:
        return decision
    owner_repo = resolution.owner_repo or _resolve_github_owner_repo(state_dir)
    if not owner_repo or _pr_state_from_github(resolution.pr_number, owner_repo, snapshot=snapshot) != "OPEN":
        return decision
    return {"kind": "attempt_gate", "forced_over": decision["kind"]}


def _name_draft_override(outcome: Dict[str, Any], decision: Dict[str, Any]) -> Dict[str, Any]:
    """The outcome, naming the draft wait or the wait for CI or another gate when ``--force-rerun`` went over it."""
    if decision.get("forced_over") in ("draft_wait", "ci_wait", "after_gate_wait"):
        outcome["forced_over"] = decision["forced_over"]
    return outcome


def _launch_context(
    record: Dict[str, Any],
    dispatch_id: str,
    pr_number: Optional[int],
    owner_repo: Optional[str],
    snapshot: Optional[_GithubSnapshot],
) -> Tuple[str, str]:
    """(head sha before the run, branch) for a launch — the two pre-run reads.

    OI-2459 round 2: the pre-run baseline reads the tick's snapshot only while
    that snapshot is younger than ``_LAUNCH_HEAD_SNAPSHOT_MAX_AGE_SECONDS`` —
    gates run back to back, so by the third launch the start-of-tick snapshot
    is minutes old and no longer describes "before this run". Older than that,
    the launch reads the live head once. OI-2461: this is not a booking fact
    (it keys the run lock and documents a mid-run push), so a skipped lookup is
    the unknown head, exactly as an unreadable one already is.

    The branch NAME keeps the snapshot: a PR's head branch is the identity of
    the PR, not a moving fact — a push does not change it, and the only
    mid-tick changes (rename/retarget) are seen on the next tick. OI-2461: a
    skipped lookup is likewise just "no name", which degrades to the dispatch
    branch exactly like an unknown one.
    """
    head_sha_before_run = _as_sha(
        _pr_head_sha_for_gate(pr_number, _launch_head_snapshot(snapshot))
    )
    branch_from_gh = (
        _branch_from_github(pr_number, owner_repo, snapshot=snapshot) if owner_repo else ""
    )
    branch = (
        str(record.get("branch") or "").strip()
        or (branch_from_gh if isinstance(branch_from_gh, str) else "")
        or f"dispatch/{dispatch_id}"
    )
    return head_sha_before_run, branch


def _deferred_outcome(
    outcome: Dict[str, Any], decision: Dict[str, Any],
) -> Dict[str, Any]:
    """OI-2461: a deferred decision books NOTHING — no write, no attempt counted.

    The obligation keeps its status, ``attempts`` does not move (so a deferral
    can never escalate it), and no record is touched. The next tick re-decides
    on a fresh snapshot.
    """
    outcome["action"] = "pending"
    outcome["detail"] = decision.get("detail") or (
        "deferred to the next tick — this tick could not confirm the fact a "
        "booking would rest on (OI-2461)"
    )
    outcome["deferred"] = True
    return outcome


def _fulfill_sha_unverifiable(
    path: Path,
    decision: Dict[str, Any],
    outcome: Dict[str, Any],
    *,
    dispatch_id: str,
    gate: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    """OI-1571 tak 3: existing evidence found, its sha binding unverifiable.

    A complete, decided result exists for this dispatch+gate, but whether it
    belongs to the PR's CURRENT head could not be verified (head_sha or the
    record's own commit_sha is missing). Neither the OI-1388 rescue (that
    requires a confirmed MATCH) nor a retire/escalate (that would silently
    discard evidence that might still be current) applies — a third outcome
    that suspends judgement and stays pending, loud about why, so the next
    run gets another chance to verify it.
    """
    update_obligation(
        path,
        status=STATUS_PENDING,
        attempts=attempts,
        last_attempt_at=now,
        reason="sha_binding_unverifiable",
        reason_detail=(
            f"{gate} has existing complete evidence for dispatch "
            f"{dispatch_id} but its sha binding to the PR head could not "
            f"be verified ({decision.get('detail')}) — suspending "
            "judgement (OI-1571 tak 3) rather than silently accepting or "
            "discarding it; will re-check on the next run"
        ),
    )
    outcome["detail"] = "existing evidence found but its sha binding is unverifiable"
    return outcome


def _fulfill_unresolvable_or_escalate(
    path: Path,
    decision: Dict[str, Any],
    resolution: PrResolution,
    outcome: Dict[str, Any],
    *,
    gate: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    """The environment is wrong: a fault, not a wait. Records it distinctly.

    Recorded in a state distinct from ``pending`` so a misconfigured
    obligation can never masquerade as "not yet". It stays retryable — the env
    may be fixed — until it crosses the escalation threshold, where it becomes
    the loud terminal not_executable.

    OI-1508: ``decision["detail"]`` carries the RESOLVED branch's own "PR
    state undeterminable" message when this kind originated there —
    ``resolution.reason`` is unset for RESOLUTION_RESOLVED (only
    RESOLUTION_UNRESOLVABLE/RESOLUTION_AWAITING populate it), so it is only
    the fallback for this block's pre-existing origin.
    """
    reason_source = decision.get("detail") or resolution.reason
    mismatch_note = _rejected_evidence_note(gate, decision)
    update_obligation(
        path,
        status=STATUS_UNRESOLVABLE,
        attempts=attempts,
        last_attempt_at=now,
        reason="unresolvable_repo",
        reason_detail=f"{reason_source}{mismatch_note}",
    )
    outcome["action"] = "unresolvable"
    outcome["detail"] = reason_source
    if decision["kind"] == "escalate":
        update_obligation(
            path,
            status=STATUS_NOT_EXECUTABLE,
            attempts=attempts,
            last_attempt_at=now,
            resolved_at=now,
            reason="unresolvable_timeout",
            reason_detail=(
                f"PR unresolved after {attempts} attempts because the "
                f"environment is misconfigured: {reason_source}. Fix "
                "the project attribution (VNX_PROJECT_ID / "
                "~/.vnx/projects.json / the checkout's git origin remote) "
                f"and reset this obligation to pending.{mismatch_note}"
            ),
        )
        outcome["action"] = "not_executable"
    return outcome


def _fulfill_retire(
    path: Path,
    decision: Dict[str, Any],
    resolution: PrResolution,
    outcome: Dict[str, Any],
    *,
    dispatch_id: str,
    gate: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    """Retire an obligation nothing will ever gate: a merged/closed PR or a gone branch.

    Two terminal shapes, both distinct from ``fulfilled`` — no gate ever
    reviewed this obligation. ``decision["retire_reason"]`` picks between
    them, and the merged/closed shape retires on the PR number while the
    branch-gone shape retires on the dispatch branch.
    """
    mismatch_note = _rejected_evidence_note(gate, decision)
    retire_reason = decision.get("retire_reason", REASON_NO_PR_BRANCH_GONE)
    if retire_reason in (REASON_PR_MERGED, REASON_PR_CLOSED):
        # OI-1508: the RESOLVED branch's own retirement — gh confirmed
        # the PR is no longer open, and the evidence lookup above this
        # branch found no rescuing verdict. Never fires on an OPEN PR
        # (that stays attempt_gate) and never without that lookup.
        state_word = "merged" if retire_reason == REASON_PR_MERGED else "closed without merge"
        update_obligation(
            path,
            status=STATUS_RETIRED,
            pr_number=resolution.pr_number,
            attempts=attempts,
            last_attempt_at=now,
            resolved_at=now,
            reason=retire_reason,
            reason_detail=(
                f"PR #{resolution.pr_number} for dispatch {dispatch_id} is "
                f"{state_word} and no rescuing {gate} evidence was found — "
                f"nothing left for {gate} to guard.{mismatch_note}"
            ),
        )
        outcome["action"] = STATUS_RETIRED
        outcome["detail"] = f"PR #{resolution.pr_number} is {state_word} — retired"
        return outcome

    # OI-1388: the dispatch never produced a PR AND its head branch is
    # gone from origin — nothing will ever gate this obligation.
    # Terminal, distinct from `fulfilled` (no gate ever reviewed it).
    branch_name = f"dispatch/{dispatch_id}"
    update_obligation(
        path,
        status=STATUS_RETIRED,
        branch=branch_name,
        attempts=attempts,
        last_attempt_at=now,
        resolved_at=now,
        reason=REASON_NO_PR_BRANCH_GONE,
        reason_detail=(
            f"dispatch {dispatch_id} never produced a PR and its head "
            f"branch {branch_name} no longer exists on "
            f"{resolution.owner_repo or 'the resolved repo'} — nothing "
            f"left for {gate} to guard.{mismatch_note}"
        ),
    )
    outcome["action"] = STATUS_RETIRED
    outcome["detail"] = "dispatch died without ever producing a PR; branch gone — retired"
    return outcome


def _fulfill_stay_pending_live(
    path: Path,
    decision: Dict[str, Any],
    outcome: Dict[str, Any],
    *,
    dispatch_id: str,
    gate: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    # OI-1532: the branch is gone on GitHub but the dispatch is still
    # RUNNING (its occupancy lock is held by a live process). It has simply
    # not pushed its branch yet. Retiring here was the defect this dispatch
    # fixes (live on 20260830-124500-sidedoor, 13 min runtime, held by
    # pid 82207). Stays pending — NEVER retired — with a named reason so
    # the recorded state says "live, not pushed" and not a generic wait.
    branch_name = f"dispatch/{dispatch_id}"
    mismatch_note = _rejected_evidence_note(gate, decision)
    update_obligation(
        path,
        status=STATUS_PENDING,
        branch=branch_name,
        attempts=attempts,
        last_attempt_at=now,
        reason=REASON_NO_PR_BRANCH_GONE_LIVE,
        reason_detail=(
            f"dispatch {dispatch_id} has no PR yet and its head branch "
            f"{branch_name} is not on GitHub, but the dispatch's occupancy "
            f"lock is held by a live process — it is still running and has "
            f"not pushed yet. Staying pending; a live dispatch must never be "
            f"retired (OI-1532).{mismatch_note}"
        ),
    )
    outcome["action"] = "pending"
    outcome["detail"] = (
        "dispatch still running (occupancy lock held) — not pushed yet, "
        "NOT retired (OI-1532)"
    )
    return outcome


def _fulfill_stay_pending_dispatch_live(
    path: Path,
    decision: Dict[str, Any],
    resolution: PrResolution,
    outcome: Dict[str, Any],
    *,
    state_dir: Path,
    dispatch_id: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    # Fix-forward defect (2026-09-30): the PR is resolved and OPEN, but
    # the obligation's OWN dispatch is positively live — a held occupancy
    # lock. A fix-forward dispatch binds to the existing PR immediately,
    # so the current head is the PREVIOUS round's code until it pushes.
    # Gating that head would waste a full run and book the new obligation
    # with a verdict about code that does not contain the dispatch's
    # changes. Stays pending under its own reason, never terminal, and is
    # deliberately UNBOUNDED by attempts (the kernel releases the lock the
    # instant the holder exits, so the state self-corrects without a
    # timer — same reasoning as the AWAITING branch's stay_pending_live).
    update_obligation(
        path,
        status=STATUS_PENDING,
        attempts=attempts,
        last_attempt_at=now,
        reason=REASON_DISPATCH_STILL_RUNNING,
        reason_detail=(
            f"dispatch {dispatch_id} is still running (its occupancy lock "
            f"at {_occupancy_lock_path(state_dir, dispatch_id)} is held by "
            f"a live process) and has not pushed yet, so PR "
            f"#{resolution.pr_number}'s current head is the previous "
            f"round's code. Not gating it and not booking any verdict "
            f"against it — the obligation stays pending until the dispatch "
            f"has pushed and exited, then it is evaluated against the new "
            f"head."
        ),
    )
    outcome["action"] = "pending"
    outcome["detail"] = decision.get("detail") or (
        "dispatch still running (occupancy lock held) — not gated against "
        "the previous head"
    )
    return outcome


def _fulfill_stay_pending_unmeasured(
    path: Path,
    decision: Dict[str, Any],
    outcome: Dict[str, Any],
    *,
    state_dir: Path,
    dispatch_id: str,
    gate: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    # OI-1532 third state: the branch is gone but liveness could not be
    # measured (no occupancy lock file — the dispatch never created a
    # worktree, a dry-run, a hand-registered obligation, or a lane without
    # occupancy locks — or the flock probe itself failed). This is NOT
    # "dead" and NOT "alive": it is a THIRD answer. Retiring would
    # reintroduce the defect for a live dispatch whose lock file is absent;
    # a silent stay_pending would hide a genuinely dead dispatch. The safe
    # choice is to stay pending (never close on ambiguous evidence, per
    # the OI-1388 docstring) and record the unmeasured state VISIBLY so
    # the freshness monitor and any reader can tell it apart from a normal
    # wait. OI-1587: this wait IS bounded — the decision above escalates
    # it to ``escalate_stay_pending_unmeasured`` once the measurement has
    # failed ``_STAY_PENDING_ESCALATION_ATTEMPTS`` times in a row (the SAME
    # bound the genuine-wait branch uses, never a second one).
    branch_name = f"dispatch/{dispatch_id}"
    mismatch_note = _rejected_evidence_note(gate, decision)
    update_obligation(
        path,
        status=STATUS_PENDING,
        branch=branch_name,
        attempts=attempts,
        last_attempt_at=now,
        reason=REASON_NO_PR_BRANCH_GONE_UNMEASURED,
        reason_detail=(
            f"dispatch {dispatch_id} has no PR yet and its head branch "
            f"{branch_name} is not on GitHub, and liveness could not be "
            f"measured (no occupancy lock file at "
            f"{_occupancy_lock_path(state_dir, dispatch_id)} or the probe "
            f"failed). Staying pending rather than retiring on ambiguous "
            f"evidence — a live dispatch must never be closed unmeasured "
            f"(OI-1532).{mismatch_note}"
        ),
    )
    outcome["action"] = "pending"
    outcome["detail"] = (
        "dispatch branch gone but liveness unmeasurable — staying pending "
        "rather than retiring on ambiguous evidence (OI-1532)"
    )
    return outcome


def _fulfill_escalate_stay_pending_unmeasured(
    path: Path,
    decision: Dict[str, Any],
    outcome: Dict[str, Any],
    *,
    state_dir: Path,
    dispatch_id: str,
    gate: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    # OI-1587: the branch is gone AND liveness could not be measured for
    # _STAY_PENDING_ESCALATION_ATTEMPTS consecutive attempts (≈24h at the
    # 900s cadence). An unmeasured state once is "unknown"; unmeasured 96
    # times in a row is a defect in the MEASUREMENT itself — no amount of
    # extra waiting fixes a probe that never answers, and retiring is
    # still forbidden (ambiguous evidence never closes a live dispatch).
    # Escalate to the SAME loud terminal not_executable the other bounded
    # branches book, under its OWN reason so the record says the liveness
    # measurement failed — never the generic stay_pending_timeout, which
    # would read as "the dispatch simply outwaited a PR".
    branch_name = f"dispatch/{dispatch_id}"
    mismatch_note = _rejected_evidence_note(gate, decision)
    update_obligation(
        path,
        status=STATUS_NOT_EXECUTABLE,
        branch=branch_name,
        attempts=attempts,
        last_attempt_at=now,
        resolved_at=now,
        reason="stay_pending_unmeasured_timeout",
        reason_detail=(
            f"dispatch {dispatch_id} has no PR, its head branch "
            f"{branch_name} is not on GitHub, and liveness could not be "
            f"measured (no occupancy lock file at "
            f"{_occupancy_lock_path(state_dir, dispatch_id)} or the probe "
            f"failed) for {attempts} consecutive attempts (≈ "
            f"{round(attempts * 900 / 3600, 1)}h at the 900s cadence). An "
            "unmeasurable state that never resolves is a measurement "
            "defect, not a wait (OI-1587). Restore the occupancy lock "
            "lane for this dispatch class, or reset this obligation to "
            f"pending if the dispatch is known to be live.{mismatch_note}"
        ),
    )
    outcome["action"] = "not_executable"
    outcome["detail"] = (
        f"liveness unmeasurable for {attempts} consecutive attempts — "
        "escalating the unbounded unmeasured wait to a loud terminal "
        "outcome (OI-1587)"
    )
    return outcome


def _fulfill_escalate_stay_pending(
    path: Path,
    outcome: Dict[str, Any],
    *,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    # OI-1532: the genuine-wait branch (branch exists or its existence
    # undetermined) used to retry FOREVER — no bound, no escalation.
    # Measured on mission-control 2026-08-30: 11 obligations on 776
    # attempts (8+ days) with nothing alarming. After the stay-pending
    # threshold a wait that never produced a PR escalates to the SAME loud
    # terminal not_executable the other bounded branches use, reusing the
    # SAME constant — never a second, drift-prone bound. (The two sibling
    # branches are NOT escalated here: stay_pending_live is deliberately
    # unbounded — kernel-enforced proof of a live process — and
    # stay_pending_unmeasured escalates under its own reason just above,
    # OI-1587.)
    update_obligation(
        path,
        status=STATUS_NOT_EXECUTABLE,
        attempts=attempts,
        last_attempt_at=now,
        resolved_at=now,
        reason="stay_pending_timeout",
        reason_detail=(
            f"obligation waited {attempts} attempts (≈ "
            f"{round(attempts * 900 / 3600, 1)}h at the 900s cadence) for "
            f"a PR that never appeared, with the branch existing or "
            f"undetermined. The unbounded wait is closed loudly: either "
            f"the dispatch is stuck (its gate will never run) or it was "
            f"never going to produce a PR. Reset to pending if the "
            f"dispatch is known to be live (OI-1532)."
        ),
    )
    outcome["action"] = "not_executable"
    outcome["detail"] = (
        f"obligation waited {attempts} attempts for a PR that never "
        f"appeared — escalating the unbounded wait to a loud terminal "
        f"outcome (OI-1532)"
    )
    return outcome


def _fulfill_stay_pending(
    path: Path,
    outcome: Dict[str, Any],
    *,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    # The repo resolves and gh works, but no PR exists yet for the head
    # branch, and the branch is still there (or its existence could not be
    # determined) — a genuine wait: stays pending for the freshness
    # monitor, never closed on ambiguous evidence. OI-1532: now bounded
    # — past _STAY_PENDING_ESCALATION_ATTEMPTS the decision above
    # escalates loudly instead of retrying forever.
    update_obligation(
        path,
        status=STATUS_PENDING,
        attempts=attempts,
        last_attempt_at=now,
    )
    outcome["detail"] = "no PR resolvable yet — stays pending for the freshness monitor"
    return outcome


def _fulfill_by_takeover(
    path: Path,
    outcome: Dict[str, Any],
    takeover_hit: Tuple[str, Path, Dict[str, Any], List[str]],
    *,
    manager: Any,
    gate: str,
    pr_number: int,
    branch: str,
    attempts: int, now: str,
) -> Dict[str, Any]:
    """D2e: book the successor gate's decided verdict against the declared gate's obligation."""
    successor_gate, successor_path, successor_record, hops = takeover_hit
    passed, verdict_reason = _gate_is_pass(successor_record)
    terminal = STATUS_FULFILLED if passed else STATUS_FAILED
    hop_chain = " -> ".join(hops)
    reason = REASON_FULFILLED_BY_TAKEOVER if passed else REASON_FAILED_BY_TAKEOVER
    reason_detail = (
        f"{gate} never produced a decided verdict of its own for PR "
        f"#{pr_number} -- the review-gate takeover chain ({hop_chain}) "
        f"already substituted {successor_gate} as the reader, and "
        f"{successor_gate} produced a complete-evidence verdict "
        f"({verdict_reason}). Booked against {gate}'s obligation with "
        f"resolved_by_gate={successor_gate!r} (D2e)."
    )
    updated = _book_obligation_outcome(
        path,
        status=terminal,
        pr_number=pr_number,
        branch=branch,
        attempts=attempts,
        last_attempt_at=now,
        resolved_at=utc_now_iso(),
        request_path=str(manager._request_path(gate, pr_number)),
        result_path=str(successor_path),
        resolved_by_gate=successor_gate,
        takeover_hops=hops,
        fulfilled_by=successor_gate,
        takeover_gate=successor_gate,
        evidence_result_path=str(successor_path),
        reason=reason,
        reason_detail=reason_detail,
    )
    outcome["action"] = updated.get("status", terminal)
    outcome["request_path"] = updated.get("request_path")
    outcome["result_path"] = updated.get("result_path")
    outcome["resolved_by_gate"] = successor_gate
    outcome["has_required_failure"] = not passed
    return outcome


def _drop_provider_not_installed_result(
    result_file: Path,
    result_status: str,
    result_reason: str,
    *,
    gate: str, pr_number: int,
) -> None:
    """OI-1469: drop the provider_not_installed record this run wrote — an environment fact, not PR evidence."""
    # OI-1469: "provider_not_installed" means the required CLI binary was
    # missing from THIS RUNNER's own process environment (e.g. a
    # launchd/cron PATH that never sourced it) at the moment the shared
    # gate engine checked ``shutil.which`` — a fact about the runner, not
    # about the PR. Booking it in results/ would let a merge-blocking
    # evidence trail be polluted by whichever process happened to run
    # last without the binary on PATH (measured live: PR #1694). Remove
    # the record this fulfilment attempt just caused the engine to write
    # for exactly that reason — the obligation still stays pending below
    # with a named reason, so a later run from a properly configured
    # environment can still fulfil it and write a real result.
    if result_status == STATUS_NOT_EXECUTABLE and result_reason == "provider_not_installed":
        try:
            if result_file.exists():
                result_file.unlink()
                _LOG.warning(
                    "gate_obligation_runner: removed provider_not_installed "
                    "result for pr=%s gate=%s — provider availability is an "
                    "environment fact, not PR evidence (OI-1469)",
                    pr_number, gate,
                )
        except OSError as exc:
            _LOG.debug("could not remove provider_not_installed result for pr-%s-%s: %s", pr_number, gate, exc)


def _fulfill_temporary_refusal(
    path: Path,
    outcome: Dict[str, Any],
    temp_reason: str,
    temp_detail: str,
    *,
    manager: Any, gate: str, pr_number: int,
    branch: str, attempts: int, now: str,
    result_file: Path, result_status: str, result_reason: str,
    result_data: Optional[Dict[str, Any]],
    head_sha_before_run: str, dispatch_id: str,
) -> Dict[str, Any]:
    """A temporary refusal stays pending under a bounded retry term, then escalates loudly."""
    if (result_data or {}).get("status") == no_reader_left.CHAIN_EXHAUSTED:
        return _wait_without_reader(path, outcome, temp_reason, temp_detail, result_data, pr_number=pr_number, branch=branch)
    # Same shape as the `unresolvable` PR-resolution path: stays
    # pending under a bounded retry term, then escalates loudly
    # (OI-1384) — never burns the obligation on the first temporary
    # refusal.
    update_obligation(
        path,
        status=STATUS_PENDING,
        pr_number=pr_number,
        branch=branch,
        attempts=attempts,
        last_attempt_at=now,
        request_path=str(manager._request_path(gate, pr_number)),
        result_path=str(result_file),
        reason=temp_reason,
        reason_detail=temp_detail,
    )
    outcome["action"] = "pending"
    outcome["detail"] = temp_detail
    if attempts >= _TEMPORARY_REFUSAL_ESCALATION_ATTEMPTS:
        escalation_detail = (
            f"{gate} stayed temporarily unavailable ({temp_reason}) for "
            f"{attempts} attempts (last status={result_status!r}, "
            f"reason={result_reason!r}) — escalating to a loud terminal failure"
        )
        # OI-1721: the parked case must read the shared composed
        # constant so the reopen script and this writer can never
        # drift on the literal string; the other temporary refusals
        # keep the generic "<temp_reason>_timeout" composition.
        escalation_reason = (
            REASON_GATE_PARKED_TIMEOUT
            if temp_reason == REASON_GATE_PARKED
            else f"{temp_reason}_timeout"
        )
        _book_obligation_outcome(
            path,
            status=STATUS_NOT_EXECUTABLE,
            pr_number=pr_number,
            branch=branch,
            attempts=attempts,
            last_attempt_at=now,
            resolved_at=utc_now_iso(),
            request_path=str(manager._request_path(gate, pr_number)),
            result_path=str(result_file),
            reason=escalation_reason,
            reason_detail=escalation_detail,
        )
        outcome["action"] = "not_executable"
        outcome["detail"] = escalation_detail
    # R10: execute_gate counted the run; the run that reached the cap parks the obligation.
    _report_cap_reached(
        path, head_sha_before_run, result_data, outcome, gate=gate, pr_number=pr_number,
        dispatch_id=dispatch_id,
    )
    return outcome


def _fulfill_runner_error(
    state_dir: Path,
    path: Path,
    outcome: Dict[str, Any],
    exc: BaseException,
    *,
    gate: str,
    pr_number: int,
    dispatch_id: str,
    branch: str,
    attempts: int,
    now: str,
) -> Dict[str, Any]:
    """A gate that cannot run is a loud registered outcome, never an exception."""
    result_payload = _record_loud_not_executable(
        state_dir,
        gate=gate,
        pr_number=pr_number,
        dispatch_id=dispatch_id,
        reason="runner_error",
        reason_detail=f"{type(exc).__name__}: {exc}",
    )
    _book_obligation_outcome(
        path,
        status=STATUS_NOT_EXECUTABLE,
        pr_number=pr_number,
        branch=branch,
        attempts=attempts,
        last_attempt_at=now,
        resolved_at=utc_now_iso(),
        result_path=str(
            Path(state_dir) / "review_gates" / "results" / f"pr-{pr_number}-{gate}.json"
        ),
        reason="runner_error",
        reason_detail=result_payload.get("reason_detail"),
    )
    outcome["action"] = "not_executable"
    outcome["detail"] = result_payload.get("reason_detail")
    return outcome


def _fulfill_declared_sha_mismatch(
    path: Path, outcome: Dict[str, Any], declared_detail: str, *,
    manager: Any, gate: str, pr_number: int, branch: str, attempts: int,
    now: str, result_file: Path,
) -> Dict[str, Any]:
    """A declared verdict about another commit, with no current successor, stays pending."""
    # OI-1571 tak 3: reached only when the declared gate's OWN on-disk
    # record looks decided enough to fall straight through to the
    # unconditional booking below (its status is a pass/known-terminal
    # shape) -- but "looks decided" is not "is current". A MISMATCH or
    # UNKNOWN_SHA declared_kind here means the takeover walk above ALSO
    # found nothing usable (a match would have short-circuited via
    # takeover_hit, or declared_kind itself would already be USABLE and
    # skip this branch entirely) -- so this is the dead end: neither the
    # declared gate's own evidence nor any successor's is provably about
    # the current head. Never fall through to the unconditional
    # STATUS_FULFILLED default on that basis (measured live, PR #1736: a
    # stale codex_gate PASS from an earlier dispatch against the same PR
    # booked fulfilled with zero takeover, zero rescue markers).
    update_obligation(
        path,
        status=STATUS_PENDING,
        pr_number=pr_number,
        branch=branch,
        attempts=attempts,
        last_attempt_at=now,
        request_path=str(manager._request_path(gate, pr_number)),
        result_path=str(result_file),
        reason="stale_evidence_sha_mismatch",
        reason_detail=(
            f"{gate}'s own result for PR #{pr_number} is decided but "
            f"about a DIFFERENT commit than the PR head "
            f"({declared_detail}) and no takeover successor produced "
            "current evidence either — staying pending, never booking "
            "a verdict about other code (OI-1571 tak 3)"
        ),
    )
    outcome["action"] = "pending"
    outcome["detail"] = declared_detail
    return outcome


def _fulfill_declared_unknown_sha(
    path: Path, outcome: Dict[str, Any], declared_detail: str, *,
    manager: Any, gate: str, pr_number: int, branch: str, attempts: int,
    now: str, result_file: Path,
) -> Dict[str, Any]:
    """A declared verdict whose sha binding cannot be verified, with no successor, stays pending."""
    update_obligation(
        path,
        status=STATUS_PENDING,
        pr_number=pr_number,
        branch=branch,
        attempts=attempts,
        last_attempt_at=now,
        request_path=str(manager._request_path(gate, pr_number)),
        result_path=str(result_file),
        reason="sha_binding_unverifiable",
        reason_detail=(
            f"{gate}'s own result for PR #{pr_number} is decided but "
            f"its sha binding to the PR head could not be verified "
            f"({declared_detail}) and no takeover successor produced "
            "verifiable evidence either — suspending judgement "
            "(OI-1571 tak 3) rather than silently accepting or "
            "refusing it"
        ),
    )
    outcome["action"] = "pending"
    outcome["detail"] = declared_detail
    return outcome


def _fulfill_result_head_moved(
    path: Path, outcome: Dict[str, Any], *,
    manager: Any, gate: str, pr_number: int, branch: str, attempts: int,
    now: str, result_file: Path, result_commit_sha: str, head_sha: str,
    head_sha_before_run: str,
) -> Dict[str, Any]:
    """A result about a commit the re-resolved head no longer is stays pending."""
    # Fix-forward defect (2026-09-30): the result is judged against the
    # head re-resolved AFTER the run. A result whose recorded commit is
    # provably not that head is about superseded code — it must never be
    # booked, even when its evidence is too incomplete for
    # _has_decided_evidence to classify it as a decided MISMATCH above
    # (the two branches above cover complete-evidence records; this one
    # covers the rest without ever weakening them). An UNKNOWN binding
    # (empty sha on either side) is deliberately NOT a mismatch: it keeps
    # the existing "binding unverifiable" handling, exactly as a complete
    # record with a missing sha does above.
    head_moved_detail = (
        f"{gate} result for PR #{pr_number} records commit "
        f"{result_commit_sha[:8] or '?'} but the PR head was "
        f"re-resolved as {head_sha[:8] or '?'} after the gate ran (it "
        f"was {head_sha_before_run[:8] or '?'} before) — the head "
        "moved while the gate ran, so this verdict is about "
        "superseded code and is never booked"
    )
    update_obligation(
        path,
        status=STATUS_PENDING,
        pr_number=pr_number,
        branch=branch,
        attempts=attempts,
        last_attempt_at=now,
        request_path=str(manager._request_path(gate, pr_number)),
        result_path=str(result_file),
        reason="stale_evidence_sha_mismatch",
        reason_detail=(
            f"{head_moved_detail} and no takeover successor produced "
            "current evidence either — staying pending, never booking "
            "a verdict about other code (defect fixed 2026-09-30)"
        ),
    )
    outcome["action"] = "pending"
    outcome["detail"] = head_moved_detail
    return outcome


def _fulfill_book_declared_result(
    path: Path, outcome: Dict[str, Any], *,
    result: Dict[str, Any], result_data: Optional[Dict[str, Any]], result_status: str,
    manager: Any, gate: str, pr_number: int, branch: str, attempts: int,
    now: str, result_file: Path, dispatch_id: str,
) -> Dict[str, Any]:
    """Book the declared gate's own run result, mirroring the status actually persisted."""
    # OI-1943: a review rejection is written as status ``completed`` plus
    # blocking findings, so the status string alone would book it fulfilled.
    # The shared predicate decides; the reason is never null for it.
    rejected = (
        result_data is not None
        and result_status not in TERMINAL_STATUSES
        and _gate_decided_verdict(result_data) == "fail"
    )
    if rejected:
        terminal = STATUS_FAILED
        booking_reason = (
            "required_failure" if result.get("has_required_failure")
            else REASON_FAILED_BY_GATE_VERDICT
        )
        booking_detail = _gate_is_pass(result_data)[1]
    else:
        terminal = result_status if result_status in TERMINAL_STATUSES else STATUS_FULFILLED
        booking_reason = None if not result.get("has_required_failure") else "required_failure"
        booking_detail = None if terminal == STATUS_FULFILLED else f"result status: {result_status}"
    fast_fulfillment_warning = None
    if terminal in (STATUS_FULFILLED, STATUS_FAILED):
        fast_fulfillment_warning = _flag_fast_fulfillment_if_evidence_predates_attempt(
            result_file, gate, pr_number, dispatch_id,
        )
    updated = _book_obligation_outcome(
        path,
        status=terminal,
        pr_number=pr_number,
        branch=branch,
        attempts=attempts,
        last_attempt_at=now,
        resolved_at=utc_now_iso(),
        request_path=str(manager._request_path(gate, pr_number)),
        result_path=str(result_file),
        reason=booking_reason,
        reason_detail=booking_detail,
        fulfilled_by=gate if terminal in (STATUS_FULFILLED, STATUS_FAILED) else None,
        takeover_gate=None,
        evidence_result_path=(
            str(result_file) if terminal in (STATUS_FULFILLED, STATUS_FAILED) else None
        ),
    )
    # Mirror the status actually persisted to disk — never a hardcoded
    # "fulfilled" label, which would lie about a not_executable/failed
    # record and let a caller reading only the label count a burned
    # obligation as vervuld (OI-1400 residu, defect 2).
    outcome["action"] = updated.get("status", terminal)
    outcome["request_path"] = updated.get("request_path")
    outcome["result_path"] = updated.get("result_path")
    outcome["has_required_failure"] = bool(result.get("has_required_failure"))
    if fast_fulfillment_warning:
        outcome["fast_fulfillment_warning"] = fast_fulfillment_warning
    return outcome


def fulfill_obligation(
    state_dir: Path,
    path: Path,
    record: Dict[str, Any],
    *,
    result_index: Optional[GateResultIndex] = None,
    force_rerun: str = "", snapshot: Optional[_GithubSnapshot] = None, no_review: bool = False,
) -> Dict[str, Any]:
    """Attempt fulfilment of one pending obligation.

    Returns a per-obligation outcome dict. Never raises: every failure mode
    is either recorded loudly (gate unreachable → not_executable records) or
    leaves the obligation pending for the freshness monitor to flag.

    ``result_index`` (see :func:`_index_gate_results`) lets :func:`run` build
    the OI-1388 evidence index once per call instead of once per obligation;
    a direct caller (tests) may omit it and one is built on demand.

    ``force_rerun`` (R10) is the operator's reason for running the gate on a
    head where the runner would not: a verdict rescue on an OPEN PR
    (:func:`_apply_force_rerun`) or the retry cap. It never passes the run lock
    (item 14 of the module docstring).
    """
    state_dir = Path(state_dir)
    dispatch_id = str(record.get("dispatch_id") or path.stem)
    gate = str(record.get("gate") or "")
    outcome: Dict[str, Any] = {
        "dispatch_id": dispatch_id,
        "gate": gate,
        "action": "pending",
    }
    if not gate:
        outcome["action"] = "error"
        outcome["detail"] = "obligation has no gate"
        return outcome

    if result_index is None:
        result_index = _index_gate_results(state_dir)

    attempts = int(record.get("attempts") or 0) + 1
    now = utc_now_iso()
    resolution = resolve_pr_number(state_dir, record, snapshot=snapshot)
    record = _forget_old_head(path, record, resolution, snapshot)
    decision = _apply_force_rerun(
        state_dir, resolution,
        _decide(state_dir, record, dispatch_id, gate, resolution, attempts, result_index, snapshot=snapshot),
        force_rerun, snapshot=snapshot,
    )

    if decision["kind"] in ("deferred", "unreviewed_build"):
        return _deferred_or_unreviewed(path, record, decision, outcome)

    if decision["kind"] in ("fulfill_by_evidence", "fulfill_by_failed_evidence"):
        # OI-1388 defect 1 / BETA3-C2: a gate already produced a decided,
        # complete-evidence verdict for this dispatch+gate — booked, never
        # retired/escalated as unreviewed and never run again (R10 item 2:
        # this is the "no run on a head that already has a verdict" rule
        # outside the concurrent case; :func:`_guard_launch` covers that one).
        return _book_existing_evidence(
            path, record, decision, outcome, dispatch_id=dispatch_id, gate=gate, attempts=attempts, now=now,
        )

    if decision["kind"] == "sha_unverifiable":
        return _fulfill_sha_unverifiable(path, decision, outcome, dispatch_id=dispatch_id, gate=gate, attempts=attempts, now=now)

    if decision["kind"] in ("unresolvable", "escalate"):
        return _fulfill_unresolvable_or_escalate(path, decision, resolution, outcome, gate=gate, attempts=attempts, now=now)

    if decision["kind"] == "retire":
        return _fulfill_retire(path, decision, resolution, outcome, dispatch_id=dispatch_id, gate=gate, attempts=attempts, now=now)

    if decision["kind"] == "stay_pending_live":
        return _fulfill_stay_pending_live(
            path, decision, outcome, dispatch_id=dispatch_id, gate=gate, attempts=attempts, now=now)

    if decision["kind"] == "stay_pending_dispatch_live":
        return _fulfill_stay_pending_dispatch_live(
            path, decision, resolution, outcome, state_dir=state_dir, dispatch_id=dispatch_id, attempts=attempts, now=now)

    if decision["kind"] == "stay_pending_unmeasured":
        return _fulfill_stay_pending_unmeasured(
            path, decision, outcome, state_dir=state_dir, dispatch_id=dispatch_id, gate=gate, attempts=attempts, now=now)

    if decision["kind"] == "escalate_stay_pending_unmeasured":
        return _fulfill_escalate_stay_pending_unmeasured(
            path, decision, outcome, state_dir=state_dir, dispatch_id=dispatch_id, gate=gate, attempts=attempts, now=now)

    if decision["kind"] == "escalate_stay_pending":
        return _fulfill_escalate_stay_pending(path, outcome, attempts=attempts, now=now)

    if decision["kind"] == "stay_pending":
        return _fulfill_stay_pending(path, outcome, attempts=attempts, now=now)

    return _fulfill_attempt_gate(
        state_dir, path, record, resolution, _name_draft_override(outcome, decision), dispatch_id=dispatch_id,
        gate=gate, attempts=attempts, now=now, force_rerun=force_rerun, snapshot=snapshot, no_review=no_review,
    )


def _fulfill_attempt_gate(
    state_dir: Path, path: Path, record: Dict[str, Any], resolution, outcome: Dict[str, Any], *,
    dispatch_id: str, gate: str, attempts: int, now: str, force_rerun: str,
    snapshot: Optional[_GithubSnapshot], no_review: bool = False,
) -> Dict[str, Any]:
    """:func:`fulfill_obligation`'s ``attempt_gate`` path: launch under the run lock."""
    if no_review:  # the one path that starts a reviewer; nothing is written, so the next run decides again
        return {**outcome, "detail": "needs a review run, which --no-review does not start"}
    # decision["kind"] == "attempt_gate": a PR is resolved — actually run it.
    pr_number = resolution.pr_number
    owner_repo = resolution.owner_repo or _resolve_github_owner_repo(state_dir)
    # The PR head is captured BEFORE the run so a push that lands DURING the
    # run can be detected, and then re-resolved AFTER it (below, once the
    # result is on disk) so the result is booked against the head that exists
    # at booking time — never the pre-run head. A gate run takes minutes; a
    # result about the pre-run head reads as "current" against that stale
    # snapshot even after a fix-forward push moved the head, which is exactly
    # how the runner booked a verdict about older code onto a new obligation
    # (defect fixed 2026-09-30).
    #
    head_sha_before_run, branch = _launch_context(
        record, dispatch_id, pr_number, owner_repo, snapshot,
    )
    # Late in a tick this head can be newer than the one the decision asked about (item 21).
    waiting = None if force_rerun else _ci_wait_decision(gate, pr_number, snapshot, head_sha_before_run)
    if waiting is not None:
        return _deferred_outcome(outcome, waiting)

    # Scope context for the reviewers: best-effort diff; an unresolvable
    # branch degrades to an empty changed-files list, never to a skip.
    changed_files: List[str] = []
    try:
        from review_gate_manager import _compute_changed_files  # noqa: PLC0415

        changed_files = _compute_changed_files(branch)
    except Exception as exc:  # noqa: BLE001 — degraded scope, not silence
        _LOG.info("changed-files unavailable for %s: %s", branch, exc)

    # R10: one run per head. The run lock is held from here to the end of the
    # run (released in ``finally``); see item 14 of the module docstring.
    launch = _guard_launch(
        state_dir, path, record, dispatch_id=dispatch_id, gate=gate, pr_number=pr_number,
        head_sha=head_sha_before_run, force_rerun=force_rerun, snapshot=snapshot,
    )
    if launch.evidence is not None:
        attempts = int(launch.record.get("attempts") or 0) + 1
        return _book_existing_evidence(
            path, launch.record, launch.evidence, outcome, dispatch_id=dispatch_id, gate=gate,
            attempts=attempts, now=now,
        )
    if launch.lock is None:
        outcome.update(launch.refusal or {})
        return outcome
    return _fulfill_run_gate(
        state_dir, path, outcome, launch, dispatch_id=dispatch_id, gate=gate, pr_number=pr_number,
        branch=branch, changed_files=changed_files, head_sha_before_run=head_sha_before_run,
        attempts=attempts, now=now, force_rerun=force_rerun,
    )


def _fulfill_run_gate(
    state_dir: Path, path: Path, outcome: Dict[str, Any], launch, *, dispatch_id: str, gate: str,
    pr_number: Any, branch: Any, changed_files: List[str], head_sha_before_run: Any,
    attempts: int, now: str, force_rerun: str,
) -> Dict[str, Any]:
    """Run the gate while ``launch.lock`` is held, judge its result, release the lock."""
    try:
        manager = _build_manager(state_dir)
        result = manager.request_and_execute(
            pr_number=pr_number,
            branch=branch,
            review_stack=[gate],
            risk_class="medium",
            changed_files=changed_files,
            mode="per_pr",
            dispatch_id=dispatch_id,
            **({"force_rerun": force_rerun} if force_rerun else {}),
        )
        result_file = manager._result_path(gate, pr_number)
        # Mirror the recorded outcome: a gate the manager could not execute
        # leaves a loud not_executable/failed RESULT record — the obligation
        # must tell the same truth, not a cosmetic "fulfilled".
        result_status, result_reason, result_data = _read_declared_result(
            result_file, gate=gate, pr_number=pr_number)

        # The head is resolved AGAIN here, after the gate ran, and every sha
        # check below is judged against THIS value — the head at booking time.
        # The run takes minutes; a fix-forward push can land mid-run, leaving
        # the result's commit_sha equal to the STALE pre-run head. Judged
        # against the pre-run snapshot that reads as "current" and the
        # obligation is booked with a verdict about code that no longer exists
        # (defect fixed 2026-09-30). ``_get_pr_head_sha_for_gate`` is the same
        # source the pre-run capture used, never a second implementation.
        #
        # OI-2459 round 2: this MUST be the live single call, never the tick's
        # snapshot. The snapshot was taken at the start of the tick (possibly
        # minutes ago, possibly before this very gate ran), so reading it here
        # would judge the result against a head that predates the run — the
        # exactly-2026-09-30 defect reintroduced through the cache. One live
        # ``gh pr view --json headRefOid`` per gate run is the price of booking
        # a verdict about the code that actually exists now.
        head_sha = _get_pr_head_sha_for_gate(pr_number)
        # The commit the result under decision actually records. An empty sha
        # (record has no commit_sha, or no record at all) keeps the existing
        # "binding unverifiable" handling: unknown is never a mismatch.
        result_commit_sha = _result_commit_sha(result_data)
        result_sha_binding = _classify_sha_binding(head_sha, result_commit_sha)

        # D2e: the declared gate's own record can be a permanent dead end
        # (lane_exhausted, PR #1726 measured live) while the review-gate
        # takeover chain already substituted a successor as the reader —
        # see _find_takeover_successor_evidence. Only consulted when the
        # declared gate's OWN record is not ALREADY a decided, complete
        # verdict: when it is, the existing handling below books it exactly
        # as it does today, and a successor is never even looked at (D2e:
        # "bewijs bij de gedeclareerde poort zelf wordt gevonden zoals nu").
        #
        # OI-1571 tak 3: "decided" now also means sha-CURRENT. A stale-but-
        # complete record left on disk by an EARLIER dispatch against the
        # same PR (measured live, PR #1736: an older dispatch's codex_gate
        # PASS survived untouched because this attempt's codex run never
        # overwrote it) used to satisfy the old bool check and skip the
        # takeover walk entirely — declared_kind/declared_detail are reused
        # below, after the walk, so a MISMATCH/UNKNOWN_SHA declared record
        # is never silently trusted by the unconditional fallback either.
        declared_kind, declared_detail, takeover_hit = _declared_evidence_and_takeover(
            manager, result_data, head_sha, gate=gate, pr_number=pr_number)

        if takeover_hit is not None:
            return _fulfill_by_takeover(
                path, outcome, takeover_hit, manager=manager, gate=gate, pr_number=pr_number,
                branch=branch, attempts=attempts, now=now,
            )

        _drop_provider_not_installed_result(
            result_file, result_status, result_reason, gate=gate, pr_number=pr_number)

        temp_reason, temp_detail, result_data = _temporary_refusal_or_hop(
            launch.record, head_sha_before_run, result, (result_status, result_reason, result_data), gate, pr_number)
        if temp_reason is not None:
            return _fulfill_temporary_refusal(
                path, outcome, temp_reason, temp_detail, manager=manager, gate=gate,
                pr_number=pr_number, branch=branch, attempts=attempts, now=now,
                result_file=result_file, result_status=result_status, result_reason=result_reason,
                result_data=result_data, head_sha_before_run=head_sha_before_run, dispatch_id=dispatch_id,
            )

        if declared_kind == _EVIDENCE_MISMATCH:
            return _fulfill_declared_sha_mismatch(
                path, outcome, declared_detail, manager=manager, gate=gate, pr_number=pr_number,
                branch=branch, attempts=attempts, now=now, result_file=result_file,
            )

        if declared_kind == _EVIDENCE_UNKNOWN_SHA:
            return _fulfill_declared_unknown_sha(
                path, outcome, declared_detail, manager=manager, gate=gate, pr_number=pr_number,
                branch=branch, attempts=attempts, now=now, result_file=result_file,
            )

        if result_sha_binding == "mismatch":
            return _fulfill_result_head_moved(
                path, outcome, manager=manager, gate=gate, pr_number=pr_number, branch=branch,
                attempts=attempts, now=now, result_file=result_file,
                result_commit_sha=result_commit_sha, head_sha=head_sha,
                head_sha_before_run=head_sha_before_run,
            )

        return _fulfill_book_declared_result(
            path, outcome, result=result, result_data=result_data, result_status=result_status,
            manager=manager, gate=gate, pr_number=pr_number, branch=branch, attempts=attempts,
            now=now, result_file=result_file, dispatch_id=dispatch_id,
        )
    except Exception as exc:  # noqa: BLE001 — a gate that cannot run is a loud registered outcome
        return _fulfill_runner_error(
            state_dir, path, outcome, exc, gate=gate, pr_number=pr_number, dispatch_id=dispatch_id,
            branch=branch, attempts=attempts, now=now,
        )
    finally:
        launch.lock.release()


def _read_declared_result(
    result_file: Path, *, gate: str, pr_number: Any,
) -> Tuple[str, str, Optional[Dict[str, Any]]]:
    """(status, reason, record) of the declared gate's result file; an unreadable file is ("", "", None).

    A record that parses but is not an object raises out of here (AttributeError)
    on purpose: :func:`_fulfill_run_gate` books that as a runner error.
    """
    result_status = ""
    result_reason = ""
    result_data: Optional[Dict[str, Any]] = None
    try:
        if result_file.exists():
            result_data = json.loads(result_file.read_text(encoding="utf-8"))
            result_status = str(result_data.get("status") or "")
            result_reason = str(result_data.get("reason") or "")
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.debug("result status unreadable for pr-%s-%s: %s", pr_number, gate, exc)
    return result_status, result_reason, result_data


def _result_commit_sha(result_data: Optional[Dict[str, Any]]) -> str:
    """The commit a result record says it reviewed; "" when there is no record object."""
    return (
        str(result_data.get("commit_sha") or "")
        if isinstance(result_data, dict) else ""
    )


def _declared_evidence_and_takeover(
    manager, result_data: Optional[Dict[str, Any]], head_sha: str, *, gate: str, pr_number: Any,
) -> Tuple[str, str, Any]:
    """(declared_kind, declared_detail, takeover_hit); the takeover chain is walked only when the declared record is not usable."""
    declared_kind, declared_detail = (
        _has_decided_evidence(result_data, head_sha) if result_data is not None
        else (_EVIDENCE_NOT_DECIDED, "no result record on disk yet")
    )
    takeover_hit = None
    if declared_kind != _EVIDENCE_USABLE:
        takeover_hit = _find_takeover_successor_evidence(manager, gate, pr_number, head_sha)
    return declared_kind, declared_detail, takeover_hit


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _lifecycle_sweep_step(state_dir: Path, *, write: bool) -> Dict[str, Any]:
    """ADR-045 §6: the sweep's own run on this tick, inside its own guard.

    One run per ``StartInterval`` 900 tick (this runner's plist; no new
    LaunchAgent). A sweep that raises is logged and in the heartbeat, and can
    never change this run's exit code or skip an obligation. A dry run
    (``write=False``) never sweeps: the sweep writes end lines.
    """
    if not write:
        return {"ran": False, "reason": "dry_run"}
    try:
        from dispatch_lifecycle import sweep  # noqa: PLC0415
        result = sweep(state_dir=state_dir)
    except Exception as exc:  # vnx-silent-except: the sweep's heartbeat carries the failure and this tick's own obligations must still run
        _LOG.warning("[gate_obligation_runner] dispatch sweep failed: %r", exc)
        return {"ran": True, "error": f"{type(exc).__name__}: {exc}"}
    return {"ran": True, "abandoned": result.abandoned, "errors": len(result.errors),
            "lifecycle_off": result.lifecycle_off, "heartbeat": result.heartbeat_path}


def run(
    state_dir: Path,
    *,
    write: bool = True,
    since: Optional[str] = None,
    dispatch_prefix: Optional[str] = None,
    force_rerun: str = "", no_review: bool = False,
) -> Dict[str, Any]:
    """Fulfil every in-scope pending obligation under ``state_dir``. Returns a summary.

    ``force_rerun`` (R10) is an operator's reason to run past a verdict rescue
    and the retry cap, for every in-scope obligation (``main`` only allows it
    with ``--dispatch-prefix``). ``swept_run_locks`` names the run-lock files
    of dead holders this run removed (``gate_run_guard.sweep_run_locks``, write
    runs only).

    ``since`` (``YYYY-MM-DD``) and ``dispatch_prefix`` narrow which obligations
    are processed — combinable as an AND. ``obligations_seen`` always reports
    the full store (unaffected by scope); ``obligations_in_scope`` and
    ``pending_after`` are scope-filtered. With neither argument, scope is the
    full store and behavior is unchanged from before scoping existed.

    ``write=False`` (dry run) still touches the network: PR/branch
    resolution (:func:`resolve_pr_number`, called from
    :func:`_dry_run_outcome`) runs the exact same read-only ``gh`` calls the
    real run makes — it queries but never mutates anything. In an
    environment without a usable ``gh`` (missing binary, auth failure,
    timeout), resolution degrades to ``RESOLUTION_UNRESOLVABLE`` exactly as
    the real run would, and the dry run reports that obligation's action as
    ``would_stay_unresolvable`` (or, past the escalation-attempt threshold,
    ``would_escalate_not_executable``) rather than a silent gap in the
    summary.

    ``pending_after`` in a dry run is a CONSERVATIVE forecast, not an exact
    prediction of what the next real run leaves open: it counts an
    obligation whose decision is ``attempt_gate`` (reported as
    ``would_fulfill``) as still pending, because a dry run cannot actually
    invoke the gate to learn whether that attempt would resolve it. The real
    run, by contrast, only counts an obligation as pending when the gate
    invocation itself leaves it ``pending``/``unresolvable`` — a gate that
    resolves on the spot does not count. A dry run therefore never
    UNDER-reports the remaining backlog; it can over-report relative to what
    the next real run actually leaves open.

    ``prs_without_obligation`` (OI-1751) is a THIRD full-store diagnostic,
    alongside ``terminal_evidence_contradictions``: every open PR that
    matches no known ``dispatch/<dispatch_id>`` branch and no ``pr_number``
    already stamped on an obligation record — i.e. a PR the per-obligation
    loop above structurally cannot ever act on, because no obligation was
    ever registered for it. Logged LOUD via ``_LOG.warning`` and (when
    ``write=True``) appended to ``governance_audit.ndjson`` on every call,
    scoped or not, dry-run or not — see :func:`_find_prs_without_obligation`.

    ``stale_terminal_evidence`` (OI-1764) is a further full-store, read-only
    diagnostic, SCOPED TO OPEN PRs (PR #1865 review fix-forward — a closed
    PR's head is frozen, so re-checking it forever would only repeat the
    same finding as permanent noise): every already-TERMINAL obligation for
    a currently open PR (skipped outright by the per-obligation loop below)
    whose own evidence record's ``commit_sha`` no longer binds to the PR's
    current head — a later commit landed on the same PR after the
    obligation already closed. Split into
    ``stale_terminal_evidence_mismatch_count`` (evidence provably about
    other code) and ``stale_terminal_evidence_unknown_count`` (binding
    undeterminable, INCLUDING a failed/suspect open-PR list — see
    :func:`_stale_terminal_evidence`) — neither counts toward
    ``pending_after``, which means "not yet reviewed"; these obligations
    WERE reviewed, just not of the code now on the PR. Never mutated by this
    function. Shares its open-PR list with ``prs_without_obligation`` below
    via :func:`_list_open_prs` — a single ``gh pr list --state open`` call
    per :func:`run`, not two.

    OI-2459: every PR and branch fact the per-obligation loop needs comes from
    ONE lazily built :class:`_GithubSnapshot` — at most one ``gh pr list
    --state all`` and, only when a branch check is actually needed, one ``gh
    api --paginate .../git/matching-refs/heads/dispatch/`` — so the tick's gh
    cost is constant in the obligation count. A failed fetch degrades to the
    per-call paths unchanged; a failed snapshot is never read as "no PRs".
    """
    state_dir = Path(state_dir)
    outcomes: List[Dict[str, Any]] = []
    pending_after = 0
    lifecycle_sweep = _lifecycle_sweep_step(state_dir, write=write)
    try:
        obligations = list(iter_obligations(state_dir))
    except ValueError as exc:
        # An unreadable obligation is surfaced, not skipped — same contract
        # as the freshness monitor's source_unreadable finding.
        return {"state_dir": str(state_dir), "error": str(exc), "outcomes": [],
                "pending_after": -1, "lifecycle_sweep": lifecycle_sweep}
    scoped: List[Tuple[Path, Dict[str, Any]]] = [
        (path, record)
        for path, record in obligations
        if _in_scope(path, record, since=since, dispatch_prefix=dispatch_prefix)
    ]
    # OI-1663: sweep every stale provider_not_installed result left by ANY
    # process (not just this runner's own fulfilment calls below) before
    # building the evidence index, so a swept record can never be read back
    # as a candidate. write=False (dry run) must never mutate anything, so
    # the sweep — like the fulfilment loop itself — only runs when write=True.
    sweep_result = (
        _sweep_stale_provider_not_installed_results(state_dir)
        if write
        else ProviderNotInstalledSweepResult(removed=[], unreadable=[])
    )
    swept_provider_not_installed = sweep_result.removed
    # R10: the lock files of holders that died; a live holder's file stays.
    swept_run_locks = gate_run_guard.sweep_run_locks(state_dir) if write else []
    # OI-1388 defect 2: built once per run, not per obligation, and shared by
    # both the write path and the dry-run path — the same index feeds the
    # same decision tree (_pre_execution_decision) either way, so the two
    # paths can never diverge.
    result_index = _index_gate_results(state_dir)
    # OI-2459: the tick's GitHub context — the owner/repo plus the ONE PR
    # snapshot and branch listing every obligation (and the read-only
    # diagnostics below) share. Both halves of the snapshot are fetched
    # lazily on first use, so a tick that needs neither still asks GitHub
    # only for the open-PR list.
    owner_repo_for_sweep, snapshot = _tick_github_context(state_dir)
    for path, record in scoped:
        if record.get("status", STATUS_PENDING) in TERMINAL_STATUSES:
            continue
        if not write:
            outcome = _dry_run_outcome(state_dir, path, record, result_index, snapshot)
            outcomes.append(outcome)
            if outcome["action"] in _DRY_RUN_OPEN_ACTIONS:
                pending_after += 1
            continue
        outcome = fulfill_obligation(
            state_dir, path, record, result_index=result_index, force_rerun=force_rerun,
            snapshot=snapshot, **({"no_review": True} if no_review else {}),
        )
        outcomes.append(outcome)
        # R10: in_flight and retry_capped leave the obligation open as well.
        if outcome["action"] in _OPEN_ACTIONS:
            pending_after += 1
    action_counts = _count_actions(outcomes)
    # Read-only diagnostic over the FULL (unscoped) store — a --since/
    # --dispatch-prefix slice must not hide an already-burned record outside
    # it. Never rewrites anything (see _terminal_evidence_contradictions).
    contradiction_report = _terminal_evidence_contradictions(obligations, result_index, snapshot)
    # OI-1764 fix-forward: both _stale_terminal_evidence and
    # _find_prs_without_obligation need the open-PR list — resolved ONCE
    # here and shared, never a second `gh pr list --state open` call.
    #
    # PR #1865 review (second fix-forward): an unresolvable owner/repo used
    # to degrade straight to {"prs": [], "suspect": False} — indistinguishable
    # from "resolved, genuinely zero open PRs", so _stale_terminal_evidence
    # silently read "not checked" as "checked, nothing found". That broke the
    # contract _resolve_github_owner_repo itself documents (None -> the
    # caller surfaces a loud, distinct unresolvable state, never a silent
    # wait) and that resolve_pr_number already honors. It now degrades to
    # {"prs": None, ...}, the SAME "coverage undetermined" shape
    # _list_open_prs returns on an outright gh failure, so
    # _stale_terminal_evidence's existing loud unknown-finding branch below
    # covers this case too — with its own accurate detail text
    # (owner_repo_unresolvable), never the generic "gh failure" wording.
    # prs_without_obligation (OI-1751) is untouched here: it already guards
    # on owner_repo_for_sweep directly and keeps its own documented
    # silent-empty contract for this case.
    open_pr_lookup = _open_pr_lookup(owner_repo_for_sweep)
    # OI-1764: a third full-store, read-only diagnostic, scoped to OPEN PRs
    # only — terminal obligations the loop above skips outright (line
    # ~2981) whose own evidence has since gone stale (a later commit landed
    # on the same PR after the obligation already closed). A closed PR's
    # evidence is never re-examined: its head is frozen, so it would only
    # ever repeat the same finding forever. Never mutates anything, same
    # discipline as contradictions/prs_without_obligation.
    stale_terminal_evidence = _stale_terminal_evidence(obligations, open_pr_lookup, snapshot)
    stale_terminal_evidence_mismatch_count = sum(
        1 for finding in stale_terminal_evidence if finding["binding"] == "mismatch"
    )
    stale_terminal_evidence_unknown_count = sum(
        1 for finding in stale_terminal_evidence if finding["binding"] == "unknown"
    )
    # OI-1751: a second full-store, read-only diagnostic sitting alongside
    # contradictions — the per-obligation loop above can only ever act on a
    # PR that already has an obligation; this is the one place that asks the
    # inverse question over every open PR in the repo. Runs unconditionally
    # (write=True or not) for the same reason contradictions does: it never
    # mutates anything, so scoping or dry-run must never hide it.
    prs_without_obligation = (
        _find_prs_without_obligation(open_pr_lookup["prs"], obligations)
        if owner_repo_for_sweep
        else []
    )
    _report_prs_without_obligation(state_dir, prs_without_obligation, write)
    # OI-2459 round 2 / OI-2461: ONE warning line per budget for a tick that
    # had to skip lookups (the cap, a rate-limit refusal, or the live-confirm
    # cap) — silence when the snapshot answered every lookup. A skipped
    # lookup's obligation is deferred: nothing was written, so it stays in
    # whatever state it had and is re-evaluated on the next tick.
    if snapshot is not None:
        snapshot.fallback.finish()
        snapshot.live_confirms.finish()
    return {
        "state_dir": str(state_dir),
        "timestamp": utc_now_iso(),
        "lifecycle_sweep": lifecycle_sweep,
        "obligations_seen": len(obligations),
        "obligations_in_scope": len(scoped),
        "since": since,
        "dispatch_prefix": dispatch_prefix,
        "outcomes": outcomes,
        "pending_after": pending_after,
        "unresolvable_after": sum(
            1 for o in outcomes if o.get("action") == "unresolvable"
        ),
        "action_counts": action_counts,
        **contradiction_report,
        "stale_terminal_evidence": stale_terminal_evidence,
        "stale_terminal_evidence_mismatch_count": stale_terminal_evidence_mismatch_count,
        "stale_terminal_evidence_unknown_count": stale_terminal_evidence_unknown_count,
        "swept_provider_not_installed": swept_provider_not_installed,
        "swept_run_locks": swept_run_locks,
        "force_rerun": force_rerun or None,
        "provider_not_installed_sweep_unreadable": sweep_result.unreadable,
        "provider_not_installed_sweep_unreadable_count": len(sweep_result.unreadable),
        "prs_without_obligation": prs_without_obligation,
        "prs_without_obligation_count": len(prs_without_obligation),
    }


class UnresolvableProjectError(RuntimeError):
    """The runner cannot attribute its store to a project (no ``--state-dir``
    and no resolvable project_id). Loud on purpose: proceeding would write
    obligations to a fabricated or project-local store (OI-1253)."""


def _default_state_dir() -> Path:
    import vnx_paths  # noqa: PLC0415

    paths = vnx_paths.ensure_env()
    project_root = Path(paths["PROJECT_ROOT"])
    project_id = vnx_paths._resolve_state_project_id(project_root)
    if project_id is None:
        raise UnresolvableProjectError(
            f"cannot resolve a project_id for project root {project_root}: "
            "the store is unattributable, so obligations cannot be written "
            "safely. A central install's git origin is not a project identity "
            "(it may point at a release-time temp checkout). Pass --state-dir "
            "(~/.vnx-data/<project_id>/state), or set VNX_PROJECT_ID / write a "
            ".vnx-project-id marker for the project whose obligations this "
            "runner fulfils."
        )
    return Path(paths["VNX_STATE_DIR"])


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--state-dir", type=Path, default=None,
        help="VNX state dir (default: resolved via vnx_paths ensure_env)",
    )
    parser.add_argument(
        "--no-write", action="store_true",
        help="Dry run: report pending obligations without fulfilling them",
    )
    parser.add_argument(
        "--since", type=_valid_since_date, default=None,
        help=(
            "Only process obligations declared on/after this date (YYYY-MM-DD). "
            "Falls back to the dispatch_id date prefix when declared_at is "
            "missing/unparseable; an obligation with neither is out of scope."
        ),
    )
    parser.add_argument(
        "--dispatch-prefix", default=None,
        help="Only process obligations whose dispatch_id starts with this string",
    )
    parser.add_argument(
        "--force-rerun", action="store_true",
        help=(
            "R10: run the gate even where the runner would not (a verdict on the PR head, "
            "the retry cap on that head). Needs --reason and --dispatch-prefix; never "
            "passes a run in flight, and the round ledger still refuses a second "
            "verdict in a seat that has one on the head"
        ),
    )
    parser.add_argument("--reason", default=None, help="Why: required with --force-rerun, recorded with it")
    parser.add_argument("--no-review", action="store_true", help="Book existing verdicts only; never start a review")
    parser.add_argument("--json", action="store_true", help="Machine-readable output")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(name)s: %(levelname)s: %(message)s",
    )
    force_rerun = _force_rerun_reason(args)
    if force_rerun is None:
        return 2

    try:
        state_dir = args.state_dir or _default_state_dir()
    except UnresolvableProjectError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 20
    if not Path(state_dir).is_dir():
        print(f"ERROR: state dir not found: {state_dir}", file=sys.stderr)
        return 20

    summary = run(
        state_dir,
        write=not args.no_write,
        since=args.since,
        dispatch_prefix=args.dispatch_prefix,
        force_rerun=force_rerun, no_review=args.no_review,
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        _print_summary(summary)

    if summary.get("error"):
        return 20
    return 11 if summary["pending_after"] > 0 else 0


def _force_rerun_reason(args: argparse.Namespace) -> Optional[str]:
    """The ``--force-rerun`` reason, ``""`` for none, or ``None`` after printing why the flags are refused.

    A force-rerun is an operator decision about named obligations: it needs a
    reason that is recorded, a ``--dispatch-prefix`` so it never sweeps the
    whole store, and a write run (a dry run cannot run a gate).
    """
    reason = (args.reason or "").strip()
    if not args.force_rerun:
        if reason:
            print("ERROR: --reason only applies to --force-rerun", file=sys.stderr)
            return None
        return ""
    if not reason:
        print(f"ERROR: {gate_run_guard.FORCE_RERUN_USAGE} needs a non-empty reason (no silent rerun)", file=sys.stderr)
        return None
    if not args.dispatch_prefix:
        print("ERROR: --force-rerun needs --dispatch-prefix: it reruns named obligations, never the store", file=sys.stderr)
        return None
    if args.no_write:
        print("ERROR: --force-rerun runs a gate; it cannot be combined with --no-write", file=sys.stderr)
        return None
    return reason


def _print_summary(summary: Dict[str, Any]) -> None:
    """The human-readable form of a :func:`run` summary."""
    if summary.get("error"):
        print(f"ERROR: {summary['error']}", file=sys.stderr)
    for outcome in summary["outcomes"]:
        line = f"{outcome['action']}: {outcome.get('dispatch_id')} gate={outcome.get('gate')}"
        if outcome.get("request_path"):
            line += f" request={outcome['request_path']}"
        if outcome.get("result_path"):
            line += f" result={outcome['result_path']}"
        if outcome.get("detail"):
            line += f" ({outcome['detail']})"
        print(line)
    print(
        f"obligations={summary['obligations_seen']} "
        f"pending_after={summary['pending_after']}"
    )
    action_counts = summary.get("action_counts") or {}
    if action_counts:
        breakdown = " ".join(
            f"{action}={count}" for action, count in sorted(action_counts.items())
        )
        print(f"action_counts: {breakdown}")
    swept_run_locks = summary.get("swept_run_locks") or []
    if swept_run_locks:
        print(f"swept_run_locks={len(swept_run_locks)} (lock files of gate runs whose holder died)")
    contradictions = summary.get("terminal_evidence_contradictions") or []
    unchecked = summary.get("terminal_evidence_contradictions_unchecked", 0)
    if contradictions or unchecked:
        print(
            f"terminal_evidence_contradictions={len(contradictions)} unchecked={unchecked} "
            "(already-terminal, evidence says otherwise — NOT auto-fixed, review manually)"
        )
        for c in contradictions:
            print(
                f"  {c['dispatch_id']} gate={c['gate']} status={c['obligation_status']} "
                f"reason={c['obligation_reason']!r} ({c['obligation_reason_bucket']}) "
                f"evidence={c['evidence_result_path']}"
            )
    stale_terminal = summary.get("stale_terminal_evidence") or []
    if stale_terminal:
        print(
            f"stale_terminal_evidence={len(stale_terminal)} "
            f"(mismatch={summary.get('stale_terminal_evidence_mismatch_count', 0)} "
            f"unknown={summary.get('stale_terminal_evidence_unknown_count', 0)}) "
            "— already-terminal, evidence has drifted — NOT auto-fixed, "
            "reopen via scripts/gate_obligation_reopen_stale_evidence.py"
        )
        for s in stale_terminal:
            print(
                f"  {s['dispatch_id']} gate={s['gate']} status={s['obligation_status']} "
                f"binding={s['binding']} evidence={s['evidence_result_path']}"
            )
    unlinked_prs = summary.get("prs_without_obligation") or []
    if unlinked_prs:
        print(
            f"prs_without_obligation={len(unlinked_prs)} "
            "(no review-gate obligation resolves to these PRs — OI-1751, "
            "review manually)"
        )
        for u in unlinked_prs:
            print(f"  PR #{u['pr_number']} branch={u['branch']!r}: {u['reason']}")


if __name__ == "__main__":
    raise SystemExit(main())
