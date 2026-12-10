"""worker_footer.py — one worker footer, owned by code (t0-context-diet PR 4).

The "Critical rules" a worker needs live in ``prompts/worker_footer.md`` and
are appended to every worker prompt here, so a T0 brief does not paste a copy
that drifts. Same shape as ``fail_closed_evidence``: a missing or empty file
raises instead of shipping a worker without the rules; the append is
idempotent, so a prompt carries the footer exactly once whichever route
assembled it. Only a build role receives it (the fail-closed block's gate).
The footer ends with the reviewer's risk classes, read from the
proportionality skill; an unreadable rubric raises like a missing footer.
"""

from __future__ import annotations

import logging
import re
import shlex
import sys
from pathlib import Path

from fail_closed_evidence import FailClosedBlockError, is_build_role
from proportionality_rubric import ProportionalityRubricError, risk_classes

_FOOTER_PATH = Path(__file__).resolve().parent / "prompts" / "worker_footer.md"

# Absolute: a consumer worktree has no scripts/ci of its own.
_PRE_PUSH_CHECK = Path(__file__).resolve().parents[1] / "ci" / "pre_push_check.py"

# The id goes into a shell command: anything else stays the literal placeholder.
_DISPATCH_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

FOOTER_HEADING = "## Critical rules (lane footer)"

logger = logging.getLogger(__name__)


class WorkerFooterError(FailClosedBlockError):
    """The worker footer cannot be read from this install.

    A ``FailClosedBlockError`` so the lanes that re-raise that one do not fold
    this into their role-label fallback, which carries no footer.
    """


def load_footer() -> str:
    """Return the footer text; raise when it is missing or empty."""
    try:
        text = _FOOTER_PATH.read_text().strip()
    except FileNotFoundError as exc:
        raise WorkerFooterError(f"worker footer file is missing at {_FOOTER_PATH}") from exc
    if not text:
        raise WorkerFooterError(f"worker footer file is empty at {_FOOTER_PATH}")
    return text


def _check_interpreter() -> str:
    """The interpreter for the pre-push check: it runs pytest with its own ``sys.executable``.

    The project's review interpreter (``gate_runner``: ``VNX_REVIEW_PYTHON``, the
    project's ``.venv``, then the fabric chain; each proven to import pytest),
    else the interpreter this lane runs with.
    """
    try:
        scripts_dir = str(_PRE_PUSH_CHECK.parents[1])
        if scripts_dir not in sys.path:
            sys.path.append(scripts_dir)
        from gate_runner import resolve_review_interpreter  # lazy: gate_runner imports the assembler

        resolved = resolve_review_interpreter()
    except Exception as exc:  # a prompt must still carry its rules; the check goes red without pytest
        logger.warning("worker footer: review interpreter lookup failed (%s); using %s", exc, sys.executable)
        return sys.executable
    if not resolved:
        logger.warning("worker footer: no interpreter with pytest found; using %s", sys.executable)
        return sys.executable
    return resolved


def _risk_class_lines() -> str:
    """One line per risk class of the reviewer's rubric; raise when it cannot be read."""
    try:
        classes = risk_classes()
    except ProportionalityRubricError as exc:
        raise WorkerFooterError(str(exc)) from exc
    return "\n".join(f"- {code} — {name}" for code, name in classes)


def render_footer(dispatch_id: "str | None") -> str:
    """The footer with the check command, the risk classes and, when safe, the dispatch id."""
    text = load_footer().replace(
        "{{PRE_PUSH_COMMAND}}", f"{shlex.quote(_check_interpreter())} {shlex.quote(str(_PRE_PUSH_CHECK))}"
    )
    text = text.replace("{{RISK_CLASSES}}", _risk_class_lines())
    if dispatch_id and _DISPATCH_ID_RE.fullmatch(dispatch_id) and ".." not in dispatch_id:
        text = text.replace("<dispatch_id>", dispatch_id)
    return text


def with_footer(text: str, role: "str | None", dispatch_id: "str | None" = None) -> str:
    """Append the footer to *text* for a build role, exactly once.

    Same predicate as the fail-closed block (``is_build_role``): a role that
    gets no block (reviewer, unknown, missing) gets no footer either.
    """
    if not is_build_role(role) or FOOTER_HEADING in text:
        return text
    return f"{text}\n\n---\n\n{render_footer(dispatch_id)}"
