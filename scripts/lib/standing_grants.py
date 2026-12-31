"""The standing grants ledger (ADR-116, SG-1): ``standing_grants.ndjson``, append-only, one canonical JSON object per line.

``_transact`` is the only writer; it checks a line as the reader does (``_Folder.feed``) before it writes it.
One line that does not fit makes the whole ledger ``ledger_unreadable``: the lost line may have been a revocation.
This module checks the shape of an item, not which program or path it names.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import actor_class
import agent_message_roles as roles
import agent_messages as am
import agent_skill_materialize as skills
import config_registry
import config_store_db
import operator_queue as oq
import secret_patterns
import standing_grant_scope as scope

LEDGER, LOCK = "standing_grants.ndjson", "standing_grants.ndjson.lock"
LOCK_WAIT_S, QUESTION_MAX = 10.0, 200
TIMEOUT_MAX_S, DAYS = 600, ("VNX_STANDING_GRANTS_DEFAULT_DAYS", "VNX_STANDING_GRANTS_MAX_DAYS")
START_DOUBT_S = 60  # `ps` and the clock may differ this much on the start of one process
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
    MEASUREMENT: {"id": _is_id, "times": am._int(1), "timeout_s": am._int(1, TIMEOUT_MAX_S),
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


def question(proposal: Proposal) -> str:
    text = (f"Standing grant: may {proposal.holder_role} do {proposal.action} on {proposal.scope_ref}, "
            f"{len(proposal.items)} items, until {proposal.expires_at}, at most {proposal.max_uses} uses?")
    if len(text) > QUESTION_MAX:
        raise InputRefused("input_invalid", f"the question is longer than {QUESTION_MAX} characters")
    return text


def copy_block(proposal_sha256: str) -> str:
    return f"grant {proposal_sha256[:12]} accept"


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


def _open_own(path: Path, flags: int) -> int:
    """Open a regular file of this user; a symlink or a foreign file is ``ledger_unreadable``."""
    why = f"{path.name} is not a regular file of this user"
    if path.is_symlink():
        raise Refused("ledger_unreadable", why)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        os.close(fd)
        raise Refused("ledger_unreadable", why)
    return fd


def _lock(state_dir: Path, mode: int) -> int:
    """The held lock file; closing it drops the lock. OSError when it cannot be taken within LOCK_WAIT_S."""
    path, deadline = state_dir / LOCK, time.monotonic() + LOCK_WAIT_S
    while True:
        fd, held = _open_own(path, os.O_RDWR | os.O_CREAT), False  # opened on every try: the file may be replaced
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            held = os.path.samestat(os.fstat(fd), os.lstat(path))
        except BlockingIOError:
            pass  # held by another; the deadline below ends the wait with an error
        finally:
            if not held:
                os.close(fd)
        if held:
            return fd
        if time.monotonic() >= deadline:
            raise TimeoutError("the ledger stayed locked")
        time.sleep(0.02)


def _load(state_dir: Path, project_id: str) -> _Folder:
    """Fold the ledger; the caller holds the lock. Only a file that is not there is an empty ledger."""
    try:
        with os.fdopen(_open_own(state_dir / LEDGER, os.O_RDONLY), "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return _Folder(project_id)
    except OSError as exc:
        raise Refused("ledger_unreadable", f"{LEDGER}: {type(exc).__name__}") from exc
    return _fold(data, project_id)


def read_fold(state_dir: Path, project_id: str) -> Fold:
    """The state under a shared lock; ``Refused(ledger_unreadable)`` on any doubt. No file is an empty Fold."""
    state_dir = Path(state_dir)
    try:
        try:
            os.stat(state_dir)
        except FileNotFoundError:
            return Fold()
        fd = _lock(state_dir, fcntl.LOCK_SH)
    except OSError as exc:
        raise Refused("ledger_unreadable", f"{LOCK}: {type(exc).__name__}") from exc
    try:
        return _load(state_dir, project_id).snapshot()
    finally:
        os.close(fd)


def is_revoked(state_dir: Path, project_id: str, grant_id: str) -> bool:
    """False only for a grant that stands in the ledger; an id that is not there is ``Refused(unknown_grant)``."""
    grant = read_fold(state_dir, project_id).grants.get(grant_id)
    if grant is None:
        raise Refused("unknown_grant")
    return grant.revoked_at is not None


def _append(state_dir: Path, payload: bytes) -> None:
    """One O_APPEND write, continued after a short one, then fsync of the file and the directory."""
    fd = _open_own(state_dir / LEDGER, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("the write made no progress")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    parent = os.open(state_dir, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _later(now: datetime, since: float) -> datetime:  # `now` was read at `since` on the monotonic clock
    return now.astimezone(timezone.utc) + timedelta(seconds=time.monotonic() - since)


def _transact(state_dir: Path, project_id: str, build: Callable[[Fold], Optional[Mapping[str, Any]]], *,
              now: datetime, since: Optional[float] = None) -> Tuple[Fold, Optional[Dict[str, Any]]]:
    """The one writer: fold, build, validate and append one line under the exclusive lock.

    The line gets the time at which the lock is held: ``now`` was read at ``since``, by default the start of this call.
    ``build`` gives ``event`` and its own fields, or None to write nothing. Returns the fold after it and the line."""
    if now.tzinfo is None:
        raise ValueError("now needs a timezone")
    state_dir, since = Path(state_dir), time.monotonic() if since is None else since
    try:
        fd = _lock(state_dir, fcntl.LOCK_EX)
    except OSError as exc:
        raise LedgerUnwritable("ledger_unwritable", f"{LOCK}: {type(exc).__name__}") from exc
    try:
        stamp = _later(now, since).strftime("%Y-%m-%dT%H:%M:%SZ")
        folder = _load(state_dir, project_id)
        built = build(folder.snapshot())
        if built is None:
            return folder.snapshot(), None
        line = {**built, "schema": SCHEMA, "project_id": project_id, "ts": stamp}
        try:
            raw = _encode(line)
            folder.feed(raw)
        except (TypeError, ValueError, RecursionError) as exc:
            raise InputRefused("input_invalid", _why(exc)) from exc
        try:
            if not os.path.samestat(os.fstat(fd), os.lstat(state_dir / LOCK)):
                raise OSError("the lock file was replaced")
            _append(state_dir, b"\n" * folder.torn + raw + b"\n")
        except OSError as exc:
            raise LedgerUnwritable("ledger_unwritable", f"{LEDGER}: {type(exc).__name__}") from exc
        return folder.snapshot(), line
    finally:
        os.close(fd)


_GRANT_REF = am._rx(r"grant:[0-9a-f]{64}")
_is_days = am._rx(r"[1-9][0-9]{0,8}")


def _masked(text: Any) -> str:
    """The text as it may be stored; a fixed text when it cannot be masked or is no UTF-8."""
    try:
        return secret_patterns.mask(text).encode("utf-8").decode("utf-8")
    except Exception:  # vnx-silent-except: the fixed text shows the failure; it may not stop a revocation (ADR-116, 8)
        return "the text could not be masked"


def _inbox(state_dir: Path, project_id: str, value: str, name: str = "point_id") -> List[Tuple[Dict[str, Any], datetime]]:
    """The inbox lines of one point in file order, each with its time in UTC. Any doubt is ``ledger_unreadable``."""
    try:
        return [(line, oq.parse_ts(line["ts"]).astimezone(timezone.utc))
                for line in oq.read_lines(project_id, state_dir=state_dir) if line.get(name) == value]
    except Exception as exc:  # its text can hold a path, so only the type goes on
        raise Refused("ledger_unreadable", f"inbox: {type(exc).__name__}") from None


def _granted_fields(fold: Fold, lines: List[Tuple[Dict[str, Any], datetime]], now: datetime) -> Dict[str, Any]:
    """What the answer on this point grants; raises the first refusal of decision 1 that applies."""
    start = next((at for at, (line, _) in enumerate(lines) if line["kind"] == "opened"), None)
    point = {} if start is None else lines[start][0]
    known = point.get("bron") == 2 and point.get("revisie") == 1 and _GRANT_REF(point.get("ref"))
    proposal = fold.proposals.get(point["ref"].partition(":")[2]) if known else None  # the fold checked its hash
    if proposal is None:
        raise InputRefused("point_unknown")
    block = copy_block(proposal.proposal_sha256)
    if point.get("vraag") != question(proposal) or point.get("kopieerblok") != block:
        raise InputRefused("question_differs")
    answers = [at for at, (line, _) in enumerate(lines) if line["kind"] == "answer"]
    if not answers:
        raise InputRefused("not_answered")
    answer, answered = lines[answers[0]]
    if len(answers) != 1 or answer["citaat"] != block:
        raise InputRefused("answer_differs")
    if not any(line["kind"] == "presented" and line["kanaal"] != "cli" and shown < answered
               for line, shown in lines[start:answers[0]]):
        raise InputRefused("not_presented")
    if now >= am._parse_ts(proposal.expires_at):
        raise Refused("expired")
    return {"proposal_sha256": proposal.proposal_sha256, "answered_at": answered.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "recorded_by": _masked(answer["vastgelegd_door"])}


def _setting(key: str, project_id: str, state_dir: Path, wait_s: float = 5.0) -> Optional[str]:  # row or default only: a process sets env (ADR-116 d.9)
    try:
        value, source = config_registry.resolve_with_source(
            key, project_id, config_store_db.make_db_resolver(lambda _pid: state_dir, raise_on_error=True, wait_s=wait_s),
            strict_resolver=True, layers=("project_config", "default"))
        return None if source.endswith("_error") else value
    except Exception:  # vnx-silent-except: None is off for the switch and config_invalid for a number
        return None


def enabled(project_id: str, state_dir: Path) -> bool:  # True only for the exact text `1`; every doubt is False.
    return _setting("VNX_STANDING_GRANTS_ENABLED", project_id, state_dir) == "1"


def caller(cwd: Path) -> Tuple[str, str]:  # (role, session) when this session is the listener of the role of `cwd`.
    try:
        role, session = roles.role_for(cwd, roles.load_roles()).role, roles.current_session()
        _refuse((session.harness == "codex", "a role that is opened for Codex is opened for messages only"))
        return role, roles.current_listener(am.read_fold(am.msg_dir()), role, session).session
    except Exception:  # its text can hold a path or a role
        raise Refused("role_unknown") from None


def check_paths(root: Path, scope_ref: str, items: Sequence[Mapping[str, Any]]) -> None:  # decision 8, with the folder walk
    if (code := scope.path_refusal(root, scope_ref, items, timeout_s=TIMEOUT_MAX_S)) is not None:
        raise InputRefused(code)


def _whole_seconds(name: str, value: Any) -> datetime:  # The time in UTC without its fraction.
    try:
        _refuse((value.utcoffset() is None, "no timezone"))
        return value.astimezone(timezone.utc).replace(microsecond=0)
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise InputRefused("input_invalid", f"{name} is not a time with a timezone") from None


def _end(project_id: str, state_dir: Path, expires_at: Optional[datetime], now: datetime) -> str:
    try:  # a number that is left out makes the unpacking a ValueError
        standard, last = (now + timedelta(days=int(one)) for key in DAYS if _is_days(one := _setting(key, project_id, state_dir)))
        _refuse((standard > last, "the default is above the limit"))
    except (ValueError, OverflowError):
        raise InputRefused("config_invalid", " or ".join(DAYS)) from None
    end = standard if expires_at is None else _whole_seconds("expires_at", expires_at)
    if not now < end <= last:
        raise InputRefused("input_invalid", "expires_at is not after now, or too far ahead")
    return end.strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse_secrets(*texts: Any) -> None:
    try:
        found = [name for text in texts for name in secret_patterns.find(text)]
    except Exception:  # not text, or the check itself failed
        raise InputRefused("input_invalid", "a text could not be checked for secrets") from None
    if found:
        raise InputRefused("secret_detected", found[0])


def _scope_file(root: Path, scope_ref: str) -> Tuple[str, str]:  # (path below root, sha256); no absolute or `..`
    try:
        real = ((base := Path(root).resolve(strict=True)) / scope_ref).resolve(strict=True)
        _refuse((os.path.isabs(scope_ref) or ".." in scope_ref.split("/"), "not a path below the root"))
        data = skills._read_below_worktree(base, (below := real.relative_to(base)).parts)  # follows no link
        return below.as_posix(), hashlib.sha256(data).hexdigest()
    except Exception:  # the reader has its own error type; no text of any error goes on
        raise InputRefused("input_invalid", "scope_ref is not a readable file inside the project") from None


def propose(state_dir: Path, *, project_id: str, holder_role: str, action: str, scope_ref: str,
            items: Sequence[Mapping[str, Any]], max_uses: int, expires_at: Optional[datetime], root: Path, cwd: Path,
            now: datetime) -> Proposal:
    """Write one ``proposed`` line; the same proposal is returned as it stands. It opens no point in the inbox."""
    role, _ = caller(cwd)
    if (code := scope.items_refusal(action, items)) is not None:
        raise InputRefused(code)
    now = _whole_seconds("now", now)
    _refuse_secrets(project_id, holder_role, action, scope_ref, role,
                    *(text for item in items for text in (item["id"], *item.get("argv", ()))))
    end = _end(project_id, state_dir, expires_at, now)
    check_paths(root, scope_ref, items)
    real, digest = _scope_file(root, scope_ref)
    _refuse_secrets(real)  # a link can lead to another name
    body = json.loads(canonical({
        "schema": PROPOSAL_SCHEMA, "project_id": project_id, "holder_role": holder_role, "action": action, "items": items,
        "scope_ref": real, "scope_sha256": digest, "expires_at": end, "max_uses": max_uses}))
    sha = proposal_sha256(body)
    question(Proposal(**body, proposal_sha256=sha, proposed_by=role, ts=""))  # too long: refused before the write

    def build(fold: Fold) -> Optional[Dict[str, Any]]:
        if sha in fold.proposals:
            return None
        if _inbox(state_dir, project_id, f"grant:{sha}", "ref"):
            raise InputRefused("point_exists")
        return {"event": "proposed", "proposal": body, "proposal_sha256": sha, "proposed_by": role}

    return _transact(state_dir, project_id, build, now=now)[0].proposals[sha]


def accept(state_dir: Path, project_id: str, point_id: str, *, accepted_by: Optional[str], now: datetime) -> Grant:
    """The grant of an answered point, on the authority of that point alone; a grant that stands is returned as it is."""
    if not isinstance(point_id, str):
        raise InputRefused("point_unknown")
    grant_id = grant_id_for(project_id, point_id)

    def build(fold: Fold) -> Optional[Dict[str, Any]]:
        if grant_id in fold.grants:
            return None
        return {"event": "granted", "grant_id": grant_id, "point_id": point_id, "accepted_by": accepted_by,
                **_granted_fields(fold, _inbox(state_dir, project_id, point_id), now)}

    return _transact(state_dir, project_id, build, now=now)[0].grants[grant_id]


def _known_grant(fold: Fold, grant_id: Any) -> Grant:
    grant = fold.grants.get(grant_id) if isinstance(grant_id, str) else None
    if grant is None:
        raise Refused("unknown_grant")
    return grant


def revoke(state_dir: Path, project_id: str, grant_id: str, *, reason: str, revoked_by: Optional[str],
           now: datetime) -> Tuple[Grant, Tuple[Execution, ...]]:
    """Revoke once, for anyone and at any time; returns the grant and its claims without a result."""
    text = _masked(reason)

    def build(fold: Fold) -> Optional[Dict[str, Any]]:
        if _known_grant(fold, grant_id).revoked_at is not None:
            return None
        return {"event": "revoked", "grant_id": grant_id, "reason": text, "revoked_by": revoked_by}

    fold, _ = _transact(state_dir, project_id, build, now=now)
    return fold.grants[grant_id], tuple(one for one in fold.executions.values()
                                        if one.grant_id == grant_id and one.outcome is None)


def record_result(state_dir: Path, project_id: str, grant_id: str, execution: int, *, outcome: str,
                  reason: Optional[str], exit_code: Optional[int], duration_ms: Optional[int],
                  reference: Optional[str], written_by: str, now: datetime) -> Execution:
    """Write the result of one claim; a result that stands is returned and never replaced."""
    def build(fold: Fold) -> Optional[Dict[str, Any]]:
        _known_grant(fold, grant_id)
        claim = fold.executions.get((grant_id, execution)) if type(execution) is int else None  # True == 1
        if claim is not None and claim.outcome is not None:
            return None
        return {"event": "use_result", "grant_id": grant_id, "execution": execution, "outcome": outcome,
                "reason": reason, "exit_code": exit_code, "duration_ms": duration_ms, "reference": reference,
                "written_by": written_by}

    return _transact(state_dir, project_id, build, now=now)[0].executions[(grant_id, execution)]


def _asker(state_dir: Path, project_id: str, cwd: Path) -> Tuple[str, str]:
    if enabled(project_id, state_dir) is not True:
        raise Refused("disabled")
    return caller(cwd)


def _own_start() -> str:  # the start time of this process, in the text that `state_of` compares
    try:
        from dispatch_start import probe_process_started_at
        state, started = probe_process_started_at(os.getpid())
        _refuse((state != "alive" or not datetime.strptime(started, "%a %b %d %H:%M:%S %Y"), "no start time"))
        return started
    except Exception:  # its text can hold a path
        raise Refused("role_unknown") from None


def _find_use(fold: Fold, role: str, grant_id: Any, item_id: Any, seq: Any) -> Tuple[Grant, Proposal, Optional[Execution]]:
    """The grant, its proposal and the earlier claim of this use; the refusals 4 to 6 of decision 4."""
    grant = _known_grant(fold, grant_id)
    proposal = fold.proposals[grant.proposal_sha256]
    if proposal.action == PLAN_TASK and actor_class.derive() != actor_class.T0:  # decision 2
        raise Refused("role_unknown")
    if role != proposal.holder_role:
        raise Refused("wrong_role")
    times = {item["id"]: item.get("times", 1) for item in proposal.items}
    if type(item_id) is not str or type(seq) is not int or not 1 <= seq <= times.get(item_id, 0):  # True is no number
        raise Refused("item_not_in_scope")
    return grant, proposal, next((one for one in fold.executions.values()
                                  if (one.grant_id, one.item_id, one.seq) == (grant_id, item_id, seq)), None)


def _evidence_refusal(state_dir: Path, project_id: str, root: Path, proposal: Proposal, item_id: str) -> Optional[str]:
    """``scope_changed``, ``predecessor_open`` or None. ``assess`` is silent without its table; here that is a refusal."""
    code = "scope_changed"
    try:
        if _scope_file(root, proposal.scope_ref)[1] != proposal.scope_sha256:
            return code
        if proposal.action == MEASUREMENT:
            return None
        code = "predecessor_open"
        import deliverable_predecessor_gate as gate
        with closing(sqlite3.connect((state_dir.resolve() / "runtime_coordination.db").as_uri() + "?mode=ro", uri=True)) as conn:
            table = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'deliverable_dependencies'").fetchone()
        return code if table is None or any(one.hard is not False for one in gate.assess(item_id, project_id, state_dir)) else None
    except Exception:  # vnx-silent-except: the code is the refusal
        return code


def _staged_spec_sha256(state_dir: Path, project_id: str, item_id: str) -> str:
    """The hash of the spec that ``vnx dispatch <id>`` would take, under the door's own checks on its place."""
    try:
        import dispatch_cli as door
        import dispatch_id_use as use
        _refuse((use.row_state(state_dir, project_id, item_id) not in ("proposed", "ready"), "state"),
                (use.has_receipt(state_dir, item_id) is not False, "receipt"), (".." in item_id, "the door takes no such id"))
        path = (data := state_dir.resolve().parent) / "dispatches" / "pending" / item_id / "dispatch-spec.json"
        spec = json.loads(raw := path.read_bytes() if path.is_file() else b"")
        _refuse(((spec["project_id"], spec["dispatch_id"], spec["staging_id"]) != (project_id, item_id, item_id), "another spec"),
                (not _is_sha(spec["instruction_sha256"]), "the spec does not cover its instruction"),
                (door._check_pending_root_anchor_verdict(data) is not None, "pending root"),
                (door._check_staging_binding_verdict(path, Path(spec["instruction_file"]), data_dir=data,
                                                     staging_id=item_id) is not None, "binding"))
        return hashlib.sha256(raw).hexdigest()
    except Exception:  # its text can hold a path
        raise InputRefused("not_startable") from None


def claim(state_dir: Path, project_id: str, grant_id: str, item_id: str, seq: int, *, root: Path, cwd: Path, now: datetime) -> Execution:
    """Claim one use for this process, or return its earlier claim with ``fresh=False``. It starts nothing.

    ``now`` comes from the clock of this process, at the call: ``state_of`` compares it with the start time of the process.
    The walk runs before the lock, so a revocation never waits for it; under the lock every check runs again."""
    since, state_dir = time.monotonic(), Path(state_dir)
    (role, _), started = _asker(state_dir, project_id, cwd), _own_start()
    _, proposal, earlier = _find_use(read_fold(state_dir, project_id), role, grant_id, item_id, seq)
    if earlier is not None:
        return earlier
    _whole_seconds("now", now)
    walked = None
    try:
        check_paths(root, proposal.scope_ref, _plain(proposal.items))
    except Exception as exc:  # `build` raises the code at its place in the order; a check that broke is a refusal too
        walked = exc.code if isinstance(exc, InputRefused) else scope.RESTRICTED_PATH

    def build(fold: Fold) -> Optional[Dict[str, Any]]:
        role, session = _asker(state_dir, project_id, cwd)
        grant, proposal, earlier = _find_use(fold, role, grant_id, item_id, seq)
        if earlier is not None:
            return None
        used = sum(one.grant_id == grant_id for one in fold.executions.values())
        code = (walked or ("revoked" if grant.revoked_at is not None else None)
                or ("expired" if _later(now, since) >= am._parse_ts(proposal.expires_at) else None)
                or ("max_uses_reached" if used >= proposal.max_uses else None)
                or _evidence_refusal(state_dir, project_id, root, proposal, item_id))
        if code is not None:
            raise Refused(code)
        return {"event": "claimed", "execution": used + 1, "grant_id": grant_id, "item_id": item_id, "seq": seq,
                "pid": os.getpid(), "pid_started": started, "role": role, "session": session,
                "spec_sha256": _staged_spec_sha256(state_dir, project_id, item_id) if proposal.action == PLAN_TASK else None}

    fold, line = _transact(state_dir, project_id, build, now=now, since=since)
    return replace(_find_use(fold, role, grant_id, item_id, seq)[2], fresh=line is not None)


def _reused(execution: Execution, started: Optional[str]) -> bool:
    """Whether the live process began after the claim. Another text alone may be another TZ, so ``ts`` (UTC) decides."""
    if not started or started == execution.pid_started:
        return False
    time.tzset()  # the probe read the zone of this moment; a repeated hour counts as its first pass
    began = datetime.strptime(started, "%a %b %d %H:%M:%S %Y").timestamp()
    return began > am._parse_ts(execution.ts).timestamp() + START_DOUBT_S


def state_of(execution: Execution) -> str:
    """``done``, ``failed``, ``in_progress`` or ``unknown``; ``unknown`` only when the process is positively gone."""
    if execution.outcome in ("done", "failed"):
        return execution.outcome
    if type(execution.pid) is not int or execution.pid < 1:
        return "in_progress"  # the probe calls such a number dead, and that is no evidence
    try:
        from dispatch_start import probe_process_started_at
        state, started = probe_process_started_at(execution.pid)
        gone = state == "dead" or (state == "alive" and _reused(execution, started))
    except Exception:  # vnx-silent-except: a process that cannot be read counts as alive (ADR-116, decision 3)
        return "in_progress"
    return "unknown" if gone else "in_progress"
