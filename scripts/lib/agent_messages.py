"""The message ledger between agents (ADR-115, MSG-1, ledger part): ``messages.ndjson``, append-only, one JSON object per line.

``transact`` is the only writer: it folds, asks the caller for lines, validates and appends them under one
exclusive ``flock``. State always follows from the lines. The reader and the writer share one validation
(``_Folder.apply``), so nothing is written that the reader would call damaged.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Tuple

import config_registry

LEDGER, LOCK, SCHEMA = "messages.ndjson", "messages.ndjson.lock", "agent_message/1"
LOCK_WAIT_S, LINE_MAX, BODY_MAX = 10.0, 32768, 4096
STATES = ("new", "taken", "waiting", "done", "declined", "unknown")
OUTCOMES = frozenset({"waiting", "done", "declined", "unknown"})
RINGING = frozenset({"request", "blocker"})
# Decision 4, complete: (from, to) -> the causes that may make it and the side whose holder does it.
TRANSITIONS: Dict[Tuple[str, str], Tuple[FrozenSet[str], str]] = {
    ("new", "taken"): (frozenset({"ack"}), "to_role"),
    ("taken", "waiting"): (frozenset({"update"}), "to_role"),
    **{(a, b): (frozenset({"update"}), "to_role") for a in ("taken", "waiting") for b in ("done", "declined")},
    **{(a, "unknown"): (frozenset({"takeover", "release"}), "to_role") for a in ("taken", "waiting")},
    **{("unknown", b): (frozenset({"decision"}), "from_role") for b in ("new", "done", "declined")},
}
CORE_CODES = frozenset("""disabled sweep_stale msg_dir_refused config_invalid field_invalid secret_detected
    idempotency_conflict message_unknown already_taken transition_refused decision_missing roles_unavailable
    listener_unavailable policy_unavailable""".split())
ROLE_CODES = frozenset("""roles_invalid role_unknown session_unknown not_listener generation_stale
    account_not_allowed role_held run_id_refused decision_missing""".split())
SEND_CODES = frozenset("""role_unknown sender_unknown route_denied boundary_unreadable class_unknown private_refused
    class_not_enabled client_body client_ref_missing client_crosses_account account_crosses class_exceeds_role
    rate_limited""".split())
READ_CODES = frozenset("""reader_unknown not_party private_refused class_not_enabled client_crosses_account
    account_crosses class_exceeds_role boundary_unreadable provider_closed""".split())


class MessageError(Exception):
    """``code`` is a reason code of the contract or ""; ``detail`` never holds text of a message."""

    def __init__(self, code: str = "", detail: str = "") -> None:
        super().__init__(f"{code} {detail}".strip())
        self.code, self.detail = code, detail


class Refused(MessageError):
    """Refused with a reason code; no message line was written."""


class LedgerUnwritable(MessageError):
    """The ledger could not be locked or written: no success and no ring."""


class LedgerUnreadable(MessageError):
    """The ledger could not be read; nothing may be assumed about its messages."""


def _rx(pattern: str) -> Callable[[Any], bool]:
    compiled = re.compile(pattern)
    return lambda v: isinstance(v, str) and compiled.fullmatch(v) is not None


def _one(*allowed: str) -> Callable[[Any], bool]:
    return lambda v: isinstance(v, str) and v in allowed


def _text(limit: int, low: int = 1) -> Callable[[Any], bool]:
    def ok(value: Any) -> bool:
        try:
            return isinstance(value, str) and low <= len(value.encode("utf-8")) <= limit
        except UnicodeEncodeError:  # vnx-silent-except: a lone surrogate is no UTF-8 text, so the field is invalid
            return False
    return ok


def _opt(check: Callable[[Any], bool]) -> Callable[[Any], bool]:
    return lambda v: v is None or check(v)


def _int(low: int, high: Optional[int] = None) -> Callable[[Any], bool]:
    return lambda v: type(v) is int and v >= low and (high is None or v <= high)


def _parse_ts(value: Any) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _is_ts(value: Any) -> bool:
    try:
        return bool(_parse_ts(value))
    except (ValueError, TypeError):  # vnx-silent-except: malformed is an invalid field, which damages the line
        return False


_PROJECT, _MID, _EID = r"[a-z][a-z0-9-]{1,31}", r"M-[0-9a-f]{16}", r"E-[0-9a-f]{16}"
_is_project, _is_role, _is_mid = _rx(_PROJECT), _rx(_PROJECT + r"/[a-z][a-z0-9-]{0,31}"), _rx(_MID)
_is_about, _is_decision = _rx(_EID + r"|line:[1-9][0-9]*"), _rx(r"B-[0-9]{8}-[0-9a-f]{8}")
_is_account = _one("vnx", "sm", "unknown")
_is_harness = _one("claude_code", "codex", "deepseek_harness", "unknown")
_null, _session = (lambda v: v is None), _text(200)
FIELDS: Dict[str, Dict[str, Callable[[Any], bool]]] = {
    "sent": {"project_id": _is_project, "from_role": _is_role, "to_role": _is_role, "from_session": _session,
             "from_account": _is_account, "from_harness": _is_harness, "generation": _int(1),
             "idempotency_key": _rx(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"), "kind": _one("request", "blocker", "info"),
             "data_class": _one("public", "own", "client", "private"), "body": _text(BODY_MAX, 0),
             "ref": _opt(_text(512)), "reply_to": _opt(_is_mid)},
    "transition": {"project_id": _is_project, "from": _one(*STATES), "to": _one(*STATES), "by_role": _is_role,
                   "session": _session, "generation": _int(1), "note": _opt(_text(1024)),
                   "cause": _one("ack", "update", "takeover", "release", "decision"), "decision": _opt(_is_decision)},
    "outcome_seen": {"project_id": _is_project, "about": _is_about, "by_role": _is_role, "session": _session,
                     "generation": _int(1)},
    "listener": {"project_id": _is_project, "role": _is_role, "session": _session, "harness": _is_harness,
                 "action": _one("registered", "renewed", "taken_over", "released"), "account": _is_account,
                 "pid": _opt(_int(1)), "pid_started": _opt(_text(200)), "generation": _int(1),
                 "run_id": _opt(_text(200)), "decision": _opt(_is_decision)},
    "ring_claimed": {"project_id": _is_project, "about": _is_about, "target_role": _is_role, "attempt": _int(1, 3)},
    "ring": {"project_id": _is_project, "claim": _rx(_EID), "outcome": _one("failed", "unverified"),
             "detail": _one("none", "command_failed", "command_missing", "timeout", "bell_unwritable", "listener_gone")},
    "report": {"project_id": _is_project, "reason": _one("no_ack", "unknown", "stale"), "occurrence": _int(1),
               "point_ref": _text(64)},
    "refused": {"project_id": _opt(_is_project), "command": _one("send", "ack", "update", "listen", "release"),
                "reason": _one(*(CORE_CODES | ROLE_CODES | SEND_CODES | READ_CODES)),
                "from_role": _opt(_is_role), "to_role": _opt(_is_role)},
    "sweep": {"project_id": _null, "runner": _opt(_text(64)), "rung": _int(0), "reported": _int(0)},
    "switch": {"project_id": _null, "state": _one("on", "off")},
}
_HEADER = {"schema": _one(SCHEMA), "event_id": _rx(_EID), "ts": _is_ts}
_NO_MESSAGE = frozenset({"listener", "sweep", "switch"})
_ACTOR = {"sent": "from_role", "transition": "by_role", "outcome_seen": "by_role", "listener": "role"}
# What a damaged line still says about itself: message_id is always the first key and event the second.
_HEAD = re.compile(r'\s*\{\s*"message_id"\s*:\s*(?:(null)|"(' + _MID + r')")(?:\s*,\s*"event"\s*:\s*"([a-z_]+)")?')


@dataclass(frozen=True)
class Message:
    """The ``sent`` line plus what the fold knows. When that line is lost every ``sent`` field is None."""
    message_id: str
    event: Optional[str] = None
    schema: Optional[str] = None
    event_id: Optional[str] = None
    ts: Optional[str] = None
    project_id: Optional[str] = None
    from_role: Optional[str] = None
    to_role: Optional[str] = None
    from_session: Optional[str] = None
    from_account: Optional[str] = None
    from_harness: Optional[str] = None
    generation: Optional[int] = None
    idempotency_key: Optional[str] = None
    kind: Optional[str] = None
    data_class: Optional[str] = None
    body: Optional[str] = None
    ref: Optional[str] = None
    reply_to: Optional[str] = None
    state: str = "unknown"
    state_about: str = ""  # event_id of the line that made the state, or line:<number> of a damaged one
    occurrences: Mapping[str, int] = field(default_factory=dict)  # state -> how often the message got there
    outcomes_unseen: Tuple[str, ...] = ()  # the abouts the sender did not confirm yet


@dataclass(frozen=True)
class Listener:
    message_id: None
    event: str
    schema: str
    event_id: str
    ts: str
    project_id: str
    role: str
    action: str
    session: str
    harness: str
    account: str
    pid: Optional[int]
    pid_started: Optional[str]
    generation: int
    run_id: Optional[str]
    decision: Optional[str]


@dataclass(frozen=True)
class Fold:
    messages: Mapping[str, Message] = field(default_factory=dict)
    listeners: Mapping[str, Listener] = field(default_factory=dict)
    last_line: Mapping[str, Listener] = field(default_factory=dict)
    run_ids: FrozenSet[str] = frozenset()
    claims: Mapping[Tuple[str, str, int], str] = field(default_factory=dict)
    rings: Mapping[str, str] = field(default_factory=dict)  # claim event_id -> failed, unverified or rung
    reports: FrozenSet[Tuple[str, str, int]] = frozenset()
    last_runner_sweep: Optional[datetime] = None
    switched_on: bool = False
    damaged: Tuple[Tuple[int, Optional[str]], ...] = ()
    line_count: int = 0


def message_id_for(from_role: str, key: str) -> str:
    text = json.dumps([from_role, key], separators=(",", ":"), ensure_ascii=False)
    return "M-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _check_shape(line: Any) -> None:
    """Raise Refused(field_invalid) unless ``line`` is exactly one line of the contract."""
    event = line.get("event") if isinstance(line, dict) else None
    if not isinstance(event, str) or event not in FIELDS:
        raise Refused("field_invalid", "event is unknown")
    checks = {**_HEADER, **FIELDS[event]}
    if list(line)[:2] != ["message_id", "event"] or set(line) != {"message_id", "event", *checks}:
        raise Refused("field_invalid", f"{event}: fields are not exactly those of the contract")
    mid = line["message_id"]
    bad = [name for name, ok in checks.items() if not ok(line[name])]
    if (mid is not None) if event in _NO_MESSAGE else not (_is_mid(mid) or (mid is None and event == "refused")):
        bad.append("message_id")
    actor = line.get(_ACTOR.get(event, ""))
    if not bad and actor is not None and actor.split("/")[0] != line["project_id"]:
        bad.append("project_id")
    if not bad and event == "sent" and mid != message_id_for(line["from_role"], line["idempotency_key"]):
        bad.append("message_id")
    if not bad and event == "report" and line["point_ref"] != f"msg:{mid}:{line['reason']}":
        bad.append("point_ref")
    if bad:
        raise Refused("field_invalid", f"{event}: {bad[0]} is invalid")


def _check_transition(message: Optional[Message], line: Mapping[str, Any]) -> None:
    if message is None or message.from_role is None:
        raise Refused("transition_refused", "the message or its sent line is not in the ledger")
    causes, side = TRANSITIONS.get((line["from"], line["to"]), (frozenset(), "to_role"))
    if (message.state != line["from"] or line["cause"] not in causes or line["by_role"] != getattr(message, side)
            or (message.kind == "info" and line["cause"] not in ("ack", "decision"))):
        raise Refused("transition_refused", f"{message.state} to {line['to']} is not in the table for this role and kind")
    if line["cause"] == "decision" and line["decision"] is None:
        raise Refused("decision_missing", "a message leaves unknown only with --decision <id>")
    if line["cause"] in ("ack", "update") and line["decision"] is not None:
        raise Refused("field_invalid", "a decision belongs only to a message that is unknown")


class _Folder:
    """The fold itself. ``apply`` raises before it changes anything; ``feed`` turns that into damage."""

    def __init__(self) -> None:
        self.messages: Dict[str, Message] = {}
        self.listeners: Dict[str, Listener] = {}
        self.last_line: Dict[str, Listener] = {}
        self.run_ids, self.reports, self.confirmed = set(), set(), set()
        self.claims: Dict[Tuple[str, str, int], str] = {}
        self.rings: Dict[str, str] = {}
        self.history: Dict[str, List[dict]] = {}
        self.sweep: Optional[datetime] = None
        self.on, self.count, self.torn = False, 0, False
        self.damaged: List[Tuple[int, Optional[str]]] = []

    def feed(self, raw: bytes) -> None:
        try:
            if len(raw) >= LINE_MAX:
                raise ValueError("line too long")
            self.apply(json.loads(raw.decode("utf-8")))
        except (ValueError, RecursionError, Refused):  # vnx-silent-except: counted in ``damaged``, status exits 5
            self.count += 1
            self._damage(raw.decode("utf-8", "replace"))

    def _damage(self, text: str) -> None:
        head = _HEAD.match(text)
        null, mid, event = head.groups() if head else (None, None, None)
        about = f"line:{self.count}"
        self.damaged.append((self.count, mid))
        if mid:
            hit = [mid]
        else:  # no readable id: the lost line may have been a ``taken``, so nothing stays executable
            hit = [] if null else [m.message_id for m in self.messages.values() if m.state == "new"]
        for one in hit:
            message = self.messages.setdefault(one, Message(one, state=""))
            if message.state != "unknown":
                self._arrive(message, "unknown", about)
        if event is None or event not in FIELDS or event == "listener":
            self.listeners.clear()

    def _arrive(self, message: Message, state: str, about: str) -> None:
        unseen = message.outcomes_unseen
        if message.kind in RINGING and state in OUTCOMES:
            unseen += (about,)
        seen = {**message.occurrences, state: message.occurrences.get(state, 0) + 1}
        self.messages[message.message_id] = replace(message, state=state, state_about=about, outcomes_unseen=unseen,
                                                    occurrences=MappingProxyType(seen))

    def apply(self, line: Any) -> None:
        _check_shape(line)
        event, mid, number = line["event"], line["message_id"], self.count + 1
        message = self.messages.get(mid)
        if event == "sent":
            if message is not None:
                raise Refused("transition_refused", "the message exists")
            self._arrive(Message(**line), "new", line["event_id"])
        elif event == "transition":
            _check_transition(message, line)
            if line["cause"] == "ack":
                self.confirmed.add((mid, message.state_about))
            self._arrive(message, line["to"], line["event_id"])
            self.history.setdefault(mid, []).append(line)
        elif event == "outcome_seen":
            if message is None or message.from_role not in (None, line["by_role"]):
                raise Refused("field_invalid", "outcome_seen: by_role is not the sender")
            if line["about"] in message.outcomes_unseen:  # any other about confirms no ring
                self.confirmed.add((mid, line["about"]))
            self.messages[mid] = replace(message, outcomes_unseen=tuple(
                a for a in message.outcomes_unseen if a != line["about"]))
        elif event == "listener":
            if line["generation"] != number:
                raise Refused("field_invalid", "listener: generation is not the line number")
            self._listen(Listener(**line))
        else:
            self._apply_other(event, line)
        self.count = number

    def _listen(self, listener: Listener) -> None:
        self.last_line[listener.role] = listener
        if listener.run_id is not None:
            self.run_ids.add(listener.run_id)
        if listener.action == "released":
            self.listeners.pop(listener.role, None)
        else:
            self.listeners[listener.role] = listener

    def _apply_other(self, event: str, line: Mapping[str, Any]) -> None:
        if event == "ring_claimed":
            self.claims.setdefault((line["message_id"], line["about"], line["attempt"]), line["event_id"])
        elif event == "ring":
            self.rings[line["claim"]] = line["outcome"]
        elif event == "report":
            self.reports.add((line["message_id"], line["reason"], line["occurrence"]))
        elif event == "sweep" and line["runner"] is not None:
            self.sweep = _parse_ts(line["ts"])
        elif event == "switch":
            self.on = line["state"] == "on"

    def snapshot(self) -> Fold:
        heard = {claim: key[:2] for key, claim in self.claims.items()}
        rings = {claim: "rung" if outcome == "unverified" and heard.get(claim) in self.confirmed else outcome
                 for claim, outcome in self.rings.items()}
        views = [MappingProxyType(dict(m)) for m in (self.messages, self.listeners, self.last_line)]
        return Fold(*views, frozenset(self.run_ids), MappingProxyType(dict(self.claims)), MappingProxyType(rings),
                    frozenset(self.reports), self.sweep, self.on, tuple(self.damaged), self.count)


def _setting(key: str) -> Optional[str]:
    """The registry's value; None when the key is not registered and not set. Never a guess on an error."""
    try:
        value, source = config_registry.resolve_with_source(key, strict_resolver=True)
    except ValueError as exc:
        raise Refused("config_invalid", key) from exc
    if source in config_registry.ERROR_SOURCES:
        raise Refused("config_invalid", f"{key}: {source}")
    return value


def msg_dir() -> Path:
    """Where the ledger lives: below ``~/.vnx-data`` with a first component that starts with an underscore."""
    raw = (_setting("VNX_MSG_DIR") or "").strip()
    try:
        root = Path(os.path.realpath(Path.home() / ".vnx-data"))
        path = Path(raw).expanduser() if raw else root / "_messages"
        inside = Path(os.path.realpath(path)).relative_to(root).parts if path.is_absolute() else ()
    except (ValueError, RuntimeError, OSError) as exc:
        raise Refused("msg_dir_refused", "VNX_MSG_DIR is not below ~/.vnx-data") from exc
    if not inside or not inside[0].startswith("_"):
        raise Refused("msg_dir_refused", "VNX_MSG_DIR must be ~/.vnx-data/_<name>")
    return root.joinpath(*inside)


def _own_file(fd: int, name: str) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError(f"{name} is not a regular file of this user")


@contextmanager
def _locked(directory: Path, mode: int) -> Iterator[None]:
    """Hold the lock file; raises OSError when it cannot be taken within LOCK_WAIT_S."""
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError("the message directory is not a directory of this user")
    fd = os.open(directory / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _own_file(fd, LOCK)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("the ledger stayed locked") from None
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)  # drops the lock


def _load(directory: Path) -> _Folder:
    """Fold the ledger; the caller holds the lock. No file is an empty ledger, a refused read never is."""
    folder = _Folder()
    try:
        fd = os.open(directory / LEDGER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return folder
    except OSError as exc:
        raise LedgerUnreadable("", f"{directory / LEDGER}: {type(exc).__name__}") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            _own_file(handle.fileno(), LEDGER)
            data = handle.read()
    except OSError as exc:
        raise LedgerUnreadable("", f"{directory / LEDGER}: {exc}") from exc
    lines = data.split(b"\n")
    folder.torn = bool(lines[-1])
    for raw in lines if folder.torn else lines[:-1]:
        folder.feed(raw)
    return folder


def _read(directory: Path) -> _Folder:
    if not os.path.lexists(directory):
        return _Folder()
    try:
        with _locked(Path(directory), fcntl.LOCK_SH):
            return _load(Path(directory))
    except OSError as exc:
        raise LedgerUnreadable("", f"{directory}: {exc}") from exc


def read_fold(directory: Path) -> Fold:
    return _read(directory).snapshot()


def _append(directory: Path, payload: bytes) -> None:
    """One O_APPEND write, continued after a short one, then fsync. What stays behind on an error is a torn line."""
    fd = os.open(directory / LEDGER, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _own_file(fd, LEDGER)
        os.fchmod(fd, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("the write made no progress")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    parent = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _complete(line: Mapping[str, Any], stamp: str) -> Dict[str, Any]:
    """Add what ``transact`` owns and put the keys in the order of the contract."""
    if {"schema", "event_id", "ts"} & set(line):
        raise Refused("field_invalid", "schema, event_id and ts are written by transact")
    event = line.get("event")
    head = {"message_id": line.get("message_id"), "event": event, "schema": SCHEMA,
            "event_id": "E-" + secrets.token_hex(8), "ts": stamp}
    order = [n for n in (FIELDS.get(event, ()) if isinstance(event, str) else ()) if n in line]
    return {**head, **{n: line[n] for n in order}, **{n: v for n, v in line.items() if n not in head}}


def transact(directory: Path, build: Callable[[Fold], Sequence[Mapping]], *,
             now: datetime) -> Tuple[Fold, Tuple[dict, ...]]:
    """Fold, build, validate, append and fsync under one lock. Returns the fold AFTER the append and the lines."""
    if now.tzinfo is None:
        raise ValueError("now needs a timezone")
    directory, stamp = Path(directory), now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _locked(directory, fcntl.LOCK_EX):
            os.chmod(directory, 0o700)
            folder = _load(directory)
            try:
                lines = tuple(_complete(line, stamp) for line in build(folder.snapshot()))
            except OSError as exc:  # of a lookup inside build, not of the ledger
                raise MessageError("", f"build failed: {type(exc).__name__}") from exc
            payload = b"\n" if folder.torn else b""
            for line in lines:
                folder.apply(line)
                raw = json.dumps(line, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
                if len(raw) >= LINE_MAX:
                    raise Refused("field_invalid", "the line is too long")
                payload += raw + b"\n"
            if lines:
                _append(directory, payload)
            return folder.snapshot(), lines
    except OSError as exc:
        raise LedgerUnwritable("", f"{directory}: {exc}") from exc


def claim_ring(directory: Path, message_id: str, about: str, attempt: int, target_role: str, *,
               now: datetime) -> Optional[str]:
    """Claim one attempt before ringing. None: another ringer claimed it, so this one skips."""
    def build(fold: Fold) -> List[dict]:
        message = fold.messages.get(message_id)
        if message is None or message.project_id is None:
            raise Refused("message_unknown")
        if (message_id, about, attempt) in fold.claims:
            return []
        if about in message.outcomes_unseen and attempt != 1:
            raise Refused("field_invalid", "an outcome rings once")
        return [{"message_id": message_id, "event": "ring_claimed", "project_id": message.project_id, "about": about,
                 "target_role": target_role, "attempt": attempt}]
    lines = transact(directory, build, now=now)[1]
    return lines[0]["event_id"] if lines else None


def record_ring(directory: Path, message_id: str, claim: str, outcome: str, detail: str, *, now: datetime) -> None:
    def build(fold: Fold) -> List[dict]:
        if claim not in [c for key, c in fold.claims.items() if key[0] == message_id]:
            raise Refused("field_invalid", "ring: no such claim")
        return [{"message_id": message_id, "event": "ring", "project_id": fold.messages[message_id].project_id,
                 "claim": claim, "outcome": outcome, "detail": detail}]
    transact(directory, build, now=now)
