"""test_dispatch_plan.py — Tests for compile_plan: pure, total decision function.

Covers all dispatch rules D1-D12 including:
- Plan totality: every non-AUTO provider + every target slot returns ExecutionPlan
- AUTO rejection, staging gate, blocking constraints
- Claude lane fields, provider lane fields
- Model-tier pinning with warn-only overrides
- Target health/capability gating (provider lane only)
- Seed materialize logic
- Digest stability and ExecutionPermit compatibility (PlanLike protocol)
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path, PurePosixPath

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

from dispatch_internal import is_valid_instruction_hash, issue_permit, require_permit
from dispatch_plan import (
    ConstraintVerdict,
    ExecutionPlan,
    ModelPin,
    RuntimeSnapshot,
    claude_auth_is_api_metered,
    compile_plan,
    resolve_claude_lane,
)
from dispatch_spec import (
    DispatchPath,
    DispatchSpec,
    Isolation,
    PathAccess,
    Provider,
    Reject,
    ValidatedSpec,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_HARNESS_PROVIDERS = (Provider.DEEPSEEK_HARNESS, Provider.GLM_HARNESS)
_REFUSED_BUILDERS = (Provider.KIMI, Provider.CODEX, *_HARNESS_PROVIDERS)
_BUILD_PROVIDERS = [p for p in Provider if p not in (Provider.AUTO, *_REFUSED_BUILDERS)]

def _fake_instruction_file(tmp_path: Path) -> Path:
    f = tmp_path / "instruction.md"
    f.write_text("# Test instruction\n", encoding="utf-8")
    return f


def _make_spec(
    *,
    provider: Provider = Provider.CLAUDE,
    target_slot: str = "T1",
    model: str | None = None,
    dispatch_paths: tuple[DispatchPath, ...] = (),
    target_id_override: str | None = None,
    deadline_seconds: int = 3600,
    tmp_path: Path,
) -> DispatchSpec:
    return DispatchSpec(
        schema_version=1,
        project_id="vnx-dev",
        dispatch_id="test-dispatch-001",
        staging_id="staging-001",
        instruction_file=_fake_instruction_file(tmp_path),
        role="backend-developer",
        target_slot=target_slot,
        gate="codex_gate",
        dispatch_paths=dispatch_paths,
        provider=provider,
        model=model,
        deadline_seconds=deadline_seconds,
        target_id_override=target_id_override,
    )


def _make_vspec(
    *,
    provider: Provider = Provider.CLAUDE,
    target_slot: str = "T1",
    model: str | None = None,
    dispatch_paths: tuple[DispatchPath, ...] = (),
    target_id_override: str | None = None,
    tmp_path: Path,
) -> ValidatedSpec:
    spec = _make_spec(
        provider=provider,
        target_slot=target_slot,
        model=model,
        dispatch_paths=dispatch_paths,
        target_id_override=target_id_override,
        tmp_path=tmp_path,
    )
    instruction_text = "# Test instruction\n"
    return ValidatedSpec(
        spec=spec,
        instruction_text=instruction_text,
        normalized_paths=dispatch_paths,
        instruction_sha256=hashlib.sha256(instruction_text.encode("utf-8")).hexdigest(),
    )


def _healthy_snapshot(
    *,
    model_pins: dict | None = None,
    claude_serial_enabled: bool = True,
    constraint_verdicts: tuple[ConstraintVerdict, ...] = (),
    claude_api_metered: bool = False,
) -> RuntimeSnapshot:
    """Promoted snapshot with all T0-T3 slots healthy and capable."""
    all_slots = ["T0", "T1", "T2", "T3"]
    return RuntimeSnapshot(
        staging_promoted=True,
        target_health={slot: "healthy" for slot in all_slots},
        target_capable={slot: True for slot in all_slots},
        model_pins=model_pins or {},
        claude_serial_enabled=claude_serial_enabled,
        constraint_verdicts=constraint_verdicts,
        claude_api_metered=claude_api_metered,
    )


# ---------------------------------------------------------------------------
# test_plan_total
# ---------------------------------------------------------------------------

class TestPlanTotal:
    """Every non-AUTO Provider x every target slot → ExecutionPlan; never None, never raises."""

    @pytest.mark.parametrize("provider", _BUILD_PROVIDERS)
    @pytest.mark.parametrize("target_slot", ["T0", "T1", "T2", "T3"])
    def test_compile_returns_plan(self, provider: Provider, target_slot: str, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=provider, target_slot=target_slot, tmp_path=tmp_path)
        snapshot = _healthy_snapshot()
        result = compile_plan(vspec, snapshot)
        assert isinstance(result, ExecutionPlan), (
            f"Expected ExecutionPlan for provider={provider.value} slot={target_slot}, got {result!r}"
        )


# ---------------------------------------------------------------------------
# test_auto_rejected
# ---------------------------------------------------------------------------

class TestAutoRejected:
    def test_auto_rejected(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.AUTO, tmp_path=tmp_path)
        result = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(result, Reject)
        assert result.code == "unresolved-provider"


# ---------------------------------------------------------------------------
# test_claude_lane
# ---------------------------------------------------------------------------

class TestClaudeLane:
    def test_claude_lane_fields(self, tmp_path: Path) -> None:
        """claude_headless is the only claude lane — see TestLaneDefaultFlip for
        the two-state coverage (default / explicit headless)."""
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "claude_headless"
        assert plan.adapter == "claude_subprocess"
        assert plan.billing == "subscription"
        assert plan.serialization_class == "claude-tmux"
        assert plan.warmup == "n/a"
        assert plan.target_id == "ephemeral"


# ---------------------------------------------------------------------------
# A2 (2026-08-26) — the lane-choice states, forced explicitly
# ---------------------------------------------------------------------------

class TestLaneDefaultFlip:
    """Deliverable 1 (dispatch-20260826-alpha-a2-headless-default): the lane
    states forced on GEDRAG (plan.lane), not on the absence of a symbol. A test
    that only checks "no exception raised" would still pass pre-flip; each
    assertion here reads the actual resolved lane."""

    def test_no_explicit_choice_defaults_to_headless(self, tmp_path: Path) -> None:
        """provider=claude, no allow_headless set at all → claude_headless."""
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "claude_headless"

    def test_explicit_headless_choice_unchanged(self, tmp_path: Path) -> None:
        """allow_headless=True + reason (the existing 39-spec shape) →
        claude_headless, unchanged behavior across the flip."""
        vspec = _make_vspec_headless(tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "claude_headless"


# ---------------------------------------------------------------------------
# test_provider_lane_parallel
# ---------------------------------------------------------------------------

class TestProviderLaneParallel:
    def test_deepseek_provider_lane(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.LITELLM_DEEPSEEK, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "provider"
        assert plan.adapter == "provider"
        assert plan.serialization_class is None
        assert plan.billing == "provider_metered"

    def test_local_gemma_is_local_not_metered(self, tmp_path: Path) -> None:
        # local-gemma runs on-device with no API cost.
        vspec = _make_vspec(provider=Provider.LOCAL_GEMMA, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.billing == "local"

    def test_metered_providers_stay_metered(self, tmp_path: Path) -> None:
        # litellm (own key) and gemini are genuinely metered — the kimi/local
        # exceptions must not leak to them.
        for prov in (Provider.LITELLM_ZAI, Provider.LITELLM_DEEPSEEK, Provider.GEMINI):
            plan = compile_plan(
                _make_vspec(provider=prov, target_slot="T1", tmp_path=tmp_path),
                _healthy_snapshot(),
            )
            assert isinstance(plan, ExecutionPlan), prov
            assert plan.billing == "provider_metered", prov


# ---------------------------------------------------------------------------
# test_staging_gate
# ---------------------------------------------------------------------------

class TestStagingGate:
    def test_staging_not_promoted_rejects(self, tmp_path: Path) -> None:
        vspec = _make_vspec(tmp_path=tmp_path)
        snapshot = RuntimeSnapshot(staging_promoted=False)
        result = compile_plan(vspec, snapshot)
        assert isinstance(result, Reject)
        assert result.code == "ADR-006"


# ---------------------------------------------------------------------------
# test_blocking_constraint
# ---------------------------------------------------------------------------

class TestBlockingConstraint:
    def test_blocking_verdict_rejects(self, tmp_path: Path) -> None:
        blocking = ConstraintVerdict(
            code="kimi-via-cli-only",
            severity="blocking",
            message="Kimi must use CLI OAuth, not Moonshot API",
        )
        vspec = _make_vspec(tmp_path=tmp_path)
        result = compile_plan(vspec, _healthy_snapshot(constraint_verdicts=(blocking,)))
        assert isinstance(result, Reject)
        assert result.code == "kimi-via-cli-only"

    def test_warn_verdict_does_not_reject(self, tmp_path: Path) -> None:
        warn = ConstraintVerdict(
            code="t0-opus-only",
            severity="warn",
            message="T0 orchestrator should use opus",
        )
        vspec = _make_vspec(tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot(constraint_verdicts=(warn,)))
        assert isinstance(plan, ExecutionPlan)
        assert any("t0-opus-only" in w for w in plan.warnings)


# ---------------------------------------------------------------------------
# test_model_tier_pin
# ---------------------------------------------------------------------------

class TestModelTierPin:
    def test_t0_pinned_to_opus(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T0", tmp_path=tmp_path)
        snapshot = _healthy_snapshot(model_pins={"T0": ModelPin(model="opus", semantics="floor")})
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.model == "opus"
        assert not any("model-tier" in w for w in plan.warnings)

    def test_t0_requested_sonnet_pinned_opus_keeps_pin_and_warns(self, tmp_path: Path) -> None:
        vspec = _make_vspec(
            provider=Provider.CLAUDE, target_slot="T0", model="sonnet", tmp_path=tmp_path
        )
        snapshot = _healthy_snapshot(model_pins={"T0": ModelPin(model="opus", semantics="floor")})
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.model == "opus"
        assert any("model-tier" in w for w in plan.warnings)

    def test_t1_pinned_to_sonnet(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        snapshot = _healthy_snapshot(model_pins={"T1": ModelPin(model="sonnet", semantics="floor")})
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.model == "sonnet"

    # -- wpfc PR-3: D4 honours pin.semantics ---------------------------------

    def test_floor_pin_ignores_explicit_model(self, tmp_path: Path) -> None:
        """Builder pins only warn, including legacy floor pins."""
        vspec = _make_vspec(
            provider=Provider.CLAUDE, target_slot="T1", model="sonnet", tmp_path=tmp_path,
        )
        snapshot = _healthy_snapshot(
            model_pins={"T1": ModelPin(model="kimi-k3", semantics="floor")},
        )
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.model == "sonnet", "builder pins must honour the explicit model request"
        assert any("default semantics" in w for w in plan.warnings)

    def test_default_pin_honours_explicit_model(self, tmp_path: Path) -> None:
        """default semantics: spec.model wins when the caller set one."""
        vspec = _make_vspec(
            provider=Provider.CLAUDE, target_slot="T1", model="sonnet", tmp_path=tmp_path,
        )
        snapshot = _healthy_snapshot(
            model_pins={"T1": ModelPin(model="kimi-k3", semantics="default")},
        )
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.model == "sonnet", "default pin must honour the explicit model request"
        assert any("default semantics" in w for w in plan.warnings)

    def test_default_pin_falls_back_when_no_model_requested(self, tmp_path: Path) -> None:
        """An absent model resolves through the registry, never the pin."""
        vspec = _make_vspec(
            provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path,
        )
        snapshot = _healthy_snapshot(
            model_pins={"T1": ModelPin(model="kimi-k3", semantics="default")},
        )
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.model == "sonnet", "registry must supply the model when none is requested"
        assert any("model-tier" in w for w in plan.warnings)

    def test_default_pin_silent_when_request_matches_pin(self, tmp_path: Path) -> None:
        """default semantics: no warning when the request matches the pinned model."""
        vspec = _make_vspec(
            provider=Provider.CLAUDE, target_slot="T1", model="sonnet", tmp_path=tmp_path,
        )
        snapshot = _healthy_snapshot(
            model_pins={"T1": ModelPin(model="sonnet", semantics="default")},
        )
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.model == "sonnet"
        assert not any("model-tier" in w for w in plan.warnings)


# ---------------------------------------------------------------------------
# test_isolation_always_worktree
# ---------------------------------------------------------------------------

class TestIsolationAlwaysWorktree:
    @pytest.mark.parametrize("provider", _BUILD_PROVIDERS)
    def test_isolation_worktree(self, provider: Provider, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=provider, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.isolation == Isolation.WORKTREE
        assert plan.require_worktree is True


# ---------------------------------------------------------------------------
# test_target_health_provider_lane
# ---------------------------------------------------------------------------

class TestTargetHealthProviderLane:
    def test_unhealthy_target_rejects(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.LITELLM_DEEPSEEK, target_slot="T1", tmp_path=tmp_path)
        snapshot = RuntimeSnapshot(
            staging_promoted=True,
            target_health={"T1": "unhealthy"},
            target_capable={"T1": True},
        )
        result = compile_plan(vspec, snapshot)
        assert isinstance(result, Reject)
        assert result.code == "R-6"

    def test_incapable_target_rejects(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.LITELLM_DEEPSEEK, target_slot="T1", tmp_path=tmp_path)
        snapshot = RuntimeSnapshot(
            staging_promoted=True,
            target_health={"T1": "healthy"},
            target_capable={"T1": False},
        )
        result = compile_plan(vspec, snapshot)
        assert isinstance(result, Reject)
        assert result.code == "R-5"

    def test_claude_lane_skips_health_check(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        # No target health/capability data — claude lane must succeed regardless
        snapshot = RuntimeSnapshot(staging_promoted=True)
        plan = compile_plan(vspec, snapshot)
        assert isinstance(plan, ExecutionPlan)
        assert plan.target_id == "ephemeral"


# ---------------------------------------------------------------------------
# test_seed_materialize
# ---------------------------------------------------------------------------

class TestSeedMaterialize:
    def test_materialize_at_cwd_true(self, tmp_path: Path) -> None:
        paths = (DispatchPath(PurePosixPath("scripts/lib"), PathAccess.READ_WRITE, True),)
        vspec = _make_vspec(dispatch_paths=paths, tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.seed_materialize is True

    def test_empty_paths_seed_false(self, tmp_path: Path) -> None:
        vspec = _make_vspec(dispatch_paths=(), tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.seed_materialize is False


# ---------------------------------------------------------------------------
# test_digest_stable_and_permit_compatible
# ---------------------------------------------------------------------------

class TestDigestStableAndPermitCompatible:
    def test_same_plan_same_digest(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.digest() == plan.digest()

    def test_changed_field_different_digest(self, tmp_path: Path) -> None:
        snap = _healthy_snapshot()
        vspec_claude = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        vspec_deepseek = _make_vspec(provider=Provider.LITELLM_DEEPSEEK, target_slot="T1", tmp_path=tmp_path)
        plan_claude = compile_plan(vspec_claude, snap)
        plan_deepseek = compile_plan(vspec_deepseek, snap)
        assert isinstance(plan_claude, ExecutionPlan)
        assert isinstance(plan_deepseek, ExecutionPlan)
        assert plan_claude.digest() != plan_deepseek.digest()

    def test_permit_compatible(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        permit = issue_permit(plan)
        require_permit(plan, permit)  # must not raise PermissionError

    def test_canonical_dict_matches_digest_input(self, tmp_path: Path) -> None:
        """OI-849: canonical_dict() returns the exact dict that digest() hashes.

        Verifying that the fingerprint can be recomputed from the persisted dict
        proves the stored decision and the permit haven't drifted apart — two
        fields that can diverge without anything noticing is exactly the failure
        mode this fix prevents.
        """
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)

        canonical = plan.canonical_dict()
        digest = plan.digest()

        # Recompute the digest from the canonical dict
        blob = json.dumps(canonical, sort_keys=True, ensure_ascii=True)
        recomputed = hashlib.sha256(blob.encode()).hexdigest()

        assert recomputed == digest, (
            "canonical_dict() must produce the same content digest() hashes — "
            "a stored decision whose fingerprint doesn't match is unverifiable"
        )

    @pytest.mark.parametrize("provider", _BUILD_PROVIDERS)
    def test_canonical_dict_matches_digest_all_providers(
        self, provider: Provider, tmp_path: Path,
    ) -> None:
        """Every non-AUTO provider's canonical_dict must hash to its digest."""
        vspec = _make_vspec(provider=provider, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)

        canonical = plan.canonical_dict()
        blob = json.dumps(canonical, sort_keys=True, ensure_ascii=True)
        recomputed = hashlib.sha256(blob.encode()).hexdigest()
        assert recomputed == plan.digest(), (
            f"canonical_dict→digest mismatch for provider={provider.value}"
        )

    def test_canonical_dict_excludes_role(self, tmp_path: Path) -> None:
        """canonical_dict() must exclude advisory fields like role — they don't
        belong in the routing decision and must not perturb the fingerprint."""
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)

        canonical = plan.canonical_dict()
        assert "role" not in canonical, "role is advisory, must not be in canonical_dict"
        assert "pr_id" not in canonical, "pr_id is advisory, must not be in canonical_dict"
        assert "warnings" not in canonical, "warnings are advisory, must not be in canonical_dict"
        assert "parent_dispatch" not in canonical, (
            "chain-link metadata is advisory, must not be in canonical_dict"
        )
        # Permissions P4: unset means the key is absent, so the pre-P4 digest is unchanged.
        assert "permission_policy_digest" not in canonical


# ---------------------------------------------------------------------------
# test_instruction_sha256_in_plan
# ---------------------------------------------------------------------------

class TestInstructionSha256InPlan:
    def test_compile_plan_sets_instruction_sha256(self, tmp_path: Path) -> None:
        """compile_plan propagates instruction_sha256 from ValidatedSpec into ExecutionPlan."""
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.instruction_sha256 == vspec.instruction_sha256
        assert len(plan.instruction_sha256) == 64

    @pytest.mark.parametrize("provider", _BUILD_PROVIDERS)
    def test_compiled_plan_hash_is_always_valid_64hex(self, provider: Provider, tmp_path: Path) -> None:
        """P0-3 (PR-4c): a plan from compile_plan never carries an empty/invalid hash —
        the empty default cannot flow through to an executor. Every lane is fail-closed."""
        vspec = _make_vspec(provider=provider, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert is_valid_instruction_hash(plan.instruction_sha256), (
            f"compile_plan produced an invalid hash for {provider.value}: {plan.instruction_sha256!r}"
        )

    def test_instruction_sha256_changes_digest(self, tmp_path: Path) -> None:
        """Changing instruction_sha256 on an otherwise identical plan changes digest()."""
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)

        # Build a variant with a different sha256 (simulate different instruction content)
        from dataclasses import replace
        other_sha = hashlib.sha256(b"different content").hexdigest()
        plan_b = replace(plan, instruction_sha256=other_sha)

        assert plan.digest() != plan_b.digest(), (
            "Plans with different instruction_sha256 must produce different digests"
        )

    def test_headless_plan_hash_is_valid(self, tmp_path: Path) -> None:
        """claude_headless plan always carries a valid 64-hex instruction hash."""
        spec = DispatchSpec(
            schema_version=1,
            project_id="vnx-dev",
            dispatch_id="test-headless-hash",
            staging_id="staging-headless",
            instruction_file=_fake_instruction_file(tmp_path),
            role="backend-developer",
            target_slot="T1",
            gate="codex_gate",
            dispatch_paths=(),
            provider=Provider.CLAUDE,
            allow_headless=True,
            headless_reason="benchmark",
        )
        instruction_text = "# Test instruction\n"
        vspec = ValidatedSpec(
            spec=spec,
            instruction_text=instruction_text,
            normalized_paths=(),
            instruction_sha256=hashlib.sha256(instruction_text.encode("utf-8")).hexdigest(),
        )
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert is_valid_instruction_hash(plan.instruction_sha256)

    def test_default_sha256_is_empty_string(self, tmp_path: Path) -> None:
        """ExecutionPlan constructed without instruction_sha256 defaults to empty string."""
        ifile = tmp_path / "instruction.md"
        ifile.write_text("test", encoding="utf-8")
        plan = ExecutionPlan(
            dispatch_id="test-default-sha",
            project_id="vnx-dev",
            provider=Provider.CLAUDE,
            model="sonnet",
            lane="claude_headless",
            adapter="claude_subprocess",
            target_id="ephemeral",
            billing="subscription",
            serialization_class="claude-tmux",
            isolation=Isolation.WORKTREE,
            require_worktree=True,
            seed_materialize=False,
            instruction_delivery="file_ref",
            report_contract="required",
            warmup="n/a",
            deadline_seconds=3600,
            base_ref="origin/main",
            dispatch_paths=(),
            instruction_file=ifile,
            route_reason="D1",
        )
        assert plan.instruction_sha256 == ""


# ---------------------------------------------------------------------------
# PR-5 — claude_headless lane
# ---------------------------------------------------------------------------

def _make_vspec_headless(
    *,
    headless_reason: str = "burst benchmark",
    target_slot: str = "T1",
    model: str | None = None,
    tmp_path: Path,
) -> ValidatedSpec:
    """Build a ValidatedSpec with allow_headless=True for headless lane tests."""
    spec = DispatchSpec(
        schema_version=1,
        project_id="vnx-dev",
        dispatch_id="test-headless-dispatch",
        staging_id="staging-headless-001",
        instruction_file=_fake_instruction_file(tmp_path),
        role="backend-developer",
        target_slot=target_slot,
        gate="codex_gate",
        dispatch_paths=(),
        provider=Provider.CLAUDE,
        model=model,
        allow_headless=True,
        headless_reason=headless_reason,
    )
    instruction_text = "# Test instruction\n"
    return ValidatedSpec(
        spec=spec,
        instruction_text=instruction_text,
        normalized_paths=(),
        instruction_sha256=hashlib.sha256(instruction_text.encode("utf-8")).hexdigest(),
    )


class TestClaudeHeadlessLane:
    def test_headless_optin_lane_fields(self, tmp_path: Path) -> None:
        """allow_headless=True → lane=claude_headless, adapter=claude_subprocess,
        billing=subscription (no own key — billing follows auth, not lane).
        OI-1417: serialization_class is the "claude-tmux" slot class (its historical
        name) — the subscription is one account-wide resource."""
        vspec = _make_vspec_headless(tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "claude_headless"
        assert plan.adapter == "claude_subprocess"
        assert plan.billing == "subscription"
        assert plan.serialization_class == "claude-tmux"
        assert plan.warmup == "n/a"
        assert plan.target_id == "ephemeral"

    def test_headless_warning_contains_reason(self, tmp_path: Path) -> None:
        """Headless plan carries a LOUD warning containing the headless_reason."""
        reason = "quarterly burst load benchmark"
        vspec = _make_vspec_headless(headless_reason=reason, tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert any("HEADLESS lane opted-in" in w for w in plan.warnings)
        assert any(reason in w for w in plan.warnings)

    def test_default_claude_now_headless(self, tmp_path: Path) -> None:
        """Default Claude (no explicit lane choice) → claude_headless."""
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "claude_headless"
        assert plan.billing == "subscription"

    def test_headless_isolation_always_worktree(self, tmp_path: Path) -> None:
        """claude_headless inherits the universal isolation=WORKTREE rule."""
        vspec = _make_vspec_headless(tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.isolation == Isolation.WORKTREE
        assert plan.require_worktree is True

    def test_headless_serial_disabled_no_serial_class(self, tmp_path: Path) -> None:
        """claude_serial_enabled=False disables the lock for headless."""
        vspec = _make_vspec_headless(tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot(claude_serial_enabled=False))
        assert isinstance(plan, ExecutionPlan)
        assert plan.serialization_class is None


# ---------------------------------------------------------------------------
# The tmux lane is gone (removed 2026-09-18): resolve_claude_lane has two
# branches, both headless, and DispatchSpec no longer carries force_tmux.
# ---------------------------------------------------------------------------

class TestResolveClaudeLaneHasNoTmuxBranch:
    def test_no_explicit_choice_is_headless_without_a_warning(self, tmp_path: Path) -> None:
        vspec = _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path)
        assert resolve_claude_lane(vspec.spec) == ("claude_headless", "claude_subprocess", None)

    def test_explicit_allow_headless_is_the_same_lane_with_an_audit_warning(self, tmp_path: Path) -> None:
        vspec = _make_vspec_headless(headless_reason="audit me", tmp_path=tmp_path)
        lane, adapter, warning = resolve_claude_lane(vspec.spec)
        assert (lane, adapter) == ("claude_headless", "claude_subprocess")
        assert warning == "HEADLESS lane opted-in: audit me"

    def test_dispatch_spec_no_longer_has_the_force_tmux_fields(self) -> None:
        import dataclasses

        names = {f.name for f in dataclasses.fields(DispatchSpec)}
        assert "force_tmux" not in names
        assert "force_tmux_reason" not in names

    def test_a_spec_cannot_be_built_with_force_tmux(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="force_tmux"):
            DispatchSpec(
                schema_version=1,
                project_id="vnx-dev",
                dispatch_id="x",
                staging_id="s",
                instruction_file=_fake_instruction_file(tmp_path),
                role="backend-developer",
                target_slot="T1",
                gate="codex_gate",
                dispatch_paths=(),
                provider=Provider.CLAUDE,
                force_tmux=True,
            )

    def test_no_claude_plan_ever_carries_the_removed_lane_or_a_warmup(self, tmp_path: Path) -> None:
        for vspec in (
            _make_vspec(provider=Provider.CLAUDE, target_slot="T1", tmp_path=tmp_path),
            _make_vspec_headless(tmp_path=tmp_path),
        ):
            plan = compile_plan(vspec, _healthy_snapshot())
            assert isinstance(plan, ExecutionPlan)
            assert plan.lane == "claude_headless"
            assert plan.adapter == "claude_subprocess"
            assert plan.warmup == "n/a"


# ---------------------------------------------------------------------------
# OI-1156 — billing follows auth identity, not lane
# ---------------------------------------------------------------------------

class TestClaudeBillingAuthDerived:
    """The claude lane's billing label is a function of the AUTH identity
    (claude_api_metered), never of which lane was chosen."""

    def test_headless_no_key_is_subscription(self, tmp_path: Path) -> None:
        vspec = _make_vspec_headless(tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.billing == "subscription"

    def test_headless_with_key_is_api_metered(self, tmp_path: Path) -> None:
        vspec = _make_vspec_headless(tmp_path=tmp_path)
        plan = compile_plan(vspec, _healthy_snapshot(claude_api_metered=True))
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "claude_headless"
        assert plan.billing == "api_metered"

class TestClaudeAuthIdentityPredicate:
    """claude_auth_is_api_metered(env) is the pure source of the auth-identity flag."""

    def test_empty_env_is_subscription(self) -> None:
        assert claude_auth_is_api_metered({}) is False

    def test_blank_key_and_base_url_is_subscription(self) -> None:
        env = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_BASE_URL": ""}
        assert claude_auth_is_api_metered(env) is False

    def test_api_key_present_is_metered(self) -> None:
        assert claude_auth_is_api_metered({"ANTHROPIC_API_KEY": "sk-ant-..."}) is True

    def test_base_url_present_is_metered(self) -> None:
        env = {"ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic"}
        assert claude_auth_is_api_metered(env) is True

    def test_whitespace_only_key_is_subscription(self) -> None:
        assert claude_auth_is_api_metered({"ANTHROPIC_API_KEY": "   "}) is False


# ---------------------------------------------------------------------------
# Unsandboxed builders are refused (ADR-100 decisions 4, 5 and amendment A3)
# ---------------------------------------------------------------------------

class TestUnsandboxedBuilderRefused:
    @pytest.mark.parametrize("provider", _HARNESS_PROVIDERS)
    def test_harness_build_is_refused(self, provider: Provider, tmp_path: Path) -> None:
        result = compile_plan(_make_vspec(provider=provider, tmp_path=tmp_path), _healthy_snapshot())
        assert isinstance(result, Reject)
        assert result.code == "lane_unsandboxed"
        for part in (f"provider={provider.value}", "--bare", "builder sandbox", "ADR-100 A3"):
            assert part in result.reason

    @pytest.mark.parametrize("provider", [Provider.KIMI, Provider.CODEX])
    def test_kimi_and_codex_builds_stay_refused(self, provider: Provider, tmp_path: Path) -> None:
        result = compile_plan(_make_vspec(provider=provider, tmp_path=tmp_path), _healthy_snapshot())
        assert isinstance(result, Reject)
        assert result.code == "lane_unsandboxed"

    def test_claude_build_still_compiles_headless(self, tmp_path: Path) -> None:
        plan = compile_plan(_make_vspec(provider=Provider.CLAUDE, tmp_path=tmp_path), _healthy_snapshot())
        assert isinstance(plan, ExecutionPlan)
        assert plan.lane == "claude_headless"
