"""Phase 3: LLM-powered deep analysis of flagged sessions.

Every call the ``claude`` and ``deepseek-harness`` lanes make books one cost-ledger
line (K4b, ADR-043): role ``intelligence``, producer ``conversation_analyzer``, on the
project of the session being analysed, from the transcript of the ``--session-id`` the
call was started with. The ``ollama`` lane books nothing — a local model is neither
metered nor subscribed (see ``harness_run_cost``). A ledger refusal is never the
analysis's to fail: the outcome stands and the refusal is logged.
"""

import json
import math
import os
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional

from .models import (
    SessionMetrics, SessionFlags,
    llm_strategy, ollama_model, DEEPSEEK_HARNESS_MODEL, DEEPSEEK_MIN_BALANCE_USD,
    DEEPSEEK_MIN_BALANCE_CNY, CLAUDE_MAX_MODEL,
    AUTO_CLAUSE_MAX_SESSIONS,
    DEEP_THRESHOLD_TOKENS, DEEP_THRESHOLD_TOOLS,
    restricted_claude_cap,
    log,
)
import content_class
import harness_run_cost
import provider_costs
import provider_switch
from content_observed import record_content_observed
from env_scrub_patterns import SUBSCRIPTION_SCRUB_KEYS, scrub_env
from vnx_paths import refuse_real_central_store_write_under_test_runner
from .detector import HeuristicDetector
from . import client_refusals
from .accounts import ACCOUNT_DIR_MISSING, AccountChoice, choose_account, TRANSCRIPT_UNREADABLE
from claude_cli import resolve_claude_cli
from provider_spawns.deepseek_harness_spawn import (
    build_harness_argv,
    build_harness_child_env,
    DEEPSEEK_API_KEY_ENV,
    MCP_OFF_CONFIG,
)
from provider_spawns.harness_config_dir import HarnessConfigDirError

DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"

# Deep analysis needs one JSON text answer, never a built-in tool call that would
# consume its only turn. Both claude-CLI lanes use these exact print flags.
DEEP_ANALYSIS_PRINT_FLAGS = ("--max-turns", "1", "--tools", "")

STATUS_SWITCHED_OFF = provider_switch.REASON_SWITCHED_OFF
# A session no lane could take: status and reason of the deferral (neither an attempt nor a failure).
STATUS_DEFERRED = "deferred"
REASON_NO_ELIGIBLE_LANE = "no_eligible_lane"
# Outcomes of a claude call that prove claude unavailable for the rest of the run (``auto`` only).
_CLAUDE_UNAVAILABLE_STATUSES = ("missing_cli", "cli_failed", "timeout", "error")
# The Ollama preflight reaches the host within this many seconds.
OLLAMA_PREFLIGHT_TIMEOUT_S = 2

# OI-2061: stderr kept on a failed CLI call. The old 200 characters cut the real cause off
# behind the CLI's own start-up notices.
CLI_STDERR_LOG_LIMIT = 4000
# Length of the one-line cause that goes into the beacon.
CLI_CAUSE_LIMIT = 200
# Start-up notice of the claude CLI that appears on every call to a non-Anthropic model name,
# successful or not (measured against a stub endpoint, claude 2.1.301). It is never the cause.
_NON_CAUSE_PREFIXES = ("[claude-code:unrecognized_model]",)


def describe_cli_failure(returncode: int, stdout: str, stderr: str,
                         failure_context: str = "") -> "tuple[str, str]":
    """Return ``(log_detail, cause)`` for a claude call that exited non-zero.

    ``log_detail`` carries the stderr (bounded at ``CLI_STDERR_LOG_LIMIT``) and, when the
    stdout JSON parses, its result and termination fields. ``cause`` prefers the result,
    then structured errors/subtype, then meaningful stderr. Otherwise it records the
    exit code, the beginning of stdout and the lane's measured preflight context.
    """
    err = (stderr or "").strip()
    parts = [f"stderr={err[:CLI_STDERR_LOG_LIMIT]!r}"]
    result_text = ""
    structured_cause = ""
    payload = _json_payload(stdout)
    if payload is not None:
        raw = payload.get("result")
        result_text = raw.strip() if isinstance(raw, str) else ""
        parts.append(f"is_error={payload.get('is_error')!r}")
        parts.append(f"result={result_text[:CLI_STDERR_LOG_LIMIT]!r}")
        errors = payload.get("errors")
        error_text = next((e.strip().splitlines()[0] for e in errors
                           if isinstance(e, str) and e.strip()), "") if isinstance(errors, list) else ""
        subtype = payload.get("subtype")
        if isinstance(subtype, str) and subtype.startswith("error_"):
            structured_cause = subtype + (f": {error_text}" if error_text else "")
        else:
            structured_cause = error_text
        for field in ("subtype", "terminal_reason", "errors"):
            parts.append(f"{field}={str(payload.get(field))[:CLI_STDERR_LOG_LIMIT]!r}")
    else:
        parts.append(f"stdout={(stdout or '')[:CLI_STDERR_LOG_LIMIT]!r}")
    if failure_context:
        parts.append(failure_context)
    cause = ""
    if result_text:
        cause = result_text.splitlines()[0]
    elif structured_cause:
        cause = structured_cause
    else:
        for line in err.splitlines():
            line = line.strip()
            if line and not line.startswith(_NON_CAUSE_PREFIXES):
                cause = line
                break
    if not cause:
        cause = f"exit code {returncode}"
        if failure_context:
            cause += f"; {failure_context}"
        cause += f"; stdout={(stdout or '')[:80]!r}"
    cause = cause[:CLI_CAUSE_LIMIT]
    return "; ".join(parts), cause


def _json_payload(stdout: str) -> Optional[dict]:
    """The child's stdout as a JSON object, or ``None`` when it is not one."""
    try:
        payload = json.loads(stdout or "")
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _reported_model(payload: Optional[dict], default: str) -> str:
    """The model the child's JSON reports — a top-level ``model``, else a ``modelUsage`` key.

    ``claude -p --output-format json`` names the model it ran in ``modelUsage``; a
    child that failed before answering names none, and the lane's configured
    default (``CLAUDE_MAX_MODEL``) stands in. Nothing is guessed beyond that.
    """
    if not isinstance(payload, dict):
        return default
    named = payload.get("model")
    if isinstance(named, str) and named.strip():
        return named.strip()
    usage = payload.get("modelUsage")
    if isinstance(usage, dict):
        keys = sorted(key.strip() for key in usage if isinstance(key, str) and key.strip())
        if keys:
            return keys[0]
    return default


def _book_analysis_call(
    *, provider: str, model: str, session_id: str, started: datetime,
    project_id: Optional[str] = None, spawn_refused: Optional[str] = None,
    config_dir: Optional[Path] = None,
) -> None:
    """Book one analyzer call on the cost ledger (K4b), fail-open.

    ``project_id`` is the project of the session being analysed, and it reaches
    ``record_classifier_run(..., project_id=...)`` so a session of another project is
    never attributed to this process's ``VNX_PROJECT_ID``. ``provider_switch.SCOPE_GLOBAL``
    is the analyzer's value for "the session names no project"; the ledger has no unknown
    project (ADR-043: ``project_id`` is the run_id's project part, ADR-007 makes it the
    tenant, and ``cost_ledger._check_identity`` refuses an empty one — ``UNKNOWN_GROUP``
    is only a read-side grouping label), so such a call is not booked at all rather than
    filed under a project that is not its own. One WARNING names the session. ``None`` is
    a caller without a session context (a direct lane call): the booker's own project
    resolution applies, as before.

    The booker logs its own WARNING and returns ``(None, reason)`` on a refusal:
    a ledger that cannot write is never the analysis's to fail.
    """
    if project_id == provider_switch.SCOPE_GLOBAL:
        log("WARNING", f"Analyzer call {session_id} not booked: the session names no project, "
                       f"and the ledger has no unknown-project field (not attributing it to "
                       f"VNX_PROJECT_ID)")
        return
    harness_run_cost.record_classifier_run(
        provider=provider, model=model, session_id=session_id, started=started,
        ended=datetime.now(timezone.utc), project_id=project_id, spawn_refused=spawn_refused,
        producer=harness_run_cost.CONVERSATION_ANALYZER_PRODUCER,
        claude_projects_dir=None if config_dir is None else config_dir / "projects",
    )


def _record_observed(seen: List[tuple], session_id: str, project_id: str) -> None:
    """The ledger line of a session that ``observe`` lets through to DeepSeek, in the store that gets its cost line.

    No line when the provider switch refuses the call. A failure warns and never stops the analysis."""
    try:
        if not seen or not provider_switch.decide("deepseek-harness", consumer="deep_analyzer.content_observed",
                                                  project_id=project_id).allowed:
            return
        if provider_costs.cost_project_id(project_id) is None:
            raise ValueError("the project id names no store")
        state_dir = provider_costs.caller_costs_path(project_id).parent.parent / "state"
        refuse_real_central_store_write_under_test_runner(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        log("WARNING", f"content_class_observed line of session {session_id} not written ({type(exc).__name__})")
        return
    for cls, source in seen:
        record_content_observed(state_dir, dispatch_id=session_id, project_id=project_id,
                                provider="deepseek-harness", cls=cls, source=source)


def _nearest_folder(place: Path) -> Path:
    """``place``, or the nearest folder above it that is there. One that cannot be looked at raises: it is not gone."""
    try:
        os.stat(os.path.join(place, ""))  # with the separator at the end a file is no folder
        return place
    except (FileNotFoundError, NotADirectoryError):
        return _nearest_folder(place.parent)


@dataclass(frozen=True)
class LLMOutcome:
    """Result of one LLM-invocation attempt, with the failure mode explicit.

    ``status`` is one of:
      - ``ok``           — call succeeded and produced usable text
      - ``empty``        — call succeeded (rc 0) but produced no usable text
      - ``missing_cli``  — claude binary absent from PATH (FileNotFoundError)
      - ``cli_failed``   — claude exited non-zero (``returncode`` + ``stderr``)
      - ``timeout``      — call exceeded its deadline
      - ``error``        — any other unexpected exception
      - ``config_skip``  — no invocation was ever made: a config gap
                           (unreachable/unconfigured Ollama) refused the
                           attempt before any subprocess started
      - ``key_missing``  — deepseek-harness was chosen but no own
                           ``DEEPSEEK_API_KEY`` reached the job: the operator
                           asked for this lane, so it is a failure, not a skip
      - ``provider_switched_off`` — the operator switched the lane's provider family
                           off (``vnx providers``): no invocation was made, and no
                           attempt, failure or config gap is counted
      - ``balance_low`` / ``balance_unavailable`` — the DeepSeek ``/user/balance``
                           check said the account cannot pay, or could not be
                           read; same reasoning, a failure the digest shows

    ``text`` carries the assistant output for ``ok`` (and the raw stdout for
    ``empty``, kept for diagnostics). A caller can tell every mode apart
    without parsing logs — the gap the old ``Optional[str]`` return left open,
    where a missing CLI, a crashed CLI, and a successful-but-empty run all
    collapsed to ``None`` (OI-1258).

    ``attempted`` is derived from ``status``: every status counts as an
    attempt except ``config_skip`` and ``provider_switched_off``, which by definition never
    started one.
    This is what distinguishes a failed attempt from a skipped one
    (fix1585-r2): an Ollama config gap must not count as "tried and failed".
    The deepseek-harness pre-flight statuses (``key_missing``, ``balance_*``)
    start no subprocess either but do count, because that lane was explicitly
    selected and a night that cannot use it must read as failed.
    """

    status: str
    text: Optional[str] = None
    returncode: Optional[int] = None
    stderr: str = ""
    # One-line reason a failed call ended (OI-2061); empty when the status says it all.
    cause: str = ""

    @property
    def attempted(self) -> bool:
        return self.status not in ("config_skip", STATUS_SWITCHED_OFF)


def _child_outcome(result, label: str, failure_context: str = "") -> "tuple[LLMOutcome, Optional[dict]]":
    """Read a finished claude child: its parsed JSON and the outcome it names.

    One reader for both claude lanes, so they never drift on what a non-zero
    exit, an unparsable stdout or an empty answer means. ``label`` names the
    lane in the ERROR line (``Claude CLI`` / ``DeepSeek harness``).
    """
    payload = _json_payload(result.stdout)
    returncode = getattr(result, "returncode", None)
    if type(returncode) is not int:
        cause = f"invalid child exit code: {returncode!r}"
        log("ERROR", f"{label} failed: {cause}")
        return LLMOutcome("error", cause=cause), payload
    if returncode != 0:
        detail, cause = describe_cli_failure(returncode, result.stdout, result.stderr, failure_context)
        log("ERROR", f"{label} failed (rc={result.returncode}): {detail}")
        return LLMOutcome("cli_failed", returncode=result.returncode,
                          stderr=(result.stderr or "").strip()[:CLI_STDERR_LOG_LIMIT],
                          cause=cause), payload
    text = payload.get("result", result.stdout) if payload is not None else result.stdout
    if not (text or "").strip():
        return LLMOutcome("empty", text=result.stdout), payload
    return LLMOutcome("ok", text=text), payload


class _OutsideLaneRefused(Exception):
    """The content rules (ADR-117) close the outside lane for this session; nothing was started."""


class DeepAnalyzer:
    """LLM-based deep analysis of flagged sessions."""

    ANALYSIS_CATEGORIES = [
        "prompt", "hook", "template", "skill", "workflow", "architecture"
    ]

    # Ollama availability probe: probed once per process, cached for the
    # lifetime of the class. None = not probed yet, True/False = result.
    _ollama_probed: Optional[bool] = None
    # Why the probe said no (the line the one per-run WARNING quotes); "" until it ran.
    _ollama_reason: str = ""

    # DeepSeek pre-flight verdict (key + balance): computed once per process.
    # None = not run yet.
    _deepseek_preflight_cache: Optional[LLMOutcome] = None

    # Claude-auto guard: set by the runner before processing sessions to
    # inform the billing guard of the backlog size.
    _session_backlog: int = 0

    def __init__(self) -> None:
        # OI-1258: per-run attempt accounting, distinct from the success-only
        # ``sessions_deep`` counter. ``deep_attempts`` counts sessions where an
        # LLM was actually invoked; ``deep_failures`` counts those that produced
        # no usable result. Together they make a ``deep_analyzed=0`` digest
        # interpretable: 0 attempts ("nothing was tried") vs N attempts with N
        # failures ("everything failed"). Strategy-agnostic on purpose — the
        # digest counter spans claude, deepseek-harness, and ollama paths.
        self.deep_attempts = 0
        self.deep_failures = 0
        # fix1585-r2: sessions where every candidate strategy refused before
        # invoking anything (missing DEEPSEEK_API_KEY, no usable Ollama model
        # or server) — a config gap, not a failed attempt. Kept separate from
        # ``deep_attempts``/``deep_failures`` so it never fail-closes the run.
        self.deep_config_skips = 0
        # Sessions whose every candidate lane was refused by the operator's provider switch:
        # nothing was invoked, so they are neither attempts, failures nor config gaps.
        self.deep_disabled_skips = 0
        # Sessions that entered the non-restricted path this run: the denominator of "every
        # non-restricted deep attempt was skipped".
        self.deep_open_sessions = 0
        # OI-1258: why the failures happened, keyed by LLMOutcome status
        # (``cli_failed``, ``timeout``, ``empty``, ``unparseable`` ...). A bare
        # count says something broke; the reason says what to fix.
        self.deep_failure_reasons: Dict[str, int] = {}
        # OI-2061: the first-line cause behind ``cli_failed``, counted per distinct text.
        self.deep_failure_causes: Dict[str, int] = {}
        self.reset_restricted_run()
        # Sessions deferred because no lane was eligible (``auto`` / ``ollama-only``).
        self.deep_no_lane_deferred = 0
        self._lane_drops: Dict[str, str] = {}
        # Outcome of the last analyze_session call: ``ok``, ``failed`` or
        # ``restricted_deferred``. The runner reads it to tell a deferred session
        # (stays eligible tomorrow) from a failed one.
        self.last_status = "failed"
        # Why the last ``restricted_deferred`` happened: ``cap``, ``claude_unavailable`` or
        # ``claude_empty``. (``budget`` is set by the runner, not here: the run's deep budget
        # was used up before the analyzer was called.)
        # None for any other status. The runner stores it on the session row.
        self.last_defer_reason: Optional[str] = None

    def reset_restricted_run(self) -> None:
        """Start a new night for the restricted Claude lane: budget, counters, availability."""
        self.restricted_claude_calls = 0
        # Every claude-max call of the run, open and restricted: what a replay is charged for.
        self.claude_calls = 0
        self.deep_restricted_claude = 0
        self.deep_restricted_deferred = 0
        self._restricted_down: set = set()  # failed logins (config dir, None = default)
        self.account_counts: Dict[str, int] = {}
        self._warned_rows: set = set()
        # The worst state of the client refusal list seen this run, and the sessions a no held back.
        self.refusal_state = ""
        self.deep_client_refused = 0
        # ``auto``: why claude is unavailable for the rest of the run ("" = still usable).
        self._auto_claude_down = ""
        self._no_lane_warned = False

    def restricted_budget_left(self) -> bool:
        return self.restricted_claude_calls < restricted_claude_cap()

    def replay_may_call_claude(self, deferred_reason: Optional[str], deep_remaining: int) -> bool:
        """Whether the replay of a stored deferral may call Claude, for open and restricted alike.

        Both kinds need deep budget. A no-lane deferral then meets the cost brake in
        ``_auto_claude_lane``; every other reason is restricted and also needs the restricted cap.
        """
        if deep_remaining <= 0:
            return False
        return deferred_reason == REASON_NO_ELIGIBLE_LANE or self.restricted_budget_left()

    def _call_claude(self, prompt: str, project_id: Optional[str], config_dir: Optional[Path] = None) -> LLMOutcome:
        """The one claude-max call site: every call is counted before it starts."""
        self.claude_calls += 1
        try:
            return self._try_claude_max(prompt, project_id=project_id, config_dir=config_dir)
        except provider_switch.ProviderDisabledError as exc:
            return LLMOutcome(STATUS_SWITCHED_OFF, stderr=str(exc))

    def _record_failure(self, reason: str, cause: str = "") -> None:
        self.deep_failures += 1
        self.deep_failure_reasons[reason] = self.deep_failure_reasons.get(reason, 0) + 1
        self._note_cause(cause)

    def _note_cause(self, cause: str) -> None:
        if cause:
            self.deep_failure_causes[cause] = self.deep_failure_causes.get(cause, 0) + 1

    SYSTEM_PROMPT = """You are a VNX orchestration system analyst. Analyze this Claude Code session summary and extract actionable improvement suggestions.

For each suggestion, specify:
- category: one of "prompt", "hook", "template", "skill", "workflow", "architecture"
- component: the specific VNX component (e.g. "dispatcher_v8", "receipt_processor", "gather_intelligence")
- current_behavior: what happens now
- suggested_improvement: what should change
- evidence: concrete evidence from the session
- priority: "critical", "high", "medium", or "low"

Respond with valid JSON:
{
  "patterns": ["list of successful patterns observed"],
  "bottlenecks": ["list of bottlenecks or inefficiencies"],
  "suggestions": [
    {
      "category": "prompt",
      "component": "component_name",
      "current_behavior": "...",
      "suggested_improvement": "...",
      "evidence": "...",
      "priority": "medium"
    }
  ]
}"""

    def should_deep_analyze(self, metrics: SessionMetrics,
                            flags: SessionFlags) -> bool:
        if flags.has_error_recovery:
            return True
        if metrics.total_output_tokens > DEEP_THRESHOLD_TOKENS:
            return True
        if flags.has_context_reset:
            return True
        if metrics.tool_calls_total > DEEP_THRESHOLD_TOOLS:
            return True
        return False

    @staticmethod
    def route_for_origin(origin: Optional[content_class.Origin],
                         boundary: content_class.Boundary) -> str:
        """``restricted`` or ``open`` from the session origin alone (transcript and summary are checked later).

        A restricted session goes to Claude only. The one way out is a project exception: a
        client session whose only restricted signal is a project id that the boundary grants
        deepseek. ``None`` means the caller supplied no origin and only the text rule applies.
        """
        if origin is None:
            return "open"
        if not boundary.configured:
            return "restricted"
        if origin.cls not in content_class.ANALYZER_RESTRICTED:
            return "open"
        if content_class.exception_applies(origin, "deepseek", boundary):
            return "open"
        return "restricted"

    def _routes_restricted(self, jsonl_path: Path, summary: str,
                           origin: Optional[content_class.Origin]) -> bool:
        """The whole restricted-routing decision: origin, transcript content and summary text."""
        boundary = content_class.load_boundary()
        # A claude lane of the open path knows no group: a client session takes the restricted one.
        client_on_claude = (origin is not None and origin.cls == content_class.CLIENT
                            and llm_strategy() in ("auto", "claude-only"))
        return (client_on_claude or self.route_for_origin(origin, boundary) == "restricted"
                or self._transcript_is_restricted(jsonl_path, boundary)
                or content_class.classify_text(summary, boundary) is not None)

    def would_route_restricted(self, jsonl_path: Path,
                               metrics: SessionMetrics,
                               flags: SessionFlags,
                               origin: Optional[content_class.Origin] = None) -> bool:
        """True when ``analyze_session`` would send this session down the restricted path.

        No LLM call, no file write, no counter or ``last_status`` change, no line or WARNING of ``observe``.
        It reads the transcript, the boundary file, the project registry, the settings and the marker files
        of the session's folder, and logs that folder before it reads there. The runner uses it to mark a
        restricted session it had no budget to analyse, so the backlog replay finds it later.
        """
        summary = self._build_session_summary(jsonl_path, metrics, flags)
        if self._routes_restricted(jsonl_path, summary, origin):
            return True
        return llm_strategy() == "deepseek-harness" and self._outside_refusal(
            self._prompt(summary), self._switch_project(origin), metrics, quiet=True) is not None

    def _prompt(self, summary: str) -> str:
        return f"{self.SYSTEM_PROMPT}\n\n## Session Summary\n\n{summary}"

    @staticmethod
    def _outside_refusal(prompt: str, project_id: str, metrics: SessionMetrics, *,
                         observed: Optional[Callable[[str, str], None]] = None, quiet: bool = False) -> Optional[str]:
        """Why the operator's rules keep this session from DeepSeek (ADR-117), or None. An exception refuses.

        Judged on the project and the folder of the session, never those of this process. A session that
        names no project is refused: ``observe`` would let its ``unknown`` through. A folder that is gone (a removed
        worktree) is judged on the nearest folder above it that is there and on its path as the session wrote it."""
        if project_id == provider_switch.SCOPE_GLOBAL:
            return "content_class_provider: the session names no project"
        try:
            place = getattr(metrics, "project_path", "")
            log("INFO", f"step=origin cwd={place}")  # the check reads this folder and can hang there: name it first
            sys.stdout.flush()
            root = _nearest_folder(Path(place)) if place else None
            written = [] if root is None or root == Path(place) else [Path(getattr(metrics, "cwd", "") or place)]
            return content_class.work_refusal("deepseek-harness", text=prompt, project_id=project_id,
                                              project_root=root, paths=written,
                                              observed=observed, quiet=quiet)
        except Exception as exc:
            return f"content_class_provider: check_failed:{type(exc).__name__}"

    def _record_disabled_skip(self, disabled_lanes: List[str], project_id: str) -> None:
        """Every lane that ran was refused by the provider switch: a skipped session, counted
        on its own, never as a failed attempt and never as a config gap."""
        self.deep_disabled_skips += 1
        log("WARNING", f"Deep analysis skipped, provider switched off "
                       f"({', '.join(disabled_lanes)}; scope={project_id})")

    @staticmethod
    def _switch_project(origin: Optional[content_class.Origin]) -> str:
        """Project whose provider switch decides: the session's own, else the global section.

        Never the project of this process. The same value names the project the
        session's ledger line is booked on (``SCOPE_GLOBAL``: none — not booked).
        """
        if origin is not None and origin.project_id:
            return origin.project_id
        return provider_switch.SCOPE_GLOBAL

    def analyze_session(self, jsonl_path: Path,
                        metrics: SessionMetrics,
                        flags: SessionFlags,
                        origin: Optional[content_class.Origin] = None) -> Optional[dict]:
        self.last_defer_reason = None
        summary = self._build_session_summary(jsonl_path, metrics, flags)
        prompt = self._prompt(summary)
        project_id = self._switch_project(origin)

        refusal = self._refusal_for(jsonl_path, metrics, summary, origin)
        if refusal:  # before the choice of path: such a session goes to nobody
            self._defer_for_refusal(refusal)
            return None

        if self._routes_restricted(jsonl_path, summary, origin):
            return self._restricted_for(jsonl_path, metrics, summary, prompt, project_id, origin)

        self.deep_open_sessions += 1
        try:
            result_text, lane, any_attempted, last_status, last_cause, disabled_lanes = \
                self._run_lanes(prompt, project_id, metrics)
        except _OutsideLaneRefused as refused:  # a rule, not an attempt: the session is a restricted one after all
            log("INFO", f"{refused}; the session takes the restricted path")
            self.deep_open_sessions -= 1
            return self._restricted_for(jsonl_path, metrics, summary, prompt, project_id, origin)

        if not any_attempted and not disabled_lanes and self._lane_drops:
            self._defer_no_lane()
            return None

        if any_attempted:
            self.deep_attempts += 1
        elif disabled_lanes:
            self._record_disabled_skip(disabled_lanes, project_id)
        else:
            # No candidate strategy ever invoked an LLM this session — every
            # branch that ran refused on a config gap. That is a skipped
            # attempt, not a failed one (fix1585-r2).
            self.deep_config_skips += 1

        self.last_status = "failed"
        if result_text is None:
            if any_attempted:
                self._record_failure(last_status, last_cause)
                log("ERROR", f"Deep analysis failed: {last_status}"
                             + (f" ({last_cause})" if last_cause else ""))
            return None

        return self._finish_result(result_text, lane)

    def _run_lanes(self, prompt: str, project_id: str, metrics: SessionMetrics):
        """Try the lanes the strategy allows, in order, until one yields text.

        ``project_id`` is the session's project (``_switch_project``): it scopes the
        provider switch and names the project each call's ledger line is booked on.
        Returns ``(result_text, lane, any_attempted, last_status, last_cause,
        disabled_lanes)``. ``any_attempted`` is derived from each candidate's own
        LLMOutcome.attempted, not from which branch was merely tried: a config gap
        (missing DEEPSEEK_API_KEY, no usable Ollama model/server) refuses before any
        subprocess starts and never flips it (fix1585-r2). ``last_status`` and
        ``last_cause`` belong to the last candidate that actually fired: the reason a
        session ends up without a usable result (OI-1258). Raises ``_OutsideLaneRefused``
        when the content rules close the outside lane.
        """
        disabled_lanes: List[str] = []
        self._lane_drops = {}
        state = {"text": None, "lane": "unknown", "attempted": False,
                 "status": "error", "cause": ""}

        def absorb(outcome: LLMOutcome, lane: str) -> None:
            state["attempted"] = state["attempted"] or outcome.attempted
            if outcome.attempted:
                state["status"] = outcome.status
                state["cause"] = outcome.cause
            state["text"] = outcome.text if outcome.status == "ok" else None
            state["lane"] = lane

        # deepseek-harness: own-key auth via the claude CLI driving DeepSeek's
        # Anthropic-compatible endpoint.  Fails closed when DEEPSEEK_API_KEY is
        # unset, never falls back to the OAuth subscription (constraint
        # deepseek-harness-subscription-blocked).
        strategy = llm_strategy()
        if strategy == "deepseek-harness":
            seen: List[tuple] = []
            refusal = self._outside_refusal(prompt, project_id, metrics, observed=lambda *found: seen.append(found))
            if refusal is not None:
                raise _OutsideLaneRefused(refusal)
            _record_observed(seen, metrics.session_id, project_id)
            outcome = self._launch_lane(self._try_deepseek_harness, prompt, project_id)
            if outcome.status == STATUS_SWITCHED_OFF:
                disabled_lanes.append("deepseek-harness")
            absorb(outcome, f"deepseek-harness:{DEEPSEEK_HARNESS_MODEL}")
        # Billing guard: in "auto" mode, refuse the claude path when the
        # session backlog exceeds the threshold. "claude-only" bypasses
        # the guard: the operator explicitly opted in to metered spend.
        elif strategy == "claude-only":
            absorb(self._call_claude(prompt, project_id), "claude-max")
        elif strategy == "auto":
            outcome = self._auto_claude_lane(prompt, project_id)
            if outcome is not None:
                absorb(outcome, "claude-max")

        if state["text"] is None and strategy in ("auto", "ollama-only"):
            outcome = self._ollama_lane(prompt, project_id)
            if outcome is not None:
                if outcome.status == STATUS_SWITCHED_OFF:
                    disabled_lanes.append("ollama")
                absorb(outcome, f"ollama:{ollama_model()}")

        return (state["text"], state["lane"], state["attempted"],
                state["status"], state["cause"], disabled_lanes)

    @staticmethod
    def _launch_lane(lane_fn, prompt: str, project_id: str) -> LLMOutcome:
        """Run one lane; a lane the provider switch refuses makes no attempt (outcome ``provider_switched_off``)."""
        try:
            return lane_fn(prompt, project_id=project_id)
        except provider_switch.ProviderDisabledError as exc:
            return LLMOutcome(STATUS_SWITCHED_OFF, stderr=exc.decision.detail())

    def _auto_claude_lane(self, prompt: str, project_id: str) -> Optional[LLMOutcome]:
        """The ``auto`` claude-max step: ``None`` (and a recorded drop reason) when it is not eligible.

        Not eligible: the backlog is over the cost brake, or claude proved unavailable earlier
        in this run. A call that ends ``missing_cli``, ``cli_failed``, ``timeout`` or ``error``
        proves it unavailable for the rest of the run.
        """
        if self._session_backlog > AUTO_CLAUSE_MAX_SESSIONS:
            self._lane_drops["claude-max"] = (
                f"backlog of {self._session_backlog} sessions exceeds the cost brake of "
                f"{AUTO_CLAUSE_MAX_SESSIONS}; VNX_ANALYZER_LLM=claude-only overrides it")
            return None
        if self._auto_claude_down:
            self._lane_drops["claude-max"] = f"unavailable earlier in this run ({self._auto_claude_down})"
            return None
        outcome = self._call_claude(prompt, project_id)
        if outcome.status in _CLAUDE_UNAVAILABLE_STATUSES:
            self._auto_claude_down = outcome.status + (f": {outcome.cause}" if outcome.cause else "")
        return outcome

    def _ollama_lane(self, prompt: str, project_id: str) -> Optional[LLMOutcome]:
        """The ollama step of ``auto`` and ``ollama-only``: ``None`` (and a drop reason) when the preflight fails.

        The provider switch decides first, so a switched-off family makes no network call.
        """
        decision = provider_switch.decide("ollama", consumer="deep_analyzer.ollama",
                                          project_id=project_id)
        if not decision.allowed:
            return LLMOutcome(STATUS_SWITCHED_OFF, stderr=decision.detail())
        if not self._probe_ollama():
            self._lane_drops["ollama"] = self._ollama_reason or "preflight failed"
            return None
        return self._launch_lane(self._try_ollama, prompt, project_id)

    def _defer_no_lane(self) -> None:
        """No lane was eligible: not an attempt, not a failure; the session stays queued for the next run."""
        self.deep_no_lane_deferred += 1
        self.last_status = STATUS_DEFERRED
        self.last_defer_reason = REASON_NO_ELIGIBLE_LANE
        if not self._no_lane_warned:
            self._no_lane_warned = True
            lanes = "; ".join(f"{lane}: {why}" for lane, why in self._lane_drops.items())
            log("WARNING", f"No eligible lane for deep analysis ({lanes}); sessions are "
                           f"deferred to the next run, not failed")

    def _finish_result(self, result_text: str, lane: str) -> Optional[dict]:
        parsed = self._parse_response(result_text)
        if parsed is None or "suggestions" not in parsed:
            # The LLM answered but nothing parseable — or no "suggestions"
            # key — came back: an attempt that produced no usable result,
            # distinct from a hard failure but still not success.
            self._record_failure("unparseable")
            self.last_status = "failed"
            return None
        parsed["_model"] = lane
        self.last_status = "ok"
        return parsed

    def _account_for(self, jsonl_path: Path, metrics: SessionMetrics, summary: str,
                     origin: Optional[content_class.Origin]) -> AccountChoice:
        boundary = content_class.load_boundary()
        if boundary.session_accounts_error and "key" not in self._warned_rows:
            self._warned_rows.add("key")
            log("WARNING", f"{boundary.session_accounts_error}; no client session has an account")

        def texts() -> List[str]:
            found = [summary]
            if self._transcript_is_restricted(jsonl_path, boundary, seen=found.append):
                raise OSError("transcript unreadable")
            return found

        return choose_account(origin, metrics.project_path, texts, boundary)

    def preview_account(self, jsonl_path: Path, metrics: SessionMetrics, flags: SessionFlags,
                        origin: content_class.Origin) -> None:
        if not self.should_deep_analyze(metrics, flags):
            return
        summary = self._build_session_summary(jsonl_path, metrics, flags)
        refusal = self._refusal_for(jsonl_path, metrics, summary, origin)
        if refusal:
            self._count_refusal(refusal)
            return
        if not self.would_route_restricted(jsonl_path, metrics, flags, origin):
            return
        account = self._account_for(jsonl_path, metrics, summary, origin)
        self._count_account(account, bool(account.refusal))

    def load_refusals(self) -> Optional[client_refusals.Refusals]:
        """The refusal list as it is now; a list that cannot be trusted is warned about once per run."""
        refusals = client_refusals.load_refusals(content_class.load_boundary())
        if refusals is None or not refusals.state:
            return refusals
        if refusals.state not in self._warned_rows:
            self._warned_rows.add(refusals.state)
            log("WARNING", f"{refusals.state}: {refusals.error}; sessions wait until the list is repaired")
        if self.refusal_state != client_refusals.UNUSABLE:
            self.refusal_state = refusals.state
        return refusals

    def _refusal_for(self, jsonl_path: Path, metrics: SessionMetrics, summary: str,
                     origin: Optional[content_class.Origin]) -> str:
        """Why the refusal list holds this session back, or "" when it does not."""
        refusals = self.load_refusals()
        if refusals is None:
            return ""
        if refusals.state == client_refusals.UNUSABLE:
            return refusals.state
        try:
            if refusals.state == client_refusals.INCOMPLETE:
                account = self._account_for(jsonl_path, metrics, summary, origin)
                if account.refusal == TRANSCRIPT_UNREADABLE:
                    return TRANSCRIPT_UNREADABLE
                if account.has_client:
                    return refusals.state
            if refusals.named_in(self._refusal_texts(jsonl_path, metrics, summary)):
                return client_refusals.CLIENT_REFUSED
        except (OSError, ValueError):
            return TRANSCRIPT_UNREADABLE
        return ""

    def _refusal_texts(self, jsonl_path: Path, metrics: SessionMetrics, summary: str) -> Iterator[str]:
        yield from client_refusals.folder_spellings(metrics.project_path, metrics.cwd)
        yield summary
        for kind, value in self._classified_records(jsonl_path):
            if kind == "user":
                yield value
            else:
                yield from client_refusals.input_strings(value)

    def _count_refusal(self, reason: str) -> None:
        key = "unreadable transcript deferred" if reason == TRANSCRIPT_UNREADABLE else reason
        self.account_counts[key] = self.account_counts.get(key, 0) + 1

    def _defer_for_refusal(self, reason: str) -> None:
        self._defer_restricted(reason, reason, quiet=True)
        self._count_refusal(reason)
        if reason == client_refusals.CLIENT_REFUSED:
            self.deep_client_refused += 1

    def _count_account(self, account: AccountChoice, deferred: bool) -> None:
        key = account.count_key(deferred)
        self.account_counts[key] = self.account_counts.get(key, 0) + 1

    def _restricted_for(self, jsonl_path: Path, metrics: SessionMetrics, summary: str, prompt: str,
                        project_id: str, origin: Optional[content_class.Origin]) -> Optional[dict]:
        account = self._account_for(jsonl_path, metrics, summary, origin)
        result = self._analyze_restricted(prompt, project_id, account)
        self._count_account(account, self.last_status == "restricted_deferred")
        return result

    def _defer_for_account(self, account: AccountChoice) -> None:
        missing = account.refusal == ACCOUNT_DIR_MISSING
        if missing and account.row not in self._warned_rows:
            self._warned_rows.add(account.row)
            log("WARNING", f"The config dir of session_accounts row {account.row} does not exist; "
                           f"its sessions are deferred")
        self._defer_restricted(account.refusal, account.refusal, quiet=missing)

    def _defer_restricted(self, reason: str, kind: str = "claude_unavailable", quiet: bool = False) -> None:
        self.deep_restricted_deferred += 1
        self.last_status = "restricted_deferred"
        self.last_defer_reason = kind
        log("INFO" if quiet else "WARNING", f"Restricted session deferred to the next night ({reason}); "
                                            f"no other provider is tried")

    def _analyze_restricted(self, prompt: str, project_id: Optional[str], account: AccountChoice) -> Optional[dict]:
        """Deep analysis of restricted content: Claude only, capped, deferred instead of lost.

        ``project_id`` is the project of the session being analysed, forwarded to the
        booking helper so the call's line is filed on it (``SCOPE_GLOBAL``: not booked).
        Never deepseek, glm, kimi or ollama. Over the cap, or with Claude unavailable before a call
        (quota, auth, timeout, missing CLI), the session is deferred: not analysed, not an
        attempt, not a failure. A call that ran and returned empty output is an attempt and a
        failure, and the session keeps its deferral marker so it is retried. Once a login has failed this run the remaining
        sessions of that login are deferred without another call.
        """
        cap = restricted_claude_cap()
        if account.refusal:
            self._defer_for_account(account)
            return None
        if account.config_dir in self._restricted_down:
            self._defer_restricted("claude unavailable this run")
            return None
        if self.restricted_claude_calls >= cap:
            self._defer_restricted(f"cap of {cap} reached", "cap")
            return None

        self.restricted_claude_calls += 1
        try:
            outcome = self._call_claude(prompt, project_id, account.config_dir)
        except Exception as exc:
            self._restricted_down.add(account.config_dir)
            self._defer_restricted(f"claude raised {type(exc).__name__}")
            return None

        if outcome.status == "ok":
            self.deep_attempts += 1
            result = self._finish_result(outcome.text or "", "claude-max")
            if result is not None:
                self.deep_restricted_claude += 1
                return result
            log("ERROR", "Deep analysis failed: unparseable")
            return None
        if outcome.status == "empty":
            # Claude ran and answered nothing: an attempt and a failure, not an
            # unavailable provider. The marker stays so the session is retried tomorrow.
            self.deep_attempts += 1
            self._record_failure("empty")
            log("ERROR", "Deep analysis failed: empty")
            self._defer_restricted("claude returned empty output", "claude_empty")
            return None
        self._restricted_down.add(account.config_dir)
        self._defer_restricted(f"claude {outcome.status}"
                               + (f" ({outcome.cause})" if outcome.cause else ""))
        return None

    @classmethod
    def set_session_backlog(cls, count: int):
        """Inform the billing guard of the unanalyzed session count.

        Called by the runner before processing begins. When LLM_STRATEGY is
        "auto" and the count exceeds AUTO_CLAUSE_MAX_SESSIONS, the claude
        path is refused to prevent metered-spend landmines.
        """
        cls._session_backlog = count

    @staticmethod
    def _ollama_host() -> str:
        import config_runtime
        return config_runtime.get("VNX_OLLAMA_HOST").strip().rstrip("/")

    @classmethod
    def _fetch_ollama_tags(cls) -> dict:
        """One GET ``/api/tags`` on ``VNX_OLLAMA_HOST``; raises when it cannot be reached or read."""
        import urllib.request
        req = urllib.request.Request(f"{cls._ollama_host()}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=OLLAMA_PREFLIGHT_TIMEOUT_S) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("/api/tags did not answer a JSON object")
        return body

    @classmethod
    def _ollama_verdict(cls) -> str:
        """``""`` when Ollama is reachable with the configured model, else the reason it is not."""
        host = cls._ollama_host()
        try:
            body = cls._fetch_ollama_tags()
        except Exception as exc:
            return f"{host} not reachable within {OLLAMA_PREFLIGHT_TIMEOUT_S}s ({exc})"
        models = body.get("models")
        if not isinstance(models, list) or not models:
            return f"{host} has zero models installed"
        names = {m.get("name", "") for m in models if isinstance(m, dict)}
        model = ollama_model()
        if model not in names:
            return (f"model '{model}' not found at {host} "
                    f"(installed: {', '.join(sorted(names)[:5])}{'...' if len(names) > 5 else ''})")
        return ""

    @classmethod
    def _probe_ollama(cls) -> bool:
        """The Ollama preflight: reachable within 2 s, and the configured model is installed.

        Runs once per process (one run) and the verdict is cached; the reason it said no
        stays in ``_ollama_reason`` for the run's single WARNING.
        """
        if cls._ollama_probed is not None:
            return cls._ollama_probed
        reason = cls._ollama_verdict()
        cls._ollama_reason = reason
        cls._ollama_probed = not reason
        if reason:
            log("INFO", f"Ollama preflight failed: {reason}")
        else:
            log("INFO", f"Ollama preflight OK: model '{ollama_model()}' available")
        return cls._ollama_probed

    _SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)

    @staticmethod
    def _iter_transcript_lines(jsonl_path: Path):
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                yield line

    @classmethod
    def _user_prompt_text(cls, record: dict) -> str:
        """What the operator typed: no injected meta records, no system-reminder blocks, no tool results."""
        if record.get("isMeta"):
            return ""
        content = (record.get("message") or {}).get("content", "")
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and item.get("type", "text") == "text":
                    parts.append(item.get("text") or "")
            content = " ".join(parts)
        if not isinstance(content, str):
            return ""
        return cls._SYSTEM_REMINDER.sub("", content)

    def _transcript_is_restricted(self, jsonl_path: Path,
                                  boundary: content_class.Boundary,
                                  seen: Optional[Callable[[str], None]] = None) -> bool:
        """True when the transcript names a restricted path or holds the canary.

        Signal: the full text of every user prompt (minus ``isMeta`` records and
        ``<system-reminder>`` blocks) and the JSON input of every assistant ``tool_use``.
        ``tool_result`` items, attachments and assistant text are not classified. Scans line
        by line and stops at the first hit (``seen`` takes every text instead). A line that is not JSON is skipped; a transcript
        that cannot be read fails closed.
        """
        try:
            for kind, value in self._classified_records(jsonl_path):
                text = value if kind == "user" else json.dumps(value, ensure_ascii=False)
                if seen is not None:
                    seen(text)
                elif content_class.classify_text(text, boundary) is not None:
                    return True
        except (OSError, ValueError):
            log("WARNING", "Transcript unreadable at routing time; session treated as restricted")
            return True
        return False

    def _classified_records(self, jsonl_path: Path) -> Iterator[tuple]:
        """("user", prompt text) and ("tool", input) of the transcript; a line that is not JSON is skipped."""
        for line in self._iter_transcript_lines(jsonl_path):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            kind = record.get("type")
            if kind == "user":
                yield "user", self._user_prompt_text(record)
            elif kind == "assistant":
                content = (record.get("message") or {}).get("content")
                for item in content if isinstance(content, list) else []:
                    if isinstance(item, dict) and item.get("type") == "tool_use":
                        yield "tool", item.get("input")

    def _build_session_summary(self, jsonl_path: Path,
                               metrics: SessionMetrics,
                               flags: SessionFlags) -> str:
        lines = [
            f"Session: {metrics.session_id}",
            f"Model: {metrics.session_model or 'unknown'}",
            f"Terminal: {metrics.terminal}",
            f"Project: {metrics.project_path}",
            f"Date: {metrics.session_date}",
            f"Duration: {metrics.duration_minutes} min",
            f"Tokens: {metrics.total_input_tokens:,} in / {metrics.total_output_tokens:,} out",
            f"Cache: {metrics.cache_read_tokens:,} read / {metrics.cache_creation_tokens:,} create",
            f"Tools: {metrics.tool_calls_total} total (Read={metrics.tool_read_count}, "
            f"Edit={metrics.tool_edit_count}, Bash={metrics.tool_bash_count}, "
            f"Grep={metrics.tool_grep_count}, Write={metrics.tool_write_count}, "
            f"Task={metrics.tool_task_count})",
            f"Activity: {flags.primary_activity}",
            f"Flags: error_recovery={flags.has_error_recovery}, "
            f"context_reset={flags.has_context_reset}, "
            f"large_refactor={flags.has_large_refactor}, "
            f"test_cycle={flags.has_test_cycle}",
            "",
            "## Key Messages (first/last 20 user messages):",
        ]

        user_messages = []
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    record = json.loads(line.strip())
                    if record.get("type") == "user":
                        content = record.get("message", {}).get("content", "")
                        text = HeuristicDetector._extract_text(content)
                        if text.strip():
                            user_messages.append(text[:200])
                except (json.JSONDecodeError, KeyError):
                    continue

        selected = user_messages[:20] + user_messages[-20:]
        for i, msg in enumerate(selected, 1):
            lines.append(f"  {i}. {msg}")

        return "\n".join(lines)

    @staticmethod
    def _try_claude_max(prompt: str, project_id: Optional[str] = None,
                        config_dir: Optional[Path] = None) -> LLMOutcome:
        """Run the subscription lane under a fresh session id and book the call (K4b).

        The child gets no key, no other host and no cloud switch (``SUBSCRIPTION_SCRUB_KEYS``): it also
        analyses the sessions that may only go to Claude.
        ``config_dir`` is the login of the client group; None takes ``CLAUDE_CONFIG_DIR`` out.
        ``project_id`` is the project of the session being analysed and lands on the
        ledger line (``None``: no session context, the booker's own resolution applies;
        ``SCOPE_GLOBAL``: the session names no project, the call is not booked).
        ``spawn_refused`` names a child that never started (only a missing CLI
        here); a timeout or a non-zero exit after the spawn is a normal run
        whose transcript decides the tokens.
        """
        provider_switch.require("claude", consumer="deep_analyzer.claude_max", project_id=project_id)
        claude_bin = resolve_claude_cli() or "claude"
        session_id = str(uuid.uuid4())
        started = datetime.now(timezone.utc)
        env = scrub_env(os.environ, SUBSCRIPTION_SCRUB_KEYS)
        env.pop("CLAUDE_CONFIG_DIR", None)
        if config_dir is not None:
            env["CLAUDE_CONFIG_DIR"] = str(config_dir)
        try:
            result = subprocess.run(
                [claude_bin, "-p", "--output-format", "json", *DEEP_ANALYSIS_PRINT_FLAGS,
                 "--mcp-config", MCP_OFF_CONFIG, "--strict-mcp-config",
                 "--session-id", session_id],
                input=prompt,
                capture_output=True,
                text=True,
                timeout=90,
                env=env,
            )
        except FileNotFoundError:
            # The binary is absent from PATH — a launchd job inherits no shell
            # profile, so this is a distinct failure from a binary that runs
            # and then errors out (OI-1258).
            log("ERROR", "Claude CLI not found on PATH or in the native install locations")
            outcome, payload, spawn_refused = LLMOutcome("missing_cli"), None, "missing_cli"
        except subprocess.TimeoutExpired:
            log("ERROR", "Claude CLI timed out after 90s")
            outcome, payload, spawn_refused = LLMOutcome("timeout"), None, None
        except Exception as e:
            log("ERROR", f"Claude CLI error: {e}")
            outcome, payload, spawn_refused = LLMOutcome("error", stderr=str(e)), None, None
        else:
            outcome, payload = _child_outcome(result, "Claude CLI")
            if outcome.status == "empty":
                log("ERROR", "Claude CLI succeeded (rc=0) but produced no usable text")
            spawn_refused = None

        _book_analysis_call(
            provider="claude", model=_reported_model(payload, CLAUDE_MAX_MODEL),
            session_id=session_id, started=started, project_id=project_id,
            spawn_refused=spawn_refused, config_dir=config_dir,
        )
        return outcome

    @staticmethod
    def _fetch_deepseek_balance(api_key: str) -> dict:
        """GET DeepSeek's ``/user/balance`` and return the parsed JSON body.

        This is the pre-flight probe. ``/v1/models`` is deliberately not used:
        it answers OK for an account that cannot pay (on 2026-09-14 the door
        reported ``API OK`` and the run failed 11 seconds later on 402).
        """
        import urllib.request
        req = urllib.request.Request(
            DEEPSEEK_BALANCE_URL,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    @classmethod
    def _deepseek_preflight(cls, api_key: str) -> LLMOutcome:
        """Check own key and balance once per process; cache the verdict.

        Returns ``ok`` or a failure outcome (``key_missing``, ``balance_low``,
        ``balance_unavailable``). Every failure is logged at ERROR, once, with
        the reason. The key value is never logged.
        """
        if cls._deepseek_preflight_cache is not None:
            return cls._deepseek_preflight_cache

        outcome = cls._run_deepseek_preflight(api_key)
        cls._deepseek_preflight_cache = outcome
        return outcome

    @classmethod
    def _run_deepseek_preflight(cls, api_key: str) -> LLMOutcome:
        if not (api_key or "").strip():
            msg = (f"{DEEPSEEK_API_KEY_ENV} not set: deepseek-harness needs the own "
                   f"DeepSeek key (the lane must never ride the OAuth subscription); "
                   f"deep analysis is skipped for this run")
            log("ERROR", msg)
            return LLMOutcome("key_missing", stderr=msg)

        try:
            body = cls._fetch_deepseek_balance(api_key)
        except Exception as e:
            msg = (f"DeepSeek balance check failed ({type(e).__name__}: {e}); "
                   f"deep analysis is skipped for this run")
            log("ERROR", msg)
            return LLMOutcome("balance_unavailable", stderr=msg)

        if not isinstance(body, dict) or type(body.get("is_available")) is not bool:
            msg = "DeepSeek balance response has no boolean is_available; deep analysis is skipped"
            log("ERROR", msg)
            return LLMOutcome("balance_unavailable", stderr=msg)
        if body["is_available"] is False:
            msg = (f"DeepSeek account reports is_available={body.get('is_available')}; "
                   f"deep analysis is skipped for this run (top up the account)")
            log("ERROR", msg)
            return LLMOutcome("balance_low", stderr=msg)

        infos = body.get("balance_infos")
        if not isinstance(infos, list) or any(not isinstance(info, dict) for info in infos):
            msg = "DeepSeek balance response has invalid balance_infos; deep analysis is skipped"
            log("ERROR", msg)
            return LLMOutcome("balance_unavailable", stderr=msg)

        minimums = {"USD": DEEPSEEK_MIN_BALANCE_USD, "CNY": DEEPSEEK_MIN_BALANCE_CNY}
        row = next((i for cur in minimums for i in infos if i.get("currency") == cur), None)
        if row is None:
            msg = (f"DeepSeek balance response has no USD or CNY row (currencies="
                   f"{[i.get('currency') for i in infos]}); "
                   f"deep analysis is skipped for this run")
            log("ERROR", msg)
            return LLMOutcome("balance_unavailable", stderr=msg)

        currency = row["currency"]
        try:
            raw_balance = row.get("total_balance")
            if isinstance(raw_balance, bool):
                raise ValueError("boolean balance")
            balance = float(raw_balance)
            if not math.isfinite(balance):
                raise ValueError("non-finite balance")
        except (TypeError, ValueError, OverflowError):
            msg = (f"DeepSeek balance response has no readable {currency} total_balance; "
                   f"deep analysis is skipped for this run")
            log("ERROR", msg)
            return LLMOutcome("balance_unavailable", stderr=msg)

        if balance < minimums[currency]:
            msg = (f"DeepSeek balance {balance:.2f} {currency} is below the minimum "
                   f"{minimums[currency]:.2f} {currency}; deep analysis is skipped "
                   f"for this run (top up the account)")
            log("ERROR", msg)
            return LLMOutcome("balance_low", stderr=msg)

        log("INFO", f"DeepSeek balance OK: {balance:.2f} {currency}")
        return LLMOutcome("ok", text=f"balance_ok={balance:.2f} {currency}")

    @classmethod
    def _try_deepseek_harness(cls, prompt: str, project_id: Optional[str] = None) -> LLMOutcome:
        """Run deep analysis via the claude CLI driving DeepSeek's Anthropic-compatible endpoint.

        Uses the measured-safe key-auth recipe from
        ``provider_spawns.deepseek_harness_spawn``: own ``DEEPSEEK_API_KEY``,
        ``ANTHROPIC_AUTH_TOKEN`` bearer, telemetry suppressed, MCP off, and the
        Anthropic credentials scrubbed from the child environment. Fails closed
        when no own key is available: never falls back to the OAuth
        subscription (constraint deepseek-harness-subscription-blocked).

        Before the first call the own key and the ``/user/balance`` are checked
        (``_deepseek_preflight``); a failure there is a loud, counted failure
        (``key_missing``, ``balance_low``, ``balance_unavailable``) and no
        subprocess is started.

        Model is ``VNX_ANALYZER_DEEPSEEK_MODEL`` (default ``deepseek-flash``).

        Layer 1 of the provider switch: raises ``provider_switch.ProviderDisabledError`` before
        any balance check or launch when the deepseek family is switched off for ``project_id``.

        ``project_id`` is also the project the call's ledger line is booked on: the
        session's own, never this process's ``VNX_PROJECT_ID``. ``SCOPE_GLOBAL`` (the
        session names no project) is not booked at all; ``None`` (a direct call with no
        session context) keeps the booker's own resolution.

        The call books one cost-ledger line (K4b) whatever its outcome: a preflight
        that refused before the spawn is ``spawn_refused=<status>`` (five zeros), a
        timeout or a failed child is a run whose transcript decides the tokens.
        """
        provider_switch.require("deepseek-harness", consumer="deep_analyzer.deepseek_harness",
                                project_id=project_id)
        api_key = os.environ.get(DEEPSEEK_API_KEY_ENV, "")
        session_id = str(uuid.uuid4())
        started = datetime.now(timezone.utc)
        spawn_refused: Optional[str] = None
        try:
            preflight = cls._deepseek_preflight(api_key)
            if preflight.status != "ok":
                spawn_refused = preflight.status
                return replace(preflight, cause=f"{preflight.status}: {preflight.stderr}"[:CLI_CAUSE_LIMIT])
            # The launch stays in this method's body on purpose: a helper that opened the
            # process would be a launch function the provider-switch census cannot see.
            claude_bin = resolve_claude_cli() or "claude"
            cli_args = build_harness_argv(
                claude_bin, DEEPSEEK_HARNESS_MODEL, output_format="json",
                print_flags=list(DEEP_ANALYSIS_PRINT_FLAGS), session_id=session_id)
            try:
                child_env = build_harness_child_env(api_key)
            except HarnessConfigDirError as exc:
                log("ERROR", f"DeepSeek harness config dir unsafe, not spawning: {exc}")
                spawn_refused = "harness_config_dir"
                return LLMOutcome("error", stderr=str(exc)[:200])
            try:
                result = subprocess.run(cli_args, input=prompt, capture_output=True,
                                        text=True, timeout=120, env=child_env)
            except FileNotFoundError:
                log("ERROR", "Claude CLI not found for deepseek-harness")
                spawn_refused = "missing_cli"
                return LLMOutcome("missing_cli")
            except subprocess.TimeoutExpired:
                log("ERROR", "DeepSeek harness timed out (120s)")
                return LLMOutcome("timeout")
            except Exception as e:
                log("ERROR", f"DeepSeek harness error: {e}")
                return LLMOutcome("error", stderr=str(e))
            context = f"preflight={preflight.status}; {preflight.text or 'balance unknown'} (cached)"
            return _child_outcome(result, "DeepSeek harness", context)[0]
        finally:
            _book_analysis_call(
                provider="deepseek-harness",
                model=harness_run_cost.lane_model("deepseek-harness", DEEPSEEK_HARNESS_MODEL),
                session_id=session_id, started=started, project_id=project_id,
                spawn_refused=spawn_refused,
            )

    @classmethod
    def _try_ollama(cls, prompt: str, project_id: Optional[str] = None) -> LLMOutcome:
        provider_switch.require("ollama", consumer="deep_analyzer.ollama", project_id=project_id)
        if not cls._probe_ollama():
            # The probe already logs the specific reason (unreachable server,
            # zero models, or the configured model missing) — no subprocess-
            # equivalent call was ever issued, so this is a config_skip, not
            # an attempted-and-failed call (fix1585-r2).
            return LLMOutcome("config_skip")
        try:
            import urllib.request
            payload = json.dumps({
                "model": ollama_model(),
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.3, "num_predict": 2048},
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{cls._ollama_host()}/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                text = body.get("response", "")
        except Exception as e:
            log("INFO", f"Ollama not available: {e}")
            return LLMOutcome("error", stderr=str(e))

        if not (text or "").strip():
            return LLMOutcome("empty", text=text)
        return LLMOutcome("ok", text=text)

    @staticmethod
    def _parse_response(text: str) -> Optional[dict]:
        json_match = re.search(r'\{[\s\S]*\}', text)
        if not json_match:
            return None
        try:
            return json.loads(json_match.group())
        except json.JSONDecodeError:
            return None
