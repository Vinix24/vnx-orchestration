"""The step ledger of ``vnx setup`` and its lock (ADR-131, decisions 4, 5 and 10): codes, hashes and ids, no free text."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import time
from collections import namedtuple
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Callable, Dict, Iterator, List, Optional, Tuple

import secret_patterns
from state_writer import append_locked
from vnx_paths import refuse_real_central_store_write_under_test_runner

SCHEMA, LEDGER, LOCK = "setup_step/1", "setup_steps.ndjson", "setup.lock"
_HELD: Dict[int, str] = {}  # descriptor of a lock this process holds -> run_id
# An exec closes the lock by itself; a bare fork would keep it, and could write as if it were the run.
os.register_at_fork(after_in_child=lambda: [os.close(_HELD.popitem()[0]) for _ in list(_HELD)])


def _matches(pattern: str) -> Callable[[object], bool]:
    return lambda value: isinstance(value, str) and re.fullmatch(pattern, value) is not None


_code, _id, _face = _matches(r"[a-z0-9_]+"), _matches(r"\S+"), _matches("terminal|skill|screen")
_time = _matches(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?[+-]\d\d:\d\d")
_FIELDS: Dict[str, Callable[[object], bool]] = {  # the fields of a line, with one rule for the writer and the reader
    "schema": lambda v: v == SCHEMA, "seq": lambda v: type(v) is int, "project_id": _id, "run_id": _code,
    "ts": lambda v: _time(v) and datetime.fromisoformat(v) is not None, "step": _code, "face": _face,
    "state": _matches("stored|done|failed|unknown"), "attempt": lambda v: type(v) is int and v in (1, 2),
    "reason": lambda v: v is None or _code(v), "input_sha256": _matches(r"[0-9a-f]{64}"),
    "result_ref": lambda v: v is None or (_id(v) and not secret_patterns.find(v))}
StepRow = namedtuple("StepRow", "schema seq ts project_id run_id step state attempt face reason input_sha256 result_ref")
StepResult = namedtuple("StepResult", "state reason result_ref", defaults=(None, None))
StepContext = namedtuple("StepContext", "project_dir project_id state_dir face answers clock")
Step = namedtuple("Step", "id act measure")
Question = namedtuple("Question", "name step text choices")
OpenStep = namedtuple("OpenStep", "step state reason since command")


class SetupRefused(Exception):
    """``code`` is one of ADR-131; ``field`` names the place (for ``run_active`` the holder), never a value."""
    def __init__(self, code: str, field: Optional[str] = None):
        super().__init__(code if field is None else f"{code}: {field}")
        self.code, self.field = code, field


def read_rows(state_dir: Path, project_id: str) -> Tuple[StepRow, ...]:
    """Every line of the ledger; no ledger is no lines, and one line that is not right refuses them all."""
    rows: List[StepRow] = []
    try:
        *lines, rest = (Path(state_dir) / LEDGER).read_bytes().split(b"\n")
        for number, line in enumerate([*lines, rest] if rest else lines, 1):
            one = json.loads(line)
            if (newer := re.fullmatch(r"setup_step/(\d{1,9})", str(one.get("schema")))) and int(newer[1]) > 1:
                raise SetupRefused("ledger_newer", f"line {number}")
            if (set(one) != set(_FIELDS) or not all(ok(one[name]) for name, ok in _FIELDS.items())
                    or (one["project_id"], one["seq"]) != (project_id, number) or number > len(lines)):
                raise ValueError
            rows.append(StepRow(**one))
    except FileNotFoundError:
        return ()
    except (OSError, ValueError, AttributeError, RecursionError):
        raise SetupRefused("ledger_unreadable", f"line {len(rows) + 1}") from None
    return tuple(rows)


def _waits(rows: List[StepRow]) -> bool:
    """A second failure, or an ``unknown`` that a measurement left unknown (two such lines in a row)."""
    return bool(rows) and (rows[-1][6:8] == ("failed", 2) or [row.state for row in rows[-2:]] == ["unknown"] * 2)


class Run:
    def __init__(self, fd: int, state_dir: Path, project_id: str, face: str, clock: Callable[[], datetime]):
        self.run_id, self.face, self._where = os.urandom(16).hex(), face, (Path(state_dir), project_id)
        self._fd, self._clock, self._again = fd, clock, set()

    def _rows(self, step: str) -> List[StepRow]:
        if _HELD.get(self._fd) != self.run_id:
            raise SetupRefused("run_ended", step)
        return [row for row in read_rows(*self._where) if row.step == step]

    def retry(self, step: str) -> None:
        """The operator asks for this step again: its next ``do`` counts from attempt 1."""
        if not self._rows(step):
            raise SetupRefused("step_unknown", step)
        self._again.add(step)

    def do(self, step: Step, ctx: StepContext) -> StepRow:
        """Decision 4. Returns the ``done`` line or the end of ``act``; ``needs_person`` when neither can be had."""
        rows, again = self._rows(step.id), step.id in self._again
        if (Path(ctx.state_dir), ctx.project_id) != self._where:
            raise SetupRefused("write_failed", "project_id")
        digest = hashlib.sha256(bytes(json.dumps(dict(ctx.answers), sort_keys=True), "utf-8")).hexdigest()
        if rows and rows[-1].state == "done":
            if rows[-1].input_sha256 == digest and not again:
                return rows[-1]
            rows = []  # another input, or asked for again: a new start
        if _waits(rows) and not again:
            raise SetupRefused("needs_person", step.id)
        self._again.discard(step.id)
        before = 0 if again or not rows else rows[-1].attempt
        if rows and rows[-1].state != "failed":
            if rows[-1].state == "stored":
                self._write(step.id, digest, before or 1, StepResult("unknown", "run_ended"))
            seen = self._ask(step.measure, ctx)
            if seen.state != "failed" or before == 2:
                if self._write(step.id, digest, before or 1, seen).state == "done":
                    return self._rows(step.id)[-1]
                raise SetupRefused("needs_person", step.id)
        self._write(step.id, digest, before + 1, StepResult("stored"))
        return self._write(step.id, digest, before + 1, self._ask(step.act, ctx))

    def _ask(self, call: Callable[[StepContext], StepResult], ctx: StepContext) -> StepResult:
        try:
            got = call(ctx)
            return got if got.state in ("done", "failed") else got._replace(state="unknown")
        except Exception as exc:  # nobody knows how far it came; its text can hold a secret, its type cannot
            # Not ``logging.warning``: that sets up the root logger, and later warnings then pass by the engine, unmasked.
            logging.getLogger(__name__).warning("run %s: a setup step raised %s", self.run_id, type(exc).__name__)
            return StepResult("unknown")

    def _write(self, step: str, digest: str, attempt: int, result: StepResult) -> StepRow:
        row = StepRow(SCHEMA, len(read_rows(*self._where)) + 1, self._clock().isoformat(), self._where[1], self.run_id,
                      step, result.state, attempt, self.face, result.reason, digest, result.result_ref)
        for name in (name for name, ok in _FIELDS.items() if not ok(getattr(row, name))):
            raise SetupRefused("write_failed", name)
        try:
            append_locked(self._where[0] / LEDGER, row._asdict())  # with an fsync
        except OSError:
            raise SetupRefused("write_failed", LEDGER) from None
        return row


def _flock(lock: BinaryIO, how: int) -> bool:
    with contextlib.suppress(BlockingIOError):
        return fcntl.flock(lock, how | fcntl.LOCK_NB) is None
    return False


def _holder(lock: BinaryIO) -> str:
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        text = json.loads(os.pread(lock.fileno(), 4096, 0))
        if _face(text["face"]) and _time(text["since"]):
            return f"{text['face']} since {text['since']}"
    return "unknown since unknown"


@contextlib.contextmanager
def held(state_dir: Path, project_id: str, *, face: str, clock: Callable[[], datetime]) -> Iterator[Run]:
    """The one run of this project; a second one is refused with ``run_active`` and never waits for the first."""
    refuse_real_central_store_write_under_test_runner(Path(state_dir) / LOCK)
    with contextlib.ExitStack() as stack:
        try:
            lock = stack.enter_context((Path(state_dir) / LOCK).open("a+b", buffering=0))
            run = Run(lock.fileno(), state_dir, project_id, face, clock)
            text = {"run_id": run.run_id, "face": face, "since": clock().isoformat(), "pid": os.getpid()}
            # Four tries in 40 ms: a status that looks holds the lock for an instant.
            if not any(_flock(lock, fcntl.LOCK_EX) or time.sleep(0.01) for _ in range(4)):
                raise SetupRefused("run_active", _holder(lock))
            lock.truncate(0)
            lock.write(json.dumps(text).encode())  # a short write reads as an unknown holder
        except OSError:
            raise SetupRefused("write_failed", LOCK) from None
        _HELD[lock.fileno()] = run.run_id
        stack.callback(_HELD.pop, lock.fileno(), None)  # before the lock closes
        yield run


def open_steps(state_dir: Path, project_id: str, *, now: datetime) -> Tuple[OpenStep, ...]:
    """Each step that is not ``done``, since its first line after the last ``done`` and never later than ``now``."""
    seen, active, found = read_rows(state_dir, project_id), False, []
    try:
        with contextlib.suppress(FileNotFoundError), (Path(state_dir) / LOCK).open("rb") as lock:
            active = not _flock(lock, fcntl.LOCK_SH)
    except OSError:
        raise SetupRefused("ledger_unreadable", LOCK) from None
    steps: Dict[str, List[StepRow]] = {}
    for row in read_rows(state_dir, project_id):  # again: a run can end between the first reading and the lock
        steps[row.step] = [] if row.state == "done" else [*steps.get(row.step, []), row]
    for name, rows in ((name, rows) for name, rows in steps.items() if rows):
        state, reason = rows[-1].state, rows[-1].reason or ("needs_person" if _waits(rows) else None)
        if state == "stored" and not active and rows[-1] in seen:
            state, reason = "unknown", "run_ended"
        command = "vnx setup status" if state == "stored" else f"vnx setup --retry {name}" if _waits(rows) else "vnx setup"
        found.append(OpenStep(name, state, reason, min(datetime.fromisoformat(rows[0].ts), now).isoformat(), command))
    return tuple(found)
