"""The gate of ADR-118 decision 8 for each command that only the operator may run.

It stops an agent that decides by mistake through a tool call. It does not prove who typed."""
from __future__ import annotations

import os
import sys
from typing import Any

import actor_class
from action_classes import ActionRefused
from vnx_identity import ENV_AGENT


def _terminal(stream: Any) -> bool:
    try:
        return os.isatty(stream.fileno())
    except (AttributeError, OSError, ValueError):  # vnx-silent-except: a closed stream is no terminal, so it is refused
        return False


def columns() -> int:
    """The width of the terminal that stderr is on, else 80; never from a variable."""
    try:
        return os.get_terminal_size(sys.stderr.fileno()).columns or 80
    except (AttributeError, OSError, ValueError):  # vnx-silent-except: a file or a pipe has no width and folds at 80
        return 80


def need_operator() -> None:
    """``actor_not_operator`` without a terminal on stdin and stdout, or with a mark of an agent."""
    agent = actor_class._value(os.environ, ENV_AGENT)  # empty reads as not set, as for the other marks
    if actor_class.derive() != actor_class.OPERATOR or agent or not (_terminal(sys.stdin) and _terminal(sys.stdout)):
        raise ActionRefused("actor_not_operator")


def need_typed(question: str, expected: str) -> None:
    """Shows ``question`` on stderr; ``confirmation_differs`` unless the next line is exactly ``expected``."""
    typed = b""
    try:
        sys.stderr.write(question)
        sys.stderr.flush()
        typed = sys.stdin.buffer.readline()
    except (AttributeError, OSError, ValueError, KeyboardInterrupt):  # a question that nobody saw has no answer
        pass  # vnx-silent-except: refused on the next line
    if typed != expected.encode("utf-8") + b"\n":  # without a line end it is an end of input
        raise ActionRefused("confirmation_differs")
