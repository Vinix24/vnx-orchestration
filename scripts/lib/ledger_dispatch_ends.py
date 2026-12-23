"""One answer per dispatch for readers that walk the ledger themselves.

``ledger_end_line`` decides which line ends an attempt and
``event_outcome_semantics`` what that line means; this module only groups the
ledger per dispatch and remembers which ends a T0 watcher already woke on.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from completion_reading import completion_status, event_type_of
from event_outcome_semantics import (
    COMPLETION_EVENT_TYPES,
    classify_event_outcome,
    outcome_event_type,
)
from ledger_end_line import DISPATCH_FINISHED_EVENT_TYPE, DISPATCH_STARTED_EVENT_TYPE, end_line

# Lines that carry a dispatch's outcome: the completion family, plus the two
# lane failure types that ``ledger_end_line`` does not treat as an end line.
OUTCOME_EVENT_TYPES = COMPLETION_EVENT_TYPES | {"task_failed", "task_timeout"}

# Fail-closed order between legacy lines of one dispatch.
_PESSIMISM = {"failure": 0, None: 1, "success": 2}

Record = Mapping[str, Any]


def line_outcome(record: Record) -> Optional[str]:
    """``"success"``, ``"failure"`` or ``None``; a v3 end line by its ``end_state``."""
    return classify_event_outcome(outcome_event_type(record), completion_status(record))


def most_pessimistic(lines: Iterable[Record]) -> Optional[Record]:
    """Failure beats no-signal beats success; within one class the latest timestamp."""
    best: Optional[Record] = None
    for record in lines:
        if best is None:
            best = record
            continue
        rank, best_rank = _PESSIMISM[line_outcome(record)], _PESSIMISM[line_outcome(best)]
        newer = str(record.get("timestamp") or "") > str(best.get("timestamp") or "")
        if rank < best_rank or (rank == best_rank and newer):
            best = record
    return best


def group_by_dispatch(
    records: Iterable[Record], project_id: Optional[str] = None
) -> Dict[Tuple[str, str], List[Record]]:
    """Every line per ``(project_id, dispatch_id)`` (ADR-007), in ledger order.

    With ``project_id`` the lines of other projects are dropped. A line without
    a project joins the one project its dispatch id names, if there is just one.
    """
    wanted = str(project_id or "").strip()
    by_id: Dict[str, List[Tuple[str, Record]]] = {}
    for record in records:
        did = str(record.get("dispatch_id") or "").strip()
        project = str(record.get("project_id") or "").strip()
        if did and not (wanted and project and project != wanted):
            by_id.setdefault(did, []).append((wanted or project, record))
    groups: Dict[Tuple[str, str], List[Record]] = {}
    for did, rows in by_id.items():
        named = {project for project, _ in rows if project}
        only = next(iter(named)) if len(named) == 1 else ""
        for project, record in rows:
            groups.setdefault((project or only, did), []).append(record)
    return groups


def dispatch_outcome_line(
    lines: List[Record], project_id: str, dispatch_id: str
) -> Optional[Record]:
    """The one line that speaks for a dispatch, or ``None`` when it has not ended.

    With a ``dispatch_finished`` the end line of the highest attempt wins
    (``ledger_end_line.end_line``); an attempt that only started answers
    ``None``. A legacy ledger keeps the fail-closed rule of
    ``most_pessimistic``, but an older success never speaks for a newer started
    attempt that has no end.
    """
    types = {event_type_of(record) for record in lines}
    if DISPATCH_FINISHED_EVENT_TYPE in types:
        return end_line(lines, project_id, dispatch_id)
    best = most_pessimistic(r for r in lines if event_type_of(r) in OUTCOME_EVENT_TYPES)
    if (best is not None and DISPATCH_STARTED_EVENT_TYPE in types
            and line_outcome(best) == "success"
            and end_line(lines, project_id, dispatch_id) is None):
        return None
    return best


class EndWakeFilter:
    """Lets each attempt's end through to a T0 watcher once, across polls.

    One attempt can leave a ``task_complete`` or ``subprocess_completion`` and,
    later, its ``dispatch_finished``. A line without ``attempt`` belongs to the
    last attempt a start line announced. A later rejection of a woken non-failure
    (``phantom_rejected`` / ``autopr_rejected``) is news and passes once more.
    """

    def __init__(self) -> None:
        self._attempts: Dict[str, int] = {}
        # (dispatch_id, attempt) -> {(project_id, woken as failure)}
        self._woken: Dict[Tuple[str, Any], Set[Tuple[str, bool]]] = {}

    def fresh(
        self, records: Iterable[Record], is_actionable: Callable[[str], bool]
    ) -> List[Record]:
        """The actionable lines of one batch that do not repeat an earlier wake."""
        passed: List[Record] = []
        marks: List[Tuple[Tuple[str, Any], Tuple[str, bool]]] = []
        for record in records:
            event_type = event_type_of(record)
            did = str(record.get("dispatch_id") or "").strip()
            attempt = record.get("attempt")
            if event_type == DISPATCH_STARTED_EVENT_TYPE and isinstance(attempt, int):
                self._attempts[did] = attempt
            if not is_actionable(event_type):
                continue
            if not did or event_type not in COMPLETION_EVENT_TYPES:
                passed.append(record)
                continue
            key = (did, attempt if isinstance(attempt, int) else self._attempts.get(did, 1))
            project = str(record.get("project_id") or "").strip()
            rejected = bool(record.get("phantom_rejected") or record.get("autopr_rejected"))
            failure = rejected or line_outcome(record) == "failure"
            seen = [failed for woken, failed in self._woken.get(key, ())
                    if not woken or not project or woken == project]
            if not seen or (rejected and not any(seen)):
                passed.append(record)
                marks.append((key, (project, failure)))
        for key, mark in marks:  # after the batch: its lines are deduped together
            self._woken.setdefault(key, set()).add(mark)
        return passed
