"""The canonical form of an action, its hash and the comparison of a read-back (ADR-118 decision 3).

Pure functions: no file, no clock, no setting. The one that shows a text, the one that places it
and the one that reads it back must agree on every byte. The contract for another program is
``tests/data/action_content_vectors.json``. A refusal names a code and a field, never a value."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from functools import partial
from typing import Any, Callable, Dict, List, Mapping, NoReturn, Optional, Tuple

CONTENT_INVALID, ATTACHMENTS_NOT_ALLOWED = "content_invalid", "attachments_not_allowed"
_BAD = object()  # what a rule gives for a value that it refuses; equal to nothing else
_SURROGATE = re.compile("[\ud800-\udfff]")
_ANY, _FILLED, _NOTE = r"(?s:.*)", r"(?s:.+)", r"(?s:.{1,200})"
_ONE_LINE = r"[^\n\v\f\r\x85\u2028\u2029]*"
_ADDRESS = r"[^@<>\s\x00-\x1f\x7f-\x9f]+@[^@<>\s\x00-\x1f\x7f-\x9f]+"


class ActionRefused(Exception):
    """``code`` of ADR-118 decision 12 and the ``field`` it is about, or None for the whole content."""

    def __init__(self, code: str, field: Optional[str] = None) -> None:
        super().__init__(code, field)
        self.code, self.field = code, field

    def __str__(self) -> str:
        return self.code if self.field is None else f"{self.code}: {self.field}"


def _invalid(*_ignored: object) -> NoReturn:
    raise ActionRefused(CONTENT_INVALID)


# ``str.__str__``, ``list.copy`` and ``dict.items`` read what a subclass holds, not what it says it holds.
def _text(value: Any, form: str = _ANY) -> Any:
    if not isinstance(value, str) or _SURROGATE.search(value):
        return _BAD
    text = unicodedata.normalize("NFC", str.__str__(value))
    return text if re.fullmatch(form, text) else _BAD


def _text_or_null(value: Any) -> Any:
    return None if value is None else _text(value)


def _body(value: Any) -> Any:
    text = _text(value)
    return _BAD if text is _BAD else text.replace("\r\n", "\n").replace("\r", "\n").strip(" \t\n")


def _addresses(value: Any, least: int = 0) -> Any:
    found = [_text(item, _ADDRESS) for item in list.copy(value)] if isinstance(value, list) else [_BAD]
    if _BAD in found or len(found) < least:
        return _BAD
    # On bytes, lower() changes A-Z only, and the order is that of the UTF-8 bytes.
    return [raw.decode("utf-8") for raw in sorted({address.encode("utf-8").lower() for address in found})]


def _attachments(value: Any) -> Any:
    return list.copy(value) if isinstance(value, list) else _BAD


# The fields of each kind; their order here is the order of ``differs_in``.
_KINDS: Dict[str, Dict[str, Callable[[Any], Any]]] = {
    "mail/1": {
        "content_schema": _text, "account": _text, "to": partial(_addresses, least=1), "cc": _addresses,
        "bcc": _addresses, "subject": partial(_text, form=_ONE_LINE), "thread_id": _text_or_null,
        "last_message_id": _text_or_null, "text": _body, "attachments": _attachments,
        "signature_version": partial(_text, form=_FILLED),
    },
    "noop/1": {"content_schema": _text, "note": partial(_text, form=_NOTE)},
}


def _fields(content: Any) -> Optional[Dict[str, Any]]:
    """The fields as a plain dict; None for no object, a name that is no text, or a double name."""
    if not isinstance(content, dict):
        return None
    fields = {str.__str__(name): value for name, value in dict.items(content) if isinstance(name, str)}
    return fields if len(fields) == dict.__len__(content) else None


def _normalised(content: Any) -> Dict[str, Any]:
    fields = _fields(content)
    if fields is None:
        _invalid()
    rules = _KINDS.get(_text(fields.get("content_schema")))
    if rules is None:
        raise ActionRefused(CONTENT_INVALID, "content_schema")
    if fields.keys() - rules.keys():
        _invalid()  # the name of an extra field comes from the caller, so it is not repeated
    out = {name: rule(fields.get(name, _BAD)) for name, rule in rules.items()}
    for name, value in out.items():
        if value is _BAD:
            raise ActionRefused(CONTENT_INVALID, name)
    if (out.get("thread_id") is None) != (out.get("last_message_id") is None):  # half a thread
        raise ActionRefused(CONTENT_INVALID, "last_message_id")
    if out.get("attachments"):  # last: content_invalid goes first (decision 6)
        raise ActionRefused(ATTACHMENTS_NOT_ALLOWED, "attachments")
    return out


def canonical(content: object) -> bytes:
    """The one form of ``content``: checked, normalised, as JSON bytes."""
    ordered = dict(sorted(_normalised(content).items()))
    return json.dumps(ordered, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def sha256(content: object) -> str:
    return hashlib.sha256(canonical(content)).hexdigest()


def differs_in(approved: Mapping[str, Any], read_back: Mapping[str, Any]) -> Tuple[str, ...]:
    """Names of the fields that differ; ``()`` only when both have the same canonical bytes.

    ``approved`` must be valid. Anything wrong with ``read_back`` is a difference: a missing or
    malformed field in that field, a field that the kind does not have in ``content_schema``."""
    wanted = _normalised(approved)
    rules = _KINDS[wanted["content_schema"]]
    seen = _fields(read_back) or {}  # no readable object: every field is missing, so every field differs
    differs = {name for name, rule in rules.items() if rule(seen.get(name, _BAD)) != wanted[name]}
    if seen.keys() - rules.keys():
        differs.add("content_schema")
    return tuple(name for name in rules if name in differs)


def _object(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out = dict(pairs)
    return out if len(out) == len(pairs) else _invalid()


def parse(data: bytes) -> Dict[str, Any]:
    """JSON from outside as a dict. No field of any kind holds a number, so every number is refused."""
    value = None
    if isinstance(data, bytes):
        try:
            value = json.loads(data.decode("utf-8"), object_pairs_hook=_object, parse_int=_invalid,
                               parse_float=_invalid, parse_constant=_invalid)
            json.dumps(value, ensure_ascii=False).encode("utf-8")  # fails on a lone surrogate at any level
        except (ValueError, RecursionError):
            value = None  # refused below, outside the except: the error of the parser holds the input
    return value if isinstance(value, dict) else _invalid()
