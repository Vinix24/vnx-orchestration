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

HIDDEN = "…"
_SECRET_OPTION = re.compile(r"pass|auth|token|secret|key|credential", re.I)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
_PROGRAM = re.compile(r"(?:[\w.+-]*/)*([\w.+][\w.+-]{0,59})")
_LONG_OPTION = re.compile(r"(--[A-Za-z][A-Za-z0-9_-]{0,59})(?:([=:]).*)?", re.S)
_SHORT_OPTION = re.compile(r"-[A-Za-z][A-Za-z0-9_-]?")
_FILE = re.compile(r"(?:[A-Za-z0-9._+-]{0,60}/)*(?!-)([A-Za-z0-9._+-]{1,60}\.(?:py|sh|md|json|ts|js|yaml|txt))")
_TOOLS = ("pytest", "pip", "npm", "node", "git", "gh", "vnx", "ruff")
_SIGNS = ("&&", "||", "|", ";")
_QUOTED_SIGN = re.compile(r"""(?<!\S)(?:\\(?:\||;)|"(?:&&|\|\|?|;)"|'(?:&&|\|\|?|;)')(?!\S)""")
_UPDATE_END = ("completed", "failed", "killed")
_NOTIFY_END = ("completed", "failed", "stopped")
_TASK_SUBTYPES = ("task_started", "task_updated", "task_notification", "background_tasks_changed")


def _safe_word(word: str) -> str:
    """The part of one word that cannot be a secret; ``…`` stands for the rest."""
    option = _LONG_OPTION.fullmatch(word)
    if option:
        return option[1] + (option[2] + HIDDEN if option[2] else "")
    if _SHORT_OPTION.fullmatch(word):
        return word
    if re.match(r"-[A-Za-z]", word):  # ``-pvalue``: a value can be glued to the letter
        return word[:2] + HIDDEN
    found = _FILE.fullmatch(word)  # a path can be a secret: only the name of a file leaves
    return word if word in _TOOLS else found[1] if found else HIDDEN


def _safe_words(command: str) -> Tuple[str, List[str]]:
    """(program name, the words to show) of a command; an allow list decides.

    After an option with a secret name every word is hidden, up to and including the first
    that is no option and no loose sign. Behind ``<<`` stands free text: all of it is hidden.
    """
    text = _QUOTED_SIGN.sub("''", re.sub(r"\\\r?\n", "", command))  # a quoted sign is an argument
    first, shown = "", []
    program_next, secret_next = True, False
    for word in shlex.split(text):
        if word in _SIGNS:
            program_next, secret_next = True, False
            shown.append(word)
            continue
        safe = HIDDEN if secret_next or "<<" in word else _safe_word(word)
        if secret_next:
            secret_next = word.startswith("-") or not word.strip("=:<>& \t\r\n")
        elif word.startswith("-"):
            secret_next = bool(_SECRET_OPTION.search(re.split("[=:]", word)[0]))
        elif program_next and word != HIDDEN and not _ASSIGNMENT.match(word):
            found = _PROGRAM.fullmatch(word)
            safe = found[1] if found else HIDDEN
            first = first or (found[1] if found else UNKNOWN_PROGRAM)
        program_next = program_next and (word == HIDDEN or bool(_ASSIGNMENT.match(word)))
        if safe != HIDDEN or shown[-1:] != [HIDDEN]:
            shown.append(safe)
        if "<<" in word:
            break
    return first or UNKNOWN_PROGRAM, shown


def shown_command(command: Any) -> Tuple[str, str]:
    """(program name, at most 200 characters) of a command: only words that cannot be a secret."""
    try:
        program, words = _safe_words(command)
        text = secret_patterns.mask(" ".join(words))
        if secret_patterns.mask(program) != program:
            program = UNKNOWN_PROGRAM
        return program, text[:SHOWN_CHARS]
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
