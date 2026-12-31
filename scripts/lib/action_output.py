"""May this content pass the approval box, and what a text looks like that leaves it (ADR-118 decision 4).

``work_refusal`` has no objection for ``claude`` or without a boundary file, and ``most_restrictive`` drops a class
that it does not know. So the file and each signal are checked here first. A refusal names a code and a field."""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path
from typing import List, Optional, Tuple

import action_content
import content_class
import secret_patterns
from action_classes import DATA_CLASSES, ActionRefused, Row
from operator_queue import REFUSED_PATTERNS

LEFT_OUT = "text left out: it could not be checked for secrets"
_REFUSED = "content_class_refused"
_STATED = (content_class.CLIENT, content_class.OWN, content_class.FABRIC, content_class.PERSONAL, content_class.UNKNOWN)


class SecretRefused(ActionRefused):
    """``content_holds_secret`` with the name of the ``pattern``, never the value."""

    def __init__(self, field: str, pattern: str) -> None:
        super().__init__("content_holds_secret", field)
        self.pattern = pattern


def masked(value: object) -> str:
    """The one way out for a text: masked, or the fixed sentence. Never raises. One value at a time, no joined line."""
    text = None
    try:
        if isinstance(value, str):
            text = secret_patterns.mask(str.__str__(value))  # what a subclass holds, not what it says
    except Exception:  # vnx-silent-except: the fixed sentence takes the place of the text
        text = None
    return text if isinstance(text, str) else LEFT_OUT


def _need(holds: bool, code: str, field: str) -> None:
    if holds is not True:
        raise ActionRefused(code, field)


def _plain(value: object) -> Optional[str]:
    return str.__str__(value) if isinstance(value, str) else None


def _texts(content: dict) -> List[Tuple[str, str]]:
    """(field, text) of each string and list entry, as given and in canonical form: the hash is over the second,
    the executor places the first, and a pattern or a name can stand in only one of them."""
    clean = json.loads(action_content.canonical(content))  # valid from here: only known fields, with texts in them
    given = {str.__str__(name): value for name, value in dict.items(content)}
    found = [(name, _plain(item)) for form in (given, clean) for name, value in form.items()
             for item in (list.copy(value) if isinstance(value, list) else [value])]
    return [pair for pair in dict.fromkeys(found) if pair[1] is not None]  # null has no text


def _client_rule(stated: str, producer: str, project_id: str, boundary: content_class.Boundary) -> bool:
    """``work_refusal`` judges the signals and never sees the stated class, so ``client`` has this rule beside it."""
    return stated != content_class.CLIENT or producer in content_class.PERSONAL_PROVIDERS or producer.strip().lower() \
        in content_class.allowed_exception_providers(project_id, boundary)


def _checked(row: Row, data_class: object, project_id: object, project_root: object, provider: object, content: object,
             boundary: content_class.Boundary) -> str:
    _need(not isinstance(content, dict) or dict.get(content, "content_schema") == row.content_schema,
          action_content.CONTENT_INVALID, "content_schema")  # what is no object is refused on the next line
    texts = _texts(content)
    stated, producer, project_id = _plain(data_class), _plain(provider), _plain(project_id)
    _need(stated in _STATED, "input_invalid", "data_class")
    _need(producer is not None and producer.strip() != "", "input_invalid", "provider")
    _need(boundary.configured is True and boundary.file_state == "good", _REFUSED, "boundary_file")
    _need(stated in row.data_classes, _REFUSED, "data_class")
    # Another type would count as an id that is only not registered; a relative root is another folder per caller.
    _need(project_id is not None, _REFUSED, "project_id")
    _need(isinstance(project_root, Path) and project_root.is_absolute(), _REFUSED, "project_root")
    signals = content_class.work_signals([text for _, text in texts], project_id=project_id, project_root=project_root,
                                         boundary=boundary)
    for signal in signals:
        _need(signal.cls in row.data_classes, _REFUSED, signal.source)  # a fixed word: where the signal came from
    _need(_client_rule(stated, producer, project_id, boundary), _REFUSED, "provider")
    for text in dict.fromkeys(text for _, text in texts):
        _need(content_class.work_refusal(producer, text=text, project_id=project_id, project_root=project_root,
                                         boundary=boundary) is None, _REFUSED, "provider")
    for name, text in texts:
        for pattern in secret_patterns.find(text):
            if pattern in REFUSED_PATTERNS:
                raise SecretRefused(name, pattern)
    return content_class.most_restrictive([stated, *(signal.cls for signal in signals)])


def check_content(row: Row, *, data_class: object, project_id: object, project_root: object, provider: object,
                  content: object, boundary: content_class.Boundary) -> str:
    """The class to record: the strictest of the stated one and the signals, each accepted by ``row`` on its own.
    Else ``ActionRefused``; a check that fails refuses too. The caller loads ``boundary``."""
    try:
        return _checked(row, data_class, project_id, project_root, provider, content, boundary)
    except ActionRefused as error:
        refusal = error
    except Exception:
        refusal = ActionRefused(_REFUSED)
    raise refusal  # outside the except: the error of a check can hold a path or the content


def may_have(provider: object, *, text: object, data_class: object, project_id: object, project_root: object,
             boundary: content_class.Boundary) -> bool:
    """May this provider have ``text``, asked as ``offer`` asks it (ADR-123 decision 4). False on every doubt; it never
    raises. The caller loads ``boundary``."""
    try:
        words, stated, producer, own = map(_plain, (text, data_class, provider, project_id))
        if None in (words, producer, own) or not producer.strip() or stated not in DATA_CLASSES \
                or boundary.configured is not True or boundary.file_state != "good" \
                or not isinstance(project_root, Path) or not project_root.is_absolute():
            return False
        return _client_rule(stated, producer, own, boundary) and all(
            content_class.work_refusal(producer, text=form, project_id=own, project_root=project_root, boundary=boundary)
            is None for form in dict.fromkeys((words, unicodedata.normalize("NFC", words))))  # both forms, as ``_texts``
    except Exception:  # vnx-silent-except: False is the refusal, and the error can hold the text or a path
        return False
