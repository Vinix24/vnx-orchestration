"""failure_classification.py — classify dispatch failures so a receipt carries
distinguishable failure_reason and failure_class fields instead of a sentinel
"(no error captured)" log line.

OI-866 (blocker): the fabric currently writes no error/error_detail/failure_reason
field into the receipt when a dispatch fails. A 401 auth rejection, an empty
completion, a model error, and a timeout all produce the same silent receipt.
This module gives every failure path a structured classification so an operator
can tell them apart without tailing log files.

Taxonomy ownership (dispatch 20260816-p10b-provider-observability): THIS module
owns the receipt-facing failure taxonomy — the ``failure_class`` /
``failure_reason`` pair stamped on a dispatch receipt. ``failure_classifier.py``
carries a DIFFERENT, non-overlapping taxonomy (delivery-code → retryable
mapping for the tmux lane's release_on_delivery_failure) and references this
module as the owner of the receipt-facing concern; it must not re-derive or
duplicate these categories.

Categories
----------
auth_rejected    — HTTP 401/403 from the provider endpoint (proxy, API, etc.)
empty_completion — call succeeded (HTTP 200) but the model returned zero text
timeout          — call exceeded its deadline
model_error      — the model/provider itself returned an error (5xx, rate-limit, etc.)
credit_exhausted — provider/gateway balance or credits ran out (HTTP 402 and
                    variants); dispatch 20260816-p9p10-failure-reason-root
completion_without_execution — the provider emitted tool_calls but the
                    dispatch worktree shows no git changes: kimi_spawn.py's
                    fabrication guard fired. A real failure mode, distinct
                    from `unknown`: a higher-tier model can actually execute
                    the tool calls it claims to. P3, dispatch
                    20260821-q3-failure-class-split.
no_verdict       — the gate-runner CLI (e.g. codex) exited without producing
                    a parseable verdict — a process-level flake (stdin never
                    fed, no NDJSON event emitted), not a real model/provider
                    error. P3, dispatch 20260821-q3-failure-class-split.
tool_missing     — the provider CLI binary itself could not be found on the
                    host (e.g. resolved relative to the repo instead of
                    PATH). P3, dispatch 20260821-q3-failure-class-split.
local_key_missing — the own provider key is absent from both the environment
                    and the provider env file, so the spawn refused BEFORE any
                    API call. A LOCAL config error, not a provider auth
                    rejection: it must never map to auth_rejected, which cools
                    the lane down for everyone. OI-2182.
provider_switched_off — the operator switched the provider family off
                    (``vnx providers``), so nothing was called. Never a
                    reachability fact: it is matched before every keyword bag
                    (a refusal detail can carry "auth" in the operator's
                    reason), and neither the lane cooldown nor the door's
                    known-rejected check counts it. Provider-schakelaar B.
api_blocked      — an edge block in front of the provider API (Cloudflare
                    "Attention Required!" page, answered as HTTP 403). Transient:
                    the next fire of the same dispatch on the same model works.
                    Matched before the auth keyword bag, so "authenticate" or
                    "403" in the same text never makes it auth_rejected.
                    OI-2796.
paid_lane_budget_exceeded — a paid lane (deepseek/glm harness) was refused by the
                    daily spend cap before any API call. Deterministic, with a
                    known next step: another lane, or a refire after 00:00Z UTC.
                    OI-2783.
content_class_provider — content refused for an outside provider before any call (AO-P, AO-1a).
cancelled        — the lane stopped the builder on a cancel request (ADR-112).
stalled          — the lane stopped a builder that proved to hang (ADR-112).
login_ended      — the claude login ended: the builder stopped on it, or the door
                    started none (OI-3664). Says nothing about the work. Only for
                    provider ``claude``.
unknown          — everything else; should be rare after OI-866

Vocabulary note (P3, dispatch 20260821-q3-failure-class-split): this module's
categories are lowercase and are the ONLY vocabulary that reaches
``providers.smart_router.tier_routing.escalate_tier`` / `_ESCALATION_TABLE`.
``exit_classifier.py`` (headless CLI runs) has its own, separate UPPERCASE
`FC_*` taxonomy (`FC_UNKNOWN`, `FC_TIMEOUT`, ...) — traced call chain: its
only consumer is `headless_adapter.py`, which stamps
`classification.failure_class` onto its own result/receipt fields and never
calls `escalate_tier` or `dispatch_bridge.stage_escalation_bundle`. The only
production caller of `stage_escalation_bundle` is
`dispatch_cli._maybe_stage_escalation`, which derives `failure_class`
exclusively from `classify_failure_safe` in THIS module. The two vocabularies
therefore never meet at `escalate_tier` today — see
`tests/test_smart_router_quality_tier.py`'s vocabulary-separation test, which
pins this by asserting `escalate_tier(failure_class="UNKNOWN")` (the
exit_classifier spelling) raises, while `failure_class="unknown"` (this
module's spelling) does not.

dispatch 20260816-p9p10-failure-reason-root: the glm-harness and
deepseek-harness lanes route through the `claude` CLI, so a provider-side API
error (e.g. "API Error: 402 Insufficient Balance") arrives as ordinary
assistant TEXT in ``completion_text`` — the spawn never populates ``error``
for that case. classify_failure previously only pattern-matched ``error``,
so any failure with a real, readable completion and no separate ``error``
fell through to the contentless ``"(no error captured)"`` fallback even
though the reason was sitting right there on disk. classify_failure now also
scans ``completion_text`` (only when ``error`` is empty — a caller-supplied
``error`` stays authoritative) and, failing a specific pattern match, surfaces
a bounded snippet of the completion itself instead of just its length.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, Mapping, Optional


FAILURE_CLASSES = frozenset({
    "auth_rejected",
    "empty_completion",
    "timeout",
    "model_error",
    "credit_exhausted",
    "completion_without_execution",
    "no_verdict",
    "tool_missing",
    "local_key_missing",
    "provider_switched_off",
    "api_blocked",
    "paid_lane_budget_exceeded",
    "content_class_provider",
    "cancelled",
    "stalled",
    "login_ended",
    "unknown",
})
CANCELLED_PREFIX = "cancelled_by_request:"  # how the lane's own error of a cancelled run starts
STALLED_PREFIX = "stalled_builder:"  # and that of a run it stopped on a proven stall

LOGIN_ENDED = "login_ended"
LOGIN_ENDED_PREFIX = f"{LOGIN_ENDED}:"  # how the door's refusal and the receipt's reason start

# The messages of the claude CLI 2.1.357 for a login that is over, each with its own request
# to log in. Only at the END of a text: a builder that quotes one and goes on is not stopped
# on it. ``Not logged in`` is left out: it can also be an environment without USER, PATH or
# keychain.
_LOGIN_ENDED_AT_END_RE = re.compile(
    r"(?:"
    r"this login reached its time limit and cannot be renewed\. Run `claude auth login` to sign in "
    r"again, or use `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs"
    r"|(?:this login reached its time limit|Login reached its time limit|Login expired|OAuth token revoked)"
    r"(?:\s*\u00b7\s*(?:Please run /login|Sign in again to continue"
    r"|Run /login to sign in again(?:, or re-authenticate your Anthropic profile)?)"
    r"|\. Log in again"
    r"|\. Set CLAUDE_CODE_OAUTH_TOKEN to a new token from `claude setup-token`, or unset it and run "
    r"`claude auth login`)"
    r")\.?\Z"
)
# What the lane appends behind the builder's own text after a publication.
_LANE_NOTES_RE = re.compile(r"(?:\n\[lane-publication\][^\n]*)+\Z")


def _is_login_ended_failure(provider: str, error: Optional[str], completion: str) -> bool:
    """True for a claude failure that is the end of its login, never on a word like "auth"."""
    if provider != "claude":  # the harness lanes run the same CLI on a key of their own
        return False
    if error and error.startswith(LOGIN_ENDED_PREFIX):
        return True
    texts = (_LANE_NOTES_RE.sub("", completion).rstrip(), (error or "").rstrip())
    return any(_LOGIN_ENDED_AT_END_RE.search(text) for text in texts)


def is_login_ended(record: Mapping[str, Any]) -> bool:
    """True when a ledger line says it ended on the claude login (receipt or end line)."""
    return record.get("failure_class") == LOGIN_ENDED or record.get("reason") == LOGIN_ENDED


def is_login_refusal(record: Mapping[str, Any]) -> bool:
    """True for the door's refused start on an ended login: no builder ran."""
    return is_login_ended(record) and record.get("delivery_state") == "delivery_refused"


def stopped_on_login(records: Iterable[Mapping[str, Any]]) -> bool:
    """True when the lines of ONE dispatch say nothing about its work.

    A builder that ran and stopped on its login, or a refused start with no run behind it.
    A refused start followed by a run under the same id is that run's story.
    """
    refused = ran = False
    for record in records:
        if is_login_refusal(record):
            refused = True
        elif is_login_ended(record):
            return True
        elif record.get("status") or record.get("end_state"):
            ran = True
    return refused and not ran


# A provider_switch refusal: ``SwitchDecision.detail()`` of a refused call starts with this
# token (``provider_switch.REASON_SWITCHED_OFF``), and every refusal the fabric records passes
# that detail as the error. Spelled out here because this module stays stdlib-only.
PROVIDER_SWITCHED_OFF = "provider_switched_off"

# The `reason` a REVIEW-GATE result record is booked under when the provider
# refused the run because its quota/credit is spent. The gate-result store has
# its own reason vocabulary (gate_recorder.EXECUTION_FAILURE_REASONS), separate
# from the receipt-facing FAILURE_CLASSES above — this is that store's word for
# the same underlying state `credit_exhausted` names here.
#
# It lives in THIS module, not in gate_recorder where it is written, because
# both ends of the contract have to reach it: gate_recorder (which imports the
# whole receipt stack) and stop_conditions (which documents itself as
# self-contained and importable on its own — importing gate_recorder from it
# breaks that, measured). This module is stdlib-only, so it is the one place
# both can import from cheaply.
#
# The value deliberately reuses `lane_exhausted`, the word the fabric already
# uses for this state in governance_emit._LANE_EXHAUSTED_MARKERS,
# gate_request_handler._lane_exhausted_or_expired and the takeover chain. A
# synonym would be a vocabulary that overlaps only by agreement, and that
# fails open the first time a reader knows one word and the writer uses the
# other.
GATE_QUOTA_REFUSAL_REASON = "lane_exhausted"
# GitHub's rate limit refused a review's diff; here for the same reason as above.
GATE_GITHUB_RATE_LIMITED_REASON = "github_rate_limited"
# The PR has no change of its own; no reviewer was started (OI-3801).
GATE_EMPTY_PR_DIFF_REASON = "empty_pr_diff"
# The provider had no room for the codex model (OI-3736).
GATE_MODEL_AT_CAPACITY_REASON = "model_at_capacity"

# Prefix of the one synthetic blocking entry gate_artifacts adds to a rejection
# that has no blocking finding (OI-1938). Lives here, stdlib-only, so both the
# writer (gate_artifacts) and the reader (stop_conditions) import one literal
# without stop_conditions pulling in the receipt stack.
VERDICT_ENTRY_PREFIX = "verdict_without_blocking_finding"
VERDICT_WITHOUT_FINDINGS = "verdict_without_findings"

# Credit/balance exhaustion — matched on phrases actually observed in the
# ledger (measured 2026-08-16, dispatch 20260816-p9p10-failure-reason-root):
# deepseek-harness prints a direct "API Error: 402 Insufficient Balance";
# glm-harness's OpenRouter gateway wraps the same signal inside a 500
# "litellm.acompletion" envelope ("...requires more credits...",
# "openrouter_credits" in the error metadata). Provider error text is not a
# stable contract — a future variant that does not match one of these phrases
# falls through to `unknown` below and must be added here explicitly once
# observed, never silently absorbed back into a contentless placeholder.
#
# OI-1628, measured 2026-09-05 on three live dispatches
# (~/.codex/sessions/2026/09/05/rollout-*.jsonl): codex reports its own
# quota exhaustion inside a `task_complete` event's `error` object —
# {"message": "You've hit your usage limit. ...", "codex_error_info":
# "usage_limit_exceeded"}. "hit your usage limit" is deliberately narrower
# than the bare phrase "usage limit": kimi's own 403 auth-rejection prose
# ("reached your usage limit" / "usage limit for this billing cycle",
# already GEMETEN OI-1433 2026-08-22) shares the "usage limit" substring
# with a different verb, so the broad form would reclassify kimi's
# auth_rejected as credit_exhausted. "hit your usage limit" was already
# vetted codex-specific in governance_emit.py's _LANE_EXHAUSTED_MARKERS
# (2026-08-26) — it did not yet exist in this receipt-facing taxonomy.
CREDIT_EXHAUSTED_KEYWORDS = (
    "insufficient balance",
    "insufficient_balance",
    "insufficient credits",
    "requires more credits",
    "add more credits",
    "openrouter_credits",
    "hit your usage limit",
    "usage_limit_exceeded",
)

# P3 (dispatch 20260821-q3-failure-class-split): three real, distinguishable
# failure modes that previously fell into `unknown` together (measured on the
# ledger, 19-08 through 21-08: 15 `unknown` receipts, 3 separable causes).
# Matched on narrow, explicit substrings — never a broad word that could
# swallow an unrelated reason — each grounded in the exact text the source
# emits:
#   - kimi_spawn.py's fabrication guard: "...completion without execution
#     (fabrication guard)..."
#   - codex_spawn.py's stderr-tail surfacing ("codex stderr tail: {tail}")
#     when the tail is codex waiting on stdin and never emitting a verdict
#     event: "codex stderr tail: Reading prompt from stdin..."
#   - a provider spawn's FileNotFoundError branch, e.g. kimi_spawn.py:
#     "kimi CLI not found: {exc}...", and the equivalent
#     "<provider> CLI not found: {exc}" phrasing in
#     classifier_providers/{codex,gemini,haiku,deepseek}_provider.py.
_COMPLETION_WITHOUT_EXECUTION_MARKER = "completion without execution"
_NO_VERDICT_MARKERS = ("codex stderr tail", "reading prompt from stdin")
_TOOL_MISSING_MARKER = "cli not found"

# OI-2182: a DeepSeek spawn's own fail-closed refusal when the own key is in
# neither the environment nor the provider env file. This is a LOCAL config
# error (the key may simply not be exported into this shell), not a provider
# auth rejection — booking it as auth_rejected would cool the lane down for
# everyone. The marker is part of the refusal error text emitted by
# provider_spawns.deepseek_harness_spawn and provider_dispatch, and is matched
# BEFORE the auth keyword bag so "api_key"/"forbidden" in the same sentence
# cannot steal the classification back to auth_rejected.
_LOCAL_KEY_MISSING_MARKER = "local key missing"

# OI-2796, measured 13-11 on dlv-b452a2bd798c and dlv-f121e49516df: the last line of
# the run was "Failed to authenticate. API Error: 403 Attention Required! | Cloudflare".
# Both phrases must occur: "cloudflare" alone also names a real, persistent 403 from a
# provider behind Cloudflare, and "attention required" alone is generic prose.
_API_BLOCKED_MARKERS = ("attention required", "cloudflare")

_API_BLOCKED_REASON = (
    "transient block in front of the API (Cloudflare edge, not an auth fact): the work "
    "is on branch dispatch/<dispatch_id> or in its worktree, refire as a round (-r2) "
    "after a pause"
)

# Provider gateways (observed: glm-harness's litellm/OpenRouter proxy) can wrap
# the real one-line reason inside a multi-KB nested JSON blob carrying dozens
# of duplicated retry attempts. Prefer the first quoted "message" field (the
# provider's own sentence) when present.
_JSON_MESSAGE_RE = re.compile(r'"message"\s*:\s*"([^"]*)"')
_MAX_DETAIL_LEN = 300

# OI-1333: a completion that fails every keyword match above (credit/auth/
# model_error) AND is this short cannot possibly carry the report contract —
# report_body_contract.py requires >= 50 non-whitespace chars for the Summary
# heading alone, before any of the other three required headings. Below this
# floor, a non-report reply reads as a bare, uninformative fragment rather
# than a legitimate short answer, so it belongs in `empty_completion`
# (escalation: retry_same_tier) rather than `unknown` (no_climb).
#
# Measured 2026-08-18 against t0_receipts.ndjson (schema_version=2 dispatch
# receipts) plus the on-disk report bodies each receipt's report_path points
# to — 504 successful completions, 69 real (non-placeholder) failed ones:
#   SUCCESS completions : n=504, min=262 chars (smallest legitimate report)
#   FAILURE completions : n=69,  smallest genuinely-empty fragment observed
#                          is 17 chars ("Request timed out", the measured
#                          OI-1333 case, dispatch 20260817-d1592r3-pro);
#                          the smallest short-but-NAMED unmatched error text
#                          observed is 34 chars ("API Error: Content block
#                          not found") — informative enough to stay `unknown`
#                          per this module's own "never silently absorb a
#                          named-but-unmatched error" policy (see module
#                          docstring). Nothing was observed in [18, 33].
# 25 sits in that unobserved gap: well clear of the 17-char measured floor,
# well clear of the 34-char named-error floor, and an order of magnitude
# below the smallest real success (262).
_NEAR_EMPTY_COMPLETION_CHARS = 25


# OI-2062: codex answers a model it will not run with http 400 and one of two
# measured sentences, on stderr or inside the JSON event stream. The unrelated
# line "failed to load models cache: missing field base_instructions" is noise
# and never matches. The sentence carries the provider's own words, so a gate
# result or a build report can name the refused model instead of a bare exit code.
_CODEX_MODEL_REFUSAL_RE = re.compile(
    r"The '[^']+' model (?:is not supported when using Codex with a ChatGPT account\.?"
    r"|requires a newer version of Codex\.(?: Please upgrade to the latest app or CLI and try again\.)?)"
)
CODEX_MODEL_REFUSAL_SENTENCE_CHARS = 500


def find_codex_model_refusal(*texts: Optional[str]) -> Optional[str]:
    """Return codex's own model-refusal sentence (at most 500 chars) found in *texts*, else None."""
    for text in texts:
        match = _CODEX_MODEL_REFUSAL_RE.search(text or "")
        if match:
            return match.group(0)[:CODEX_MODEL_REFUSAL_SENTENCE_CHARS]
    return None


_CODEX_CAPACITY_RE = re.compile(r"Selected model is at capacity\.")


class CodexCapacityWatch:
    """What codex itself last reported about a full model, read line by line (OI-3736).

    Only an ``error`` record on stdout and a stderr line that is no JSON can set
    ``sentence``; an answer, a tool result or a diff that quotes it cannot. A
    later record of another type clears it. ``turn.failed`` does not: it is how
    codex ends the very turn that reported the error.
    """

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.sentence: Optional[str] = None
        self._partial = {"stdout": b"", "stderr": b""}

    def feed(self, stream: str, chunk: bytes) -> None:
        if not self.enabled:
            return
        *lines, self._partial[stream] = (self._partial[stream] + chunk).split(b"\n")
        for line in lines:
            self._read(stream, line.decode("utf-8", errors="replace").strip())

    def close(self) -> None:
        """Read the last line of each stream, which may lack its newline."""
        for stream in self._partial:
            self.feed(stream, b"\n")

    def _read(self, stream: str, line: str) -> None:
        if not line:
            return
        try:
            record = json.loads(line)
        except ValueError:
            if stream == "stderr" and _CODEX_CAPACITY_RE.search(line):
                self.sentence = line[:CODEX_MODEL_REFUSAL_SENTENCE_CHARS]
            return
        if stream != "stdout" or not isinstance(record, dict) or record.get("type") == "turn.failed":
            return
        message = record.get("message")
        full = record.get("type") == "error" and isinstance(message, str) and _CODEX_CAPACITY_RE.search(message)
        self.sentence = message[:CODEX_MODEL_REFUSAL_SENTENCE_CHARS] if full else None


def _extract_detail(text: Optional[str], max_len: int = _MAX_DETAIL_LEN) -> str:
    """Pull a bounded, human-readable detail out of raw error/completion text.

    Falls back to a truncated, whitespace-collapsed prefix of the raw text
    when no JSON "message" field is present, so a receipt's failure_reason
    never carries a multi-KB blob.
    """
    text = text or ""
    match = _JSON_MESSAGE_RE.search(text)
    detail = match.group(1) if match else text
    detail = " ".join(detail.split())
    if len(detail) > max_len:
        detail = detail[:max_len].rstrip() + "…"
    return detail or "(empty)"


def _classify_marker_failures(
    signal_text: str, error: Optional[str], completion: str
) -> Optional[Dict[str, Optional[str]]]:
    """Classify the narrow marker refusal classes, in priority order.

    api_blocked and paid_lane_budget_exceeded (OI-2796, OI-2783), then
    completion_without_execution, no_verdict, tool_missing and
    local_key_missing are matched here — before the broader auth/model keyword
    bags — because each carries a specific, non-overlapping phrase that a
    generic keyword must never swallow.  Most importantly, local_key_missing
    (OI-2182) refusal text also contains "api_key"/"forbidden", so it is
    matched before the auth bag and never reclassified as auth_rejected (which
    would cool the lane down for everyone).
    """
    refusal_failure = _classify_refusal_failures(signal_text, error)
    if refusal_failure is not None:
        return refusal_failure
    marker_classes = (
        ((_COMPLETION_WITHOUT_EXECUTION_MARKER,), "completion_without_execution"),
        (_NO_VERDICT_MARKERS, "no_verdict"),
        ((_TOOL_MISSING_MARKER,), "tool_missing"),
        ((_LOCAL_KEY_MISSING_MARKER,), "local_key_missing"),
    )
    for markers, failure_class in marker_classes:
        if all(marker in signal_text for marker in markers):
            detail = error if error else _extract_detail(completion)
            return {"failure_class": failure_class, "failure_reason": detail}
    return None


def _classify_refusal_failures(
    signal_text: str, error: Optional[str]
) -> Optional[Dict[str, Optional[str]]]:
    """Classify a Cloudflare edge block and a paid-lane budget refusal (OI-2796, OI-2783).

    Both are matched before the auth keyword bag: the edge-block text carries
    "authenticate" and "403", which would otherwise make it auth_rejected, a class
    that is treated as a persistent auth or quota fact. A budget refusal is only ever
    the caller-supplied error, never a model's own completion text.
    """
    if all(marker in signal_text for marker in _API_BLOCKED_MARKERS):
        return {"failure_class": "api_blocked", "failure_reason": _API_BLOCKED_REASON}
    if error and error.startswith("content_class_provider:"):  # a project id in it may hold "auth"
        return {"failure_class": "content_class_provider", "failure_reason": error}
    # Lazy: paid_lane_budget pulls the cost ledger, and this module stays stdlib-only at
    # import time because stop_conditions and gate_recorder import it.
    from paid_lane_budget import PAID_LANE_BUDGET_REFUSAL_PREFIX  # noqa: PLC0415

    if error and error.lstrip().startswith(PAID_LANE_BUDGET_REFUSAL_PREFIX):
        return {
            "failure_class": "paid_lane_budget_exceeded",
            "failure_reason": (
                f"{_extract_detail(error)} — refused before any API call: restage on a "
                "subscription lane, or refire after 00:00Z UTC when the daily budget resets"
            ),
        }
    return None


def _classify_credit_exhausted(
    signal_text: str,
    error: Optional[str],
    completion: str,
    provider: str,
    sub_provider: Optional[str],
) -> Optional[Dict[str, Optional[str]]]:
    """Classify a provider/gateway balance or credit exhaustion, else None."""
    if not any(kw in signal_text for kw in CREDIT_EXHAUSTED_KEYWORDS):
        return None
    source = _error_source(provider, sub_provider)
    detail = _extract_detail(error if error else completion)
    return {
        "failure_class": "credit_exhausted",
        "failure_reason": f"{source}: credit/balance exhausted — {detail}",
    }


def _classify_named_ends(
    signal_text: str, error: Optional[str], completion: str, provider: str,
) -> Optional[Dict[str, Optional[str]]]:
    """A cancel, a stall, a switched-off provider and an ended login: matched before every keyword bag.

    Only the caller-supplied error carries a cancel or a switch refusal; a model's own
    completion text never makes one. Matched first so a reason like "auth rotation" in the
    decision detail can never turn it into auth_rejected.
    """
    if error and error.startswith(STALLED_PREFIX):
        return {"failure_class": "stalled", "failure_reason": error}
    if error and (error.startswith(CANCELLED_PREFIX) or PROVIDER_SWITCHED_OFF in signal_text):
        return {"failure_class": "cancelled" if error.startswith(CANCELLED_PREFIX) else "provider_switched_off", "failure_reason": error}
    # A failed pull request step is no failure of the model, and a commit id in it can hold "403".
    if error and error.startswith(("rate_limited:", "lane_pr_failed", "dispatch_branch_no_pr")):
        return {"failure_class": "unknown", "failure_reason": error}
    # The builder's text never goes into the reason; ``envelope_govern`` adds which login.
    if _is_login_ended_failure(provider, error, completion):
        reason = (error if error and error.startswith(LOGIN_ENDED_PREFIX)
                  else f"{LOGIN_ENDED_PREFIX} the claude login ended while the builder ran")
        return {"failure_class": LOGIN_ENDED, "failure_reason": reason}
    return None


def classify_failure(
    *,
    status: str,
    error: Optional[str] = None,
    completion_text: Optional[str] = None,
    timed_out: bool = False,
    provider: str = "",
    sub_provider: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    returncode: Optional[int] = None,
) -> Dict[str, Optional[str]]:
    """Classify a dispatch failure into a structured {failure_class, failure_reason} dict.

    Callers that already know certain facts (e.g. a spawn function caught a
    BrokenPipeError) should pass them in ``error``.  The function gives priority
    to explicit signals (timeout flag, auth keywords) before falling back to
    pattern matching on the raw error string.

    Returns a dict with two keys; both are ``None`` when the status is
    "success" (callers should skip classification in that case).  A status of
    "timeout" produces ``failure_class="timeout"`` regardless of other signals
    so the receipt is unambiguous.
    """
    if status == "success":
        return {"failure_class": None, "failure_reason": None}

    # ── timeout ──────────────────────────────────────────────────────────
    if status == "timeout" or timed_out:
        reason = _build_reason("deadline exceeded", duration_seconds, provider, sub_provider)
        return {"failure_class": "timeout", "failure_reason": reason}

    # ── empty completion (call succeeded, no text) ───────────────────────
    completion = (completion_text or "").strip()
    if not completion and error is None:
        # _fail_loud_on_empty_success already downgrades a blank success to
        # failure with an error message.  If we reach here without an error,
        # it means the spawn itself reported success with no text and no
        # guard caught it — classify it explicitly so it is never silent.
        return {
            "failure_class": "empty_completion",
            "failure_reason": (
                f"provider={provider} returned an empty completion with "
                f"returncode={returncode} (no error captured by spawn)"
            ),
        }

    # A caller-supplied `error` stays authoritative and completion_text is
    # never consulted for it. Only when `error` is empty does the provider's
    # failure text live solely in the completion (see module docstring) —
    # scan that instead so it is never silently discarded.
    signal_text = error.lower() if error else completion.lower()

    if (named := _classify_named_ends(signal_text, error, completion, provider)) is not None:
        return named

    # ── credit / balance exhaustion ────────────────────────────────────────
    # Checked before model_keywords so glm-harness's outer "500" wrapper never
    # hides the real, actionable 402-credits cause nested inside it.
    credit_failure = _classify_credit_exhausted(
        signal_text, error, completion, provider, sub_provider
    )
    if credit_failure is not None:
        return credit_failure

    # ── narrow marker failures (checked before the auth/model keyword bags) ─
    # completion_without_execution / no_verdict / tool_missing / local_key_missing.
    # local_key_missing (OI-2182) must win over the auth bag below: its refusal
    # text also carries "api_key"/"forbidden", which would otherwise reclassify
    # a local config error as auth_rejected and cool the lane down for everyone.
    marker_failure = _classify_marker_failures(signal_text, error, completion)
    if marker_failure is not None:
        return marker_failure

    # ── auth rejection ───────────────────────────────────────────────────
    auth_keywords = (
        "authentication", "auth",
        "credentials", "credential",
        "apikey", "api key", "api_key",
        "unauthorized", "forbidden",
        "401", "403",
    )
    if any(kw in signal_text for kw in auth_keywords):
        source = _error_source(provider, sub_provider)
        detail = error if error else _extract_detail(completion)
        return {
            "failure_class": "auth_rejected",
            "failure_reason": f"{source}: {detail}",
        }

    # ── model / provider error ──────────────────────────────────────────
    model_keywords = (
        "rate limit", "rate_limit", "ratelimit",
        "overloaded", "capacity",
        "server error", "internal error",
        "500", "502", "503", "504",
        "bad gateway", "service unavailable",
    )
    if any(kw in signal_text for kw in model_keywords):
        return {"failure_class": "model_error", "failure_reason": error if error else _extract_detail(completion)}

    # ── error present but no keyword match ───────────────────────────────
    if error:
        return {"failure_class": "unknown", "failure_reason": error}

    # ── error absent, completion non-empty, too short to be a report ─────
    # (OI-1333) A completion under the floor is not meaningfully different
    # from an empty one — see _NEAR_EMPTY_COMPLETION_CHARS above for the
    # measurement backing this boundary.
    if len(completion) < _NEAR_EMPTY_COMPLETION_CHARS:
        return {
            "failure_class": "empty_completion",
            "failure_reason": (
                f"provider={provider} returned a near-empty completion "
                f"({len(completion)} chars, below the "
                f"{_NEAR_EMPTY_COMPLETION_CHARS}-char floor a report needs) "
                f"with returncode={returncode}: {_extract_detail(completion)}"
            ),
        }

    # ── error absent but completion is non-empty and long enough to be
    # informative — surface the completion itself instead of a contentless
    # "(no error captured)" placeholder; the provider's own words are on
    # disk, even if they match no known pattern above.
    return {
        "failure_class": "unknown",
        "failure_reason": f"provider={provider} returncode={returncode}: {_extract_detail(completion)}",
    }


def classify_failure_safe(
    *,
    status: str,
    error: Optional[str] = None,
    completion_text: Optional[str] = None,
    timed_out: bool = False,
    provider: str = "",
    sub_provider: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    returncode: Optional[int] = None,
    dispatch_id: str = "",
) -> Dict[str, Optional[str]]:
    """classify_failure(), guaranteed to never raise and never leave a
    non-success receipt with a completely empty failure_reason.

    Both receipt-emit call sites (envelope_govern._govern,
    provider_dispatch._emit_governance) previously wrapped classify_failure()
    in their own best-effort try/except and, on an exception, left
    failure_reason/failure_class at their None default — the exact
    "completely empty field" gap dispatch 20260816-p9p10-failure-reason-root
    measured on the ledger (100 receipts, all pre-OI-866; none since). Routing
    both call sites through this single safety net means a future
    classify_failure regression can no longer reintroduce that gap silently.
    """
    if status == "success":
        return {"failure_class": None, "failure_reason": None}
    try:
        return classify_failure(
            status=status,
            error=error,
            completion_text=completion_text,
            timed_out=timed_out,
            provider=provider,
            sub_provider=sub_provider,
            duration_seconds=duration_seconds,
            returncode=returncode,
        )
    except Exception as exc:  # noqa: BLE001 — this IS the safety net; must never raise
        return {
            "failure_class": "unknown",
            "failure_reason": f"failure classification raised {exc!r} (dispatch={dispatch_id})",
        }


def _build_reason(
    base: str,
    duration_seconds: Optional[float],
    provider: str,
    sub_provider: Optional[str],
) -> str:
    """Build a human-readable failure_reason string with timing context."""
    parts = [base]
    src = _error_source(provider, sub_provider)
    if src:
        parts.append(f"(source: {src})")
    if duration_seconds is not None:
        parts.append(f"[{duration_seconds:.1f}s]")
    return " ".join(parts)


def _error_source(provider: str, sub_provider: Optional[str]) -> str:
    """Return a compact endpoint label for the error source."""
    provider_norm = (provider or "").lower().strip()
    sub_norm = (sub_provider or "").lower().strip()

    if provider_norm in ("litellm", "litellm:deepseek", "litellm:zai", "litellm:moonshot"):
        return f"litellm-proxy/{sub_norm}" if sub_norm else "litellm-proxy"
    if provider_norm in ("deepseek-harness", "deepseek_harness"):
        return "deepseek-api"
    if provider_norm in ("glm-harness", "glm_harness"):
        return "openrouter/z-ai"
    if provider_norm == "codex":
        return "openai-api"
    if provider_norm == "kimi":
        return "kimi-cli"
    if provider_norm == "gemini":
        return "google-api"
    if provider_norm in ("claude", "anthropic"):
        return "anthropic-api"
    return provider_norm if provider_norm else "unknown"
