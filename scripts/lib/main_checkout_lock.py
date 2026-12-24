"""The main checkout does not move while a review seat reads it (OI-1900).

A review imports modules late, and the drift guard of ``gate_runner`` discards it when the checkout
moved. So an update waits, on two flock files in the common git dir. A reader takes SEATS shared
while it holds ENTRY for a moment; the updater keeps ENTRY and waits for SEATS, so new readers queue.
"""
from __future__ import annotations

import fcntl
import logging
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from functools import wraps
from pathlib import Path
from typing import IO, Any, Callable, Iterator

from git_common import git_common_dir

ENTRY, SEATS = "vnx-main-checkout-entry.lock", "vnx-main-checkout-seats.lock"
UPDATER_WAIT_S, READER_WAIT_S = 1200.0, 1500.0  # a review outlasts an updater with the default limit


class LockWaitExpired(TimeoutError):
    """The caller's limit passed. An OSError, like a lock file that cannot be opened."""


@contextmanager
def _held(root: Path, name: str, mode: int, deadline: float) -> Iterator[IO[str]]:
    path = git_common_dir(Path(root)) / name
    with open(path, "a") as handle:  # close-on-exec: no child process keeps the lock
        while True:
            with suppress(BlockingIOError):
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
                break
            if time.monotonic() >= deadline:
                raise LockWaitExpired(f"the wait limit passed for {path}")
            time.sleep(0.1)
        yield handle


@contextmanager
def reading(root: Path, wait_s: float) -> Iterator[None]:
    deadline = time.monotonic() + wait_s
    with _held(root, ENTRY, fcntl.LOCK_EX, deadline) as entry, _held(root, SEATS, fcntl.LOCK_SH, deadline):
        fcntl.flock(entry, fcntl.LOCK_UN)
        yield


@contextmanager
def updating(root: Path, wait_s: float) -> Iterator[None]:
    deadline = time.monotonic() + wait_s
    with _held(root, ENTRY, fcntl.LOCK_EX, deadline), _held(root, SEATS, fcntl.LOCK_EX, deadline):
        yield


def seat_reads(root: Path) -> bool:
    """True when a seat reads now. Raises OSError when that cannot be told."""
    try:
        with _held(root, SEATS, fcntl.LOCK_EX, 0.0):
            return False
    except LockWaitExpired:
        return True


def held_by_review(run: Callable[..., Any]) -> Callable[..., Any]:
    """``reading`` around a GateRunner method. It runs without the lock too: the drift guard is the net."""
    @wraps(run)
    def held(self: Any, *args: Any, **kwargs: Any) -> Any:
        with ExitStack() as stack:
            try:
                stack.enter_context(reading(self._project_root, READER_WAIT_S) if self._project_root else nullcontext())
            except Exception as exc:  # whatever the lock hits is reported and never costs a review
                logging.getLogger(__name__).warning("review runs without the main checkout lock: %s", exc)
            return run(self, *args, **kwargs)
    return held
