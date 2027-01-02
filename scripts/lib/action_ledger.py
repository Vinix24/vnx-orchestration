"""The ledger of the approval box: the form of a line, the steps and what is damage (ADR-118 decisions 1, 5 and 7).

Pure functions: bytes in, a picture out; no file, no lock, no clock. A caller must look at ``Fold.code`` first: the
reader passes over a damaged line and judges the next one against the picture that it has, so with a code the picture
may miss a claim. Only a ``repaired`` line that says exactly what the reader computed itself ends that.

The probe has the same form in a ledger of its own (decisions 10 and 11), with ``PROBE`` on every line; only there
stands a ``probe_result``. A line with the schema of the other ledger is damage.

``schema`` ends in a number and each line is judged by the form of its own number, so one file may hold both forms
(ADR-123). ``PROPOSAL`` and ``PROBE`` name a ledger by its first form; ``WRITTEN`` says which form a new line has."""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

import action_classes as ac
import action_content
from agent_messages import _int, _is_project, _is_role, _is_ts, _one, _opt, _parse_ts, _rx, _text

PROPOSAL, PROBE = "action_proposal/1", "action_probe/1"
WRITTEN = {PROPOSAL: "action_proposal/2", PROBE: "action_probe/2"}  # the one place that says it
_NAMES = {name for kind in action_content._KINDS.values() for name in kind}


def _differs(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and all(isinstance(name, str) and name in _NAMES for name in value) \
        and len(set(value)) == len(value)


def _object(form: Mapping[str, Callable[[Any], bool]]) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, Mapping) and value.keys() == form.keys() \
        and all(check(value[name]) for name, check in form.items())


def _many(check: Callable[[Any], bool]) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, (list, tuple)) and all(map(check, value))


def _time(value: Any) -> bool:
    return _TS(value) and _is_ts(value)  # strptime alone also takes a month of one digit


def _day(value: Any) -> bool:
    return isinstance(value, str) and _time(value + "T00:00:00Z")


_TS, _WORD = _rx(r"[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z"), _rx(ac._WORD)
_REF, _SHA, _AID = _rx(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"), _rx(r"[0-9a-f]{64}"), _rx(r"A-[0-9a-f]{16}")
_MODEL = _rx(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")  # ``provider/model`` fits, an address does not
_NUMBER, _TEXT, _BY = _int(1, 2**53 - 1), _text(sys.maxsize), _one("terminal")
_PRODUCER = {"role": _opt(_is_role), "provider": _REF, "model": _MODEL, "account": _REF}
_PART = {"offset": _int(0, 2**53 - 1), "length": _NUMBER, "sha256": _SHA}
_FIRST = {"proposal_id": _AID, "event": _WORD, "revision_of": _opt(_AID), "seq": _NUMBER,
          "schema": _rx(r"action_(proposal|probe)/[1-9]"), "project_id": _is_project, "ts": _time}
# The form of a run of the probe (decision 11): its seven checks in their order, each with the code that it expects.
_CHECKS = {"wrong_account_offer": "account_mismatch", "wrong_account_claim": "account_mismatch",
           "changed_character": "content_changed", "not_approved": "not_approved", "correct_pair": "claimed",
           "second_claim": "already_claimed", "real_pairs": "account_mismatch"}
_UNSEEN = ("account_not_observed", "observed_too_old", "login_failed", "read_failed", "account_not_in_table",
           "account_mismatch")
_RUN, _BOOL = _one("passed", "partial", "failed"), (lambda value: type(value) is bool)
_CHECK = {"id": _one(*_CHECKS), "expected": _one(*_CHECKS.values()),
          "got": _one(*ac.EXIT_CODES, "claimed", "accepted"), "ok": _BOOL}
_ACCOUNT = {"account_ref": _REF, "observed_account": _opt(_REF), "ok": _BOOL, "reason": _opt(_one(*_UNSEEN))}
_VNX_HALF = {"result": _one("passed", "failed"), "checks": _many(_object(_CHECK))}
_OBSERVED_HALF = {"result": _one("passed", "partial", "failed", "absent"), "accounts": _many(_object(_ACCOUNT))}
_ROW = {"days": _int(0, 2**53 - 1), "needed": _NUMBER, "last_day": _opt(_day)}
# The fields of each event in the order of "Ledger lines".
_FIELDS = {event: {**_FIRST, **fields} for event, fields in {
    "offered": {
        "state": _WORD, "reason": _opt(_WORD), "idempotency_key": _rx(r"[A-Za-z0-9._:-]{1,128}"), "chain_id": _AID,
        "action": _rx(ac._ACTION), "class": _WORD, "gate": _WORD, "register_version": _NUMBER, "register_sha256": _SHA,
        "content_schema": _one(*ac.CONTENT_SCHEMAS), "content_sha256": _SHA, "content_ref": _REF,
        "client_ref": _opt(_REF), "account_ref": _opt(_REF), "data_class": _one(*ac.DATA_CLASSES),
        "expires_at": _opt(_time), "description": _rx(ac._SENTENCE), "producer": _object(_PRODUCER),
        "trigger_ref": _REF},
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
    "lease_passed": {"reason": _one("lease_passed")},
    "repaired": {"proposal_id": _opt(_one()), "basis": _one("damaged", "restored", "clock"),
                 "damaged": _many(_object(_PART)), "missing_seq": _many(_NUMBER), "unknown": _many(_AID)},
    # The reader does not judge ``day_result``, ``row`` and ``good_until``: AB-8 computes them from the lines.
    "probe_result": {
        "proposal_id": _opt(_one()), "probe_form": _one("vnx-probe/1"), "run_id": _rx(r"P-[0-9a-f]{16}"),
        "trigger": _one("timer", "hand"), "started_at": _time, "day": _day, "result": _RUN,
        "reasons": _many(_one("observed_half_absent", *_UNSEEN, *("check_failed:" + name for name in _CHECKS))),
        "vnx_half": _object(_VNX_HALF), "observed_half": _object(_OBSERVED_HALF), "day_result": _RUN,
        "row": _object(_ROW), "good_until": _opt(_time)}}.items()}
# What the second form changes: a field that exists keeps its place, a new one comes last.
_COUNT, _KEY = _int(0, 2**53 - 1), _opt(_rx(r"K-[0-9a-f]{16}"))
_CHOICE = {"method": _one("terminal", "passkey"), "shown_at": _opt(_time), "key_id": _KEY}
_CHANGED = {
    "approved": _CHOICE, "rejected": {**_CHOICE, "follow_up": _opt(_one("revise", "drop")), "round": _NUMBER},
    "approval_voided": {"offered_sha256": _opt(_SHA), "reason": _one("content_changed", "key_withdrawn")},
    "day_checked": {**_FIRST, "proposal_id": _opt(_one()), "day": _day, "ran": _BOOL,
                    "box": _one("on", "not_on", "unknown"), "items_in": _COUNT, "items_offered": _COUNT,
                    "items_incomplete": _COUNT, "items_no_action": _COUNT},
    "day_accepted": {**_FIRST, "proposal_id": _opt(_one()), "day": _day, "method": _BY, "text": _TEXT}}
_SECOND = {event: {**_FIELDS.get(event, {}), **_CHANGED.get(event, {})} for event in (*_FIELDS, *_CHANGED)}
# Every schema that this reader knows, with its form. A higher number is ``ledger_newer``.
_FORMS = {PROPOSAL: _FIELDS, PROBE: _FIELDS, "action_proposal/2": _SECOND, "action_probe/2": _SECOND}
_ONLY_IN = {"probe_result": PROBE, "day_checked": PROPOSAL, "day_accepted": PROPOSAL}  # these are about no proposal
OFFERED, OFFERED_PRODUCER = _FIELDS["offered"], _PRODUCER  # field to check, for ``action_offer``
DAY_CHECKED = _SECOND["day_checked"]  # the same for ``action_proof``
REVISABLE = ("open", "approved", "rejected", "expired", "dead_letter")  # what a successor may refer to
_RESULTS = {"executed": (None,), "dead_letter": ("service_refused", "thread_gone", "login_failed"),
            "unknown": ("readback_missing", "readback_unreadable", "readback_differs", "executor_unsure")}
_OFFERS = {("open", None, "operator"), ("approved", None, "log"), ("approved", None, "rule")}
_BY_HAND, _WAITING = ("done_by_hand", "dead_letter"), ("open", "approved", "claimed")
_MAX_GAP = 1000  # more missing numbers at once: the number itself is wrong
# The first three fields as ``encode`` writes them.
_HEAD = re.compile(rb'\{"proposal_id":(?:null|"(A-[0-9a-f]{16})"),"event":"([a-z_]+)",'
                   rb'"revision_of":(?:null|"(A-[0-9a-f]{16})")')
# Event, state before, states after: the table of decision 5 without ``repaired``.
_STEPS: Dict[str, Dict[Optional[str], Tuple[str, ...]]] = {
    "offered": {None: ("open", "approved", "unknown"), "open": ("expired",), "approved": ("expired",)},  # a successor
    "approved": {"open": ("approved",)},
    "rejected": {"open": ("rejected",), "approved": ("rejected",), "rejected": ("rejected",)},  # last: ``drop``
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
    result_ref: Optional[str] = None  # of its last ``result`` line
    final_sha256: Optional[str] = None  # of its last ``observed`` line
    # Of the approval or rejection that stands, else None; a line of the first form says only ``method``.
    follow_up: Optional[str] = None
    round: Optional[int] = None
    method: Optional[str] = None
    key_id: Optional[str] = None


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
    missing: Tuple[int, ...] = ()
    lost: Tuple[str, ...] = ()  # the ``unknown`` that a ``repaired`` line with basis ``damaged`` must have here
    last_repair: Optional[str] = None  # the ``ts`` of the newest good ``repaired`` line
    schema: str = field(default=PROPOSAL, compare=False)  # which ledger it is, not a part of what stands in it
    probe_results: Tuple[Mapping[str, Any], ...] = ()  # the good ones since the last repair, read-only at each level
    lines: Tuple[Mapping[str, Any], ...] = ()  # every good one in the order of the ledger, read-only at each level


def _need(holds: Any, why: str) -> None:
    if not holds:
        raise ValueError(why)


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def proposal_id(project_id: str, idempotency_key: str) -> str:
    return "A-" + hashlib.sha256(_json([project_id, idempotency_key])).hexdigest()[:16]


def _ordered(part: Mapping[str, Any], form: Mapping[str, Any]) -> Dict[str, Any]:
    return {name: part[name] for name in form}


def _frozen(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({name: _frozen(one) for name, one in value.items()})
    return tuple(map(_frozen, value)) if isinstance(value, list) else value


def _run(out: Dict[str, Any]) -> Dict[str, Any]:
    """The run with its parts in order. It must prove its own result, because ``passed`` opens claims."""
    vnx, seen = out["vnx_half"], out["observed_half"]
    checks, accounts, reasons = vnx["checks"], seen["accounts"], out["reasons"]
    _need([(one["id"], one["expected"]) for one in checks] == list(_CHECKS.items()), "checks")
    _need(all(one["ok"] == (one["got"] == one["expected"]) for one in checks), "checks")
    wrong = ["check_failed:" + one["id"] for one in checks if not one["ok"]]
    _need(vnx["result"] == ("failed" if wrong else "passed"), "vnx_half")
    _need(len({one["account_ref"] for one in accounts}) == len(accounts), "accounts")
    for one in accounts:
        ref, got, why = one["account_ref"], one["observed_account"], one["reason"]
        _need(one["ok"] == (why is None) and (why is not None or got == ref), "accounts")
        # Another account is never told as a milder reason, such as ``observed_too_old``: that run would be ``partial``.
        _need((why == "account_mismatch") == (got not in (None, ref)), "accounts")
    found = {one["reason"] for one in accounts}  # empty without accounts, and that is not ``passed``
    _need(seen["result"] in (("failed",) if "account_mismatch" in found else ("passed",) if found == {None}
                             else ("absent", "partial")), "observed_half")
    halves = {vnx["result"], seen["result"]}
    whole = "failed" if "failed" in halves else "passed" if halves == {"passed"} else "partial"
    _need(out["result"] == whole, "result")
    _need(bool(reasons) == (out["result"] != "passed") and len(set(reasons)) == len(reasons), "reasons")
    _need({one for one in reasons if one.startswith("check_failed:")} == set(wrong), "reasons")
    _need(out["day"] == out["started_at"][:10], "day")
    _need(out["started_at"] <= out["ts"], "started_at")  # else a run in the future stays good for ever
    return {**out, "row": _ordered(out["row"], _ROW),
            "vnx_half": {"result": vnx["result"], "checks": [_ordered(one, _CHECK) for one in checks]},
            "observed_half": {"result": seen["result"], "accounts": [_ordered(one, _ACCOUNT) for one in accounts]}}


def _together(out: Mapping[str, Any]) -> None:
    """The fields of the second form that must fit each other."""
    if "key_id" in out:
        by_key = out["method"] == "passkey"
        _need((out["key_id"] is not None) == by_key, "key_id")
        _need((out["shown_at"] is None) == by_key, "shown_at")
    if out["event"] == "approval_voided" and "reason" in out:
        _need((out["offered_sha256"] is None) == (out["reason"] == "key_withdrawn"), "offered_sha256")
    if out["event"] == "day_checked":
        _need(max(out["items_offered"], out["items_incomplete"], out.get("items_no_action", 0)) <= out["items_in"], "items_in")


def encode(line: Mapping[str, Any], schema: str = PROPOSAL) -> bytes:
    """The one form of a line with ``schema``, with its newline; ``ValueError`` names the damaged field."""
    _need(schema in _FORMS, "schema")
    event, form = line.get("event") if isinstance(line, Mapping) else None, _FORMS[schema]
    _need(isinstance(event, str) and event in form, "fields")
    old = event == "day_checked" and "items_no_action" not in line  # from before the field: readable, number unknown
    wanted = {name: check for name, check in form[event].items() if not (old and name == "items_no_action")}
    _need(line.keys() == wanted.keys(), "fields")
    for name, check in wanted.items():
        _need(check(line[name]), name)
    _need(line["schema"] == schema and _ONLY_IN.get(event, schema)[:-1] == schema[:-1], "schema")
    out = {name: line[name] for name in wanted}
    _together(out)
    if event == "offered":
        lost, own = (out["state"], out["reason"]) == ("unknown", "offer_lost"), out["proposal_id"]
        _need(lost or (out["state"], out["reason"], out["gate"]) in _OFFERS, "state")
        _need(own == proposal_id(out["project_id"], out["idempotency_key"]), "proposal_id")
        _need(out["revision_of"] is not None or out["chain_id"] == own, "chain_id")
        _need(out["revision_of"] != own, "revision_of")
        out["producer"] = {name: out["producer"][name] for name in _PRODUCER}
    else:
        _need(out["revision_of"] is None, "revision_of")
    if event == "probe_result":
        out = _run(out)
    if event == "repaired":
        out["damaged"] = [{name: part[name] for name in _PART} for part in out["damaged"]]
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
    # A lost offer has no ``chain_id`` to compare with: its successor starts a chain, as after an unknown id.
    _need(line["chain_id"] == ((old.offered["chain_id"] if old else None) or own), "chain_id")
    # The one before a lost offer may be lost too, or claimed since: that is no reason to refuse the line.
    _need(ref is None or line["state"] == "unknown" or (old and old.successor is None and old.state in REVISABLE),
          "revision_of")
    _need(old is None or old.follow_up != "drop", "dropped")  # also for a lost offer
    if old:
        old = proposals[ref] = replace(old, successor=old.successor or own)
        if old.state in _STEPS["offered"]:
            proposals[ref] = replace(old, state="expired", state_since=line["ts"], reason="superseded")
    offered = MappingProxyType({**line, "producer": MappingProxyType(line["producer"])})
    proposals[own] = Proposal(offered, line["state"], line["ts"], line["reason"])


def _conditions(own: Proposal, line: Dict[str, Any], after: str) -> None:
    """What the lines themselves can show of the column "Needs" of decision 5."""
    event, gate, sha = line["event"], own.offered["gate"], own.offered["content_sha256"]
    if event == own.state == "rejected":  # the one second choice: no new version after all
        _need((own.follow_up, line.get("follow_up"), own.successor) == ("revise", "drop", None), "step")
        _need(line["round"] == own.round, "round")
    limits = {"expired": own.offered["expires_at"], "approval_lapsed": own.approval_expires_at,
              "lease_passed": own.lease_until}
    passed = {name for name, limit in limits.items() if limit is not None and limit <= line["ts"]}
    _need(event not in limits or event in passed, "too early")
    _need(line.get("content_sha256", sha) == sha, "content_sha256")
    _need("offered_sha256" not in line or line["offered_sha256"] != sha, "content_sha256")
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
    if event in ("approved", "rejected", "approval_voided", "approval_lapsed"):
        # A voided or lapsed approval has none of these fields, so all four are cleared.
        new.update({name: line.get(name) for name in ("follow_up", "round", "method", "key_id")})
    if event == "approval_voided":
        new.update(voided=True, reason=line.get("reason", "content_changed"))  # the first form has only this one
    if line.get("differs_in"):
        new.update(difference_seen=True, differs_in=tuple(line["differs_in"]))
    if event == "result":
        new["result_ref"] = line["result_ref"]
    if event == "observed":
        new["final_sha256"] = line["final_sha256"]
    proposals[line["proposal_id"]] = replace(own, **new)


@dataclass
class _Picture:
    """What the reader knows after each line, and what was lost since the last good ``repaired`` line."""
    project_id: str
    proposals: Dict[str, Proposal] = field(default_factory=dict)
    last_seq: int = 0
    last_ts: Optional[str] = None
    last_repair: Optional[str] = None
    damaged: List[Damage] = field(default_factory=list)
    missing: List[int] = field(default_factory=list)
    named: Set[Optional[str]] = field(default_factory=set)  # by the damaged lines
    offers: Dict[str, Optional[str]] = field(default_factory=dict)  # ``revision_of`` by damaged offer
    results: List[Mapping[str, Any]] = field(default_factory=list)  # of the probe
    rounds: Dict[str, int] = field(default_factory=dict)  # the good offers by ``chain_id``
    days: Set[str] = field(default_factory=set)  # with a ``day_checked``
    lines: List[Mapping[str, Any]] = field(default_factory=list)
    wide: bool = False  # a lost line may have been about any proposal

    def judge(self, line: Dict[str, Any]) -> None:
        gap = line["seq"] - self.last_seq - 1
        self.wide = self.wide or gap > 0  # also when the line is refused below: its number showed that one is gone
        _need(0 <= gap <= _MAX_GAP, "seq")
        event, frozen = line["event"], _frozen(line)
        if event == "repaired":
            self.repair(line)
        else:
            _need(self.last_ts is None or line["ts"] >= self.last_ts, "ts")
            if event == "probe_result":
                self.results.append(frozen)
            elif event == "day_checked":
                _need(line["day"] not in self.days, "day")
                self.days.add(line["day"])
            elif event not in _ONLY_IN:
                self.move(line)
            self.missing.extend(range(self.last_seq + 1, line["seq"]))
        self.lines.append(frozen)
        self.last_seq, self.last_ts = line["seq"], line["ts"]

    def move(self, line: Dict[str, Any]) -> None:
        own = self.proposals.get(line["proposal_id"])
        # A second choice keeps the number of the first, and ``_conditions`` checks that: a lost offer can have come since.
        _need("round" not in line or own is None or own.state == "rejected"
              or line["round"] == self.rounds.get(own.offered["chain_id"]), "round")
        _step(self.proposals, line)
        if line["event"] == "offered":
            self.rounds[line["chain_id"]] = self.rounds.get(line["chain_id"], 0) + 1

    def harm(self, damage: Damage, raw: bytes) -> None:
        self.damaged.append(damage)
        head = _HEAD.match(raw)
        own, event, ref = (part and part.decode() for part in head.groups()) if head else (None, None, None)
        if own is ref is None and event in _ONLY_IN:
            return  # a damaged ``repaired`` line is not here: it may have covered any proposal
        if event == "offered" and own:
            readable = ref is None or ref in self.proposals or ref in self.offers
            self.offers.setdefault(own, ref)
        else:
            readable = event in _STEPS and ref is None and own in self.proposals
        self.wide = self.wide or not readable  # an id that nobody knows may be damaged itself
        self.named.update((own, ref))

    def lost(self, wide: bool) -> List[str]:
        ids = self.proposals if wide or self.wide else self.named & self.proposals.keys()
        return sorted({own for own in ids if self.proposals[own].state in _WAITING}
                      | (self.offers.keys() - self.proposals.keys()))

    def repair(self, line: Dict[str, Any]) -> None:
        basis = line["basis"]
        # The count first, so that many refused repairs do not each walk through all the damage.
        _need(line["seq"] == self.last_seq + 1 and len(line["damaged"]) == len(self.damaged), "repair")
        parts = [{"offset": d.offset, "length": d.length, "sha256": d.sha256} for d in self.damaged]
        _need(line["damaged"] == parts and line["missing_seq"] == self.missing, "repair")
        _need(basis != "damaged" or parts or self.missing, "repair")
        _need(line["unknown"] == self.lost(basis != "damaged"), "repair")
        _need(basis == "clock" or self.last_ts is None or line["ts"] >= self.last_ts, "repair")
        for own in line["unknown"]:
            nothing = {**dict.fromkeys(_FIELDS["offered"]), "proposal_id": own, "revision_of": self.offers.get(own),
                       "project_id": self.project_id}
            old = self.proposals.get(own) or Proposal(MappingProxyType(nothing), "unknown", line["ts"], None)
            self.proposals[own] = replace(old, state="unknown", state_since=line["ts"], reason="ledger_repaired",
                                          claim=None, lease_until=None, approval_expires_at=None,
                                          follow_up=None, round=None, method=None, key_id=None)
        self.damaged, self.missing, self.named, self.offers, self.wide = [], [], set(), {}, False
        self.results = []  # a lost line may have been a failed run: closed until the next passed one
        self.last_repair = line["ts"]


def fold(data: bytes, project_id: str, *, schema: str = PROPOSAL) -> Fold:
    """The picture of a whole ledger. It names damage and never raises on ``data``, only on a ``schema`` that is not
    one of ours; ``proposals`` and ``probe_results`` are whole if ``code`` is None.

    A damaged line uses up one ``seq``, also a half last one. ``repair`` closes that one with ``#`` and a newline and
    folds the bytes with that closing, so its numbers and those of the next reader are the same. A line that was
    complete except for its newline stays damage after the closing."""
    _need(schema in (PROPOSAL, PROBE), "schema")
    picture, offset, newer = _Picture(project_id), 0, False
    known = [name for name in _FORMS if name[:-1] == schema[:-1]]
    higher = _rx(re.escape(schema[:-1]) + f"([{len(known) + 1}-9]|[1-9][0-9]+)")
    for raw in io.BytesIO(data):
        try:
            line = _read(raw)
            if list(line)[:7] == list(_FIRST) and higher(line["schema"]):
                newer = True
            else:
                own = line.get("schema")
                _need(encode(line, own if own in known else schema) == raw, "form")
                _need(line["project_id"] == project_id, "project_id")
                if not newer:
                    picture.judge(line)
        except ValueError as error:
            picture.harm(Damage(offset, len(raw), hashlib.sha256(raw).hexdigest(), str(error)), raw)
            picture.last_seq += not newer
        offset += len(raw)
    code = "ledger_newer" if newer else "ledger_damaged" if picture.damaged or picture.missing else None
    return Fold(MappingProxyType(picture.proposals), picture.last_seq, picture.last_ts, tuple(picture.damaged), code,
                tuple(picture.missing), tuple(picture.lost(False)), picture.last_repair, schema, tuple(picture.results),
                tuple(picture.lines))


def waits(proposal: Proposal, now: datetime, unclaimed_h: int) -> Tuple[str, ...]:
    """The ``decisions`` of decision 12: what the operator can choose now, empty when it does not wait for them."""
    _need(isinstance(now, datetime) and now.utcoffset() is not None, "now")
    state, gate = proposal.state, proposal.offered["gate"]
    if state == "open" and gate == "operator":
        return (*(() if proposal.voided else ("approve",)), "reject", "done_by_hand")
    late = state in ("open", "approved") and gate in ("log", "rule") \
        and now >= _parse_ts(proposal.offered["ts"]) + timedelta(hours=unclaimed_h)
    return _BY_HAND if late or state == "unknown" else ()
