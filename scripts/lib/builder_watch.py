"""What the lane does with a builder: go on, warn or stop (ADR-112, decisions 1, 3, 4, 7, 9).

BS-1 part 3a, used by ``builder_guard``. No clock, environment or registry is read and nothing is
written or stopped: every value is an argument, and the only I/O is what the sampler does.

- An ``unmeasured`` warning needs five intervals: every silence is unmeasured for about one.
- A stop needs a new sample, never an answer from before this look.
- A warning stands on every look until it is delivered.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

from builder_liveness import STALLED, UNMEASURED, WAITING, Verdict, Waits, state
from builder_sampler import LiveCommand, Sampler

UNMEASURED_INTERVALS = 5
_KINDS = ("deadline", "wait", "unmeasured")


@dataclass(frozen=True)
class BuilderWarning:
    kind: str
    number: int
    state: str
    silence: float
    age: Optional[float]  # None when the start of the attempt is unreadable
    waits_on: str


@dataclass(frozen=True)
class Look:
    verdict: Verdict
    silence: Optional[float]  # None when the time is unreadable: unknown is never zero
    stop: bool
    warnings: Tuple[BuilderWarning, ...]


def _time(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _age_of(command: LiveCommand) -> Tuple[int, datetime, int]:
    """Sort key, oldest first; a start time that cannot be read comes last."""
    try:
        return 0, datetime.strptime(command.start, "%a %b %d %H:%M:%S %Y"), command.pid
    except ValueError:  # vnx-silent-except: only orders the text of a warning
        return 1, datetime.max, command.pid


class BuilderWatch:
    """Watches one attempt of one builder."""

    def __init__(self, sampler: Sampler, *, started_at: float, deadline_seconds: float,
                 stall_window: float, wait_limit: float) -> None:
        self._sampler, self._window = sampler, stall_window
        self._started_at, self._deadline, self._wait_limit = started_at, deadline_seconds, wait_limit
        self._usable = _time(started_at) and all(
            _time(v) and v > 0 for v in (deadline_seconds, wait_limit))
        self._waits = Waits()
        self._heard_at = started_at
        self._clock_lost = False  # the time of the last event is unknown
        self._initialised = False
        self._sampler_error: Optional[str] = None  # its records or observations may be wrong
        self._longest = 0.0
        self._pending: Dict[str, BuilderWarning] = {}
        self._deadline_warned = self._unmeasured_warned = False
        self._wait_number = self._wait_multiple = 0
        self._unmeasured_since: Optional[float] = None

    @property
    def longest_silence(self) -> float:
        """Up to the last time the watch was told: it has no clock of its own."""
        return self._longest

    def heard(self, event_type: Any, data: Any, now: Any) -> None:
        self._waits.feed({"type": event_type, "data": data}, at=now)
        self._spoke(now)
        if event_type == "init" and not self._initialised:
            self._initialised = True
            self._keep(self._sampler.record_helpers)

    def unparsed_line(self, now: Any) -> None:
        self._waits.unparsed_line()
        self._spoke(now)

    def delivered(self, warning: BuilderWarning) -> None:
        for kind, open_warning in list(self._pending.items()):
            if open_warning == warning:
                del self._pending[kind]

    def look(self, now: Any) -> Look:
        if not self._readable(now) or self._clock_lost:
            return self._answer(Verdict(UNMEASURED, ("time_unreadable",)), None, False)
        silence = now - self._heard_at
        self._longest = max(self._longest, silence)
        verdict, commands, fresh = self._judge(now, silence)
        if not self._usable:
            verdict, fresh = Verdict(UNMEASURED, ("limits_unreadable",)), False
        self._warn(now, silence, verdict, commands)
        return self._answer(verdict, silence, fresh and verdict.state == STALLED)

    def _readable(self, now: Any) -> bool:
        return _time(now) and _time(self._heard_at) and now >= self._heard_at

    def _spoke(self, now: Any) -> None:
        if self._readable(now):
            self._longest = max(self._longest, now - self._heard_at)
            self._heard_at, self._clock_lost = now, False
        elif _time(now) and not _time(self._heard_at):
            self._heard_at, self._clock_lost = now, False
        else:
            self._clock_lost = True
        self._wait_multiple, self._unmeasured_since = 0, None
        self._keep(self._sampler.spoke, now)

    def _keep(self, call: Callable, *arguments: Any) -> None:
        """A call whose failure spoils later answers of the sampler, so it is remembered."""
        failed = self._ask(call, *arguments)[1]
        self._sampler_error = self._sampler_error or failed

    @staticmethod
    def _ask(call: Callable, *arguments: Any) -> Tuple[Any, Optional[str]]:
        """The one place a failure of the sampler is caught: (answer, reason)."""
        try:
            return call(*arguments), None
        except Exception as exc:  # vnx-silent-except: the reason makes the look unmeasured
            return None, f"sampler_error:{type(exc).__name__}"

    def _judge(self, now: float, silence: float) -> Tuple[Verdict, tuple, bool]:
        """(verdict, live commands, whether this look took a new sample)."""
        commands = changed = None
        fresh, failed = False, None
        interval, failed_interval = self._ask(lambda: self._sampler.interval)
        if failed_interval or silence >= interval:
            commands, failed_sample = self._ask(self._sampler.sample, now)
            changed, failed_tree = self._ask(self._sampler.worktree_changed, now, self._window)
            sampled_at, failed_at = self._ask(lambda: self._sampler.sampled_at)
            failed = (self._sampler_error or failed_interval or failed_sample
                      or failed_tree or failed_at)
            fresh = sampled_at == now
        if failed:
            return Verdict(UNMEASURED, (failed,)), (), False
        verdict = state(silence, self._window, self._waits.snapshot(), commands, changed, now)
        return verdict, commands or (), fresh

    def _warn(self, now: float, silence: float, verdict: Verdict, commands: tuple) -> None:
        if verdict.state != UNMEASURED:
            self._unmeasured_since = None
        elif self._unmeasured_since is None:
            self._unmeasured_since = now
        age = now - self._started_at if _time(self._started_at) else None

        def put(kind: str, number: int) -> None:
            self._pending[kind] = BuilderWarning(
                kind, number, verdict.state, silence, age, self._waits_on(commands))

        if age is not None and _time(self._deadline) and age > self._deadline and not self._deadline_warned:
            self._deadline_warned = True
            put("deadline", 1)
        if verdict.state == WAITING and _time(self._wait_limit) and self._wait_limit > 0:
            multiple = int(silence // self._wait_limit)
            if multiple > self._wait_multiple:
                self._wait_multiple, self._wait_number = multiple, self._wait_number + 1
                put("wait", self._wait_number)
        if self._unmeasured_since is None or self._unmeasured_warned:
            return
        interval, failed = self._ask(lambda: self._sampler.interval)
        if not failed and now - self._unmeasured_since >= UNMEASURED_INTERVALS * interval:
            self._unmeasured_warned = True
            put("unmeasured", 1)

    def _waits_on(self, commands: tuple) -> str:
        """Only text that went through ``shown_command``, or the name of a tool."""
        if commands:
            return min((_age_of(c), c.shown) for c in commands)[1]
        names = (w.program or w.tool for w in self._waits.snapshot().open)
        return next((name for name in names if name), "")

    def _answer(self, verdict: Verdict, silence: Optional[float], stop: bool) -> Look:
        warnings = tuple(self._pending[k] for k in _KINDS if k in self._pending)
        return Look(verdict, silence, stop, warnings)
