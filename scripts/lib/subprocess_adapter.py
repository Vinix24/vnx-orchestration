#!/usr/bin/env python3
"""VNX Subprocess Adapter — RuntimeAdapter implementation for headless claude CLI processes.

Spawns `claude -p --output-format stream-json` subprocesses instead of routing
through tmux panes. Each terminal_id maps to a tracked subprocess. All process
group management uses os.setsid / os.killpg for clean teardown.

Identity propagation (Phase 6 P2): the ``deliver()`` method accepts an
``extra_env`` mapping that is merged into the worker subprocess environment.
The orchestrator passes the four-tuple identity (operator_id, project_id,
orchestrator_id, agent_id) via ``vnx_identity.VnxIdentity.to_env()`` so the
worker's own ``resolve_identity()`` picks them up at the head of its chain.

BILLING SAFETY: Only calls subprocess.Popen(["claude", ...]). No Anthropic SDK.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import math
import os
import select
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Protocol

from adapter_types import (
    CAPABILITY_DELIVER,
    CAPABILITY_HEALTH,
    CAPABILITY_OBSERVE,
    CAPABILITY_SESSION_HEALTH,
    CAPABILITY_SPAWN,
    CAPABILITY_STOP,
    DeliveryResult,
    HealthResult,
    ObservationResult,
    SessionHealthResult,
    SpawnResult,
    StopResult,
)
import claude_sandbox
import provider_switch
from _streaming_drainer import coerce_chunk_stall  # noqa: E402 — shared stall/deadline rule (OI-903)

logger = logging.getLogger(__name__)

# Capability scoping (interim, per WORKER-CAPABILITY-SCOPING-DESIGN.md §5):
# drop --dangerously-skip-permissions for an empty ambient MCP + acceptEdits +
# profile allow-list. Imported defensively so an import failure never silently
# re-opens the skip-permissions blast radius — the inline fallback below IS the
# scoped default for a code worker (empty MCP + the mcp__* namespace deny, never
# skip-permissions).
try:
    from worker_permissions import (
        PermissionPolicyRefused,
        UnknownRoleError,
        build_claude_scope_args,
        resolve_worker_profile,
        worker_permission_enforcement_enabled,
        worker_scoped_enabled,
    )
except Exception:  # pragma: no cover - sibling import is available in-tree
    build_claude_scope_args = None
    resolve_worker_profile = None
    worker_scoped_enabled = None
    worker_permission_enforcement_enabled = None

    class PermissionPolicyRefused(Exception):  # pragma: no cover - placeholder, unreachable
        reason = "refused"

    class UnknownRoleError(PermissionPolicyRefused):  # pragma: no cover - placeholder, unreachable:
        # resolve_worker_profile is None above, so _build_worker_scope_args never
        # calls it and this class is never actually raised in this branch.
        pass

_LEGACY_SKIP_FLAG = "--dangerously-skip-permissions"
_POLICY_DIGEST_ENV = "VNX_PERMISSION_POLICY_DIGEST"

# The import-failure fallback, mirrored from worker_permissions (which may be
# exactly the import that failed). Each value matches the scoped default a code
# worker gets from build_claude_scope_args(); the fallback tests pin the parity.
_FALLBACK_MCP_NAMESPACE_DENY = "mcp__*"          # worker_permissions.MCP_NAMESPACE_DENY
_FALLBACK_EMPTY_MCP_CONFIG = '{"mcpServers":{}}'  # worker_permissions.EMPTY_MCP_CONFIG
# Mirrors worker_permissions.WORKER_CLI_DENIED_TOOLS (OI-1447: the stash is
# shared by every worktree) and BUILDER_UNUSED_TOOLS (CD-11: tools a builder
# never uses) in the import-failure posture. The parity test
# compares this whole argv with build_claude_scope_args(), so the entries and
# their positions must stay identical.
_FALLBACK_DENIED_TOOLS = [
    "WebSearch", "WebFetch", "Bash(git stash:*)",
    "Agent", "Workflow", "ScheduleWakeup", "ReportFindings",
    "ListAgents", "ShareOnboardingGuide",
]
_FALLBACK_CODE_WORKER_TOOLS = [                  # worker_permissions.DEFAULT_CODE_WORKER_TOOLS
    "Read", "Write", "Edit", "MultiEdit", "Bash", "Grep", "Glob",
    "Bash(git:*)", "Bash(python3:*)", "Bash(pytest:*)",
    "Bash(pip:*)", "Bash(rm:*)", "Bash(chmod:*)", "Bash(mkdir:*)",
]


def _fallback_scope_args(requires_mcp: bool = False) -> List[str]:
    """The scoped code-worker argv head, built without ``worker_permissions``."""
    args: List[str] = ["--permission-mode", "acceptEdits"]
    if not requires_mcp:
        # --mcp-config is variadic: the JSON value first, the boolean flag last.
        args += ["--mcp-config", _FALLBACK_EMPTY_MCP_CONFIG, "--strict-mcp-config"]
    args += ["--allowedTools", ",".join(_FALLBACK_CODE_WORKER_TOOLS)]
    disallowed = list(_FALLBACK_DENIED_TOOLS)
    if not requires_mcp:
        disallowed.append(_FALLBACK_MCP_NAMESPACE_DENY)
    args += ["--disallowedTools", ",".join(disallowed)]
    return args


_FALLBACK_SCOPE_ARGS = _fallback_scope_args()


def _build_worker_scope_args(role: Optional[str], requires_mcp: bool = False) -> List[str]:
    """The capability-scoping argv head of :func:`_scope_args_and_profile`, the argv alone."""
    return _scope_args_and_profile(role, requires_mcp)[0]


def _scope_args_and_profile(role: Optional[str], requires_mcp: bool = False) -> tuple:
    """Return ``(argv, profile)``: the scoping argv head for a headless ``claude`` spawn.

    ``profile`` is the resolved role profile (it carries ``policy_digest``), or
    None on the paths that never resolve one: the import-failure fallback and
    the legacy skip-permissions opt-out.

    Scoped is the default: acceptEdits, an empty ambient ``--mcp-config`` plus
    ``--strict-mcp-config`` and the ``mcp__*`` deny, and the role's allow/deny
    lists. The blanket ``--dangerously-skip-permissions`` posture is reached
    only through the explicit falsy ``VNX_WORKER_SCOPED`` opt-out, and only while ``worker_permissions`` is
    importable. ``requires_mcp=True`` omits the force-empty MCP pair and the
    ``mcp__*`` deny so the dispatch keeps its ambient config.

    Import failure: the switches and the role profile are unresolvable, so the
    spawn fails CLOSED into :func:`_fallback_scope_args` — never into
    ``--dangerously-skip-permissions``.
    """
    if (
        worker_scoped_enabled is None
        or worker_permission_enforcement_enabled is None
        or resolve_worker_profile is None
        or build_claude_scope_args is None
    ):
        # worker_permissions import failed. Deliberately ignore
        # VNX_WORKER_SCOPED here: the module that
        # owns their semantics is the one that failed, so interpreting them
        # locally is how the fallback drifted open before. Fail closed.
        return _fallback_scope_args(requires_mcp), None
    # New enforcement flag OR legacy scoped flag opts into scoped args.
    scoped = worker_scoped_enabled() or worker_permission_enforcement_enabled()
    if not scoped:
        return [_LEGACY_SKIP_FLAG], None
    profile = _refuse_unproven("policy resolution", "policy-resolution-error",
                               resolve_worker_profile, role)
    argv = _refuse_unproven("scope args build", "scope-args-build-error",
                            build_claude_scope_args, profile, requires_mcp=requires_mcp)
    return argv, profile


def _refuse_unproven(step: str, slug: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run one policy step. A refusal propagates as is (deliver() turns it into a clean
    pre-flight rejection, including a role in no register, OI-1069 pt.5); any other
    failure is an unproven policy and refuses under its own *slug*, never a fallback scope.
    The two steps carry distinct slugs so an MCP config error is not read as a resolution error.
    """
    try:
        return fn(*args, **kwargs)
    except PermissionPolicyRefused:
        raise
    except Exception as exc:
        raise PermissionPolicyRefused(f"{step} failed: {type(exc).__name__}", slug) from exc


def _refusal_slug(exc: "PermissionPolicyRefused") -> str:
    """The slug a refused delivery names: the legacy ``unknown_role`` or the refusal's own reason."""
    return "unknown_role" if isinstance(exc, UnknownRoleError) else exc.reason


def _resolve_scope_args(
    role: Optional[str], requires_mcp: bool, scope_args: Optional[List[str]],
) -> List[str]:
    """The capability scope that follows the prompt in a headless ``claude`` argv.

    A caller that states its own scope (``scope_args``, the claude review seat
    in claude_gate_lane) gets exactly that list: the blanket skip flag and the
    role-profile scope of :func:`_build_worker_scope_args` never reach its argv,
    whatever ``VNX_WORKER_SCOPED`` or the enforcement flags say. Every other
    caller gets :func:`_build_worker_scope_args`, unchanged.
    """
    if scope_args is not None:
        return list(scope_args)
    return _build_worker_scope_args(role, requires_mcp=requires_mcp)


def _scope_with_record(
    role: Optional[str], requires_mcp: bool, scope_args: Optional[List[str]],
    terminal_id: str, dispatch_id: str, lane: Optional[str],
) -> "tuple[List[str], Dict[str, str]]":
    """``(scope argv, policy env)`` for one delivery, and the material record written.

    The env carries ``VNX_PERMISSION_POLICY_DIGEST`` only when a policy was resolved;
    a caller-stated scope or the legacy skip path never claims a digest. The argv is
    exactly what :func:`_resolve_scope_args` returns: nothing here changes a flag.
    """
    profile = None
    if scope_args is not None:
        args = list(scope_args)
    else:
        args, profile = _scope_args_and_profile(role, requires_mcp)
    digest = getattr(profile, "policy_digest", None)
    _write_policy_record(terminal_id, dispatch_id, lane, digest, args)
    return args, ({_POLICY_DIGEST_ENV: digest} if digest else {})


def _write_policy_record(
    terminal_id: str, dispatch_id: str, lane: Optional[str], digest: Optional[str],
    flags: List[str],
) -> None:
    """Write the material record atomically; a failed write is logged, never a delivery failure.

    The record is evidence about the spawn, not a gate on it (enforcement is OFF by default);
    the failure is a WARNING with the dispatch id so the gap is visible.
    """
    try:
        import permission_harness_map
        from atomic_io import atomic_write_json
        data_dir = os.environ.get("VNX_DATA_DIR", "")
        if not data_dir:
            from vnx_paths import resolve_paths
            data_dir = resolve_paths()["VNX_DATA_DIR"]
        record = permission_harness_map.material_record(lane, digest, flags, dispatch_id)
        record["terminal_id"] = terminal_id
        atomic_write_json(
            Path(data_dir) / "state" / "permission_records" / f"{terminal_id}_{dispatch_id}.json",
            record,
        )
    except Exception as exc:  # vnx-silent-except: evidence write must not fail the spawn; WARNING below names it
        logger.warning(
            "subprocess_adapter: policy material record not written for %s: %s", dispatch_id, exc,
        )


def _sandbox_step(cwd, dispatch_id: str, extra_cli_args, sandbox: bool = False, extra_env=None, allow_write=None):
    """(deny_args, argv, refusal): ``sandbox=True`` (a dispatch builder in its worktree) starts sandboxed or is refused (ADR-100).

    Seats in the shared checkout and ``--bare`` harness lanes stay unsandboxed. ``deny_args`` go after the prompt: --disallowedTools is variadic.
    """
    if not sandbox or "--bare" in (extra_cli_args or []):
        return [], extra_cli_args, ""
    try:
        block = claude_sandbox.build_sandbox(cwd, dispatch_id, project_id=(extra_env or {}).get("VNX_PROJECT_ID"), **({"allow_write": allow_write} if allow_write else {}))
        return claude_sandbox.deny_args(block), claude_sandbox.apply_to_argv(extra_cli_args, block), ""
    except claude_sandbox.LaneUnsandboxed as exc:
        return [], extra_cli_args, str(exc)


def _headless_head(model: str, extra_cli_args, instruction: str, resume_session: Optional[str] = None) -> List[str]:
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--model", model, *(extra_cli_args or [])]
    return [*cmd, *(["--resume", resume_session] if resume_session else []), instruction]


def _refused_delivery(terminal_id: str, dispatch_id: str, failure_reason: str) -> DeliveryResult:
    """A delivery refused before any claude process runs: no pane, no path used."""
    return DeliveryResult(
        success=False,
        terminal_id=terminal_id,
        dispatch_id=dispatch_id,
        pane_id=None,
        path_used="none",
        failure_reason=failure_reason,
    )


# ---------------------------------------------------------------------------
# StreamEvent dataclass
# ---------------------------------------------------------------------------

# stdout reaches EOF when the worker closes it, which is a moment before the
# worker is reapable: its exit is still in flight. A bare poll() there returns
# None under CPU load and the run reads as returncode 1 although the worker
# exited 0. A worker that closes stdout and keeps running is given this long.
_EOF_REAP_TIMEOUT_SECONDS = 5.0


CANCEL_POLL_SECONDS = 10.0  # ADR-112 decision 5: a cancel request is asked for at most this often


class ReadGuard(Protocol):
    """Judges a builder in place of the two clocks (ADR-112 decision 1). A method that raises never stops the builder."""

    def started(self, pid: int) -> None: """Once, before the first read."""
    def heard(self, event_type: str, data: Dict[str, Any]) -> None: """Each normalised event, before it is yielded."""
    def unparsed_line(self) -> None: """Each line that was no JSON."""
    def check(self) -> Optional[Dict[str, Any]]: """Once per CANCEL_POLL_SECONDS at most: None, or the evidence of a stall."""


class _CancelPoll:
    """The waits of one read, cut into intervals to ask for a cancel and the guard; ``ended`` once one ended the read."""

    def __init__(self, adapter: "SubprocessAdapter", terminal_id: str, ask: Callable,
                 guard: Optional[ReadGuard] = None) -> None:
        self._adapter, self._terminal_id, self._ask, self._guard = adapter, terminal_id, ask, guard
        self._due, self._warned, self.ended = 0.0, False, False
        self._exit_seen, self._failed = False, set()
        adapter.cancelled.pop(terminal_id, None)

    def tell(self, method: str, *args: Any) -> Optional[Dict[str, Any]]:
        """Call the guard, if there is one; a failure is logged once per method and is no evidence of a stall."""
        if self._guard is None: return None
        try:
            answer = getattr(self._guard, method)(*args)
            if method != "check" or answer is None: return None
            if isinstance(answer, dict) and answer: return answer
            raise TypeError("the answer is neither None nor evidence")
        except Exception as exc:
            if method not in self._failed:
                logger.warning("read_events_with_timeout: guard %s() failed, the builder keeps running: %s", method, exc)
            self._failed.add(method)

    def _guard_ends(self, process: Any, evidence: Optional[Dict[str, Any]]) -> bool:
        """True when the guarded read is over: a proven stall in silence, or a builder that exited one poll ago."""
        silent = not select.select([process.stdout], [], [], 0)[0]
        if process.poll() is not None:  # only a child can still hold the pipe: what the builder wrote was read since
            self.ended, self._exit_seen = self._exit_seen, True
        elif evidence and silent:
            self._adapter.stalled[self._terminal_id], self.ended = evidence, True
        if self.ended: self._adapter.stop(self._terminal_id)  # caches the returncode; signals only a running builder
        return self.ended

    def _asked(self) -> Optional[Dict[str, Any]]:
        self._due = time.monotonic() + CANCEL_POLL_SECONDS
        try:
            return self._ask()
        except Exception as exc:  # a request that cannot be trusted is no cancel: the builder keeps running
            if not self._warned:
                logger.warning("read_events_with_timeout: cancel request ignored: %s", exc)
            self._warned = True

    def wait(self, process: Any, seconds: float) -> bool:
        """True with output to read; False when *seconds* passed since the call, or at once after a cancel."""
        end = time.monotonic() + seconds
        if not self._due: self.tell("started", process.pid)
        while True:
            due = time.monotonic() >= self._due
            evidence = self.tell("check") if due and process.poll() is None else None
            request = self._asked() if due else None  # after the check: a cancel that came during it wins
            if request:
                running = process.poll() is None  # exited: it keeps its outcome, output first, a held pipe just closes
                if running or not select.select([process.stdout], [], [], 0)[0]:
                    if running: self._adapter.cancelled[self._terminal_id] = request
                    self._adapter.stop(self._terminal_id)  # its own flag, never the timeout flag
                    self.ended = True
                    return False
            if due and self._guard is not None and self._guard_ends(process, evidence): return False
            left = max(0.0, end - time.monotonic())
            step = min(left, max(0.0, self._due - time.monotonic()))
            if select.select([process.stdout], [], [], step)[0]: return True
            if step >= left: return False


def _env_seconds(name: str, default: float) -> float:
    """``float(os.environ[name])``, or ``default`` when it is unset or not a number."""
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def _reap_at_eof(process: "subprocess.Popen") -> Optional[int]:
    """The worker's returncode once its stdout reached EOF, None if it keeps running."""
    rc = process.poll()
    if rc is not None:
        return rc
    try:
        return process.wait(timeout=_EOF_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return None


def _notify_on_spawn(
    on_spawn: Optional[Callable[[int], None]], child_pid: int, terminal_id: str,
) -> None:
    """K-4c (ADR-045 §5): hand the child's pid to the spawn-evidence hook, best-effort.

    The spawn file feeds the refire liveness check, so a failing hook must never
    turn a running child into a delivery failure. The hook itself logs with the
    dispatch's own key; this is the last line of defence for any other caller.
    """
    if on_spawn is None:
        return
    try:
        on_spawn(child_pid)
    except Exception:  # vnx-silent-except: spawn-file evidence must not kill a spawned child
        logger.warning("subprocess_adapter: on_spawn hook failed for %s", terminal_id,
                       exc_info=True)


@dataclass
class StreamEvent:
    """A single parsed event from --output-format stream-json stdout."""
    type: str          # init, thinking, tool_use, tool_result, text, result, error
    data: Dict[str, Any]
    timestamp: float = field(default_factory=time.time)
    session_id: Optional[str] = None  # extracted from init event


SUBPROCESS_CAPABILITIES = frozenset({
    CAPABILITY_SPAWN,
    CAPABILITY_STOP,
    CAPABILITY_DELIVER,
    CAPABILITY_OBSERVE,
    CAPABILITY_HEALTH,
    CAPABILITY_SESSION_HEALTH,
})


def _child_env(
    dispatch_id: Optional[str],
    extra_env: Optional[Dict[str, str]],
    scrub_env_keys: Optional[frozenset],
) -> Dict[str, str]:
    """The env a claude child starts with: the process env, ``extra_env`` over it (a None value
    does not override), the dispatch stamps, then every name a scrub pattern matches removed.

    The dispatch id is always exported so worker commits carry a provenance trace token
    (prepare-commit-msg hook -> trace_token_validator). Provider-schakelaar B adds
    ``VNX_WORKER_DISPATCH_ID``, the marker that makes the ``vnx providers`` write verbs refuse
    inside the worker, and the project the worker's switch decisions are for: the one the env
    already carries (the outer launchers stamp the door's), else the one its ``VNX_STATE_DIR``
    names. This innermost launcher starts no resolver process of its own (``resolve=False``).

    An inherited ``CLAUDE_ENV_FILE`` is dropped first: it is a script of the session that fired the
    dispatch and would run before every command of the worker. Only the lane's own passes (OI-3506).
    """
    import provider_switch

    merged_env = os.environ.copy()
    merged_env.pop("CLAUDE_ENV_FILE", None)
    if extra_env:
        merged_env.update({k: v for k, v in extra_env.items() if v is not None})
    if dispatch_id:
        merged_env["VNX_CURRENT_DISPATCH_ID"] = dispatch_id
    merged_env.update(provider_switch.worker_env_stamps(
        dispatch_id, project_id=merged_env.get(provider_switch.PROJECT_ENV),
        state_dir=merged_env.get("VNX_STATE_DIR") or None, resolve=False,
    ))
    if scrub_env_keys:
        for _existing_key in list(merged_env.keys()):
            if any(fnmatch.fnmatchcase(_existing_key, _pattern) for _pattern in scrub_env_keys):
                merged_env.pop(_existing_key, None)
    return merged_env


class SubprocessAdapter:
    """RuntimeAdapter implementation for headless subprocess-based terminals.

    Lifecycle:
      spawn()   — registers config, no subprocess started yet
      deliver() — spawns a claude subprocess with the dispatch instruction
      stop()    — sends SIGTERM (escalates to SIGKILL on timeout)
      observe() — non-blocking poll of process state
      health()  — fast alive check
      session_health() — aggregate across multiple terminal IDs
      shutdown() — stops all tracked processes
    """

    def __init__(self) -> None:
        # terminal_id -> subprocess.Popen
        self._processes: Dict[str, subprocess.Popen] = {}
        # terminal_id -> spawn config (preserved for re-spawn if needed)
        self._configs: Dict[str, Dict[str, Any]] = {}
        # terminal_id -> session_id extracted from init event
        self._session_ids: Dict[str, str] = {}
        # terminal_id -> dispatch_id from most recent deliver()
        self._dispatch_ids: Dict[str, str] = {}
        # Set of terminal_ids that were killed by chunk/total timeout
        self._timed_out: set = set()
        # OI-2066: terminal_id -> total deadline (seconds) for a read that the
        # TOTAL deadline stopped; a chunk (stall) timeout alone never lands here
        self._deadline_exceeded: Dict[str, float] = {}
        self.cancelled: Dict[str, Dict[str, Any]] = {}  # ADR-112: the request that stopped the read
        self.stalled: Dict[str, Dict[str, Any]] = {}  # ADR-112: the evidence of the stall that stopped a guarded read
        # terminal_id -> final returncode captured by stop() or EOF (OI-1120)
        self._returncode_cache: Dict[str, int] = {}
        # terminal_id -> Path of the stderr logfile for the current dispatch
        self._stderr_logfiles: Dict[str, Path] = {}
        # Lazy-loaded EventStore (optional dependency)
        self._event_store = None
        self._event_store_loaded = False

    def was_timed_out(self, terminal_id: str) -> bool:
        """Return True if the last read_events_with_timeout() for terminal_id
        hit chunk_timeout or total_deadline. Callers should check this after
        iteration to classify outcome as failure rather than success."""
        return terminal_id in self._timed_out

    def deadline_exceeded_seconds(self, terminal_id: str) -> Optional[float]:
        """OI-2066: the total deadline, in seconds, when the last
        read_events_with_timeout() for terminal_id was stopped BECAUSE that
        deadline ran out (the plain deadline kill, or a stall window the
        deadline cut short). None for a chunk (stall) timeout alone, a clean
        end, or no read at all — so a caller can say the deadline fired
        without inferring it from how long the run took."""
        return self._deadline_exceeded.get(terminal_id)

    def _stop_on_timeout(
        self, terminal_id: str, what: str, deadline_seconds: Optional[float],
    ) -> None:
        """Log, flag and stop a read that ran out of time.

        ``deadline_seconds`` is passed only when the TOTAL deadline is what
        stopped the read; it is kept for :meth:`deadline_exceeded_seconds`.
        """
        logger.warning("read_events_with_timeout: %s for %s", what, terminal_id)
        self._timed_out.add(terminal_id)
        if deadline_seconds is not None:
            self._deadline_exceeded[terminal_id] = deadline_seconds
        self.stop(terminal_id)

    @property
    def event_store(self):
        """Public accessor for the lazy-loaded EventStore. Returns None if not available."""
        if not self._event_store_loaded:
            self._event_store_loaded = True
            try:
                from event_store import EventStore
                self._event_store = EventStore()
                logger.info("subprocess_adapter: EventStore loaded for stream persistence")
            except ImportError:
                logger.debug("subprocess_adapter: EventStore not available (optional)")
        return self._event_store

    def _get_event_store(self):
        """Deprecated alias for the event_store property. Use event_store instead."""
        return self.event_store

    def adapter_type(self) -> str:
        return "subprocess"

    def capabilities(self) -> frozenset:
        return SUBPROCESS_CAPABILITIES

    # ------------------------------------------------------------------
    # Spawn
    # ------------------------------------------------------------------

    def spawn(self, terminal_id: str, config: Dict[str, Any]) -> SpawnResult:
        """Register terminal config. Does not start a subprocess yet."""
        self._configs[terminal_id] = config
        return SpawnResult(
            success=True,
            transport_ref=f"subprocess:{terminal_id}",
        )

    # ------------------------------------------------------------------
    # Stop
    # ------------------------------------------------------------------

    def stop(self, terminal_id: str) -> StopResult:
        """Terminate subprocess for terminal_id. SIGTERM → SIGKILL on timeout."""
        process = self._processes.get(terminal_id)
        if process is None:
            return StopResult(success=True, was_running=False)

        was_running = process.poll() is None
        if was_running:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass  # process in D-state; can't do more
            except (OSError, ProcessLookupError):
                # Process already gone — treat as success
                pass

        # Cache returncode before removing tracking reference (OI-1120)
        rc = process.poll()
        if rc is not None:
            self._returncode_cache[terminal_id] = rc

        self._processes.pop(terminal_id, None)
        return StopResult(success=True, was_running=was_running)

    # ------------------------------------------------------------------
    # Deliver
    # ------------------------------------------------------------------

    def deliver(
        self,
        terminal_id: str,
        dispatch_id: str,
        attempt_id: Optional[str] = None,
        *,
        instruction: Optional[str] = None,
        model: Optional[str] = None,
        resume_session: Optional[str] = None,
        cwd: Optional[Any] = None,
        extra_env: Optional[Dict[str, str]] = None,
        extra_cli_args: Optional[List[str]] = None,
        role: Optional[str] = None,
        requires_mcp: bool = False,
        scrub_env_keys: Optional[frozenset] = None,
        scope_args: Optional[List[str]] = None, on_spawn: Optional[Callable[[int], None]] = None,
        **kwargs: Any,
    ) -> DeliveryResult:
        """Spawn a claude subprocess with the dispatch instruction.

        instruction and model can be passed directly or pulled from the stored
        config registered via spawn(). dispatch_id is always appended to the
        instruction so the subprocess can identify its work.

        resume_session: if provided, adds --resume <session_id> to the CLI
        command for session continuity.

        cwd: if provided, the subprocess is started in that directory.  Pass
        the agent's project directory (e.g. agents/{role}/) so the headless
        process has the right working context.

        scrub_env_keys: fnmatch-style glob patterns (matched with
        ``fnmatch.fnmatchcase`` against each env var NAME, e.g. ``"*_TOKEN"``) removed
        from the merged environment before Popen. A literal name with no wildcard
        matches only itself, so exact-key sets (e.g. the harness lanes'
        ``_HARNESS_SCRUB_KEYS``) keep working unchanged. See env_scrub_patterns.py for
        the shared default set; callers that spawn a real claude subprocess should pass
        it explicitly rather than relying on the ``None`` default (no scrub) — see
        tests/test_spawn_scrub_env_keys_contract.py for the enforced call-site contract.

        extra_cli_args: if provided, these flags are inserted into the claude
        argv after the standard flags and before --resume/instruction.  Used by
        the DeepSeek-harness lane to force MCP off
        (``--strict-mcp-config --mcp-config '{"mcpServers":{}}'``).  Default
        None preserves byte-identical argv for the existing claude lane.

        role: if provided (or present in the stored config), selects the
        permission profile whose tool allow-list scopes the spawn. A role with
        no worker_permissions.yaml profile but a real agents/<role>/ entry still
        gets a functional, MCP-isolated fallback worker (see
        _build_worker_scope_args). A role absent from EVERY register instead
        refuses the delivery (success=False, failure_reason starting
        "unknown_role: ") before any subprocess spawns (OI-1069 pt.5).

        scope_args: when given, the spawn's whole capability scope, placed after
        the instruction in place of the role's scope (see _resolve_scope_args):
        no ``--dangerously-skip-permissions`` and no role allow-list is added.
        None (every caller but the claude review seat) keeps the role's scope.

        on_spawn: optional ``(child_pid) -> None`` hook, called once immediately
        after ``Popen`` returns and before the stream is read. Used to record
        spawn-time evidence; a raising hook is logged and never fails the
        delivery (ADR-045 §5). Default None adds nothing to the spawn.
        """
        config = self._configs.get(terminal_id, {})
        effective_instruction = instruction or config.get("instruction", dispatch_id)
        effective_model = model or config.get("model", "sonnet")
        effective_role = role or config.get("role")

        sandbox_deny, extra_cli_args, refused = _sandbox_step(cwd, dispatch_id, extra_cli_args, kwargs.get("sandbox", False), extra_env=extra_env, allow_write=kwargs.get("sandbox_allow_write"))
        if refused: return _refused_delivery(terminal_id, dispatch_id, refused)
        # Capability scoping (interim): no ambient MCP + no blanket skip-permissions.
        # The prompt MUST precede the capability-scoping flags. --allowedTools /
        # --disallowedTools are variadic (<tools...>); if the instruction is appended
        # AFTER them it is consumed as a tool value, leaving claude with no prompt
        # ("Error: Input must be provided ... when using --print" -> exit 1). Placing
        # the instruction before the scope args keeps it as the -p prompt positional.
        cmd = _headless_head(effective_model, extra_cli_args, effective_instruction, resume_session)
        try:
            cmd.extend((policy_env := _scope_with_record(effective_role, requires_mcp, scope_args, terminal_id, dispatch_id, kwargs.get("lane")))[0] + sandbox_deny)  # deny args after the prompt: --disallowedTools is variadic
        except PermissionPolicyRefused as exc:
            # Refuse before any subprocess spawns (OI-1069 pt.5): a clean pre-flight rejection.
            return _refused_delivery(terminal_id, dispatch_id, f"{_refusal_slug(exc)}: {exc}")

        # Resolve stderr logfile path.  Writing stderr to an append-mode file
        # rather than subprocess.PIPE prevents pipe-buffer-deadlock when the
        # worker emits >64KB of stderr output (H1 fix).  The file is opened
        # before Popen so we can record the path and surface it for diagnostics.
        stderr_file = self._open_stderr_log(terminal_id, dispatch_id)

        popen_kwargs: Dict[str, Any] = {
            "stdout": subprocess.PIPE,
            # H1 fix: stderr → logfile (not PIPE) to prevent >64KB pipe-buffer deadlock.
            # Falls back to DEVNULL when the logfile cannot be opened.
            "stderr": stderr_file if stderr_file is not None else subprocess.DEVNULL,
            # stdin=DEVNULL: headless -p reads the prompt from argv, not stdin.
            # Inheriting the parent's stdin in a daemon context causes unexpected
            # blocking behaviour when the parent's stdin is a terminal or pipe.
            "stdin": subprocess.DEVNULL,
            "preexec_fn": os.setsid,  # new process group for clean SIGKILL
        }
        if cwd is not None:
            popen_kwargs["cwd"] = str(cwd)
        # Always export the dispatch id so worker commits carry a provenance trace token
        # (prepare-commit-msg hook -> trace_token_validator), closing the dispatch->commit link.
        if extra_env or scrub_env_keys or dispatch_id or policy_env[1]:
            popen_kwargs["env"] = _child_env(dispatch_id, {**(extra_env or {}), **policy_env[1]}, scrub_env_keys)

        # Clear stale session_id before spawning; updated when the init event arrives.
        self._session_ids.pop(terminal_id, None)

        try:
            provider_switch.require("claude", consumer="claude_start", project_id=(popen_kwargs.get("env") or {}).get("VNX_PROJECT_ID"))
            process = subprocess.Popen(cmd, **popen_kwargs)
        except (OSError, provider_switch.ProviderDisabledError) as exc:
            return _refused_delivery(terminal_id, dispatch_id, str(exc))
        finally:
            # Close our file descriptor; the child process inherits its own copy.
            if stderr_file is not None: stderr_file.close()

        # K-4c (ADR-045 §5): the earliest moment the child's pid exists, before anything waits on it.
        _notify_on_spawn(on_spawn, process.pid, terminal_id)

        # Replace any prior process tracking (stop old one first).
        # Use SIGTERM then SIGKILL fallback so a non-responsive prior process
        # can't linger as an orphan after we drop the tracking reference.
        self._stop_prior_process(terminal_id)

        self._processes[terminal_id] = process
        self._dispatch_ids[terminal_id] = dispatch_id

        # OI-877: record the worker's process group so teardown can find
        # dispatch processes that escape the worktree (their repo-root
        # resolves to the main checkout).  Only when the worker runs inside an
        # isolated dispatch worktree — that is the case whose teardown path
        # (remove_dispatch_worktree) reads the registry.  The worker runs with
        # preexec_fn=os.setsid, so its PGID == its PID.  Best-effort: a failed
        # record degrades to worktree-scan-only teardown.
        self._record_worktree_pgid(dispatch_id, cwd, process)

        # Archive previous dispatch events, then clear for new dispatch. On a
        # per-run terminal (plan-gate, OI-2115) the dispatch id names this run's
        # own stream, so a seat starting never archives or clears another seat's.
        self._reset_event_stream(terminal_id, dispatch_id)

        return DeliveryResult(
            success=True,
            terminal_id=terminal_id,
            dispatch_id=dispatch_id,
            pane_id=None,
            path_used="subprocess",
        )

    def _open_stderr_log(self, terminal_id: str, dispatch_id: str):
        """Open the dispatch's append-mode stderr logfile (H1 fix); None on OSError."""
        stderr_log_path = self._resolve_stderr_log_path(terminal_id, dispatch_id)
        try:
            stderr_log_path.parent.mkdir(parents=True, exist_ok=True)
            stderr_file = open(stderr_log_path, "ab")  # noqa: WPS515 — kept open for Popen
        except OSError as exc:
            logger.warning(
                "subprocess_adapter: cannot open stderr log %s (%s); falling back to DEVNULL",
                stderr_log_path, exc,
            )
            stderr_file = None
        self._stderr_logfiles[terminal_id] = stderr_log_path
        return stderr_file

    def _stop_prior_process(self, terminal_id: str) -> None:
        """SIGTERM, then SIGKILL, a still-running prior process of ``terminal_id``."""
        if terminal_id in self._processes:
            old = self._processes[terminal_id]
            if old.poll() is None:
                try:
                    os.killpg(os.getpgid(old.pid), signal.SIGTERM)
                    try:
                        old.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(os.getpgid(old.pid), signal.SIGKILL)
                        try:
                            old.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
                except (OSError, ProcessLookupError):
                    pass

    @staticmethod
    def _record_worktree_pgid(dispatch_id: str, cwd: Optional[Any], process: Any) -> None:
        """OI-877: best-effort pgid record of a worktree worker; SV-1c: repo through git."""
        if dispatch_id and cwd is not None:
            try:
                _wt = Path(cwd).resolve()
                if _wt.name.startswith("dispatch-"):
                    from dispatch_process_registry import record_dispatch_pgids
                    from worktree_location import repo_root_of_worktree
                    _repo = repo_root_of_worktree(_wt)
                    if _repo is None:
                        logger.warning(
                            "subprocess_adapter: no repo for worktree %s; pgid of %s not recorded",
                            _wt, dispatch_id)
                        return
                    record_dispatch_pgids(
                        dispatch_id,
                        [os.getpgid(process.pid)],
                        repo_root=_repo,
                    )
            except Exception as _rec_exc:
                logger.debug(
                    "subprocess_adapter: dispatch pgid record failed for %s: %s",
                    dispatch_id,
                    _rec_exc,
                )

    def _reset_event_stream(self, terminal_id: str, dispatch_id: str) -> None:
        """Archive the previous dispatch's events, then clear for this dispatch."""
        es = self._get_event_store()
        if es is not None:
            last = es.last_event(terminal_id, dispatch_id=dispatch_id)
            prev_dispatch_id = last.get("dispatch_id") if last else None
            es.clear(terminal_id, archive_dispatch_id=prev_dispatch_id or None, dispatch_id=dispatch_id)

    # ------------------------------------------------------------------
    # Stream event parsing & normalization
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_cli_event(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Normalize a raw CLI stream-json event to dashboard-friendly format.

        The CLI emits types like ``system``, ``assistant``, ``user`` with nested
        content blocks.  The dashboard expects flat semantic types: ``init``,
        ``thinking``, ``tool_use``, ``tool_result``, ``text``, ``result``,
        ``error``.

        A single ``assistant`` event may contain multiple content blocks, so
        this method can return more than one normalized event.

        Events that are already in dashboard format (e.g. test fixtures) pass
        through unchanged.
        """
        event_type = payload.get("type", "")
        event_subtype = payload.get("subtype", "")

        # system + init → init
        if event_type == "system" and event_subtype == "init":
            return [{"type": "init", "data": {
                "session_id": payload.get("session_id"),
                "model": payload.get("model"),
            }}]

        # assistant → split by content block type
        if event_type == "assistant":
            message = payload.get("message", {})
            content_blocks = message.get("content", [])
            normalized: List[Dict[str, Any]] = []
            for block in content_blocks:
                block_type = block.get("type", "")
                if block_type == "thinking":
                    normalized.append({"type": "thinking", "data": {
                        "thinking": block.get("thinking", ""),
                    }})
                elif block_type == "tool_use":
                    normalized.append({"type": "tool_use", "data": {
                        "name": block.get("name", ""),
                        "input": block.get("input", {}),
                        "id": block.get("id", ""),
                    }})
                elif block_type == "text":
                    normalized.append({"type": "text", "data": {
                        "text": block.get("text", ""),
                    }})
            return normalized

        # user → extract tool_result blocks
        if event_type == "user":
            message = payload.get("message", {})
            content_blocks = message.get("content", [])
            normalized = []
            for block in content_blocks:
                if block.get("type") == "tool_result":
                    content = block.get("content", "")
                    if isinstance(content, list):
                        text_parts = [c.get("text", "") for c in content if isinstance(c, dict)]
                        content = "\n".join(text_parts)
                    normalized.append({"type": "tool_result", "data": {
                        "tool_use_id": block.get("tool_use_id", ""),
                        "content": content,
                    }})
            return normalized

        # result → result (extract useful fields including token usage when present)
        if event_type == "result":
            result_data: dict = {
                "text": payload.get("result", ""),
                "subtype": event_subtype,
                "session_id": payload.get("session_id"),
            }
            _usage = payload.get("usage")
            if isinstance(_usage, dict) and _usage:
                result_data["usage"] = _usage
            # R6 (OI-2039): the CLI's own statement that the session ended in an
            # error. Kept so a reader of the archive can refuse a failed run's
            # final answer; a payload without the field adds nothing.
            if isinstance(payload.get("is_error"), bool):
                result_data["is_error"] = payload["is_error"]
            return [{"type": "result", "data": result_data}]

        # rate_limit_event → skip (not dashboard-relevant)
        if event_type == "rate_limit_event":
            return []

        # Already-normalized events (test fixtures, future formats) — pass through
        return [{"type": event_type, "data": payload}]

    def read_events(self, terminal_id: str) -> Iterator[StreamEvent]:
        """Yield parsed StreamEvents from subprocess stdout line-by-line.

        Reads until EOF (process exited or pipe closed). Malformed NDJSON lines
        are logged as warnings and skipped — they do not raise.

        Raw CLI events are normalized to dashboard-friendly types before
        yielding and persisting.  The first ``init`` event's session_id is
        stored and retrievable via get_session_id().
        """
        process = self._processes.get(terminal_id)
        if process is None or process.stdout is None:
            return

        for raw_line in process.stdout:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\n")
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                logger.warning(
                    "subprocess_adapter: malformed NDJSON line for %s (skipped): %r",
                    terminal_id,
                    line[:200],
                )
                continue

            # Extract session_id before normalization (both CLI and test formats)
            event_type = payload.get("type", "")
            event_subtype = payload.get("subtype", "")
            session_id: Optional[str] = payload.get("session_id")

            is_init = (
                (event_type == "system" and event_subtype == "init")
                or event_type == "init"
            )
            if is_init and session_id:
                self._session_ids[terminal_id] = session_id

            # Normalize CLI event to dashboard-friendly format
            normalized_events = self._normalize_cli_event(payload)

            dispatch_id = self._dispatch_ids.get(terminal_id, "")
            es = self._get_event_store()

            for norm in normalized_events:
                if es is not None:
                    es.append(terminal_id, norm, dispatch_id=dispatch_id)
                yield StreamEvent(
                    type=norm["type"],
                    data=norm.get("data", {}),
                    session_id=session_id if is_init else None,
                )

        # Cache returncode at EOF (mirrors read_events_with_timeout OI-1120 fix):
        # stop() may not be called if the caller simply exhausts the iterator, so
        # we capture the returncode here to ensure get_returncode() is consistent.
        rc = _reap_at_eof(process)
        if rc is not None:
            self._returncode_cache[terminal_id] = rc

    def read_events_with_timeout(
        self, terminal_id: str, chunk_timeout: float = 300.0, total_deadline: float = 900.0,
        cancel_request: Optional[Callable[[], Optional[Dict[str, Any]]]] = None, guard: Optional[ReadGuard] = None,
    ) -> Iterator[StreamEvent]:
        """Like read_events() but with timeout protection.

        chunk_timeout: max seconds to wait for the next line of output.
            Default 300s. Override with VNX_CHUNK_TIMEOUT env var.
        total_deadline: max total seconds for the entire read.
            Default 900s. Override with VNX_TOTAL_DEADLINE env var.

        On timeout, or once *cancel_request* answers a request (ADR-112), the subprocess is killed via stop() and iteration ends.
        With a *guard* neither limit applies, only a cancel or a stall (``self.stalled``); without *cancel_request* it is a ValueError.
        """
        if guard is not None and not cancel_request:
            raise ValueError("a guarded read has no time limit, so it needs a cancel_request (ADR-112 decision 10)")
        chunk_timeout = _env_seconds("VNX_CHUNK_TIMEOUT", chunk_timeout)
        total_deadline = _env_seconds("VNX_TOTAL_DEADLINE", total_deadline)
        # OI-903: the chunk (stall) timeout must scale with the total deadline so a
        # long deadline stays the binding constraint. Skipped when VNX_CHUNK_TIMEOUT
        # is set explicitly — env overrides retain top precedence.
        if guard is not None:
            chunk_timeout = total_deadline = math.inf
        elif "VNX_CHUNK_TIMEOUT" not in os.environ:
            chunk_timeout = coerce_chunk_stall(chunk_timeout, total_deadline)
        # Clear any prior timeout flags for this terminal
        self._timed_out.discard(terminal_id)
        for ended_by in (self._deadline_exceeded, self.stalled): ended_by.pop(terminal_id, None)
        process = self._processes.get(terminal_id)
        if process is None or process.stdout is None:
            return

        start_time = time.time()
        fd = process.stdout.fileno()
        poll = _CancelPoll(self, terminal_id, cancel_request, guard) if cancel_request else None
        line_buffer = b""  # accumulate bytes until a full line is available (OI-1123)

        while True:
            elapsed = time.time() - start_time
            if elapsed > total_deadline:
                self._stop_on_timeout(
                    terminal_id, f"total deadline ({total_deadline:.0f}s) exceeded", total_deadline,
                )
                break

            remaining = min(chunk_timeout, total_deadline - elapsed)
            ready = poll.wait(process, remaining) if poll else select.select([fd], [], [], remaining)[0]
            if poll and poll.ended: break

            if not ready:
                # OI-2066: a wait the deadline cut short ended AT the deadline.
                deadline_hit = remaining < chunk_timeout
                self._stop_on_timeout(
                    terminal_id,
                    f"{'deadline-compressed stall' if deadline_hit else 'chunk timeout'} "
                    f"({remaining:.0f}s)",
                    total_deadline if deadline_hit else None,
                )
                break

            # Non-blocking raw read: select() says data is available, but readline()
            # would block waiting for '\n' if only a partial line arrived (OI-1123).
            # os.read() consumes whatever bytes are ready without blocking.
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break  # fd closed (process killed)

            if not chunk:
                # EOF: process exited; cache returncode (OI-1120)
                rc = _reap_at_eof(process)
                if rc is not None:
                    self._returncode_cache[terminal_id] = rc
                break

            line_buffer += chunk
            while b"\n" in line_buffer:
                raw_line, line_buffer = line_buffer.split(b"\n", 1)
                line = raw_line.decode("utf-8", errors="replace")
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning(
                        "subprocess_adapter: malformed NDJSON line for %s (skipped): %r",
                        terminal_id, line[:200],
                    )
                    if poll: poll.tell("unparsed_line")
                    continue

                # Extract session_id before normalization
                event_type = payload.get("type", "")
                event_subtype = payload.get("subtype", "")
                session_id: Optional[str] = payload.get("session_id")

                is_init = (
                    (event_type == "system" and event_subtype == "init")
                    or event_type == "init"
                )
                if is_init and session_id:
                    self._session_ids[terminal_id] = session_id

                # Normalize and yield
                normalized_events = self._normalize_cli_event(payload)
                dispatch_id = self._dispatch_ids.get(terminal_id, "")
                es = self._get_event_store()

                for norm in normalized_events:
                    if es is not None:
                        es.append(terminal_id, norm, dispatch_id=dispatch_id)
                    if poll: poll.tell("heard", norm["type"], norm.get("data", {}))
                    yield StreamEvent(
                        type=norm["type"],
                        data=norm.get("data", {}),
                        session_id=session_id if is_init else None,
                    )

    def get_session_id(self, terminal_id: str) -> Optional[str]:
        """Return session_id extracted from the init event, or None.

        Will be None if read_events() has not yet yielded the init event for
        this terminal_id.
        """
        return self._session_ids.get(terminal_id)

    def get_stderr_log_path(self, terminal_id: str) -> Optional[Path]:
        """Return the stderr logfile path for the current/last dispatch of terminal_id.

        Returns None if no deliver() has been called for this terminal_id yet.
        The file may not exist if the process has not been spawned or the log dir
        was not writable.
        """
        return self._stderr_logfiles.get(terminal_id)

    def _resolve_stderr_log_path(self, terminal_id: str, dispatch_id: str) -> Path:
        """Return the path for the stderr logfile for a given terminal/dispatch pair.

        Derived from VNX_DATA_DIR when available, otherwise falls back to a
        sibling directory of this module file.  Pattern mirrors the log_dir
        convention in tmux_interactive_dispatch.py (state_dir.parent / "logs").
        """
        vnx_data_dir = os.environ.get("VNX_DATA_DIR", "")
        if vnx_data_dir:
            log_dir = Path(vnx_data_dir) / "logs" / "subprocess"
        else:
            # Fall back to the canonical resolver (VNX_HOME + project-marker aware).
            # A __file__.parents[3] walk would resolve the keystone
            # (~/.vnx-system/current/.vnx-data) in a central install. See #1023.
            from vnx_paths import resolve_paths
            log_dir = Path(resolve_paths()["VNX_DATA_DIR"]) / "logs" / "subprocess"
        return log_dir / f"{terminal_id}_{dispatch_id}.stderr.log"

    # ------------------------------------------------------------------
    # Observe
    # ------------------------------------------------------------------

    def observe(self, terminal_id: str) -> ObservationResult:
        """Non-blocking process state probe."""
        process = self._processes.get(terminal_id)
        if process is None:
            # Check if config was registered (spawned but not yet delivered)
            exists = terminal_id in self._configs
            return ObservationResult(
                exists=exists,
                responsive=False,
                transport_state={"surface_exists": exists, "process_alive": False},
            )

        alive = process.poll() is None
        return ObservationResult(
            exists=True,
            responsive=alive,
            transport_state={
                "surface_exists": True,
                "process_alive": alive,
                "pid": process.pid,
                "returncode": process.returncode,
            },
        )

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    def health(self, terminal_id: str) -> HealthResult:
        """Fast health check — O(1), no blocking."""
        process = self._processes.get(terminal_id)
        if process is None:
            surface = terminal_id in self._configs
            return HealthResult(
                healthy=False,
                surface_exists=surface,
                process_alive=False,
                details={"terminal_id": terminal_id, "has_process": False},
            )

        alive = process.poll() is None
        return HealthResult(
            healthy=alive,
            surface_exists=True,
            process_alive=alive,
            details={
                "terminal_id": terminal_id,
                "pid": process.pid,
                "returncode": process.returncode,
            },
        )

    def session_health(self, terminal_ids: List[str]) -> SessionHealthResult:
        """Aggregate health across multiple terminal IDs."""
        terminals: Dict[str, HealthResult] = {}
        degraded: List[str] = []
        for tid in terminal_ids:
            h = self.health(tid)
            terminals[tid] = h
            if not h.healthy:
                degraded.append(tid)
        session_exists = any(h.surface_exists for h in terminals.values())
        return SessionHealthResult(
            session_exists=session_exists,
            terminals=terminals,
            degraded_terminals=degraded,
        )

    # ------------------------------------------------------------------
    # Unsupported optional operations
    # ------------------------------------------------------------------

    def attach(self, terminal_id: str):  # type: ignore[return]
        from adapter_types import AttachResult, UnsupportedCapability
        raise UnsupportedCapability("attach", adapter_type="subprocess")

    def inspect(self, terminal_id: str):  # type: ignore[return]
        from adapter_types import InspectionResult, UnsupportedCapability
        raise UnsupportedCapability("inspect", adapter_type="subprocess")

    def reheal(self, terminal_id: str):  # type: ignore[return]
        from adapter_types import RehealResult, UnsupportedCapability
        raise UnsupportedCapability("reheal", adapter_type="subprocess")

    # ------------------------------------------------------------------
    # Auto-Report Pipeline Trigger
    # ------------------------------------------------------------------

    @staticmethod
    def _auto_report_enabled() -> bool:
        import config_runtime

        return config_runtime.get_bool("VNX_AUTO_REPORT")

    def trigger_report_pipeline(
        self,
        terminal_id: str,
        dispatch_id: str,
        *,
        cwd: Optional[str] = None,
        project_root: Optional[str] = None,
        gate: str = "",
        track: str = "",
        pr_id: str = "",
    ) -> bool:
        """Write an extraction trigger file for the auto-report pipeline.

        Mirrors the stop_report_hook.sh output so subprocess completions feed
        the same pipeline as interactive session Stop hook firings.

        Gate: only runs when VNX_AUTO_REPORT=1 is set. Returns True when trigger
        file is written, False when skipped or on error.

        Non-blocking — does not invoke any subprocess or LLM.
        """
        if not self._auto_report_enabled():
            return False

        terminal_map = {"T1": "A", "T2": "B", "T3": "C"}
        if terminal_id not in terminal_map:
            logger.debug(
                "trigger_report_pipeline: %s is not a worker terminal, skipping",
                terminal_id,
            )
            return False

        # Resolve project root
        if project_root is None:
            vnx_data_env = os.environ.get("VNX_DATA_DIR", "")
            if vnx_data_env:
                project_root = str(Path(vnx_data_env).parent)
            else:
                # A raw __file__ upward walk for an EXISTING .vnx-data resolves
                # the KEYSTONE (not the project root) in a central install if the
                # keystone happens to contain a stray .vnx-data/. See #1023.
                try:
                    lib_dir = str(Path(__file__).resolve().parent)
                    if lib_dir not in sys.path:
                        sys.path.insert(0, lib_dir)
                    from vnx_paths import resolve_paths
                    project_root = resolve_paths()["PROJECT_ROOT"]
                except Exception:
                    search = Path(__file__).resolve()
                    for _ in range(6):
                        search = search.parent
                        if (search / ".vnx-data").is_dir():
                            project_root = str(search)
                            break

        if project_root is None:
            logger.warning(
                "trigger_report_pipeline: could not resolve project root for %s",
                terminal_id,
            )
            return False

        vnx_data_dir = os.environ.get("VNX_DATA_DIR", str(Path(project_root) / ".vnx-data"))
        pipeline_dir = Path(vnx_data_dir) / "state" / "report_pipeline"
        pipeline_dir.mkdir(parents=True, exist_ok=True)

        # Infer track from terminal if not provided
        effective_track = track or terminal_map.get(terminal_id, "")

        session_id = self._session_ids.get(terminal_id, "")
        effective_cwd = cwd or str(Path(project_root) / ".claude" / "terminals" / terminal_id)

        trigger = {
            "trigger_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "dispatch_id": dispatch_id,
            "terminal": terminal_id,
            "track": effective_track,
            "gate": gate,
            "pr_id": pr_id,
            "session_id": session_id,
            "transcript_path": "",
            "cwd": effective_cwd,
            "project_root": project_root,
            "source": "subprocess",
        }

        trigger_file = pipeline_dir / f"{dispatch_id}.trigger.json"
        try:
            trigger_file.write_text(json.dumps(trigger, indent=2))
            logger.info(
                "trigger_report_pipeline: wrote trigger for %s → %s",
                dispatch_id,
                trigger_file,
            )
            return True
        except OSError as exc:
            logger.warning(
                "trigger_report_pipeline: failed to write trigger for %s: %s",
                dispatch_id,
                exc,
            )
            return False

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self, graceful: bool = True) -> None:
        """Stop all tracked subprocesses."""
        for terminal_id in list(self._processes.keys()):
            self.stop(terminal_id)
