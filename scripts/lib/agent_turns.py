"""The ledger of agent turns (ADR-121, part 1): ``turns.ndjson``, append-only, one JSON object per line.

A line holds pointers and never text. Every string field has a closed form (an enum, a time, a hash, an absolute
path, a role or a short id), so a sentence is refused by its shape. One table (``FIELDS``) serves the reader and the
writer. ``writer`` is the only way to write; a batch holds the turns and the new position in one line, so a crash
gives the same turns again and never a second one. What cannot be read raises; it is never an empty result.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, Callable, Dict, FrozenSet, Iterator, Mapping, Optional, Sequence, Set, Tuple

import agent_message_roles
from ndjson_io import TORN_TAIL_CLOSED, NdjsonCorruptionError
from vnx_paths import refuse_real_central_store_write_under_test_runner

LEDGER, LOCK, SCHEMA = "turns.ndjson", "turns.ndjson.lock", "agent_turn/1"
NOT_READ_CODES = ("adapter_absent", "file_gone", "file_unreadable", "format_unknown", "roles_unreadable")
NO_ROLE = "role_unknown"  # the name in a sweep line for a session without a role; a role always holds a "/"

Key = Tuple[str, str, str]  # harness, session_id, question_id
Check = Callable[[Any], bool]


class NotRead(Exception):
    """A session could not be read; ``code`` is one of ``NOT_READ_CODES``, never free text."""

    def __init__(self, code: str) -> None:
        if code not in NOT_READ_CODES:
            raise ValueError("not a code of NotRead")
        super().__init__(code)
        self.code = code


class Busy(Exception):
    """Another process holds the lock of the ledger."""


@dataclass(frozen=True)
class Ref:
    file: str
    line: int  # the first line of a file is 1
    sha256: str  # of the whole raw line without its newline


@dataclass(frozen=True)
class Position:
    """The place after the last complete line that was read; without arguments the start of a file."""
    offset: int = 0
    line: int = 0
    last_line_sha256: str = hashlib.sha256(b"").hexdigest()


@dataclass(frozen=True)
class Session:
    harness: str
    session_id: str
    file: Path
    cwd: Optional[Path]
    account: str


@dataclass(frozen=True)
class Turn:
    """The record ``agent_turn/1``. Times are UTC text as ``2026-01-31T09:00:00Z``, with or without a fraction."""
    harness: str
    session_id: str
    question_id: str
    account: str
    agent: Optional[str]
    project_id: Optional[str]
    asked_at: str
    answered_at: Optional[str]
    origin: str
    state: str
    question_ref: Ref
    answer_ref: Optional[Ref]

    @property
    def key(self) -> Key:
        return self.harness, self.session_id, self.question_id


@dataclass(frozen=True)
class Batch:
    turns: Tuple[Turn, ...]
    position: Position


@dataclass(frozen=True)
class Fold:
    turns: Mapping[Key, Turn]
    positions: Mapping[Tuple[str, str], Position]  # by harness and session_id
    seen: FrozenSet[Tuple[Key, str]]  # a turn and the hash of the answer that was seen
    last_read: Mapping[str, str]  # agent -> the time of the newest sweep that read it
    not_read: Mapping[str, str]  # agent -> the code, when the newest sweep that names it could not read it
    last_sweep: Optional[str]


def _rx(pattern: str) -> Check:
    compiled = re.compile(pattern)
    return lambda v: isinstance(v, str) and compiled.fullmatch(v) is not None


def _opt(check: Check) -> Check:
    return lambda v: v is None or check(v)


def _int(low: int) -> Check:
    return lambda v: type(v) is int and v >= low


def _record(**fields: Check) -> Check:
    return lambda v: isinstance(v, dict) and set(v) == set(fields) and all(ok(v[n]) for n, ok in fields.items())


def _list(check: Check) -> Check:
    return lambda v: isinstance(v, list) and all(map(check, v))


def _is_time(value: Any) -> bool:
    try:
        return _TIME(value) and bool(datetime.fromisoformat(value))
    except ValueError:  # vnx-silent-except: no such date is an invalid field, which refuses or damages the line
        return False


def _is_path(value: Any) -> bool:
    return (isinstance(value, str) and len(value) <= 4096 and value.isprintable() and os.path.isabs(value)
            and os.path.normpath(value) == value)


_ID, _ROLE = r"[A-Za-z0-9._:-]{1,128}", r"[a-z][a-z0-9-]{1,31}/[a-z][a-z0-9-]{0,31}"  # the role of agent_message_roles
_TIME = _rx(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z")
_is_id, _is_hash, _is_code = _rx(_ID), _rx(r"[0-9a-f]{64}"), _rx("|".join(NOT_READ_CODES))
_is_name = _rx(f"{_ROLE}|{_ID}")  # in a sweep line: an agent, NO_ROLE, or the short id of an adapter that is absent
_is_ref = _record(file=_is_path, line=_int(1), sha256=_is_hash)
_turn_fields = _record(
    question_id=_is_id, account=_rx("|".join((*agent_message_roles.ACCOUNTS, "unknown"))), agent=_opt(_rx(_ROLE)),
    project_id=_opt(_rx(r"[a-z][a-z0-9-]{1,31}")), asked_at=_is_time, answered_at=_opt(_is_time),
    origin=_rx("typed|automatic|worker|unknown"), state=_rx("answered|busy|waiting_for_operator|unknown"),
    question_ref=_is_ref, answer_ref=_opt(_is_ref))


def _is_turn(value: Any) -> bool:
    return (_turn_fields(value) and (value["answer_ref"] is None) == (value["answered_at"] is None)
            and (value["answer_ref"] is not None or value["state"] != "answered"))


FIELDS: Dict[str, Dict[str, Check]] = {
    "batch": {"harness": _is_id, "session_id": _is_id, "turns": _list(_is_turn),
              "position": _record(offset=_int(0), line=_int(0), last_line_sha256=_is_hash)},
    "seen": {"harness": _is_id, "session_id": _is_id, "question_id": _is_id, "sha256": _is_hash},
    "sweep": {"read": _list(_is_name),
              "not_read": lambda v: isinstance(v, dict) and all(_is_name(n) and _is_code(c) for n, c in v.items())},
}
_HEADER: Dict[str, Check] = {"schema": _rx(SCHEMA), "kind": _rx("|".join(FIELDS)), "ts": _is_time}


def _check(line: Any) -> None:
    """Raise ``ValueError`` when the line does not fit. The message names a field and never holds a value."""
    kind = line.get("kind") if isinstance(line, dict) else None
    fields = {**_HEADER, **(FIELDS[kind] if _HEADER["kind"](kind) else {})}
    if not isinstance(line, dict) or set(line) != set(fields):
        raise ValueError("not exactly the fields of a known kind of line")
    wrong = [name for name, ok in fields.items() if not ok(line[name])]
    if wrong:
        raise ValueError(f"no valid form in a {kind} line: {', '.join(wrong)}")
    if kind == "sweep" and set(line["read"]) & set(line["not_read"]):
        raise ValueError("a sweep line names the same agent as read and as not read")


class _State:
    """The fold while it is being built; ``apply`` takes only a line that passed ``_check``."""

    def __init__(self) -> None:
        self.turns, self.positions, self.seen = {}, {}, set()
        self.last_read, self.not_read, self.last_sweep = {}, {}, None

    def apply(self, line: Mapping[str, Any]) -> None:
        if line["kind"] == "sweep":
            self.last_sweep = line["ts"]
            for agent in line["read"]:
                self.last_read[agent] = line["ts"]
                self.not_read.pop(agent, None)
            self.not_read.update(line["not_read"])
            return
        session = (line["harness"], line["session_id"])
        if line["kind"] == "seen":
            self.seen.add(((*session, line["question_id"]), line["sha256"]))
            return
        for raw in line["turns"]:
            refs = {name: raw[name] and Ref(**raw[name]) for name in ("question_ref", "answer_ref")}
            self.turns[(*session, raw["question_id"])] = Turn(*session, **{**raw, **refs})
        self.positions[session] = Position(**line["position"])

    def snapshot(self) -> Fold:
        views = [MappingProxyType(dict(m)) for m in (self.turns, self.positions, self.last_read, self.not_read)]
        return Fold(views[0], views[1], frozenset(self.seen), views[2], views[3], self.last_sweep)


def _object(raw: bytes) -> Optional[dict]:
    """The JSON object on this line, or None when there is none."""
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # vnx-silent-except: None is damage for the reader, a fragment for the writer
        return None
    return value if isinstance(value, dict) else None


def _load(data: bytes, path: Path) -> _State:
    """Fold the complete lines. What stands after the last newline is a torn append and counts as absent, also when it
    parses; ``scan_ndjson_lines`` would give that line, and would skip a blank one."""
    state = _State()
    for number, raw in enumerate(data.split(b"\n")[:-1], 1):
        if not raw.endswith(TORN_TAIL_CLOSED):  # else the fragment of a crash, closed by a later writer
            try:
                _check(line := _object(raw))
            except ValueError as exc:
                raise NdjsonCorruptionError(path, number, str(exc)) from None
            state.apply(line)
    return state


def turns_dir() -> Path:
    """``~/.vnx-data/_agent_turns``, with the data root resolved as ``agent_messages.msg_dir`` does."""
    return Path(os.path.realpath(Path.home() / ".vnx-data")) / "_agent_turns"


@contextmanager
def _opened(name: Any, flags: int, folder: Optional[int] = None) -> Iterator[int]:
    """The descriptor of the folder, or of a file in it: no symlink, of the right kind and of this user."""
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=folder)
    try:
        info = os.fstat(fd)
        kind = stat.S_IFDIR if folder is None else stat.S_IFREG
        if stat.S_IFMT(info.st_mode) != kind or info.st_uid != os.geteuid():
            raise OSError("the turns folder or a file in it is not of the right kind or not of this user")
        yield fd
    finally:
        os.close(fd)


def read_fold(directory: Path) -> Fold:
    """The fold of the ledger. Only an absent folder or file is an empty fold; a ledger that cannot be read raises
    ``OSError``, and a damaged line ``NdjsonCorruptionError`` with its number and without its content."""
    try:
        with _opened(directory, os.O_RDONLY) as folder, _opened(LEDGER, os.O_RDONLY, folder) as fd:
            with open(fd, "rb", closefd=False) as handle:
                data = handle.read()
    except FileNotFoundError:
        data = b""
    return _load(data, Path(directory) / LEDGER).snapshot()


class Writer:
    """The holder of the lock. Made by ``writer`` and usable only inside its ``with`` block."""

    def __init__(self, fd: int, path: Path) -> None:
        self._fd, self._open = fd, True
        with open(fd, "rb", closefd=False) as handle:
            data = handle.read()
        tail = data[data.rfind(b"\n") + 1:]
        if tail:  # closed first, so a fragment never becomes damage in the middle and a whole line counts from now on
            closer = b"\n" if _object(tail) is not None else TORN_TAIL_CLOSED + b"\n"
            self._append(closer)
            data += closer
        self._state = _load(data, path)

    def _append(self, payload: bytes) -> None:
        """One write, continued after a short one, then fsync. After an error the tail is unknown: no more writes."""
        if not self._open:
            raise OSError("this writer is closed, or an earlier write of it failed")
        self._open = False
        while payload:
            written = os.write(self._fd, payload)
            if written <= 0:
                raise OSError("the write made no progress")
            payload = payload[written:]
        os.fsync(self._fd)
        self._open = True

    def _write(self, kind: str, now: datetime, **fields: Any) -> None:
        if now.tzinfo is None:
            raise ValueError("now needs a timezone")
        stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = {"schema": SCHEMA, "kind": kind, "ts": stamp, **fields}
        _check(line)
        self._append(json.dumps(line, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n")
        self._state.apply(line)

    def fold(self) -> Fold:
        return self._state.snapshot()

    def batch(self, session: Session, batch: Batch, *, now: datetime) -> None:
        """One line with the turns and the position; no line when the fold holds all of it already."""
        name, known = (session.harness, session.session_id), self._state
        if any((turn.harness, turn.session_id) != name for turn in batch.turns):
            raise ValueError("a turn of another session")
        if known.positions.get(name) == batch.position and all(known.turns.get(t.key) == t for t in batch.turns):
            return
        turns = [{n: v for n, v in asdict(turn).items() if n not in ("harness", "session_id")} for turn in batch.turns]
        self._write("batch", now, harness=name[0], session_id=name[1], position=asdict(batch.position), turns=turns)

    def seen(self, turn: Turn, *, now: datetime) -> None:
        if turn.answer_ref is None:
            raise ValueError("a turn without an answer cannot be seen")
        self._write("seen", now, harness=turn.harness, session_id=turn.session_id, question_id=turn.question_id,
                    sha256=turn.answer_ref.sha256)

    def sweep(self, read: Sequence[str], not_read: Mapping[str, str], *, now: datetime) -> None:
        self._write("sweep", now, read=list(read), not_read=dict(not_read))


def _lock(fd: int, wait_s: float) -> None:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise Busy("another process holds the lock of the turns ledger") from None
        time.sleep(0.02)


@contextmanager
def writer(directory: Path, *, wait_s: float) -> Iterator[Writer]:
    """The one writer of the ledger. ``Busy`` when the lock stays taken for ``wait_s`` seconds."""
    directory = Path(directory)
    refuse_real_central_store_write_under_test_runner(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _opened(directory, os.O_RDONLY) as folder, _opened(LOCK, os.O_RDWR | os.O_CREAT, folder) as lock:
        os.fchmod(folder, 0o700)
        os.fchmod(lock, 0o600)
        _lock(lock, wait_s)
        with _opened(LEDGER, os.O_RDWR | os.O_APPEND | os.O_CREAT, folder) as fd:
            os.fchmod(fd, 0o600)
            os.fsync(folder)  # a new ledger is in its folder before its first line
            held = Writer(fd, directory / LEDGER)
            try:
                yield held
            finally:
                held._open = False


def _registered_ids() -> Set[Any]:
    """The project ids in the registry of this machine. No file is no project; a damaged one raises."""
    try:
        text = (Path.home() / ".vnx" / "projects.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    return {entry.get("project_id") for entry in json.loads(text)["projects"]}


def agent_for(cwd: Optional[Path]) -> Tuple[Optional[str], Optional[str]]:
    """``(agent, project_id)`` of a folder; ``(None, None)`` without a folder or a role. ``project_id`` is filled only
    for a registered project. Roles or a registry that cannot be read raise ``NotRead("roles_unreadable")``."""
    if cwd is None or not Path(cwd).is_absolute():
        return None, None
    try:
        agent = agent_message_roles.role_for(Path(cwd), agent_message_roles.load_roles()).role
        project = agent.split("/")[0]
        return agent, project if project in _registered_ids() else None
    except Exception as exc:  # every failure but an unknown role is raised as one code
        if getattr(exc, "code", None) == "role_unknown":
            return None, None
        raise NotRead("roles_unreadable") from exc


def is_read(fold: Fold, turn: Turn) -> bool:
    """Whether an act of the operator proves that he saw the answer this turn has now (ADR-121 decision 6)."""
    if turn.answer_ref is None or turn.answered_at is None:
        return False
    if (turn.key, turn.answer_ref.sha256) in fold.seen:
        return True
    answered = datetime.fromisoformat(turn.answered_at)  # own key excluded: asked and answered can be one second
    return any(other.origin == "typed" and other.key[:2] == turn.key[:2] and other.key != turn.key
               and datetime.fromisoformat(other.asked_at) >= answered for other in fold.turns.values())


def make_ref(file: Path, line: int, text: str) -> Ref:
    """``text`` is the whole raw line of the session file without its newline, so the hash of a short answer cannot be
    guessed and ``resolve_ref`` needs no knowledge of the format."""
    return Ref(str(file), line, hashlib.sha256(text.encode("utf-8")).hexdigest())


def resolve_ref(ref: Ref) -> str:
    """``present``, ``gone`` or ``changed``. A file that is there and cannot be read raises ``NotRead``."""
    try:
        hashes = (at.last_line_sha256 for at, _raw in read_lines(Path(ref.file), None) if at.line == ref.line)
        return "present" if next(hashes, None) == ref.sha256 else "changed"
    except NotRead as exc:
        if exc.code != "file_gone":
            raise
        return "gone"


def _start(handle: BinaryIO, position: Optional[Position]) -> Tuple[int, int]:
    """Offset and line to go on from; the beginning when the file no longer holds the last line that was read."""
    if position is None or not 0 < position.offset <= os.fstat(handle.fileno()).st_size:
        return 0, 0
    data, at = b"", position.offset
    while at and b"\n" not in data[:-1]:
        step = min(max(65536, len(data)), at)
        at -= step
        handle.seek(at)
        data = handle.read(step) + data
    same = hashlib.sha256(data[:-1].rsplit(b"\n", 1)[-1]).hexdigest() == position.last_line_sha256
    return (position.offset, position.line) if same and data.endswith(b"\n") else (0, 0)


def read_lines(file: Path, position: Optional[Position]) -> Iterator[Tuple[Position, bytes]]:
    """Every complete line after ``position``, without its newline, each with the position after it. A last line without
    a newline waits. A file that became shorter or whose last read line changed is read from the beginning.
    The first step raises ``NotRead``: ``file_gone`` or ``file_unreadable``."""
    try:
        with open(file, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError("not a regular file")
            offset, line = _start(handle, position)
            handle.seek(offset)
            for raw in handle:
                if not raw.endswith(b"\n"):
                    return
                offset, line = offset + len(raw), line + 1
                yield Position(offset, line, hashlib.sha256(raw[:-1]).hexdigest()), raw[:-1]
    except FileNotFoundError:
        raise NotRead("file_gone") from None
    except (OSError, ValueError):
        raise NotRead("file_unreadable") from None
