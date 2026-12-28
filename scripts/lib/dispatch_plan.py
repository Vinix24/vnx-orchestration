"""dispatch_plan.py — compile_plan: registry-backed routing decision function.

Maps a ValidatedSpec + RuntimeSnapshot to exactly one ExecutionPlan or one Reject.
D4 resolves builder models through the worker registry (including project/env
configuration). Skill existence is checked inside ``snapshot.repo_root``.

PR-2 of the single-entry dispatch gate. Nothing imports this module yet.
ADR-007 not triggered — pure in-process types only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from dispatch_spec import (
    DispatchPath,
    DispatchSpec,
    Isolation,
    Provider,
    Reject,
    ValidatedSpec,
)
from event_store import HEADLESS_LANE_TERMINAL
from skill_prefix import resolve_skill_dir, skill_search_paths


def resolve_claude_lane(spec: DispatchSpec) -> tuple[str, str, "str | None"]:
    """Decide the claude-provider lane + adapter + optional plan-warning.

    claude_headless is the only claude lane (the tmux-interactive lane was removed
    2026-09-18). Only meaningful when the caller already knows
    spec.provider == Provider.CLAUDE.

    Single source of truth for this decision: compile_plan's D1 calls this rather
    than re-deriving the lane, so a second call site can never drift from it.

    Exactly one of the two branches fires and both name the same lane: a spec that
    asks for headless by name (allow_headless=True, whose reason validate() Rule 12
    already required) gets a "HEADLESS lane opted-in" plan-warning for the audit
    trail; a spec that says nothing gets no warning.
    """
    if spec.allow_headless:
        return (
            "claude_headless",
            "claude_subprocess",
            f"HEADLESS lane opted-in: {spec.headless_reason}",
        )
    return "claude_headless", "claude_subprocess", None


# ---------------------------------------------------------------------------
# Snapshot types (caller computes via I/O, compile_plan only reads)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ConstraintVerdict:
    code: str            # e.g. "kimi-via-cli-only"
    severity: str        # "blocking" | "warn"
    message: str
    override_applied: bool = False
    # R1d: the build-door B3 override DECISION carried forward in memory — which
    # capped PRs (review_rounds.CapState, carried as-is: this pure module takes no
    # review_rounds import) and the reason — so the door books the override line(s)
    # at the commit-to-fire point, never during snapshot build. Only the
    # ``b3-cap-override-applied`` verdict carries them; empty tuple + None = none.
    b3_override_caps: tuple = ()
    b3_override_reason: Optional[str] = None


@dataclass(frozen=True)
class ModelPin:
    """A model pin carrying enforcement semantics, not just a model name.

    floor:   coercive — spec.model is ignored, the pin always wins (today's
             behavior for t0-opus-only).
    default: advisory — builder models come from the worker registry; the pin
             only warns when the resolved model differs.

    worker-provider-free-choice PR-1 added this type; PR-3 wired D4 to honour
    the semantics field.
    """
    model: str
    semantics: str  # "floor" | "default"


@dataclass(frozen=True)
class RuntimeSnapshot:
    constraint_verdicts: tuple[ConstraintVerdict, ...] = ()
    staging_promoted: bool = False
    target_health: Mapping[str, str] = field(default_factory=dict)    # target_id -> "healthy"|"unhealthy"|"offline"
    target_capable: Mapping[str, bool] = field(default_factory=dict)  # target_id -> capability match
    model_pins: Mapping[str, ModelPin] = field(default_factory=dict)  # target_slot -> pin (model + semantics)
    claude_serial_enabled: bool = True
    # OI-921: the set of role names that exist in the agents/ registry. None =
    # registry not provided (direct/test callers that pre-date the field) —
    # compile_plan skips the membership check so their behavior is unchanged. A
    # non-None frozenset (the door always provides one, possibly EMPTY) ENFORCES
    # membership: an empty set rejects every role, so an undiscoverable registry
    # fails closed instead of silently accepting anything.
    valid_roles: Optional[frozenset[str]] = None
    # OI-1756: the closed task_class vocabulary, derived from
    # routing_recommendations.yaml's routing_by_task keys (smart_router.
    # valid_task_classes()) — mirrors valid_roles exactly, including its None
    # vs. non-None (possibly EMPTY) semantics. None = registry not provided
    # (direct/test callers that pre-date the field) — compile_plan skips the
    # membership check. A non-None frozenset (the door always provides one,
    # possibly EMPTY on a load failure) ENFORCES membership on an EXPLICIT
    # spec.task_class: an empty set rejects every declared task_class, so an
    # undiscoverable routing table fails closed instead of silently accepting
    # an arbitrary string. A spec that declares NO task_class (None) is never
    # affected — this only gates a caller-supplied string.
    valid_task_classes: Optional[frozenset[str]] = None
    # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): the predecessor
    # dispatch this one continues, the tier escalation, and the smart_router
    # task class. Computed by the door (build_runtime_snapshot) and passed in so
    # compile_plan stays pure — it only copies them onto the plan.
    parent_dispatch: Optional[str] = None
    task_class: Optional[str] = None
    tier_from: Optional[str] = None
    tier_to: Optional[str] = None
    difficulty: Optional[Mapping[str, Any]] = None  # staged difficulty, copied from the spec
    # OI-943: worker-claude-override gate outcome, threaded from build_runtime_snapshot
    # so the door can persist target_slot + override reason onto the dispatch row.
    worker_claude_override_reason: Optional[str] = None
    # OI-1156: auth-derived billing signal for the claude lane. compile_plan is
    # pure (no env reads), so the door computes this from the process env and
    # passes it in. True when ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL are present
    # (key-auth / redirected endpoint = metered), False for the subscription
    # session (keychain OAuth). The headless lane (claude -p) runs on the SAME
    # Max subscription unless this is True — measured 2026-08-11.
    claude_api_metered: bool = False
    # RS-2: the checkout whose skill trees (``skills/``, then ``.claude/skills/``)
    # a declared ``spec.skill`` must exist in — the root the agents/ registry comes
    # from. None = caller supplied no root; a declared skill is then REFUSED.
    repo_root: Optional[Path] = None
    waived_guarantees: tuple[Mapping[str, str], ...] = ()
    codex_builder_enabled: bool = False  # CODEX_BUILDER_SWITCH for the project of the spec, read by the door
    effective_model: Optional[str] = None  # Door-checked model; D4 must not reread mutable config.


# ---------------------------------------------------------------------------
# ExecutionPlan
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ExecutionPlan:
    dispatch_id: str
    project_id: str
    provider: Provider
    model: str
    lane: str                           # "claude_headless" | "provider"
    adapter: str                        # "claude_subprocess" | "provider"
    target_id: str                      # HEADLESS_LANE_TERMINAL for the leaseless claude lane
    billing: str                        # "subscription" | "api_metered" | "provider_metered" | "local"
    serialization_class: Optional[str]  # "claude-tmux" | None
    isolation: Isolation                # always Isolation.WORKTREE
    require_worktree: bool              # always True
    seed_materialize: bool
    instruction_delivery: str           # always "file_ref"
    report_contract: str                # always "required"
    warmup: str                         # always "n/a" (no lane has a warmup step)
    deadline_seconds: int
    base_ref: str
    dispatch_paths: tuple[DispatchPath, ...]
    instruction_file: Path
    route_reason: str                   # comma-joined rule ids, e.g. "D11,D3,D1,D2,D4,D5,D6,D7,D8,D9,D10,D12"
    instruction_sha256: str = ""        # P0-3: sha256 of instruction content at validate() time
    warnings: tuple[str, ...] = ()
    role: Optional[str] = None          # carried from DispatchSpec for the phantom-guard review
                                        # exemption (codex P0.2 F2). NOT in digest() — advisory only,
                                        # must not perturb the permit fingerprint.
    pr_id: Optional[str] = None         # OI-982: carried from DispatchSpec so the fix-forward
                                        # diff fallback in _resolve_fix_forward_diff works.
                                        # NOT in digest() — advisory only.
    work_ref: Optional[str] = None      # OI-1137: explicit work-ref (the branch a fix-forward
                                        # delivers onto) so the phantom-guard weighs the pushed
                                        # branch diff. NOT in digest() — advisory only.
    # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): advisory receipt
    # metadata, NOT in digest() — like ``role``, it must not perturb the permit
    # fingerprint. parent_dispatch / tier_from / tier_to / task_class.
    parent_dispatch: Optional[str] = None
    task_class: Optional[str] = None
    tier_from: Optional[str] = None
    tier_to: Optional[str] = None
    difficulty: Optional[Mapping[str, Any]] = None  # advisory, NOT in digest()
    skill: Optional[str] = None         # RS-2: the verified skill slug carried to the prompt seam.
                                        # Only a slug resolve_skill_dir found reaches here. It IS in
                                        # digest(): a skill injects instructions, so a permit for one
                                        # skill must not validate a plan naming another.
    requires_mcp: bool = False          # OI-865: True keeps the worker's ambient MCP config instead
                                        # of the force-empty scoped posture. Default False is the
                                        # choice for a MISSING spec field: DispatchSpec.requires_mcp
                                        # defaults to False, so a spec that omits the field lands on
                                        # exactly the value today's code already uses — never silently
                                        # "no MCP" for a dispatch that already gets MCP. It IS in digest():
                                        # MCP access changes worker behavior, so a permit for a
                                        # requires_mcp plan must not validate a force-empty plan.
    permission_policy_digest: Optional[str] = None  # permissions P4: the digest of the policy the
                                        # worker runs under. IN digest() when set, so a permit binds
                                        # the policy. Omitted from canonical_dict() when None: a spec
                                        # without it keeps the digest it had before P4.

    waived_guarantees: tuple[Mapping[str, str], ...] = ()

    def canonical_dict(self) -> dict:
        """Return the canonical, order-independent decision dict.

        This is the same dict that digest() hashes — extracting it lets the door
        persist the full routing decision alongside the fingerprint (OI-849).
        Excludes advisory fields (warnings, role, pr_id, chain-link metadata).
        ``permission_policy_digest`` is present only when set: the key is absent for a
        spec without it, so its digest (and every staged permit) is byte-identical to
        before permissions P4.
        """
        canonical = {
            "waived_guarantees": list(self.waived_guarantees),
            "dispatch_id": self.dispatch_id,
            "project_id": self.project_id,
            "provider": self.provider.value,
            "model": self.model,
            "lane": self.lane,
            "adapter": self.adapter,
            "target_id": self.target_id,
            "billing": self.billing,
            "serialization_class": self.serialization_class,
            "isolation": self.isolation.value,
            "require_worktree": self.require_worktree,
            "seed_materialize": self.seed_materialize,
            "requires_mcp": self.requires_mcp,
            "skill": self.skill,
            "instruction_delivery": self.instruction_delivery,
            "report_contract": self.report_contract,
            "warmup": self.warmup,
            "deadline_seconds": self.deadline_seconds,
            "base_ref": self.base_ref,
            "instruction_file": str(self.instruction_file),
            "instruction_sha256": self.instruction_sha256,
            "route_reason": self.route_reason,
            "dispatch_paths": [
                {
                    "path": str(dp.path),
                    "access": dp.access.value,
                    "materialize_at_cwd": dp.materialize_at_cwd,
                }
                for dp in self.dispatch_paths
            ],
        }
        if self.permission_policy_digest is not None:
            canonical["permission_policy_digest"] = self.permission_policy_digest
        return canonical

    def digest(self) -> str:
        """Stable sha256 over the canonical, order-independent field set.

        Excludes advisory warnings. Used by ExecutionPermit (satisfies PlanLike).
        """
        blob = json.dumps(self.canonical_dict(), sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(blob.encode()).hexdigest()


# ---------------------------------------------------------------------------
# compile_plan — pure, total
# ---------------------------------------------------------------------------

def claude_auth_is_api_metered(env: Mapping[str, str]) -> bool:
    """Return True when the claude auth identity is metered (own key / redirect).

    OI-1156: billing follows AUTH IDENTITY, not lane. ``claude -p`` (headless)
    runs on the Max subscription by default — measured 2026-08-11 via auth
    state (no ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL, keychain
    subscriptionType=max). The metered identity is the presence of an own key
    or a base-URL redirect (ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL), which
    switches the claude CLI to key-auth / a redirected endpoint and off the
    subscription. Pure: the caller supplies the env mapping; compile_plan never
    reads the environment itself.
    """
    return bool((env.get("ANTHROPIC_API_KEY") or "").strip()) or bool(
        (env.get("ANTHROPIC_BASE_URL") or "").strip()
    )


def _skill_reject(spec: DispatchSpec, snapshot: RuntimeSnapshot) -> Optional[Reject]:
    """RS-2: a declared skill must resolve in ``skills/`` or ``.claude/skills/``.

    Uses ``skill_prefix.resolve_skill_dir``, the resolver staging shares, so the
    two gates cannot disagree. No ``repo_root`` = cannot verify = REFUSE (missing
    evidence is never a pass); no declared skill = no rule.
    """
    if spec.skill is None:
        return None
    slug = spec.skill.strip()
    root = snapshot.repo_root
    if root is not None and resolve_skill_dir(root, slug) is not None:
        return None
    searched = " and ".join(str(c) for c in skill_search_paths(root or Path(), slug))
    return Reject("unknown-skill", f"skill {slug!r} not found; looked for {searched}")


CODEX_BUILDER_SWITCH = "VNX_CODEX_BUILDER"


def _provider_reject(provider: Provider, codex_builder_enabled: bool = False) -> Reject | None:
    """The providers the door does not compile: an unresolved AUTO, kimi, the harness lanes, and codex while its key is off.

    ADR-100 decisions 4 and 5 and amendment A3. Only builds reach this function: the review
    seats and the plan-gate panel start ``provider_dispatch.py`` without ``compile_plan``.
    """
    if provider == Provider.AUTO:
        return Reject(
            "unresolved-provider",
            "AUTO must be resolved by the capability seam before compile_plan",
        )
    if provider == Provider.KIMI:  # kimi runs with --yolo, no path scope and no sandbox
        return Reject(
            "lane_unsandboxed",
            "provider=kimi is refused as a builder: kimi runs with --yolo and has no path scope "
            "and no sandbox (ADR-100 decision 5, builder sandbox)",
        )
    if provider == Provider.CODEX and codex_builder_enabled is not True:
        return Reject(
            "lane_unsandboxed",
            f"provider=codex is refused as a builder: {CODEX_BUILDER_SWITCH} is off for this project. The operator turns "
            f"it on with `vnx config set {CODEX_BUILDER_SWITCH} 1 --reason REASON --approval-id APPROVAL_ID` "
            "(ADR-100 decision 4)",
        )
    if provider in (Provider.DEEPSEEK_HARNESS, Provider.GLM_HARNESS):  # --bare skips the sandbox
        return Reject(
            "lane_unsandboxed",
            f"provider={provider.value} is refused as a builder: the harness lane starts claude "
            "with --bare and runs without the builder sandbox (ADR-100 A3, builder sandbox)",
        )
    return None


def compile_plan(vspec: ValidatedSpec, snapshot: RuntimeSnapshot) -> ExecutionPlan | Reject:
    """Map ValidatedSpec + RuntimeSnapshot to exactly one ExecutionPlan or one Reject.

    Total: no env reads, and the only filesystem probe is ``_skill_reject`` (RS-2),
    which resolves the slug inside ``snapshot.repo_root``. First failing hard rule
    returns a Reject; no None, no fallthrough, no raise.
    """
    spec = vspec.spec
    warnings: list[str] = []
    fired: list[str] = []

    # D11 — staging gate (ADR-006)
    if not snapshot.staging_promoted:
        return Reject("ADR-006", "dispatch rejected: staging not promoted (ADR-006 gate)")
    fired.append("D11")

    # OI-921 — role-registry check: the validation dispatch_spec Rule 7 defers here.
    # dispatch_bridge no longer silently fills the backend-developer sentinel, so a
    # non-empty role must now name a role that actually exists in agents/. A
    # consciously chosen "backend-developer" IS valid (it is a real agents/ role);
    # only the SILENT default was the defect. snapshot.valid_roles=None (registry
    # not provided) skips — the door always passes a frozenset (possibly empty =
    # fail-closed, every role rejected).
    role_reject = _role_reject(spec, snapshot)
    if role_reject is not None:
        return role_reject

    # OI-1756 — task_class closed-set check: an explicit task_class string not
    # present in routing_recommendations.yaml's routing_by_task used to reach
    # smart_router.recommend() and silently return zero routing candidates,
    # indistinguishable from a real class that legitimately has none. None (no
    # task_class declared) is always valid — this only fires on an unknown
    # STRING. snapshot.valid_task_classes=None (registry not provided) skips,
    # mirroring the valid_roles check immediately above.
    if (snapshot.valid_task_classes is not None and spec.task_class
            and spec.task_class not in snapshot.valid_task_classes):
        valid = ", ".join(sorted(snapshot.valid_task_classes))
        return Reject(
            "unknown-task-class",
            f"task_class {spec.task_class!r} is not a known routing_by_task class; "
            f"valid task classes: {valid or '(none discovered — routing_recommendations.yaml unavailable)'}",
        )

    # RS-2 (ADR-048): a named skill must exist before the lane can inject it.
    skill_reject = _skill_reject(spec, snapshot)
    if skill_reject is not None:
        return skill_reject

    # D3 — constraint verdicts; blocking → Reject immediately; warn → collect
    for v in snapshot.constraint_verdicts:
        if v.severity == "blocking":
            return Reject(v.code, v.message)
        elif v.severity == "warn":
            warnings.append(f"constraint-warn: {v.code}: {v.message}")
    fired.append("D3")

    # D1 — lane resolution from provider
    provider = spec.provider
    provider_reject = _provider_reject(provider, snapshot.codex_builder_enabled)
    if provider_reject is not None:
        return provider_reject
    is_claude_lane = provider == Provider.CLAUDE
    if is_claude_lane:
        lane, adapter, lane_warning = resolve_claude_lane(spec)
        if lane_warning is not None:
            warnings.append(lane_warning)
    else:
        lane, adapter = "provider", "provider"
    fired.append("D1")

    # D2 — billing. Provider lanes are metered by default, with two exceptions:
    # kimi runs on a flat CLI-OAuth subscription (kimi-via-cli-only), and
    # local-gemma runs on-device with no API cost. Labeling both as
    # provider_metered overstated cost and hid their real quota model.
    #
    # OI-1156: the CLAUDE lane's label is auth-derived, not lane-derived.
    # claude -p (headless) runs on the Max subscription
    # unless an own ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL is present — the
    # snapshot's claude_api_metered flag carries that measurement in so
    # compile_plan stays pure. A headless dispatch with no key of its own is
    # therefore "subscription", not "api_metered".
    billing = _resolve_billing(provider, is_claude_lane, snapshot)

    # D4 — builders resolve through the registry; their pins only warn.
    model = _resolve_model(spec, snapshot, is_claude_lane, warnings)
    if isinstance(model, Reject):
        return model
    fired.extend(("D2", "D4"))

    # D5 — serialization class; the subscription is ONE account-wide resource,
    # so every claude dispatch shares the SAME slot class. OI-1417: headless
    # previously fell through to None (no-op) here, which meant a headless burst
    # of `claude -p` processes was unbounded even though it runs on the same Max
    # subscription (billing already treats it that way — see D2's
    # claude_api_metered comment). "claude-tmux" is the class name
    # dispatch_serialization.py's lock files, force_release(), and the CLI's
    # --force-release-lock default are keyed on. It is a historical name from
    # when the tmux lane held the lock. Renaming it means touching all three, so
    # it is a separate change, not part of removing the lane.
    serialization_class: Optional[str]
    if is_claude_lane and snapshot.claude_serial_enabled:
        serialization_class = "claude-tmux"
    else:
        serialization_class = None
    fired.append("D5")

    # D6 — isolation; always worktree
    isolation = Isolation.WORKTREE
    require_worktree = True
    fired.append("D6")

    # D7 — seed materialize
    dispatch_paths = vspec.normalized_paths
    seed_materialize = bool(dispatch_paths) or any(dp.materialize_at_cwd for dp in dispatch_paths)
    fired.append("D7")

    # D8 — instruction delivery
    instruction_delivery = "file_ref"
    fired.append("D8")

    # D9 — report contract
    report_contract = "required"
    fired.append("D9")

    # D10 — warmup; no lane has a warmup step
    warmup = "n/a"
    fired.append("D10")

    # D12 — target resolution; claude lane is leaseless (ephemeral), skip health checks.
    # The one target id is a per-run event-stream terminal (event_store, OI-1869).
    target_id = _resolve_target(spec, snapshot, is_claude_lane)
    if isinstance(target_id, Reject):
        return target_id
    fired.append("D12")

    return ExecutionPlan(
        dispatch_id=spec.dispatch_id,
        project_id=spec.project_id,
        provider=provider,
        model=model,
        lane=lane,
        adapter=adapter,
        target_id=target_id,
        billing=billing,
        serialization_class=serialization_class,
        isolation=isolation,
        require_worktree=require_worktree,
        seed_materialize=seed_materialize,
        requires_mcp=spec.requires_mcp, skill=spec.skill,
        permission_policy_digest=spec.permission_policy_digest,
        instruction_delivery=instruction_delivery,
        report_contract=report_contract, warmup=warmup,
        deadline_seconds=spec.deadline_seconds, base_ref=spec.base_ref,
        dispatch_paths=dispatch_paths,
        instruction_file=spec.instruction_file,
        route_reason=",".join(fired),
        role=spec.role,
        pr_id=spec.pr_id,
        work_ref=spec.work_ref,
        # Chain-link (dispatch-20260802-model-ssot-en-ketenlink): copied from the
        # door-computed snapshot so the receipt can say which dispatch this one
        # continues and on which tier.
        parent_dispatch=snapshot.parent_dispatch,
        task_class=snapshot.task_class,
        tier_from=snapshot.tier_from, tier_to=snapshot.tier_to,
        difficulty=snapshot.difficulty, waived_guarantees=snapshot.waived_guarantees,
        instruction_sha256=vspec.instruction_sha256,
        warnings=tuple(warnings),
    )


def _role_reject(spec: DispatchSpec, snapshot: RuntimeSnapshot) -> Optional[Reject]:
    """OI-921: a role outside ``snapshot.valid_roles`` (when provided) is a Reject."""
    if snapshot.valid_roles is not None and spec.role not in snapshot.valid_roles:
        valid = ", ".join(sorted(snapshot.valid_roles))
        return Reject(
            "unknown-role",
            f"role {spec.role!r} is not a known agent role; "
            f"valid roles: {valid or '(none discovered — agents/ registry unavailable)'}",
        )
    return None


def _resolve_billing(provider: Provider, is_claude_lane: bool, snapshot: RuntimeSnapshot) -> str:
    """D2: the billing label for the lane (see compile_plan's D2 comment)."""
    if is_claude_lane:
        billing = "api_metered" if snapshot.claude_api_metered else "subscription"
    elif provider == Provider.KIMI:
        billing = "subscription"
    elif provider == Provider.LOCAL_GEMMA:
        billing = "local"
    else:
        billing = "provider_metered"
    return billing


def _provider_model_override(provider: str) -> Optional[str]:
    """Read provider overrides through their existing resolvers; None means unset."""
    from provider_dispatch import _resolve_codex_model, _kimi_resolve_requested_key, _litellm_resolve_model
    if provider == "codex":
        return _resolve_codex_model(override_only=True)
    if provider == "kimi":
        return _kimi_resolve_requested_key(None, override_only=True)
    if provider.startswith("litellm:"):
        from argparse import Namespace
        return _litellm_resolve_model(Namespace(model=None), provider.split(":", 1)[1], None, override_only=True)
    return None


def _resolve_model(
    spec: DispatchSpec, snapshot: RuntimeSnapshot, is_claude_lane: bool, warnings: list[str],
) -> "str | Reject":
    """D4: the model tier, appending a model-tier warning when a pin and a request differ."""
    target_slot = spec.target_slot
    if target_slot != "T0":
        from provider_costs import registry_key_for_provider
        import yaml

        model = spec.model or snapshot.effective_model
        if not model:
            provider = spec.provider.value
            try:
                from worker_registry import resolve_worker
                model = _provider_model_override(provider)
                if model is None:
                    pair = resolve_worker(None if target_slot == "pool" else target_slot,
                                          repo_root=snapshot.repo_root, project_id=spec.project_id)
                    if provider != "auto" and provider != pair["provider"]:
                        pair = resolve_worker(None if target_slot == "pool" else target_slot,
                                              spec={"provider": provider}, repo_root=snapshot.repo_root,
                                              project_id=spec.project_id)
                    model = pair["model"]
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, yaml.YAMLError) as exc:
                return Reject("worker_model_unresolved", f"slot={target_slot} provider={provider} "
                              f"registry_key={registry_key_for_provider(provider)!r}: {exc}")
        pin = snapshot.model_pins.get(target_slot)
        if pin and model != pin.model:
            warnings.append(f"model-tier: requested {model} over pinned {pin.model}"
                            f" for {target_slot} (default semantics — request honoured)")
        return model
    if is_claude_lane:
        pin = snapshot.model_pins.get(target_slot)
        pinned = pin.model if pin is not None else None
        requested = spec.model
        if pinned:
            if pin.semantics == "default" and requested and requested != pinned:
                # Default semantics: the caller's explicit model choice wins.
                warnings.append(
                    f"model-tier: requested {requested} over pinned {pinned}"
                    f" for {target_slot} (default semantics — request honoured)"
                )
                model = requested
            elif requested and requested != pinned:
                # Floor semantics (or unrecognised — treat as floor): the pin wins.
                warnings.append(
                    f"model-tier: requested {requested}, pinned {pinned}"
                    f" for {target_slot} (floor semantics — pin honoured)"
                )
                model = pinned
            else:
                model = pinned
        else:
            model = requested or "sonnet"
    else:
        model = spec.model or "default"
    return model


def _resolve_target(spec: DispatchSpec, snapshot: RuntimeSnapshot, is_claude_lane: bool) -> "str | Reject":
    """D12: the target id; a provider-lane target must be healthy (R-6) and capable (R-5)."""
    if is_claude_lane:
        target_id = HEADLESS_LANE_TERMINAL
    else:
        target_id = spec.target_id_override or spec.target_slot
        health = snapshot.target_health.get(target_id)
        if health != "healthy":
            return Reject("R-6", f"target {target_id!r} is not healthy (status={health!r})")
        if not snapshot.target_capable.get(target_id, True):
            return Reject("R-5", f"target {target_id!r} is not capable for this dispatch")
    return target_id
