"""dispatch_cli.py — Single-entry dispatch gate (PR-4).

spec -> validate -> snapshot -> compile_plan -> permit -> execute

The only dispatch route (ADR-106): dispatch.sh refuses a set retired rollback key
before it reaches this module (retired_dispatch_keys.py).

BILLING SAFETY: no anthropic SDK import. Claude lane executes headless (claude -p, on
the subscription unless an own API key is present). Provider lane executes via
run_envelope_plan (provider_metered).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import stat as _stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional, Set

_LIB_DIR = Path(__file__).resolve().parent
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))
_SCRIPTS_DIR = str(_LIB_DIR.parent)

logger = logging.getLogger(__name__)

from dispatch_spec import (  # noqa: E402
    DispatchPath,
    DispatchSpec,
    Isolation,
    PathAccess,
    Provider,
    Reject,
    ReviewGateConfigError,
    ValidatedSpec,
    validate,
    write_paths,
)
from dispatch_plan import (  # noqa: E402
    CODEX_BUILDER_SWITCH,
    HEADLESS_LANE_TERMINAL,
    ConstraintVerdict,
    ExecutionPlan,
    ModelPin,
    RuntimeSnapshot,
    claude_auth_is_api_metered,
    compile_plan,
    _resolve_model,
)
from dispatch_internal import (  # noqa: E402
    ExecutionPermit,
    issue_permit,
    require_permit,
)
from dispatch_envelope import run_envelope_plan, run_envelope_headless_plan  # noqa: E402
from dispatch_serialization import LockWaitTimeout, force_release, serialize_lane  # noqa: E402
import dispatch_exit  # noqa: E402
import dispatch_start  # noqa: E402
from worker_permissions import (  # noqa: E402
    _registry_role_names,
    resolve_worker_profile,
    role_grants_write,
    worker_permission_enforcement_enabled,
)
from permission_policy import PermissionPolicyRefused  # noqa: E402
from receipt_verdict import (  # noqa: E402
    HARD_FAILURE_STATUSES as _RV_HARD_FAILURE_STATUSES,
    SUCCESS_STATUSES as _RV_SUCCESS_STATUSES,
)
from runtime_coordination import (  # noqa: E402
    TERMINAL_DISPATCH_STATES as _RC_TERMINAL_DISPATCH_STATES,
    create_attempt as _rc_create_attempt,
    get_connection as _rc_get_connection,
    increment_attempt_count as _rc_increment_attempt_count,
    init_schema as _rc_init_schema,
    register_dispatch as _rc_register_dispatch,
    transition_dispatch as _rc_transition_dispatch,
    transition_dispatch_idempotent as _rc_transition_dispatch_idempotent,
    update_attempt as _rc_update_attempt,
    DuplicateTransitionError as _RcDuplicateTransitionError,
    InvalidStateError as _RcInvalidStateError,
    InvalidTransitionError as _RcInvalidTransitionError,
)
from runtime_state_machine import _PROJECT_ID_UNSET, _dispatch_row, _resolve_project_scope
from project_scope import TenantUnresolved, resolve_stamp_project_id
from project_id_refusals import record_project_id_refusal
from vnx_paths import resolve_central_data_dir


class _InvariantViolation(Exception):
    """A door closed-set or permit invariant was breached — a should-never-happen,
    security-relevant event, categorically distinct from a transient runtime error.
    Surfaced with its own reject code so the audit signal is not masked (audit finding A7)."""


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------

def _resolve_data_dir(project_id: "str | None" = None) -> Path:
    """Resolve the data directory only after establishing the project identity.

    ``project_id`` (when given) is the authoritative tenant — used to derive the
    central store ``~/.vnx-data/<project_id>`` so a caller that already knows the
    target project (e.g. the staged-bundle authority in ``run_dispatch``) does not
    depend on ambient identity. Without an explicit id, the canonical resolver
    requires an agreeing store/marker/environment source; otherwise it refuses.


    PR-4d trust boundary: the resolved data root is OPERATOR config, not attacker
    input. The threat model is our own agents, not an external adversary — and an
    operator who wants an external-drive layout would point VNX_DATA_DIR straight
    at it. A symlinked data root is therefore legitimate and is NOT rejected (that
    would break external-drive setups). What IS untrusted is anything PLANTED
    INSIDE this root by a dispatch (e.g. a symlinked dispatches/pending escaping
    it); that is closed by _check_pending_root_anchor_verdict below.
    """
    pid = _resolve_project_id(project_id)
    explicit_flag = os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1"
    explicit_val = os.environ.get("VNX_DATA_DIR", "")
    if explicit_flag and explicit_val:
        return Path(explicit_val).resolve()
    return resolve_central_data_dir(pid)


def _resolve_project_id(explicit: "str | None" = None) -> str:
    """Use the canonical stamp resolver; count and surface every refusal."""
    data = os.environ.get("VNX_DATA_DIR")
    state = os.environ.get("VNX_STATE_DIR")
    anchor = Path(state) if state else (Path(data) / "state" if data else None)
    try:
        if explicit is not None and not isinstance(explicit, str):
            raise TenantUnresolved("project_id must be a string")
        return resolve_stamp_project_id(explicit, (anchor or Path.cwd()) / "runtime_coordination.db")
    except TenantUnresolved as exc:
        record_project_id_refusal("door", anchor, "project_id_unresolved", detail=str(exc))
        raise TenantUnresolved(f"{exc}; run vnx init or set VNX_PROJECT_ID") from exc


def _resolve_repo_root() -> Path:
    """scripts/lib/dispatch_cli.py -> repo root (parents[2])."""
    return Path(__file__).resolve().parents[2]


def _authority_from_spec_path(spec_file: Path) -> "tuple[str | None, Path | None]":
    """Derive (project_id, data_dir) from a staged bundle's PHYSICAL location.

    Bundle layout (stage_spec_bundle): ``<data_dir>/dispatches/pending/<id>/dispatch-spec.json``.
    The store the bundle physically lives in IS the dispatch's tenant authority — NOT the
    ambient CWD. In a central install the door's CWD is the shared engine tree, whose stray
    ``.vnx-project-id`` would mis-resolve every consumer to ``vnx-dev`` (misroute pre-#1091,
    hard-reject post-#1091). Deriving from the bundle location fixes the whole class and keeps
    the ADR-007 anti-redirect guard meaningful: a spec that declares a project_id different from
    the store it was staged into still fails validation.

    Returns ``(None, None)`` when ``spec_file`` is not under that layout (ad-hoc/test specs), so
    the caller falls back to ambient resolution.
    """
    try:
        p = Path(spec_file).resolve()
        if p.name != "dispatch-spec.json":
            return None, None
        if p.parents[1].name != "pending" or p.parents[2].name != "dispatches":
            return None, None
        data_dir = p.parents[3]
        from vnx_paths import project_id_from_state_dir  # noqa: PLC0415
        pid = project_id_from_state_dir(data_dir / "state")
        if not pid:
            return None, None
        return pid, data_dir
    except Exception:  # noqa: BLE001 — resolution is best-effort; fall back to ambient
        return None, None


# ---------------------------------------------------------------------------
# Spec loading from JSON
# ---------------------------------------------------------------------------

def _sanitize_headless_reason(raw: object) -> "str | None":
    """Strip newlines/control chars from headless_reason so multi-line values can't break log formatting."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = _re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()
    return cleaned or None


def _note_removed_lane_keys(raw: dict, spec_file: Path) -> None:
    """Say so when a spec on disk still carries the keys of the removed tmux lane.

    The tmux-interactive lane was removed 2026-09-18, and with it the ``force_tmux``
    / ``force_tmux_reason`` fields of DispatchSpec. Staged bundles from before that
    date still carry them (every bundle staged since A2, 2026-08-26, has
    ``"force_tmux": false``), and a bundle in the store is not rewritten. Parsing
    picks known keys only, so the leftovers cannot crash the door; this function
    makes sure they are not ignored silently either.

    ``force_tmux: true`` asked for something that no longer exists, so the dispatch
    runs on claude_headless instead: that is a lane the operator did not choose, and
    it gets a loud stderr warning naming the reason the spec carried. A present but
    falsy ``force_tmux`` asked for nothing, so it only gets a log line: warning on
    every old bundle would drown the one that matters.
    """
    if not any(key in raw for key in ("force_tmux", "force_tmux_reason")):
        return
    if raw.get("force_tmux") is True:
        reason = _sanitize_headless_reason(raw.get("force_tmux_reason")) or "(none given)"
        message = (
            f"spec {spec_file} asks for the tmux lane (force_tmux=true, reason: {reason}) but "
            f"that lane was removed 2026-09-18. The field is ignored and the dispatch runs "
            f"on claude_headless."
        )
        logger.warning("[dispatch_cli] %s", message)
        print(f"[dispatch_cli] [WARN] {message}", file=sys.stderr)
        return
    logger.info(
        "[dispatch_cli] spec %s carries the removed force_tmux keys (false/absent); ignored",
        spec_file,
    )


def _parse_difficulty(value: Any) -> "Optional[Mapping[str, Any]]":
    """The spec's ``difficulty`` object as is (staging validated it); absent = None."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"difficulty must be an object, got {type(value).__name__}")
    return value


def load_spec(spec_file: Path) -> DispatchSpec:
    """Parse a DispatchSpec from a JSON dispatch-spec.json file."""
    raw = json.loads(spec_file.read_text(encoding="utf-8"))
    _note_removed_lane_keys(raw, spec_file)

    raw_paths = raw.get("dispatch_paths") or []
    dispatch_paths = tuple(
        DispatchPath(
            path=PurePosixPath(str(p["path"])),
            access=PathAccess(p.get("access", "read_write")),
            materialize_at_cwd=p.get("materialize_at_cwd") is True,
        )
        for p in raw_paths
    )

    return DispatchSpec(
        schema_version=int(raw["schema_version"]),
        project_id=raw.get("project_id"),
        dispatch_id=str(raw["dispatch_id"]),
        staging_id=str(raw["staging_id"]),
        instruction_file=Path(raw["instruction_file"]),
        role=str(raw["role"]),
        target_slot=str(raw["target_slot"]),
        gate=str(raw.get("gate", "")),
        dispatch_paths=dispatch_paths,
        provider=Provider(raw.get("provider", "auto")),
        model=(raw.get("model") or None),
        skill=(raw.get("skill") or None),
        task_class=(raw.get("task_class") or None),
        pr_id=(raw.get("pr_id") or None),
        work_ref=(raw.get("work_ref") or None),
        track_id=(raw.get("track_id") or None),
        # Chain-link (dispatch-20260802-model-ssot-en-ketenlink).
        parent_dispatch=(raw.get("parent_dispatch") or None),
        tier_from=(raw.get("tier_from") or None),
        tier_to=(raw.get("tier_to") or None),
        difficulty=_parse_difficulty(raw.get("difficulty")),
        deadline_seconds=int(raw.get("deadline_seconds", 3600)),
        base_ref=str(raw.get("base_ref", "origin/main")),
        isolation=Isolation(raw.get("isolation", "worktree")),
        requires_mcp=raw.get("requires_mcp") is True,
        target_id_override=(raw.get("target_id_override") or None),
        tags=tuple(str(t) for t in (raw.get("tags") or [])),
        instruction_sha256=(raw.get("instruction_sha256") or None),
        brief_base_sha=(raw.get("brief_base_sha") or None),
        allow_headless=raw.get("allow_headless") is True,
        headless_reason=_sanitize_headless_reason(raw.get("headless_reason")),
        post_merge_verification=raw.get("post_merge_verification") is True,
        irreversible=raw.get("irreversible") is True,
        # None stays None; a present-but-malformed value reaches validate() Rule 18 unchanged.
        permission_policy_digest=raw.get("permission_policy_digest"),
    )


# ---------------------------------------------------------------------------
# Permissions P5: the spec's policy digest against a fresh composition at fire time
# ---------------------------------------------------------------------------

_PRE_POLICY_LINE = "permission policy: pre-policy spec"


def _fresh_policy_digest(role: str) -> "tuple[Optional[str], Optional[str]]":
    """``(digest, None)`` for the role as composed now, or ``(None, why)`` when it cannot be proven."""
    try:
        return resolve_worker_profile(role).policy_digest, None
    except PermissionPolicyRefused as exc:
        return None, f"cannot be re-composed [{exc.reason}]: {exc}"


def _policy_fire_check(plan: ExecutionPlan, spec: DispatchSpec) -> "ExecutionPlan | Reject":
    """Compare the staged digest with a fresh composition for the same role.

    A spec staged before P5 (digest ``None``) fires as before with one plan line. A digest
    that differs or a policy that can no longer be proven is a plan warning naming both
    digests, and a refusal only when worker-permission enforcement is ON: enforcement stays
    OFF by default, so under OFF the evidence is shown but the dispatch runs as today.
    """
    staged = spec.permission_policy_digest
    if staged is None:
        return dataclasses.replace(plan, warnings=plan.warnings + (_PRE_POLICY_LINE,))
    fresh, why = _fresh_policy_digest(spec.role)
    if fresh == staged:
        return plan
    detail = why or f"changed between stage and fire: staged {staged}, now {fresh}"
    message = f"permission policy: staged digest {staged}; fresh composition {detail}"
    if worker_permission_enforcement_enabled():
        return Reject("permission-policy-mismatch", message)
    return dataclasses.replace(plan, warnings=plan.warnings + (message,))


def _compile_plan_checked(vspec: ValidatedSpec, snapshot: RuntimeSnapshot) -> "ExecutionPlan | Reject":
    """``compile_plan`` followed by the permission policy fire check."""
    plan = compile_plan(vspec, snapshot)
    if isinstance(plan, Reject):
        return plan
    return _policy_fire_check(plan, vspec.spec)


# ---------------------------------------------------------------------------
# Permit fingerprint helper
# ---------------------------------------------------------------------------

def fingerprint(permit: ExecutionPermit) -> str:
    """Short stable display string: plan_digest[:12]-dispatch_id.

    Unforgeable (anchored to plan digest) yet human-readable for log lines.
    """
    return f"{permit.plan_digest[:12]}-{permit.dispatch_id}"


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _emit_reject(r: Reject) -> None:
    print(f"[dispatch_cli] REJECT [{r.code}]: {r.reason}", file=sys.stderr)


def _print_plan(plan: ExecutionPlan, fp: str, *, spec: "Optional[DispatchSpec]" = None) -> None:
    print(f"[dispatch_cli] DRY RUN — fingerprint: {fp}")
    print(f"  dispatch_id:  {plan.dispatch_id}")
    print(f"  provider:     {plan.provider.value}")
    print(f"  model:        {plan.model}")
    print(f"  lane:         {plan.lane}")
    print(f"  target_id:    {plan.target_id}")
    print(f"  billing:      {plan.billing}")
    print(f"  requires_mcp: {plan.requires_mcp}")
    print(f"  waived_guarantees: {json.dumps(plan.waived_guarantees)}")
    print(f"  route_reason: {plan.route_reason}")
    # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): printed so a dry-run
    # proves the spec fields landed on the plan.
    if plan.parent_dispatch:
        print(f"  parent_dispatch: {plan.parent_dispatch}")
    if plan.task_class:
        print(f"  task_class:   {plan.task_class}")
    if plan.tier_from or plan.tier_to:
        print(f"  tier:         {plan.tier_from or '-'} -> {plan.tier_to or '-'}")
    # OI-1639: track_id is NOT a plan field (ExecutionPlan carries no track_id — see
    # dispatch_plan.py), so it is read off the spec directly here, same rationale as
    # parent_dispatch/task_class above: prove a --track stamp landed before --dry-run
    # returns (a dry run never reaches _persist_track_id, which only runs on a real fire).
    if spec is not None and spec.track_id:
        print(f"  track_id:     {spec.track_id}")
    for w in plan.warnings:
        print(f"  [WARN] {w}")


_HEADLESS_ISOLATION_WARNING = (
    "OI-1158: claude_headless lane isolation is NOT structurally verified by "
    "the door. Every ExecutionPlan claims isolation=worktree (dispatch_plan.py's "
    "D6 rule — Isolation.WORKTREE is the only legal member), but the door has no "
    "check that the CHOSEN LANE actually delivers it. The "
    "claude_headless lane's isolation lives in a parallel code path "
    "(dispatch_envelope.py -> dispatch_worktree_isolation.py) this module never "
    "inspects or cross-checks. Treat this dispatch as isolation-UNVERIFIED by the "
    "door until a structural check replaces this warning — do not assume the "
    "worktree guarantee held just because the plan says isolation=worktree."
)


def _headless_isolation_guard(plan: "ExecutionPlan") -> "Optional[str]":
    """Return a loud isolation-guarantee warning for a claude_headless plan.

    OI-1158 (peer-measured 2026-08-12, client-a-engine): two headless
    dispatches, both staged with ``isolation: worktree`` in the spec, both
    ended up sharing the SAME tree — the project's own main checkout — on the
    branch of whichever dispatch fired first. The door printed nothing: the
    ExecutionPlan's ``isolation`` field always reads ``Isolation.WORKTREE``
    (it is the only legal enum member — see dispatch_spec.Isolation), so a
    caller reading the plan sees an isolation guarantee that the door itself
    never verifies the LANE actually implements. A silent no-op on an
    isolation guarantee is the most dangerous form: the caller believes they
    are protected.

    Deliberately WARNS rather than REFUSES: the headless lane is a live,
    relied-upon lane (opened 2026-08-11 by explicit operator directive,
    ``docs/core/DISPATCH_RULES.md`` §8), and a hard door-level refusal would
    block dispatches that run successfully today. A refusal belongs on the
    lane's OWN fail-closed gate (``_execute_claude_headless`` already has one
    via ``lane_safety.headless_block``) — not duplicated here as a second,
    coarser gate that can't distinguish "isolation is broken" from "isolation
    is merely unverified by this door". The warning plus the receipt-visible
    field (``_persist_route_decision``'s ``isolation_note``) is the minimum
    bar this dispatch closes: never silent again, escalate to a hard door
    gate only once the real enforcement gap it flags is closed.

    Returns None for every lane other than ``claude_headless``: the warning is
    specific to that lane's unverified isolation path.
    """
    if plan.lane != "claude_headless":
        return None
    return _HEADLESS_ISOLATION_WARNING


@dataclasses.dataclass(frozen=True)
class ReachabilityVerdict:
    """Result of the pre-spawn lane reachability check (OI-1248).

    ``block=True`` means the door must REFUSE to fire: the selected lane is a
    KNOWN-rejected fact — a recent auth/quota receipt for the same provider
    already sits in the ledger — not a transient guess. ``block=False`` means
    proceed; any transient endpoint wobble is printed as a WARN, never a
    refusal. ``reason`` carries the human-readable refusal when blocking.
    """

    block: bool
    reason: str = ""
    code: str = "lane-known-rejected"


# Quota/auth-shaped failure classes. These do NOT self-heal on a timer (a 403
# "usage limit" or a 402 "insufficient balance" persists until the operator
# acts), so a recent one is a hard "known rejected" fact — see
# _recent_blocking_rejection below for how "recent" stopped meaning
# "within a wall-clock window" (point 4, golf 1A).
# Transient classes (empty_completion, timeout, model_error, unknown) never
# block — they can pass on the next attempt.
_BLOCKING_FAILURE_CLASSES = frozenset({"auth_rejected", "credit_exhausted"})
_RECEIPTS_FILENAME = "t0_receipts.ndjson"
_LEDGER_TAIL_BYTES = 2 * 1024 * 1024   # read at most the last 2 MB of the ledger
_LEDGER_TAIL_LINES = 200               # keep at most this many recent lines

# dispatch-20260904-deur-bezit-dispatch-toestand (point 4): the durable fact
# a blocked reachability check leaves, and the explicit escape hatch that
# clears it. Named "provider_lane_exhausted" / "provider_lane_reopened"
# rather than the bare "lane_exhausted" gate_request_handler.py already owns
# (review-GATE-SEAT exhaustion — codex/glm/kimi as REVIEWERS, a different
# ledger and a different concept) — same word, deliberately disambiguated so
# a future reader never has to guess which subsystem a record belongs to.
_PROVIDER_LANE_EXHAUSTED_EVENT = "provider_lane_exhausted"
_PROVIDER_LANE_REOPENED_EVENT = "provider_lane_reopened"
_DISPATCH_REGISTER_FILENAME = "dispatch_register.ndjson"


def _read_ledger_tail(path: Path) -> "list[str]":
    """Read the last _LEDGER_TAIL_LINES non-empty lines of the append-only ledger.

    Bounded tail read (same shape as cost_tracker._read_last_lines): seek to
    end, read at most the last _LEDGER_TAIL_BYTES, drop a possibly-partial first
    line. Never reads the whole file — the production ledger is ~160 MB / 27k
    lines. An unreadable file is the ABSENCE of a known rejection, not an error.
    """
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            end = f.tell()
            if end == 0:
                return []
            read_bytes = min(end, _LEDGER_TAIL_BYTES)
            f.seek(end - read_bytes)
            raw = f.read(read_bytes).decode("utf-8", errors="replace")
        lines = raw.splitlines()
        if end > read_bytes:
            lines = lines[1:]
        return [ln for ln in lines[-_LEDGER_TAIL_LINES:] if ln.strip()]
    except OSError:
        return []


def _recent_blocking_rejection(provider_val: str, state_dir: Path) -> "Optional[dict]":
    """Most recent receipt marking THIS provider known-rejected, or None.

    dispatch-20260904-deur-bezit-dispatch-toestand (point 4): this used to
    cut off at a wall-clock window (VNX_LANE_REJECTION_WINDOW_MINUTES,
    default 15) — contradicting the module's own stated model directly above
    ("these do NOT self-heal on a timer... persists until the operator
    acts"). Measured 2026-09-03: kimi returned a 403 usage-limit at 10:40Z
    and the door answered "no recent auth/quota rejection" for the SAME
    provider at 12:27Z — 107 minutes later, with no success and no operator
    action in between. A dead lane now stays dead until EITHER a LATER
    success receipt for the same provider proves it recovered, or an
    explicit ``--reopen-lane`` supersedes it (_lane_reopened_after below) —
    never a timer.

    Scans the ledger tail (bounded — see _read_ledger_tail) for dispatch
    receipts matching THIS provider, tracking whichever of "a blocking-class
    rejection" or "a success" was seen LAST — the tail is chronological
    (oldest first), so the last matching line is the most recent signal.
    Matching the provider is exact on the string — the ledger's ``provider``
    field is the same value plan.provider.value carries (measured on the
    2026-08-16 ledger: kimi, deepseek-harness, glm-harness, codex,
    litellm:deepseek). A missing/empty/corrupt file is the ABSENCE of a
    known rejection.
    """
    receipts_path = state_dir / _RECEIPTS_FILENAME
    if not receipts_path.exists():
        return None
    latest_blocking: "Optional[dict]" = None
    for line in _read_ledger_tail(receipts_path):
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("receipt_kind") != "dispatch":
            continue
        if str(r.get("provider") or "").lower() != provider_val.lower():
            continue
        if r.get("failure_class") in _BLOCKING_FAILURE_CLASSES:
            latest_blocking = r
        elif r.get("status") in _RV_SUCCESS_STATUSES:
            # A later success proves the lane recovered — clears any earlier
            # block for this provider, no operator action required.
            latest_blocking = None
    if latest_blocking is None:
        return None
    if _lane_reopened_after(provider_val, latest_blocking.get("timestamp"), state_dir=state_dir):
        return None
    return latest_blocking


def _lane_reopened_after(
    provider_val: str, since_ts: "Optional[str]", *, state_dir: Path,
) -> bool:
    """True when an explicit provider_lane_reopened event for provider_val
    exists in dispatch_register.ndjson at/after since_ts — the operator
    escape hatch (--reopen-lane) that clears a block without waiting on a
    success receipt (point 4, golf 1A).
    """
    if not since_ts:
        return False
    path = state_dir / _DISPATCH_REGISTER_FILENAME
    if not path.exists():
        return False
    try:
        since_dt = datetime.fromisoformat(str(since_ts).rstrip("Z")).replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        return False
    for line in _read_ledger_tail(path):
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("event") != _PROVIDER_LANE_REOPENED_EVENT:
            continue
        extra = r.get("extra") or {}
        if str(extra.get("provider") or "").lower() != provider_val.lower():
            continue
        ts_raw = r.get("timestamp", "")
        try:
            ts = datetime.fromisoformat(str(ts_raw).rstrip("Z")).replace(tzinfo=timezone.utc)
        except (ValueError, AttributeError):
            continue
        if ts >= since_dt:
            return True
    return False


# Phrases that name a quota/auth cause directly, most-specific first. The
# provider's raw error often arrives wrapped in a JSON-parse error, so the human
# sentence must be dug out of the failure_reason, not read verbatim.
_REFUSAL_PHRASES = (
    "reached your usage limit",
    "usage limit",
    "insufficient balance",
    "insufficient credits",
    "requires more credits",
    "add more credits",
    "openrouter_credits",
    "rate limit",
    "token expired",
    "invalid token",
    "access denied",
)


def _readable_refusal_reason(failure_reason: str) -> str:
    """Extract the human quota/auth sentence from a failed receipt's
    failure_reason, so the refusal names the cause instead of the JSON-parse
    noise that wrapped it (OI-1248).

    The kimi 403 arrived as ``msg='Expecting value: line 1 column 1 (char 0)'
    raw='Error code: 403 - {... "message": "You've reached your usage
    limit..."}`` — the real reason sits inside ``raw``. Unescape the embedded
    repr, collapse whitespace, then surface the first quota/auth phrase with a
    bounded window of context. Falls back to a bounded prefix when no phrase
    matches.
    """
    text = (failure_reason or "").replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")
    collapsed = " ".join(text.split())
    low = collapsed.lower()
    for phrase in _REFUSAL_PHRASES:
        idx = low.find(phrase)
        if idx != -1:
            start = max(0, idx - 48)
            return collapsed[start:start + 200].strip(" .'\"")
    return collapsed[:200]


def _format_known_rejection(provider_val: str, receipt: dict) -> str:
    """Build the door-level refusal reason for a known-rejected lane.

    The operator reads the QUOTA/AUTH reason up front (the readable sentence
    extracted from failure_reason), not the JSON-parse noise that buried it.
    dispatch-20260904-deur-bezit-dispatch-toestand (point 4): no more
    wall-clock window in this message — the block persists until a later
    success receipt or an explicit --reopen-lane, and the message says so.
    """
    fc = receipt.get("failure_class")
    ts = receipt.get("timestamp") or "?"
    src = receipt.get("dispatch_id") or "?"
    readable = _readable_refusal_reason(receipt.get("failure_reason") or "")
    return (
        f"lane={provider_val!r} is a KNOWN-rejected fact: a receipt recorded "
        f"{fc} at {ts} (dispatch {src}) for the same provider, and no later "
        f"success receipt or explicit --reopen-lane {provider_val} has "
        f"cleared it since. Reason: {readable}. This block does NOT expire on "
        f"a timer — refusing to fire until the lane proves it recovered "
        f"(kimi: `kimi login`; deepseek/glm: check API key/credits) or an "
        f"operator runs --reopen-lane {provider_val}."
    )


def _record_provider_lane_exhausted(
    provider_val: str, receipt: dict, *, dispatch_id: str, state_dir: Path,
) -> None:
    """Best-effort: durable fact for a refused door fire (point 4, golf 1A) —
    same door-bookkeeping contract as _record_bookkeeping_failure: never
    raises, never blocks the door.
    """
    try:
        import dispatch_register  # noqa: PLC0415
        dispatch_register.append_event(
            _PROVIDER_LANE_EXHAUSTED_EVENT,
            dispatch_id=dispatch_id,
            extra={
                "provider": provider_val,
                "failure_class": receipt.get("failure_class"),
                "rejected_at": receipt.get("timestamp"),
                "source_dispatch_id": receipt.get("dispatch_id"),
            },
            state_dir=state_dir,
        )
    except Exception as exc:  # vnx-silent-except: fact recording is best-effort; door must never block on it
        logger.warning(
            "[dispatch_cli] provider_lane_exhausted fact-record failed provider=%s: %s",
            provider_val, exc,
        )


def _not_checkable_note(
    lane: str, provider_val: str, state_dir: Optional[Path]
) -> str:
    """Explicit, readable "not checkable" note for lanes with no live probe.

    Never silence: a lane without a cheap endpoint probe still says WHY. When
    the door supplied the ledger (state_dir), the note also says the ledger
    holds no recent rejection for it — it does not, or the ledger branch above
    would already have returned block=True.
    """
    return (
        f"[dispatch_cli] [reachability] lane={lane} provider={provider_val} — "
        f"NOT CHECKABLE via a live probe: this lane has no cheap /v1/models "
        f"endpoint (kimi is CLI-OAuth, codex/gemini are CLI-ephemeral, "
        f"glm-harness routes through a local proxy the door does not own). No "
        f"cheap pre-check exists for its token state; the ledger fact above is "
        f"its deterministic signal, and it shows no recent auth/quota rejection "
        f"for {provider_val}."
    )


def _claude_login_verdict() -> "ReachabilityVerdict":
    """Refuse a claude start on a login that is over (OI-3664); every doubt lets it start.

    Asked with the env the builder gets (the door's without the names the lane scrubs), so a
    key the builder never sees cannot make an ended login look good. The check is made anew at
    every start; a refused fire is booked by ``_record_login_refusal``.
    """
    import claude_login  # noqa: PLC0415

    env = claude_login.builder_env(os.environ)
    login = claude_login.read(env, now=datetime.now(timezone.utc))
    which = claude_login.login_name(env)
    renew = claude_login.renew_command(env)
    ends = login.ends_at.strftime("%Y-%m-%d %H:%M UTC") if login.ends_at else None
    if login.state in ("ended", "signed_out"):
        if login.state == "ended":
            what = f"{which} ended on {ends}"
        else:
            what = (f"no login is visible for {which} from here: it is signed out, or USER, PATH "
                    "or the keychain is missing in this environment" + (f" (end date {ends})" if ends else ""))
        return ReachabilityVerdict(
            block=True, code="claude-login-ended",
            reason=f"{what}. No builder is started. Renew it with: {renew}",
        )
    if login.state == "ending":
        note = f"[dispatch_cli] [WARN] {which} ends on {ends}. Renew it with: {renew}"
    elif login.state == "good":
        note = (f"[dispatch_cli] [reachability] lane=claude_headless — {which} is good, "
                + (f"end date {ends}." if ends else "the CLI gives no end date."))
    else:
        note = (f"[dispatch_cli] [reachability] lane=claude_headless — {which} not checkable: "
                f"{login.why}. The start goes on.")
    print(note, file=sys.stderr)
    return ReachabilityVerdict(block=False)


def _provider_switch_verdict(plan: "ExecutionPlan", *, project_id: Optional[str]) -> Optional[Reject]:
    """The provider switch at the door (provider-schakelaar B), or None when it allows.

    Decided for the dispatch's own project, on the dry-run and on the fire path alike,
    BEFORE ``_check_reachability``: a lane the operator switched off is neither probed nor
    booked, and the refusal is never a reachability fact (no known-rejected ledger entry,
    no ``provider_lane_exhausted`` event), so switching the family back on lets the next
    dispatch through at once. The detail names family, source, scope, who and why.
    """
    import provider_switch

    decision = provider_switch.decide(
        plan.provider.value, consumer="dispatch_cli.door", project_id=project_id,
    )
    if decision.allowed:
        return None
    return Reject("provider-disabled", decision.detail())


# The shape of every door refusal receipt (ADR-005): nothing was delivered and nothing was
# spent, whether the door refused a switched-off family or a start line it could not own.
_REFUSAL_RECEIPT_STATUS = "blocked"
_REFUSAL_RECEIPT_DELIVERY_STATE = "delivery_refused"


def _record_door_refusal_receipt(
    plan: "ExecutionPlan", spec: "DispatchSpec", *, state_dir: Path, error: str,
    failure_reason: Optional[str] = None, booked_as: str,
) -> None:
    """Book a door refusal of a fire as ONE ``receipt_kind="dispatch"`` receipt (ADR-005).

    The single writer both door refusals share, through the canonical dispatch-receipt writer
    (``governance_emit.emit_dispatch_receipt``), shaped like provider_dispatch's refusal: status
    ``blocked``, delivery_state ``delivery_refused``, nothing spent. ``error`` is what
    ``classify_failure_safe`` sees — the caller keeps it free of arbitrary provider/git text so
    the class stays deterministic — and ``failure_reason`` (default: the classified reason)
    is the operator-facing detail. A write failure is booked via ``_record_bookkeeping_failure``
    under ``booked_as``; the door refuses all the same, and ``TestIsolationGuardError`` is
    re-raised (OI-1079: a test must fail loudly, never be swallowed here).
    """
    from failure_classification import classify_failure_safe
    from governance_emit import emit_dispatch_receipt
    from vnx_paths import TestIsolationGuardError

    provider = plan.provider.value
    classified = classify_failure_safe(
        status=_REFUSAL_RECEIPT_STATUS, error=error, provider=provider,
        dispatch_id=plan.dispatch_id,
    )
    try:
        emit_dispatch_receipt(
            dispatch_id=plan.dispatch_id, terminal_id=plan.target_id, provider=provider,
            model=plan.model, pr_id=plan.pr_id, status=_REFUSAL_RECEIPT_STATUS, completion_pct=0,
            risk=0.0, findings=[], duration_seconds=0.0,
            token_usage={"input": 0, "output": 0, "cache_read": 0}, cost_usd=0.0,
            state_dir=state_dir, role=spec.role, receipt_kind="dispatch",
            deadline_seconds=plan.deadline_seconds,
            failure_reason=(
                failure_reason if failure_reason is not None
                else classified.get("failure_reason")),
            failure_class=classified.get("failure_class"),
            delivery_state=_REFUSAL_RECEIPT_DELIVERY_STATE,
            parent_dispatch=plan.parent_dispatch, task_class=plan.task_class,
            tier_from=plan.tier_from, tier_to=plan.tier_to,
        )
    except TestIsolationGuardError:  # vnx-silent-except: OI-1079 — must fail the test loudly, never swallowed here
        raise
    except Exception as exc:  # vnx-silent-except: recorded as door bookkeeping; the door still refuses the fire
        _record_bookkeeping_failure(booked_as, plan.dispatch_id, exc, state_dir=state_dir)


def _record_switch_refusal(
    plan: "ExecutionPlan", spec: "DispatchSpec", reject: Reject, *, state_dir: Path,
) -> None:
    """Book the door's provider-switch refusal of a fire as a dispatch receipt (ADR-005).

    Its failure_class comes from ``classify_failure_safe`` on the decision detail and is
    ``provider_switched_off``, never an auth/credit class: ``_recent_blocking_rejection`` does
    not read it as known-rejected, no lane cooldown or reachability record is written, and the
    refire guard passes over it, so the same dispatch fires once the family is back on.
    """
    _record_door_refusal_receipt(
        plan, spec, state_dir=state_dir, error=reject.reason,
        booked_as="provider_switch_refusal_receipt",
    )


def _record_login_refusal(
    plan: "ExecutionPlan", spec: "DispatchSpec", verdict: "ReachabilityVerdict", *, state_dir: Path,
) -> None:
    """Book a fire refused on an ended claude login (OI-3664); any other block is not booked here.

    Class ``login_ended``: the refire guard passes over this receipt, so the same dispatch_id
    fires once the login is renewed.
    """
    if verdict.code != "claude-login-ended":
        return
    from failure_classification import LOGIN_ENDED_PREFIX

    _record_door_refusal_receipt(
        plan, spec, state_dir=state_dir, error=f"{LOGIN_ENDED_PREFIX} {verdict.reason}",
        booked_as="claude_login_refusal_receipt",
    )


def _content_class_verdict(plan: "ExecutionPlan", *, project_id: Optional[str], observed: Any = None) -> Optional[Reject]:
    """Which provider may get this work (ADR-117). The envelope asks the same again on the final prompt."""
    from content_class import content_paths, work_refusal
    text, root, paths = None, None, []
    try:
        root, *paths = content_paths(plan.dispatch_paths)
        text = Path(plan.instruction_file).read_text(encoding="utf-8")
    except Exception as exc:  # ``text`` stays None, which refuses every outside provider
        logger.warning("[dispatch_cli] content check: input unreadable (%s)", type(exc).__name__)
    reason = work_refusal(plan.provider.value, text=text, project_id=project_id, project_root=root, paths=paths, observed=observed)
    return Reject("content-class-provider", reason) if reason is not None else None


def _lane_verdict(
    plan: "ExecutionPlan", spec: "DispatchSpec", *, project_id: Optional[str], state_dir: Path,
    dry_run: bool,
) -> Optional[Reject]:
    """The door's lane refusal, or None: the stash posture, the provider switch, then reachability.

    Before all of these ``_content_class_verdict`` checks the content, a refusal booked on a fire.
    OI-2588 first: a BUILD on a lane with no per-run way to refuse ``git stash`` is refused
    before anything else (``_stash_build_reject``), so the stash shared by every worktree of
    the repository is never at stake. It rides on this seam — the one the door already calls
    after ``compile_plan`` and before the permit, on the dry-run and the fire path alike —
    instead of inside ``run_dispatch``, because that function may not grow (its origin/main
    count is 195 and it must stay there). A lane the operator switched off is refused
    ``provider-disabled`` and never reaches ``_check_reachability``, so it is never probed and
    never becomes a reachability fact; on a fire that refusal is booked as a receipt
    (``_record_switch_refusal``), the dry-run writes nothing. A known-rejected lane is refused
    ``lane-known-rejected``; a claude login that is over is refused ``claude-login-ended``.
    """
    from content_observed import record_content_observed
    observed = None if dry_run else lambda cls, source: record_content_observed(
        state_dir, dispatch_id=plan.dispatch_id, project_id=project_id, provider=plan.provider.value, cls=cls, source=source)
    content_reject = _content_class_verdict(plan, project_id=project_id, observed=observed)
    if content_reject is not None:
        if not dry_run:
            _record_door_refusal_receipt(plan, spec, state_dir=state_dir, error=content_reject.reason,
                                         booked_as="content_class_refusal_receipt")
        return content_reject
    stash_reject = _stash_build_reject(spec, plan.provider.value)
    if stash_reject is not None:
        return stash_reject
    switch_reject = _provider_switch_verdict(plan, project_id=project_id)
    if switch_reject is not None:
        if not dry_run:
            _record_switch_refusal(plan, spec, switch_reject, state_dir=state_dir)
        return switch_reject
    reachability = _check_reachability(plan, spec, state_dir=state_dir)
    if reachability.block:
        if not dry_run:
            _record_login_refusal(plan, spec, reachability, state_dir=state_dir)
        return Reject(reachability.code, reachability.reason)
    return None


def _check_reachability(
    plan: "ExecutionPlan", spec: "DispatchSpec", *, state_dir: Optional[Path] = None
) -> "ReachabilityVerdict":
    """Verify the selected lane before work is handed out (OI-867, OI-1248).

    Runs on BOTH the dry-run and the real fire path, right after compile_plan
    and BEFORE the door commits to firing. Two signal sources, in order:

    1. The ledger fact (provider lanes only): a recent receipt with
       ``failure_class in {auth_rejected, credit_exhausted}`` for THIS provider
       is a KNOWN rejection — the exact class the 2026-08-16 kimi stampede died
       on (nine dispatches, one quota 403, eight minutes). A lane that is a
       known-rejected fact returns ``block=True`` so the door refuses to fire:
       the second dispatch that would die on the same error never gets a worker.

    2. A live endpoint probe (litellm:* / deepseek-harness): unchanged and still
       advisory — a connection hiccup is a WARN, never a refusal.

    The claude lane asks the CLI for its login (``_claude_login_verdict``). The other
    lanes (kimi/codex/gemini/glm-harness/local-gemma) print a "NOT CHECKABLE" note
    naming WHY no cheap pre-check exists, never a silent skip. Never raises: an absent/corrupt
    ledger or a probe failure degrades to the advisory WARN path, never a crash.
    """
    provider_val = plan.provider.value
    lane = plan.lane

    # ── 1. Ledger fact — the deterministic "known rejected" signal ──────────
    # Every provider lane gets this, including the ones with no endpoint probe
    # (kimi/codex/gemini/glm-harness): a recent auth/quota receipt for the SAME
    # provider is a fact, not a guess. Checked first so a known-dead lane is
    # refused before any probe or spawn work is spent on it.
    if lane == "provider" and state_dir is not None:
        receipt = _recent_blocking_rejection(provider_val, state_dir)
        if receipt is not None:
            # Point 4 (golf 1A): every refusal on this signal leaves a durable
            # provider_lane_exhausted fact — never only a printed line.
            _record_provider_lane_exhausted(
                provider_val, receipt, dispatch_id=spec.dispatch_id, state_dir=state_dir,
            )
            return ReachabilityVerdict(
                block=True,
                reason=_format_known_rejection(provider_val, receipt),
            )

    # ── litellm proxy lanes (litellm:deepseek, litellm:zai, litellm:moonshot) ──
    if lane == "provider" and (
        provider_val.startswith("litellm:")
        or provider_val in ("litellm",)
    ):
        _probe_litellm_proxy()
        return ReachabilityVerdict(block=False)

    # ── deepseek-harness lane ──
    if lane == "provider" and provider_val in (
        "deepseek-harness", "deepseek_harness",
    ):
        _probe_deepseek_api()
        return ReachabilityVerdict(block=False)

    if lane == "claude_headless":
        return _claude_login_verdict()

    # ── Every other lane — explicit "not checkable", never silence ─────────
    print(_not_checkable_note(lane, provider_val, state_dir), file=sys.stderr)
    return ReachabilityVerdict(block=False)


def _probe_litellm_proxy() -> None:
    """``_check_reachability``'s advisory litellm proxy probe: prints one OK/WARN line, never raises."""
    import urllib.request
    import urllib.error

    proxy_url = os.environ.get(
        "LITELLM_PROXY_BASE",
        "http://127.0.0.1:4141",
    )
    models_url = f"{proxy_url.rstrip('/')}/v1/models"
    # OI-893: the probe must carry the proxy's Authorization header — an
    # unauthenticated GET to an auth-gated /v1/models returns HTTP 401 by
    # construction, so the OK branch would be unreachable whenever the proxy
    # enforces a key. Add the header when LITELLM_API_KEY is present; when it
    # is absent, the 401 the proxy returns is genuine and is reported as
    # AUTH REJECTED with a "key not set" hint, never as an OK.
    litellm_key = os.environ.get("LITELLM_API_KEY", "").strip()
    try:
        req = urllib.request.Request(models_url)
        if litellm_key:
            req.add_header("Authorization", f"Bearer {litellm_key}")
        resp = urllib.request.urlopen(req, timeout=5)
        _report_litellm_models(resp, models_url)
    except urllib.error.HTTPError as exc:
        _warn_litellm_http_error(exc, models_url, litellm_key)
    except (urllib.error.URLError, OSError) as exc:
        print(
            f"[dispatch_cli] [WARN] litellm proxy unreachable at "
            f"{models_url} ({exc}). The lane may be down — dispatch will "
            f"likely fail.",
            file=sys.stderr,
        )


def _report_litellm_models(resp, models_url: str) -> None:
    """Read a litellm ``/v1/models`` response and print the OK or WARN line for its model list."""
    body = resp.read().decode("utf-8", errors="replace")
    # A 200 with an empty model list is suspicious but not a hard
    # failure — the proxy may be warming up.
    if resp.status == 200:
        try:
            data = json.loads(body)
            model_count = len(data.get("data", []))
            if model_count == 0:
                print(
                    f"[dispatch_cli] [WARN] litellm proxy returned 0 models "
                    f"from {models_url} — the lane may be stale. Evidence: "
                    f"empty model list.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[dispatch_cli] [reachability] litellm proxy OK: "
                    f"{model_count} models at {models_url}",
                    file=sys.stderr,
                )
        except json.JSONDecodeError:
            print(
                f"[dispatch_cli] [WARN] litellm proxy response is not valid "
                f"JSON from {models_url} — response: {body[:200]}",
                file=sys.stderr,
            )


def _warn_litellm_http_error(exc, models_url: str, litellm_key: str) -> None:
    """Print the WARN line for an HTTP error from the litellm proxy probe (auth or other status)."""
    status = exc.code
    body = ""
    try:
        body = exc.read().decode("utf-8", errors="replace")[:200]
    except Exception:  # vnx-silent-except: body read is best-effort; empty case caught by `body or str(exc)` below
        pass
    if status in (401, 403):
        if not litellm_key:
            auth_hint = (
                "LITELLM_API_KEY is not set — ANY dispatch on this "
                "lane will fail silently."
            )
        else:
            auth_hint = (
                "The proxy API key (LITELLM_API_KEY) is missing or "
                "invalid — ANY dispatch on this lane will fail silently."
            )
        print(
            f"[dispatch_cli] [WARN] litellm proxy AUTH REJECTED "
            f"(HTTP {status}) at {models_url}. Evidence: {body or str(exc)}. "
            f"{auth_hint}",
            file=sys.stderr,
        )
    else:
        print(
            f"[dispatch_cli] [WARN] litellm proxy returned HTTP {status} "
            f"from {models_url}. Evidence: {body or str(exc)}",
            file=sys.stderr,
        )


def _probe_deepseek_api() -> None:
    """``_check_reachability``'s advisory deepseek API probe: prints one OK/WARN line, never raises."""
    import urllib.request
    import urllib.error

    ds_url = "https://api.deepseek.com/v1/models"
    # OI-893: the probe must carry the API key. An unauthenticated GET to
    # api.deepseek.com/v1/models returns HTTP 401 by construction, so the
    # OK branch was unreachable. With DEEPSEEK_API_KEY set the probe now
    # exercises the same auth the lane uses; when it is absent the 401 is
    # genuine and is reported as AUTH REJECTED with a "key not set" hint.
    ds_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    try:
        req = urllib.request.Request(ds_url)
        if ds_key:
            req.add_header("Authorization", f"Bearer {ds_key}")
        urllib.request.urlopen(req, timeout=5)
        print(
            f"[dispatch_cli] [reachability] deepseek API OK: {ds_url}",
            file=sys.stderr,
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            if not ds_key:
                auth_hint = "DEEPSEEK_API_KEY is not set."
            elif exc.code == 403:
                auth_hint = "the API key is missing permissions."
            else:
                auth_hint = "the API key is missing, invalid, or expired."
            print(
                f"[dispatch_cli] [WARN] deepseek API AUTH REJECTED "
                f"(HTTP {exc.code}) at {ds_url}. {auth_hint}",
                file=sys.stderr,
            )
        else:
            print(
                f"[dispatch_cli] [WARN] deepseek API returned HTTP "
                f"{exc.code} from {ds_url}.",
                file=sys.stderr,
            )
    except (urllib.error.URLError, OSError) as exc:
        print(
            f"[dispatch_cli] [WARN] deepseek API unreachable at "
            f"{ds_url} ({exc}).",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# P1-#3: model pins from SSOT
# ---------------------------------------------------------------------------

_DEFAULT_MODEL_PINS: dict[str, ModelPin] = {
    # T0 falls back to the canonical opus-5-5 registry key (model-ssot-en-
    # ketenlink + dispatch-20260923-model-defaults-sonnet-opus55); the
    # provider_constraints.yaml t0-opus-only pin is the live SSOT and overrides
    # this when readable.
    "T0": ModelPin(model="opus-5-5", semantics="floor"),
    # Build workers default to sonnet (dispatch-20260923-model-defaults-sonnet-
    # opus55): sonnet is the standing default; kimi-k3 was a temporary fallback
    # while the sonnet quota was exhausted. `default` semantics = advisory, a
    # spec that carries its own model always wins over the pin.
    "T1": ModelPin(model="sonnet", semantics="default"),
    "T2": ModelPin(model="sonnet", semantics="default"),
    "T3": ModelPin(model="sonnet", semantics="default"),
}

# worker-claude-override (escape-hatch-worker-claude, 2026-07-23): gated, audited
# operator escape-hatch that routes ONE build-worker dispatch back to claude via
# the headless lane. Since dispatch-20260923-model-defaults-sonnet-opus55 the
# build-worker default is sonnet (workers-kimi-pinned, pin_semantics=default),
# so a claude-lane build-worker dispatch with no explicit model now resolves to
# sonnet and passes on its own — the override is no longer needed for that path.
# The override is kept (harmless, audited) for any future pin that would otherwise
# coerce a claude build-worker dispatch. ALL of these must hold or the default
# route stands unchanged:
#   1. VNX_OVERRIDE_WORKER_CLAUDE=1 (explicit env override, per-dispatch)
#   2. VNX_OVERRIDE_WORKER_CLAUDE_REASON non-empty (audit; inert + blocking refusal without it)
#   3. spec.provider is explicitly claude
#   4. spec.target_slot is a build worker (T1/T2/T3)
_BUILD_WORKER_SLOTS = frozenset({"T1", "T2", "T3"})
WORKER_CLAUDE_OVERRIDE_ENV = "VNX_OVERRIDE_WORKER_CLAUDE"
WORKER_CLAUDE_OVERRIDE_REASON_ENV = "VNX_OVERRIDE_WORKER_CLAUDE_REASON"


_KNOWN_PIN_SEMANTICS = frozenset({"floor", "default"})


def _load_model_pins_from_yaml() -> dict[str, ModelPin]:
    """Load T0/T1/T2/T3 model pins (with pin semantics) from provider_constraints.yaml SSOT.

    Read/parse failures (missing file, invalid YAML, unsupported schema version) are NOT
    silently swallowed: they are logged loudly and fall back to _DEFAULT_MODEL_PINS, which
    itself carries explicit semantics — the fallback reproduces the intended pin state, it
    never silently softens it (dispatch_cli-part of OI-826).

    An unrecognized `pin_semantics` value on a present constraint is a config-authoring
    error, not a read failure, and is a categorically different case: it is NEVER silently
    interpreted as `floor` or `default` and is NOT caught here — it propagates so the
    dispatch fails loud (caught by run_dispatch's outer runtime-error handler).
    """
    yaml_path = _LIB_DIR / "providers" / "provider_constraints.yaml"
    try:
        import yaml  # noqa: PLC0415
        with yaml_path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except Exception as exc:
        logger.error(
            "[dispatch_cli] model-pins YAML unreadable at %s (%s) — falling back to "
            "_DEFAULT_MODEL_PINS",
            yaml_path, exc,
        )
        return dict(_DEFAULT_MODEL_PINS)

    if not isinstance(data, dict) or data.get("version") != 1:
        logger.error(
            "[dispatch_cli] model-pins YAML at %s has a missing/unsupported version "
            "(expected 1) — falling back to _DEFAULT_MODEL_PINS",
            yaml_path,
        )
        return dict(_DEFAULT_MODEL_PINS)

    pins: dict[str, ModelPin] = {}
    for constraint in (data.get("constraints") or []):
        cid = str(constraint.get("id", ""))
        required = constraint.get("required_route") or {}
        model = required.get("model")
        if not model:
            continue
        # Missing pin_semantics on a present constraint reads as "floor" — a
        # not-yet-migrated constraint must never silently soften.
        semantics = constraint.get("pin_semantics", "floor")
        if semantics not in _KNOWN_PIN_SEMANTICS:
            raise ValueError(
                f"provider_constraints.yaml constraint {cid!r} has unknown "
                f"pin_semantics {semantics!r} (expected 'floor' or 'default')"
            )
        pin = ModelPin(model=str(model), semantics=semantics)
        if cid == "t0-opus-only":
            pins["T0"] = pin
        elif cid == "workers-kimi-pinned":
            for slot in ("T1", "T2", "T3"):
                pins[slot] = pin
    return {**_DEFAULT_MODEL_PINS, **pins}


# ---------------------------------------------------------------------------
# P0-2: staging binding check helpers
# ---------------------------------------------------------------------------

# Mirrors _DISPATCH_ID_RE from staging_validator.py
import re as _re
_PENDING_ID_RE = _re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$')


def _check_pending_root_anchor_verdict(data_dir: Path) -> Optional[ConstraintVerdict]:
    """Return BLOCKING ConstraintVerdict if dispatches/pending escapes the data root.

    P0-2: the binding/existence checks resolve bundle paths *relative to* the
    pending root. If `dispatches` or `pending` is a symlink that hops outside the
    trusted data_dir, an external bundle resolves "inside" the (escaped) pending
    root and every downstream containment check passes — fail-OPEN. Anchor the
    pending root first: its fully-resolved path must stay under the resolved
    data_dir, else refuse to promote. Returns None on pass.

    PR-4d trust boundary: this anchor protects against symlinks PLANTED INSIDE the
    trusted data root (a dispatch-controlled `dispatches`/`dispatches/pending`
    that escapes it). The data root ITSELF is trusted operator config (see
    _resolve_data_dir) and is intentionally not rejected for being a symlink.
    """
    try:
        data_root = data_dir.resolve()
        pending_root = (data_dir / "dispatches" / "pending").resolve()
    except (ValueError, OSError) as exc:
        return ConstraintVerdict(
            code="ADR-006-untrusted-root",
            severity="blocking",
            message=f"pending root resolution failed: {exc}",
        )
    if not pending_root.is_relative_to(data_root):
        return ConstraintVerdict(
            code="ADR-006-untrusted-root",
            severity="blocking",
            message=(
                f"dispatches/pending escapes the trusted data root: resolved "
                f"{pending_root} is not under {data_root} — refusing to promote"
            ),
        )
    return None


def _check_staging_binding_verdict(
    spec_file: Path,
    instruction_file: Path,
    *,
    data_dir: Path,
    staging_id: str,
) -> Optional[ConstraintVerdict]:
    """Return BLOCKING ConstraintVerdict if spec_file or instruction_file escape the bundle.

    Follows symlinks via resolve() so symlink escapes are caught. Returns None on pass.

    P0-2: the bundle dir is anchored under the resolved data root before the
    per-file containment checks, so a symlinked `staging_id` (or any symlink in
    the pending path) that resolves outside the data root is rejected rather than
    silently trusted.
    """
    try:
        data_root = data_dir.resolve()
        bundle_dir = (data_dir / "dispatches" / "pending" / staging_id).resolve()
        if not bundle_dir.is_relative_to(data_root):
            return ConstraintVerdict(
                code="ADR-006-untrusted-root",
                severity="blocking",
                message=(
                    f"bundle pending/{staging_id}/ escapes the trusted data root: "
                    f"resolved {bundle_dir} is not under {data_root}"
                ),
            )
        sf_resolved = spec_file.resolve()
        if not sf_resolved.is_relative_to(bundle_dir):
            return ConstraintVerdict(
                code="ADR-006-binding",
                severity="blocking",
                message=(
                    f"spec_file is not inside bundle pending/{staging_id}/: "
                    f"got {sf_resolved}"
                ),
            )
        if_resolved = instruction_file.resolve()
        if not if_resolved.is_relative_to(bundle_dir):
            return ConstraintVerdict(
                code="ADR-006-binding",
                severity="blocking",
                message=(
                    f"instruction_file is not inside bundle pending/{staging_id}/: "
                    f"got {if_resolved}"
                ),
            )
    except (ValueError, OSError) as exc:
        return ConstraintVerdict(
            code="ADR-006-binding",
            severity="blocking",
            message=f"staging binding path resolution failed: {exc}",
        )
    return None


# ---------------------------------------------------------------------------
# TL-D1 — track_id door validation + persistence
#
# Structural link dispatch -> track, validated at the door (fail-closed on an
# invalid/nonexistent/done track_id) and staged advisory->required on absence
# via VNX_REQUIRE_DISPATCH_TRACK (mirrors the wiring_gate.py VNX_WIRING_GATE_REQUIRED
# shadow/blocking staging pattern). Tracks live in the same runtime_coordination.db
# as the dispatches table (schemas/migrations/0022_track_layer.sql).
# ---------------------------------------------------------------------------

_TRACKS_DB_FILENAME = "runtime_coordination.db"

_NO_TRACK_ESCAPE_RE = _re.compile(r"^no-track:.+$")
_CODE_GENERATION = "01_code_generation"


def _tracks_db_path(state_dir: Path) -> Path:
    return state_dir / _TRACKS_DB_FILENAME


def _has_col(conn, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})"))


def _has_no_track_escape(tags: "tuple[str, ...]") -> bool:
    return any(_NO_TRACK_ESCAPE_RE.match(t) for t in tags)


def _lookup_track_phase(db_path: Path, track_id: str, project_id: str) -> Optional[str]:
    """Return the track's phase for (track_id, project_id), or None if no such track.

    Read-only URI connection: a missing DB file raises immediately rather than
    silently creating an empty one. Caller degrades any exception to a WARN
    verdict (fail-open on tracks-DB unavailability; never crash the door).
    """
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    try:
        row = conn.execute(
            "SELECT phase FROM tracks WHERE track_id = ? AND project_id = ?",
            (track_id, project_id),
        ).fetchone()
        return row[0] if row is not None else None
    finally:
        conn.close()


def _plan_gate_verdict(code: str, message: str, mode: str, waived: list, *, light: bool = False) -> ConstraintVerdict:
    """One P3 finding, the same code in every mode: blocking in required, else a warn. The override
    counts only with a reason (rule 6), which goes into the waived entry; without one: override_no_reason."""
    import plan_gate_enforcement as pge
    overridden = pge.override_active()
    reason = pge.override_reason() if overridden else ""
    if overridden and not reason:
        code, message = pge.OVERRIDE_NO_REASON, (
            f"VNX_OVERRIDE_PLAN_GATE=1 without {pge.OVERRIDE_REASON_ENV} does not count; {code}: {message}")
    if light or mode != "required":
        tail = "a light track is never refused" if light else "required would refuse this dispatch"
        return ConstraintVerdict(code=code, severity="warn",
                                 message=f"{message} (VNX_PLAN_GATE_ENFORCE={mode}; {tail})")
    if overridden and reason:
        waived.append(dict(feature="plan_gate", key="VNX_OVERRIDE_PLAN_GATE", value="1",
                           source="override", reason=code, override_reason=reason))
        return ConstraintVerdict(code=code, severity="warn", override_applied=True,
                                 message=f"{message} (operator override applied: {reason})")
    return ConstraintVerdict(code=code, severity="blocking", message=message)


def _dispatch_feature_mode(spec, waived_guarantees) -> "tuple[str, Optional[str]]":
    """The plan-gate mode and, when it was unknown or unreadable, why it reads as required (rule 4)."""
    import optional_features as of
    import plan_gate_enforcement as pge
    if waived_guarantees is None:
        return pge.enforce_mode_closed()
    taken = of.snapshot(spec.project_id, project_root=Path(os.environ.get("PROJECT_ROOT") or _resolve_repo_root()),
                        plan_gate_closed=True)
    waived_guarantees.extend(of.waived_guarantees(spec.project_id, snapshot=taken))
    state = taken[of.PLAN_GATE]
    return state.value, pge.refused_mode_as_required(state.conflict) if state.conflict else None


_RUN_GATE = "Run `vnx horizon plan-gate run {t} --doc <plan-doc>`"
_PLAN_GATE_MESSAGES = {
    "plan-gate-unresolved": "plan-first gate unresolved. " + _RUN_GATE,
    "plan_gate_scope_unknown": "plan_scope unreadable (read as architecture), no resolved gate. " + _RUN_GATE,
    "plan_gate_blocker_missing": "no OI-PLAN and no resolved plan-gate record. " + _RUN_GATE,
    "plan_gate_evidence_unsupported": "the tracks DB has no plan-gate schema (track_open_items.resolved_at)",
}


def _linked_plan_gate_verdict(spec, track_id: str, db_path: Path, mode: str, waived: list):
    """P3 rules 1-3 for a live linked track (plan section 3): the shared read in plan_gate_enforcement."""
    import plan_gate_enforcement as pge
    try:
        facts = pge.track_plan_facts(db_path, track_id, spec.project_id)
    except Exception as exc:  # broad on purpose: every read failure is rule 3 on a track read as architecture
        return _plan_gate_verdict(pge.EVIDENCE_UNREADABLE,
                                  f"track_id={track_id!r}: {exc}; retry the plan-gate read", mode, waived)
    code = pge.track_rule_code(facts)
    if code is None or (code in (pge.SCOPE_UNKNOWN, pge.BLOCKER_MISSING) and not _spec_is_writing(spec)):
        return None
    message = f"track_id={track_id!r} ({facts.scope}): " + _PLAN_GATE_MESSAGES[code].format(t=track_id)
    return _plan_gate_verdict(code, message, mode, waived, light=facts.scope != "architecture")


def _effective_task_class(spec, instruction_text: Optional[str]) -> str:
    """The task class of a dispatch, for rule 5 and for the booked row: the declared one, else the
    classifier's. No text or a classifier error reads as 01_code_generation, the class rule 5 refuses."""
    declared = (spec.task_class or "").strip()
    if declared:
        return declared
    if instruction_text is None:
        return _CODE_GENERATION
    try:
        from smart_router import classify_task
        return classify_task(instruction_text, spec.role)
    except Exception as exc:  # broad on purpose: closed on doubt, and the cause is logged
        logger.warning("[dispatch_cli] dispatch=%s: task classifier failed (%s: %s); read as %s",
                       spec.dispatch_id, type(exc).__name__, exc, _CODE_GENERATION)
        return _CODE_GENERATION


def _unlinked_plan_gate_verdict(spec, mode: str, waived: list, instruction_text: Optional[str]):
    """P3 rule 5 (P10): a writing dispatch without track_id whose effective task class, declared or
    derived from the instruction, is 01_code_generation is refused.
    A 'no-track:<reason>' tag lets it through: logged here, and recorded in the waived entry by the caller."""
    import plan_gate_enforcement as pge
    if (mode == "off" or not _spec_is_writing(spec)
            or _effective_task_class(spec, instruction_text) != _CODE_GENERATION):
        return None
    if _has_no_track_escape(spec.tags):
        logger.info("[dispatch_cli] dispatch=%s: no-track escape applied to new functionality (tags=%r)",
                    spec.dispatch_id, spec.tags)
        return None
    fix = f"link this {_CODE_GENERATION} dispatch to one, or tag it 'no-track:<reason>'"
    if not (spec.task_class or "").strip():
        fix = (f"this dispatch declares no task_class and the door reads it as {_CODE_GENERATION}; "
               "link it to a track, declare the right task_class, or tag it 'no-track:<reason>'")
    return _plan_gate_verdict(pge.TRACK_UNLINKED, f"new functionality needs a track: {fix}", mode, waived)


def _enforce_unknown_verdict(verdict, why: Optional[str]):
    """Rule 4: an unknown or unreadable mode was read as required; the verdict says so under its own code.
    A blocking verdict that is not the plan gate's (bad-track-link, track-required) keeps its code."""
    import plan_gate_enforcement as pge
    if why is None:
        return verdict
    if verdict is None:
        return ConstraintVerdict(code=pge.ENFORCE_UNKNOWN, severity="warn", message=f"VNX_PLAN_GATE_ENFORCE: {why}")
    if verdict.severity == "blocking" and not verdict.code.startswith(("plan_gate", "plan-gate")):
        return verdict
    return dataclasses.replace(verdict, code=pge.ENFORCE_UNKNOWN,
                               message=f"VNX_PLAN_GATE_ENFORCE: {why}. {verdict.code}: {verdict.message}")


def _check_track_link_verdict(
    spec: DispatchSpec, *, state_dir: Path, waived_guarantees=None, instruction_text: Optional[str] = None,
) -> Optional[ConstraintVerdict]:
    """Validate spec.track_id at the door.

    - track_id present, references a nonexistent or already-done track -> blocking Reject
      (the tag-vs-link mistake becomes impossible).
    - live track, tracks DB unavailable, or new functionality without a track -> the P3
      plan-gate rules: blocking under required, WARN with the same code under advisory.
      instruction_text (the validated text) gives the class when the spec declares none;
      without it an undeclared class reads as new functionality.
    - track_id absent -> staged advisory (VNX_REQUIRE_DISPATCH_TRACK OFF, default) WARN,
      or required (ON) blocking Reject unless tags carries a 'no-track:<reason>' escape.
    """
    import optional_features as of
    waived = waived_guarantees if waived_guarantees is not None else []
    try:
        mode, why = _dispatch_feature_mode(spec, waived_guarantees)
    except of.OptionalFeatureRefused as exc:  # another feature (ci, branch protection) refused
        return ConstraintVerdict(code=exc.code, severity="blocking", message=str(exc))
    track_id = (spec.track_id or "").strip()
    if track_id:
        return _enforce_unknown_verdict(_linked_track_verdict(spec, track_id, mode, waived, state_dir=state_dir), why)
    source = next((t for t in spec.tags if _NO_TRACK_ESCAPE_RE.match(t)), "track_unlinked")
    waived.append(dict(feature="plan_gate", key="track_id", value="none", source=source,
                       guarantee="this build hangs on no plan"))
    staged = _staged_track_requirement(spec)
    if staged is not None and staged.severity == "blocking":
        return staged
    return _enforce_unknown_verdict(_unlinked_plan_gate_verdict(spec, mode, waived, instruction_text) or staged, why)


def _linked_track_verdict(spec, track_id: str, mode: str, waived: list, *, state_dir: Path):
    """The track-link check (TL-D1) and, for a live track, the plan-gate rules."""
    import plan_gate_enforcement as _pge
    db_path = _tracks_db_path(state_dir)
    try:
        phase = _lookup_track_phase(db_path, track_id, spec.project_id)
    except Exception as exc:  # broad on purpose: an unreadable tracks DB is rule 3, never a pass
        if mode == "off":
            return ConstraintVerdict(code="tracks-db-unavailable", severity="warn",
                message=f"tracks DB unavailable ({exc}); cannot verify track_id={track_id!r}, degrading to warn")
        return _plan_gate_verdict(_pge.EVIDENCE_UNREADABLE,
                                  f"track_id={track_id!r}: {exc}; retry the tracks DB read", mode, waived)
    if phase is None or phase == "done":
        return ConstraintVerdict(code="bad-track-link", severity="blocking",
            message=f"track_id={track_id!r} does not reference an existing live track "
                    f"for project_id={spec.project_id!r} (phase={phase!r})")
    if mode == "off":
        return None
    return _linked_plan_gate_verdict(spec, track_id, db_path, mode, waived)


def _staged_track_requirement(spec) -> Optional[ConstraintVerdict]:
    """VNX_REQUIRE_DISPATCH_TRACK for a dispatch without track_id: WARN when off, else Reject unless escaped."""
    import config_runtime
    if not config_runtime.get_bool("VNX_REQUIRE_DISPATCH_TRACK"):
        return ConstraintVerdict(
            code="track_unlinked",
            severity="warn",
            message="dispatch has no track_id (VNX_REQUIRE_DISPATCH_TRACK is OFF; advisory-only)",
        )
    if _has_no_track_escape(spec.tags):
        logger.info(
            "[dispatch_cli] dispatch=%s: no-track escape applied (tags=%r)",
            spec.dispatch_id, spec.tags,
        )
        return None
    return ConstraintVerdict(
        code="track-required",
        severity="blocking",
        message=(
            "VNX_REQUIRE_DISPATCH_TRACK=1 requires a track_id; add a tags entry "
            "'no-track:<reason>' to opt out for a genuinely exploratory dispatch"
        ),
    )


def _record_bookkeeping_failure(
    site: str, dispatch_id: str, exc: Exception, *, state_dir: Path,
) -> None:
    """Turn a swallowed door-bookkeeping exception into a durable, per-site FACT.

    dispatch-20260903-deur-boekhouding-luid / OI-1617: five door bookkeeping
    steps (``_persist_dispatch_row``, ``_register_gate_obligation``,
    ``_persist_track_id``, the checkout-lag resolution, the scout pre-pass) are
    all correctly ``except Exception`` — bookkeeping must never block the door,
    that contract stands — but each one only called ``logger.debug(...)`` on
    the caught exception. Measured on this process: the root logger carries no
    handlers and ``dispatch_cli``'s own logger has no handler either, so a
    ``.debug()`` call is discarded before it reaches any sink. That is exactly
    what happened on 2026-09-03 to dispatch ``20260903-oi1614-guard-contract``:
    ``_register_gate_obligation`` failed silently, the gate had already PASSed
    with valid evidence on the correct head-sha, and the door answered "NOT
    READY — no review-gate obligation declared" with zero trace of why
    (OI-1617).

    The fix is not "stop swallowing" — a bookkeeping failure must still never
    block the door. The fix is that swallowing now leaves a FACT: a
    ``door_bookkeeping_failed`` event appended to ``dispatch_register.ndjson``,
    the same ledger the register readers (``dispatch_register.read_events``,
    ``backfill_pr_merged_receipts.py``) already scan — a consumer that is
    ALREADY running, not a new file nobody opens. ``site`` makes each of the
    five (or a future sixth) call sites distinguishable in that ledger; "iets
    ging mis in de deur" would be too coarse to act on.

    OI-1617 part 2: two more independent sinks were added alongside the
    register-event above. First, a literal line written directly to
    ``sys.stderr`` — never routed through ``logger.warning`` alone, because
    this process's root logger carries no handler and a WARNING only reaches
    stderr via Python's fragile lastResort handler (silenced the moment any
    handler is attached to the root logger, e.g. pytest's ``caplog``).
    Second, the same ``door_bookkeeping_failed`` fact is ALSO appended to
    ``t0_receipts.ndjson`` (the actual receipt ledger, via the canonical
    ``append_receipt`` path) — ``dispatch_register.ndjson`` has few readers
    (``build_t0_state.py`` stopped exposing it in D8); the receipt ledger is
    what every other receipt reader already scans.

    Never raises: recording the failure must never itself become a second,
    worse failure. ``dispatch_register.append_event`` already swallows
    everything internally and returns False on any failure, so the try/except
    here only guards the ``import`` itself. The one exception is
    ``TestIsolationGuardError`` (OI-1079) — the same re-raise contract every
    other ``dispatch_register.append_event`` call site in this file already
    honors (see the register-emit and route-decision persist sites below):
    a test that lost its isolation must fail loudly, never be swallowed here.
    The same re-raise contract applies to the ``append_receipt`` write below.
    """
    logger.warning(
        "[dispatch_cli] door bookkeeping failed site=%s dispatch=%s: %s",
        site, dispatch_id, exc,
    )
    # OI-1617 part 2: a direct stderr line, independent of logger handler
    # configuration — see the docstring above for why logger.warning() alone
    # is not a reliable stderr sink.
    print(
        f"[dispatch_cli] door bookkeeping failed site={site} dispatch={dispatch_id}: {exc}",
        file=sys.stderr,
    )
    from vnx_paths import TestIsolationGuardError  # noqa: PLC0415
    try:
        import dispatch_register  # noqa: PLC0415
        dispatch_register.append_event(
            "door_bookkeeping_failed",
            dispatch_id=dispatch_id,
            extra={"site": site, "error": f"{type(exc).__name__}: {exc}"},
            state_dir=state_dir,
        )
    except TestIsolationGuardError:  # vnx-silent-except: OI-1079 — must fail the test loudly, never swallowed here
        raise
    except Exception:  # vnx-silent-except: recording the failure must never raise a second, worse one
        logger.warning(
            "[dispatch_cli] door bookkeeping failure-record itself failed site=%s dispatch=%s",
            site, dispatch_id,
        )

    try:
        # append_receipt lives in scripts/, and the door is started with only
        # scripts/lib on sys.path (bin/vnx dispatch), so without this the import
        # failed and the receipt-ledger copy of this fact was never written
        # (OI-2022, same guard as dispatch_govern.ensure_receipt). Appended, not
        # inserted at 0: seven module stems exist in both scripts/ and
        # scripts/lib (orphan_sweep, cost_tracker, ...), and the door's own
        # scripts/lib copies must keep resolving first for the rest of this process.
        if _SCRIPTS_DIR not in sys.path:
            sys.path.append(_SCRIPTS_DIR)
        from append_receipt import append_receipt_payload  # noqa: PLC0415
        append_receipt_payload(
            {
                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "event_type": "door_bookkeeping_failed",
                "source": "dispatch_cli",
                "dispatch_id": dispatch_id,
                "site": site,
                "error": f"{type(exc).__name__}: {exc}",
            },
            receipts_file=str(state_dir / "t0_receipts.ndjson"),
            cache_window_seconds=0,
            skip_enrichment=True,
        )
    except TestIsolationGuardError:  # vnx-silent-except: OI-1079 — must fail the test loudly, never swallowed here
        raise
    except Exception:  # vnx-silent-except: recording the failure must never raise a second, worse one
        logger.warning(
            "[dispatch_cli] door bookkeeping failure-record (receipt ledger) itself failed site=%s dispatch=%s",
            site, dispatch_id,
        )


#: A refired row in one of these states walks through ``recovered`` into a new claim
#: (OI-1814). Both have ``recovered`` as an allowed successor in DISPATCH_TRANSITIONS.
_REFIRE_RECOVERABLE_STATES = frozenset({"failed_delivery", "timed_out"})


def _recover_for_refire(conn, row: dict, refire_reason: Optional[str], *, project_id: str) -> None:
    """OI-1814/OI-2482: move a refired row out of a recoverable failure to ``recovered``.

    Without this the claim below met a ``failed_delivery``/``timed_out`` row, was
    refused as an idempotent no-op, and every owner hop after it was refused too:
    the attempt ran and landed, the row stayed on the failure of the attempt before.
    Only an explicit ``--refire`` reason walks the row; a row in any other state
    (first fire, in flight, terminal) is left to the claim exactly as before.
    Uses the register API in the caller's transaction, so the walk and the claim
    commit together or not at all. Same scope as that claim: ``register_dispatch``
    has already refused a row registered under another project.
    """
    reason = (refire_reason or "").strip()
    if not reason or row.get("state") not in _REFIRE_RECOVERABLE_STATES:
        return
    _rc_transition_dispatch(
        conn, dispatch_id=row["dispatch_id"], to_state="recovered", actor="door",
        reason=f"door refire of a {row['state']} row as a new attempt: {reason}",
        metadata={"refire_reason": reason, "recovered_from": row["state"]},
        project_id=project_id,
    )


_CLAIM_LOCK_ATTEMPTS = 4
_CLAIM_LOCK_BACKOFF = (0.25, 0.5, 1.0)
_CLAIM_SLEEP = time.sleep  # injectable: tests swap it so they do not wait


def _is_lock_error(exc: Exception) -> bool:
    """True only for a sqlite ``OperationalError`` that says the DB is locked or busy."""
    import sqlite3 as _sqlite3
    if not isinstance(exc, _sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "database is locked" in msg or "database is busy" in msg


def _persist_dispatch_row(
    spec: DispatchSpec,
    *,
    state_dir: Path,
    worker_claude_override_reason: Optional[str] = None,
    refire_reason: Optional[str] = None,
) -> Optional[str]:
    """Run ``_persist_dispatch_row_once``, retrying a locked claim (OI-2754).

    A ``database is locked``/``database is busy`` at the claim (a concurrent fire wave)
    retries the whole register-and-claim unit from scratch, at most
    ``_CLAIM_LOCK_ATTEMPTS`` times with ``_CLAIM_LOCK_BACKOFF`` sleeps; the one
    ``door_bookkeeping_failed`` fact after the last failure names the attempt count.

    A row left by a refused start gets the door's own recovery reason (OI-3829, OI-1814).
    """
    if not (refire_reason or "").strip():
        code = _refused_before_start(spec.dispatch_id, state_dir=state_dir, project_id=spec.project_id)
        if code is not None:
            refire_reason = f"earlier start refused before the start line: {code}"
    for attempt in range(1, _CLAIM_LOCK_ATTEMPTS + 1):
        try:
            return _persist_dispatch_row_once(
                spec, state_dir=state_dir, refire_reason=refire_reason,
                worker_claude_override_reason=worker_claude_override_reason,
            )
        except Exception as exc:  # vnx-silent-except: a lock error is retried, then recorded as one fact; anything else is re-raised
            if not _is_lock_error(exc):
                raise
            if attempt < _CLAIM_LOCK_ATTEMPTS:
                _CLAIM_SLEEP(_CLAIM_LOCK_BACKOFF[attempt - 1])
                continue
            _record_bookkeeping_failure(
                "_persist_dispatch_row", spec.dispatch_id,
                type(exc)(f"{exc} (after {attempt} attempts)"), state_dir=state_dir,
            )
    return None


def _persist_dispatch_row_once(
    spec: DispatchSpec,
    *,
    state_dir: Path,
    worker_claude_override_reason: Optional[str] = None,
    refire_reason: Optional[str] = None,
) -> Optional[str]:
    """Best-effort: create the dispatches tracker row for a door-accepted
    dispatch AND drive it through the EXISTING dispatch state machine
    (runtime_state_machine.register_dispatch / transition_dispatch, reached
    via the runtime_coordination facade) — point 3, golf 1A
    (dispatch-20260904-deur-bezit-dispatch-toestand).

    The door is the single entry point for dispatches, yet historically never
    wrote a row to dispatches (runtime_coordination.db) via the real state
    machine — only the deliverable layer (planning_cli.py, `dlv-` ids) did,
    and this function's own predecessor used a raw ad-hoc INSERT that parked
    every row at state='proposed' FOREVER (no transition ever moved it),
    losing dispatch_attempts entirely. Three consumers read this table for
    door dispatches and only need the row to EXIST with the right fields —
    none of them require state='proposed' specifically:

    1. ``_persist_track_id`` (UPDATE-only) — track linkage, symptom TL-D1;
    2. ``dispatch_outcome_classifier.reconcile_all_dispatch_outcomes`` — reads
       the dispatch-id population plus ``state``/``track``/``created_at`` here;
    3. ``receipt_provenance._link_pr_to_track`` — reads ``track_id`` by
       ``dispatch_id`` for the TL-D2 tracks.pr_ref auto-propagation on merge.

    Called from run_dispatch AFTER validation + plan compile and BEFORE the lane
    choice, so rejected dispatches never get a row and in-flight dispatches are
    visible to live queries.

    Registers at 'queued' (register_dispatch's own default) then immediately
    self-claims to 'claimed' inside the SAME connection/commit, so no other
    reader (e.g. the elastic pool's claim_next_queued_dispatch, which keys on
    state='queued') ever observes this row sitting in 'queued' — the door
    executes synchronously, it does not hand the row to an async claimer.
    terminal_id is deliberately left None on the dispatches row itself:
    door-fired dispatches (headless / provider lanes) do
    not hold a T1/T2/T3 terminal lease, and
    runtime_supervisor._detect_ghost_dispatches skips any active dispatch row
    with no terminal_id — leaving it None keeps this wiring from ever
    misfiring that blocking anomaly.

    target_slot and worker_claude_override_reason (OI-943: so the audit trail
    can distinguish ported from unported claude dispatches) are no longer
    dedicated ALTER-TABLE columns — register_dispatch's signature has no
    per-column extension point, only a generic ``metadata`` dict — so both
    fold into ``metadata_json`` instead. Confirmed safe: nothing else in the
    repo reads ``dispatches.target_slot`` or
    ``dispatches.worker_claude_override_reason`` as a SQL column (grepped);
    the only other consumer of the override reason is an unrelated in-memory
    field on RuntimeSnapshot/dispatch_plan.

    Idempotent, but NOT via a second existence check: register_dispatch()
    itself already returns the existing row unmodified when dispatch_id is
    already registered (ADR-007 composite key). A retry / fix-forward /
    operator --refire of the SAME dispatch_id then hits the claim transition
    against a row already past 'queued' (possibly already terminal) —
    InvalidTransitionError/InvalidStateError is caught locally as an
    EXPECTED idempotent no-op (no second row, no forced re-claim, no
    bookkeeping-failure fact — this is not a bug), and this call returns None
    (no attempt tracking for that particular re-fire; the dispatch itself
    still runs for real). The one exception is a ``--refire`` of a row in
    ``failed_delivery``/``timed_out``: ``_recover_for_refire`` first walks it
    to ``recovered``, so the claim is a real new attempt (OI-1814).
    Every OTHER failure (missing/locked DB, schema
    error, etc.) is a genuine bookkeeping failure: never raises, records a
    durable ``door_bookkeeping_failed`` fact via _record_bookkeeping_failure,
    and returns None — tracker bookkeeping must never block the door.

    One register-and-claim unit; a locked/busy DB is re-raised for the retrying
    ``_persist_dispatch_row`` (OI-2754), every other failure is recorded here.

    Returns the new dispatch_attempts row's attempt_id on success, else None.
    """
    try:
        _rc_init_schema(state_dir)
        with _rc_get_connection(state_dir) as conn:
            row = _rc_register_dispatch(
                conn,
                dispatch_id=spec.dispatch_id,
                project_id=spec.project_id,
                terminal_id=None,
                track=(spec.track_id or None),
                priority="P2",
                pr_ref=None,
                gate=(spec.gate or None),
                bundle_path=None,
                metadata={
                    "target_slot": spec.target_slot,
                    "worker_claude_override_reason": worker_claude_override_reason,
                },
                actor="door",
            )
            _recover_for_refire(conn, row, refire_reason, project_id=spec.project_id)
            try:
                _rc_transition_dispatch(
                    conn,
                    dispatch_id=spec.dispatch_id,
                    to_state="claimed",
                    actor="door",
                    reason="door executes synchronously (single-entry dispatch)",
                    metadata={"target_slot": spec.target_slot},
                    project_id=spec.project_id,
                )
            except (_RcInvalidTransitionError, _RcInvalidStateError):
                # Expected idempotent no-op — see docstring. Not a bookkeeping
                # failure: no fact recorded, the door keeps going without
                # door-owned attempt tracking for this particular re-fire.
                conn.commit()
                return None
            new_count = _rc_increment_attempt_count(conn, spec.dispatch_id)
            attempt_row = _rc_create_attempt(
                conn,
                dispatch_id=spec.dispatch_id,
                project_id=spec.project_id,
                terminal_id=spec.target_slot,
                attempt_number=new_count,
                metadata={"worker_claude_override_reason": worker_claude_override_reason},
                actor="door",
            )
            conn.commit()
            return attempt_row["attempt_id"]
    except Exception as exc:  # vnx-silent-except: dispatch-row persistence is best-effort; door must never block on a tracker-row write failure
        if _is_lock_error(exc):
            raise
        _record_bookkeeping_failure(
            "_persist_dispatch_row", spec.dispatch_id, exc, state_dir=state_dir,
        )
        return None


def _spec_is_writing(spec: DispatchSpec) -> bool:
    """True when the dispatch writes files or produces a PR.

    A dispatch is "writing" (review-gate required) when it grants write access
    on any dispatch_path (WRITE/READ_WRITE/CREATE — see
    ``dispatch_spec.write_paths``), OR declares a ``pr_id`` (it will produce a
    PR), OR the worker role itself may write (Edit allowed). The third arm
    closes the empty-dispatch_paths leak: ``resolve_dispatch_write_scope``
    treats an empty dispatch_paths as "no narrowing" (full write scope), so a
    build role dispatched with no declared paths is still writing. Only a
    genuinely read-only role (Edit denied, READ-only/no paths, no pr_id) runs
    without a gate.
    """
    if spec.pr_id:
        return True
    if write_paths(spec.dispatch_paths):
        return True
    return role_grants_write(spec.role)


# OI-2588 (follow-up of OI-1447): provider lanes that CAN build through the door
# but have no per-run mechanism to refuse the shared `git stash`.
#
# gemini is the only such lane. `codex exec` (0.164.0) has no command denylist
# and no per-run rules-file flag; its execpolicy `.rules` are loaded from
# $CODEX_HOME or the project only (`codex exec --help` -> `--ignore-rules`), and
# the workspace-write sandbox that would block a write to the shared .git common
# dir equally blocks the commit/push a build worker must deliver. Codex is
# nevertheless left un-refused: it is the live availability fallback
# (wave7_models.yaml routing.tier_map tier-zero/tier-low -> openai/gpt-5.5 lane
# provider), so refusing it would break a routing default — recorded for T0 in
# docs/operations/WORKER_LANE_STASH_POSTURE.md.
#
# A build on gemini is refused here, before the permit and the spawn, unless the
# operator names the lane deliberately with the override env. The gate run
# (gemini_review) does not pass through the door, so it is unaffected.
STASH_UNGUARDED_BUILD_LANES = frozenset({"gemini"})
STASH_BUILD_OVERRIDE_ENV = "VNX_OVERRIDE_STASH_BUILD_LANE"
STASH_BUILD_REFUSAL_CODE = "stash-unrefused-build-lane"


def _stash_build_reject(
    spec: DispatchSpec,
    provider_value: str,
    *,
    override: Optional[bool] = None,
) -> Optional[Reject]:
    """Refuse a BUILD on a lane with no per-run deny for `git stash` (OI-2588).

    ``refs/stash`` belongs to the repository, not to a worktree, so every dispatch
    worktree shares ONE stash and a drop/clear/pop of the wrong entry is
    irreversible outside the worker's isolation boundary (OI-1447). The claude
    lanes carry ``--disallowedTools`` and the kimi lane a PreToolUse hook; the
    gemini CLI has neither a command denylist nor a per-run rules file, so a build
    worker on that lane could clear the shared stash.

    Only a writing dispatch (``_spec_is_writing``) is affected: a read-only review
    dispatch on gemini never mutates the stash and stays allowed. ``override``
    is the operator's explicit escape hatch; when None it is read from
    ``STASH_BUILD_OVERRIDE_ENV``. Returns None when the lane is fine, the
    dispatch does not write, or the override is set.
    """
    if provider_value not in STASH_UNGUARDED_BUILD_LANES:
        return None
    if not _spec_is_writing(spec):
        return None
    if override is None:
        override = os.environ.get(STASH_BUILD_OVERRIDE_ENV, "0").strip().lower() in (
            "1", "true", "yes", "on",
        )
    if override:
        return None
    return Reject(
        STASH_BUILD_REFUSAL_CODE,
        f"provider {provider_value!r} can build but has no per-run way to refuse "
        "`git stash` (OI-1447): refs/stash is shared by every worktree of the "
        "repository, so a drop/clear/pop escapes the worker's isolation boundary. "
        "The gemini CLI exposes no command denylist or per-run rules file. "
        "Dispatch this build on a lane with a deny (claude/kimi), or set "
        f"{STASH_BUILD_OVERRIDE_ENV}=1 to accept the risk deliberately.",
    )


def _register_gate_obligation(
    spec: DispatchSpec, *, state_dir: Path,
) -> Optional[ConstraintVerdict]:
    """Register the review-gate obligation for a door-accepted dispatch.

    OI-876/OI-881: before this hook, ``spec.gate`` was read exactly once (by
    ``load_spec``) and then never consumed — a dispatch could declare
    ``gate=codex_gate`` and produce zero request/result records while looking
    identical to one whose gate ran. The obligation record (one JSON file per
    dispatch under ``state/review_gates/obligations/``) is what
    ``scripts/gate_obligation_runner.py`` fulfils and what the producer
    freshness monitor asserts per gate key: declaration without evidence
    becomes visible instead of silent.

    dispatch-20260816-gate-never-skippable: the old silent ``return`` on an
    empty gate is gone. A read-only dispatch may carry no gate, but "no gate"
    is now written as an explicit, countable no-gate obligation
    (``gate_obligations.register_no_gate_obligation``) instead of leaving zero
    trace. A writing dispatch with an empty gate never reaches here — the door
    refuses it earlier (see the gate-required reject in ``run_dispatch``).

    dispatch-20260906-a3-obligation-loud / OI-1617: the gate-bearing branch
    (``gate`` non-empty) is no longer best-effort. Before this, EVERY
    exception here — including ``register_obligation`` itself failing — was
    swallowed and the fire proceeded with no obligation on record. That is
    the exact 2026-09-03 incident (OI-1617): ``_register_gate_obligation``
    failed silently, the gate later PASSed on real evidence, and the door
    still answered "NOT READY — no review-gate obligation declared" with no
    trace of why. A registration failure on the gate-bearing route is
    returned as a BLOCKING ``ConstraintVerdict`` instead, so ``run_dispatch``
    refuses the fire rather than let an unreviewed or untraceable dispatch
    through. The failure is still recorded via ``_record_bookkeeping_failure``
    (stderr + both ledgers) before the verdict is returned, so the refusal
    itself is never silent either.

    The no-gate branch (read-only dispatch, ``gate`` empty) keeps the
    original best-effort contract: recording "no gate was required" is
    housekeeping, not a review obligation — a failure there still only
    records a fact and lets the dispatch proceed, same as
    ``_persist_dispatch_row``.
    """
    gate = (spec.gate or "").strip()

    if not gate:
        try:
            from gate_obligations import (
                pr_number_from_pr_id,
                register_no_gate_obligation,
            )
            register_no_gate_obligation(
                state_dir,
                dispatch_id=spec.dispatch_id,
                project_id=spec.project_id,
                pr_number=pr_number_from_pr_id(spec.pr_id),
                pr_id=spec.pr_id,
                reason="no_gate_declared",
                reason_detail=(
                    "read-only dispatch (no write-scope dispatch_paths, no pr_id) "
                    "— no review gate required"
                ),
            )
        except Exception as exc:  # vnx-silent-except: the no-gate record is housekeeping, not a review obligation — bookkeeping must never block the door
            _record_bookkeeping_failure(
                "_register_gate_obligation", spec.dispatch_id, exc, state_dir=state_dir,
            )
        return None

    try:
        from gate_obligations import (
            pr_number_from_pr_id,
            register_obligation,
        )
        # OI-1462: stamp what THIS process (the eiser) resolved for the
        # gate-requirement flags at registration time, so a fulfiller running
        # later in a different environment can be checked against it
        # (gate_obligations.check_gate_requirement_mismatch) instead of the
        # two sides silently disagreeing. A capture FAILURE is a distinct,
        # loud state (status="failed") -- never collapsed into "never
        # attempted" (None), which would blind check_gate_requirement_mismatch
        # to exactly the broken-read scenario OI-1462 exists to catch. This
        # inner capture stays best-effort/non-blocking on purpose: it
        # annotates the obligation, it does not gate whether one gets
        # registered.
        try:
            import config_runtime
            gate_requirement_resolution = {
                "status": "captured",
                "flags": {"VNX_CI_GATE_REQUIRED": config_runtime.get_bool("VNX_CI_GATE_REQUIRED")},
                "error": None,
            }
        except Exception as exc:  # vnx-silent-except: obligation registration must never block the door on a config-read failure; the failure is captured as an explicit, loud "failed" state below, never swallowed silently
            logger.warning(
                "[dispatch_cli] gate_requirement_resolution capture failed for dispatch=%s: %s",
                spec.dispatch_id, exc,
            )
            gate_requirement_resolution = {
                "status": "failed",
                "flags": None,
                "error": f"{type(exc).__name__}: {exc}",
            }
        register_obligation(
            state_dir,
            dispatch_id=spec.dispatch_id,
            gate=gate,
            project_id=spec.project_id,
            pr_number=pr_number_from_pr_id(spec.pr_id),
            pr_id=spec.pr_id,
            gate_requirement_resolution=gate_requirement_resolution,
        )
    except Exception as exc:
        _record_bookkeeping_failure(
            "_register_gate_obligation", spec.dispatch_id, exc, state_dir=state_dir,
        )
        return ConstraintVerdict(
            code="gate-obligation-registration-failed",
            severity="blocking",
            message=(
                f"dispatch={spec.dispatch_id!r} gate={gate!r}: the review-gate "
                f"obligation could not be registered ({type(exc).__name__}: {exc}). "
                "Firing without a registered obligation reproduces OI-1617 (a "
                "gate can PASS on real evidence while the door still answers "
                "\"no review-gate obligation declared\", with no trace of why); "
                "refusing to fire rather than risk an unreviewed or untraceable "
                "dispatch. Fix the underlying failure and refire."
            ),
        )
    return None


def _persist_track_id(spec: DispatchSpec, *, state_dir: Path) -> None:
    """Best-effort: attach spec.track_id to an EXISTING dispatches row (UPDATE-only).

    Never INSERTs — row creation is the door's job (``_persist_dispatch_row``,
    invoked earlier in run_dispatch, right after validation + plan compile).
    When that row exists this UPDATE stamps the value onto the SAME ``track``
    column ``_persist_dispatch_row`` already writes at registration (schema
    since migration 0022, schemas/migrations/0022_track_layer.sql) — never a
    second column or a second name (OI-1632: this function used to lazily
    ALTER TABLE a separate ``track_id`` column that registration never wrote
    and receipt_provenance/gate_findings_bridge never agreed on either, so the
    UPDATE below and every reader of it silently talked past registration).
    D2 treats an absent/None track as a no-op, so a dispatch whose row could
    not be created (e.g. no runtime_coordination.db yet) is a safe, anticipated
    case here, not a partial failure. Never raises.
    """
    track_id = (spec.track_id or "").strip()
    if not track_id:
        return
    db_path = _tracks_db_path(state_dir)
    if not db_path.exists():
        return
    import sqlite3 as _sqlite3
    try:
        conn = _sqlite3.connect(str(db_path), timeout=10.0)
        try:
            if not _has_col(conn, "dispatches", "track"):
                return
            conn.execute(
                "UPDATE dispatches SET track = ? WHERE dispatch_id = ? AND project_id = ?",
                (track_id, spec.dispatch_id, spec.project_id),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # vnx-silent-except: track linkage is best-effort; door must never block on it
        _record_bookkeeping_failure(
            "_persist_track_id", spec.dispatch_id, exc, state_dir=state_dir,
        )


def _seed_missing_plan_blocker(spec: DispatchSpec, *, state_dir: Path) -> None:
    """Seed ``OI-PLAN-<track>`` when this build dispatch is on a stored architecture track that has
    no OI-PLAN row of any status. The track's scope never moves here (P10).

    Best-effort like the rest of the door's bookkeeping: a failure is recorded
    (``_record_bookkeeping_failure``) and never blocks the fire; the next fire tries again.
    """
    track_id = (spec.track_id or "").strip()
    if not track_id or not _spec_is_writing(spec):
        return
    if not _tracks_db_path(state_dir).exists():
        return
    try:
        import plan_scope

        change = plan_scope.ensure_plan_blocker(state_dir, track_id, spec.project_id)
        if change is not None:
            print(f"[dispatch_cli] {change.line()}. The dispatch continues.", file=sys.stderr)
    except Exception as exc:  # vnx-silent-except: the seed is best-effort bookkeeping; the failure is recorded
        _record_bookkeeping_failure(
            "_seed_missing_plan_blocker", spec.dispatch_id, exc, state_dir=state_dir,
        )


def _door_track_bookkeeping(spec: DispatchSpec, *, state_dir: Path) -> None:
    """The door's track bookkeeping on a real fire: the track link, then a missing plan blocker."""
    _persist_track_id(spec, state_dir=state_dir)
    _seed_missing_plan_blocker(spec, state_dir=state_dir)


# ---------------------------------------------------------------------------
# build_runtime_snapshot — all I/O lives here
# ---------------------------------------------------------------------------

def _sub_provider_for(provider_value: str) -> Optional[str]:
    if provider_value.startswith("litellm:"):
        return provider_value.split(":", 1)[1].split(":", 1)[0] or None
    if provider_value == "deepseek-harness":
        return "deepseek"
    if provider_value == "glm-harness":
        # sub=zai lets a future glm-specific constraint match forbidden_route.provider=zai;
        # the distinct harness via (below) is what clears zai-via-openrouter-only AND
        # glm-via-harness-only (mirrors the deepseek-harness sub=deepseek/keyed-via pattern).
        return "zai"
    return None


def _via_for_provider(provider_value: str, sub_provider: Optional[str]) -> Optional[str]:
    via_per_sub = {
        "deepseek": "litellm",
        "moonshot": "moonshot",
        "openrouter": "openrouter",
        "zai": "openrouter",
    }
    if provider_value.startswith("litellm:") or provider_value == "litellm":
        return via_per_sub.get(sub_provider or "", "litellm")
    if provider_value == "deepseek-harness":
        return "claude_harness_keyed"
    if provider_value == "glm-harness":
        # Distinct harness via (NOT plain "openrouter"): the claude CLI pointed at the local
        # :4141 litellm proxy → OpenRouter. Clears zai-via-openrouter-only (via != direct) AND
        # glm-via-harness-only (via not in [openrouter, litellm]); plain litellm:zai (via=openrouter)
        # stays blocked. Must match provider_dispatch._constraint_via_for_provider for glm-harness.
        return "claude_harness_openrouter"
    if provider_value in ("claude", "codex", "gemini", "kimi"):
        return "cli"
    if provider_value == "local-gemma":
        return "local"
    return None


def _discover_valid_roles(agents_dir: Path) -> frozenset[str]:
    """Return the set of role names that exist in the agents/ registry.

    A role is valid when ``<agents_dir>/<role>/CLAUDE.md`` exists — the same role
    file the worker loads as its profile. Missing or unreadable registry → EMPTY
    set, so compile_plan's OI-921 membership check rejects every role (fail-closed):
    an undiscoverable registry must never silently accept an arbitrary role string.
    Unreadable is decided by an explicit stat, never by ``is_dir``/``is_file``,
    because those hide the error from Python 3.14 on.
    """
    try:
        if not _stat.S_ISDIR(os.stat(agents_dir).st_mode):
            return frozenset()
        return _registry_role_names(agents_dir)
    except (FileNotFoundError, NotADirectoryError):
        return frozenset()
    except OSError:
        return frozenset()


def _discover_valid_task_classes(
    recommendations_path: Optional[Path] = None,
) -> frozenset[str]:
    """Return the closed task_class vocabulary from routing_recommendations.yaml.

    OI-1756: mirrors _discover_valid_roles's fail-closed convention exactly — an
    unreadable/malformed routing_recommendations.yaml returns EMPTY, so
    compile_plan's task_class membership check rejects every EXPLICIT task_class
    (a dispatch that declares no task_class at all is unaffected; the check only
    fires on a non-empty string). Never a second hardcoded Python list of class
    names here — smart_router.valid_task_classes() is the single reader of
    routing_by_task's keys.

    Fix-forward (dispatch-20260917-oi1756-fixforward): unlike _discover_valid_roles
    (which takes agents_dir as a parameter), this used to reach for
    smart_router._RECOMMENDATIONS_PATH as a module-global. `smart_router` and
    `lib.smart_router` are two distinct module objects (different sys.path entry
    points) with independent globals — a test that monkeypatches one identity's
    `_RECOMMENDATIONS_PATH` has no effect on the other, so behaviour depended on
    which identity happened to be imported elsewhere in the same test run (green
    solo, red under a full sweep). Taking the path as a parameter — exactly
    _discover_valid_roles's own pattern — makes the caller's identity irrelevant.
    Behaviour with no argument is unchanged: `valid_task_classes(None)` reads
    smart_router's own default `_RECOMMENDATIONS_PATH`.
    """
    try:
        from smart_router import valid_task_classes as _valid_task_classes  # noqa: PLC0415
        return _valid_task_classes(recommendations_path)
    except Exception:  # vnx-silent-except: registry discovery must never crash the door; empty set fails closed
        return frozenset()


def _resolve_router_pre_validate(spec: DispatchSpec) -> "Optional[DoorRouteResult]":
    """Run the smart router on a DispatchSpec BEFORE validate().

    OI-962: the router must resolve provider+model BEFORE validate() tests
    the result against constraints.  When the spec carries provider=AUTO
    (including the empty/None→auto bridge alias), this reads the instruction
    file and consults the tier-routing engine.

    Returns a DoorRouteResult carrying (provider, model, route_reason) when the
    router has a recommendation, or a decline_reason (+ tier when the
    classifier ran) when routing should be skipped (T0, router disabled,
    classifier error). Returns None on an unexpected error outside the router
    (e.g. an unreadable instruction file).

    Fail-open for the classifier and other unexpected errors — but fail-loud for
    registry drift (ADR-036 §2): a RegistryLookupError (unknown provider/model)
    propagates so the door rejects instead of silently falling back to CLAUDE.

    ``dispatch_id`` is passed through so the router's decision ledger (OI-1494)
    can tie a record back to the dispatch it describes, and so the staging
    canary buckets on the dispatch's stable identity rather than on its content.
    This is the router's only production call site: a decision made here that is
    not written down is not observable anywhere else.
    """
    try:
        from providers.smart_router.door_routing import resolve_door_route  # noqa: PLC0415
        from providers.provider_registry import RegistryLookupError  # noqa: PLC0415

        # Read instruction text (same logic as validate Rule 5 — the file
        # has already passed staging validation so this is a cheap re-read).
        ifile = spec.instruction_file
        instruction_text = ifile.read_text(encoding="utf-8")

        file_paths = [str(dp.path) for dp in spec.dispatch_paths]
        # Provider-schakelaar B: the router decides lane availability (the operator's
        # provider switch included) for the dispatch's own project, not the door process's.
        router_env = dict(os.environ)
        if spec.project_id:
            router_env["VNX_PROJECT_ID"] = spec.project_id
        return resolve_door_route(
            spec_provider=spec.provider,
            spec_model=spec.model,
            target_slot=spec.target_slot,
            instruction_text=instruction_text,
            file_paths=file_paths,
            env=router_env,
            dispatch_id=spec.dispatch_id,
        )
    except RegistryLookupError:
        # ADR-036 §2: unknown provider/model is drift, not a routing bug — the
        # door must reject loudly rather than fall back to the default lane.
        raise
    except Exception as exc:
        logger.warning(
            "smart-router pre-validate: router call failed, dispatch "
            "falls through to default lane (fail-open). Error: %s",
            exc,
            exc_info=True,
        )
        return None


# OI-1187: tier-aware fallback for a router decline. Keys are the canonical
# cost_tier constants (TIER_HIGH / TIER_MID) kept as literals here because
# dispatch_cli avoids a module-level import of the smart_router package (the
# router is imported lazily inside _resolve_router_pre_validate). A tier-high
# decline must land on opus-5 (equal class), never silently on sonnet.
_TIER_FALLBACK_MODEL: dict[str, str] = {
    "tier-high": "opus-5",
    "tier-mid": "sonnet-5",
}


def _tier_aware_fallback_model(tier: Optional[str], spec_model: Optional[str]) -> str:
    """Pick the claude-lane fallback model when the router declines to route.

    An explicit spec.model always wins. Otherwise the fallback is tier-aware:
    a tier-high dispatch the classifier could not route lands on opus-5 (equal
    class) and tier-mid on sonnet-5, never silently a class down (OI-1187).
    A tier the classifier did not determine (None) keeps the historical
    "sonnet" last resort.
    """
    if spec_model:
        return spec_model
    if tier:
        return _TIER_FALLBACK_MODEL.get(tier, "sonnet")
    return "sonnet"


def _resolve_gate_via_router(vspec: ValidatedSpec) -> "tuple[ValidatedSpec, Optional[str]]":
    """Fill the spec's review-gate from the router when the spec is silent.

    Punt 7 (gate-weight-by-variant): the router derives a ``governance_variant``
    from the change (dispatch_paths + task_class) and maps it to a gate weight,
    so a docs dispatch and a dispatch-door rewrite no longer land on the same
    gate because one author chose it. An explicit gate on the spec always wins
    (worker-provider-free-choice, pin_semantics=default: the router fills in,
    it never overrides).

    Returns (vspec, gate_reason): a rebuilt ValidatedSpec carrying the filled
    gate (or the original when the spec already declared one), and a trace
    string for the dry-run output / receipt; never a bare None when the router
    ran. Fail-open for an ordinary derivation bug: the original vspec is
    returned unchanged with the gate left empty (today's baseline), logged at
    WARNING. NOT fail-open for ReviewGateConfigError: an unreadable
    VNX_DEFAULT_REVIEW_STACK is re-raised so the caller refuses the dispatch by
    name (see _primary_review_gate) — a broken config must never be answered
    with a hardcoded gate, which is the mismatch this guards against.
    """
    spec = vspec.spec
    if (spec.gate or "").strip():
        return vspec, None

    # ReviewGateConfigError is imported at module top from dispatch_spec, not
    # from smart_router: the except clause below and the caller's both need it
    # bound even when this import fails, and a failed import must fail open.
    try:
        from smart_router import resolve_gate  # noqa: PLC0415
    except Exception as exc:
        logger.warning(
            "smart-router import failed, gate left empty (fail-open): %s",
            exc,
            exc_info=True,
        )
        return vspec, None

    try:
        resolution = resolve_gate(
            explicit_gate=spec.gate,
            dispatch_paths=[str(dp.path) for dp in spec.dispatch_paths],
            task_class=spec.task_class,
            irreversible=spec.irreversible,
        )
    except ReviewGateConfigError:
        raise
    except Exception as exc:
        logger.warning(
            "smart-router gate resolution failed, gate left empty (fail-open): %s",
            exc,
            exc_info=True,
        )
        return vspec, None

    new_spec = dataclasses.replace(spec, gate=resolution.gate)
    new_vspec = dataclasses.replace(vspec, spec=new_spec)
    return new_vspec, f"smart-router:{resolution.reason}"


def main_checkout_lag(project_root: Path, *, ref: str = "origin/main") -> Optional[int]:
    """Number of commits the checkout at *project_root* is behind *ref*.

    OI-1214: the door builds every dispatch from the consumer's local main
    checkout; when that lags ``origin/main``, a post-merge verification runs the
    OLD code and reports a false negative. This returns the count — a NUMBER, not
    a boolean — so the door can log "3 commits behind" instead of "out of date".

    ``git rev-list --count HEAD..<ref>`` counts commits reachable from *ref* but
    not from HEAD (exactly "behind"). Returns None when the distance cannot be
    determined (not a git repo, no ``origin`` remote, or *ref* not yet fetched),
    so "0" always means a genuinely current checkout and "unknown" is never
    silently read as "up to date". Never raises.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(project_root), "rev-list", "--count", f"HEAD..{ref}"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    try:
        return int(out.stdout.strip())
    except ValueError:
        return None


def _post_merge_verification_lag_verdict(lag: int) -> ConstraintVerdict:
    """Fail-closed refusal for a post-merge-verification dispatch on a stale checkout.

    The message names the CONSEQUENCE (this verification would measure the old
    code and return a false negative) and the exact command that fixes it, rather
    than only stating the fact that the checkout lags.
    """
    return ConstraintVerdict(
        code="post-merge-verification-stale-checkout",
        severity="blocking",
        message=(
            f"dispatch is a post-merge verification but the local main checkout is "
            f"{lag} commit(s) behind origin/main — this verification would measure "
            f"the old code and report a false negative. Bring the checkout current "
            f"first: `git pull --ff-only` (or `git fetch origin && git merge "
            f"--ff-only origin/main`)"
        ),
    )


def _log_checkout_lag(spec: DispatchSpec, lag: Optional[int]) -> None:
    """Log the local-checkout lag at every dispatch as a NUMBER, never a flag.

    OI-1214: "3 commits behind" is actionable; "out of date" is not. A lag of 0
    (current) and a lag > 0 are both logged; only an unresolvable ref logs the
    honest "unknown" state, which callers must not read as "up to date".
    """
    if lag is None:
        logger.info(
            "[dispatch_cli] dispatch=%s: local main checkout behind origin/main: "
            "unknown (origin/main not resolvable — not a git repo or no origin remote)",
            spec.dispatch_id,
        )
    elif lag == 0:
        logger.info(
            "[dispatch_cli] dispatch=%s: local main checkout is 0 commits behind origin/main",
            spec.dispatch_id,
        )
    else:
        logger.warning(
            "[dispatch_cli] dispatch=%s: local main checkout is %d commits behind origin/main",
            spec.dispatch_id,
            lag,
        )


# ---------------------------------------------------------------------------
# golf 2A (dispatch/20260904-deur-leest-stopcondities) — the door reads T0's
# autonomous-chain stop-conditions (stop_conditions.py, PR #1754) before every
# fire and refuses fail-closed on a TRIGGERED result.
#
# Design decisions, made explicit here rather than left implicit in the code:
#
# 1. LIVE measurement, not a halt.json read. stop_conditions.py's own module
#    docstring says wiring is "calling it from the dispatch door" — it never
#    prescribes reading its output artifact. halt.json is written ONLY on a
#    trigger and is NEVER auto-cleared (write_halt_file's docstring: "Recovery
#    ... is a deliberate, separate action"), so treating a present halt.json
#    as the door's OWN gating signal would mean a single historical trigger
#    blocks every dispatch forever with no code path that ever re-measures
#    reality — worse than doing nothing, because it would look like
#    governance while actually being a permanent, indiscriminate lockout with
#    no relation to current state. This mirrors the file's OWN established
#    precedent: _check_reachability reads the ledger LIVE on every fire
#    (mirrors merge_preflight_ci_check._capture) rather than trusting a
#    cached fact — that is what "fail-closed" means everywhere else in this
#    module.
#
# 2. Only CheckStatus.TRIGGERED is ever grounds to refuse. stop_conditions.py's
#    own module docstring is explicit: "a caller that only checks
#    status == CheckStatus.TRIGGERED before proceeding is correct by
#    construction: unmeasurable is silently NOT a green light." Refusing on
#    UNMEASURABLE would make the door fail-CLOSED on measurement noise, not on
#    a real condition — fragility wearing governance's clothes, not
#    fail-closed.
#
# 3. Only TWO of the four TRIGGERED check_ids are BLOCKING; the other two are
#    WARN-only. Found the hard way, not designed up front: PR #1757's own CI
#    run (job 100996619247, 2026-09-04) turned every pre-existing dispatch
#    test red with `[dispatch_cli] REJECT [stop-conditions-triggered]:
#    ... gh_auth_dead: gh is niet geauthenticeerd ... You are not logged into
#    any GitHub hosts.` — ALL 65 occurrences in that job's log were
#    gh_auth_dead; zero were provider_exhausted/repeated_gate_failure_cause
#    (confirmed by grepping the full log, not a sample). The state_dir
#    threading itself was NOT the bug: check_provider_exhausted and
#    check_repeated_gate_failure_cause are resolved against the exact
#    `state_dir` this call passes in (stop_conditions.run_all_checks reads
#    `resolved_state_dir / "t0_receipts.ndjson"` / `.../review_gates/results`
#    ONLY when state_dir is given — never a fallback lookup), and
#    tests/conftest.py's autouse module fixture already pins
#    VNX_DATA_DIR/VNX_DATA_DIR_EXPLICIT to an isolated tmp dir for the whole
#    suite, so those two checks were correctly isolated in CI the whole time.
#    check_gh_auth_dead is structurally different: it takes NO state_dir or
#    project_root parameter at all (stop_conditions.py, out of this dispatch's
#    file scope to change) — it always inspects the literal `gh` CLI login
#    state of whatever process happens to invoke it. On the CI runner that is
#    a fact about the test job's own subprocess environment, not about this
#    project or its operator; nothing distinguishes that from a genuine
#    operator gh-auth outage. check_main_ci_red is the same shape one layer
#    down: it takes a project_root but no state_dir, and this call never
#    passed one, so it falls back to _default_project_root()'s CWD-based git
#    resolution — the actual on-disk repo, not any test's tmp dir; it makes a
#    real `gh run list` network call against the real project's real main
#    branch, same live-network-in-a-hot-path problem, just not what tripped
#    this specific CI run.
#    _STOP_CONDITIONS_BLOCKING_CHECK_IDS below is exactly the two checks that
#    ARE resolved against the state_dir THIS call passes in — a durable,
#    reproducible fact about this project's own dispatch history, the same
#    shape _check_reachability's ledger-based known-rejected-fact already
#    blocks on. main_ci_red/gh_auth_dead are still measured and surfaced
#    loudly (a real operator-facing signal — see the WARN print below), just
#    never blocking and never persisted to halt.json on their own: blocking
#    the door's fail-closed behavior on whichever incidental environment
#    happens to invoke it is not what a durable governance fact should mean.
#
# 4. The escape hatch mirrors --refire's shape (a mandatory REASON threaded
#    through run_dispatch, logged via logger.warning), not --reopen-lane's
#    durable ledger-event shape. --reopen-lane durably clears ONE provider's
#    exhaustion fact, which self-re-arms cleanly against a NEW receipt that
#    postdates the reopen (_lane_reopened_after's since_ts comparison). The
#    two blocking-eligible causes here (provider-exhaustion, E6) have no
#    single evidence timestamp to compare a durable override against without
#    risking a stale override from one incident silently covering a later,
#    unrelated one. A per-fire reason forces the operator to consciously
#    re-affirm the override on every dispatch while the condition is still
#    live — safer for a global gate than a durable toggle.
#
# 5. halt.json is written ONLY on an ACTUAL non-dry-run fire that hits a
#    blocking-eligible trigger — never by the measurement itself (never
#    passed write_halt=True to run_all_checks; write_halt_file is called
#    directly, once, exactly at that one point). A dry-run is a preview: it
#    must produce zero durable side effects, same as every other dry-run
#    check in this module. This also means the overwhelming majority of the
#    existing dispatch-test suite — which fires for real (dry_run=False, with
#    _execute_claude_headless/subprocess spawn mocked out) but triggers nothing in
#    stop_conditions at all in their own isolated tmp state_dir — never
#    touches halt.json either: the write is gated on there being a REAL
#    blocking-eligible trigger to record, which for those tests there never
#    is. Only a test that deliberately manufactures such a trigger (this
#    file's own gate tests) exercises the write, which is exactly the tests
#    that should.
# ---------------------------------------------------------------------------

# See point 3 above for the full reasoning and the CI evidence this is based on.
# morning round D1b (ADR-095): morning_pause is a state_dir-scoped project fact too, so it blocks.
_STOP_CONDITIONS_BLOCKING_CHECK_IDS = frozenset({"provider_exhausted", "repeated_gate_failure_cause", "morning_pause"})

# 6. OI-1694: a blocking-eligible TRIGGERED check still measures BROADLY (see
#    point 1 — run_all_checks never filters), but no longer refuses on the
#    bare fact that SOMETHING somewhere is exhausted/repeating: it refuses
#    only when the entity that fired (a provider, a gate) is RELEVANT to
#    THIS dispatch's own provider/gate. Relevance is computed by
#    _resolve_stop_conditions_scope + stop_conditions.ledger_label_is_relevant
#    and is deliberately inverted to fail closed: a TRIGGERED sub-result
#    blocks UNLESS it can be POSITIVELY proven unrelated (a known label
#    outside this dispatch's alias set, or a gate name that is not this
#    dispatch's own gate). An undeterminable scope (spec.provider == AUTO,
#    or a gate absent from stop_conditions.GATE_LEDGER_PROVIDERS) is NOT a
#    proven-unrelated scope — _resolve_stop_conditions_scope returns
#    (None, None) for those and the door falls back to the pre-OI-1694 wide
#    blocking behavior. A scoped-out TRIGGERED sub-result is never silently
#    dropped: it is folded into the same WARN-only reporting path as
#    main_ci_red/gh_auth_dead below, annotated with why it did not block.


def _resolve_stop_conditions_scope(spec: DispatchSpec) -> "tuple[Optional[Set[str]], Optional[Set[str]]]":
    """Compute this dispatch's (relevant_spec_providers, relevant_gates)
    stop-conditions scope, or (None, None) when the scope cannot be
    determined at all — which must fall back to unscoped/broad blocking
    (see point 6 above): ``spec.provider == Provider.AUTO`` (not yet
    resolved to a real provider), an empty ``spec.gate``, or a gate outside
    stop_conditions.GATE_LEDGER_PROVIDERS (e.g. a legacy phase sentinel).
    """
    from stop_conditions import GATE_LEDGER_PROVIDERS  # noqa: PLC0415

    if spec.provider == Provider.AUTO:
        return None, None
    gate_name = (spec.gate or "").strip()
    if not gate_name or gate_name not in GATE_LEDGER_PROVIDERS:
        return None, None
    relevant_spec_providers = {spec.provider.value} | set(GATE_LEDGER_PROVIDERS[gate_name])
    relevant_gates = {gate_name}
    return relevant_spec_providers, relevant_gates


# R1 (track review-stopregel-en-lichte-stoelen): the reason of a dispatch-door
# --override-b3, carried in this process's env the way the worker-claude override
# is (the door runs one process per dispatch). main() sets it from the flags.
B3_OVERRIDE_REASON_ENV = "VNX_OVERRIDE_B3_REASON"


def _work_ref_branch(work_ref: str) -> str:
    """The branch a ``work_ref`` names: ``origin/x`` and ``refs/heads/x`` are branch ``x``."""
    branch = work_ref.strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if branch.startswith(prefix):
            return branch[len(prefix):]
    return branch


def _capped_prs_on_branch(state_dir: Path, branch: str, dispatch_id: str = "") -> "list":
    """The B3 cap of every PR whose ledger lines name ``branch`` and that is at the cap.

    A PR whose extra round a tiebreaker's ``verkleinen`` granted to
    ``dispatch_id`` (R2a), and that is not used yet, is left out: that dispatch
    carries out the intervention the round is for.
    """
    import review_cap_verdicts
    import review_rounds

    review_gates = state_dir / "review_gates"
    ledger = review_rounds.read_ledger(review_rounds.ledger_path(review_gates))
    project_id = review_rounds.store_project_id(review_gates)
    prs = sorted({line.pr_number for line in ledger.lines if line.branch == branch and line.project_id == project_id})
    caps = [
        review_rounds.cap_state(
            ledger.for_pr(project_id, pr), pr, project_id=project_id, state_dir=state_dir,
        )
        for pr in prs
    ]
    return [
        cap for cap in caps if cap.capped and not review_cap_verdicts.round_open_for(
            state_dir, cap, dispatch_id, since=ledger.since(project_id, cap.pr_number),
        )
    ]


def _base_delivery_id(dispatch_id: str) -> str:
    """``dlv-abc`` for ``dlv-abc-r3``: the id without its round suffix; "" when unknown."""
    import schema_manifest

    text = (dispatch_id or "").strip()
    base, sep, _ = text.rpartition(schema_manifest.ROUND_SEPARATOR)
    if sep and base and schema_manifest.is_round_of(base, text):
        return base
    return text


def _capped_delivery_id(cap) -> str:
    """The base delivery id of the capped PR's latest counted round; "" when it names none."""
    for line in reversed(tuple(cap.rounds)):
        base = _base_delivery_id(line.dispatch_id)
        if base:
            return base
    return ""


def _record_b3_override_row(
    conn, cap, *, reason: str, project_id: str,
) -> None:
    """Record the governance override for one capped PR (ADR-056 identity in its metadata)."""
    import governance_escalation

    delivery_id = _capped_delivery_id(cap)
    named = bool(delivery_id)
    governance_escalation.record_override(
        conn,
        entity_type="delivery" if named else "pr",
        entity_id=delivery_id if named else str(cap.pr_number),
        actor="operator",
        override_type="b3_cap_override",
        justification=reason,
        override_scope=B3_OVERRIDE_REASON_ENV,
        project_id=project_id,
        delivery_id=delivery_id,
    )


def _book_b3_override_rows(capped: list, *, reason: str, state_dir: Path, project_id: str) -> None:
    """One ``governance_overrides`` row per capped PR, in one transaction."""
    import coordination_db

    with coordination_db.get_connection(state_dir) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'governance_overrides'",
        ).fetchone()
    if not has_table:
        coordination_db.init_schema(state_dir)
    with coordination_db.get_connection(state_dir) as conn:
        for cap in capped:
            _record_b3_override_row(conn, cap, reason=reason, project_id=project_id)
        conn.commit()


def _book_b3_override_records(
    capped: list, *, reason: str, state_dir: Path,
) -> None:
    """Book one ``override`` line and one governance override row per capped PR.

    A write failure propagates (fail-closed): a ledger failure as it is, a failure
    of the override row as a :class:`RoundLedgerError`, so the fire is refused with
    ``b3-override-ledger-error`` either way.
    """
    import review_rounds

    review_gates = state_dir / "review_gates"
    ledger = review_rounds.ledger_path(review_gates)
    project_id = review_rounds.store_project_id(review_gates)
    for cap in capped:
        review_rounds.book_b3_override(
            ledger, project_id=project_id, cap=cap, reason=reason, set_by=B3_OVERRIDE_REASON_ENV,
        )
    try:
        _book_b3_override_rows(capped, reason=reason, state_dir=state_dir, project_id=project_id)
    except Exception as exc:
        raise review_rounds.RoundLedgerError(
            f"the governance override record could not be written: {exc}",
        ) from exc


def _book_b3_override_at_fire(snapshot: RuntimeSnapshot, *, state_dir: Path) -> Optional[ConstraintVerdict]:
    """Book the snapshot's B3 override decision; return a refusal verdict on failure.

    This is the commit-to-fire booking point (run_dispatch): the decision was
    computed during snapshot build (``_check_b3_cap_verdict``) and carried forward
    in memory. Here — after stop-conditions, lane reachability, the gate obligation
    and the permit check all passed, and before the lane is invoked — the override
    line(s) land. Fail-closed: any :class:`RoundLedgerError` refuses the fire with
    ``b3-override-ledger-error`` and nothing is dispatched. Returns None when there
    is nothing to book or the lines landed.
    """
    import review_rounds

    caps = ()
    reason = None
    for verdict in snapshot.constraint_verdicts:
        if verdict.code == "b3-cap-override-applied":
            caps = tuple(verdict.b3_override_caps or ())
            reason = verdict.b3_override_reason
            break
    if not caps or not (reason or "").strip():
        return None
    try:
        _book_b3_override_records(list(caps), reason=reason, state_dir=state_dir)
    except review_rounds.RoundLedgerError as exc:
        return ConstraintVerdict(
            code="b3-override-ledger-error", severity="blocking",
            message=(
                f"b3 override refused: the override could not be booked in the round ledger "
                f"(the dispatch is not let through): {exc}"
            ),
        )
    return None


def _b3_override_for_plan(plan) -> Optional[dict]:
    """The build-door B3 override this dispatch's receipt carries, or None.

    Present only when the override was actually applied — the plan carries the
    ``b3-cap-override-applied`` warn — AND a reason was set. Never a stale field:
    a dispatch with a reason in the env but no applied override (no capped PR on
    the branch) gets None, not a leftover override.
    """
    reason = (os.environ.get(B3_OVERRIDE_REASON_ENV) or "").strip()
    if not reason or not any("b3-cap-override-applied" in warning for warning in plan.warnings):
        return None
    return {"flag": "--override-b3", "reason": reason, "applied": True}


def _check_b3_cap_verdict(spec: DispatchSpec, *, state_dir: Path) -> Optional[ConstraintVerdict]:
    """R1 early warning: refuse a build dispatch whose ``work_ref`` is the branch of a PR at the B3 cap.

    Not the guard: the gate refuses the codex-seat run (``gate_request_handler``)
    and the merge door refuses the PASS. This stops a builder from spending a
    round on a PR the review will not take. It reads the round ledger only (its
    lines carry the branch of every verdict), never GitHub. An unreadable ledger
    is a warning here: the gate refuses the run itself, naming the way out.

    ``VNX_OVERRIDE_B3_REASON`` (set by ``--override-b3 --reason``) turns the
    refusal into an audited warning. This function only DECIDES: it writes nothing
    durable. The decision — which capped PRs to book (the ``CapState`` objects the
    verdict was computed from) and the reason — is carried on the returned
    ``b3-cap-override-applied`` verdict (``b3_override_caps`` /
    ``b3_override_reason``) and booked at the door's commit-to-fire point by
    ``_book_b3_override_at_fire``. A ``--dry-run`` or a later refusal (stop-
    conditions, lane reachability, …) therefore leaves the append-only ledger
    untouched.
    """
    import review_rounds

    work_ref = (spec.work_ref or "").strip()
    if not work_ref or not _spec_is_writing(spec):
        return None
    try:
        capped = _capped_prs_on_branch(state_dir, _work_ref_branch(work_ref), spec.dispatch_id)
    except review_rounds.RoundLedgerError as exc:
        return ConstraintVerdict(code="b3-ledger-unreadable", severity="warn", message=f"B3 early warning not measured: {exc}")
    if not capped:
        return None
    text = "; ".join(review_rounds.cap_refusal_text(cap, where=f"work_ref {work_ref}") for cap in capped)
    reason = (os.environ.get(B3_OVERRIDE_REASON_ENV) or "").strip()
    if reason:
        logger.warning("[dispatch_cli] AUDIT b3-cap-override-applied work_ref=%s reason=%s", work_ref, reason)
        return ConstraintVerdict(
            code="b3-cap-override-applied", severity="warn",
            message=f"{text}. Overridden for this build dispatch: {reason}", override_applied=True,
            b3_override_caps=tuple(capped), b3_override_reason=reason,
        )
    return ConstraintVerdict(
        code="b3-cap-reached", severity="blocking",
        message=f"build dispatch refused, the review will not take another round: {text}",
    )


def _project_state_verdicts(
    spec: DispatchSpec, *, state_dir: Path, predecessor_override_reason: Optional[str] = None, dry_run: bool = False, waived_guarantees=None,
    instruction_text: Optional[str] = None,
) -> "tuple[ConstraintVerdict, ...]":
    """The door's checks against this project's own state: the promotion of the deliverable (OI-3783), the track
    link (TL-D1), the B3 cap (R1) and the hard predecessors (ADR-096 B2, per candidate: not a stop condition)."""
    verdicts = (
        _check_promoted_verdict(dispatch_id=spec.dispatch_id, project_id=spec.project_id, state_dir=state_dir),
        _check_track_link_verdict(spec, state_dir=state_dir, waived_guarantees=waived_guarantees,
                                  instruction_text=instruction_text),
        _check_b3_cap_verdict(spec, state_dir=state_dir),
        _check_predecessor_verdict(dispatch_id=spec.dispatch_id, project_id=spec.project_id, state_dir=state_dir,
                                   override_reason=predecessor_override_reason, dry_run=dry_run),
    )
    return tuple(verdict for verdict in verdicts if verdict is not None)


def _print_measurement_notes(results, unmeasurable_status) -> None:
    """The door's non-verdict stop-condition lines: what stayed unmeasurable, and
    one audit line naming how many panel-lane attempts provider_exhausted left out (OI-1800)."""
    unmeasurable = [r.check_id for r in results if r.status == unmeasurable_status]
    if unmeasurable:
        print(
            f"[dispatch_cli] [stop-conditions] unmeasurable (not a green "
            f"light, not a refusal): {', '.join(unmeasurable)}",
            file=sys.stderr,
        )
    for r in results:
        excluded = r.evidence.get("panel_lane_excluded") if r.check_id == "provider_exhausted" else None
        if not isinstance(excluded, dict) or not excluded:
            continue
        per_provider = ", ".join(f"{provider}={count}" for provider, count in sorted(excluded.items()))
        print(
            f"[dispatch_cli] [stop-conditions] provider_exhausted left out "
            f"{sum(excluded.values())} panel-lane attempt(s) ({per_provider}): panel, plan-gate "
            f"and tiebreak attempts do not count for a build or gate dispatch (OI-1800)",
            file=sys.stderr,
        )


def _persist_halt_file(
    state_dir: Path,
    results: Any,
    scoped_out: Any,
    relevant_spec_providers: Optional[Set[str]],
    relevant_gates: Optional[Set[str]],
) -> None:
    """Write halt.json for an actual blocking trigger; best-effort, never raises."""
    from stop_conditions import write_halt_file  # noqa: PLC0415

    try:
        write_halt_file(
            state_dir,
            results,
            scoped_out=scoped_out,
            scope={
                "providers": sorted(relevant_spec_providers or ()),
                "gates": sorted(relevant_gates or ()),
            },
        )
    except Exception as exc:  # vnx-silent-except: halt.json persistence is a best-effort audit trail, never a reason to change the verdict already decided
        print(
            f"[dispatch_cli] [WARN] failed to persist halt.json: {exc!r}",
            file=sys.stderr,
        )


def _book_morning_pause(
    blocking_triggered: list, *, state_dir: Path, dispatch_id: str, override_reason: str, dry_run: bool = False,
) -> None:
    """One ``refused``/``override`` ledger line when morning_pause is blocking on a real fire (never a dry run);
    a failing append is printed only."""
    import morning_pause_gate as gate  # noqa: PLC0415

    pause = next((r for r in blocking_triggered if r.check_id == "morning_pause"), None)
    if pause is None or dry_run:
        return
    ev = pause.evidence or {}
    verdict = gate.MorningPauseVerdict(True, str(ev.get("reason") or ""), str(ev.get("day") or ""))
    gate.report_event_error(gate.record_event(
        "override" if override_reason else "refused", verdict, project_id=ev.get("project_id"),
        state_dir=state_dir, surface="door", ref=dispatch_id, reason=override_reason or verdict.reason))


def _check_predecessor_verdict(
    *, dispatch_id: str, project_id: str, state_dir: Path, override_reason: Optional[str] = None, dry_run: bool = False,
) -> Optional[ConstraintVerdict]:
    """ADR-096 B2: an unsatisfied hard predecessor refuses (``refuse``) or reports (``warn``) this one fire;
    ``off`` reads nothing, an unknown mode reads as refuse, a dry run writes no ledger line."""
    import config_runtime
    import deliverable_predecessor_gate as dpg

    raw = config_runtime.get(dpg.MODE_KEY)
    mode = raw if raw in dpg.MODES else "refuse"
    findings = dpg.assess(dispatch_id, project_id, state_dir) if mode != "off" else ()
    soft, hard = ([f"{f.predecessor} ({f.reason}{': ' + f.detail if f.detail else ''})" for f in findings if f.hard is h]
                  for h in (False, True))
    if soft:
        print(f"[dispatch_cli] [INFO] soft predecessor(s) of {dispatch_id}, reported only: {', '.join(soft)}", file=sys.stderr)
    if not hard:
        return None
    reason = (override_reason or "").strip()
    outcome = "override" if reason else ("warned" if mode == "warn" else "refused")
    if not dry_run:
        try:
            dpg.record(state_dir, project_id, dispatch_id, findings, mode=mode, outcome=outcome, override_reason=reason)
        except OSError as exc:
            print(f"[dispatch_cli] [WARN] {dpg.LEDGER} line not written: {exc!r}", file=sys.stderr)
            outcome = "refused" if outcome == "override" else outcome  # an override leaves a line (ADR-096 §14)
    refused = outcome == "refused"
    tail = ". Refusing to fire: merge it, `vnx deliverable undepend`, or --override-predecessor REASON." if refused else (
        f". Override reason: {reason}" if reason else "")
    return ConstraintVerdict(code="deliverable-predecessor-unmerged", severity="blocking" if refused else "warn",
                             override_applied=not refused and bool(reason), message=(
                                 f"hard predecessor(s) of {dispatch_id} not satisfied: {', '.join(hard)} "
                                 f"(mode {mode}, stored {raw!r}){tail}"))


def _check_promoted_verdict(*, dispatch_id: str, project_id: str, state_dir: Path) -> Optional[ConstraintVerdict]:
    """A deliverable that is still ``proposed`` is refused here, in a dry run too (OI-3783). The start would refuse it
    later with ``start_attempt_unreadable``, and a queue that asked for a dry run first would call it started.
    A database that cannot be read gives a ``warn``: the check was not made, and that is said (OI-3806)."""
    import sqlite3
    import deliverable_predecessor_gate as dpg

    if not dispatch_id.startswith("dlv-"):  # an old door row of other work can stand at proposed; it may still fire
        return None
    try:
        state = dpg.read_state(state_dir / "runtime_coordination.db", project_id, dispatch_id)
    except sqlite3.Error as exc:
        return ConstraintVerdict(code="deliverable-promotion-unchecked", severity="warn", message=(
            f"could not check whether {dispatch_id} is promoted: the database cannot be read ({exc})."))
    if state != "proposed":
        return None
    return ConstraintVerdict(code="deliverable-not-promoted", severity="blocking", message=(
        f"{dispatch_id} is still proposed, so it cannot start. Refusing to fire: `vnx deliverable promote {dispatch_id}`."))


def _blast_radius_candidate(
    spec: DispatchSpec, repo_root: Path, state_dir: Path, predecessor_override_reason: Optional[str] = None,
) -> "br.Subject":
    """This fire's own side of the blast-radius comparison (ADR-096 §10, OI-3070).

    The identity is the staged spec's work: its ``pr_id`` as the open PR number, its
    ``work_ref`` as the branch (``origin/x`` read as ``x``), and the dispatch-id prefix
    branch as the fallback — ``DispatchSpec`` has no separate branch field. ``base_ref`` is
    never identity: a stacked successor's base names its predecessor's branch, which is not
    its own work.

    A declared predecessor is excluded only when the predecessor gate itself guarantees it is
    satisfied: a hard edge (an unknown kind counts as hard, as in ``deliverable_predecessor_gate``)
    under mode ``refuse`` and without an ``--override-predecessor`` reason. Anything else can
    still be live, so nothing is excluded.
    """
    import sqlite3
    import blast_radius as br
    import config_runtime
    import deliverable_predecessor_gate as dpg

    base = br._round_base(spec.dispatch_id)
    work_ref = (getattr(spec, "work_ref", None) or "").strip()
    pr_id = getattr(spec, "pr_id", None)
    pr_number = int(pr_id) if isinstance(pr_id, str) and pr_id.strip().isdecimal() else None
    preds: tuple[str, ...] = ()
    if not (predecessor_override_reason or "").strip():
        raw_mode = config_runtime.get(dpg.MODE_KEY)
        if (raw_mode if raw_mode in dpg.MODES else "refuse") == "refuse":
            try:
                preds = tuple(e.predecessor for e in dpg.read_edges(
                    state_dir / "runtime_coordination.db", spec.project_id, base) if e.kind != "soft")
            except sqlite3.Error:  # vnx-silent-except: predecessors unread means none excluded, which can only add overlap
                preds = ()
    # validation made each path a PurePosixPath, which drops the trailing "/" that marks a directory (ADR-096 §5)
    paths = tuple(p + "/" if (Path(repo_root) / p).is_dir() else p for p in write_paths(spec.dispatch_paths))
    return br.Subject(base, paths, _work_ref_branch(work_ref) if work_ref else br._branch_of(base),
                      preds, pr_number)


def _blast_radius_open_pr_read(repo_root: Path, state_dir: Path, project_id: str):
    """The open-PR read of the blast-radius section under one total deadline (ADR-096 B4b-d).

    ``VNX_BLAST_RADIUS_READ_DEADLINE_S`` (not a positive int: 45) bounds the whole read; each gh call
    gets what is left of it, at most 30 s and at least 1 s.
    """
    import time
    import config_runtime
    import blast_radius_gate as brg
    import blast_radius_sources as brs

    raw = config_runtime.get("VNX_BLAST_RADIUS_READ_DEADLINE_S")
    try:
        seconds = int(str(raw).strip()) if raw is not None else 45
    except ValueError:
        seconds = 45
    seconds = seconds if seconds > 0 else 45
    deadline_at = time.monotonic() + seconds
    bound_gh = lambda argv, cwd: brg.gh(argv, cwd, timeout=max(1.0, min(30.0, deadline_at - time.monotonic())))
    return brs.open_pr_subjects(repo_root, project_id, brs.default_cache_path(state_dir), bound_gh,
                                deadline_at=deadline_at, deadline_s=seconds)


def _check_blast_radius_verdict(
    spec: DispatchSpec, repo_root: Path, state_dir: Path, override_reason: Optional[str] = None,
    dry_run: bool = False, predecessor_override_reason: Optional[str] = None, live: "Optional[brs.Sources]" = None,
) -> Optional[ConstraintVerdict]:
    """ADR-096 B4b: overlap (or unknown overlap) with live work or an open PR warns or refuses this fire per mode; a dry run writes no line.

    The candidate is this fire's own work as staged (``pr_id``, ``work_ref``, else the dispatch-id
    prefix branch), and only a hard predecessor the gate guarantees under ``refuse`` is excluded
    (``_blast_radius_candidate``, OI-3070). ``live`` is live work the section already measured.
    """
    import config_runtime
    import blast_radius_gate as brg
    import blast_radius_sources as brs

    raw = config_runtime.get(brg.MODE_KEY)
    mode = brg.DEFAULT_MODE if raw is None else (raw if raw in brg.MODES else "refuse")
    if mode == "off" or not _spec_is_writing(spec):  # a dispatch that writes nothing has no blast radius
        return None
    candidate = _blast_radius_candidate(spec, repo_root, state_dir, predecessor_override_reason)
    verdict, hits = brg.judge(candidate, (
        ("live_work", live if live is not None else brs.live_subjects(state_dir, spec.project_id)),
        ("open_pr", _blast_radius_open_pr_read(repo_root, state_dir, spec.project_id))), repo_root)
    if verdict == brg.CLEAR:
        return None
    reason = (override_reason or "").strip()
    outcome = "override" if reason else ("warned" if mode == "warn" else "refused")
    if not dry_run:
        try:
            brg.record(state_dir, spec.project_id, spec.dispatch_id, hits, mode=mode, verdict=verdict, outcome=outcome,
                       override_reason=reason)
        except (OSError, ValueError) as exc:
            print(f"[dispatch_cli] [WARN] {brg.LEDGER} line not written: {exc!r}", file=sys.stderr)
            outcome = "refused" if outcome == "override" else outcome  # an override leaves a line (ADR-096 §14)
    refused = outcome == "refused"
    tail = ". Refusing to fire: wait for it, narrow dispatch_paths, or --override-overlap REASON." if refused else (
        f". Override reason: {reason}" if reason else "")
    return ConstraintVerdict(code=verdict.replace("_", "-"), severity="blocking" if refused else "warn",
                             override_applied=not refused and bool(reason), message=(
                                 f"{verdict} for {spec.dispatch_id}: {brg.describe(hits)} (mode {mode}, stored {raw!r}){tail}"))


def _blast_radius_reject(spec: DispatchSpec, *args) -> Optional[Reject]:
    """Run the blast-radius check; print a warning, or return the Reject the door emits."""
    verdict = _check_blast_radius_verdict(spec, *args)
    if verdict is not None and verdict.severity == "blocking":
        return Reject(verdict.code, verdict.message)
    if verdict is not None:
        print(f"[dispatch_cli] [WARN] {verdict.message}", file=sys.stderr)
    return None


def _section_reject(
    spec: DispatchSpec, repo_root: Path, state_dir: Path, overlap_override_reason: Optional[str], dry_run: bool,
    predecessor_override_reason: Optional[str], max_live: Optional[int],
) -> Optional[Reject]:
    """The checks of the claim section: ``--max-live`` (ADR-130 decision 4), then the blast radius.

    Both use one measurement of live work. No override opens the first; its refusal is booked in the
    blast-radius ledger, and a failed write leaves it a refusal.
    """
    args = (spec, repo_root, state_dir, overlap_override_reason, dry_run, predecessor_override_reason)
    if max_live is None:
        return _blast_radius_reject(*args)
    import blast_radius_gate as brg
    import blast_radius_sources as brs

    live = brs.live_subjects(state_dir, spec.project_id)
    verdict, hits = brg.judge_max_live(spec.dispatch_id, live, max_live)
    if verdict == brg.CLEAR:
        return _blast_radius_reject(*args, live)
    if not dry_run:
        try:
            brg.record(state_dir, spec.project_id, spec.dispatch_id, hits, mode=f"max_live={max_live}",
                       verdict=verdict, outcome="refused")
        except (OSError, ValueError) as exc:
            print(f"[dispatch_cli] [WARN] {brg.LEDGER} line not written: {exc!r}", file=sys.stderr)
    return Reject(verdict, f"{verdict} for {spec.dispatch_id}: {brg.describe(hits)} (--max-live {max_live}). "
                           "Refusing to fire: nothing was claimed.")


def _check_stop_conditions_verdict(
    *,
    state_dir: Path,
    override_reason: Optional[str] = None,
    dry_run: bool = False,
    relevant_spec_providers: Optional[Set[str]] = None,
    relevant_gates: Optional[Set[str]] = None,
    dispatch_id: str = "",
) -> Optional[ConstraintVerdict]:
    """Measure stop_conditions.run_all_checks() live and return a BLOCKING
    ConstraintVerdict iff a check in _STOP_CONDITIONS_BLOCKING_CHECK_IDS is
    TRIGGERED AND relevant to this dispatch's scope, unless override_reason
    is a non-empty explicit operator reason (audited, warn-severity verdict
    instead). Returns None when nothing blocking-eligible-and-relevant is
    TRIGGERED — see the module-level comment above for the full tri-state /
    blocking-vs-warn-only / scoping / halt.json-write contract.

    ``relevant_spec_providers``/``relevant_gates`` of None means "scope not
    determinable" — stay unscoped, block on the bare TRIGGERED fact exactly
    like before OI-1694. Passing concrete sets (see
    _resolve_stop_conditions_scope) narrows a blocking-eligible TRIGGERED
    check to the sub-entities that are actually relevant to THIS dispatch;
    everything scoped out is folded into the WARN-only report, never
    dropped.

    OI-1800: unless ``dispatch_id`` is itself a panel-lane id, panel-lane
    attempts leave provider_exhausted; the door names how many in one line.
    """
    from stop_conditions import (  # noqa: PLC0415
        CheckStatus,
        is_panel_lane_dispatch,
        ledger_label_is_relevant,
        run_all_checks,
        triggered_entity_labels,
    )

    try:
        # write_halt=False: a measurement pass never writes on its own — see
        # point 5 above and the explicit write_halt_file call further down,
        # gated on an ACTUAL blocking-eligible trigger on a real fire.
        results = run_all_checks(state_dir=state_dir, write_halt=False, exclude_panel_lane=not is_panel_lane_dispatch(dispatch_id))
    except Exception as exc:  # vnx-silent-except: a bug in the checker must never itself become an outage of the whole door — degrade to "not measured", never crash the fire
        print(
            f"[dispatch_cli] [WARN] stop-conditions measurement raised "
            f"{exc!r} — treating as UNMEASURABLE, not blocking",
            file=sys.stderr,
        )
        return None

    _print_measurement_notes(results, CheckStatus.UNMEASURABLE)
    triggered = [r for r in results if r.status == CheckStatus.TRIGGERED]

    blocking_eligible = [r for r in triggered if r.check_id in _STOP_CONDITIONS_BLOCKING_CHECK_IDS]
    warn_only_triggered = [r for r in triggered if r.check_id not in _STOP_CONDITIONS_BLOCKING_CHECK_IDS]

    # Scope each blocking-eligible TRIGGERED check down to whether it is
    # relevant to THIS dispatch. Scoping is only active when the caller
    # supplied a determinable scope for the relevant axis (see
    # _resolve_stop_conditions_scope) — otherwise a check stays unscoped and
    # blocks on the bare TRIGGERED fact, unchanged from before OI-1694. Same
    # fail-closed inversion when NO entity labels can be extracted at all
    # (evidence missing the per_provider/per_gate sub-structure _combine()
    # normally produces): that is an undeterminable scope, not a
    # positively-proven-unrelated one, so it stays relevant too.
    blocking_triggered = []
    scoped_out = []
    for r in blocking_eligible:
        if r.check_id == "provider_exhausted" and relevant_spec_providers is not None:
            fired = triggered_entity_labels(r, sub_key="per_provider", entity_field="provider")
            relevant = not fired or any(ledger_label_is_relevant(label, relevant_spec_providers) for label in fired)
        elif r.check_id == "repeated_gate_failure_cause" and relevant_gates is not None:
            fired = triggered_entity_labels(r, sub_key="per_gate", entity_field="gate")
            relevant = not fired or any(gate in relevant_gates for gate in fired)
        else:
            relevant = True
        (blocking_triggered if relevant else scoped_out).append(r)

    if scoped_out:
        print(
            f"[dispatch_cli] [WARN] stop-condition(s) TRIGGERED but scoped "
            f"OUT of this dispatch's path (measured — provably unrelated to "
            f"provider(s)={sorted(relevant_spec_providers or ())} "
            f"gate(s)={sorted(relevant_gates or ())} — never blocks, never "
            f"persisted to halt.json on its own for THIS dispatch): "
            + "; ".join(f"{r.check_id}: {r.message}" for r in scoped_out),
            file=sys.stderr,
        )

    if warn_only_triggered:
        print(
            f"[dispatch_cli] [WARN] stop-condition(s) TRIGGERED but WARN-only "
            f"(an ambient probe, not a state_dir-scoped project fact — never "
            f"blocks, never persisted to halt.json on its own): "
            + "; ".join(f"{r.check_id}: {r.message}" for r in warn_only_triggered),
            file=sys.stderr,
        )

    if not blocking_triggered:
        return None

    if not dry_run:
        _persist_halt_file(state_dir, results, scoped_out, relevant_spec_providers, relevant_gates)
    summary = "; ".join(f"{r.check_id}: {r.message}" for r in blocking_triggered)
    _book_morning_pause(blocking_triggered, state_dir=state_dir, dispatch_id=dispatch_id, dry_run=dry_run, override_reason=(reason := (override_reason or "").strip()))
    if reason:
        logger.warning(
            "[dispatch_cli] AUDIT stop-conditions-override-applied triggered=%s reason=%s",
            [r.check_id for r in blocking_triggered], reason,
        )
        return ConstraintVerdict(
            code="stop-conditions-override-applied",
            severity="warn",
            message=(
                f"stop-condition(s) TRIGGERED but overridden by explicit "
                f"operator reason: {summary}. Override reason: {reason}"
            ),
            override_applied=True,
        )

    return ConstraintVerdict(
        code="stop-conditions-triggered",
        severity="blocking",
        message=(
            f"autonomous-chain stop-condition(s) TRIGGERED "
            f"(stop_conditions.py): {summary}. Refusing to fire — pass "
            f"--override-stop-conditions REASON to bypass for this fire, or "
            f"resolve the underlying condition."
        ),
    )


def _apply_raw_model_guard(
    *,
    spec: DispatchSpec,
    effective_model: str,
    provider_value: str,
    sub_provider: Optional[str],
    via: str,
    constraint_verdicts: "tuple[ConstraintVerdict, ...]",
) -> "tuple[ConstraintVerdict, ...]":
    """Fold the raw-model guard's blocking verdicts into ``constraint_verdicts``.

    Defense-in-depth (dispatch-agent-lane-coercion, OI-LANECOERCE): a worker-model
    pin (workers-kimi-pinned, currently sonnet) replaces spec.model with
    effective_model BEFORE the primary check ever runs, so a cross-provider
    requested model (e.g. --model kimi resolved onto the claude lane) is invisible
    to the kimi-via-cli-only guard by the time it inspects effective_model. A
    mismatched requested model is already caught by check_registry in that primary
    check when the pin coerces it, so this raw-model re-check is belt-and-suspenders
    for any target_slot outside the SSOT pin dict. Re-run the check against the RAW
    requested model too, so the pin can never mask a mismatched provider. Only
    BLOCKING verdicts are folded in — warn-only pin noise (e.g. --model opus pinned
    to sonnet) is already reported once via D4's own warning.

    The guard runs only when the raw model differs from the effective model. A
    raised check is fail-closed: one ``registry-unavailable`` blocking verdict, and
    the existing verdicts are kept.
    """
    from providers.constraint_enforcer import check_constraints as _constraint_check  # noqa: PLC0415

    raw_model = spec.model
    if not raw_model or raw_model == effective_model:
        return constraint_verdicts

    try:
        raw_violations = _constraint_check(
            provider=provider_value,
            sub_provider=sub_provider,
            model=raw_model,
            terminal_id=spec.target_slot,
            role=spec.role,
            via=via,
            env=os.environ,
            check_registry=False,
        )
    except Exception as exc:
        raw_violations = []
        constraint_verdicts = constraint_verdicts + (ConstraintVerdict(
            code="registry-unavailable",
            severity="blocking",
            message=f"Constraint registry unavailable (raw-model guard) — fail-closed: {exc}",
        ),)

    existing_codes = {v.code for v in constraint_verdicts}
    for v in raw_violations:
        if v.severity == "blocking" and v.code not in existing_codes:
            constraint_verdicts = constraint_verdicts + (ConstraintVerdict(
                code=v.code,
                severity=v.severity,
                message=f"[raw-model guard] {v.message}",
                override_applied=v.override_applied,
            ),)
            existing_codes.add(v.code)
    return constraint_verdicts


def build_runtime_snapshot(
    vspec: ValidatedSpec,
    *,
    data_dir: Path,
    spec_file: Path,
    stop_conditions_override_reason: Optional[str] = None,
    dry_run: bool = False, predecessor_override_reason: Optional[str] = None,
) -> RuntimeSnapshot:
    """Perform all I/O required by compile_plan.

    P0-1: instruction_text + check_registry=True (FAIL-CLOSED); effective model; SDK scan (warn via constraint engine).
    P0-2: staging binding verified via spec_file containment check.
    P1-#3: model_pins from provider_constraints.yaml SSOT.
    OI-921: valid_roles discovered from the engine's agents/ registry (fail-closed).
    OI-1756: valid_task_classes discovered from routing_recommendations.yaml's
    routing_by_task keys (fail-closed).
    golf 2A: T0 autonomous-chain stop-conditions (stop_conditions.py), measured
    LIVE on every fire — see _check_stop_conditions_verdict for the tri-state
    handling and the override contract.
    """
    from providers.constraint_enforcer import check_constraints as _constraint_check  # noqa: PLC0415
    from staging_validator import _exists_in_dir as _staging_exists  # noqa: PLC0415

    spec = vspec.spec
    provider_value = spec.provider.value
    sub_provider = _sub_provider_for(provider_value)
    via = _via_for_provider(provider_value, sub_provider)

    # P1-#3: model_pins from SSOT
    model_pin_specs = _load_model_pins_from_yaml()  # dict[str, ModelPin]

    # The door and D4 share registry resolution; builder pins only check.
    is_claude_lane = spec.provider == Provider.CLAUDE

    # worker-claude-override gate (escape-hatch-worker-claude): evaluate the
    # override conditions BEFORE the effective-model computation. The override is
    # read from this process's env, which is per-dispatch (the door runs one
    # process per dispatch) — it is never global state. Default path (no override
    # env) is byte-for-byte unchanged.
    override_gate_verdicts, worker_claude_override_reason, effective_model = (
        _override_gate_and_effective_model(spec, is_claude_lane, model_pin_specs)
    )

    # claude-headless enforcement: via='headless' for every claude spec, because
    # claude_headless is the only claude lane (dispatch_plan.resolve_claude_lane).
    if is_claude_lane:
        via = "headless"

    # P0-1: constraint check with instruction_text + check_registry=True; FAIL-CLOSED on error
    constraint_verdicts = _primary_constraint_verdicts(
        _constraint_check, vspec, provider_value=provider_value, sub_provider=sub_provider,
        effective_model=effective_model, via=via,
    )

    # Defense-in-depth (dispatch-agent-lane-coercion, OI-LANECOERCE): re-check the
    # RAW requested model so the pin can never mask a mismatched provider.
    constraint_verdicts = _apply_raw_model_guard(
        spec=spec,
        effective_model=effective_model,
        provider_value=provider_value,
        sub_provider=sub_provider,
        via=via,
        constraint_verdicts=constraint_verdicts,
    )

    # worker-claude-override verdicts: a gate refusal (reason required) is
    # prepended so it surfaces as THE reject; an applied override is recorded as an
    # audited warn verdict (flows via D3 into plan.warnings — advisory, excluded
    # from the plan digest) carrying the reason, target_slot, and resolved model.
    constraint_verdicts = _with_override_verdicts(
        constraint_verdicts, override_gate_verdicts, worker_claude_override_reason,
        spec=spec, effective_model=effective_model,
    )

    # P0-2: anchor the pending root BEFORE trusting any bundle path. A symlinked
    # dispatches/pending that escapes the data root cannot host a promoted bundle
    # (fail-closed) — checked unconditionally so it holds even if existence is faked.
    root_verdict = _check_pending_root_anchor_verdict(data_dir)
    if root_verdict is not None:
        constraint_verdicts = constraint_verdicts + (root_verdict,)

    # Staging existence check (belt-and-suspenders; binding check below is the specific gate)
    dispatches_dir = data_dir / "dispatches"
    staging_promoted = _staging_exists(dispatches_dir / "pending", spec.staging_id)

    # P0-2: staging binding — spec_file and instruction_file must be inside the bundle dir
    if staging_promoted:
        binding_verdict = _check_staging_binding_verdict(
            spec_file,
            spec.instruction_file,
            data_dir=data_dir,
            staging_id=spec.staging_id,
        )
        if binding_verdict is not None:
            constraint_verdicts = constraint_verdicts + (binding_verdict,)

    # TL-D1: track_id door validation (fail-closed on invalid/nonexistent/done;
    # staged advisory->required WARN/Reject when absent). R1: a build on the
    # branch of a PR at the B3 cap is refused early (_check_b3_cap_verdict). The
    # B3 override DECISION rides the ``b3-cap-override-applied`` verdict and is
    # booked only at the commit-to-fire point (R1d), never here.
    waived_guarantees = []
    constraint_verdicts += _project_state_verdicts(spec, state_dir=data_dir / "state", predecessor_override_reason=predecessor_override_reason, dry_run=dry_run, waived_guarantees=waived_guarantees, instruction_text=vspec.instruction_text)

    # golf 2A: T0 autonomous-chain stop-conditions, measured live on every fire.
    # OI-1694: scoped to THIS dispatch's own provider/gate — see
    # _resolve_stop_conditions_scope for the fallback-to-broad rules.
    _relevant_spec_providers, _relevant_gates = _resolve_stop_conditions_scope(spec)
    stop_verdict = _check_stop_conditions_verdict(
        state_dir=data_dir / "state",
        override_reason=stop_conditions_override_reason,
        dry_run=dry_run,
        relevant_spec_providers=_relevant_spec_providers,
        relevant_gates=_relevant_gates, dispatch_id=spec.dispatch_id,
    )
    if stop_verdict is not None:
        constraint_verdicts = constraint_verdicts + (stop_verdict,)

    if is_claude_lane:
        target_health: dict[str, str] = {HEADLESS_LANE_TERMINAL: "healthy"}
        target_capable: dict[str, bool] = {HEADLESS_LANE_TERMINAL: True}
    else:
        target_id = spec.target_id_override or spec.target_slot
        target_health = {target_id: "healthy"}
        target_capable = {target_id: True}

    # worker-claude-override: strip the build-worker pin for THIS dispatch's
    # snapshot only, so compile_plan's D4 resolves the requested claude model
    # instead of the pin. The loaded model_pin_specs dict itself is never
    # mutated; every dispatch that does not carry the override still sees the
    # full pins (the build-worker default, currently sonnet, stays in place).
    snapshot_model_pins = model_pin_specs
    if worker_claude_override_reason is not None:
        snapshot_model_pins = {
            slot: pin for slot, pin in model_pin_specs.items() if slot != spec.target_slot
        }

    # OI-921: role-registry — the set of roles that exist in agents/ (the engine's
    # repo root, resolved exactly as run_dispatch does for validate). Empty set when
    # the registry is missing → compile_plan rejects every role (fail-closed).
    valid_roles = _discover_valid_roles(_resolve_repo_root() / "agents")

    # OI-1756: task_class closed-set — derived from routing_recommendations.yaml's
    # routing_by_task keys, never a hardcoded Python copy. Empty set when the file
    # is missing/malformed → compile_plan rejects every EXPLICIT task_class
    # (fail-closed, same convention as valid_roles above); a spec that declares no
    # task_class is unaffected.
    valid_task_classes = _discover_valid_task_classes()

    # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): computed here,
    # door-side (I/O + imports allowed), and passed through the snapshot so
    # compile_plan stays pure. task_class comes from the spec when set, else the
    # smart_router deterministic classifier (the existing vocabulary — never a
    # second one). tier_to falls back to the model->tier reverse map so a
    # dispatch that did not declare a tier still carries an escalation signal.
    chain_task_class, chain_parent, chain_tier_from, chain_tier_to = _chain_link_fields(
        vspec, effective_model,
    )

    # OI-1156: auth-derived billing signal — the claude lane's billing label must
    # follow the AUTH identity (own key / redirect = metered), not the lane. The
    # door owns env reads, so compute it here and hand it to the pure compile_plan
    # via the snapshot.
    claude_api_metered = claude_auth_is_api_metered(os.environ)

    # OI-1214: the door builds every dispatch from the consumer's local main
    # checkout. Measure how far that checkout lags origin/main — a NUMBER — and
    # fail-closed on a post-merge-verification dispatch that would run the old
    # code. The consumer root is resolved exactly as the worktree allocator does
    # (resolve_consumer_project_root), so the lag is measured against the same
    # checkout the worker will actually build in. Best-effort: an unresolvable
    # root/ref logs an unknown lag and never blocks (fail-open on unknown,
    # fail-closed on a KNOWN lag — a door that refused on "unknown" would block
    # every non-git consumer, which is worse than the problem it fixes).
    constraint_verdicts = constraint_verdicts + _checkout_lag_verdicts(spec, data_dir=data_dir)

    return RuntimeSnapshot(
        constraint_verdicts=constraint_verdicts,
        staging_promoted=staging_promoted, waived_guarantees=tuple(waived_guarantees),
        target_health=target_health,
        target_capable=target_capable,
        model_pins=snapshot_model_pins, effective_model=effective_model,
        valid_roles=valid_roles,
        valid_task_classes=valid_task_classes,
        parent_dispatch=chain_parent,
        task_class=chain_task_class,
        tier_from=chain_tier_from, tier_to=chain_tier_to, difficulty=spec.difficulty,
        worker_claude_override_reason=worker_claude_override_reason,
        # RS-2: the same root the role registry above came from, so a declared
        # skill is resolved against the checkout the dispatch will run in.
        claude_api_metered=claude_api_metered, repo_root=_resolve_repo_root(), codex_builder_enabled=_codex_builder_enabled(spec, data_dir),
    )


def _codex_builder_enabled(spec: DispatchSpec, data_dir: Path) -> bool:
    """Whether codex may build in the project of ``spec``: only a ``1`` in its project row with an approval id. The
    environment and the global file count for nothing. A doubt is off, with a line that names the key, never the value."""
    if spec.provider != Provider.CODEX:
        return False
    import config_store_db

    try:
        value, reason = config_store_db.read_approved(data_dir / "state", spec.project_id, CODEX_BUILDER_SWITCH), "no switch"
    except Exception as exc:  # reported below, and off
        value, reason = "", type(exc).__name__
    if value not in (None, "0", "1"):
        print(f"[dispatch_cli] [WARN] {CODEX_BUILDER_SWITCH} cannot be read, has no approval id or is no switch ({reason}); "
              "it counts as off", file=sys.stderr)
    return value == "1"


def _override_gate_and_effective_model(
    spec: DispatchSpec, is_claude_lane: bool, model_pin_specs: "dict[str, ModelPin]",
) -> "tuple[list[ConstraintVerdict], Optional[str], str]":
    """build_runtime_snapshot's worker-claude override gate, then the effective model."""
    override_gate_verdicts: list[ConstraintVerdict] = []
    worker_claude_override_reason: Optional[str] = None
    if (
        is_claude_lane
        and spec.target_slot in _BUILD_WORKER_SLOTS
        and os.environ.get(WORKER_CLAUDE_OVERRIDE_ENV) == "1"
    ):
        reason = (os.environ.get(WORKER_CLAUDE_OVERRIDE_REASON_ENV) or "").strip()
        if reason:
            worker_claude_override_reason = reason
        else:
            # Override env set but no audit reason -> the override is INERT and the
            # dispatch is REFUSED (blocking). Fail loud, never silently fall back to
            # either kimi-k3 or claude.
            override_gate_verdicts.append(ConstraintVerdict(
                code="worker-claude-override-reason-required",
                severity="blocking",
                message=(
                    f"{WORKER_CLAUDE_OVERRIDE_ENV}=1 is set but "
                    f"{WORKER_CLAUDE_OVERRIDE_REASON_ENV} is empty/absent — the "
                    "worker-claude override is inert without an audit reason. "
                    "Refusing; without a reason the override does not apply and "
                    "this dispatch is blocked — it does not fall through to the "
                    "sonnet default pin."
                ),
            ))

    try:
        from dispatch_worktree_isolation import resolve_consumer_project_root
        root = resolve_consumer_project_root()
    except (OSError, RuntimeError, ValueError) as exc:
        from provider_costs import registry_key_for_provider
        override_gate_verdicts.append(ConstraintVerdict(
            "worker_model_unresolved", "blocking", f"slot={spec.target_slot} provider={spec.provider.value} "
            f"registry_key={registry_key_for_provider(spec.provider.value)!r}: {exc}"))
        return override_gate_verdicts, worker_claude_override_reason, ""
    effective_model = _resolve_model(spec, RuntimeSnapshot(model_pins=model_pin_specs, repo_root=root), is_claude_lane, [])
    if isinstance(effective_model, Reject):
        override_gate_verdicts.append(ConstraintVerdict(effective_model.code, "blocking", effective_model.reason))
        effective_model = ""  # Blocking verdict above prevents planning/execution.
    return override_gate_verdicts, worker_claude_override_reason, effective_model


def _primary_constraint_verdicts(
    _constraint_check,
    vspec: ValidatedSpec,
    *,
    provider_value: str,
    sub_provider: Optional[str],
    effective_model: str,
    via: Optional[str],
) -> "tuple[ConstraintVerdict, ...]":
    """build_runtime_snapshot's P0-1 constraint check; FAIL-CLOSED on error."""
    spec = vspec.spec
    constraint_verdicts: tuple[ConstraintVerdict, ...] = ()
    try:
        raw_violations = _constraint_check(
            provider=provider_value,
            sub_provider=sub_provider,
            model=effective_model,
            terminal_id=spec.target_slot,
            role=spec.role,
            via=via,
            env=os.environ,
            check_registry=True,
            instruction_text=vspec.instruction_text,
        )
        constraint_verdicts = tuple(
            ConstraintVerdict(
                code=v.code,
                severity=v.severity,
                message=v.message,
                override_applied=v.override_applied,
            )
            for v in raw_violations
        )
    except Exception as exc:
        constraint_verdicts = (ConstraintVerdict(
            code="registry-unavailable",
            severity="blocking",
            message=f"Constraint registry unavailable — fail-closed: {exc}",
        ),)
    return constraint_verdicts


def _with_override_verdicts(
    constraint_verdicts: "tuple[ConstraintVerdict, ...]",
    override_gate_verdicts: "list[ConstraintVerdict]",
    worker_claude_override_reason: Optional[str],
    *,
    spec: DispatchSpec,
    effective_model: str,
) -> "tuple[ConstraintVerdict, ...]":
    """Fold the worker-claude override verdicts into build_runtime_snapshot's tuple."""
    if override_gate_verdicts:
        constraint_verdicts = tuple(override_gate_verdicts) + constraint_verdicts
    if worker_claude_override_reason is not None:
        constraint_verdicts = constraint_verdicts + (ConstraintVerdict(
            code="worker-claude-override-applied",
            severity="warn",
            message=(
                f"operator override {WORKER_CLAUDE_OVERRIDE_ENV}=1 applied for THIS "
                f"dispatch only: build worker {spec.target_slot} routes to claude "
                f"model {effective_model!r} via the headless lane "
                f"(model-pin coercion skipped). Reason: {worker_claude_override_reason}"
            ),
            override_applied=True,
        ),)
        logger.warning(
            "[dispatch_cli] AUDIT worker-claude-override-applied target=%s model=%s reason=%s",
            spec.target_slot,
            effective_model,
            worker_claude_override_reason,
        )
    return constraint_verdicts


def _chain_link_fields(
    vspec: ValidatedSpec, effective_model: str,
) -> "tuple[str, Optional[str], Optional[str], Optional[str]]":
    """build_runtime_snapshot's chain-link fields: task_class, parent, tier_from, tier_to."""
    spec = vspec.spec
    chain_task_class = _effective_task_class(spec, vspec.instruction_text)
    chain_parent = (spec.parent_dispatch or "").strip() or None
    chain_tier_from = (spec.tier_from or "").strip() or None
    chain_tier_to = (spec.tier_to or "").strip() or None
    if chain_tier_to is None:
        try:
            from providers.model_normalizer import tier_for_model  # noqa: PLC0415
            chain_tier_to = tier_for_model(effective_model)
        except Exception:  # noqa: BLE001 — tier reverse-map is best-effort
            chain_tier_to = None
    return chain_task_class, chain_parent, chain_tier_from, chain_tier_to


def _checkout_lag_verdicts(spec: DispatchSpec, *, data_dir: Path) -> "tuple[ConstraintVerdict, ...]":
    """build_runtime_snapshot's OI-1214 main-checkout lag measurement and refusal."""
    checkout_lag: Optional[int] = None
    try:
        from dispatch_worktree_isolation import resolve_consumer_project_root  # noqa: PLC0415
        checkout_lag = main_checkout_lag(resolve_consumer_project_root())
    except Exception as exc:  # vnx-silent-except: lag is advisory except for the refusal below; resolution must never block the door
        _record_bookkeeping_failure(
            "checkout_lag_resolution", spec.dispatch_id, exc, state_dir=data_dir / "state",
        )
    _log_checkout_lag(spec, checkout_lag)
    if checkout_lag is not None and checkout_lag > 0 and spec.post_merge_verification:
        return (_post_merge_verification_lag_verdict(checkout_lag),)
    return ()


# ---------------------------------------------------------------------------
# Lane executors
# ---------------------------------------------------------------------------

def _execute_claude_headless(
    plan: ExecutionPlan,
    permit: ExecutionPermit,
    *,
    state_dir: Path,
    data_dir: Path,
    role: Optional[str] = None,
    handover: Optional[dispatch_start.Handover] = None,
    base_sha: Optional[str] = None,
) -> int:
    """Execute a validated claude_headless plan via ClaudeSubprocessAdapter.

    Billing is auth-derived, not lane-derived (OI-1156): without an own
    ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL this bills as ``subscription``, not
    ``api_metered`` — see dispatch_plan.claude_auth_is_api_metered.

    Delegates all permit verification, TOCTOU check, and GOVERN to
    run_envelope_headless_plan — same security contract as the provider lane.

    *handover* travels to the lane so K-4c/K-5 can read it at the spawn and the
    exit; K-4b only carries it. *base_sha* is the immutable commit the door
    resolved once — the lane builds the worktree on exactly it.

    Fail-closed last gate before spawn: consults lane_safety.headless_block from
    routing_policy.yaml (OI-223) instead of a hardcoded env check, so the yaml stays
    the single source of truth for the block and its override var name.
    """
    from routing_policy import is_claude_headless_blocked, load_lane_safety  # noqa: PLC0415
    lane_safety = load_lane_safety()
    if is_claude_headless_blocked(lane_safety):
        override_env = (lane_safety.get("headless_block") or {}).get(
            "override_env", "VNX_OVERRIDE_CLAUDE_HEADLESS"
        )
        raise PermissionError(
            f"claude_headless lane blocked by default; set {override_env}=1 to opt in"
        )
    # ADR-045 K-4c: only a v3 hand-over has a start line to attach spawn evidence to;
    # a legacy fire (and every caller without a hand-over) gets no hook and no file.
    on_spawn = None
    if handover is not None and handover.is_v3:
        def _record_spawn(child_pid: int) -> None:
            """Record the child at the spawn; evidence for the refire check, never a gate."""
            try:
                dispatch_start.record_child(handover, state_dir=state_dir, child_pid=child_pid)
            except Exception as exc:  # vnx-silent-except: spawn-file evidence must not kill a spawned worker
                logger.warning(
                    "[dispatch_cli] spawn-file record failed dispatch_id=%s attempt=%s: %r",
                    handover.dispatch_id, handover.attempt, exc,
                )
        on_spawn = _record_spawn

    result = run_envelope_headless_plan(plan, permit, state_dir=state_dir, data_dir=data_dir, role=role,
                                        handover=handover, base_sha=base_sha, on_spawn=on_spawn)
    return result.returncode


# ---------------------------------------------------------------------------
# OI-1120 part 2 — dispatch register fill (the guard's reference source)
# ---------------------------------------------------------------------------

def _register_dispatch_created(
    plan: ExecutionPlan,
    permit: ExecutionPermit,
    spec: DispatchSpec,
    *,
    state_dir: Path,
) -> None:
    """Emit ``dispatch_created`` to the register at the moment the door
    commits to firing (permit issued, about to invoke the lane).

    OI-1105/OI-1120: none of the four lanes (tmux-spawn, provider, envelope,
    subprocess adapter) ever wrote this event, so
    ``report_to_receipt_converter._is_known_dispatch`` — the guard that cross-
    checks a report's dispatch_id against the register — had almost nothing
    to check against. One write site here, before the lane branch, covers
    every lane (``provider``, ``claude_headless``)
    so a future lane inherits the register entry for free instead of needing
    its own hook.

    Idempotent via ``dispatch_register.append_event_idempotent`` and never
    blocks the door: a register-write failure is an observability gap, not a
    reason to refuse work. The one exception is ``TestIsolationGuardError``
    (OI-1079), which must propagate so a test that lost its isolation fails
    loudly instead of silently writing into the real central store — the
    same contract ``dispatch_register.append_event`` already enforces
    internally; this call site must not re-swallow it.

    Deliberately omits ``project_id`` (no cross-project central-mirror
    write): ``state_dir`` here is already the door's own ADR-026-resolved
    per-project authority (``_resolve_data_dir`` / ``_authority_from_spec_path``),
    the same single write target ``_persist_route_decision`` and
    ``_persist_dispatch_row`` use. Passing ``project_id`` would additionally
    ask the register to mirror into ``~/.vnx-data/<project_id>`` — redundant
    in production (that IS ``state_dir`` there, so the mirror's own
    cutover guard no-ops it) and, under pytest with an isolated tmp
    ``state_dir``, indistinguishable from the exact leak class OI-1079
    closed even though this write was never headed to production.
    """
    from vnx_paths import TestIsolationGuardError  # noqa: PLC0415
    try:
        import dispatch_register  # noqa: PLC0415
        from gate_obligations import pr_number_from_pr_id  # noqa: PLC0415
        b3_override = _b3_override_for_plan(plan)
        dispatch_register.append_event_idempotent(
            "dispatch_created",
            dispatch_id=plan.dispatch_id,
            pr_number=pr_number_from_pr_id(spec.pr_id),
            terminal=spec.target_slot,
            gate=spec.gate,
            extra={
                "lane": plan.lane,
                "provider": plan.provider.value,
                "model": plan.model,
                "permit_fingerprint": f"{permit.plan_digest[:12]}-{permit.dispatch_id}",
                **({"override_b3": b3_override} if b3_override else {}),
            },
            state_dir=state_dir,
        )
    except TestIsolationGuardError:  # vnx-silent-except: OI-1079 — must fail the test loudly, never swallowed here
        raise
    except Exception as exc:  # vnx-silent-except: register bookkeeping must never block the door; dispatch_created is observability, not a gate
        logger.warning(
            "[dispatch_cli] WARN dispatch_created register emit failed for dispatch=%s: %s",
            plan.dispatch_id, exc,
        )


# ---------------------------------------------------------------------------
# OI-849 — route decision persistence
# ---------------------------------------------------------------------------

def _persist_route_decision(
    plan: ExecutionPlan,
    permit: ExecutionPermit,
    *,
    state_dir: Path,
    isolation_note: "Optional[str]" = None,
) -> None:
    """Persist the canonical routing decision alongside the permit fingerprint.

    Writes to two locations in the existing route_decisions stream:
    1. state_dir/route_decisions.ndjson — append-locked NDJSON record
    2. state_dir/route_decisions/<dispatch_id>.json — per-dispatch atomic file

    The stored canonical dict is the same one digest() hashes, so the fingerprint
    can be verified against it later — a stored decision that can't be linked to
    its permit would repeat the same problem one layer higher (OI-849).

    ``isolation_note`` (OI-1158): an optional loud isolation-guarantee warning
    (see ``_headless_isolation_guard``) stored as a SIBLING of ``decision``, not
    inside it — ``canonical_dict()``/``digest()`` deliberately excludes advisory
    fields, so this never perturbs the permit fingerprint. This is the
    "receipt-visible field" half of OI-1158's fix: the audit trail this door
    writes for every dispatch, closest in spirit to a receipt for callers who
    only have write access to this module.

    Never blocks the door: any failure logs a WARN and the dispatch continues.
    """
    import json as _json
    from datetime import datetime, timezone

    from state_writer import append_locked

    try:
        canonical = plan.canonical_dict()
        timestamp = datetime.now(timezone.utc).isoformat()
        record = {
            "timestamp": timestamp,
            "dispatch_id": plan.dispatch_id,
            "fingerprint": f"{permit.plan_digest[:12]}-{permit.dispatch_id}",
            "plan_digest": permit.plan_digest,
            "decision": canonical,
        }
        if isolation_note:
            record["isolation_warning"] = isolation_note
        b3_override = _b3_override_for_plan(plan)
        if b3_override:
            record["override_b3"] = b3_override

        # 1. Append to shared NDJSON under the sentinel + data-file locks.
        ndjson_path = state_dir / "route_decisions.ndjson"
        append_locked(ndjson_path, record)

        # 2. Write per-dispatch JSON atomically so receipt-converter and other
        #    consumers can look up a single dispatch's decision by id.
        per_dispatch_dir = state_dir / "route_decisions"
        per_dispatch_dir.mkdir(parents=True, exist_ok=True)
        per_dispatch_path = per_dispatch_dir / f"{plan.dispatch_id}.json"
        tmp = per_dispatch_path.with_suffix(".tmp")
        tmp.write_text(_json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(per_dispatch_path)

        logger.info(
            "[dispatch_cli] route decision persisted: dispatch=%s fingerprint=%s",
            plan.dispatch_id,
            f"{permit.plan_digest[:12]}-{permit.dispatch_id}",
        )
    except Exception as exc:  # vnx-silent-except: route-decision persistence is best-effort; must never block the door
        logger.warning(
            "[dispatch_cli] WARN route decision persist failed for dispatch=%s: %s",
            plan.dispatch_id,
            exc,
        )


def _commit_fire(
    plan: ExecutionPlan,
    permit: ExecutionPermit,
    spec: DispatchSpec,
    snapshot: RuntimeSnapshot,
    *,
    state_dir: Path,
    headless_isolation_warning: "Optional[str]",
) -> int:
    """The door's commit-to-fire point: book the B3 override, then record the fire.

    Every real (non-dry-run) fire funnels through here after stop-conditions, lane
    reachability, the gate obligation and the permit check have all passed. Two
    things happen, in order:

    1. The B3 override decision computed during snapshot build is booked
       fail-closed (``_book_b3_override_at_fire``). A ledger write failure refuses
       the fire with ``b3-override-ledger-error`` and nothing is dispatched.
    2. The canonical route decision and the ``dispatch_created`` event are recorded
       best-effort (never blocks).

    Returns 0 on success, 1 when the override booking refused the fire.
    """
    refusal = _book_b3_override_at_fire(snapshot, state_dir=state_dir)
    if refusal is not None:
        _emit_reject(Reject(refusal.code, refusal.message))
        return 1
    _persist_route_decision(plan, permit, state_dir=state_dir, isolation_note=headless_isolation_warning)
    _register_dispatch_created(plan, permit, spec, state_dir=state_dir)
    return 0


# ---------------------------------------------------------------------------
# run_dispatch — the single door
# ---------------------------------------------------------------------------

def _maybe_stage_escalation(plan, result, *, vspec, state_dir, data_dir) -> None:
    """On a provider-lane failure, classify it and — when the escalation table
    says climb — stage a human-promoted escalation followup.

    This is the production CALLER of ``stage_escalation_bundle`` (OI-1221's
    missing call site, wired dispatch 20260816-p6-escalate-tier-ds): the
    followup spec's ``tier_from``/``tier_to``/``parent_dispatch`` finally land on
    a real spec, so the receipt carries the chain-link. It STAGES ONLY — the
    operator promotes the bundle through the door; nothing is auto-fired.

    Never raises and never changes the failed dispatch's exit code: a failure
    class that must not climb (auth_rejected, unknown) or a staging error is
    reported loudly and the door returns the original failure unchanged.
    """
    spec = vspec.spec

    # The tier the failed attempt ran on (reverse-mapped from its model, or the
    # explicit escalation rung). Without it the attempt cannot be placed on the
    # cost ladder, so there is nothing to escalate from.
    tier_ran_on = plan.tier_to or plan.tier_from
    if not tier_ran_on:
        print(
            "[dispatch_cli] no escalation: failed attempt has no cost tier "
            f"(tier_to={plan.tier_to!r}, tier_from={plan.tier_from!r})",
            file=sys.stderr,
        )
        return

    from failure_classification import classify_failure_safe  # noqa: PLC0415

    classification = classify_failure_safe(
        status=result.status,
        error=result.error,
        completion_text=result.completion_text,
        timed_out=(result.status == "timeout"),
        provider=getattr(plan.provider, "value", str(plan.provider)),
        returncode=result.returncode,
        dispatch_id=plan.dispatch_id,
    )
    failure_class = classification["failure_class"]
    failure_reason = classification["failure_reason"]

    if failure_class is None:
        print(
            "[dispatch_cli] no escalation: classify_failure returned no class "
            f"(status={result.status!r}); cannot decide a climb",
            file=sys.stderr,
        )
        return

    # A same-tier retry already carries tier_from == tier_to; a second rejection
    # must then climb rather than retry forever on the same rung.
    retried = bool(plan.tier_from and plan.tier_to and plan.tier_from == plan.tier_to)

    from dispatch_bridge import stage_escalation_bundle  # noqa: PLC0415
    from headless_dispatch_writer import generate_dispatch_id  # noqa: PLC0415

    followup_id = generate_dispatch_id("escalate", spec.target_slot)
    instruction_text = (
        f"Escalation followup for rejected dispatch {plan.dispatch_id}\n"
        f"failure_class={failure_class}: {failure_reason}\n\n"
        f"{vspec.instruction_text}"
    )
    try:
        stage_escalation_bundle(
            rejected_dispatch_id=plan.dispatch_id,
            tier_from=tier_ran_on,
            failure_class=failure_class,
            retried=retried,
            instruction_text=instruction_text,
            dispatch_id=followup_id,
            role=spec.role,
            target_slot=spec.target_slot,
            project_id=spec.project_id,
            gate=spec.gate,
            dispatch_paths=tuple(
                {
                    "path": str(dp.path),
                    "access": dp.access.value,
                    "materialize_at_cwd": dp.materialize_at_cwd,
                }
                for dp in vspec.normalized_paths
            ),
            deadline_seconds=spec.deadline_seconds,
            base_ref=spec.base_ref,
            task_class=plan.task_class,
            env=dict(os.environ),
            state_dir=state_dir,
            data_dir=data_dir,
            # OI-1634: an escalation continues the SAME dispatch chain as the
            # rejected attempt (see stage_escalation_bundle's own comment on
            # track_id — it never guesses), so it must inherit that attempt's
            # track from the rejected dispatch's own validated spec.
            track_id=spec.track_id,
        )
    except ValueError as exc:
        # A decision outcome that refuses to stage: unknown class, auth_rejected,
        # or an already-topped ladder. Reported loud, never a silent no-op.
        print(f"[dispatch_cli] no escalation: {exc}", file=sys.stderr)
        return
    except Exception as exc:  # vnx-silent-except: escalation staging is best-effort; a staging error must not change the failed dispatch's exit code
        print(f"[dispatch_cli] escalation staging failed: {exc}", file=sys.stderr)
        return
    print(
        f"[dispatch_cli] escalation followup staged: {followup_id} "
        f"({failure_class}: {tier_ran_on} -> promote through the door)",
        file=sys.stderr,
    )


# ---------------------------------------------------------------------------
# Point 1 (golf 1A) — hervuur-wachter: the door refuses a dispatch_id that
# already carries a terminal receipt, a route decision, or a runtime
# end-state, unless the caller passes an explicit --refire reason.
# ---------------------------------------------------------------------------

_TERMINAL_RECEIPT_STATUSES = _RV_SUCCESS_STATUSES | _RV_HARD_FAILURE_STATUSES
# failure_classification.PROVIDER_SWITCHED_OFF: a provider-switch refusal, never evidence of a run.
_SWITCHED_OFF_CLASS = "provider_switched_off"
_RECEIPTS_FILENAME_REFIRE = "t0_receipts.ndjson"
_ROUTE_DECISIONS_FILENAME = "route_decisions.ndjson"

# "runtime end-state" for refire purposes: a dispatch_id whose row in
# runtime_coordination.db already sits in one of these states already ran to
# some conclusion under this exact dispatch_id. completed/expired/dead_letter
# are the state machine's own TERMINAL_DISPATCH_STATES (no outgoing
# transitions at all — coordination_db.DISPATCH_TRANSITIONS). failed_delivery
# and timed_out are NOT structurally terminal (a supervisor can still bounce
# them through `recovered`), but for THIS dispatch_id, fired through THIS
# door, they are already "already ran and ended badly" facts an operator must
# consciously override, not a state the door should silently refire past.
_REFIRE_RUNTIME_END_STATES = _RC_TERMINAL_DISPATCH_STATES | frozenset(
    {"failed_delivery", "timed_out"}
)

# Point 2 (golf 1A) cutover marker: the moment this dispatch's own fix
# started driving dispatch_id lifecycle through runtime_coordination.db for
# real (register_dispatch/transition_dispatch wiring, point 3 below).
# Measured 2026-09-04 on the live central store
# (~/.vnx-data/vnx-dev/state/runtime_coordination.db): every row's `state`
# sat in {proposed, ready, completed} — zero rows in queued/claimed/
# delivering/accepted/running/failed_delivery/timed_out/expired/dead_letter —
# i.e. the ACTIVE-lifecycle queue this refire-guard reads from
# (_REFIRE_RUNTIME_END_STATES) was empirically empty at this cutover. This
# constant is not decorative (cf. OI-1620, a marker with zero read-sites):
# _refire_guard_verdict below reads it to word the block reason so an
# operator can tell whether a hit predates the wiring; the guard's DB lookup
# itself, by construction, NEVER scans dispatches/pending/ — the queue it
# reads is exclusively runtime_coordination.db, keyed by dispatch_id, and a
# dispatch_id with no row in that table (the entire pre-cutover population)
# reads as "no runtime end-state", never as a scan-and-guess over the 2100+
# historical bundle directories.
_RUNTIME_QUEUE_CUTOVER = "2026-09-04T00:00:00Z"  # dispatch/20260904-deur-bezit-dispatch-toestand


def _find_terminal_receipt_status(dispatch_id: str, *, state_dir: Path) -> Optional[str]:
    """Return the last terminal-status receipt's status for dispatch_id, or None.

    "Terminal" = status in receipt_verdict.SUCCESS_STATUSES |
    HARD_FAILURE_STATUSES — never a locally overtyped vocabulary (CLAUDE.md).
    A cheap substring pre-filter (same pattern as
    envelope_govern_support._receipt_exists_for_dispatch) skips the json.loads
    cost for the overwhelming majority of non-matching lines; every candidate
    line is then fully parsed and compared on the exact dispatch_id field
    (not the substring) to rule out a collision like "foo-1" inside "foo-12".
    An absent/unreadable ledger is the ABSENCE of a known receipt, never an
    error — this is a pre-flight guard, not the receipt pipeline itself.

    A provider-switch refusal (failure_class ``provider_switched_off``) is passed over: the
    dispatch never ran, so it is no evidence that it already did, and the same dispatch_id
    fires once the operator switches the family back on. The door's refused-start receipt
    (``_is_start_refusal``, K-4c) is passed over for the same reason: ``blocked`` is a hard
    failure status, but the refire never reached a worker. So is the refused start on an ended
    claude login; a builder that ran and stopped on its login stays evidence of a run.
    """
    from failure_classification import is_login_refusal

    receipts_path = state_dir / _RECEIPTS_FILENAME_REFIRE
    if not receipts_path.exists():
        return None
    target = f'"dispatch_id":"{dispatch_id}"'
    last_status: Optional[str] = None
    try:
        with receipts_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if target not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("dispatch_id") != dispatch_id:
                    continue
                status = rec.get("status")
                if (status in _TERMINAL_RECEIPT_STATUSES
                        and rec.get("failure_class") not in (_SWITCHED_OFF_CLASS, "content_class_provider")  # neither ever ran
                        and not _is_start_refusal(rec) and not is_login_refusal(rec)):
                    last_status = status
    except OSError:
        return None
    return last_status


def _is_start_refusal(receipt: dict) -> bool:
    """True only for the door's refused-start receipt (``_owner_hand_over``, K-4c).

    Identified by the ``start-line-refused`` prefix the door stamps on ``failure_reason``
    (plus the refusal code); anything missing that prefix — including a receipt with no
    reason at all — is not a start refusal and stays evidence of a run (fail closed).
    """
    return str(receipt.get("failure_reason") or "").startswith(dispatch_start.REFUSAL_CODE)


def _route_decision_exists(dispatch_id: str, *, state_dir: Path) -> bool:
    """True when route_decisions.ndjson already carries an entry for dispatch_id.

    A route decision is written once, right when "the door commits to
    firing" (_persist_route_decision, called on every real, non-dry-run
    fire) — its mere presence means this dispatch_id already went through
    the door for real at least once, independent of what happened after.
    """
    path = state_dir / _ROUTE_DECISIONS_FILENAME
    if not path.exists():
        return False
    target = f'"dispatch_id":"{dispatch_id}"'
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if target not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("dispatch_id") == dispatch_id:
                    return True
    except OSError:
        return False
    return False


def _runtime_end_state(dispatch_id: str, *, state_dir: Path) -> Optional[str]:
    """Return dispatch_id's runtime_coordination.db state if it is a refire
    end-state (_REFIRE_RUNTIME_END_STATES), else None.

    Reads EXCLUSIVELY from runtime_coordination.db's dispatches table, keyed
    by dispatch_id — never a directory scan of dispatches/pending/ (point 2,
    golf 1A). A missing DB, missing table, or absent row is "no end-state",
    not an error: the pre-cutover population (and any dispatch_id that never
    fired) has no row at all, and that reads as clear-to-fire, exactly as
    intended.
    """
    db_path = _tracks_db_path(state_dir)
    if not db_path.exists():
        return None
    import sqlite3 as _sqlite3
    try:
        conn = _sqlite3.connect(str(db_path), timeout=10.0)
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dispatches'"
            ).fetchone() is None:
                return None
            row = conn.execute(
                "SELECT state FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)
            ).fetchone()
        finally:
            conn.close()
    except _sqlite3.Error:
        return None
    if row is None:
        return None
    state = row[0]
    return state if state in _REFIRE_RUNTIME_END_STATES else None


def _refused_before_start(dispatch_id: str, *, state_dir: Path, project_id: Optional[str]) -> Optional[str]:
    """OI-3829: the code of the latest refused start when the ledger and the store prove that no
    earlier fire of this id got past the start line, else None. Anything unreadable is None."""
    import sqlite3 as _sqlite3
    from ndjson_io import NdjsonCorruptionError, read_ndjson_strict

    allowed = dispatch_start.REFUSALS_BEFORE_START_LINE
    db_path = _tracks_db_path(state_dir)
    # Without start lines (ledger_lifecycle off) their absence proves nothing.
    if not project_id or not dispatch_start.lifecycle_enabled() or not db_path.is_file():
        return None
    try:
        if dispatch_start._lifecycle_lines(state_dir, project_id, dispatch_id)[0]:
            return None
        records = read_ndjson_strict(state_dir / _RECEIPTS_FILENAME_REFIRE, lambda raw: dispatch_id in raw)
        codes = []
        for rec in records:
            if not isinstance(rec, dict) or rec.get("dispatch_id") != dispatch_id or not _is_start_refusal(rec):
                continue
            # The door's refusal receipt carries no project_id; this ledger is the project's own store.
            if rec.get("project_id") in (None, project_id):
                codes.append(str(rec["failure_reason"]).partition(":")[2].partition(":")[0].strip())
        if not codes or not set(codes) <= allowed:
            return None
        key = (dispatch_id, project_id)
        conn = _sqlite3.connect(str(db_path), timeout=10.0)
        try:
            row = conn.execute("SELECT state, attempt_count FROM dispatches "
                               "WHERE dispatch_id = ? AND project_id = ?", key).fetchone()
            attempts = conn.execute("SELECT state, failure_reason FROM dispatch_attempts "
                                    "WHERE dispatch_id = ? AND project_id = ?", key).fetchall()
        finally:
            conn.close()
    except (dispatch_start.StartRefused, NdjsonCorruptionError, OSError, _sqlite3.Error):
        return None  # vnx-silent-except: unreadable is no proof; the guard stays blocking
    state, counted = row if row is not None else (None, 0)
    if state not in (None, "failed_delivery") or counted != len(attempts):
        return None
    if any(status != "failed" or reason not in allowed for status, reason in attempts):
        return None
    return codes[-1]


def _refire_guard_verdict(
    dispatch_id: str, *, state_dir: Path, refire_reason: Optional[str],
    project_id: Optional[str] = None,
) -> Optional[str]:
    """Return a block reason when dispatch_id already carries prior evidence
    and no explicit --refire reason was supplied. None means clear to fire.

    Evidence, checked in order (cheapest/most-conclusive first): a terminal
    receipt, a route decision, a runtime end-state. Any one hit blocks, except that a
    route decision or end state does not when ``_refused_before_start`` proves that no
    earlier fire got past the start line (OI-3829).
    """
    if refire_reason and refire_reason.strip():
        return None

    receipt_status = _find_terminal_receipt_status(dispatch_id, state_dir=state_dir)
    if receipt_status is not None:
        return (
            f"dispatch_id={dispatch_id!r} already carries a terminal receipt "
            f"(status={receipt_status!r})"
        )

    never_ran = _refused_before_start(dispatch_id, state_dir=state_dir, project_id=project_id)
    if never_ran is None and _route_decision_exists(dispatch_id, state_dir=state_dir):
        return (
            f"dispatch_id={dispatch_id!r} already carries a route decision "
            f"(the door already fired it for real at least once)"
        )

    end_state = _runtime_end_state(dispatch_id, state_dir=state_dir)
    if end_state is not None and never_ran is None:
        return (
            f"dispatch_id={dispatch_id!r} already reached runtime end-state "
            f"{end_state!r} (runtime-queue cutover: {_RUNTIME_QUEUE_CUTOVER})"
        )

    return None


# ---------------------------------------------------------------------------
# Point 3 (golf 1A) — the rest of the state-machine wiring: driving the row
# _persist_dispatch_row registered/claimed above through to a real outcome
# (delivering -> accepted -> running -> completed/failed_delivery), reached
# via the SAME runtime_state_machine.transition_dispatch (runtime_coordination
# facade). No second model.
# ---------------------------------------------------------------------------

def _owner_transition(
    dispatch_id: str, to_state: str, *, state_dir: Path,
    reason: Optional[str] = None, metadata: Optional[dict] = None,
    project_id: Any = _PROJECT_ID_UNSET,
) -> None:
    """Best-effort: drive the door-owned dispatch row to to_state.

    transition_dispatch_idempotent so a duplicate call (e.g. a second failure
    path also landing on failed_delivery) is a safe no-op instead of a raised
    DuplicateTransitionError. Never blocks the door: any failure (missing
    row — _persist_dispatch_row itself failed earlier or hit the idempotent
    no-op path; missing DB; unreachable transition) is recorded via
    _record_bookkeeping_failure and swallowed, exactly like every other
    door-bookkeeping site in this module.

    The one exception is a row already in a terminal state (completed, expired,
    dead_letter, withdrawn): a ``--refire`` of such a row does not own it, and a
    transition out of a terminal state cannot exist. That is no bookkeeping
    failure (OI-2482), so it is named on stderr and not booked as a fact.
    """
    try:
        with _rc_get_connection(state_dir) as conn:
            _rc_transition_dispatch_idempotent(
                conn, dispatch_id=dispatch_id, to_state=to_state,
                actor="door", reason=reason, metadata=metadata,
                project_id=project_id,
            )
            conn.commit()
    except _RcDuplicateTransitionError as exc:  # vnx-silent-except: a terminal row is not the door's to move (OI-2482)
        print(f"[dispatch_cli] dispatch {dispatch_id} is terminal ({exc.current_state}); "
              f"the door leaves the row there ({to_state} not applied)", file=sys.stderr)
    except Exception as exc:  # vnx-silent-except: owner-state transition is best-effort; door must never block on it
        _record_bookkeeping_failure(
            f"_owner_transition:{to_state}", dispatch_id, exc, state_dir=state_dir,
        )


def _resolve_start_base_sha(plan: ExecutionPlan) -> "tuple[Path, str]":
    """Resolve the dispatch base ONCE, in the consumer repo the lanes build in.

    OI-2510 point 5: the base must be resolved in the same consumer root
    ``create_dispatch_worktree`` uses (``resolve_consumer_project_root``), never in
    the engine checkout ``dispatch_cli.__file__`` lives in — in a central install
    that checkout is ``~/.vnx-system``, so it would record the fabric's base (or
    refuse a consumer-only branch) while the worker builds somewhere else. The
    returned commit is immutable: the same sha goes to ``dispatch_start.begin`` and
    down to ``create_dispatch_worktree``, so the start line and the worktree can
    never name different commits when a ref moves between the two.

    A missing consumer root or an unresolvable ref is a named ``StartRefused``:
    the caller refuses before the hand-over, so no line, no slot and no worker.

    K-4b round 2 (codex on 30b21e0f): because the door now hands
    ``create_dispatch_worktree`` a full sha, that function's own ``git fetch
    origin <branch>`` never runs — a stale local ``origin/main`` would silently
    start every worker, legacy included, on an old commit, and a branch that
    exists upstream but was not fetched yet would be refused. So the fetch comes
    back here, BEFORE the resolution, through the SAME helper
    ``create_dispatch_worktree`` uses (``fetch_remote_base``): same command, same
    best-effort semantics — a failed fetch warns and resolution decides, exactly
    as on main. A full sha or a local ref is never fetched (the helper is a no-op
    for a non-``origin/`` ref).
    """
    from dispatch_worktree_isolation import (  # noqa: PLC0415
        fetch_remote_base, resolve_consumer_project_root,
    )
    try:
        consumer_root = resolve_consumer_project_root()
    except Exception as exc:  # a base that cannot be located refuses the start (fail closed)
        raise dispatch_start.StartRefused(
            "consumer_root_unresolved",
            f"cannot resolve the consumer project root for the start line: {exc}") from exc
    base_ref = (plan.base_ref or "origin/main").strip() or "origin/main"
    # Best-effort, remote refs only — never blocks on a failed fetch. A full sha
    # or a local branch is not fetched at all (the helper is a no-op for them;
    # the call-site guard keeps it un-called, so "no fetch for a sha" is
    # observable and true).
    if base_ref.startswith("origin/"):
        fetch_remote_base(consumer_root, base_ref)
    try:
        probe = subprocess.run(
            ["git", "-C", str(consumer_root), "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
            capture_output=True, text=True, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise dispatch_start.StartRefused(
            "base_ref_unresolved",
            f"cannot resolve base ref {base_ref!r} in the consumer repo {consumer_root}: {exc}") from exc
    sha = probe.stdout.strip()
    if probe.returncode != 0 or not sha:
        raise dispatch_start.StartRefused(
            "base_ref_unresolved",
            f"base ref {base_ref!r} does not resolve in the consumer repo {consumer_root}: "
            f"{(probe.stderr or '').strip() or 'git rev-parse failed'}")
    return consumer_root, sha


def _warn_refire(refire_reason: Optional[str], dispatch_id: str) -> None:
    """The explicit ``--refire`` reason, logged once at the door."""
    if refire_reason and refire_reason.strip():
        logger.warning(
            "[dispatch_cli] REFIRE dispatch_id=%s reason=%s",
            dispatch_id, refire_reason.strip(),
        )


def _finalize_door_exit(handover, *, state_dir: Path, reason: str) -> None:
    """ADR-045 (K-5): the door's own exit publishes its end line too.

    The lanes finalize every exit they reach; this covers what escapes them — a
    lock-wait timeout before the slot, a violated invariant, any uncaught error
    — and is a no-op without a v3 hand-over, so a legacy fire behaves exactly as
    it did on the K-4c head. Never raises (``finalize_exit`` logs and swallows a
    finalizer failure): a door-side end line must not change the exit code.
    """
    dispatch_exit.finalize_exit(handover, state_dir=state_dir, status="failure", reason=reason)


#: ADR-045 plan row 6 (K-6b): the door's sweep may spend at most this long before the hand-over.
DOOR_SWEEP_BUDGET_SECONDS = 2.0


def _door_lifecycle_sweep(state_dir: Path, project_id: str) -> None:
    """ADR-045 §6 + plan row 6: one bounded sweep per real fire, before the hand-over.

    A sweep that raises, or one that hits its budget with items left, is ONE stderr
    line: it never refuses the fire or changes its exit code.
    """
    try:
        from dispatch_lifecycle import sweep  # noqa: PLC0415

        result = sweep(state_dir=state_dir, project_id=project_id,
                       budget_seconds=DOOR_SWEEP_BUDGET_SECONDS)
    except Exception as exc:  # vnx-silent-except: maintenance only; the fire must not be refused or changed by it
        print("[dispatch_cli] [WARN] lifecycle sweep failed before the hand-over: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return
    if result.budget_exhausted:
        print(f"[dispatch_cli] [WARN] lifecycle sweep left {result.budget_left} item(s); "
              "the next sweep continues", file=sys.stderr)


def _owner_hand_over(
    plan: ExecutionPlan, spec: DispatchSpec, *, project_id: str, spec_file: Path,
    state_dir: Path, attempt_id: Optional[str],
) -> "tuple[Optional[dispatch_start.Handover], Optional[str]]":
    """Point 3 + K-4b: claimed -> delivering, then the start line at the hand-over.

    The ledger line precedes the row's ``lifecycle_mode`` stamp, the slot and the
    spawn (ADR-045 §1), and this is the door's ONE call into
    ``dispatch_start.begin()`` for both lanes. On ``StartRefused`` the attempt THIS
    door owns is closed the same way a caught-before-spawn failure already is
    (``_owner_finish``, as the lock-wait timeout path does), with the refusal code
    as its reason; another live attempt of the same dispatch is never touched.
    Every refusal is booked as ONE ``blocked``/``delivery_refused`` receipt
    (``_record_door_refusal_receipt``, K-4c), owned attempt or not: ADR-005 keeps
    the decision in the ledger even when no row may be touched.
    Returns ``(None, None)`` after printing ``REJECT [start-line-refused]`` so the
    caller returns without entering the slot or the lane.

    On success returns the ``Handover`` (the caller passes it to the lane) and the
    one immutable base sha the door resolved (also handed to worktree creation).
    """
    _owner_transition(
        spec.dispatch_id, "delivering", state_dir=state_dir,
        reason="handing off to lane executor", project_id=spec.project_id,
    )
    try:
        _consumer_root, base_sha = _resolve_start_base_sha(plan)
        handover = dispatch_start.begin(
            project_id=project_id, dispatch_id=spec.dispatch_id, role=spec.role,
            base_sha=base_sha, spec_file=spec_file, target_slot=plan.target_id,
            state_dir=state_dir,
            identity={"track_id": spec.track_id, "parent_dispatch": plan.parent_dispatch,
                      "provider": getattr(plan.provider, "value", plan.provider), "model": plan.model,
                      "task_class": plan.task_class, "tier_from": plan.tier_from, "tier_to": plan.tier_to})
    except dispatch_start.StartRefused as exc:
        print(f"[dispatch_cli] REJECT [{dispatch_start.REFUSAL_CODE}]: {exc.code}: {exc.detail}",
              file=sys.stderr)
        label = f"{dispatch_start.REFUSAL_CODE}: {exc.code}"
        _record_door_refusal_receipt(
            plan, spec, state_dir=state_dir, error=label,
            failure_reason=" ".join(f"{label}: {exc.detail}".split())[:300],
            booked_as="start_line_refusal_receipt")
        if attempt_id is not None:
            _owner_finish(spec.dispatch_id, attempt_id, state_dir=state_dir,
                          success=False, failure_reason=exc.code, project_id=spec.project_id)
        return None, None
    if handover.mode_write != dispatch_start.MODE_WRITE_OK:
        # The ledger line landed (dispatch_start already logged the failure); the
        # row is only a projection, so the fire goes on — but never silently.
        print(
            f"[dispatch_cli] [WARN] hand-over row projection {handover.mode_write} "
            f"for dispatch {handover.dispatch_id} attempt {handover.attempt}; "
            "the ledger line stands and the fire continues",
            file=sys.stderr,
        )
    return handover, base_sha


def _owner_update_attempt(
    attempt_id: Optional[str], state: str, *, dispatch_id: str, state_dir: Path,
    failure_reason: Optional[str] = None,
    project_id: Any = _PROJECT_ID_UNSET,
) -> None:
    """Best-effort: close out the dispatch_attempts row for attempt_id. No-op
    when attempt_id is None (registration/claim never produced one)."""
    if not attempt_id:
        return
    try:
        with _rc_get_connection(state_dir) as conn:
            _rc_update_attempt(
                conn, attempt_id=attempt_id, state=state,
                failure_reason=failure_reason, actor="door",
                project_id=project_id,
            )
            conn.commit()
    except Exception as exc:  # vnx-silent-except: attempt bookkeeping is best-effort; door must never block on it
        _record_bookkeeping_failure(
            f"_owner_update_attempt:{state}", dispatch_id, exc, state_dir=state_dir,
        )


def _owner_row_closed_by_finalizer(
    dispatch_id: str, *, state_dir: Path, project_id: Any = _PROJECT_ID_UNSET,
) -> bool:
    """True when the lifecycle finalizer already took the row to its end state.

    The finalizer leaves a row on completed, failed_delivery or timed_out
    (dispatch_lifecycle.END_STATE_TARGET values); from those the door's
    accepted hop is illegal. Best-effort: a failed read answers False.
    """
    try:
        from dispatch_lifecycle import END_STATE_TARGET
        with _rc_get_connection(state_dir) as conn:
            row = _dispatch_row(conn, dispatch_id, _resolve_project_scope(project_id))
        state = row["state"] if row else None
        return state in _RC_TERMINAL_DISPATCH_STATES or state in END_STATE_TARGET.values()
    except Exception:  # vnx-silent-except: state read is best-effort; the door walks the hops as before
        return False


def _owner_finish(
    dispatch_id: str, attempt_id: Optional[str], *, state_dir: Path,
    success: bool, failure_reason: Optional[str] = None,
    project_id: Any = _PROJECT_ID_UNSET,
) -> None:
    """Best-effort: drive the door-owned row from delivering through the
    terminal outcome (accepted -> running -> completed on success,
    -> failed_delivery on failure) and close the matching attempt.

    The door's execution is synchronous end-to-end (it blocks until the lane
    executor returns) — there is no separate mid-flight signal from
    _execute_claude_headless / run_envelope_plan to hang
    'accepted' (delivery acknowledged) and 'running' (execution in progress)
    on individually, so both are stamped together with the outcome rather
    than left unreached. Never blocks the door.

    A row the lifecycle finalizer already closed (OI-2592) is left alone: no
    hops, no bookkeeping failure. The attempt is still closed.
    """
    owned = _owner_row_closed_by_finalizer(dispatch_id, state_dir=state_dir, project_id=project_id)
    if not owned:
        _owner_transition(
            dispatch_id, "accepted", state_dir=state_dir,
            reason="lane executor returned", project_id=project_id,
        )
        _owner_transition(
            dispatch_id, "running", state_dir=state_dir,
            reason="lane executor returned", project_id=project_id,
        )
    if success:
        if not owned:
            _owner_transition(
                dispatch_id, "completed", state_dir=state_dir,
                reason="lane execution succeeded", project_id=project_id,
            )
        _owner_update_attempt(attempt_id, "succeeded", dispatch_id=dispatch_id, state_dir=state_dir,
                              project_id=project_id)
    else:
        if not owned:
            _owner_transition(
                dispatch_id, "failed_delivery", state_dir=state_dir,
                reason=failure_reason or "lane execution failed", project_id=project_id,
            )
        _owner_update_attempt(
            attempt_id, "failed", dispatch_id=dispatch_id, state_dir=state_dir,
            failure_reason=failure_reason, project_id=project_id,
        )


# Programme decision 309: VNX_CODEX_BUILDER admits a spec that names codex, never a choice of the router.
_ROUTER_CODEX_REJECT = Reject(
    "lane_unsandboxed",
    "provider=codex is refused as a builder: the router chose it for a provider=auto spec, and the router "
    "may not start a codex build. A spec has to name provider=codex itself (ADR-100 decision 4)",
)


def _vendor_reject(spec: DispatchSpec, project_id: Optional[str], state_dir: Optional[Path]) -> Optional[Reject]:
    """The vendor policy (ADR-131 decision 7), before an attempt, a lease or a worktree. No provider named asks for claude, the default model."""
    from vendor_policy import start_refusal  # noqa: PLC0415
    named = spec.provider != Provider.AUTO
    refusal = start_refusal((spec.provider if named else Provider.CLAUDE).value, project_id=project_id, state_dir=state_dir)
    return refusal and Reject(refusal[0], refusal[1] if named else f"{refusal[1]}; the dispatch names no provider")


def _route_provider_pre_validate(
    spec: DispatchSpec, project_id: Optional[str] = None, state_dir: Optional[Path] = None,
) -> "tuple[Optional[Reject], DispatchSpec, Optional[str]]":
    """Door step A: resolve provider+model via the smart router BEFORE validate().

    OI-962: the router fills in provider+model when the spec carries none (AUTO),
    then validate() tests the resolved values against constraints.  This keeps
    governance intact: a route that violates constraints is still rejected by the
    full validation chain — only the order changed.

    Returns ``(refusal, spec, door_route_reason)``. ``refusal`` is the Reject the
    door emits (the emit and the exit code stay at the door); ``spec`` carries the
    router's provider+model or the deterministic CLAUDE fallback.
    """
    door_route_reason: Optional[str] = None
    if (vendor_reject := _vendor_reject(spec, project_id, state_dir)) is not None:
        return vendor_reject, spec, door_route_reason
    if spec.provider != Provider.AUTO:
        return None, spec, door_route_reason
    try:
        from providers.provider_registry import RegistryLookupError  # noqa: PLC0415

        result = _resolve_router_pre_validate(spec)
    except RegistryLookupError as exc:
        # ADR-036 §2: an unknown provider/model is drift between the router and
        # the registry — reject loudly, never silently fall back to the default
        # lane. No dispatch, no receipt of a half-run.
        return Reject("router-registry-drift", str(exc)), spec, door_route_reason
    if result is not None and result.route is not None:
        new_provider, new_model, route_reason = result.route
        if new_provider == Provider.CODEX:
            return _ROUTER_CODEX_REJECT, spec, route_reason
        spec = dataclasses.replace(spec, provider=new_provider, model=new_model)
        return None, spec, route_reason
    # Router declined or could not resolve (T0, VNX_SMART_ROUTER_DISABLE, or a
    # classifier exception) — fall back to CLAUDE. OI-1050: this must set
    # provider AND model TOGETHER, in the same replace() call as the success path
    # above. Setting provider alone left spec.model=None, and the
    # workers-kimi-pinned "default" pin semantics then filled effective_model
    # from ITS OWN pin (kimi-k3) — producing provider=claude + model=kimi-k3,
    # which kimi-via-cli-only correctly rejects.
    #
    # OI-1187: the fallback model is tier-aware. A tier-high dispatch whose
    # routing failed must never silently land on sonnet (a quality class drop);
    # it falls back to opus-5 (equal class) instead. Only when the classifier
    # did not determine a tier (or the router returned None on an unexpected
    # error) does the historical "sonnet" default apply.
    tier = result.tier if result is not None else None
    fallback_model = _tier_aware_fallback_model(tier, spec.model)
    spec = dataclasses.replace(spec, provider=Provider.CLAUDE, model=fallback_model)
    decline_reason = result.decline_reason if result is not None else None
    if decline_reason:
        door_route_reason = (
            f"smart-router:no-route,reason={decline_reason},fallback={fallback_model}"
        )
    else:
        door_route_reason = f"smart-router:no-route,fallback={fallback_model}"
    return None, spec, door_route_reason


def _fill_gate_and_check_required(
    vspec: ValidatedSpec, door_route_reason: Optional[str],
) -> "tuple[Optional[Reject], ValidatedSpec, Optional[str]]":
    """Door step B: fill the review-gate from the router, then require one.

    Punt 7 (gate-weight-by-variant): the gate reason is merged into
    door_route_reason so the chosen variant + reason are visible in the dry-run
    output and carried on the plan (route_reason), never a silent lighter gate.
    An unreadable VNX_DEFAULT_REVIEW_STACK refuses the dispatch BY NAME rather
    than falling back to a hardcoded gate (see _primary_review_gate). The
    fallback is what made every obligation declare codex_gate for a project
    whose operator had routed review to glm_gate (2026-09-19, mission-control).

    Returns ``(refusal, vspec, door_route_reason)``; the door emits the refusal
    and returns the exit code. A writing dispatch with an empty gate after
    router derivation is a governance decision that was never made, not a valid
    "no gate": the gate can only still be empty here when the router raised
    (fail-open path in _resolve_gate_via_router) or the spec is read-only.
    Refuse the writing case loudly; a read-only dispatch with no gate proceeds
    (no write, no PR) and records a countable no-gate obligation via
    _register_gate_obligation.
    """
    try:
        vspec, gate_reason = _resolve_gate_via_router(vspec)
    except ReviewGateConfigError as exc:
        return Reject("gate-config-unreadable", str(exc)), vspec, door_route_reason
    if gate_reason:
        door_route_reason = (
            f"{door_route_reason};{gate_reason}" if door_route_reason else gate_reason
        )
    if not (vspec.spec.gate or "").strip() and _spec_is_writing(vspec.spec):
        return Reject(
            "gate-required",
            "writing dispatch has no review gate: the spec carries no gate and "
            "smart-router derivation produced nothing (fail-open). Declare an "
            "explicit gate on the spec or fix the router; refusing to run "
            "unreviewed.",
        ), vspec, door_route_reason
    return None, vspec, door_route_reason


def _resolve_door_authority(
    spec_file: Path, spec_project_id: "str | None" = None,
) -> "Optional[tuple[str, Path, Path, Path]]":
    """Resolve (project_id, repo_root, data_dir, state_dir) for this spec file.

    Authority = where the bundle is PHYSICALLY staged, not ambient CWD/env. In a
    central install the door's CWD is the shared engine tree (its stray
    .vnx-project-id would mis-resolve every consumer to the wrong project). Fall back to
    spec identity, then canonical store/marker/environment resolution when the
    spec is outside the staged-bundle layout (ad-hoc/test specs).

    ADR-007 independent-authority cross-check (codex gate PR #1093): when the
    OPERATOR explicitly pins the tenant / data root (VNX_PROJECT_ID /
    VNX_DATA_DIR_EXPLICIT), the staged-bundle authority MUST agree. This restores
    the anti-redirect guard whenever an independent authority exists — a bundle
    staged under a different project's store than the pinned one is a
    cross-project redirect and is rejected. Without an explicit pin (the common
    central-install case) the store's filesystem write-access is the trust
    boundary (PR-4d: the data root is OPERATOR config; the threat model is our
    own agents, not an external adversary).

    Emits the rejection itself and returns None on a cross-project redirect; the
    caller only returns the exit code.
    """
    derived_pid, derived_data_dir = _authority_from_spec_path(spec_file)
    if derived_pid:
        env_pid = (os.environ.get("VNX_PROJECT_ID") or "").strip()
        if env_pid and env_pid != derived_pid:
            _emit_reject(Reject(
                "project-mismatch",
                f"staged-bundle project_id={derived_pid!r} != pinned VNX_PROJECT_ID={env_pid!r}; "
                "caller cannot redirect state to another project",
            ))
            return None
        if os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1":
            explicit = (os.environ.get("VNX_DATA_DIR") or "").strip()
            if (
                explicit
                and derived_data_dir is not None
                and Path(explicit).resolve() != derived_data_dir.resolve()
            ):
                _emit_reject(Reject(
                    "project-mismatch",
                    f"staged-bundle data_dir={derived_data_dir} != pinned VNX_DATA_DIR={explicit}; "
                    "refusing to write state outside the operator-pinned data root",
                ))
                return None

    project_id = _resolve_project_id(derived_pid or spec_project_id)
    repo_root = _resolve_repo_root()
    data_dir = derived_data_dir or _resolve_data_dir(project_id)
    return project_id, repo_root, data_dir, data_dir / "state"


def _load_spec_with_track_override(
    spec_file: Path, track_id_override: Optional[str],
) -> "Optional[DispatchSpec]":
    """Load the spec file and apply the --track override; None on a bad spec.

    OI-1639: --track stamps spec.track_id BEFORE validate()/build_runtime_snapshot(),
    so the TL-D1 machinery (_check_track_link_verdict, _persist_track_id) sees it
    exactly as if the staged spec had carried the value, and an empty/whitespace
    override is treated as "not given" (never overwrites a staged track_id).

    Emits the spec-parse rejection itself and returns None; the caller only
    returns the exit code.
    """
    try:
        spec = load_spec(spec_file)
    except Exception as exc:
        _emit_reject(Reject("spec-parse-error", str(exc)))
        return None
    if track_id_override and track_id_override.strip():
        spec = dataclasses.replace(spec, track_id=track_id_override.strip())
    return spec


def _refire_guard_reject(
    spec: DispatchSpec, *, state_dir: Path, refire_reason: Optional[str],
) -> "Optional[Reject]":
    """Point 1 (golf 1A) — hervuur-wachter: refuse a dispatch_id that already
    carries a terminal receipt, a route decision, or a runtime end-state, unless
    the caller supplied an explicit --refire reason. Checked before any
    router/validate work is spent on a dispatch_id that already ran; the
    non-blocking refire warning is emitted on the allow path.
    """
    refire_block = _refire_guard_verdict(
        spec.dispatch_id, state_dir=state_dir, refire_reason=refire_reason,
        project_id=spec.project_id,
    )
    if refire_block:
        return Reject(
            "refire-blocked",
            f"{refire_block}; pass --refire REASON to override",
        )
    _warn_refire(refire_reason, spec.dispatch_id)
    if not (refire_reason or "").strip():
        code = _refused_before_start(spec.dispatch_id, state_dir=state_dir, project_id=spec.project_id)
        if code is not None:
            print(f"[dispatch_cli] earlier start of {spec.dispatch_id} was refused ({code}); firing again",
                  file=sys.stderr)
    return None


def _load_door_input(spec_file: Path, track_id_override: Optional[str]):
    """Resolve identity before any routing; return None with a diagnostic on refusal."""
    spec = _load_spec_with_track_override(spec_file, track_id_override)
    if spec is None:
        return None
    try:
        authority = _resolve_door_authority(spec_file, spec.project_id)
    except TenantUnresolved as exc:
        _emit_reject(Reject("project_id_unresolved", str(exc)))
        return None
    if authority is None:
        return None
    project_id, repo_root, data_dir, state_dir = authority
    if spec.project_id is None or spec.project_id == "":
        spec = dataclasses.replace(spec, project_id=project_id)
    return spec, project_id, repo_root, data_dir, state_dir


def run_dispatch(
    spec_file: Path,
    *,
    dry_run: bool = False,
    refire_reason: Optional[str] = None,
    stop_conditions_override_reason: Optional[str] = None,
    track_id_override: Optional[str] = None, predecessor_override_reason: Optional[str] = None, overlap_override_reason: Optional[str] = None, max_live: Optional[int] = None,
) -> int:
    """Turn a spec file into a governed dispatch for BOTH lanes.

    Returns 0 on success, 1 on any reject or execution failure.
    When dry_run=True, prints plan + permit fingerprint and spawns nothing.
    """
    resolved = _load_door_input(spec_file, track_id_override)
    if resolved is None:
        return 1
    spec, project_id, repo_root, data_dir, state_dir = resolved

    reject = _refire_guard_reject(spec, state_dir=state_dir, refire_reason=refire_reason)
    if reject is not None:
        _emit_reject(reject)
        return 1

    # OI-962: resolve provider+model via smart router BEFORE validate().
    reject, spec, door_route_reason = _route_provider_pre_validate(spec, project_id, state_dir)
    if reject is not None:
        _emit_reject(reject)
        return 1

    vspec = validate(spec, project_id=project_id, repo_root=repo_root)
    if isinstance(vspec, Reject):
        _emit_reject(vspec)
        return 1

    # Punt 7 + dispatch-20260816-gate-never-skippable: fill the gate from the
    # router when the spec is silent, then refuse a writing spec left gate-less.
    reject, vspec, door_route_reason = _fill_gate_and_check_required(vspec, door_route_reason)
    if reject is not None:
        _emit_reject(reject)
        return 1

    # Point 3 (golf 1A): the door-owned dispatch_attempts row for this fire,
    # or None when registration/claim did not produce one (best-effort —
    # see _persist_dispatch_row). None for dry_run (that block never runs).
    attempt_id: Optional[str] = None
    # ADR-045 (K-5): the hand-over this fire owns, once it has one. Bound here so
    # the outer handlers below can finalize an exit that never reached the lane.
    handover: Optional[dispatch_start.Handover] = None

    # P1-#1: wrap everything after validate in try/except — door never panics
    try:
        snapshot = build_runtime_snapshot(
            vspec, data_dir=data_dir, spec_file=spec_file,
            stop_conditions_override_reason=stop_conditions_override_reason,
            dry_run=dry_run, predecessor_override_reason=predecessor_override_reason,
        )

        plan = _compile_plan_checked(vspec, snapshot)
        if isinstance(plan, Reject):
            _emit_reject(plan)
            return 1

        # Merge the door route reason into the plan so it's visible in dry-run
        # output and carried on the ExecutionPlan.
        # OI-1158: loud isolation-guarantee warning for lanes the door cannot
        # structurally verify (currently: claude_headless). Merged onto
        # plan.warnings — the same mechanism door_route_reason and the D4
        # model-tier warnings already use — so it surfaces in dry-run output
        # via _print_plan AND is available below for the real-execution print
        # and the route-decision receipt field. None for every other lane.
        plan, headless_isolation_warning = _merge_plan_warnings(plan, door_route_reason)

        # OI-1248: lane reachability is established HERE — right after the plan
        # is final and BEFORE the door commits to firing (permit, dispatch row,
        # spawn). A lane that is a KNOWN-rejected fact (a recent auth/quota
        # receipt for the same provider in the ledger) refuses to fire on BOTH
        # the dry-run and the real path, so the second dispatch that would die
        # on the same lane error never gets a worker. The old call sat at the
        # tail of the dry-run branch: it ran only when --dry-run was passed,
        # only after _print_plan, and never on a real fire — the 2026-08-16
        # kimi stampede (nine dispatches, one quota 403, eight minutes) fired
        # blind because a real fire never checked reachability at all.
        # Provider-schakelaar B: the operator's switch is asked first (_lane_verdict).
        lane_reject = _lane_verdict(plan, vspec.spec, project_id=project_id, state_dir=state_dir, dry_run=dry_run)
        if lane_reject is not None:
            _emit_reject(lane_reject)
            return 1

        overlap_reject, attempt_id = _check_and_claim_in_section(
            vspec, plan, snapshot, repo_root, state_dir, overlap_override_reason, refire_reason, dry_run, predecessor_override_reason, max_live)
        if overlap_reject is not None:
            _emit_reject(overlap_reject)
            return 1

        if not dry_run:
            # OI-876/OI-881: a declared gate is an obligation, not decoration.
            # Registered here — right after the dispatch is irrevocably
            # accepted — so every accepted dispatch with gate=<name> has a
            # checkable evidence trail from this point on.
            # OI-1617: a gate-bearing dispatch whose obligation could not be
            # registered is refused here, before any worker/adapter is
            # invoked — see _register_gate_obligation's docstring for why a
            # swallowed failure on this route reproduces OI-1617.
            gate_obligation_verdict = _register_gate_obligation(vspec.spec, state_dir=state_dir)
            if gate_obligation_verdict is not None:
                _emit_reject(Reject(gate_obligation_verdict.code, gate_obligation_verdict.message))
                return 1

            # TL-D1: export the resolved track_id alongside VNX_CURRENT_DISPATCH_ID and
            # persist it onto the dispatch tracker row so D2 can propagate it to
            # track.pr_ref on merge; then the plan scope may move up (P1).
            # Best-effort — never blocks the door.
            # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): export the
            # resolved fields so the worker (and any worker-authored
            # receipt) inherits them — the receipt writers read these env vars as
            # a fallback when the caller did not pass explicit values. Only set
            # when present, so unrelated dispatches keep a clean env.
            # OI-1137: the work-ref / pr-id are exported so the phantom-guard can
            # weigh the pushed branch diff for a fix-forward dispatch (its own worktree reads
            # empty). Same fallback pattern as VNX_PARENT_DISPATCH above.
            # The resolved model is exported too, so governance corrective
            # receipts (phantom_guard / pr_enforcement) can record the model the
            # dispatch ran without threading a parameter through every call site.
            # Attribution fix: export the dispatch's real provider and terminal
            # on the same fallback contract, so a corrective rejection receipt
            # (phantom_guard / pr_enforcement) is attributable even when a call
            # site does not thread them explicitly. A lane that passes the
            # values explicitly always wins.
            _export_worker_env(plan, vspec.spec, state_dir=state_dir)

        permit = issue_permit(plan)
        try:
            require_permit(plan, permit)  # P1-#6: door backstop for BOTH lanes
        except PermissionError as exc:
            raise _InvariantViolation(f"permit invariant breached: {exc}") from exc
        fp = fingerprint(permit)
        logger.info("[dispatch_cli] permit fingerprint: %s", fp)

        # OI-849: persist the full canonical routing decision alongside the
        # permit fingerprint so "which model got this task and why" is
        # answerable after the fact. Best-effort — never blocks the door.
        # OI-1120 part 2: fill the register's dispatch_created event here too —
        # same "door commits to firing" moment, one write site for every lane.
        # R1d: the B3 override line(s) are booked at this commit-to-fire point —
        # after stop-conditions, lane reachability, the gate obligation and the
        # permit check all passed, and before the lane is invoked. Fail-closed:
        # a ledger write failure refuses the fire here with nothing dispatched.
        if not dry_run:
            if _commit_fire(plan, permit, vspec.spec, snapshot, state_dir=state_dir,
                            headless_isolation_warning=headless_isolation_warning):
                return 1

        if dry_run:
            _print_plan(plan, fp, spec=vspec.spec)
            return 0

        # K-6b (plan row 6): one bounded sweep of this project's store, guarded.
        _door_lifecycle_sweep(state_dir, project_id)

        # Point 3 (golf 1A) + K-4b (ADR-045 §1/§5): claimed -> delivering, then the
        # dispatch_started line at the hand-over — one call into dispatch_start.begin
        # for both lanes, before the slot and the spawn. A refused start returns None
        # and has already closed this door's own attempt; nothing enters the slot.
        handover, start_base_sha = _owner_hand_over(
            plan, vspec.spec, project_id=project_id, spec_file=spec_file, state_dir=state_dir, attempt_id=attempt_id)
        if handover is None:
            return 1

        return _run_lane(plan, permit, vspec, state_dir=state_dir, data_dir=data_dir, handover=handover,
                         base_sha=start_base_sha, attempt_id=attempt_id, headless_isolation_warning=headless_isolation_warning)

    except _InvariantViolation as exc:
        return _invariant_violation_exit(vspec, handover, exc, state_dir=state_dir)
    except LockWaitTimeout as exc:
        # Point 5 (golf 1A): serialize_lane's own lock-wait timeout — no free
        # claude-lane slot within _DEFAULT_TIMEOUT_SECONDS (a constant,
        # 4h, dispatch-20260904-lock-timeout-eindig). This is a caught-before
        # -spawn failure of the door's OWN serialization mechanism, not a
        # generic runtime error: route it to failed_delivery via the same
        # state machine point 3 wired in, instead of folding it into the
        # bare REJECT [runtime-error] path below (which never touched the
        # door-owned row's state at all).
        return _lock_wait_timeout_exit(vspec, handover, attempt_id, exc, state_dir=state_dir)
    except Exception as exc:
        _finalize_door_exit(handover, state_dir=state_dir, reason=dispatch_exit.REASON_DOOR_ERROR)
        print(f"[dispatch_cli] REJECT [runtime-error]: {exc}", file=sys.stderr)
        return 1


def _check_and_claim_in_section(
    vspec, plan: ExecutionPlan, snapshot, repo_root: Path, state_dir: Path,
    overlap_override_reason: Optional[str], refire_reason: Optional[str], dry_run: bool,
    predecessor_override_reason: Optional[str] = None, max_live: Optional[int] = None,
) -> "tuple[Optional[Reject], Optional[str]]":
    """The door's blast-radius check and dispatch claim, in ONE section on the real path.

    ADR-096 §15: on the real path the check and the claim run in ONE serialised
    section. A fire that claims first stands as ``starting`` in live_work, so a second
    fire in the same second blocks here and then sees it as overlap instead of also
    reading "clear". A dry run compares against the same sources but claims nothing
    and writes no ledger line, so it takes no lock and makes a single check call.
    ``max_live`` is counted in the same section, so two such starts never both claim.

    The scout pre-pass (opt-in VNX_SCOUT_PREPASS, fail-open) runs FIRST, before the
    section: it ranks the deterministic anchors into a sidecar before the permit is
    issued, reads vspec.instruction_text in-memory and writes a SEPARATE sidecar file,
    so the permit / instruction_sha256 TOCTOU stays untouched. It reads neither
    live_work nor the PR cache, so it cannot change the blast-radius outcome.

    Returns ``(reject_or_None, attempt_id)``: a reject means nothing was claimed, and
    ``attempt_id`` is None for a refusal (or for a dry run) or when the claim produced
    no row (best-effort — see _persist_dispatch_row).
    """
    if dry_run:
        return _section_reject(
            vspec.spec, repo_root, state_dir, overlap_override_reason, dry_run, predecessor_override_reason, max_live), None

    _run_scout_prepass(plan, vspec, state_dir=state_dir)
    from blast_radius_gate import section
    with section(state_dir):
        overlap_reject = _section_reject(
            vspec.spec, repo_root, state_dir, overlap_override_reason, False, predecessor_override_reason, max_live)
        if overlap_reject is not None:
            return overlap_reject, None

        # The dispatch is irrevocably accepted here (validated, plan compiled):
        # create its dispatches tracker row BEFORE the lane choice so
        # _persist_track_id, reconcile_all_dispatch_outcomes and the TL-D2 pr_ref
        # propagation all have a row to read. Idempotent (retry/fix-forward safe),
        # registered+self-claimed via the real state machine (point 3, golf 1A),
        # best-effort — never blocks the door. attempt_id (or None) is used by
        # run_dispatch to close out the matching dispatch_attempts row once the
        # lane executor returns.
        attempt_id = _persist_dispatch_row(
            vspec.spec, state_dir=state_dir, refire_reason=refire_reason,
            worker_claude_override_reason=snapshot.worker_claude_override_reason,
        )
    return None, attempt_id


def _invariant_violation_exit(vspec, handover, exc: Exception, *, state_dir: Path) -> int:
    """``run_dispatch``'s exit on a door invariant violation: finalize, log, REJECT, 1 (R29b)."""
    _finalize_door_exit(handover, state_dir=state_dir, reason=dispatch_exit.REASON_PRE_SPAWN_ERROR)
    logger.error(
        "[dispatch_cli] INVARIANT VIOLATION dispatch=%s: %s",
        getattr(getattr(vspec, "spec", None), "dispatch_id", "?"), exc,
    )
    print(f"[dispatch_cli] REJECT [invariant-violation]: {exc}", file=sys.stderr)
    return 1


def _lock_wait_timeout_exit(vspec, handover, attempt_id, exc: Exception, *, state_dir: Path) -> int:
    """``run_dispatch``'s exit on its own lane-slot lock-wait timeout (R29b)."""
    dispatch_id = getattr(getattr(vspec, "spec", None), "dispatch_id", None)
    # ADR-045 §1: the slot never opened, so this exit is a failed end line
    # with the plan's own reason — before the door-owned row is closed out.
    _finalize_door_exit(handover, state_dir=state_dir, reason=dispatch_exit.REASON_SLOT_TIMEOUT)
    if dispatch_id:
        _owner_finish(
            dispatch_id, attempt_id, state_dir=state_dir,
            project_id=vspec.spec.project_id,
            success=False, failure_reason=f"lock-wait timeout: {exc}",
        )
    logger.error(
        "[dispatch_cli] LOCK-WAIT TIMEOUT dispatch=%s: %s", dispatch_id, exc,
    )
    print(f"[dispatch_cli] REJECT [lock-wait-timeout]: {exc}", file=sys.stderr)
    return 1


def _merge_plan_warnings(plan: ExecutionPlan, door_route_reason) -> "tuple[ExecutionPlan, Optional[str]]":
    """Carry the door route reason and the headless isolation warning onto the plan (R29b)."""
    if door_route_reason:
        plan = dataclasses.replace(
            plan,
            route_reason=f"{door_route_reason};{plan.route_reason}",
        )

    headless_isolation_warning = _headless_isolation_guard(plan)
    if headless_isolation_warning:
        plan = dataclasses.replace(
            plan,
            warnings=plan.warnings + (headless_isolation_warning,),
        )
    return plan, headless_isolation_warning


def _run_scout_prepass(plan: ExecutionPlan, vspec, *, state_dir: Path) -> None:
    """Best-effort scout pre-pass of a real fire; a failure is recorded, never raised (R29b)."""
    try:
        from scout_prepass import maybe_run_scout
        maybe_run_scout(
            dispatch_id=plan.dispatch_id,
            instruction_text=vspec.instruction_text,
            dispatch_paths=[dp.path for dp in vspec.spec.dispatch_paths],
            state_dir=state_dir,
            task_class=getattr(vspec.spec, "task_class", None),
            lane=plan.lane,
        )
    except Exception as exc:  # vnx-silent-except: scout pre-pass is best-effort; door must never block on it
        _record_bookkeeping_failure(
            "scout_prepass", plan.dispatch_id, exc, state_dir=state_dir,
        )


def _export_worker_env(plan: ExecutionPlan, spec, *, state_dir: Path) -> None:
    """Export the track, chain-link and attribution fields a real fire hands its worker (R29b)."""
    if spec.track_id:
        _door_track_bookkeeping(spec, state_dir=state_dir)
    if plan.parent_dispatch:
        os.environ["VNX_PARENT_DISPATCH"] = plan.parent_dispatch
    if plan.task_class:
        os.environ["VNX_TASK_CLASS"] = plan.task_class
    if plan.tier_from:
        os.environ["VNX_TIER_FROM"] = plan.tier_from
    if plan.tier_to:
        os.environ["VNX_TIER_TO"] = plan.tier_to
    if plan.work_ref:
        os.environ["VNX_WORK_REF"] = plan.work_ref
    if plan.pr_id:
        os.environ["VNX_PR_ID"] = plan.pr_id
    os.environ["VNX_CURRENT_MODEL"] = plan.model
    _provider_value = getattr(plan.provider, "value", plan.provider)
    if _provider_value:
        os.environ["VNX_CURRENT_PROVIDER"] = str(_provider_value)
    if plan.target_id:
        os.environ["VNX_CURRENT_TERMINAL"] = str(plan.target_id)


def _run_lane(plan: ExecutionPlan, permit, vspec, *, state_dir: Path, data_dir: Path, handover,
              base_sha, attempt_id, headless_isolation_warning) -> int:
    """Run the plan's lane inside its serialization slot and close out the door-owned row (R29b)."""
    with serialize_lane(plan.serialization_class, dispatch_id=vspec.spec.dispatch_id):
        if plan.lane == "provider":
            result = run_envelope_plan(
                plan, permit, state_dir=state_dir, data_dir=data_dir,
                role=vspec.spec.role, handover=handover, base_sha=base_sha,
            )
            if result.status != "success":
                # Fail-loud: the door must never swallow a provider-lane failure into a
                # bare exit code — the caller (bin/vnx dispatch) prints nothing else.
                print(
                    f"[dispatch_cli] provider lane {result.status}: "
                    f"{result.error or '(no error captured)'}",
                    file=sys.stderr,
                )
                # The escalation ladder: classify the failure and stage a
                # human-promoted followup when the table says climb (OI-1221,
                # wired dispatch 20260816-p6-escalate-tier-ds).
                _maybe_stage_escalation(
                    plan, result, vspec=vspec, state_dir=state_dir, data_dir=data_dir
                )
            _owner_finish(
                vspec.spec.dispatch_id, attempt_id, state_dir=state_dir,
                project_id=vspec.spec.project_id,
                success=(result.status == "success"),
                failure_reason=(
                    None if result.status == "success"
                    else (result.error or f"provider lane status={result.status}")
                ),
            )
            return result.returncode
        elif plan.lane == "claude_headless":
            # OI-1158: the door never printed anything about isolation on a
            # real (non-dry-run) fire — _print_plan's warnings loop only
            # runs under --dry-run. Surface the same warning here, loud, so
            # a live headless dispatch is never silent about the gap.
            if headless_isolation_warning:
                logger.warning("[dispatch_cli] %s", headless_isolation_warning)
                print(
                    f"[dispatch_cli] [WARN] {headless_isolation_warning}",
                    file=sys.stderr,
                )
            rc = _execute_claude_headless(
                plan,
                permit,
                state_dir=state_dir,
                data_dir=data_dir,
                role=vspec.spec.role, handover=handover, base_sha=base_sha,
            )
            _owner_finish(
                vspec.spec.dispatch_id, attempt_id, state_dir=state_dir,
                project_id=vspec.spec.project_id,
                success=(rc == 0),
                failure_reason=None if rc == 0 else "claude_headless lane returned non-zero",
            )
            return rc
        else:
            raise _InvariantViolation(
                f"closed set violated — unknown lane: {plan.lane!r}"
            )


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def reopen_lane(provider_val: str, reason: str, *, state_dir: Path) -> int:
    """Operator escape hatch (point 4, golf 1A): record an explicit
    provider_lane_reopened event for provider_val, clearing any earlier
    provider_lane_exhausted block (_lane_reopened_after) without waiting on
    a later success receipt.

    Returns 0 on a durable write, 1 on failure (printed, never silent).
    """
    reason = (reason or "").strip()
    if not reason:
        print(
            "[dispatch_cli] --reopen-lane requires a non-empty --reopen-reason",
            file=sys.stderr,
        )
        return 1
    import dispatch_register  # noqa: PLC0415
    ok = dispatch_register.append_event(
        _PROVIDER_LANE_REOPENED_EVENT,
        dispatch_id=f"lane-reopen:{provider_val}",
        extra={"provider": provider_val, "reason": reason},
        state_dir=state_dir,
    )
    if not ok:
        print(
            f"[dispatch_cli] failed to record provider_lane_reopened for "
            f"{provider_val!r} — the block was NOT cleared",
            file=sys.stderr,
        )
        return 1
    print(f"[dispatch_cli] lane reopened: provider={provider_val!r} reason={reason!r}")
    return 0


def _max_live_value(text: str) -> int:
    """The ``--max-live`` number: ASCII digits, 1 or more; argparse makes anything else a usage error."""
    import argparse

    if not (text.isascii() and text.isdigit() and int(text) >= 1):
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of 1 or more")
    return int(text)


def _add_b3_override_arguments(parser) -> None:
    """``--override-b3 --reason "..."`` (R1), ``--override-predecessor "..."`` (ADR-096 B2) and the claim-section flags."""
    parser.add_argument(
        "--override-b3", dest="override_b3", action="store_true",
        help="Fire a build dispatch on the branch of a PR at the B3 cap anyway; requires --reason. "
             "Sets VNX_OVERRIDE_B3_REASON for this fire; recorded as an audited warning",
    )
    parser.add_argument("--reason", dest="b3_reason", metavar="REASON", default=None,
                        help="The reason for --override-b3 (required with it)")
    parser.add_argument(
        "--override-predecessor", dest="predecessor_override_reason", metavar="REASON", default=None,
        help="Fire although a hard predecessor deliverable is not merged (ADR-096); THIS fire only, "
             "one line in state/deliverable_predecessor.ndjson",
    )
    parser.add_argument(
        "--override-overlap", dest="overlap_override_reason", metavar="REASON", default=None,
        help="Fire although its paths overlap live work or an open PR (ADR-096); THIS fire only, "
             "one line per hit in state/blast_radius.ndjson",
    )
    parser.add_argument(
        "--max-live", dest="max_live", metavar="N", type=_max_live_value, default=None,
        help="Refuse when N or more other dispatches of this project are live or starting, or when that "
             "cannot be measured (ADR-130); counted where the dispatch is claimed, and no override opens it",
    )


def _apply_b3_override(parser, args) -> None:
    """Refuse ``--override-b3`` without a reason (and ``--reason`` alone), and an empty ``--override-predecessor``."""
    reason = (args.b3_reason or "").strip()
    if args.override_b3 and not reason:
        parser.error('--override-b3 needs a non-empty --reason "..." (no silent bypass)')
    if args.b3_reason is not None and not args.override_b3:
        parser.error("--reason only applies to --override-b3")
    if reason:
        os.environ[B3_OVERRIDE_REASON_ENV] = reason
    if args.predecessor_override_reason is not None and not args.predecessor_override_reason.strip():
        parser.error('--override-predecessor needs a non-empty reason (no silent bypass)')
    if args.overlap_override_reason is not None and not args.overlap_override_reason.strip():
        parser.error('--override-overlap needs a non-empty reason (no silent bypass)')


def _main(argv: Optional[list] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="VNX single-entry dispatch gate (PR-4)"
    )
    parser.add_argument(
        "--spec-file", type=Path, dest="spec_file",
        help="Absolute path to dispatch-spec.json",
    )
    parser.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="Print plan + fingerprint; spawn nothing",
    )
    parser.add_argument(
        "--force-release-lock", dest="force_release_class",
        metavar="CLASS", nargs="?", const="claude-tmux", default=None,
        help="Release stale lock for CLASS (default: claude-tmux); "
             "prints prior holder and removes lock file",
    )
    parser.add_argument(
        "--refire", dest="refire_reason", metavar="REASON", default=None,
        help="Explicit reason to bypass the refire guard for a dispatch_id "
             "that already carries a terminal receipt, a route decision, or "
             "a runtime end-state",
    )
    parser.add_argument(
        "--reopen-lane", dest="reopen_lane_provider", metavar="PROVIDER", default=None,
        help="Clear a provider_lane_exhausted block for PROVIDER (requires "
             "--reopen-reason); does not run a dispatch",
    )
    parser.add_argument(
        "--reopen-reason", dest="reopen_lane_reason", metavar="REASON", default=None,
        help="Reason for --reopen-lane (mandatory alongside it)",
    )
    parser.add_argument(
        "--override-stop-conditions", dest="stop_conditions_override_reason",
        metavar="REASON", default=None,
        help="Explicit reason to bypass a TRIGGERED autonomous-chain "
             "stop-condition (stop_conditions.py) for THIS fire only; the "
             "condition is re-measured live on the next fire and must be "
             "overridden again if it is still triggered",
    )
    parser.add_argument(
        "--track", dest="track_id_override", metavar="TRACK_ID", default=None,
        help="Stamp spec.track_id with TRACK_ID before validation (OI-1639). The "
             "existing TL-D1 door check (_check_track_link_verdict) still runs: a "
             "TRACK_ID that does not reference a live track for this project is a "
             "blocking reject, exactly as if the staged spec had carried it.",
    )
    _add_b3_override_arguments(parser)
    args = parser.parse_args(argv)
    _apply_b3_override(parser, args)

    if args.force_release_class is not None:
        force_release(args.force_release_class)
        return 0

    if args.reopen_lane_provider is not None:
        data_dir = _resolve_data_dir()
        return reopen_lane(
            args.reopen_lane_provider, args.reopen_lane_reason or "",
            state_dir=data_dir / "state",
        )

    if args.spec_file is None:
        parser.error("--spec-file is required")

    return run_dispatch(
        args.spec_file, dry_run=args.dry_run, refire_reason=args.refire_reason,
        stop_conditions_override_reason=args.stop_conditions_override_reason,
        track_id_override=args.track_id_override,
        predecessor_override_reason=args.predecessor_override_reason,
        overlap_override_reason=args.overlap_override_reason, max_live=args.max_live,
    )


def main(argv: Optional[list] = None) -> int:
    """Keep unresolved identity a named, non-zero CLI result."""
    try:
        return _main(argv)
    except TenantUnresolved as exc:
        _emit_reject(Reject("project_id_unresolved", str(exc)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
