"""The obligation runner's wait for green CI: ``VNX_GATE_OBLIGATION_AFTER_CI``.

The verdict on CI is that of ``ci_contexts.evaluate_commit``; this module holds the answers of one
tick and writes the texts.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

_LOG = logging.getLogger(__name__)

AFTER_CI_KEY = "VNX_GATE_OBLIGATION_AFTER_CI"
_NAMES_SHOWN = 3
# ``CIContextsError`` is a RuntimeError; the others come from an answer of another shape, or from a
# checkout that cannot be read. One of them must not end the tick for every other obligation.
_UNREADABLE = (RuntimeError, AttributeError, KeyError, TypeError, ValueError, OSError, ImportError)


def _waits_for_ourselves(check: Any) -> bool:
    """Whether ``check`` is the review summary, which turns green only after every seat gave its review."""
    from ci_contexts import DOOR_APP_ID
    from forge_gate_publisher import REVIEW_SUMMARY_CHECK_NAME

    return check.context == REVIEW_SUMMARY_CHECK_NAME and check.app_id == DOOR_APP_ID


def _names(states: Sequence[Any]) -> str:
    shown = ", ".join(state.context for state in states[:_NAMES_SHOWN])
    others = len(states) - _NAMES_SHOWN
    return f"{shown} and {others} more" if others > 0 else shown


def _reason(states: Sequence[Any]) -> str:
    """What the review waits for, or ``""`` when no state blocks. A red check goes before a running one."""
    from ci_contexts import STATE_FAILED, STATE_PERMIT_REVOKED

    blocking = [state for state in states if state.blocking]
    red = [state for state in blocking if state.state in (STATE_FAILED, STATE_PERMIT_REVOKED)]
    running = [state for state in blocking if state.transient]
    if red:
        return f"has red required checks ({_names(red)}): the review waits for a new head or a green rerun"
    if running:
        return f"has required checks that still run ({_names(running)}): the review waits for them"
    if blocking:
        kinds = ", ".join(sorted({state.state for state in blocking}))
        return f"has required checks without a usable result ({_names(blocking)}; {kinds}): the review waits for them"
    return ""


class RequiredCI:
    """The required checks of one tick: the list is asked once, and so is each head."""

    def __init__(self, checkout: Callable[[], Optional[Path]]) -> None:
        self._checkout = checkout
        self._root: Optional[Path] = None
        self._required: Optional[List[Any]] = None
        self._reasons: Dict[str, str] = {}

    def wait_text(self, pr_number: Optional[int], head: str) -> str:
        """Why a review of ``head`` waits, or ``""``. CI that cannot be read holds nothing back: one WARNING."""
        where = f"PR #{pr_number} head {head[:8] or 'unknown'}"
        asked = head or where
        if asked not in self._reasons:
            try:
                self._reasons[asked] = self._ask(head)
            except _UNREADABLE as exc:
                self._reasons[asked] = ""
                _LOG.warning("%s: CI of %s cannot be read (%s: %s), the review does not wait for it",
                             AFTER_CI_KEY, where, type(exc).__name__, exc)
        reason = self._reasons[asked]
        return f"{where} {reason} ({AFTER_CI_KEY})" if reason else ""

    def _ask(self, head: str) -> str:
        import ci_contexts

        if self._required is None:
            self._required = []  # a list that cannot be read is not asked again in this tick
            self._root = self._checkout()
            if self._root is None:
                raise ci_contexts.CIContextsError("no checkout of this project has a GitHub origin")
            self._required = [
                check for check in ci_contexts.fetch_required_checks(self._root) if not _waits_for_ourselves(check)]
        if not self._required:
            return ""
        if not head:
            raise ci_contexts.CIContextsError("the head of the pull request is unknown")
        return _reason(ci_contexts.evaluate_commit(self._root, head, required_contexts=self._required))
