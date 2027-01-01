#!/usr/bin/env python3
"""Run the canary job as a child and leave one line of evidence (ADR-111 decision 4).

Usage: launcher_canary_run.py <store> <staging_id> <tree> <project_id> <script> <LC_CTYPE> <__CF_USER_TEXT_ENCODING>
                              <command> [args...]

``scripts/launchd/vnx_pinned_launcher.sh`` ends in this file for a canary run only. Evidence never stops a job: a
fault around the child is one stderr line, and the exit code is that of the child. Only the standard library is
imported before the child has ended, so a broken module of this release cannot keep the job from starting.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import signal
import stat
import subprocess
import sys
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

# The last stdout line of `main` in scripts/cleanup_reviewed_worktrees.py with --apply, newline included.
END_LINE = re.compile(r"cleanup_reviewed_worktrees: [0-9]+ worktree\(s\) vrijgegeven\n")
EX_CONFIG = 78
PASSED_ON = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
_Log = namedtuple("_Log", "path file size")  # standard output before the child starts; file = (device, inode)


def _say(text: str) -> None:
    with contextlib.suppress(OSError):  # a stderr that cannot be written changes no exit code
        print("vnx launcher canary: " + " ".join(text.split()), file=sys.stderr, flush=True)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_before() -> Optional[_Log]:
    """Standard output as it is now, or None when it is no file or its path cannot be found."""
    try:
        seen = os.fstat(1)
        if not stat.S_ISREG(seen.st_mode):
            return None
        if sys.platform == "darwin":
            path = os.fsdecode(fcntl.fcntl(1, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        else:
            path = os.readlink("/proc/self/fd/1")
    except OSError as exc:
        _say(f"the log of this run cannot be found, so end_line is false: {exc}")
        return None
    return _Log(path, (seen.st_dev, seen.st_ino), seen.st_size)


def _end_line(log: Optional[_Log]) -> bool:
    """Whether the last line that was added to ``log`` is the end line of the job, as a whole."""
    if log is None:
        return False
    try:
        # O_NONBLOCK: a pipe that took the place of the log must not hold this process.
        with open(os.open(log.path, os.O_RDONLY | os.O_NONBLOCK), encoding="utf-8", newline="\n") as handle:
            now = os.fstat(handle.fileno())
            if (now.st_dev, now.st_ino) != log.file or now.st_size < log.size:
                return False
            os.lseek(handle.fileno(), log.size, os.SEEK_SET)
            last = ""
            for last in handle:
                pass
    except (OSError, UnicodeDecodeError) as exc:
        _say(f"the log of this run cannot be read, so end_line is false: {exc}")
        return False
    return END_LINE.fullmatch(last) is not None


def _run(command: List[str], environment: Dict[str, str]) -> int:
    """Start ``command``, pass the signals on, and return its exit code: 128 plus the signal that ended it."""
    child: Optional[subprocess.Popen] = None
    waiting: List[int] = []

    def pass_on(number: Optional[int] = None, _frame: object = None) -> None:
        if number is not None:
            waiting.append(number)
        while child is not None and waiting:
            child.send_signal(waiting.pop(0))

    for number in PASSED_ON:
        if signal.getsignal(number) != signal.SIG_IGN:  # the child inherits an ignored signal, as with exec
            signal.signal(number, pass_on)
    try:
        child = subprocess.Popen(command, env=environment, close_fds=False)
    except OSError as exc:
        _say(f"cannot start {command}: {exc}")
        return EX_CONFIG
    pass_on()  # a signal that came while the child was being started
    code = child.wait()
    return 128 - code if code < 0 else code


def _record(store: Path, line: Dict[str, object]) -> None:
    try:
        from launcher_state import RUNS, append_line

        append_line(store, store / RUNS, line)
    except Exception as exc:  # vnx-silent-except: evidence never changes the exit code of the job; stderr names it
        _say(f"no evidence of this run, its line cannot be written under {store}: {type(exc).__name__}: {exc}")


def _environment(before: Dict[str, str]) -> Dict[str, str]:
    """The environment of the job: with the values of ``before``, where an empty one means that it was not set."""
    environment = {name: value for name, value in os.environ.items() if name not in before}
    return {**environment, **{name: value for name, value in before.items() if value}}


def main(argv: List[str]) -> int:
    store, staging_id, tree, project_id, script, lc_ctype, cf_encoding, *command = argv
    # Python sets these two itself when it starts: the first in the C locale (PEP 538), the second on macOS.
    before = {"LC_CTYPE": lc_ctype, "__CF_USER_TEXT_ENCODING": cf_encoding}
    started_at, log = _now(), _log_before()
    exit_code = _run(command, _environment(before))
    _record(Path(store), {
        "staging_id": staging_id, "tree": tree, "project_id": project_id, "script": script,
        "started_at": started_at, "ended_at": _now(), "exit_code": exit_code, "end_line": _end_line(log),
    })
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
