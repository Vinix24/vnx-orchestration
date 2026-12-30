"""What lives below a silent builder, and whether its worktree changes (ADR-112, decision 1).
BS-1 part 2: fills ``live_commands`` and ``worktree_changed`` of ``builder_liveness.state``.
Every failure is ``None``, never a half answer. No clock is read and import does nothing.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from builder_liveness import shown_command
from nested_repository import IGNORE_NESTED

SAMPLE_INTERVAL_SECONDS = 60
GAP_INTERVALS = 3
READ_TIMEOUT_SECONDS = 10

_PS = ("ps", "-A", "-ww", "-o", "pid=,ppid=,pgid=,stat=,lstart=,args=")
_PS_LINE = re.compile(
    r"\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+"
    r"([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d{1,2}\s+\d\d:\d\d:\d\d\s+\d{4})\s+(\S.*)"
)
_GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
# Fields in front of the path, per entry type of ``status --porcelain=v2``.
_PATH_FIELD = {b"1": 8, b"2": 9, b"u": 10, b"?": 1}

Identity = Tuple[int, str]  # pid and start time: a pid alone can be used again


class Process(NamedTuple):
    ppid: int
    pgid: int
    state: str
    start: str
    command: str


class LiveCommand(NamedTuple):
    pid: int
    start: str
    program: str
    shown: str


Table = Dict[int, Process]


def read_processes() -> Optional[Table]:
    """The whole process table by pid, or ``None``; never the environment of a process."""
    try:
        done = subprocess.run(_PS, capture_output=True, text=True, errors="replace",
                              timeout=READ_TIMEOUT_SECONDS, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse_table(done.stdout) if done.returncode == 0 else None


def _parse_table(output: str) -> Optional[Table]:
    lines = output.split("\n")
    if lines[-1] == "":
        lines.pop()
    table: Table = {}
    for line in lines:
        found = _PS_LINE.fullmatch(line)
        if not found or int(found[1]) in table:
            return None
        table[int(found[1])] = Process(int(found[2]), int(found[3]), found[4], found[5], found[6])
    return table or None


def _git(path: str, *arguments: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECTS}
    return subprocess.run(("git", "-C", path, "--no-optional-locks", *arguments), env=env,
                          capture_output=True, check=True, timeout=READ_TIMEOUT_SECONDS).stdout


def _changed_paths(status: bytes) -> List[bytes]:
    """Paths of ``status -z``; ``ValueError`` for an entry that is not understood."""
    fields = iter(status.split(b"\0")[:-1])
    paths: List[bytes] = []
    for entry in fields:
        kind = entry[:1]
        parts = entry.split(b" ", _PATH_FIELD.get(kind, 0))
        if kind not in _PATH_FIELD or len(parts) <= _PATH_FIELD[kind]:
            raise ValueError("status entry not understood")
        paths.append(parts[-1])
        if kind == b"2":
            paths.append(next(fields, b""))  # the old name of a rename
    return paths


def _file_mark(path: bytes) -> bytes:
    try:
        found = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return b"gone"
    return b"%d:%d" % (found.st_size, found.st_mtime_ns)


def read_worktree(path: Any) -> Optional[str]:
    """A hash of HEAD, the status and size and change time of each path in it, or ``None``."""
    try:
        where = os.fspath(path)
        top, head = _git(where, "rev-parse", "--show-toplevel", "HEAD").splitlines()
        status = _git(where, "status", "--porcelain=v2", "-z", "--untracked-files=all", IGNORE_NESTED)
        seen = hashlib.sha256(head + b"\0" + status)
        for name in _changed_paths(status):
            seen.update(b"\0" + name + b"\0" + _file_mark(os.path.join(top, name)))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    return seen.hexdigest()


def _time(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _below(table: Table, roots: Set[int]) -> Set[int]:
    """The given pids and every descendant of them."""
    children: Dict[int, List[int]] = {}
    for pid, process in table.items():
        children.setdefault(process.ppid, []).append(pid)
    found: Set[int] = set()
    todo = [pid for pid in roots if pid in table]
    while todo:
        pid = todo.pop()
        if pid not in found:
            found.add(pid)
            todo.extend(children.get(pid, ()))
    return found


class Sampler:
    """Measures one attempt of one builder; the caller says what time it is."""

    def __init__(
        self, root_pid: int, worktree: Any, *,
        read_processes: Callable[[], Optional[Table]] = read_processes,
        read_worktree: Callable[[Any], Optional[str]] = read_worktree,
        interval: float = SAMPLE_INTERVAL_SECONDS) -> None:
        self._root_pid, self._worktree = root_pid, worktree
        self._read_processes, self._read_worktree = read_processes, read_worktree
        self._interval = interval
        self._recorded = False
        self._root: Optional[Identity] = None  # stays None when the record failed
        self._helpers: Set[Identity] = set()
        self._commands: Optional[Tuple[LiveCommand, ...]] = None
        self._remembered: Set[Identity] = set()
        self._sampled_at: Optional[float] = None
        self._forget_worktree()

    @property
    def interval(self) -> float:
        return self._interval

    @property
    def sampled_at(self) -> Optional[float]:
        """The ``now`` of the last real read; an answer from before it is not a new sample."""
        return self._sampled_at

    @property
    def live_commands(self) -> Optional[Tuple[LiveCommand, ...]]:
        return self._commands

    def record_helpers(self) -> None:
        """Remember once what is below the builder; a failed record is not repeated."""
        if self._recorded:
            return
        self._recorded = True
        table = self._read_processes()
        if table is None or self._root_pid not in table:
            return
        self._root = (self._root_pid, table[self._root_pid].start)
        self._helpers = {(pid, table[pid].start) for pid in _below(table, {self._root_pid})}

    def sample(self, now: float) -> Optional[Tuple[LiveCommand, ...]]:
        """Read both, at most once per interval; an earlier call gets the last answer."""
        if not _time(now):
            self._commands = None
            self._forget_worktree()
            return None
        if self._sampled_at is not None and 0 <= now - self._sampled_at < self._interval:
            return self._commands
        self._sampled_at = now
        self._commands = self._sample_commands()
        self._observe_worktree(now)
        return self._commands

    def _sample_commands(self) -> Optional[Tuple[LiveCommand, ...]]:
        if self._root is None:
            return None
        table = self._read_processes()
        if table is None:
            return None
        root = table.get(self._root_pid)
        if root is None or root.start != self._root[1]:
            return None
        orphans = {pid for pid, start in self._remembered if pid in table and table[pid].start == start}
        found: List[LiveCommand] = []
        for pid in sorted(_below(table, {self._root_pid} | orphans)):
            process = table[pid]
            helper = process.pgid == root.pgid or (pid, process.start) in self._helpers
            if pid != self._root_pid and not helper and not process.state.startswith("Z"):
                program, shown = shown_command(process.command)
                found.append(LiveCommand(pid, process.start, program, shown))
        self._remembered = {(c.pid, c.start) for c in found}
        return tuple(found)

    def spoke(self, now: float) -> None:
        """The stream said something: the observation of the worktree starts again."""
        self._forget_worktree()

    def _forget_worktree(self) -> None:
        self._print = self._since = self._seen_at = self._differed_at = None

    def _gap(self, now: float) -> bool:  # nobody looked, or time went backwards
        return not 0 <= now - self._seen_at <= GAP_INTERVALS * self._interval

    def _observe_worktree(self, now: float) -> None:
        mark = self._read_worktree(self._worktree)
        if mark is None or (self._seen_at is not None and self._gap(now)):
            self._forget_worktree()
            if mark is None:
                return
        if self._print is None:
            self._since = now
        elif mark != self._print:
            self._since = self._differed_at = now
        self._print, self._seen_at = mark, now

    def worktree_changed(self, now: float, window: float) -> Optional[bool]:
        """``True`` or ``False`` only on evidence about the last ``window`` seconds."""
        if not (_time(now) and _time(window) and window > 0):
            return None
        if self._seen_at is None or self._gap(now):
            return None
        if self._differed_at is not None and now - self._differed_at < window:
            return True
        return False if self._seen_at - self._since >= window else None
