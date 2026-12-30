"""envelope_govern.py — GOVERN-seam entry point for the dispatch_envelope
module family.

Leaf module for its own body, but unlike envelope_prepare.py and
envelope_govern_support.py it is NOT dependency-free: ``_govern`` is the
caller that binds six symbols imported from sibling envelope_* modules
(never from dispatch_envelope itself — the facade imports FROM here, never
the reverse). Moved unchanged from dispatch_envelope.py as PR-4 of the
dispatch-monolith-split (dispatch-monolith-split, PR-4 of 6) — see
dispatch_envelope.py's module docstring for the split's seam order.

Binding note (the rule this whole split obeys): a name-string coupling
(``patch("dispatch_envelope.X")``) resolves against the globals of the
module the CALLER lives in, not the new home of the symbol X. The callers
for ``_archive_dispatch_events`` / ``_clear_dispatch_events`` /
``_receipt_exists_for_dispatch`` / ``_verify_role_application`` /
``_verification_from_report`` / ``_resolve_fix_forward_diff`` are ``_govern``
and the closing helpers it delegates to — all in this module, so every
coupling to those six symbols resolves against ``envelope_govern.<name>``.
dispatch_envelope.py's own ``_govern(...)``
call sites stay in the facade, so ``patch("dispatch_envelope._govern")``
keeps binding unchanged.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dispatch_identity import _IDENTITY_UNRESOLVED  # single canonical sentinel (dispatch-20260804-190000)
from envelope_types import EnvelopeSpec, _AdapterResult
from envelope_prepare import _verify_role_application, _verify_skill_application
from receipt_token_fields import receipt_token_fields
from report_only import phantom_signal
from skill_application import skill_receipt_fields
from envelope_govern_support import (
    _archive_dispatch_events,
    _clear_dispatch_events,
    _name_transient_api_error,
    _publish_phantom_verdict,
    _receipt_exists_for_dispatch,
    _resolve_fix_forward_diff,
    _verification_from_report,
)

logger = logging.getLogger(__name__)

# OI-1017/OI-1048: greppable marker for binding body-contract violations
# on the envelope lanes. When validate_body() rejects the report and the
# adapter claimed success, the receipt status is overridden to
# "contract_invalid" — the converter already knows this status (404 existing
# records) and the observable-only L2 phase (#1415, db7a6046) is superseded.
_CONTRACT_ENFORCE_MARKER = "VNX_CONTRACT_ENFORCE_VIOLATION"

# OI-1179: greppable marker for a dispatch whose WORK succeeded but whose
# receipt could not be written (a proof-chain gap, NOT a work failure). Each
# trail record carries this marker so governance can query the gap and claim
# the dispatch instead of writing it off as failed.
_RECEIPT_EMIT_FAILURE_MARKER = "VNX_RECEIPT_EMIT_FAILURE"

# Trail filename: append-only NDJSON written next to the receipt ledger
# (falling back to the data dir when the state dir is the very thing that
# refused the write). Consumed by governance to surface proof-chain gaps.
_RECEIPT_EMIT_FAILURES_FILENAME = "receipt_emit_failures.ndjson"


def _record_receipt_emit_failure(
    spec: EnvelopeSpec,
    reason: str,
    *,
    work_status: str,
) -> None:
    """Record — loudly and durably — that a dispatch has no proof chain.

    The receipt write failed, but that is a PROOF problem, not a WORK problem:
    the dispatch's work fate is ``work_status`` regardless of whether the
    receipt landed. This function logs an ERROR (never silent) and appends a
    greppable NDJSON trail record so governance can claim the receiptless
    dispatch instead of writing it off as failed.

    Best-effort write: the state dir may be exactly the location that refused
    the receipt write (a read-only version store), so the trail is attempted
    in the state dir first and the data dir second. If neither is writable,
    the ERROR log line remains the trail — the gap is never silent.
    """
    record = {
        "marker": _RECEIPT_EMIT_FAILURE_MARKER,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "dispatch_id": spec.dispatch_id,
        "terminal_id": spec.terminal_id,
        "provider": spec.provider,
        "work_status": work_status,
        "reason": reason,
    }
    line = json.dumps(record, separators=(",", ":")) + "\n"
    targets = [spec.state_dir, spec.data_dir]
    for target in targets:
        if target is None:
            continue
        try:
            path = Path(target) / _RECEIPT_EMIT_FAILURES_FILENAME
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    fh.write(line)
                    fh.flush()
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            logger.error(
                "envelope._govern: %s dispatch=%s work_status=%s — receipt emit "
                "failed, proof-chain gap recorded at %s: %s",
                _RECEIPT_EMIT_FAILURE_MARKER,
                spec.dispatch_id,
                work_status,
                path,
                reason,
            )
            return
        except OSError as _trail_exc:
            logger.warning(
                "envelope._govern: could not write proof-chain-gap trail to %s "
                "dispatch=%s: %s",
                target,
                spec.dispatch_id,
                _trail_exc,
            )
    logger.error(
        "envelope._govern: %s dispatch=%s work_status=%s — receipt emit failed "
        "and NO proof-chain-gap trail could be written (state and data dirs "
        "both refused): %s",
        _RECEIPT_EMIT_FAILURE_MARKER,
        spec.dispatch_id,
        work_status,
        reason,
    )


# ADR-043 (K2a-2): the producer part of the run_id of every cost-ledger line
# this GOVERN step writes: <project_id>:envelope_govern:<dispatch_id>:<attempt>.
COST_LEDGER_PRODUCER = "envelope_govern"


def _book_ledger_run(
    spec: EnvelopeSpec,
    adapter_result: _AdapterResult,
    start_time: datetime,
    end_time: datetime,
    model: str,
) -> tuple:
    """Write this attempt's cost-ledger line when it is a builder run on a claude harness or a codex/kimi lane.

    Returns ``(record, None)`` when the line landed, in the ledger or in its
    spool (ADR-043 §6), and ``(None, None)`` for a lane or role that does not
    write the ledger yet. A codex/kimi builder run (K2b) books through
    :func:`_book_cli_builder_run`, which is fail-open: a refusal is
    ``(None, None)`` too and the receipt is then priced from the old event.
    When the harness ledger refuses the record
    (``CostLedgerRefusal``, e.g. an unknown model), or neither the ledger nor
    the spool took the line (``CostLedgerWriteError``: the outcome is unknown),
    or the line cannot be built at all, it returns ``(None, reason)``: the
    caller then writes NO receipt and records the proof-chain gap (OI-1179)
    with that reason, loud, and books no new attempt. A receipt for this
    attempt without its cost line would carry a cost the ledger does not have
    (ADR-005, ADR-043 "Gevolgen").
    """
    from harness_run_cost import (  # noqa: PLC0415
        BuilderRun,
        book_cli_builder,
        books_cli_run,
        lane_model,
        ledger_project_id,
        record_builder_run,
        writes_builder_run,
    )

    if books_cli_run(spec.provider, spec.role):
        from provider_costs import costs_path_in  # noqa: PLC0415

        # K2b, fail-open: a refused booking is (None, None), and _receipt_cost
        # then prices the receipt from the old event rather than withholding it,
        # because a dispatch with no receipt at all is the worse failure.
        record, _reason = book_cli_builder(
            provider=spec.provider, model_requested=model, started=start_time, ended=end_time,
            token_usage=getattr(adapter_result, "token_usage", None),
            spawn_refused=getattr(adapter_result, "spawn_refused", None),
            project_id=ledger_project_id(spec.state_dir), producer=COST_LEDGER_PRODUCER,
            ref=spec.dispatch_id,
            # The store this dispatch resolved, not the ambient env: the receipt
            # and the report of this attempt land in the same one.
            ledger_path=costs_path_in(spec.data_dir),
        )
        return record, None
    if not writes_builder_run(spec.provider, spec.role):
        return None, None
    # A spawn refused before the adapter resolved a model carries the plan's
    # placeholder: book it with the model the lane would have run.
    run = BuilderRun(
        provider=spec.provider, model=lane_model(spec.provider, model), started=start_time, ended=end_time,
        session_id=adapter_result.session_id, spawn_refused=adapter_result.spawn_refused,
    )
    try:
        record = record_builder_run(
            run, project_id=ledger_project_id(spec.state_dir),
            producer=COST_LEDGER_PRODUCER, dispatch_id=spec.dispatch_id,
        )
    except Exception as exc:  # noqa: BLE001 — every failure to book the cost withholds the receipt, loud
        return None, f"cost ledger line not written ({type(exc).__name__}): {exc}"
    return record, None


def _receipt_cost(
    spec: EnvelopeSpec,
    adapter_result: _AdapterResult,
    model: str,
    ledger_record: Optional[Dict[str, Any]],
) -> tuple:
    """``(cost_usd, cost_source, cost_ledger_run_ids)`` for this dispatch's receipt.

    A builder run that booked a line — on a claude harness lane, or on
    codex/kimi since K2b — takes the values of the record ``_book_ledger_run``
    wrote, not a second computation. Every other lane (the rest until K3, the
    seats on any of these lanes until K3/K4a, and a CLI run whose booking the
    ledger refused): the price via ``provider_dispatch._compute_cost``
    (OI-882) and the old ``emit_provider_cost`` event, both best-effort as
    they always were here.
    """
    if ledger_record is not None:
        return ledger_record["cost_usd"], ledger_record["cost_source"], [ledger_record["run_id"]]
    cost_usd, cost_source = None, None
    try:
        from provider_dispatch import _compute_cost  # noqa: PLC0415
        cost_usd, cost_source = _compute_cost(spec.provider, model, adapter_result.token_usage)
    except Exception as _cost_exc:  # noqa: BLE001 — cost must never break receipt emission
        logger.debug(
            "envelope._govern: cost compute failed dispatch=%s provider=%s (non-fatal): %s",
            spec.dispatch_id, spec.provider, _cost_exc,
        )
    try:
        from provider_costs import emit_provider_cost  # noqa: PLC0415
        from harness_run_cost import ledger_project_id
        _cost_pid = ledger_project_id(spec.state_dir)
        tokens = adapter_result.token_usage or {}
        emit_provider_cost(
            provider=spec.provider, model=model,
            input_tokens=tokens.get("input") if tokens else None,
            output_tokens=tokens.get("output") if tokens else None,
            cost_usd_estimate=cost_usd, dispatch_id=spec.dispatch_id,
            project_id=_cost_pid, cost_source=cost_source,
        )
    except Exception as _cost_event_exc:  # noqa: BLE001 — cost event must not break receipt
        logger.warning(
            "envelope._govern: cost event emit failed dispatch=%s (non-fatal): %s",
            spec.dispatch_id, _cost_event_exc,
        )
    return cost_usd, cost_source, None


# ---------------------------------------------------------------------------
# GOVERN
# ---------------------------------------------------------------------------


def _clear_archived_event_stream(spec: EnvelopeSpec, archive_ok: bool) -> None:
    """Truncate this dispatch's live event stream once its receipt is written.

    OI-878/OI-902: truncate the live event stream now that the archive
    (top of _govern) and the receipt write are complete. Best-effort.
    OI-918: only when the archive step actually succeeded (or had nothing
    to archive) — clearing after a FAILED archive would destroy exactly
    the events we wanted to preserve. On an archive failure the live file
    is left in place for the next dispatch's write-side boundary guard
    (#1276) to rotate, which is the second line of defence it exists for.
    """
    if archive_ok:
        _clear_dispatch_events(spec.terminal_id, spec.dispatch_id)
    else:
        logger.warning(
            "envelope: end-dispatch clear skipped terminal=%s dispatch=%s — "
            "archive failed; live file left for the next dispatch's boundary guard",
            spec.terminal_id, spec.dispatch_id,
        )


def _log_govern_outcome(
    spec: EnvelopeSpec,
    adapter_result: _AdapterResult,
    effective_status: str,
    report_path: Optional[Path],
    receipt_path: Optional[Path],
    contract_warnings: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Log the one closing status line of a GOVERN pass.

    OI-2796: first names a transient API error (``transient_api_error: <line>``)
    on an empty ``adapter_result.error`` when no valid report stands, so the
    ERROR line below and the lane exit carry it instead of "(no error
    captured)". After the receipt on purpose: failure classification still
    reads the same inputs. The status is never changed.

    Three-way, exactly as ``_govern`` did inline: a failed/timeout/empty-
    completion receipt logs an ERROR (dispatch_cli returns only an integer exit
    code for the provider lane, so this line is often the only place the raw
    error surfaces — printed in full), a contract override logs a WARNING, and
    a clean success logs an INFO.
    """
    _name_transient_api_error(adapter_result, report_path, contract_warnings)
    if adapter_result.status != "success":
        # Fail-loud: a failure/timeout/empty-completion receipt must never be silent.
        # dispatch_cli returns only an integer exit code for the provider lane, so this
        # log line is often the only place the raw error surfaces — print it in full.
        logger.error(
            "envelope._govern: dispatch=%s provider=%s status=%s report=%s receipt=%s "
            "completion_len=%d error=%s",
            spec.dispatch_id,
            spec.provider,
            adapter_result.status,
            report_path,
            receipt_path,
            len(adapter_result.completion_text or ""),
            adapter_result.error or "(no error captured)",
        )
    elif effective_status != adapter_result.status:
        logger.warning(
            "envelope._govern: dispatch=%s adapter=%s effective=%s (contract override) "
            "report=%s receipt=%s",
            spec.dispatch_id,
            adapter_result.status,
            effective_status,
            report_path,
            receipt_path,
        )
    else:
        logger.info(
            "envelope._govern: dispatch=%s status=%s report=%s receipt=%s",
            spec.dispatch_id,
            adapter_result.status,
            report_path,
            receipt_path,
        )


def _run_phantom_guard(
    spec: EnvelopeSpec,
    adapter_result: _AdapterResult,
    phantom_diff: Optional[str],
    base_ref: str,
    report_only: tuple = (None, None), report_path: Optional[Path] = None,
) -> None:
    """Run the inline phantom guard for this dispatch. Never fatal.

    P0.2: inline phantom-guard (provider lanes — the kimi/glm/deepseek text-only fabrication
    vector). A delivery worker that reports success with no worktree/branch diff is rejected via
    a corrective failed receipt. worktree_path is unavailable on EnvelopeSpec, so the guard derives
    the dispatch/<id> branch (isolated dispatches) or abstains (never false-rejects). Non-fatal.
    """
    try:
        from phantom_guard import PhantomDecisionContext, record_phantom_if_any  # noqa: PLC0415
        _tok = adapter_result.token_usage or {}
        # Fix-forward: an empty own-worktree/dispatch-branch diff is falsely read as phantom when
        # the dispatch targets an existing PR (spec.pr_id) and pushed its commit onto THAT branch
        # instead — resolve the pushed branch and use its diff when the own diff is empty.
        _effective_diff = _resolve_fix_forward_diff(spec, phantom_diff, base_ref=base_ref)
        # OI-2519 (K-5b r2): the publish wraps the call — a guard that raises
        # publishes nothing, a phantom verdict becomes the governed status.
        _publish_phantom_verdict(record_phantom_if_any(
            dispatch_id=spec.dispatch_id,
            context=PhantomDecisionContext(
                role=spec.role,
                # OI-1614: EnvelopeSpec already carries task_class (threaded from the
                # plan/DispatchSpec at PREPARE) — it was simply never forwarded to the
                # guard, which is why a research/review dispatch on the provider lane
                # was rejected despite the guard's own task_class exemption being
                # correct all along.
                task_class=spec.task_class,
                # From the spec's dispatch_paths alone (report_only.phantom_signal).
                read_only=report_only[0], missing_report=report_only[1],
                # The process exit, unless the report declares a failure (OI-3625).
                # Never the governed status: a contract refusal must not make the
                # guard abstain from an equally empty diff (OI-2519).
                status=_guard_status(adapter_result, report_path),
                worktree_diff=_effective_diff,  # F1: pre-captured before the worktree teardown
            ),
            token_usage=(int(_tok.get("input", 0) or 0) + int(_tok.get("output", 0) or 0)) or None,
            worktree_path=None,
            base_sha=None,
            receipts_file=str(spec.state_dir / "t0_receipts.ndjson"),
            state_dir=spec.state_dir,
            # Attribution fix: the provider lane KNOWS the dispatch's provider
            # and terminal (both on EnvelopeSpec) — pass them so the corrective
            # rejection receipt names the fabricator instead of landing with the
            # sentinel "unknown". Never overwritten by enrichment.
            provider=spec.provider,
            terminal=spec.terminal_id,
        ), adapter_result)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "envelope._govern: phantom-guard check failed (non-fatal) dispatch=%s: %s",
            spec.dispatch_id, exc,
        )
        try:
            from phantom_guard import record_guard_error  # noqa: PLC0415
            record_guard_error(
                dispatch_id=spec.dispatch_id,
                receipts_file=str(spec.state_dir / "t0_receipts.ndjson"),
                error=exc,
            )
        except Exception:  # noqa: BLE001 — the guard-error audit signal must never make _govern fatal
            logger.error("envelope._govern: guard-error audit signal itself failed dispatch=%s", spec.dispatch_id)


def _adopt_stray_report(spec: EnvelopeSpec) -> Optional[Path]:
    """Adopt a stray worker report into the central store. Never fatal.

    A-bis-2 (envelope lane): adopt a stray worker report BEFORE emitting the
    wrapper — mirrors dispatch_govern._govern_impl's a/a2 steps and reuses its
    shared resolver (never a second implementation, see
    dispatch_govern._resolve_worker_report_with_adoption). Search order:
    central store (nothing to do here — emit_unified_report's own idempotent
    early-return already preserves it), then the ephemeral per-dispatch
    worktree (derived the same way run_envelope_headless_plan creates it —
    usually already torn down by GOVERN time, since run_envelope_headless_plan
    calls remove_dispatch_worktree() in a `finally` BEFORE invoking _govern, so
    this is best-effort), then the outer/consumer checkout root — the location
    that actually caught the 2026-09-06 incident (A5/A1): a worker that could
    not see VNX_DATA_DIR guessed the outer checkout's own .vnx-data instead of
    the central store.

    Returns the original stray path when a valid report was relocated, else
    ``None`` (nothing found, a placeholder, an invalid body, or an adoption
    error).
    """
    _report_relocated_from: Optional[Path] = None
    try:
        from dispatch_govern import _resolve_worker_report_with_adoption  # noqa: PLC0415
        from dispatch_worktree_isolation import (  # noqa: PLC0415
            _dispatch_worktree_dir,
            resolve_consumer_project_root,
        )
        from report_body_contract import validate_body as _validate_stray_body  # noqa: PLC0415

        _consumer_root = resolve_consumer_project_root()
        _stray_candidate, _stray_path = _resolve_worker_report_with_adoption(
            spec.dispatch_id, spec.data_dir,
            worktree_path=_dispatch_worktree_dir(_consumer_root, spec.dispatch_id),
            repo_root=_consumer_root,
        )
        if _stray_path is not None:
            _stray_text = _stray_candidate.read_text(encoding="utf-8")
            _stray_result = _validate_stray_body(_stray_text, pr_id=spec.pr_id)
            if _stray_result.valid and not _stray_result.placeholder:
                _central_path = Path(spec.data_dir) / "unified_reports" / f"{spec.dispatch_id}.md"
                _central_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(_stray_path, _central_path)
                _report_relocated_from = _stray_path
                logger.info(
                    "envelope._govern: adopted stray worker report for dispatch=%s: %s -> %s",
                    spec.dispatch_id, _stray_path, _central_path,
                )
    except Exception as exc:  # noqa: BLE001 — adoption is best-effort, never blocks GOVERN
        logger.warning(
            "envelope._govern: stray-report adoption failed dispatch=%s (non-fatal): %s",
            spec.dispatch_id, exc,
        )
    return _report_relocated_from


def _emit_govern_report(
    spec: EnvelopeSpec,
    adapter_result: _AdapterResult,
    duration: float,
    emit_unified_report: Any,
    start_time: Optional[datetime] = None,
) -> Optional[Path]:
    """Emit the unified report for this dispatch. Never fatal.

    OI-3064: ``start_time`` is the attempt start. A report on disk older than it
    belongs to an earlier attempt (a refire) and is rotated to
    ``<id>.attempt-<n>.md`` so this attempt's output is not discarded.

    REPORT first — idempotent: worker-written file is preserved, not
    overwritten. OI-903: on failure/timeout, a killed worker's partial report
    is preserved under a .partial.md sidecar so the canonical report stays
    contract-compliant while the partial output remains retrievable.

    ``emit_unified_report`` is passed in by ``_govern`` (imported lazily there)
    so the tests that patch ``governance_emit.emit_unified_report`` keep
    binding. An emit failure is one error log and a ``None`` report path.
    """
    report_path: Optional[Path] = None
    try:
        report_path = emit_unified_report(
            dispatch_id=spec.dispatch_id,
            terminal_id=spec.terminal_id,
            provider=spec.provider,
            model=spec.model or "",
            instruction=spec.instruction,
            response_text=adapter_result.completion_text,
            # The generic wrapper reports the completion text, it never extracts
            # structured findings — None marks "not captured", not a false "zero".
            findings=None,
            duration_seconds=duration,
            data_dir=spec.data_dir,
            # OI-1716: thread the spawn-layer diagnosis into the report so an
            # empty response never falls back to "(no response captured)" when
            # the spawn layer already knows why it produced nothing (proxy
            # unreachable, harness refused to start). Same form as the provider
            # lane (#1834, provider_dispatch._emit_governance).
            spawn_error=getattr(adapter_result, "error", None),
            preserve_partial=adapter_result.status != "success",
            attempt_started_at=start_time,
        )
    except Exception as exc:
        logger.error(
            "envelope._govern: report emit failed dispatch=%s: %s — proceeding to receipt",
            spec.dispatch_id,
            exc,
        )
    return report_path


def _declared_failure_of(report_text: str) -> Optional[str]:
    """The failure status the report declares (``blocked``/``failed``/...), else None."""
    from dispatch_govern import declared_failure_status  # noqa: PLC0415
    return declared_failure_status(report_text)


def _guard_status(adapter_result: _AdapterResult, report_path: Optional[Path]) -> str:
    """The completion claim the phantom guard weighs.

    ``adapter_result.status`` only says how the process ended. A report that
    declares a failure makes no completion claim; an absent or unreadable one
    declares nothing.
    """
    if report_path is not None:
        try:
            declared = _declared_failure_of(report_path.read_text(encoding="utf-8", errors="replace"))
        except OSError as exc:
            logger.warning("envelope._govern: phantom guard cannot read report %s: %s", report_path, exc)
        else:
            if declared is not None:
                return declared
    return adapter_result.status


def _check_report_contract(
    spec: EnvelopeSpec,
    adapter_result: _AdapterResult,
    report_path: Optional[Path],
    report_relocated_from: Optional[Path],
) -> tuple[List[Dict[str, Any]], str]:
    """Validate the report body and return (warnings, effective status).

    OI-1017/OI-1048: binding body-contract validation on envelope lanes. The
    tmux lane already binds via dispatch_govern._govern_impl() (lines 533 +
    562 — validate_body() before emit, status override on violation). This is
    the shared envelope entry point for provider + headless lanes; one fix
    covers both. When validate_body() rejects the report and the adapter
    claimed success, the receipt status is overridden to the existing
    "contract_invalid" value (404 records in the live ledger, the converter
    already produces it) — no new status value, so no consumer breakage. The
    violation is still logged + stamped as a warning for audit-trail
    queryability.

    OI-2519: the governed verdict is published on ``adapter_result.
    governed_status`` (``status`` itself is never rewritten, OI-1179) so the
    lane exit can publish the end line governance decided. An unreadable
    report skips the check — it never breaks the receipt.
    """
    _contract_warnings: List[Dict[str, Any]] = []
    _effective_status: str = adapter_result.status
    if report_relocated_from is not None:
        _contract_warnings.append({
            "code": "report_relocated",
            "severity": "info",
            "message": f"report_relocated_from={report_relocated_from}",
        })
    if report_path is not None:
        try:
            from report_body_contract import CONTRACT_INVALID_STATUS, validate_body  # noqa: PLC0415
            _report_text = report_path.read_text(encoding="utf-8", errors="replace")
            _body_result = validate_body(_report_text)
            _declared = _declared_failure_of(_report_text)
            if _declared is not None:
                _contract_warnings.append({
                    "code": "report_declared_failure",
                    "severity": "warn",
                    "message": f"report declares status={_declared}",
                })
                if adapter_result.status == "success":
                    # A declared failure outranks both the lane's exit code and the
                    # contract verdict: the worker said it did not deliver.
                    _effective_status = adapter_result.governed_status = _declared
            if not _body_result.valid:
                _violation_msg = (
                    f"{_CONTRACT_ENFORCE_MARKER}: report body contract "
                    f"violated — missing sections: {', '.join(_body_result.missing)}"
                )
                logger.warning(
                    "envelope._govern: %s dispatch=%s",
                    _violation_msg, spec.dispatch_id,
                )
                _contract_warnings.append({
                    "code": "report_contract_violated",
                    "severity": "warn",
                    "message": _violation_msg,
                })
                if adapter_result.status == "success" and _declared is None:
                    # OI-2519: publish the governed verdict as its own field
                    # (``status`` above is never rewritten, OI-1179) so the lane
                    # exit can publish the end line governance decided.
                    _effective_status = adapter_result.governed_status = CONTRACT_INVALID_STATUS
        except OSError:
            pass  # can't read report file — skip validation, don't break receipt
    return _contract_warnings, _effective_status


def _govern(
    spec: EnvelopeSpec,
    adapter_result: _AdapterResult,
    start_time: datetime,
    end_time: datetime,
    phantom_diff: Optional[str] = None,
    integrity: Optional[Any] = None,
    base_ref: str = "origin/main", lifecycle_v3: bool = False, attempt: Optional[int] = None,
) -> tuple:
    """Emit unified_report then dispatch receipt. Returns (report_path, receipt_path).

    OI-1179: the work fate and the receipt fate are decoupled. A failed receipt
    emit does NOT raise and does NOT flip a successful dispatch to failed —
    instead it records a proof-chain gap (loud error log + a
    ``receipt_emit_failures.ndjson`` trail record carrying
    ``VNX_RECEIPT_EMIT_FAILURE``) and returns ``receipt_path=None``, so the
    caller's status/returncode still reflect whether the WORK succeeded.
    Report is emitted first so the receipt can carry the linkage (ADR-005 ordering).

    Idempotent dedup: when the receipt NDJSON already contains a line for this
    dispatch_id (written by deliver_with_recovery's internal close-out as a safety
    net), the GOVERN receipt write is skipped.  This avoids double-emit during the
    migration period where both legacy and envelope paths may run.

    ``lifecycle_v3`` (ADR-054) marks a v3 attempt: the same governance record is
    emitted as ``dispatch_governed``, never as a second end line. A caller
    without a ``Handover`` leaves it False and nothing changes; ``attempt`` is its number.
    """
    from governance_emit import emit_dispatch_receipt, emit_unified_report  # noqa: PLC0415

    duration = (end_time - start_time).total_seconds()
    # The model the spawn resolved (falling back to the spec model): it prices
    # the run and names it in the cost ledger and on the receipt.
    _cost_model = getattr(adapter_result, "model", None) or spec.model

    # OI-878/OI-902: end-of-dispatch event archive. Archive the live event stream
    # under THIS dispatch's id BEFORE the receipt so the receipt can carry
    # events_path (parity with provider_dispatch._emit_governance); the clear
    # runs in the finally below AFTER the receipt write. Without this the
    # envelope path never rotated the ring buffer at end-of-dispatch — only the
    # NEXT dispatch's write-side boundary guard did, so the LAST dispatch in a
    # series leaked its events into the live file.
    events_path, _events_archive_ok = _archive_dispatch_events(spec.terminal_id, spec.dispatch_id)

    # A-bis-2 (envelope lane): adopt a stray worker report BEFORE emitting the
    # wrapper. See _adopt_stray_report for the search order and the fail-open.
    _report_relocated_from = _adopt_stray_report(spec)

    report_only = phantom_signal(spec.dispatch_id, spec.dispatch_paths, spec.data_dir, start_time)  # before the wrapper
    report_path = _emit_govern_report(
        spec, adapter_result, duration, emit_unified_report, start_time=start_time,
    )

    # OI-1017/OI-1048: binding body-contract validation on envelope lanes.
    _contract_warnings, _effective_status = _check_report_contract(spec, adapter_result, report_path, _report_relocated_from)

    # RECEIPT second — with idempotent dedup. A failed emit records a
    # proof-chain gap (OI-1179) instead of raising: the end-of-dispatch event
    # clear still runs in finally, and the caller's work status is preserved.
    receipt_path: Optional[Path] = None
    _emit_failed = False  # OI-1179: guard so a raise and a None-return are not double-recorded
    # OI-1637 hard invariant: a report that just failed the body contract
    # (validate_body downgraded _effective_status away from the adapter's
    # claimed status above) must never leave a stale "success" receipt
    # standing on the ledger. Without this guard, the idempotent-dedup skip
    # below (added for deliver_with_recovery's legacy safety-net receipt —
    # see the module docstring) would silently defer to whatever an EARLIER
    # write already claims, even though THIS governance pass just proved
    # that claim false by reading the report body the earlier write could
    # never have seen.
    _contract_downgrade = bool(_contract_warnings) and _effective_status != adapter_result.status
    try:
        ndjson_path = spec.state_dir / "t0_receipts.ndjson"
        # ADR-005/ADR-043: this attempt's cost-ledger line lands before any
        # receipt decision — also when the dedup below skips the receipt (a
        # refire of the same id is a new attempt, so a new run).
        _ledger_record, _ledger_error = _book_ledger_run(spec, adapter_result, start_time, end_time, _cost_model)
        _existing_receipt = _receipt_exists_for_dispatch(ndjson_path, spec.dispatch_id)
        if _ledger_error is not None:
            _record_receipt_emit_failure(spec, _ledger_error, work_status=adapter_result.status)
            _emit_failed = True
        elif _existing_receipt and not _contract_downgrade:
            logger.info(
                "envelope._govern: receipt already exists for dispatch=%s — skipping (idempotent dedup)",
                spec.dispatch_id,
            )
            receipt_path = ndjson_path
        else:
            if _existing_receipt and _contract_downgrade:
                logger.warning(
                    "envelope._govern: dispatch=%s already has a receipt on the "
                    "ledger, but this report just failed the body contract "
                    "(adapter claimed %s) — appending a corrective %s record "
                    "instead of the idempotent-dedup skip, so the pre-check "
                    "claim never survives as the ledger's last word",
                    spec.dispatch_id, adapter_result.status, _effective_status,
                )
            try:
                # receipt-quality PR-1 + W7 fix: resolve dispatch identity
                # (role) just before the emit. The shared resolver prefers the
                # genuinely-set spec role (never the fake sentinel ""
                # default, OI-981), falls back to dispatch_metadata, then stamps
                # identity_unresolved. FAIL-OPEN — a resolver error must never
                # break receipt emission.
                _role = _resolve_receipt_role(spec)

                # Deterministic role-applied control (dispatch-20260801-w10 +
                # OI-983): did the resolved role source actually reach the enriched
                # prompt (spec.instruction)? Verified against the SAME resolved
                # _role that is stamped on the receipt so role_applied is truthful.
                # FAIL-OPEN — a verification error must never break receipt
                # emission; the fields simply stay None (omitted).
                _role_app = _verify_role_application(spec.instruction, spec.terminal_id, _role)
                # RS-3 (ADR-048 §3): the same final prompt, the same resolved
                # role — a spec-bound skill is proven, or its absence reasoned.
                _skill_app = _verify_skill_application(spec.instruction, {"skill": spec.skill}, _role)

                # ADR-005: the receipt's cost — from this attempt's ledger line on
                # a harness builder run, else from the old event, emitted here
                # before the receipt write.
                cost_usd, cost_source, _run_ids = _receipt_cost(spec, adapter_result, _cost_model, _ledger_record)

                # OI-866: classify failure so the receipt carries a distinguishable
                # failure_reason + failure_class instead of a silent
                # "(no error captured)" log line. classify_failure_safe (dispatch
                # 20260816-p9p10-failure-reason-root) never raises and never
                # returns an empty failure_reason for a non-success status —
                # a classify_failure regression can no longer land a receipt
                # with the field silently unset.
                _classification = _classify_receipt_failure(spec, adapter_result, duration)

                receipt_path = _emit_govern_receipt(
                    emit_dispatch_receipt, spec, adapter_result, duration=duration, cost_model=_cost_model,
                    effective_status=_effective_status, cost_usd=cost_usd, cost_source=cost_source,
                    run_ids=_run_ids, ledger_record=_ledger_record, report_path=report_path,
                    events_path=events_path, integrity=integrity, role=_role, role_app=_role_app,
                    skill_app=_skill_app, classification=_classification,
                    contract_warnings=_contract_warnings, lifecycle_v3=lifecycle_v3, attempt=attempt,
                )
            except Exception as exc:
                # OI-1179: a receipt-emit failure is a PROOF problem, not a WORK
                # problem. Raising EnvelopeGovernError here would bubble to
                # _dispatch_*_via_envelope and turn a successful dispatch into
                # exit code 1 (booked as `failed`) even though the work itself
                # succeeded. Record the proof-chain gap loudly (log + trail)
                # and return a None receipt so the caller's status/returncode
                # still reflect the WORK.
                _record_receipt_emit_failure(
                    spec, str(exc), work_status=adapter_result.status,
                )
                receipt_path = None
                _emit_failed = True

            if not _emit_failed:
                    receipt_path = _check_emitted_receipt(spec, adapter_result, receipt_path)
    finally:
        _clear_archived_event_stream(spec, _events_archive_ok)

    _log_govern_outcome(spec, adapter_result, _effective_status, report_path, receipt_path, _contract_warnings)
    _run_phantom_guard(spec, adapter_result, phantom_diff, base_ref, report_only, report_path)
    return report_path, receipt_path


def _emit_govern_receipt(
    emit_dispatch_receipt: Any, spec: EnvelopeSpec, adapter_result: _AdapterResult, *,
    duration: float, cost_model: str, effective_status: str, cost_usd: Any, cost_source: Any,
    run_ids: Any, ledger_record: Optional[Dict[str, Any]], report_path: Optional[Path],
    events_path: Any, integrity: Optional[Any], role: Any, role_app: Any, skill_app: Any,
    classification: Dict[str, Optional[str]],
    contract_warnings: list, lifecycle_v3: bool, attempt: Optional[int],
) -> Optional[Path]:
    """The one ``emit_dispatch_receipt`` call of :func:`_govern`, on the values it resolved in order (R35 cut)."""
    return emit_dispatch_receipt(
        dispatch_id=spec.dispatch_id,
        terminal_id=spec.terminal_id,
        provider=spec.provider,
        model=cost_model,
        pr_id=spec.pr_id,
        status=effective_status,
        completion_pct=100 if effective_status == "success" else 0,
        risk=0.0,
        findings=[],
        duration_seconds=duration,
        token_usage=adapter_result.token_usage,
        cost_usd=cost_usd, cost_source=cost_source, cost_ledger_run_ids=run_ids,
        **receipt_token_fields(provider=spec.provider, role=spec.role, session_id=adapter_result.session_id, token_usage=adapter_result.token_usage, ledger_record=ledger_record),
        state_dir=spec.state_dir,
        report_path=str(report_path) if report_path else None,
        events_path=events_path,
        final_prompt_path=getattr(integrity, "final_prompt_path", None),
        final_prompt_sha256=getattr(integrity, "final_prompt_sha256", None),
        injection_reconstructs=(
            getattr(integrity, "injection_reconstructs", None)
            if integrity is not None
            else None
        ),
        # ADR-035 §3.1.1: envelope sub-path — the report is already
        # on disk (emit_unified_report ran above), so extract
        # verification{} from it via the shared regex extractor.
        verification=_verification_from_report(report_path),
        role=role,
        receipt_kind="dispatch",
        role_applied=getattr(role_app, "role_applied", None) if role_app is not None else None,
        role_tier=(
            getattr(role_app, "tier", None) if role_app is not None else None
        ),
        role_not_applied_reason=(
            getattr(role_app, "reason", None) if role_app is not None else None
        ),
        role_source_path=(
            getattr(role_app, "source_path", None) if role_app is not None else None
        ),
        **skill_receipt_fields(skill_app),
        session_id=adapter_result.session_id,
        model_resolved=getattr(adapter_result, "model_resolved", None),
        **(getattr(adapter_result, "guard_summary", None) or {}),  # ADR-112: no measurement, no field
        deadline_seconds=spec.deadline_seconds,
        failure_reason=classification.get("failure_reason"),
        failure_class=classification.get("failure_class"),
        # Chain-link (dispatch-20260802-model-ssot-en-ketenlink):
        # the door's values flow plan -> EnvelopeSpec -> receipt.
        parent_dispatch=spec.parent_dispatch,
        task_class=spec.task_class,
        tier_from=spec.tier_from,
        tier_to=spec.tier_to,
        # OI-1017/OI-1048: binding body-contract warnings.
        # None when the report passes or couldn't be read; a list
        # with a filterable warning code + severity=error when
        # violated.  The receipt status field is overridden to
        # "contract_invalid" above (binding, not observable).
        warnings=contract_warnings or None, lifecycle_v3=lifecycle_v3, attempt=attempt,
    )


def _resolve_receipt_role(spec: EnvelopeSpec) -> Any:
    """The role stamped on the receipt; fail-open to ``_IDENTITY_UNRESOLVED`` (R35 cut of :func:`_govern`)."""
    try:
        from dispatch_identity import normalize_role, resolve_effective_role
        _project_id = getattr(spec, "project_id", None)
        if not _project_id and not normalize_role(spec.role):
            from dispatch_cli import _resolve_project_id  # noqa: PLC0415
            _project_id = _resolve_project_id()
        _role = resolve_effective_role(
            spec.role, spec.dispatch_id, _project_id, state_dir=spec.state_dir,
        )
    except Exception:  # noqa: BLE001 — identity join is fail-open
        logger.debug(
            "envelope._govern: role resolution failed open dispatch=%s",
            spec.dispatch_id,
            exc_info=True,
        )
        _role = _IDENTITY_UNRESOLVED
    return _role


def _classify_receipt_failure(spec: EnvelopeSpec, adapter_result: _AdapterResult, duration: float) -> Dict[str, Optional[str]]:
    """failure_class + failure_reason for the receipt, never empty on a non-success (R35 cut of :func:`_govern`)."""
    _classification: Dict[str, Optional[str]] = {"failure_class": None, "failure_reason": None}
    if adapter_result.status != "success":
        try:
            from failure_classification import classify_failure_safe  # noqa: PLC0415
            _classification = classify_failure_safe(
                status=adapter_result.status,
                error=adapter_result.error,
                completion_text=adapter_result.completion_text,
                timed_out=adapter_result.timed_out,
                provider=spec.provider,
                duration_seconds=duration,
                returncode=adapter_result.returncode,
                dispatch_id=spec.dispatch_id,
            )
        except Exception as _classify_exc:  # noqa: BLE001 — the failure_classification
            # module itself failing to import is the one thing
            # classify_failure_safe cannot guard against from
            # inside itself; keep the same never-empty guarantee.
            logger.debug(
                "envelope._govern: failure_classification unavailable dispatch=%s (non-fatal)",
                spec.dispatch_id,
                exc_info=True,
            )
            _classification = {
                "failure_class": "unknown",
                "failure_reason": (
                    f"failure_classification unavailable: {_classify_exc!r} "
                    f"(dispatch={spec.dispatch_id})"
                ),
            }
    if _classification.get("failure_class") == "login_ended":
        _classification["failure_reason"] = _name_ended_login(adapter_result)
    return _classification


def _name_ended_login(adapter_result: _AdapterResult) -> str:
    """Name the login that ended and keep the words on the result for the end line."""
    import claude_login  # noqa: PLC0415
    from failure_classification import LOGIN_ENDED_PREFIX  # noqa: PLC0415

    words = claude_login.ended_while_running(claude_login.builder_env(os.environ))
    adapter_result.login_ended_reason = f"{LOGIN_ENDED_PREFIX} {words}"
    return adapter_result.login_ended_reason


def _check_emitted_receipt(spec: EnvelopeSpec, adapter_result: _AdapterResult, receipt_path: Optional[Path]) -> Optional[Path]:
    """Record the proof-chain gap of an emit that returned no file on disk (R35 cut of :func:`_govern`)."""
    if receipt_path is None:
        # emit returned nothing without raising — same proof-chain gap.
        _record_receipt_emit_failure(
            spec,
            "receipt_path is None after emit",
            work_status=adapter_result.status,
        )
    elif not receipt_path.exists():
        _record_receipt_emit_failure(
            spec,
            f"receipt file absent on disk after emit path={receipt_path}",
            work_status=adapter_result.status,
        )
        receipt_path = None
    return receipt_path
