#!/usr/bin/env python3
"""provider_dispatch.py — Provider-agnostic dispatch entry-point (Wave 4.6).

Routes dispatch execution to the appropriate provider spawn handler based on
``--provider``. PR-4.6.1: claude wired. PR-4.6.3: codex wired. PR-4.6.4: gemini wired.
PR-4.6.5: litellm wired (litellm:<sub_provider> format).
All other providers raise SystemExit(64) until their handlers land.

See: claudedocs/wave4.6-provider-dispatch-generalization-design-2026-05-13.md

BILLING SAFETY: this module does NOT import the Anthropic SDK.  Claude dispatch
delegates entirely to ``subprocess_dispatch.py`` which invokes ``claude -p`` via
subprocess only.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_GEMINI_DEFAULT_MODEL = "gemini-2.5-pro"

sys.path.insert(0, str(Path(__file__).parent))

logger = logging.getLogger(__name__)

import enforcement_profile
from dispatch_identity import (  # single canonical sentinel (dispatch-20260804-190000)
    _IDENTITY_UNRESOLVED,
    normalize_role,
)
import review_content_check
from codex_effort import recorded_effort
from dispatch_spec import _validate_skill_slug
from fail_closed_evidence import (
    FailClosedBlockError,
    with_block_or_raise as _with_block_or_raise,
)
from report_body_contract import with_directive as _rbc_with_directive
from skill_application import skill_receipt_fields

_EX_USAGE = 64  # sysexits.h EX_USAGE

# Delivery-state taxonomy (dispatch 20260816-p10b-provider-observability).
# Mirrors the tmux lane's delivery sentinels so the PROVIDER lane's delivery
# and reporting are separately observable in the receipt ledger (not just on
# stdout). Four distinguishable states, each a named string stamped on the
# receipt's ``delivery_state`` field:
#   session_ready    — delivered AND reported (status=success)
#   submit_failed    — delivered but nothing reported (status=failure/timeout:
#                      the worker was launched but produced no report)
#   deliver_failed   — never delivered (spawn boundary failed: returncode
#                      126/127 = binary missing / cannot execute)
#   delivery_refused — refused for delivery (pre-flight gate: constraint
#                      violation, missing key, model-resolution failure,
#                      claude-not-a-provider reject, delegation reject)
# The failure REASON on the receipt stays in failure_reason/failure_class via
# failure_classification.py (the single receipt-facing failure taxonomy) —
# delivery_state is orthogonal to it, never a third taxonomy.
_DELIVERY_STATE_SESSION_READY = "session_ready"
_DELIVERY_STATE_SUBMIT_FAILED = "submit_failed"
_DELIVERY_STATE_DELIVER_FAILED = "deliver_failed"
_DELIVERY_STATE_DELIVERY_REFUSED = "delivery_refused"

# ADR-012 worker-permission enforcement flag (default OFF). Imported defensively
# so provider_dispatch remains importable even if worker_permissions is missing.
#
# OI-1099: the decision predicates worker_scoped_enabled /
# worker_permission_enforcement_enabled resolve in ONE place — the canonical
# worker_permissions module. They are NOT re-defined here as a second default
# that could silently diverge from the real predicate on an import fault. If the
# sibling import is unavailable the names bind to None and the call site raises
# (hard-fail) rather than silently picking a posture. Default direction is
# unchanged: blanket-skip (both predicates default False) unless opted in.
try:
    from worker_permissions import (
        worker_permission_enforcement_enabled,
        worker_scoped_enabled,
        classify_permission_posture,
    )
except Exception:  # pragma: no cover - sibling import is available in-tree
    # Predicates are NOT re-defined here (OI-1099): a second inline copy would let
    # the permission posture silently diverge from worker_permissions on an import
    # fault. Binding to None makes any call site raise instead of silently choosing
    # blanket-skip or scoped. Default direction still comes from the real predicates
    # when the import succeeds (both default False -> blanket-skip).
    worker_permission_enforcement_enabled = None  # type: ignore[assignment]
    worker_scoped_enabled = None  # type: ignore[assignment]

    def classify_permission_posture(argv, role=None):  # type: ignore[misc]
        # OI-864 fallback: classify from actual argv tokens, not env re-reads.
        if "--dangerously-skip-permissions" in argv:
            return {"permission_posture": "blanket-skip"}
        if "--permission-mode" in argv or "--allowedTools" in argv:
            allow_count = 0
            if "--allowedTools" in argv:
                idx = argv.index("--allowedTools")
                if idx + 1 < len(argv):
                    allow_count = len([p for p in argv[idx + 1].split(",") if p.strip()])
            return {
                "permission_posture": "scoped-allowlist",
                "permission_profile": role or "code-worker",
                "permission_allow_pattern_count": allow_count,
            }
        return {"permission_posture": "attached-interactive"}


# Providers whose spawn handlers exist.
_IMPLEMENTED_PROVIDERS = {"claude", "codex", "gemini", "kimi", "litellm", "deepseek-harness", "glm-harness", "local-gemma"}

# Mapping: provider literal -> which future PR delivers its handler.
_FUTURE_PR_MAP: dict = {}

# LiteLLM sub-provider defaults when VNX_LITELLM_MODEL is not set.
_LITELLM_SUB_PROVIDER_DEFAULTS: dict = {
    "bedrock": "bedrock/claude-sonnet-4-6",
    "deepseek": "deepseek/deepseek-v4-pro",
    "moonshot": "moonshot/kimi-k2-0905-preview",
    "zai": "openrouter/z-ai/glm-5.2",
    "ollama": "ollama/llama3",
    "anthropic": "anthropic/claude-sonnet-4-6",
    # openrouter-arbitrary lane (PR-1 skeleton): the ONE OpenAI-compat model this
    # slice proves out end-to-end. Any other OpenRouter model path can be dispatched
    # via --provider litellm:openrouter:<vendor>/<model> — see _resolve_openrouter_model.
    "openrouter": "openrouter/openai/gpt-4o-mini",
}

# Env vars required per sub-provider (fast-fail before subprocess spawn)
_SUB_PROVIDER_KEY_REQS: dict = {
    "deepseek": "DEEPSEEK_API_KEY",
    "moonshot": "MOONSHOT_API_KEY",
    "zai": "OPENROUTER_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}

# GLM model names that are LEGACY — rejected on zai dispatch (PR-7.3)
# Extended 2026-08-03: glm-5 (base Feb 2026) and glm-5.1 blocked. Operator
# directive 2026-09-14 admits glm-5.2, glm-5.3, and glm-5.3-flash (see
# deprecated-glm-models, provider_constraints.yaml); glm-5.2 remains default.
_DEPRECATED_ZAI_MODELS = frozenset({"glm-4.5", "glm-4.6", "glm-5", "glm-5.1"})

# Default model alias per sub-provider — used to build lane key for contract lookup
_SUB_PROVIDER_DEFAULT_ALIAS: dict = {
    "deepseek": "deepseek-v4-pro",
    "moonshot": "kimi-k2-0905-default",
    "zai": "glm-5.2",
    "openrouter": "gpt-4o-mini-default",
}


def _resolve_data_dir() -> Path:
    """Resolve VNX data directory: CENTRAL ($HOME/.vnx-data/<project_id>) by default.

    VNX_DATA_DIR override is honored ONLY when VNX_DATA_DIR_EXPLICIT=1 is also set
    (same guard as project_root.resolve_data_dir) to prevent cross-project pollution
    from inherited shell environments. Fixes OI-126.

    The project_id comes from the canonical resolver (VNX_PROJECT_ID env >
    nearest ``.vnx-project-id`` marker > git remote), never a hardcoded default.
    The old ``os.environ.get("VNX_PROJECT_ID", "vnx-dev")`` silently routed every
    dispatch that did not export VNX_PROJECT_ID into the vnx-dev store, while the
    event stream (event_store._events_dir) resolved the same context marker-aware
    — the OI-900 split that polluted ``~/.vnx-data/vnx-dev/unified_reports`` with
    21 mission-control plan-gate receipts/reports. An unresolvable project fails
    closed (raises) rather than guessing (ADR-007), matching
    ``dispatch_cli._resolve_project_id``.
    """
    explicit_flag = os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1"
    explicit_val = os.environ.get("VNX_DATA_DIR", "")
    if explicit_flag and explicit_val:
        return Path(explicit_val).resolve()
    from project_root import resolve_project_id  # noqa: PLC0415
    project_id = resolve_project_id()
    return Path.home() / ".vnx-data" / project_id


def _resolve_state_dir() -> Path:
    """Resolve VNX state directory: CENTRAL ($HOME/.vnx-data/<project_id>/state) by default.

    VNX_STATE_DIR override is honored ONLY when VNX_DATA_DIR_EXPLICIT=1 is also set,
    mirroring the guard on _resolve_data_dir() (OI-126, sweep H2).  A VNX_STATE_DIR
    value present in the shell environment WITHOUT the explicit flag is silently ignored
    with a warning so a tmp-worktree dispatch that inherited the parent shell's
    VNX_STATE_DIR does not scatter its state into the wrong project directory.

    Resolution order:
    1. VNX_DATA_DIR_EXPLICIT=1 + VNX_STATE_DIR set → use VNX_STATE_DIR
    2. Otherwise → _resolve_data_dir() / "state"  (central ledger, same source of truth
       as receipts and unified reports)
    """
    explicit_flag = os.environ.get("VNX_DATA_DIR_EXPLICIT") == "1"
    env = os.environ.get("VNX_STATE_DIR", "")
    if env and not explicit_flag:
        logger.warning(
            "_resolve_state_dir: VNX_STATE_DIR=%r ignored (VNX_DATA_DIR_EXPLICIT not set); "
            "falling back to central state dir to prevent cross-project pollution (OI-126 H2)",
            env,
        )
    if explicit_flag and env:
        # expanduser() before resolve() mirrors event_store._events_dir() so the
        # two OI-126 guards normalise "~"-paths identically (gate F4).
        return Path(env).expanduser().resolve()
    return _resolve_data_dir() / "state"


def _resolve_dispatch_paths(raw: str) -> "list[str] | None":
    """Parse comma-separated dispatch-paths arg into a list, or None when empty."""
    if not (raw or "").strip():
        return None
    return [p.strip() for p in raw.split(",") if p.strip()]


def _record_final_prompt_integrity(
    *,
    dispatch_id: str,
    final_prompt: str,
    raw_instruction: str,
):
    """Persist the assembled final prompt + verify raw+injections reconstruct it.

    Closes the input-side audit gap for the provider lane (final_prompt_integrity
    module docstring: "provider/envelope: the receipt records only the RAW
    instruction, not the enriched body"). Mirrors
    tmux_interactive_dispatch.TmuxInteractiveAdapter._record_final_prompt_integrity.

    Best-effort: a missing module / persistence error is swallowed (logged) so the
    audit-closure step can never itself break a dispatch. The strict (fail-closed)
    reconstruction raise (``VNX_ENFORCEMENT_PROFILE=enforced``) propagates so an
    enforced project gets fail-closed delivery. Returns the FinalPromptIntegrity
    or None.
    """
    try:
        from final_prompt_integrity import (  # noqa: PLC0415
            InjectionReconstructError,
            record_final_prompt_integrity,
        )
    except ImportError:
        logger.warning(
            "_record_final_prompt_integrity: final_prompt_integrity module unavailable "
            "(ImportError) — provider dispatch %s proceeds WITHOUT input-side audit fields",
            dispatch_id,
        )
        return None
    try:
        return record_final_prompt_integrity(
            dispatch_id=dispatch_id,
            final_prompt=final_prompt,
            raw_instruction=raw_instruction,
            data_dir=_resolve_data_dir(),
            state_dir=_resolve_state_dir(),
        )
    except InjectionReconstructError:
        raise
    except Exception as exc:  # noqa: BLE001 — audit closure must never break a dispatch
        logger.error(
            "_enrich_instruction: final-prompt integrity failed (non-fatal) dispatch=%s: %s",
            dispatch_id,
            exc,
        )
        return None


def _fallback_enriched_instruction(
    role: "str | None",
    enriched: str,
    args: argparse.Namespace,
) -> str:
    """Build the role-label fallback prompt when skill injection failed.

    OI-2318: a build role's fallback header carries the shared fail-closed
    block too — the old bare header shipped a build worker without the rule
    exactly when the rich context path was broken. A reviewer role stays bare
    (D1). ``with_block_or_raise`` raises ``FailClosedBlockError`` on a broken
    install instead of returning a bare header.
    """
    if role:
        header = f"## Role\n\nYou are operating as a **{role}** worker."
    else:
        header = (
            "## Worker Preamble\n\n"
            "You are a VNX headless worker executing a dispatch instruction."
        )
    header = _with_block_or_raise(
        header,
        role,
        dispatch_id=args.dispatch_id,
        lane="_enrich_instruction",
    )
    return _rbc_with_directive(
        f"{header}\n\n{enriched}",
        args.dispatch_id,
        pr_id=getattr(args, "pr_id", None),
    )


def _enrich_instruction(args: argparse.Namespace) -> str:
    """Prepend role context + intelligence and repo map to instruction for non-Claude provider paths.

    Claude dispatches are enriched inside subprocess_dispatch.deliver_with_recovery
    via skill_injection._build_intelligence_section; this function handles the
    remaining providers (codex, gemini, litellm, kimi, deepseek-harness,
    glm-harness, local-gemma).

    Applies layers (best-effort, each layer falls back on failure):
    1. Repo-map layer (new — mirrors headless_dispatch_daemon's DispatchEnricher
       step; applied to the RAW instruction so target-file extraction is most
       accurate before any enrichment text is added).
    2. Role context + intelligence + full assembly via
       ``_inject_skill_context`` — the SAME injector the tmux/subprocess lanes
       use (dispatch-20260801-w10). This closes the provider-lane gap where a
       dispatch staged with ``role=quality-engineer`` received byte-identical
       context to ``role=system-architect`` because the role's CLAUDE.md never
       reached the worker. On injector failure the prompt falls back to a role
       label header (mirrors tmux_interactive_dispatch._assemble_context),
       which goes through ``with_block_or_raise`` so a build role keeps the
       shared fail-closed block and an unreadable block file raises.

    Input-side audit closure: once assembled, the enriched body is persisted and
    checked for containment of the raw instruction + recorded injections
    (final_prompt_integrity). The result is stashed on ``args._final_prompt_integrity``
    (not returned — the string contract stays unchanged for existing callers) so
    ``_emit_governance`` can stamp it onto the receipt. The deterministic
    role-applied verdict is stashed on ``args._role_application`` the same way.

    Returns the original instruction unchanged when the repo-map layer is the
    one that failed (and when ``VNX_BENCH_EQUAL_CONTEXT=1``, by design); an
    injector failure returns the role-label header plus the instruction, and
    does not swallow ``FailClosedBlockError`` — that one raises, and ``main``
    turns it into a ``deliver_failed`` receipt and exit 1.
    """
    if os.environ.get("VNX_BENCH_EQUAL_CONTEXT") == "1":
        return _content_checked(args, args.instruction)

    role = getattr(args, "role", None)

    from reviewer_roles import enrichment_allowed

    # Layer 1: repo map (on the raw instruction — mirrors dispatch_prepare.prepare).
    # D1 (OI-1444): review-gate / plan-reviewer never get a repo map — see
    # reviewer_roles.enrichment_allowed.
    enriched = args.instruction
    if enrichment_allowed(role):
        try:
            from dispatch_enricher import apply_repo_map_layer  # noqa: PLC0415
            enriched = apply_repo_map_layer(
                enriched,
                {"role": role},
            )
        except Exception as exc:
            logger.warning("_enrich_instruction: repo map layer failed (%s) — skipping", exc)
    else:
        logger.info(
            "_enrich_instruction: role=%s is a reviewer role — repo map layer suppressed (D1)",
            role,
        )

    # Layer 2: role context + intelligence + full assembly via the shared injector.
    try:
        from skill_context import _inject_skill_context  # noqa: PLC0415
        dispatch_metadata: dict = {"dispatch_id": args.dispatch_id}
        dispatch_paths = _resolve_dispatch_paths(getattr(args, "dispatch_paths", "") or "")
        if dispatch_paths:
            dispatch_metadata["dispatch_paths"] = dispatch_paths
        pr_id = getattr(args, "pr_id", None)
        if pr_id:
            dispatch_metadata["pr_id"] = pr_id
        # RS-2 (ADR-048): the skill bound by the spec rides to the one prompt seam.
        skill = (getattr(args, "skill", None) or "").strip()
        if skill:
            dispatch_metadata["skill"] = skill
        enriched = _inject_skill_context(
            getattr(args, "terminal_id", ""),
            enriched,
            role,
            dispatch_metadata,
        )
    except FailClosedBlockError as exc:  # OI-2318: never fall back to a bare header
        raise FailClosedBlockError(
            f"_enrich_instruction: cannot assemble prompt for role={role!r} "
            f"dispatch={args.dispatch_id!r}: {exc}"
        ) from exc
    except Exception as exc:  # noqa: BLE001 — fallback must never break a dispatch
        logger.warning(
            "_enrich_instruction: skill injection failed (%s); falling back to role label",
            exc,
        )
        enriched = _fallback_enriched_instruction(role, enriched, args)

    # Deterministic control: did the resolved role source actually reach the prompt?
    # OI-983: the verification below runs with the RAW args.role. The resolved _role
    # (from dispatch_identity) may differ when args.role is the sentinel "" or None
    # but dispatch_metadata carries a real role. Stash the enriched instruction so
    # _emit_governance can re-verify with the RESOLVED role after resolution.
    args._role_application = _verify_role_application(enriched, args)
    # RS-3 (ADR-048 §3): the spec-bound skill is proven on the SAME final prompt.
    args._skill_application = _verify_skill_application(
        enriched, {"skill": getattr(args, "skill", None)}, role,
    )
    args._enriched_instruction = enriched

    args._final_prompt_integrity = _record_final_prompt_integrity(
        dispatch_id=args.dispatch_id,
        final_prompt=enriched,
        raw_instruction=args.instruction,
    )

    return _content_checked(args, enriched)


def _content_checked(args: argparse.Namespace, text: str, *, final: bool = True) -> str:
    """``text`` when the lane's provider may get it, else ``ContentRefused``; litellm is judged on the model it calls, and
    the final text of a Claude start on the host that receives it. Only the final check writes the observe line."""
    model, provider = vars(args).get("_litellm_model"), getattr(args, "provider", None)
    if final and provider == "claude":
        from dispatch_envelope import _prompt_receiver  # noqa: PLC0415
        provider = _prompt_receiver("claude-subprocess", args.model)
    review_content_check.require(
        f"litellm:{model}" if model else provider, text, state_dir=_resolve_state_dir(), start_id=args.dispatch_id if final else None,
        kind=review_content_check.DIFF if getattr(args, "role", None) == "review-gate" else None)
    return text


def _verify_role_application(final_prompt: str, args: argparse.Namespace):
    """Best-effort: run the deterministic role-applied control for *final_prompt*.

    Returns a RoleApplicationVerdict (or None on any failure — the control must
    never break a dispatch). Stashed on ``args._role_application`` so
    ``_emit_governance`` can stamp it onto the receipt.
    """
    try:
        from role_application import verify_role_applied  # noqa: PLC0415
        return verify_role_applied(
            final_prompt,
            getattr(args, "terminal_id", ""),
            getattr(args, "role", None),
        )
    except Exception as exc:  # noqa: BLE001 — verification must never break a dispatch
        logger.debug(
            "_enrich_instruction: role_applied verification failed (non-fatal): %s",
            exc,
        )
        return None


def _verify_skill_application(final_prompt: str, dispatch_metadata: "dict | None", role):
    """Best-effort: run the deterministic skill-applied control for *final_prompt*.

    Returns a SkillApplicationVerdict, or None on any failure — the control must
    never break a dispatch. None is also the verdict when the spec names no
    skill. Stashed on ``args._skill_application`` for ``_emit_governance``.
    """
    try:
        from skill_application import verify_skill_applied  # noqa: PLC0415
        return verify_skill_applied(final_prompt, dispatch_metadata, role)
    except Exception as exc:  # noqa: BLE001 — verification must never break a dispatch
        logger.debug(
            "_verify_skill_application: verification failed (non-fatal): %s", exc,
        )
        return None


def _application_verdicts(args: argparse.Namespace, enriched_instruction, resolved_role, role_app):
    """Role + skill verdicts re-checked against the RESOLVED role (OI-983, RS-3).

    Both verdicts were first computed in ``_enrich_instruction`` against the RAW
    ``args.role``; the receipt stamps the RESOLVED role, so when the two differ
    both are re-verified against the same value the receipt carries. A
    re-verification error is fail-open: the raw verdicts stay in place.

    ``_emit_governance`` calls this in one line so neither a large govern
    function nor the skill fields add a branch of their own.
    """
    skill_app = vars(args).get("_skill_application")
    if enriched_instruction is None or resolved_role == getattr(args, "role", None):
        return role_app, skill_app
    try:
        from role_application import verify_role_applied  # noqa: PLC0415
        role_app = verify_role_applied(
            enriched_instruction,
            getattr(args, "terminal_id", ""),
            resolved_role,
        )
    except Exception:  # noqa: BLE001 — verification must never break a dispatch
        logger.debug(
            "_emit_governance: role_applied re-verify failed open dispatch=%s (non-fatal)",
            getattr(args, "dispatch_id", "?"),
            exc_info=True,
        )
    skill_app = _verify_skill_application(
        enriched_instruction, {"skill": getattr(args, "skill", None)}, resolved_role,
    )
    return role_app, skill_app


def _extract_response_text(result: Any) -> str:
    """Return completion_text from any spawn result, or empty string."""
    return (getattr(result, "completion_text", None) or "")


def _extract_token_usage(result: Any, provider: str) -> Dict[str, Any]:
    """Normalize token_usage from any spawn result to {input, output, cache_hit}.

    Each provider emits usage under different field names:
    - litellm:*  — prompt_tokens / completion_tokens (OpenAI format from _litellm_runner.py)
    - codex      — input_tokens / output_tokens / cache_read_tokens
    - gemini     — input_tokens / output_tokens / cache_read_tokens
    - claude     — input_tokens / output_tokens / cache_read_input_tokens (from result event)
    - kimi       — input_tokens / output_tokens (same as codex/gemini)

    When the provider reports no token counts at all (e.g. kimi-cli stream-json,
    which carries no usage event), the result carries an explicit
    ``unavailable: True`` marker alongside the 0 placeholders — so a receipt
    consumer can tell "no data reported" apart from "confirmed zero tokens",
    and cost computation treats it as not-billable rather than zero-cost-confirmed.
    """
    usage: Dict[str, Any] = {"input": 0, "output": 0, "cache_hit": 0}
    raw = getattr(result, "token_usage", None)
    if not isinstance(raw, dict):
        logger.warning(
            "token_usage unavailable for provider=%s; recording explicit marker (not 0/0)", provider
        )
        usage["unavailable"] = True
        return usage

    if provider.startswith("litellm:"):
        usage["input"] = int(raw.get("prompt_tokens", 0) or 0)
        usage["output"] = int(raw.get("completion_tokens", 0) or 0)
        details = raw.get("prompt_tokens_details") or {}
        cache = int(details.get("cached_tokens", 0) or 0) or int(raw.get("prompt_cache_hit_tokens", 0) or 0)
        usage["cache_hit"] = cache
    elif provider in ("codex", "gemini", "kimi"):
        # Accept both the raw spawn shape (input_tokens/output_tokens/cache_read_tokens)
        # AND an already-normalized shape (input/output/cache_read or cache_hit). A
        # normalized dict reaching here previously yielded 0 — which then zeroed the
        # receipt token_usage while the cost-event (computed from the same dict
        # elsewhere) carried real numbers. Unify the extraction so both agree.
        usage["input"] = int(raw.get("input_tokens", raw.get("input", 0)) or 0)
        usage["output"] = int(raw.get("output_tokens", raw.get("output", 0)) or 0)
        usage["cache_hit"] = int(
            raw.get("cache_read_tokens", raw.get("cache_read", raw.get("cache_hit", 0))) or 0
        )
    elif provider in ("claude", "deepseek-harness", "glm-harness"):
        usage["input"] = int(raw.get("input_tokens", raw.get("input", 0)) or 0)
        usage["output"] = int(raw.get("output_tokens", raw.get("output", 0)) or 0)
        usage["cache_hit"] = int(raw.get("cache_read_input_tokens", raw.get("cache_hit", 0)) or 0)
    elif provider == "local-gemma":
        usage["input"] = int(raw.get("input", raw.get("input_tokens", 0)) or 0)
        usage["output"] = int(raw.get("output", raw.get("output_tokens", 0)) or 0)
        usage["cache_hit"] = 0
    else:
        usage["input"] = int(raw.get("input_tokens", raw.get("prompt_tokens", raw.get("input", 0))) or 0)
        usage["output"] = int(raw.get("output_tokens", raw.get("completion_tokens", raw.get("output", 0))) or 0)
        usage["cache_hit"] = int(raw.get("cache_read_tokens", raw.get("cache_hit", 0)) or 0)

    if usage["input"] == 0 and usage["output"] == 0:
        logger.warning(
            "token_usage unavailable for provider=%s; recording explicit marker (not 0/0)", provider
        )
        usage["unavailable"] = True
    return usage


# Maps VNX provider literals to their wave7_models.yaml registry keys.
_PROVIDER_TO_REGISTRY_KEY: Dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai",
    "gemini": "google",
    "kimi": "kimi",
    "deepseek-harness": "deepseek_harness",
    "glm-harness": "zai",
    "local-gemma": "local_gemma",
}

# OI-1355: registry-section-specific model-name prefix a real provider model
# slug carries but the registry's own keys do not — e.g. Anthropic hands back
# "claude-opus-5" while wave7_models.yaml's anthropic section keys it "opus-5".
# Only anthropic needs this today; other sections' model strings already hit
# an exact key (litellm sub-providers) via the "/" split above the call site.
_REGISTRY_KEY_MODEL_PREFIX: Dict[str, str] = {
    "anthropic": "claude-",
}


def _resolve_registry_model_entry(cfg: Any, registry_key: str, model: str) -> Optional[Any]:
    """Deterministically resolve `model` to one ProviderModel entry in `cfg.models`.

    Three tiers, each strictly more specific than the last and NONE dependent
    on dict iteration order (OI-1355: the prior substring scan picked
    whichever key happened to iterate first, so "claude-opus-5" silently
    priced as the shorter "opus" key purely because "opus" comes first in
    wave7_models.yaml):

      1. Exact key match on the raw (slash-stripped) model name — covers the
         bare aliases ("opus", "sonnet", "haiku") and litellm sub-provider
         model names (the "/" split already happened above).
      2. Exact key match after stripping the registry section's known model
         name-prefix (e.g. "claude-" for the anthropic section), so a real
         Anthropic model slug like "claude-opus-5" or "claude-sonnet-5"
         resolves to its OWN key ("opus-5", "sonnet-5") instead of a
         same-family key that merely happens to be a substring of it.
      3. The single LONGEST registry key that hyphen-bounds-prefixes the
         (prefix-stripped) name — e.g. "haiku-4-5-20251001" against
         {"opus", "sonnet", "haiku"} picks "haiku" (the only, hence longest,
         boundary match). This keeps a dated/suffixed real model id (the
         registry's own "haiku" litellm_name is "claude-haiku-4-5-20251001")
         resolving after the fix, not just the two exact tiers above.
         Longest-key-wins makes the pick independent of iteration order.

    Returns None on a total miss. A miss is a valid, non-terminal signal here:
    `_compute_cost` falls back to the provider_costs rate table on a None, so
    refusing to guess is always safer than fabricating a price.
    """
    model_key = model.split("/")[-1] if "/" in model else model
    if model_key in cfg.models:
        return cfg.models[model_key]

    prefix = _REGISTRY_KEY_MODEL_PREFIX.get(registry_key)
    stripped = model_key[len(prefix):] if prefix and model_key.startswith(prefix) else model_key
    if stripped != model_key and stripped in cfg.models:
        return cfg.models[stripped]

    candidates = sorted(
        (k for k in cfg.models if stripped.startswith(k + "-")),
        key=len,
        reverse=True,
    )
    # A same-length tie for candidates[0] is impossible by construction: two
    # equal-length dict keys that both hyphen-prefix `stripped` would force
    # stripped[:L] to equal both keys, i.e. the keys themselves would be
    # equal — but cfg.models is a dict, so its keys are already unique.
    if candidates:
        return cfg.models[candidates[0]]
    return None


def _load_pricing_from_registry(provider: str, model: str) -> Optional[Dict[str, float]]:
    """Load {input, output} pricing per MTok from wave7_models.yaml. Returns None on miss.

    Handles direct providers (claude, codex, gemini, kimi) via _PROVIDER_TO_REGISTRY_KEY,
    and litellm sub-providers (litellm:deepseek, litellm:moonshot, litellm:zai) by
    extracting the sub-provider from the colon-delimited string.
    """
    registry_key = _PROVIDER_TO_REGISTRY_KEY.get(provider)
    if registry_key is None and provider.startswith("litellm:") and ":" in provider:
        registry_key = provider.split(":", 1)[1].split(":", 1)[0]
    if not registry_key:
        logger.warning(
            "_load_pricing_from_registry: unknown provider=%s — no pricing available",
            provider,
        )
        return None
    try:
        from providers import provider_registry as _reg
        registry = _reg.load()
        cfg = registry.get(registry_key)
        if cfg is None or not cfg.models:
            logger.warning(
                "_load_pricing_from_registry: no models for provider=%s registry_key=%s",
                provider, registry_key,
            )
            return None
        entry = _resolve_registry_model_entry(cfg, registry_key, model)
        if entry is None:
            logger.warning(
                "_load_pricing_from_registry: no match for provider=%s model=%s "
                "(registry_key=%s, %d models in section) — miss, not a fabricated price",
                provider, model, registry_key, len(cfg.models),
            )
            return None
        pricing = {
            "input": float(entry.cost_input_per_mtok),
            "output": float(entry.cost_output_per_mtok),
        }
        cache_read_price = getattr(entry, "cost_cache_read_per_mtok", None)
        if isinstance(cache_read_price, (int, float)):
            pricing["cache_read"] = float(cache_read_price)
        return pricing
    except Exception as exc:
        logger.debug("_load_pricing_from_registry: failed for provider=%s model=%s: %s", provider, model, exc)
        return None


def _kimi_entry_from_cli_arg(cfg: Any, model: Optional[str]) -> Optional[Any]:
    """Reverse-map a kimi CLI ARG form back to its registry entry.

    The envelope lane does not stamp the registry key. ``envelope_adapters_provider``
    resolves the spawn model through ``_kimi_resolve_cli_model_arg`` and stamps
    ``adapter_result.model`` with the CLI arg (e.g. "kimi-code/k3"); ``envelope_govern``
    then hands exactly that string to the cost path. So the cost path receives a form
    the registry keys never match.

    This is a lookup, not a guess: each registry entry carries its own
    ``cli_model_arg``, so the mapping comes from the registry itself. Comparison is
    case-insensitive, matching ``_kimi_resolve_cli_model_arg``'s own reverse scan —
    a case variant that resolves at spawn must not miss at cost.

    It deliberately does NOT skip ``dispatch_allowed=false`` entries, where the spawn
    side does. Those are different questions: spawn asks "may this run", cost asks
    "what did the thing that already ran charge". Refusing to price a receipt because
    the model has since been disabled would lose real spend.

    Two entries sharing one CLI arg is registry drift, and is reported as a miss rather
    than resolved by picking one — the whole point of OI-1361 is not to let iteration
    order decide a price.
    """
    raw = (model or "").strip().lower()
    if not raw:
        return None
    matches = [
        (key, entry)
        for key, entry in cfg.models.items()
        if str(getattr(entry, "cli_model_arg", None) or "").lower() == raw
    ]
    if len(matches) > 1:
        logger.warning(
            "_kimi_entry_from_cli_arg: cli_model_arg=%s maps to %d registry keys (%s) "
            "— ambiguous, refusing to pick one",
            raw, len(matches), ", ".join(k for k, _ in matches),
        )
        return None
    return matches[0][1] if matches else None


def _entry_price_date(entry: Any) -> str:
    """Latest price-version date for a registry entry, else its checked-at date."""
    versions = getattr(entry, "price_versions", None)
    if versions:
        return versions[-1].date or ""
    return getattr(entry, "price_checked_at", "") or ""


def _compute_kimi_cost(
    model: Optional[str], token_usage: Dict[str, Any]
) -> tuple[Optional[float], str]:
    """Compute (cost_usd, cost_source) via wave7_models.yaml kimi_cli section.

    A model the registry does not know returns ``(None, "unavailable:no_price:"
    <model>)`` — never a price, and never a silent 0 (OI-1361). This
    used to end on ``next(iter(cfg.models.values()), None)``, so an unknown model name
    inherited whichever entry happened to sit FIRST in the kimi_cli section (today
    kimi-k3 at 3.00 in / 15.00 out), and that invented number reached the receipt as a
    confirmed ``cost_usd``, indistinguishable from a measured one.

    Resolution now goes through ``_resolve_registry_model_entry``, the same
    deterministic, iteration-order-independent lookup the sibling
    ``_load_pricing_from_registry`` has used since OI-1355 / PR #1609. Both pricing
    handlers therefore resolve identically and cannot drift apart again — the
    asymmetry was the whole defect: the guess was removed from one handler and left
    standing in the other.

    The model key comes from ``_kimi_resolve_requested_key`` — the SAME resolver the
    spawn seam, governance labeling and the constraint pre-flight already share — so
    the price is now computed for the model that actually ran. It previously used its
    own ad-hoc rule (``(model or "").strip() or "kimi-default"``), which disagreed with
    the canonical resolver on seven of ten real inputs. The worst case was an absent
    model: the dispatch RUNS on the registry's K3 default (3.00 in / 15.00 out) and was
    PRICED as kimi-default (0.60 / 2.50) — a factor 5.8 under-report on every kimi
    dispatch that did not name a model explicitly.

    The CLI placeholders ("default", "sonnet", "") and the bare aliases ("kimi",
    "kimi-default", "kimi_cli") all resolve through that shared path. Note this is why
    the old guess looked harmless: for "default"/"sonnet" the first-entry fallback
    happened to land on kimi-k3, which was the right answer for the wrong reason.

    One caller does not speak registry keys at all: the envelope lane stamps
    ``adapter_result.model`` with the CLI ARG ("kimi-code/k3"), which
    ``envelope_govern`` forwards here. ``_kimi_entry_from_cli_arg`` reverse-maps that
    through the registry's own ``cli_model_arg`` field. Removing the guess without
    this step would have blacked out cost on the whole envelope door — the guess was
    masking a second, independent gap, and priced "kimi-code/kimi-for-coding" as K3
    (18.00) when the model that ran was K2-7 (3.10).
    """
    if not token_usage or token_usage.get("unavailable") or (
        token_usage.get("input", 0) == 0 and token_usage.get("output", 0) == 0
    ):
        return None, ""
    try:
        from providers import provider_registry as _reg
        registry = _reg.load()
        cfg = registry.get("kimi_cli")
        if cfg is None or not cfg.models:
            return None, f"unavailable:no_price:{model or ''}"
        target_key = _kimi_resolve_requested_key(model)
        entry = _resolve_registry_model_entry(cfg, "kimi_cli", target_key)
        if entry is None:
            # The envelope lane hands us the CLI arg form, not a registry key. It can
            # arrive either raw (adapter_result.model) or already carried through the
            # canonical resolver (VNX_KIMI_MODEL set in CLI-arg form, no explicit -m,
            # so target_key IS the CLI arg). Try both.
            entry = _kimi_entry_from_cli_arg(cfg, target_key) or _kimi_entry_from_cli_arg(
                cfg, model
            )
        if entry is None:
            logger.warning(
                "_compute_kimi_cost: no match for model=%r (resolved key %r, "
                "registry_key=kimi_cli, %d models in section) — miss, not a "
                "fabricated price",
                model, target_key, len(cfg.models),
            )
            return None, f"unavailable:no_price:{target_key}"
        cost_in = (token_usage.get("input", 0) / 1_000_000) * entry.cost_input_per_mtok
        cost_out = (token_usage.get("output", 0) / 1_000_000) * entry.cost_output_per_mtok
        entry_date = _entry_price_date(entry)
        source = f"{target_key}@{entry_date}" if entry_date else target_key
        return round(cost_in + cost_out, 8), source
    except Exception as exc:
        logger.debug("_compute_kimi_cost failed: %s", exc)
        return None, "unavailable:price_error"


def _registry_price_source(provider: str, model: str) -> str:
    """Provenance string for a registry-resolved price (ADR-040).

    ``<model>@<latest-version-date>`` for a priced model, or the
    ``unavailable:no_price:<model>`` sentinel for a model with no price. Reads
    the same ``resolve_price_versions`` resolution point ``price_run`` uses, so
    the flat-field fast path and the price_run fallback never disagree about
    which price was applied.
    """
    from providers import provider_registry as _reg

    registry_key = _PROVIDER_TO_REGISTRY_KEY.get(provider)
    if registry_key is None and provider.startswith("litellm:") and ":" in provider:
        registry_key = provider.split(":", 1)[1].split(":", 1)[0]
    if not registry_key:
        return f"unavailable:no_price:{model}"
    try:
        versions = _reg.resolve_price_versions(registry_key, model)
    except Exception:
        return f"unavailable:no_price:{model}"
    if not versions:
        return f"unavailable:no_price:{model}"
    date = versions[-1].date
    return f"{model}@{date}" if date else model


def _compute_cost(
    provider: str, model: str, token_usage: Dict[str, Any]
) -> tuple[Optional[float], str]:
    """Compute (cost_usd, cost_source) from wave7_models.yaml pricing (ADR-040).

    Returns ``(None, "")`` on unavailable/zero usage; ``(None, "unavailable:
    no_price:<model>")`` on a lookup miss; ``(None, "unavailable:price_error")``
    when pricing itself fails; and ``(cost, "<model>@<version-date>")`` when
    priced — never a silent 0, so a missing price is distinguishable from a
    genuinely free run.
    """
    if not token_usage or token_usage.get("unavailable") or (
        token_usage.get("input", 0) == 0 and token_usage.get("output", 0) == 0
    ):
        return None, ""
    if provider == "kimi":
        return _compute_kimi_cost(model, token_usage)
    pricing = _load_pricing_from_registry(provider, model)
    if pricing:
        cost_in = (token_usage.get("input", 0) / 1_000_000) * pricing["input"]
        cost_out = (token_usage.get("output", 0) / 1_000_000) * pricing["output"]
        # Cache-read tokens are reported separately from "input" (the claude result
        # event's input_tokens excludes them), so they add to the bill at their own
        # price. Only models whose registry entry carries that price bill them.
        cost_cache = (token_usage.get("cache_hit", 0) / 1_000_000) * pricing.get("cache_read", 0.0)
        return round(cost_in + cost_cache + cost_out, 8), _registry_price_source(provider, model)
    # Registry miss — fall back to price_run so API lanes (litellm:deepseek/zai,
    # codex-API, gemini) still resolve to real dollars rather than silently
    # landing at 0. price_run returns (None, "unavailable:no_price:<model>") for
    # a model without a price, which is the correct documented-$0 result.
    try:
        from provider_costs import price_run  # noqa: PLC0415
        return price_run(
            provider,
            model,
            [
                {
                    "input": token_usage.get("input", 0),
                    "output": token_usage.get("output", 0),
                    "cache_read": token_usage.get("cache_hit", 0),
                }
            ],
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("_compute_cost: price_run fallback failed for %s/%s: %s", provider, model, exc)
        return None, "unavailable:price_error"


def _build_frontmatter(
    args: argparse.Namespace,
    provider: str,
    model_used: str,
    result: Any,
    duration: float,
    token_usage: Dict[str, int],
    cost_usd: Optional[float],
    cost_source: Optional[str] = None,
) -> Dict[str, Any]:
    """Build unified_report_v1 frontmatter from dispatch context + spawn result."""
    from unified_report_schema import SCHEMA_VERSION, report_cost_fields

    spawn_fm = result.frontmatter_fields() if hasattr(result, "frontmatter_fields") else {}

    args_task_class = getattr(args, "task_class", None)
    task_class = (
        (args_task_class.strip() if isinstance(args_task_class, str) else "")
        or (os.environ.get("VNX_TASK_CLASS", "") or "").strip()
        or "implementation"
    )

    frontmatter: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "dispatch_id": args.dispatch_id,
        "provider": spawn_fm.get("provider", provider.split(":")[0]),
        "sub_provider": spawn_fm.get("sub_provider", "none"),
        "model": model_used,
        "terminal_id": args.terminal_id,
        "pool_id": "headless",
        "role": getattr(args, "role", None) or "backend-developer",
        "task_class": task_class,
        "pr_id": getattr(args, "pr_id", None) or "none",
        "duration_seconds": round(duration, 3),
        "exit_code": spawn_fm.get("exit_code", getattr(result, "returncode", 1)),
        "token_usage": spawn_fm.get("token_usage", {
            "input": token_usage.get("input", 0),
            "output": token_usage.get("output", 0),
            "cache_read": token_usage.get("cache_hit", 0),
        }),
        # Price and its provenance as one pair (ADR-040): ``<model>@<version-date>``
        # next to a priced cost, and a null cost always next to an ``unavailable:``
        # source, the only null the schema accepts. A measured free run keeps 0.0.
        **report_cost_fields(cost_usd, cost_source),
        "route_decision": {
            "strategy": os.environ.get("VNX_ROUTE_STRATEGY", "default"),
            "selected_provider": provider,
            "selected_model": model_used,
        },
    }

    # Surface explicit token-accounting availability when the adapter reports it
    # (e.g. kimi-cli 1.44.0 stream-json carries no usage). Read from the result
    # object directly — not from frontmatter_fields() — to keep the cross-provider
    # frontmatter contract stable.
    tum = getattr(result, "token_usage_measured", None)
    if tum is not None:
        frontmatter["token_usage_measured"] = bool(tum)

    # OI-2066: the lane's own statement that its deadline stopped the run.
    frontmatter.update(_deadline_frontmatter(result))

    return frontmatter


def _deadline_frontmatter(result: Any) -> Dict[str, Any]:
    """``deadline_exceeded: true`` + ``deadline_seconds`` when the lane's own
    total deadline stopped the run, else nothing (OI-2066).

    One pair of fields for every lane, set only where the run was killed BECAUSE
    the deadline ran out: the drainer for kimi
    (``_streaming_drainer._make_error_event`` -> ``KimiSpawnResult``) and
    ``SubprocessAdapter.read_events_with_timeout`` for the claude-harness lanes
    (``ClaudeSpawnResult`` -> the glm/deepseek harness results). A stall kill
    or any other failure carries no ``deadline_exceeded_seconds`` and adds
    nothing here. The review-gate runner books ``timeout`` on this pair alone
    (``gate_runner._raise_if_lane_deadline_fired``) and never infers it from
    ``duration_seconds``, which for deepseek includes prompt and worktree setup
    the lane's timer never saw.

    Read from the result object, like ``token_usage_measured``, so the
    ``frontmatter_fields()`` contract stays as it is. Only a real number counts:
    a result without the attribute, or a test double, adds nothing.
    """
    seconds = getattr(result, "deadline_exceeded_seconds", None)
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return {}
    return {"deadline_exceeded": True, "deadline_seconds": float(seconds)}


_DEADLINE_MARK_KEYS = ("deadline_exceeded", "deadline_seconds")

# The name a worker report that cannot carry the mark is set aside under
# (OI-2069 round 2). Not ``.md``: every reader of unified_reports/ takes either
# the exact ``<dispatch_id>.md`` (plan_gate_panel._read_report, kimi_gate,
# glm_gate, gate_runner via the governed dispatcher) or a ``*.md`` glob (the
# companion-report search, the receipt processor and its converter), so no
# reader ever books a verdict from it.
_UNMARKED_REPORT_SUFFIX = ".deadline-unmarked"


class DeadlineMarkError(RuntimeError):
    """The lane's deadline mark could not be put on the report on disk (OI-2069).

    A RuntimeError, so the report step's retry loop (``_emit_marked_report``)
    retries it like any failed report write. Every way the mark can fail ends
    here: a read error, a report that is not UTF-8, a composed text the readers'
    parser does not read as cut off, and a write error.
    """


def _split_readable_frontmatter(text: str) -> Optional[tuple]:
    """``(mapping, lines, start, end)`` when *text* opens with a frontmatter block
    that parses to a mapping, else None.

    *lines* is ``text.splitlines(keepends=True)``; ``lines[start]`` is the
    opening fence and ``lines[end]`` the closing one. The fences are found with
    the same rule as ``unified_report_schema.extract_frontmatter``, so a block
    this function accepts is the block every report reader parses. A block the
    readers' parser refuses, by SchemaViolation or by any other ValueError (a
    timestamp such as ``2026-13-45`` raises a plain ValueError from inside
    ``yaml.safe_load``) or by running out of recursion depth, is not readable.
    """
    from unified_report_schema import parse_frontmatter

    try:
        mapping = parse_frontmatter(text)
    except (ValueError, RecursionError):
        return None
    lines = text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.strip() != "")
    end = next(j for j in range(start + 1, len(lines)) if lines[j].strip() == "---")
    return mapping, lines, start, end


def _commented_top_level_entries(block: List[str], keys: List[str]) -> List[str]:
    """*block* (frontmatter lines, without fences) with the top-level entries for *keys* commented out.

    An entry is its key line at column 0 (``key:``, ``"key":`` or ``'key':``) plus
    the indented lines that continue it, up to the next line that starts at
    column 0. Each of its non-blank lines gains a ``# `` in front; every other
    line is kept as it is. Commented, not removed: the line stays where it was,
    so a block scalar above it keeps the line break that ends its value (the
    readers join the block without the last line break), and the value the
    worker wrote stays readable for a person. The caller verifies the result
    with the readers' parser, so an entry this rule reads wrongly never reaches
    disk.
    """
    if not keys:
        return block
    alternatives = "|".join(
        f'{re.escape(key)}|"{re.escape(key)}"|\'{re.escape(key)}\'' for key in keys
    )
    key_line = re.compile(rf"^(?:{alternatives})[ \t]*:(?:[ \t]|$)")
    result: List[str] = []
    in_entry = False
    for line in block:
        content = line.rstrip("\r\n")
        if not (in_entry and (content[:1] in (" ", "\t") or content.strip() == "")):
            in_entry = bool(key_line.match(content))
        result.append(f"# {line}" if in_entry and content.strip() else line)
    return result


def _marked_report_text(text: str, mark: Dict[str, Any]) -> Optional[str]:
    """*text* with the lane's deadline mark in its frontmatter, or None when it already carries it.

    The worker's own bytes stay as they are; the mark is inserted as text, never
    by serialising the worker's frontmatter again. ``yaml.safe_dump`` of a
    worker mapping rewrote an escaped ``summary: "A\\n---\\nB"`` into a block
    scalar with an indented ``---`` line, which the report readers take for the
    closing fence: the frontmatter became unreadable and the deadline vanished
    (codex on fc66dc12).

    - A readable frontmatter keeps every line, and the two mark lines go in
      directly after its opening fence. Not before the closing one: the readers
      join the block's lines without the last line break
      (``extract_frontmatter``), so anything after a trailing block scalar
      changes its value (``|`` gains a ``\\n``, ``|+`` gains the blank lines
      under it). A top-level entry the worker wrote for one of the two mark keys
      is commented out first: the lane's statement wins, and the block holds
      each key once.
    - A report without a readable frontmatter gets a block holding only the
      pair on top of its full original text.

    Before the text is returned it is parsed with the readers' own parser
    (``unified_report_schema.parse_frontmatter``, the parser behind
    ``gate_lane_contract.lane_deadline_detail``). It must read as cut off, hold
    each mark key exactly once with the lane's value and type, and keep every
    other field the worker wrote with the same value. Anything else raises
    DeadlineMarkError, so the report on disk is never replaced by one the
    readers cannot read.
    """
    import yaml
    from gate_lane_contract import lane_deadline_detail
    from unified_report_schema import extract_frontmatter, parse_frontmatter

    split = _split_readable_frontmatter(text)
    if split is None:
        pair = yaml.safe_dump(mark, default_flow_style=False, sort_keys=False)
        marked = f"---\n{pair}---\n\n{text}"
        expected = dict(mark)
    else:
        mapping, lines, start, end = split
        # Type as well as value: a worker's `deadline_exceeded: 1` equals True in
        # Python, but the readers take only a YAML `true` as the signal.
        if all(type(mapping.get(key)) is type(value) and mapping.get(key) == value
               for key, value in mark.items()):
            return None
        block = _commented_top_level_entries(lines[start + 1:end], [key for key in mark if key in mapping])
        newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
        pair = yaml.safe_dump(mark, default_flow_style=False, sort_keys=False).replace("\n", newline)
        marked = "".join(lines[:start + 1]) + pair + "".join(block + lines[end:])
        expected = {**mapping, **mark}

    if lane_deadline_detail(marked) is None:
        raise DeadlineMarkError("the marked report does not read as cut off by its deadline")
    parsed = parse_frontmatter(marked)
    if parsed != expected or any(type(parsed[key]) is not type(value) for key, value in mark.items()):
        changed = sorted(str(key) for key in set(parsed) | set(expected) if parsed.get(key) != expected.get(key))
        raise DeadlineMarkError(f"the marked frontmatter does not read as the worker's plus the mark (changed: {changed})")
    root = yaml.compose(extract_frontmatter(marked)[0], Loader=yaml.SafeLoader)
    key_names = [key_node.value for key_node, _value_node in root.value]
    if any(key_names.count(key) != 1 for key in mark):
        raise DeadlineMarkError("the marked frontmatter does not hold each mark key exactly once")
    return marked


def _mark_deadline_on_report(report_path: Path, frontmatter: Dict[str, Any]) -> None:
    """Put the lane's deadline mark on the report on disk when the deadline cut the run (OI-2069).

    ``emit_unified_report`` keeps a contract-valid report that already exists
    (idempotent early return), so a worker that wrote its own early PASS report
    before the deadline killed it left a report without ``deadline_exceeded``,
    and every verdict reader booked it as a finished review: codex reproduced
    ``kimi_gate`` pass, exit 0, ``closure_verifier`` GO.

    The mark goes onto the report, not into a second channel next to it. The
    readers of the signal (``gate_lane_contract.lane_deadline_detail``: the
    review-gate runner's harness lane, ``kimi_gate`` and ``glm_gate`` live and
    with ``--reprocess``, the companion-report search, the plan-gate seat
    reader, its re-extraction and the tiebreaker) all read report text; the
    governed dispatcher hands back text and never the run result, and
    ``--reprocess`` and the companion search read a report long after the run.

    Only the pair is added (``_marked_report_text``): the worker's frontmatter
    lines stay as they are and the text after the closing fence stays byte for
    byte; a report without a readable frontmatter gets a pair-only block on top.
    No exit code or failure reason appears that the worker did not write, so
    every other reader keeps its old reading.

    Does nothing when *frontmatter* carries no ``deadline_exceeded: true`` (the
    run was not cut by its deadline) or when the report already carries the
    pair. Raises DeadlineMarkError, a RuntimeError, on every failure: the read
    (OSError, a report that is not UTF-8), composing and verifying the marked
    text, and the write. The report step's retry loop retries it; when it keeps
    failing, ``_set_unmarkable_report_aside`` takes over.
    """
    mark = {key: frontmatter[key] for key in _DEADLINE_MARK_KEYS if key in frontmatter}
    if mark.get("deadline_exceeded") is not True:
        return
    import atomic_io

    path = Path(report_path)
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DeadlineMarkError(f"deadline mark: cannot read report {path}: {exc}") from exc
    try:
        marked = _marked_report_text(text, mark)
    except DeadlineMarkError as exc:
        raise DeadlineMarkError(f"deadline mark: report {path} left as it is: {exc}") from exc
    except Exception as exc:
        raise DeadlineMarkError(
            f"deadline mark: report {path} left as it is: {type(exc).__name__}: {exc}"
        ) from exc
    if marked is None:
        return
    try:
        atomic_io.atomic_write_text(path, marked)
    except (OSError, ValueError) as exc:
        raise DeadlineMarkError(f"deadline mark: cannot write report {path}: {exc}") from exc
    logger.warning(
        "provider_dispatch: deadline mark written onto the existing report %s "
        "(deadline_seconds=%s): the lane's deadline cut this run",
        path, mark.get("deadline_seconds"),
    )


def _set_unmarkable_report_aside(
    report_path: Path, frontmatter: Dict[str, Any], write_lane_report: Any, failure: BaseException,
) -> Path:
    """The fail-closed end state of a cut run whose report cannot carry the mark (OI-2069 round 2).

    After a deadline cut, the report on disk either carries the readable mark or
    no reader can book it as a pass. When ``_mark_deadline_on_report`` keeps
    failing, the worker's report is renamed to ``<dispatch_id>.md.deadline-unmarked``
    (``_UNMARKED_REPORT_SUFFIX``: no reader takes it) and *write_lane_report*
    writes the lane's own report at the canonical path. That is the report a
    cut run gets when its worker wrote none: the lane's full frontmatter
    (*frontmatter*) with ``deadline_exceeded: true``, which every reader books
    as timeout, plus ``worker_report_set_aside`` naming where the worker's bytes
    went. The lane's report goes through the same marker before it is checked:
    ``emit_unified_report`` serialises with ``yaml.dump``, which turns a lane
    string holding a ``---`` line (a lifted ``failure_reason``) into a scalar
    the readers cut at that line, and the marker then puts a pair-only block on
    top.

    The rename comes first because it is the step least likely to fail and the
    one that settles the outcome: from that moment the canonical path holds
    nothing a reader can book as a pass. When the rename fails the report is
    removed instead. When the lane's report cannot be written or does not read
    as cut off, the canonical path is left empty and DeadlineMarkError is
    raised: no report, so the gate books its dispatch as failed, never as a
    pass. Only when neither the rename nor the removal works does the unmarked
    report stay, and the error says so.

    Returns the canonical report path holding the lane's report.
    """
    from gate_lane_contract import lane_deadline_detail

    path = Path(report_path)
    aside: Optional[Path] = path.with_name(path.name + _UNMARKED_REPORT_SUFFIX)
    try:
        os.replace(path, aside)
    except FileNotFoundError:
        aside = None
    except OSError as move_exc:
        aside = None
        try:
            path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.critical(
                "provider_dispatch: the unmarked report %s stays on disk after a deadline cut: "
                "it could not be set aside (%s) nor removed (%s)",
                path, move_exc, unlink_exc,
            )
            raise DeadlineMarkError(
                f"deadline mark: {failure}; the unmarked report {path} could not be set aside "
                f"({move_exc}) nor removed ({unlink_exc})"
            ) from failure
        logger.error(
            "provider_dispatch: unmarked report %s removed after a deadline cut: it could not be "
            "set aside (%s)", path, move_exc,
        )
    try:
        written = Path(write_lane_report(aside.name if aside is not None else None))
        _mark_deadline_on_report(written, frontmatter)
        if lane_deadline_detail(written.read_bytes().decode("utf-8")) is None:
            raise DeadlineMarkError(f"the lane's report {written} does not read as cut off")
    except Exception as exc:
        try:
            path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            logger.critical(
                "provider_dispatch: an unverified lane report %s stays on disk after a deadline cut: %s",
                path, unlink_exc,
            )
        raise DeadlineMarkError(
            f"deadline mark: {failure}; the lane's own report could not take its place either "
            f"({type(exc).__name__}: {exc}); no report remains at {path}"
            + (f", the worker's report is at {aside}" if aside is not None else "")
        ) from exc
    logger.error(
        "provider_dispatch: deadline mark could not be written onto %s (%s); the worker's report "
        "was set aside at %s and the lane's own report took its place",
        path, failure, aside if aside is not None else "(removed)",
    )
    return written


_EMIT_MAX_RETRIES = 3
_EMIT_RETRY_DELAY = 0.5  # seconds; multiplied by attempt number for backoff

# Terminal → track mapping for headless provider dispatches (T0 plans, T1/T2/T3
# execute Track A/B/C). Unknown terminals fall back to "headless".
_TERMINAL_TRACK = {"T1": "A", "T2": "B", "T3": "C"}


def _record_provider_metadata(
    args: argparse.Namespace,
    provider: str,
    status: str,
    report_path: Path,
    state_dir: Path,
    model_used: Optional[str] = None,
) -> None:
    """Best-effort: upsert a provider+model-stamped dispatch_metadata row.

    This is what makes the self-learning/intelligence layer provider-aware: the
    headless multi-provider path previously wrote NO dispatch_metadata row, so
    non-Claude work created zero intelligence rows and the receipt processor's
    outcome UPDATE was a silent no-op. Failures here never abort the dispatch.
    """
    try:
        from dispatch_metadata_db import upsert_dispatch_provider_row  # noqa: PLC0415
        db_path = Path(state_dir) / "quality_intelligence.db"
        terminal = getattr(args, "terminal_id", "") or ""
        # Receipt-quality PR-4: capture-gap backfill at metadata-WRITE time.
        # Derive a genuine role: normalize the fake sentinel "" away (OI-981),
        # then recover from the instruction's "Role:" header. Where no
        # real role is derivable, leave null — the resolver stamps
        # identity_unresolved at emit.
        role = getattr(args, "role", None)
        try:
            from dispatch_identity import (  # noqa: PLC0415
                extract_role_from_instruction,
                normalize_role,
            )
            role = normalize_role(role) or extract_role_from_instruction(
                getattr(args, "instruction", "") or ""
            )
        except Exception:  # noqa: BLE001 — role derivation is non-fatal
            role = role or None
        upsert_dispatch_provider_row(
            db_path,
            dispatch_id=args.dispatch_id,
            terminal=terminal,
            provider=provider,
            model=model_used or None,
            track=_TERMINAL_TRACK.get(terminal, "headless"),
            role=role,
            gate=getattr(args, "gate", None) or None,
            pr_id=getattr(args, "pr_id", None),
            outcome_status=status,
            report_path=str(report_path),
            # No project_id kwarg: upsert resolves it store-derived from db_path
            # (fail-closed). Passing the env-literal here would short-circuit that.
        )
    except Exception as exc:  # noqa: BLE001 — metadata logging is non-fatal
        logger.warning(
            "_record_provider_metadata: failed for dispatch=%s provider=%s (non-fatal): %s",
            getattr(args, "dispatch_id", "?"), provider, exc,
        )


def _event_store_safety_net(event_store: Any, args: argparse.Namespace) -> None:
    """Finally-path safety net: archive + clear the live event stream when an
    UNEXPECTED exception bypassed _emit_governance (which normally owns the
    archive → receipt-pointer → clear sequence).

    Idempotent by construction: after a normal _emit_governance the live file
    is already truncated, so EventStore.archive() no-ops (empty file) and the
    truncate is harmless.  Never raises — cleanup must not mask the original
    error from the spawn path.
    """
    if event_store is None:
        return
    try:
        event_store.clear(args.terminal_id, archive_dispatch_id=args.dispatch_id)
    except Exception:  # noqa: BLE001 — safety net must never mask the spawn error
        logger.warning(
            "_event_store_safety_net: archive/clear failed for %s",
            getattr(args, "dispatch_id", "?"),
            exc_info=True,
        )


def _derive_delivery_state(status: str, result: Any) -> str:
    """Map a spawn outcome to one of the four provider-lane delivery states.

    success → session_ready (delivered and reported). blocked → delivery_refused
    (refused before delivery). failure/timeout → deliver_failed when the spawn
    boundary itself failed (returncode 126/127 = binary missing / cannot
    execute), otherwise submit_failed (delivered but nothing reported).

    "Delivered" is NOT derived from whether the process lives — it is derived
    from the spawn boundary: a returned result with any returncode other than
    126/127 means the worker was launched, so a non-success outcome is a submit
    failure, not a delivery failure.
    """
    if status == "success":
        return _DELIVERY_STATE_SESSION_READY
    if status == "blocked":
        return _DELIVERY_STATE_DELIVERY_REFUSED
    returncode = getattr(result, "returncode", None)
    if returncode in (126, 127):
        return _DELIVERY_STATE_DELIVER_FAILED
    return _DELIVERY_STATE_SUBMIT_FAILED


# failure_classification categories that are unambiguous provider quota/auth
# failures (OI-1263 fix). The prior wiring hung the router-lane cooldown write
# off WorkflowSupervisor.handle_incident, gated on a PROVIDER_* incident class
# — but the only production callers of handle_incident (subprocess_health_monitor.py)
# only ever raise PROCESS_CRASH/TERMINAL_UNRESPONSIVE, so that gate never opened
# and 9 dispatches died on the same kimi-403 (2026-08-16 11:03:24-11:11:32)
# with the lane never marked out. The actual observation point is here: every
# dispatch function funnels its outcome through _emit_governance, which ALREADY
# computes failure_class from the same event-payload text a 500-wrapper or a
# bare exit code would otherwise hide (see failure_classification.py's own
# docstring and lege-provider-credits-lezen-als-server-error) — this hook just
# consumes that existing classification instead of discarding it.
#
# "model_error" is deliberately excluded: it also matches generic
# 5xx/overloaded/capacity text that is not necessarily this lane out of
# budget, and incident_taxonomy.classify_provider_failure has no "not a
# provider failure" branch of its own (by design — see its docstring, the gate
# is the caller's job); feeding it an unrelated transient blip would still
# resolve to PROVIDER_QUOTA_EXHAUSTED and cool the lane down for hours.
_PROVIDER_LANE_COOLDOWN_FAILURE_CLASSES = frozenset({"auth_rejected", "credit_exhausted"})


def _maybe_record_provider_lane_cooldown(
    *,
    lane: str,
    failure_class: Optional[str],
    reason: str,
    state_dir: Path,
) -> None:
    """Write a router-lane cooldown at the place a provider failure is actually
    observed: the provider-lane dispatch itself (OI-1263).

    ``failure_class``/``reason`` are what ``failure_classification.classify_failure_safe``
    already computed a few lines above this call's call site, from the SAME
    payload text (``result.error`` / ``completion_text``) that carries the real
    reason even when the transport wraps it in a generic 500. Only the two
    classes that are unambiguous provider failures gate a write;
    ``incident_taxonomy.classify_provider_failure`` then reuses that same
    reason text to pick the specific sub-class (auth / rate-limit / quota) —
    no second 403/429 detector. ``lane`` is the literal provider string the
    dispatch actually used (e.g. "kimi", "deepseek-harness"), never a
    component label — the exact value the smart router's ``lane_available``
    gate keys on.

    Best-effort: ``record_lane_failure`` already swallows its own failures, so
    this can only ever add a log line, never break a dispatch.
    """
    if not lane or failure_class not in _PROVIDER_LANE_COOLDOWN_FAILURE_CLASSES:
        return
    try:
        from incident_taxonomy import classify_provider_failure  # noqa: PLC0415
        from providers.smart_router.availability import record_lane_failure  # noqa: PLC0415

        incident_class = classify_provider_failure(reason)
        record_lane_failure(
            lane, reason or failure_class, state_dir=state_dir, incident_class=incident_class,
        )
    except Exception as exc:  # noqa: BLE001 — cooldown bookkeeping must never break a dispatch
        logger.warning(
            "_maybe_record_provider_lane_cooldown: failed for lane=%r (non-fatal): %s",
            lane, exc,
        )


# failure_classification's class -> the reason recorded for the provider's
# reachability. Only the two classes that are unambiguous provider refusals,
# for the same reason as _PROVIDER_LANE_COOLDOWN_FAILURE_CLASSES above; the
# class is the one already computed from the event payload, never re-detected.
_PROVIDER_REACHABILITY_REASON_BY_FAILURE_CLASS = {
    "credit_exhausted": "insufficient_balance",
    "auth_rejected": "auth_401",
}


def _maybe_record_provider_reachability(
    *,
    provider: str,
    status: str,
    failure_class: Optional[str],
    reason: str,
    state_dir: Path,
) -> None:
    """Book this dispatch as an outcome of a real call to ``provider`` in the
    reachability record: a success confirms it, a credit/auth refusal marks it
    unreachable, anything else (a timeout, a model error) says nothing.

    ``litellm:<sub-provider>:<model>`` strings are skipped: the record is keyed
    per provider and does not model the sub-provider behind a litellm route.
    Best-effort: never raises back into the dispatch.
    """
    try:
        import provider_reachability

        if not provider_reachability.is_valid_provider_key(provider):
            return
        source = f"provider_dispatch:{provider}"
        if status == "success":
            provider_reachability.record_success(provider, source=source, state_dir=state_dir)
            return
        unreachable_reason = _PROVIDER_REACHABILITY_REASON_BY_FAILURE_CLASS.get(failure_class or "")
        if unreachable_reason:
            provider_reachability.record_unreachable(
                provider, unreachable_reason, reason, source=source, state_dir=state_dir,
            )
    except Exception as exc:  # vnx-silent-except: logged with provider and reason; reachability bookkeeping must never break a dispatch
        logger.warning(
            "_maybe_record_provider_reachability: failed for provider=%r (non-fatal): %s",
            provider, exc,
        )


# ADR-043 (K2a-2): the producer part of the run_id of every cost-ledger line
# this lane writes: <project_id>:provider_dispatch:<dispatch_id>:<attempt>.
COST_LEDGER_PRODUCER = "provider_dispatch"


def _emit_old_cost_event(
    args: argparse.Namespace, provider: str, model_used: str, token_usage: Dict[str, Any], state_dir: Path,
) -> tuple:
    """The old ``emit_provider_cost`` event for a lane not on the ledger yet; ``(cost_usd, cost_source)``.

    Raises on a failed write (ADR-005, fail-loud). The pid is store-derived,
    best-effort: an unresolved tenant goes to the unattributed ledger.
    """
    from provider_costs import emit_provider_cost  # noqa: PLC0415

    cost_usd, cost_source = _compute_cost(provider, model_used, token_usage)
    from harness_run_cost import ledger_project_id
    _cost_pid = ledger_project_id(state_dir)
    emit_provider_cost(
        provider=provider,
        model=model_used,
        input_tokens=token_usage.get("input") if token_usage else None,
        output_tokens=token_usage.get("output") if token_usage else None,
        cost_usd_estimate=cost_usd,
        dispatch_id=args.dispatch_id,
        project_id=_cost_pid, cost_source=cost_source,
    )
    return cost_usd, cost_source


def _cli_spawn_refused(result: Any) -> Optional[str]:
    """The explicit refusal evidence of a codex/kimi builder spawn, else ``None``.

    Only a launch refusal — the model would not resolve, the binary was missing,
    the process never started — is named in ``spawn_refused`` by the spawn
    itself. No usage is NOT evidence of one: codex also returns no usage after a
    stream failure that followed model output, and that run books ``unknown``
    usage with its reason, exactly like kimi, never a zero-token
    ``unavailable:spawn_refused`` line (K2b round 2).
    """
    refused = getattr(result, "spawn_refused", None)
    if isinstance(refused, str) and refused.strip():
        return refused.strip()
    return None


def _book_cli_builder_run(
    args: argparse.Namespace,
    provider: str,
    model_used: str,
    result: Any,
    window: tuple,
    token_usage: Dict[str, Any],
    state_dir: Path,
) -> tuple:
    """Book a codex/kimi builder run's own ledger line (K2b); ``(cost_usd, cost_source, run_ids)``.

    The measured end of both lanes: the CLI has exited and ``result.token_usage``
    carries what it reported. Booking is fail-open, and a refused booking falls
    back to the old event, so this dispatch still gets a receipt with a cost.
    """
    import harness_run_cost  # noqa: PLC0415
    from provider_costs import costs_path_in  # noqa: PLC0415

    record, _reason = harness_run_cost.book_cli_builder(
        provider=provider, model_requested=model_used, started=window[0], ended=window[1],
        token_usage=getattr(result, "token_usage", None),
        spawn_refused=_cli_spawn_refused(result),
        project_id=harness_run_cost.ledger_project_id(state_dir),
        producer=COST_LEDGER_PRODUCER, ref=args.dispatch_id,
        # The store this lane resolved (state_dir is its <data>/state), so a
        # pinned state dir books where the receipt and report of this run land.
        ledger_path=costs_path_in(state_dir.parent),
    )
    if record is None:
        model = harness_run_cost.lane_model(provider, model_used)
        cost_usd, cost_source = _emit_old_cost_event(args, provider, model, token_usage, state_dir)
        return cost_usd, cost_source, None
    return harness_run_cost.receipt_cost([record])


def _book_dispatch_cost(
    args: argparse.Namespace,
    provider: str,
    model_used: str,
    result: Any,
    token_usage: Dict[str, Any],
    window: tuple,
    state_dir: Path,
) -> tuple:
    """Book the run's cost before the receipt (ADR-005): ``(cost_usd, cost_source, cost_ledger_run_ids)``.

    A builder run on a claude harness lane writes its cost-ledger line
    (ADR-043, ``harness_run_cost``) and the receipt takes its cost from it.
    When the run's attempts were already booked by the subprocess lane
    (``_dispatch_claude`` hands them over as ``result.cost_ledger_records``),
    those records are the receipt's and nothing is written twice. A codex or
    kimi builder run books its own line through the CLI booker (K2b), fail-open:
    a refusal leaves the old event to price the receipt. Every other lane and
    role writes the old event. Harness-lane ledger errors propagate: the caller
    writes no receipt (fail-loud).
    """
    import harness_run_cost  # noqa: PLC0415

    if harness_run_cost.books_cli_run(provider, vars(args).get("role")):
        return _book_cli_builder_run(args, provider, model_used, result, window, token_usage, state_dir)
    if not harness_run_cost.writes_builder_run(provider, vars(args).get("role")):
        cost_usd, cost_source = _emit_old_cost_event(args, provider, model_used, token_usage, state_dir)
        return cost_usd, cost_source, None
    records = getattr(result, "cost_ledger_records", None)
    if not isinstance(records, list):
        run = harness_run_cost.BuilderRun(
            provider=provider, model=model_used, started=window[0], ended=window[1],
            session_id=getattr(result, "session_id", None),
            spawn_refused=getattr(result, "spawn_refused", None),
        )
        records = [harness_run_cost.record_builder_run(
            run, project_id=harness_run_cost.ledger_project_id(state_dir),
            producer=COST_LEDGER_PRODUCER, dispatch_id=args.dispatch_id,
        )]
    return harness_run_cost.receipt_cost(records)


def _resolve_receipt_role(args: argparse.Namespace, state_dir: Path) -> str:
    """Resolve the role stamped on the receipt, fail-open (step A of ``_emit_governance``).

    The shared resolver prefers the genuinely-set --role (never the fake
    sentinel "" default, OI-981), falls back to dispatch_metadata, then stamps
    identity_unresolved. A resolver error must never break receipt emission, so
    it logs at debug (with ``exc_info``) and returns ``_IDENTITY_UNRESOLVED``.
    The identity imports stay lazy: this runs once per receipt, not per import.
    """
    try:
        from dispatch_identity import normalize_role, resolve_effective_role
        _project_id = vars(args).get("project_id")
        if not _project_id and not normalize_role(getattr(args, "role", None)):
            from dispatch_cli import _resolve_project_id  # noqa: PLC0415
            _project_id = _resolve_project_id()
        return resolve_effective_role(
            getattr(args, "role", None), args.dispatch_id, _project_id, state_dir=state_dir,
        )
    except Exception:  # noqa: BLE001 — identity join is fail-open
        logger.debug(
            "_emit_governance: role resolution failed open dispatch=%s",
            getattr(args, "dispatch_id", "?"),
            exc_info=True,
        )
        return _IDENTITY_UNRESOLVED


def _record_dispatch_outcome(
    *,
    provider: str,
    status: str,
    failure_class: Optional[str],
    failure_reason: Optional[str],
    result: Any,
    state_dir: Path,
    event_store: "Optional[Any]",
    args: argparse.Namespace,
) -> None:
    """The post-receipt tail of ``_emit_governance`` (step C), all fail-open.

    Runs only after the receipt is durably emitted:

    - OI-1263: on a non-success status, the router-lane cooldown write, using
      the failure class/reason the retry loop already computed from the event
      payload — never a second 403/429 detector.
    - OI-1454: the same observation as a reachability record every consumer
      reads (adapters, classifiers, the review-gate seat walk).
    - OI-2115: the live event stream is cleared once the archive and receipt
      are done, named by this run's dispatch id so a per-run terminal never
      reaches the shared stream.

    Nothing here can raise into the dispatch: each callee is best-effort and
    the clear is wrapped in its own warning-only guard.
    """
    if status != "success":
        _maybe_record_provider_lane_cooldown(
            lane=provider,
            failure_class=failure_class,
            reason=failure_reason or (getattr(result, "error", None) or ""),
            state_dir=state_dir,
        )
    _maybe_record_provider_reachability(
        provider=provider,
        status=status,
        failure_class=failure_class,
        reason=failure_reason or (getattr(result, "error", None) or ""),
        state_dir=state_dir,
    )
    if event_store is not None:
        try:
            event_store.clear(args.terminal_id, dispatch_id=args.dispatch_id)
        except Exception as _clr_exc:
            logger.warning(
                "_emit_governance: event_store.clear failed for dispatch=%s (non-fatal): %s",
                getattr(args, "dispatch_id", "?"),
                _clr_exc,
            )


def _emit_governance(
    args: argparse.Namespace,
    provider: str,
    model_used: str,
    result: Any,
    start_time: datetime,
    end_time: datetime,
    status: str,
    *,
    event_store: "Optional[Any]" = None,
    permission_posture: "Optional[Dict[str, Any]]" = None,
) -> None:
    """Emit dispatch receipt + unified report after every spawn handler call.

    ``permission_posture`` (OI-864): optional dict from
    ``worker_permissions.classify_permission_posture()``, computed by the
    caller from the ACTUAL spawn flags/argv (e.g. the claude-benchmark path
    in ``_dispatch_claude_benchmark``). When provided, its fields are stamped
    onto the receipt alongside (not instead of) the existing
    ``permission_enforcement`` marker below — which stays derived exactly as
    before for every other caller/provider that does not pass this.

    When *event_store* is provided the function archives the live event stream
    (terminal → events/archive/{terminal}/{dispatch_id}.ndjson) BEFORE writing
    the receipt so the receipt can carry an ``events_path`` pointer to the
    archived file.  Callers that pass an event_store must NOT call
    event_store.clear() separately — clear() is called here after the archive
    so the sequence is always: archive → receipt (with pointer) → clear.

    Lanes that produce no event stream (tmux, claude subprocess) pass
    event_store=None (default); the receipt then carries ``events_path: null``.

    Transient OSError/RuntimeError (rename collision, brief lock) retries up to
    _EMIT_MAX_RETRIES times with exponential backoff.  After exhausting retries,
    raises to the caller — it is the caller's responsibility to decide whether to
    kill the worker.  ValueError (invalid provider) is not transient and re-raises
    immediately without retry.
    """
    from governance_emit import emit_dispatch_receipt, emit_unified_report
    from receipt_token_fields import receipt_token_fields

    state_dir = _resolve_state_dir()
    data_dir = _resolve_data_dir()
    duration = (end_time - start_time).total_seconds()
    token_usage = _extract_token_usage(result, provider)

    # Deterministic report path — emitted below by emit_unified_report. Computed
    # up front so the receipt can carry the linkage even though the report write
    # happens afterward (the path string is stable regardless of write order).
    report_path = data_dir / "unified_reports" / f"{args.dispatch_id}.md"

    # Archive the event stream NOW so the receipt pointer is stable.  The live
    # file is archived here; clear() follows below after the receipt is written.
    # This is the single authoritative archive call when event_store is wired in
    # — callers must not call clear() themselves when they pass event_store here.
    events_path: Optional[str] = None
    if event_store is not None:
        try:
            archived = event_store.archive(args.terminal_id, args.dispatch_id)
            if archived is not None:
                events_path = str(archived)
        except Exception as _arch_exc:
            logger.warning(
                "_emit_governance: event archive failed for dispatch=%s (non-fatal): %s",
                args.dispatch_id, _arch_exc,
            )

    # ADR-005: the cost lands BEFORE receipt/report writes. Raises on failure — fail-loud.
    cost_usd, cost_source, _run_ids = _book_dispatch_cost(
        args, provider, model_used, result, token_usage, (start_time, end_time), Path(state_dir),
    )

    # Provider-aware self-learning: stamp a dispatch_metadata row so EVERY governed
    # dispatch (incl. non-Claude) feeds the intelligence layer tagged by provider+model.
    # Best-effort — metadata logging is non-fatal to the dispatch.
    _record_provider_metadata(args, provider, status, report_path, state_dir, model_used=model_used)

    # Input-side audit closure (final_prompt_integrity). Only baked in when
    # _enrich_instruction computed it, so receipts for lanes/callers that never
    # enrich (e.g. the claude subprocess-delegate path) stay byte-identical.
    # vars(args).get(...) (not getattr with a default) so a MagicMock args in
    # tests that never set this attribute yields a real None, not an
    # auto-vivified Mock child.
    _integrity = vars(args).get("_final_prompt_integrity")

    # Deterministic role-applied verdict (dispatch-20260801-w10). Same guard as
    # _integrity: only stamped when _enrich_instruction computed it; a MagicMock
    # args that never set the attribute yields a real None via vars().get().
    _role_app = vars(args).get("_role_application")

    # OI-983: when the raw args.role differs from the resolved _role, re-verify
    # with the RESOLVED role so role_applied is checked against the SAME value
    # that is stamped as "role" on this receipt. The raw verification above (by
    # _enrich_instruction) was against args.role — if that was the sentinel ""
    # or None but dispatch_metadata resolved to "quality-engineer", the raw
    # verdict and the receipt role would disagree. FAIL-OPEN — a re-verification
    # error must never break receipt emission; fall back to the raw verdict.
    _enriched_instruction = vars(args).get("_enriched_instruction")

    # receipt-quality PR-1 + W7 fix: resolve dispatch identity (role) just
    # before the emit; fail-open, see _resolve_receipt_role.
    _role = _resolve_receipt_role(args, state_dir)

    # OI-983 + RS-3: re-verify role_applied AND skill_applied with the resolved
    # _role when it differs from the raw one, so both fields were checked
    # against the SAME role value stamped as "role". FAIL-OPEN.
    _role_app, _skill_app = _application_verdicts(args, _enriched_instruction, _role, _role_app)

    # Delivery-state (dispatch 20260816-p10b-provider-observability): derive
    # the four-way delivery/reporting state from status + spawn returncode so
    # the receipt distinguishes "never delivered" from "delivered but nothing
    # reported" without consulting the door log.
    _delivery_state = _derive_delivery_state(status, result)

    _fail_reason, _fail_class = _emit_receipt_with_retry(
        emit_dispatch_receipt, receipt_token_fields, args, provider, model_used, result, status,
        duration, token_usage, cost_usd, cost_source, _run_ids, state_dir, report_path, events_path,
        permission_posture, _integrity, _role, _role_app, _skill_app, _delivery_state,
    )
    _finish_governance(
        emit_unified_report, args, provider, model_used, result, status, duration, token_usage,
        cost_usd, cost_source, state_dir, data_dir, report_path, event_store, _fail_reason, _fail_class,
    )


def _emit_receipt_with_retry(
    emit_dispatch_receipt, receipt_token_fields, args, provider, model_used, result, status,
    duration, token_usage, cost_usd, cost_source, _run_ids, state_dir, report_path, events_path,
    permission_posture, _integrity, _role, _role_app, _skill_app, _delivery_state,
) -> tuple:
    """The receipt step of ``_emit_governance``: classify, emit, retry; returns (failure_reason, failure_class)."""
    for attempt in range(_EMIT_MAX_RETRIES):
        try:
            # OI-866: classify failure so the receipt carries a distinguishable
            # failure_reason + failure_class. classify_failure_safe (dispatch
            # 20260816-p9p10-failure-reason-root) never raises and never
            # returns an empty failure_reason for a non-success status — a
            # classify_failure regression can no longer land a receipt with
            # the field silently unset.
            _fail_reason, _fail_class = _classify_emit_failure(args, provider, status, result, duration)

            receipt_path = emit_dispatch_receipt(
                dispatch_id=args.dispatch_id,
                terminal_id=args.terminal_id,
                provider=provider,
                model=model_used, reasoning_effort=recorded_effort(result),
                pr_id=getattr(args, "pr_id", None),
                status=status,
                completion_pct=100 if status == "success" else 0,
                risk=0.0,
                findings=[],
                duration_seconds=duration,
                token_usage=token_usage,
                cost_usd=cost_usd, cost_source=cost_source, cost_ledger_run_ids=_run_ids,
                # No ledger record is at hand here (``_book_dispatch_cost`` returns only the cost triple):
                # the normalized tokens come from the lane's own usage.
                **receipt_token_fields(provider=provider, role=vars(args).get("role"), token_usage=token_usage, session_id=getattr(result, "session_id", None), ledger_record=None),
                state_dir=state_dir,
                report_path=str(report_path),
                events_path=events_path,
                **_permission_receipt_fields(permission_posture),
                mandate_id=getattr(args, "mandate_id", None),
                **_integrity_receipt_fields(_integrity),
                # ADR-035 §3.1.1: multi-provider sub-path — this call runs
                # BEFORE emit_unified_report below, so report_path is a
                # precomputed string with no file behind it yet. Stamp
                # method="pending-report" explicitly, never a silent blank —
                # this sub-path is never backfilled (append-only, no second
                # write for this dispatch_id).
                verification={"method": "pending-report", "tests_run": None, "tests_passed": None, "tests_failed": None,
                              "command": None, "pr_ref": None, "push_verified": None, "spec_deviation": None},
                role=_role,
                receipt_kind="dispatch",
                **_role_receipt_fields(_role_app),
                **skill_receipt_fields(_skill_app),
                # receipt-quality PR-B1: threaded through so the claude-lane
                # benchmark exemption path (the only route that reaches this
                # provider="claude" case) can backfill token_usage from the
                # local transcript. No-op for every other provider.
                # OI-819 (codex PR-B1 review, Finding 2): prefer the
                # authoritative init-event session_id off the spawn result
                # (dispatch_envelope.py already does this for its own
                # emit_dispatch_receipt call) — args.session_id/VNX_SESSION_ID
                # can silently no-op or harvest an unrelated transcript.
                # getattr() stays None-safe for result objects with no
                # session_id concept (non-claude providers; _ClaudeResult).
                session_id=(
                    getattr(result, "session_id", None)
                    or getattr(args, "session_id", None)
                ),
                deadline_seconds=getattr(args, "deadline_seconds", None),
                failure_reason=_fail_reason,
                failure_class=_fail_class,
                delivery_state=_delivery_state,
            )
            print(f"Receipt: {receipt_path}", file=sys.stderr)
            break
        except ValueError as exc:
            logger.error(
                "_emit_governance: receipt failed dispatch=%s (invalid provider): %s",
                args.dispatch_id, exc,
            )
            raise
        except RuntimeError as exc:
            if attempt < _EMIT_MAX_RETRIES - 1:
                logger.warning(
                    "_emit_governance: transient receipt write failure (attempt %d/%d): %s — retrying",
                    attempt + 1, _EMIT_MAX_RETRIES, exc,
                )
                time.sleep(_EMIT_RETRY_DELAY * (attempt + 1))
                continue
            logger.error(
                "_emit_governance: persistent receipt write failure after %d retries: %s — receipt may be lost",
                _EMIT_MAX_RETRIES, exc,
            )
            raise
    return _fail_reason, _fail_class


def _finish_governance(
    emit_unified_report, args, provider, model_used, result, status, duration, token_usage,
    cost_usd, cost_source, state_dir, data_dir, report_path, event_store, _fail_reason, _fail_class,
) -> None:
    """The steps of ``_emit_governance`` after the receipt: outcome records, then the unified report."""
    # OI-1263 + OI-1454 + OI-2115: cooldown, reachability and the live-stream
    # clear, all fail-open; see _record_dispatch_outcome.
    _record_dispatch_outcome(
        provider=provider,
        status=status,
        failure_class=_fail_class,
        failure_reason=_fail_reason,
        result=result,
        state_dir=state_dir,
        event_store=event_store,
        args=args,
    )

    frontmatter = _build_frontmatter(
        args, provider, model_used, result, duration, token_usage, cost_usd, cost_source,
    )

    def _write_report(report_frontmatter: Dict[str, Any]) -> Path:
        return emit_unified_report(
            dispatch_id=args.dispatch_id,
            terminal_id=args.terminal_id,
            provider=provider,
            model=model_used,
            instruction=args.instruction,
            response_text=_extract_response_text(result),
            # The generic wrapper reports the response text, it never extracts
            # structured findings — None marks "not captured", not a false "zero".
            findings=None,
            duration_seconds=duration,
            data_dir=data_dir,
            frontmatter=report_frontmatter,
            # OI-1710: thread the spawn-layer diagnosis into the report so an
            # empty response never falls back to "(no response captured)" when
            # the spawn layer already knows why it produced nothing (proxy
            # unreachable, harness refused to start). Shared across every lane.
            spawn_error=getattr(result, "error", None),
            # OI-903: on failure/timeout, preserve a killed worker's partial
            # report under a .partial.md sidecar instead of leaving an invalid
            # file blocking the canonical (structured) failure report.
            preserve_partial=status != "success",
        )

    _emit_marked_report(_write_report, frontmatter, report_path)
    # Both steps raise on failure, so this line means receipt and report are written.
    args._receipt_and_report_written = True


def _classify_emit_failure(
    args: argparse.Namespace, provider: str, status: str, result: Any, duration: float,
) -> tuple:
    """(failure_reason, failure_class) for the receipt; both None on success, never empty otherwise."""
    _fail_reason: Optional[str] = None
    _fail_class: Optional[str] = None
    if status != "success":
        try:
            from failure_classification import classify_failure_safe  # noqa: PLC0415
            _classification = classify_failure_safe(
                status=status,
                error=getattr(result, "error", None),
                completion_text=getattr(result, "completion_text", None),
                timed_out=getattr(result, "timed_out", False),
                provider=provider,
                duration_seconds=duration,
                returncode=getattr(result, "returncode", None),
                dispatch_id=getattr(args, "dispatch_id", "?"),
            )
            _fail_reason = _classification.get("failure_reason")
            _fail_class = _classification.get("failure_class")
        except Exception as _classify_exc:  # noqa: BLE001 — the failure_classification
            # module itself failing to import is the one thing
            # classify_failure_safe cannot guard against from inside
            # itself; keep the same never-empty guarantee here.
            logger.debug(
                "_emit_governance: failure_classification unavailable dispatch=%s (non-fatal)",
                getattr(args, "dispatch_id", "?"),
                exc_info=True,
            )
            _fail_class = "unknown"
            _fail_reason = (
                f"failure_classification unavailable: {_classify_exc!r} "
                f"(dispatch={getattr(args, 'dispatch_id', '?')})"
            )
    return _fail_reason, _fail_class


def _permission_receipt_fields(permission_posture: "Optional[Dict[str, Any]]") -> Dict[str, Any]:
    """The permission marker and the OI-864 posture fields of the dispatch receipt."""
    return dict(
        permission_enforcement=(
            "enforced" if worker_permission_enforcement_enabled() else None
        ),
        permission_posture=(
            (permission_posture or {}).get("permission_posture")
        ),
        permission_profile=(
            (permission_posture or {}).get("permission_profile")
        ),
        permission_allow_pattern_count=(
            (permission_posture or {}).get("permission_allow_pattern_count")
        ),
    )


def _integrity_receipt_fields(_integrity: Any) -> Dict[str, Any]:
    """The final-prompt integrity fields of the dispatch receipt; all None when it was never computed."""
    return dict(
        final_prompt_path=getattr(_integrity, "final_prompt_path", None) if _integrity is not None else None,
        final_prompt_sha256=getattr(_integrity, "final_prompt_sha256", None) if _integrity is not None else None,
        injection_reconstructs=(
            getattr(_integrity, "injection_reconstructs", None) if _integrity is not None else None
        ),
    )


def _role_receipt_fields(_role_app: Any) -> Dict[str, Any]:
    """The role-applied verdict fields of the dispatch receipt; all None when there is no verdict."""
    return dict(
        role_applied=(
            getattr(_role_app, "role_applied", None) if _role_app is not None else None
        ),
        role_tier=(
            getattr(_role_app, "tier", None) if _role_app is not None else None
        ),
        role_not_applied_reason=(
            getattr(_role_app, "reason", None) if _role_app is not None else None
        ),
        role_source_path=(
            getattr(_role_app, "source_path", None) if _role_app is not None else None
        ),
    )


def _emit_marked_report(write_report: Any, frontmatter: Dict[str, Any], report_path: Path) -> None:
    """The report step of ``_emit_governance``: write the report, put the deadline mark on it, retry.

    *write_report* writes the unified report with the frontmatter it is given
    and returns the path it wrote; *report_path* is the canonical path the step
    starts from. A RuntimeError from either the write or the mark retries up to
    _EMIT_MAX_RETRIES times with backoff. A mark that still fails on the last
    attempt sets the worker's report aside (``_set_unmarkable_report_aside``);
    any other persistent failure raises to the caller. An exception that is
    not a RuntimeError is not retried.
    """
    def _write_lane_report(aside_name: Optional[str]) -> Path:
        set_aside = {"worker_report_set_aside": aside_name} if aside_name else {}
        return write_report({**frontmatter, **set_aside})

    for attempt in range(_EMIT_MAX_RETRIES):
        try:
            report_path = write_report(frontmatter)
            # OI-2069: emit_unified_report keeps a contract-valid report the
            # worker already wrote, so the deadline pair in `frontmatter` never
            # reached it. The mark goes onto the report on disk here, inside the
            # retry loop: a mark that cannot be written is a failed report write.
            _mark_deadline_on_report(report_path, frontmatter)
            print(f"Report: {report_path}", file=sys.stderr)
            break
        except RuntimeError as exc:
            if attempt < _EMIT_MAX_RETRIES - 1:
                logger.warning(
                    "_emit_governance: transient report write failure (attempt %d/%d): %s — retrying",
                    attempt + 1, _EMIT_MAX_RETRIES, exc,
                )
                time.sleep(_EMIT_RETRY_DELAY * (attempt + 1))
                continue
            if isinstance(exc, DeadlineMarkError):
                # OI-2069 round 2: a cut run never ends with an unmarked worker
                # report on disk. The worker's report is set aside under a name
                # no reader takes and the lane's own report takes its place; when
                # even that fails the canonical path stays empty and this raises.
                report_path = _set_unmarkable_report_aside(report_path, frontmatter, _write_lane_report, exc)
                print(f"Report: {report_path}", file=sys.stderr)
                break
            logger.error(
                "_emit_governance: persistent report write failure after %d retries: %s — report may be lost",
                _EMIT_MAX_RETRIES, exc,
            )
            raise


def _build_lane_key(base_sub: str, model_alias: "str | None") -> str:
    """Build a behavior_contracts lane key from sub-provider parts.

    e.g. ("deepseek", None) -> "litellm:deepseek:deepseek-v4-pro"
         ("moonshot", "kimi-k2-6") -> "litellm:moonshot:kimi-k2-6"
    """
    alias = model_alias or _SUB_PROVIDER_DEFAULT_ALIAS.get(base_sub, "default")
    return f"litellm:{base_sub}:{alias}"


def _litellm_parts(provider: str) -> tuple[str, "str | None"]:
    sub_provider = provider.split(":", 1)[1] if provider.startswith("litellm:") else ""
    sub_parts = sub_provider.split(":", 1)
    base_sub = sub_parts[0] if sub_parts else ""
    model_alias = sub_parts[1] if len(sub_parts) > 1 else None
    return base_sub, model_alias


def _constraint_model_for_provider(args: argparse.Namespace, provider: str) -> str:
    """Resolve the model label used by dispatch pre-flight checks."""
    if provider == "codex":
        # An unresolved model does not refuse here: the lane resolves again at spawn
        # and records the named codex_model_unresolved failure there, once. No
        # model-pinned constraint can match an absent model (OI-2062).
        from providers import provider_registry as _reg  # noqa: PLC0415

        try:
            return _resolve_codex_model()
        except _reg.CodexModelResolutionError:
            return ""
    if provider == "gemini":
        return args.model if (args.model and args.model != "sonnet") else _GEMINI_DEFAULT_MODEL
    if provider == "kimi":
        return _kimi_resolve_requested_key(getattr(args, "model", None))
    if provider == "deepseek-harness":
        from provider_spawns.deepseek_harness_spawn import resolve_harness_model  # noqa: PLC0415

        return resolve_harness_model(args.model if args.model != "sonnet" else None)
    if provider == "glm-harness":
        from provider_spawns.glm_harness_spawn import resolve_harness_model as _glm_rhm  # noqa: PLC0415

        return _glm_rhm(args.model if args.model != "sonnet" else None)
    if provider.startswith("litellm:") or provider == "litellm":
        base_sub, model_alias = _litellm_parts(provider)
        env_model = os.environ.get("VNX_LITELLM_MODEL", "")
        if env_model:
            return env_model
        if model_alias:
            return model_alias
        if getattr(args, "model", None) and args.model != "sonnet":
            return args.model
        if base_sub == "deepseek":
            return _resolve_deepseek_model()
        if base_sub == "moonshot":
            return _resolve_moonshot_model(None)
        if base_sub == "zai":
            return _resolve_zai_model(None)
        if base_sub and base_sub in _LITELLM_SUB_PROVIDER_DEFAULTS:
            return _LITELLM_SUB_PROVIDER_DEFAULTS[base_sub]
        if base_sub:
            return args.model
    return args.model


def _constraint_registry_check_enabled(args: argparse.Namespace, provider: str) -> bool:
    if provider == "deepseek-harness":
        # The harness lane governs its model via resolve_harness_model (default
        # deepseek-v4-pro) and the endpoint's authoritative model field — it is
        # not a litellm-registry-driven route. The forbid_route subscription
        # block is the real safety gate, not registry membership.
        return False
    if provider == "glm-harness":
        # GLM-harness governs its model via resolve_harness_model (default glm-5.2)
        # and routes via the local litellm proxy → OpenRouter; not registry-driven.
        return False
    if not (provider.startswith("litellm:") or provider == "litellm"):
        return True
    base_sub, model_alias = _litellm_parts(provider)
    if base_sub == "openrouter":
        # Arbitrary-model lane by design — not curated against the wave7 provider
        # registry (see _resolve_openrouter_model). OPENROUTER_API_KEY
        # (_SUB_PROVIDER_KEY_REQS) is the real pre-flight gate for this lane.
        return False
    if os.environ.get("VNX_LITELLM_MODEL", "") or model_alias:
        return True
    if getattr(args, "model", None) and args.model != "sonnet":
        return True
    return base_sub in {"deepseek", "moonshot", "zai"}


def _constraint_via_for_provider(provider: str, sub_provider: "str | None") -> "str | None":
    via_per_sub = {
        "deepseek": "litellm",
        "moonshot": "moonshot",
        "openrouter": "openrouter",
        "zai": "openrouter",
    }
    if provider.startswith("litellm:") or provider == "litellm":
        return via_per_sub.get(sub_provider or "", "litellm")
    if provider == "deepseek-harness":
        # Own-key KEY-AUTH harness lane. The deepseek-harness-subscription-blocked
        # constraint forbids via=claude_harness_subscription (the OAuth-subscription
        # redirect). This measured-safe lane runs the own DeepSeek key in key-auth
        # mode, so it routes via=claude_harness_keyed and clears pre-flight.
        return "claude_harness_keyed"
    if provider == "glm-harness":
        # GLM via the claude CLI pointed at the LOCAL :4141 litellm proxy that fronts
        # OpenRouter. A DISTINCT via (not plain "openrouter"): clears zai-via-openrouter-only
        # (via != direct) AND clears glm-via-harness-only (via not in [openrouter, litellm]),
        # while plain litellm:zai (via=openrouter) stays blocked. Must match the door's
        # dispatch_cli._via_for_provider for glm-harness.
        return "claude_harness_openrouter"
    if provider in ("claude", "codex", "gemini", "kimi"):
        return "cli"
    if provider == "local-gemma":
        return "local"
    return None


def _emit_refusal_receipt(
    args: argparse.Namespace,
    provider: str,
    model: str,
    failure_reason: str,
    *,
    delivery_state: str = _DELIVERY_STATE_DELIVERY_REFUSED,
    status: str = "blocked",
) -> None:
    """Record a pre-flight refusal (or delivery-boundary failure) to the ledger.

    Every provider-lane refusal and delivery-boundary failure must land in
    t0_receipts.ndjson — not just stdout — so the four delivery states are
    distinguishable by reading storage alone (dispatch
    20260816-p10b-provider-observability). Covers the fail-closed gates that
    never reach a spawn result: constraint violation, missing API key,
    model-resolution failure, claude-not-a-provider reject, and delegation
    reject (all delivery_refused), plus the main-level uncaught spawn exception
    (deliver_failed, status=failure).

    failure_class is derived via failure_classification.classify_failure_safe —
    the single receipt-facing failure taxonomy — never a third taxonomy.
    """
    from failure_classification import classify_failure_safe  # noqa: PLC0415

    state_dir = _resolve_state_dir()
    receipt_path = state_dir / "t0_receipts.ndjson"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    _classification = classify_failure_safe(
        status=status,
        error=failure_reason,
        provider=provider,
        dispatch_id=args.dispatch_id,
    )
    receipt = {
        "dispatch_id": args.dispatch_id,
        "terminal_id": args.terminal_id,
        "provider": provider,
        "model": model,
        "status": status,
        "delivery_state": delivery_state,
        "failure_class": _classification.get("failure_class") or "unknown",
        "completion_pct": 0,
        "risk": 0.0,
        "duration_seconds": 0.0,
        "token_usage": {"input": 0, "output": 0, "cache_hit": 0},
        "cost_usd": 0.0,
        "findings": [],
        "pr_id": getattr(args, "pr_id", None),
        "failure_reason": failure_reason,
        "timestamp": now_ts,
    }
    line = json.dumps(receipt, separators=(",", ":")) + "\n"
    with receipt_path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _refuse_switched_off(args: argparse.Namespace, provider: str, decision: Any) -> int:
    """The named refusal for a provider the operator switched off (provider-schakelaar B).

    The decision detail goes to stderr and into a ``delivery_refused`` receipt, whose
    failure_class ``classify_failure_safe`` derives as ``provider_switched_off`` from that
    detail: never auth/credit, so neither the lane cooldown nor the reachability record nor
    the door's known-rejected check counts it. Returns the switch's own exit code.
    """
    import provider_switch

    detail = decision.detail()
    print(f"provider_dispatch: REJECT [{decision.refusal_reason}]: {detail}", file=sys.stderr)
    try:
        _emit_refusal_receipt(args, provider, getattr(args, "model", None) or "unknown", detail)
    except Exception as _ref_exc:
        logger.error(
            "provider_dispatch: refusal receipt failed for a switched-off provider dispatch=%s: %s",
            args.dispatch_id, _ref_exc,
        )
    return provider_switch.EXIT_PROVIDER_SWITCHED_OFF


def _reject_claude_provider(args: argparse.Namespace) -> int:
    """PR-5: claude is not a provider-lane provider. The single-entry door owns all Claude
    routing. Silent headless auto-selection via provider_dispatch is removed — use
    DispatchSpec with allow_headless=true through the door instead."""
    print(
        "[provider_dispatch] REJECT: 'claude' is not a provider-lane provider. "
        "Claude dispatches route via the single-entry dispatch door. "
        "Use 'vnx dispatch <pending-id>' or "
        "'python3 scripts/lib/dispatch_cli.py --spec-file <path>'. "
        "For headless/api-billed runs set allow_headless=true in the DispatchSpec.",
        file=sys.stderr,
    )
    try:
        _emit_refusal_receipt(
            args, "claude", getattr(args, "model", None) or "claude",
            "claude is not a provider-lane provider (route via the single-entry dispatch door)",
        )
    except Exception as _ref_exc:
        logger.error(
            "provider_dispatch: refusal receipt failed for claude reject dispatch=%s: %s",
            args.dispatch_id, _ref_exc,
        )
    return _EX_USAGE


def _provider_switch_refusal(args: argparse.Namespace, provider: str) -> Optional[int]:
    """Exit code of the named refusal when the switch refuses ``provider``, else None.

    A litellm form that names no model maker the family map knows (bare ``litellm``,
    ``litellm:openrouter``, ``litellm:openrouter:<vendor>/<model>``, ``litellm:<alias>``) is
    decided at launch (layer 1) on the model ``_dispatch_litellm`` resolves; main turns a
    refusal raised there into the same named refusal.
    """
    import provider_switch

    if provider.startswith("litellm"):
        try:
            provider_switch.family_of(provider)
        except provider_switch.UnknownProviderError:
            return None
    decision = provider_switch.decide(provider, consumer="provider_dispatch")
    if decision.allowed:
        return None
    return _refuse_switched_off(args, provider, decision)


def _check_constraints(args: argparse.Namespace, provider: str):
    """Run provider_constraints.yaml pre-flight and raise on blocking violations."""
    from providers.constraint_enforcer import ConstraintViolationError, check_constraints  # noqa: PLC0415

    sub_provider = None
    if provider.startswith("litellm:"):
        sub_provider, _model_alias = _litellm_parts(provider)
    elif provider == "deepseek-harness":
        # sub_provider=deepseek lets the deepseek-harness-subscription-blocked
        # constraint match on forbidden_route.provider=deepseek; the keyed via
        # (set below) is what keeps this own-key lane clear of the block.
        sub_provider = "deepseek"
    elif provider == "glm-harness":
        # sub_provider=zai + via=openrouter (set above) clears zai-via-openrouter-only.
        sub_provider = "zai"
    model = _constraint_model_for_provider(args, provider)
    via = _constraint_via_for_provider(provider, sub_provider)
    violations = check_constraints(
        provider=provider,
        sub_provider=sub_provider,
        model=model,
        terminal_id=args.terminal_id,
        role=args.role,
        via=via,
        instruction_text=args.instruction,
        env=os.environ,
        check_registry=_constraint_registry_check_enabled(args, provider),
    )
    for violation in violations:
        if violation.severity == "blocking":
            raise ConstraintViolationError(violation)
        if violation.override_applied:
            logger.warning("[%s] warning overridden by env flag: %s", violation.code, violation.message)
        else:
            logger.warning("[%s] %s", violation.code, violation.message)
    return violations


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="VNX provider-agnostic dispatch entry (Wave 4.6)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--provider", required=True,
        help=(
            "Provider to use for dispatch. "
            "Accepted values: claude, codex, gemini, kimi, litellm:<model>. "
            "Example: --provider claude, --provider kimi, --provider litellm:deepseek-v4-pro, "
            "--provider litellm:openrouter (proxy-gated OpenAI-compat lane; optional "
            "arbitrary model via litellm:openrouter:<vendor>/<model>, requires OPENROUTER_API_KEY)"
        ),
    )
    # Forward all existing subprocess_dispatch.py flags verbatim.
    parser.add_argument("--terminal-id", required=True)
    parser.add_argument("--dispatch-id", required=True)
    parser.add_argument("--instruction", required=True)
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--role", default=None)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--no-auto-commit", action="store_true")
    parser.add_argument("--gate", default="")
    parser.add_argument("--dispatch-paths", default="")
    parser.add_argument("--pr-id", default=None)
    parser.add_argument("--work-ref", default=None)
    parser.add_argument(
        "--auto-route", action="store_true",
        help="Use smart_router to auto-select provider+model (opt-in, default off).",
    )
    parser.add_argument(
        "--tags", action="append", default=[],
        help="Routing tags forwarded to smart_router.decide() (e.g. cost-tier-zero, privacy-required).",
    )
    parser.add_argument(
        "--no-repo-map", action="store_true", dest="no_repo_map",
        help="Skip repo map injection (mirrors --no-repo-map in subprocess_dispatch).",
    )
    parser.add_argument(
        "--approval-id", default=None,
        help="Per-dispatch operator approval token (required when VNX_SIGNED_DELEGATION is off).",
    )
    parser.add_argument(
        "--mandate-id", default=None,
        help="Signed delegation mandate ID (used when VNX_SIGNED_DELEGATION=1).",
    )
    parser.add_argument(
        "--session-id", default=None,
        help="Session identifier for mandate scope matching.",
    )
    parser.add_argument(
        "--task-class", default="",
        help="Task class for mandate scope matching (mirrors --task-class in subprocess_dispatch).",
    )
    parser.add_argument(
        "--deadline-seconds", type=int, default=900,
        help="Total deadline in seconds for the dispatch (default 900, matches spawn_claude default).",
    )
    parser.add_argument(
        "--base-ref", default=None, dest="base_ref",
        help=(
            "Base ref for the isolated dispatch worktree (mirrors the tmux lane's "
            "--base-ref and the dispatch spec's plan.base_ref). Threads the spec value "
            "into create_dispatch_worktree so a fix-forward or PR-base dispatch is "
            "isolated on the correct merge-base. Unset -> origin/main (or "
            "VNX_BENCH_WORKTREE_BASE_REF for the benchmark harness)."
        ),
    )
    _add_skill_argument(parser)
    return parser


def _skill_slug_arg(raw: str) -> str:
    """argparse ``type=`` for ``--skill``: strip, then refuse a non-slug.

    A standalone provider dispatch never runs ``DispatchSpec.validate()``, so
    this is the CLI's own guard: argparse exits 2 before any lane work starts
    instead of carrying an absolute path into the prompt seam. The resolver
    (``skill_prefix.resolve_skill_dir``) validates again for callers that do
    not come through this parser.
    """
    slug = (raw or "").strip()
    error = _validate_skill_slug(slug)
    if error is not None:
        raise argparse.ArgumentTypeError(f"invalid skill slug {raw!r} ({error})")
    return slug


def _add_skill_argument(parser: argparse.ArgumentParser) -> None:
    """RS-2: ``--skill`` carries the spec-bound skill into the prompt seam (kept out
    of _build_parser's body so the parser stays inside the function-size ratchet)."""
    parser.add_argument(
        "--skill", default=None, type=_skill_slug_arg,
        help="Skill slug bound by the dispatch spec (RS-2). Reaches the prompt seam as "
             "dispatch_metadata['skill']; a value that is not a slug is refused here, "
             "and an unknown slug is refused at the door.",
    )


def _worker_role_env(
    role: Optional[str],
    dispatch_paths: "list[str] | None" = None,
    *,
    dispatch_id: Optional[str] = None,
    project_id: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """Build the env overlay for a provider-lane worker: role + VNX_DATA_DIR + path scope,
    plus the provider-switch stamps.

    Role half — mirrors ``TmuxInteractiveDispatch._spawn_session`` (the
    claude/tmux lane): a genuinely-set role in the dispatch spec is exported as
    ``VNX_WORKER_ROLE`` so the worker-scope PreToolUse enforcement hook
    (``scripts/hooks/pretooluse_worker_scope_enforce.py``) resolves the role's
    permission profile instead of the restrictive code-worker fallback (OI-1209).
    A missing role stays missing — nothing is exported and the fallback stands,
    which is the existing, desired behavior. ``normalize_role`` strips the empty
    sentinel and ``identity_unresolved`` so neither leaks into the worker env as
    a fabricated role.

    Path-scope half (OI-1886): *dispatch_paths* (raw entries, ``"path"`` or
    ``"path:access"`` — the same wire form the ``--dispatch-paths`` CLI flag and
    ``dispatch_spec.dispatch_paths_raw`` produce) is exported as
    ``VNX_DISPATCH_PATHS`` via the single JSON-encoding
    ``worker_permissions.dispatch_paths_env_value``, so the hook narrows this
    dispatch's write scope to its declared paths. A dispatch that declared none
    leaves the var unset, same no-narrowing default as before this change.

    Data-dir half (OI-1635): every provider-lane spawn (kimi/codex/deepseek-
    harness/glm-harness/gemini/litellm) tells its worker, in the dispatch
    instructions themselves, to write its completion report to literal
    ``$VNX_DATA_DIR/unified_reports/<id>.md`` — but nothing used to actually SET
    that env var in the worker's own process, so the worker was left to
    independently resolve "VNX_DATA_DIR" however it saw fit. Measured
    2026-09-05: a worker resolving via ``project_root.resolve_data_dir()`` (the
    CLAUDE.md-documented helper) lands on the repo-local ``<project_root>/.vnx-data``
    by default, while this module's own ``_resolve_data_dir()``/``_resolve_state_dir()``
    (used by ``_emit_governance``/the envelope to write the receipt+report) resolve
    the CENTRAL ``~/.vnx-data/<project_id>`` store — two different answers for the
    same literal name, from the SAME process family. The worker's real report then
    lands in a store the governance layer never looks at, and the central ledger
    gets only the generic completion-text wrapper.

    Fix: stamp the ALREADY-RESOLVED central ``data_dir``/``state_dir`` (computed
    here, in the dispatcher process, BEFORE the worker's own worktree-scoped CWD
    ever enters the picture) directly into the worker's subprocess env, exactly
    mirroring the tmux lane's completion-command ``env_prefix`` (see
    ``tmux_interactive_dispatch.py``'s ``VNX_STATE_DIR=... VNX_DATA_DIR=...
    VNX_DATA_DIR_EXPLICIT=1``). Because the value is an absolute path baked in as
    an env var — not re-derived by the worker from its own CWD — it survives
    unchanged whether the worker resolves it via a bare ``$VNX_DATA_DIR`` shell
    reference, via ``project_root.resolve_data_dir()``, or via
    ``vnx_paths.resolve_paths()``: both of those helpers treat
    ``VNX_DATA_DIR_EXPLICIT=1`` + ``VNX_DATA_DIR`` as their HIGHEST-precedence
    override, ahead of any CWD/git-toplevel resolution. A worktree can therefore
    never re-introduce this drift, because the worker is never asked to resolve
    the path itself in the first place.

    Best-effort: a data-dir resolution failure here must never break the spawn
    (the existing role-only behavior is the fallback) — logged, not raised.

    Switch half (provider-schakelaar B): ``provider_switch.worker_env_stamps`` adds
    ``VNX_PROJECT_ID`` (``project_id``, else this process's project) and
    ``VNX_WORKER_DISPATCH_ID`` (``dispatch_id``). The launch function decides the switch for
    the project in the env it starts the worker with, so the door, the launch function and
    any decision inside the worker are for one project; the dispatch marker makes the
    ``vnx providers`` write verbs refuse inside the worker.
    """
    import provider_switch

    env: Dict[str, str] = provider_switch.worker_env_stamps(dispatch_id, project_id=project_id)
    resolved_role = normalize_role(role)
    if resolved_role:
        env["VNX_WORKER_ROLE"] = resolved_role

    try:
        from worker_permissions import dispatch_paths_env_value
        _dp_env = dispatch_paths_env_value(dispatch_paths)
        if _dp_env is not None:
            env["VNX_DISPATCH_PATHS"] = _dp_env
    except Exception as exc:  # noqa: BLE001 — env overlay must never break a spawn
        logger.warning(
            "_worker_role_env: dispatch_paths_env_value failed (VNX_DISPATCH_PATHS "
            "left unset, worker gets no dispatch-level narrowing): %s",
            exc,
        )

    try:
        env["VNX_DATA_DIR"] = str(_resolve_data_dir())
        env["VNX_STATE_DIR"] = str(_resolve_state_dir())
        env["VNX_DATA_DIR_EXPLICIT"] = "1"
    except Exception as exc:  # noqa: BLE001 — env overlay must never break a spawn
        logger.warning(
            "_worker_role_env: VNX_DATA_DIR resolution failed (worker env left "
            "unset, worker will independently resolve — OI-1635 risk): %s",
            exc,
        )

    if dispatch_id:  # SV-4: the dispatch TMPDIR, made before the spawn; a set key that cannot be honoured raises
        import worktree_location
        env.update(worktree_location.dispatch_tmp_env(dispatch_id, env.get(provider_switch.PROJECT_ENV)))
        if env.get("TMPDIR"):  # SV-7: pytest's tmp_path follows the dispatch TMPDIR, over an inherited value
            from envelope_adapters_claude import PYTEST_TEMPROOT_ENV
            env[PYTEST_TEMPROOT_ENV] = env["TMPDIR"]
    return env or None


def _args_worker_env(args: argparse.Namespace) -> Optional[Dict[str, str]]:
    """``_worker_role_env`` for a CLI dispatch: its role, its dispatch paths and its dispatch id."""
    return _worker_role_env(
        getattr(args, "role", None),
        dispatch_paths=_resolve_dispatch_paths(getattr(args, "dispatch_paths", "") or ""),
        dispatch_id=args.dispatch_id,
    )


def _dispatch_claude_benchmark(args: argparse.Namespace) -> int:
    """Benchmark claude lane via `claude -p` in a materialized isolated cell.

    Vincent-authorized `claude -p` FOR THE BENCHMARK ONLY (the tmux subscription
    lane hits a warmup-miss/stall that is a known unsupported-for-batch tmux issue;
    headless `claude -p` avoids it). Mirrors the provider lanes: _prepare_provider_workdir
    (materialize + from-scratch + worktree lock) → spawn_claude (the CLI, not the SDK —
    `no-anthropic-sdk` intact) → governed report via _emit_governance. NOTE: post the
    2026-06-15 subscription-escape cutover this bills API credits, not the subscription.
    """
    from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS
    from provider_spawns.claude_spawn import spawn_claude

    event_store = None
    try:
        from event_store import EventStore
        event_store = EventStore()
    except Exception as _es_exc:
        logger.error(
            "_dispatch_claude_benchmark: EventStore init failed; cannot proceed without "
            "audit sink (ADR-005): %s", _es_exc,
        )
        return 1

    role = args.role or "backend-developer"
    instruction = _enrich_instruction(args)
    try:
        isolation_worktree, worker_cwd = _prepare_provider_workdir(args)
    except RuntimeError:
        if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
            raise
        logger.error("claude benchmark isolation failed for %s — aborting", args.dispatch_id)
        return 1

    try:
        total_deadline = float(os.environ.get("VNX_BENCH_CLAUDE_DEADLINE", str(args.deadline_seconds)))
    except (TypeError, ValueError):
        total_deadline = float(args.deadline_seconds)

    start_time = datetime.now(timezone.utc)
    try:
        # ADR-012: benchmark worker permission mode follows the feature flag.
        # Default OFF keeps the historical skip-permissions posture; ON opts into
        # role-scoped --allowedTools/--permission-mode via subprocess_adapter.
        skip_permissions = not (
            worker_permission_enforcement_enabled() or worker_scoped_enabled()
        )
        # OI-864: classify the REAL posture from the actual argv
        # SubprocessAdapter.deliver() will build for this spawn (same
        # requires_mcp/role inputs), instead of a third independent read of
        # VNX_ENFORCE_WORKER_PERMISSIONS/VNX_WORKER_SCOPED (which can diverge
        # from `skip_permissions` above — e.g. VNX_WORKER_SCOPED=1 alone).
        # Best-effort: a classification failure must never break the benchmark.
        _permission_posture: "Optional[dict]" = None
        try:
            from subprocess_adapter import _build_worker_scope_args  # noqa: PLC0415
            _scope_argv = _build_worker_scope_args(
                role, requires_mcp=getattr(args, "requires_mcp", False)
            )
            _permission_posture = classify_permission_posture(_scope_argv, role)
        except Exception as _posture_exc:  # noqa: BLE001
            logger.debug(
                "_dispatch_claude_benchmark: permission posture classification "
                "failed for dispatch=%s (non-fatal): %s",
                args.dispatch_id, _posture_exc,
            )
        result = spawn_claude(
            prompt=instruction,
            model=args.model,
            dispatch_id=args.dispatch_id,
            terminal_id=args.terminal_id,
            cwd=worker_cwd,
            role=role,
            skip_permissions=skip_permissions,
            event_writer=event_store.append if event_store is not None else None,
            total_deadline=total_deadline,
            requires_mcp=getattr(args, "requires_mcp", False),
            scrub_env_keys=DEFAULT_SCRUB_KEY_PATTERNS,
        )
        end_time = datetime.now(timezone.utc)

        # OI-1090 teardown coupling: reap the worktree BEFORE _emit_governance
        # so the provider_teardown_worktree event is archived with THIS
        # dispatch (archive -> receipt -> clear) instead of straggling into
        # the live ring buffer after the clear.  None marks it reaped so the
        # finally path does not remove it twice.
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        isolation_worktree = None

        if result.error or result.timed_out:
            status = "timeout" if result.timed_out else "failure"
            _emit_governance(
                args, "claude", args.model, result, start_time, end_time, status,
                event_store=event_store, permission_posture=_permission_posture,
            )
            print(f"spawn_claude failed: {result.error or 'timeout'}", file=sys.stderr)
            return 1
        if result.returncode != 0:
            _emit_governance(
                args, "claude", args.model, result, start_time, end_time, "failure",
                event_store=event_store, permission_posture=_permission_posture,
            )
            return 1
        _emit_governance(
            args, "claude", args.model, result, start_time, end_time, "success",
            event_store=event_store, permission_posture=_permission_posture,
        )
        return 0
    finally:
        # Reap the worktree FIRST (its provider_teardown_worktree event lands
        # in the live buffer), then the safety net archives+clears — the ring
        # buffer ends empty even when an unexpected exception bypassed
        # _emit_governance.  Both calls are no-ops after a normal emit (the
        # worktree was already reaped above; the live file is truncated).
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        _event_store_safety_net(event_store, args)


def _dispatch_claude(args: argparse.Namespace) -> int:
    """Delegate to subprocess_dispatch.deliver_with_recovery (claude path).

    Produces byte-identical NDJSON + receipt as direct subprocess_dispatch
    invocation — the delegation preserves all argument semantics unchanged.

    OI-1090: always creates an isolated worktree so the worker never runs in
    the main checkout, even when called outside the dispatch door.
    """
    # Benchmark mode (VNX_BENCH_SEED_MATERIALIZE=1): route claude through the
    # materialized-cell `claude -p` path so the benchmark scores it like the provider
    # lanes (the legacy delegate below does NOT materialize the seed/cell).
    if os.environ.get("VNX_BENCH_SEED_MATERIALIZE") == "1":
        return _dispatch_claude_benchmark(args)

    import subprocess_dispatch as sd
    from subprocess_dispatch_internals.git_helpers import _set_active_worktree  # noqa: PLC0415

    # OI-1090: always create an isolated worktree before delegating to
    # deliver_with_recovery, which resolves its CWD via _get_active_worktree().
    isolation_worktree = None
    try:
        isolation_worktree, _ = _prepare_provider_workdir(args)
        _set_active_worktree(isolation_worktree)
    except RuntimeError:
        logger.error(
            "claude dispatch isolation failed for %s — aborting", args.dispatch_id,
        )
        return 1

    try:
        # OI-1107: fall back to Role: header in instruction, then to documented default.
        role = args.role
        if role is None:
            role = sd._extract_role_from_instruction(args.instruction) or sd._ROLE_FALLBACK

        dispatch_paths: list[str] | None = None
        if args.dispatch_paths.strip():
            dispatch_paths = [p.strip() for p in args.dispatch_paths.split(",") if p.strip()]

        start_time = datetime.now(timezone.utc)
        ok = sd.deliver_with_recovery(
            terminal_id=args.terminal_id,
            instruction=args.instruction,
            model=args.model,
            dispatch_id=args.dispatch_id,
            role=role,
            max_retries=args.max_retries,
            auto_commit=not args.no_auto_commit,
            gate=args.gate,
            dispatch_paths=dispatch_paths,
            pr_id=args.pr_id,
            total_deadline=float(args.deadline_seconds),
            # OI-2372: --provider claude is a claude handler too; a spec-bound skill
            # parsed by --skill must reach the prompt seam here, not be dropped.
            skill=getattr(args, "skill", None),
        )
        end_time = datetime.now(timezone.utc)

        # Read token_usage and completion_text from delivery side-channels (populated by spawn_claude).
        # recovery._resolve_token_usage_and_cost uses .get() to leave the entry
        # available for this governance-receipt path; we .pop() here to clean up.
        _claude_token_usage = None
        _claude_completion_text = ""
        _claude_cost_records: list = []  # the ledger lines recovery wrote, one per attempt (ADR-043)
        try:
            from subprocess_dispatch_internals.delivery import (
                _dispatch_completion_text as _ct_cache,
                _dispatch_cost_records as _cr_cache,
                _dispatch_token_usage as _tu_cache,
            )
            _claude_token_usage = _tu_cache.pop(args.dispatch_id, None)
            _claude_completion_text = _ct_cache.pop(args.dispatch_id, "")
            _claude_cost_records = _cr_cache.pop(args.dispatch_id, [])
        except Exception as _tu_exc:
            logger.debug("_dispatch_claude: side-channel read failed: %s", _tu_exc)

        class _ClaudeResult:
            completion_text = _claude_completion_text
            token_usage = _claude_token_usage
            cost_ledger_records = _claude_cost_records

        status = "success" if ok else "failure"
        _emit_governance(args, "claude", args.model, _ClaudeResult(), start_time, end_time, status)
        return 0 if ok else 1
    finally:
        _set_active_worktree(None)
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )


def _create_provider_worktree(dispatch_id: str, base_ref: Optional[str] = None) -> Path:
    """Create an isolated worktree for a provider dispatch.

    Always called (isolation default-on since OI-1090).  Returns the worktree
    Path on success, raises RuntimeError on failure — no shared-checkout
    fallback.

    *base_ref* (the dispatch spec's ``plan.base_ref``) is threaded straight into
    create_dispatch_worktree so the provider lane isolates on the same merge-base
    the tmux lane honors.  None lets create_dispatch_worktree apply its own
    precedence (VNX_BENCH_WORKTREE_BASE_REF, then origin/main).  An unresolvable
    explicit base_ref fails LOUD inside create_dispatch_worktree — there is no
    silent fallback to origin/main.

    Resolves the CONSUMER project root explicitly (dispatch_worktree_isolation.
    resolve_consumer_project_root) and threads it into create_dispatch_worktree
    — never lets the callee fall back to its own __file__ location, which in a
    central install resolves to the shared ~/.vnx-system checkout instead of
    the operator's project (the root cause of cross-consumer dispatch-worktree
    collisions; P0 provider-worktree-root-fix).
    """
    from dispatch_worktree_isolation import (  # noqa: PLC0415
        create_dispatch_worktree,
        resolve_consumer_project_root,
    )
    project_root = resolve_consumer_project_root()
    wt_path = create_dispatch_worktree(dispatch_id, project_root=project_root, base_ref=base_ref)
    logger.info("provider isolation: worktree created at %s (dispatch=%s)", wt_path, dispatch_id)
    return wt_path


def _prepare_provider_workdir(
    args: argparse.Namespace,
) -> tuple[Optional[Path], Optional[Path]]:
    """Create isolation and, for benchmark cells, materialize the seed at CWD.

    Always creates an isolated worktree (default-on since OI-1090).
    Raises RuntimeError on failure — no shared-checkout fallback.

    OI-1176: threads args.base_ref (the dispatch spec's plan.base_ref) into
    _create_provider_worktree.  Every provider lane goes through here, so a
    fix-forward dispatch isolated on origin/<branch> keeps that branch instead
    of silently falling back to origin/main.
    """
    base_ref = getattr(args, "base_ref", None)
    if not isinstance(base_ref, str):
        base_ref = None
    isolation_worktree = _create_provider_worktree(args.dispatch_id, base_ref=base_ref)

    # VNX_BENCH_REQUIRE_ISOLATION: the benchmark's fail-closed assertion that
    # isolation must be active.  Since isolation is now unconditional, this
    # check is a belt-and-suspenders guard — it only fires when _create_provider_worktree
    # returned without raising but somehow produced None (an invariant violation).
    if (
        os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1"
        and isolation_worktree is None
    ):
        raise RuntimeError(
            "benchmark provider isolation required but worktree creation returned None; "
            "refusing shared main checkout (invariant violation)"
        )

    worker_cwd = isolation_worktree
    if os.environ.get("VNX_BENCH_SEED_MATERIALIZE") == "1":
        from benchmark_worker_isolation import materialize_benchmark_seed  # noqa: PLC0415

        worker_cwd = materialize_benchmark_seed(
            isolation_worktree,
            _resolve_dispatch_paths(args.dispatch_paths),
        )

    if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
        print(f"VNX_PROVIDER_WORKDIR={isolation_worktree}", file=sys.stderr)
    return isolation_worktree, worker_cwd


def _remove_provider_worktree(
    dispatch_id: str, *, terminal_id: str = "", review_only: bool = False
) -> None:
    """Remove the isolated worktree for a provider dispatch.  Best-effort; idempotent.

    Resolves the same consumer project_root as _create_provider_worktree —
    otherwise the __file__ fallback would try to remove a worktree that was
    never created there (in a central install), silently leaking the real one.

    When *terminal_id* is provided, a ``provider_teardown_worktree`` event is
    emitted via EventStore (L3 provider-lane reap).

    *review_only* forwards to ``remove_dispatch_worktree`` so a review-gate
    dispatch (OI-1629b) resets its disposable PR reproduction instead of
    locking the worktree as dirty.
    """
    try:
        from dispatch_worktree_isolation import (  # noqa: PLC0415
            remove_dispatch_worktree,
            resolve_consumer_project_root,
        )
        outcome = remove_dispatch_worktree(
            dispatch_id,
            project_root=resolve_consumer_project_root(),
            terminal_id=terminal_id,
            review_only=review_only,
        )
        if outcome == "location_unresolved":
            logger.warning(
                "provider isolation: worktree location unresolved, tree kept (dispatch=%s)",
                dispatch_id,
            )
        else:
            logger.info("provider isolation: worktree removed (dispatch=%s)", dispatch_id)
    except Exception as exc:
        logger.warning(
            "provider isolation: remove_dispatch_worktree failed for %s: %s",
            dispatch_id, exc,
        )


def _finish_provider_worktree(
    dispatch_id: str,
    isolation_worktree: Optional[Path],
    *,
    terminal_id: str = "",
    review_only: bool = False,
) -> None:
    """Remove normal provider worktrees while preserving benchmark output."""
    if isolation_worktree is None:
        return
    if os.environ.get("VNX_BENCH_PRESERVE_WORKTREE") == "1":
        logger.info(
            "provider isolation: preserving benchmark worktree %s (dispatch=%s)",
            isolation_worktree,
            dispatch_id,
        )
        return
    _remove_provider_worktree(
        dispatch_id, terminal_id=terminal_id, review_only=review_only
    )


def _codex_event_store() -> "Any | None":
    """The EventStore audit sink for a codex dispatch, or None when it cannot start (ADR-005)."""
    try:
        from event_store import EventStore
        return EventStore()
    except Exception as _es_exc:
        logger.error(
            "_dispatch_codex: EventStore init failed; cannot proceed without audit sink (ADR-005): %s",
            _es_exc,
        )
        return None


def _codex_skill_inputs(args: argparse.Namespace, worker_cwd: Any) -> dict:
    """The role, state dir and project that ``spawn_codex`` needs to materialise the skill set (ADR-059 decision 13).

    A ``worker_cwd`` that is the project root is not isolated: the record says
    ``skipped`` + ``not_isolated`` and the spawner gets no state dir, so it writes nothing.
    """
    role, state_dir, project_id = getattr(args, "role", None), None, None
    try:
        from agent_skill_materialize import record_skipped  # noqa: PLC0415
        from dispatch_worktree_isolation import resolve_consumer_project_root  # noqa: PLC0415
        from project_scope import resolve_stamp_project_id  # noqa: PLC0415

        import agent_layout  # noqa: PLC0415

        state_dir = _resolve_state_dir()
        project_id = resolve_stamp_project_id(db_path=state_dir / "quality_intelligence.db")
        if (worker_cwd is not None and agent_layout.layout_mode() != "off"
                and Path(worker_cwd).resolve() == resolve_consumer_project_root()):
            record_skipped("not_isolated", role=role, provider="codex", worktree=worker_cwd,
                           dispatch_id=args.dispatch_id, state_dir=state_dir, project_id=project_id)
            state_dir = None
    except Exception as exc:  # vnx-silent-except: a missing input is reported by the materialiser as no_state_dir/no_project_id
        logger.warning("codex skill inputs for %s: %s", args.dispatch_id, type(exc).__name__)
    return {"role": role, "state_dir": state_dir, "project_id": project_id}


def _dispatch_codex(args: argparse.Namespace) -> int:
    """Route to spawn_codex for codex-provider dispatches (PR-4.6.3).

    Prompt is the raw instruction; file-content injection is caller's responsibility.
    Wires EventStore as event_writer so codex dispatches produce a NDJSON audit trail
    identical to the claude path (provider-agnostic audit completeness, ADR-005).
    """
    from provider_spawns.codex_spawn import spawn_codex

    event_store = _codex_event_store()
    if event_store is None:
        return 1

    model = _codex_model_or_record_failure(args)
    if model is None:
        _event_store_safety_net(event_store, args)
        return 1
    enriched_instruction = _enrich_instruction(args)
    # Isolation + (bench) seed materialization. Fail-loud by design, never a
    # silent shared-checkout fallback. VNX_BENCH_REQUIRE_ISOLATION=1 (benchmark):
    # propagate the RuntimeError so the run DNFs loud and the lane parses the
    # non-zero exit. Otherwise (PR-7 legacy path): clean abort, return 1.
    try:
        isolation_worktree, worker_cwd = _prepare_provider_workdir(args)
    except RuntimeError as _wt_exc:
        if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
            raise
        logger.error(
            "isolation required but worktree creation failed "
            "for %s: %s - aborting dispatch; no shared-checkout fallback",
            args.dispatch_id, _wt_exc,
        )
        _event_store_safety_net(event_store, args)
        return 1
    start_time = datetime.now(timezone.utc)
    try:
        result = spawn_codex(
            prompt=enriched_instruction,
            model=model,
            dispatch_id=args.dispatch_id,
            terminal_id=args.terminal_id,
            event_writer=event_store.append if event_store is not None else None,
            cwd=worker_cwd, **_codex_skill_inputs(args, worker_cwd),
            total_deadline=float(getattr(args, "deadline_seconds", 900)),
            extra_env=_args_worker_env(args),
        )
        end_time = datetime.now(timezone.utc)

        # OI-1090 teardown coupling: reap the worktree BEFORE _emit_governance
        # so the provider_teardown_worktree event is archived with THIS
        # dispatch (archive -> receipt -> clear) instead of straggling into
        # the live ring buffer after the clear.  None marks it reaped so the
        # finally path does not remove it twice.
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        isolation_worktree = None

        if result.error:
            _emit_governance(args, "codex", model, result, start_time, end_time, "failure", event_store=event_store)
            print(f"spawn_codex failed: {result.error}", file=sys.stderr)
            return 1
        if result.timed_out:
            _emit_governance(args, "codex", model, result, start_time, end_time, "timeout", event_store=event_store)
            print("spawn_codex timed out", file=sys.stderr)
            return 1
        if result.returncode != 0:
            _emit_governance(args, "codex", model, result, start_time, end_time, "failure", event_store=event_store)
            return 1
        if result.event_writer_failures > 0:
            logger.error(
                "codex dispatch completed but %d event_writer failures occurred — audit gap",
                result.event_writer_failures,
            )
            _emit_governance(args, "codex", model, result, start_time, end_time, "success", event_store=event_store)
            return 2
        _emit_governance(args, "codex", model, result, start_time, end_time, "success", event_store=event_store)
        return 0
    finally:
        # Reap the worktree FIRST (its provider_teardown_worktree event lands
        # in the live buffer), then the safety net archives+clears — the ring
        # buffer ends empty even when an unexpected exception bypassed
        # _emit_governance.  Both calls are no-ops after a normal emit (the
        # worktree was already reaped above; the live file is truncated).
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        _event_store_safety_net(event_store, args)


def _dispatch_codex_via_envelope(args: argparse.Namespace) -> int:
    """Route codex dispatch through the unified envelope (VNX_UNIFIED_ENVELOPE=1, codex lane).

    Fail-closed: EnvelopeGovernError → exit code 1. Legacy path is untouched
    when the flag is unset (see caller in main()).
    """
    from dispatch_envelope import EnvelopeGovernError, EnvelopeSpec, run_envelope  # noqa: PLC0415

    model = _codex_model_or_record_failure(args)
    if model is None:
        return 1
    state_dir = _resolve_state_dir()
    data_dir = _resolve_data_dir()

    spec = EnvelopeSpec(
        dispatch_id=args.dispatch_id,
        terminal_id=args.terminal_id,
        provider="codex",
        model=model,
        instruction=args.instruction,
        role=getattr(args, "role", None),
        pr_id=getattr(args, "pr_id", None),
        work_ref=getattr(args, "work_ref", None),
        skill=getattr(args, "skill", None),
        state_dir=state_dir,
        data_dir=data_dir,
    )

    try:
        result = run_envelope(spec, lane="codex")
        return result.returncode
    except EnvelopeGovernError as exc:
        logger.error(
            "envelope: GOVERN fail-closed dispatch=%s: %s",
            args.dispatch_id,
            exc,
        )
        return 1


def _dispatch_claude_via_envelope(args: argparse.Namespace) -> int:
    """Route claude dispatch through the unified envelope (VNX_UNIFIED_ENVELOPE=1, claude-subprocess lane).

    Fail-closed: EnvelopeGovernError → exit code 1. Legacy path (_dispatch_claude)
    is untouched when the flag is unset.

    Dual-receipt safety: deliver_with_recovery (called from the legacy path) already
    writes its own receipt internally as a safety net. The envelope GOVERN receipt
    write checks for an existing receipt via _receipt_exists_for_dispatch and skips
    if found (idempotent dedup). No double-emit.
    """
    from dispatch_envelope import EnvelopeGovernError, EnvelopeSpec, run_envelope  # noqa: PLC0415

    state_dir = _resolve_state_dir()
    data_dir = _resolve_data_dir()

    spec = EnvelopeSpec(
        dispatch_id=args.dispatch_id,
        terminal_id=args.terminal_id,
        provider="claude",
        model=args.model,
        instruction=args.instruction,
        role=getattr(args, "role", None),
        pr_id=getattr(args, "pr_id", None),
        work_ref=getattr(args, "work_ref", None),
        skill=getattr(args, "skill", None),
        state_dir=state_dir,
        data_dir=data_dir,
    )

    try:
        result = run_envelope(spec, lane="claude-subprocess")
        return result.returncode
    except EnvelopeGovernError as exc:
        logger.error(
            "envelope: GOVERN fail-closed dispatch=%s: %s",
            args.dispatch_id,
            exc,
        )
        return 1


def _resolve_codex_model(*, override_only: bool = False) -> Optional[str]:
    """The codex model for this lane: ``VNX_CODEX_MODEL``, else ``openai.default_model`` (OI-2062).

    override_only returns None when no override is set; it does not read defaults.
    One resolver for every codex launch path (provider_registry.resolve_codex_model).
    Raises CodexModelResolutionError when the registry gives no model: there is no
    hard-coded fallback, a name written into code is what codex refused on 14-10.
    """
    from providers import provider_registry as _reg

    return _reg.resolve_codex_model(env_names=("VNX_CODEX_MODEL",), override_only=override_only)


def _codex_model_or_record_failure(args: argparse.Namespace) -> "str | None":
    """Resolve the codex model; an unresolved model ends as a recorded failure.

    Returns the model, or None after writing a ``codex_model_unresolved`` failure
    receipt (OI-2062). Never raises: the lane returns 1 instead of leaving the door
    with an exception and no receipt.
    """
    from providers import provider_registry as _reg

    try:
        return _resolve_codex_model()
    except _reg.CodexModelResolutionError as exc:
        failure_reason = f"codex_model_unresolved: {exc}"
        try:
            _emit_refusal_receipt(
                args, "codex", "", failure_reason,
                delivery_state=_DELIVERY_STATE_DELIVER_FAILED, status="failure",
            )
        except Exception as rec_exc:
            logger.error(
                "provider_dispatch: failure receipt failed for unresolved codex model dispatch=%s: %s",
                args.dispatch_id, rec_exc,
            )
        print(f"provider_dispatch: {failure_reason}", file=sys.stderr)
        return None


class KimiModelResolutionError(ValueError):
    """A kimi model request could not be resolved to a verified kimi-cli model.

    Raised instead of ever silently substituting the K3 default or passing an
    unmapped/stale string through to ``-m`` (20260721-kimi-lane-hardening) — a bad
    request must fail the dispatch loudly, not spawn a worker with a bogus model arg.
    """


def _resolve_kimi_model_label() -> str:
    """Load the kimi CLI default model key from the registry's ``kimi_cli`` section.

    Reads the explicit ``default_model`` flag (kimi_cli.default_model in
    wave7_models.yaml) so the default is independent of YAML dict-key order;
    falls back to the first model key when the flag is absent/stale, and to the
    hardcoded 'kimi-k3' when the registry itself is unavailable.
    """
    _KIMI_FALLBACK = "kimi-k3"
    try:
        from providers import provider_registry as _reg
        registry = _reg.load()
    except Exception as e:
        logger.error("provider_dispatch: registry load failed for kimi_cli: %s", e)
        return _KIMI_FALLBACK
    cfg = registry.get("kimi_cli")
    if cfg is None or not cfg.models:
        return _KIMI_FALLBACK
    default_key = getattr(cfg, "default_model", None)
    if default_key and default_key in cfg.models:
        return default_key
    return next(iter(cfg.models.keys()))


# Bare provider/alias tokens a caller might pass as --model — these are NOT real
# kimi-cli model ids and must never reach _kimi_resolve_cli_model_arg raw.
_KIMI_BARE_ALIASES = frozenset({"kimi", "kimi-default", "kimi_cli"})
# Sentinels meaning "no explicit model was requested" (D4 in dispatch_plan.py emits
# "default" for non-claude lanes; dispatch-agent's own CLI default is "sonnet").
_KIMI_MODEL_PLACEHOLDERS = frozenset({"", "default", "sonnet"})


def _kimi_normalize_alias(model_key: str) -> str:
    """Map a bare kimi provider/alias token to the registry's default model key."""
    normalized = (model_key or "").strip().lower()
    if normalized in _KIMI_BARE_ALIASES:
        return _resolve_kimi_model_label()
    return model_key


def _kimi_resolve_requested_key(explicit_model: Optional[str], *, override_only: bool = False) -> Optional[str]:
    """Resolve the effective kimi model down to a registry KEY (not a CLI arg).

    Shared by the spawn seam (dispatch_envelope.ProviderAdapter, _dispatch_kimi),
    governance labeling, and the constraint pre-flight so all three agree on the
    same requested model. Precedence (WS2, 20260721-kimi-lane-hardening):
      1. ``explicit_model`` when set and not a placeholder ("default"/"sonnet"/"");
      2. else the ``VNX_KIMI_MODEL`` env var (source-path override);
      3. else the registry's K3-flagged default.
    override_only returns None when neither an explicit model nor an env override is set.
    Bare provider/alias tokens ('kimi', 'kimi-default') are normalized to the
    default key at whichever precedence step they appear. Never raises — callers
    needing the CLI arg form (and its fail-loud validation) pass the result to
    _kimi_resolve_cli_model_arg().
    """
    requested = (explicit_model or "").strip()
    if requested and requested.lower() not in _KIMI_MODEL_PLACEHOLDERS:
        return _kimi_normalize_alias(requested)
    env_model = os.environ.get("VNX_KIMI_MODEL", "").strip()
    if env_model:
        return _kimi_normalize_alias(env_model)
    return None if override_only else _resolve_kimi_model_label()


def _kimi_resolve_cli_model_arg(model_key: str) -> str:
    """Return the CLI arg form for a kimi model key.

    The registry uses dashes (kimi-k2-6) but the kimi CLI 1.46.0 requires dots
    (kimi-k2.6) or slash-form managed ids (kimi-code/k3). The registry entry's
    cli_model_arg field carries the authoritative CLI arg.

    Fail-loud (never silently substitutes K3 or passes a stale/unmapped string
    through as ``-m``): raises KimiModelResolutionError when the registry can't
    be loaded, when model_key resolves to a disabled (dispatch_allowed=false)
    entry, or when model_key matches nothing in the registry at all.
    """
    try:
        from providers import provider_registry as _reg
        registry = _reg.load()
    except Exception as e:
        raise KimiModelResolutionError(
            f"kimi model registry unavailable — refusing to guess a CLI arg for {model_key!r}: {e}"
        ) from e
    cfg = registry.get("kimi_cli")
    if cfg is None or not cfg.models:
        raise KimiModelResolutionError("kimi_cli registry section missing or empty")
    # Direct registry-key lookup (e.g. model_key='kimi-k3')
    entry = cfg.models.get(model_key)
    if entry is not None:
        if not getattr(entry, "dispatch_allowed", True):
            raise KimiModelResolutionError(
                f"kimi model {model_key!r} is disabled (dispatch_allowed=false) — "
                "not a currently-dispatchable kimi-cli model"
            )
        cli_arg = getattr(entry, "cli_model_arg", None)
        return cli_arg if cli_arg else model_key
    # model_key may already be in CLI arg form (e.g. 'kimi-code/k3'); search by cli_model_arg
    model_key_lower = model_key.lower()
    for e in cfg.models.values():
        if not getattr(e, "dispatch_allowed", True):
            continue
        cli_arg = getattr(e, "cli_model_arg", None)
        if cli_arg and cli_arg.lower() == model_key_lower:
            return model_key
    raise KimiModelResolutionError(
        f"unmapped kimi model {model_key!r} — not a kimi_cli registry key or a known "
        "cli_model_arg value; refusing to guess (no silent K3 substitution)"
    )


def _resolve_deepseek_model() -> str:
    """Load DeepSeek model litellm_name from registry, fallback to hardcoded default."""
    from providers import provider_registry as _reg
    try:
        rec = _reg.get_default_model("deepseek")
    except (FileNotFoundError, ValueError) as e:
        logger.error("provider_dispatch: registry resolve failed for deepseek: %s", e)
        raise RuntimeError(f"provider registry resolution failed: {e}") from e
    if rec is not None:
        return rec.litellm_name
    return _LITELLM_SUB_PROVIDER_DEFAULTS["deepseek"]


def _resolve_moonshot_model(model_alias: "str | None" = None) -> str:
    """Load Moonshot model litellm_name from registry.

    When model_alias is given (e.g. 'kimi-k2-6'), looks up that specific model key.
    Defaults to 'kimi-k2-0905-default' (cost-effective lane) when alias is absent.
    Falls back to hardcoded default when registry is unavailable.
    """
    from providers import provider_registry as _reg
    try:
        registry = _reg.load()
    except (FileNotFoundError, ValueError) as e:
        logger.error("provider_dispatch: registry resolve failed for moonshot: %s", e)
        raise RuntimeError(f"provider registry resolution failed: {e}") from e
    cfg = registry.get("moonshot")
    if cfg is None or not cfg.enabled or not cfg.models:
        return _LITELLM_SUB_PROVIDER_DEFAULTS["moonshot"]
    target_key = model_alias or "kimi-k2-0905-default"
    if target_key in cfg.models:
        return cfg.models[target_key].litellm_name
    # alias not found — fall back to first available model
    return next(iter(cfg.models.values())).litellm_name


def _validate_zai_model_not_legacy(model: str) -> None:
    """Raise ValueError when model names a deprecated GLM version."""
    model_lower = (model or "").lower().strip()
    if model_lower in _DEPRECATED_ZAI_MODELS:
        raise ValueError(f"GLM-4.5/4.6/5/5.1 are LEGACY, use GLM-5.2 (got: {model!r})")


def _resolve_zai_model(model_alias: "str | None" = None) -> str:
    """Load GLM-5.2 litellm_name from registry via OpenRouter.

    Defaults to 'glm-5.2' (openrouter/z-ai/glm-5.2) when alias is absent.
    Falls back to hardcoded default when registry is unavailable.
    """
    from providers import provider_registry as _reg
    try:
        registry = _reg.load()
    except (FileNotFoundError, ValueError) as e:
        logger.error("provider_dispatch: registry resolve failed for zai: %s", e)
        raise RuntimeError(f"provider registry resolution failed: {e}") from e
    cfg = registry.get("zai")
    if cfg is None or not cfg.enabled or not cfg.models:
        return _LITELLM_SUB_PROVIDER_DEFAULTS["zai"]
    target_key = model_alias or "glm-5.2"
    if target_key in cfg.models:
        return cfg.models[target_key].litellm_name
    return next(iter(cfg.models.values())).litellm_name


def _resolve_openrouter_model(model_alias: "str | None" = None) -> str:
    """Resolve the litellm model path for the openrouter-arbitrary lane.

    Unlike deepseek/moonshot/zai, this sub-provider is deliberately NOT curated
    against the wave7 provider registry — that is the "arbitrary" in
    openrouter-arbitrary. ``model_alias`` (from ``--provider
    litellm:openrouter:<alias>``) is treated as a raw OpenRouter model path and
    passed straight through, prefixed with "openrouter/" when the caller omitted
    it. The one sentinel alias ``_SUB_PROVIDER_DEFAULT_ALIAS["openrouter"]``
    (and an absent alias) resolve to the single model this skeleton PR proves out
    end-to-end (_LITELLM_SUB_PROVIDER_DEFAULTS["openrouter"]).
    """
    alias = (model_alias or "").strip()
    if not alias or alias == _SUB_PROVIDER_DEFAULT_ALIAS["openrouter"]:
        return _LITELLM_SUB_PROVIDER_DEFAULTS["openrouter"]
    if alias.startswith("openrouter/"):
        return alias
    return f"openrouter/{alias}"


def _dispatch_litellm(args: argparse.Namespace) -> int:
    """Route to spawn_litellm for litellm-provider dispatches (PR-4.6.5).

    Accepts --provider litellm:<sub_provider>, e.g. litellm:deepseek.
    Model resolved via VNX_LITELLM_MODEL env var, registry lookup, sub_provider default,
    or "anthropic/claude-sonnet-4-6" fallback. Wires EventStore for NDJSON audit.
    DeepSeek requires DEEPSEEK_API_KEY env var (fast-fail before subprocess spawn).
    """
    from provider_spawns.litellm_spawn import spawn_litellm, spawn_litellm_agentic

    event_store = None
    try:
        from event_store import EventStore
        event_store = EventStore()
    except Exception as _es_exc:
        logger.error(
            "_dispatch_litellm: EventStore init failed; cannot proceed without audit sink (ADR-005): %s",
            _es_exc,
        )
        return 1

    parts = args.provider.split(":", 1)
    sub_provider = parts[1] if len(parts) > 1 else ""

    # Normalize sub-sub-routing: litellm:moonshot:kimi-k2-6 -> base=moonshot, alias=kimi-k2-6
    sub_parts = sub_provider.split(":", 1)
    base_sub = sub_parts[0]
    model_alias = sub_parts[1] if len(sub_parts) > 1 else None

    # Fast-fail for providers that require an explicit API key
    required_key = _SUB_PROVIDER_KEY_REQS.get(base_sub)
    if required_key and not os.environ.get(required_key):
        return _litellm_missing_key_refusal(args, base_sub, required_key)

    model = args._litellm_model = _litellm_resolve_model(args, base_sub, model_alias)
    lane_key = _build_lane_key(base_sub, model_alias)
    _tool_call_shape = _litellm_lane_tool_call_shape(lane_key)

    enriched_instruction = _enrich_instruction(args)
    # Isolation + (bench) seed materialization. Fail-loud by design, never a
    # silent shared-checkout fallback. VNX_BENCH_REQUIRE_ISOLATION=1 (benchmark):
    # propagate the RuntimeError so the run DNFs loud and the lane parses the
    # non-zero exit. Otherwise (PR-7 legacy path): clean abort, return 1.
    try:
        isolation_worktree, worker_cwd = _prepare_provider_workdir(args)
    except RuntimeError as _wt_exc:
        if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
            raise
        logger.error(
            "isolation required but worktree creation failed "
            "for %s: %s - aborting dispatch; no shared-checkout fallback",
            args.dispatch_id, _wt_exc,
        )
        _event_store_safety_net(event_store, args)
        return 1
    start_time = datetime.now(timezone.utc)
    try:
        # Agentic mode (VNX_LITELLM_AGENTIC=1): drive a tool-use loop so the model
        # actually writes files / runs tests in the isolated cell. Without it the
        # one-shot path gives the model no tools, so any deliverable-producing task
        # scores correctness 0 by construction (observed 2026-06-18 GLM run).
        if os.environ.get("VNX_LITELLM_AGENTIC") == "1":
            result = spawn_litellm_agentic(
                prompt=enriched_instruction,
                model=model,
                dispatch_id=args.dispatch_id,
                terminal_id=args.terminal_id,
                sub_provider=base_sub or None,
                lane=lane_key,
                event_writer=event_store.append if event_store is not None else None,
                cwd=worker_cwd,
                total_deadline=float(getattr(args, "deadline_seconds", 900)),
                extra_env=_args_worker_env(args),
            )
        else:
            result = spawn_litellm(
                prompt=enriched_instruction,
                model=model,
                dispatch_id=args.dispatch_id,
                terminal_id=args.terminal_id,
                sub_provider=base_sub or None,
                lane=lane_key,
                tool_call_shape=_tool_call_shape,
                event_writer=event_store.append if event_store is not None else None,
                cwd=worker_cwd,
                total_deadline=float(getattr(args, "deadline_seconds", 900)),
                extra_env=_args_worker_env(args),
            )
        end_time = datetime.now(timezone.utc)

        # OI-1090 teardown coupling: reap the worktree BEFORE _emit_governance
        # so the provider_teardown_worktree event is archived with THIS
        # dispatch (archive -> receipt -> clear) instead of straggling into
        # the live ring buffer after the clear.  None marks it reaped so the
        # finally path does not remove it twice.
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        isolation_worktree = None
        return _litellm_outcome(args, model, result, start_time, end_time, event_store)
    finally:
        # Reap the worktree FIRST (its provider_teardown_worktree event lands
        # in the live buffer), then the safety net archives+clears — the ring
        # buffer ends empty even when an unexpected exception bypassed
        # _emit_governance.  Both calls are no-ops after a normal emit (the
        # worktree was already reaped above; the live file is truncated).
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        _event_store_safety_net(event_store, args)


def _litellm_missing_key_refusal(args: argparse.Namespace, base_sub: str, required_key: str) -> int:
    """Refuse a litellm dispatch whose sub-provider API key is not set: stderr line, receipt, EX_USAGE."""
    print(
        f"litellm:{base_sub} requires {required_key} env var",
        file=sys.stderr,
    )
    try:
        _emit_refusal_receipt(
            args, args.provider, getattr(args, "model", None) or base_sub or "litellm",
            f"litellm:{base_sub} requires {required_key} env var (missing)",
        )
    except Exception as _ref_exc:
        logger.error("_dispatch_litellm: refusal receipt failed dispatch=%s: %s", args.dispatch_id, _ref_exc)
    return _EX_USAGE


def _litellm_resolve_model(args: argparse.Namespace, base_sub: str, model_alias: "str | None",
                           *, override_only: bool = False) -> Optional[str]:
    """Resolve the lane model; override_only returns None when no env override is set."""
    env_model = os.environ.get("VNX_LITELLM_MODEL", "")
    if override_only:
        return env_model or None
    if base_sub == "deepseek":
        model = env_model or _resolve_deepseek_model()
    elif base_sub == "moonshot":
        model = env_model or _resolve_moonshot_model(model_alias)
    elif base_sub == "zai":
        _validate_zai_model_not_legacy(args.model)
        if model_alias:
            _validate_zai_model_not_legacy(model_alias)
        model = env_model or _resolve_zai_model(model_alias)
    elif base_sub == "openrouter":
        model = env_model or _resolve_openrouter_model(model_alias)
    elif env_model:
        model = env_model
    elif base_sub and base_sub in _LITELLM_SUB_PROVIDER_DEFAULTS:
        model = _LITELLM_SUB_PROVIDER_DEFAULTS[base_sub]
    elif base_sub:
        model = f"{base_sub}/default"
    else:
        model = "anthropic/claude-sonnet-4-6"
    return model


def _litellm_lane_tool_call_shape(lane_key: str) -> "str | None":
    """The behavior contract's tool_call_shape for ``lane_key``; None (with a warning) without a contract."""
    _contract = None
    _tool_call_shape = None
    try:
        from providers.behavior_contracts import get_contract as _get_contract
        _contract = _get_contract(lane_key)
        _tool_call_shape = _contract.tool_call_shape
        logger.debug(
            "_dispatch_litellm: lane=%s cache_control=%s tool_shape=%s",
            lane_key,
            _contract.cache_control_supported,
            _tool_call_shape,
        )
    except KeyError:
        logger.warning(
            "_dispatch_litellm: no behavior contract for lane %r — proceeding without contract enforcement",
            lane_key,
        )
    return _tool_call_shape


def _litellm_outcome(
    args: argparse.Namespace, model: str, result: Any, start_time: datetime, end_time: datetime,
    event_store: Any,
) -> int:
    """Emit governance for a finished litellm spawn and map its outcome to the exit code."""
    if result.error:
        _emit_governance(args, args.provider, model, result, start_time, end_time, "failure", event_store=event_store)
        print(f"spawn_litellm failed: {result.error}", file=sys.stderr)
        return 1
    if result.timed_out:
        _emit_governance(args, args.provider, model, result, start_time, end_time, "timeout", event_store=event_store)
        print("spawn_litellm timed out", file=sys.stderr)
        return 1
    if result.returncode != 0:
        _emit_governance(args, args.provider, model, result, start_time, end_time, "failure", event_store=event_store)
        return 1
    if result.event_writer_failures > 0:
        logger.error(
            "litellm dispatch completed but %d event_writer failures occurred — audit gap",
            result.event_writer_failures,
        )
        _emit_governance(args, args.provider, model, result, start_time, end_time, "success", event_store=event_store)
        return 2
    _emit_governance(args, args.provider, model, result, start_time, end_time, "success", event_store=event_store)
    return 0


def _dispatch_kimi(args: argparse.Namespace) -> int:
    """Route to spawn_kimi for kimi-provider dispatches (Wave 7.7).

    Auth via ``kimi login`` (OAuth). No API key env var required.
    Model resolved via the shared precedence (args.model > VNX_KIMI_MODEL > K3
    default — 20260721-kimi-lane-hardening); a bare dispatch with neither set
    now resolves to the registry's K3 default instead of the kimi CLI's own
    config default. Wires EventStore as event_writer so kimi dispatches produce
    a NDJSON audit trail.
    """
    from provider_spawns.kimi_spawn import spawn_kimi

    event_store = None
    try:
        from event_store import EventStore
        event_store = EventStore()
    except Exception as _es_exc:
        logger.error(
            "_dispatch_kimi: EventStore init failed; cannot proceed without audit sink (ADR-005): %s",
            _es_exc,
        )
        return 1

    explicit_model = getattr(args, "model", None)
    try:
        model_label = _kimi_resolve_requested_key(explicit_model)
        model_cli_arg = _kimi_resolve_cli_model_arg(model_label)
    except KimiModelResolutionError as _model_exc:
        logger.error("_dispatch_kimi: model resolution failed for %r: %s", explicit_model, _model_exc)
        print(f"_dispatch_kimi: model resolution failed: {_model_exc}", file=sys.stderr)
        try:
            _emit_refusal_receipt(
                args, "kimi", explicit_model or "kimi",
                f"kimi model resolution failed: {_model_exc}",
            )
        except Exception as _ref_exc:
            logger.error("_dispatch_kimi: refusal receipt failed dispatch=%s: %s", args.dispatch_id, _ref_exc)
        return 1
    enriched_instruction = _enrich_instruction(args)
    # Isolation + (bench) seed materialization. Fail-loud by design, never a
    # silent shared-checkout fallback. VNX_BENCH_REQUIRE_ISOLATION=1 (benchmark):
    # propagate the RuntimeError so the run DNFs loud and the lane parses the
    # non-zero exit. Otherwise (PR-7 legacy path): clean abort, return 1.
    try:
        isolation_worktree, worker_cwd = _prepare_provider_workdir(args)
    except RuntimeError as _wt_exc:
        if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
            raise
        logger.error(
            "isolation required but worktree creation failed "
            "for %s: %s - aborting dispatch; no shared-checkout fallback",
            args.dispatch_id, _wt_exc,
        )
        _event_store_safety_net(event_store, args)
        return 1
    start_time = datetime.now(timezone.utc)
    try:
        result = spawn_kimi(
            prompt=enriched_instruction,
            model=model_cli_arg,
            dispatch_id=args.dispatch_id,
            terminal_id=args.terminal_id,
            event_writer=event_store.append if event_store is not None else None,
            cwd=worker_cwd,
            # OI-1087: same read-only exemption as the envelope-adapter path — the
            # explicit --task-class flag first, then the VNX_TASK_CLASS env the door
            # exports (the same value append_receipt records on the receipt).
            # Unknown/empty keeps the fabrication guard armed.
            task_class=(
                (getattr(args, "task_class", "") or "").strip()
                or (os.environ.get("VNX_TASK_CLASS", "") or "").strip()
            ) or None,
            total_deadline=float(getattr(args, "deadline_seconds", 900)),
            extra_env=_args_worker_env(args),
        )
        end_time = datetime.now(timezone.utc)

        # OI-1090 teardown coupling: reap the worktree BEFORE _emit_governance
        # so the provider_teardown_worktree event is archived with THIS
        # dispatch (archive -> receipt -> clear) instead of straggling into
        # the live ring buffer after the clear.  None marks it reaped so the
        # finally path does not remove it twice.
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        isolation_worktree = None

        if result.error:
            _emit_governance(args, "kimi", model_label, result, start_time, end_time, "failure", event_store=event_store)
            print(f"spawn_kimi failed: {result.error}", file=sys.stderr)
            return 1
        if result.timed_out:
            _emit_governance(args, "kimi", model_label, result, start_time, end_time, "timeout", event_store=event_store)
            print("spawn_kimi timed out", file=sys.stderr)
            return 1
        if result.returncode != 0:
            _emit_governance(args, "kimi", model_label, result, start_time, end_time, "failure", event_store=event_store)
            return 1
        if result.event_writer_failures > 0:
            logger.error(
                "kimi dispatch completed but %d event_writer failures occurred — audit gap",
                result.event_writer_failures,
            )
            _emit_governance(args, "kimi", model_label, result, start_time, end_time, "success", event_store=event_store)
            return 2
        _emit_governance(args, "kimi", model_label, result, start_time, end_time, "success", event_store=event_store)
        return 0
    finally:
        # Reap the worktree FIRST (its provider_teardown_worktree event lands
        # in the live buffer), then the safety net archives+clears — the ring
        # buffer ends empty even when an unexpected exception bypassed
        # _emit_governance.  Both calls are no-ops after a normal emit (the
        # worktree was already reaped above; the live file is truncated).
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        _event_store_safety_net(event_store, args)


def _block_deepseek_harness_on_missing_key(
    args: argparse.Namespace, start_time: datetime
) -> Optional[int]:
    """Fail closed (return _EX_USAGE) when the own DeepSeek key is absent, else None.

    OI-2182: the key is resolved from the environment then the provider env file
    (load_deepseek_key). A missing key is a LOCAL config error — the blocked
    result carries the ``local key missing`` failure_reason text and is emitted
    as "blocked" (never "failure"), so the lane is never marked known-rejected.
    """
    from provider_spawns.deepseek_harness_spawn import (
        DEFAULT_DEEPSEEK_HARNESS_MODEL,
        DEEPSEEK_API_KEY_ENV,
        DeepSeekHarnessSpawnResult,
    )
    from load_deepseek_key import resolve_deepseek_api_key

    if resolve_deepseek_api_key():
        return None
    print(
        f"deepseek-harness requires {DEEPSEEK_API_KEY_ENV} in the environment "
        "or the provider env file "
        "(own-key key-auth; OAuth subscription is forbidden for this lane)",
        file=sys.stderr,
    )
    end_time = datetime.now(timezone.utc)
    blocked_result = DeepSeekHarnessSpawnResult(
        returncode=_EX_USAGE,
        completion={},
        events_written=0,
        session_id=None,
        timed_out=False, spawn_refused="local_key_missing",
        model=DEFAULT_DEEPSEEK_HARNESS_MODEL,
        error=(
            f"local key missing: {DEEPSEEK_API_KEY_ENV} absent from the "
            f"environment and the provider env file — blocked before spawn"
        ),
        token_usage=None,
    )
    try:
        _emit_governance(
            args, "deepseek-harness", DEFAULT_DEEPSEEK_HARNESS_MODEL,
            blocked_result, start_time, end_time, "blocked",
        )
    except Exception as _eg_exc:
        logger.error(
            "_dispatch_deepseek_harness: emit_governance for blocked dispatch failed: %s",
            _eg_exc,
        )
    return _EX_USAGE


def _dispatch_deepseek_harness(args: argparse.Namespace) -> int:
    """Route to spawn_deepseek_harness for the governed DeepSeek-harness lane.

    Execution lane (not a review lane): the ``claude`` CLI drives DeepSeek's
    Anthropic-compatible endpoint with full tool-use, authenticated with the
    OWN DeepSeek key in KEY-AUTH mode (never the OAuth subscription).  Reuses
    the governed claude spawn path (SubprocessAdapter) so it emits a receipt and
    is not the raw ``claude -p`` receipt-bypass the GOV-1 guard targets.

    Fast-fails before any subprocess spawn when DEEPSEEK_API_KEY is absent from
    both the environment and the provider env file (load_deepseek_key) — the
    lane must never ride the production OAuth account. A missing key is a LOCAL
    config error (failure_class=local_key_missing), never an auth_rejected, so
    it never marks the lane known-rejected (OI-2182).
    """
    from provider_spawns.deepseek_harness_spawn import (
        resolve_harness_model,
        spawn_deepseek_harness,
    )

    start_time = datetime.now(timezone.utc)

    blocked = _block_deepseek_harness_on_missing_key(args, start_time)
    if blocked is not None:
        return blocked

    event_store = None
    try:
        from event_store import EventStore
        event_store = EventStore()
    except Exception as _es_exc:
        logger.error(
            "_dispatch_deepseek_harness: EventStore init failed; cannot proceed "
            "without audit sink (ADR-005): %s",
            _es_exc,
        )
        return 1

    model = resolve_harness_model(args.model if args.model != "sonnet" else None)
    enriched_instruction = _enrich_instruction(args)
    try:
        isolation_worktree, worker_cwd = _prepare_provider_workdir(args)
    except RuntimeError as _wt_exc:
        if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
            raise
        logger.error(
            "isolation required but worktree creation failed "
            "for %s: %s - aborting dispatch; no shared-checkout fallback",
            args.dispatch_id, _wt_exc,
        )
        _event_store_safety_net(event_store, args)
        return 1
    # start_time already set at top of function (before the missing-key guard).
    try:
        result = spawn_deepseek_harness(
            prompt=enriched_instruction,
            model=model,
            dispatch_id=args.dispatch_id,
            terminal_id=args.terminal_id,
            cwd=worker_cwd,
            total_deadline=float(args.deadline_seconds),
            extra_env=_args_worker_env(args),
        )
        end_time = datetime.now(timezone.utc)
        model_used = result.model or model

        # OI-1090 teardown coupling: reap the worktree BEFORE _emit_governance
        # so the provider_teardown_worktree event is archived with THIS
        # dispatch (archive -> receipt -> clear) instead of straggling into
        # the live ring buffer after the clear.  None marks it reaped so the
        # finally path does not remove it twice.
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        isolation_worktree = None

        if result.error:
            _emit_governance(args, "deepseek-harness", model_used, result, start_time, end_time, "failure", event_store=event_store)
            print(f"spawn_deepseek_harness failed: {result.error}", file=sys.stderr)
            return 1
        if result.timed_out:
            _emit_governance(args, "deepseek-harness", model_used, result, start_time, end_time, "timeout", event_store=event_store)
            print("spawn_deepseek_harness timed out", file=sys.stderr)
            return 1
        if result.returncode != 0:
            _emit_governance(args, "deepseek-harness", model_used, result, start_time, end_time, "failure", event_store=event_store)
            return 1
        _emit_governance(args, "deepseek-harness", model_used, result, start_time, end_time, "success", event_store=event_store)
        return 0
    finally:
        # Reap the worktree FIRST (its provider_teardown_worktree event lands
        # in the live buffer), then the safety net archives+clears — the ring
        # buffer ends empty even when an unexpected exception bypassed
        # _emit_governance.  Both calls are no-ops after a normal emit (the
        # worktree was already reaped above; the live file is truncated).
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        _event_store_safety_net(event_store, args)


def _dispatch_glm_harness(args: argparse.Namespace) -> int:
    """Route to spawn_glm_harness — GLM through the full claude-CLI harness via the
    local litellm→OpenRouter proxy. Mirrors the deepseek-harness lane; spawn_glm_harness
    fail-closes if the proxy is unreachable. zai-via-openrouter-only intact (proxy fronts
    OpenRouter), no-anthropic-sdk intact (CLI not SDK). Benchmark "harness vs runner" lane.
    """
    from provider_spawns.glm_harness_spawn import resolve_harness_model, spawn_glm_harness

    event_store = None
    try:
        from event_store import EventStore
        event_store = EventStore()
    except Exception as _es_exc:
        logger.error("_dispatch_glm_harness: EventStore init failed (ADR-005): %s", _es_exc)
        return 1

    model = resolve_harness_model(args.model if args.model != "sonnet" else None)
    enriched_instruction = _enrich_instruction(args)
    try:
        isolation_worktree, worker_cwd = _prepare_provider_workdir(args)
    except RuntimeError as _wt_exc:
        if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
            raise
        logger.error(
            "isolation required but worktree creation failed "
            "for %s: %s - aborting dispatch; no shared-checkout fallback",
            args.dispatch_id, _wt_exc,
        )
        _event_store_safety_net(event_store, args)
        return 1
    start_time = datetime.now(timezone.utc)
    try:
        result = spawn_glm_harness(
            prompt=enriched_instruction,
            model=model,
            dispatch_id=args.dispatch_id,
            terminal_id=args.terminal_id,
            cwd=worker_cwd,
            event_writer=event_store.append if event_store is not None else None,
            total_deadline=float(args.deadline_seconds),
            extra_env=_args_worker_env(args),
        )
        end_time = datetime.now(timezone.utc)
        model_used = result.model or model

        # OI-1090 teardown coupling: reap the worktree BEFORE _emit_governance
        # so the provider_teardown_worktree event is archived with THIS
        # dispatch (archive -> receipt -> clear) instead of straggling into
        # the live ring buffer after the clear.  None marks it reaped so the
        # finally path does not remove it twice.
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        isolation_worktree = None

        if result.error:
            _emit_governance(args, "glm-harness", model_used, result, start_time, end_time, "failure", event_store=event_store)
            print(f"spawn_glm_harness failed: {result.error}", file=sys.stderr)
            return 1
        if result.timed_out:
            _emit_governance(args, "glm-harness", model_used, result, start_time, end_time, "timeout", event_store=event_store)
            print("spawn_glm_harness timed out", file=sys.stderr)
            return 1
        if result.returncode != 0:
            _emit_governance(args, "glm-harness", model_used, result, start_time, end_time, "failure", event_store=event_store)
            return 1
        _emit_governance(args, "glm-harness", model_used, result, start_time, end_time, "success", event_store=event_store)
        return 0
    finally:
        # Reap the worktree FIRST (its provider_teardown_worktree event lands
        # in the live buffer), then the safety net archives+clears — the ring
        # buffer ends empty even when an unexpected exception bypassed
        # _emit_governance.  Both calls are no-ops after a normal emit (the
        # worktree was already reaped above; the live file is truncated).
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        _event_store_safety_net(event_store, args)


def _dispatch_gemini(args: argparse.Namespace) -> int:
    """Route to spawn_gemini for gemini-provider dispatches (PR-4.6.4).

    Prompt is the raw instruction; file-content injection is caller's responsibility.
    """
    from event_store import EventStore
    from provider_spawns.gemini_spawn import spawn_gemini

    event_store = None
    try:
        event_store = EventStore()
    except Exception as _es_exc:
        logger.error(
            "_dispatch_gemini: EventStore init failed; cannot proceed without audit sink (ADR-005): %s",
            _es_exc,
        )
        return 1

    model = args.model if (args.model and args.model != "sonnet") else _GEMINI_DEFAULT_MODEL
    enriched_instruction = _enrich_instruction(args)
    # Isolation + (bench) seed materialization. Fail-loud by design, never a
    # silent shared-checkout fallback. VNX_BENCH_REQUIRE_ISOLATION=1 (benchmark):
    # propagate the RuntimeError so the run DNFs loud and the lane parses the
    # non-zero exit. Otherwise (PR-7 legacy path): clean abort, return 1.
    try:
        isolation_worktree, worker_cwd = _prepare_provider_workdir(args)
    except RuntimeError as _wt_exc:
        if os.environ.get("VNX_BENCH_REQUIRE_ISOLATION") == "1":
            raise
        logger.error(
            "isolation required but worktree creation failed "
            "for %s: %s - aborting dispatch; no shared-checkout fallback",
            args.dispatch_id, _wt_exc,
        )
        _event_store_safety_net(event_store, args)
        return 1
    start_time = datetime.now(timezone.utc)
    try:
        result = spawn_gemini(
            prompt=enriched_instruction,
            model=model,
            dispatch_id=args.dispatch_id,
            terminal_id=args.terminal_id,
            event_writer=event_store.append,
            cwd=worker_cwd,
            total_deadline=float(getattr(args, "deadline_seconds", 900)),
            extra_env=_args_worker_env(args),
        )
        end_time = datetime.now(timezone.utc)

        # OI-1090 teardown coupling: reap the worktree BEFORE _emit_governance
        # so the provider_teardown_worktree event is archived with THIS
        # dispatch (archive -> receipt -> clear) instead of straggling into
        # the live ring buffer after the clear.  None marks it reaped so the
        # finally path does not remove it twice.
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        isolation_worktree = None

        if result.error:
            _emit_governance(args, "gemini", model, result, start_time, end_time, "failure", event_store=event_store)
            print(f"spawn_gemini failed: {result.error}", file=sys.stderr)
            return 1
        if result.timed_out:
            _emit_governance(args, "gemini", model, result, start_time, end_time, "timeout", event_store=event_store)
            print("spawn_gemini timed out", file=sys.stderr)
            return 1
        if result.returncode != 0:
            _emit_governance(args, "gemini", model, result, start_time, end_time, "failure", event_store=event_store)
            return 1
        if result.event_writer_failures > 0:
            logger.error(
                "gemini dispatch completed but %d event_writer failures occurred — audit gap",
                result.event_writer_failures,
            )
            _emit_governance(args, "gemini", model, result, start_time, end_time, "success", event_store=event_store)
            return 2
        _emit_governance(args, "gemini", model, result, start_time, end_time, "success", event_store=event_store)
        return 0
    finally:
        # Reap the worktree FIRST (its provider_teardown_worktree event lands
        # in the live buffer), then the safety net archives+clears — the ring
        # buffer ends empty even when an unexpected exception bypassed
        # _emit_governance.  Both calls are no-ops after a normal emit (the
        # worktree was already reaped above; the live file is truncated).
        _finish_provider_worktree(
            args.dispatch_id,
            isolation_worktree,
            terminal_id=args.terminal_id,
            review_only=getattr(args, "role", None) == "review-gate",
        )
        _event_store_safety_net(event_store, args)


_MLX_MODEL_MAP: dict[str, str] = {
    "gemma-4b-local": "mlx-community/gemma-3-4b-it-4bit",
}


def _dispatch_local_gemma(args: argparse.Namespace) -> int:
    """Route to spawn_local_gemma for local-gemma provider dispatches (Smart Lanes PR-1).

    Runs Gemma e4b via MLX (primary) or Ollama (fallback).
    cost_usd=0.0: local inference, no API cost.
    Emits governance receipt + unified report via _emit_governance.
    """
    from provider_spawns.local_gemma_spawn import spawn_local_gemma  # noqa: PLC0415

    model = args.model if (args.model and args.model != "sonnet") else "gemma-4b-local"
    canonical_model = _MLX_MODEL_MAP.get(model, model)
    enriched_instruction = _enrich_instruction(args)
    start_time = datetime.now(timezone.utc)

    result = spawn_local_gemma(
        instruction=enriched_instruction,
        model=canonical_model,
        role=getattr(args, "role", None),
        deadline_seconds=300,
        dispatch_id=args.dispatch_id,
        # project_id omitted: the provider switch decides for this process's project, as
        # provider_dispatch does for every lane.
    )
    end_time = datetime.now(timezone.utc)

    if result.error and result.returncode != 0:
        _emit_governance(args, "local-gemma", result.model_used, result, start_time, end_time, "failure")
        print(f"spawn_local_gemma failed: {result.error}", file=sys.stderr)
        return 1

    if result.timed_out:
        _emit_governance(args, "local-gemma", result.model_used, result, start_time, end_time, "timeout")
        print("spawn_local_gemma timed out", file=sys.stderr)
        return 1

    status = "success" if result.returncode == 0 else "failure"
    _emit_governance(args, "local-gemma", result.model_used, result, start_time, end_time, status)
    return 0 if result.returncode == 0 else 1


def _apply_auto_route(args: argparse.Namespace, provider: str) -> str:
    """Run the opt-in smart-router step and return the provider ``main`` continues with.

    PR-SR-3/4: the end-to-end smart_router pipeline, opt-in via ``--auto-route``. Uses
    explicit decide() + parse + write_route_decision() so NDJSON persistence is never
    silently swallowed by a bundled route() failure. With no ``--auto-route`` nothing
    runs and nothing is imported. The recovered decision mutates ``args.provider`` /
    ``args.model`` and sets VNX_ROUTE_STRATEGY / VNX_TASK_CLASS, but only when there is
    a primary. Any failure falls back to the ``--provider`` / ``--model`` seeds with a
    warning and never raises.
    """
    if not getattr(args, "auto_route", False):
        return provider
    try:
        from smart_router import decide as _smart_decide, parse_route_model_id, write_route_decision  # noqa: PLC0415

        _dp = _resolve_dispatch_paths(args.dispatch_paths)
        _route_decision = _smart_decide(
            instruction=args.instruction,
            role=args.role,
            dispatch_paths=_dp,
            tags=getattr(args, "tags", []),
        )

        if _route_decision.primary:
            _r_provider, _r_model = parse_route_model_id(
                _route_decision.primary.model_id,
            )
            provider = _r_provider
            args.provider = _r_provider
            args.model = _r_model
            os.environ["VNX_ROUTE_STRATEGY"] = "smart_router"
            os.environ["VNX_TASK_CLASS"] = _route_decision.task_class

        _state_dir = _resolve_state_dir()
        write_route_decision(args.dispatch_id, _route_decision, state_dir=_state_dir)

        logger.info(
            "smart_router: auto-route provider=%s model=%s (task_class=%s)",
            provider, args.model, _route_decision.task_class,
        )
    except Exception as _route_exc:
        logger.warning(
            "smart_router: auto-route failed (%s); falling back to --provider=%s --model=%s",
            _route_exc, args.provider, args.model,
        )
    return provider


def main(argv: list[str] | None = None) -> int:
    """Parse args, route to the correct provider handler, return exit code."""
    from env_loader import load_env
    load_env()
    parser = _build_parser()

    # argparse exits with code 2 on unrecognised provider values — but provider
    # is a free-form string (litellm:<model>), not a fixed choices= set, so we
    # validate manually after parsing.
    args = parser.parse_args(argv)

    # Propagate --no-repo-map flag to env var so apply_repo_map_layer picks it up.
    if getattr(args, "no_repo_map", False):
        os.environ["VNX_NO_REPO_MAP"] = "1"

    provider = _apply_auto_route(args, args.provider)

    if provider not in _IMPLEMENTED_PROVIDERS and not provider.startswith("litellm:"):
        parser.error(
            f"Unknown provider '{provider}'. "
            "Accepted values: claude, codex, gemini, kimi, deepseek-harness, litellm:<model>."
        )

    # Provider-schakelaar B: the operator's switch comes before the route constraints and
    # the daily budget, so a switched-off provider is refused by name and nothing runs.
    switch_refusal = _provider_switch_refusal(args, provider)
    if switch_refusal is not None:
        return switch_refusal
    try:
        _content_checked(args, args.instruction, final=False)
    except review_content_check.ContentRefused as refused:
        return _refuse_switched_off(args, provider, refused.decision)

    # PR-ROUTE-1: enforce provider constraints before any handler runs.
    try:
        _check_constraints(args, provider)
    except FileNotFoundError:
        if enforcement_profile.enforced():
            print("provider_dispatch: provider_constraints.yaml not found and the enforcement profile (VNX_ENFORCEMENT_PROFILE) is enforced", file=sys.stderr)
            return 1
        logger.debug("provider_dispatch: provider_constraints.yaml not found - skipping enforcement")
    except Exception as exc:
        from providers.constraint_enforcer import ConstraintViolationError  # noqa: PLC0415

        if not isinstance(exc, ConstraintViolationError):
            raise
        model = _constraint_model_for_provider(args, provider)
        failure_reason = f"constraint violation: {exc}"
        try:
            _emit_refusal_receipt(args, provider, model, failure_reason)
        except Exception as _ref_exc:
            logger.error(
                "provider_dispatch: refusal receipt failed for constraint violation dispatch=%s: %s",
                args.dispatch_id, _ref_exc,
            )
        print(f"provider_dispatch: constraint violation - {exc}", file=sys.stderr)
        return 1

    return _gate_delegation_then_dispatch(args, provider, parser)


def _gate_delegation_then_dispatch(args: argparse.Namespace, provider: str, parser: argparse.ArgumentParser) -> int:
    """The signed-delegation step of ``main``: refuse with exit 1, or go on to the budget step."""
    # Signed-delegation mandate gate (VNX_SIGNED_DELEGATION, default OFF).
    # When the flag is off this block is skipped entirely.
    try:
        import delegation_mandate as _dm  # noqa: PLC0415
    except ImportError:
        _dm = None  # type: ignore[assignment]
    if _dm is not None and _dm.is_signed_delegation_enabled():
        _repo_root = Path(os.environ.get("VNX_PROJECT_ROOT", os.getcwd()))
        _allowed_signers = _dm.resolve_allowed_signers_for_runtime(_repo_root)
        if _allowed_signers is None:
            print(
                "[provider_dispatch] REJECT: VNX_SIGNED_DELEGATION=1 but no "
                ".vnx-attest/allowed_signers trust anchor found.",
                file=sys.stderr,
            )
            try:
                _emit_refusal_receipt(
                    args, provider, getattr(args, "model", None) or "unknown",
                    "VNX_SIGNED_DELEGATION=1 but no .vnx-attest/allowed_signers trust anchor found",
                )
            except Exception as _ref_exc:
                logger.error(
                    "provider_dispatch: refusal receipt failed for delegation reject dispatch=%s: %s",
                    args.dispatch_id, _ref_exc,
                )
            return 1
        _ctx = _dm.DispatchContext(
            project_id=_resolve_data_dir().name,
            session_id=getattr(args, "session_id", None),
            task_class=getattr(args, "task_class", None) or None,
            dispatch_id=args.dispatch_id,
        )
        _ok, _recorded_mandate, _reason = _dm.resolve_signed_delegation(
            _ctx,
            getattr(args, "approval_id", None),
            getattr(args, "mandate_id", None),
            allowed_signers=_allowed_signers,
            repo_root=_repo_root,
        )
        if not _ok:
            print(
                f"[provider_dispatch] REJECT: signed-delegation gate failed: {_reason}",
                file=sys.stderr,
            )
            try:
                _emit_refusal_receipt(
                    args, provider, getattr(args, "model", None) or "unknown",
                    f"signed-delegation gate failed: {_reason}",
                )
            except Exception as _ref_exc:
                logger.error(
                    "provider_dispatch: refusal receipt failed for delegation reject dispatch=%s: %s",
                    args.dispatch_id, _ref_exc,
                )
            return 1
        if _recorded_mandate:
            args.mandate_id = _recorded_mandate
            logger.info(
                "signed-delegation: dispatch=%s covered by mandate=%s",
                args.dispatch_id, _recorded_mandate,
            )

    return _gate_budget_then_dispatch(args, provider, parser)


def _gate_budget_then_dispatch(args: argparse.Namespace, provider: str, parser: argparse.ArgumentParser) -> int:
    """The paid-lane daily budget step of ``main``: refuse with exit 1, or route to the handler."""
    # PAID-LANE DAILY BUDGET (golf 2B) — the standalone-CLI side door onto the
    # provider lane (e.g. plan_gate_panel.py invokes this file as a subprocess
    # directly, bypassing dispatch_cli.py's door). run_envelope_plan carries
    # the matching gate for door-routed dispatches (dispatch_envelope.py); this
    # is the second, independent entry point that also spends against
    # DEEPSEEK_API_KEY / OPENROUTER_API_KEY and needed its own pre-flight.
    try:
        from paid_lane_budget import (  # noqa: PLC0415
            PaidLaneBudgetExceededError,
            enforce_daily_budget,
        )

        enforce_daily_budget(provider, state_dir=_resolve_state_dir())
    except PaidLaneBudgetExceededError as _budget_exc:
        print(f"provider_dispatch: {_budget_exc}", file=sys.stderr)
        try:
            _emit_refusal_receipt(
                args, provider, getattr(args, "model", None) or "unknown",
                str(_budget_exc),
            )
        except Exception as _ref_exc:
            logger.error(
                "provider_dispatch: refusal receipt failed for budget exceeded dispatch=%s: %s",
                args.dispatch_id, _ref_exc,
            )
        return 1

    return _route_then_close_tmp(args, provider, parser)


def _route_then_close_tmp(args: argparse.Namespace, provider: str, parser: argparse.ArgumentParser) -> int:
    """Run the lane, then remove its dispatch TMPDIR: the one close for every direct lane."""
    exit_code = _route_to_provider_handler(args, provider, parser)
    _close_direct_lane_tmp(args)
    return exit_code


def _close_direct_lane_tmp(args: argparse.Namespace) -> None:
    """``close_dispatch_tmp`` once this process wrote the receipt and the report; never raises.

    Without both the dir stays: it is then the only evidence. A lane through the envelope
    closes itself and never sets the mark.
    """
    if vars(args).get("_receipt_and_report_written") is not True:
        return
    try:
        import worktree_location  # noqa: PLC0415
        from dispatch_worktree_isolation import resolve_consumer_project_root  # noqa: PLC0415

        worktree_location.close_dispatch_tmp(
            args.dispatch_id, _resolve_state_dir(), repo_root=resolve_consumer_project_root())
    except Exception as exc:  # vnx-silent-except: the lane's outcome is decided; the dir stays, reason logged
        logger.warning("dispatch tmp dir of %s kept: close failed: %s", args.dispatch_id, exc)


def _route_to_provider_handler(args: argparse.Namespace, provider: str, parser: argparse.ArgumentParser) -> int:
    """The last step of ``main``: run the provider's handler; an uncaught spawn exception exits 1."""
    try:
        if provider == "claude":
            # Benchmark exemption: the measurement harness is exempt from the single-entry
            # door (it dispatches lanes directly; PR-12 plan). When the operator has
            # explicitly authorized `claude -p` for the benchmark (VNX_BENCH_CLAUDE_HEADLESS=1)
            # AND we are in benchmark seed-materialize mode, route claude through the governed
            # materialized-cell `claude -p` path instead of rejecting to the door.
            if (
                os.environ.get("VNX_BENCH_SEED_MATERIALIZE") == "1"
                and os.environ.get("VNX_BENCH_CLAUDE_HEADLESS") == "1"
            ):
                return _dispatch_claude(args)
            return _reject_claude_provider(args)

        if provider == "codex":
            _envelope_on = os.environ.get("VNX_UNIFIED_ENVELOPE") == "1"
            _envelope_lanes = [
                lane.strip()
                for lane in (os.environ.get("VNX_UNIFIED_ENVELOPE_LANES") or "").split(",")
                if lane.strip()
            ]
            if _envelope_on and "codex" in _envelope_lanes:
                return _dispatch_codex_via_envelope(args)
            return _dispatch_codex(args)

        if provider == "gemini":
            return _dispatch_gemini(args)

        if provider == "kimi":
            return _dispatch_kimi(args)

        if provider == "deepseek-harness":
            return _dispatch_deepseek_harness(args)

        if provider == "glm-harness":
            return _dispatch_glm_harness(args)

        if provider == "local-gemma":
            return _dispatch_local_gemma(args)

        if provider.startswith("litellm:") or provider == "litellm":
            return _dispatch_litellm(args)

        # Unknown literal — argparse-style error (exit code 2).
        parser.error(
            f"Unknown provider '{provider}'. "
            "Accepted values: claude, codex, gemini, kimi, litellm:<model>."
        )
        return 2  # unreachable; parser.error() exits
    except Exception as _spawn_exc:
        import provider_switch

        if isinstance(_spawn_exc, provider_switch.ProviderDisabledError):
            # Layer 1 refused at launch (a switch flipped after the check above, or the model
            # of a bare litellm dispatch): the same named refusal, nothing was called.
            return _refuse_switched_off(args, provider, _spawn_exc.decision)
        # An uncaught spawn exception means the worker was never delivered a
        # result — record it as deliver_failed (not delivered) so the receipt
        # ledger distinguishes it from submit_failed (delivered, no report)
        # without consulting the door log (dispatch
        # 20260816-p10b-provider-observability).
        logger.exception(
            "provider_dispatch: uncaught spawn exception dispatch=%s provider=%s",
            args.dispatch_id, provider,
        )
        try:
            _emit_refusal_receipt(
                args, provider, getattr(args, "model", None) or "unknown",
                f"uncaught spawn exception: {_spawn_exc!r}",
                delivery_state=_DELIVERY_STATE_DELIVER_FAILED,
                status="failure",
            )
        except Exception as _ref_exc:
            logger.error(
                "provider_dispatch: refusal receipt failed for uncaught exception dispatch=%s: %s",
                args.dispatch_id, _ref_exc,
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
