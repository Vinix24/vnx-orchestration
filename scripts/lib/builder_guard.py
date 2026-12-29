"""The guard of one claude builder (ADR-112, BS-1 part 3d): it judges the builder in place of the two clocks.

Implements ``subprocess_adapter.ReadGuard``. Only the claude build lane makes one, for an attempt
that can be cancelled (``dispatch_envelope._LaneExit.guard_args``); every other caller keeps its clocks.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import builder_sampler
import builder_thresholds
import builder_warnings
from builder_watch import BuilderWarning, BuilderWatch
from failure_classification import STALLED_PREFIX

logger = logging.getLogger(__name__)


def stall_text(evidence: Dict[str, Any]) -> str:
    """The error of a run that was stopped on *evidence*."""
    return f"{STALLED_PREFIX} silent for {evidence['silence_seconds']} s ({', '.join(evidence['reasons'])})"


class BuilderGuard:
    """Ties the thresholds, the sampler, the watch and the warnings together for one attempt."""

    def __init__(self, attempt_key: Tuple[Any, str, str, int], worktree: Any, deadline_seconds: float,
                 *, clock: Callable[[], float] = time.time) -> None:
        """*attempt_key* is (state dir, project, dispatch, attempt), as the cancel request has it."""
        self._key, self._worktree, self._clock = attempt_key, worktree, clock
        self._limits = builder_thresholds.thresholds(deadline_seconds)
        self._watch: Optional[BuilderWatch] = None
        self._written = dict.fromkeys(builder_warnings.KINDS, 0)
        self._refused: set = set()  # warnings whose failed write has its log line

    def started(self, pid: int) -> None:
        """*pid* is claude itself: the lane starts it without a wrapper, as the leader of its own group."""
        self._watch = BuilderWatch(
            builder_sampler.Sampler(pid, Path(self._worktree)), started_at=self._clock(),
            deadline_seconds=self._limits.deadline, stall_window=self._limits.stall_window,
            wait_limit=self._limits.wait_limit)

    def heard(self, event_type: str, data: Dict[str, Any]) -> None:
        self._watch.heard(event_type, data, self._clock())

    def unparsed_line(self) -> None:
        self._watch.unparsed_line(self._clock())

    def check(self) -> Optional[Dict[str, Any]]:
        """Look once: write the open warnings, and answer the evidence when the builder hangs."""
        now = self._clock()
        look = self._watch.look(now)
        for warning in look.warnings:
            self._write(warning, now)
        if not look.stop:
            return None
        return {"silence_seconds": int(look.silence), "reasons": list(look.verdict.reasons)}

    def _write(self, warning: BuilderWarning, now: float) -> None:
        """A warning that cannot be written stays open, so the next look tries it again."""
        try:
            builder_warnings.write_warning(
                *self._key, kind=warning.kind, number=warning.number, state=warning.state,
                silence_seconds=warning.silence, age_seconds=warning.age, waits_on=warning.waits_on,
                warned_at=datetime.fromtimestamp(now, timezone.utc), planned_seconds=self._limits.deadline)
        except Exception as exc:  # vnx-silent-except: logged once per warning; it never stops the builder
            if (warning.kind, warning.number) not in self._refused:
                self._refused.add((warning.kind, warning.number))
                logger.warning("builder_guard: %s warning %d of %s not written, tried again at each look: %s",
                               warning.kind, warning.number, self._key[2], type(exc).__name__)
            return
        self._watch.delivered(warning)
        self._written[warning.kind] += 1

    def summary(self) -> Optional[Dict[str, Any]]:
        """The receipt's fields, or ``None`` when no silence was measured: unknown is never zero (ADR-063)."""
        longest = self._watch.longest_silence if self._watch else 0.0
        if not longest:
            return None
        return {"longest_silence_seconds": round(longest, 3), "builder_warnings": dict(self._written)}
