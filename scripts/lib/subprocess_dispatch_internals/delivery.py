"""delivery — deliver_via_subprocess + phase helpers.

Cross-module helpers (``_inject_skill_context``, ``_write_manifest``, ...)
and module-level globals exposed by the facade (``SubprocessAdapter``,
``WorkerHealthMonitor``) are looked up via ``import subprocess_dispatch as _sd``
at call time so that ``unittest.mock.patch("subprocess_dispatch.X")``
intercepts the call from inside this module.

Wave 4.6 PR-4.6.2: the spawn+stream slice (SubprocessAdapter.deliver() +
read_events_with_timeout()) is now delegated to
``provider_spawns.claude_spawn.spawn_claude()``.  All governance concerns
(rotation detection, path extraction, heartbeat, event archive, report
pipeline trigger) remain here — byte-identical to the pre-refactor path.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from .delivery_runtime import _SubprocessResult, _heartbeat_loop, _silence_heartbeat_loop
from .path_utils import _extract_touched_paths_from_event, _normalize_repo_path
from .runtime_overrides import apply_runtime_overrides

logger = logging.getLogger(__name__)

# Side-channel for token_usage from spawn_claude — keyed by dispatch_id.
# Written by deliver_via_subprocess after each spawn; read+popped by
# _dispatch_claude in provider_dispatch.py immediately after deliver_with_recovery.
_dispatch_token_usage: dict = {}

# Side-channel for completion_text from spawn_claude — keyed by dispatch_id.
# Parallel to _dispatch_token_usage; lets _dispatch_claude surface model text
# to _emit_governance for receipt/report without threading it through deliver_with_recovery.
_dispatch_completion_text: dict = {}

# Side-channel for the cost-ledger lines (ADR-043) deliver_with_recovery wrote,
# one per delivery attempt — keyed by dispatch_id. Reset at the start of
# deliver_with_recovery, appended per attempt by recovery._attempt_delivery,
# read by the receipt of that call and popped by _dispatch_claude so its own
# receipt names the same runs instead of writing a second line.
_dispatch_cost_records: dict = {}


def _build_worker_identity_env(terminal_id: str) -> dict[str, str]:
    """Resolve the orchestrator's identity and project it onto the worker env.

    The worker's ``resolve_identity()`` call will pick these up at the head of
    its resolution chain so receipts written from inside the subprocess are
    attributed back to the correct {operator, project, orchestrator, agent}.
    The ``agent_id`` slot is filled with the worker's terminal label
    (``t1``/``t2``/``t3``) when the orchestrator does not have a fixed
    agent_id of its own — agents are per-terminal, not per-orchestrator.
    Resolution failures are non-fatal: we return an empty mapping so the
    spawn still happens (legacy behaviour).
    """
    import subprocess_dispatch as _sd  # noqa: F401  (kept for facade parity)
    try:
        from vnx_identity import try_resolve_identity, ENV_AGENT
    except Exception:
        return {}
    identity = try_resolve_identity()
    if identity is None:
        return {}
    env = dict(identity.to_env())
    if ENV_AGENT not in env and terminal_id:
        agent_label = terminal_id.lower()
        from vnx_identity import ID_REGEX
        if ID_REGEX.match(agent_label):
            env[ENV_AGENT] = agent_label
    return env



def _apply_handover_continuation(
    terminal_id: str, instruction: str,
) -> tuple[str, "Path | None"]:
    """Detect pending rotation handover and wrap the instruction for continuation."""
    import subprocess_dispatch as _sd
    handover_dir = _sd._default_state_dir().parent / "rotation_handovers"
    pending = _sd._detect_pending_handover(terminal_id, handover_dir)
    if pending is not None:
        logger.info(
            "deliver_via_subprocess: pending handover found for %s: %s",
            terminal_id, pending,
        )
        instruction = _sd._build_continuation_prompt(pending, instruction)
    return instruction, pending


def _assemble_instruction(
    terminal_id: str,
    instruction: str,
    role: str | None,
    dispatch_id: str,
    model: str,
    repo_map: str | None,
    dispatch_paths: "list[str] | None" = None,
    pr_id: "str | None" = None,
    skill: "str | None" = None,
) -> str:
    """Append repo map, layered skill context, then permission preamble.

    When VNX_SHARED_PREPARE=1, delegates to dispatch_prepare.prepare() so both
    Claude lanes share identical enrichment. Default ("0") is byte-identical to
    pre-T1 behavior (subprocess golden guard).

    ``skill`` (OI-2372) is the spec-bound skill; it rides dispatch_metadata to the
    SAME prompt seam RS-2 built (``dispatch_metadata["skill"]``). None = unchanged.
    """
    if os.environ.get("VNX_SHARED_PREPARE", "0").strip().lower() in (
        "1", "true", "yes", "on"
    ):
        from dispatch_prepare import prepare, END_OF_INSTRUCTION_SENTINEL  # scripts/lib/ is on sys.path
        body = prepare(
            terminal_id=terminal_id,
            instruction=instruction,
            role=role,
            dispatch_id=dispatch_id,
            dispatch_paths=dispatch_paths,
            pr_id=pr_id,
            model=model,
            repo_map=repo_map,
            skill=skill,
        )
        return body + f"\n\n{END_OF_INSTRUCTION_SENTINEL}\n"
    import subprocess_dispatch as _sd
    if repo_map:
        instruction = instruction + f"\n\n{repo_map}"
    instruction = _sd._inject_skill_context(
        terminal_id,
        instruction,
        role=role,
        dispatch_metadata={
            "dispatch_id": dispatch_id,
            "model": model,
            "dispatch_paths": dispatch_paths,
            "pr_id": pr_id,
            "pr": pr_id,  # PromptAssembler renders metadata["pr"]; set both keys (CFX-W5-2)
            # RS-2's seam: None reads as "no skill asked for", so the prompt is
            # unchanged; a reviewer role is suppressed before the prefix is built.
            "skill": skill,
        },
    )
    return _sd._inject_permission_profile(terminal_id, role, instruction)


def _resolve_agent_cwd_and_log_profile(role: str | None) -> "Path | None":
    """Resolve worker cwd: isolated worktree when active, else agents/{role}/ if present."""
    import subprocess_dispatch as _sd
    from subprocess_dispatch_internals.git_helpers import _get_active_worktree
    agent_cwd = _sd._resolve_agent_cwd(role)
    if agent_cwd is not None:
        config_path = agent_cwd / "config.yaml"
        if config_path.exists():
            profile = _sd._load_agent_profile(config_path)
            logger.info("Agent %s using governance profile: %s", role, profile)
    worktree = _get_active_worktree()
    if worktree is not None:
        logger.info("Isolated worktree active: worker cwd = %s", worktree)
        return worktree
    return agent_cwd


def _start_heartbeat(
    terminal_id: str,
    dispatch_id: str,
    lease_generation: "int | None",
    heartbeat_interval: float,
    *,
    process_cell: "list | None" = None,
    model: str = "",
) -> tuple["threading.Event | None", "threading.Thread | None", "threading.Event | None", "threading.Thread | None"]:
    """Start background lease-renewal + silence-detection threads.

    When *process_cell* is provided, a second daemon thread monitors the
    EventStore for the terminal and kills the worker if the stream falls
    silent (OI-944 / OI-1007).  *process_cell* is a mutable list that the
    caller populates with the spawn result after spawn_claude() completes,
    giving the heartbeat thread access to the adapter for process kill.

    Returns (lease_stop_event, lease_thread, silence_stop_event, silence_thread).
    """
    # Lease renewal thread.
    lease_stop: "threading.Event | None" = None
    lease_thread: "threading.Thread | None" = None
    if lease_generation is not None:
        import subprocess_dispatch as _sd
        lease_stop = threading.Event()
        lease_thread = threading.Thread(
            target=_heartbeat_loop,
            args=(terminal_id, dispatch_id, lease_generation, lease_stop, _sd._default_state_dir()),
            kwargs={"interval": heartbeat_interval},
            daemon=True,
        )
        lease_thread.start()

    # Silence-detection heartbeat thread (OI-944 / OI-1007).
    silence_thread: "threading.Thread | None" = None
    silence_stop = threading.Event()
    silence_thread = threading.Thread(
        target=_silence_heartbeat_loop,
        args=(terminal_id, dispatch_id, silence_stop),
        kwargs={
            "interval": 30.0,
            "process_cell": process_cell,
            "model": model,
        },
        daemon=True,
        name=f"silence-hb-{terminal_id}",
    )
    silence_thread.start()

    return lease_stop, lease_thread, silence_stop, silence_thread


def _stop_silence_heartbeat(
    silence_stop: "threading.Event | None",
    silence_thread: "threading.Thread | None",
) -> None:
    """Set the silence stop event, then join the thread (5 s upper bound)."""
    if silence_stop is not None:
        silence_stop.set()
    if silence_thread is not None:
        silence_thread.join(timeout=5)


def _mark_handover_processed(pending_handover: "Path | None") -> None:
    """Rename the handover file with .processed suffix after successful delivery."""
    if pending_handover is None or not pending_handover.exists():
        return
    processed = pending_handover.with_suffix(pending_handover.suffix + ".processed")
    try:
        pending_handover.rename(processed)
        logger.info(
            "deliver_via_subprocess: handover marked processed: %s", processed,
        )
    except Exception as exc:
        logger.warning(
            "deliver_via_subprocess: failed to mark handover processed: %s", exc,
        )


def _prepare_dispatch(
    terminal_id: str,
    instruction: str,
    model: str,
    dispatch_id: str,
    role: str | None,
    repo_map: str | None,
    commit_hash_before: str,
    dispatch_paths: "list[str] | None" = None,
    pr_id: "str | None" = None,
    skill: "str | None" = None,
) -> tuple[str, "Path | None", "Path | None", str]:
    """Run pre-deliver phases: handover continuation, assembly, cwd, manifest write.

    Returns (instruction, pending_handover, agent_cwd, manifest_path).
    """
    import subprocess_dispatch as _sd
    instruction, pending_handover = _apply_handover_continuation(terminal_id, instruction)
    instruction = _assemble_instruction(
        terminal_id, instruction, role, dispatch_id, model, repo_map,
        dispatch_paths=dispatch_paths, pr_id=pr_id, skill=skill,
    )
    agent_cwd = _resolve_agent_cwd_and_log_profile(role)
    manifest_path = _sd._write_manifest(
        dispatch_id=dispatch_id,
        terminal_id=terminal_id,
        model=model,
        role=role,
        instruction=instruction,
        commit_hash_before=commit_hash_before,
        branch=_sd._get_current_branch(),
    )
    return instruction, pending_handover, agent_cwd, manifest_path


def deliver_via_subprocess(
    terminal_id: str,
    instruction: str,
    model: str,
    dispatch_id: str,
    *,
    role: str | None = None,
    requires_mcp: bool = False,
    repo_map: str | None = None,
    lease_generation: int | None = None,
    heartbeat_interval: float = 300.0,
    chunk_timeout: float = 300.0,
    total_deadline: float = 900.0,
    health_monitor=None,
    commit_hash_before: str = "",
    dispatch_paths: "list[str] | None" = None,
    pr_id: "str | None" = None,
    skill: "str | None" = None,
) -> _SubprocessResult:
    """Deliver a dispatch via spawn_claude() and consume the event stream.

    Composes per-phase helpers in this module: instruction assembly, manifest
    write, heartbeat thread, governance event handlers (rotation + path
    extraction), completion classification, and cleanup.  Returns
    ``_SubprocessResult`` (success, session_id, event_count, manifest_path,
    touched_files).

    The spawn+stream slice (Popen + NDJSON stream reading) is delegated to
    ``provider_spawns.claude_spawn.spawn_claude()``.  All governance concerns
    remain here — byte-identical to the pre-PR-4.6.2 behavior.

    dispatch_paths and pr_id are forwarded to dispatch_metadata so W5 item
    classes (adr_relevant, code_anchor, operator_memory, schema_section,
    prior_round_finding) fire in IntelligenceSelector.select() during assembly.

    ``skill`` (OI-2372) is forwarded to the same dispatch_metadata key for the
    prompt seam; None leaves the assembled prompt unchanged.
    """
    import subprocess_dispatch as _sd
    from provider_spawns.claude_spawn import spawn_claude

    chunk_timeout, total_deadline = apply_runtime_overrides(chunk_timeout, total_deadline)

    instruction, pending_handover, agent_cwd, manifest_path = _prepare_dispatch(
        terminal_id, instruction, model, dispatch_id, role, repo_map, commit_hash_before,
        dispatch_paths=dispatch_paths, pr_id=pr_id, skill=skill,
    )

    extra_env = _build_spawn_env(terminal_id, role, dispatch_paths)

    # Mutable cell so the silence heartbeat thread can access the adapter
    # reference after spawn_claude() has started the subprocess.
    process_cell: list = [None]
    heartbeat_stop, heartbeat_thread, silence_stop, silence_thread = _start_heartbeat(
        terminal_id, dispatch_id, lease_generation, heartbeat_interval,
        process_cell=process_cell, model=model,
    )

    # Governance state accumulated by the per-event callback below.
    repo_root = Path(__file__).resolve().parents[3]
    tracker = _sd.HeadlessContextTracker(model_context_limit=200_000)
    touched_files: set[str] = set()
    rotation_triggered_box: list[bool] = [False]  # mutable cell for closure
    spawn_result = None  # initialised here so the finally block can always reference it

    def _governance_on_event(event) -> bool:
        """Per-event governance handler passed to spawn_claude as on_event.

        Extracts touched paths, drives the context-rotation tracker, and
        returns False (stop stream) when the rotation threshold is reached.
        Health-monitor stuck-logging is handled inside spawn_claude itself.
        """
        for raw_path in _extract_touched_paths_from_event(event):
            norm = _normalize_repo_path(raw_path, repo_root)
            if norm:
                touched_files.add(norm)
        tracker.update(event)
        if not rotation_triggered_box[0] and tracker.should_rotate:
            rotation_triggered_box[0] = True
            _sd._write_rotation_handover(terminal_id, dispatch_id, tracker)
            return False  # signal spawn_claude to stop the stream
        return True

    try:
        refused = _content_refused_spawn(instruction, model, dispatch_id, dispatch_paths)
        spawn_result = refused or spawn_claude(
            prompt=instruction,
            model=model,
            dispatch_id=dispatch_id,
            terminal_id=terminal_id,
            health_monitor=health_monitor,
            on_event=_governance_on_event,
            extra_env=extra_env,
            cwd=agent_cwd,
            resume_session=None,  # a prior session is never resumed
            chunk_timeout=chunk_timeout,
            total_deadline=total_deadline,
            role=role,
            requires_mcp=requires_mcp,
            **_scrub_argument(terminal_id),
        )
        # Give the silence heartbeat thread access to the adapter so it can
        # kill the worker process on silence timeout (OI-944 / OI-1007).
        process_cell[0] = spawn_result

        return _classify_spawn_result(
            spawn_result, terminal_id, dispatch_id, manifest_path,
            pending_handover, touched_files, rotation_triggered_box[0],
        )

    finally:
        if heartbeat_stop is not None:
            heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=5)
        # Stop the silence heartbeat thread.
        _stop_silence_heartbeat(silence_stop, silence_thread)
        _archive_events_and_trigger_report(spawn_result, terminal_id, dispatch_id, agent_cwd)


def _content_refused_spawn(instruction: str, model: str, dispatch_id: str, dispatch_paths: "list[str] | None"):
    """The content check (ADR-117) before the T1-T3 start: a refused spawn result, or None."""
    import subprocess_dispatch as _sd
    from content_class import start_refusal
    from dispatch_envelope import _prompt_receiver
    from provider_spawns.claude_spawn import ClaudeSpawnResult
    from vnx_paths import project_id_from_state_dir

    receiver = _prompt_receiver("claude-subprocess", model)
    refusal = start_refusal(receiver, instruction, paths=dispatch_paths or (),
                            project_id=project_id_from_state_dir(_sd._default_state_dir()))
    if refusal is None:
        return None
    logger.warning("deliver_via_subprocess: dispatch %s not started: %s", dispatch_id, refusal)
    return ClaudeSpawnResult(returncode=1, completion={}, events_written=0, session_id=None,
                             timed_out=False, error=refusal, spawn_refused="content_class_provider")


def _scrub_argument(terminal_id: str) -> "dict[str, frozenset]":
    """spawn_claude's scrub argument: a T0 started here keeps the names that say it is one (OI-3815)."""
    from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS, SESSION_IDENTITY_NAMES

    kept = SESSION_IDENTITY_NAMES if terminal_id == "T0" else frozenset()
    return dict([("scrub_env_keys", DEFAULT_SCRUB_KEY_PATTERNS - kept)])


def _build_spawn_env(
    terminal_id: str, role: str | None, dispatch_paths: "list[str] | None",
) -> dict:
    """Build the extra env for spawn_claude: identity, worker state dir, role, paths."""
    extra_env = _build_worker_identity_env(terminal_id)

    # PR-6.5e: per-worker state directory for N-worker isolation.
    from vnx_paths import resolve_worker_state_dir
    worker_state_dir = resolve_worker_state_dir(terminal_id)
    extra_env["VNX_WORKER_STATE_DIR"] = str(worker_state_dir)

    # OI-1886: the tmux lane's VNX_WORKER_ROLE / VNX_DISPATCH_PATHS export
    # (TmuxInteractiveDispatch._spawn_session) never had an equivalent here —
    # this lane's docstring claimed to mirror it but never did. Re-derive both
    # from this call's own role/dispatch_paths params via the shared setters
    # (dispatch_identity.normalize_role, worker_permissions.dispatch_paths_env_value)
    # so the PreToolUse worker-scope hook resolves the real role and, when this
    # dispatch declared paths, narrows write scope to them.
    from dispatch_identity import normalize_role
    from worker_permissions import dispatch_paths_env_value

    _resolved_role = normalize_role(role)
    if _resolved_role:
        extra_env["VNX_WORKER_ROLE"] = _resolved_role
    _dp_env = dispatch_paths_env_value(dispatch_paths)
    if _dp_env is not None:
        extra_env["VNX_DISPATCH_PATHS"] = _dp_env
    return extra_env


def _classify_spawn_result(
    spawn_result,
    terminal_id: str,
    dispatch_id: str,
    manifest_path,
    pending_handover,
    touched_files: "set[str]",
    rotation_triggered: bool,
) -> _SubprocessResult:
    """Record token usage/completion text and map the spawn outcome to a result."""
    import subprocess_dispatch as _sd
    if spawn_result.token_usage:
        _dispatch_token_usage[dispatch_id] = spawn_result.token_usage
    if spawn_result.completion_text:
        _dispatch_completion_text[dispatch_id] = spawn_result.completion_text

    # --- completion classification (mirrors _classify_completion) ---
    session_id = spawn_result.session_id
    event_count = spawn_result.events_written

    if rotation_triggered:
        completed = _sd._promote_manifest(dispatch_id)
        return _SubprocessResult(
            success=False, session_id=session_id, event_count=event_count,
            manifest_path=completed or manifest_path,
            touched_files=frozenset(touched_files),
        )

    if spawn_result.returncode != 0 or spawn_result.timed_out:
        if spawn_result.timed_out:
            logger.warning(
                "deliver_via_subprocess: timeout-terminated dispatch %s for %s — fail-closed",
                dispatch_id, terminal_id,
            )
        else:
            logger.warning(
                "deliver_via_subprocess: subprocess exited %d for %s — fail-closed",
                spawn_result.returncode, terminal_id,
            )
        return _SubprocessResult(
            success=False, session_id=session_id, event_count=event_count,
            manifest_path=manifest_path, spawn_refused=getattr(spawn_result, "spawn_refused", None),
            touched_files=frozenset(touched_files),
        )

    completed = _sd._promote_manifest(dispatch_id, stage="completed")
    _mark_handover_processed(pending_handover)
    return _SubprocessResult(
        success=True, session_id=session_id, event_count=event_count,
        manifest_path=completed or manifest_path,
        touched_files=frozenset(touched_files),
    )


def _archive_events_and_trigger_report(
    spawn_result, terminal_id: str, dispatch_id: str, agent_cwd,
) -> None:
    """Archive the event stream and trigger the report pipeline (never raises)."""
    import subprocess_dispatch as _sd
    # Event archive + report-pipeline trigger using the same adapter instance
    # that ran the dispatch (via spawn_result._adapter).  This preserves
    # session_id in the trigger file — byte-identical with the pre-4.6.2 path.
    # Fall back to a fresh adapter if spawn_result is undefined (rare exception path).
    try:
        _cleanup_adapter = (
            spawn_result._adapter
            if spawn_result is not None and spawn_result._adapter is not None
            else _sd.SubprocessAdapter()
        )
        event_store = _cleanup_adapter.event_store
        if event_store is not None:
            try:
                event_store.clear(terminal_id, archive_dispatch_id=dispatch_id)
            except Exception as _exc:
                logger.debug(
                    "deliver_via_subprocess: event archive+clear failed: %s", _exc,
                )
        _cleanup_adapter.trigger_report_pipeline(
            terminal_id, dispatch_id,
            cwd=str(agent_cwd) if agent_cwd is not None else None,
        )
    except Exception as _exc:
        logger.debug(
            "deliver_via_subprocess: cleanup adapter failed: %s", _exc,
        )
