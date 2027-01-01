"""envelope_types.py — public types for the dispatch_envelope module family.

Leaf module: no imports from sibling envelope_* modules or from
dispatch_envelope itself (the facade imports FROM here, never the reverse).
Moved unchanged from dispatch_envelope.py as PR-1 of the dispatch-monolith-split
(dispatch-monolith-split, PR-1 of 6) — see dispatch_envelope.py's module
docstring for the split's seam order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass
class EnvelopeSpec:
    """Normalized dispatch parameters passed through PREPARE -> ROUTE -> EXECUTE -> GOVERN."""

    dispatch_id: str
    terminal_id: str
    provider: str
    model: str
    instruction: str
    role: Optional[str]
    pr_id: Optional[str]
    state_dir: Path
    data_dir: Path
    deadline_seconds: int = 900
    # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): threaded from the
    # plan onto the receipt so the provider lane stamps the same values the
    # door computed.
    parent_dispatch: Optional[str] = None
    task_class: Optional[str] = None
    tier_from: Optional[str] = None
    tier_to: Optional[str] = None
    # OI-1137: explicit work-ref — the branch a fix-forward dispatch delivers onto,
    # so the phantom-guard can weigh the pushed branch diff when the own worktree
    # reads empty. Optional; None for a normal dispatch.
    work_ref: Optional[str] = None
    # OI-1886: raw dispatch_paths entries ("path" or "path:access", see
    # dispatch_spec.dispatch_paths_raw), threaded from the plan so
    # ClaudeSubprocessAdapter can export VNX_DISPATCH_PATHS into the worker env.
    # Empty tuple (the default) means the dispatch declared no per-path scope —
    # the same "no narrowing" default the hook already applies to a missing var.
    dispatch_paths: tuple = ()
    # OI-865: an explicit per-dispatch opt-in carried from the plan. True makes
    # the claude_headless spawn keep its normal ambient MCP config instead of
    # the scoped force-empty ``--mcp-config`` + ``mcp__*`` deny; False (the
    # default, matching DispatchSpec/ExecutionPlan) leaves today's argv byte for
    # byte unchanged.
    requires_mcp: bool = False
    # RS-2: the skill slug staging verified and compile_plan carried onto the plan.
    # PREPARE hands it to the one prompt seam (skill_context), which prepends the
    # skill body before the role block. None = no skill = byte-identical prompt.
    skill: Optional[str] = None


@dataclass
class EnvelopeResult:
    """Outcome from a complete envelope run.

    OI-1287: ``status`` carries one more value than the adapter's own three —
    ``"receipt_missing"`` — stamped by ``dispatch_envelope._envelope_outcome``
    only when the WORK succeeded but GOVERN produced no ledger receipt (a
    proof-chain gap). It is never used in place of a genuine "failure"/
    "timeout", and the underlying WORK status is never rewritten to produce
    it — see ``envelope_govern._record_receipt_emit_failure``'s trail record
    for that untouched value.
    """

    status: str           # "success" | "failure" | "timeout" | "receipt_missing"
    returncode: int
    report_path: Optional[Path]
    receipt_path: Optional[Path]
    completion_text: str = ""
    error: Optional[str] = None


class EnvelopeGovernError(RuntimeError):
    """Raised when GOVERN cannot emit or confirm a receipt (fail-closed contract)."""


# OI-2519 (K-5b r2): the governed status of a worker success whose delivery diff
# is empty — the phantom guard's rejection. One named constant, never a literal:
# ``envelope_govern`` stamps it on ``governed_status``, ``dispatch_exit`` keys its
# end-state row on it.
PHANTOM_REJECTED_STATUS = "phantom_rejected"


# ---------------------------------------------------------------------------
# Internal adapter result
# ---------------------------------------------------------------------------


@dataclass
class _AdapterResult:
    returncode: int
    completion_text: str
    status: str           # "success" | "failure" | "timeout"
    token_usage: Dict[str, int] = field(default_factory=dict)
    error: Optional[str] = None
    timed_out: bool = False
    event_writer_failures: int = 0
    # receipt-quality PR-B1: claude session_id (from the init event), threaded
    # through to emit_dispatch_receipt so it can backfill token_usage from the
    # local transcript when the spawn itself reported none. None for adapters
    # with no session concept (e.g. codex).
    session_id: Optional[str] = None
    # Actual model the spawn resolved and executed (e.g. deepseek-harness
    # resolves "default"/"sonnet" -> "deepseek-v4-pro"). Used for cost
    # computation in _govern so the receipt's cost_usd prices the model that
    # actually ran, not a placeholder from the dispatch spec. None when the
    # adapter did not resolve a distinct model (caller falls back to spec.model).
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None  # codex: the effort it was started with, or ``not_set``
    # Raw model id the claude CLI reported in its init event (what the requested
    # alias resolved to, e.g. "claude-sonnet-5-5"). Normalized and stamped on the
    # receipt as model_resolved. None when the stream carried no init model.
    model_resolved: Optional[str] = None
    # ADR-043 (K2a-2): the condition under which the lane refused the spawn or
    # the spawn never started (budget refusal, no worktree, no own key, proxy
    # down, Popen failed). GOVERN books such an attempt as a zero cost-ledger
    # line with unavailable:spawn_refused. None when the worker ran or may have.
    spawn_refused: Optional[str] = None
    # OI-2519: the status GOVERN actually decided (``_effective_status`` in
    # envelope_govern._govern), published as a separate field so the lane exit
    # can publish the governed end line WITHOUT rewriting ``status`` above
    # (OI-1179 forbids that). Remains None until GOVERN has run; a worker
    # success whose report failed the body contract reads "contract_invalid".
    governed_status: Optional[str] = None
    cancelled: Optional[dict] = None  # ADR-112: the cancel request the lane stopped the builder on
    stalled: Optional[dict] = None  # ADR-112: the evidence of the stall the lane stopped the builder on
    # ADR-112: the longest silence and the warnings of a guarded run, for the receipt; None
    # without a measurement. The lane exit sets it, so no rewrite of the result loses it.
    guard_summary: Optional[dict] = None
    # OI-3664: the receipt's failure_reason when GOVERN classed the run ``login_ended``; the
    # lane exit puts the same words on the end line.
    login_ended_reason: Optional[str] = None
    # ADR-119 decision 5: whether the lane's own push landed; False when it failed or was skipped,
    # None when no publication step reported. The lane exit puts it on the end line.
    pushed: Optional[bool] = None
