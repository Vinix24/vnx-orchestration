"""The ledger of the approval box: the one form of a line (ADR-118 decisions 1, 5 and 7, and "Ledger lines").

``encode`` gives the bytes of a line or refuses it. There is no reader here yet: nothing judges the order of the lines,
so a line that is good in itself can still be a step that is not in the table of decision 5. A ``repaired`` line, a
``probe_result`` line and the schema ``action_probe/1`` are refused until a later part."""

from __future__ import annotations

import hashlib
import json
import sys
from typing import Any, Mapping

import action_classes as ac
import action_content
from agent_messages import _int, _is_project, _is_role, _is_ts, _one, _opt, _rx, _text

_NAMES = {name for kind in action_content._KINDS.values() for name in kind}


def _differs(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and all(isinstance(name, str) and name in _NAMES for name in value) \
        and len(set(value)) == len(value)


def _producer(value: Any) -> bool:
    return isinstance(value, Mapping) and value.keys() == _PRODUCER.keys() \
        and all(check(value[name]) for name, check in _PRODUCER.items())


def _time(value: Any) -> bool:
    return _TS(value) and _is_ts(value)  # strptime alone also takes a month of one digit


_TS, _WORD = _rx(r"[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z"), _rx(ac._WORD)
_REF, _SHA, _AID = _rx(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"), _rx(r"[0-9a-f]{64}"), _rx(r"A-[0-9a-f]{16}")
_MODEL = _rx(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")  # ``provider/model`` fits, an address does not
_NUMBER, _TEXT, _BY = _int(1, 2**53 - 1), _text(sys.maxsize), _one("terminal")
_PRODUCER = {"role": _opt(_is_role), "provider": _REF, "model": _MODEL, "account": _REF}
_FIRST = {"proposal_id": _AID, "event": _WORD, "revision_of": _opt(_AID), "seq": _NUMBER,
          "schema": _one("action_proposal/1"), "project_id": _is_project, "ts": _time}
# The fields of each event in the order of "Ledger lines".
_FIELDS = {event: {**_FIRST, **fields} for event, fields in {
    "offered": {
        "state": _WORD, "reason": _opt(_WORD), "idempotency_key": _rx(r"[A-Za-z0-9._:-]{1,128}"), "chain_id": _AID,
        "action": _rx(ac._ACTION), "class": _WORD, "gate": _WORD, "register_version": _NUMBER, "register_sha256": _SHA,
        "content_schema": _one(*ac.CONTENT_SCHEMAS), "content_sha256": _SHA, "content_ref": _REF,
        "client_ref": _opt(_REF), "account_ref": _opt(_REF), "data_class": _one(*ac.DATA_CLASSES),
        "expires_at": _opt(_time), "description": _rx(ac._SENTENCE), "producer": _producer, "trigger_ref": _REF},
    "approved": {"content_sha256": _SHA, "method": _BY, "shown_at": _time, "approval_expires_at": _time},
    "rejected": {"content_sha256": _SHA, "method": _BY, "shown_at": _time, "text": _TEXT},
    "approval_voided": {"offered_sha256": _SHA, "observed_account": _opt(_REF)},
    "claimed": {"content_sha256": _SHA, "register_sha256": _SHA, "observed_account": _opt(_REF), "lease_until": _time},
    "result": {"claim": _NUMBER, "state": _WORD, "reason": _opt(_WORD), "differs_in": _differs,
               "readback_sha256": _opt(_SHA), "observed_account": _opt(_REF), "result_ref": _opt(_REF)},
    "resolved": {"state": _one("done_by_hand", "dead_letter"), "method": _BY, "text": _TEXT,
                 "final_sha256": _rx("[0-9a-f]{64}|not_readable")},
    "observed": {"claim": _NUMBER, "final_sha256": _SHA},
    "expired": {"reason": _one("clock_passed")}, "approval_lapsed": {"reason": _one("approval_lapsed")},
    "lease_passed": {"reason": _one("lease_passed")}}.items()}
_RESULTS = {"executed": (None,), "dead_letter": ("service_refused", "thread_gone", "login_failed"),
            "unknown": ("readback_missing", "readback_unreadable", "readback_differs", "executor_unsure")}
_OFFERS = {("open", None, "operator"), ("approved", None, "log"), ("approved", None, "rule")}


def _need(holds: Any, why: str) -> None:
    if not holds:
        raise ValueError(why)


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def proposal_id(project_id: str, idempotency_key: str) -> str:
    return "A-" + hashlib.sha256(_json([project_id, idempotency_key])).hexdigest()[:16]


def encode(line: Mapping[str, Any]) -> bytes:
    """The one form of a line, with its newline; ``ValueError`` names the field that is damage in the line itself."""
    event = line.get("event") if isinstance(line, Mapping) else None
    _need(isinstance(event, str) and event in _FIELDS and line.keys() == _FIELDS[event].keys(), "fields")
    for name, check in _FIELDS[event].items():
        _need(check(line[name]), name)
    out = {name: line[name] for name in _FIELDS[event]}
    if event == "offered":
        lost, own = (out["state"], out["reason"]) == ("unknown", "offer_lost"), out["proposal_id"]
        _need(lost or (out["state"], out["reason"], out["gate"]) in _OFFERS, "state")
        _need(own == proposal_id(out["project_id"], out["idempotency_key"]), "proposal_id")
        _need(out["revision_of"] is not None or out["chain_id"] == own, "chain_id")
        out["producer"] = {name: out["producer"][name] for name in _PRODUCER}
    else:
        _need(out["revision_of"] is None, "revision_of")
    if event == "result":
        _need(out["reason"] in _RESULTS.get(out["state"], ()), "reason")
        _need(bool(out["differs_in"]) == (out["reason"] == "readback_differs"), "differs_in")
        _need(out["state"] != "executed" or None not in (out["readback_sha256"], out["observed_account"],
                                                         out["result_ref"]), "executed")
    return _json(out) + b"\n"
