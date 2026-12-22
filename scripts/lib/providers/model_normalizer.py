"""model_normalizer.py — canonical model-name SSOT resolver.

One place that maps every incoming model variant to the canonical registry key
from ``wave7_models.yaml`` (the single source of truth for model identity).
Receipt writers and routing code call ``normalize_model_name()`` instead of
carrying their own spelling, so the same model can no longer land in the
ledger under three names.

Canonical name = the registry key (e.g. ``opus-5``, ``sonnet-5``,
``deepseek-v4-pro``, ``kimi-k3``). Variants are matched against registry keys,
their ``aliases``, ``litellm_name``, ``cli_model_arg``, and the
provider-prefix-stripped forms of the last two:

  deepseek/deepseek-v4-pro      -> deepseek-v4-pro
  moonshot/kimi-k2-0905-preview -> kimi-k2-0905-default
  kimi-code/k3                  -> kimi-k3
  kimi-for-coding               -> kimi-k2-7
  claude-opus-4-8               -> opus-4-8
  claude-opus-5                 -> opus-5
  claude-sonnet-5               -> sonnet-5
  claude-sonnet-5-5             -> sonnet-5-5
  claude-sonnet-5-6             -> sonnet-5-6
  claude-opus-5-6               -> opus-5-6
  claude-sonnet-4-6             -> sonnet-4-6
  claude-fable-5                -> fable-5

``comparable_model_name()`` goes one step further, to the model that answers
the name (``sonnet`` and ``claude-sonnet-5-6`` are one model), for the review
rule that a reviewer never runs the builder's model.

Unknown/unmapped strings pass through unchanged — the caller decides how to
treat them (receipt validation fails closed on them; routing rejects them
with model-not-in-current-registry).

``tier_for_model()`` is the deterministic reverse map of
``tier_routing.resolve_tier_route``: model -> cost tier. It is the
escalation signal that stamps ``tier_to`` on a receipt when the spec did not
carry one.
"""

from __future__ import annotations

import re
from typing import Dict, Optional

_LIB_DIR_RE = __file__  # pragma: no cover — kept for symmetry with sibling modules

_UNKNOWN_SENTINELS = frozenset({"", "unknown", "null", "none", "n/a", "na", "unset", "-"})

# Registry keys that carry a version suffix ("opus-4-8", "sonnet-5") are the
# canonical spelling over their unversioned alias ("opus", "sonnet"): the
# versioned key names exactly one model generation, the unversioned one names
# a moving default.
_VERSIONED_KEY_RE = re.compile(r"-\d")

# Provider prefix "claude-<family>" for a generation the registry does not
# carry verbatim (retired ids like claude-sonnet-4-6, or bare-family shorthand
# like claude-sonnet): the prefix is stripped so the result takes the same
# family-version form as claude-opus-4-8 -> opus-4-8. Explicit aliases and
# litellm_name-derived aliases still win (claude-sonnet-5 -> sonnet-5,
# claude-haiku-4-5 -> haiku); this regex is the final fallback, and it is
# deliberately restricted to the known families so the legacy 3.x naming
# (claude-3-5-sonnet) is never mangled.
_CLAUDE_FAMILY_RE = re.compile(r"^claude-(opus|sonnet|haiku|fable)(?:-|$)")

# Explicit aliases the registry cannot derive from litellm_name/cli_model_arg
# (common shorthand the operator uses, or dated-suffix variants):
#   - "fable" is the operator's shorthand for claude-fable-5 (only "fable-5"
#     exists as a key; a bare "fable" is not otherwise resolvable).
#   - "claude-haiku-4-5" is the undated alias of
#     anthropic/claude-haiku-4-5-20251001 (the dated full id is the only
#     litellm_name in the registry).
_EXPLICIT_ALIASES: Dict[str, str] = {
    "fable": "fable-5",
    "claude-haiku-4-5": "haiku",
    "claude-fable-5": "fable-5",
}

_registry_cache: Optional[Dict] = None
_alias_cache: Optional[Dict[str, str]] = None
_keys_cache: Optional[Dict[str, str]] = None


def _load_registry() -> Dict:
    """Lazy-load the wave7 registry (provider_registry.load)."""
    global _registry_cache  # noqa: PLW0603
    if _registry_cache is None:
        from providers import provider_registry  # noqa: PLC0415
        _registry_cache = provider_registry.load()
    return _registry_cache


def _norm(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def _best_canonical_key(alias: str, candidates: list) -> str:
    """Pick the canonical key for an alias from a list of candidate keys.

    Deterministic preference:
      1. the alias itself when it is already a key,
      2. a versioned key over an unversioned one (``opus-4-8`` beats ``opus``),
      3. lexicographically smallest (stable tiebreak).
    """
    if alias in candidates:
        return alias
    versioned = [c for c in candidates if _VERSIONED_KEY_RE.search(c)]
    pool = versioned if versioned else candidates
    return min(pool)


def _build_alias_map() -> Dict[str, str]:
    """Build alias -> canonical registry key from the loaded registry.

    For every provider/model entry, these aliases resolve to the model key:
      - the registry key itself,
      - the full ``litellm_name`` and ``cli_model_arg`` values,
      - the part of ``litellm_name`` or ``cli_model_arg`` after the last ``/``
        (so ``deepseek/deepseek-v4-pro`` and
        ``anthropic/claude-opus-4-8`` resolve without knowing the provider
        prefix, and the kimi CLI's ``kimi-code/kimi-for-coding`` resolves to
        ``kimi-k2-7`` from its bare ``kimi-for-coding`` spelling),
      - every name in the entry's ``aliases`` (ADR-043: ``haiku-4-5`` is
        ``haiku``).
    """
    alias_sets: Dict[str, list] = {}
    for cfg in _load_registry().values():
        for key, entry in (getattr(cfg, "models", None) or {}).items():
            key_norm = _norm(key)
            if not key_norm:
                continue
            aliases = {key_norm} | {_norm(alias) for alias in (getattr(entry, "aliases", None) or [])}
            aliases.discard("")
            litellm = _norm(getattr(entry, "litellm_name", "") or "")
            if litellm:
                aliases.add(litellm)
                if "/" in litellm:
                    aliases.add(litellm.rsplit("/", 1)[-1])
            cli_arg = _norm(getattr(entry, "cli_model_arg", "") or "")
            if cli_arg:
                aliases.add(cli_arg)
                if "/" in cli_arg:
                    aliases.add(cli_arg.rsplit("/", 1)[-1])
            for alias in aliases:
                alias_sets.setdefault(alias, []).append(key_norm)

    result: Dict[str, str] = {}
    for alias, candidates in alias_sets.items():
        result[alias] = _best_canonical_key(alias, candidates)
    result.update(_EXPLICIT_ALIASES)
    return result


def _alias_map() -> Dict[str, str]:
    global _alias_cache  # noqa: PLW0603
    if _alias_cache is None:
        _alias_cache = _build_alias_map()
    return _alias_cache


def _key_map() -> Dict[str, str]:
    """Registry key -> key lookup (case-insensitive)."""
    global _keys_cache  # noqa: PLW0603
    if _keys_cache is None:
        keys: Dict[str, str] = {}
        for cfg in _load_registry().values():
            for key in (getattr(cfg, "models", None) or {}).keys():
                keys.setdefault(_norm(key), key)
        _keys_cache = keys
    return _keys_cache


def canonical_model_names() -> set:
    """The set of canonical registry keys (case-insensitive)."""
    return set(_key_map().values()) | set(_alias_map().values())


def normalize_model_name(model: Optional[str]) -> str:
    """Map a model variant to its canonical registry key.

    Returns the input unchanged (trimmed) when it cannot be resolved — an
    unknown model string is the caller's problem to reject, never silently
    rewritten here.
    """
    if not model:
        return ""
    raw = str(model).strip()
    norm = _norm(raw)
    if not norm or norm in _UNKNOWN_SENTINELS:
        return raw

    keys = _key_map()
    if norm in keys:
        return keys[norm]

    aliases = _alias_map()
    if norm in aliases:
        return aliases[norm]

    # Provider-prefixed form the registry does not carry verbatim: retry on the
    # part after the last "/" (mirrors constraint_enforcer._model_aliases).
    if "/" in norm:
        stripped = norm.rsplit("/", 1)[-1]
        if stripped in keys:
            return keys[stripped]
        if stripped in aliases:
            return aliases[stripped]

    # Provider-prefixed "claude-<family>..." the registry does not carry
    # verbatim (retired generation ids): strip the prefix so claude-sonnet-4-6
    # and claude-opus-4-8 normalize to the same family-version form (only the
    # opus id had a registry entry to strip its prefix — sonnet-4-6 passed
    # through intact, which is the inconsistency this fixes). Re-resolve the
    # stripped form (claude-fable -> fable -> fable-5); fall back to it
    # verbatim when it is not itself a registry key (sonnet-4-6 is a retired
    # id, not a key).
    if _CLAUDE_FAMILY_RE.match(norm):
        stripped = norm[len("claude-"):]
        if stripped:
            resolved = normalize_model_name(stripped)
            return resolved or stripped

    return raw


def _own_serving_name(entry) -> str:
    """The id the vendor is called with for *entry*, without a litellm routing prefix; "" when it names none."""
    litellm = _norm(getattr(entry, "litellm_name", "") or "")
    if litellm:
        return litellm.rsplit("/", 1)[-1]
    return _norm(getattr(entry, "cli_model_arg", "") or "")


def _serving_names() -> Dict[str, set]:
    """Registry key -> the ids of the models its entries are answered by.

    Read from the cached registry on every call and not cached itself, so a
    test that resets the registry cache cannot leave a stale copy of this behind.
    """
    entries: Dict[str, list] = {}
    for cfg in _load_registry().values():
        for key, entry in (getattr(cfg, "models", None) or {}).items():
            entries.setdefault(_norm(key), []).append(entry)
    served: Dict[str, set] = {}
    for key, key_entries in entries.items():
        names: set = set()
        for entry in key_entries:
            successor = _norm(getattr(entry, "served_by", None) or "")
            sources = entries.get(successor, []) if successor else [entry]
            names.update(name for name in map(_own_serving_name, sources) if name)
        served[key] = names
    return served


def comparable_model_name(model: Optional[str]) -> str:
    """The registry key of the model that answers requests for *model*; "" when the registry cannot say.

    Two names are the same model exactly when this is the same non-empty value
    for both. The name resolves to its registry key (:func:`normalize_model_name`),
    the key to the model its entries are answered by: the entry's ``served_by``
    when the vendor answers it with another model (the phased-out
    ``deepseek-v4-flash`` is ``deepseek-flash``), else the id it is called with
    (``litellm_name`` without its routing prefix, else ``cli_model_arg``). Keys
    answered by the same model are one model: ``sonnet`` and
    ``claude-sonnet-5-6`` are both ``sonnet-5-6``, ``opus`` is ``opus-4-8``.

    Empty, never guessed, for a name that is no registry key or alias, for a key
    whose entries name nothing that answers it (``kimi-default``), and for a key
    whose entries name two different models. Use it to ask "is this the same
    model?"; ledger writers keep :func:`normalize_model_name` and the name that
    was called.
    """
    if is_unknown_model(model):
        return ""
    served = _serving_names()
    names = served.get(_norm(normalize_model_name(model)), set())
    if len(names) != 1:
        return ""
    same_model = [key for key, key_names in served.items() if key_names == names]
    return _best_canonical_key(next(iter(names)), same_model)


def is_unknown_model(model: Optional[str]) -> bool:
    """True when the model is absent or an explicit unknown sentinel.

    Receipt validation uses this to fail closed on a worker receipt that does
    not name a real model (``model: unknown`` is the current silent gap).
    """
    if not model:
        return True
    return _norm(str(model)) in _UNKNOWN_SENTINELS


def is_unknown_provider(provider: Optional[str]) -> bool:
    """True when the provider is absent or an explicit unknown sentinel.

    The provider analogue of :func:`is_unknown_model`, sharing the same
    sentinel set. Receipt enrichment uses it to refuse to STAMP the literal
    ``"unknown"`` as a provider name: a corrective receipt whose dispatch
    provider cannot be determined must leave the field absent (exactly how an
    undeterminable model is handled), not claim a fake provider that
    downstream attribution would read as real.
    """
    if not provider:
        return True
    return _norm(str(provider)) in _UNKNOWN_SENTINELS


def tier_for_model(model: Optional[str]) -> Optional[str]:
    """Reverse-map a model to its cost tier (deterministic).

    Mirrors ``tier_routing.resolve_tier_route``: tier-high <- fable/opus,
    tier-mid <- sonnet, tier-low <- deepseek/kimi, tier-zero <- local gemma.
    Returns None for an unresolvable model string.
    """
    norm = _norm(model)
    if not norm or norm in _UNKNOWN_SENTINELS:
        return None
    if any(token in norm for token in ("fable", "opus")):
        return "tier-high"
    if "sonnet" in norm:
        return "tier-mid"
    if any(token in norm for token in ("deepseek", "kimi")):
        return "tier-low"
    if any(token in norm for token in ("gemma", "ollama")):
        return "tier-zero"
    return None


__all__ = [
    "canonical_model_names",
    "comparable_model_name",
    "is_unknown_model",
    "normalize_model_name",
    "tier_for_model",
]
