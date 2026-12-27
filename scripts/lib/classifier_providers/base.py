"""Abstract receipt-classifier provider and registry.

Concrete providers subclass `ClassifierProvider` and implement `classify`.
Selection happens through `get_provider(name)`, driven by
`VNX_RECEIPT_CLASSIFIER_PROVIDER` (defaults to "haiku").
"""

from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import provider_reachability
from provider_reachability import Reachability


@dataclass
class ClassifierResult:
    """Uniform result returned by every classifier provider.

    ``cost_usd`` is the ledger's amount since K4b-1, and ``None`` when the ledger
    refused it or could not write it (``extra["cost_error"]`` names the reason):
    an unknown cost is never a made-up number and never a silent 0 in a sum.
    """

    raw_response: str
    parsed_json: Optional[Dict[str, Any]]
    cost_usd: Optional[float]
    latency_ms: int
    provider: str
    error: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "raw_response": self.raw_response,
            "parsed_json": self.parsed_json,
            "cost_usd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "provider": self.provider,
            "error": self.error,
            "extra": self.extra,
        }


class ClassifierProvider(ABC):
    """Abstract receipt classifier provider."""

    name: str = "base"
    # Key of the shared reachability record. Providers that ride the same
    # account or quota as another lane share its key (the codex classifier and
    # codex_gate are one quota), so one refusal is seen by every consumer.
    reachability_key: str = ""
    # The cost-ledger lane this provider's calls are booked on (K4b-1). Empty:
    # this provider books no ledger line yet, and keeps its own estimate.
    ledger_provider: str = ""
    # The project get_provider decided the provider switch for (None: the process project).
    # A switchable provider's classify() decides again for the same project before its launch
    # (layer 1), so an item of a project that may call the provider is never refused there.
    switch_project_id: Optional[str] = None

    def finish_run(
        self, *, session_id: str, model: str, started: datetime, monotonic_start: float,
        spawn_refused: Optional[str] = None, raw_response: str = "",
        parsed_json: Optional[Dict[str, Any]] = None, error: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> ClassifierResult:
        """Build this call's result and book its one ledger line on ``ledger_provider``.

        The amount is the written record's (a subscription lane books 0 at the
        margin; its list price stays in ``api_equivalent_usd``), with the record's
        ``cost_source``/``cost_run_id``. When the ledger refuses or cannot write the
        line it is ``None`` and ``extra["cost_error"]`` names the reason. A provider
        without a ``ledger_provider`` books nothing; ``spawn_refused`` names a child
        that never started, and a run without a transcript is booked ``unknown``.
        """
        fields = dict(extra or {})
        cost_usd: Optional[float] = None
        if self.ledger_provider:
            import harness_run_cost  # noqa: PLC0415 — keep the classifier import light

            record, reason = harness_run_cost.record_classifier_run(
                provider=self.ledger_provider, model=model, session_id=session_id, started=started,
                ended=datetime.now(timezone.utc), project_id=self.switch_project_id,
                spawn_refused=spawn_refused,
            )
            if record is None:
                fields["cost_error"] = reason
            else:
                cost_usd = record["cost_usd"]
                fields.update(cost_source=record["cost_source"], cost_run_id=record["run_id"])
        return ClassifierResult(
            raw_response=raw_response, parsed_json=parsed_json, cost_usd=cost_usd,
            latency_ms=int((time.monotonic() - monotonic_start) * 1000),
            provider=self.name, error=error, extra=fields,
        )

    @abstractmethod
    def classify(self, prompt: str, _max_tokens: int = 1500) -> ClassifierResult:
        """Run the classifier on `prompt`. Must return a ClassifierResult.

        Implementations must:
        - never raise on subprocess errors; return ClassifierResult(error=...)
        - never import Anthropic / OpenAI SDKs
        - cap execution with a timeout

        A switchable provider raises ``provider_switch.ProviderDisabledError`` before its
        launch when the operator switched its family off for ``switch_project_id``.
        """

    def is_present(self) -> bool:
        """Cheap precondition: the CLI is on PATH / the key is set. Not availability."""
        raise NotImplementedError(
            f"{type(self).__name__} must implement is_present() to use the measured reachability record"
        )

    def reachability(self) -> Reachability:
        """Presence, then the outcome recorded for this provider's lane."""
        return provider_reachability.assess(
            self.reachability_key or self.name, present=self.is_present(),
        )

    def is_available(self) -> bool:
        """True when present AND not recorded unreachable (quota spent, credential
        refused). A CLI on PATH with no quota left is not available (OI-1454)."""
        return self.reachability().is_usable


def describe_unavailable(provider: Any) -> str:
    """Why ``provider`` is not available, in one line, for a log or a message.

    Says what the reachability record knows (unreachable because the quota is
    spent, seen where and until when). A provider that does not carry the
    record (a fake, a third-party class) gets a plain "not available" rather
    than an error: this only explains a decision already made.
    """
    reachability = getattr(provider, "reachability", None)
    if reachability is None:
        return "not available"
    try:
        return reachability().describe()
    except NotImplementedError:
        return "not available"


_JSON_BLOCK_RE = re.compile(r"\{(?:[^{}]|(?:\{[^{}]*\}))*\}", re.DOTALL)


def _loads_lenient(text: str) -> Optional[Dict[str, Any]]:
    """json.loads returning a dict, with light repair for the JSON slip small models
    make most: a trailing comma before ``}`` or ``]``. Conservative on purpose — it
    never turns broken data into a plausible-but-wrong object, it only forgives a
    stray comma. Returns None if no dict is recoverable."""
    for candidate in (text, re.sub(r",(\s*[}\]])", r"\1", text)):
        try:
            obj = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_json_block(text: str) -> Optional[Dict[str, Any]]:
    """Best-effort JSON extraction from arbitrary CLI text output.

    Tries: full string parse → fenced ```json``` block → first balanced {...}, each
    with a lenient trailing-comma repair. Crucially, when the OUTER object fails to
    parse the scan does NOT silently fall through to an inner sub-object (that
    returned e.g. a single ``{"ref","why"}`` item instead of the whole ranking) —
    it stops, so a broken outer object reads as a miss, not as wrong data.
    Returns None if no parseable object is found.
    """
    if not text:
        return None
    stripped = text.strip()
    obj = _loads_lenient(stripped)
    if obj is not None:
        return obj

    # ```json ... ``` fenced block
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL)
    if fence_match:
        obj = _loads_lenient(fence_match.group(1))
        if obj is not None:
            return obj

    # Balanced TOP-LEVEL objects only. On a malformed outer object we advance PAST
    # it (not into it), so the scan never returns an inner sub-object — e.g. a single
    # {"ref","why"} item in place of the whole ranking when the outer JSON is broken.
    i = stripped.find("{")
    while i != -1:
        depth = 0
        in_str = False
        esc = False
        end = -1
        for idx in range(i, len(stripped)):
            ch = stripped[idx]
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx
                    break
        if end == -1:
            break  # no balanced close — nothing more to try
        obj = _loads_lenient(stripped[i:end + 1])
        if obj is not None:
            return obj
        i = stripped.find("{", end + 1)  # skip PAST this object, never into it

    return None


def _require_switch(key: str, project_id: Optional[str]) -> None:
    import provider_switch
    provider_switch.require(key, consumer="classifier_providers.get_provider", project_id=project_id)


def _for_project(provider: ClassifierProvider, project_id: Optional[str]) -> ClassifierProvider:
    """Carry the project get_provider decided for into the provider's own launch check."""
    provider.switch_project_id = project_id
    return provider


def prompt_refusal(provider: Any, prompt: str, *, project_id: Optional[str], paths: Any = ()) -> Optional[str]:
    """Why the classifier ``provider`` may not get ``prompt`` (ADR-117), or None. Asked right before ``classify``."""
    from content_class import start_refusal  # noqa: PLC0415

    receiver = getattr(provider, "name", "")
    if receiver == "haiku":  # the claude CLI, which follows ANTHROPIC_BASE_URL
        from dispatch_envelope import _prompt_receiver  # noqa: PLC0415
        receiver = _prompt_receiver("claude-subprocess", getattr(provider, "model", ""))
    elif receiver == "ollama":  # only a host on this machine is a model on this machine
        from urllib.parse import urlsplit  # noqa: PLC0415
        from .ollama_provider import _api_host  # noqa: PLC0415
        if urlsplit(_api_host()).hostname not in ("localhost", "127.0.0.1", "::1"):
            receiver = "unknown-host"
    return start_refusal(receiver, prompt, project_id=project_id, paths=paths)


def get_provider(name: Optional[str] = None, *, project_id: Optional[str] = None) -> ClassifierProvider:
    """Return a configured provider instance for `name`.

    Lazy imports keep optional dependencies out of the import path until used.
    Unknown names raise ValueError so misconfigurations surface loudly. A provider whose
    family the operator switched off (``vnx providers``) raises
    ``provider_switch.ProviderDisabledError`` for ``project_id`` (the project of the item the
    caller classifies; None falls back to the process project). The instance carries that
    project as ``switch_project_id``, so its classify() decides for the same one.
    """
    key = (name or "haiku").strip().lower()
    if key == "haiku":
        _require_switch(key, project_id)
        from .haiku_provider import HaikuProvider
        return HaikuProvider()
    if key == "ollama":
        _require_switch(key, project_id)
        from .ollama_provider import OllamaProvider
        return _for_project(OllamaProvider(), project_id)
    if key == "gemini":
        _require_switch(key, project_id)
        from .gemini_provider import GeminiProvider
        return _for_project(GeminiProvider(), project_id)
    if key == "codex":
        _require_switch(key, project_id)
        from .codex_provider import CodexProvider
        return CodexProvider()
    if key == "deepseek":
        _require_switch(key, project_id)
        from .deepseek_provider import DeepSeekProvider
        return _for_project(DeepSeekProvider(), project_id)
    raise ValueError(f"unknown classifier provider: {key}")
