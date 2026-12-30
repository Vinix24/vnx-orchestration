"""identity_block.py: the identity fields of an audit line (ADR-119 decisions 1, 2, 3 and 7).

Pure: no file access of its own, no environment, clock, log or database. The one outside
thing it reads is the model registry, through ``providers.model_normalizer``. The exception is
``current_account_slot``, which reads the config folder of this process. No function
raises on any input value, and none guesses: a value that is not known gets the one fixed
spelling of its field.

``writer_sha`` is not part of the block: the append layer stamps it (decision 6).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Mapping

from dispatch_identity import normalize_role
from dispatch_spec import _ID_RE  # the door's own id pattern; the module is stdlib-only at import
from permission_account_dirs import account_dirs
from providers import model_normalizer

UNKNOWN = "unknown"
NO_PARENT = "none"
NO_TRACK_PREFIX = "no-track:"
NONE_GIVEN = "none-given"  # the spec names no track
NOT_RECORDED = "not-recorded"  # no start line, one from before the block, or a malformed track
NO_DISPATCH = "no-dispatch"  # the line has no dispatch id
LOOKUP_FAILED = "lookup-failed"  # the ledger could not be read; also the ``start_line`` that says so
NO_TRACK_REASONS = frozenset({NONE_GIVEN, NOT_RECORDED, NO_DISPATCH, LOOKUP_FAILED})

# Default of ``provider`` and ``model`` in later_block. Not None: a report that names no model
# passes None, and that must read ``unknown``, never the model the start line planned.
_FROM_START_LINE = object()


def _text(value: Any) -> str:
    """The trimmed text; "" for anything that is not a text. A str subclass (an enum) becomes a plain str."""
    return str.strip(value) if isinstance(value, str) else ""


def _known(value: Any) -> str:
    """The trimmed text, or "" when it is blank, no text, or a spelling of "not known"."""
    text = _text(value)
    return "" if model_normalizer.is_unknown_model(text) else text


def _is_id(text: str) -> bool:
    return bool(_ID_RE.fullmatch(text)) and bool(_known(text))


def _absent(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not _text(value))


def _track(value: Any, absent: str) -> str:
    """A track id or a ``no-track:`` value as it is; *absent* when there is none; malformed is not-recorded."""
    if _absent(value):
        return NO_TRACK_PREFIX + absent
    text = _text(value)
    if _is_id(text) or text in {NO_TRACK_PREFIX + reason for reason in NO_TRACK_REASONS}:
        return text
    return NO_TRACK_PREFIX + NOT_RECORDED


def horizon_track(line: Any) -> str:
    """The horizon track id a ledger line names in ``track_id``, or "" when it names none.

    The field ``track`` of an old line is a lane letter made from its terminal, so it is never read.
    """
    text = _text(line.get("track_id")) if isinstance(line, Mapping) else ""
    return text if _is_id(text) else ""


def _parent(value: Any, absent: str) -> str:
    """A dispatch id or ``none`` as it is; *absent* when there is none; malformed is ``unknown``, never ``none``."""
    if _absent(value):
        return absent
    text = _text(value)
    if text.lower() == NO_PARENT:
        return NO_PARENT
    return text if _is_id(text) else UNKNOWN


def _role(value: Any) -> str:
    text = _known(value)
    return text if normalize_role(text.lower()) else UNKNOWN


def model_fields(model: Any, model_raw: Any = None) -> Dict[str, Any]:
    """``model``, ``model_raw`` and, for a name that is no registry key, ``model_unresolved: True``.

    *model_raw* is the raw name the line already has, when it has one. An absent model is
    ``unknown`` twice and carries no flag: the flag says "a name we do not know", not "no name".
    """
    name = _known(model)
    if not name:
        return {"model": UNKNOWN, "model_raw": UNKNOWN}
    raw = str.__str__(model_raw if _known(model_raw) else model)
    try:
        resolved = model_normalizer.normalize_model_name(name) or name
        # The keys themselves: canonical_model_names() also holds the targets of aliases.
        registry_name = model_normalizer._key_map().get(resolved.lower())
    except Exception:  # an unreadable registry fails in many ways; the flag below keeps it visible
        resolved, registry_name = name, None
    if registry_name:
        return {"model": registry_name, "model_raw": raw}
    return {"model": resolved, "model_raw": raw, "model_unresolved": True}


def current_account_slot():
    """The slot of this process's config folder, ``unknown`` when the mapping has none or cannot be read. Never raises."""
    try:
        mine = Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser().resolve()
        return next((slot for slot, folder in account_dirs().items() if folder == mine), "unknown")
    except Exception:  # vnx-silent-except: an unreadable mapping names no account, and the caller sees "unknown"
        return "unknown"


def routing_fields(source: Any) -> Dict[str, str]:
    """``task_class``, ``tier_from`` and ``tier_to`` of a mapping; one without a value is left out."""
    get = source.get if isinstance(source, Mapping) else lambda _name: None
    return {name: _known(get(name)) for name in ("task_class", "tier_from", "tier_to") if _known(get(name))}


def _block(project_id: Any, dispatch_id: Any, rest: Dict[str, Any]) -> Dict[str, Any]:
    # An absent dispatch id is omitted, never ``unknown``: it is part of the outcome id.
    own = {"dispatch_id": _known(dispatch_id)} if _known(dispatch_id) else {}
    return {"project_id": _known(project_id) or UNKNOWN, **own, **rest}


def door_block(*, project_id: Any, dispatch_id: Any, track_id: Any, parent_dispatch: Any,
               role: Any, provider: Any, model: Any, model_raw: Any = None) -> Dict[str, Any]:
    """The block of a start line, from what the door has. An absent track or parent is one the spec does not name."""
    return _block(project_id, dispatch_id, {
        "track_id": _track(track_id, NONE_GIVEN),
        "parent_dispatch": _parent(parent_dispatch, NO_PARENT),
        "role": _role(role),
        "provider": _known(provider) or UNKNOWN,
        **model_fields(model, model_raw),
    })


def _is_start_line_of(start_line: Any, project_id: Any, dispatch_id: Any) -> bool:
    """True when *start_line* names exactly this project and this dispatch; one that names neither is not a match."""
    if not isinstance(start_line, dict) or not _known(dispatch_id):
        return False
    same_dispatch = _known(start_line.get("dispatch_id")) == _known(dispatch_id)
    return same_dispatch and _text(start_line.get("project_id")) == (_known(project_id) or UNKNOWN)


def later_block(*, project_id: Any, dispatch_id: Any, start_line: Any,
                provider: Any = _FROM_START_LINE, model: Any = _FROM_START_LINE,
                model_raw: Any = None) -> Dict[str, Any]:
    """The block of a later line, from the start line of its own dispatch.

    *start_line* is one of three: the start line (a dict), ``None`` when there is none, or
    ``LOOKUP_FAILED`` when the ledger could not be read. A start line of another project or
    dispatch counts as none. *project_id* and *dispatch_id* are always the writer's own.

    Pass *provider* and *model* where they come from elsewhere (the report, the reviewer). A
    passed ``None`` is ``unknown``; only an argument left out is read from the start line.
    *model_raw* belongs to a passed *model* and is ignored without one.
    """
    start = start_line if _is_start_line_of(start_line, project_id, dispatch_id) else {}
    reason = LOOKUP_FAILED if _text(start_line) == LOOKUP_FAILED else NOT_RECORDED
    if not _known(dispatch_id):
        reason = NO_DISPATCH
    if model is _FROM_START_LINE:
        model, model_raw = start.get("model"), start.get("model_raw")
    return _block(project_id, dispatch_id, {
        "track_id": _track(start.get("track_id"), reason),
        "parent_dispatch": _parent(start.get("parent_dispatch"), UNKNOWN),
        "role": _role(start.get("role")),
        "provider": _known(start.get("provider") if provider is _FROM_START_LINE else provider) or UNKNOWN,
        **model_fields(model, model_raw),
    })
