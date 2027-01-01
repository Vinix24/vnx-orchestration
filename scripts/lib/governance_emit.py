"""governance_emit.py — Shared governance receipt + unified report emitter (Wave 7 PR-7.6).

Used by both subprocess_dispatch.py (claude path) and provider_dispatch.py (multi-provider
path) so every dispatch writes a governance-enriched receipt and unified report.

ADR-005: NDJSON audit completeness. ADR-016: unified events.
ADR-035 §7.1: the receipt append itself is delegated to
``append_receipt_internals.idempotency._write_receipt_under_lock`` — the same
lock-file, hash-chain-stamping, validated append primitive Path 2
(``append_receipt_payload``) uses. This module no longer opens/locks/writes
``t0_receipts.ndjson`` itself.

Hard rules (PRD provider-governance-unification):
  - Provider field MUST match _PROVIDER_RE — raises ValueError on mismatch.
  - Receipt write MUST NOT silently fail — raises RuntimeError on write/validation failure.
  - Unified report is written via atomic_io.atomic_write_text, whose scratch
    file is unique per writer. A scratch name derived from the destination
    (the old `report_path.with_suffix('.md.tmp')`) is shared by every
    concurrent writer of that report — see atomic_io (OI-1486).
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

# Ensure the sibling scripts/lib modules resolve even when a caller imports
# governance_emit by path without scripts/lib already on sys.path.
_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from atomic_io import atomic_write_text
from append_receipt_internals.common import AppendReceiptError
from append_receipt_internals.idempotency import (
    _cache_file_for,
    _compute_idempotency_key,
    _write_receipt_under_lock,
)
from append_receipt_internals.payload import _update_confidence_from_receipt
from append_receipt_internals.receipt_finalize import (
    classify_receipt_v2_warnings,
    commit_receipt_v2_fields,
    counter_path_beside,
)
from append_receipt_internals.validation import _validate_receipt
from receipt_schema import DISPATCH_GOVERNED_EVENT_TYPE, RECEIPT_V2_EVENT_TYPE, ReceiptV2
from report_body_contract import validate_body
from token_harvest import CLAUDE_HARNESS_PROVIDERS
import enforcement_profile

logger = logging.getLogger(__name__)

# Matches append_receipt_internals.payload.append_receipt_payload's default so
# a receipt emitted via either write path dedups against the same window.
_RECEIPT_CACHE_WINDOW_SECONDS = 300

# The third (model-alias) segment allows "/" — the openrouter-arbitrary lane passes
# raw OpenRouter "vendor/model" paths as the alias (e.g. litellm:openrouter:openai/gpt-4o-mini).
_PROVIDER_RE = re.compile(
    r"^(claude|codex|gemini|kimi|deepseek-harness|glm-harness|litellm(:[a-z][a-z0-9_-]*(:[a-z][a-z0-9_./-]*)?)?|local-gemma)$"
)


def _validate_provider(provider: str) -> None:
    """Raise ValueError when provider doesn't match required pattern."""
    if not _PROVIDER_RE.match(provider or ""):
        raise ValueError(
            f"Invalid provider {provider!r}. "
            "Must match ^(claude|codex|gemini|kimi|deepseek-harness|glm-harness|litellm(:[a-z][a-z0-9_-]*(:[a-z][a-z0-9_./-]*)?)?|local-gemma)$"
        )


CONTEXT_MANIFEST_LEDGER = "context_manifests.ndjson"
_MANIFEST_SCHEMA = 1
_MANIFEST_LAYOUT_MODES = ("shadow", "on")  # the modes that stamp; "on" reads as "off" until R6 (ADR-059 decision 4)


def _manifest_stamp(status: str, reason: Optional[str] = None, sha256: Optional[str] = None) -> Dict[str, Any]:
    stamp: Dict[str, Any] = {"schema": _MANIFEST_SCHEMA, "status": status}
    if reason is not None:
        stamp["reason"] = reason
    if sha256 is not None:
        stamp["sha256"] = sha256
    return stamp


def _manifest_line(dispatch_id: str, session_id: str, project_id: str, manifest: Dict[str, Any]) -> str:
    """The sidecar line, without its newline. No timestamp: an identical
    measurement of one session hashes the same, which is what dedup keys on."""
    return json.dumps(
        {"dispatch_id": dispatch_id, "session_id": session_id, "project_id": project_id, "manifest": manifest},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    )


def _read_whole_ledger(fd: int, size: int) -> bytes:
    """Exactly ``size`` bytes from offset 0, or ``OSError``. A short read is legal, so loop.

    An early EOF (0 bytes before ``size``) raises: the caller must not decide
    to truncate from content it only partly saw.
    """
    chunks: list = []
    got = 0
    while got < size:
        chunk = os.pread(fd, size - got, got)
        if not chunk:
            raise OSError(f"context manifest ledger read ended at {got} of {size} bytes")
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def _recover_ledger_tail(fd: int) -> bytes:
    """The ledger content with any unterminated tail cut off under the held lock.

    A tail after the last newline is a fragment no caller ever got a hash for:
    truncate to the last complete line and fsync, so neither the duplicate scan
    can match it nor the next append join it. The cut point comes only from the
    complete content: a read that cannot finish raises before any truncate.
    Logs the byte count, never content.
    """
    size = os.fstat(fd).st_size
    content = _read_whole_ledger(fd, size)
    if not content or content.endswith(b"\n"):
        return content
    keep = content.rfind(b"\n") + 1
    os.ftruncate(fd, keep)
    os.fsync(fd)
    logger.warning("governance_emit: context manifest ledger had an unterminated tail, dropped %d bytes",
                   len(content) - keep)
    return content[:keep]


def _write_all_or_roll_back(fd: int, data: bytes, size_before: int) -> None:
    """Write every byte (a short write is legal); on failure restore ``size_before``."""
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("zero-byte write to the context manifest ledger")
            view = view[written:]
    except BaseException as exc:
        os.ftruncate(fd, size_before)
        os.fsync(fd)
        if isinstance(exc, OSError):
            raise
        raise OSError("write to the context manifest ledger failed") from exc


def _append_manifest_line(path: Path, line: str) -> None:
    """Append ``line`` to the ledger, complete and durable, or raise (ADR-050 contract 6).

    The line carries dispatch_id, session_id and the manifest, and its sha256 is
    the receipt reference, so a line byte-equal to an existing one is exactly the
    same ``(dispatch_id, session_id, sha256)``: it writes nothing, but is still
    fsynced before success is reported. The flock spans tail recovery, check and
    write, so two emits of one dispatch cannot both append and no fragment survives.
    """
    data = (line + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        content = _recover_ledger_tail(fd)
        if any(raw == data[:-1] for raw in content.split(b"\n")):
            os.fsync(fd)
            return
        _write_all_or_roll_back(fd, data, len(content))
        os.fsync(fd)
    finally:
        os.close(fd)


def _context_manifest_stamp(
    dispatch_id: str, provider: str, session_id: Optional[str], state_dir: Path,
) -> Optional[Dict[str, Any]]:
    """The receipt's ``context_manifest`` reference, or ``None`` under ``VNX_AGENT_LAYOUT=off``.

    A session capture ``ok``/``partial`` wins, else the record decides (:func:`_materialized_stamp`).
    Sidecar first: the hash goes on the receipt only after the line is durably
    in ``context_manifests.ndjson``. Never raises: the receipt emit must not fail
    because of the manifest.
    """
    try:
        import agent_layout
        if agent_layout.layout_mode() not in _MANIFEST_LAYOUT_MODES:
            return None
        import context_manifest
        manifest = context_manifest.capture(session_id, provider=provider)
        status = manifest.get("status")
        if status not in ("ok", "partial"):
            session_stamp = _manifest_stamp(str(status), manifest.get("reason"))
            return _materialized_stamp(dispatch_id, provider, session_id, state_dir, session_stamp)
        return _write_manifest_sidecar(dispatch_id, session_id or "", state_dir, manifest)
    except Exception as exc:  # the manifest never fails the receipt
        logger.warning("governance_emit: context manifest failed dispatch=%s: %s: %s",
                       dispatch_id, type(exc).__name__, exc)
        return _manifest_stamp("error", f"extract_failed:{type(exc).__name__}")


def _materialized_stamp(dispatch_id: str, provider: str, session_id: Optional[str], state_dir: Path,
                        session_stamp: Dict[str, Any]) -> Dict[str, Any]:
    """The reference from this dispatch's materialisation record, when the session capture is not usable.

    ``no_record`` keeps *session_stamp*: a dispatch without a record stamps what it stamps
    today. A valid ``ok``/``partial`` record takes the same sidecar-first write with
    ``source: materialized``; any other outcome is its non-``ok`` status and reason, no hash.
    """
    import agent_skill_evidence
    try:
        from project_scope import resolve_stamp_project_id
        project_id: Optional[str] = resolve_stamp_project_id(db_path=Path(state_dir) / "t0_receipts.ndjson")
    except Exception as exc:  # fail-closed: no project means project_mismatch, never ok
        logger.warning("governance_emit: materialisation record project unresolved dispatch=%s: %s",
                       dispatch_id, type(exc).__name__)
        project_id = None
    evidence = agent_skill_evidence.read_materialization(
        state_dir, dispatch_id, provider, project_id=project_id, session_id=session_id)
    manifest = evidence.get("manifest")
    if manifest is None:
        if evidence["reason"] == agent_skill_evidence.NO_RECORD:
            return session_stamp
        return _manifest_stamp(evidence["status"], evidence["reason"])
    return _write_manifest_sidecar(dispatch_id, session_id or "", state_dir,
                                   {"schema": _MANIFEST_SCHEMA, **manifest})


def _write_manifest_sidecar(
    dispatch_id: str, session_id: str, state_dir: Path, manifest: Dict[str, Any],
) -> Dict[str, Any]:
    try:
        from project_scope import resolve_stamp_project_id
        project_id = resolve_stamp_project_id(db_path=Path(state_dir) / "t0_receipts.ndjson")
        line = _manifest_line(dispatch_id, session_id, project_id, manifest)
        _append_manifest_line(Path(state_dir) / CONTEXT_MANIFEST_LEDGER, line)
    except Exception as exc:  # no line landed, so the receipt must carry no hash
        logger.warning("governance_emit: context manifest ledger write failed dispatch=%s: %s: %s",
                       dispatch_id, type(exc).__name__, exc)
        return _manifest_stamp("error", f"ledger_write_failed:{type(exc).__name__}")
    return _manifest_stamp(manifest["status"], sha256=hashlib.sha256(line.encode("utf-8")).hexdigest())


def emit_dispatch_receipt(
    dispatch_id: str,
    terminal_id: str,
    provider: str,
    model: str,
    pr_id: Optional[str],
    status: str,
    completion_pct: int,
    risk: float,
    findings: List[Dict[str, Any]],
    duration_seconds: float,
    token_usage: Dict[str, int],
    cost_usd: Optional[float],
    state_dir: Path, cost_source: Optional[str] = None,
    report_path: Optional[str] = None,
    events_path: Optional[str] = None,
    permission_enforcement: Optional[str] = None,
    mandate_id: Optional[str] = None,
    final_prompt_path: Optional[str] = None,
    final_prompt_sha256: Optional[str] = None,
    injection_reconstructs: Optional[bool] = None,
    verification: Optional[Dict[str, Any]] = None,
    warnings: Optional[List[Dict[str, Any]]] = None,
    role: Optional[str] = None,
    receipt_kind: Optional[str] = None,
    session_id: Optional[str] = None,
    tool_call_count: Optional[int] = None,
    tool_call_failures: Optional[int] = None,
    tool_call_retries: Optional[int] = None,
    deadline_seconds: Optional[int] = None,
    failure_reason: Optional[str] = None,
    failure_class: Optional[str] = None,
    delivery_state: Optional[str] = None,
    role_applied: Optional[bool] = None,
    role_tier: Optional[str] = None,
    role_not_applied_reason: Optional[str] = None,
    role_source_path: Optional[str] = None,
    skill_applied: Optional[bool] = None, skill_source_path: Optional[str] = None,
    skill_unapplied_reason: Optional[str] = None,
    parent_dispatch: Optional[str] = None,
    task_class: Optional[str] = None,
    tier_from: Optional[str] = None,
    tier_to: Optional[str] = None, permission_posture: Optional[str] = None, token_usage_normalized: Optional[Dict[str, Any]] = None,
    permission_profile: Optional[str] = None,
    permission_allow_pattern_count: Optional[int] = None, lifecycle_v3: bool = False, longest_silence_seconds: Optional[float] = None, builder_warnings: Optional[Dict[str, int]] = None,
    model_resolved: Optional[str] = None, cost_ledger_run_ids: Optional[List[str]] = None, start_context_tokens: Optional[int] = None, reasoning_effort: Optional[str] = None,
) -> Path:
    """Atomic-append to t0_receipts.ndjson via the shared append primitive
    (ADR-035 §7.1) — same lock file, hash-chain stamping, and validator Path 2
    uses.

    The receipt shape itself is codified in ``receipt_schema.ReceiptV2``
    (receipt-quality PR-B0) — construction validates ``receipt_kind`` and
    ``to_dict()`` serializes byte-compatibly with the historical literal.

    Returns the receipt file path on success.

    ``report_path`` links the receipt to its emitted unified report. The path is
    deterministic (``unified_reports/<dispatch_id>.md``) so the caller can supply
    it even when the report is written after the receipt.

    ``events_path`` links the receipt to the archived NDJSON event stream for this
    dispatch (``events/archive/{terminal}/{dispatch_id}.ndjson``).  Null when the
    dispatch lane produces no event stream (tmux, claude subprocess) or when the
    archive step was skipped.  Turns dispatch→stream linkage from convention
    (matching dispatch_id in the filename) into an explicit data pointer.

    ``permission_enforcement``: when provided (e.g. "enforced"), stamps the
    receipt with the ADR-012 worker-permission enforcement mode. Only set when
    ``VNX_ENFORCE_WORKER_PERMISSIONS`` is active so flag-off receipts remain
    byte-identical to the pre-feature shape.

    ``final_prompt_path`` / ``final_prompt_sha256`` / ``injection_reconstructs``:
    the input-side audit pointer (final_prompt_integrity). ``final_prompt_path``
    points at the persisted assembled prompt, ``final_prompt_sha256`` pins its
    bytes, and ``injection_reconstructs`` records whether the raw instruction +
    recorded intelligence injections literally reconstruct that body. Each is only
    stamped when provided so lanes that do not yet compute integrity keep a
    byte-identical receipt shape.

    ``verification``: ADR-035 §3.1.1 — the v2 ``verification{}`` object. The
    envelope sub-path (``dispatch_envelope.py``) threads the report already on
    disk through ``report_parser.py::extract_validation`` and passes the
    result here; the multi-provider sub-path (``provider_dispatch.py``) passes
    ``{"method": "pending-report", ...}`` explicitly, since ``report_path`` is
    not yet a real file at call time on that sub-path. Only stamped when
    provided, so callers that do not yet compute it keep a byte-identical
    receipt shape.

    ``cost_source``: ADR-040 price provenance — ``<model>@<version-date>`` for
    a priced run, ``unavailable:no_price:<model>`` for a missing price. Stamped
    only when provided (omitted otherwise), so a missing price is recorded with
    its ``unavailable:`` source alongside ``cost_usd=None`` instead of being
    indistinguishable from a genuinely free run.

    ``role`` / ``receipt_kind``: receipt-quality track — dispatch identity
    propagated from ``dispatch_metadata`` (via
    ``dispatch_identity.resolve_dispatch_role``) by the caller. ``role`` is
    stamped unconditionally (like ``status``): ``None`` when the caller could
    not resolve a real role, so the ledger records "identity was not
    resolvable" instead of silently omitting the field. ``receipt_kind`` is
    REQUIRED as of PR-3 (emit-time lint warn -> raise): it must be a member
    of the ``dispatch_identity.RECEIPT_KINDS`` closed set, stamped from the
    emitter's own knowledge; a missing or out-of-vocab value raises
    ValueError before anything is written.

    ``session_id``: receipt-quality PR-B1 — when the caller-supplied
    ``token_usage`` is empty or explicitly marked ``unavailable`` (the
    subscription/harness lanes have no live usage API) and ``provider`` is a
    member of ``token_harvest.CLAUDE_HARNESS_PROVIDERS`` (claude,
    deepseek-harness, glm-harness — every lane that runs through the Claude
    Code harness), the local Claude Code session transcript
    (``~/.claude/projects/*/<session_id>.jsonl``) is harvested via
    ``token_harvest.harvest_session_tokens`` and used instead. Fail-open: any
    harvest problem (no session_id, no transcript, kimi/other providers)
    leaves ``token_usage`` exactly as the caller supplied it.

    ``warnings``: ADR-035 §6.1 — raw ``{code, severity, message}`` entries.
    Classified (side-effect-free) via ``classify_receipt_v2_warnings``
    before the receipt is validated, then committed (open-items promotion,
    counter increment) via ``commit_receipt_v2_fields`` only once the
    append primitive confirms the receipt will actually be written
    (fix-r1) — exactly like Path 2 (``append_receipt_payload``). Only
    stamped when provided.

    ``tool_call_count`` / ``tool_call_failures`` / ``tool_call_retries``:
    receipt-quality PR-B2 — tool-call counts for this dispatch, supplied by
    the caller. Only stamped when provided (None omits the field — no
    observation, not "confirmed zero calls").

    ``failure_reason`` / ``failure_class``: OI-866 failure classification —
    stamped when the dispatch failed so the receipt carries a distinguishable
    reason instead of a silent "(no error captured)" log line. Conditionally
    stamped (omitted on success).

    ``delivery_state``: dispatch 20260816-p10b-provider-observability — one of
    ``session_ready`` | ``submit_failed`` | ``deliver_failed`` |
    ``delivery_refused``, making delivery and reporting separately observable
    on the receipt (mirrors the tmux lane's sentinels). Conditionally stamped
    (None omits) so lanes that do not yet compute it keep a byte-identical
    receipt shape.

    ``permission_posture`` / ``permission_profile`` / ``permission_allow_
    pattern_count``: OI-864 — the ACTUAL spawn-time permission posture
    (``"blanket-skip"`` | ``"scoped-allowlist"`` | ``"attached-interactive"``),
    classified by the caller from the real launch flags/argv (see
    ``worker_permissions.classify_permission_posture``), never re-derived from
    env vars in this function. ``permission_profile`` / ``_allow_pattern_
    count`` are only meaningful for ``"scoped-allowlist"``. Conditionally
    stamped (None omits).

    ``model_resolved``: the raw model id the harness reported in its init event
    (what the requested alias actually ran as, e.g. ``claude-sonnet-5-5``).
    Normalized through the same normalizer as ``model``; ``model`` keeps the
    requested value. Stamped only when provided (None omits — no init event
    means no observation).

    ``cost_ledger_run_ids``: ADR-043 — the ``run_id`` of each cost-ledger line
    the lane wrote for this dispatch before calling here; ``cost_usd`` and
    ``cost_source`` then come from those lines. Stamped only when provided.

    ``token_usage_normalized`` / ``start_context_tokens``: the run's five ledger
    token fields and the context a claude harness builder started with
    (``receipt_token_fields``), beside the raw ``token_usage``. Stamped only
    when not ``None``.

    ``longest_silence_seconds`` / ``builder_warnings``: ADR-112 — the longest gap in the
    stream of a guarded builder and the number of warnings written per kind. Stamped only
    when measured, so an absent field is "not measured" and never 0.

    ``lifecycle_v3``: ADR-054 — True when the lane holds a v3 ``Handover``, so the
    same 17-field record is written as ``dispatch_governed`` instead of
    ``task_complete``; a v3 dispatch then has no second end line.

    Raises:
        ValueError: provider field doesn't match required pattern, or
            receipt_kind missing / outside the closed set (PR-3 lint raise)
        RuntimeError: write failed
    """
    _validate_provider(provider)

    model, model_resolved = _normalize_receipt_models(dispatch_id, model, model_resolved)
    parent_dispatch, task_class, tier_from, tier_to = _chain_link_fields(parent_dispatch, task_class, tier_from, tier_to)
    token_usage = _harvested_token_usage(dispatch_id, provider, session_id, token_usage)

    # Receipt-quality PR-B0: the v2 receipt shape is codified in
    # receipt_schema.ReceiptV2 — the contract validates receipt_kind
    # (receipt-quality PR-3 closed-set lint, warn -> raise: hard-fail before
    # any write), normalizes duration_seconds, stamps schema_version /
    # event_type=task_complete (ADR-035 §3.2.1/§7.1 r2 BLOCKING-1: never
    # keyed on status) / timestamp, and serializes byte-compatibly with the
    # pre-PR-B0 literal (same field order, same conditional-stamp guards).
    # role stays stamped unconditionally (receipt-quality PR-1): None marks
    # "identity was not resolvable" vs a pre-feature absent field.
    receipt = ReceiptV2(
        dispatch_id=dispatch_id,
        terminal_id=terminal_id,
        provider=provider,
        model=model,
        # ADR-054: a v3 dispatch's record is not an end line; legacy is unchanged.
        event_type=DISPATCH_GOVERNED_EVENT_TYPE if lifecycle_v3 else RECEIPT_V2_EVENT_TYPE,
        status=status,
        completion_pct=completion_pct,
        risk=risk,
        findings=findings,
        duration_seconds=duration_seconds,
        token_usage=token_usage,
        cost_usd=cost_usd, cost_source=cost_source, cost_ledger_run_ids=cost_ledger_run_ids,
        pr_id=pr_id,
        role=role,
        receipt_kind=receipt_kind,
        report_path=report_path,
        events_path=events_path,
        permission_enforcement=permission_enforcement,
        mandate_id=mandate_id,
        final_prompt_path=final_prompt_path,
        final_prompt_sha256=final_prompt_sha256,
        injection_reconstructs=injection_reconstructs,
        verification=verification,
        warnings=warnings,
        tool_call_count=tool_call_count,
        tool_call_failures=tool_call_failures,
        tool_call_retries=tool_call_retries,
        deadline_seconds=deadline_seconds,
        failure_reason=failure_reason,
        failure_class=failure_class,
        delivery_state=delivery_state,
        role_applied=role_applied,
        role_tier=role_tier,
        role_not_applied_reason=role_not_applied_reason,
        role_source_path=role_source_path,
        skill_applied=skill_applied, skill_source_path=skill_source_path, skill_unapplied_reason=skill_unapplied_reason,
        parent_dispatch=parent_dispatch,
        task_class=task_class,
        tier_from=tier_from,
        tier_to=tier_to, longest_silence_seconds=longest_silence_seconds, builder_warnings=builder_warnings,
        permission_posture=permission_posture, reasoning_effort=reasoning_effort,
        permission_profile=permission_profile,
        permission_allow_pattern_count=permission_allow_pattern_count,
        model_resolved=model_resolved or None, context_manifest=_context_manifest_stamp(dispatch_id, provider, session_id, state_dir), token_usage_normalized=token_usage_normalized, start_context_tokens=start_context_tokens,
    ).to_dict()

    receipt_path = _append_dispatch_receipt(receipt, state_dir, dispatch_id)
    logger.info("governance_emit: receipt written dispatch=%s provider=%s status=%s", dispatch_id, provider, status)
    return receipt_path


def _normalize_receipt_models(
    dispatch_id: str, model: str, model_resolved: Optional[str],
) -> Tuple[str, Optional[str]]:
    """``(model, model_resolved)`` normalized to the canonical key, or unchanged on a normalizer failure."""
    # dispatch-20260802-model-ssot-en-ketenlink: model identity is normalized to
    # the canonical wave7_models.yaml key here, at the receipt boundary — the
    # same model can no longer land in the ledger under several spellings
    # (deepseek/deepseek-v4-pro vs deepseek-v4-pro, kimi-code/k3 vs kimi-k3,
    # claude-sonnet-5 vs sonnet-5). Unmapped strings pass through unchanged and
    # are caught by the fail-closed model validator downstream.
    try:
        from providers.model_normalizer import normalize_model_name  # noqa: PLC0415
        model = normalize_model_name(model)
        if model_resolved:
            model_resolved = normalize_model_name(model_resolved)
    except Exception:  # noqa: BLE001 — a normalizer failure must never block receipt emission
        logger.debug("emit_dispatch_receipt: model normalization failed dispatch=%s", dispatch_id, exc_info=True)
    return model, model_resolved


def _chain_link_fields(
    parent_dispatch: Optional[str], task_class: Optional[str],
    tier_from: Optional[str], tier_to: Optional[str],
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """The four chain-link fields, each falling back to the door's env when the caller has none."""
    # Chain-link fallback: the caller may not know the fields (the tmux worker
    # path writes its own receipt via append_receipt_payload and inherits them
    # from the door's env); the door exports them so every lane lands the same
    # value. Explicit kwargs win over env.
    parent_dispatch = parent_dispatch or os.environ.get("VNX_PARENT_DISPATCH") or None
    task_class = task_class or os.environ.get("VNX_TASK_CLASS") or None
    tier_from = tier_from or os.environ.get("VNX_TIER_FROM") or None
    tier_to = tier_to or os.environ.get("VNX_TIER_TO") or None
    return parent_dispatch, task_class, tier_from, tier_to


def _harvested_token_usage(
    dispatch_id: str, provider: str, session_id: Optional[str], token_usage: Dict[str, int],
) -> Dict[str, int]:
    """``token_usage``, or the session transcript's usage for a claude-harness lane with nothing usable."""
    # Receipt-quality PR-B1: backfill token_usage for the claude-harness lanes
    # from the local Claude Code session transcript when the caller has nothing
    # usable (no live usage API on the subscription lane). Only ever tightens
    # the data — a caller-supplied real token_usage is never overwritten, and
    # any harvest failure (no session_id, no transcript, non-harness providers)
    # leaves token_usage exactly as passed in.
    if provider in CLAUDE_HARNESS_PROVIDERS and session_id and (not token_usage or token_usage.get("unavailable")):
        try:
            from token_harvest import harvest_session_tokens  # noqa: PLC0415
            harvested = harvest_session_tokens(session_id)
            if harvested and not harvested.get("unavailable"):
                token_usage = harvested
        except Exception as exc:  # noqa: BLE001 — harvesting must never break receipt emission
            logger.debug(
                "emit_dispatch_receipt: token harvest failed for dispatch=%s session_id=%s: %s",
                dispatch_id, session_id, exc,
            )
    return token_usage


def _append_dispatch_receipt(receipt: Dict[str, Any], state_dir: Path, dispatch_id: str) -> Path:
    """Append ``receipt`` via the shared locked primitive; ``RuntimeError`` on a write failure."""
    receipt_path = Path(state_dir) / "t0_receipts.ndjson"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        # ADR-035 §9 PR-4 (fix-r1): pure classification of warnings[] (no
        # side effects) before the shared validator sees it — the same
        # classify step append_receipt_payload (Path 2) calls. The matching
        # side-effect commit (open-items promotion, counter increment) is
        # deferred to commit_receipt_v2_fields, passed below as
        # pre_write_hook so it only fires once _write_receipt_under_lock
        # confirms this receipt is not a duplicate and will actually be
        # written.
        #
        # OI-1788: the recurrence counter lives beside the ledger this receipt
        # is appended to (``state_dir``), never at a path derived from this
        # module's own location — inside a central install that is the
        # read-only version directory and the counter's mkdir raised.
        counter_path = counter_path_beside(receipt_path)
        classify_receipt_v2_warnings(receipt, counter_path=counter_path)
        event_name = _validate_receipt(receipt)
        idempotency_key = _compute_idempotency_key(receipt, event_name)
        cache_path = _cache_file_for(receipt_path)
        result = _write_receipt_under_lock(
            receipt,
            receipt_path,
            cache_path,
            idempotency_key,
            _RECEIPT_CACHE_WINDOW_SECONDS,
            pre_write_hook=functools.partial(commit_receipt_v2_fields, counter_path=counter_path),
        )
    except AppendReceiptError as exc:
        raise RuntimeError(
            f"governance_emit: receipt write failed for dispatch={dispatch_id}: {exc}"
        ) from exc

    # This is the path that books the lane's own outcome for a dispatch, the
    # bulk of the ledger's success/failure receipts. It writes through the
    # locked primitive directly rather than append_receipt_payload, so none of
    # payload's post-append hooks ever ran for it and pattern confidence never
    # learned a lane outcome. Only a receipt that actually landed counts (a
    # deduped one already had its turn); the update is best-effort and writes to
    # the store this receipt was appended to.
    if result.status == "appended":
        _update_confidence_from_receipt(receipt, state_dir=Path(state_dir))
    return receipt_path


def _validate_report_via_shell(report_path: Path, dispatch_id: str) -> None:
    """Shell fallback: invoke verify_report_schema.sh when Python jsonschema unavailable."""
    import subprocess

    script = Path(__file__).resolve().parent.parent / "guardrails" / "verify_report_schema.sh"
    if not script.exists():
        logger.debug("governance_emit: shell validator %s not found, skipping", script)
        return
    try:
        result = subprocess.run(
            ["bash", str(script), str(report_path)],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            msg = (result.stdout or result.stderr or "unknown error").strip()
            if enforcement_profile.enforced():
                raise ValueError(f"schema validation failed (shell): {msg}")
            logger.warning(
                "governance_emit: schema violation via shell (shadow-mode) dispatch=%s: %s",
                dispatch_id, msg,
            )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.debug("governance_emit: shell validator error dispatch=%s: %s", dispatch_id, exc)


def _validate_report_frontmatter(content: str, dispatch_id: str, report_path: Optional[Path] = None) -> None:
    """Validate unified-report frontmatter via UnifiedReportValidator (PR-D5-E/F).

    Uses Python jsonschema when available (UnifiedReportValidator class), falls
    back to shell wrapper (verify_report_schema.sh) when jsonschema is missing.
    Shadow-mode by default (log violations). Raises only when the enforcement profile is ``enforced``.
    """
    try:
        from unified_report_schema import UnifiedReportValidator, SchemaViolation
    except ImportError:
        if report_path is not None:
            _validate_report_via_shell(report_path, dispatch_id)
        else:
            logger.debug("governance_emit: unified_report_schema not available, skipping validation")
        return

    validator = UnifiedReportValidator()
    result = validator.validate(content)
    if not result.valid:
        violation_msg = result.errors[0] if result.errors else "unknown schema violation"
        if enforcement_profile.enforced():
            raise SchemaViolation(violation_msg)
        logger.warning(
            "governance_emit: schema violation (shadow-mode) dispatch=%s: %s",
            dispatch_id, violation_msg,
        )


# OI-1433: lane-log lift. When response_text is empty, the generic body
# wrapper below used to write the contentless "(no response captured)"
# placeholder even when the real reason (a provider 403/402 billing/quota
# rejection) was already sitting on disk in the per-dispatch raw lane log
# (``logs/conversations/<dispatch_id>.log`` — the same file kimi_spawn.py's
# heartbeat tees to, see its ``_resolve_heartbeat_log_path``). Measured
# 22-08: 20 of 20 empty-response reports with a 403 body in that log said
# "(no response captured)" — the operator read "unknown error" where the log
# said the account was out of quota.
#
# NEVER read ``~/.kimi/logs/kimi.log`` here: that single file is shared by
# every concurrent kimi dispatch (kimi_spawn.py ~L720-728) and would mask one
# dispatch's outcome with another's. The per-dispatch tee under
# logs/conversations/ is the only correct source.
_LANE_LOG_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_LANE_LOG_DISPLAY_MAX_CHARS = 4000
_LANE_LOG_READ_MAX_BYTES = 2_000_000

# Reason-label markers for a permanent billing/quota rejection. Matched
# narrowly on the provider's own distinguishing phrase/type label — never on
# a generic parser-side "msg" field. kimi's raw 403 body rides in the SAME
# log line as an unrelated JSON-decode-failure message (the CLI's own
# drainer trying and failing to parse the non-JSON error text as an event);
# a classifier keyed on that "msg=" text would read the parse failure and
# call this `unreadable_verdict` instead of `lane_exhausted`. Scanning the
# whole raw text for the provider's own label/phrase side-steps that trap
# entirely.
#
# GEMETEN vs AANGENOMEN (BETA3-E1c, 26-08): each marker below is tagged with
# where its wording came from. GEMETEN = matched against an actual on-disk
# gate-result record. AANGENOMEN = modeled on a provider's documented API
# error shape because no live record existed to measure against at the time
# it was added. The distinction matters: the two codex markers added 26-08
# morning (61ebb567) were AANGENOMEN on the OpenAI API's JSON 429 shape and
# missed codex's own CLI prose that arrived hours later on
# pr-1696/1691/1692-codex_gate.json ("You've hit your usage limit...") — a
# two-word difference from kimi's already-GEMETEN "reached your usage limit"
# below ("hit" vs "reached"). A marker list built on assumption fails open,
# and silently: `_classify_lane_log_text` returns `unreadable_verdict` (not
# an exception), which reads exactly like a normal parse-miss.
_LANE_EXHAUSTED_MARKERS = (
    "access_terminated_error",              # GEMETEN: kimi 403, OI-1433 22-08 (20/20 empty-response kimi records carried this in their raw body)
    "insufficient balance",                 # AANGENOMEN: deepseek 402 documented API error shape — deepseek_gate has no runner yet (gate_runner_missing), so no live record can exist to measure against
    "insufficient_balance",                 # AANGENOMEN: idem
    "insufficient credits",                 # AANGENOMEN: generic OpenRouter/credit-exhaustion phrasing family, geen specifiek live record gevonden
    "requires more credits",                # GEMETEN: glm/openrouter 402, pr-1691-glm_gate.json real record 26-08 (see _PR1691_REAL_402_REPORT_EXCERPT in tests/test_beta3_e1_review_gate_chain.py)
    "add more credits",                     # AANGENOMEN: generic OpenRouter/credit-exhaustion phrasing family, geen specifiek live record gevonden
    "openrouter_credits",                   # GEMETEN: glm/openrouter 402, pr-1691-glm_gate.json real record 26-08 (metadata.limit_source field)
    "usage limit for this billing cycle",   # GEMETEN: kimi 403 prose, OI-1433 22-08
    "reached your usage limit",             # GEMETEN: kimi 403 prose, OI-1433 22-08
    # kimi's WEEKLY refusal (OI-2114) words it differently, and kimi wraps the
    # 403 body at the terminal width, one `raw=` line per wrapped line. Two
    # widths are measured: 80 columns (pr-1890 to pr-2073-kimi_gate.json,
    # 23-09 to 16-10 06:44Z) and 145 (pr-2074-kimi_gate.json, 16-10 10:46Z).
    # At 80 the first sentence breaks inside "usage"; at 145 the break cuts
    # "access_terminated_error" in two, which is why pr-2074 matched nothing.
    # The reset sentence is the one quota sentence that is whole at both
    # widths. It contains no "usage limit" at all, so prose about usage limits
    # does not match it; only kimi's own sentence, or a verbatim quote of it.
    "your quota will reset when the current 7-day window ends",  # GEMETEN: kimi 403 weekly prose, pr-2074-kimi_gate.json 16-10 — "You've reached your weekly (7-day) usage limit. Your quota will reset when the current 7-day window ends"
    # Third wrap width (OI-2623): the 429 body breaks the reset sentence before
    # "ends", the error type in three, and the first sentence reads "weekly
    # (7-day) usage limit". Both markers below stay whole at this width.
    "reached your weekly (7-day) usage limit",  # GEMETEN: kimi 429 weekly prose, pr-2477-kimi_gate.json 07-11 — "You've reached your weekly (7-day) usage limit."
    "your quota will reset when the current 7-day window",  # GEMETEN: kimi 429 weekly prose, pr-2477-kimi_gate.json 07-11 — the OI-2114 sentence cut before " ends" ("...current 7-day window'" | "raw='ends."); a prefix of the old marker, so it also matches the 80- and 145-column records
    "insufficient_quota",                  # AANGENOMEN: codex/openai 429 quota (error `type`/`code`), OpenAI API JSON-vorm — geen live codex-record bestond op 26-08 ochtend (61ebb567)
    "exceeded your current quota",          # AANGENOMEN: codex/openai quota prose, idem
    "hit your usage limit",                 # GEMETEN: codex CLI-prose, pr-1696-codex_gate.json (ook pr-1691/1692-codex_gate.json, identieke tekst) 26-08 — "Subprocess exited with code 1: You've hit your usage limit..."
)


def _resolve_lane_log_path(dispatch_id: str, data_dir: Path) -> Optional[Path]:
    """Path-safe resolve of logs/conversations/<dispatch_id>.log.

    Mirrors kimi_spawn.py::_resolve_heartbeat_log_path's shape: a regex check
    on dispatch_id (no "/" is legal, so no path-segment injection is even
    possible) followed by a `relative_to` escape check as defense in depth.
    Returns None (refuse, no read) on anything unsafe or unresolvable — a bad
    lookup must never block report emission.
    """
    if not dispatch_id or not _LANE_LOG_ID_SAFE_RE.match(dispatch_id):
        logger.warning(
            "governance_emit: lane-log lift refused — unsafe dispatch_id %r", dispatch_id,
        )
        return None
    log_dir = Path(data_dir) / "logs" / "conversations"
    candidate = (log_dir / f"{dispatch_id}.log").resolve()
    try:
        candidate.relative_to(log_dir.resolve())
    except ValueError:
        logger.warning(
            "governance_emit: lane-log lift refused — path %s escaped %s", candidate, log_dir,
        )
        return None
    return candidate


def _read_lane_log_text(dispatch_id: str, data_dir: Path) -> Optional[str]:
    """Best-effort raw-text read of the per-dispatch lane log.

    Returns None (never raises) when the path is unsafe, the file is
    missing/not a regular file, is empty/whitespace-only, or cannot be read —
    every one of those collapses to the same `no_response` state upstream.
    """
    path = _resolve_lane_log_path(dispatch_id, data_dir)
    if path is None:
        return None
    try:
        if not path.is_file():
            return None
        raw = path.read_bytes()[:_LANE_LOG_READ_MAX_BYTES]
    except OSError as exc:
        logger.warning(
            "governance_emit: lane-log read failed dispatch=%s path=%s: %s",
            dispatch_id, path, exc,
        )
        return None
    text = raw.decode("utf-8", errors="replace")
    return text if text.strip() else None


def _bounded_snippet(text: str, max_len: int = 300, anchor: "int | None" = None) -> str:
    """Collapse whitespace and cap length — same shape as failure_classification.py's
    _extract_detail, so a lifted reason never carries a multi-KB blob.

    ``anchor`` (OI-1452): a character offset into the RAW (uncollapsed)
    ``text`` to window the snippet around, instead of always starting at
    position 0. A short single-shot error body (the original OI-1433 case)
    has the marker right at the start, so a prefix snippet already captures
    it. A long multi-turn lane log (measured: a real 52KB kimi conversation
    log with the 403 body ~2KB in, past tool-call preamble) does not — a
    prefix-only snippet silently drops the very marker phrase that decided
    the classification, which breaks the one thing a lifted reason must do:
    survive a later re-classification of the text it was lifted into.
    ``anchor=None`` keeps the exact original prefix behavior.
    """
    window = text
    if anchor is not None:
        window = text[max(0, anchor - 80):]
    snippet = " ".join(window.split())
    if len(snippet) > max_len:
        snippet = snippet[:max_len].rstrip() + "…"
    return snippet


def _classify_lane_log_text(text: str) -> Tuple[str, Optional[str]]:
    """Classify non-empty raw lane-log content into (state, reason).

    state is 'lane_exhausted' (a permanent billing/quota rejection — matched
    on a narrow provider-owned label, see _LANE_EXHAUSTED_MARKERS) or
    'unreadable_verdict' (the lane produced content but no recognizable
    billing/quota signal — the model may have answered, but no verdict could
    be read out of it). reason is only populated for lane_exhausted, and is
    windowed around the EARLIEST-occurring marker's position in the text
    (OI-1452), not the start of the text or the first tuple-order marker —
    see ``_bounded_snippet``'s ``anchor`` parameter. Position, not tuple
    order, decides the anchor: a real 403 body can trip more than one marker
    (e.g. both "reached your usage limit" and "access_terminated_error" in
    the same message), and the tuple-order marker is not necessarily the one
    closest to the start — anchoring on whichever happened to be listed
    first would arbitrarily drop earlier, equally-real context.
    """
    lowered = text.lower()
    earliest_idx: Optional[int] = None
    for marker in _LANE_EXHAUSTED_MARKERS:
        idx = lowered.find(marker)
        if idx != -1 and (earliest_idx is None or idx < earliest_idx):
            earliest_idx = idx
    if earliest_idx is not None:
        return "lane_exhausted", _bounded_snippet(text, anchor=earliest_idx)
    return "unreadable_verdict", None


def _lift_lane_log_for_report(
    dispatch_id: str, data_dir: Path
) -> Optional[Tuple[str, str, Optional[str]]]:
    """Build (state, response_block, reason) to substitute for an empty
    response_text, or None when there is nothing usable (log missing/empty) —
    the caller treats None as the `no_response` state and keeps the standard
    placeholder. Never raises: any failure here falls back to the placeholder
    and logs loudly rather than breaking report emission — a failed lift must
    never become a second failure on top of the one it was trying to explain.
    """
    try:
        text = _read_lane_log_text(dispatch_id, data_dir)
        if not text:
            return None
        state, reason = _classify_lane_log_text(text)

        display = text
        truncated_note = ""
        if len(text) > _LANE_LOG_DISPLAY_MAX_CHARS:
            cut = len(text) - _LANE_LOG_DISPLAY_MAX_CHARS
            display = text[:_LANE_LOG_DISPLAY_MAX_CHARS]
            truncated_note = (
                f"\n\n_[lane log truncated — {cut} additional characters omitted]_"
            )

        state_note = {
            "lane_exhausted": (
                "diagnosed as **lane_exhausted** — the provider rejected the "
                "call for billing/quota reasons; this is permanent until the "
                "account is topped up or the quota resets, not a transient error."
            ),
            "unreadable_verdict": (
                "diagnosed as **unreadable_verdict** — the lane produced "
                "content but no usable verdict could be read out of it."
            ),
        }[state]

        block = (
            "_No response text was captured from the model. The text below is "
            f"lifted from this dispatch's raw LANE LOG "
            f"(`logs/conversations/{dispatch_id}.log`) — it is NOT a model "
            f"reply. {state_note}_\n\n"
            f"```\n{display}\n```"
            f"{truncated_note}"
        )
        return state, block, reason
    except Exception as exc:  # noqa: BLE001 — a lift failure must never break report emission
        logger.warning(
            "governance_emit: lane-log lift failed dispatch=%s: %s", dispatch_id, exc,
        )
        return None


def report_predates_attempt(
    report_path: Path, attempt_started_at: Union[datetime, int, float],
) -> bool:
    """True only when the report's mtime is positively before the attempt start.

    A bad *attempt_started_at* type raises; an unreadable mtime is "not stale"
    (the report is then handled by the pre-OI-3064 rules, never rotated blind).
    """
    try:
        mtime = report_path.stat().st_mtime
    except FileNotFoundError:
        mtime = None
    except OSError as exc:
        logger.warning("governance_emit: cannot read the time of %s (%s); treated as not older", report_path, exc)
        mtime = None
    return time_predates_attempt(mtime, attempt_started_at)


# Linux stamps files with the coarse kernel clock, up to one tick behind datetime.now() (OI-3567).
ATTEMPT_CLOCK_SLACK_S = 0.05


def time_predates_attempt(mtime: Optional[float], attempt_started_at: Union[datetime, int, float]) -> bool:
    """The one rule for "older than the attempt"; ``None`` (no time read) is not older."""
    if isinstance(attempt_started_at, datetime):
        started = attempt_started_at.timestamp()
    elif isinstance(attempt_started_at, (int, float)) and not isinstance(attempt_started_at, bool):
        started = float(attempt_started_at)
    else:
        raise TypeError(
            f"attempt_started_at must be a datetime or epoch seconds, got {attempt_started_at!r}"
        )
    return mtime is not None and mtime < started - ATTEMPT_CLOCK_SLACK_S


def is_attempt_sidecar(path: Union[str, Path]) -> bool:
    """True for ``<id>.attempt-<n>.md``, a rotated report that no reader books again."""
    return re.search(r"\.attempt-[1-9][0-9]*\.md$", Path(path).name) is not None


def rotate_stale_report(report_path: Path, reports_dir: Path, dispatch_id: str, suffix: str = ".md") -> Optional[Path]:
    """Move an earlier attempt's file to ``<id>.attempt-<n><suffix>`` (first free n).

    ``os.link`` fails on an existing target, so an earlier sidecar is never
    overwritten. Returns the sidecar, or None when the move failed (the caller
    then keeps the report as-is).
    """
    n = 1
    while True:
        sidecar = reports_dir / f"{dispatch_id}.attempt-{n}{suffix}"
        try:
            os.link(report_path, sidecar)
        except FileExistsError:
            n += 1
            continue
        except OSError as exc:
            logger.warning(
                "governance_emit: could not rotate stale report %s to %s (%s); keeping it",
                report_path, sidecar, exc,
            )
            return None
        break
    try:
        os.unlink(report_path)
    except OSError as exc:
        logger.warning(
            "governance_emit: rotated stale report %s to %s but could not remove the original (%s)",
            report_path, sidecar, exc,
        )
        return None
    logger.info(
        "governance_emit: rotated stale report from an earlier attempt dispatch=%s old=%s sidecar=%s",
        dispatch_id, report_path, sidecar,
    )
    return sidecar


def _rotation_blocks_emit(
    report_path: Path, reports_dir: Path, dispatch_id: str,
    overwrite: bool, attempt_started_at: Optional[Union[datetime, int, float]],
) -> bool:
    """OI-3064/OI-3323: rotate a report older than the attempt, valid or not; True = keep it, stop.

    An older JUnit moves too, first and also without a report, so a fresh report is
    never verified with it (OI-3566). True only when a needed move failed (the caller
    then writes nothing). Without *attempt_started_at* nothing moves.
    """
    if overwrite or attempt_started_at is None:
        return False
    if report_path.exists() and not report_predates_attempt(report_path, attempt_started_at):
        return False
    junit = reports_dir / f"{dispatch_id}.junit.xml"
    if report_predates_attempt(junit, attempt_started_at):
        if rotate_stale_report(junit, reports_dir, dispatch_id, ".junit.xml") is None:
            return True
    return report_path.exists() and rotate_stale_report(report_path, reports_dir, dispatch_id) is None


def _warn_report_store_split_brain(report_path: Path, dispatch_id: str, data_dir: Path) -> None:
    """OI-1635: before writing the generic wrapper, flag a real report in another store.

    Only runs when nothing exists yet at *report_path*. The worker and this
    emitter can disagree on "VNX_DATA_DIR" (see provider_dispatch._worker_role_env);
    a hit means the central ledger is about to receive a narrative stand-in
    while the actual work sits elsewhere, unlinked from the audit trail, so it
    is logged as an error. The guard is advisory and never breaks report emit.
    """
    if report_path.exists():
        return
    try:
        from data_dir_guard import check_report_store_split_brain
        _orphan = check_report_store_split_brain(dispatch_id, data_dir)
        if _orphan is not None:
            logger.error(
                "VNX_REPORT_STORE_SPLIT_BRAIN: dispatch=%s about to write the "
                "generic wrapper at %s, but a worker report already exists at "
                "%s — the worker and the governance emitter resolved the VNX "
                "data dir to different stores; that richer report is orphaned "
                "from the audit trail",
                dispatch_id, report_path, _orphan,
            )
    except Exception as _split_exc:  # noqa: BLE001 — advisory guard must never break report emit
        logger.debug(
            "governance_emit: split-brain guard failed (non-fatal) dispatch=%s: %s",
            dispatch_id, _split_exc,
        )


def emit_unified_report(
    dispatch_id: str,
    terminal_id: str,
    provider: str,
    instruction: str,
    response_text: str,
    findings: Optional[List[Dict[str, Any]]],
    duration_seconds: float,
    data_dir: Path,
    *,
    frontmatter: Optional[Dict[str, Any]] = None,
    body_override: Optional[str] = None,
    overwrite: bool = False,
    preserve_partial: bool = False,
    model: Optional[str] = None,
    spawn_error: Optional[str] = None,
    attempt_started_at: Optional[Union[datetime, int, float]] = None,
) -> Path:
    """Atomic write to unified_reports/<dispatch_id>.md. Returns path.

    Idempotent: returns the existing path without modifying it when the report
    already exists (worker may have written a richer report).

    *attempt_started_at* (OI-3064): when THIS attempt began, a ``datetime`` or
    epoch seconds. A stale report (mtime before it), valid or not, is
    rotated to ``<id>.attempt-<n>.md`` (an older JUnit to ``.junit.xml``) and the fresh one takes its place; any
    other existing report follows the rules here. Without it, nothing rotates.

    When *body_override* is provided, that exact markdown string is written as
    the report body instead of the generic ## Response wrapper.  The govern()
    function uses this to write the final contract body before emit so the body
    is always finalized before the file is created (idempotency line 198).

    When *overwrite* is True, force-writes the file even when it already exists.
    govern() passes overwrite=True for synthesized/violated bodies to replace
    stale placeholder files that would otherwise block idempotent early-return.

    When *preserve_partial* is True (failure/timeout emitters) and the existing
    report fails the report-body contract, the partial body is preserved under
    ``<dispatch_id>.partial.md`` and the fresh structured report is written in its
    place. OI-903: a worker SIGTERM'd mid-report leaves a partial file that would
    otherwise block the idempotent early-return AND satisfy nothing — the
    preserved sidecar makes the partial output retrievable while the canonical
    report stays contract-compliant. An existing report that PASSES the contract
    is never touched (idempotent early-return still applies).

    The generic wrapper stamps its own bold identity block (``**Dispatch-ID**``,
    ``**Model**`` from *model*, ``**Provider**``, ``**Terminal**``,
    ``**Duration**``) instead of the legacy ``- Provider:`` bullet. The bold
    form is the shape ``report_parser`` recovers model/provider identity from;
    the bullet form is not. The wrapper no longer echoes *instruction* into the
    report body — the instruction stays on disk in the dispatch bundle, findable
    by dispatch-id, so echoing it only leaks instruction markers (e.g. the
    plan-gate verdict template) into the artifact the parser reads.

    ``**Model**`` is omitted when *model* is falsy (OI-1373): an empty
    ``**Model**: `` line is the same "looks filled but says nothing" pattern the
    findings distinction below removes, so the wrapper only stamps the field
    when it has a value for it. The parser's bold-model regex needs a non-empty
    value, so the empty line was already ignored; omitting it makes the wrapper
    honest instead of merely inert.

    ``findings`` distinguishes three states (D4): ``None`` means "not captured"
    and the ``## Findings`` section is omitted entirely; an empty list means
    "zero findings, and someone looked" and the section stays with the explicit
    ``None``; a non-empty list renders each finding. No validation rule is
    added and no report is refused — the wrapper simply stops writing an
    unfilled field as the authoritative "there are none".

    When *spawn_error* is provided and *response_text* is empty, the spawn
    layer already knows why no response exists (proxy unreachable, harness
    refused to start) — that error is the authoritative diagnosis and is
    surfaced in the body under an ``empty_response_state`` of ``spawn_error``,
    labeled as NOT a model reply, ahead of the lane-log lift (OI-1710). The
    lane-log lift stays the fallback for empty responses whose cause only the
    raw lane log can explain.

    When *frontmatter* is provided, prepends a YAML frontmatter block and
    validates against unified_report_v1 schema.  Default is shadow-mode (log
    violations, do not raise).  The enforcement profile ``enforced`` raises on violation.

    Raises:
        RuntimeError: write failed
    """
    reports_dir = Path(data_dir) / "unified_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    report_path = reports_dir / f"{dispatch_id}.md"

    _warn_report_store_split_brain(report_path, dispatch_id, data_dir)

    if _rotation_blocks_emit(report_path, reports_dir, dispatch_id, overwrite, attempt_started_at):
        return report_path

    if report_path.exists() and not overwrite:
        if preserve_partial:
            try:
                existing = report_path.read_text(encoding="utf-8", errors="replace")
            except OSError as _read_exc:
                logger.warning(
                    "governance_emit: could not read existing report %s for partial check (%s); "
                    "returning as-is",
                    report_path, _read_exc,
                )
                return report_path
            if not validate_body(existing).valid:
                # Killed-worker artifact: preserve the partial output under a
                # .partial.md sidecar so the work is retrievable, then let the
                # fresh structured report (written below) take the canonical path.
                partial_path = reports_dir / f"{dispatch_id}.partial.md"
                try:
                    os.replace(report_path, partial_path)
                    logger.info(
                        "governance_emit: preserved partial report dispatch=%s at %s",
                        dispatch_id, partial_path,
                    )
                except OSError as _mv_exc:
                    logger.warning(
                        "governance_emit: could not preserve partial report %s as %s (%s); "
                        "returning as-is",
                        report_path, partial_path, _mv_exc,
                    )
                    return report_path
            else:
                return report_path
        else:
            return report_path

    if body_override is not None:
        body = body_override
    else:
        # Identity block: bold fields only for what the wrapper can actually
        # fill. OI-1373: **Model** is omitted when the caller does not know it —
        # an empty "**Model**: " line is a field that "looks filled but says
        # nothing", the same pattern the findings distinction below removes.
        identity_lines = [f"**Dispatch-ID**: {dispatch_id}"]
        if model:
            identity_lines.append(f"**Model**: {model}")
        identity_lines.extend([
            f"**Provider**: {provider}",
            f"**Terminal**: {terminal_id}",
            f"**Duration**: {duration_seconds:.1f}s",
        ])
        identity_block = "\n".join(identity_lines)

        # OI-1433: an empty response_text gets one chance to explain itself
        # from the per-dispatch raw lane log before falling back to the bare
        # placeholder — see _lift_lane_log_for_report above.
        response_block = response_text
        if not (response_text or "").strip():
            # OI-1710: the spawn layer already knowing why there is no response
            # (proxy unreachable, harness refused to start) is the authoritative
            # diagnosis — surface it ahead of the lane-log lift, labeled so it
            # can never be misread as a model reply.
            spawn_error_text = (spawn_error or "").strip()
            if spawn_error_text:
                empty_response_state = "spawn_error"
                lift_reason = spawn_error_text
                response_block = (
                    "_No response text was captured from the model. The spawn "
                    "layer failed before the model could run — the text below "
                    "is the spawn error, NOT a model reply._\n\n"
                    f"```\n{spawn_error_text}\n```"
                )
            else:
                lift = _lift_lane_log_for_report(dispatch_id, data_dir)
                if lift is not None:
                    empty_response_state, response_block, lift_reason = lift
                else:
                    empty_response_state, response_block, lift_reason = "no_response", None, None
            if frontmatter is not None:
                frontmatter.setdefault("empty_response_state", empty_response_state)
                # Canonical field (OI-1415/#1666): stamp the SAME failure_reason
                # key generic failure readers already look for — never a
                # lane-log-only field name — and never clobber a reason the
                # caller already computed upstream.
                if lift_reason and not frontmatter.get("failure_reason"):
                    frontmatter["failure_reason"] = lift_reason

        body = (
            f"# Dispatch {dispatch_id}\n\n"
            f"{identity_block}\n\n"
            f"## Response\n\n{response_block or '(no response captured)'}\n"
        )

        # findings=None means "not captured": the section is omitted entirely,
        # so the report never presents an unfilled field as the authoritative
        # "there are none". findings=[] means "zero findings, and someone
        # looked": the section stays with the explicit "None". A non-empty list
        # renders each finding. This is the None-vs-[] distinction (D4, open
        # question 2) — absent section, because no reader of the wrapper's
        # ``## Findings`` heading exists (census in the PR) and an absent field
        # is the one rendering that cannot be misread as a value.
        if findings is not None:
            if findings:
                findings_lines = "\n".join(
                    f"- [{f.get('severity', 'info').upper()}] {f.get('message', str(f))}"
                    for f in findings
                )
            else:
                findings_lines = "None"
            body += f"\n## Findings\n\n{findings_lines}\n"

    if frontmatter:
        import yaml
        frontmatter_yaml = yaml.dump(
            frontmatter, default_flow_style=False, sort_keys=False,
            allow_unicode=True,
        )
        content = f"---\n{frontmatter_yaml}---\n\n{body}"
        _validate_report_frontmatter(content, dispatch_id, report_path=report_path)
    else:
        content = body

    try:
        atomic_write_text(report_path, content)
    except OSError as exc:
        raise RuntimeError(
            f"governance_emit: unified report write failed for dispatch={dispatch_id}: {exc}"
        ) from exc

    logger.info(
        "governance_emit: unified report written dispatch=%s provider=%s path=%s",
        dispatch_id, provider, report_path,
    )
    return report_path


# ---------------------------------------------------------------------------
# Fallback report (fabric-state-herstel D4b2)
# ---------------------------------------------------------------------------

#: Why a dispatch's own close-out (the lane's GOVERN step that writes the
#: unified report) never ran. The cleanup that finds such a dispatch names one.
FALLBACK_REPORT_REASONS: Dict[str, str] = {
    "killed": "the worker process was killed before its close-out ran",
    "session_limit": "the subscription session limit ended the worker before its close-out ran",
    "deadline": "the dispatch deadline ended the worker before its close-out ran",
    "receipt_refused": "the receipt of this dispatch was refused, so no outcome reached the ledger",
}

_NOT_A_MODEL = frozenset({"", "unknown", "null", "none", "n/a", "na", "unset", "-"})


def fallback_report_body(
    dispatch_id: str, *, reason: str, provider: str, model: str,
    terminal_id: str = "", detail: str = "",
) -> str:
    """The report-contract body of a fallback report (Summary, Changes,
    Verification, Open Items) with the identity block the receipt converter
    requires. Raises ValueError on an unknown reason or a missing model: a
    report without a real model would be refused at receipt-write time."""
    if reason not in FALLBACK_REPORT_REASONS:
        raise ValueError(f"reason must be one of {sorted(FALLBACK_REPORT_REASONS)}, got {reason!r}")
    if str(model or "").strip().lower() in _NOT_A_MODEL:
        raise ValueError(f"a fallback report for {dispatch_id} needs the model that ran, got {model!r}")
    if not str(provider or "").strip():
        raise ValueError(f"a fallback report for {dispatch_id} needs the provider that ran")
    identity = [f"**Dispatch-ID**: {dispatch_id}", f"**Model**: {model}", f"**Provider**: {provider}"]
    if terminal_id:
        identity.append(f"**Terminal**: {terminal_id}")
    identity += ["**Status**: failure", f"**Failure-Reason**: {reason}"]
    detail_line = f"\n\n{detail.strip()}" if detail and detail.strip() else ""
    return (
        f"# Dispatch {dispatch_id}: fallback report\n\n"
        + "\n".join(identity) + "\n\n"
        "## Summary\n\n"
        f"Fallback report: {FALLBACK_REPORT_REASONS[reason]} (reason `{reason}`). "
        "The dispatch's own unified report was never written, so the cleanup that "
        "found it writes this one with status failure. It gives the dispatch an "
        f"outcome to decide on; it says nothing about the work itself.{detail_line}\n\n"
        "## Changes\n\n"
        "Not recorded: the worker ended before it could report its changes. Inspect "
        f"the branch `dispatch/{dispatch_id}` and its worktree, if any.\n\n"
        "## Verification\n\n"
        "None: no verification ran after the worker ended.\n\n"
        "## Open Items\n\n"
        f"- A T0 decides this outcome: `receipt_query.py decide {dispatch_id} accept|reject`.\n"
    )


def emit_fallback_report(
    dispatch_id: str,
    data_dir: Path,
    *,
    reason: str,
    provider: str,
    model: str,
    terminal_id: str = "",
    detail: str = "",
) -> Path:
    """Write a minimal failure report for a dispatch whose close-out never ran.

    Every dispatch has a report and so an outcome: a lane or drain that
    cleans up a dispatch whose worker died before GOVERN calls this. It goes
    through ``emit_unified_report`` (one writer, one format) with
    ``preserve_partial``: a contract-valid report already on disk is kept
    untouched, a partial one is kept as ``<id>.partial.md``. Written only into
    ``data_dir/unified_reports`` of the store it is given (ADR-007).
    Raises ValueError (see ``fallback_report_body``) and RuntimeError (write failed).
    """
    body = fallback_report_body(dispatch_id, reason=reason, provider=provider, model=model,
                                terminal_id=terminal_id, detail=detail)
    return emit_unified_report(
        dispatch_id=dispatch_id,
        terminal_id=terminal_id,
        provider=provider,
        instruction="",
        response_text="",
        findings=None,
        duration_seconds=0.0,
        data_dir=data_dir,
        body_override=body,
        preserve_partial=True,
        model=model,
    )

