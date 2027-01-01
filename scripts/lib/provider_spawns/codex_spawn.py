"""codex_spawn.py — Codex-specific spawn handler extracted from codex_adapter.

Extracted in Wave 4.6 PR-4.6.3. This module owns the "pure spawn+stream" slice:

  1. Spawn `codex exec --json` via subprocess.Popen with stdin pipe for prompt.
  2. Stream stdout NDJSON; normalize to CanonicalEvent dicts via the normalizer
     logic (single implementation; codex_adapter delegates here for byte identity).
  3. Tick health_monitor on each event.
  4. Invoke optional on_event callback per event (return False to stop early).

Callers handle: lease/manifest/receipt/event-archive/retry/changed-files context.

BILLING SAFETY: only subprocess.Popen(["codex", "exec", "--json"]) is invoked.
No Anthropic SDK, no LiteLLM, no remote-API direct calls.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

_LIB_DIR = str(Path(__file__).resolve().parents[1])
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from _streaming_drainer import StreamingDrainerMixin, coerce_chunk_stall  # noqa: E402
from canonical_event import CanonicalEvent  # noqa: E402
from codex_builder_argv import (  # noqa: E402
    BuilderBoundaryUnproven, builder_env, builder_policy, codex_builder_argv, git_reads, require_builder_boundary,
)
from codex_effort import EFFORT_NOT_SET, CodexEffortInvalid, dispatch_effort, effort_args, used_effort  # noqa: E402
from codex_review_argv import (  # noqa: E402
    PROFILE_FS_KEY, closed_review_argv, codex_review_argv_prefix, review_profile, without_marker,
)
from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS, scrub_env  # noqa: E402
import provider_switch
from failure_classification import find_codex_model_refusal
from providers import provider_registry
from review_read_deny import ReadDenyUnavailable

logger = logging.getLogger(__name__)

# Cap on stderr lines drained per spawn. A real codex subprocess closes its pipe,
# so readline() returns b"" and the loop breaks on EOF. This bound is the safety
# valve for a stream that never terminates (e.g. a mock in tests) — it must never
# leave the daemon drain thread alive forever (OI-910). Far above any realistic
# stderr volume, so production behavior is unchanged.
_STDERR_DRAIN_MAX_LINES = 1_000_000


@dataclass
class CodexSpawnResult:
    """Return value from spawn_codex(); carries spawn outcome to the caller."""

    returncode: int
    # Final result text (concatenated agent_message content from the stream).
    completion_text: str
    # Number of normalized events processed.
    events_written: int
    # codex session identifier from thread.started/session_start event, else None.
    session_id: Optional[str]
    # True when chunk_timeout or total_deadline was breached.
    timed_out: bool
    # True when on_event returned False (early stream termination).
    stopped_early: bool = False
    # Token usage extracted from the stream's final token_count event, else None.
    token_usage: Optional[Dict[str, Any]] = None
    # Set when an exception terminated the stream read.
    error: Optional[str] = None
    # K2b round 2: the condition under which codex never launched — no
    # resolvable model, no binary, a Popen that failed. Explicit evidence only:
    # a stream failure after the process started (with or without output) is
    # NOT a refusal and stays None, so the cost line books unknown usage rather
    # than a zero-token refusal.
    spawn_refused: Optional[str] = None
    # Number of times event_writer callback raised an exception.
    # > 0 indicates audit-trail gaps the caller must investigate per ADR-005.
    event_writer_failures: int = 0
    # The effort codex was started with, or ``not_set``; None when nothing started.
    reasoning_effort: Optional[str] = None

    def frontmatter_fields(self) -> Dict[str, Any]:
        usage = self.token_usage or {}
        return {
            "provider": "codex",
            "sub_provider": "openai",
            "exit_code": self.returncode,
            "token_usage": {
                "input": int(usage.get("input_tokens", 0) or 0),
                "output": int(usage.get("output_tokens", 0) or 0),
                "cache_read": int(usage.get("cache_read_tokens", 0) or 0),
            },
        }


# ---------------------------------------------------------------------------
# Normalizer helpers — single implementation; codex_adapter shims delegate here
# ---------------------------------------------------------------------------

_TOKEN_TEXT_RE = re.compile(
    r"tokens?(?:\s+used)?:\s*([\d,]+)\s+input(?:\s*/|,)(?:\s*[\d,]+\s+cached(?:\s*/|,))?\s*([\d,]+)\s+output",
    re.IGNORECASE,
)


def _extract_token_count_payload(event: dict) -> Optional[dict]:
    """Locate a `token_count` payload inside a Codex NDJSON event dict."""
    if not isinstance(event, dict):
        return None
    em = event.get("event_msg")
    if isinstance(em, dict):
        payload = em.get("payload")
        if isinstance(payload, dict) and payload.get("type") == "token_count":
            return payload
        if em.get("type") == "token_count":
            return em
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if isinstance(usage, dict):
            return usage
    usage = event.get("usage")
    if isinstance(usage, dict):
        return usage
    msg = event.get("msg")
    if isinstance(msg, dict) and msg.get("type") == "token_count":
        return msg
    item = event.get("item")
    if isinstance(item, dict) and item.get("type") == "token_count":
        return item
    if event.get("type") in ("token_count", "token_usage"):
        return event
    return None


def _parse_token_int(value: Any) -> Optional[int]:
    """Return a token count from int or comma-formatted string values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.replace(",", "").strip()
        if stripped.isdigit():
            return int(stripped)
    return None


def _normalize_token_count(payload: dict) -> Optional[dict]:
    """Normalize a Codex token_count payload to the canonical token_usage dict."""
    if not isinstance(payload, dict):
        return None
    input_t = _parse_token_int(payload.get("input_tokens"))
    if input_t is None:
        input_t = _parse_token_int(payload.get("prompt_tokens")) or 0
    output_t = _parse_token_int(payload.get("output_tokens"))
    if output_t is None:
        output_t = _parse_token_int(payload.get("completion_tokens")) or 0
    if input_t == 0 and output_t == 0:
        return None
    cache_read = _parse_token_int(payload.get("cached_input_tokens"))
    if cache_read is None:
        cache_read = _parse_token_int(payload.get("cache_read_tokens")) or 0
    cache_creation = _parse_token_int(payload.get("cache_creation_input_tokens"))
    if cache_creation is None:
        cache_creation = _parse_token_int(payload.get("cache_creation_tokens")) or 0
    return {
        "input_tokens": int(input_t),
        "output_tokens": int(output_t),
        "cache_creation_tokens": int(cache_creation),
        "cache_read_tokens": int(cache_read),
    }


def _extract_token_count_from_text(text: str) -> Optional[dict]:
    """Parse Codex's human-readable token summary line when it appears."""
    match = _TOKEN_TEXT_RE.search(text or "")
    if not match:
        return None
    return _normalize_token_count({
        "input_tokens": match.group(1),
        "output_tokens": match.group(2),
    })


# ---------------------------------------------------------------------------
# Normalizer internals — split to stay ≤70 lines per function
# ---------------------------------------------------------------------------

def _resolve_codex_event_parts(raw: dict) -> Tuple[str, dict, dict, str]:
    """Extract (etype, payload, item, item_type) from a raw Codex NDJSON event."""
    top_etype = raw.get("type", "")
    payload: dict = raw
    event_msg = raw.get("event_msg")
    if isinstance(event_msg, dict):
        inner = event_msg.get("payload")
        if isinstance(inner, dict):
            payload = inner
        elif isinstance(event_msg.get("type"), str):
            payload = event_msg

    etype = payload.get("type", "") if isinstance(payload, dict) else ""

    if top_etype and (
        top_etype.startswith("item.")
        or top_etype.startswith("thread.")
        or top_etype.startswith("turn.")
    ):
        etype = top_etype
        payload = raw

    item: dict = {}
    raw_item = raw.get("item") or (payload.get("item") if payload is not raw else None)
    if isinstance(raw_item, dict):
        item = raw_item
    return etype, payload, item, item.get("type", "")


def _normalize_text_events(
    etype: str,
    payload: dict,
    item: dict,
    item_type: str,
    make: Callable,
) -> Optional[CanonicalEvent]:
    """Handle init, agent_message, item.completed[agent], item.*[command] events."""
    if etype in ("thread.started", "session_start"):
        return make("init", {"raw_type": etype})
    if etype == "agent_message":
        content = payload.get("text", payload.get("content", payload.get("message", "")))
        data = {"text": str(content)}
        token_count = _extract_token_count_from_text(str(content))
        if token_count:
            data["token_count"] = token_count
        return make("text", data)
    if etype == "item.completed" and item_type == "agent_message":
        content = item.get("text", item.get("content", ""))
        if isinstance(content, list):
            texts = [b.get("text", "") for b in content if isinstance(b, dict)]
            content = "\n".join(t for t in texts if t)
        data = {"text": str(content)}
        token_count = _extract_token_count_from_text(str(content))
        if token_count:
            data["token_count"] = token_count
        return make("text", data)
    if etype in ("item.started", "item.updated") and item_type == "command_execution":
        cmd_str = item.get("command", item.get("cmd", item.get("args", "")))
        if isinstance(cmd_str, list):
            cmd_str = " ".join(str(a) for a in cmd_str)
        return make("tool_use", {"command": str(cmd_str), "raw_type": etype})
    if etype == "item.completed" and item_type == "command_execution":
        output = item.get("output", item.get("result", ""))
        return make("tool_result", {"output": str(output), "exit_code": item.get("exit_code", 0)})
    return None


def _normalize_complete_events(
    etype: str,
    raw: dict,
    payload: dict,
    make: Callable,
) -> Optional[CanonicalEvent]:
    """Handle error, turn.completed, task_complete, result/message, token_count events."""
    if etype == "error":
        # OI-1633: a top-level `error` event is mid-stream — codex can and does
        # recover from these (e.g. its own "Reconnecting... N/2 (stream
        # disconnected before completion: idle timeout)" retry messages) and
        # keep streaming afterwards. Mark it non-terminal so _drain_stream's
        # rank-by-terminality never lets it displace a later task_complete
        # error, which IS the end-of-turn signal.
        msg = payload.get("message", payload.get("error", payload.get("text", "")))
        return make("error", {"message": str(msg) if msg else str(payload)[:200], "terminal": False})
    if etype == "task_complete":
        # OI-1628, measured 2026-09-05 on three live dispatches
        # (~/.codex/sessions/2026/09/05/rollout-*.jsonl): codex reports quota/
        # usage-limit exhaustion as an `error` object nested inside its own
        # `task_complete` event, not as a top-level `error` event type, e.g.
        #   {"type": "task_complete", "error": {"message": "You've hit your
        #    usage limit. ...", "codex_error_info": "usage_limit_exceeded"}}
        # Before this branch, task_complete matched none of the cases here
        # and fell through to the unknown-type passthrough below (mapped to
        # "info"), discarding the error text before failure classification
        # ever saw it.
        err = payload.get("error")
        if isinstance(err, dict) and err:
            msg = err.get("message") or err.get("codex_error_info") or str(err)
            info = err.get("codex_error_info")
            if info and str(info) not in str(msg):
                msg = f"{msg} (codex_error_info: {info})"
            # OI-1633: task_complete marks the end of a turn — this IS the
            # terminal outcome, unlike a mid-stream `error` event above.
            return make("error", {"message": str(msg), "terminal": True})
        tc = _extract_token_count_payload(raw)
        token_count = _normalize_token_count(tc) if tc else None
        data: dict = {"token_count": token_count} if token_count else {}
        return make("complete", data)
    if etype == "turn.completed":
        tc = _extract_token_count_payload(raw)
        token_count = _normalize_token_count(tc) if tc else None
        data: dict = {"token_count": token_count} if token_count else {}
        return make("complete", data)
    if etype in ("result", "message"):
        content = payload.get("content", payload.get("text", payload.get("output", "")))
        tc = _extract_token_count_payload(raw)
        token_count = _normalize_token_count(tc) if tc else None
        if token_count is None:
            usage = raw.get("usage") or payload.get("usage")
            if isinstance(usage, dict):
                token_count = _normalize_token_count({
                    "input_tokens": usage.get("input_tokens") or usage.get("prompt_tokens", 0),
                    "output_tokens": usage.get("output_tokens") or usage.get("completion_tokens", 0),
                })
        data = {"text": str(content)} if content else {}
        if token_count:
            data["token_count"] = token_count
        return make("complete", data)
    tc = _extract_token_count_payload(raw)
    if tc is not None:
        token_count = _normalize_token_count(tc)
        if token_count:
            return make("text", {"text": "", "token_count": token_count})
    return None


def normalize_codex_event(raw: dict, terminal_id: str, dispatch_id: str) -> CanonicalEvent:
    """Map a raw Codex NDJSON event to a CanonicalEvent (Tier-1).

    Single canonical implementation; both _NormalizerHost (used by spawn_codex)
    and CodexAdapter._normalize (used by stream_events) delegate here.
    """
    def make(event_type: str, data: dict) -> CanonicalEvent:
        return CanonicalEvent(
            dispatch_id=dispatch_id,
            terminal_id=terminal_id,
            provider="codex",
            event_type=event_type,
            data=data,
            observability_tier=1,
        )

    etype, payload, item, item_type = _resolve_codex_event_parts(raw)

    result = _normalize_text_events(etype, payload, item, item_type, make)
    if result is not None:
        return result

    result = _normalize_complete_events(etype, raw, payload, make)
    if result is not None:
        return result

    # Unknown codex event type — non-fatal passthrough, same rationale as kimi.
    logger.debug("codex_spawn: unknown event type %r — mapping to info (non-fatal)", etype)
    return make("info", {
        "raw_type": etype,
        "raw": str(raw)[:300],
    })


def _resolve_codex_model(model: Optional[str]) -> str:
    """Resolve explicit model first, then env default, then ``openai.default_model`` (OI-2062)."""
    return provider_registry.resolve_codex_model(
        explicit=model, env_names=("VNX_CODEX_DEFAULT_MODEL",),
    )


_POLICY_ABSENT = "policy_absent"


def _codex_policy_record(
    cmd: list, cwd: Optional[Any], digest: str, dispatch_id: str, terminal_id: str,
) -> Dict[str, Any]:
    """The codex layer-0/layer-1 record, shaped like the P3 material record plus the two layers.

    ``fs`` and ``sandbox`` are the mode of the ``--sandbox <mode>`` flag, or the same mode read from
    the read-deny profile; then ``denied_roots`` counts the roots and no path of them is recorded.
    An argv with neither raises ``ValueError``, as does an unknown lane. A builder argv: ``builder_policy``.
    """
    import permission_harness_map as phm

    built = builder_policy(cmd, cwd)
    lane = "codex_builder" if built else "codex"
    profile = review_profile(cmd)
    denied = list((profile or {}).values()).count("deny")
    flags = [f"{PROFILE_FS_KEY}=<{denied} denied roots>" if a.startswith(f"{PROFILE_FS_KEY}=") else a for a in cmd[2:]]
    record = phm.material_record(
        lane, None if digest == _POLICY_ABSENT else digest, built[1] if built else flags, dispatch_id,
    )
    if not record["lane_known"]:
        raise ValueError(f"{lane} lane is not in the capability matrix")
    record["terminal_id"] = terminal_id
    record["reasoning_effort"] = used_effort(cmd)
    if digest == _POLICY_ABSENT:
        record["policy_state"] = _POLICY_ABSENT
    if built:
        mode = built[0]["sandbox"]
    elif "--sandbox" in cmd:
        mode = cmd[cmd.index("--sandbox") + 1]
    elif denied:
        mode = "workspace-write" if "write" in profile.values() else "read-only"
    else:
        raise ValueError("codex argv carries no --sandbox flag and no read-deny profile")
    record["layer0"] = built[0] if built else {
        "git_boundary": "worktree" if cwd else "none",
        "sandbox": mode,
        "cwd": str(cwd) if cwd else None,
        **({"denied_roots": denied} if profile is not None else {}),
    }
    record["layer1"] = {
        "fs": mode,
        "tools": {d: phm.capability_for(lane, d)["level"] for d in ("tools_allow", "tools_deny")},
        "mcp": phm.capability_for(lane, "mcp")["level"],
    }
    return record


def _write_codex_policy_record(
    cwd: Optional[Any], extra_env: Optional[Dict[str, str]], model: Optional[str],
    dispatch_id: str, terminal_id: str, started: Optional[list] = None, effort: Optional[str] = None,
) -> None:
    """Write the record next to the P3 records, atomically. A failed write is a WARNING, never a refusal.

    ``started`` is the argv of a builder that runs; without it the record is of the review form."""
    try:
        from atomic_io import atomic_write_json

        data_dir = os.environ.get("VNX_DATA_DIR", "")
        if not data_dir:
            from vnx_paths import resolve_paths
            data_dir = resolve_paths()["VNX_DATA_DIR"]
        from provider_spawns.kimi_spawn import _policy_digest

        digest = _policy_digest(extra_env)
        cmd = started or without_marker(_build_cmd(model, cwd, (extra_env or {}).get("VNX_PROJECT_ID"), effort))
        record = _codex_policy_record(cmd, cwd, digest, dispatch_id, terminal_id)
        atomic_write_json(
            Path(data_dir) / "state" / "permission_records" / f"{terminal_id}_{dispatch_id}.json",
            record,
        )
    except Exception as exc:  # vnx-silent-except: recording evidence never refuses the spawn; WARNING names it
        logger.warning("spawn_codex: policy record not written for %s: %s", dispatch_id, exc)


def _launch_recorded_codex_proc(
    prompt: str, model: Optional[str], extra_env: Optional[Dict[str, str]], cwd: Optional[Any],
    dispatch_id: str, terminal_id: str, builder: bool = False, effort: Optional[str] = None,
) -> Tuple[Optional[subprocess.Popen], Optional[CodexSpawnResult]]:
    """:func:`_launch_codex_proc` unchanged, plus the layer-0 policy record once codex started."""
    proc, early_result = _launch_codex_proc(prompt, model, extra_env, cwd, builder, effort)
    if proc is not None:
        _write_codex_policy_record(cwd, extra_env, model, dispatch_id, terminal_id, proc.args if builder else None, effort)
    return proc, early_result


def _build_cmd(
    model: Optional[str], cwd: Optional[Any] = None, project_id: Optional[str] = None, effort: Optional[str] = None,
) -> list:
    """Build the codex exec argv for a start in ``cwd`` (None: this process's).

    Always the read-only review form (ADR-100 decision 4): ``--sandbox read-only``, or the read-deny
    profile. A build starts with ``_builder_start``; the door admits it only with ``VNX_CODEX_BUILDER`` on.
    """
    return [*codex_review_argv_prefix(cwd=cwd, project_id=project_id), "--model", _resolve_codex_model(model), *effort_args(effort)]


def _builder_start(
    model: Optional[str], extra_env: Optional[Dict[str, str]], cwd: Optional[Any], effort: Optional[str] = None,
) -> Tuple[list, Dict[str, str]]:
    """The proven argv and the whole environment of a builder, or ``BuilderBoundaryUnproven`` (ADR-100)."""
    env = builder_env(extra_env or {}, os.environ)
    if cwd is None or "TMPDIR" not in env:
        raise BuilderBoundaryUnproven("the lane gave no checkout or no scratch folder")
    checkout = Path(cwd)
    try:
        argv = codex_builder_argv(checkout, Path(env["TMPDIR"]), git_reads(checkout))
    except (OSError, ValueError):  # a path that cannot be looked at; the text of the error would name it
        raise BuilderBoundaryUnproven("a path of the profile could not be read") from None
    return require_builder_boundary([*argv, "--model", _resolve_codex_model(model), *effort_args(effort)], checkout, env), env


# ---------------------------------------------------------------------------
# Internal normalizer host (composes StreamingDrainerMixin for drain_stream)
# ---------------------------------------------------------------------------

class _NormalizerHost(StreamingDrainerMixin):
    """Minimal state holder so StreamingDrainerMixin can call normalize_codex_event."""

    provider_name = "codex"
    provider_observability_tier = 1

    def __init__(self, terminal_id: str, dispatch_id: str) -> None:
        self._current_terminal_id = terminal_id
        self._current_dispatch_id = dispatch_id

    def _normalize(self, raw: dict) -> CanonicalEvent:
        return normalize_codex_event(raw, self._current_terminal_id, self._current_dispatch_id)


# ---------------------------------------------------------------------------
# Spawn helpers — split to stay ≤70 lines per function
# ---------------------------------------------------------------------------

def _launch_failure(returncode: int, error: str) -> CodexSpawnResult:
    """The result of a codex launch that never produced a process.

    This is the one constructor of a launch refusal, and the only place that
    names ``spawn_refused``: nothing ran, so the attempt is a refused spawn with
    this reason. When codex DID start, the result carries no usage and its
    ``error`` but never ``spawn_refused`` (K2b round 2).
    """
    return CodexSpawnResult(
        returncode=returncode, completion_text="", events_written=0, session_id=None,
        timed_out=False, stopped_early=False, token_usage=None, error=error,
        spawn_refused=error, event_writer_failures=0,
    )


def _resolve_launch_model(model: Optional[str]) -> Tuple[Optional[str], Optional[CodexSpawnResult]]:
    """The name codex is launched with, resolved once (OI-2068).

    Returns (name, None), or (None, CodexSpawnResult(returncode=1,
    error="codex_model_unresolved: ...")) when the registry gives no model
    (OI-2062). The name codex is launched with is the name a refusal reports
    (``_failure_error``). Resolving again while formatting the refusal read the
    registry a second time, and with model=None and a registry gone after the
    start that raised inside the refusal itself.
    """
    try:
        return _resolve_codex_model(model), None
    except provider_registry.CodexModelResolutionError as exc:
        return None, _launch_failure(1, f"codex_model_unresolved: {exc}")


def _resolve_launch_effort(refused: Optional[CodexSpawnResult]) -> Tuple[Optional[str], Optional[CodexSpawnResult]]:
    """The effort of this launch, read once. A value codex does not have refuses it; an earlier refusal stands."""
    try:
        return (None, refused) if refused is not None else (dispatch_effort(), None)
    except CodexEffortInvalid as exc:
        return None, _launch_failure(1, str(exc))


def _failure_error(proc: subprocess.Popen, error: Optional[str], launch_model: str) -> Optional[str]:
    """The error a failed codex run reports, from *error* and codex's stderr tail.

    A model refusal in either becomes ``model_not_supported`` naming the model
    codex was launched with; otherwise the stderr tail, when there is one, is
    appended to *error*.
    """
    tail_lines = getattr(proc, "_vnx_stderr_tail", None) or []
    tail = b"".join(tail_lines[-60:]).decode("utf-8", "ignore").strip()[-1200:]
    refusal = find_codex_model_refusal(error, tail)
    if refusal:
        return f"model_not_supported: {refusal} | requested model: {launch_model}"
    if tail:
        return ((error + " | ") if error else "") + f"codex stderr tail: {tail}"
    return error


def _launch_codex_proc(
    prompt: str,
    model: Optional[str],
    extra_env: Optional[Dict[str, str]],
    cwd: Optional[Any], builder: bool = False, effort: Optional[str] = None,
) -> Tuple[Optional[subprocess.Popen], Optional[CodexSpawnResult]]:
    """Start codex subprocess and write prompt to stdin.

    Returns (proc, None) on success, or (None, error_result) on failure.
    Returns (None, CodexSpawnResult(returncode=127)) when binary is missing, and
    (None, CodexSpawnResult(returncode=1, error="codex_model_unresolved: ...")) when the
    registry gives no model (OI-2062).
    """
    try:
        provider_switch.require("codex", consumer="codex_spawn", project_id=(extra_env or {}).get("VNX_PROJECT_ID"))
        cmd, env = _builder_start(model, extra_env, cwd, effort) if builder else (_build_cmd(model, cwd, (extra_env or {}).get("VNX_PROJECT_ID"), effort), None)
    except provider_registry.CodexModelResolutionError as exc:
        return None, _launch_failure(1, f"codex_model_unresolved: {exc}")
    except (ReadDenyUnavailable, BuilderBoundaryUnproven, provider_switch.ProviderDisabledError) as exc:
        return None, _launch_failure(1, str(exc))
    # OI-1619: codex is a real worker subprocess (untrusted-model-driven) — the
    # parent env must be scrubbed of secrets before it crosses into it. This lane
    # Popens directly (no SubprocessAdapter to route the scrub through), so the
    # free-function counterpart applies here explicitly. A builder has its fixed list of names instead.
    env = env if builder else scrub_env({**os.environ, **(extra_env or {})}, DEFAULT_SCRUB_KEY_PATTERNS)
    cwd_str = str(cwd) if cwd is not None else None

    try:
        cmd = cmd if builder else closed_review_argv(cmd, cwd, env)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd_str,
            start_new_session=True,
        )
    except ReadDenyUnavailable as exc:
        return None, _launch_failure(1, str(exc))
    except FileNotFoundError as e:
        return None, _launch_failure(127, f"codex binary not found: {e}")
    except OSError as exc:
        return None, _launch_failure(1, str(exc))

    # Drain codex stderr in a daemon thread. Unlike SubprocessAdapter (claude/deepseek),
    # which logs stderr to a file (the H1 fix), codex_spawn's _drain_stream reads ONLY stdout
    # and never proc.stderr. With an undrained PIPE, codex BLOCKS once it emits >~64KB of
    # stderr — and codex with model_reasoning_effort=xhigh (config.toml) emits a lot — which
    # surfaced as the codex "flakiness" (t1 stayed under 64KB and passed; t2+ filled the pipe
    # and exited rc=1 with incomplete work). Drain it and keep a bounded tail for error reporting.
    import threading
    proc._vnx_stderr_tail = []  # type: ignore[attr-defined]
    if proc.stderr is not None:
        def _drain_stderr(p, buf):
            try:
                for _ in range(_STDERR_DRAIN_MAX_LINES):
                    line = p.stderr.readline()
                    if line == b"":
                        break
                    buf.append(line)
                    if len(buf) > 200:
                        del buf[:100]
                else:
                    # Loop exhausted without EOF — the stream never terminated.
                    # Bound the leak instead of letting the daemon thread spin.
                    logger.warning(
                        "codex_spawn: stderr drain exceeded %d lines; "
                        "dropping remainder (non-terminating stream)",
                        _STDERR_DRAIN_MAX_LINES,
                    )
            except (ValueError, OSError):
                pass
        threading.Thread(
            target=_drain_stderr, args=(proc, proc._vnx_stderr_tail), daemon=True,
        ).start()

    if proc.stdin:
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            return None, CodexSpawnResult(
                returncode=1, completion_text="", events_written=0,
                session_id=None, timed_out=False, reasoning_effort=effort or EFFORT_NOT_SET,
                error="stdin write failed (BrokenPipeError): codex process exited early",
            )
    return proc, None


def _process_one_event(
    canonical_event: CanonicalEvent,
    terminal_id: str,
    dispatch_id: str,
    health_monitor: Optional[Any],
    event_writer: Optional[Callable],
    on_event: Optional[Callable],
    HealthStatus: Any,
    SLOW_THRESHOLD: float,
    last_stuck_log: float,
    events_written: int = 0,
) -> Tuple[bool, float, bool]:
    """Process one canonical event: health tick, event_writer, on_event.

    Returns (stop_requested, updated_last_stuck_log, writer_failed).
    """
    if health_monitor is not None:
        health_monitor.update(canonical_event)
        if HealthStatus is not None:
            now = time.monotonic()
            if now - last_stuck_log >= SLOW_THRESHOLD:
                h = health_monitor.health_status()
                if h.status == HealthStatus.STUCK:
                    health_monitor.log_stuck_event()
                    last_stuck_log = now

    writer_failed = False
    if event_writer is not None:
        try:
            event_writer(
                terminal_id,
                canonical_event.to_dict(),
                dispatch_id=dispatch_id,
            )
        except Exception as _exc:
            # event_writer is caller-supplied (typically writes to NDJSON ledger).
            # Failures are ADR-005 audit gaps — log as ERROR + count for caller inspection.
            logger.error(
                "spawn_codex: event_writer callback failed (dispatch=%s, event_count=%d): %s",
                dispatch_id, events_written, _exc,
            )
            writer_failed = True

    if on_event is not None and on_event(canonical_event) is False:
        return True, last_stuck_log, writer_failed
    return False, last_stuck_log, writer_failed


def _wait_proc(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """Wait for proc to exit; kill it on timeout."""
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _drain_stream(
    normalizer: _NormalizerHost,
    proc: subprocess.Popen,
    terminal_id: str,
    dispatch_id: str,
    event_store: Optional[Any],
    health_monitor: Optional[Any],
    event_writer: Optional[Callable],
    on_event: Optional[Callable],
    chunk_timeout: float,
    total_deadline: float,
    HealthStatus: Any,
    SLOW_THRESHOLD: float,
) -> Tuple[list, int, Optional[str], bool, bool, Optional[Dict[str, Any]], Optional[str], int]:
    """Drain codex NDJSON stream; return (parts, count, session_id, timed_out, stopped, usage, error, writer_failures)."""
    completion_parts: list = []
    events_written = 0
    _event_writer_failures = 0
    session_id: Optional[str] = None
    timed_out = False
    stopped_early = False
    last_token_usage: Optional[Dict[str, Any]] = None
    last_stuck_log = 0.0
    # OI-1628: capture the first in-stream "error" canonical event's message
    # so it reaches CodexSpawnResult.error (and from there classify_failure).
    # Previously this loop only inspected an error event's "reason" key (set
    # by the drainer mixin's own synthetic timeout/stall errors) to flip
    # timed_out — a real codex error/task_complete error's "message" text was
    # read by no one, so the caller always fell back to the generic "codex
    # stderr tail" surfacing below regardless of what the stream said.
    #
    # OI-1633: plain first-wins is wrong once a stream can recover from a
    # mid-stream hiccup. Codex sometimes emits a transient top-level `error`
    # (e.g. "Reconnecting... 2/2 (stream disconnected before completion: idle
    # timeout)") that it then recovers from, followed by the real, terminal
    # outcome in `task_complete`. First-wins let the transient message win the
    # receipt over a genuine quota/usage-limit failure — same root cause,
    # opposite classification, purely because of accidental timing. Rank by
    # terminality instead of arrival order:
    #   - a transient (mid-stream) error must never displace a captured
    #     terminal (task_complete) error — the process recovered from it, so
    #     it is weaker evidence than the turn's actual outcome;
    #   - a terminal error DOES upgrade a captured transient — it is stronger
    #     evidence once it arrives;
    #   - a terminal error must never be displaced by a LATER terminal error
    #     either — the first terminal is kept, so a downstream cleanup/retry
    #     failure can't overwrite the real root cause.
    # Do not "fix" this by flipping to last-wins: that reintroduces the same
    # bug in the opposite direction (a late transient would then win over an
    # earlier terminal).
    captured_error: Optional[str] = None
    captured_error_terminal = False

    try:
        for canonical_event in normalizer.drain_stream(
            proc, terminal_id, dispatch_id, event_store,
            chunk_timeout=chunk_timeout, total_deadline=total_deadline,
        ):
            events_written += 1

            if canonical_event.event_type == "init" and session_id is None:
                session_id = (canonical_event.data or {}).get("session_id")
            if canonical_event.event_type in ("text", "complete"):
                text = (canonical_event.data or {}).get("text", "")
                if text:
                    completion_parts.append(text)
                tc = (canonical_event.data or {}).get("token_count")
                if tc:
                    last_token_usage = tc
            if canonical_event.event_type == "error":
                error_data = canonical_event.data or {}
                reason = error_data.get("reason", "")
                if "timeout" in (reason or "").lower():
                    timed_out = True
                msg = error_data.get("message") or reason
                if msg:
                    is_terminal = bool(error_data.get("terminal"))
                    if captured_error is None or (is_terminal and not captured_error_terminal):
                        captured_error = str(msg)
                        captured_error_terminal = is_terminal

            stop, last_stuck_log, writer_failed = _process_one_event(
                canonical_event, terminal_id, dispatch_id,
                health_monitor, event_writer, on_event,
                HealthStatus, SLOW_THRESHOLD, last_stuck_log,
                events_written=events_written,
            )
            if writer_failed:
                _event_writer_failures += 1
            if stop:
                stopped_early = True
                try:
                    _kill_proc(proc)
                except Exception as _exc:
                    logger.debug("spawn_codex: kill after on_event=False failed: %s", _exc)
                break

    except Exception as exc:
        logger.error("spawn_codex: stream read failure %s/%s: %s", dispatch_id, terminal_id, exc)
        try:
            _kill_proc(proc)
        except Exception as _kill_exc:
            logger.debug("spawn_codex: kill in error handler failed: %s", _kill_exc)
        _wait_proc(proc)
        return completion_parts, events_written, session_id, timed_out, stopped_early, last_token_usage, str(exc), _event_writer_failures

    return completion_parts, events_written, session_id, timed_out, stopped_early, last_token_usage, captured_error, _event_writer_failures


# ---------------------------------------------------------------------------
# Main spawn function
# ---------------------------------------------------------------------------

def _materialize_skills(role, cwd, dispatch_id, state_dir, project_id) -> None:
    """Agent-layout step before the launch: the role's skill set into ``<cwd>/.agents/skills``.

    ``off`` does nothing. Fail-open: any miss or exception logs one WARNING and codex
    starts as it would without it.
    """
    try:
        import agent_layout
        from agent_skill_materialize import materialize_skill_set
        from dispatch_identity import normalize_role

        mode = agent_layout.layout_mode()
        if mode == "off":
            return
        materialize_skill_set(
            normalize_role(role), worktree=cwd, provider="codex", mode=mode,
            dispatch_id=dispatch_id, state_dir=state_dir, project_id=project_id,
        )
    except Exception as exc:  # fail-open: the materialisation never stops a dispatch
        logger.warning("agent skill materialisation for codex role %r: %s", role, type(exc).__name__)


def spawn_codex(
    prompt: str,
    model: Optional[str],
    dispatch_id: str,
    terminal_id: str,
    *,
    event_writer: Optional[Callable[..., None]] = None,
    event_writer_strict: bool = False,
    health_monitor: Optional[Any] = None,
    on_event: Optional[Callable[[Any], Optional[bool]]] = None,
    extra_env: Optional[Dict[str, str]] = None,
    cwd: Optional[Any] = None,
    event_store: Optional[Any] = None,
    chunk_timeout: float = 60.0,
    total_deadline: float = 600.0, builder: bool = False,
    role: Optional[str] = None, state_dir: Optional[Any] = None, project_id: Optional[str] = None,
    **kwargs: Any,
) -> CodexSpawnResult:
    """Spawn `codex exec --json`, a review or with ``builder`` a build, and consume the NDJSON event stream.

    ``role``, ``state_dir`` and ``project_id`` are the skill-materialisation inputs every
    caller passes (ADR-059 decision 13); the spawner reads no ambient env for them.

    Returns CodexSpawnResult on completion (success OR controlled failure).
    Returns CodexSpawnResult(returncode=127, spawn_refused="codex binary not found: ...")
    when the codex binary is absent, and CodexSpawnResult(returncode=1,
    spawn_refused="codex_model_unresolved: ...") when the registry gives no model
    (OI-2062, OI-2068). A run that started and then failed mid-stream carries
    ``error`` with no usage and NO ``spawn_refused`` (K2b round 2).
    Caller is responsible for lease/manifest/receipt/event-archive/retry.

    event_writer_strict=True raises RuntimeError if any event_writer call failed,
    for callers that require strict ADR-005 audit-trail integrity.
    """
    try:
        from worker_health_monitor import HealthStatus, SLOW_THRESHOLD
    except ImportError:
        HealthStatus = None  # type: ignore[assignment]
        SLOW_THRESHOLD = 120.0

    # OI-903: scale the stall timeout with the total deadline so a long deadline
    # stays the binding constraint.
    chunk_timeout = coerce_chunk_stall(chunk_timeout, total_deadline)

    launch_model, early_result = _resolve_launch_model(model)
    effort, early_result = _resolve_launch_effort(early_result)
    if early_result is not None:
        return early_result

    _materialize_skills(role, cwd, dispatch_id, state_dir, project_id)
    proc, early_result = _launch_recorded_codex_proc(prompt, launch_model, extra_env, cwd, dispatch_id, terminal_id, builder, effort)
    if early_result is not None:
        return early_result

    normalizer = _NormalizerHost(terminal_id=terminal_id, dispatch_id=dispatch_id)

    parts, events_written, session_id, timed_out, stopped_early, token_usage, error, _event_writer_failures = _drain_stream(
        normalizer, proc, terminal_id, dispatch_id, event_store,
        health_monitor, event_writer, on_event,
        chunk_timeout, total_deadline, HealthStatus, SLOW_THRESHOLD,
    )

    if error is None:
        _wait_proc(proc, timeout=10.0)

    returncode = proc.returncode if proc.returncode is not None else 1

    # Surface codex's stderr tail on failure (previously discarded → "rc=1" with no reason).
    if returncode != 0 or error:
        error = _failure_error(proc, error, launch_model)

    if event_writer_strict and _event_writer_failures > 0:
        raise RuntimeError(
            f"spawn_codex: event_writer failed {_event_writer_failures} time(s) "
            f"(dispatch={dispatch_id}) — strict audit mode requires zero failures"
        )

    return CodexSpawnResult(
        returncode=returncode if error is None else (returncode if returncode != 0 else 1),
        completion_text="\n\n".join(parts),
        events_written=events_written,
        session_id=session_id,
        timed_out=timed_out, stopped_early=stopped_early,
        token_usage=token_usage,
        error=error,
        event_writer_failures=_event_writer_failures, reasoning_effort=effort or EFFORT_NOT_SET,
    )


def _kill_proc(proc: subprocess.Popen) -> None:
    """Send SIGTERM then SIGKILL to process group."""
    import signal as _signal
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, _signal.SIGTERM)
        time.sleep(0.2)
        os.killpg(pgid, _signal.SIGKILL)
    except (ProcessLookupError, OSError):
        proc.kill()
        try:
            proc.wait(timeout=2)
        except (ProcessLookupError, subprocess.TimeoutExpired) as exc:
            # Process already terminated or wait timed out — both acceptable
            # at kill-fallback boundary. Log for forensics.
            logger.warning(
                "_kill_proc: fallback wait failed (pid=%s): %s",
                proc.pid, exc,
            )
