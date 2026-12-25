"""The ledger of the approval box: the form of a line, the steps and what is damage (ADR-118 decisions 1, 5 and 7).

Pure functions: bytes in, a picture out; no file, no lock, no clock. A caller must look at ``Fold.code`` first: after a
damaged line nothing is judged as a step, so ``proposals``, ``last_seq`` and ``last_ts`` stop just before it. A
``repaired`` line, a ``probe_result`` line and the schema ``action_probe/1`` are not known here yet: they are damage."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Tuple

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
_BY_HAND = ("done_by_hand", "dead_letter")
# Event, state before, states after: the table of decision 5 without ``repaired``.
_STEPS: Dict[str, Dict[Optional[str], Tuple[str, ...]]] = {
    "offered": {None: ("open", "approved", "unknown"), "open": ("expired",), "approved": ("expired",)},  # a successor
    "approved": {"open": ("approved",)},
    "rejected": {"open": ("rejected",), "approved": ("rejected",)},
    "expired": {"open": ("expired",), "approved": ("expired",)},
    "resolved": {"open": _BY_HAND, "approved": _BY_HAND, "unknown": _BY_HAND},
    "approval_voided": {"approved": ("open",)}, "approval_lapsed": {"approved": ("open",)},
    "claimed": {"approved": ("claimed",)}, "lease_passed": {"claimed": ("unknown",)},
    "result": {"claimed": ("executed", "dead_letter", "unknown"), "unknown": ("executed", "unknown")},
    "observed": {"executed": ("executed",)}}


@dataclass(frozen=True)
class Proposal:
    offered: Mapping[str, Any]  # every field of its ``offered`` line, read-only
    state: str
    state_since: str
    reason: Optional[str]
    claim: Optional[int] = None  # the ``seq`` of its ``claimed`` line
    lease_until: Optional[str] = None
    approval_expires_at: Optional[str] = None
    voided: bool = False
    difference_seen: bool = False
    differs_in: Tuple[str, ...] = ()
    successor: Optional[str] = None


@dataclass(frozen=True)
class Damage:
    offset: int
    length: int  # with the newline, when there is one
    sha256: str
    why: str  # a word of our own, never a value from the line


@dataclass(frozen=True)
class Fold:
    proposals: Mapping[str, Proposal]
    last_seq: int
    last_ts: Optional[str]
    damaged: Tuple[Damage, ...]
    code: Optional[str]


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
        _need(out["revision_of"] != own, "revision_of")
        out["producer"] = {name: out["producer"][name] for name in _PRODUCER}
    else:
        _need(out["revision_of"] is None, "revision_of")
    if event == "result":
        _need(out["reason"] in _RESULTS.get(out["state"], ()), "reason")
        _need(bool(out["differs_in"]) == (out["reason"] == "readback_differs"), "differs_in")
        _need(out["state"] != "executed" or None not in (out["readback_sha256"], out["observed_account"],
                                                         out["result_ref"]), "executed")
    return _json(out) + b"\n"


def _read(raw: bytes) -> Dict[str, Any]:
    line = None
    try:
        line = json.loads(raw.decode("utf-8"), parse_constant=int)  # int("NaN") is a ValueError
    except (ValueError, RecursionError):
        pass  # vnx-silent-except: refused on the next line, because the error of the parser may hold the input
    _need(isinstance(line, dict) and raw.endswith(b"\n"), "json")
    return line


def _offer(proposals: Dict[str, Proposal], line: Dict[str, Any]) -> None:
    own, ref = line["proposal_id"], line["revision_of"]
    old = proposals.get(ref)
    _need(line["chain_id"] == (old.offered["chain_id"] if old else own), "chain_id")
    # The one before a lost offer may be lost too, or claimed since: that is no reason to refuse the line.
    _need(ref is None or line["state"] == "unknown" or (old and old.successor is None and old.state in (
        "open", "approved", "rejected", "expired", "dead_letter")), "revision_of")
    if old:
        old = proposals[ref] = replace(old, successor=old.successor or own)
        if old.state in _STEPS["offered"]:
            proposals[ref] = replace(old, state="expired", state_since=line["ts"], reason="superseded")
    offered = MappingProxyType({**line, "producer": MappingProxyType(line["producer"])})
    proposals[own] = Proposal(offered, line["state"], line["ts"], line["reason"])


def _conditions(own: Proposal, line: Dict[str, Any], after: str) -> None:
    """What the lines themselves can show of the column "Needs" of decision 5."""
    event, gate, sha = line["event"], own.offered["gate"], own.offered["content_sha256"]
    limits = {"expired": own.offered["expires_at"], "approval_lapsed": own.approval_expires_at,
              "lease_passed": own.lease_until}
    passed = {name for name, limit in limits.items() if limit is not None and limit <= line["ts"]}
    _need(event not in limits or event in passed, "too early")
    _need(line.get("content_sha256", sha) == sha != line.get("offered_sha256"), "content_sha256")
    _need("claim" not in line or line["claim"] == own.claim, "claim")
    _need(event not in ("approved", "rejected", "approval_lapsed") or gate == "operator", "gate")
    if event == "resolved" and after == "dead_letter" and own.state != "unknown":
        _need(gate in ("log", "rule"), "gate")
    if event in ("approved", "claimed"):  # the sweep closes a passed limit first, under the same lock
        _need(not own.voided and "expired" not in passed, "voided or expired")
        _need(event == "approved" or "approval_lapsed" not in passed, "approval lapsed")
    if event == "result" and after == "executed":
        _need(not own.difference_seen and line["readback_sha256"] == sha, "difference seen")
        _need(own.offered["account_ref"] in (None, line["observed_account"]), "observed_account")
    if event == "result" and after == own.state:  # unknown stays unknown only to record the first difference
        _need(line["reason"] == "readback_differs" and not own.difference_seen, "difference seen")


def _step(proposals: Dict[str, Proposal], line: Dict[str, Any]) -> None:
    """Judges the whole line before it changes ``proposals``."""
    event, own = line["event"], proposals.get(line["proposal_id"])
    allowed = _STEPS[event].get(own.state if own else None, ())
    _need(allowed and line.get("state", allowed[0]) in allowed, "step")
    if own is None:
        return _offer(proposals, line)
    after = line.get("state", allowed[0])
    _conditions(own, line, after)
    new = {"state": after, "reason": line.get("reason")}
    if after != own.state:
        new["state_since"] = line["ts"]
    if event == "claimed":
        new.update(claim=line["seq"], lease_until=line["lease_until"])
    if event in ("approved", "approval_voided", "approval_lapsed"):
        new["approval_expires_at"] = line.get("approval_expires_at")
    if event == "approval_voided":
        new.update(voided=True, reason="content_changed")
    if line.get("differs_in"):
        new.update(difference_seen=True, differs_in=tuple(line["differs_in"]))
    proposals[line["proposal_id"]] = replace(own, **new)


def fold(data: bytes, project_id: str) -> Fold:
    """The picture of a whole ledger. It names damage and never raises; ``proposals`` is whole if ``code`` is None."""
    proposals: Dict[str, Proposal] = {}
    damaged: List[Damage] = []
    last_seq, last_ts, offset, newer = 0, None, 0, False
    for raw in io.BytesIO(data):
        try:
            line = _read(raw)
            if list(line)[:7] == list(_FIRST) and _rx(r"action_proposal/([2-9]|[1-9][0-9]+)")(line["schema"]):
                newer = True
            else:
                _need(encode(line) == raw, "form")
                _need(line["project_id"] == project_id, "project_id")
                if not (damaged or newer):
                    _need(line["seq"] == last_seq + 1, "seq")
                    _need(last_ts is None or line["ts"] >= last_ts, "ts")
                    _step(proposals, line)
                    last_seq, last_ts = line["seq"], line["ts"]
        except ValueError as error:
            damaged.append(Damage(offset, len(raw), hashlib.sha256(raw).hexdigest(), str(error)))
        offset += len(raw)
    code = "ledger_newer" if newer else "ledger_damaged" if damaged else None
    return Fold(MappingProxyType(proposals), last_seq, last_ts, tuple(damaged), code)
