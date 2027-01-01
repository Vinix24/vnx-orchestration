"""The reasoning effort of a codex launch: the allowed values, the ``-c`` option and what is recorded of it.
The review seat (``codex_gate``) has a variable of its own in ``gate_runner`` and takes only ``CODEX_EFFORTS`` from here."""
from __future__ import annotations

import os
from typing import Any, Optional, Sequence

DISPATCH_EFFORT_ENV = "VNX_CODEX_DISPATCH_EFFORT"
CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_KEY = "model_reasoning_effort"
EFFORT_NOT_SET = "not_set"  # codex then takes its own config file; that value is not read and not guessed


class CodexEffortInvalid(ValueError):
    """A reasoning effort outside ``CODEX_EFFORTS``, or more than one in an argv."""


def dispatch_effort() -> Optional[str]:
    """The effort the operator set for dispatches, None when unset or empty. Compared as typed: no strip, no case fold."""
    value = os.environ.get(DISPATCH_EFFORT_ENV) or None
    if value is not None and value not in CODEX_EFFORTS:
        raise CodexEffortInvalid(f"codex_dispatch_effort_invalid: {DISPATCH_EFFORT_ENV}={value!r} is not a codex "
                                 f"reasoning effort; allowed: {', '.join(CODEX_EFFORTS)}, or empty")
    return value


def effort_args(effort: Optional[str]) -> list[str]:
    return [] if effort is None else ["-c", f'{EFFORT_KEY}="{effort}"']


def used_effort(argv: Sequence[str]) -> str:
    """The effort in ``argv``, or ``EFFORT_NOT_SET``. Raises on a second one and on a value that is not allowed."""
    found = [arg for arg in argv if arg.startswith(EFFORT_KEY)]
    if len(found) > 1 or set(found) - {effort_args(effort)[1] for effort in CODEX_EFFORTS}:
        raise CodexEffortInvalid("the argv holds a second reasoning effort, or one that is not allowed")
    return found[0].split('"')[1] if found else EFFORT_NOT_SET


def recorded_effort(result: Any) -> Optional[str]:
    """What a spawn or lane result says about the effort; None (no field) for a lane or a refused start without one."""
    value = getattr(result, "reasoning_effort", None)
    return value if isinstance(value, str) else None
