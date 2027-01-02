"""The reader of ``action_classes.json``, the register that decides which actions exist and which gate they pass
(ADR-118 decision 2). No setting names another file. Any doubt about one value makes the whole register unreadable.
The class names stand only in that file: the ADR refuses a second list of them in code."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Tuple

GATES = ["dispatch_door", "log", "operator", "rule"]  # sorted; each belongs to exactly one class
DATA_CLASSES = {"client", "own", "fabric"}  # what a row may accept
CONTENT_SCHEMAS = ("mail/1", "noop/1")  # the kinds that ``action_content`` can hash
_FILE = Path(__file__).with_name("action_classes.json")
_TOP = {"version", "classes", "actions", "outside"}
_ROW = {"action", "class", "open", "account_check", "data_classes", "content_schema", "description", "decision"}
_WORD, _ACTION = r"[a-z]+(?:_[a-z]+)*", r"[a-z]+(?:\.[a-z]+)+"
_SENTENCE, _DECISION = r"[!-~](?:[ -~]{0,198}[!-~])?", r"B-[0-9]{8}-[0-9a-f]{8}"


class ActionRefused(Exception):
    """``code`` of ADR-118 decision 12 and the ``field`` it is about, or None for the whole."""

    def __init__(self, code: str, field: Optional[str] = None) -> None:
        super().__init__(code, field)
        self.code, self.field = code, field

    def __str__(self) -> str:
        return self.code if self.field is None else f"{self.code}: {self.field}"


@dataclass(frozen=True)
class Row:
    action: str
    action_class: str
    open: bool
    account_check: bool
    data_classes: Tuple[str, ...]
    content_schema: Optional[str]  # None only on a closed row: its kind of content is not defined yet
    description: str
    decision: Optional[str]


@dataclass(frozen=True)
class Register:
    version: int
    sha256: str  # over the bytes of the file
    classes: Mapping[str, str]  # class to gate
    actions: Mapping[str, Row]
    outside: Tuple[str, ...]  # shown, decides nothing


def _need(holds: bool, field: str) -> None:
    """``field`` is a name of our own, never a name or a value from the file."""
    if holds is not True:
        raise ActionRefused("register_unreadable", field)


def _text(value: Any, form: str, field: str) -> str:
    _need(isinstance(value, str) and re.fullmatch(form, value) is not None, field)
    return value


def _words(value: Any, field: str) -> Tuple[str, ...]:
    """A filled list of words, none of them twice."""
    _need(isinstance(value, list) and len(value) > 0, field)
    words = tuple(_text(item, _WORD, field) for item in value)
    _need(len(set(words)) == len(words), field)
    return words


def _row(raw: Any, classes: Mapping[str, str]) -> Row:
    _need(isinstance(raw, dict) and raw.keys() == _ROW, "actions")
    for flag in ("open", "account_check"):
        _need(isinstance(raw[flag], bool), flag)
    _need(_text(raw["class"], _WORD, "class") in classes, "class")
    accepted, schema = _words(raw["data_classes"], "data_classes"), raw["content_schema"]
    _need(DATA_CLASSES.issuperset(accepted), "data_classes")
    _need(schema in CONTENT_SCHEMAS or (schema is None and raw["open"] is False), "content_schema")
    decision = None if raw["decision"] is None else _text(raw["decision"], _DECISION, "decision")
    return Row(_text(raw["action"], _ACTION, "action"), raw["class"], raw["open"], raw["account_check"], accepted,
               schema, _text(raw["description"], _SENTENCE, "description"), decision)


def _object(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out = dict(pairs)
    _need(len(out) == len(pairs), "double key")
    return out


def load() -> Register:
    """The register of the regular file beside this module, or ``register_unreadable``; never a part of it."""
    data, flags = b"", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK  # never wait for a pipe
    try:
        with open(_FILE, "rb", opener=lambda name, _flags: os.open(name, flags)) as handle:
            if stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                data = handle.read()
    except OSError:
        data = b""  # refused by the parser, outside the except: the error holds the path
    return _parse(data)


def _parse(data: bytes) -> Register:
    """The one parser, also for the register at a merge base."""
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raw = None  # refused below, outside the except: the error holds the input
    _need(isinstance(raw, dict) and raw.keys() == _TOP, "file")
    _need(type(raw["version"]) is int and raw["version"] == 1, "version")  # True and 1.0 equal 1
    _need(isinstance(raw["classes"], dict), "classes")
    classes = {_text(name, _WORD, "classes"): _text(gate, _WORD, "classes") for name, gate in raw["classes"].items()}
    _need(sorted(classes.values()) == GATES, "classes")
    _need(isinstance(raw["actions"], list) and len(raw["actions"]) > 0, "actions")
    actions = {found.action: found for found in (_row(item, classes) for item in raw["actions"])}
    _need(len(actions) == len(raw["actions"]), "actions")
    return Register(1, hashlib.sha256(data).hexdigest(), MappingProxyType(classes), MappingProxyType(actions),
                    _words(raw["outside"], "outside"))


def row(register: Register, action: object) -> Row:
    """The row of an open action, else ``action_unknown`` or ``action_not_open``."""
    found = register.actions.get(action) if isinstance(action, str) else None
    if found is None or found.open is not True:
        raise ActionRefused("action_unknown" if found is None else "action_not_open")
    return found


# The one table from code to exit code. Exit 0 belongs to an answer, never to a code. Exit 2 stands here in the
# order of the ADR: any command, offer, claim (decision 6), result, decide with withdraw and resolve, repair, probe; ADR-123.
_EXIT_2 = """
box_off input_invalid project_unknown register_unreadable clock_went_back proposal_unknown transition_refused
actor_not_operator confirmation_differs
action_unknown action_not_open use_dispatch_door content_invalid attachments_not_allowed content_class_refused
content_holds_secret account_rules_unreadable client_unbound account_mismatch idempotency_conflict revision_refused
already_revised
claims_closed register_changed account_not_observed pair_not_for_mode probe_stale content_changed already_claimed
state_unknown already_ended approval_lapsed not_approved
claim_mismatch claimed_content_differs difference_seen
already_decided content_missing content_file_differs content_unsafe content_not_fully_visible
nothing_to_repair
probe_on_real_ledger observed_invalid
revision_limit key_withdrawn day_not_open already_checked day_not_broken
""".split()
EXIT_CODES: Mapping[str, int] = MappingProxyType({
    "lock_timeout": 1, "write_failed": 1, "internal_error": 1,
    "ledger_damaged": 78, "ledger_newer": 78, "ledger_unreadable": 78, **dict.fromkeys(_EXIT_2, 2)})


def exit_code(code: object) -> int:
    """The exit code of a refusal; a code that is not in the table is 1, never 0."""
    return EXIT_CODES.get(code, 1) if isinstance(code, str) else 1
