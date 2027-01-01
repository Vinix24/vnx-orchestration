"""envelope_adapters_claude.py — codex + claude-subprocess adapters for the
dispatch_envelope module family.

Leaf module: no imports from sibling envelope_* modules or from
dispatch_envelope itself (the facade imports FROM here, never the reverse).
Moved unchanged from dispatch_envelope.py as PR-5 of the dispatch-monolith-split
(dispatch-monolith-split, PR-5 of 6) — see dispatch_envelope.py's module
docstring for the split's seam order.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import builder_guard
import dispatch_cancel
from codex_effort import recorded_effort
from envelope_types import EnvelopeSpec, _AdapterResult

logger = logging.getLogger(__name__)


def _switch_stamps(spec: EnvelopeSpec) -> Dict[str, str]:
    """``VNX_PROJECT_ID`` + ``VNX_WORKER_DISPATCH_ID`` for the worker of ``spec``.

    The project is the one of the store the dispatch belongs to (``spec.state_dir``), so a
    provider-switch decision inside the worker is for the door's project, and the dispatch
    marker makes the ``vnx providers`` write verbs refuse there (provider-schakelaar B).
    """
    import provider_switch

    return provider_switch.worker_env_stamps(spec.dispatch_id, state_dir=spec.state_dir)


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


def _codex_skill_inputs(spec: EnvelopeSpec) -> Dict[str, Any]:
    """The role, state dir and project that ``spawn_codex`` needs to materialise the skill set (ADR-059 decision 13)."""
    try:
        from project_scope import resolve_stamp_project_id

        project_id = resolve_stamp_project_id()
    except Exception:  # vnx-silent-except: an unresolved tenant is reported as no_project_id
        project_id = None
    return {"role": spec.role, "state_dir": spec.state_dir, "project_id": project_id}


class CodexAdapter:
    """Wraps spawn_codex — reuses existing spawn without reimplementation.

    event_writer is not wired in PR-1 (no EventStore setup here); the audit
    stream gap is documented in Open Items and closed in a later PR.
    """

    def run(
        self,
        spec: EnvelopeSpec,
        event_writer: Optional[Callable] = None,
        cwd: Optional[Path] = None,
    ) -> _AdapterResult:
        from provider_spawns.codex_spawn import spawn_codex  # noqa: PLC0415

        try:
            result = spawn_codex(
                prompt=spec.instruction,
                model=spec.model,
                dispatch_id=spec.dispatch_id,
                terminal_id=spec.terminal_id,
                event_writer=event_writer,
                extra_env=_switch_stamps(spec),
                cwd=cwd, total_deadline=float(spec.deadline_seconds),
                **_codex_skill_inputs(spec),
            )
        except BrokenPipeError as exc:
            return _AdapterResult(
                returncode=1,
                completion_text="",
                status="failure",
                error=f"codex spawn BrokenPipeError: {exc}",
            )

        token_usage: Dict[str, int] = {}
        raw_usage = getattr(result, "token_usage", None)
        if isinstance(raw_usage, dict):
            token_usage = {
                "input": int(
                    raw_usage.get("input_tokens", raw_usage.get("input", 0)) or 0
                ),
                "output": int(
                    raw_usage.get("output_tokens", raw_usage.get("output", 0)) or 0
                ),
                "cache_hit": int(
                    raw_usage.get(
                        "cache_read_tokens", raw_usage.get("cache_hit", 0)
                    ) or 0
                ),
            }

        if result.error:
            return _AdapterResult(
                returncode=result.returncode,
                completion_text=(result.completion_text or ""),
                status="failure",
                token_usage=token_usage,
                error=result.error,
                event_writer_failures=result.event_writer_failures,
                model=spec.model, reasoning_effort=recorded_effort(result),
            )
        if result.timed_out:
            return _AdapterResult(
                returncode=result.returncode,
                completion_text=(result.completion_text or ""),
                status="timeout",
                token_usage=token_usage,
                timed_out=True,
                event_writer_failures=result.event_writer_failures,
                model=spec.model, reasoning_effort=recorded_effort(result),
            )
        status = "success" if result.returncode == 0 else "failure"
        return _AdapterResult(
            returncode=result.returncode,
            completion_text=(result.completion_text or ""),
            status=status,
            token_usage=token_usage,
            event_writer_failures=result.event_writer_failures,
            model=spec.model, reasoning_effort=recorded_effort(result),
        )


def _report_block(spec: EnvelopeSpec) -> str:
    base = f".vnx/report/{spec.dispatch_id}"
    return (f"\n\n## Report location (overrides any other report path above)\n"
            f"Write your report to `{base}.md` and the junit file to `{base}.junit.xml`, relative to your "
            "working directory. The sandbox refuses the unified_reports store. Leave both files uncommitted.\n")


CLAUDE_TMPDIR_ENV = "CLAUDE_CODE_TMPDIR"  # Claude Code's own temp dir
PYTEST_TEMPROOT_ENV = "PYTEST_DEBUG_TEMPROOT"  # pytest reads it before tempfile.gettempdir() for tmp_path
CLAUDE_ENV_FILE_ENV = "CLAUDE_ENV_FILE"  # Claude Code runs this file before every shell command


def _claude_tmp_env(extra_env: Dict[str, str], *, seat: bool, dispatch_id: str, state_dir: Path) -> Dict[str, str]:
    """SV-4d (OI-3344): point every temp dir of a claude spawn at the dispatch TMPDIR; ``{}`` when unset.

    The sandbox gives tool commands ``TMPDIR=/tmp/claude-<uid>`` whatever ``TMPDIR`` or
    ``CLAUDE_CODE_TMPDIR`` (Claude Code's own temp dir) says. Only ``CLAUDE_ENV_FILE`` moves it: Claude
    Code runs that file inside the sandbox before each command (OI-3506, measured 2026-12-28, ADR-100
    M1). ``PYTEST_DEBUG_TEMPROOT`` moves pytest's ``tmp_path`` trees also without that file (SV-4e r1).
    A panel seat (``seat=True``, an explicit write list) gets nothing: its write boundary is its
    scratch dir alone, and Claude Code adds its own temp dir to the sandbox write list, which would
    widen that boundary to the dispatch TMPDIR. A claude gate seat sandboxes with the builder
    boundary, which holds its dispatch TMPDIR, so it calls this with ``seat=False`` (SV-4e).
    """
    import worktree_location

    tmp = extra_env.get(worktree_location.TMPDIR_ENV)
    if not tmp or seat:
        return {}
    env = {CLAUDE_TMPDIR_ENV: tmp, PYTEST_TEMPROOT_ENV: tmp}
    env_file = worktree_location.write_command_env(dispatch_id, state_dir, tmp)
    return {**env, CLAUDE_ENV_FILE_ENV: str(env_file)} if env_file else env


def _worker_extra_env(spec: EnvelopeSpec, cwd: Optional[Path] = None, *, report_in_worktree: bool = False,
                      seat: bool = False) -> Dict[str, str]:
    """The env the claude worker gets on top of the scrubbed ambient one."""
    # A-bis-2: the headless lane never exported VNX_DATA_DIR into the
    # worker's own shell, so a worker guessing "$VNX_DATA_DIR/unified_reports/
    # <id>.md" (base_worker.md) resolved it wherever its cwd happened to
    # land — often not the central store GOVERN reads back from (measured
    # 2026-09-06: reports orphaned in a repo-local .vnx-data instead of the
    # central one). VNX_REPORT_PATH gives the worker the exact absolute
    # file to write, no guessing required; VNX_DATA_DIR/_EXPLICIT mirror
    # the two-key contract other lanes already export (plan_gate_panel.py).
    _report_path = Path(spec.data_dir) / "unified_reports" / f"{spec.dispatch_id}.md"
    if report_in_worktree and cwd is not None:  # ADR-100: a dispatch builder writes in its worktree, the lane collects
        _report_path = Path(cwd) / ".vnx" / "report" / f"{spec.dispatch_id}.md"
    extra_env = {
        **_switch_stamps(spec),
        "VNX_DATA_DIR": str(spec.data_dir),
        "VNX_DATA_DIR_EXPLICIT": "1",
        "VNX_REPORT_PATH": str(_report_path),
    }

    # OI-1886: the tmux lane's VNX_WORKER_ROLE / VNX_DISPATCH_PATHS export
    # (TmuxInteractiveDispatch._spawn_session) was removed with the tmux lane
    # itself (#1868) and never replaced here, so a headless dispatch declaring
    # dispatch_paths was never actually narrowed by the PreToolUse worker-scope
    # hook — only the role's coarse file_write_scope applied. Mirrors
    # provider_dispatch._worker_role_env via the same shared setters.
    from dispatch_identity import normalize_role  # noqa: PLC0415
    from worker_permissions import dispatch_paths_env_value  # noqa: PLC0415

    _resolved_role = normalize_role(spec.role)
    if _resolved_role:
        extra_env["VNX_WORKER_ROLE"] = _resolved_role
    _dp_env = dispatch_paths_env_value(spec.dispatch_paths)
    if _dp_env is not None:
        extra_env["VNX_DISPATCH_PATHS"] = _dp_env
    import worktree_location  # SV-4: the dispatch TMPDIR, made before the spawn; {} when the key is unset
    extra_env.update(worktree_location.dispatch_tmp_env(spec.dispatch_id, extra_env.get("VNX_PROJECT_ID")))
    extra_env.update(_claude_tmp_env(extra_env, seat=seat, dispatch_id=spec.dispatch_id, state_dir=spec.state_dir))
    return extra_env


def _materialize_shadow_skills(spec: EnvelopeSpec, cwd: Optional[Path]) -> None:
    """Agent-layout step before the spawn: the shadow copy or the native claude copy.

    The mode comes from ``agent_layout.layout_mode()`` (``off`` does nothing). Fail-open:
    any miss or exception logs one WARNING and the spawn starts as it would without it.
    """
    from dispatch_identity import normalize_role

    try:
        import agent_layout

        mode = agent_layout.layout_mode()
        if mode == "off":
            return
        project_id = None
        try:
            from project_scope import resolve_stamp_project_id

            project_id = resolve_stamp_project_id()
        except Exception:  # vnx-silent-except: an unresolved tenant is reported as no_project_id
            project_id = None
        from agent_skill_materialize import materialize_skill_set

        materialize_skill_set(
            normalize_role(spec.role), worktree=cwd, provider="claude", mode=mode,
            dispatch_id=spec.dispatch_id, state_dir=spec.state_dir, project_id=project_id,
        )
    except Exception as exc:  # fail-open: the materialisation never stops a dispatch
        logger.warning("agent skill materialisation for role %r: %s", spec.role, type(exc).__name__)


_SETTING_LEVELS = {"user", "project", "local"}
_SETTING_KEY = "VNX_BUILDER_SETTING_SOURCES"


def _setting_sources() -> List[str]:
    import config_registry
    import config_runtime

    config_runtime.autowire()
    raw, _src = config_registry.resolve_with_source(_SETTING_KEY)
    items = [p.strip() for p in str(raw or "").split(",") if p.strip()]
    if items and len(set(items)) == len(items) and set(items) <= _SETTING_LEVELS:
        return items
    logger.warning("%s: invalid value %r, using project,local", _SETTING_KEY, raw)
    return ["project", "local"]


def _memory_excludes() -> List[str]:
    """``claudeMdExcludes`` entries for the user-level CLAUDE.md and rules.

    A worktree lives under ``$HOME``, so the CLI's walk-up from the working directory reads
    ``~/.claude/CLAUDE.md`` and ``~/.claude/rules/*.md`` as project memory whatever
    ``--setting-sources`` says (claude-code#87590). Both the home ``.claude`` and the config
    dir in use are listed, each also in its ``resolve()`` form (symlinked config dirs).
    """
    dirs = [Path.home() / ".claude"]
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg:
        dirs.append(Path(cfg))
    found = set()
    for d in dirs:
        for base in (str(d), str(d.resolve())):
            found.update((base + "/CLAUDE.md", base + "/rules/**"))
    return sorted(found)


def _carried_user_settings() -> List[str]:
    """``--settings`` JSON: ``cleanupPeriodDays`` from the user file plus the memory excludes.

    ``effortLevel`` is deliberately not carried: Opus 5.5 and later models ignore that user
    key and start at their own default, and ``--effort`` would raise the builder above it.
    """
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    path = Path(cfg) / "settings.json"
    settings: Dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("user settings is not a JSON object")
        days = data.get("cleanupPeriodDays")
        if isinstance(days, int) and not isinstance(days, bool):
            settings["cleanupPeriodDays"] = days
    settings["claudeMdExcludes"] = _memory_excludes()
    return ["--settings", json.dumps(settings, sort_keys=True)]


def _builder_cli_args() -> List[str]:
    try:
        sources = _setting_sources()
        if set(sources) == _SETTING_LEVELS:
            return []
        carried = [] if "user" in sources else _carried_user_settings()
        return ["--setting-sources", ",".join(sources)] + carried
    except Exception as exc:  # fail to today's posture: a spawn never fails on this helper
        logger.warning("%s: %s: %s, builder keeps the user level", _SETTING_KEY, type(exc).__name__, exc)
        return []


_NO_SKILL_LISTING_FLAG = "--disable-slash-commands"
_NO_AUTO_MEMORY_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"


def _skill_listing_args() -> List[str]:
    """``--disable-slash-commands`` unless the agent layout is ``on`` (native skill discovery).

    The role skill body reaches the builder through the prompt prefix, not this listing.
    Fail-open: a layout mode that cannot be read counts as not ``on``, so the flag is added.
    """
    try:
        import agent_layout

        if agent_layout.layout_mode() == agent_layout.MODE_ON:
            return []
    except Exception as exc:  # fail-open: an unreadable mode must not stop the spawn
        logger.warning("agent layout mode unreadable (%s), skill listing disabled", type(exc).__name__)
    return [_NO_SKILL_LISTING_FLAG]


def _stopped_by_lane(result: Any, cancel_request: Optional[Callable], guard: Any) -> Dict[str, Any]:
    """The result fields of a run the lane itself stopped, on a cancel or on a proven stall (ADR-112); else ``{}``."""
    if cancel_request and result.cancelled:
        return {"error": dispatch_cancel.error_text(result.cancelled), "cancelled": result.cancelled}
    if guard is not None and result.stalled:
        return {"error": builder_guard.stall_text(result.stalled), "stalled": result.stalled}
    return {}


class ClaudeSubprocessAdapter:
    """Wraps spawn_claude — reuses existing spawn without reimplementation.

    Maps ClaudeSpawnResult fields to _AdapterResult for the envelope GOVERN
    phase.  Worker reports remain the primary audit artifact; completion_text
    is now also captured from spawn_claude for benchmark and utility callers
    that need the model's raw text output.

    event_writer is not wired in PR-2 (SubprocessAdapter handles EventStore
    internally); the audit stream gap is documented in Open Items.
    """

    def run(
        self,
        spec: EnvelopeSpec,
        event_writer: Optional[Callable] = None, cancel_request: Optional[Callable] = None, guard: Optional["builder_guard.BuilderGuard"] = None,  # ADR-112: both from the build lane only, never made here; without a guard both clocks stay
        cwd: Optional[Path] = None, on_spawn: Optional[Callable[[int], None]] = None,
        report_in_worktree: bool = False,  # only a dispatch worktree is collected; panel/review seats keep the store path
        sandbox_allow_write: Optional[Sequence[Path]] = None,  # a panel seat: the sandbox writes exactly these paths (its report scratch dir)
    ) -> _AdapterResult:
        from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS  # noqa: PLC0415
        from provider_spawns.claude_spawn import spawn_claude  # noqa: PLC0415

        extra_env = _worker_extra_env(spec, cwd, report_in_worktree=report_in_worktree, seat=bool(sandbox_allow_write))
        if sandbox_allow_write:  # the seat's report is written in its scratch dir; the lane collects it
            extra_env["VNX_REPORT_PATH"] = str(Path(sandbox_allow_write[0]) / f"{spec.dispatch_id}.md")
        extra_env[_NO_AUTO_MEMORY_ENV] = "1"  # a builder has no use for the T0's auto-memory index
        _materialize_shadow_skills(spec, cwd)
        cli_args = _builder_cli_args() + _skill_listing_args()

        try:
            result = spawn_claude(
                prompt=spec.instruction + (_report_block(spec) if report_in_worktree else ""),
                model=spec.model,
                dispatch_id=spec.dispatch_id,
                terminal_id=spec.terminal_id,
                event_writer=event_writer,
                cwd=cwd,
                # OI-865: the plan's explicit per-dispatch opt-in reaches the
                # scope args — True keeps the ambient MCP config, False (the
                # default) is today's force-empty scoped posture.
                role=spec.role, requires_mcp=spec.requires_mcp,
                total_deadline=float(spec.deadline_seconds),
                scrub_env_keys=DEFAULT_SCRUB_KEY_PATTERNS,
                # K-4c (ADR-045 §5): hands the caller the child's pid the moment
                # claude actually spawned, so it can record start-time evidence.
                extra_env=extra_env, on_spawn=on_spawn,
                extra_cli_args=cli_args or None, **({"cancel_request": cancel_request} if cancel_request else {}), **({"guard": guard} if guard is not None else {}),
                sandbox=report_in_worktree or bool(sandbox_allow_write),  # a builder sandboxes with its worktree report path, a seat with an explicit write boundary
                **({"sandbox_allow_write": list(sandbox_allow_write)} if sandbox_allow_write else {}),
            )
        except BrokenPipeError as exc:
            return _AdapterResult(
                returncode=1,
                completion_text="",
                status="failure",
                error=f"claude spawn BrokenPipeError: {exc}",
            )

        token_usage: Dict[str, int] = {}
        raw_usage = result.token_usage
        if isinstance(raw_usage, dict) and raw_usage:
            token_usage = {
                "input": int(raw_usage.get("input_tokens", 0) or 0),
                "output": int(raw_usage.get("output_tokens", 0) or 0),
                "cache_hit": int(
                    raw_usage.get("cache_read_input_tokens", 0) or 0
                ),
                "cache_write": int(raw_usage.get("cache_creation_input_tokens", 0) or 0),
            }
        refused = getattr(result, "spawn_refused", None)
        common = {
            "returncode": result.returncode,
            "completion_text": result.completion_text or "",
            "token_usage": token_usage,
            "session_id": result.session_id,
            "model_resolved": getattr(result, "model_resolved", None),
            "model": getattr(result, "model", None) or spec.model,
            # ADR-043: no claude process started; GOVERN books a zero cost-ledger line.
            "spawn_refused": refused if isinstance(refused, str) else None,
        }

        if stopped := _stopped_by_lane(result, cancel_request, guard):
            return _AdapterResult(status="failure", **stopped, **common)
        if error := result.error or common["spawn_refused"]:  # a refused start has no error of its own; the receipt names it
            return _AdapterResult(status="failure", error=error, **common)
        if result.timed_out:
            return _AdapterResult(status="timeout", timed_out=True, **common)
        if result.stopped_early:
            return _AdapterResult(status="success", **common)
        return _AdapterResult(status="success" if result.returncode == 0 else "failure", **common)
