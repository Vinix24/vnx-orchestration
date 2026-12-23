"""The lines of the standing grants ledger and their fold (ADR-116, SG-1): one canonical JSON object per line.

One line that does not fit makes the whole ledger ``ledger_unreadable``: the lost line may have been a revocation.
This module checks the shape of an item, not which program or path it names. It opens no file yet.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, Callable, Dict, Mapping, Optional, Set, Tuple

import agent_messages as am
import secret_patterns

SCHEMA, PROPOSAL_SCHEMA = "standing_grant/1", "standing_grant_proposal/1"
PLAN_TASK, MEASUREMENT = "next_plan_task", "read_only_measurement"
OUTPUT_DIR = "standing_grants_output"
DONE_REASONS = (None, "door_knows")
FAILED_REASONS = ("revoked_before_start", "start_failed", "timeout", "output_too_large", "nonzero_exit",
                  "promote_refused", "door_failed", "internal_error")


class GrantError(Exception):
    """``code`` is a reason code of ADR-116; the message is masked."""

    def __init__(self, code: str, detail: str = "") -> None:
        try:
            text = secret_patterns.mask(f"{code} {detail}".strip())
        except Exception:  # vnx-silent-except: a fixed text instead of an unmasked one; the error itself is raised
            text = f"{code}: the text could not be masked"
        super().__init__(text)
        self.code = code


class Refused(GrantError):
    """Refused with a code of the table in decision 4."""


class InputRefused(GrantError):
    """The input is wrong."""


class LedgerUnwritable(GrantError):
    """The ledger could not be locked or written; the line may or may not be in the file."""


class _Invalid(ValueError):
    """A value or line outside the contract; the text names the field, never its content."""


@dataclass(frozen=True)
class Proposal:
    schema: str
    project_id: str
    holder_role: str
    action: str
    scope_ref: str
    scope_sha256: str
    items: Tuple[Mapping[str, Any], ...]
    expires_at: str
    max_uses: int
    proposal_sha256: str
    proposed_by: str
    ts: str


@dataclass(frozen=True)
class Grant:
    grant_id: str
    point_id: str
    project_id: str
    proposal_sha256: str
    accepted_by: Optional[str]
    recorded_by: str
    answered_at: str
    ts: str
    revoked_at: Optional[str] = None  # the ts of the ``revoked`` line; ``reason`` and ``revoked_by`` are its fields
    revoked_by: Optional[str] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class Execution:
    grant_id: str
    execution: int
    project_id: str
    item_id: str
    seq: int
    role: str
    session: str
    pid: int
    pid_started: str
    spec_sha256: Optional[str]
    ts: str
    outcome: Optional[str] = None  # None: no ``use_result`` line yet
    reason: Optional[str] = None
    exit_code: Optional[int] = None
    duration_ms: Optional[int] = None
    reference: Optional[str] = None
    written_by: Optional[str] = None
    result_ts: Optional[str] = None
    fresh: bool = False  # True only for the call that wrote the claim


@dataclass(frozen=True)
class Fold:
    proposals: Mapping[str, Proposal] = field(default_factory=dict)
    grants: Mapping[str, Grant] = field(default_factory=dict)
    executions: Mapping[Tuple[str, int], Execution] = field(default_factory=dict)
    first_ts: Optional[datetime] = None


Check = Callable[[Any], bool]
_TS = am._rx(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_some_text, _any_text, _is_sha = am._text(sys.maxsize), am._text(sys.maxsize, 0), am._rx(r"[0-9a-f]{64}")
_is_id, _is_grant = am._rx(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"), am._rx(r"G-[0-9a-f]{16}")  # the id form of the door


def _is_ts(value: Any) -> bool:
    return _TS(value) and am._is_ts(value)  # strptime alone also takes a month of one digit


def _is_scope(value: Any) -> bool:
    """A relative path below the root, in its shortest spelling."""
    return _some_text(value) and value[0] != "/" and value != "." and ".." not in value.split("/") \
        and str(PurePosixPath(value)) == value


_PROPOSAL: Dict[str, Check] = {
    "schema": am._one(PROPOSAL_SCHEMA), "project_id": am._is_project, "holder_role": am._is_role,
    "action": am._one(PLAN_TASK, MEASUREMENT), "scope_ref": _is_scope, "scope_sha256": _is_sha,
    "items": lambda v: isinstance(v, list) and bool(v), "expires_at": _is_ts, "max_uses": am._int(1)}
_ITEM: Dict[str, Dict[str, Check]] = {
    PLAN_TASK: {"id": _is_id},
    MEASUREMENT: {"id": _is_id, "times": am._int(1), "timeout_s": am._int(1, 600),
                  "argv": lambda v: isinstance(v, list) and all(map(_any_text, v)) and bool(v) and v[0] != ""}}
_HEADER: Dict[str, Check] = {"event": _some_text, "project_id": am._is_project, "schema": am._one(SCHEMA), "ts": _is_ts}
_FIELDS: Dict[str, Dict[str, Check]] = {
    "proposed": {"proposal": lambda v: isinstance(v, dict), "proposal_sha256": _is_sha, "proposed_by": am._is_role},
    "granted": {"accepted_by": am._opt(am._is_role), "answered_at": _is_ts, "grant_id": _is_grant,
                "point_id": am._rx(r"[0-9a-f]{16}"), "proposal_sha256": _is_sha, "recorded_by": _some_text},
    "claimed": {"execution": am._int(1), "grant_id": _is_grant, "item_id": _is_id, "pid": am._int(1),
                "pid_started": _some_text, "role": am._is_role, "seq": am._int(1), "session": _some_text,
                "spec_sha256": am._opt(_is_sha)},
    "use_result": {"duration_ms": am._opt(am._int(0)), "execution": am._int(1), "exit_code": am._opt(am._int(-sys.maxsize)),
                   "grant_id": _is_grant, "outcome": am._one("done", "failed"),
                   "reason": am._opt(am._one("door_knows", *FAILED_REASONS)), "reference": am._opt(_some_text),
                   "written_by": am._one("run", "sync")},
    "revoked": {"grant_id": _is_grant, "reason": _any_text, "revoked_by": am._opt(am._is_role)}}


def _refuse(*rules: Tuple[bool, str]) -> None:
    for broken, why in rules:
        if broken:
            raise _Invalid(why)


def _check_fields(name: str, value: Any, checks: Mapping[str, Check]) -> None:
    _refuse((not isinstance(value, dict) or set(value) != set(checks), f"{name}: fields are not exactly right"))
    _refuse(*((not ok(value[key]), f"{name}: {key} is invalid") for key, ok in checks.items()))


def _check_proposal(value: Any) -> None:
    _check_fields("proposal", value, _PROPOSAL)
    action, items = value["action"], value["items"]
    for item in items:
        _check_fields("item", item, _ITEM[action])
    _refuse((len({item["id"] for item in items}) != len(items), "proposal: an item id is not unique"),
            (value["max_uses"] > sum(item.get("times", 1) for item in items), "proposal: max_uses is above what items allows"),
            (action == PLAN_TASK and value["holder_role"].split("/")[0] != value["project_id"],
             "proposal: holder_role is of another project"))


def _plain(value: Any) -> Any:
    """Lists and dicts of text and whole numbers; everything else, a boolean too, is refused."""
    if isinstance(value, Mapping):
        _refuse((any(type(key) is not str for key in value), "a key is not text"))
        return {key: _plain(one) for key, one in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(one) for one in value]
    _refuse((type(value) not in (str, int), "a value is not text, a whole number, a list or an object"))
    return value


def _encode(value: Any, errors: str = "strict") -> bytes:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return text.encode("utf-8", errors)


def _why(exc: Exception) -> str:
    return str(exc) if isinstance(exc, _Invalid) else type(exc).__name__


def canonical(value: object) -> bytes:
    """The canonical form of decision 1. An object must be a whole, valid proposal."""
    try:
        plain = _plain(value)
        if isinstance(plain, dict):
            _check_proposal(plain)
        return _encode(plain)
    except (ValueError, RecursionError) as exc:
        raise InputRefused("input_invalid", _why(exc)) from exc


def proposal_sha256(proposal: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical(proposal)).hexdigest()


def grant_id_for(project_id: str, point_id: str) -> str:
    return "G-" + hashlib.sha256(_encode([project_id, point_id], "surrogatepass")).hexdigest()[:16]


class _Folder:
    """The fold. ``feed`` raises before it changes anything."""

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        self.proposals: Dict[str, Proposal] = {}
        self.grants: Dict[str, Grant] = {}
        self.executions: Dict[Tuple[str, int], Execution] = {}
        self.used: Dict[str, Set[Tuple[str, int]]] = {}  # grant -> the (item, seq) of its claims
        self.first_ts: Optional[datetime] = None
        self.torn = False

    def feed(self, raw: bytes) -> None:
        line = json.loads(raw.decode("utf-8"))
        event = line.get("event") if isinstance(line, dict) else None
        _refuse((not isinstance(event, str) or event not in _FIELDS, "event is unknown"))
        _check_fields(event, line, {**_HEADER, **_FIELDS[event]})
        _refuse((_encode(line) != raw, "the line is not in the canonical form"),  # a double key ends here too
                (line["project_id"] != self.project_id, "the line is of another project"))
        getattr(self, "_" + event)({key: value for key, value in line.items() if key not in ("event", "schema")})
        self.first_ts = self.first_ts or am._parse_ts(line["ts"])

    def _proposed(self, line: Dict[str, Any]) -> None:
        body, sha = line["proposal"], line["proposal_sha256"]
        _check_proposal(body)
        _refuse((body["project_id"] != self.project_id, "the proposal is of another project"),
                (proposal_sha256(body) != sha, "the hash does not fit the proposal"),
                (sha in self.proposals, "proposed before"))
        items = tuple(MappingProxyType({k: tuple(v) if isinstance(v, list) else v for k, v in item.items()})
                      for item in body["items"])
        self.proposals[sha] = Proposal(**{**body, "items": items}, proposal_sha256=sha,
                                       proposed_by=line["proposed_by"], ts=line["ts"])

    def _granted(self, line: Dict[str, Any]) -> None:
        sha, gid = line["proposal_sha256"], line["grant_id"]
        _refuse((sha not in self.proposals, "no such proposal"),
                (gid != grant_id_for(self.project_id, line["point_id"]), "the grant id does not match the point"),
                (gid in self.grants or any(g.proposal_sha256 == sha for g in self.grants.values()), "granted before"))
        self.grants[gid], self.used[gid] = Grant(**line), set()

    def _revoked(self, line: Dict[str, Any]) -> None:
        grant = self._grant(line)
        _refuse((grant.revoked_at is not None, "revoked before"))
        self.grants[grant.grant_id] = replace(grant, revoked_at=line["ts"], revoked_by=line["revoked_by"],
                                              reason=line["reason"])

    def _claimed(self, line: Dict[str, Any]) -> None:
        grant = self._grant(line)
        proposal, used = self.proposals[grant.proposal_sha256], self.used[grant.grant_id]
        times = {item["id"]: item.get("times", 1) for item in proposal.items}  # a plan task has none: it counts once
        use = (line["item_id"], line["seq"])
        _refuse((grant.revoked_at is not None, "the grant is revoked"),
                (am._parse_ts(line["ts"]) >= am._parse_ts(proposal.expires_at), "the grant is expired"),
                (line["execution"] != len(used) + 1, "not the next execution number"),
                (line["execution"] > proposal.max_uses, "above max_uses"),
                (use[0] not in times or use[1] > times[use[0]], "the item or seq is not in items"),
                (use in used, "claimed before"),
                (line["role"] != proposal.holder_role, "the role is not holder_role"),
                ((line["spec_sha256"] is None) != (proposal.action == MEASUREMENT), "spec_sha256 does not fit"))
        self.executions[(grant.grant_id, line["execution"])] = Execution(**line)
        used.add(use)

    def _use_result(self, line: Dict[str, Any]) -> None:
        grant, key = self._grant(line), (line["grant_id"], line["execution"])
        _refuse((key not in self.executions, "no such claim"))
        claim = self.executions[key]
        reference = (f"dispatch:{claim.item_id}" if self.proposals[grant.proposal_sha256].action == PLAN_TASK
                     else f"{OUTPUT_DIR}/{key[0]}-{key[1]}.txt")
        _refuse((claim.outcome is not None, "it has a result before this one"),
                ((line["outcome"] == "done") != (line["reason"] in DONE_REASONS), "the reason does not fit"),
                (line["reference"] not in (None, reference), "the reference is not of this use"))
        names = ("outcome", "reason", "exit_code", "duration_ms", "reference", "written_by")
        self.executions[key] = replace(claim, result_ts=line["ts"], **{name: line[name] for name in names})

    def _grant(self, line: Mapping[str, Any]) -> Grant:
        _refuse((line["grant_id"] not in self.grants, "no such grant"))
        return self.grants[line["grant_id"]]

    def snapshot(self) -> Fold:
        return Fold(*(MappingProxyType(dict(m)) for m in (self.proposals, self.grants, self.executions)), self.first_ts)


def _fold(data: bytes, project_id: str) -> _Folder:
    """Fold the bytes of a ledger. A half last line counts only when it is a whole, valid line without its newline."""
    folder, number, lines = _Folder(project_id), 0, data.split(b"\n")
    folder.torn = bool(lines[-1])
    try:
        for number, raw in enumerate(lines if folder.torn else lines[:-1], 1):
            folder.feed(raw)
    except (ValueError, RecursionError) as exc:
        raise Refused("ledger_unreadable", f"line {number}: {_why(exc)}") from exc
    return folder
