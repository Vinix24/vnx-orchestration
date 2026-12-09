"""worker_footer.py — one worker footer, owned by code (t0-context-diet PR 4).

The "Critical rules" a worker needs live in ``prompts/worker_footer.md`` and
are appended to every worker prompt here, so a T0 brief does not paste a copy
that drifts. Same shape as ``fail_closed_evidence``: a missing or empty file
raises instead of shipping a worker without the rules; the append is
idempotent, so a prompt carries the footer exactly once whichever route
assembled it. Only a build role receives it (the fail-closed block's gate).
"""

from __future__ import annotations

from pathlib import Path

from fail_closed_evidence import is_build_role

_FOOTER_PATH = Path(__file__).resolve().parent / "prompts" / "worker_footer.md"

# Absolute: a consumer worktree has no scripts/ci of its own.
_PRE_PUSH_CHECK = Path(__file__).resolve().parents[1] / "ci" / "pre_push_check.py"

FOOTER_HEADING = "## Critical rules (lane footer)"


class WorkerFooterError(FileNotFoundError):
    """The worker footer cannot be read from this install."""


def load_footer() -> str:
    """Return the footer text; raise when it is missing or empty."""
    try:
        text = _FOOTER_PATH.read_text().strip()
    except FileNotFoundError as exc:
        raise WorkerFooterError(f"worker footer file is missing at {_FOOTER_PATH}") from exc
    if not text:
        raise WorkerFooterError(f"worker footer file is empty at {_FOOTER_PATH}")
    return text.replace("{{PRE_PUSH_CHECK}}", str(_PRE_PUSH_CHECK))


def with_footer(text: str, role: "str | None") -> str:
    """Append the footer to *text* for a build role, exactly once.

    Same predicate as the fail-closed block (``is_build_role``): a role that
    gets no block (reviewer, unknown, missing) gets no footer either.
    """
    if not is_build_role(role) or FOOTER_HEADING in text:
        return text
    return f"{text}\n\n---\n\n{load_footer()}"
