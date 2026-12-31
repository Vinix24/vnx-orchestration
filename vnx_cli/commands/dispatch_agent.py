#!/usr/bin/env python3
"""vnx dispatch-agent — dispatch a task to a named agent."""

import json
import shutil
import sys
import uuid
from pathlib import Path

from vnx_cli import _engine, git_readiness


def _resolve_agent_path(project_dir: Path, agent: str) -> Path | None:
    """Resolve an agent CLAUDE.md.

    Order: project ``agents/`` and ``examples/`` (project-local wins), then the
    engine's ``agents/`` (the FLEET-WIDE shared library — backend-developer,
    frontend-developer, system-architect, quality-engineer, security-engineer,
    code-reviewer, and the content agents), then the engine's ``examples/``
    (packaged demos). The engine ``agents/`` fallback is what lets any project
    dispatch a generic dev-worker without keeping its own per-project copy.
    """
    candidates = [
        project_dir / "agents" / agent / "CLAUDE.md",
        project_dir / "examples" / agent / "CLAUDE.md",
        _engine.engine_root() / "agents" / agent / "CLAUDE.md",
        _engine.engine_root() / "examples" / agent / "CLAUDE.md",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _read_default_instruction(config_path: Path) -> str | None:
    """Read default_instruction value from config.yaml using line-by-line parse.

    Avoids a PyYAML dependency in the pip console-script package.
    Only handles top-level scalar values (not multi-line or anchored YAML).
    """
    try:
        for line in config_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("default_instruction:"):
                value = stripped.split(":", 1)[1].strip()
                return value.strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _infer_provider_for_model(model: str) -> str:
    """Derive the honoring provider for a requested ``--model`` string.

    Reuses dispatch_bridge._canonical_provider for exact provider-name matches
    (covers the reported case, ``--model kimi`` -> Provider.KIMI) and falls
    back to the same provider-signature substring convention the
    kimi-via-cli-only guard (constraint_enforcer.py) already applies to model
    strings, for provider-specific model ids that aren't themselves a bare
    provider name (kimi-k2-6, glm-5.2, deepseek-v4-pro, gemini-2.5-pro, ...).

    Raises ValueError when no provider can be honored, so the caller can
    hard-error before dispatch instead of letting the provider silently
    default to "claude" (the dispatch-agent-lane-coercion bug).
    """
    from dispatch_bridge import _canonical_provider  # type: ignore[import]  # noqa: PLC0415
    from dispatch_spec import Provider  # type: ignore[import]  # noqa: PLC0415

    normalized = (model or "").strip().lower()
    if not normalized:
        return Provider.CLAUDE.value

    # Exact provider-name match (kimi, codex, gemini, claude, glm, zai,
    # deepseek-harness, glm-harness, local-gemma, auto, ...).
    try:
        return _canonical_provider(normalized).value
    except ValueError:
        pass

    # Bare claude model tiers/aliases are not provider names themselves.
    if normalized in {"sonnet", "opus", "haiku"} or normalized.startswith(
        ("claude-", "opus-", "sonnet-", "haiku-")
    ):
        return Provider.CLAUDE.value

    # Provider-specific model-id substrings — the same convention the
    # kimi-via-cli-only guard already uses ("kimi" in model_norm).
    for needle, provider in (
        ("kimi", Provider.KIMI),
        ("glm", Provider.GLM_HARNESS),
        ("zai", Provider.GLM_HARNESS),
        ("deepseek", Provider.DEEPSEEK_HARNESS),
        ("gemini", Provider.GEMINI),
        ("gemma", Provider.LOCAL_GEMMA),
        ("gpt", Provider.CODEX),
        ("codex", Provider.CODEX),
    ):
        if needle in normalized:
            return provider.value

    raise ValueError(
        f"--model {model!r} does not map to any honorable provider lane. "
        "Use a claude model (sonnet/opus/haiku), a kimi model (kimi*), a glm "
        "model (glm*/zai*), a deepseek model (deepseek*), a gemini model "
        "(gemini*), or pass a provider name directly "
        "(claude/codex/gemini/kimi/glm-harness/deepseek-harness/local-gemma)."
    )


def _read_classified_failure_reason(dispatch_id: str, project_id: str) -> "str | None":
    """Look up the classified failure_reason for ``dispatch_id`` in t0_receipts.ndjson.

    Every delivery lane (subprocess, headless) already writes a classified
    ``failure_reason`` onto the terminal receipt when a dispatch fails
    (``dispatch_govern.py``, ``subprocess_dispatch_internals/receipt_writer.py``) —
    this reads that back instead of inventing a new taxonomy, so a quota
    exhaustion, a missing binary, and a spawn timeout surface as the distinct
    reasons they actually are (OI-844) rather than one generic paragraph.

    Best-effort: returns None on any lookup failure (missing file, unreadable
    line, no matching receipt) so a receipts-read hiccup never masks or replaces
    the underlying dispatch failure.
    """
    try:
        from dispatch_bridge import _data_dir  # type: ignore[import]  # noqa: PLC0415
        from receipt_verdict import HARD_FAILURE_STATUSES  # type: ignore[import]  # noqa: PLC0415

        receipts_file = _data_dir(project_id) / "state" / "t0_receipts.ndjson"
        reason = None
        with receipts_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("dispatch_id") != dispatch_id:
                    continue
                if rec.get("status") in HARD_FAILURE_STATUSES and rec.get("failure_reason"):
                    reason = rec["failure_reason"]
        return reason
    except Exception:  # noqa: BLE001 — best-effort; a lookup hiccup must never mask the failure
        return None


def _resolve_agent_config(
    agent: str,
    agent_claude_md: Path,
    project_dir: Path,
) -> tuple[dict[str, object] | None, bool]:
    """Load the extended agent config of an agent folder.

    Returns (agent_config, enabled). On import or parse errors, falls back to
    legacy behavior (config=None) so a broken resolver never blocks dispatch.
    """
    try:
        from agent_resolver import resolve_agent
    except ImportError:
        return None, False

    agent_config = resolve_agent(
        agent,
        project_dir=project_dir,
        engine_root=_engine.engine_root(),
    )
    if agent_config is None or agent_config.claude_md != agent_claude_md:
        return None, True
    return {
        "provider": agent_config.provider,
        "model": agent_config.model,
        "default_instruction": agent_config.default_instruction,
    }, True


# deadline-passthrough bounds. MUST match dispatch_spec.DEADLINE_SECONDS_MIN/MAX
# (the single source of truth shared with validate() Rule 11 and the bridge trust
# boundary) — a cross-check test pins the two to stay equal.
_DEADLINE_SECONDS_MIN = 300
_DEADLINE_SECONDS_MAX = 14400


def _claim_explicit_id(explicit_id: str, project_id: str):
    """The claimed bundle dir of ``--dispatch-id`` (OI-3197); None without one, False when refused."""
    if not explicit_id:
        return None
    from dispatch_bridge import claim_dispatch_id  # type: ignore[import]
    try:
        return claim_dispatch_id(explicit_id, project_id)
    except ValueError as exc:
        print(f"Error: --dispatch-id: {exc}", file=sys.stderr)
        return False


def _release_claim(claimed) -> None:
    """Drop the claim once staged; a process that dies before this leaves one its retry takes over."""
    if claimed:
        from dispatch_bridge import release_unstaged_claim  # type: ignore[import]
        release_unstaged_claim(claimed)


def _resolve_provider(explicit_model, agent_config, model) -> str:
    """Explicit --model wins, then the agent config's provider, then the resolved model's; raises ValueError."""
    if explicit_model:
        return _infer_provider_for_model(explicit_model)
    if agent_config is not None and agent_config.get("provider"):
        return str(agent_config["provider"])
    return _infer_provider_for_model(model)


def _git_refused(args) -> bool:
    """F9: refuse, before any claim, a folder in which the door cannot resolve this dispatch's base."""
    _engine.ensure_engine_on_path()
    try:
        from dispatch_worktree_isolation import resolve_consumer_project_root  # type: ignore[import]
        from pr_enforcement import _normalize_work_ref  # type: ignore[import]
        folder = resolve_consumer_project_root()  # where the door resolves the base
    except Exception:  # vnx-silent-except: the door resolves the same root and refuses with its own reason
        return False
    base_ref, work_ref, pr_id = (
        (getattr(args, name, None) or "").strip() for name in ("base_ref", "work_ref", "pr_id"))
    local_work_ref = None
    if not base_ref and work_ref:
        base_ref, local_work_ref = f"origin/{_normalize_work_ref(work_ref)}", work_ref
    elif not base_ref and not pr_id.isdecimal():  # a PR number's base is only known on GitHub
        base_ref = "origin/main"
    state = git_readiness.check_git(folder, base_ref or None, local_work_ref)
    if state.reason in (git_readiness.OK, git_readiness.UNMEASURED):
        return False
    print(f"Error: {state.text}", file=sys.stderr)
    return True


def vnx_dispatch_agent(args) -> int:
    agent = args.agent
    instruction = getattr(args, "instruction", None)
    model = getattr(args, "model", None)
    explicit_model = model  # user's raw --model override, if any (captured before defaulting)
    project_dir = Path(getattr(args, "project_dir", ".")).resolve()

    # Unset keeps the door's default of 3600s; an out-of-range value fails here
    # (never clamped), before any dispatch is staged.
    deadline_seconds = getattr(args, "deadline_seconds", None)
    if deadline_seconds is not None and not (
        _DEADLINE_SECONDS_MIN <= deadline_seconds <= _DEADLINE_SECONDS_MAX
    ):
        print(
            f"Error: --deadline-seconds {deadline_seconds} is out of range "
            f"[{_DEADLINE_SECONDS_MIN}, {_DEADLINE_SECONDS_MAX}].",
            file=sys.stderr,
        )
        return 1

    # Validate agent CLAUDE.md exists
    agent_claude_md = _resolve_agent_path(project_dir, agent)
    if agent_claude_md is None:
        print(
            f"Error: agent '{agent}' not found. "
            f"Expected: agents/{agent}/CLAUDE.md or examples/{agent}/CLAUDE.md",
            file=sys.stderr,
        )
        return 1
    if _git_refused(args):
        return 1

    # Add the packaged engine to sys.path so subprocess_dispatch is importable
    # for both editable checkouts and pip-installed wheels. Also required so
    # scripts/lib/agent_resolver.py can be imported in the pip package layout.
    _engine.ensure_engine_on_path()
    agent_config, agent_folders_on = _resolve_agent_config(agent, agent_claude_md, project_dir)

    # Resolve instruction: explicit arg > config default_instruction > legacy scan
    if not instruction:
        if agent_config is not None:
            instruction = agent_config.get("default_instruction")  # type: ignore[assignment]
        if not instruction:
            config_path = agent_claude_md.parent / "config.yaml"
            instruction = _read_default_instruction(config_path)
    if not instruction:
        print(
            f"Error: --instruction is required for agent '{agent}' "
            "(no default_instruction found in config.yaml).",
            file=sys.stderr,
        )
        return 1

    # Resolve model: explicit arg > config model > legacy default sonnet
    if not model:
        if agent_config is not None and agent_config.get("model"):
            model = agent_config["model"]  # type: ignore[assignment]
        else:
            model = "sonnet"

    # Resolve provider (root cause of dispatch-agent-lane-coercion, 20260713-LANECOERCE):
    # --model kimi previously discarded agent_config["provider"] entirely and deliver_via_door
    # silently defaulted provider="claude", spawning a claude-subscription worker for a kimi
    # request with no error and no honored kimi-via-cli-only routing.
    #   1. An explicit --model override always wins — the user's choice must be honored via the
    #      matching provider, not silently re-routed to whatever the agent's config declares.
    #   2. Otherwise trust the agent's own agent_config["provider"] when set (it may legitimately
    #      declare a provider without also pinning a specific model).
    #   3. Otherwise infer from the resolved (possibly default "sonnet") model.
    # A model that maps to no honorable provider hard-errors BEFORE dispatch instead of silently
    # coercing to claude.
    try:
        provider = _resolve_provider(explicit_model, agent_config, model)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    explicit_id = (getattr(args, "dispatch_id", None) or "").strip()
    dispatch_id = explicit_id or f"D-{uuid.uuid4().hex[:8]}"
    try:
        from subprocess_dispatch import deliver_with_recovery  # type: ignore[import]
        from dispatch_bridge import deliver_via_door  # type: ignore[import]
        from retired_dispatch_keys import find_retired_key, refusal_message  # type: ignore[import]
    except ImportError as exc:
        print(
            f"Error: could not import subprocess_dispatch: {exc}\n"
            "Ensure scripts/lib/ exists in the project directory.",
            file=sys.stderr,
        )
        return 1

    # ADR-106: a set retired rollback key refuses before the door takes its claim.
    retired = find_retired_key()
    if retired is not None:
        print(f"Error: {refusal_message(retired)}", file=sys.stderr)
        return 1

    # Preflight (audit high #6): the default lane drives an installed, authenticated `claude` CLI as
    # a subprocess. A missing binary otherwise surfaces only as a bare "status: failed". Scoped to
    # the claude lane — a kimi/codex/gemini/glm dispatch has no dependency on the `claude` binary.
    if provider == "claude" and shutil.which("claude") is None:
        print(
            "Warning: 'claude' CLI not found on PATH. The default dispatch lane drives an installed, "
            "authenticated `claude` CLI as a subprocess.\n"
            "Install + authenticate it (or select a different lane via the model/provider), then "
            "re-run. Run `vnx doctor` to check worker CLIs.",
            file=sys.stderr,
        )

    # OI-1174: --allow-headless / --headless-reason passthrough. Headless is a
    # claude lane and it requires a non-empty reason — the SAME rules dispatch_spec Rule 12
    # enforces at the door. Fail fast here so a half-wired flag can never silently
    # dispatch a non-headless worker instead of the lane the caller asked for.
    allow_headless = getattr(args, "allow_headless", False)
    headless_reason = getattr(args, "headless_reason", None)
    if allow_headless:
        if not (headless_reason or "").strip():
            print(
                "Error: --allow-headless requires --headless-reason (a human-readable "
                "justification for the headless-lane opt-in).",
                file=sys.stderr,
            )
            return 1
        if provider != "claude":
            print(
                f"Error: --allow-headless is only valid for the claude lane, got "
                f"provider {provider!r} (resolved from --model {model!r}).",
                file=sys.stderr,
            )
            return 1

    # OI-1390: --base-ref / --work-ref / --pr-id passthrough — a consumer fix-forward onto an
    # existing PR branch. Staging fills an unset base_ref (stage_origin.resolve_round_base, OI-3575).
    base_ref = getattr(args, "base_ref", None)
    work_ref = getattr(args, "work_ref", None)
    pr_id = getattr(args, "pr_id", None)

    # Derive the project_id from the TARGET project (--project-dir), not the
    # CLI/engine cwd. Without this the door falls back to _resolve_project_id()
    # which reads the engine location (vnx-dev), so a consumer dispatch lands its
    # entire governance state — receipt, report, spec, events, log — in the WRONG
    # store (cross-project audit contamination; sales-copilot -> vnx-dev). The
    # door accepts project_id and prefers it when the caller knows it.
    project_id = _engine.derive_project_id(project_dir)
    claimed = _claim_explicit_id(explicit_id, project_id)
    if claimed is False:
        return 1

    print(f"Dispatching to agent '{agent}' (dispatch_id={dispatch_id}, project_id={project_id}) ...")

    # Route through the single-entry door, the only lane (ADR-106).
    success = deliver_via_door(
        lambda: deliver_with_recovery(
            terminal_id=agent,
            instruction=instruction,
            model=model,
            dispatch_id=dispatch_id,
            role=agent,
        ),
        instruction_text=instruction,
        dispatch_id=dispatch_id,
        target_slot="T1",
        role=agent,
        provider=provider,
        model=model,
        project_id=project_id,
        deadline_seconds=deadline_seconds,
        allow_headless=allow_headless,
        headless_reason=headless_reason,
        base_ref=base_ref,
        work_ref=work_ref,
        pr_id=pr_id,
    )

    _release_claim(claimed)

    status = "done" if success else "failed"
    print(f"dispatch_id : {dispatch_id}")
    print(f"status      : {status}")

    if not success:
        classified_reason = _read_classified_failure_reason(dispatch_id, project_id)
        if classified_reason:
            print(f"\nDispatch failed: {classified_reason}", file=sys.stderr)
        else:
            print(
                "\nDispatch failed. A common cause is a missing or unauthenticated worker CLI. "
                "Run `vnx doctor` to check worker CLIs,\nand see the dispatch log under "
                ".vnx-data/ for the classified failure reason.",
                file=sys.stderr,
            )

    return 0 if success else 1
