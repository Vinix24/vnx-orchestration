"""claude_spawn.py — Claude-specific spawn handler extracted from subprocess_dispatch.

Extracted in Wave 4.6 PR-4.6.2.  This module owns the "pure spawn+stream" slice:

  1. Spawn ``claude -p --output-format stream-json`` via SubprocessAdapter.
  2. Read the NDJSON event stream; write normalized events to EventStore (via
     SubprocessAdapter) and optionally call ``event_writer`` per event.
  3. Tick ``health_monitor`` on each event.
  4. Invoke the optional ``on_event`` callback per event; return False from it
     to stop the stream early (used by delivery.py for rotation detection).

Callers handle: lease/manifest/receipt/event-archive/retry/pattern-confidence.

BILLING SAFETY: only ``subprocess.Popen(["claude", ...])`` is invoked via
SubprocessAdapter.  No Anthropic SDK is imported anywhere in this module.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# Ensure scripts/lib/ is on sys.path so sibling modules are importable regardless
# of whether this module is loaded via subprocess_dispatch or directly in tests.
_LIB_DIR = str(Path(__file__).resolve().parents[1])
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from subprocess_adapter import ReadGuard, SubprocessAdapter  # noqa: E402 (path-setup above)
import provider_switch  # scripts/lib, added to the path above

logger = logging.getLogger(__name__)

_SWITCH_CONSUMER = "claude_spawn.spawn_claude"
_BASE_URL_ENV = "ANTHROPIC_BASE_URL"


def _received_env_value(
    name: str, extra_env: Optional[Dict[str, str]], scrub_env_keys: frozenset,
) -> Optional[str]:
    """The value ``name`` has in the env SubprocessAdapter.deliver builds for the child.

    ``extra_env`` over the process env (a None value does not override), and nothing when a
    scrub pattern matches the name, exactly as ``deliver`` merges and scrubs.
    """
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in (scrub_env_keys or ())):
        return None
    value = (extra_env or {}).get(name)
    if value is None:
        value = os.environ.get(name)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _env_seconds(name: str, default: float) -> float:
    """``float(os.environ[name])``, or ``default`` when it is unset or not a number."""
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def _switch_family(
    model: str, extra_env: Optional[Dict[str, str]], scrub_env_keys: frozenset, *,
    base_url_family: Optional[str], project_id: Optional[str],
) -> Optional[str]:
    """The family the provider switch decides this spawn on, or None: no redirect is claude.

    ``base_url_family`` is the family a harness lane names for its own redirect: the decision is
    on that family, whatever host the redirect points at (a proxy URL on
    any host or port). Without one, an ``ANTHROPIC_BASE_URL`` in the env the child receives is
    mapped by host, an OpenRouter host to the maker of ``model``. A host the map does not know
    raises ``ProviderDisabledError`` with the host decision (``unknown-identifier``); a label
    that is not a switchable family raises ``ValueError``.
    """
    if base_url_family is not None:
        if base_url_family not in provider_switch.SWITCHABLE_FAMILIES:
            raise ValueError(
                f"base_url_family={base_url_family!r} is not a switchable family "
                f"({', '.join(provider_switch.SWITCHABLE_FAMILIES)}): it names the family a "
                "harness redirect reaches, never a class the switch does not govern"
            )
        return base_url_family
    base_url = _received_env_value(_BASE_URL_ENV, extra_env, scrub_env_keys)
    if base_url is None:
        return None
    try:
        return provider_switch.family_of_host(base_url, model=model)
    except provider_switch.UnknownProviderError:
        raise provider_switch.ProviderDisabledError(provider_switch.decide_host(
            base_url, consumer=_SWITCH_CONSUMER, project_id=project_id, model=model,
        )) from None


@dataclass
class ClaudeSpawnResult:
    """Return value from spawn_claude(); carries spawn outcome back to the caller."""

    returncode: int
    # Final ``result`` event data from the claude subprocess (agent_message + metadata).
    # Empty dict when the subprocess exited before emitting a result event.
    completion: Dict[str, Any]
    # Number of normalized events processed by the event loop.
    events_written: int
    # session_id extracted from the init event; None when the stream never
    # emitted an init or when delivery failed before the stream began.
    session_id: Optional[str]
    # True when chunk_timeout or total_deadline was breached and the subprocess
    # was killed by the timeout guard in SubprocessAdapter.
    timed_out: bool
    # True when on_event() returned False, causing early stream termination
    # (e.g. context-rotation threshold crossed).
    stopped_early: bool = False
    # Set when an exception terminated the stream read; forwarded to receipt.
    error: Optional[str] = None
    # Token usage extracted from the result event (input_tokens, output_tokens,
    # cache_read_input_tokens). None when the stream never emitted a result event
    # with usage data or when the SubprocessAdapter version does not forward it.
    token_usage: Optional[Dict[str, Any]] = None
    # Accumulated text output from the model. Populated from stream-json 'text'
    # events (incremental chunks); falls back to result event 'text' field.
    # Workers write their own reports; this field is additive for benchmark/utility callers.
    completion_text: str = ""
    # Raw model id the claude CLI reported in the init event (e.g.
    # ``claude-sonnet-5-5``), i.e. what the requested alias actually resolved
    # to. None when the stream never emitted an init event with a model.
    model_resolved: Optional[str] = None
    # OI-2066: the total deadline, in seconds, when SubprocessAdapter stopped
    # the stream BECAUSE that deadline ran out (see
    # SubprocessAdapter.deadline_exceeded_seconds). None for a chunk (stall)
    # timeout alone and for every other outcome; ``timed_out`` covers both.
    # provider_dispatch stamps it into the report as deadline_exceeded +
    # deadline_seconds.
    deadline_exceeded_seconds: Optional[float] = None
    # ADR-043 (K2a-2): set when the claude process never started — the delivery
    # was refused before Popen (unknown role) or Popen itself failed. The cost
    # ledger books that attempt as a zero line (unavailable:spawn_refused).
    spawn_refused: Optional[str] = None
    cancelled: Optional[Dict[str, Any]] = None  # ADR-112: the cancel request the stream was stopped on
    stalled: Optional[Dict[str, Any]] = None  # ADR-112: the evidence of the stall a guarded stream was stopped on
    # Internal: the SubprocessAdapter instance used for this spawn.
    # Callers may use this for post-spawn cleanup (event_store.clear,
    # trigger_report_pipeline) to ensure the same session_id and state are
    # available.  Not included in repr to avoid verbose output.
    _adapter: Any = field(default=None, repr=False)

    def frontmatter_fields(self) -> Dict[str, Any]:
        usage = self.token_usage or {}
        return {
            "provider": "claude",
            "sub_provider": "anthropic",
            "exit_code": self.returncode,
            "token_usage": {
                "input": int(usage.get("input_tokens", 0) or 0),
                "output": int(usage.get("output_tokens", 0) or 0),
                "cache_read": int(usage.get("cache_read_input_tokens", 0) or 0),
            },
        }


def _deliver_refused(
    adapter: SubprocessAdapter, terminal_id: str, failure_reason: Optional[str],
) -> ClaudeSpawnResult:
    """The result of a spawn whose delivery was refused before claude started (ADR-043 K2a-2)."""
    logger.warning(
        "spawn_claude: SubprocessAdapter.deliver() failed for %s — %s",
        terminal_id,
        failure_reason,
    )
    return ClaudeSpawnResult(
        returncode=1,
        completion={},
        events_written=0,
        session_id=None,
        timed_out=False, spawn_refused=f"deliver_failed: {failure_reason}",
        _adapter=adapter,
    )


def _reader_options(cancel_request: Optional[Callable], guard: Optional[ReadGuard]) -> Dict[str, Any]:
    """What the reader gets on top of the clocks; refused here, a guard without a cancel leaves no child behind."""
    if guard is not None and not cancel_request:
        raise ValueError("a guarded spawn has no time limit, so it needs a cancel_request (ADR-112 decision 10)")
    return {name: value for name, value in (("cancel_request", cancel_request), ("guard", guard)) if value is not None}


def spawn_claude(
    prompt: str,
    model: str,
    dispatch_id: str,
    terminal_id: str,
    *,
    event_writer: Optional[Callable[..., None]] = None,
    health_monitor: Optional[Any] = None,
    on_event: Optional[Callable[[Any], Optional[bool]]] = None,
    extra_env: Optional[Dict[str, str]] = None,
    extra_cli_args: Optional[list] = None,
    cwd: Optional[Any] = None,
    resume_session: Optional[str] = None,
    skip_permissions: bool = False,
    chunk_timeout: float = 300.0,
    total_deadline: float = 900.0,
    role: Optional[str] = None,
    requires_mcp: bool = False,
    scrub_env_keys: frozenset,
    base_url_family: Optional[str] = None,
    scope_args: Optional[List[str]] = None, on_spawn: Optional[Callable[[int], None]] = None,
    cancel_request: Optional[Callable[[], Optional[Dict[str, Any]]]] = None, guard: Optional[ReadGuard] = None, **kwargs: Any,
) -> ClaudeSpawnResult:
    """Spawn ``claude -p --output-format stream-json`` and consume the event stream.

    Returns ClaudeSpawnResult on completion (success OR controlled failure).
    Caller is responsible for lease acquisition/release, manifest write,
    receipt emission, event archive, and retry loop.

    Parameters
    ----------
    prompt:
        Fully assembled dispatch instruction (post-assembly, with skill context
        and permission profile already injected by the caller).
    model:
        Claude model identifier, e.g. ``"sonnet"``, ``"haiku"``.
    dispatch_id:
        Dispatch identifier forwarded to SubprocessAdapter and EventStore.
    terminal_id:
        Worker terminal, e.g. ``"T1"``.
    event_writer:
        Optional callback ``(terminal_id, event_dict, dispatch_id=...)`` called
        for every normalized event in addition to SubprocessAdapter's internal
        EventStore write.  Designed for future providers that won't use
        SubprocessAdapter internally; for claude, SubprocessAdapter already
        writes to EventStore so callers should pass ``None`` to avoid double writes.
    health_monitor:
        Optional WorkerHealthMonitor instance.  ``health_monitor.update(event)``
        is called on every event; stuck-event logging runs at SLOW_THRESHOLD.
    on_event:
        Optional per-event callback ``(StreamEvent) -> bool|None``.  Return
        ``False`` to stop the stream early (delivery.py uses this for context
        rotation detection).  ``None`` or any truthy return continues.
    extra_env:
        Environment variables merged into the worker subprocess environment
        (used for VNX identity propagation).
    extra_cli_args:
        Extra ``claude`` CLI flags inserted before the instruction.  Forwarded
        verbatim to SubprocessAdapter.deliver().  The DeepSeek-harness lane uses
        this to force MCP off; None preserves byte-identical argv for the
        default claude lane.
    cwd:
        Working directory for the claude subprocess.
    resume_session:
        Prior session ID for ``--resume`` (session continuity).
    skip_permissions:
        Forwarded for interface parity with future providers; currently unused.
        SubprocessAdapter's posture is resolved by ``_build_worker_scope_args``:
        scoped by default (acceptEdits + empty MCP + the ``mcp__*`` deny + the
        role allow-list), with ``--dangerously-skip-permissions`` reached only
        through the explicit falsy ``VNX_WORKER_SCOPED`` opt-out.
    role:
        Dispatch role forwarded to SubprocessAdapter.deliver so role-specific
        capability scoping is applied (tool allow-list, MCP isolation). Falls
        back to the default code-worker profile when None.
    requires_mcp:
        When True, the worker retains its normal ambient MCP config instead of
        the default force-empty posture. Forwarded to SubprocessAdapter.deliver.
    chunk_timeout:
        Max seconds to wait for the next output chunk.  Override with
        ``VNX_CHUNK_TIMEOUT`` env var.
    total_deadline:
        Max total seconds for the entire dispatch.  Override with
        ``VNX_TOTAL_DEADLINE`` env var.
    scrub_env_keys:
        REQUIRED, no default. fnmatch-style glob patterns removed from the child
        env before Popen (see subprocess_adapter.SubprocessAdapter.deliver and
        env_scrub_patterns.DEFAULT_SCRUB_KEY_PATTERNS). A caller that spawns a real
        claude subprocess must pass the default set explicitly; a caller that
        intentionally wants no scrubbing (e.g. a test that mocks SubprocessAdapter
        out entirely) must pass ``frozenset()`` explicitly. There is no safe
        implicit default — measured 2026-09-03: three of five production callers
        silently forwarded the full ambient environment, secrets included, because
        the old ``None`` default made omission invisible.
        tests/test_spawn_scrub_env_keys_contract.py statically enforces that every
        git-tracked, non-test call site supplies this keyword.
    base_url_family:
        The provider family behind the ``ANTHROPIC_BASE_URL`` this spawn's env carries, named
        by a harness lane that sets that redirect itself (``glm``, ``deepseek``). None (every
        other caller) leaves the decision to the host map.
    scope_args:
        The spawn's whole capability scope, forwarded to SubprocessAdapter.deliver,
        which puts it after the prompt in place of the role's scope: neither
        ``--dangerously-skip-permissions`` nor a role allow-list is added. The
        claude review seat (claude_gate_lane) passes its read-only allow-list here.
        None (every other caller) keeps the role's scope, byte-identical argv.
    on_spawn:
        Optional ``(child_pid) -> None`` hook forwarded to SubprocessAdapter.deliver;
        called once right after the child exists (ADR-045 §5). A raising hook is
        logged and never fails the spawn. None (every caller but the K-4c claude
        headless lane) adds nothing to the spawn.
    cancel_request: forwarded to read_events_with_timeout (ADR-112); only the claude build lane passes one.
    guard: forwarded likewise; it replaces both clocks, and without a cancel_request it raises ValueError before the launch.
    **kwargs:
        Accepted for forward-compatibility; ignored.

    Raises ``provider_switch.ProviderDisabledError`` before any launch when the operator
    switched off the family behind the env the child receives (``extra_env`` over the process
    env, after ``scrub_env_keys``): the ``base_url_family`` a harness names, else the family
    of the ``ANTHROPIC_BASE_URL`` host (an OpenRouter host decided on the maker of ``model``),
    and a host the switch's host map does not know. An Anthropic host, or no redirect, is
    claude, which the switch never refuses. The decision is for the project that env carries.
    """
    switch_project = _received_env_value(provider_switch.PROJECT_ENV, extra_env, scrub_env_keys)
    switch_family = _switch_family(model, extra_env, scrub_env_keys, base_url_family=base_url_family,
                                   project_id=switch_project)
    if switch_family is not None:
        provider_switch.require(switch_family, consumer=_SWITCH_CONSUMER, project_id=switch_project)
    try:
        from worker_health_monitor import HealthStatus, SLOW_THRESHOLD
    except ImportError:
        HealthStatus = None  # type: ignore[assignment]
        SLOW_THRESHOLD = 120.0

    # Apply env overrides (same logic as delivery.py for byte-identical timeouts).
    chunk_timeout = _env_seconds("VNX_CHUNK_TIMEOUT", chunk_timeout)
    total_deadline = _env_seconds("VNX_TOTAL_DEADLINE", total_deadline)

    adapter, reader_options = SubprocessAdapter(), _reader_options(cancel_request, guard)
    deliver_result = adapter.deliver(
        terminal_id,
        dispatch_id,
        instruction=prompt,
        model=model,
        cwd=cwd,
        resume_session=resume_session,
        extra_env=extra_env,
        extra_cli_args=extra_cli_args,
        role=role,
        requires_mcp=requires_mcp,
        scrub_env_keys=scrub_env_keys,
        # K-4c (ADR-045 §5): the child's pid, the moment it exists.
        scope_args=scope_args, on_spawn=on_spawn, **{k: kwargs[k] for k in ("sandbox", "sandbox_allow_write") if kwargs.get(k)},
    )

    if not deliver_result.success:
        return _deliver_refused(adapter, terminal_id, deliver_result.failure_reason)

    # Wire event_store into health_monitor so STUCK events persist to NDJSON
    # (mirrors _wire_event_store_into_health in delivery.py).
    if health_monitor is not None:
        es = adapter.event_store
        if es is not None and getattr(health_monitor, "_event_store", None) is None:
            health_monitor._event_store = es

    completion: Dict[str, Any] = {}
    events_written = 0
    stopped_early = False
    last_stuck_log = 0.0
    token_usage: Optional[Dict[str, Any]] = None
    text_parts: List[str] = []
    model_resolved: Optional[str] = None

    try:
        for event in adapter.read_events_with_timeout(
            terminal_id,
            chunk_timeout=chunk_timeout,
            total_deadline=total_deadline, **reader_options,
        ):
            events_written += 1
            model_resolved, completion, token_usage = _absorb_event(
                event, text_parts, model_resolved, completion, token_usage,
            )

            # Tick health monitor; run stuck-event logging at threshold.
            if health_monitor is not None:
                last_stuck_log = _tick_health(
                    health_monitor, event, HealthStatus, SLOW_THRESHOLD, last_stuck_log,
                )

            # Optional secondary event_writer (for future provider parity).
            if event_writer is not None:
                _forward_event(event_writer, terminal_id, event, dispatch_id)

            # Per-event callback — return False to stop stream (e.g. rotation).
            if on_event is not None and _on_event_stops(on_event, event, adapter, terminal_id):
                stopped_early = True
                break

    except (subprocess.SubprocessError, json.JSONDecodeError, OSError) as e:
        return _stream_failure_result(
            adapter, dispatch_id, terminal_id, e, events_written, text_parts, model_resolved,
        )

    return _final_result(
        adapter, terminal_id, completion, events_written, stopped_early, token_usage,
        text_parts, model_resolved,
    )


def _final_result(
    adapter: SubprocessAdapter, terminal_id: str, completion: Dict[str, Any], events_written: int,
    stopped_early: bool, token_usage: Optional[Dict[str, Any]], text_parts: List[str],
    model_resolved: Optional[str],
) -> ClaudeSpawnResult:
    """The result of a stream that ended normally (or by on_event); returncode falls back to 1."""
    obs = adapter.observe(terminal_id)
    returncode: Optional[int] = obs.transport_state.get("returncode")
    if returncode is None:
        returncode = getattr(adapter, "_returncode_cache", {}).get(terminal_id)
    if returncode is None:
        returncode = 1

    completion_text = "".join(text_parts) or (completion.get("text", "") if isinstance(completion, dict) else "")
    return ClaudeSpawnResult(
        returncode=returncode,
        completion=completion,
        events_written=events_written,
        session_id=adapter.get_session_id(terminal_id),
        cancelled=getattr(adapter, "cancelled", {}).get(terminal_id),
        stalled=getattr(adapter, "stalled", {}).get(terminal_id),
        timed_out=adapter.was_timed_out(terminal_id),
        deadline_exceeded_seconds=adapter.deadline_exceeded_seconds(terminal_id),
        stopped_early=stopped_early,
        token_usage=token_usage,
        completion_text=completion_text,
        model_resolved=model_resolved,
        _adapter=adapter,
    )


def _absorb_event(
    event: Any, text_parts: List[str], model_resolved: Optional[str],
    completion: Dict[str, Any], token_usage: Optional[Dict[str, Any]],
) -> tuple:
    """Fold one stream event into (model_resolved, completion, token_usage); text into text_parts."""
    # Accumulate incremental text output for completion_text.
    if event.type == "text":
        chunk = (event.data or {}).get("text", "") if isinstance(event.data, dict) else ""
        if chunk:
            text_parts.append(chunk)

    # The init event carries the model the CLI actually resolved the
    # requested alias to. First one wins; absent means no field.
    if event.type == "init" and model_resolved is None and isinstance(event.data, dict):
        _init_model = event.data.get("model")
        if isinstance(_init_model, str) and _init_model.strip():
            model_resolved = _init_model.strip()

    # Capture final result event (agent_message + metadata + usage).
    if event.type == "result":
        completion = dict(event.data) if isinstance(event.data, dict) else {}
        _raw_usage = completion.get("usage") if completion else None
        if isinstance(_raw_usage, dict) and _raw_usage:
            token_usage = _raw_usage
    return model_resolved, completion, token_usage


def _tick_health(
    health_monitor: Any, event: Any, HealthStatus: Any, SLOW_THRESHOLD: float, last_stuck_log: float,
) -> float:
    """``health_monitor.update(event)`` plus stuck-event logging at threshold; the new last_stuck_log."""
    health_monitor.update(event)
    if HealthStatus is not None:
        now = time.monotonic()
        if now - last_stuck_log >= SLOW_THRESHOLD:
            h = health_monitor.health_status()
            if h.status == HealthStatus.STUCK:
                health_monitor.log_stuck_event()
                last_stuck_log = now
    return last_stuck_log


def _forward_event(event_writer: Callable[..., None], terminal_id: str, event: Any, dispatch_id: str) -> None:
    """Hand one event to the secondary ``event_writer``; a raising writer is logged, never fatal."""
    try:
        event_writer(terminal_id, {"type": event.type, "data": event.data}, dispatch_id=dispatch_id)
    except Exception as _exc:
        logger.debug("spawn_claude: event_writer raised: %s", _exc)


def _on_event_stops(
    on_event: Callable[[Any], Optional[bool]], event: Any, adapter: SubprocessAdapter, terminal_id: str,
) -> bool:
    """True when ``on_event`` returned False: the adapter is stopped and the stream must end."""
    should_continue = on_event(event)
    if should_continue is False:
        try:
            adapter.stop(terminal_id)
        except Exception as _exc:
            logger.debug("spawn_claude: adapter.stop() after on_event=False failed: %s", _exc)
        return True
    return False


def _stream_failure_result(
    adapter: SubprocessAdapter, dispatch_id: str, terminal_id: str, e: BaseException,
    events_written: int, text_parts: List[str], model_resolved: Optional[str],
) -> ClaudeSpawnResult:
    """Fail closed on a stream read failure: stop the subprocess and return non-zero."""
    logger.error(
        "spawn_claude: stream read failure for dispatch=%s terminal=%s: %s",
        dispatch_id, terminal_id, e,
    )
    # Fail closed: stop subprocess + return non-zero immediately.
    try:
        adapter.stop(terminal_id)
    except Exception as _stop_exc:
        logger.debug("spawn_claude: adapter.stop() in error handler raised: %s", _stop_exc)
    obs = adapter.observe(terminal_id)
    _rc = obs.transport_state.get("returncode") or 1
    return ClaudeSpawnResult(
        returncode=_rc, completion={}, events_written=events_written,
        session_id=adapter.get_session_id(terminal_id), timed_out=False, error=str(e),
        completion_text="".join(text_parts), model_resolved=model_resolved,
    )
