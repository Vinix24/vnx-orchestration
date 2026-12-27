"""skill_context — lane-neutral worker prompt-context injection (canonical home).

Shared, lane-neutral implementation of worker prompt-context assembly used by
every dispatch lane without any lane importing from another lane's internal
package. The functions here were moved from
``subprocess_dispatch_internals/skill_injection.py``; that module is now a thin
compat re-export of this one, so existing imports and test patches at the old
path keep resolving.

Layers:
  - _inject_skill_context        — role context + intelligence + full assembly
  - _inject_permission_profile   — permission-profile preamble
  - _build_intelligence_section  — intelligence items (delegates to
                                   intelligence_injection.fetch_intelligence_section)
  - legacy CLAUDE.md resolution (agents/, then terminal) + PromptAssembler path

Project-root and state-dir lookups resolve via the ``subprocess_dispatch``
facade namespace (deferred imports inside the functions) so test monkeypatches
at the facade keep intercepting — see the per-function docstrings.
"""

from __future__ import annotations

import logging
import os
import stat
from dataclasses import replace
from pathlib import Path

import report_body_contract
from worker_footer import with_footer as _with_worker_footer
from fail_closed_evidence import (
    FailClosedBlockError,
    with_block as _with_fail_closed_block,
)

logger = logging.getLogger(__name__)


def _inject_permission_profile(terminal_id: str, role: str | None, instruction: str) -> str:
    """Prepend permission preamble to instruction if a profile exists for role.

    Resolves the terminal's expected role from terminal_assignments when role
    is None.  Logs a warning on role/terminal mismatch.  Returns instruction
    unchanged when no profile is found or worker_permissions cannot be loaded.
    """
    try:
        from worker_permissions import (
            load_permissions,
            generate_permission_preamble,
            validate_dispatch_permissions,
        )
    except ImportError:
        logger.debug("_inject_permission_profile: worker_permissions not available, skipping")
        return instruction

    effective_role = _resolve_effective_role(terminal_id, role)
    if not effective_role:
        return instruction

    warnings = validate_dispatch_permissions(
        {"terminal": terminal_id, "role": effective_role}
    )
    for w in warnings:
        logger.warning(w)

    profile = load_permissions(effective_role)
    if not profile.allowed_tools and not profile.denied_tools and not profile.bash_deny_patterns:
        logger.debug("_inject_permission_profile: empty profile for role '%s', skipping preamble", effective_role)
        return instruction

    preamble = generate_permission_preamble(profile)
    logger.info(
        "Permission profile applied: terminal=%s role=%s allowed=%s denied=%s",
        terminal_id, effective_role,
        profile.allowed_tools,
        profile.denied_tools,
    )
    return f"{preamble}\n---\n\n{instruction}"


def _resolve_effective_role(terminal_id: str, role: str | None) -> str | None:
    """Resolve effective role from terminal_assignments when role is None.

    Uses the project-override-first path resolution from worker_permissions so
    central-install and embedded installs both find the project's customised
    worker_permissions.yaml rather than the immutable VNX_HOME template.
    """
    if role:
        return role
    try:
        from worker_permissions import _resolve_permissions_yaml  # noqa: PLC0415
        yaml_path = _resolve_permissions_yaml()
        import yaml  # noqa: PLC0415
        data = yaml.safe_load(yaml_path.read_text()) or {}
        return data.get("terminal_assignments", {}).get(terminal_id)
    except Exception as exc:
        logger.debug("_inject_permission_profile: could not resolve role for %s: %s", terminal_id, exc)
        return None


def _build_intelligence_section(
    dispatch_id: str,
    role: str | None,
    *,
    dispatch_paths: "list[str] | None" = None,
    instruction_text: str | None = None,
    pr_id: str | None = None,
) -> str:
    """Return formatted intelligence items as markdown, or empty string (best-effort).

    Delegates to intelligence_injection.fetch_intelligence_section so the same
    logic serves all provider paths (codex/gemini/litellm/kimi) via
    provider_dispatch.py.

    _default_state_dir is fetched via subprocess_dispatch namespace so test
    monkeypatches at the facade honour this call site unchanged.

    dispatch_paths, instruction_text, pr_id are forwarded to selector.select() so
    W5 item classes (adr_relevant, code_anchor, operator_memory, schema_section,
    prior_round_finding) can fire in production dispatches.
    """
    try:
        from intelligence_injection import fetch_intelligence_section  # noqa: PLC0415
    except ImportError as exc:
        logger.warning("intelligence injection failed (%s); proceeding without", exc)
        return ""
    # Look up _default_state_dir via subprocess_dispatch namespace so test
    # monkeypatches at the facade ("subprocess_dispatch._default_state_dir")
    # are honoured when this helper is called directly by tests.
    import subprocess_dispatch as _sd
    state_dir = _sd._default_state_dir()
    return fetch_intelligence_section(
        dispatch_id=dispatch_id,
        role=role,
        state_dir=state_dir,
        pr_id=pr_id,
        dispatch_paths=dispatch_paths,
        instruction_text=instruction_text,
    )


_PROJECT_TEXT_LIMIT = 12_000
_PROJECT_TEXT_HEAD = (
    "\n\n---\n\n## Project rules for this role\n\nThe central rules on reports, tests and "
    "secrets stay in force; on a conflict with the text below those win.\n\n"
)


class ProjectRoleTextError(FailClosedBlockError):
    """A project role text exists but cannot be used; every lane refuses the dispatch on it."""


def project_role_text(role: str | None) -> "tuple[str, str]":
    """``(prompt block, note)`` for the role text of the consumer project.

    No file, no role or a reviewer role gives ``("", "")``. A switched-off project text
    gives an empty block and a note saying so. Raises ProjectRoleTextError.
    """
    from reviewer_roles import enrichment_allowed  # noqa: PLC0415

    role = (role or "").strip()
    if not role or not enrichment_allowed(role):
        return "", ""
    try:
        from dispatch_worktree_isolation import resolve_consumer_project_root  # noqa: PLC0415
        from role_application import _validate_slug  # noqa: PLC0415

        _validate_slug(role, "role")
        root = resolve_consumer_project_root()
        # Not scripts/lib as the mark of the fabric: a project may carry a copy of it.
        fabric = (root / "vnx_cli" / "_reexec.py").is_file()
        path = (root / "scripts" / "lib" / "prompts" / "roles" / f"{role}.fabric.md" if fabric
                else root / "agents" / role / "CLAUDE.md")
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return "", ""
        if not fabric:
            on, why = _project_text_switch()
            if not on:
                return "", f"a project role text exists and is {why}: {path}"
        text = _read_project_text(path, root).strip()
    except (OSError, ValueError) as exc:
        raise ProjectRoleTextError(f"project_role_text_refused: role={role!r}: {exc}") from exc
    return (f"{_PROJECT_TEXT_HEAD}{text}" if text else ""), ""


def _read_project_text(path: Path, root: Path) -> str:
    """The text of *path*; ValueError/OSError when it may not or cannot be read whole."""
    real = path.resolve(strict=True)
    if not real.is_relative_to(root.resolve()):
        raise ValueError(f"{path} is a symlink that leaves the project")
    if not stat.S_ISREG(real.stat().st_mode):
        raise ValueError(f"{path} is not a regular file")
    with real.open("rb") as handle:
        raw = handle.read(_PROJECT_TEXT_LIMIT * 4 + 1)
    if len(raw) > _PROJECT_TEXT_LIMIT * 4 or len(text := raw.decode("utf-8")) > _PROJECT_TEXT_LIMIT:
        raise ValueError(f"{path} is larger than {_PROJECT_TEXT_LIMIT} characters")
    return text


def _project_text_switch() -> "tuple[bool, str]":
    """``(on, why not)`` for VNX_PROJECT_ROLE_TEXT; a setting that cannot be read is off."""
    import config_registry  # noqa: PLC0415
    import config_runtime  # noqa: PLC0415

    wired = config_runtime.autowire()
    resolver, project_id = (config_runtime.strict_resolver() if wired else None) or (None, None)
    value, source = config_registry.resolve_with_source(
        "VNX_PROJECT_ROLE_TEXT", project_id, resolver, strict_resolver=True)
    unwired_error = not wired and config_runtime.wire_status().cause == "resolver_failed"
    if source in config_registry.ERROR_SOURCES or unwired_error:
        logger.warning("VNX_PROJECT_ROLE_TEXT is unreadable (%s); counted as off", source)
        return False, "switched off because VNX_PROJECT_ROLE_TEXT is unreadable"
    on = str(value).strip().lower() in ("1", "true", "yes", "on")
    return on, "" if on else "switched off (VNX_PROJECT_ROLE_TEXT)"


def _role_body(
    terminal_id: str, instruction: str, role: str | None, dispatch_metadata: "dict | None",
    intelligence_section: str, dispatch_id: str,
) -> str:
    """Role text, then the project's own rules for the role, then the instruction."""
    rules, _ = project_role_text(role)
    assembled = _try_prompt_assembler(
        terminal_id, instruction, role, dispatch_metadata, intelligence_section, rules,
    )
    if assembled is None:
        assembled = _legacy_claude_md_resolution(
            terminal_id, instruction, role, intelligence_section, dispatch_id, rules,
        )
    return assembled


def _inject_skill_context(
    terminal_id: str,
    instruction: str,
    role: str | None = None,
    dispatch_metadata: "dict | None" = None,
) -> str:
    """Compose layered user message context for headless dispatch.

    Uses PromptAssembler (3-layer architecture) when available, with fallback
    to the legacy CLAUDE.md resolution for backward compatibility.

    Layer architecture (PromptAssembler path):
      Layer 1 — Base worker context (universal rules, report format)
      Layer 2 — Role context (capabilities, permissions for the role)
      Layer 3 — Dispatch payload (passed through as instruction)

    Legacy fallback (2-tier CLAUDE.md resolution):
      1. agents/{role}/CLAUDE.md        — project-level agent override
      2. .claude/terminals/{terminal}/CLAUDE.md — terminal fallback

    The old middle tier, ``.claude/skills/{role}/CLAUDE.md``, is gone (RS-4,
    ADR-048): a skill folder holds ``SKILL.md``, so that tier resolved 0 of 38,380
    receipts. A skill now arrives through the spec's ``skill`` field (below).

    RS-2 (ADR-048): when ``dispatch_metadata["skill"]`` names a skill the spec
    bound, its body is prepended to the assembled prompt (before the role block)
    by ``_build_skill_prefix_for``. A reviewer role returns before that, so a
    reviewer never receives the skill.

    Args:
        terminal_id:       Terminal identifier (e.g. "T1").
        instruction:       Raw dispatch instruction text.
        role:              Agent role (e.g. "backend-developer").
        dispatch_metadata: Optional metadata dict forwarded to PromptAssembler
                           for L3 enrichments (dispatch_id, gate, pr, track, model,
                           intelligence, historical).  Merged with terminal+role.

    Returns the full pipe_input string ready for `claude -p`.
    """
    from reviewer_roles import enrichment_allowed
    if not enrichment_allowed(role):
        # D1 (OI-1444): review-gate / plan-reviewer get NO repo-map, NO skill/role
        # CLAUDE.md, NO intelligence/patterns — an enriched reviewer is not
        # independent, and it contaminates any later measurement of injection's
        # effect. The raw instruction (the gate's own review instruction, diff/plan,
        # and verdict contract) and the report-body-contract directive are the only
        # things a reviewer prompt carries.
        logger.info(
            "_inject_skill_context: role=%s is a reviewer role — enrichment suppressed (D1)",
            role,
        )
        return _with_report_directive(instruction, dispatch_metadata)

    # Gather intelligence before assembling prompt (best-effort).  Looked up via
    # subprocess_dispatch namespace so test patches at the facade are honoured.
    import subprocess_dispatch as _sd
    _dispatch_id = (dispatch_metadata or {}).get("dispatch_id") or ""
    _dispatch_paths = (dispatch_metadata or {}).get("dispatch_paths") or []
    _instruction_text = instruction
    _pr_id = (dispatch_metadata or {}).get("pr_id") or (dispatch_metadata or {}).get("pr")
    intelligence_section = _sd._build_intelligence_section(
        _dispatch_id, role,
        dispatch_paths=_dispatch_paths,
        instruction_text=_instruction_text,
        pr_id=_pr_id,
    )

    assembled = _role_body(
        terminal_id, instruction, role, dispatch_metadata, intelligence_section, _dispatch_id,
    )
    # RS-2 (ADR-048): a skill the spec bound is prepended BEFORE the assembled
    # role/instruction body — one seam for every lane. No skill key = unchanged.
    skill_prefix = _build_skill_prefix_for(dispatch_metadata)
    if skill_prefix:
        assembled = f"{skill_prefix}{assembled}"
    return _with_report_directive(assembled, dispatch_metadata)


def _build_skill_prefix_for(dispatch_metadata: "dict | None") -> str:
    """Return the skill-content prefix for ``dispatch_metadata["skill"]``, or ''.

    Resolved against the checkout this install runs from — the same
    ``subprocess_dispatch.__file__`` walk the legacy role resolution uses — via
    ``skill_prefix.resolve_skill_dir``, the ONE existence resolver staging and the
    door's compile_plan rule also use. That resolver validates the slug, so a
    skill reaches here either as an unknown folder or as an invalid slug (an
    absolute path, ``..``, ``a/b``) — neither is a delivery failure: log one
    WARNING naming the slug and continue. A reviewer role never reaches this
    helper.
    """
    slug = ((dispatch_metadata or {}).get("skill") or "").strip()
    if not slug:
        return ""
    import subprocess_dispatch as _sd
    from skill_prefix import build_skill_prefix, resolve_skill_dir  # noqa: PLC0415

    project_root = _sd.Path(_sd.__file__).resolve().parents[2]
    folder = resolve_skill_dir(project_root, slug)
    if folder is None:
        logger.warning(
            "_inject_skill_context: skill %r is not a valid slug or no longer resolves "
            "under %s — continuing without it (the refusal belongs to staging and the "
            "door)", slug, project_root,
        )
        return ""
    return build_skill_prefix([slug], folder.parent)


def _with_report_directive(body: str, dispatch_metadata: "dict | None") -> str:
    """Close *body* with the report-body-contract directive (OI-1850).

    This is the seam every lane's worker prompt passes through (headless
    envelope, provider lanes, the terminal-pinned subprocess lane), so the
    directive reaches every worker whichever role source produced the body.
    The fabric prompt names no report headings of its own; the directive, read
    from the constant the validator checks, is the only place they are stated.

    Skipped without a dispatch id (a report contract belongs to one dispatch)
    and when the caller places the directive itself:
    ``dispatch_metadata["report_directive"] = False`` (dispatch_prepare.prepare).
    ``with_directive`` is idempotent, so a body that already carries the
    directive is never given a second one.
    """
    meta = dispatch_metadata or {}
    dispatch_id = meta.get("dispatch_id") or ""
    if not dispatch_id or meta.get("report_directive") is False:
        return body
    return report_body_contract.with_directive(
        body,
        dispatch_id,
        pr_id=meta.get("pr_id") or meta.get("pr"),
        model=meta.get("model"),
        provider=meta.get("provider"),
    )


def _has_prompt_assembler_role(role: str | None) -> bool:
    """True when PromptAssembler has a role prompt for *role*.

    PromptAssembler's L2 reads ``scripts/lib/prompts/roles/<role>.md`` and falls
    back to base_worker.md when the file is missing — so two distinct roles
    WITHOUT a prompt file (e.g. quality-engineer vs system-architect) would
    otherwise receive byte-identical context.
    """
    if not role:
        return False
    # This module lives in scripts/lib (one level above the old
    # subprocess_dispatch_internals home), so the prompts dir is parent/…,
    # not parent.parent/….
    return (Path(__file__).resolve().parent / "prompts" / "roles" / f"{role}.md").exists()


def _has_legacy_role_source(role: str | None) -> bool:
    """True when the legacy resolution has a ROLE-SPECIFIC source (agents/).

    Terminal fallback is deliberately excluded: it is generic per terminal, not
    role context. Only role-specific sources decide the routing below. The
    ``.claude/skills/{role}/CLAUDE.md`` probe this used to carry was dead for the
    same reason the candidate was (RS-4, ADR-048): a skill folder holds SKILL.md.
    """
    if not role:
        return False
    import subprocess_dispatch as _sd
    root = _sd.Path(_sd.__file__).resolve().parents[2]
    return (root / "agents" / role / "CLAUDE.md").exists()


def _try_prompt_assembler(
    terminal_id: str,
    instruction: str,
    role: str | None,
    dispatch_metadata: "dict | None",
    intelligence_section: str,
    project_rules: str = "",
) -> str | None:
    """Attempt PromptAssembler path; return assembled pipe_input or None on failure.

    Dispatch-20260801-w10 routing fix: when the role has a project-level
    agents source but NO PromptAssembler role prompt, return None to route
    through the legacy resolution. PromptAssembler would otherwise
    silently substitute base_worker.md as L2, so a dispatch with
    ``role=quality-engineer`` got the exact same context as one with
    ``role=system-architect``. Roles WITH a prompt file (backend-developer,
    test-engineer, ...) keep using PromptAssembler unchanged.
    """
    if _has_prompt_assembler_role(role) is False and _has_legacy_role_source(role):
        logger.info(
            "_inject_skill_context: role=%s has no PromptAssembler prompt but has a "
            "legacy role source — using legacy resolution so agents/{role}/CLAUDE.md reaches the worker",
            role,
        )
        return None
    try:
        from prompt_assembler import PromptAssembler  # noqa: PLC0415
        assembler = PromptAssembler()
        meta = dict(dispatch_metadata or {})
        meta.setdefault("role", role or "")
        meta.setdefault("terminal", terminal_id)
        if intelligence_section:
            meta.setdefault("intelligence", intelligence_section)
        assembled = assembler.assemble(
            dispatch_metadata=meta,
            instruction=instruction,
        )
        logger.info(
            "_inject_skill_context: assembler path — role=%s L1=%d L2=%d L3=%d chars",
            assembled.metadata.get("role"),
            assembled.metadata.get("layer1_chars", 0),
            assembled.metadata.get("layer2_chars", 0),
            assembled.metadata.get("layer3_chars", 0),
        )
        return replace(assembled, context=assembled.context + project_rules).to_pipe_input()
    except FailClosedBlockError:
        # OI-2318: the shared block is missing from this install. Falling back
        # to the legacy route here would only re-raise the same error (or, with
        # no role source, ship a build worker without the rule); fail hard now.
        raise
    except Exception as exc:
        logger.warning(
            "_inject_skill_context: PromptAssembler failed (%s) — falling back to legacy CLAUDE.md resolution",
            exc,
        )
        return None


def _legacy_claude_md_resolution(
    terminal_id: str,
    instruction: str,
    role: str | None,
    intelligence_section: str,
    dispatch_id: str = "",
    project_rules: str = "",
) -> str:
    """Legacy CLAUDE.md resolution fallback (agents/, then the terminal file).

    Resolves project root via the facade's ``__file__`` (same pattern as
    ``_resolve_agent_cwd``) so tests that patch ``subprocess_dispatch.__file__``
    can intercept the resolution (test_skill_context_injection).
    """
    import subprocess_dispatch as _sd
    project_root = _sd.Path(_sd.__file__).resolve().parents[2]

    candidates: list[Path] = []
    # RS-4 (ADR-048): the ``.claude/skills/{role}/CLAUDE.md`` candidate used to sit
    # between these two — a skill folder holds SKILL.md, so it never matched (0 of
    # 38,380 receipts). A skill arrives through the spec's ``skill`` field.
    if role:
        candidates.append(project_root / "agents" / role / "CLAUDE.md")
    candidates.append(project_root / ".claude" / "terminals" / terminal_id / "CLAUDE.md")

    body: str | None = None
    for path in candidates:
        if path.exists():
            context = path.read_text()
            report_body_contract.warn_on_divergent_headings(context, str(path))
            context += project_rules
            if intelligence_section:
                body = (
                    f"{context}\n\n---\n\n"
                    f"## Relevant Intelligence (from past dispatches)\n\n"
                    f"{intelligence_section}\n"
                    f"---\n\nDISPATCH INSTRUCTION:\n\n{instruction}"
                )
            else:
                body = f"{context}\n\n---\n\nDISPATCH INSTRUCTION:\n\n{instruction}"
            break

    if body is None:
        if intelligence_section:
            body = (
                f"## Relevant Intelligence (from past dispatches)\n\n"
                f"{intelligence_section}\n"
                f"---\n\nDISPATCH INSTRUCTION:\n\n{instruction}"
            )
        else:
            body = instruction
        if project_rules:
            gap = "\n\n" if intelligence_section else "\n\n---\n\nDISPATCH INSTRUCTION:\n\n"
            body = f"{project_rules.removeprefix(chr(10) * 2 + '---' + chr(10) * 2)}{gap}{body}"

    # OI-2318: applied on EVERY return path, not only when a CLAUDE.md was
    # found. Otherwise an assembler failure plus a missing role source would
    # ship a build-role prompt with no block at all.
    body = _with_fail_closed_block(body, role)
    # Same role gate as the block above: is_build_role decides inside with_footer.
    return _with_worker_footer(body, role, dispatch_id)


def _resolve_agent_cwd(role: str | None) -> Path | None:
    """Return agents/{role}/ as Path if the directory exists, else None.

    Resolves project root via the facade's ``__file__`` and ``Path`` so tests
    that patch ``subprocess_dispatch.Path`` can intercept the resolution
    (test_subprocess_dispatch_f34.TestDeliverCwdPropagation).
    """
    if not role:
        return None
    import subprocess_dispatch as _sd
    candidate = _sd.Path(_sd.__file__).resolve().parents[2] / "agents" / role
    return candidate if candidate.is_dir() else None


def _load_agent_profile(config_path: Path) -> str:
    """Load governance_profile from agent config.yaml.

    Uses a simple line-scan so no yaml dependency is required.
    Returns 'default' when the key is absent or the file cannot be read.
    """
    try:
        for line in config_path.read_text().splitlines():
            line = line.strip()
            if line.startswith("governance_profile:"):
                return line.split(":", 1)[1].strip()
    except Exception as _exc:
        logger.warning("Failed to read agent config %s: %s", config_path, _exc)
    return "default"
