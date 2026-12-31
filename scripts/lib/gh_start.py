"""The one guarded start of ``gh`` for a caller that does not move to ``forge.py`` (ADR-124, decision 5)."""
from __future__ import annotations

import subprocess
from typing import Any, Callable


class LocalMode(OSError):
    """``gh`` is not started; the text is the reason code."""

    def __init__(self) -> None:
        super().__init__("local_mode")


def local_mode() -> bool:
    """Whether the project is in local mode. Always ``False`` here: the record of the mode comes with LF-8."""
    return False


def run(argv: Any, *, runner: Callable[..., Any] = subprocess.run, **kwargs: Any) -> Any:
    """Start ``gh`` with exactly what it got, or raise :class:`LocalMode` and start nothing."""
    if local_mode():
        raise LocalMode()
    return runner(argv, **kwargs)
