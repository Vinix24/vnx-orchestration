"""The state of a builder as a pure function of its observations (ADR-112, decisions 1, 2, 8).

Part 1 of BS-1: the judgement alone, called by nothing yet (no thresholds, receipt or stop).
No clock, process, file or environment: every input is an argument. Whatever is missing,
malformed or contradictory is ``unmeasured``, never ``stalled``.
"""

from __future__ import annotations

import math
import re
import shlex
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

import secret_patterns

WORKING = "working"
WAITING = "waiting"
STALLED = "stalled"
UNMEASURED = "unmeasured"

WITHHELD = "<command withheld>"
UNKNOWN_PROGRAM = "<unknown>"
SHOWN_CHARS = 200

_SECRET_OPTION = re.compile(r"password|passwd|token|secret|key|credential", re.I)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
_PROGRAM = re.compile(r"[\w.+-]+")
_UPDATE_END = ("completed", "failed", "killed")
_NOTIFY_END = ("completed", "failed", "stopped")
_TASK_SUBTYPES = ("task_started", "task_updated", "task_notification", "background_tasks_changed")


def _program_name(masked: str) -> str:
    """First word of a masked command that is no assignment, without its directory."""
    i = 0
    while i < len(masked):
        if masked[i].isspace():
            i += 1
            continue
        assigned = _ASSIGNMENT.match(masked, i)
        start = assigned.end() if assigned else i
        end = secret_patterns.shell_value_end(masked, start)
        if not assigned:
            name = masked[start:end].strip("\"'").rsplit("/", 1)[-1] if end else ""
            return name[:SHOWN_CHARS] if _PROGRAM.fullmatch(name) else UNKNOWN_PROGRAM
        i = end or start
    return UNKNOWN_PROGRAM


def _is_secret_option(word: str) -> bool:
    """An option such as ``--password``; of a glued form only the name part counts."""
    return word.startswith("-") and bool(_SECRET_OPTION.search(word.partition("=")[0]))


def _holds_secret_option(raw: str, word: str) -> bool:
    """One shell word with white space inside (quotes, ``$(...)``) that names a secret option."""
    return any(map(str.isspace, raw)) and any(map(_is_secret_option, re.split(r"[\s;&|()<>`$]+", word)))


def _hide_option_values(masked: str) -> str:
    """Hide what may be the value of a secret option as ``<secret>``.

    The word after such an option is always hidden, also one that starts with a dash; when it
    names a secret option itself, the word after it goes too. A word of only shell signs or a
    new line ends the search. A word that holds a command with a secret option is hidden whole.
    """
    text = masked.replace("\\\n", "")  # a shell joins continued lines
    out, pos, i, hide = [], 0, 0, False
    while i < len(text):
        end = secret_patterns.shell_value_end(text, i)
        if end is None:
            hide = hide and text[i] != "\n"
            i += 1
            continue
        word = re.sub(r"[\"'\\]", "", text[i:end])
        if (hide and word.strip(";&|()<>")) or _holds_secret_option(text[i:end], word):
            out += [text[pos:i], secret_patterns.SECRET]
            pos = end
        hide = "=" not in word and _is_secret_option(word)
        i = end
    return "".join(out) + text[pos:]


def shown_command(command: Any) -> Tuple[str, str]:
    """(program name, at most 200 characters) of a command, masked before it is cut."""
    try:
        masked = secret_patterns.mask(command)
        shlex.split(command)  # a command a shell cannot read is withheld
        masked = _hide_option_values(masked)
        return _program_name(masked), masked[:SHOWN_CHARS]
    except Exception:  # vnx-silent-except: the fixed text is the visible failure; raw text never leaves
        return WITHHELD, WITHHELD


@dataclass(frozen=True)
class Wait:
    kind: str  # "tool" or "task"
    id: str
    tool: Optional[str] = None
    program: Optional[str] = None


@dataclass(frozen=True)
class Snapshot:
    open: Tuple[Wait, ...]
    trusted: bool
    wakeup: Optional[float] = None


@dataclass(frozen=True)
class Verdict:
    state: str
    reasons: Tuple[str, ...]


def _usable_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _number(value: Any) -> bool:
    """A finite number of 0 or more; a bool is not a number."""
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


class Waits:
    """Folds the normalised events of one attempt into its open waits."""

    def __init__(self) -> None:
        self._trusted = True
        self._wakeup: Optional[float] = None
        self._tools: Dict[str, Wait] = {}
        self._tasks: Set[str] = set()
        self._background: Set[str] = set()
        self._seen_tools: Set[str] = set()
        self._seen_tasks: Set[str] = set()  # named by any event: may be closed
        self._started: Set[str] = set()  # had a task_started: a second one is wrong

    def unparsed_line(self) -> None:
        self._trusted = False

    def feed(self, event: Any, at: Any = None) -> None:
        """Take one event; ``at`` is its time, needed for a wakeup."""
        kind = event.get("type") if isinstance(event, dict) else None
        data = event.get("data") if isinstance(event, dict) else None
        if not isinstance(kind, str) or not isinstance(data, dict):
            self._trusted = False
        elif kind == "tool_use":
            self._open_tool(data, at)
        elif kind == "tool_result":
            call = data.get("tool_use_id")
            if not _usable_id(call) or self._tools.pop(call, None) is None:
                self._trusted = False
        elif kind == "system":
            self._system(data)

    def _open_tool(self, data: Dict[str, Any], at: Any) -> None:
        call, name, given = data.get("id"), data.get("name"), data.get("input")
        if not (_usable_id(call) and _usable_id(name) and isinstance(given, dict)):
            self._trusted = False
            return
        if call in self._seen_tools:
            self._trusted = False
        program = shown_command(given.get("command"))[0] if name == "Bash" else None
        self._seen_tools.add(call)
        self._tools[call] = Wait("tool", call, name, program)
        if name == "ScheduleWakeup":
            delay = given.get("delaySeconds")
            if _number(delay) and _number(at):
                self._wakeup = at + delay
            else:
                self._trusted = False

    def _system(self, data: Dict[str, Any]) -> None:
        subtype = data.get("subtype")
        if not isinstance(subtype, str):
            self._trusted = False
        if subtype not in _TASK_SUBTYPES:
            return
        if subtype == "background_tasks_changed":
            self._replace_background(data.get("tasks"))
            return
        task = data.get("task_id")
        if not _usable_id(task):
            self._trusted = False
        elif subtype == "task_started":
            # The background set can name a task before its start: that is no second open.
            if task in self._started:
                self._trusted = False
            self._started.add(task)
            self._seen_tasks.add(task)
            self._tasks.add(task)
        elif subtype == "task_notification":
            self._close_task(task, data.get("status"), _NOTIFY_END)
        else:
            patch = data.get("patch")
            if not isinstance(patch, dict):
                self._trusted = False
            elif "status" in patch:  # a patch without a status closes nothing
                self._close_task(task, patch["status"], _UPDATE_END)

    def _close_task(self, task: str, status: Any, ends: Tuple[str, ...]) -> None:
        # One task ends twice (update and notification), so only a never-opened id is wrong.
        if status not in ends or task not in self._seen_tasks:
            self._trusted = False
            return
        self._tasks.discard(task)
        self._background.discard(task)

    def _replace_background(self, tasks: Any) -> None:
        if not isinstance(tasks, list):
            self._trusted = False
            return
        ids: List[Any] = [t.get("task_id") if isinstance(t, dict) else None for t in tasks]
        if not all(_usable_id(i) for i in ids):
            self._trusted = False
            return
        # A task that leaves the set has ended, also without an end event of its own.
        self._tasks -= self._background - set(ids)
        self._background = set(ids)
        self._seen_tasks |= self._background

    def snapshot(self) -> Snapshot:
        tasks = tuple(Wait("task", i) for i in sorted(self._tasks | self._background))
        return Snapshot(tuple(self._tools.values()) + tasks, self._trusted, self._wakeup)


def _doubts(waits: Any, live_commands: Any, worktree_changed: Any, now: Any) -> List[str]:
    """Every part that stands between a silent builder and the verdict ``stalled``."""
    found: List[str] = []
    if not isinstance(waits, Snapshot) or type(waits.open) is not tuple:
        found.append("waits_unreadable")
    else:
        if waits.trusted is not True:
            found.append("waits_untrusted")
        if any(str(w.tool).startswith("mcp__") for w in waits.open):
            found.append("open_mcp_call")
        if waits.open:
            found.append("open_wait")
        if waits.wakeup is not None and not _number(waits.wakeup):
            found.append("wakeup_unreadable")
    if type(live_commands) is not tuple:
        found.append("processes_unreadable")
    if worktree_changed is not True and worktree_changed is not False:
        found.append("worktree_unreadable")
    if not _number(now):
        found.append("time_unreadable")
    return found


def state(
    silence_seconds: Any = None,
    stall_window: Any = None,
    waits: Optional[Snapshot] = None,
    live_commands: Optional[tuple] = None,
    worktree_changed: Optional[bool] = None,
    now: Any = None,
) -> Verdict:
    """Judge one builder; ``None`` for processes or worktree means it could not be read."""
    unread = [code for code, value in (("silence_unreadable", silence_seconds),
                                       ("window_unreadable", stall_window)) if not _number(value)]
    if unread:
        return Verdict(UNMEASURED, tuple(unread))
    if silence_seconds <= stall_window:
        return Verdict(WORKING, ("event_within_window",))

    alive: List[str] = []
    if type(live_commands) is tuple and live_commands:
        alive.append("live_command")
    if worktree_changed is True:
        alive.append("worktree_changed")
    wakeup = waits.wakeup if isinstance(waits, Snapshot) else None
    if _number(wakeup) and _number(now) and wakeup > now:
        alive.append("wakeup_pending")
    if alive:
        return Verdict(WAITING, tuple(alive))

    doubts = _doubts(waits, live_commands, worktree_changed, now)
    if doubts:
        return Verdict(UNMEASURED, tuple(doubts))
    return Verdict(STALLED, ("no_open_waits", "no_live_command", "worktree_unchanged"))
