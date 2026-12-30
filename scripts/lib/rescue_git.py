"""The git command line for a rescue in a builder's worktree (OI-3817).

The lane runs outside the sandbox and a hook may load unreviewed files.
"""
from __future__ import annotations

from pathlib import Path
from typing import Sequence

_NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


def rescue_argv(cwd: "Path | str", verb: str, *args: str, config: Sequence[str] = ()) -> "list[str]":
    """``git <verb> <args>`` with no client hook; ``--no-verify`` alone leaves some on."""
    verify = ("--no-verify",) if verb in ("commit", "push") else ()
    return ["git", "-C", str(cwd), *_NO_HOOKS, *config, verb, *verify, *args]
